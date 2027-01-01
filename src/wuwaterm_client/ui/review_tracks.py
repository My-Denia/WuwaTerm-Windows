"""Modular right-inspector sub-track widgets and compact Fluent controls.

Splits the inspector's four visual areas out of ``manuscript_view.py``:
* :class:`LayersCardWidget` — quick deterministic format/number checks and style toggle
* :class:`TermsTrackWidget` — term consistency groups, ordered findings, ambiguous names, detail & replace
* :class:`SemanticTrackWidget` — semantic suspicion review, accept/adjust/ignore controls
* :class:`SegmentsTrackWidget` — paragraph pairing list, completion marks, choices, single-segment translation
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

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
from .. import segment_records as sr
from .. import semantic_session as sessions
from .. import structure as l1
from .. import strings
from .. import targeted_review as tr
from .. import structured_formats as sf
from . import review_states
from .components import ChevronComboBox, ChevronSpinBox, set_dynamic_property
from .icons import icon
from .knowledge_panel import category_display_label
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
        self.rendered_revision = None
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
        self.l1_list.set_uniform_rows(lines=2)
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

    def set_busy(self, busy: bool, review) -> None:
        self.l1_run_button.setEnabled(not busy and not review.structure_running()
                                      and not review.structure_known_unavailable()
                                      and review.has_structure_batches())

    def render_structure(self, review, pairs, busy: bool) -> None:
        if self.rendered_revision == review.revision:
            self.set_busy(busy, review)
            return
        self.rendered_revision = review.revision
        state, running = review.structure, review.structure_running()
        unavailable = review.structure_known_unavailable()
        lines: list[str] = []
        if state.results:
            views = review.structure_views(pairs)
            summary = l1.summary(views)
            total_checkable = sum(1 for view in views if view.checkable)
            skipped_count = sum(
                1 for pair, view in zip(pairs, views, strict=True)
                if view.checkable and l1.pair_over_side_limit(pair)
            )
            review.record_structure_counts(pairs, total_checkable, skipped_count)
        else:
            views = ()
            total_checkable, skipped_count = review.structure_counts(pairs)
            summary = l1.Summary(0, 0, 0, 0, total_checkable)
        sendable = total_checkable - skipped_count
        if running:
            self.l1_run_button.setText(strings.MANUSCRIPT_L1_RUNNING)
        else:
            self.l1_run_button.setText((strings.MANUSCRIPT_L1_RERUN if summary.checked else strings.MANUSCRIPT_L1_RUN)
                                       .format(count=sendable))
        self.set_busy(busy, review)
        if unavailable:
            lines.append(strings.MANUSCRIPT_L1_UNAVAILABLE)
        elif state.phase == "failed" and state.error is not None:
            lines.append(strings.MANUSCRIPT_L1_FAILED.format(reason=state.error[0]))
        if not total_checkable:
            lines.append(strings.MANUSCRIPT_L1_NONE)
        elif summary.checked:
            if summary.findings == 0 and summary.omitted == 0:
                lines.append(strings.MANUSCRIPT_L1_CLEAN.format(checked=summary.checked))
            else:
                lines.append(strings.MANUSCRIPT_L1_SUMMARY.format(
                    checked=summary.checked, segments=summary.with_findings, count=summary.findings + summary.omitted))
            if summary.omitted:
                lines.append(strings.MANUSCRIPT_L1_OMITTED.format(count=summary.omitted))
            if summary.unchecked:
                lines.append(strings.MANUSCRIPT_L1_UNCHECKED.format(count=summary.unchecked))
        elif not running and not unavailable and state.phase != "failed":
            lines.append(strings.MANUSCRIPT_L1_NOT_RUN)
        if skipped_count:
            lines.append(strings.MANUSCRIPT_L1_SKIPPED.format(count=skipped_count))
        self.l1_status.setText("\n".join(lines))
        self.l1_status.setVisible(bool(lines))
        self.l1_note.setVisible(not unavailable)
        self.l1_run_button.setVisible(not unavailable)
        rows = []

        def add(text, finding):
            rows.append(ReviewRow(text=text, state=review_states.NEEDS_CHECK, tooltip=text,
                                  user_data=(view.index, finding)))

        for view in views:
            if not view.flagged:
                continue
            number = view.index + 1
            layout = view.result["layout"]
            if view.layout_differs:
                add(strings.MANUSCRIPT_L1_LAYOUT.format(
                    number=number, sp=layout["source_paragraphs"], tp=layout["target_paragraphs"],
                    sl=layout["source_lines"], tl=layout["target_lines"]),
                    {"rule_id": None, "source_span": None, "target_span": None})
            for finding in view.result["findings"]:
                rule = strings.MANUSCRIPT_L1_RULES.get(finding["rule_id"], finding["rule_id"])
                span = finding["source_span"] or finding["target_span"]
                if span is None:
                    add(strings.MANUSCRIPT_L1_ITEM_SEGMENT.format(number=number, rule=rule), finding)
                else:
                    side = strings.MANUSCRIPT_L1_SOURCE if finding["source_span"] else strings.MANUSCRIPT_L1_TARGET
                    add(strings.MANUSCRIPT_L1_ITEM.format(number=number, rule=rule, side=side,
                                                          text=span["text"]), finding)
        if rows != list(self.l1_list.source_model):
            with QSignalBlocker(self.l1_list):
                self.l1_list.set_rows(rows)
        self.l1_list.setVisible(bool(rows) and not unavailable)
        self.l1_list.fit_height()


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
        self.ambiguous_list.set_uniform_rows()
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

    def render_finding(self, terms, index, records, empty_message, *, verified, reliable) -> None:
        report = terms.report if terms else None
        total = len(report["findings"]) if report else 0
        finding = report["findings"][index] if 0 <= index < total else None
        if finding is None:
            self.choice_area.hide()
            if self.findings.count():
                prompt = strings.MANUSCRIPT_FINDING_PROMPT
            elif total and self.term_filter_combo.currentData() == "unhandled":
                prompt = strings.MANUSCRIPT_TERM_FILTER_UNHANDLED_EMPTY.format(count=total)
            elif total:
                prompt = strings.MANUSCRIPT_TERM_FILTER_EMPTY
            elif report is not None:
                prompt = strings.MANUSCRIPT_NO_FINDINGS
            else:
                prompt = empty_message
            self.finding_title.setText(prompt)
            for label in (
                self.finding_verdict, self.finding_pair, self.finding_reason,
                self.finding_rule, self.finding_positions, self.candidates_label,
            ):
                label.clear()
            for widget in (self.finding_verdict, self.finding_pair, self.finding_reason, self.lookup_button,
                           self.promote_term_button, self.manual_edit_label, self.replacement_area):
                widget.hide()
            return
        place = terms.places[index]
        source, target = place["source_span"], place["target_span"]
        verdict = place["verdict"]
        reason = finding.get("reason") if verdict == "not_evaluated" else None
        self.finding_verdict.show()
        self.finding_title.setText(source.get("text", ""))
        # A saved result is not this session's verification: the badge names the
        # check this place waits for instead of a verdict nothing has confirmed.
        saved = place["freshness"] == "saved"
        self.finding_verdict.setText(strings.MANUSCRIPT_TERM_GROUP_STATUS_SAVED if saved else place["verdict_label"])
        state = self.findings.source_model.row_at(index).state
        set_dynamic_property(self.finding_verdict, "reviewState", state)
        self.finding_pair.setText(place["target_context"] if target else "")
        self.finding_pair.setVisible(bool(target))
        self.finding_reason.setText((sr.localized_not_evaluated_detail(reason) or "") if reason else "")
        self.finding_reason.setVisible(bool(self.finding_reason.text()))
        rule = strings.MANUSCRIPT_RULE_TERM_PAIR if finding["rule_id"] == "review.term_pair" else finding["rule_id"]
        self.finding_rule.setText(strings.MANUSCRIPT_RULE.format(rule=rule))
        positions = []
        for side, span in ((strings.INPUT_LABEL, source), (strings.RESULT_LABEL, target)):
            if isinstance(span, dict) and type(span.get("start")) is int and type(span.get("end")) is int:
                positions.append(strings.MANUSCRIPT_POSITION.format(side=side, start=span["start"] + 1, end=span["end"]))
        self.finding_positions.setText("\n".join(positions))
        candidates = finding["candidates"]
        ref = place["ref"]
        # Long reviews already have an interactive candidate list. Short
        # reports show the same evidence directly, without a choice action.
        self.choice_area.setVisible(bool(ref and candidates))
        if ref and candidates:
            self._render_choice(place["choice"], candidates, verified)
        pairs = [] if ref and verified else [self._candidate_text(item) for item in candidates]
        # Choices stay open on what is shown; the notes say what is not.
        notes = [strings.MANUSCRIPT_CANDIDATES_TRUNCATED] if finding["candidates_truncated"] else []
        record = records[ref[0]] if ref is not None else None
        if record is not None and record["result"] is not None and record["result"]["truncated"]:
            notes.append(strings.MANUSCRIPT_SEGMENT_TERMS_TRUNCATED.format(
                number=ref[0] + 1, count=len(record["result"]["findings"])))
        elif ref is None and report is not None and report.get("truncated"):
            notes.append(strings.MANUSCRIPT_DOCUMENT_TERMS_TRUNCATED.format(
                count=len(report["findings"])))
        if pairs or notes:
            self.candidates_label.setText("\n".join([strings.MANUSCRIPT_CANDIDATES, *pairs, *notes]))
            self.candidates_label.show()
        else:
            self.candidates_label.clear()
            self.candidates_label.hide()
        self.lookup_button.setVisible(bool(source.get("text")))
        self.promote_term_button.setVisible(bool(source.get("text")))
        skip_manual_notice = verdict == "not_evaluated" and reason in ("not_a_term", "ordinary_word")
        self.manual_edit_label.setVisible(not reliable and not skip_manual_notice)
        self.replacement_area.setVisible(reliable and verdict not in ("verified_constraint", "not_evaluated"))

    @staticmethod
    def _candidate_text(item: dict) -> str:
        return f'{item["zh"]} ↔ {item["en"]} · {category_display_label(item["category"])}'

    def describe_choice(self, choice: dict) -> str:
        if choice["choice"] == sr.OFFICIAL_PAIR:
            return strings.MANUSCRIPT_CHOICE_OFFICIAL_SHORT.format(candidate=self._candidate_text(choice["candidate"]))
        return strings.MANUSCRIPT_CHOICE_NOT_TERM

    def fill_candidates(self, combo, candidates, choice, *, allow_ignore=False):
        with QSignalBlocker(combo):
            combo.clear()
            for item in candidates:
                label = self._candidate_text(item)
                combo.addItem(label, item["candidate_id"])
                combo.setItemData(combo.count() - 1, label, Qt.ItemDataRole.ToolTipRole)
            if allow_ignore:
                combo.addItem(strings.MANUSCRIPT_CHOICE_NOT_TERM, "")
            if choice:
                selected = (choice.get("candidate") or {}).get("candidate_id", "")
                combo.setCurrentIndex(max(0, combo.findData(selected)))

    def _render_choice(self, choice, candidates, verified) -> None:
        self.fill_candidates(self.choice_combo, candidates, choice, allow_ignore=True)
        if not verified:
            state = strings.MANUSCRIPT_TERM_CHOICE_WAIT
        elif choice is None:
            state = ""
        elif choice["confirmed"]:
            state = strings.MANUSCRIPT_TERM_CHOICE_CHOSEN.format(choice=self.describe_choice(choice))
        else:
            state = strings.MANUSCRIPT_TERM_CHOICE_UNCONFIRMED.format(choice=self.describe_choice(choice))
        self.choice_state.setText(state)
        self.choice_state.setVisible(bool(state))
        self.choice_button.setText(strings.MANUSCRIPT_TERM_CHOICE_RECONFIRM if choice is not None
                                   and not choice["confirmed"] else strings.MANUSCRIPT_TERM_CHOICE_RECORD)
        self.unchoice_button.setVisible(choice is not None)

    def set_busy(self, busy: bool, composing: bool, *, can_choose: bool, can_remove: bool,
                 can_resolve: bool) -> None:
        for widget in (self.findings, self.term_view_combo, self.term_filter_combo, self.lookup_button,
                       self.promote_term_button):
            widget.setEnabled(not composing)
        free = not busy and not composing
        self.choice_combo.setEnabled(free and can_choose)
        self.choice_button.setEnabled(free and can_choose)
        self.unchoice_button.setEnabled(free and can_remove)
        adopt = free and can_resolve and self.ambiguous_combo.count() > 0
        self.ambiguous_combo.setEnabled(adopt)
        self.ambiguous_adopt_button.setEnabled(adopt)
        self.ambiguous_ignore_button.setEnabled(free and can_resolve)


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
        self.rendered_revision = None
        self.has_rendered_summary = False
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

    @staticmethod
    def _issue_row_text(issue: sessions.LiveIssue, label: str) -> str:
        record = issue.issue
        return strings.MANUSCRIPT_ISSUE_ITEM.format(
            state=label,
            category=strings.MANUSCRIPT_CATEGORY.get(record["category"], record["category"]),
            source=" ".join(record["source_excerpt"].splitlines()) if record["source_excerpt"] else strings.MANUSCRIPT_ISSUE_NO_SIDE,
            target=" ".join(record["target_excerpt"].splitlines()) if record["target_excerpt"] else strings.MANUSCRIPT_ISSUE_NO_SIDE)

    @staticmethod
    def issue_position(issue: sessions.LiveIssue) -> tuple[bool, int, int]:
        span = issue.source_span or issue.target_span
        return issue.issue.get("confidence") == "low", issue.segment_index, span["start"] if span else 0

    def render_rows(self, summary, revision) -> None:
        self.rendered_revision = revision
        listed, covered, handled = summary.listed, summary.covered, summary.handled
        self.has_rendered_summary = bool(listed or covered)
        open_low = self.low_toggle.isChecked()
        hide_handled = not self.handled_toggle.isChecked()
        low = 0
        rows = []
        for issue, state in listed:
            confidence = issue.issue.get("confidence")
            done = state not in sessions.UNHANDLED
            if done and hide_handled:
                continue
            if confidence == "low":
                low += 1
                if not open_low:
                    continue
            folded, segment, start = self.issue_position(issue)
            rows.append(((folded, done, segment, start), issue, state))
        rows.sort(key=lambda item: item[0])
        self.l2_covered.setText(strings.MANUSCRIPT_L2_COVERED.format(count=covered))
        self.l2_covered.setVisible(bool(covered))
        self.low_toggle.setText((strings.MANUSCRIPT_L2_LOW_HIDE if open_low else strings.MANUSCRIPT_L2_LOW_SHOW)
                                .format(count=low))
        self.low_toggle.setIcon(icon("chevron-down" if open_low else "chevron-right"))
        self.low_toggle.setVisible(bool(low))
        self.l2_note.setVisible(bool(low) and not open_low)
        show_handled = not hide_handled
        self.handled_toggle.setText(
            (strings.MANUSCRIPT_L2_HANDLED_HIDE if show_handled else strings.MANUSCRIPT_L2_HANDLED_SHOW)
            .format(count=handled)
        )
        self.handled_toggle.setIcon(icon("chevron-down" if show_handled else "chevron-right"))
        self.handled_toggle.setVisible(bool(handled))
        # LiveIssue has identity semantics. The text on the model row names
        # the original excerpts, only the displayed decision can change.
        listing = self.semantic_list
        model_rows = []
        changed = len(rows) != listing.count()
        for position, (_, issue, state) in enumerate(rows):
            label = strings.MANUSCRIPT_ISSUE_STATE[state]
            row = listing.source_model.row_at(position)
            if row is None or row.row_id is not issue or row.state_label != label:
                row = ReviewRow(text=self._issue_row_text(issue, label), row_id=issue,
                                state=review_states.for_issue(state), state_label=label)
                changed = True
            model_rows.append(row)
        if changed:
            with QSignalBlocker(listing):
                listing.apply_rows(model_rows)
        listing.setVisible(bool(rows))

    def render_issue(self, issue: sessions.LiveIssue | None, review) -> None:
        widgets = (self.issue_confidence, self.issue_excerpts, self.issue_rationale, self.issue_suggestion,
                   self.issue_term_effect, self.issue_repair_preview, self.issue_notice)
        if issue is None:
            if self.semantic_list.count():
                self.issue_title.setText(strings.MANUSCRIPT_SEMANTIC_PROMPT)
            elif review.summary.handled and not review.summary.pending:
                self.issue_title.setText(strings.MANUSCRIPT_ALL_HANDLED)
            else:
                self.issue_title.setText("")
            self.issue_state.hide()
            for widget in widgets:
                widget.clear()
                widget.hide()
            for widget in (self.issue_alternative_button, self.accept_button, self.repair_preview_button,
                           self.adjust_button, self.ignore_button, self.semantic_promote_button, self.adjust_area):
                widget.hide()
            return
        record = issue.issue
        state = review.issue_state(issue)
        self.issue_title.setText(strings.MANUSCRIPT_CATEGORY.get(record["category"], record["category"]))
        self.issue_state.setText(strings.MANUSCRIPT_ISSUE_STATE[state])
        set_dynamic_property(self.issue_state, "reviewState", review_states.for_issue(state))
        self.issue_state.show()
        self.issue_confidence.setText(strings.MANUSCRIPT_CONFIDENCE.get(record["confidence"], record["confidence"]))
        self.issue_excerpts.setText(f'{record["source_excerpt"] or strings.MANUSCRIPT_ISSUE_NO_SIDE}\n'
                                    f'→ {record["target_excerpt"] or strings.MANUSCRIPT_ISSUE_NO_SIDE}')
        self.issue_rationale.setText(strings.MANUSCRIPT_ISSUE_RATIONALE.format(rationale=record["rationale"]))
        suggestion = record["suggestion"]
        alternatives = record["alternatives"]
        if suggestion is None or not alternatives:
            with QSignalBlocker(self.issue_alternative_button):
                self.issue_alternative_button.setChecked(False)
        option = review.selected_option(issue, self.issue_alternative_button.isChecked())
        if suggestion is not None and option is not None:
            self.issue_suggestion.setText(strings.MANUSCRIPT_ISSUE_SUGGESTION.format(
                old=suggestion["target_span"]["text"], new=option[0]))
            self.issue_term_effect.setText(strings.MANUSCRIPT_TERM_EFFECT.get(option[1], ""))
        else:
            self.issue_suggestion.clear()
            self.issue_term_effect.clear()
        if alternatives and suggestion is not None:
            self.issue_alternative_button.setText(
                strings.MANUSCRIPT_ISSUE_PRIMARY if self.issue_alternative_button.isChecked()
                else strings.MANUSCRIPT_ISSUE_ALTERNATIVE.format(new=alternatives[0]["replacement"]))
        result = review.session.report_for(issue)
        notices = [strings.MANUSCRIPT_HISTORY] if result and result.imported else []
        if record["suggestion_withheld"] is not None:
            notices.append(strings.MANUSCRIPT_ISSUE_WITHHELD)
        elif suggestion is None and issue.target_span is None:
            notices.append(strings.MANUSCRIPT_ISSUE_NO_TARGET)
        elif suggestion is None:
            notices.append(strings.MANUSCRIPT_ISSUE_NO_SUGGESTION)
        if state == sessions.STATE_STALE:
            notices.append(strings.MANUSCRIPT_ISSUE_STALE)
        elif state == sessions.STATE_NEEDS_RECONFIRM and issue.previous is not None:
            notices.append(strings.MANUSCRIPT_ISSUE_RECONFIRM.format(
                decision=strings.MANUSCRIPT_ISSUE_STATE[issue.previous["decision"]]))
        elif state == sessions.STATE_IGNORED_CARRIED:
            notices.append(strings.MANUSCRIPT_ISSUE_CARRIED)
        if issue.previously_applied and state in sessions.UNHANDLED:
            notices.append(strings.MANUSCRIPT_ISSUE_PREVIOUSLY_APPLIED)
        self.issue_notice.setText("\n".join(notices))
        alt_checked = self.issue_alternative_button.isChecked()
        preview = review.repair_preview_for(issue, alternative=alt_checked)
        if isinstance(preview, str):
            self.issue_repair_preview.setText(strings.MANUSCRIPT_REPAIR_PREVIEW_FAILED.format(reason=preview))
        elif preview is not None:
            self.issue_repair_preview.setText(tr.format_repair_preview(preview))
        else:
            self.issue_repair_preview.clear()
        for widget in widgets:
            widget.setVisible(bool(widget.text()))
        self.issue_alternative_button.setVisible(bool(alternatives) and suggestion is not None)
        for button in (self.adjust_button, self.ignore_button, self.semantic_promote_button):
            button.show()
        # suggestion_withheld leaves only adjust and ignore (plan §2.3).
        self.accept_button.setVisible(suggestion is not None)
        self.repair_preview_button.setVisible(
            suggestion is not None and review.targeted_repair_available()
            and not isinstance(preview, tr.TargetedRepairPreviewResult)
        )
        if not review.can_adjust(issue):
            self.adjust_area.hide()

    def set_busy(self, busy: bool, composing: bool, *, issue, review) -> None:
        free = not composing and not busy
        previewing = review.repair_preview_running()
        can_edit = free and not previewing and review.can_adjust(issue)
        self.accept_button.setEnabled(can_edit and review.can_accept(
            issue, alternative=self.issue_alternative_button.isChecked()))
        self.repair_preview_button.setText(
            strings.MANUSCRIPT_REPAIR_PREVIEW_RUNNING if previewing else strings.MANUSCRIPT_REPAIR_PREVIEW)
        self.repair_preview_button.setEnabled(
            can_edit and review.targeted_repair_available() and issue.issue["suggestion"] is not None)
        self.adjust_button.setEnabled(can_edit)
        self.ignore_button.setEnabled(free and review.can_ignore(issue))
        self.adjust_apply_button.setEnabled(can_edit)
        self.semantic_promote_button.setEnabled(not composing and issue is not None)
        self.semantic_list.setEnabled(not composing)


class SegmentsTrackWidget(QWidget):
    """Paragraph pairing & segment progress sub-track."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.rendered_revision = None
        self.setObjectName("inspectorBody")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self.segments_note = QLabel(strings.MANUSCRIPT_SEGMENTS_NOTE, self)
        self.segments_note.setObjectName("secondaryText")
        self.segments_note.setWordWrap(True)
        layout.addWidget(self.segments_note)

        self._changed_windows: set[int] | None = None
        self.segment_list = ModelListView(self)
        self.segment_list.set_uniform_rows(lines=2)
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
        self.segment_choices.set_uniform_rows()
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

    def set_busy(self, busy: bool, composing: bool, *, pair, records, reconfirmable, ready: bool) -> None:
        free = not busy and not composing
        self.translate_segment_button.setEnabled(ready and pair is not None)
        status = records[pair.index]["status"] if records and pair and pair.index < len(records) else "pending"
        self.finish_button.setEnabled(free and status in ("done", "stale"))
        self.next_pending_button.setEnabled(not composing)
        row = self.segment_choices.current_row_data()
        selected = row.user_data if row else None
        history = selected is not None and selected[0] == "history"
        self.segment_choice_action.setText(strings.MANUSCRIPT_SEGMENT_CHOICE_RESTORE if history
                                           else strings.MANUSCRIPT_TERM_CHOICE_RECONFIRM)
        self.segment_choice_action.setEnabled(bool(free and selected and pair and
                                                   (history or reconfirmable(pair.index, selected[1]))))
        self.segment_choice_remove.setEnabled(free and selected is not None and not history)

    def document_changed(self, review) -> None:
        if not review or review["window_structural_change"]:
            self._changed_windows = None
        elif self._changed_windows is not None:
            self._changed_windows.update(review["changed_windows"])

    def refresh_rows(self, pairs, statuses, make_row, changed_index=None):
        model = self.segment_list.source_model
        same = self.rendered_revision is pairs.revision
        # A document review covers every ready window. Only two consecutive
        # segmented revisions can share the unchanged rows of a native delta.
        segmented = pairs.doc.info["segmented"]
        changed = None
        if segmented and model.rowCount() == len(pairs):
            if same and changed_index is not None:
                changed = {changed_index}
            elif not same and self._changed_windows is not None:
                changed = self._changed_windows
                if changed_index is not None:
                    changed = changed | {changed_index}
        if changed is None:
            states = statuses(pairs)
            rows = [make_row(pair, state) for pair, state in zip(pairs, states, strict=True)]
            model.apply_rows(rows)
        else:
            states = None
            updated = [pairs[i] for i in sorted(changed)]
            for pair, state in zip(updated, statuses(updated), strict=True):
                model.update_row(pair.index, make_row(pair, state))
        self.rendered_revision = pairs.revision
        self._changed_windows = set() if segmented else None
        return states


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


