"""Review and reference controls hosted by the manuscript workbench."""

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .. import strings
from .icons import icon
from .knowledge_panel import KnowledgePanel
from .prompt_references_panel import PromptReferencesPanel, RetrievalControlBar
from .review_tracks import _ElidingButton
from .termbase_dialog import MyTermsPanel
from .tm_panel import TranslationMemoryPanel

# Precedents (the owner's earlier choices in this manuscript) go with both
# translation and semantic review by default, as on the Web, because the
# Core evaluation's M' gates (same-sense reuse, led astray) were met with
# them (C2 receipt, round 1). Re-read the receipt when the Core pin moves.
PRECEDENTS_DEFAULT_ON = True
TRACK_TERMS, TRACK_SEMANTIC, TRACK_SEGMENTS = 0, 1, 2


class InspectorPanelMixin:
    def _inspector_page(self, title: str) -> QScrollArea:
        page = QScrollArea()
        page.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        page.setWidgetResizable(True)
        body = QWidget()
        body.setObjectName("inspectorBody")
        layout = QVBoxLayout(body)
        layout.setContentsMargins(8, 12, 8, 16)
        layout.setSpacing(12)
        page.setWidget(body)
        self.inspector.addTab(page, title)
        return page

    def _open_inspector(self, page: QScrollArea, card: QWidget | None = None) -> None:
        self.inspector.setCurrentWidget(page)
        if self.inspector.isHidden():
            self.set_inspector_visible(True)
        if card is not None:
            # Wait for Qt to lay out the newly visible card before scrolling.
            QTimer.singleShot(0, card, lambda: page.ensureWidgetVisible(card, 0, 12))

    def _build_inspector(self) -> None:
        self.inspector = QTabWidget(self)
        self.inspector.setObjectName("reviewInspector")
        self.inspector.setAccessibleName(strings.MANUSCRIPT_PANEL_TITLE)
        self.inspector.setMinimumWidth(260)
        self.inspector.setMaximumWidth(330)
        self.inspector.setDocumentMode(True)
        self.inspector.tabBar().setExpanding(True)
        self.inspector_scroll = self._inspector_page("审校")
        self.reference_scroll = self._inspector_page("参考")
        self.memory_scroll = self._inspector_page("记忆")
        inspector_body = self.inspector_scroll.widget()
        details = inspector_body.layout()
        self.review_status = QFrame(inspector_body)
        self.review_status.setObjectName("reviewStatus")
        self.review_status.setProperty("tone", "neutral")
        self.review_status.hide()
        status_layout = QVBoxLayout(self.review_status)
        status_layout.setContentsMargins(12, 8, 12, 10)
        status_layout.setSpacing(6)
        status_layout.addWidget(self.semantic_page.semantic_progress)
        self.check_screened_button = QPushButton(self.review_status)
        self.check_screened_button.hide()
        self.check_screened_button.clicked.connect(self._check_screened)
        status_layout.addWidget(self.check_screened_button)
        self.review_progress = QProgressBar(self.review_status)
        self.review_progress.setObjectName("progressLine")
        self.review_progress.setTextVisible(False)
        self.review_progress.hide()
        status_layout.addWidget(self.review_progress)
        details.addWidget(self.review_status)
        details.addWidget(self.report_label)
        tracks = QHBoxLayout()
        tracks.setSpacing(2)
        for button in (self.terms_track_button, self.semantic_track_button, self.segments_track_button):
            tracks.addWidget(button)
        tracks.addStretch(1)
        self.finding_count = QLabel(inspector_body)
        self.finding_count.setObjectName("secondaryText")
        navigation = QVBoxLayout()
        navigation.setSpacing(2)
        navigation.addLayout(tracks)
        navigation.addWidget(self.finding_count, 0, Qt.AlignmentFlag.AlignRight)
        details.addLayout(navigation)
        # Only the selected track contributes height to the scroll area.
        for index, track in enumerate((self.terms_page, self.semantic_page, self.segments_page)):
            button = self.track_group.button(index)
            details.addWidget(track)
            track.setVisible(button.isChecked())
            button.toggled.connect(track.setVisible)
        details.addWidget(self.layers_card)
        self.terms_page.layout().addWidget(self.consistency_card)
        self.terms_track_button.toggled.connect(self.layers_card.consistency_overview.setVisible)
        self.terms_track_button.toggled.connect(self._flush_terms)
        details.addWidget(self.subtitle_qa_card)
        self.details_button = _ElidingButton(strings.MANUSCRIPT_DETAILS, inspector_body)
        self.details_button.setObjectName("commandButton")
        self.details_button.setCheckable(True)
        self.details_button.setIcon(icon("chevron-right"))
        self.details_button.setIconSize(QSize(16, 16))
        self.details_button.toggled.connect(
            lambda shown: self.details_button.setIcon(icon("chevron-down" if shown else "chevron-right")))
        details.addWidget(self.details_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.more_details = QWidget(inspector_body)
        self.more_details.setObjectName("inspectorBody")
        more = QVBoxLayout(self.more_details)
        more.setContentsMargins(0, 0, 0, 0)
        more.addWidget(self.terms_page.finding_rule)
        more.addWidget(self.terms_page.finding_positions)
        more.addWidget(self.history_label)
        more.addWidget(self.export_report_button)
        self.request_id_label.setObjectName("secondaryText")
        self.request_id_label.setWordWrap(True)
        more.addWidget(self.request_id_label)
        self.copy_request_button = QPushButton(strings.REQUEST_ID_COPY_BUTTON, self.more_details)
        self.copy_request_button.clicked.connect(
            lambda: QApplication.clipboard().setText(self.copy_request_button.property("requestId") or "")
        )
        self.copy_request_button.hide()
        more.addWidget(self.copy_request_button)
        self.precedents_check = QCheckBox(strings.MANUSCRIPT_USE_PRECEDENTS, self.more_details)
        self.precedents_check.setChecked(PRECEDENTS_DEFAULT_ON)
        self.precedents_check.toggled.connect(self._controller.translator.sync_edits)
        self.precedents_check.hide()
        more.addWidget(self.precedents_check)
        self.more_details.hide()
        self.details_button.toggled.connect(self.more_details.setVisible)
        details.addWidget(self.more_details)

        inspector_body = self.reference_scroll.widget()
        details = inspector_body.layout()
        self.prompt_references_panel = PromptReferencesPanel(inspector_body, compact=True, expanded=True)
        self.prompt_references_panel.clear_requested.connect(self._clear_prompt_references)
        self.prompt_references_panel.clear_requested.connect(self._refresh_my_terms)
        self.prompt_references_panel.scope_changed.connect(self._on_prompt_ref_scope_changed)
        details.addWidget(self.prompt_references_panel)
        self.knowledge_panel = KnowledgePanel(
            self._api_client,
            inspector_body,
            on_open_settings=self.connect_requested.emit,
            on_enter_token=self._on_enter_token,
        )
        self.knowledge_panel.toggle_button.toggled.connect(self._on_knowledge_panel_toggled)
        details.addWidget(self.knowledge_panel)
        self.my_terms = MyTermsPanel(self._termbase_store, inspector_body)
        self.my_terms.manage_requested.connect(self.show_termbase_dialog)
        details.addWidget(self.my_terms)
        self._refresh_my_terms()
        details.addWidget(self.entity_profiles_bar)

        inspector_body = self.memory_scroll.widget()
        details = inspector_body.layout()
        self.tm_panel = TranslationMemoryPanel(self._translation_memory, inspector_body)
        self.tm_panel.manage_requested.connect(self.show_tm_dialog)
        self.tm_panel.apply_requested.connect(self._apply_tm_match)
        self.tm_panel.confirm_requested.connect(self._confirm_segment_to_memory)
        self.tm_panel.check_requested.connect(self._check_memory_reuse)
        self.tm_panel.fill_requested.connect(self._fill_from_memory)
        details.addWidget(self.tm_panel)
        # One-click term promotion after a TM confirmation: a quiet bar under
        # the memory panel, never a dialog. It writes only when its button is
        # pressed and disappears on the next edit or segment change.
        self.tm_promote_bar = QFrame(inspector_body)
        self.tm_promote_bar.setObjectName("tmPromoteBar")
        promote_layout = QVBoxLayout(self.tm_promote_bar)
        promote_layout.setContentsMargins(10, 6, 10, 6)
        promote_layout.setSpacing(6)
        self.tm_promote_label = QLabel(self.tm_promote_bar)
        self.tm_promote_label.setObjectName("secondaryText")
        self.tm_promote_label.setTextFormat(Qt.TextFormat.PlainText)
        self.tm_promote_label.setWordWrap(True)
        promote_layout.addWidget(self.tm_promote_label)
        promote_actions = QHBoxLayout()
        promote_actions.setContentsMargins(0, 0, 0, 0)
        promote_actions.setSpacing(6)
        self.tm_promote_button = QPushButton(self.tm_promote_bar)
        self.tm_promote_button.setObjectName("secondaryButton")
        self.tm_promote_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.tm_promote_button.clicked.connect(self._promote_tm_candidate_to_termbase)
        self.tm_promote_dismiss_button = QPushButton(strings.TM_PROMOTE_DISMISS_BUTTON, self.tm_promote_bar)
        self.tm_promote_dismiss_button.setObjectName("secondaryButton")
        self.tm_promote_dismiss_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.tm_promote_dismiss_button.clicked.connect(self._dismiss_tm_promote_bar)
        promote_actions.addWidget(self.tm_promote_button)
        promote_actions.addWidget(self.tm_promote_dismiss_button)
        promote_actions.addStretch(1)
        promote_layout.addLayout(promote_actions)
        self.tm_promote_bar.hide()
        details.addWidget(self.tm_promote_bar)
        self._refresh_tm_panel()
        self.retrieval_bar = RetrievalControlBar(inspector_body)
        self.retrieval_bar.memory_check.toggled.connect(self._on_memory_toggle_changed)
        details.addWidget(self.retrieval_bar)
        self.retrieval_bar.include_check.clicked.connect(self._show_requested_references)

        for page in (self.inspector_scroll, self.reference_scroll, self.memory_scroll):
            page.widget().layout().addStretch(1)
        self.inspector.currentChanged.connect(self._flush_deferred_inspector_refresh)

    def _show_requested_references(self, checked: bool) -> None:
        if checked and (self._has_prompt_references() or self.prompt_references_panel.record is not None):
            self.prompt_references_panel.set_expanded(True)
            self._open_inspector(self.reference_scroll, self.prompt_references_panel)

    def _finish_inspector_layout(self) -> None:
        self._inspector_layout_pending = False
        if self._recenter_editors_after_layout:
            self._recenter_editors_after_layout = False
            with self.scroll_sync.suspended():
                self.source_edit.ensureCursorVisible()
                self.target_edit.ensureCursorVisible()

    def set_inspector_visible(self, visible: bool) -> None:
        was_hidden = self.inspector.isHidden()
        self._inspector_requested = visible
        self.inspector.setVisible(visible)
        if visible:
            if was_hidden:
                self._inspector_layout_pending = True
                self._recenter_editors_after_layout = False
                QTimer.singleShot(0, self, self._finish_inspector_layout)
            self._flush_deferred_inspector_refresh()
        else:
            self._inspector_layout_pending = self._recenter_editors_after_layout = False
        self._update_inspector_button()

    def _flush_deferred_inspector_refresh(self) -> None:
        """Compute deferred inspector-only cards once the visible tab needs them."""
        if self.reference_scroll.isVisibleTo(self):
            self._refresh_my_terms(derived=True)
            if self._prompt_refs_dirty:
                self._render_prompt_references()
        elif self.memory_scroll.isVisibleTo(self):
            self._refresh_tm_panel(following=True)
        elif self.inspector_scroll.isVisibleTo(self):
            self._refresh_review(opening=True)

    def _update_inspector_button(self) -> None:
        showing = not self.inspector.isHidden()
        description = strings.MANUSCRIPT_INSPECTOR_HIDE if showing else strings.MANUSCRIPT_INSPECTOR_SHOW
        self.inspector_button.setIcon(icon("panel-right-close" if showing else "panel-right-open"))
        self.inspector_button.setIconSize(QSize(18, 18))
        self.inspector_button.setToolTip(description)
        self.inspector_button.setAccessibleName(description)
