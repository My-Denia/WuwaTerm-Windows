"""Modular right-inspector sub-track widgets and compact Fluent controls.

Splits the inspector's four visual areas out of ``manuscript_view.py``:
* :class:`LayersCardWidget` — quick deterministic format/number checks and style toggle
* :class:`TermsTrackWidget` — term consistency groups, ordered findings, ambiguous names, detail & replace
* :class:`SemanticTrackWidget` — semantic suspicion review, accept/adjust/ignore controls
* :class:`SegmentsTrackWidget` — paragraph pairing list, completion marks, choices, single-segment translation
"""
from __future__ import annotations

from collections.abc import Callable, Collection

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QStylePainter,
    QVBoxLayout,
    QWidget,
)

from .. import consistency_lqa as clqa
from .. import strings
from .. import structured_formats as sf
from . import review_states
from .components import ChevronComboBox, set_dynamic_property
from .icons import icon
from .review_models import ModelListView, ReviewRow
from .term_report_view import TERM_FILTER_LABELS


class _ElidingButton(QPushButton):
    """A button that elides when narrower than its text so it never widens the inspector."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        policy = self.sizePolicy()
        policy.setHorizontalPolicy(QSizePolicy.Policy.Preferred)
        self.setSizePolicy(policy)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        hint = super().minimumSizeHint()
        metrics = self.fontMetrics()
        icon_w = self.iconSize().width() + 6 if not self.icon().isNull() else 0
        least = icon_w + metrics.horizontalAdvance(self.text()[:1] + "…") + 26
        return QSize(min(hint.width(), least), hint.height())

    def paintEvent(self, event) -> None:  # noqa: N802
        if self.width() >= self.sizeHint().width():
            super().paintEvent(event)
            return
        option = QStyleOptionButton()
        self.initStyleOption(option)
        contents = self.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, option, self)
        room = contents.width() - (option.iconSize.width() + 6 if not option.icon.isNull() else 0)
        lines = option.text.split("\n")
        elided = "\n".join(
            option.fontMetrics.elidedText(line, Qt.TextElideMode.ElideRight, max(0, room)) for line in lines
        )
        if elided == option.text:
            super().paintEvent(event)
            return
        option.text = elided
        QStylePainter(self).drawControl(QStyle.ControlElement.CE_PushButton, option)


class _ElidedDocumentLabel(QLabel):
    """Keep long filenames inside the command bar and available to readers."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = ""

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        self.setToolTip(text)
        self.setAccessibleName(text)
        self._update_elision()

    def _update_elision(self) -> None:
        self.setText(
            self.fontMetrics().elidedText(
                self._full_text, Qt.TextElideMode.ElideMiddle, max(0, self.contentsRect().width())
            )
        )

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_elision()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange) and hasattr(self, "_full_text"):
            self._update_elision()


