"""Read-only domain knowledge lookup panel (``knowledge-retrieval-v1``).

Implements the ADR 0025 lookup surface:
* Submits explicit user-triggered queries with fixed ``mode="lexical"``.
* Never auto-locks terms and never writes hits into manuscript files, local
  user glossaries, or translation memory.
* Renders Core ``v0.17.0`` flat hits, Core ``main`` K1 evidence fields
  (``source_provenance``, ``match_reason``, collapsible ``contexts`` and
  ``relations``), and Wave 1 abstention metadata (``abstained`` +
  ``decision_reason``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .. import knowledge, strings
from ..client_factory import Client, DirectClient
from ..errors import ERROR_CANCELLED, ClientError
from .components import (
    Banner,
    ChevronComboBox,
    FieldError,
    ProgressLine,
    mark_field_invalid,
)
from .error_presentation import (
    ACTION_ENTER_TOKEN,
    ACTION_OPEN_SETTINGS,
    ACTION_RETRY,
    SURFACE_FIELD,
    presentation_for,
)
from .icons import icon

_GLOSS_PREVIEW_SCALARS = 120

_CATEGORY_OPTIONS: tuple[tuple[str, str], ...] = (
    ("core_term", strings.CATEGORY_LABEL_CORE_TERM),
    ("resonator", strings.CATEGORY_LABEL_RESONATOR),
    ("weapon", strings.CATEGORY_LABEL_WEAPON),
    ("echo", strings.CATEGORY_LABEL_ECHO),
    ("skill", strings.CATEGORY_LABEL_SKILL),
    ("sonata_effect", strings.CATEGORY_LABEL_SONATA_EFFECT),
    ("location", strings.CATEGORY_LABEL_LOCATION),
    ("item", strings.CATEGORY_LABEL_ITEM),
    ("speaker", strings.CATEGORY_LABEL_SPEAKER),
)
_CATEGORY_LABELS = dict(_CATEGORY_OPTIONS)


def category_display_label(value: str) -> str:
    return _CATEGORY_LABELS.get(value, value)


def decision_reason_text(reason: str) -> str:
    return strings.KNOWLEDGE_DECISION_REASON.get(
        reason, strings.KNOWLEDGE_DECISION_REASON_UNKNOWN.format(reason=reason)
    )


def _short_revision(revision: str | None, *, fallback: str | None = None) -> str:
    if not revision:
        return strings.KNOWLEDGE_PROVENANCE_NOT_PROVIDED if fallback is None else fallback
    return revision if len(revision) <= 16 else f"{revision[:12]}…"


def _preview_gloss(text: str) -> tuple[str, bool]:
    if len(text) <= _GLOSS_PREVIEW_SCALARS:
        return text, False
    return text[:_GLOSS_PREVIEW_SCALARS] + "…", True


def _repolish(widget: QWidget) -> None:
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)


def _wrap_label(label: QLabel) -> QLabel:
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return label


class KnowledgeHitCard(QFrame):
    """One read-only knowledge hit card with collapsible K1 evidence."""

    copied = Signal(str)

    def __init__(self, hit: knowledge.KnowledgeHit, parent: QWidget | None = None, *, query: str = "") -> None:
        super().__init__(parent)
        self.hit = hit
        self.setObjectName("knowledgeHitCard")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)

        # Pair heading (zh / en)
        pair_text = f"{hit.zh}  /  {hit.en}" if hit.zh and hit.en else (hit.zh or hit.en)
        self.pair_label = _wrap_label(QLabel(pair_text, self))
        self.pair_label.setObjectName("findingTitle")
        self.pair_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.pair_label)

        # Badges row: trust_tier + explicit no-auto-lock badge
        badges = QHBoxLayout()
        badges.setContentsMargins(0, 0, 0, 0)
        badges.setSpacing(6)
        self.trust_badge = QLabel(
            strings.KNOWLEDGE_TRUST_TIER.get(hit.trust_tier, hit.trust_tier), self
        )
        self.trust_badge.setObjectName("knowledgeTrustBadge")
        self.trust_badge.setProperty("trustTier", hit.trust_tier)
        self.trust_badge.setTextFormat(Qt.TextFormat.PlainText)
        self.trust_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        _repolish(self.trust_badge)
        self.no_lock_badge = QLabel(strings.KNOWLEDGE_LOCK_NOTE, self)
        self.no_lock_badge.setObjectName("knowledgeNoLockBadge")
        self.no_lock_badge.setTextFormat(Qt.TextFormat.PlainText)
        self.no_lock_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        badges.addWidget(self.trust_badge, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        badges.addWidget(self.no_lock_badge, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        badges.addStretch(1)
        layout.addLayout(badges)

        # Metadata line: entity_type · retrieval_channel · score
        entity_label = category_display_label(hit.entity_type)
        channel_label = strings.KNOWLEDGE_CHANNEL.get(hit.retrieval_channel, hit.retrieval_channel)
        self.meta_label = _wrap_label(
            QLabel(
                strings.KNOWLEDGE_META_LINE.format(
                    entity_type=entity_label,
                    channel=channel_label,
                    score=f"{hit.score:.2f}",
                ),
                self,
            )
        )
        self.meta_label.setObjectName("secondaryText")
        layout.addWidget(self.meta_label)

        self.surface_label: QLabel | None = None
        if hit.source_surface:
            self.surface_label = _wrap_label(
                QLabel(strings.KNOWLEDGE_SURFACE_LINE.format(surface=hit.source_surface), self)
            )
            self.surface_label.setObjectName("captionText")
            layout.addWidget(self.surface_label)

        # Source location (source_file · source_id)
        self.source_label: QLabel | None = None
        location_parts = [part for part in (hit.source_file, hit.source_id) if part]
        if location_parts:
            location = " · ".join(location_parts)
            self.source_label = _wrap_label(
                QLabel(strings.KNOWLEDGE_SOURCE_LINE.format(location=location), self)
            )
            self.source_label.setObjectName("captionText")
            self.source_label.setToolTip(location)
            layout.addWidget(self.source_label)

        # Context gloss (with preview/expand toggle for long glosses)
        self.gloss_label: QLabel | None = None
        self.gloss_toggle: QPushButton | None = None
        self._gloss_full = hit.context_gloss
        self._gloss_preview = hit.context_gloss
        if hit.context_gloss:
            preview, clipped = _preview_gloss(hit.context_gloss)
            self._gloss_preview = preview
            gloss_box = QFrame(self)
            gloss_box.setObjectName("knowledgeSubCard")
            gloss_layout = QVBoxLayout(gloss_box)
            gloss_layout.setContentsMargins(8, 6, 8, 6)
            gloss_layout.setSpacing(4)
            gloss_heading = _wrap_label(QLabel(strings.KNOWLEDGE_GLOSS_HEADING, gloss_box))
            gloss_heading.setObjectName("captionText")
            self.gloss_label = _wrap_label(QLabel(preview, gloss_box))
            self.gloss_label.setObjectName("statusText")
            self.gloss_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            gloss_layout.addWidget(gloss_heading)
            gloss_layout.addWidget(self.gloss_label)
            if clipped:
                self.gloss_toggle = QPushButton(strings.KNOWLEDGE_GLOSS_SHOW, gloss_box)
                self.gloss_toggle.setObjectName("linkButton")
                self.gloss_toggle.setCheckable(True)
                self.gloss_toggle.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
                self.gloss_toggle.toggled.connect(self._on_gloss_toggled)
                gloss_layout.addWidget(self.gloss_toggle, 0, Qt.AlignmentFlag.AlignLeft)
            layout.addWidget(gloss_box)

        # Match reason block (K1)
        self.match_reason_frame: QFrame | None = None
        if hit.match_reason is not None:
            reason = hit.match_reason
            mr_frame = QFrame(self)
            mr_frame.setObjectName("knowledgeSubCard")
            mr_layout = QVBoxLayout(mr_frame)
            mr_layout.setContentsMargins(8, 6, 8, 6)
            mr_layout.setSpacing(3)
            mr_heading = _wrap_label(QLabel(strings.KNOWLEDGE_MATCH_REASON_HEADING, mr_frame))
            mr_heading.setObjectName("captionText")
            mr_layout.addWidget(mr_heading)
            evidence_text = strings.KNOWLEDGE_EVIDENCE_KIND.get(reason.evidence_kind, reason.evidence_kind)
            channels_text = strings.LIST_SEPARATOR.join(
                strings.KNOWLEDGE_CHANNEL.get(ch, ch) for ch in reason.channels
            )
            mr_summary = _wrap_label(
                QLabel(
                    strings.KNOWLEDGE_MATCH_REASON_SUMMARY.format(
                        evidence_kind=evidence_text,
                        channels=channels_text,
                    ),
                    mr_frame,
                )
            )
            mr_summary.setObjectName("secondaryText")
            mr_layout.addWidget(mr_summary)
            if reason.matched_spans:
                excerpts = dict.fromkeys(
                    query[span.start:span.end] for span in reason.matched_spans
                    if span.end <= len(query)
                )
                if excerpts:
                    matched = _wrap_label(QLabel(mr_frame))
                    matched.setObjectName("findingTitle")
                    matched.setText(strings.KNOWLEDGE_MATCH_TEXT.format(
                        text=strings.LIST_SEPARATOR.join(excerpts)
                    ))
                    mr_layout.addWidget(matched)
                spans_text = strings.LIST_SEPARATOR.join(
                    strings.KNOWLEDGE_MATCH_SPAN_ITEM.format(start=span.start, end=span.end)
                    for span in reason.matched_spans
                )
                positions = strings.KNOWLEDGE_MATCH_SPANS.format(spans=spans_text)
                if excerpts:
                    matched.setToolTip(positions)
                else:
                    spans_label = _wrap_label(QLabel(positions, mr_frame))
                    spans_label.setObjectName("captionText")
                    mr_layout.addWidget(spans_label)
            graph_text = (
                strings.KNOWLEDGE_MATCH_GRAPH_YES.format(
                    anchors=strings.LIST_SEPARATOR.join(reason.anchor_entity_ids)
                )
                if reason.graph_boosted
                else strings.KNOWLEDGE_MATCH_GRAPH_NO
            )
            graph_label = _wrap_label(QLabel(graph_text, mr_frame))
            graph_label.setObjectName("captionText")
            mr_layout.addWidget(graph_label)
            self.match_reason_frame = mr_frame
            layout.addWidget(mr_frame)

        # Collapsible contexts (K1)
        self.contexts_toggle: QPushButton | None = None
        self.contexts_body: QFrame | None = None
        if hit.contexts:
            self.contexts_toggle = QPushButton(
                strings.KNOWLEDGE_CONTEXTS_SHOW.format(n=len(hit.contexts)), self
            )
            self.contexts_toggle.setObjectName("linkButton")
            self.contexts_toggle.setCheckable(True)
            self.contexts_toggle.setIcon(icon("chevron-right"))
            self.contexts_toggle.setIconSize(QSize(14, 14))
            self.contexts_toggle.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
            self.contexts_body = QFrame(self)
            self.contexts_body.setObjectName("knowledgeSubCard")
            ctx_layout = QVBoxLayout(self.contexts_body)
            ctx_layout.setContentsMargins(8, 6, 8, 6)
            ctx_layout.setSpacing(6)
            for ctx in hit.contexts:
                header = strings.KNOWLEDGE_CONTEXT_HEADER.format(
                    kind=ctx.context_kind, file=ctx.source_file, key=ctx.text_key
                )
                if ctx.truncated:
                    header += f" · {strings.KNOWLEDGE_CONTEXTS_TRUNCATED}"
                header_label = _wrap_label(QLabel(header, self.contexts_body))
                header_label.setObjectName("captionText")
                ctx_layout.addWidget(header_label)
                if ctx.zh_text:
                    zh_label = _wrap_label(QLabel(ctx.zh_text, self.contexts_body))
                    zh_label.setObjectName("statusText")
                    zh_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                    ctx_layout.addWidget(zh_label)
                if ctx.en_text:
                    en_label = _wrap_label(QLabel(ctx.en_text, self.contexts_body))
                    en_label.setObjectName("secondaryText")
                    en_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                    ctx_layout.addWidget(en_label)
            self.contexts_body.hide()
            self.contexts_toggle.toggled.connect(self._on_contexts_toggled)
            layout.addWidget(self.contexts_toggle, 0, Qt.AlignmentFlag.AlignLeft)
            layout.addWidget(self.contexts_body)

        # Collapsible relations (K1)
        self.relations_toggle: QPushButton | None = None
        self.relations_body: QFrame | None = None
        if hit.relations:
            self.relations_toggle = QPushButton(
                strings.KNOWLEDGE_RELATIONS_SHOW.format(n=len(hit.relations)), self
            )
            self.relations_toggle.setObjectName("linkButton")
            self.relations_toggle.setCheckable(True)
            self.relations_toggle.setIcon(icon("chevron-right"))
            self.relations_toggle.setIconSize(QSize(14, 14))
            self.relations_toggle.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
            self.relations_body = QFrame(self)
            self.relations_body.setObjectName("knowledgeSubCard")
            rel_layout = QVBoxLayout(self.relations_body)
            rel_layout.setContentsMargins(8, 6, 8, 6)
            rel_layout.setSpacing(6)
            for rel in hit.relations:
                direction_label = strings.KNOWLEDGE_RELATION_DIRECTION.get(rel.direction, rel.direction)
                en_part = f" ({rel.related_en})" if rel.related_en else ""
                rel_line = strings.KNOWLEDGE_RELATION_HEADER.format(
                    direction=direction_label,
                    rel_type=rel.relation_type,
                    zh=rel.related_zh,
                    en_part=en_part,
                    entity_id=rel.related_entity_id,
                )
                rel_label = _wrap_label(QLabel(rel_line, self.relations_body))
                rel_label.setObjectName("statusText")
                rel_layout.addWidget(rel_label)
                ev_label = _wrap_label(
                    QLabel(
                        strings.KNOWLEDGE_RELATION_EVIDENCE.format(
                            file=rel.source_file, key=rel.evidence_key
                        ),
                        self.relations_body,
                    )
                )
                ev_label.setObjectName("captionText")
                rel_layout.addWidget(ev_label)
            self.relations_body.hide()
            self.relations_toggle.toggled.connect(self._on_relations_toggled)
            layout.addWidget(self.relations_toggle, 0, Qt.AlignmentFlag.AlignLeft)
            layout.addWidget(self.relations_body)

        # Read-only copy actions (never auto-locks or writes to local glossaries)
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 2, 0, 0)
        actions.setSpacing(6)
        self.copy_zh_button = QPushButton(strings.KNOWLEDGE_COPY_ZH, self)
        self.copy_en_button = QPushButton(strings.KNOWLEDGE_COPY_EN, self)
        self.copy_pair_button = QPushButton(strings.KNOWLEDGE_COPY_PAIR, self)
        for button, value in (
            (self.copy_zh_button, hit.zh),
            (self.copy_en_button, hit.en),
            (self.copy_pair_button, f"{hit.zh} ({hit.en})" if hit.zh and hit.en else (hit.zh or hit.en)),
        ):
            button.setObjectName("linkButton")
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            button.setEnabled(bool(value))
            button.clicked.connect(lambda _checked=False, text=value: self._copy(text))
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)

    def _on_gloss_toggled(self, expanded: bool) -> None:
        if self.gloss_label is not None:
            self.gloss_label.setText(self._gloss_full if expanded else self._gloss_preview)
        if self.gloss_toggle is not None:
            self.gloss_toggle.setText(strings.KNOWLEDGE_GLOSS_HIDE if expanded else strings.KNOWLEDGE_GLOSS_SHOW)

    def _on_contexts_toggled(self, expanded: bool) -> None:
        if self.contexts_body is not None:
            self.contexts_body.setVisible(expanded)
        if self.contexts_toggle is not None:
            n = len(self.hit.contexts)
            self.contexts_toggle.setText(
                strings.KNOWLEDGE_CONTEXTS_HIDE.format(n=n)
                if expanded
                else strings.KNOWLEDGE_CONTEXTS_SHOW.format(n=n)
            )
            self.contexts_toggle.setIcon(icon("chevron-down" if expanded else "chevron-right"))

    def _on_relations_toggled(self, expanded: bool) -> None:
        if self.relations_body is not None:
            self.relations_body.setVisible(expanded)
        if self.relations_toggle is not None:
            n = len(self.hit.relations)
            self.relations_toggle.setText(
                strings.KNOWLEDGE_RELATIONS_HIDE.format(n=n)
                if expanded
                else strings.KNOWLEDGE_RELATIONS_SHOW.format(n=n)
            )
            self.relations_toggle.setIcon(icon("chevron-down" if expanded else "chevron-right"))

    def _copy(self, text: str) -> None:
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None and text:
            clipboard.setText(text)
            self.copied.emit(text)


class KnowledgePanel(QFrame):
    """Collapsible read-only knowledge lookup panel for workbench and views."""

    def __init__(
        self,
        api_client: Client,
        parent: QWidget | None = None,
        *,
        compact: bool = True,
        collapsible: bool = True,
        expanded: bool = False,
        on_open_settings: object | None = None,
        on_enter_token: object | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("knowledgePanel")
        self._api_client = api_client
        self._compact = compact
        self._collapsible = collapsible
        self._on_open_settings = on_open_settings
        self._on_enter_token = on_enter_token
        self._capabilities: frozenset[str] | None = None
        self._task: asyncio.Task | None = None
        self._generation = 0
        self._idle = True
        self._last_response: knowledge.KnowledgeQueryResponse | None = None
        self.hit_cards: list[KnowledgeHitCard] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 8, 0, 8) if compact else outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(6)

        # Header row
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        self.toggle_button = QPushButton(self)
        self.toggle_button.setObjectName("commandButton")
        self.toggle_button.setCheckable(True)
        self.toggle_button.setFixedWidth(34)
        self.toggle_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.toggle_button.setAccessibleName(strings.KNOWLEDGE_PANEL_TITLE)
        self.toggle_button.setIconSize(QSize(16, 16))
        self.toggle_button.toggled.connect(self.set_expanded)
        if not collapsible:
            self.toggle_button.hide()
        self.title_label = QLabel(strings.KNOWLEDGE_PANEL_TITLE, self)
        self.title_label.setObjectName("sectionTitle")
        self.title_label.setWordWrap(True)
        self.title_label.setSizePolicy(
            QSizePolicy.Policy.Ignored if compact else QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Preferred if compact else QSizePolicy.Policy.Fixed,
        )
        self.lock_badge = QLabel(strings.KNOWLEDGE_LOCK_NOTE, self)
        self.lock_badge.setObjectName("knowledgeNoLockBadge")
        self.lock_badge.setTextFormat(Qt.TextFormat.PlainText)
        self.lock_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        header.addWidget(self.toggle_button, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.title_label, 1, Qt.AlignmentFlag.AlignVCenter)
        if not compact:
            header.addWidget(self.lock_badge, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        outer.addLayout(header)

        # Collapsible body
        self._body = QWidget(self)
        self._body.setObjectName("inspectorBody")
        body = QVBoxLayout(self._body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(6)

        if compact:
            self.lock_badge.setParent(self._body)
            self.lock_badge.setWordWrap(True)
            self.lock_badge.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            body.addWidget(self.lock_badge)

        self.subtitle_label = _wrap_label(QLabel(strings.KNOWLEDGE_PANEL_SUBTITLE, self._body))
        self.subtitle_label.setObjectName("secondaryText")
        body.addWidget(self.subtitle_label)

        self.capability_notice = _wrap_label(QLabel(strings.KNOWLEDGE_CAPABILITY_UNAVAILABLE, self._body))
        self.capability_notice.setObjectName("noticeText")
        self.capability_notice.hide()
        body.addWidget(self.capability_notice)

        # Query input
        query_label = QLabel(strings.KNOWLEDGE_QUERY_LABEL, self._body)
        query_label.setObjectName("captionText")
        self.query_edit = QLineEdit(self._body)
        self.query_edit.setObjectName("searchField")
        self.query_edit.setPlaceholderText(strings.KNOWLEDGE_QUERY_PLACEHOLDER)
        self.query_edit.setAccessibleName(strings.KNOWLEDGE_QUERY_LABEL)
        query_label.setBuddy(self.query_edit)
        self.query_edit.returnPressed.connect(self.submit_query)
        self.query_edit.textChanged.connect(self._on_query_changed)
        body.addWidget(query_label)
        body.addWidget(self.query_edit)

        # Controls row: top_k + category filter
        filters_row = QHBoxLayout()
        filters_row.setContentsMargins(0, 0, 0, 0)
        filters_row.setSpacing(6)
        topk_label = QLabel(strings.KNOWLEDGE_TOPK_LABEL, self._body)
        topk_label.setObjectName("captionText")
        self.top_k_combo = ChevronComboBox(self._body)
        self.top_k_combo.setAccessibleName(strings.KNOWLEDGE_TOPK_LABEL)
        self.top_k_combo.setToolTip(strings.KNOWLEDGE_TOPK_LABEL)
        for value in range(knowledge.TOP_K_MIN, knowledge.TOP_K_MAX + 1):
            self.top_k_combo.addItem(str(value), value)
        self.top_k_combo.setCurrentIndex(knowledge.DEFAULT_TOP_K - knowledge.TOP_K_MIN)
        topk_label.setBuddy(self.top_k_combo)

        cat_label = QLabel(strings.KNOWLEDGE_CATEGORY_LABEL, self._body)
        cat_label.setObjectName("captionText")
        self.category_combo = ChevronComboBox(self._body)
        self.category_combo.setAccessibleName(strings.KNOWLEDGE_CATEGORY_LABEL)
        self.category_combo.setToolTip(strings.KNOWLEDGE_CATEGORY_LABEL)
        self.category_combo.addItem(strings.KNOWLEDGE_CATEGORY_ALL, None)
        for key, text in _CATEGORY_OPTIONS:
            self.category_combo.addItem(text, key)
        self.category_combo.setSizeAdjustPolicy(
            ChevronComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.category_combo.setMinimumContentsLength(4)
        self.category_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        cat_label.setBuddy(self.category_combo)

        filters_row.addWidget(topk_label)
        filters_row.addWidget(self.top_k_combo)
        filters_row.addWidget(cat_label)
        filters_row.addWidget(self.category_combo, 1)
        body.addLayout(filters_row)

        # Submit & clear buttons
        buttons_row = QHBoxLayout()
        buttons_row.setContentsMargins(0, 0, 0, 0)
        buttons_row.setSpacing(6)
        self.submit_button = QPushButton(strings.KNOWLEDGE_SUBMIT_BUTTON, self._body)
        self.submit_button.setObjectName("primaryButton")
        self.submit_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.submit_button.clicked.connect(self.submit_query)
        self.clear_button = QPushButton(strings.KNOWLEDGE_CLEAR_BUTTON, self._body)
        self.clear_button.setObjectName("secondaryButton")
        self.clear_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.clear_button.clicked.connect(self.clear_query)
        buttons_row.addWidget(self.submit_button)
        buttons_row.addWidget(self.clear_button)
        buttons_row.addStretch(1)
        body.addLayout(buttons_row)

        self.field_error = FieldError(self._body)
        self.progress_line = ProgressLine(self._body)
        self.banner = Banner(self._body)
        body.addWidget(self.field_error)
        body.addWidget(self.progress_line)
        body.addWidget(self.banner)

        self.status_label = _wrap_label(QLabel(self._body))
        self.status_label.setObjectName("secondaryText")
        body.addWidget(self.status_label)

        # Abstention / no-hits status card
        self.abstain_card = QFrame(self._body)
        self.abstain_card.setObjectName("reviewStatus")
        self.abstain_card.setProperty("tone", "neutral")
        abstain_layout = QVBoxLayout(self.abstain_card)
        abstain_layout.setContentsMargins(10, 8, 10, 8)
        abstain_layout.setSpacing(4)
        self.abstain_title = _wrap_label(QLabel(self.abstain_card))
        self.abstain_title.setObjectName("statusText")
        self.abstain_reason = _wrap_label(QLabel(self.abstain_card))
        self.abstain_reason.setObjectName("secondaryText")
        abstain_layout.addWidget(self.abstain_title)
        abstain_layout.addWidget(self.abstain_reason)
        self.abstain_card.hide()
        body.addWidget(self.abstain_card)

        # Hit cards container
        self._hits_host = QWidget(self._body)
        self._hits_host.setObjectName("inspectorBody")
        self._hits_layout = QVBoxLayout(self._hits_host)
        self._hits_layout.setContentsMargins(0, 0, 0, 0)
        self._hits_layout.setSpacing(8)
        body.addWidget(self._hits_host)

        # Provenance & request ID summary card
        self.provenance_card = QFrame(self._body)
        self.provenance_card.setObjectName("knowledgeSubCard")
        prov_layout = QVBoxLayout(self.provenance_card)
        prov_layout.setContentsMargins(8, 6, 8, 6)
        prov_layout.setSpacing(3)
        prov_heading = _wrap_label(QLabel(strings.KNOWLEDGE_PROVENANCE_HEADING, self.provenance_card))
        prov_heading.setObjectName("captionText")
        self.provenance_rev_label = _wrap_label(QLabel(self.provenance_card))
        self.provenance_rev_label.setObjectName("monoLabel")
        self.provenance_detail_label = _wrap_label(QLabel(self.provenance_card))
        self.provenance_detail_label.setObjectName("captionText")
        self.request_id_label = _wrap_label(QLabel(self.provenance_card))
        self.request_id_label.setObjectName("monoLabel")
        self.request_id_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        prov_layout.addWidget(prov_heading)
        diagnostics = QPushButton(strings.TRANSLATE_DIAGNOSTICS, self.provenance_card)
        diagnostics.setObjectName("linkButton")
        diagnostics.setCheckable(True)
        prov_layout.addWidget(diagnostics, 0, Qt.AlignmentFlag.AlignLeft)
        for label in (self.provenance_rev_label, self.provenance_detail_label, self.request_id_label):
            label.hide()
            diagnostics.toggled.connect(label.setVisible)
        prov_layout.addWidget(self.provenance_rev_label)
        prov_layout.addWidget(self.provenance_detail_label)
        prov_layout.addWidget(self.request_id_label)
        self.provenance_card.hide()
        body.addWidget(self.provenance_card)

        outer.addWidget(self._body)
        if not collapsible:
            outer.addStretch(1)
        self.set_expanded(True if not collapsible else expanded)
        self._sync_controls()

    # -- public properties & state -----------------------------------------

    @property
    def last_response(self) -> knowledge.KnowledgeQueryResponse | None:
        return self._last_response

    def is_expanded(self) -> bool:
        return self._body.isVisibleTo(self)

    def set_expanded(self, expanded: bool) -> None:
        show = True if not self._collapsible else bool(expanded)
        self._body.setVisible(show)
        self.toggle_button.setIcon(icon("chevron-down" if show else "chevron-right"))
        self.toggle_button.setToolTip(
            strings.KNOWLEDGE_PANEL_COLLAPSE if show else strings.KNOWLEDGE_PANEL_EXPAND
        )
        if self.toggle_button.isChecked() != show:
            self.toggle_button.blockSignals(True)
            self.toggle_button.setChecked(show)
            self.toggle_button.blockSignals(False)

    def set_capabilities(self, capabilities: frozenset[str] | None) -> None:
        self._capabilities = capabilities
        self._sync_controls()

    def is_capability_unavailable(self) -> bool:
        return (
            self._capabilities is not None
            and knowledge.CAPABILITY_KNOWLEDGE_RETRIEVAL not in self._capabilities
        )

    def prefill(self, query: str, *, expand: bool = True, submit: bool = False) -> None:
        if expand:
            self.set_expanded(True)
        self.query_edit.setText(query.strip())
        self.query_edit.setFocus()
        if submit:
            self.submit_query()

    def selected_top_k(self) -> int:
        data = self.top_k_combo.currentData()
        return int(data) if isinstance(data, int) else knowledge.DEFAULT_TOP_K

    def selected_categories(self) -> tuple[str, ...] | None:
        data = self.category_combo.currentData()
        return (str(data),) if isinstance(data, str) and data else None

    # -- actions -----------------------------------------------------------

    def _on_query_changed(self) -> None:
        if self.field_error.is_showing():
            self.field_error.clear()
            mark_field_invalid(self.query_edit, False)

    def clear_query(self) -> None:
        self._cancel_in_flight()
        self._generation += 1
        self._task = None
        self.query_edit.clear()
        self.category_combo.setCurrentIndex(0)
        self.top_k_combo.setCurrentIndex(knowledge.DEFAULT_TOP_K - knowledge.TOP_K_MIN)
        self._clear_results(idle=True)
        self._sync_controls()

    def submit_query(self) -> None:
        if self._task is not None and not self._task.done():
            return
        if not self._api_client.is_configured or self.is_capability_unavailable():
            return
        raw = self.query_edit.text().strip()
        if not raw:
            self.field_error.show_error(strings.FIELD_ERROR_EMPTY_INPUT)
            mark_field_invalid(self.query_edit, True)
            self.query_edit.setFocus()
            return
        if len(raw) > knowledge.MAX_QUERY_SCALARS:
            self.field_error.show_error(
                strings.KNOWLEDGE_QUERY_TOO_LONG.format(max=knowledge.MAX_QUERY_SCALARS)
            )
            mark_field_invalid(self.query_edit, True)
            self.query_edit.setFocus()
            return
        self._generation += 1
        generation = self._generation
        top_k = self.selected_top_k()
        categories = self.selected_categories()
        self._clear_results()
        self.progress_line.start()
        self.status_label.setText(strings.KNOWLEDGE_LOADING)
        self.status_label.show()
        self._sync_controls(busy=True)
        self._task = asyncio.ensure_future(self._run_query(generation, raw, top_k, categories))

    async def _run_query(
        self,
        generation: int,
        query: str,
        top_k: int,
        categories: tuple[str, ...] | None,
    ) -> None:
        try:
            response = await self._api_client.query_knowledge(
                query, top_k=top_k, categories=categories
            )
        except ClientError as exc:
            if generation != self._generation or exc.code == ERROR_CANCELLED:
                return
            self.render_error(exc)
        except asyncio.CancelledError:
            return
        else:
            if generation == self._generation:
                self.render_response(response, query=query)
        finally:
            if generation == self._generation:
                self.progress_line.stop()
                self._task = None
                self._sync_controls(busy=False)

    # -- rendering ---------------------------------------------------------

    def render_response(self, response: knowledge.KnowledgeQueryResponse, *, query: str = "") -> None:
        self._clear_results()
        self._last_response = response
        self.banner.clear()
        self.field_error.clear()
        mark_field_invalid(self.query_edit, False)

        if response.abstained or not response.hits:
            self.status_label.hide()
            tone = "warn" if response.abstained else "neutral"
            self.abstain_card.setProperty("tone", tone)
            _repolish(self.abstain_card)
            self.abstain_title.setText(
                strings.KNOWLEDGE_ABSTAINED_TITLE if response.abstained else strings.KNOWLEDGE_NO_HITS_TITLE
            )
            self.abstain_reason.setText(decision_reason_text(response.decision_reason))
            self.abstain_card.show()
        else:
            self.abstain_card.hide()
            self.status_label.setText(strings.KNOWLEDGE_SUMMARY_HITS.format(n=len(response.hits)))
            self.status_label.show()
            for hit in response.hits:
                card = KnowledgeHitCard(hit, self._hits_host, query=query)
                card.copied.connect(lambda _text: self.status_label.setText(strings.STATUS_COPIED))
                self._hits_layout.addWidget(card)
                self.hit_cards.append(card)

        # Provenance & request id
        self.provenance_rev_label.setText(
            strings.KNOWLEDGE_PROVENANCE_KNOWLEDGE_REV.format(
                rev=_short_revision(response.knowledge_revision)
            )
        )
        self.provenance_rev_label.setToolTip(response.knowledge_revision)
        if response.source_provenance is None:
            self.provenance_detail_label.setText(strings.KNOWLEDGE_PROVENANCE_LEGACY_NOTE)
        else:
            prov = response.source_provenance
            none_text = strings.KNOWLEDGE_PROVENANCE_NOT_PROVIDED
            self.provenance_detail_label.setText(
                strings.KNOWLEDGE_PROVENANCE_DETAILS.format(
                    game=prov.source_game_version or none_text,
                    commit=_short_revision(prov.source_commit),
                    terms_rev=_short_revision(prov.terms_db_revision),
                )
            )
            self.provenance_detail_label.setToolTip(prov.terms_db_revision)
        self.request_id_label.setText(
            strings.REQUEST_ID_LABEL.format(request_id=response.request_id)
        )
        self.provenance_card.show()

    def render_error(self, exc: ClientError) -> None:
        self._clear_results()
        presentation = presentation_for(exc.code)
        if presentation.surface == SURFACE_FIELD:
            self.field_error.show_error(presentation.message)
            mark_field_invalid(self.query_edit, True)
            self.query_edit.setFocus()
            self.status_label.setText(strings.STATUS_BAR_LAST_REQUEST_FAILED)
            self.status_label.show()
            return
        actions: list[tuple[str, Callable[[], None]]] = []
        if presentation.action == ACTION_RETRY and presentation.action_label:
            actions.append((presentation.action_label, self.submit_query))
        elif (
            presentation.action == ACTION_ENTER_TOKEN
            and presentation.action_label
            and callable(self._on_enter_token)
        ):
            actions.append((presentation.action_label, self._on_enter_token))
        elif (
            presentation.action == ACTION_OPEN_SETTINGS
            and presentation.action_label
            and callable(self._on_open_settings)
        ):
            actions.append((presentation.action_label, self._on_open_settings))
        self.banner.show_message(
            presentation.message,
            presentation.severity,
            actions=actions,
            request_id=exc.request_id,
        )
        self.status_label.setText(strings.STATUS_BAR_LAST_REQUEST_FAILED)
        self.status_label.show()

    def cancel_background_work(self) -> None:
        """Stop any in-flight knowledge query (window close or reset)."""
        self._generation += 1
        self._cancel_in_flight()
        self._task = None

    def set_api_client(self, api_client: Client) -> None:
        """Replace the active client during a direct/remote hot switch."""
        self._api_client = api_client
        self._sync_controls()

    def reset_for_endpoint_change(self) -> None:
        self.cancel_background_work()
        self._capabilities = None
        self.progress_line.stop()
        self._clear_results(idle=True)
        self._sync_controls()

    # -- internals ---------------------------------------------------------

    def _cancel_in_flight(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()

    def _clear_results(self, *, idle: bool = False) -> None:
        self._idle = idle
        self._last_response = None
        self.banner.clear()
        self.field_error.clear()
        mark_field_invalid(self.query_edit, False)
        self.abstain_card.hide()
        self.provenance_card.hide()
        self.hit_cards.clear()
        while self._hits_layout.count():
            item = self._hits_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _sync_controls(self, *, busy: bool = False) -> None:
        configured = self._api_client.is_configured
        unavailable = self.is_capability_unavailable()
        if configured:
            status = strings.KNOWLEDGE_EMPTY_IDLE
            tooltip = strings.KNOWLEDGE_CAPABILITY_UNAVAILABLE if unavailable else ""
        elif isinstance(self._api_client, DirectClient):
            status = tooltip = strings.KNOWLEDGE_EMPTY_LOCAL_DICTIONARY
        else:
            status = strings.KNOWLEDGE_EMPTY_UNCONFIGURED
            tooltip = strings.TOOLTIP_NEEDS_ENDPOINT
        if self._idle:
            self.status_label.setText(status)
            self.status_label.show()
        self.capability_notice.setVisible(unavailable)
        can_interact = configured and not unavailable and not busy
        self.query_edit.setEnabled(can_interact)
        self.top_k_combo.setEnabled(can_interact)
        self.category_combo.setEnabled(can_interact)
        self.submit_button.setEnabled(can_interact)
        self.submit_button.setText(
            strings.KNOWLEDGE_SUBMIT_LOADING if busy else strings.KNOWLEDGE_SUBMIT_BUTTON
        )
        self.submit_button.setToolTip(tooltip)
        self.clear_button.setEnabled(not busy)
