"""Review and reference controls hosted by the manuscript workbench."""
from functools import partial

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import strings
from .icons import icon
from .knowledge_panel import KnowledgePanel
from .prompt_references_panel import PromptReferencesPanel, RetrievalControlBar
from .termbase_dialog import MyTermsPanel
from .tm_panel import TranslationMemoryPanel

# Precedents (the owner's earlier choices in this manuscript) go with both
# translation and semantic review by default, as on the Web, because the
# Core evaluation's M' gates (same-sense reuse, led astray) were met with
# them (C2 receipt, round 1). Re-read the receipt when the Core pin moves.
PRECEDENTS_DEFAULT_ON = True


class InspectorPanelMixin:
    def _build_inspector(self) -> None:
        """The review inspector: its header and every panel under it."""
        self.inspector = QFrame(self)
        self.inspector.setObjectName("reviewInspector")
        self.inspector.setMinimumWidth(260)
        self.inspector.setMaximumWidth(330)
        inspector_layout = QVBoxLayout(self.inspector)
        inspector_layout.setContentsMargins(0, 0, 0, 0)
        inspector_layout.setSpacing(0)
        inspector_header = QFrame(self.inspector)
        inspector_header.setObjectName("editorHeader")
        inspector_heading = QHBoxLayout(inspector_header)
        inspector_heading.setContentsMargins(14, 4, 8, 4)
        heading = QLabel(strings.MANUSCRIPT_PANEL_TITLE, inspector_header)
        heading.setObjectName("contextTitle")
        self.finding_count = QLabel(inspector_header)
        inspector_heading.addWidget(heading, 1)
        inspector_heading.addWidget(self.finding_count)
        inspector_layout.addWidget(inspector_header)
        inspector_scroll = QScrollArea(self.inspector)
        inspector_scroll.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        inspector_scroll.setWidgetResizable(True)
        inspector_body = QWidget(inspector_scroll)
        inspector_body.setObjectName("inspectorBody")
        details = QVBoxLayout(inspector_body)
        details.setContentsMargins(16, 14, 16, 16)
        details.setSpacing(12)
        self.mismatch_banner = QFrame(inspector_body)
        self.mismatch_banner.setObjectName("reviewStatus")
        self.mismatch_banner.setProperty("tone", "warn")
        self.mismatch_banner.hide()
        mismatch_layout = QVBoxLayout(self.mismatch_banner)
        mismatch_layout.setContentsMargins(12, 8, 12, 10)
        mismatch_layout.setSpacing(6)
        self.mismatch_label = QLabel(self.mismatch_banner)
        self.mismatch_label.setObjectName("statusText")
        self.mismatch_label.setWordWrap(True)
        self.jump_mismatch_button = QPushButton(strings.MANUSCRIPT_JUMP_MISMATCH, self.mismatch_banner)
        self.jump_mismatch_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.jump_mismatch_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.jump_mismatch_button.setToolTip(f"{strings.MANUSCRIPT_JUMP_MISMATCH}（Ctrl+Shift+M）")
        self.jump_mismatch_button.clicked.connect(self._jump_first_mismatch)
        mismatch_layout.addWidget(self.mismatch_label)
        mismatch_layout.addWidget(self.jump_mismatch_button, 0, Qt.AlignmentFlag.AlignLeft)
        details.addWidget(self.mismatch_banner)
        self.review_status = QFrame(inspector_body)
        self.review_status.setObjectName("reviewStatus")
        self.review_status.setProperty("tone", "neutral")
        self.review_status.hide()
        status_layout = QVBoxLayout(self.review_status)
        status_layout.setContentsMargins(12, 8, 12, 10)
        status_layout.setSpacing(6)
        self.semantic_progress.setParent(self.review_status)
        status_layout.addWidget(self.semantic_progress)
        self.review_progress = QProgressBar(self.review_status)
        self.review_progress.setObjectName("progressLine")
        self.review_progress.setTextVisible(False)
        self.review_progress.hide()
        status_layout.addWidget(self.review_progress)
        details.addWidget(self.review_status)
        tracks = QHBoxLayout()
        tracks.setSpacing(4)
        for button in (self.terms_track_button, self.semantic_track_button, self.segments_track_button):
            tracks.addWidget(button)
        tracks.addStretch(1)
        details.addLayout(tracks)
        self.track_stack = QStackedWidget(inspector_body)
        self.track_stack.addWidget(self._terms_track)
        self.track_stack.addWidget(self.semantic_page)
        self.track_stack.addWidget(self.segments_page)
        details.addWidget(self.track_stack)
        details.addWidget(self.conflict_label)
        details.addWidget(self.conflict_list)
        details.addWidget(self.remove_choice_button)
        details.addWidget(self.resolve_conflicts_save_button)
        details.addWidget(self.export_prose_button)
        # Keep the active review above optional reference material.
        self.my_terms = MyTermsPanel(self._termbase_store, inspector_body)
        self.my_terms.manage_requested.connect(self.show_termbase_dialog)
        details.addWidget(self.my_terms)
        self._refresh_my_terms()
        # Confirmed translations for the segment at the caret: beside the terms,
        # because both are references read from local files while translating.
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
        self.retrieval_bar = RetrievalControlBar(
            inspector_body, show_local_only_note=True, compact=True, show_memory_toggle=True
        )
        self.retrieval_bar.memory_check.toggled.connect(self._on_memory_toggle_changed)
        details.addWidget(self.retrieval_bar)
        # The document's character profiles (v7) and the compatible-copy export:
        # both are document-level, so they sit beside the retrieval controls.
        details.addWidget(self.entity_profiles_bar)
        self.prompt_references_panel = PromptReferencesPanel(inspector_body, compact=True, expanded=True)
        self.prompt_references_panel.clear_requested.connect(self._clear_prompt_references)
        self.prompt_references_panel.scope_changed.connect(self._on_prompt_ref_scope_changed)
        details.addWidget(self.prompt_references_panel)
        self.knowledge_panel = KnowledgePanel(
            self._api_client,
            inspector_body,
            compact=True,
            collapsible=True,
            expanded=False,
        )
        self.knowledge_panel.toggle_button.toggled.connect(self._on_knowledge_panel_toggled)
        details.addWidget(self.knowledge_panel)
        # Keep review visible while switching reference material. Programmatic
        # expansion (e.g. after a confirmation) remains independent.
        references = (self.my_terms, self.tm_panel, self.prompt_references_panel, self.knowledge_panel)

        def focus_reference(current):
            if current.toggle_button.isChecked():
                for panel in references:
                    if panel is not current:
                        panel.set_expanded(False)

        for panel in references:
            panel.toggle_button.clicked.connect(partial(focus_reference, panel))

        details.addWidget(self.layers_card)
        details.addWidget(self.consistency_card)
        details.addWidget(self.subtitle_qa_card)
        self.details_button = QPushButton(strings.MANUSCRIPT_DETAILS, inspector_body)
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
        more.addWidget(self.finding_rule)
        more.addWidget(self.finding_positions)
        more.addWidget(self.history_label)
        more.addWidget(self.auto_align_button)
        more.addWidget(self.export_report_button)
        self.request_id_label.setObjectName("secondaryText")
        self.request_id_label.setWordWrap(True)
        more.addWidget(self.request_id_label)
        self.precedents_check = QCheckBox(strings.MANUSCRIPT_USE_PRECEDENTS, self.more_details)
        self.precedents_check.setChecked(PRECEDENTS_DEFAULT_ON)
        self.precedents_check.toggled.connect(self._controller.translator.sync_edits)
        self.precedents_check.hide()
        more.addWidget(self.precedents_check)
        self.more_details.hide()
        self.details_button.toggled.connect(self.more_details.setVisible)
        details.addWidget(self.more_details)
        details.addStretch(1)
        inspector_scroll.setWidget(inspector_body)
        inspector_layout.addWidget(inspector_scroll, 1)
