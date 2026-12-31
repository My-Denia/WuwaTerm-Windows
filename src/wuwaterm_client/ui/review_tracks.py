"""Modular right-inspector sub-track widgets and compact Fluent controls.

Splits the inspector's four visual areas out of ``manuscript_view.py``:
* :class:`LayersCardWidget` — quick deterministic format/number checks and style toggle
* :class:`TermsTrackWidget` — term consistency groups, ordered findings, ambiguous names, detail & replace
* :class:`SemanticTrackWidget` — semantic suspicion review, accept/adjust/ignore controls
* :class:`SegmentsTrackWidget` — paragraph pairing list, completion marks, choices, single-segment translation
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from PySide6.QtCore import (
    QAbstractListModel,
    QModelIndex,
    QSignalBlocker,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QPlainTextEdit,
    QPushButton,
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
from .components import ChevronComboBox, ChevronSpinBox, set_dynamic_property
from .icons import icon
from .review_models import GROUP_ORDER_ROLE, ModelListView, ReviewRow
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
    """Inspect one occurrence in the manuscript or grouped by term."""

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
        self.terms_note.setTextFormat(Qt.TextFormat.PlainText)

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

        self.findings = ModelListView(self, fit_rows=3)
        self.findings.proxy_model.setSortRole(GROUP_ORDER_ROLE)
        self.findings.setUniformItemSizes(True)
        self.findings.setWordWrap(False)
        self.findings.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.findings.setToolTip(strings.MANUSCRIPT_TERMS_NOTE)
        self.findings.setAccessibleName(strings.MANUSCRIPT_INSPECTOR_TITLE)
        term_details.addWidget(self.findings)
        self.replacement_area = QWidget(self)
        self.replacement_area.setObjectName("inspectorBody")
        replacement = QHBoxLayout(self.replacement_area)
        replacement.setContentsMargins(0, 0, 0, 0)
        self.replacement_edit = QLineEdit(self.replacement_area)
        self.replacement_edit.setAccessibleName(strings.MANUSCRIPT_REPLACEMENT)
        self.replacement_edit.setPlaceholderText(strings.MANUSCRIPT_REPLACEMENT_HINT)
        self.replace_button = QPushButton(strings.MANUSCRIPT_REPLACE, self.replacement_area)
        replacement.addWidget(self.replacement_edit, 1)
        replacement.addWidget(self.replace_button)
        self.replacement_area.hide()
        self.replacement_edit.returnPressed.connect(self.replace_button.click)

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
        self.finding_title.setTextFormat(Qt.TextFormat.PlainText)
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
        term_details.addWidget(self.replacement_area)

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
        self.candidates_label.setTextFormat(Qt.TextFormat.PlainText)
        term_details.addWidget(self.candidates_label)

        self.choice_area = QWidget(self)
        self.choice_area.setObjectName("inspectorBody")
        choice_layout = QVBoxLayout(self.choice_area)
        choice_layout.setContentsMargins(0, 0, 0, 0)
        choice_layout.setSpacing(6)
        self.choice_combo = ChevronComboBox(self.choice_area)
        self.choice_combo.setAccessibleName(strings.MANUSCRIPT_TERM_CHOICE_LABEL)
        self.choice_combo.currentTextChanged.connect(self.choice_combo.setToolTip)
        self.choice_combo.setSizeAdjustPolicy(ChevronComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.choice_combo.setMinimumContentsLength(8)
        self.choice_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.choice_button = _ElidingButton(strings.MANUSCRIPT_TERM_CHOICE_RECORD, self.choice_area)
        self.unchoice_button = _ElidingButton(strings.MANUSCRIPT_TERM_CHOICE_REMOVE, self.choice_area)
        choice_buttons = QHBoxLayout()
        choice_buttons.setSpacing(6)
        choice_buttons.addWidget(self.choice_combo, 1)
        for button in (self.choice_button, self.unchoice_button):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        choice_buttons.addWidget(self.choice_button)
        self.choice_state = QLabel(self.choice_area)
        self.choice_state.setObjectName("secondaryText")
        self.choice_state.setTextFormat(Qt.TextFormat.PlainText)
        self.choice_state.setWordWrap(True)
        self.choice_button.setToolTip(strings.MANUSCRIPT_TERM_CHOICE_NONE)
        self.choice_button.setAccessibleDescription(strings.MANUSCRIPT_TERM_CHOICE_NONE)
        choice_layout.addLayout(choice_buttons)
        choice_layout.addWidget(self.choice_state)
        choice_layout.addWidget(self.unchoice_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.choice_area.hide()
        term_details.addWidget(self.choice_area)
        term_details.addWidget(self.terms_note)

        self.lookup_button = _ElidingButton(strings.NAV_ITEM_TERMS, self)
        self.lookup_button.setIcon(icon("external-link"))
        self.lookup_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.promote_term_button = _ElidingButton(promote_label, self)
        self.promote_term_button.setToolTip(promote_tooltip)
        self.promote_term_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.promote_term_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        term_actions = QHBoxLayout()
        term_actions.addWidget(self.lookup_button)
        term_actions.addWidget(self.promote_term_button)
        term_actions.addStretch(1)
        term_details.addLayout(term_actions)

        self.manual_edit_label = QLabel(strings.MANUSCRIPT_MANUAL_EDIT, self)
        self.manual_edit_label.setWordWrap(True)
        term_details.addWidget(self.manual_edit_label)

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
        # A two-line index. The detail view keeps both complete excerpts.
        self.semantic_list.setUniformItemSizes(True)
        self.semantic_list.setWordWrap(False)
        self.semantic_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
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


_CONSISTENCY_SEGMENTS_SHOWN = 6


class _PreviewModel(QAbstractListModel):
    """The proposal already owns the patches. Qt asks for excerpts only as needed."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.preview: clqa.ConsistencyPropagationPreview | None = None
        self.unchecked: set[int] = set()
        self.interactive = False

    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return len(self.preview.patches) if self.preview and not parent.isValid() else 0

    def flags(self, index):
        flags = super().flags(index)
        return flags | Qt.ItemFlag.ItemIsUserCheckable if self.interactive and index.isValid() else flags

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not self.preview or not index.isValid() or index.row() >= len(self.preview.patches):
            return None
        if role == Qt.ItemDataRole.SizeHintRole:
            # Leave space for three lines, including fallback CJK fonts.
            return QSize(0, self.parent().fontMetrics().lineSpacing() * 5)
        patch = self.preview.patches[index.row()]
        if role == Qt.ItemDataRole.CheckStateRole:
            return Qt.CheckState.Unchecked if patch.segment_index in self.unchecked else Qt.CheckState.Checked
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            _, source, target = self.preview.context(patch)
            return strings.MANUSCRIPT_CONSISTENCY_PREVIEW_ITEM.format(
                n=patch.segment_index + 1, old=patch.doc_span.text, new=patch.replacement,
                source=source, target=target,
            )
        return None

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole) -> bool:  # noqa: N802
        if (role != Qt.ItemDataRole.CheckStateRole or not self.interactive or not self.preview
                or not index.isValid() or index.row() >= len(self.preview.patches)):
            return False
        segment = self.preview.patches[index.row()].segment_index
        if Qt.CheckState(value) == Qt.CheckState.Checked:
            self.unchecked.discard(segment)
        else:
            self.unchecked.add(segment)
        self.dataChanged.emit(index, index, [role])
        return True

    def show_plan(self, preview=None, *, enabled=False, refresh=False) -> None:
        interactive = bool(
            enabled and preview and not preview.stale and not preview.truncated
            and preview.official_collision is None and preview.collision_state == "checked"
        )
        # A background lookup that changed nothing leaves selection and painting to Qt.
        if refresh and preview is self.preview and interactive == self.interactive:
            return
        reset = not refresh or self.rowCount() != len(preview.patches)
        if reset:
            self.beginResetModel()
        if not refresh:
            self.unchecked.clear()
        elif self.unchecked and preview.patches:
            self.unchecked.intersection_update(p.segment_index for p in preview.patches)
        self.preview = preview
        self.interactive = interactive
        if reset:
            self.endResetModel()
        elif self.rowCount():
            self.dataChanged.emit(self.index(0), self.index(self.rowCount() - 1))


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
        self.preview_locate_button = _ElidingButton(strings.MANUSCRIPT_CONSISTENCY_PREVIEW_LOCATE, self.preview_select_row)
        self.preview_locate_button.setObjectName("commandButton")
        self.preview_locate_button.clicked.connect(lambda: self._locate_preview(self.preview_scroll.currentIndex()))
        select_row_layout.addWidget(self.preview_locate_button)
        self.preview_select_row.hide()
        preview_layout.addWidget(self.preview_select_row)

        self.preview_scroll = QListView(self.preview_host)
        self._preview = _PreviewModel(self.preview_scroll)
        self.preview_scroll.setModel(self._preview)
        self.preview_scroll.setUniformItemSizes(True)
        self.preview_scroll.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.preview_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.preview_scroll.activated.connect(self._locate_preview)
        self._preview.dataChanged.connect(self._update_preview_selection_state)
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
        self.term_picker = ChevronComboBox(self.issues_host)
        self.term_picker.setAccessibleName(strings.MANUSCRIPT_CONSISTENCY_PICK)
        self.term_picker.setSizeAdjustPolicy(
            ChevronComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.term_picker.currentTextChanged.connect(self._on_term_picked)
        self.term_picker.hide()
        self._issues_layout.addWidget(self.term_picker)

        self.issue_card = QFrame(self.issues_host)
        self.issue_card.setObjectName("consistencyItem")
        card_layout = QVBoxLayout(self.issue_card)
        card_layout.setContentsMargins(8, 6, 8, 6)
        card_layout.setSpacing(4)
        self._collision_candidate_label = QLabel(self.issue_card)
        self._collision_notice_label = QLabel(self.issue_card)
        self._collision_notice_label.setObjectName("noticeText")
        for label in (self._collision_candidate_label, self._collision_notice_label):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            label.hide()
            card_layout.addWidget(label)

        self._retry_collision_button = _ElidingButton(
            strings.MANUSCRIPT_CONSISTENCY_RETRY_COLLISION, self.issue_card
        )
        self._retry_collision_button.setObjectName("secondaryButton")
        self._retry_collision_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._retry_collision_button.setToolTip(strings.MANUSCRIPT_CONSISTENCY_RETRY_COLLISION)
        self._retry_collision_button.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred
        )
        self._retry_collision_button.setEnabled(False)
        self._retry_collision_button.clicked.connect(self._on_retry_collision_clicked)
        self._retry_collision_button.hide()
        card_layout.addWidget(self._retry_collision_button, 0, Qt.AlignmentFlag.AlignLeft)

        self._issue_body = QWidget(self.issue_card)
        self._issue_body_layout = QVBoxLayout(self._issue_body)
        self._issue_body_layout.setContentsMargins(0, 0, 0, 0)
        self._issue_body_layout.setSpacing(4)
        card_layout.addWidget(self._issue_body)
        self.issue_card.hide()
        self._issues_layout.addWidget(self.issue_card)
        layout.addWidget(self.issues_host)

        self._on_preview_jump: Callable[[clqa.DocSpan | None, clqa.DocSpan | None], None] | None = None
        self._on_preview_apply: Callable[[tuple[int, ...]], None] | None = None
        self._on_preview_recheck: Callable[[], None] | None = None
        self._on_preview_cancel: Callable[[], None] | None = None
        self._on_preview_goto_official: Callable[[], None] | None = None
        self._scan: clqa.ConsistencyScanResult | None = None
        self._groups: dict[str, tuple[clqa.ConsistencyIssue, ...]] = {}
        self._collisions: dict[str, str | clqa.KnownOfficialTerm] = {}
        self._scan_enabled: bool = True
        self._on_unify: Callable[[clqa.ConsistencyPropagationRequest, str, str], None] | None = None
        self._on_jump: Callable[[clqa.DocSpan | None, clqa.DocSpan | None], None] | None = None
        self._on_retry_collision: Callable[[str], None] | None = None
        self._action_buttons: list[tuple[_ElidingButton, str]] = []
        self._rendered_issue_key: tuple[str, tuple[clqa.ConsistencyIssue, ...]] | None = None
        self._has_scan_content: bool = False
        self.hide()

    @classmethod
    def _clear_layout(cls, layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            if widget := item.widget():
                widget.setEnabled(False)
                widget.setParent(None)
                widget.deleteLater()
            elif child := item.layout():
                cls._clear_layout(child)
                child.deleteLater()

    def _clear_issue_body(self) -> None:
        self._clear_layout(self._issue_body_layout)
        self._action_buttons.clear()
        self._rendered_issue_key = None

    def _reset_issue_detail(self) -> None:
        self._clear_issue_body()
        self._collision_candidate_label.clear()
        self._collision_candidate_label.hide()
        self._collision_notice_label.clear()
        self._collision_notice_label.hide()
        self._retry_collision_button.setEnabled(False)
        self._retry_collision_button.hide()
        if self.term_picker.count():
            self.term_picker.blockSignals(True)
            self.term_picker.clear()
            self.term_picker.blockSignals(False)
        self.term_picker.hide()
        self.issue_card.hide()

    @staticmethod
    def _format_segments(indices: tuple[int, ...]) -> str:
        shown = strings.MANUSCRIPT_CONSISTENCY_SEGMENT_JOINER.join(
            str(idx + 1) for idx in indices[:_CONSISTENCY_SEGMENTS_SHOWN]
        )
        if len(indices) <= _CONSISTENCY_SEGMENTS_SHOWN:
            return shown
        return strings.MANUSCRIPT_CONSISTENCY_SEGMENTS_ELLIPSIS.format(shown=shown)

    def _trigger_jump(
        self,
        source_span: clqa.DocSpan | None,
        target_span: clqa.DocSpan | None,
    ) -> None:
        if self._on_jump is not None:
            self._on_jump(source_span, target_span)

    def _trigger_unify(
        self,
        request: clqa.ConsistencyPropagationRequest,
        source: str,
        target: str,
    ) -> None:
        if self._on_unify is None or self._scan is None:
            return
        self._on_unify(replace(request, expected_snapshot=self._scan.snapshot), source, target)

    def _on_retry_collision_clicked(self) -> None:
        source = self.term_picker.currentText()
        if self._retry_collision_button.isEnabled() and self._on_retry_collision is not None and source:
            self._on_retry_collision(source)

    def _add_places(self, column: QVBoxLayout, places: tuple[clqa.Occurrence, ...], name: str) -> None:
        """One control per visible spelling, including repeated hits in one unit."""
        if not places:
            return
        row = QHBoxLayout()
        row.setSpacing(4)
        column.addLayout(row)
        direct = len(places) <= 3 and len({p.segment_index for p in places}) == len(places)
        if direct:
            for place in places:
                label = strings.MANUSCRIPT_CONSISTENCY_JUMP_SEGMENT.format(n=place.segment_index + 1)
                button = _ElidingButton(label, self._issue_body)
                button.setObjectName("commandButton")
                button.setAccessibleName(f"{name} · {label}")
                button.clicked.connect(
                    lambda _=False, p=place, b=button: b.isEnabled() and self._trigger_jump(p.source_span, p.target_span)
                )
                row.addWidget(button)
        else:
            number = ChevronSpinBox(self._issue_body)
            number.setAccessibleName(strings.MANUSCRIPT_CONSISTENCY_OCCURRENCE.format(name=name))
            number.setRange(1, len(places))
            number.setSuffix(f" / {len(places)}")
            number.setWrapping(True)
            number.setKeyboardTracking(False)
            jump = _ElidingButton(parent=self._issue_body)
            jump.setObjectName("commandButton")
            number.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            row.addWidget(number)
            row.addWidget(jump)

            def go(_=None, *, reveal=True):
                place = places[number.value() - 1]
                jump.setText(strings.MANUSCRIPT_CONSISTENCY_JUMP_SEGMENT.format(n=place.segment_index + 1))
                if reveal and jump.isEnabled():
                    self._trigger_jump(place.source_span, place.target_span)

            go(reveal=False)
            number.valueChanged.connect(go)
            jump.clicked.connect(go)
        row.addStretch(1)

    def invalidate_actions(self) -> None:
        """No navigation or preview may use old coordinates during a rescan."""
        self.issues_host.setEnabled(False)
        if self.active_preview is not None:
            self.mark_preview_stale()


    def _sync_visibility(self) -> None:
        visible = (
            self._has_scan_content
            or self.active_preview is not None
            or not self.review_changed_host.isHidden()
        )
        self.setVisible(visible)

    def set_review_changed_action(
        self,
        count: int,
        *,
        enabled: bool = False,
        tooltip: str = "",
        whole_document: bool = False,
    ) -> None:
        if count > 0:
            self.review_changed_button.setText(
                strings.MANUSCRIPT_CONSISTENCY_REVIEW_WHOLE
                if whole_document
                else strings.MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED.format(n=count)
            )
            default_tooltip = (
                strings.MANUSCRIPT_CONSISTENCY_REVIEW_WHOLE_TOOLTIP
                if whole_document
                else strings.MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED_TOOLTIP.format(n=count)
            )
            self.review_changed_button.setToolTip(tooltip or default_tooltip)
            self.review_changed_button.setEnabled(enabled)
            self.review_changed_host.show()
        else:
            self.review_changed_button.setEnabled(False)
            self.review_changed_host.hide()
        self._sync_visibility()

    @property
    def active_preview(self) -> clqa.ConsistencyPropagationPreview | None:
        return self._preview.preview

    def _locate_preview(self, index: QModelIndex) -> None:
        preview = self.active_preview
        if preview and self._on_preview_jump and index.isValid() and index.row() < len(preview.patches):
            patch = preview.patches[index.row()]
            span, _, _ = preview.context(patch)
            self._on_preview_jump(span, patch.doc_span)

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
                    segments=cls._format_segments(uniq),
                    count=len(uniq),
                )
            )
        return strings.MANUSCRIPT_CONSISTENCY_PREVIEW_SKIPPED_HEADING.format(
            n=len(skipped),
            details=strings.MANUSCRIPT_CONSISTENCY_VARIANT_JOINER.join(parts),
        )

    def selected_preview_segments(self) -> tuple[int, ...]:
        if self.active_preview is None:
            return ()
        return tuple(sorted(
            p.segment_index for p in self.active_preview.patches if p.segment_index not in self._preview.unchecked
        ))

    def _set_all_preview_checked(self, checked: bool) -> None:
        if not self.active_preview or not self._preview.interactive or not self.active_preview.patches:
            return
        model = self._preview
        model.unchecked = set() if checked else {p.segment_index for p in self.active_preview.patches}
        model.dataChanged.emit(model.index(0), model.index(model.rowCount() - 1), [Qt.ItemDataRole.CheckStateRole])

    def _update_preview_selection_state(self) -> None:
        preview = self.active_preview
        if preview is None:
            return
        applicable = len(preview.patches)
        selected_count = applicable - len(self._preview.unchecked) if applicable else 0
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
        can_apply = self._preview.interactive and selected_count > 0 and self._on_preview_apply is not None
        self.preview_apply_button.setEnabled(can_apply)

    def mark_preview_stale(self, message: str | None = None) -> None:
        if self.active_preview is None:
            return
        self._on_preview_jump = None
        self._preview.show_plan(replace(self.active_preview, stale=True), refresh=True)
        self.preview_scroll.setEnabled(False)
        self.preview_locate_button.setEnabled(False)
        self.preview_notice.setText(message or strings.MANUSCRIPT_CONSISTENCY_PREVIEW_STALE)
        self.preview_notice.show()
        self.preview_apply_button.setEnabled(False)
        self.preview_select_all_button.setEnabled(False)
        self.preview_select_none_button.setEnabled(False)

    def clear_preview(self) -> None:
        self._preview.show_plan()
        self._on_preview_jump = None
        self._on_preview_apply = None
        self._on_preview_recheck = None
        self._on_preview_cancel = None
        self._on_preview_goto_official = None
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
        refresh: bool = False,
        notice_override: str = "",
    ) -> None:
        self._preview.show_plan(preview, enabled=enabled, refresh=refresh)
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
            elif not preview.patches:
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

        self._on_preview_jump = None if preview.stale else on_jump
        self.preview_scroll.setEnabled(not preview.stale)
        self.preview_locate_button.setEnabled(not preview.stale)
        if preview.patches:
            rows = min(len(preview.patches), 3)
            height = rows * self.preview_scroll.sizeHintForRow(0) + 2 * self.preview_scroll.frameWidth()
            self.preview_scroll.setFixedHeight(height)
        self.preview_scroll.setVisible(bool(preview.patches))
        self.preview_select_row.setVisible(bool(preview.patches))
        if preview.patches and (not refresh or not self.preview_scroll.currentIndex().isValid()):
            self.preview_scroll.setCurrentIndex(self._preview.index(0))
        for button in (self.preview_select_all_button, self.preview_select_none_button):
            button.setVisible(len(preview.patches) >= 2)
            button.setEnabled(self._preview.interactive)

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

    def _on_term_picked(self, source: str) -> None:
        if not self.term_picker.isEnabledTo(self) or not source or source not in self._groups:
            return
        self._show_term(source)

    def _rebuild_issue_body(
        self,
        source: str,
        issues: tuple[clqa.ConsistencyIssue, ...],
    ) -> None:
        self._clear_issue_body()
        column = self._issue_body_layout

        def add_label(text: str) -> None:
            line = QLabel(text, self._issue_body)
            line.setTextFormat(Qt.TextFormat.PlainText)
            line.setWordWrap(True)
            line.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            column.addWidget(line)

        def add_action(
            text: str,
            request: clqa.ConsistencyPropagationRequest,
            target: str,
        ) -> None:
            btn = _ElidingButton(text, self._issue_body)
            btn.setObjectName("secondaryButton")
            btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            btn.setToolTip(text)
            btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
            btn.clicked.connect(
                lambda _=False, b=btn, r=request, s=source, t=target: b.isEnabled() and self._trigger_unify(r, s, t)
            )
            column.addWidget(btn, 0, Qt.AlignmentFlag.AlignLeft)
            self._action_buttons.append((btn, text))

        for issue in issues:
            if isinstance(issue, clqa.SourceInconsistencyIssue):
                add_label(strings.MANUSCRIPT_CONSISTENCY_SUMMARY_INCONSISTENCY.format(
                    source=source, n=len(issue.variants)))
                for variant in issue.variants:
                    add_action(
                        strings.MANUSCRIPT_CONSISTENCY_UNIFY_TO.format(target=variant.display),
                        clqa.ConsistencyPropagationRequest(
                            kind=issue.kind,
                            source=source,
                            chosen_target=variant.display,
                            segment_indices=issue.segment_indices,
                        ),
                        variant.display,
                    )
                    self._add_places(column, variant.occurrences, variant.display)
            else:
                avoid = issue.entry_kind == "avoid"
                template = (
                    strings.MANUSCRIPT_CONSISTENCY_SUMMARY_GLOSSARY_AVOID
                    if avoid
                    else strings.MANUSCRIPT_CONSISTENCY_SUMMARY_GLOSSARY
                )
                add_label(template.format(source=source, target=issue.expected_target))
                if not avoid:
                    add_action(
                        strings.MANUSCRIPT_CONSISTENCY_APPLY_GLOSSARY.format(target=issue.expected_target),
                        clqa.ConsistencyPropagationRequest(
                            kind=issue.kind,
                            source=source,
                            entry_id=issue.entry_id,
                            raw_target=issue.raw_target,
                            expected_target=issue.expected_target,
                            entry_kind=issue.entry_kind,
                            segment_indices=issue.segment_indices,
                        ),
                        issue.expected_target,
                    )
                self._add_places(column, issue.segments, source)

    def _sync_collision_and_actions(self, source: str) -> None:
        state = self._collisions.get(clqa._collision_key(source))
        candidate_text = ""
        notice = ""
        if isinstance(state, clqa.KnownOfficialTerm):
            notice = strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source=source)
            if state.zh and state.en:
                candidate_text = strings.MANUSCRIPT_CONSISTENCY_CANDIDATE.format(zh=state.zh, en=state.en)
        elif state:
            notice = strings.MANUSCRIPT_CONSISTENCY_WARNINGS[state].format(source=source)

        if self._collision_candidate_label.text() != candidate_text:
            self._collision_candidate_label.setText(candidate_text)
        self._collision_candidate_label.setVisible(bool(candidate_text))

        if self._collision_notice_label.text() != notice:
            self._collision_notice_label.setText(notice)
        self._collision_notice_label.setVisible(bool(notice))

        show_retry = state in ("failed", "unready") and self._on_retry_collision is not None
        self._retry_collision_button.setVisible(show_retry)
        self._retry_collision_button.setEnabled(show_retry and self._scan_enabled)

        truncated = bool(self._scan and self._scan.truncated)
        can_unify = self._scan_enabled and not truncated and state is None
        for btn, default_tip in self._action_buttons:
            btn.setEnabled(can_unify)
            btn.setToolTip(notice or default_tip)

    def _show_term(self, source: str) -> None:
        issues = self._groups.get(source)
        if not issues:
            return
        issue_key = (source, issues)
        if issue_key != self._rendered_issue_key:
            self._rebuild_issue_body(source, issues)
            self._rendered_issue_key = issue_key
        self._sync_collision_and_actions(source)

    def render_scan(
        self,
        scan: clqa.ConsistencyScanResult,
        *,
        on_unify: Callable[[clqa.ConsistencyPropagationRequest, str, str], None],
        on_jump: Callable[[clqa.DocSpan | None, clqa.DocSpan | None], None],
        feedback_text: str = "",
        enabled: bool = True,
        collisions: dict[str, str | clqa.KnownOfficialTerm] | None = None,
        on_retry_collision: Callable[[str], None] | None = None,
    ) -> None:
        # Group by the spelling the reader sees. Never transfer a decision,
        # collision status or patch scope between the entries in a group.
        grouped: dict[str, list[clqa.ConsistencyIssue]] = {}
        for issue in scan.issues:
            grouped.setdefault(issue.source, []).append(issue)
        groups = {source: tuple(items) for source, items in grouped.items()}

        previous_sources = tuple(self._groups)
        self._scan = scan
        self._groups = groups
        self._collisions = dict(collisions) if collisions else {}
        self._scan_enabled = enabled
        self._on_unify = on_unify
        self._on_jump = on_jump
        self._on_retry_collision = on_retry_collision

        self.issues_host.setEnabled(True)
        self.issues_host.setVisible(bool(groups))
        feedback = feedback_text or (strings.MANUSCRIPT_CONSISTENCY_TRUNCATED_NOTE if scan.truncated else "")
        self.feedback_label.setText(feedback)
        self.feedback_label.setVisible(bool(feedback))
        self.title_label.setText(strings.MANUSCRIPT_CONSISTENCY_TITLE.format(n=len(scan.issues)))
        self.title_label.setVisible(bool(groups))
        self.note_label.setVisible(bool(groups))
        self._has_scan_content = bool(groups or feedback)
        self._sync_visibility()
        if not groups:
            self._reset_issue_detail()
            return

        sources = tuple(groups)
        if sources != previous_sources:
            active = self.term_picker.currentText()
            old_row = self.term_picker.currentIndex()
            self.term_picker.blockSignals(True)
            self.term_picker.clear()
            self.term_picker.addItems(list(sources))
            target_idx = (
                self.term_picker.findText(active)
                if active in groups
                else min(max(old_row, 0), len(sources) - 1)
            )
            self.term_picker.setCurrentIndex(target_idx)
            self.term_picker.blockSignals(False)
        self.term_picker.setVisible(len(sources) > 1)
        self.issue_card.show()
        self._show_term(self.term_picker.currentText())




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
        self.errors_only_check.toggled.connect(self._apply_findings_filter)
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
        self.findings_list.clicked.connect(self._jump_current)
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

    def _apply_findings_filter(self, *_args) -> None:
        key = "error" if self.errors_only_check.isChecked() else "all"
        with QSignalBlocker(self.findings_list):
            self.findings_list.set_filter_key(key)
        self.findings_list.setVisible(self.findings_list.count() > 0)

    def _render_findings(self) -> None:
        rows: list[ReviewRow] = []
        for idx, finding in enumerate(self._findings):
            text = self._finding_text(finding)
            is_error = finding.severity == "error"
            rows.append(
                ReviewRow(
                    text=text,
                    state=review_states.CONFLICT if is_error else review_states.NEEDS_CHECK,
                    state_label=strings.MANUSCRIPT_VERDICT_CONFLICT if is_error else strings.MANUSCRIPT_VERDICT_NEEDS_REVIEW,
                    tooltip=text,
                    user_data=finding,
                    filter_keys=frozenset({"all", "error"}) if is_error else frozenset({"all"}),
                    row_id=(idx, finding.cue_index, finding.code, finding.detail, finding.severity),
                )
            )
        self.findings_list.set_rows(rows)
        self._apply_findings_filter()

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
        with QSignalBlocker(self.findings_list):
            self.findings_list.set_filter_key("all")
        self.summary_label.clear()
        self.findings_list.set_rows(())
        self.findings_list.hide()
        self.hide()

    def clear(self) -> None:
        self.reset()