class LayersCardWidget(QFrame):
    """Quick deterministic format/number check card and semantic overview."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("reviewStatus")
        self.setProperty("tone", "neutral")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        self.layers_title = QLabel(strings.MANUSCRIPT_LAYERS_TITLE, self)
        self.layers_title.setObjectName("sectionTitle")
        layout.addWidget(self.layers_title)

        self.l1_title = QLabel(strings.MANUSCRIPT_L1_TITLE, self)
        self.l1_title.setObjectName("statusText")
        self.l1_title.setWordWrap(True)
        self.l1_title.setToolTip(strings.MANUSCRIPT_L1_NOTE_DETAIL)
        layout.addWidget(self.l1_title)

        self.l1_note = QLabel(strings.MANUSCRIPT_L1_NOTE, self)
        self.l1_note.setObjectName("secondaryText")
        self.l1_note.setWordWrap(True)
        self.l1_note.setToolTip(strings.MANUSCRIPT_L1_NOTE_DETAIL)
        layout.addWidget(self.l1_note)

        self.l1_run_button = _ElidingButton(strings.MANUSCRIPT_L1_RUN.format(count=0), self)
        self.l1_run_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.l1_run_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.l1_run_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.l1_status = QLabel(strings.MANUSCRIPT_L1_NOT_RUN, self)
        self.l1_status.setObjectName("secondaryText")
        self.l1_status.setTextFormat(Qt.TextFormat.PlainText)
        self.l1_status.setWordWrap(True)
        layout.addWidget(self.l1_status)

        self.l1_list = ModelListView(self, fit_rows=3)
        self.l1_list.setMinimumHeight(52)
        self.l1_list.setAccessibleName(strings.MANUSCRIPT_L1_LIST)
        self.l1_list.hide()
        layout.addWidget(self.l1_list)

        self.l2_overview = QLabel(self)
        self.l2_overview.setObjectName("secondaryText")
        self.l2_overview.setTextFormat(Qt.TextFormat.PlainText)
        self.l2_overview.setWordWrap(True)
        self.l2_overview.hide()
        layout.addWidget(self.l2_overview)

        self.consistency_overview = QLabel(strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_NONE, self)
        self.consistency_overview.setObjectName("secondaryText")
        self.consistency_overview.setTextFormat(Qt.TextFormat.PlainText)
        self.consistency_overview.setWordWrap(True)
        layout.addWidget(self.consistency_overview)


class TermsTrackWidget(QWidget):
    """Term review sub-track: grouped/ordered ModelListViews, ambiguous names, details & replace."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        promote_label: str = "",
        promote_tooltip: str = "",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("inspectorBody")
        term_details = QVBoxLayout(self)
        term_details.setContentsMargins(0, 0, 0, 0)
        term_details.setSpacing(8)

        self.terms_note = QLabel(strings.MANUSCRIPT_TERMS_NOTE, self)
        self.terms_note.setObjectName("secondaryText")
        self.terms_note.setWordWrap(True)
        term_details.addWidget(self.terms_note)

        self.term_toolbar = QWidget(self)
        self.term_toolbar.setObjectName("inspectorBody")
        term_bar = QHBoxLayout(self.term_toolbar)
        term_bar.setContentsMargins(0, 0, 0, 0)
        term_bar.setSpacing(6)
        self.term_view_combo = ChevronComboBox(self.term_toolbar)
        self.term_view_combo.addItem(strings.MANUSCRIPT_TERM_VIEW_GROUPED, "grouped")
        self.term_view_combo.addItem(strings.MANUSCRIPT_TERM_VIEW_ORDER, "order")
        self.term_view_combo.setAccessibleName(strings.MANUSCRIPT_TERM_VIEW_LABEL)
        self.term_view_combo.setToolTip(strings.MANUSCRIPT_TERM_VIEW_LABEL)
        self.term_view_combo.setSizeAdjustPolicy(ChevronComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.term_view_combo.setMinimumContentsLength(5)
        self.term_view_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

        self.term_filter_combo = ChevronComboBox(self.term_toolbar)
        for key, label_text in TERM_FILTER_LABELS.items():
            self.term_filter_combo.addItem(label_text, key)
        self.term_filter_combo.setAccessibleName(strings.MANUSCRIPT_TERM_FILTER_LABEL)
        self.term_filter_combo.setToolTip(strings.MANUSCRIPT_TERM_FILTER_LABEL)
        self.term_filter_combo.setSizeAdjustPolicy(ChevronComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.term_filter_combo.setMinimumContentsLength(3)
        self.term_filter_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        term_bar.addWidget(self.term_view_combo, 1)
        term_bar.addWidget(self.term_filter_combo, 1)
        self.term_toolbar.hide()
        term_details.addWidget(self.term_toolbar)

        self.term_groups = ModelListView(self)
        self.term_groups.setMinimumHeight(140)
        self.term_groups.setMaximumHeight(175)
        self.term_groups.setAccessibleName(strings.MANUSCRIPT_INSPECTOR_TITLE)
        self.term_groups.hide()
        term_details.addWidget(self.term_groups)

        self.findings = ModelListView(self)
        self.findings.setMinimumHeight(76)
        self.findings.setMaximumHeight(220)
        self.findings.setAccessibleName(strings.MANUSCRIPT_INSPECTOR_TITLE)
        term_details.addWidget(self.findings)

        self.ambiguous_toggle = _ElidingButton(parent=self)
        self.ambiguous_toggle.setObjectName("commandButton")
        self.ambiguous_toggle.setCheckable(True)
        self.ambiguous_toggle.setIconSize(QSize(16, 16))
        self.ambiguous_toggle.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.ambiguous_toggle.hide()
        term_details.addWidget(self.ambiguous_toggle, 0, Qt.AlignmentFlag.AlignLeft)

        self.ambiguous_area = QWidget(self)
        self.ambiguous_area.setObjectName("inspectorBody")
        ambiguous = QVBoxLayout(self.ambiguous_area)
        ambiguous.setContentsMargins(0, 0, 0, 0)
        ambiguous.setSpacing(6)
        self.ambiguous_note = QLabel(strings.MANUSCRIPT_AMBIGUOUS_NOTE, self.ambiguous_area)
        self.ambiguous_note.setObjectName("secondaryText")
        self.ambiguous_note.setWordWrap(True)
        ambiguous.addWidget(self.ambiguous_note)

        self.ambiguous_list = ModelListView(self.ambiguous_area, fit_rows=3)
        self.ambiguous_list.setMinimumHeight(52)
        self.ambiguous_list.setAccessibleName(strings.MANUSCRIPT_AMBIGUOUS_LIST)
        ambiguous.addWidget(self.ambiguous_list)

        self.ambiguous_actions = QWidget(self.ambiguous_area)
        self.ambiguous_actions.setObjectName("inspectorBody")
        actions = QVBoxLayout(self.ambiguous_actions)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(6)
        self.ambiguous_combo = ChevronComboBox(self.ambiguous_actions)
        self.ambiguous_combo.setAccessibleName(strings.MANUSCRIPT_AMBIGUOUS_CANDIDATE)
        self.ambiguous_combo.setSizeAdjustPolicy(ChevronComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.ambiguous_combo.setMinimumContentsLength(8)
        self.ambiguous_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        actions.addWidget(self.ambiguous_combo)
        self.ambiguous_adopt_button = _ElidingButton(strings.MANUSCRIPT_AMBIGUOUS_ADOPT_BUTTON, self.ambiguous_actions)
        self.ambiguous_ignore_button = _ElidingButton(strings.MANUSCRIPT_AMBIGUOUS_IGNORE, self.ambiguous_actions)
        for button in (self.ambiguous_adopt_button, self.ambiguous_ignore_button):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
            actions.addWidget(button, 0, Qt.AlignmentFlag.AlignLeft)
        ambiguous.addWidget(self.ambiguous_actions)

        self.ambiguous_state = QLabel(self.ambiguous_area)
        self.ambiguous_state.setObjectName("secondaryText")
        self.ambiguous_state.setTextFormat(Qt.TextFormat.PlainText)
        self.ambiguous_state.setWordWrap(True)
        ambiguous.addWidget(self.ambiguous_state)
        self.ambiguous_area.hide()
        term_details.addWidget(self.ambiguous_area)

        summary = QHBoxLayout()
        pair = QVBoxLayout()
        self.finding_title = QLabel(strings.MANUSCRIPT_FINDING_PROMPT, self)
        self.finding_title.setObjectName("findingTitle")
        self.finding_title.setWordWrap(True)
        pair.addWidget(self.finding_title)
        self.inspector_hint = QLabel(self)
        self.inspector_hint.setObjectName("secondaryText")
        self.inspector_hint.setWordWrap(True)
        pair.addWidget(self.inspector_hint)
        self.inspector_connect_button = QPushButton(strings.SETUP_CARD_CONNECT_BUTTON, self)
        self.inspector_connect_button.setObjectName("linkButton")
        self.inspector_connect_button.setVisible(False)
        pair.addWidget(self.inspector_connect_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.finding_pair = QLabel(self)
        self.finding_pair.setObjectName("findingPair")
        self.finding_pair.setTextFormat(Qt.TextFormat.PlainText)
        self.finding_pair.setWordWrap(True)
        summary.addLayout(pair, 1)
        self.finding_verdict = QLabel(self)
        self.finding_verdict.setObjectName("findingVerdict")
        self.finding_verdict.setWordWrap(True)
        summary.addWidget(self.finding_verdict, 0, Qt.AlignmentFlag.AlignTop)
        term_details.addLayout(summary)
        term_details.addWidget(self.finding_pair)

        self.finding_reason = QLabel(self)
        self.finding_reason.setObjectName("secondaryText")
        self.finding_reason.setTextFormat(Qt.TextFormat.PlainText)
        self.finding_reason.setWordWrap(True)
        self.finding_reason.hide()
        term_details.addWidget(self.finding_reason)

        self.finding_rule = QLabel(self)
        self.finding_rule.setObjectName("secondaryText")
        self.finding_rule.setWordWrap(True)
        self.finding_positions = QLabel(self)
        self.finding_positions.setObjectName("secondaryText")
        self.finding_positions.setWordWrap(True)
        self.candidates_label = QLabel(self)
        self.candidates_label.setWordWrap(True)
        term_details.addWidget(self.candidates_label)

        self.choice_area = QWidget(self)
        self.choice_area.setObjectName("inspectorBody")
        choice_layout = QVBoxLayout(self.choice_area)
        choice_layout.setContentsMargins(0, 0, 0, 0)
        choice_layout.setSpacing(6)
        choice_label = QLabel(strings.MANUSCRIPT_TERM_CHOICE_LABEL, self.choice_area)
        self.choice_combo = ChevronComboBox(self.choice_area)
        self.choice_combo.setAccessibleName(strings.MANUSCRIPT_TERM_CHOICE_LABEL)
        self.choice_combo.setSizeAdjustPolicy(ChevronComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.choice_combo.setMinimumContentsLength(8)
        self.choice_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        choice_label.setBuddy(self.choice_combo)
        self.choice_button = _ElidingButton(strings.MANUSCRIPT_TERM_CHOICE_RECORD, self.choice_area)
        self.unchoice_button = _ElidingButton(strings.MANUSCRIPT_TERM_CHOICE_REMOVE, self.choice_area)
        choice_buttons = QHBoxLayout()
        choice_buttons.setSpacing(6)
        for button in (self.choice_button, self.unchoice_button):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
            choice_buttons.addWidget(button)
        choice_buttons.addStretch(1)
        self.choice_state = QLabel(self.choice_area)
        self.choice_state.setObjectName("secondaryText")
        self.choice_state.setTextFormat(Qt.TextFormat.PlainText)
        self.choice_state.setWordWrap(True)
        choice_layout.addWidget(choice_label)
        choice_layout.addWidget(self.choice_combo)
        choice_layout.addLayout(choice_buttons)
        choice_layout.addWidget(self.choice_state)
        self.choice_area.hide()
        term_details.addWidget(self.choice_area)

        self.lookup_button = _ElidingButton(strings.NAV_ITEM_TERMS, self)
        self.lookup_button.setIcon(icon("external-link"))
        self.lookup_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.replace_toggle = _ElidingButton(strings.MANUSCRIPT_REPLACE, self)
        self.replace_toggle.setCheckable(True)
        self.replace_toggle.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        term_actions = QHBoxLayout()
        term_actions.setSpacing(6)
        term_actions.addWidget(self.replace_toggle)
        term_actions.addWidget(self.lookup_button)
        term_actions.addStretch(1)
        term_details.addLayout(term_actions)

        self.promote_term_button = _ElidingButton(promote_label, self)
        self.promote_term_button.setToolTip(promote_tooltip)
        self.promote_term_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.promote_term_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        term_details.addWidget(self.promote_term_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.manual_edit_label = QLabel(strings.MANUSCRIPT_MANUAL_EDIT, self)
        self.manual_edit_label.setWordWrap(True)
        term_details.addWidget(self.manual_edit_label)

        self.replacement_area = QWidget(self)
        self.replacement_area.setObjectName("inspectorBody")
        replacement = QVBoxLayout(self.replacement_area)
        replacement.setContentsMargins(0, 0, 0, 0)
        replacement_label = QLabel(strings.MANUSCRIPT_REPLACEMENT, self.replacement_area)
        self.replacement_edit = QLineEdit(self.replacement_area)
        self.replacement_edit.setPlaceholderText(strings.MANUSCRIPT_REPLACEMENT_HINT)
        replacement_label.setBuddy(self.replacement_edit)
        self.replace_button = QPushButton(strings.MANUSCRIPT_REPLACE, self.replacement_area)
        replacement.addWidget(replacement_label)
        replacement.addWidget(self.replacement_edit)
        replacement.addWidget(self.replace_button)
        self.replace_toggle.toggled.connect(self.replacement_area.setVisible)
        term_details.addWidget(self.replacement_area)
        term_details.addStretch(1)


class SemanticTrackWidget(QWidget):
    """Semantic suspicion review sub-track with accept/adjust/ignore workflow."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        promote_label: str = "",
        promote_tooltip: str = "",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("inspectorBody")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        notice = QHBoxLayout()
        self.semantic_badge = QLabel(strings.MANUSCRIPT_SEMANTIC_EXPERIMENTAL, self)
        self.semantic_badge.setObjectName("experimentalBadge")
        self.semantic_badge.setToolTip(strings.MANUSCRIPT_SEMANTIC_EXPERIMENTAL_NOTE)
        notice.addWidget(self.semantic_badge)
        self.semantic_note = QLabel(strings.MANUSCRIPT_SEMANTIC_NOTE, self)
        self.semantic_note.setObjectName("secondaryText")
        self.semantic_note.setWordWrap(True)
        notice.addWidget(self.semantic_note, 1)
        layout.addLayout(notice)

        self.l2_note = QLabel(strings.MANUSCRIPT_L2_NOTE, self)
        self.l2_note.setObjectName("secondaryText")
        self.l2_note.setWordWrap(True)
        self.l2_note.hide()
        layout.addWidget(self.l2_note)

        self.l2_covered = QLabel(self)
        self.l2_covered.setObjectName("secondaryText")
        self.l2_covered.setWordWrap(True)
        self.l2_covered.hide()
        layout.addWidget(self.l2_covered)

        self.semantic_progress = QLabel(strings.MANUSCRIPT_SEMANTIC_NOT_RUN, self)
        self.semantic_progress.setObjectName("statusText")
        self.semantic_progress.setWordWrap(True)

        heading = QHBoxLayout()
        self.issue_title = QLabel(strings.MANUSCRIPT_SEMANTIC_PROMPT, self)
        self.issue_title.setObjectName("findingTitle")
        self.issue_title.setTextFormat(Qt.TextFormat.PlainText)
        self.issue_title.setWordWrap(True)
        heading.addWidget(self.issue_title, 1)
        self.issue_state = QLabel(self)
        self.issue_state.setObjectName("findingVerdict")
        self.issue_state.setProperty("reviewState", review_states.UNEVALUATED)
        heading.addWidget(self.issue_state, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(heading)

        self.issue_confidence = QLabel(self)
        self.issue_confidence.setObjectName("secondaryText")
        self.issue_confidence.setToolTip(strings.MANUSCRIPT_CONFIDENCE_NOTE)
        self.issue_excerpts = QLabel(self)
        self.issue_excerpts.setObjectName("findingPair")
        self.issue_rationale = QLabel(self)
        self.issue_suggestion = QLabel(self)
        self.issue_suggestion.setObjectName("suggestionText")
        self.issue_term_effect = QLabel(self)
        self.issue_term_effect.setObjectName("secondaryText")
        self.issue_repair_preview = QLabel(self)
        self.issue_repair_preview.setObjectName("noticeText")
        self.issue_repair_preview.hide()
        self.issue_notice = QLabel(self)
        self.issue_notice.setObjectName("noticeText")
        for label in (
            self.issue_confidence,
            self.issue_excerpts,
            self.issue_rationale,
            self.issue_suggestion,
            self.issue_term_effect,
            self.issue_repair_preview,
            self.issue_notice,
        ):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            layout.addWidget(label)

        self.issue_alternative_button = QPushButton(self)
        self.issue_alternative_button.setObjectName("linkButton")
        self.issue_alternative_button.setCheckable(True)
        self.issue_alternative_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.issue_alternative_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.repair_preview_button = _ElidingButton(strings.MANUSCRIPT_REPAIR_PREVIEW, self)
        self.repair_preview_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.repair_preview_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.repair_preview_button.hide()
        layout.addWidget(self.repair_preview_button, 0, Qt.AlignmentFlag.AlignLeft)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.accept_button = _ElidingButton(strings.MANUSCRIPT_ACCEPT, self)
        self.accept_button.setObjectName("primaryButton")
        self.accept_button.setToolTip(f"{strings.MANUSCRIPT_ACCEPT}（Ctrl+Enter）")
        self.adjust_button = _ElidingButton(strings.MANUSCRIPT_ADJUST, self)
        self.adjust_button.setToolTip(f"{strings.MANUSCRIPT_ADJUST}（Ctrl+Shift+E）")
        self.ignore_button = _ElidingButton(strings.MANUSCRIPT_IGNORE, self)
        self.ignore_button.setToolTip(f"{strings.MANUSCRIPT_IGNORE}（Ctrl+Shift+I）")
        for button in (self.accept_button, self.adjust_button, self.ignore_button):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)

        self.semantic_promote_button = _ElidingButton(promote_label, self)
        self.semantic_promote_button.setToolTip(promote_tooltip)
        self.semantic_promote_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.semantic_promote_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.semantic_promote_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.adjust_area = QWidget(self)
        self.adjust_area.setObjectName("inspectorBody")
        adjust = QVBoxLayout(self.adjust_area)
        adjust.setContentsMargins(0, 0, 0, 0)
        adjust_label = QLabel(strings.MANUSCRIPT_ADJUST_LABEL, self.adjust_area)
        self.adjust_edit = QPlainTextEdit(self.adjust_area)
        self.adjust_edit.setMaximumHeight(90)
        self.adjust_edit.setAccessibleName(strings.MANUSCRIPT_ADJUST_LABEL)
        adjust_label.setBuddy(self.adjust_edit)
        self.adjust_apply_button = QPushButton(strings.MANUSCRIPT_ADJUST_APPLY, self.adjust_area)
        adjust.addWidget(adjust_label)
        adjust.addWidget(self.adjust_edit)
        adjust.addWidget(self.adjust_apply_button)
        self.adjust_area.hide()
        layout.addWidget(self.adjust_area)

        self.semantic_list = ModelListView(self)
        self.semantic_list.setMinimumHeight(76)
        self.semantic_list.setMaximumHeight(180)
        self.semantic_list.setAccessibleName(strings.MANUSCRIPT_TRACK_SEMANTIC.format(count="").strip())
        layout.addWidget(self.semantic_list)

        self.low_toggle = _ElidingButton(parent=self)
        self.low_toggle.setObjectName("commandButton")
        self.low_toggle.setCheckable(True)
        self.low_toggle.setIconSize(QSize(16, 16))
        self.low_toggle.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.low_toggle.hide()
        layout.addWidget(self.low_toggle, 0, Qt.AlignmentFlag.AlignLeft)

        self.handled_toggle = _ElidingButton(parent=self)
        self.handled_toggle.setObjectName("commandButton")
        self.handled_toggle.setCheckable(True)
        self.handled_toggle.setChecked(False)
        self.handled_toggle.setIconSize(QSize(16, 16))
        self.handled_toggle.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.handled_toggle.hide()
        layout.addWidget(self.handled_toggle, 0, Qt.AlignmentFlag.AlignLeft)

        self.shortcuts_label = QLabel(strings.MANUSCRIPT_SHORTCUTS, self)
        self.shortcuts_label.setObjectName("captionText")
        self.shortcuts_label.setWordWrap(True)
        layout.addWidget(self.shortcuts_label)
        layout.addStretch(1)


class SegmentsTrackWidget(QWidget):
    """Paragraph pairing & segment progress sub-track."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("inspectorBody")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self.segments_note = QLabel(strings.MANUSCRIPT_SEGMENTS_NOTE, self)
        self.segments_note.setObjectName("secondaryText")
        self.segments_note.setWordWrap(True)
        layout.addWidget(self.segments_note)

        self.segment_list = ModelListView(self)
        self.segment_list.setMinimumHeight(76)
        self.segment_list.setMaximumHeight(220)
        self.segment_list.setAccessibleName(strings.MANUSCRIPT_TRACK_SEGMENTS.format(count="").strip())
        layout.addWidget(self.segment_list)

        self.segment_hint = QLabel(self)
        self.segment_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.segment_hint.setWordWrap(True)
        layout.addWidget(self.segment_hint)

        segment_actions = QHBoxLayout()
        segment_actions.setSpacing(6)
        self.finish_button = _ElidingButton(strings.MANUSCRIPT_SEGMENT_FINISH, self)
        self.next_pending_button = _ElidingButton(strings.MANUSCRIPT_NEXT_PENDING, self)
        for button in (self.finish_button, self.next_pending_button):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
            segment_actions.addWidget(button)
        segment_actions.addStretch(1)
        layout.addLayout(segment_actions)

        self.segment_choices = ModelListView(self)
        self.segment_choices.setMaximumHeight(120)
        self.segment_choices.setAccessibleName(strings.MANUSCRIPT_SEGMENT_CHOICES)
        layout.addWidget(self.segment_choices)

        choice_actions = QHBoxLayout()
        choice_actions.setSpacing(6)
        self.segment_choice_action = _ElidingButton(strings.MANUSCRIPT_TERM_CHOICE_RECONFIRM, self)
        self.segment_choice_remove = _ElidingButton(strings.MANUSCRIPT_TERM_CHOICE_REMOVE, self)
        for button in (self.segment_choice_action, self.segment_choice_remove):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
            choice_actions.addWidget(button)
        choice_actions.addStretch(1)
        layout.addLayout(choice_actions)

        self.translate_segment_button = _ElidingButton(strings.MANUSCRIPT_TRANSLATE_SEGMENT, self)
        self.translate_segment_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.translate_segment_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.translate_segment_button)
        layout.addStretch(1)


_CONSISTENCY_ISSUES_SHOWN = 40
_CONSISTENCY_SEGMENTS_SHOWN = 6
_CONSISTENCY_JUMPS_SHOWN = 6
_CONSISTENCY_JUMPS_PER_ROW = 3


class ConsistencyLqaCard(QFrame):
    """Pure client-side 0-LLM cross-segment consistency LQA card with single-step unify."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("reviewStatus")
        self.setProperty("tone", "neutral")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        self.title_label = QLabel(self)
        self.title_label.setObjectName("sectionTitle")
        self.title_label.setWordWrap(True)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.title_label)

        self.note_label = QLabel(strings.MANUSCRIPT_CONSISTENCY_NOTE, self)
        self.note_label.setObjectName("secondaryText")
        self.note_label.setWordWrap(True)
        self.note_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.note_label)

        self.feedback_label = QLabel(self)
        self.feedback_label.setObjectName("noticeText")
        self.feedback_label.setTextFormat(Qt.TextFormat.PlainText)
        self.feedback_label.setWordWrap(True)
        self.feedback_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.feedback_label.hide()
        layout.addWidget(self.feedback_label)

        self.review_changed_host = QWidget(self)
        self.review_changed_host.setObjectName("consistencyReviewBar")
        review_changed_row = QHBoxLayout(self.review_changed_host)
        review_changed_row.setContentsMargins(0, 0, 0, 0)
        review_changed_row.setSpacing(6)
        self.review_changed_button = _ElidingButton("", self.review_changed_host)
        self.review_changed_button.setObjectName("secondaryButton")
        self.review_changed_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.review_changed_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.review_changed_button.setEnabled(False)
        self.review_changed_button.clicked.connect(self._on_review_changed_clicked)
        review_changed_row.addWidget(self.review_changed_button)
        review_changed_row.addStretch(1)
        self.review_changed_host.hide()
        layout.addWidget(self.review_changed_host)

        # Unified patch preview section shared by personal-glossary save-and-preview
        # and ConsistencyLqaCard unify actions (single apply path).
        self.preview_host = QFrame(self)
        self.preview_host.setObjectName("consistencyPreview")
        preview_layout = QVBoxLayout(self.preview_host)
        preview_layout.setContentsMargins(10, 8, 10, 8)
        preview_layout.setSpacing(6)

        self.preview_title = QLabel(self.preview_host)
        self.preview_title.setObjectName("statusText")
        self.preview_title.setTextFormat(Qt.TextFormat.PlainText)
        self.preview_title.setWordWrap(True)
        self.preview_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        preview_layout.addWidget(self.preview_title)

        self.preview_summary = QLabel(self.preview_host)
        self.preview_summary.setObjectName("secondaryText")
        self.preview_summary.setTextFormat(Qt.TextFormat.PlainText)
        self.preview_summary.setWordWrap(True)
        self.preview_summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        preview_layout.addWidget(self.preview_summary)

        self.preview_notice = QLabel(self.preview_host)
        self.preview_notice.setObjectName("noticeText")
        self.preview_notice.setTextFormat(Qt.TextFormat.PlainText)
        self.preview_notice.setWordWrap(True)
        self.preview_notice.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.preview_notice.hide()
        preview_layout.addWidget(self.preview_notice)

        self.preview_official_guide_button = _ElidingButton(
            strings.MANUSCRIPT_CONSISTENCY_PREVIEW_GOTO_OFFICIAL, self.preview_host
        )
        self.preview_official_guide_button.setObjectName("secondaryButton")
        self.preview_official_guide_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.preview_official_guide_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.preview_official_guide_button.setEnabled(False)
        self.preview_official_guide_button.clicked.connect(self._on_preview_goto_official_clicked)
        self.preview_official_guide_button.hide()
        preview_layout.addWidget(self.preview_official_guide_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.preview_select_row = QWidget(self.preview_host)
        self.preview_select_row.setObjectName("inspectorBody")
        select_row_layout = QHBoxLayout(self.preview_select_row)
        select_row_layout.setContentsMargins(0, 0, 0, 0)
        select_row_layout.setSpacing(6)
        self.preview_select_all_button = _ElidingButton(
            strings.MANUSCRIPT_CONSISTENCY_PREVIEW_SELECT_ALL, self.preview_select_row
        )
        self.preview_select_all_button.setObjectName("commandButton")
        self.preview_select_all_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.preview_select_all_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.preview_select_all_button.clicked.connect(lambda: self._set_all_preview_checked(True))
        self.preview_select_none_button = _ElidingButton(
            strings.MANUSCRIPT_CONSISTENCY_PREVIEW_SELECT_NONE, self.preview_select_row
        )
        self.preview_select_none_button.setObjectName("commandButton")
        self.preview_select_none_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.preview_select_none_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.preview_select_none_button.clicked.connect(lambda: self._set_all_preview_checked(False))
        select_row_layout.addWidget(self.preview_select_all_button)
        select_row_layout.addWidget(self.preview_select_none_button)
        select_row_layout.addStretch(1)
        self.preview_select_row.hide()
        preview_layout.addWidget(self.preview_select_row)

        self.preview_scroll = QScrollArea(self.preview_host)
        self.preview_scroll.setWidgetResizable(True)
        self.preview_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.preview_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.preview_scroll.setMaximumHeight(270)
        self.preview_items_host = QWidget()
        self.preview_items_host.setObjectName("inspectorBody")
        self._preview_items_layout = QVBoxLayout(self.preview_items_host)
        self._preview_items_layout.setContentsMargins(0, 0, 0, 0)
        self._preview_items_layout.setSpacing(6)
        self._preview_items_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.preview_scroll.setWidget(self.preview_items_host)
        self.preview_scroll.verticalScrollBar().valueChanged.connect(self._on_preview_scrolled)
        self.preview_scroll.verticalScrollBar().rangeChanged.connect(self._on_preview_range_changed)
        self.preview_scroll.hide()
        preview_layout.addWidget(self.preview_scroll)

        self.preview_skipped_label = QLabel(self.preview_host)
        self.preview_skipped_label.setObjectName("secondaryText")
        self.preview_skipped_label.setTextFormat(Qt.TextFormat.PlainText)
        self.preview_skipped_label.setWordWrap(True)
        self.preview_skipped_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.preview_skipped_label.hide()
        preview_layout.addWidget(self.preview_skipped_label)

        # Split primary and secondary preview buttons onto separate rows so
        # narrow inspectors at 100% and 150% DPI never squish or clip labels.
        apply_row = QHBoxLayout()
        apply_row.setContentsMargins(0, 0, 0, 0)
        apply_row.setSpacing(6)
        self.preview_apply_button = _ElidingButton(
            strings.MANUSCRIPT_CONSISTENCY_PREVIEW_APPLY.format(n=0), self.preview_host
        )
        self.preview_apply_button.setObjectName("primaryButton")
        self.preview_apply_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.preview_apply_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.preview_apply_button.setEnabled(False)
        self.preview_apply_button.clicked.connect(self._on_preview_apply_clicked)
        apply_row.addWidget(self.preview_apply_button)
        apply_row.addStretch(1)
        preview_layout.addLayout(apply_row)

        secondary_row = QHBoxLayout()
        secondary_row.setContentsMargins(0, 0, 0, 0)
        secondary_row.setSpacing(6)
        self.preview_recheck_button = _ElidingButton(
            strings.MANUSCRIPT_CONSISTENCY_PREVIEW_RECHECK, self.preview_host
        )
        self.preview_recheck_button.setObjectName("secondaryButton")
        self.preview_recheck_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.preview_recheck_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.preview_recheck_button.setEnabled(False)
        self.preview_recheck_button.clicked.connect(self._on_preview_recheck_clicked)
        self.preview_cancel_button = _ElidingButton(
            strings.MANUSCRIPT_CONSISTENCY_PREVIEW_CANCEL, self.preview_host
        )
        self.preview_cancel_button.setObjectName("secondaryButton")
        self.preview_cancel_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.preview_cancel_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.preview_cancel_button.setEnabled(False)
        self.preview_cancel_button.clicked.connect(self._on_preview_cancel_clicked)
        secondary_row.addWidget(self.preview_recheck_button)
        secondary_row.addWidget(self.preview_cancel_button)
        secondary_row.addStretch(1)
        preview_layout.addLayout(secondary_row)
        self.preview_host.hide()
        layout.addWidget(self.preview_host)

        self.issues_host = QWidget(self)
        self.issues_host.setObjectName("inspectorBody")
        self._issues_layout = QVBoxLayout(self.issues_host)
        self._issues_layout.setContentsMargins(0, 0, 0, 0)
        self._issues_layout.setSpacing(8)
        layout.addWidget(self.issues_host)

        self.more_label = QLabel(self)
        self.more_label.setObjectName("secondaryText")
        self.more_label.setWordWrap(True)
        self.more_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.more_label.hide()
        layout.addWidget(self.more_label)
        self._action_buttons: list[QPushButton] = []
        self._preview_checkboxes: dict[int, QCheckBox] = {}
        self._preview_items: tuple[clqa.ConsistencyPreviewItem, ...] = ()
        self._preview_unchecked: set[int] = set()
        self._preview_rendered_count: int = 0
        self._pending_preview_scroll: int | None = None
        self._preview_interactive: bool = False
        self._on_preview_jump: Callable[[clqa.DocSpan | None, clqa.DocSpan | None], None] | None = None
        self._active_preview: clqa.ConsistencyPropagationPreview | None = None
        self._preview_enabled: bool = True
        self._on_preview_apply: Callable[[tuple[int, ...]], None] | None = None
        self._on_preview_recheck: Callable[[], None] | None = None
        self._on_preview_cancel: Callable[[], None] | None = None
        self._on_preview_goto_official: Callable[[], None] | None = None
        self._on_review_changed: Callable[[], None] | None = None
        self._review_changed_count: int = 0
        self._has_scan_content: bool = False

        self.hide()

    def _clear_issues(self) -> None:
        self._action_buttons.clear()
        while self._issues_layout.count():
            item = self._issues_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    @staticmethod
    def _format_segments(indices: tuple[int, ...], *, include_total: bool = True) -> str:
        shown = strings.MANUSCRIPT_CONSISTENCY_SEGMENT_JOINER.join(
            str(idx + 1) for idx in indices[:_CONSISTENCY_SEGMENTS_SHOWN]
        )
        if len(indices) <= _CONSISTENCY_SEGMENTS_SHOWN:
            return shown
        template = (
            strings.MANUSCRIPT_CONSISTENCY_SEGMENTS_TRUNCATED
            if include_total
            else strings.MANUSCRIPT_CONSISTENCY_SEGMENTS_ELLIPSIS
        )
        return template.format(shown=shown, total=len(indices))

    def _add_jump_rows(
        self,
        parent_layout: QVBoxLayout,
        parent_widget: QWidget,
        segment_spans: list[tuple[int, clqa.DocSpan | None, clqa.DocSpan | None]],
        on_jump: Callable[[clqa.DocSpan | None, clqa.DocSpan | None], None],
    ) -> None:
        visible = segment_spans[:_CONSISTENCY_JUMPS_SHOWN]
        extra = len(segment_spans) - len(visible)
        for offset in range(0, len(visible), _CONSISTENCY_JUMPS_PER_ROW):
            chunk = visible[offset : offset + _CONSISTENCY_JUMPS_PER_ROW]
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(4)
            for seg_idx, src_span, tgt_span in chunk:
                btn = _ElidingButton(strings.MANUSCRIPT_CONSISTENCY_JUMP_SEGMENT.format(n=seg_idx + 1), parent_widget)
                btn.setObjectName("commandButton")
                btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
                btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
                btn.clicked.connect(lambda _checked=False, s=src_span, t=tgt_span: on_jump(s, t))
                row.addWidget(btn)
            row.addStretch(1)
            parent_layout.addLayout(row)
        if extra > 0:
            more = QLabel(strings.MANUSCRIPT_CONSISTENCY_JUMP_MORE.format(n=extra), parent_widget)
            more.setObjectName("secondaryText")
            more.setWordWrap(True)
            more.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            parent_layout.addWidget(more)

    def invalidate_actions(self) -> None:
        """Disable rendered unify actions immediately after a draft edit before debounced rescan."""
        for btn in self._action_buttons:
            btn.setEnabled(False)
        if self._active_preview is not None:
            self.mark_preview_stale()

    def _sync_visibility(self) -> None:
        visible = (
            self._has_scan_content
            or self._active_preview is not None
            or self._review_changed_count > 0
        )
        self.setVisible(visible)

    def set_review_changed_action(
        self,
        count: int,
        *,
        enabled: bool,
        on_click: Callable[[], None] | None,
        tooltip: str = "",
        whole_document: bool = False,
    ) -> None:
        self._review_changed_count = max(0, int(count))
        self._on_review_changed = on_click
        if self._review_changed_count > 0:
            self.review_changed_button.setText(
                strings.MANUSCRIPT_CONSISTENCY_REVIEW_WHOLE
                if whole_document
                else strings.MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED.format(n=self._review_changed_count)
            )
            default_tooltip = (
                strings.MANUSCRIPT_CONSISTENCY_REVIEW_WHOLE_TOOLTIP
                if whole_document
                else strings.MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED_TOOLTIP.format(n=self._review_changed_count)
            )
            self.review_changed_button.setToolTip(tooltip or default_tooltip)
            self.review_changed_button.setEnabled(enabled and on_click is not None)
            self.review_changed_host.show()
        else:
            self.review_changed_button.setEnabled(False)
            self.review_changed_host.hide()
        self._sync_visibility()

    def _on_review_changed_clicked(self) -> None:
        if self._on_review_changed is not None:
            self._on_review_changed()

    _PREVIEW_BATCH_SIZE = 40

    def _clear_preview_items(self) -> None:
        self._preview_checkboxes.clear()
        self._preview_items = ()
        self._preview_unchecked.clear()
        self._preview_rendered_count = 0
        self._pending_preview_scroll = None
        self._preview_interactive = False
        self._on_preview_jump = None
        old_host = self.preview_scroll.takeWidget()
        if old_host is not None:
            old_host.hide()
            old_host.deleteLater()
        self.preview_items_host = QWidget()
        self.preview_items_host.setObjectName("inspectorBody")
        self._preview_items_layout = QVBoxLayout(self.preview_items_host)
        self._preview_items_layout.setContentsMargins(0, 0, 0, 0)
        self._preview_items_layout.setSpacing(6)
        self._preview_items_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.preview_scroll.setWidget(self.preview_items_host)
        self.preview_scroll.verticalScrollBar().setValue(0)

    def _on_preview_item_toggled(self, seg_idx: int, checked: bool) -> None:
        if checked:
            self._preview_unchecked.discard(seg_idx)
        else:
            self._preview_unchecked.add(seg_idx)
        self._update_preview_selection_state()

    def _invoke_preview_jump(self, source_span: clqa.DocSpan | None, target_span: clqa.DocSpan | None) -> None:
        if self._on_preview_jump is not None:
            self._on_preview_jump(source_span, target_span)

    def _append_preview_batch(self, limit: int | None = None) -> None:
        if self._preview_rendered_count >= len(self._preview_items) or self._on_preview_jump is None:
            return
        end = min(
            len(self._preview_items),
            self._preview_rendered_count + (limit or self._PREVIEW_BATCH_SIZE),
        )
        interactive = self._preview_interactive
        self.preview_items_host.setUpdatesEnabled(False)
        try:
            for item in self._preview_items[self._preview_rendered_count:end]:
                seg_idx = item.patch.segment_index
                row_card = QFrame(self.preview_items_host)
                row_card.setObjectName("consistencyPreviewItem")
                row_layout = QVBoxLayout(row_card)
                row_layout.setContentsMargins(8, 6, 8, 6)
                row_layout.setSpacing(3)

                top_row = QHBoxLayout()
                top_row.setContentsMargins(0, 0, 0, 0)
                top_row.setSpacing(6)
                checkbox = QCheckBox(
                    strings.MANUSCRIPT_CONSISTENCY_PREVIEW_ITEM_SEGMENT.format(n=seg_idx + 1),
                    row_card,
                )
                checkbox.setChecked(seg_idx not in self._preview_unchecked)
                checkbox.setEnabled(interactive)
                checkbox.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
                checkbox.toggled.connect(
                    lambda checked, idx=seg_idx: self._on_preview_item_toggled(idx, checked)
                )
                self._preview_checkboxes[seg_idx] = checkbox

                locate_btn = _ElidingButton(strings.MANUSCRIPT_CONSISTENCY_PREVIEW_LOCATE, row_card)
                locate_btn.setObjectName("commandButton")
                locate_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
                locate_btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
                locate_btn.clicked.connect(
                    lambda _checked=False, s=item.source_span, t=item.patch.doc_span: self._invoke_preview_jump(s, t)
                )
                top_row.addWidget(checkbox)
                top_row.addStretch(1)
                top_row.addWidget(locate_btn)
                row_layout.addLayout(top_row)

                change_label = QLabel(
                    strings.MANUSCRIPT_CONSISTENCY_PREVIEW_ITEM_CHANGE.format(
                        old=item.patch.old_surface,
                        new=item.patch.replacement,
                    ),
                    row_card,
                )
                change_label.setTextFormat(Qt.TextFormat.PlainText)
                change_label.setWordWrap(True)
                change_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                row_layout.addWidget(change_label)

                if item.target_context:
                    ctx_label = QLabel(
                        strings.MANUSCRIPT_CONSISTENCY_PREVIEW_ITEM_CONTEXT.format(context=item.target_context),
                        row_card,
                    )
                    ctx_label.setObjectName("secondaryText")
                    ctx_label.setTextFormat(Qt.TextFormat.PlainText)
                    ctx_label.setWordWrap(True)
                    ctx_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                    row_layout.addWidget(ctx_label)

                self._preview_items_layout.addWidget(row_card)
            self._preview_rendered_count = end
        finally:
            self.preview_items_host.setUpdatesEnabled(True)

    def _on_preview_range_changed(self, _minimum: int, maximum: int) -> None:
        if self._pending_preview_scroll is None or maximum <= 0:
            return
        pos = self._pending_preview_scroll
        self._pending_preview_scroll = None
        self.preview_scroll.verticalScrollBar().setValue(min(pos, maximum))

    def _on_preview_scrolled(self, value: int) -> None:
        if self._preview_rendered_count >= len(self._preview_items):
            return
        bar = self.preview_scroll.verticalScrollBar()
        if bar.maximum() > 0 and bar.maximum() - value <= 120:
            self._append_preview_batch()

    @staticmethod
    def _skip_reason_label(reason: str) -> str:
        return strings.MANUSCRIPT_CONSISTENCY_SKIP_REASONS.get(
            reason, strings.MANUSCRIPT_CONSISTENCY_SKIP_REASON_UNKNOWN
        )

    @classmethod
    def _format_skipped_details(cls, skipped: tuple[clqa.ConsistencySkippedSegment, ...]) -> str:
        if not skipped:
            return ""
        grouped: dict[str, list[int]] = {}
        for item in skipped:
            grouped.setdefault(item.reason, []).append(item.segment_index)
        parts: list[str] = []
        for reason, indices in grouped.items():
            uniq = tuple(sorted(set(indices)))
            parts.append(
                strings.MANUSCRIPT_CONSISTENCY_PREVIEW_SKIPPED_GROUP.format(
                    reason=cls._skip_reason_label(reason),
                    segments=cls._format_segments(uniq, include_total=False),
                    count=len(uniq),
                )
            )
        return strings.MANUSCRIPT_CONSISTENCY_PREVIEW_SKIPPED_HEADING.format(
            n=len(skipped),
            details=strings.MANUSCRIPT_CONSISTENCY_VARIANT_JOINER.join(parts),
        )

    def selected_preview_segments(self) -> tuple[int, ...]:
        return tuple(
            sorted(
                item.patch.segment_index
                for item in self._preview_items
                if item.patch.segment_index not in self._preview_unchecked
            )
        )

    def unchecked_preview_segments(self) -> frozenset[int]:
        return frozenset(self._preview_unchecked)

    def _set_all_preview_checked(self, checked: bool) -> None:
        if checked:
            self._preview_unchecked.clear()
        else:
            self._preview_unchecked = {item.patch.segment_index for item in self._preview_items}
        for box in self._preview_checkboxes.values():
            box.blockSignals(True)
            box.setChecked(checked)
            box.blockSignals(False)
        self._update_preview_selection_state()

    def _update_preview_selection_state(self) -> None:
        preview = self._active_preview
        if preview is None:
            return
        selected_count = len(self.selected_preview_segments())
        applicable = len(preview.items)
        skipped_count = len(preview.skipped_segments)
        summary = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_SUMMARY.format(
            applicable=applicable,
            selected=selected_count,
            skipped=skipped_count,
        )
        if preview.already_matching_count > 0:
            summary += strings.MANUSCRIPT_CONSISTENCY_PREVIEW_ALREADY_MATCHING.format(
                matching=preview.already_matching_count
            )
        self.preview_summary.setText(summary)
        self.preview_apply_button.setText(
            strings.MANUSCRIPT_CONSISTENCY_PREVIEW_APPLY.format(n=selected_count)
        )
        can_apply = (
            self._preview_enabled
            and not preview.stale
            and not preview.truncated
            and preview.official_collision is None
            and preview.collision_state == "checked"
            and selected_count > 0
            and self._on_preview_apply is not None
        )
        self.preview_apply_button.setEnabled(can_apply)

    def mark_preview_stale(self, message: str | None = None) -> None:
        if self._active_preview is None:
            return
        preview = self._active_preview
        self._active_preview = clqa.ConsistencyPropagationPreview(
            request=preview.request,
            source_label=preview.source_label,
            target_label=preview.target_label,
            snapshot=preview.snapshot,
            items=preview.items,
            skipped_segments=preview.skipped_segments,
            already_matching_count=preview.already_matching_count,
            truncated=preview.truncated,
            official_collision=preview.official_collision,
            collision_state=preview.collision_state,
            stale=True,
            entry_id=preview.entry_id,
        )
        self.preview_notice.setText(message or strings.MANUSCRIPT_CONSISTENCY_PREVIEW_STALE)
        self.preview_notice.show()
        self._preview_interactive = False
        self.preview_apply_button.setEnabled(False)
        for box in self._preview_checkboxes.values():
            box.setEnabled(False)
        self.preview_select_all_button.setEnabled(False)
        self.preview_select_none_button.setEnabled(False)

    def clear_preview(self) -> None:
        self._active_preview = None
        self._on_preview_apply = None
        self._on_preview_recheck = None
        self._on_preview_cancel = None
        self._on_preview_goto_official = None
        self._clear_preview_items()
        self.preview_notice.clear()
        self.preview_notice.hide()
        self.preview_official_guide_button.setEnabled(False)
        self.preview_official_guide_button.hide()
        self.preview_apply_button.setEnabled(False)
        self.preview_recheck_button.setEnabled(False)
        self.preview_cancel_button.setEnabled(False)
        self.preview_select_row.hide()
        self.preview_scroll.hide()
        self.preview_skipped_label.clear()
        self.preview_skipped_label.hide()
        self.preview_host.hide()
        self._sync_visibility()

    def render_preview(
        self,
        preview: clqa.ConsistencyPropagationPreview,
        *,
        enabled: bool = True,
        on_apply: Callable[[tuple[int, ...]], None],
        on_recheck: Callable[[], None],
        on_cancel: Callable[[], None],
        on_jump: Callable[[clqa.DocSpan | None, clqa.DocSpan | None], None],
        on_goto_official: Callable[[], None] | None = None,
        unchecked_segments: Collection[int] = (),
        notice_override: str = "",
    ) -> None:
        prev_preview = self._active_preview
        same_target = prev_preview is not None and (
            preview.request.kind,
            preview.request.source,
            preview.source_label,
            preview.target_label,
            preview.entry_id,
        ) == (
            prev_preview.request.kind,
            prev_preview.request.source,
            prev_preview.source_label,
            prev_preview.target_label,
            prev_preview.entry_id,
        )
        same_items = (
            same_target
            and preview.items == self._preview_items
            and (bool(preview.items) == bool(self._preview_rendered_count))
        )
        prev_rendered = self._preview_rendered_count if same_target else 0
        prev_scroll = self.preview_scroll.verticalScrollBar().value() if same_target else 0
        if not same_items:
            self._clear_preview_items()
        self._active_preview = preview
        self._preview_enabled = enabled
        self._on_preview_apply = on_apply
        self._on_preview_recheck = on_recheck
        self._on_preview_cancel = on_cancel
        self._on_preview_goto_official = on_goto_official

        self.preview_title.setText(
            strings.MANUSCRIPT_CONSISTENCY_PREVIEW_TITLE.format(
                source=preview.source_label,
                target=preview.target_label,
            )
        )

        notice = notice_override
        if not notice:
            if preview.stale:
                notice = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_STALE
            elif preview.official_collision is not None:
                official_target = clqa.official_target_for_direction(
                    preview.official_collision, preview.snapshot.direction
                )
                if official_target:
                    notice = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_OFFICIAL_BLOCK_WITH_TARGET.format(
                        source=preview.source_label,
                        official=official_target,
                    )
                else:
                    notice = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_OFFICIAL_BLOCK.format(
                        source=preview.source_label,
                    )
            elif preview.truncated:
                notice = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_TRUNCATED
            elif preview.collision_state in ("checking", "unscheduled"):
                notice = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_COLLISION_PENDING.format(
                    source=preview.source_label
                )
            elif preview.collision_state == "unready":
                notice = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_COLLISION_UNREADY.format(
                    source=preview.source_label
                )
            elif preview.collision_state == "failed":
                notice = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_COLLISION_FAILED.format(
                    source=preview.source_label
                )
            elif not preview.items:
                notice = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_EMPTY

        if notice:
            self.preview_notice.setText(notice)
            self.preview_notice.show()
        else:
            self.preview_notice.clear()
            self.preview_notice.hide()

        show_official_guide = preview.official_collision is not None and on_goto_official is not None
        self.preview_official_guide_button.setVisible(show_official_guide)
        self.preview_official_guide_button.setEnabled(show_official_guide)

        valid_indices = {item.patch.segment_index for item in preview.items}
        self._preview_items = preview.items
        self._preview_unchecked = set(unchecked_segments) & valid_indices
        self._preview_interactive = (
            enabled
            and not preview.stale
            and not preview.truncated
            and preview.official_collision is None
            and preview.collision_state == "checked"
        )
        self._on_preview_jump = on_jump
        if same_items:
            for seg_idx, box in self._preview_checkboxes.items():
                box.blockSignals(True)
                box.setChecked(seg_idx not in self._preview_unchecked)
                box.setEnabled(self._preview_interactive)
                box.blockSignals(False)
        else:
            self._append_preview_batch(limit=max(self._PREVIEW_BATCH_SIZE, prev_rendered))
            if prev_scroll > 0 and preview.items:
                bar = self.preview_scroll.verticalScrollBar()
                if bar.maximum() > 0:
                    bar.setValue(min(prev_scroll, bar.maximum()))
                else:
                    self._pending_preview_scroll = prev_scroll

        has_items = bool(preview.items)
        self.preview_scroll.setVisible(has_items)
        self.preview_select_row.setVisible(len(preview.items) >= 2)
        self.preview_select_all_button.setEnabled(self._preview_interactive and len(preview.items) >= 2)
        self.preview_select_none_button.setEnabled(self._preview_interactive and len(preview.items) >= 2)

        skipped_text = self._format_skipped_details(preview.skipped_segments)
        if skipped_text:
            self.preview_skipped_label.setText(skipped_text)
            self.preview_skipped_label.show()
        else:
            self.preview_skipped_label.clear()
            self.preview_skipped_label.hide()

        self.preview_recheck_button.setEnabled(enabled)
        self.preview_cancel_button.setEnabled(True)
        self._update_preview_selection_state()
        self.preview_host.show()
        self._sync_visibility()

    def _on_preview_apply_clicked(self) -> None:
        if self._on_preview_apply is None:
            return
        selected = self.selected_preview_segments()
        if selected:
            self._on_preview_apply(selected)

    def _on_preview_recheck_clicked(self) -> None:
        if self._on_preview_recheck is not None:
            self._on_preview_recheck()

    def _on_preview_cancel_clicked(self) -> None:
        cb = self._on_preview_cancel
        self.clear_preview()
        if cb is not None:
            cb()

    def _on_preview_goto_official_clicked(self) -> None:
        if self._on_preview_goto_official is not None:
            self._on_preview_goto_official()

    def render_scan(
        self,
        scan: clqa.ConsistencyScanResult,
        *,
        on_unify: Callable[[clqa.ConsistencyPropagationRequest, str, str], None],
        on_jump: Callable[[clqa.DocSpan | None, clqa.DocSpan | None], None],
        feedback_text: str = "",
        enabled: bool = True,
        pending_collision_keys: Collection[str] = (),
        failed_collision_keys: Collection[str] = (),
        blocked_collision_keys: Collection[str] = (),
        unready_collision_keys: Collection[str] = (),
        on_retry_collision: Callable[[str], None] | None = None,
        draft_snapshot: clqa.ConsistencyDraftSnapshot | None = None,
    ) -> None:
        self._clear_issues()
        has_issues = bool(scan.issues)
        effective_feedback = feedback_text or (strings.MANUSCRIPT_CONSISTENCY_TRUNCATED_NOTE if scan.truncated else "")
        has_feedback = bool(effective_feedback)
        self._has_scan_content = has_issues or has_feedback
        if not has_issues and not has_feedback:
            self.title_label.setVisible(False)
            self.note_label.setVisible(False)
            self.feedback_label.clear()
            self.feedback_label.hide()
            self.more_label.hide()
            self._sync_visibility()
            return

        self.title_label.setText(strings.MANUSCRIPT_CONSISTENCY_TITLE.format(n=len(scan.issues)))
        self.title_label.setVisible(has_issues)
        self.note_label.setVisible(has_issues)

        if has_feedback:
            self.feedback_label.setText(effective_feedback)
            self.feedback_label.show()
        else:
            self.feedback_label.clear()
            self.feedback_label.hide()

        can_apply = enabled and not scan.truncated
        shown = scan.issues[:_CONSISTENCY_ISSUES_SHOWN]
        for issue in shown:
            card = QFrame(self.issues_host)
            card.setObjectName("consistencyItem")
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(8, 6, 8, 6)
            card_layout.setSpacing(4)

            if isinstance(issue, clqa.SourceInconsistencyIssue):
                variants_text = strings.MANUSCRIPT_CONSISTENCY_VARIANT_JOINER.join(
                    strings.MANUSCRIPT_CONSISTENCY_VARIANT_SUMMARY.format(
                        target=v.display,
                        segments=self._format_segments(v.segment_indices),
                        count=v.count,
                    )
                    for v in issue.variants
                )
                summary_text = (
                    f"[{strings.MANUSCRIPT_CONSISTENCY_BADGE_INCONSISTENCY}] "
                    + strings.MANUSCRIPT_CONSISTENCY_SUMMARY_INCONSISTENCY.format(
                        source=issue.source,
                        n=len(issue.variants),
                        variants=variants_text,
                    )
                )
                summary_label = QLabel(summary_text, card)
                summary_label.setTextFormat(Qt.TextFormat.PlainText)
                summary_label.setWordWrap(True)
                summary_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                card_layout.addWidget(summary_label)

                ckey = clqa._collision_key(issue.source)
                collision_blocked = ckey in blocked_collision_keys
                collision_unready = (not collision_blocked) and (ckey in unready_collision_keys)
                collision_failed = (not collision_blocked) and (not collision_unready) and (ckey in failed_collision_keys)
                collision_pending = (
                    (not collision_blocked)
                    and (not collision_unready)
                    and (not collision_failed)
                    and (ckey in pending_collision_keys)
                )
                if collision_blocked:
                    block_label = QLabel(
                        strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source=issue.source),
                        card,
                    )
                    block_label.setObjectName("noticeText")
                    block_label.setTextFormat(Qt.TextFormat.PlainText)
                    block_label.setWordWrap(True)
                    block_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                    card_layout.addWidget(block_label)
                elif collision_unready or collision_failed:
                    fail_label = QLabel(
                        (
                            strings.MANUSCRIPT_CONSISTENCY_COLLISION_UNREADY
                            if collision_unready
                            else strings.MANUSCRIPT_CONSISTENCY_COLLISION_FAILED
                        ).format(source=issue.source),
                        card,
                    )
                    fail_label.setObjectName("noticeText")
                    fail_label.setTextFormat(Qt.TextFormat.PlainText)
                    fail_label.setWordWrap(True)
                    fail_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                    card_layout.addWidget(fail_label)
                    retry_btn = _ElidingButton(strings.MANUSCRIPT_CONSISTENCY_RETRY_COLLISION, card)
                    retry_btn.setObjectName("secondaryButton")
                    retry_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
                    retry_btn.setEnabled(enabled and on_retry_collision is not None)
                    retry_btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
                    if on_retry_collision is not None:
                        retry_btn.clicked.connect(
                            lambda _checked=False, s=issue.source: on_retry_collision(s)
                        )
                    card_layout.addWidget(retry_btn, 0, Qt.AlignmentFlag.AlignLeft)

                for variant in issue.variants:
                    unify_btn = _ElidingButton(
                        strings.MANUSCRIPT_CONSISTENCY_APPLY_CHECKING
                        if collision_pending
                        else strings.MANUSCRIPT_CONSISTENCY_UNIFY_TO.format(target=variant.display),
                        card,
                    )
                    unify_btn.setObjectName("secondaryButton")
                    unify_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
                    unify_btn.setEnabled(
                        can_apply
                        and not collision_blocked
                        and not collision_unready
                        and not collision_pending
                        and not collision_failed
                    )
                    if collision_blocked:
                        unify_btn.setToolTip(
                            strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source=issue.source)
                        )
                    elif collision_unready:
                        unify_btn.setToolTip(
                            strings.MANUSCRIPT_CONSISTENCY_COLLISION_UNREADY.format(source=issue.source)
                        )
                    elif collision_pending:
                        unify_btn.setToolTip(
                            strings.MANUSCRIPT_CONSISTENCY_COLLISION_CHECKING.format(source=issue.source)
                        )
                    elif collision_failed:
                        unify_btn.setToolTip(
                            strings.MANUSCRIPT_CONSISTENCY_COLLISION_FAILED.format(source=issue.source)
                        )
                    unify_btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
                    req = clqa.ConsistencyPropagationRequest(
                        kind=issue.kind,
                        source=issue.source,
                        chosen_target=variant.display,
                        segment_indices=issue.segment_indices,
                        expected_snapshot=draft_snapshot,
                    )
                    unify_btn.clicked.connect(
                        lambda _checked=False, r=req, s=issue.source, t=variant.display: on_unify(r, s, t)
                    )
                    self._action_buttons.append(unify_btn)
                    card_layout.addWidget(unify_btn, 0, Qt.AlignmentFlag.AlignLeft)
                    self._add_jump_rows(
                        card_layout,
                        card,
                        [(occ.segment_index, occ.source_span, occ.target_span) for occ in variant.occurrences],
                        on_jump,
                    )
            else:
                summary_tpl = (
                    strings.MANUSCRIPT_CONSISTENCY_SUMMARY_GLOSSARY_AVOID
                    if issue.entry_kind == "avoid"
                    else strings.MANUSCRIPT_CONSISTENCY_SUMMARY_GLOSSARY
                )
                summary_text = (
                    f"[{strings.MANUSCRIPT_CONSISTENCY_BADGE_GLOSSARY}] "
                    + summary_tpl.format(
                        source=issue.source,
                        target=issue.expected_target,
                        segments=self._format_segments(issue.segment_indices),
                    )
                )
                summary_label = QLabel(summary_text, card)
                summary_label.setTextFormat(Qt.TextFormat.PlainText)
                summary_label.setWordWrap(True)
                summary_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                card_layout.addWidget(summary_label)

                if issue.entry_kind != "avoid":
                    ckey = clqa._collision_key(issue.source)
                    collision_blocked = ckey in blocked_collision_keys
                    collision_unready = (not collision_blocked) and (ckey in unready_collision_keys)
                    collision_failed = (not collision_blocked) and (not collision_unready) and (ckey in failed_collision_keys)
                    collision_pending = (
                        (not collision_blocked)
                        and (not collision_unready)
                        and (not collision_failed)
                        and (ckey in pending_collision_keys)
                    )
                    if collision_blocked:
                        block_label = QLabel(
                            strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source=issue.source),
                            card,
                        )
                        block_label.setObjectName("noticeText")
                        block_label.setTextFormat(Qt.TextFormat.PlainText)
                        block_label.setWordWrap(True)
                        block_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                        card_layout.addWidget(block_label)
                    elif collision_unready or collision_failed:
                        fail_label = QLabel(
                            (
                                strings.MANUSCRIPT_CONSISTENCY_COLLISION_UNREADY
                                if collision_unready
                                else strings.MANUSCRIPT_CONSISTENCY_COLLISION_FAILED
                            ).format(source=issue.source),
                            card,
                        )
                        fail_label.setObjectName("noticeText")
                        fail_label.setTextFormat(Qt.TextFormat.PlainText)
                        fail_label.setWordWrap(True)
                        fail_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                        card_layout.addWidget(fail_label)
                    apply_btn = _ElidingButton(
                        strings.MANUSCRIPT_CONSISTENCY_APPLY_CHECKING
                        if collision_pending
                        else strings.MANUSCRIPT_CONSISTENCY_APPLY_GLOSSARY.format(target=issue.expected_target),
                        card,
                    )
                    apply_btn.setObjectName("secondaryButton")
                    apply_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
                    apply_btn.setEnabled(
                        can_apply
                        and not collision_blocked
                        and not collision_unready
                        and not collision_pending
                        and not collision_failed
                    )
                    if collision_blocked:
                        apply_btn.setToolTip(
                            strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source=issue.source)
                        )
                    elif collision_unready:
                        apply_btn.setToolTip(
                            strings.MANUSCRIPT_CONSISTENCY_COLLISION_UNREADY.format(source=issue.source)
                        )
                    elif collision_pending:
                        apply_btn.setToolTip(
                            strings.MANUSCRIPT_CONSISTENCY_COLLISION_CHECKING.format(source=issue.source)
                        )
                    elif collision_failed:
                        apply_btn.setToolTip(
                            strings.MANUSCRIPT_CONSISTENCY_COLLISION_FAILED.format(source=issue.source)
                        )
                    apply_btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
                    req = clqa.ConsistencyPropagationRequest(
                        kind="personal_glossary_drift",
                        source=issue.source,
                        entry_id=issue.entry_id,
                        raw_target=issue.raw_target,
                        expected_target=issue.expected_target,
                        entry_kind=issue.entry_kind,
                        segment_indices=issue.segment_indices,
                        expected_snapshot=draft_snapshot,
                    )
                    apply_btn.clicked.connect(
                        lambda _checked=False, r=req, s=issue.source, t=issue.expected_target: on_unify(r, s, t)
                    )
                    self._action_buttons.append(apply_btn)
                    if collision_unready or collision_failed:
                        action_row = QHBoxLayout()
                        action_row.setContentsMargins(0, 0, 0, 0)
                        action_row.setSpacing(6)
                        action_row.addWidget(apply_btn)
                        retry_btn = _ElidingButton(strings.MANUSCRIPT_CONSISTENCY_RETRY_COLLISION, card)
                        retry_btn.setObjectName("secondaryButton")
                        retry_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
                        retry_btn.setEnabled(enabled and on_retry_collision is not None)
                        retry_btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
                        if on_retry_collision is not None:
                            retry_btn.clicked.connect(
                                lambda _checked=False, s=issue.source: on_retry_collision(s)
                            )
                        action_row.addWidget(retry_btn)
                        action_row.addStretch(1)
                        card_layout.addLayout(action_row)
                    else:
                        card_layout.addWidget(apply_btn, 0, Qt.AlignmentFlag.AlignLeft)
                self._add_jump_rows(
                    card_layout,
                    card,
                    [(seg_item.segment_index, seg_item.source_span, seg_item.target_span) for seg_item in issue.segments],
                    on_jump,
                )

            self._issues_layout.addWidget(card)

        if len(scan.issues) > len(shown):
            self.more_label.setText(
                strings.MANUSCRIPT_CONSISTENCY_MORE_ISSUES.format(shown=len(shown), total=len(scan.issues))
            )
            self.more_label.show()
        else:
            self.more_label.hide()

        self._sync_visibility()


_SUBTITLE_QA_PRESETS = (
    ("cjk_standard", strings.SUBTITLE_QA_PRESET_CJK_STANDARD),
    ("latin_standard", strings.SUBTITLE_QA_PRESET_LATIN_STANDARD),
    ("cjk_strict", strings.SUBTITLE_QA_PRESET_CJK_STRICT),
    ("latin_strict", strings.SUBTITLE_QA_PRESET_LATIN_STRICT),
)


def _subtitle_timecode(total_ms: int) -> str:
    millis = total_ms % 1000
    total_seconds = total_ms // 1000
    seconds = total_seconds % 60
    total_minutes = total_seconds // 60
    minutes = total_minutes % 60
    hours = total_minutes // 60
    return f"{hours:02}:{minutes:02}:{seconds:02},{millis:03}"


def _plain_number(value: float | None) -> str:
    if value is None:
        return "—"
    rounded = round(value)
    if abs(value - rounded) < 1e-9:
        return str(int(rounded))
    return f"{value:.1f}"


def _subtitle_finding_message(finding: sf.SubtitleQaFinding) -> str:
    """A natural-language Chinese conclusion; never the internal rule code."""
    code = finding.code
    observed = finding.observed
    threshold = finding.threshold
    if code == "invalid_duration":
        return strings.SUBTITLE_QA_RULE_INVALID_DURATION.format(
            duration=_plain_number(observed)
        )
    if code == "timing_overlap":
        previous = "前一条"
        if finding.detail and finding.detail.startswith("prev_cue:"):
            raw = finding.detail.split(":", 1)[1]
            if raw.isdigit():
                previous = str(int(raw) + 1)
        return strings.SUBTITLE_QA_RULE_TIMING_OVERLAP.format(
            previous=previous, overlap=_plain_number(observed)
        )
    if code == "duration_too_short":
        return strings.SUBTITLE_QA_RULE_DURATION_TOO_SHORT.format(
            duration=_plain_number(observed),
            threshold=_plain_number(threshold),
        )
    if code == "duration_too_long":
        return strings.SUBTITLE_QA_RULE_DURATION_TOO_LONG.format(
            duration=_plain_number(observed),
            threshold=_plain_number(threshold),
        )
    if code == "cps_exceeded":
        return strings.SUBTITLE_QA_RULE_CPS_EXCEEDED.format(
            cps="—" if observed is None else f"{observed:.1f}",
            threshold="—" if threshold is None else f"{threshold:.1f}",
        )
    if code == "line_too_long":
        return strings.SUBTITLE_QA_RULE_LINE_TOO_LONG.format(
            chars=_plain_number(observed),
            threshold=_plain_number(threshold),
        )
    if code == "too_many_lines":
        return strings.SUBTITLE_QA_RULE_TOO_MANY_LINES.format(
            lines=_plain_number(observed),
            threshold=_plain_number(threshold),
        )
    if code == "blank_line_in_target":
        return strings.SUBTITLE_QA_RULE_BLANK_LINE
    if code == "empty_target":
        return strings.SUBTITLE_QA_RULE_EMPTY_TARGET
    if code in ("tag_mismatch", "placeholder_mismatch"):
        tag = code == "tag_mismatch"
        detail = finding.detail or ""
        prefix, _, token = detail.partition(":")
        if prefix == "missing" and token:
            template = (
                strings.SUBTITLE_QA_RULE_TAG_MISSING
                if tag
                else strings.SUBTITLE_QA_RULE_PLACEHOLDER_MISSING
            )
            return template.format(token=token)
        if prefix == "unexpected" and token:
            template = (
                strings.SUBTITLE_QA_RULE_TAG_UNEXPECTED
                if tag
                else strings.SUBTITLE_QA_RULE_PLACEHOLDER_UNEXPECTED
            )
            return template.format(token=token)
        if prefix == "unbalanced" and token:
            template = (
                strings.SUBTITLE_QA_RULE_TAG_UNBALANCED
                if tag
                else strings.SUBTITLE_QA_RULE_PLACEHOLDER_UNBALANCED
            )
            return template.format(token=token)
        return (
            strings.SUBTITLE_QA_RULE_TAG_MISMATCH
            if tag
            else strings.SUBTITLE_QA_RULE_PLACEHOLDER_MISMATCH
        )
    if code == "untranslated_cue":
        return strings.SUBTITLE_QA_RULE_UNTRANSLATED_CUE
    return strings.SUBTITLE_QA_RULE_UNKNOWN


class SubtitleQaCard(QFrame):
    """Deterministic ``subtitle-qa-v1`` card for an imported SRT draft.

    Shows the conclusion first (cue count, error/warning counts and peak CPS
    from ``cue_metrics``), lets the owner pick an explicit preset (session
    only, never written to the manuscript), filter to errors, jump to a cue
    through the existing span highlight, or open the proofsheet export.
    """

    presetChanged = Signal(str)
    exportRequested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("reviewStatus")
        self.setProperty("tone", "neutral")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        self.title_label = QLabel(strings.SUBTITLE_QA_TITLE, self)
        self.title_label.setObjectName("sectionTitle")
        self.title_label.setWordWrap(True)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.title_label)

        self.note_label = QLabel(strings.SUBTITLE_QA_NOTE, self)
        self.note_label.setObjectName("secondaryText")
        self.note_label.setWordWrap(True)
        self.note_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.note_label)

        self.summary_label = QLabel(self)
        self.summary_label.setObjectName("statusText")
        self.summary_label.setTextFormat(Qt.TextFormat.PlainText)
        self.summary_label.setWordWrap(True)
        self.summary_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.summary_label)

        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(6)
        self.preset_combo = ChevronComboBox(self)
        for value, label in _SUBTITLE_QA_PRESETS:
            self.preset_combo.addItem(label, value)
        self.preset_combo.setAccessibleName(strings.SUBTITLE_QA_PRESET_LABEL)
        self.preset_combo.setToolTip(strings.SUBTITLE_QA_PRESET_LABEL)
        self.preset_combo.setSizeAdjustPolicy(
            ChevronComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.preset_combo.setMinimumContentsLength(4)
        preset_width = max(
            self.preset_combo.fontMetrics().horizontalAdvance(label)
            for _value, label in _SUBTITLE_QA_PRESETS
        )
        self.preset_combo.setMinimumWidth(preset_width + 48)
        self.preset_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.preset_combo.currentIndexChanged.connect(self._on_preset_index_changed)
        controls.addWidget(self.preset_combo, 1)

        self.errors_only_check = QCheckBox(strings.SUBTITLE_QA_ERRORS_ONLY, self)
        self.errors_only_check.setAccessibleName(strings.SUBTITLE_QA_ERRORS_ONLY)
        self.errors_only_check.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.errors_only_check.toggled.connect(self._render_findings)
        controls.addWidget(self.errors_only_check)
        layout.addLayout(controls)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(6)
        actions.addStretch(1)
        self.export_button = _ElidingButton(strings.MANUSCRIPT_EXPORT_PROOFSHEET, self)
        self.export_button.setObjectName("secondaryButton")
        self.export_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.export_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.export_button.clicked.connect(lambda _checked=False: self.exportRequested.emit())
        actions.addWidget(self.export_button)
        layout.addLayout(actions)

        self.findings_list = ModelListView(self, fit_rows=3)
        self.findings_list.setMinimumHeight(52)
        self.findings_list.setAccessibleName(strings.SUBTITLE_QA_TITLE)
        self.findings_list.currentRowChanged.connect(lambda _row: self._jump_current())
        self.findings_list.itemClicked.connect(lambda _item: self._jump_current())
        self.findings_list.hide()
        layout.addWidget(self.findings_list)

        self._report: sf.SubtitleQaReport | None = None
        self._findings: tuple[sf.SubtitleQaFinding, ...] = ()
        self._on_jump: Callable[[sf.SubtitleQaFinding], None] | None = None
        self.hide()

    def current_preset(self) -> str:
        return str(self.preset_combo.currentData() or "cjk_standard")

    def set_preset(self, preset: str) -> None:
        index = self.preset_combo.findData(preset)
        if index < 0:
            return
        self.preset_combo.blockSignals(True)
        self.preset_combo.setCurrentIndex(index)
        self.preset_combo.blockSignals(False)

    def _on_preset_index_changed(self, _index: int) -> None:
        preset = self.preset_combo.currentData()
        if isinstance(preset, str) and preset:
            self.presetChanged.emit(preset)

    @staticmethod
    def _finding_text(finding: sf.SubtitleQaFinding) -> str:
        return strings.SUBTITLE_QA_FINDING.format(
            cue=finding.cue_index + 1,
            start=_subtitle_timecode(finding.start_ms),
            end=_subtitle_timecode(finding.end_ms),
            message=_subtitle_finding_message(finding),
        )

    def _render_findings(self, *_args) -> None:
        errors_only = self.errors_only_check.isChecked()
        rows: list[ReviewRow] = []
        for finding in self._findings:
            if errors_only and finding.severity != "error":
                continue
            text = self._finding_text(finding)
            is_error = finding.severity == "error"
            rows.append(
                ReviewRow(
                    text=text,
                    state=review_states.CONFLICT if is_error else review_states.NEEDS_CHECK,
                    state_label=strings.MANUSCRIPT_VERDICT_CONFLICT if is_error else strings.MANUSCRIPT_VERDICT_NEEDS_REVIEW,
                    tooltip=text,
                    user_data=finding,
                )
            )
        self.findings_list.set_rows(rows)
        self.findings_list.setVisible(bool(rows))

    def _jump_current(self) -> None:
        if self._on_jump is None:
            return
        row = self.findings_list.current_row_data()
        if row is not None and isinstance(row.user_data, sf.SubtitleQaFinding):
            self._on_jump(row.user_data)

    def render_report(
        self,
        report: sf.SubtitleQaReport,
        *,
        preset: str,
        on_jump: Callable[[sf.SubtitleQaFinding], None] | None = None,
    ) -> None:
        self._report = report
        self._findings = report.findings
        self._on_jump = on_jump
        self.set_preset(preset)
        summary = report.summary
        cues = int(summary.get("cue_count", 0))
        errors = int(summary.get("error_count", 0))
        warnings = int(summary.get("warning_count", 0))
        translated = int(summary.get("translated_count", 0))
        peak = report.peak_cps
        peak_text = (
            strings.SUBTITLE_QA_PEAK.format(value=peak)
            if peak is not None
            else strings.SUBTITLE_QA_PEAK_NONE
        )
        if errors or warnings:
            passed = False
            tone = "danger" if errors else "warn"
            text = strings.SUBTITLE_QA_SUMMARY_COUNTS.format(
                cues=cues, errors=errors, warnings=warnings, peak=peak_text
            )
        elif translated:
            passed = True
            tone = "success"
            text = strings.SUBTITLE_QA_SUMMARY_PASS.format(cues=cues, peak=peak_text)
        else:
            passed = False
            tone = "neutral"
            text = strings.SUBTITLE_QA_SUMMARY_UNTRANSLATED.format(cues=cues, peak=peak_text)
        self.summary_label.setText(text)
        set_dynamic_property(self.summary_label, "pass", passed)
        set_dynamic_property(self, "tone", tone)
        self._render_findings()
        self.show()

    def render_error(
        self,
        message: str,
        *,
        on_jump: Callable[[sf.SubtitleQaFinding], None] | None = None,
    ) -> None:
        self._report = None
        self._findings = ()
        self._on_jump = on_jump
        self.summary_label.setText(message)
        set_dynamic_property(self.summary_label, "pass", False)
        set_dynamic_property(self, "tone", "warn")
        self.findings_list.set_rows(())
        self.findings_list.hide()
        self.show()

    def invalidate(self) -> None:
        """Drop the old report/findings/jump state while a new scan is pending."""
        self._report = None
        self._findings = ()
        self._on_jump = None
        self.summary_label.setText(strings.SUBTITLE_QA_CHECKING)
        set_dynamic_property(self.summary_label, "pass", False)
        set_dynamic_property(self, "tone", "neutral")
        self.findings_list.set_rows(())
        self.findings_list.hide()

    def reset(self) -> None:
        """Forget this document's card state, including the errors-only filter."""
        self._report = None
        self._findings = ()
        self._on_jump = None
        self.errors_only_check.blockSignals(True)
        self.errors_only_check.setChecked(False)
        self.errors_only_check.blockSignals(False)
        self.summary_label.clear()
        self.findings_list.set_rows(())
        self.findings_list.hide()
        self.hide()

    def clear(self) -> None:
        self.reset()
