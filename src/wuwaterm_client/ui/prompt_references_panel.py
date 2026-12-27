"""Retrieval-mode controls and actual prompt-references panel (``prompt-references-v1``).

Implements the ADR 0025 prompt-reference surface:
* ``RetrievalControlBar`` exposes ``context.retrieval_mode`` (``auto`` /
  ``lexical`` / ``off`` only — never ``hybrid``) and the opt-in
  ``include_prompt_references`` switch, gated by server capabilities.
* ``PromptReferencesPanel`` renders document-level and segment-level prompt
  reference records grouped into ``locked_term``, ``dictionary_reference``,
  ``domain_knowledge``, ``user_glossary``, and ``memory_reference``, alongside
  the ``calls`` log, ``truncated`` warning, and
  explicit ``stale`` banner whenever source, target, or document revision moves.
"""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .. import knowledge, semantic, strings
from .components import ChevronComboBox
from .icons import icon
from .knowledge_panel import _short_revision, _wrap_label, category_display_label

_TRANSLATION_KIND_LABELS = {
    "exact": strings.KIND_LABEL_EXACT,
    "fuzzy": strings.KIND_LABEL_FUZZY,
    "llm": strings.KIND_LABEL_LLM,
    "noop": strings.KIND_LABEL_NOOP,
}


def _no_model_reason(record: knowledge.PromptReferenceRecord) -> str:
    if record.entry_kind == "tm_reuse" or record.translation_kind == "tm":
        return strings.PROMPT_REFS_NO_MODEL_TM
    if record.translation_kind in ("exact", "fuzzy", "noop"):
        kind_label = _TRANSLATION_KIND_LABELS.get(record.translation_kind, record.translation_kind)
        return strings.PROMPT_REFS_NO_MODEL_DICT.format(kind=kind_label)
    return strings.PROMPT_REFS_NO_MODEL_DEFAULT