@dataclass(frozen=True)
class _ScanDisplay:
    issues: tuple[clqa.ConsistencyIssue, ...]
    truncated: bool
    enabled: bool
    collisions: dict[str, str | clqa.KnownOfficialTerm]
    can_retry: bool
    feedback: str


class ConsistencyLqaCard(QFrame):
    """Pure client-side 0-LLM cross-segment consistency LQA card with single-step unify."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.rendered_revision = None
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
        layout.addWidget(self.issues_host)

        self._on_preview_jump: Callable[[clqa.DocSpan | None, clqa.DocSpan | None], None] | None = None
        self._on_preview_apply: Callable[[tuple[int, ...]], None] | None = None
        self._on_preview_recheck: Callable[[], None] | None = None
        self._on_preview_cancel: Callable[[], None] | None = None
        self._on_preview_goto_official: Callable[[], None] | None = None
        self._render_key: _ScanDisplay | None = None
        self._sync_actions: Callable[[], None] | None = None
        self._has_scan_content: bool = False
        self.hide()

    def reset(self) -> None:
        self._snapshot = self._render_key = self.rendered_revision = None
        self._on_unify = self._on_jump = self._on_retry = self._sync_actions = None
        self._clear_issues()
        self._has_scan_content = False
        self.feedback_label.clear()
        self.review_changed_host.hide()
        self.clear_preview()

    def clear_scan_results(self) -> None:
        """Clear stale scan issue cards while keeping any active preview or post-apply review bar."""
        self._snapshot = self._render_key = self.rendered_revision = None
        self._on_unify = self._on_jump = self._on_retry = self._sync_actions = None
        self._clear_issues()
        self.issues_host.hide()
        self.title_label.hide()
        self.note_label.hide()
        self._has_scan_content = bool(self.feedback_label.text())
        self._sync_visibility()

    def _clear_issues(self, *, keep_picker: bool = False) -> None:
        while self._issues_layout.count() > int(keep_picker):
            item = self._issues_layout.takeAt(int(keep_picker))
            if widget := item.widget():
                widget.setEnabled(False)
                widget.setParent(None)
                widget.deleteLater()

    @staticmethod
    def _format_segments(indices: tuple[int, ...]) -> str:
        shown = strings.MANUSCRIPT_CONSISTENCY_SEGMENT_JOINER.join(
            str(idx + 1) for idx in indices[:_CONSISTENCY_SEGMENTS_SHOWN]
        )
        if len(indices) <= _CONSISTENCY_SEGMENTS_SHOWN:
            return shown
        return strings.MANUSCRIPT_CONSISTENCY_SEGMENTS_ELLIPSIS.format(shown=shown)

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
                button = _ElidingButton(label)
                button.setObjectName("commandButton")
                button.setAccessibleName(f"{name} · {label}")
                button.clicked.connect(
                    lambda _=False, p=place, b=button: b.isEnabled() and self._on_jump(p.source_span, p.target_span)
                )
                row.addWidget(button)
        else:
            number = ChevronSpinBox()
            number.setAccessibleName(strings.MANUSCRIPT_CONSISTENCY_OCCURRENCE.format(name=name))
            number.setRange(1, len(places))
            number.setSuffix(f" / {len(places)}")
            number.setWrapping(True)
            number.setKeyboardTracking(False)
            jump = _ElidingButton()
            jump.setObjectName("commandButton")
            number.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            row.addWidget(number)
            row.addWidget(jump)

            def go(_=None, *, reveal=True):
                place = places[number.value() - 1]
                jump.setText(strings.MANUSCRIPT_CONSISTENCY_JUMP_SEGMENT.format(n=place.segment_index + 1))
                if reveal and jump.isEnabled():
                    self._on_jump(place.source_span, place.target_span)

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
        # Actions always use the latest snapshot, even when the issues compare equal.
        self._on_unify, self._on_jump = on_unify, on_jump
        self._snapshot, self._on_retry = scan.snapshot, on_retry_collision
        self.issues_host.setEnabled(True)
        key = _ScanDisplay(scan.issues, scan.truncated, enabled, dict(collisions or {}),
                           on_retry_collision is not None, feedback_text)
        if self._render_key == key:
            return
        same_issues = self._render_key is not None and self._render_key.issues == scan.issues
        self._render_key = key
        self.issues_host.setVisible(bool(scan.issues))
        feedback = feedback_text or (strings.MANUSCRIPT_CONSISTENCY_TRUNCATED_NOTE if scan.truncated else "")
        self.feedback_label.setText(feedback)
        self.feedback_label.setVisible(bool(feedback))
        self.title_label.setText(strings.MANUSCRIPT_CONSISTENCY_TITLE.format(n=len(scan.issues)))
        self.title_label.setVisible(bool(scan.issues))
        self.note_label.setVisible(bool(scan.issues))
        self._has_scan_content = bool(scan.issues or feedback)
        self._sync_visibility()
        if same_issues:
            if self._sync_actions:
                self._sync_actions()
            return
        self._sync_actions = None
        previous = self.issues_host.findChild(ChevronComboBox)
        active = previous.currentText() if previous else ""
        old_row = previous.currentIndex() if previous else 0
        self._clear_issues()
        if not scan.issues:
            return

        groups: dict[str, list[clqa.ConsistencyIssue]] = {}
        for issue in scan.issues:
            groups.setdefault(issue.source, []).append(issue)
        picker = ChevronComboBox(self.issues_host)
        picker.setAccessibleName(strings.MANUSCRIPT_CONSISTENCY_PICK)
        picker.setSizeAdjustPolicy(ChevronComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        picker.addItems(list(groups))
        picker.setCurrentIndex(picker.findText(active) if active in groups else min(max(old_row, 0), len(groups) - 1))
        self._issues_layout.addWidget(picker)
        picker.setVisible(len(groups) > 1)

        def show_term(source):
            if not picker.isEnabledTo(self) or source not in groups:
                return
            self._clear_issues(keep_picker=True)
            card = QFrame(self.issues_host)
            card.setObjectName("consistencyItem")
            column = QVBoxLayout(card)
            column.setContentsMargins(8, 6, 8, 6)
            column.setSpacing(4)

            def label(text, style=""):
                line = QLabel(text, card)
                line.setObjectName(style)
                line.setTextFormat(Qt.TextFormat.PlainText)
                line.setWordWrap(True)
                line.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                column.addWidget(line)
                return line

            def button(text, click):
                btn = _ElidingButton(text, card)
                btn.setObjectName("secondaryButton")
                btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
                btn.setToolTip(text)
                btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
                btn.clicked.connect(lambda: btn.isEnabled() and click())
                column.addWidget(btn, 0, Qt.AlignmentFlag.AlignLeft)
                return btn

            candidate = label("")
            warning = label("", "noticeText")
            retry = button(
                strings.MANUSCRIPT_CONSISTENCY_RETRY_COLLISION, lambda: self._on_retry(source)
            )
            actions = []

            def preview(text, request, target):
                actions.append((button(text, lambda: self._on_unify(
                    replace(request, expected_snapshot=self._snapshot), source, target
                )), text))

            def sync_actions():
                display = self._render_key
                state = display.collisions.get(clqa._collision_key(source))
                notice = official = ""
                if isinstance(state, clqa.KnownOfficialTerm):
                    notice = strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source=source)
                    if state.zh and state.en:
                        official = strings.MANUSCRIPT_CONSISTENCY_CANDIDATE.format(zh=state.zh, en=state.en)
                elif state:
                    notice = strings.MANUSCRIPT_CONSISTENCY_WARNINGS[state].format(source=source)
                for line, text in ((candidate, official), (warning, notice)):
                    line.setText(text)
                    line.setVisible(bool(text))
                can_retry = state in ("failed", "unready") and display.can_retry
                retry.setVisible(can_retry)
                retry.setEnabled(can_retry and display.enabled)
                for btn, text in actions:
                    btn.setEnabled(display.enabled and not display.truncated and state is None)
                    btn.setToolTip(notice or text)

            for issue in groups[source]:
                if isinstance(issue, clqa.SourceInconsistencyIssue):
                    label(strings.MANUSCRIPT_CONSISTENCY_SUMMARY_INCONSISTENCY.format(
                        source=source, n=len(issue.variants)))
                    for variant in issue.variants:
                        preview(strings.MANUSCRIPT_CONSISTENCY_UNIFY_TO.format(target=variant.display),
                                clqa.ConsistencyPropagationRequest(
                                    kind=issue.kind, source=source, chosen_target=variant.display,
                                    segment_indices=issue.segment_indices,
                                ), variant.display)
                        self._add_places(column, variant.occurrences, variant.display)
                else:
                    avoid = issue.entry_kind == "avoid"
                    template = (strings.MANUSCRIPT_CONSISTENCY_SUMMARY_GLOSSARY_AVOID if avoid
                                else strings.MANUSCRIPT_CONSISTENCY_SUMMARY_GLOSSARY)
                    label(template.format(source=source, target=issue.expected_target))
                    if not avoid:
                        preview(strings.MANUSCRIPT_CONSISTENCY_APPLY_GLOSSARY.format(target=issue.expected_target),
                                clqa.ConsistencyPropagationRequest(
                                    kind=issue.kind, source=source, entry_id=issue.entry_id,
                                    raw_target=issue.raw_target, expected_target=issue.expected_target,
                                    entry_kind=issue.entry_kind, segment_indices=issue.segment_indices,
                                ), issue.expected_target)
                    self._add_places(column, issue.segments, source)
            self._issues_layout.addWidget(card)
            self._sync_actions = sync_actions
            sync_actions()

        picker.currentTextChanged.connect(show_term)
        show_term(picker.currentText())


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

    def _render_findings(self, report: sf.SubtitleQaReport) -> None:
        rows: list[ReviewRow] = []
        for idx, finding in enumerate(report.findings):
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
        self._render_findings(report)
        self.show()

    def render_error(
        self,
        message: str,
        *,
        on_jump: Callable[[sf.SubtitleQaFinding], None] | None = None,
    ) -> None:
        self._on_jump = on_jump
        self.summary_label.setText(message)
        set_dynamic_property(self.summary_label, "pass", False)
        set_dynamic_property(self, "tone", "warn")
        self.findings_list.set_rows(())
        self.findings_list.hide()
        self.show()

    def invalidate(self) -> None:
        """Drop the old report/findings/jump state while a new scan is pending."""
        self._on_jump = None
        self.summary_label.setText(strings.SUBTITLE_QA_CHECKING)
        set_dynamic_property(self.summary_label, "pass", False)
        set_dynamic_property(self, "tone", "neutral")
        self.findings_list.set_rows(())
        self.findings_list.hide()

    def reset(self) -> None:
        """Forget this document's card state, including the errors-only filter."""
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