class RetrievalControlBar(QFrame):
    """Capability-gated retrieval-mode selector and prompt-references toggle."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        show_local_only_note: bool = False,
        compact: bool = False,
        show_memory_toggle: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("retrievalControlBar")
        self._show_local_only_note = show_local_only_note
        # The user-memory authorization switch only belongs on surfaces that
        # can actually send memory references (the manuscript workbench).
        # The standalone translate page reuses this bar but never reads the
        # switch, so showing it there would promise a control with no effect.
        self._show_memory_toggle = bool(show_memory_toggle)
        self._capabilities: frozenset[str] | None = None
        self._busy = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 6, 10, 6) if not compact else outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(6)

        self._controls_row = QHBoxLayout() if not compact else QVBoxLayout()
        self._controls_row.setContentsMargins(0, 0, 0, 0)
        self._controls_row.setSpacing(8 if not compact else 6)

        self._mode_host = QWidget(self)
        self._mode_host.setObjectName("inspectorBody" if compact else "")
        mode_row = QHBoxLayout(self._mode_host)
        mode_row.setContentsMargins(0, 0, 0, 0)
        mode_row.setSpacing(6)
        self.mode_label = QLabel(strings.RETRIEVAL_MODE_LABEL, self._mode_host)
        self.mode_label.setObjectName("secondaryText")
        self.mode_combo = ChevronComboBox(self._mode_host)
        self.mode_combo.setAccessibleName(strings.RETRIEVAL_MODE_LABEL)
        self.mode_combo.setToolTip(strings.RETRIEVAL_MODE_LABEL)
        for key in knowledge.TRANSLATION_RETRIEVAL_MODES:
            self.mode_combo.addItem(strings.RETRIEVAL_MODE_OPTIONS[key], key)
        if compact:
            self.mode_combo.setSizeAdjustPolicy(
                ChevronComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            self.mode_combo.setMinimumContentsLength(4)
            self.mode_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.mode_label.setBuddy(self.mode_combo)
        mode_row.addWidget(self.mode_label)
        mode_row.addWidget(self.mode_combo, 1 if compact else 0)
        self._controls_row.addWidget(self._mode_host)

        self.include_check = QCheckBox(strings.PROMPT_REFS_INCLUDE_TOGGLE, self)
        self.include_check.setToolTip(strings.PROMPT_REFS_INCLUDE_TOOLTIP)
        self.include_check.setAccessibleName(strings.PROMPT_REFS_INCLUDE_TOGGLE)
        self.include_check.setChecked(False)
        self._controls_row.addWidget(self.include_check)

        # Privacy authorization for user-memory-context-v1. Off by default and
        # only ever offered when the serving side lists the capability; the
        # runner reads it through the host adapter on every build.
        self.memory_check = QCheckBox(strings.USER_MEMORY_SEND_TOGGLE, self)
        self.memory_check.setToolTip(strings.USER_MEMORY_SEND_TOOLTIP)
        self.memory_check.setAccessibleName(strings.USER_MEMORY_SEND_TOGGLE)
        self.memory_check.setChecked(False)
        self._controls_row.addWidget(self.memory_check)
        if not compact:
            self._controls_row.addStretch(1)
        outer.addLayout(self._controls_row)

        self.note_label = _wrap_label(QLabel(self))
        self.note_label.setObjectName("captionText")
        self.note_label.hide()
        outer.addWidget(self.note_label)

        self.hide()

    def retrieval_mode(self) -> str:
        value = self.mode_combo.currentData()
        if isinstance(value, str) and value in knowledge.TRANSLATION_RETRIEVAL_MODES:
            return value
        return "auto"

    def set_retrieval_mode(self, mode: str) -> None:
        validated = knowledge.validate_retrieval_mode(mode)
        idx = self.mode_combo.findData(validated)
        if idx >= 0:
            self.mode_combo.setCurrentIndex(idx)

    def include_prompt_references(self) -> bool:
        return self.include_check.isChecked()

    def set_include_prompt_references(self, enabled: bool) -> None:
        self.include_check.setChecked(bool(enabled))

    def send_user_memory_references(self) -> bool:
        return self.memory_check.isChecked()

    def set_send_user_memory_references(self, enabled: bool) -> None:
        # Programmatic mirror of the persisted authorization: block signals
        # so syncing state never looks like a user toggle (which persists).
        self.memory_check.blockSignals(True)
        try:
            self.memory_check.setChecked(bool(enabled))
        finally:
            self.memory_check.blockSignals(False)

    def user_memory_enabled(self) -> bool:
        return (
            self._capabilities is not None
            and knowledge.CAPABILITY_USER_MEMORY_CONTEXT in self._capabilities
        )

    def set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self._sync()

    def set_capabilities(self, capabilities: frozenset[str] | None) -> None:
        self._capabilities = capabilities
        self._sync()

    def context_enabled(self) -> bool:
        return (
            self._capabilities is not None
            and semantic.CAPABILITY_TRANSLATION_CONTEXT in self._capabilities
        )

    def knowledge_enabled(self) -> bool:
        return (
            self._capabilities is not None
            and knowledge.CAPABILITY_KNOWLEDGE_RETRIEVAL in self._capabilities
        )

    def prompt_references_enabled(self) -> bool:
        return (
            self._capabilities is not None
            and knowledge.CAPABILITY_PROMPT_REFERENCES in self._capabilities
        )

    def _sync(self) -> None:
        knowledge_on = self.knowledge_enabled()
        prompt_refs_on = self.prompt_references_enabled()
        context_on = self.context_enabled()
        memory_on = self._show_memory_toggle and self.user_memory_enabled()

        visible = knowledge_on or prompt_refs_on or memory_on
        self.setVisible(visible)
        if not visible:
            return

        self._mode_host.setVisible(knowledge_on)
        self.mode_combo.setEnabled(knowledge_on and context_on and not self._busy)
        self.include_check.setVisible(prompt_refs_on)
        self.include_check.setEnabled(prompt_refs_on and not self._busy)
        self.memory_check.setVisible(memory_on)
        self.memory_check.setEnabled(memory_on and not self._busy)

        if knowledge_on and not context_on:
            self.note_label.setText(strings.RETRIEVAL_MODE_NO_CONTEXT)
            self.note_label.show()
        elif knowledge_on and self._show_local_only_note:
            self.note_label.setText(strings.RETRIEVAL_MODE_LOCAL_ONLY_NOTE)
            self.note_label.show()
        else:
            self.note_label.clear()
            self.note_label.hide()


class PromptReferencesPanel(QFrame):
    """Collapsible panel displaying actual prompt references grouped by ADR 0025 kind."""

    clear_requested = Signal()
    scope_changed = Signal(str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        compact: bool = True,
        expanded: bool = True,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("promptReferencesPanel")
        self._record: knowledge.PromptReferenceRecord | None = None
        self._stale = False
        self._enabled = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 8, 0, 8) if compact else outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(6)

        # Header
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        self.toggle_button = QPushButton(self)
        self.toggle_button.setObjectName("commandButton")
        self.toggle_button.setCheckable(True)
        self.toggle_button.setFixedWidth(34)
        self.toggle_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.toggle_button.setAccessibleName(strings.PROMPT_REFS_PANEL_TITLE)
        self.toggle_button.setIconSize(QSize(16, 16))
        self.toggle_button.toggled.connect(self.set_expanded)
        self.title_label = QLabel(strings.PROMPT_REFS_PANEL_TITLE, self)
        self.title_label.setObjectName("sectionTitle")
        self.title_label.setWordWrap(True)
        self.title_label.setSizePolicy(
            QSizePolicy.Policy.Ignored if compact else QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Preferred if compact else QSizePolicy.Policy.Fixed,
        )
        self.stale_badge = QLabel(strings.PROMPT_REFS_STALE_BADGE, self)
        self.stale_badge.setObjectName("promptRefStaleBadge")
        self.stale_badge.setTextFormat(Qt.TextFormat.PlainText)
        self.stale_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.stale_badge.hide()
        self.clear_button = QPushButton(strings.PROMPT_REFS_CLEAR_BUTTON, self)
        self.clear_button.setObjectName("linkButton")
        self.clear_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.clear_button.clicked.connect(self._on_clear_clicked)
        header.addWidget(self.toggle_button, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.title_label, 1, Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.stale_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.clear_button, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addLayout(header)

        self.summary_label = _wrap_label(QLabel(self))
        self.summary_label.setObjectName("secondaryText")
        outer.addWidget(self.summary_label)

        # Optional scope switcher (document vs active segment in manuscript workbench)
        self.scope_bar = QWidget(self)
        self.scope_bar.setObjectName("inspectorBody" if compact else "")
        scope_row = QHBoxLayout(self.scope_bar)
        scope_row.setContentsMargins(0, 0, 0, 0)
        scope_row.setSpacing(6)
        self.doc_scope_button = QPushButton(strings.PROMPT_REFS_SCOPE_DOCUMENT, self.scope_bar)
        self.doc_scope_button.setObjectName("commandButton")
        self.doc_scope_button.setCheckable(True)
        self.doc_scope_button.clicked.connect(lambda: self.scope_changed.emit("document"))
        self.seg_scope_button = QPushButton(self.scope_bar)
        self.seg_scope_button.setObjectName("commandButton")
        self.seg_scope_button.setCheckable(True)
        self.seg_scope_button.clicked.connect(lambda: self.scope_changed.emit("segment"))
        scope_row.addWidget(self.doc_scope_button)
        scope_row.addWidget(self.seg_scope_button)
        scope_row.addStretch(1)
        self.scope_bar.hide()
        outer.addWidget(self.scope_bar)

        # Body
        self._body = QWidget(self)
        self._body.setObjectName("inspectorBody" if compact else "")
        body = QVBoxLayout(self._body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(6)

        # Stale warning banner
        self.stale_banner = QFrame(self._body)
        self.stale_banner.setObjectName("reviewStatus")
        self.stale_banner.setProperty("tone", "warn")
        stale_layout = QVBoxLayout(self.stale_banner)
        stale_layout.setContentsMargins(10, 6, 10, 6)
        self.stale_banner_label = _wrap_label(QLabel(strings.PROMPT_REFS_STALE_BANNER, self.stale_banner))
        self.stale_banner_label.setObjectName("statusText")
        stale_layout.addWidget(self.stale_banner_label)
        self.stale_banner.hide()
        body.addWidget(self.stale_banner)

        # Truncated warning banner
        self.truncated_banner = QFrame(self._body)
        self.truncated_banner.setObjectName("reviewStatus")
        self.truncated_banner.setProperty("tone", "paused")
        trunc_layout = QVBoxLayout(self.truncated_banner)
        trunc_layout.setContentsMargins(10, 6, 10, 6)
        self.truncated_label = _wrap_label(QLabel(strings.PROMPT_REFS_TRUNCATED_BANNER, self.truncated_banner))
        self.truncated_label.setObjectName("statusText")
        trunc_layout.addWidget(self.truncated_label)
        self.truncated_banner.hide()
        body.addWidget(self.truncated_banner)

        # ADR 0025 boundary note
        self.boundary_note = _wrap_label(QLabel(strings.PROMPT_REFS_BOUNDARY_NOTE, self._body))
        self.boundary_note.setObjectName("captionText")
        body.addWidget(self.boundary_note)

        # No-model-called card
        self.no_model_card = QFrame(self._body)
        self.no_model_card.setObjectName("knowledgeSubCard")
        nm_layout = QVBoxLayout(self.no_model_card)
        nm_layout.setContentsMargins(8, 6, 8, 6)
        nm_layout.setSpacing(3)
        self.no_model_title = _wrap_label(QLabel(strings.PROMPT_REFS_NO_MODEL_TITLE, self.no_model_card))
        self.no_model_title.setObjectName("statusText")
        self.no_model_reason_label = _wrap_label(QLabel(self.no_model_card))
        self.no_model_reason_label.setObjectName("secondaryText")
        nm_layout.addWidget(self.no_model_title)
        nm_layout.addWidget(self.no_model_reason_label)
        self.no_model_card.hide()
        body.addWidget(self.no_model_card)

        # Calls container
        self.calls_card = QFrame(self._body)
        self.calls_card.setObjectName("knowledgeSubCard")
        self._calls_layout = QVBoxLayout(self.calls_card)
        self._calls_layout.setContentsMargins(8, 6, 8, 6)
        self._calls_layout.setSpacing(3)
        self.calls_card.hide()
        self.diagnostics = QPushButton(strings.TRANSLATE_DIAGNOSTICS, self._body)
        self.diagnostics.setObjectName("linkButton")
        self.diagnostics.setCheckable(True)
        self.diagnostics.toggled.connect(self._show_diagnostics)
        body.addWidget(self.diagnostics, 0, Qt.AlignmentFlag.AlignLeft)
        body.addWidget(self.calls_card)

        # Groups container (one section per prompt-reference kind)
        self._groups_host = QWidget(self._body)
        self._groups_host.setObjectName("inspectorBody" if compact else "")
        self._groups_layout = QVBoxLayout(self._groups_host)
        self._groups_layout.setContentsMargins(0, 0, 0, 0)
        self._groups_layout.setSpacing(6)
        self.group_frames: dict[str, QFrame] = {}
        body.addWidget(self._groups_host)

        self.request_id_label = _wrap_label(QLabel(self._body))
        self.request_id_label.setObjectName("captionText")
        self.request_id_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.request_id_label.hide()
        body.addWidget(self.request_id_label)

        outer.addWidget(self._body)
        self.set_expanded(expanded)
        self.hide()

    # -- public API --------------------------------------------------------

    @property
    def record(self) -> knowledge.PromptReferenceRecord | None:
        return self._record

    @property
    def is_stale(self) -> bool:
        return self._stale

    def is_expanded(self) -> bool:
        return self._body.isVisibleTo(self)

    def set_expanded(self, expanded: bool) -> None:
        self._body.setVisible(bool(expanded))
        self.toggle_button.setIcon(icon("chevron-down" if expanded else "chevron-right"))
        self.toggle_button.setToolTip(
            strings.PROMPT_REFS_COLLAPSE if expanded else strings.PROMPT_REFS_EXPAND
        )
        if self.toggle_button.isChecked() != expanded:
            self.toggle_button.blockSignals(True)
            self.toggle_button.setChecked(expanded)
            self.toggle_button.blockSignals(False)

    def set_scope_options(
        self,
        *,
        has_document: bool,
        segment_index: int | None,
        active_scope: str,
    ) -> None:
        show_switcher = has_document and segment_index is not None
        self.scope_bar.setVisible(show_switcher)
        if not show_switcher:
            return
        self.doc_scope_button.setChecked(active_scope == "document")
        self.seg_scope_button.setText(strings.PROMPT_REFS_SCOPE_SEGMENT.format(n=segment_index + 1))
        self.seg_scope_button.setChecked(active_scope == "segment")

    def set_enabled_capability(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        self._refresh_visibility()

    def set_record(
        self,
        record: knowledge.PromptReferenceRecord | None,
        *,
        stale: bool = False,
    ) -> None:
        if record is self._record:
            self.set_stale(stale)
            return
        self._record = record
        self._stale = bool(stale) and record is not None
        self._rebuild()
        self._refresh_visibility()

    def set_stale(self, stale: bool) -> None:
        flag = bool(stale) and self._record is not None
        if flag == self._stale:
            return
        self._stale = flag
        self.stale_badge.setVisible(flag)
        self.stale_banner.setVisible(flag)

    def clear_record(self) -> None:
        self.set_record(None)

    # -- internals ---------------------------------------------------------

    def _on_clear_clicked(self) -> None:
        self.clear_record()
        self.clear_requested.emit()

    def _refresh_visibility(self) -> None:
        self.setVisible(self._enabled and self._record is not None)

    @staticmethod
    def _clear_layout(layout: QVBoxLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _rebuild(self) -> None:
        self._clear_layout(self._calls_layout)
        self._clear_layout(self._groups_layout)
        self.group_frames.clear()
        self.stale_badge.setVisible(self._stale)
        self.stale_banner.setVisible(self._stale)
        self.truncated_banner.hide()
        self.no_model_card.hide()
        self.diagnostics.setChecked(False)
        self.diagnostics.hide()
        self.calls_card.hide()
        self.request_id_label.hide()

        record = self._record
        if record is None:
            self.summary_label.clear()
            return

        scope_label = (
            strings.PROMPT_REFS_SCOPE_SEGMENT.format(n=record.segment_index + 1)
            if record.scope == "segment" and record.segment_index is not None
            else strings.PROMPT_REFS_SCOPE_DOCUMENT
        )
        refs = record.references
        no_model = (
            (refs is not None and len(refs.calls) == 0)
            or (
                refs is None
                and (
                    record.entry_kind == "tm_reuse"
                    or record.translation_kind in ("tm", "exact", "fuzzy", "noop")
                )
            )
        )
        if no_model or refs is None:
            self.summary_label.setText(f"{scope_label} · {strings.PROMPT_REFS_SUMMARY_NO_MODEL}")
            self.no_model_reason_label.setText(_no_model_reason(record))
            self.no_model_card.show()
        else:
            self.summary_label.setText(
                f"{scope_label} · "
                + strings.PROMPT_REFS_SUMMARY_COUNTS.format(calls=len(refs.calls), items=len(refs.items))
            )
            self.truncated_banner.setVisible(refs.truncated)

            # Calls section
            calls_heading = _wrap_label(
                QLabel(strings.PROMPT_REFS_CALLS_HEADING.format(n=len(refs.calls)), self.calls_card)
            )
            calls_heading.setObjectName("captionText")
            self._calls_layout.addWidget(calls_heading)
            for call in refs.calls:
                attempt = strings.PROMPT_REFS_ATTEMPT_KIND.get(call.attempt_kind, call.attempt_kind)
                outcome = strings.PROMPT_REFS_OUTCOME.get(call.outcome, call.outcome)
                line = strings.PROMPT_REFS_CALL_ITEM.format(
                    index=call.index + 1,
                    attempt_kind=attempt,
                    outcome=outcome,
                    rev=_short_revision(call.knowledge_revision, fallback=strings.PROMPT_REFS_CALL_NO_REV),
                )
                lbl = _wrap_label(QLabel(line, self.calls_card))
                lbl.setObjectName("secondaryText")
                if call.knowledge_revision:
                    lbl.setToolTip(call.knowledge_revision)
                self._calls_layout.addWidget(lbl)
            if refs.knowledge_revisions:
                revs_line = _wrap_label(
                    QLabel(
                        strings.PROMPT_REFS_REVISIONS_LINE.format(
                            revs=", ".join(
                                _short_revision(r, fallback=strings.PROMPT_REFS_CALL_NO_REV)
                                for r in refs.knowledge_revisions
                            )
                        ),
                        self.calls_card,
                    )
                )
                revs_line.setObjectName("captionText")
                revs_line.setToolTip(", ".join(refs.knowledge_revisions))
                self._calls_layout.addWidget(revs_line)
            self.diagnostics.show()

            # Five grouped sections in ADR 0025 kind order
            grouped = refs.items_by_kind()
            for kind in knowledge.PROMPT_REFERENCE_KINDS:
                items = grouped[kind]
                frame = QFrame(self._groups_host)
                frame.setObjectName("promptRefGroup")
                frame.setProperty("refKind", kind)
                g_layout = QVBoxLayout(frame)
                g_layout.setContentsMargins(8, 6, 8, 6)
                g_layout.setSpacing(4)
                title = f"{strings.PROMPT_REFS_GROUP_TITLE[kind]} ({len(items)})"
                heading = _wrap_label(QLabel(title, frame))
                heading.setObjectName("statusText")
                g_layout.addWidget(heading)
                if not items:
                    empty_lbl = _wrap_label(QLabel(strings.PROMPT_REFS_GROUP_EMPTY, frame))
                    empty_lbl.setObjectName("captionText")
                    g_layout.addWidget(empty_lbl)
                else:
                    for item in items:
                        g_layout.addWidget(self._build_item_card(item, frame))
                self._groups_layout.addWidget(frame)
                self.group_frames[kind] = frame

        if record.request_id:
            self.request_id_label.setText(strings.REQUEST_ID_LABEL.format(request_id=record.request_id))
            self.diagnostics.show()

    def _show_diagnostics(self, expanded: bool) -> None:
        self.calls_card.setVisible(expanded and self._calls_layout.count() > 0)
        self.request_id_label.setVisible(bool(expanded and self._record and self._record.request_id))

    def _build_item_card(self, item: knowledge.PromptReferenceItem, parent: QWidget) -> QFrame:
        card = QFrame(parent)
        card.setObjectName("knowledgeSubCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(8, 5, 8, 5)
        layout.setSpacing(2)

        pair_text = f"{item.zh}  /  {item.en}" if item.zh and item.en else (item.zh or item.en)
        pair_label = _wrap_label(QLabel(pair_text, card))
        pair_label.setObjectName("statusText")
        pair_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(pair_label)

        meta_parts: list[str] = []
        if item.source:
            meta_parts.append(item.source)
        if item.category:
            meta_parts.append(
                strings.PROMPT_REFS_ITEM_CATEGORY.format(category=category_display_label(item.category))
            )
        if item.entity_type:
            meta_parts.append(
                strings.PROMPT_REFS_ITEM_TYPE.format(entity_type=category_display_label(item.entity_type))
            )
        if item.trust_tier:
            meta_parts.append(
                strings.PROMPT_REFS_ITEM_TRUST.format(
                    trust_tier=strings.KNOWLEDGE_TRUST_TIER.get(item.trust_tier, item.trust_tier)
                )
            )
        if item.retrieval_channel:
            meta_parts.append(
                strings.PROMPT_REFS_ITEM_CHANNEL.format(
                    channel=strings.KNOWLEDGE_CHANNEL.get(item.retrieval_channel, item.retrieval_channel)
                )
            )
        calls_str = ", ".join(f"#{idx + 1}" for idx in item.call_indexes)
        meta_parts.append(strings.PROMPT_REFS_ITEM_META_CALLS.format(calls=calls_str))
        meta_label = _wrap_label(QLabel(" · ".join(meta_parts), card))
        meta_label.setObjectName("captionText")
        layout.addWidget(meta_label)

        if item.gloss:
            gloss_label = _wrap_label(QLabel(item.gloss, card))
            gloss_label.setObjectName("secondaryText")
            layout.addWidget(gloss_label)

        return card
