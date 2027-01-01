"""Local manuscript workbench backed by the shared review API.

A QTextDocument normalises several characters. LosslessEditor retains the
original text and maps each real edit through the document's UTF-16 offsets;
opening and saving without editing therefore does not rewrite a manuscript.

The editor renders document and review state. TranslationRunner and
ReviewCoordinator own their tasks and validate asynchronous results.
"""
from __future__ import annotations

import asyncio
import bisect
import hashlib
import logging
import re
import unicodedata
import weakref
from collections import Counter
from collections.abc import Callable, Hashable, Iterator, Mapping
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from time import monotonic
from dataclasses import replace
from typing import Any

from PySide6.QtCore import QEvent, QLockFile, QSignalBlocker, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMenu, QMessageBox, QPushButton,
    QSizePolicy, QSplitter, QVBoxLayout, QWidget,
)

from .. import consistency_lqa as clqa
from .. import knowledge
from .. import official_collisions as oc
from .. import segment_records as sr
from .. import semantic, strings
from .. import structured_formats as sf
from .. import translation_memory as tm
from ..api import MetaResult
from ..client_factory import DirectClient
from ..config import MAX_PANEL_WIDTH, MIN_PANEL_WIDTH
from ..errors import ClientError
from ..file_io import atomic_writer
from . import error_presentation
from .error_presentation import SEVERITY_INFO, SEVERITY_WARN
from .. import semantic_session as sessions
from ..document.edit_store import MemoryPair
from ..document.ownership import Document, translation_of
from ..document.state import file_fields, freeze
from ..document_controller import DocumentRunController
from ..document_edits import (
    REASON_FAILED, REASON_FULL, REASON_NOT_APPLICABLE, REASON_RECONFIRM,
    REASON_REJECTED, REASON_STALE, REASON_UNSAFE_REPAIR, CommandOutcome, EditOutcome, copy_payload,
)
from ..manuscript import (
    MAX_SEGMENT_CHOICE_HISTORY, WorkfileError, choice_conflict_groups,
    empty_workfile, load_workfile_with_digest,
    sanitize_duplicate_choices,
)
from ..recovery import (LEGACY_DRAFT_NAME, REFUSED, DraftOffer, DraftWriter, RecoveryState, claim_draft,
                        offer_draft, save_recovery)
from ..segmentation import (
    SEGMENT_LIMIT, STATUS_NEEDS_MANUAL_SPLIT, STATUS_READY, STATUS_UNPAIRED_TARGET, STATUS_UNTRANSLATED,
)
from ..services.dictionary_bootstrap import STATE_ERROR
from ..services.provenance_service import DictionaryProvenanceService
from ..services.translation_runner import blank as _blank
from ..services.workspace_io import (
    MAX_IMPORT_BYTES as MAX_IMPORT_BYTES,
    STRUCTURED_SUFFIXES as _STRUCTURED_SUFFIXES,
    TEXT_SUFFIXES as _TEXT_SUFFIXES,
    atomic_write_bytes,
    build_proofsheet_export,
    build_prose_export,
    build_structured_export,
    format_envelope_payload,
    has_recovery_content,
    is_report_file,
    read_import_text,
    read_json_import,
    read_structured_import,
    render_report_markdown,
    restore_structured_envelope,
    save_manuscript_file,
    structured_error_text,
)
from .. import targeted_review as tr
from ..termbase import (
    TermPromotionCandidate,
    TermbaseEntry,
    TermbaseError,
    TermbaseStore,
    extract_term_promotion_candidate,
)
from . import review_states
from .components import Banner, ChevronComboBox, ElidedLabel, KindBadge, TranslationPreview, set_dynamic_property
from .pairing import PairingDialog
from .entity_profiles_dialog import EntityProfilesDialog
from .editor_widget import LosslessEditor
from .find_bar import FindReplaceBar
from .icons import icon
from .context_popover import inspect_selection
from .inspector_panel import InspectorPanelMixin, PRECEDENTS_DEFAULT_ON as PRECEDENTS_DEFAULT_ON
from .review_models import ModelListView, ReviewRow
from .review_tracks import (
    ConsistencyLqaCard,
    LayersCardWidget,
    SemanticTrackWidget,
    SegmentsTrackWidget,
    SubtitleQaCard,
    TermsTrackWidget,
    _ElidingButton,
)
from .scroll_sync import ScrollSync
from .structured_columns_dialog import StructuredColumnsDialog
from .term_report_view import TermReportMixin
from .termbase_dialog import TermbaseDialog, refusal_text as termbase_refusal_text
from .terms_view import ManuscriptLookupContext
from .tm_dialog import TranslationMemoryDialog, refusal_text as tm_refusal_text
from .tm_panel import ActiveSegment, ReuseSummary, stale_labels
# Re-exported: the adapter is the view's ``document_controller.WorkbenchHost``,
# and it stays importable from here for anything that names it by this module.
from .workbench_host_adapter import _WorkbenchHostAdapter

TRACK_TERMS, TRACK_SEMANTIC, TRACK_SEGMENTS = 0, 1, 2


def _structured_kind_label(kind: str) -> str:
    """What an imported structured file is, for a status line."""
    return strings.STRUCTURED_KIND_LABELS.get(kind, kind)


def _span_mapping(span: clqa.DocSpan | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(span, Mapping):
        return {"start": span["start"], "end": span["end"], "text": span["text"]}
    return {"start": span.start, "end": span.end, "text": span.text}


# The status filter a new document starts on; the keys it lists against are
# ``term_report_view.TERM_FILTER_KEYS``, beside the code that reads them.
_DEFAULT_TERM_FILTER = "unhandled"
# Tries in a row without a draft on disk before the person is told. A write the
# system refuses outright is told at once.
_DRAFT_MISSES_TOLD = 3
_DRAFT_RETRIES_MS = (3000, 15000, 60000)
_DRAFT_COOLDOWN = 60


class _ManuscriptNotice(ElidedLabel):
    """Reserve space only when there is feedback to read."""

    def text(self) -> str:
        """Status comparisons and follow-up messages need the unabridged notice."""
        return self.full_text()

    def setText(self, text: str) -> None:  # noqa: N802
        self.set_full_text(text)
        self.setVisible(bool(text) and text not in (
            strings.MANUSCRIPT_REPORT_NOTE, strings.MANUSCRIPT_NO_REPORT, strings.MANUSCRIPT_UNSAVED,
        ))


class _SaveConflict(Exception):
    """The selected file no longer matches the window's copy."""


def _disk_digest(path: Path) -> bytes | None:
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").digest()
    except FileNotFoundError:
        return None


@contextmanager
def _guard_replacement(path: Path, expected: bytes | None) -> Iterator[None]:
    lock = QLockFile(str(path) + ".lock")
    if not lock.tryLock(0):
        raise OSError(strings.MANUSCRIPT_LOCK_FAILED)
    try:
        if _disk_digest(path) != expected:
            raise _SaveConflict(strings.MANUSCRIPT_DISK_CHANGED)
        yield
    finally:
        lock.unlock()


class ManuscriptView(TermReportMixin, InspectorPanelMixin, QWidget):
    """The manuscript workbench.

    ``TermReportMixin`` (``term_report_view``) owns the terms tab: a report's
    findings, group headers and status filters. ``_WorkbenchHostAdapter``
    (``workbench_host_adapter``) is the Qt boundary a run sees.
    """

    _draft_finished = Signal(object)
    documentChanged = Signal()
    lookup_requested = Signal(str)
    manuscript_lookup_requested = Signal(object)
    # File continuity: the owner of the config (MainWindow) keeps the recent
    # list; the view only reports. `documentLeaving` fires after the discard
    # was settled and before the old document is replaced, so work_position()
    # still describes it.
    documentLeaving = Signal()
    documentSaved = Signal()
    documentOpened = Signal(str)
    # The status bar's facts (counts, the caret's segment, the dictionary)
    # changed; sent at most once per caret or typing pause.
    workbenchStatusChanged = Signal()
    # A live /v1/reviews response disagreed with the cached /v1/meta snapshot;
    # MainWindow triggers a non-destructive silent refresh while keeping known meta.
    serviceMetaRefreshRequested = Signal()
    # Keep term lookup in sync without a second capabilities request.
    capabilitiesChanged = Signal(object)
    connect_requested = Signal()

    def __init__(
        self,
        api_client,
        parent: QWidget | None = None,
        *,
        recovery_path: Path | None = None,
        termbase_store: TermbaseStore | None = None,
        translation_memory: tm.TranslationMemory | None = None,
        on_open_settings: Callable[[], None] | None = None,
        on_enter_token: Callable[[], None] | None = None,
        on_send_user_memory_toggled: Callable[[bool], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_open_settings = on_open_settings
        self._on_enter_token = on_enter_token
        self._on_send_user_memory_toggled = on_send_user_memory_toggled
        self._init_state(api_client, recovery_path=recovery_path, termbase_store=termbase_store,
                         translation_memory=translation_memory)
        self._build_editors()
        self._build_review_commands()
        self._build_term_track()
        self._build_document_commands()
        self._build_workspace_widgets()
        self._finish_init()

    def _init_state(
        self,
        api_client,
        *,
        recovery_path: Path | None,
        termbase_store: TermbaseStore | None,
        translation_memory: tm.TranslationMemory | None,
    ) -> None:
        self._recovery_path = recovery_path
        # Personal references stay local unless both consent and the service capability allow them.
        self._termbase_store = termbase_store if termbase_store is not None else TermbaseStore()
        self._translation_memory = translation_memory
        # Offers are scoped to a confirmed edit of the current unit.
        self._tm_promote_candidate: TermPromotionCandidate | None = None
        self._tm_promote_segment = None
        self._drafts = DraftWriter()
        self._draft_lock = None  # held while this window's draft is on disk
        self._draft_misses = 0
        self._draft_job = None
        self._draft_pending = False
        self._draft_resume_at = 0.0
        self._closed = False
        self._draft_finished.connect(self._draft_result, Qt.ConnectionType.QueuedConnection)
        self._offer: DraftOffer | None = None  # another window's, on the banner
        self._recovery_timer = QTimer(self)
        self._recovery_timer.setSingleShot(True)
        self._recovery_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._recovery_timer.timeout.connect(self._retry_draft)
        self._controller = DocumentRunController(
            api_client,
            _WorkbenchHostAdapter(self),
            translation_memory=self._translation_memory,
        )
        self.provenance.set_callbacks(
            on_changed=self._on_provenance_changed,
            on_collisions_changed=self._on_official_collision_state_changed,
            on_collision_error=lambda message: self.status_label.setText(message),
            on_meta_refresh_requested=self.serviceMetaRefreshRequested.emit,
        )
        self._path: Path | None = None
        self._disk_baseline: tuple[Path, bytes | None] | None = None
        self._structured: sf.StructuredEnvelope | None = None
        self._terms: sr.TermReview | None = None
        self._term_summary: sr.TermSummary | None = None
        self._updating = False
        # Document history excludes report snapshots, saved baseline and path:
        # an edit undo must never erase a report added later or undo a save.
        # The steps themselves are the controller's (document_edits.EditHistory);
        # this half only supplies the editor's own view state.
        self._conflict_mode = False
        # Work position (see work_position): the editor last focused, an issue
        # fingerprint waiting for its review to come back, and a counter that
        # drops a deferred scroll restore once another document is open.
        self._last_side = "target"
        self._pending_issue_id: str | None = None
        self._restore_serial = 0
        self.setAcceptDrops(True)
        self._compact = None
        self._inspector_requested = False
        self._inspector_layout_pending = False
        self._recenter_editors_after_layout = False
        # Pairing a long manuscript is not free; typing never waits for it.
        self._derived_timer = QTimer(self)
        self._derived_timer.setSingleShot(True)
        self._derived_timer.setInterval(300)
        self._derived_timer.timeout.connect(self._refresh_derived)
        self._replacement_owner: tuple[Hashable | None, str, str] | None = None
        # Term inspector view mode ("grouped" default in long mode, "order" in short)
        # and status filter ("unhandled" default hiding confirmed noise).
        self._term_view_override: str | None = None
        # The save-failure list shows history choices instead of conflicts.
        self._history_removal = False
        # Subtitle QA is session-only: the selected preset is never written to
        # the manuscript, and the last report is just this render's result.
        self._subtitle_qa_preset: str | None = None
        self._subtitle_qa_key = None
        # Ephemeral in-memory prompt references (never written to manuscript files).
        self._document_prompt_ref: knowledge.PromptReferenceRecord | None = None
        self._segment_prompt_refs: dict[str, knowledge.PromptReferenceRecord] = {}
        self._prompt_ref_scope: str = "document"
        self._lookup_official_matches: tuple = ()
        self._document_token: int = 1
        self._consistency_scan: clqa.ConsistencyScanResult = clqa.EMPTY_CONSISTENCY_SCAN
        self._consistency_scan_task: asyncio.Task | None = None
        self._consistency_scan_revision: tuple[object, int] | None = None
        self._consistency_feedback: str = ""
        self._changed_review: tuple[object, tuple[int, ...]] | None = None
        self._segment_completed_cache: frozenset[int] | None = None
        self._active_termbase_dialog: TermbaseDialog | None = None

    def _build_editors(self) -> None:
        """The two texts, their scroll pairing and the caret-follow timer."""
        lookup_options = (
            (strings.MANUSCRIPT_LOOKUP_OFFICIAL_SMART, None),
            (strings.MANUSCRIPT_LOOKUP_OFFICIAL_LANG.format(lang=strings.TERMS_COLUMN_ZH), "zh"),
            (strings.MANUSCRIPT_LOOKUP_OFFICIAL_LANG.format(lang=strings.TERMS_COLUMN_EN), "en"),
            (strings.MANUSCRIPT_LOOKUP_OFFICIAL_LANG.format(lang=strings.TERMS_COLUMN_JA), "ja"),
            (strings.MANUSCRIPT_LOOKUP_OFFICIAL_LANG.format(lang=strings.TERMS_COLUMN_KO), "ko"),
        )
        options = dict(promote_label=strings.TERMBASE_PROMOTE_BUTTON,
                       lookup_label=strings.MANUSCRIPT_LOOKUP_OFFICIAL, lookup_options=lookup_options)
        self.source_edit = LosslessEditor(self, **options)
        self.target_edit = LosslessEditor(self, **options)
        self.source_edit.setPlaceholderText(strings.MANUSCRIPT_SOURCE_PLACEHOLDER)
        self.target_edit.setPlaceholderText(strings.MANUSCRIPT_TARGET_PLACEHOLDER)
        self.target_edit.side = "target"
        self.source_edit.translateRequested.connect(self._translate_range)
        self.scroll_sync = ScrollSync(
            self.source_edit, self.target_edit, lambda: self._controller.edits.ownership, self,
            paused=lambda: self.composing)
        # A caret that stops for 300 ms is followed in the segment and issue
        # lists; following never moves the caret or takes the focus.
        self._caret_side = "source"
        self._caret_timer = QTimer(self)
        self._caret_timer.setSingleShot(True)
        self._caret_timer.setInterval(300)
        self._caret_timer.timeout.connect(self._follow_caret)

        for editor in (self.source_edit, self.target_edit):
            editor.setMinimumSize(80, 36)
            editor.filesDropped.connect(self._files_dropped)
            editor.selectionMenu.connect(self._pair_menu)
            editor.focused.connect(lambda e=editor: setattr(self, "_last_side", e.side))
            editor.promoteRequested.connect(lambda e=editor: self._promote_from_editor(e.side))
            editor.lookupRequested.connect(
                lambda lang, e=editor: self.lookup_selection_in_terms(side=e.side, source_lang=lang)
            )
            editor.rawChanged.connect(lambda e=editor: self._on_edit(e))
            editor.undoRequested.connect(self._undo_replace)
            editor.redoRequested.connect(self._redo_edit)
            editor.compositionChanged.connect(self._on_composition_changed)
            editor.editRejected.connect(lambda: self.status_label.setText(strings.MANUSCRIPT_EDIT_REJECTED))
            editor.cursorPositionChanged.connect(lambda e=editor: self._caret_moved(e))

    def _build_review_commands(self) -> None:
        """The direction, review, cancel, alignment and report controls."""
        self.direction_combo = ChevronComboBox(self)
        self.direction_combo.addItem(strings.DIRECTION_TO_EN, "en")
        self.direction_combo.addItem(strings.DIRECTION_TO_ZH, "zh")
        self.direction_combo.addItem(strings.DIRECTION_AUTO, "auto")
        self.direction_combo.setCurrentIndex(self.direction_combo.findData("auto"))
        self.direction_combo.currentIndexChanged.connect(self._direction_changed)
        self.review_button = QPushButton(strings.MANUSCRIPT_REVIEW, self)
        self.review_button.setObjectName("primaryButton")
        self.review_button.clicked.connect(self._start_review)
        self.cancel_button = QPushButton(strings.CANCEL_BUTTON, self)
        self.cancel_button.clicked.connect(self._cancel_review)
        # A report is a read-only snapshot for reading or sharing, never a
        # manuscript: it is written as Markdown and cannot be opened to resume.
        self.export_report_button = QPushButton(strings.MANUSCRIPT_EXPORT_REPORT, self)
        self.export_report_button.clicked.connect(self.export_report)

    def _build_term_track(self) -> None:
        """Wire the terms track to document commands."""
        self.terms_page = terms = TermsTrackWidget(
            self,
            promote_label=strings.TERMBASE_PROMOTE_BUTTON,
            promote_tooltip=strings.TERMBASE_PROMOTE_TOOLTIP,
        )
        terms.term_view_combo.currentIndexChanged.connect(self._on_term_view_changed)
        terms.term_filter_combo.currentIndexChanged.connect(self._on_term_filter_changed)
        terms.findings.currentRowChanged.connect(self._on_finding_row_changed)
        terms.ambiguous_toggle.toggled.connect(self._ambiguous_toggled)
        terms.ambiguous_list.currentRowChanged.connect(self._select_ambiguous)
        terms.ambiguous_adopt_button.clicked.connect(self._adopt_ambiguous)
        terms.ambiguous_ignore_button.clicked.connect(lambda: self._choose_ambiguous(None))
        terms.inspector_connect_button.clicked.connect(self.connect_requested.emit)
        terms.choice_combo.activated.connect(self._preview_term_choice)
        terms.choice_button.clicked.connect(self._choose_term)
        terms.unchoice_button.clicked.connect(self._unchoose_term)
        terms.lookup_button.clicked.connect(self._request_lookup)
        terms.promote_term_button.clicked.connect(self._promote_from_term_finding)
        terms.replacement_edit.textChanged.connect(self._update_replacement)
        terms.replace_button.clicked.connect(self._replace_one)

    def _build_document_commands(self) -> None:
        """The document's commands, the status labels and the conflict list."""
        self.undo_button = self._icon_button("undo-2", strings.MANUSCRIPT_UNDO, self._undo_replace)
        self.redo_button = self._icon_button("redo-2", strings.MANUSCRIPT_REDO, self._redo_edit)
        self.new_button = self._icon_button("file-plus", strings.MANUSCRIPT_NEW, self.new_document)
        self.open_button = self._icon_button("folder-open", strings.MANUSCRIPT_OPEN, self.open_document)
        self.save_button = self._icon_button("save", strings.MANUSCRIPT_SAVE, self.save_document)
        self.save_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.status_label = _ManuscriptNotice(self)
        self.status_label.setText(strings.MANUSCRIPT_REPORT_NOTE)
        self.report_label = QLabel(self)
        self.report_label.setWordWrap(True)
        self.report_label.setObjectName("secondaryText")
        self.request_id_label = QLabel(strings.REQUEST_ID_LABEL.format(request_id=strings.REQUEST_ID_PLACEHOLDER), self)
        self.history_label = QLabel(self)
        self.history_label.setWordWrap(True)
        self.conflict_list: ModelListView | None = None
        # The document's character profiles (v7): one button, so the inspector
        # never widens.
        self.entity_profiles_bar = QFrame(self)
        profiles_row = QHBoxLayout(self.entity_profiles_bar)
        profiles_row.setContentsMargins(0, 0, 0, 0)
        profiles_row.setSpacing(6)
        self.entity_profiles_button = QPushButton(self.entity_profiles_bar)
        self.entity_profiles_button.setObjectName("secondaryButton")
        self.entity_profiles_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.entity_profiles_button.clicked.connect(self.edit_entity_profiles)
        profiles_row.addWidget(self.entity_profiles_button)
        self.translate_button = QPushButton(self)
        self.translate_button.clicked.connect(self._translate)
        self.promote_editor_button = self._icon_button(
            "book-open", strings.TERMBASE_PROMOTE_BUTTON, lambda: self._promote_from_editor(), size=16)
        self.promote_editor_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)

    def _icon_button(self, name, label, handler, *, size=18):
        button = QPushButton(self)
        button.setObjectName("commandButton")
        button.setIcon(icon(name))
        button.setProperty("iconName", name)
        button.setIconSize(QSize(size, size))
        button.setFixedWidth(34)
        button.setToolTip(label)
        button.setAccessibleName(label)
        button.clicked.connect(handler)
        return button

    def _build_workspace_widgets(self) -> None:
        """The page itself: the find bar and review cards, the toolbar and the
        two texts. The inspector and the panes that hold them follow."""
        self._build_find_bar()
        self._build_semantic_widgets()
        self._build_layer_widgets()

        self._page_layout = QVBoxLayout(self)
        self._page_layout.setContentsMargins(0, 0, 0, 0)
        self._page_layout.setSpacing(0)

        self.toolbar = QFrame(self)
        self.toolbar.setObjectName("workbenchToolbar")
        toolbar = QHBoxLayout(self.toolbar)
        toolbar.setContentsMargins(24, 10, 16, 10)
        toolbar.setSpacing(5)
        self.document_label = ElidedLabel(self.toolbar, mode=Qt.TextElideMode.ElideMiddle)
        self.document_label.setObjectName("contextTitle")
        self.document_label.setMinimumWidth(44)
        toolbar.addWidget(self.document_label, 1)
        for button in (self.new_button, self.open_button, self.save_button):
            toolbar.addWidget(button)
        toolbar.addSpacing(10)
        self.direction_combo.setAccessibleName(strings.DIRECTION_LABEL)
        toolbar.addWidget(self.direction_combo)
        self.translate_button.setObjectName("commandButton")
        self.translate_button.setIcon(icon("languages"))
        self.translate_button.setIconSize(QSize(18, 18))
        toolbar.addWidget(self.translate_button)
        translate_description = f"{strings.MANUSCRIPT_TRANSLATE}（Ctrl+Shift+T）"
        self.translate_button.setToolTip(translate_description)
        self.translate_button.setAccessibleName(strings.MANUSCRIPT_TRANSLATE)
        self.review_button.setToolTip(f"{strings.MANUSCRIPT_REVIEW}（Ctrl+Shift+R）")
        self.inspect_button = self._icon_button("book-open", "查证选区", lambda: inspect_selection(self), size=16)
        self.inspect_button.setToolTip("向当前 Core 查证选区及最多 400 字的上下文，不调用模型")
        toolbar.addWidget(self.review_button)
        toolbar.addWidget(self.cancel_button)
        self.inspector_button = QPushButton(self.toolbar)
        self.inspector_button.setObjectName("commandButton")
        self.inspector_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.inspector_button.clicked.connect(self._toggle_inspector)
        toolbar.addWidget(self.inspector_button)
        self._page_layout.addWidget(self.toolbar)
        self.recovery_banner = Banner(self)
        self.recovery_banner.dismissed.connect(lambda _key: self._release_offer())
        self._page_layout.addWidget(self.recovery_banner)
        self.draft_warning: Banner | None = None
        self.llm_hint_banner = Banner(self)
        self._page_layout.addWidget(self.llm_hint_banner)
        self.delivery_banner: Banner | None = None

        self.editor_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.editor_splitter.setChildrenCollapsible(False)
        self.editor_splitter.setHandleWidth(7)
        for text, editor in ((strings.INPUT_LABEL, self.source_edit), (strings.RESULT_LABEL, self.target_edit)):
            surface = QFrame(self.editor_splitter)
            surface.setObjectName("editorSurface")
            column = QVBoxLayout(surface)
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(0)
            header = QFrame(surface)
            header.setObjectName("editorHeader")
            header_layout = QHBoxLayout(header)
            header_layout.setContentsMargins(24, 10, 16, 4)
            # A draft heading must not move the splitter and reflow both reading positions.
            label = ElidedLabel(header)
            label.setMinimumWidth(56)
            label.set_full_text(text)
            label.setBuddy(editor)
            if editor is self.source_edit:
                self.source_header_label = label
            else:
                self.target_header_label = label
            header_layout.addWidget(label, 1)
            if editor is self.target_edit:
                self.pair_button = QPushButton("调整对应", header)
                self.pair_button.setObjectName("commandButton")
                self.pair_button.setAccessibleName("调整对应")
                self.pair_button.setIcon(icon("link-2"))
                self.pair_button.setToolTip("选中两侧相应的文字即可配对。可以跨段选择。")
                menu = QMenu(self.pair_button)
                menu.aboutToShow.connect(lambda: self._pair_menu(menu, navigation=True))
                menu.aboutToHide.connect(self._clear_pair_menu)
                self.pair_button.setMenu(menu)
                header_layout.addWidget(self.pair_button)
                header_layout.addWidget(self.promote_editor_button)
                self.copy_result_button = self._icon_button("copy", strings.TRANSLATE_COPY_RESULT, self.copy_target, size=16)
                self.copy_result_button.setToolTip(f"{strings.TRANSLATE_COPY_RESULT}（Ctrl+Shift+C）")
                header_layout.addWidget(self.copy_result_button)
            else:
                header_layout.addWidget(self.inspect_button)
                header_layout.addWidget(self.undo_button)
                header_layout.addWidget(self.redo_button)
            column.addWidget(header)
            if editor is self.target_edit:
                self.preview = TranslationPreview(editor, label)
                # With scroll sync on, scrolling the source chooses the place in the translation too.
                self.preview.link_pane(self.source_edit, lambda: self.scroll_sync.is_enabled())
            column.addWidget(editor, 1)
            self.editor_splitter.addWidget(surface)
        self.editor_splitter.setStretchFactor(0, 1)
        self.editor_splitter.setStretchFactor(1, 1)

        self._build_inspector()
        self._build_workspace_panes()

    def _build_workspace_panes(self) -> None:
        """The editor pane, the splitter that pairs it with the inspector, and
        the footer that reports the document."""
        self.editor_pane = QWidget(self)
        editor_pane_layout = QVBoxLayout(self.editor_pane)
        editor_pane_layout.setContentsMargins(0, 0, 0, 0)
        editor_pane_layout.setSpacing(6)
        editor_pane_layout.addWidget(self.find_bar)
        editor_pane_layout.addWidget(self.editor_splitter, 1)
        self.context_dialog = None

        self.work_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.work_splitter.setChildrenCollapsible(False)
        self.work_splitter.setHandleWidth(7)
        self.work_splitter.addWidget(self.editor_pane)
        self.inspector.hide()
        self.work_splitter.addWidget(self.inspector)
        self.work_splitter.setStretchFactor(0, 1)
        self.work_splitter.setStretchFactor(1, 0)
        self.work_splitter.setSizes([1000, 300])
        # The inspector can collapse on resize. Its minimum size must not
        # dictate the first window size before Qt sends that resize event.
        self.work_splitter.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self._page_layout.addWidget(self.work_splitter, 1)

        self.feedback = QWidget(self)
        row = QHBoxLayout(self.feedback)
        row.setContentsMargins(0, 0, 0, 0)
        self.status_label.setObjectName("secondaryText")
        self.kind_badge = KindBadge(self.feedback)
        self.kind_badge.hide()
        row.addWidget(self.kind_badge)
        row.addWidget(self.status_label, 1)
        # A standalone workbench also needs feedback. MainWindow docks this
        # same widget into its status row.
        self._page_layout.addWidget(self.feedback)

    def _finish_init(self) -> None:
        """The first render: empty panels, shortcuts, hints and the recovery draft."""
        self._render_review_state()
        self._render_finding(-1)
        self._build_shortcuts()
        self._render_issue(None)
        self._update_inspector_button()
        self._controller.edits.on_changed = self._document_changed
        self._document_changed()
        self._offer_recovery_draft()
        self._update_controls()
        self._guard_text_inputs()

    @property
    def _api_client(self):
        """The client every run uses; the controller's, never a second copy."""
        return self._controller.api_client

    @property
    def _payload(self) -> dict:
        return self._controller.edits.payload

    @property
    def _session(self) -> sessions.Session:
        return self._controller.session

    @property
    def _term_basis(self) -> dict | None:
        return self._controller.reviews.term_basis

    @_term_basis.setter
    def _term_basis(self, value: dict | None) -> None:
        self._controller.reviews.term_basis = value

    @property
    def _capabilities(self) -> frozenset[str] | None:
        return self._controller.reviews.capabilities

    @_capabilities.setter
    def _capabilities(self, value: frozenset[str] | None) -> None:
        self._controller.reviews.set_capabilities(value)

    @property
    def _review_state(self) -> str:
        return self._controller.reviews.review_state

    @property
    def _semantic_state(self) -> str:
        return self._controller.reviews.semantic_state

    @property
    def _translate_state(self) -> str:
        return self._controller.translator.translate_state

    @property
    def provenance(self) -> DictionaryProvenanceService:
        return self._controller.provenance

    def _on_provenance_changed(self) -> None:
        if hasattr(self, "tm_panel"):
            self._refresh_tm_panel()
        self.workbenchStatusChanged.emit()

    # -- semantic review: widgets -------------------------------------------
    def _build_semantic_widgets(self) -> None:
        """Assemble track switcher and modular SemanticTrackWidget / SegmentsTrackWidget."""
        self.track_group = QButtonGroup(self)
        self.track_group.setExclusive(True)
        self.terms_track_button = _ElidingButton(parent=self)
        self.semantic_track_button = _ElidingButton(parent=self)
        self.segments_track_button = _ElidingButton(parent=self)
        for index, button in enumerate((self.terms_track_button, self.semantic_track_button,
                                        self.segments_track_button)):
            button.setObjectName("activityItem")
            button.setCheckable(True)
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            self.track_group.addButton(button, index)
        self.terms_track_button.setChecked(True)
        self.segments_track_button.setToolTip(strings.MANUSCRIPT_SEGMENTS_NOTE)
        self.semantic_track_button.setToolTip(strings.MANUSCRIPT_SEMANTIC_EXPERIMENTAL_NOTE)
        self.semantic_track_button.hide()
        self.track_group.idClicked.connect(self._show_track)

        sem = SemanticTrackWidget(
            self,
            promote_label=strings.TERMBASE_PROMOTE_BUTTON,
            promote_tooltip=strings.TERMBASE_PROMOTE_TOOLTIP,
        )
        self.semantic_page = sem
        sem.issue_alternative_button.toggled.connect(self._alternative_toggled)
        sem.accept_button.clicked.connect(self._accept_current)
        sem.repair_preview_button.clicked.connect(self._preview_current_repair)
        sem.adjust_button.clicked.connect(self._adjust_current)
        sem.ignore_button.clicked.connect(self._ignore_current)
        sem.semantic_promote_button.clicked.connect(self._promote_from_semantic_issue)
        sem.adjust_apply_button.clicked.connect(self._apply_adjustment)
        sem.semantic_list.currentRowChanged.connect(self._select_issue)
        sem.low_toggle.toggled.connect(self._review_filter_changed)
        sem.handled_toggle.toggled.connect(self._review_filter_changed)

        seg = SegmentsTrackWidget(self)
        self.segments_page = seg
        seg.segment_list.currentRowChanged.connect(self._select_segment)
        seg.finish_button.clicked.connect(self._toggle_finished)
        seg.next_pending_button.clicked.connect(self._next_pending)
        seg.segment_choices.currentRowChanged.connect(self._update_segment_actions)
        seg.segment_choice_action.clicked.connect(self._segment_choice_primary)
        seg.segment_choice_remove.clicked.connect(self._segment_choice_removed)
        seg.translate_segment_button.clicked.connect(self._translate_segment)

    def _build_layer_widgets(self) -> None:
        """Build the checks below the active review track."""
        card = LayersCardWidget(self)
        self.layers_card = card
        card.l1_run_button.clicked.connect(self._run_structure_check)
        card.l1_list.currentRowChanged.connect(self._select_l1_row)
        self.consistency_card = ConsistencyLqaCard(self)
        self.consistency_card.review_changed_button.clicked.connect(self._review_last_applied_consistency_segments)
        self.subtitle_qa_card = SubtitleQaCard(self)
        self.subtitle_qa_card.presetChanged.connect(self._on_subtitle_qa_preset_changed)
        self.subtitle_qa_card.exportRequested.connect(lambda: self.export_proofsheet())

    # -- Layer 1: deterministic structure checks -------------------------------
    def _run_structure_check(self) -> None:
        if not self._input_ready():
            return
        if self._controller.reviews.start_structure_check():
            self.status_label.setText(strings.MANUSCRIPT_L1_RUNNING)
            self._controller.reviews.note_structure_progress(strings.MANUSCRIPT_L1_RUNNING)

    def _render_structure(self, *, text_changed: bool = False, refresh_progress: bool = True) -> None:
        """Clear stale rows immediately. Plan structure batches only after typing settles."""
        review, card = self._controller.reviews, self.layers_card
        if self._session.results or (text_changed and self.semantic_page.has_rendered_summary):
            self._refresh_semantic(refresh_progress=refresh_progress)
        elif card.l2_overview.text():
            self._render_layer_overview()
        pending = text_changed and self._derived_timer.isActive()
        if pending or not self.inspector_scroll.isVisibleTo(self):
            if text_changed and card.l1_list.count():
                card.l1_list.clear()
                card.l1_list.hide()
            if not self._payload["source"] or not self._payload["target"]:
                card.l1_run_button.setText(strings.MANUSCRIPT_L1_RUN.format(count=0))
            return
        card.render_structure(review, self._controller.edits.current_pairs(), self.composing or self._translating())

    def _select_l1_row(self, row: int) -> None:
        """Locate a Layer 1 finding: its span, or the whole segment when the
        finding is about the segment (empty translation, layout counts)."""
        if (item := self.layers_card.l1_list.row_at_proxy(row)) is None:
            return
        index, finding = item.user_data
        pairs = self._controller.edits.cached_pairs() or []
        with self.scroll_sync.suspended():
            if finding["source_span"] is not None:
                located = self.source_edit.select_raw_span(finding["source_span"], pulse=True)
                self.target_edit.setExtraSelections([])
            elif finding["target_span"] is not None:
                located = self.target_edit.select_raw_span(finding["target_span"], pulse=True)
                self.source_edit.setExtraSelections([])
            elif 0 <= index < len(pairs):
                self._select_cores(pairs[index])
                return
            else:
                located = False
        if self._inspector_layout_pending:
            self._recenter_editors_after_layout = True
        self.status_label.setText(strings.MANUSCRIPT_LOCATED if located else strings.MANUSCRIPT_PARTIAL_LOCATION)

    def _render_layer_overview(self) -> None:
        """The card's Layer 2 line: high and medium issues listed, low folded."""
        summary = self._controller.reviews.summary
        if not (summary.pending or summary.covered or summary.handled):
            self.layers_card.l2_overview.clear()
            self.layers_card.l2_overview.hide()
            return
        text = strings.MANUSCRIPT_L2_OVERVIEW.format_map(summary.pending)
        if summary.covered:
            text += "\n" + strings.MANUSCRIPT_L2_COVERED.format(count=summary.covered)
        self.layers_card.l2_overview.setText(text)
        self.layers_card.l2_overview.setVisible(True)

    def _build_shortcuts(self) -> None:
        self.pair_action = QAction("对照检查…", self)
        self.pair_action.setShortcut(QKeySequence("Ctrl+Shift+M"))
        self.pair_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.pair_action.triggered.connect(self._show_pairing)
        self.addAction(self.pair_action)
        for sequence, handler in (
            ("F8", lambda: self._step_issue(1)),
            ("Shift+F8", lambda: self._step_issue(-1)),
            ("Ctrl+Return", self._accept_current),
            ("Ctrl+Enter", self._accept_current),
            ("Ctrl+Shift+E", self._adjust_current),
            ("Ctrl+Shift+I", self._ignore_current),
            ("Ctrl+Shift+R", self.review_button.click),
            ("Ctrl+Shift+T", self.translate_button.click),
            ("Alt+Up", lambda: self._jump_segment(-1)),
            ("Alt+Down", lambda: self._jump_segment(1)),
            ("Alt+Left", lambda: self._focus_editor("source")),
            ("Alt+Right", lambda: self._focus_editor("target")),
            ("F7", lambda: self._step_term_problem(1)),
            ("Shift+F7", lambda: self._step_term_problem(-1)),
            ("Ctrl+Alt+1", lambda: self._shortcut_track(TRACK_TERMS)),
            ("Ctrl+Alt+2", lambda: self._shortcut_track(TRACK_SEMANTIC)),
            ("Ctrl+Alt+3", lambda: self._shortcut_track(TRACK_SEGMENTS)),
            ("Ctrl+F", lambda: self.find_bar.open_bar(replace=False)),
            ("Ctrl+H", lambda: self.find_bar.open_bar(replace=True)),
        ):
            action = QAction(self)
            action.setShortcut(QKeySequence(sequence))
            action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            action.triggered.connect(lambda _checked=False, run=handler: run())
            self.addAction(action)

    def _show_track(self, index: int) -> None:
        self.track_group.button(index).setChecked(True)
        if not self.inspector_scroll.isVisibleTo(self):
            self._open_inspector(self.inspector_scroll)
        elif index == TRACK_SEGMENTS:
            self._refresh_segments()
        elif index == TRACK_SEMANTIC and self.semantic_page.rendered_revision != self._controller.reviews.revision:
            self._refresh_semantic()
        self._update_tracks()

    def _showing_segments(self) -> bool:
        """Whether the segments tab is the one on screen."""
        return self.segments_page.isVisibleTo(self)

    # -- keyboard navigation, scroll sync and caret following ----------------
    @staticmethod
    def _pair_index_at(pairs: list, side: str, offset: int) -> int:
        """The index of the pair whose region on ``side`` holds ``offset``."""
        right = bisect.bisect_right(pairs, offset, key=lambda pair: getattr(pair, side).start)
        return max(0, right - 1)

    def _editor(self, side: str) -> LosslessEditor:
        return self.source_edit if side == "source" else self.target_edit

    def _caret_offset(self, side: str) -> int:
        editor = self._editor(side)
        return editor.raw_offset_at_position(editor.textCursor().position())

    def _caret_moved(self, editor: LosslessEditor) -> None:
        # A closed view (or one being torn down) has nothing to follow.
        if self._updating or not editor.isVisible():
            return
        self._caret_side = editor.side
        self._caret_timer.start(300)

    def _follow_caret(self) -> None:
        """Show where the caret is, in the lists beside the editors.

        Follow only the current track and its details. Nothing here
        selects text, moves a caret or takes the focus: the owner keeps typing.
        """
        self._caret_timer.setInterval(300)
        if not self.composing:
            side = self._caret_side
            offset = self._caret_offset(side)
            # The segment selection also owns the memory panel and write
            # target. Keep the cursor in sync even on another track.
            if pairs := self._controller.edits.cached_pairs():
                self._highlight_segment_row(pairs, self._pair_index_at(pairs, side, offset))
            if self.inspector_scroll.isVisibleTo(self):
                track = self.track_group.checkedId()
                if track == TRACK_TERMS:
                    self._highlight_finding_at(side, offset)
                elif track == TRACK_SEMANTIC:
                    self._highlight_issue_at(side, offset)
            # The memory panel is not a row of the segment list: when the terms
            # track is the one showing, nothing above would refresh it. Keep
            # prompt references synced independently without touching SQLite TM.
            if self.memory_scroll.isVisibleTo(self) or self._tm_promote_candidate is not None:
                self._refresh_tm_panel(following=True)
            elif self._segment_prompt_refs or self._document_prompt_ref is not None:
                self._render_prompt_references()
        if not self._derived_timer.isActive():
            self.workbenchStatusChanged.emit()

    def _highlight_segment_row(self, pairs: sr.Windows, index: int) -> None:
        listing = self.segments_page.segment_list
        if pairs.revision is not self.segments_page.rendered_revision or not 0 <= index < listing.count():
            return
        if listing.currentRow() == index:
            return
        with QSignalBlocker(listing):
            listing.setCurrentRow(index)
        if not self._showing_segments():
            return
        listing.scrollTo(listing.currentIndex())
        self._render_segment(self._current_segment(), refresh_memory=False)
        self._show_position()

    @staticmethod
    def _span_holds(span: object, offset: int) -> bool:
        """Whether ``offset`` lies inside ``span`` (half-open, so the end of one
        finding and the start of the next never both hold it)."""
        return isinstance(span, dict) and isinstance(span.get("start"), int) and isinstance(span.get("end"), int) \
            and span["start"] <= offset < span["end"]

    def _highlight_finding_at(self, side: str, offset: int) -> None:
        report = self._report
        if report is None:
            return
        key = f"{side}_span"
        findings = report["findings"]
        current = self.current_finding_index()
        if 0 <= current < len(findings) and self._span_holds(findings[current].get(key), offset):
            return  # the caret is still in the finding the owner chose
        index = next((i for i, finding in enumerate(findings)
                      if self._span_holds(finding.get(key), offset) and self.is_finding_visible(i)), -1)
        if index < 0:
            return
        with QSignalBlocker(self.terms_page.findings):
            self.select_finding_index(index)
        self.terms_page.findings.scrollTo(self.terms_page.findings.currentIndex())
        self._render_finding(index)

    def _highlight_issue_at(self, side: str, offset: int) -> None:
        key = "source_span" if side == "source" else "target_span"
        current = self._current_issue()
        if current is not None and self._span_holds(getattr(current, key), offset):
            return
        listing = self.semantic_page.semantic_list
        row = next((i for i, item in enumerate(listing.source_model)
                    if self._span_holds(getattr(item.row_id, key), offset)), -1)
        if row < 0:
            return
        with QSignalBlocker(listing):
            listing.setCurrentRow(row)
        listing.scrollTo(listing.currentIndex())
        self._select_issue(row, locate=False)

    def _jump_segment(self, step: int) -> None:
        """Alt+Up / Alt+Down: the caret to the start of the previous or next
        segment in the same editor; the other editor follows by scroll sync."""
        if not self._input_ready():
            return
        side = self._last_side
        offset = self._caret_offset(side)
        edits = self._controller.edits
        doc = edits.ownership
        editor = self._editor(side)
        key = side + "_start"
        if self._showing_segments() and (pairs := edits.cached_pairs()):
            # A visible review list may merge multiple paragraphs into one row.
            index = self._pair_index_at(pairs, side, offset)
            if step > 0 or offset <= getattr(pairs[index], side).core_start:
                index += step
            start = getattr(pairs[index], side).core_start if 0 <= index < len(pairs) else None
        elif (here := doc.native.step_unit(side, offset, 0)) and here[key] is not None:
            # Go to this start first when inside a paragraph moving up,
            # or before the first linked translation moving down.
            target = here if (here[key] - offset) * step > 0 else doc.native.step_unit(side, offset, step)
            start = target and target[key]
        elif side == "target" and doc.stats["target_non_ws_chars"]:
            # A loose translation has no target unit index. Walk only the
            # neighbouring Qt blocks, skipping blank lines and indentation.
            block = editor.textCursor().block()
            start = None
            while block.isValid():
                text = block.text()
                if text.strip():
                    at = editor.raw_offset_at_position(block.position()) + len(text) - len(text.lstrip())
                    if (at - offset) * step > 0:
                        start = at
                        break
                block = block.previous() if step < 0 else block.next()
        else:
            self.status_label.setText(strings.MANUSCRIPT_NO_SEGMENTS)
            return
        if start is None:
            self.status_label.setText(strings.MANUSCRIPT_SEGMENT_FIRST if step < 0 else strings.MANUSCRIPT_SEGMENT_LAST)
            return
        editor.set_raw_cursor_offset(start)
        editor.ensureCursorVisible()
        self._caret_side = side
        self._caret_timer.start(80)

    def _focus_editor(self, side: str) -> None:
        """Alt+Left / Alt+Right: the source or the target editor, caret kept."""
        if not self._input_ready():
            return
        self._editor(side).setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _step_term_problem(self, step: int) -> None:
        """F7 / Shift+F7: the next or previous term finding that is a conflict
        or needs a check, located in both editors."""
        if not self._input_ready():
            return
        self._restore_segment_terms(details=True)
        problems = self._terms.problems if self._terms else ()
        if not problems:
            self.status_label.setText(strings.MANUSCRIPT_NO_TERM_PROBLEMS)
            return
        current = self.current_finding_index()
        self._show_track(TRACK_TERMS)
        position = (bisect.bisect_right(problems, current) if step > 0
                    else bisect.bisect_left(problems, current) - 1) % len(problems)
        self._reveal_finding(problems[position])
        self.inspector_scroll.ensureWidgetVisible(self.terms_page.findings, 0, 8)
        if self.terms_page.choice_button.isVisible():
            self.inspector_scroll.ensureWidgetVisible(self.terms_page.choice_button, 0, 6)
        elif self.terms_page.replacement_edit.isVisible():
            self.inspector_scroll.ensureWidgetVisible(self.terms_page.replacement_edit, 0, 6)
        self.status_label.setText(strings.MANUSCRIPT_TERM_PROBLEM_AT.format(
            current=position + 1, count=len(problems)) + " · " + self.status_label.text())

    def _finish_inspector_layout(self) -> None:
        self._inspector_layout_pending = False
        if self._recenter_editors_after_layout:
            self._recenter_editors_after_layout = False
            with self.scroll_sync.suspended():
                self.source_edit.ensureCursorVisible()
                self.target_edit.ensureCursorVisible()

    def _shortcut_track(self, index: int) -> None:
        """Ctrl+Alt+1/2/3: the terms, semantic or segments track, with the
        inspector shown; a track the service does not offer stays closed."""
        button = self.track_group.button(index)
        if button is None or button.isHidden():
            if index == TRACK_SEMANTIC:
                checker = getattr(self._api_client, "has_llm_configured", None)
                if callable(checker) and not checker():
                    self.status_label.setText(strings.DIRECT_LLM_MISSING_KEY_SEMANTIC_HINT)
                    self.show_llm_not_configured_hint(strings.DIRECT_LLM_MISSING_KEY_SEMANTIC_HINT)
                else:
                    self.status_label.setText(strings.MANUSCRIPT_SEMANTIC_TRACK_UNAVAILABLE)
            return
        self._show_track(index)

    def show_llm_not_configured_hint(self, message: str | None = None) -> None:
        """Show a gentle banner guiding direct-mode local-only users to configure an API key."""
        actions = (
            ((strings.ACTION_OPEN_LLM_SETTINGS, self._on_open_settings),)
            if callable(self._on_open_settings)
            else ()
        )
        self.llm_hint_banner.setProperty("translationError", False)
        self.llm_hint_banner.show_message(
            message or strings.DIRECT_LLM_MISSING_KEY_BANNER,
            "warn",
            actions=actions,
        )

    def clear_llm_hint_banner(self) -> None:
        if hasattr(self, "llm_hint_banner"):
            self.llm_hint_banner.setProperty("translationError", False)
            if self.llm_hint_banner.is_showing():
                self.llm_hint_banner.clear()

    def status_summary(self) -> dict:
        """What the status bar shows about the open manuscript."""
        document = self._controller.edits.ownership
        active = self.tm_panel.active
        unit = active.occurrence if active else None
        current = unit.index + 1 if isinstance(unit, MemoryPair) and unit.revision is document.revision else None
        stats = document.stats
        basis = self._term_basis
        live_dictionary = self.provenance.live_review_dictionary
        dictionary = (
            dict(live_dictionary)
            if isinstance(live_dictionary, dict)
            else dict(basis["dictionary"])
            if isinstance(basis, dict) and isinstance(basis.get("dictionary"), dict)
            else None
        )
        return {
            "source_chars": stats["source_non_ws_chars"],
            "target_chars": stats["target_non_ws_chars"],
            "segments": document.info["count"],
            "current_segment": current,
            "dictionary": dictionary,
        }

    # -- semantic review: derived state --------------------------------------
    def _decisions(self) -> list[dict]:
        """The semantic decisions stored in the manuscript (controller state)."""
        return self._controller.edits.decisions()

    def _issue_state(self, issue: sessions.LiveIssue) -> str:
        return self._controller.reviews.issue_state(issue)

    def _refresh_derived(self) -> None:
        follow = self._caret_timer.isActive() or self._derived_timer.isActive() or self.sender() is self._derived_timer
        self._derived_timer.stop()
        self.find_bar.refresh_pending()
        if self._has_results() or self._semantic_state != "none":
            self._controller.edits.current_pairs()
        restored = self._restore_segment_terms()
        states = self._refresh_segments(follow_caret=follow) if self._showing_segments() else None
        self._render_structure(refresh_progress=False)
        self._refresh_my_terms(derived=True)
        self._refresh_subtitle_qa()
        if restored:
            self._update_controls(states=states)
        else:
            self._update_tracks()
            self._render_semantic_progress(states)
        if follow:
            self._caret_timer.stop()
            self._follow_caret()
        else:
            self.workbenchStatusChanged.emit()

    def _has_results(self) -> bool:
        return bool(self._session.results or self._session.targets or self._session.failures) or any(r["status"] != "pending" for r in self._payload.get("segments") or ())

    def _segment_statuses(self, pairs) -> list[str]:
        states = self._controller.reviews.segment_statuses(pairs)
        if self._translating():
            translator = self._controller.translator
            for i, pair in enumerate(pairs):
                if states[i] == STATUS_UNTRANSLATED and translator.covers(pair.source.core_start, pair.source.core_end):
                    states[i] = "translating"
        return states

    def _segment_status(self, pair) -> str:
        return self._segment_statuses([pair])[0]

    def _progress(self, states: list[str] | None = None) -> tuple[int, int, Counter[str]] | None:
        pairs = self._controller.edits.cached_pairs()
        if pairs is None:
            return None
        if states is None:
            counts = Counter(self._controller.reviews.segment_statuses([p for p in pairs if p.status == STATUS_READY]))
        else:
            counts = Counter(state for pair, state in zip(pairs, states, strict=True) if pair.status == STATUS_READY)
        return counts["reviewed"], counts.total(), counts

    def _semantic_available(self) -> bool:
        return self._controller.reviews.semantic_available()

    def _semantic_running(self) -> bool:
        return self._controller.reviews.semantic_running()

    def _translating(self) -> bool:
        return self._controller.translator.translating()

    def _busy(self) -> bool:
        return self._review_state == "reviewing" or self._semantic_running() or self._translating()

    # -- semantic review: rendering ------------------------------------------
    @property
    def hide_handled(self) -> bool:
        return not self.semantic_page.handled_toggle.isChecked()

    @hide_handled.setter
    def hide_handled(self, value: bool) -> None:
        self.semantic_page.handled_toggle.setChecked(not bool(value))

    def _refresh_semantic(self, *, refresh_progress: bool = True) -> None:
        """One list in reading order within each confidence and action group."""
        if not self.inspector_scroll.isVisibleTo(self) and self._session.results:
            # Never offer a hidden, superseded issue for a shortcut. Rebuild
            # from the live session when the inspector is next opened.
            return
        review = self._controller.reviews
        summary = review.summary
        self.semantic_page.render_rows(summary, review.revision)
        self._select_pending_issue()
        self._render_issue(self._current_issue())
        if refresh_progress:
            self._render_semantic_progress()
        self._render_layer_overview()

    def _review_filter_changed(self, _open: bool) -> None:
        self._refresh_semantic()
        self._update_tracks()

    def _render_semantic_progress(self, states: list[str] | None = None) -> None:
        if self._derived_timer.isActive() and states is None:
            return
        semantic = self._semantic_available()
        running = self._semantic_running()
        has_results = self._has_results()
        unavailable = self._capabilities is not None and not semantic
        idle = self._semantic_state == "none" and not running
        failed_run = self._semantic_state == "error" and not running
        progress = self._progress(states) if has_results or not (idle or unavailable or failed_run) else None
        screened = progress[2]["screened"] if progress else 0
        retry = progress[2]["incomplete_supplement"] if progress else 0
        optional = screened + retry
        self.check_screened_button.setVisible(bool(optional and not running))
        if optional:
            self.check_screened_button.setText(strings.MANUSCRIPT_CHECK_SCREENED.format(count=optional))
        partial = ((self._semantic_state in ("paused", "quota") and not optional)
                   or (has_results and progress and progress[0] + optional < progress[1]))
        self.review_button.setText(strings.MANUSCRIPT_REVIEW_CONTINUE if partial else strings.MANUSCRIPT_REVIEW)
        if failed_run:
            self._show_status(self._controller.reviews.semantic_detail, "danger")
            return
        if not has_results and (unavailable or idle):
            self.semantic_page.semantic_progress.setText(
                strings.MANUSCRIPT_SEMANTIC_UNAVAILABLE if unavailable else strings.MANUSCRIPT_SEMANTIC_NOT_RUN)
            self.review_status.hide()
            return
        if progress is None:
            return  # refreshed shortly by the derived-state timer
        done, total, counts = progress
        tone, bar = "neutral", None
        if running:
            # Name the segment actually in flight, numbered as in the segment
            # list; the count of segments already reviewed is separate.
            locate = self._controller.reviews.checking
            checking = locate() if locate else None
            pairs = self._controller.edits.cached_pairs() or ()
            text = (strings.MANUSCRIPT_SEMANTIC_RUNNING.format(index=checking + 1, count=len(pairs),
                                                               done=done, total=total)
                    if checking is not None else strings.MANUSCRIPT_SEMANTIC_STARTING.format(done=done, total=total))
            tone, bar = "busy", (done, total)
        elif self._semantic_state == "paused":
            text = strings.MANUSCRIPT_SEMANTIC_PAUSED.format(done=done, total=total)
            tone, bar = "paused", (done, total)
        elif self._semantic_state == "quota":
            text = strings.MANUSCRIPT_SEMANTIC_QUOTA.format(done=done, total=total)
            tone, bar = "warn", (done, total)
        else:
            if semantic:
                text = strings.MANUSCRIPT_SEMANTIC_PROGRESS.format(
                    done=done, total=total, pending=self._controller.reviews.summary.pending_count)
            else:
                text = strings.MANUSCRIPT_SEGMENTS_PROGRESS.format(done=done, total=total)
            failed = counts["failed"] + counts["not_reviewed"]
            if failed:
                text += "\n" + strings.MANUSCRIPT_SEMANTIC_FAILED_SEGMENTS.format(count=failed)
                tone = "warn"
            if counts["saved"]:
                text += "\n" + strings.MANUSCRIPT_SEGMENTS_SAVED.format(count=counts["saved"])
            elif counts["stale"]:
                text += "\n" + strings.MANUSCRIPT_SEGMENTS_RECHECK.format(count=counts["stale"])
            finished = len(sr.parts_of(self._payload).progress["completed"])
            if finished:
                text += "\n" + strings.MANUSCRIPT_SEGMENTS_FINISHED.format(count=finished)
            if screened:
                text += "\n" + strings.MANUSCRIPT_SEMANTIC_SCREENED.format(count=screened)
            if retry:
                text += "\n" + strings.MANUSCRIPT_SUPPLEMENT_INCOMPLETE.format(count=retry)
                tone = "warn"
            elif semantic and not any(r.issues for r in self._session.results) and done == total and done:
                text += "\n" + strings.MANUSCRIPT_SEMANTIC_NONE
        self._show_status(text, tone, bar)

    def _show_status(self, text: str, tone: str, bar: tuple[int, int] | None = None) -> None:
        """One status card for the run: text, a colour for its kind, and the
        segment count as a bar while the run is going or waiting to go on.
        Neutral and done look alike on purpose: no issues is not a pass."""
        self.semantic_page.semantic_progress.setText(text)
        self.review_status.show()
        set_dynamic_property(self.review_status, "tone", tone)
        show_bar = bar is not None and bar[1] > 0
        if show_bar:
            self.review_progress.setMaximum(bar[1])
            self.review_progress.setValue(bar[0])
        self.review_progress.setVisible(show_bar)

    def _dictionary_hint(self) -> tuple[str, str | None]:
        snapshot = self._api_client.bootstrap.snapshot()
        if snapshot.waiting_for_peer:
            return strings.DICTIONARY_PEER_PREPARING, strings.ACTION_OPEN_DICTIONARY_SETTINGS
        if snapshot.preparing:
            return strings.WORKBENCH_DIRECT_BOOTSTRAPPING, None
        if snapshot.state == STATE_ERROR:
            return strings.STATUS_BAR_LOCAL_DICT_ERROR, strings.ACTION_OPEN_DICTIONARY_SETTINGS
        return strings.MANUSCRIPT_PREPARE_DICTIONARY, strings.WORKBENCH_DIRECT_NEEDS_SETUP

    def _render_inspector_hint(self) -> None:
        if self._report is not None or self._review_state == "reviewing":
            self.terms_page.inspector_hint.hide()
            self.terms_page.inspector_connect_button.hide()
            return
        configured = self._api_client.is_configured
        ready = getattr(self, "_connection_ready", configured)
        if ready:
            hint, action = strings.MANUSCRIPT_HINT_START, None
        elif isinstance(self._api_client, DirectClient):
            hint, action = self._dictionary_hint()
        else:
            hint, action = strings.MANUSCRIPT_HINT_UNCONFIGURED, strings.SETUP_CARD_CONNECT_BUTTON
        self.terms_page.inspector_hint.setText(hint)
        self.terms_page.inspector_hint.show()
        self.terms_page.inspector_connect_button.setText(action or "")
        self.terms_page.inspector_connect_button.setVisible(bool(action))

    def set_connection_ready(self, ready: bool) -> None:
        was_ready = getattr(self, "_connection_ready", False)
        self._connection_ready = bool(ready)
        self._render_inspector_hint()
        if self._connection_ready and not was_ready and hasattr(self, "my_terms"):
            self._refresh_my_terms()
        if self.llm_hint_banner.message_text in (
            strings.MANUSCRIPT_PREPARE_DICTIONARY, strings.WORKBENCH_DIRECT_BOOTSTRAPPING,
            strings.STATUS_BAR_LOCAL_DICT_ERROR, strings.DICTIONARY_PEER_PREPARING,
        ) and isinstance(self._api_client, DirectClient):
            if ready:
                self.clear_llm_hint_banner()
            else:
                self._show_dictionary_hint()

    def _current_issue(self) -> sessions.LiveIssue | None:
        if self.semantic_page.rendered_revision != self._controller.reviews.revision:
            return None
        return self.semantic_page.semantic_list.current_row_id()

    def _selected_option(self, issue: sessions.LiveIssue) -> tuple[str, str] | None:
        """(replacement, term_effect) of the suggestion or its chosen alternative."""
        return self._controller.reviews.selected_option(issue, self.semantic_page.issue_alternative_button.isChecked())

    def _render_issue(self, issue: sessions.LiveIssue | None) -> None:
        self.semantic_page.render_issue(issue, self._controller.reviews)
        self._update_semantic_actions()

    def _update_semantic_actions(self) -> None:
        self.semantic_page.set_busy(self._translating(), self.composing,
                                    issue=self._current_issue(), review=self._controller.reviews)

    def _preview_current_repair(self) -> None:
        if not self._input_ready():
            return
        issue = self._current_issue()
        if issue is None:
            return
        if self._controller.reviews.start_repair_preview(issue, alternative=self.semantic_page.issue_alternative_button.isChecked()):
            self._update_semantic_actions()

    def _alternative_toggled(self, _checked: bool) -> None:
        self._controller.reviews.cancel_repair_preview()
        self._render_issue(self._current_issue())

    def _select_issue(self, _row: int, *, locate: bool = True) -> None:
        self._controller.reviews.cancel_repair_preview()
        issue = self._current_issue()
        if issue is not None:
            self._pending_issue_id = None  # the owner chose; do not override
        with QSignalBlocker(self.semantic_page.issue_alternative_button):
            self.semantic_page.issue_alternative_button.setChecked(False)
        self.semantic_page.adjust_area.hide()
        self._render_issue(issue)
        self._show_position()
        if not locate or issue is None:
            return
        with self.scroll_sync.suspended():
            source_ok = self.source_edit.select_raw_span(issue.source_span) if issue.source_span else False
            target_ok = self.target_edit.select_raw_span(issue.target_span) if issue.target_span else False
        if issue.source_span is None:
            self.source_edit.setExtraSelections([])
        if issue.target_span is None:
            self.target_edit.setExtraSelections([])
        located = (source_ok or issue.source_span is None) and (target_ok or issue.target_span is None)
        self.status_label.setText(strings.MANUSCRIPT_LOCATED if located else strings.MANUSCRIPT_PARTIAL_LOCATION)

    def _step_issue(self, step: int) -> None:
        """F8 / Shift+F8: the next or previous issue still waiting for a decision."""
        if not self._input_ready():
            return
        listing = self.semantic_page.semantic_list
        if self.semantic_page.rendered_revision != self._controller.reviews.revision:
            self._open_inspector(self.inspector_scroll)
        count = listing.count()
        if not count:
            return
        self._show_track(TRACK_SEMANTIC)
        start = listing.currentRow()
        if start < 0 and step < 0:
            start = 0
        for offset in range(1, count + 1):
            row = (start + step * offset) % count
            if self._issue_state(listing.source_model.row_at(row).row_id) in sessions.UNHANDLED:
                listing.setCurrentRow(row)
                return
        self.status_label.setText(strings.MANUSCRIPT_ALL_HANDLED)

    def _advance_after_decision(self, handled: sessions.LiveIssue) -> None:
        # A decision can move to the bottom or disappear under the filter.
        # Continue reading at its text position in either case.
        position = self.semantic_page.issue_position(handled)
        first = None
        for row, item in enumerate(self.semantic_page.semantic_list.source_model):
            issue = item.row_id
            if issue is handled or self._issue_state(issue) not in sessions.UNHANDLED:
                continue
            if first is None:
                first = row
            if self.semantic_page.issue_position(issue) >= position:
                self.semantic_page.semantic_list.setCurrentRow(row)
                return
        if first is not None:
            self.semantic_page.semantic_list.setCurrentRow(first)
            return
        self.status_label.setText(self.status_label.text() + " " + strings.MANUSCRIPT_ALL_HANDLED)

    # -- semantic review: decisions ------------------------------------------
    def _decision_refused(self, outcome: CommandOutcome, *, refresh: bool = False) -> None:
        """Say why a decision did not apply, in the workbench's own words.

        ``refresh`` re-lists the issue: its spans described text that has moved
        since, which is what the owner has to see before deciding again.
        """
        if outcome.reason in (REASON_RECONFIRM, REASON_STALE):
            self.status_label.setText(strings.MANUSCRIPT_RECONFIRM_NEEDED)
            if refresh:
                self._refresh_semantic()
        elif outcome.reason == REASON_REJECTED:
            self.status_label.setText(strings.MANUSCRIPT_EDIT_REJECTED)
        elif outcome.reason == REASON_FULL:
            self.status_label.setText(strings.MANUSCRIPT_DECISIONS_FULL)
        elif outcome.reason == REASON_UNSAFE_REPAIR:
            self.status_label.setText(strings.MANUSCRIPT_REPAIR_UNSAFE_REFUSED)

    def _accept_current(self) -> None:
        if self.semantic_page.adjust_area.isVisible() and self.semantic_page.adjust_edit.hasFocus():
            self._apply_adjustment()
            return
        if not self._input_ready():
            return
        issue = self._current_issue()
        if issue is None or not self.semantic_page.accept_button.isEnabled():
            return
        outcome = self._controller.reviews.accept_issue(
            issue, alternative=self.semantic_page.issue_alternative_button.isChecked(),
            can_display=self.target_edit.can_display)
        if self._commit(outcome, editors=True):
            self.status_label.setText(strings.MANUSCRIPT_ACCEPTED)
            self._advance_after_decision(issue)
            return
        self._decision_refused(outcome, refresh=True)

    def _adjust_current(self) -> None:
        if not self._input_ready():
            return
        issue = self._current_issue()
        if issue is None or not self.semantic_page.adjust_button.isEnabled():
            return
        self._show_track(TRACK_SEMANTIC)
        option = self._selected_option(issue)
        self.semantic_page.adjust_edit.setPlainText(option[0] if option is not None else issue.edit_span()["text"])
        self.semantic_page.adjust_area.show()
        self.semantic_page.adjust_edit.setFocus()
        self.semantic_page.adjust_edit.selectAll()

    def _apply_adjustment(self) -> None:
        if not self._input_ready():
            return
        issue = self._current_issue()
        if issue is None:
            return
        outcome = self._controller.reviews.accept_issue(
            issue, adjusted=self.semantic_page.adjust_edit.toPlainText(), can_display=self.target_edit.can_display)
        if self._commit(outcome, editors=True):
            self.semantic_page.adjust_area.hide()
            self.status_label.setText(strings.MANUSCRIPT_ADJUSTED)
            self._advance_after_decision(issue)
            return
        self._decision_refused(outcome)

    def _ignore_current(self) -> None:
        if not self._input_ready():
            return
        issue = self._current_issue()
        if issue is None or not self.semantic_page.ignore_button.isEnabled():
            return
        outcome = self._controller.reviews.ignore_issue(issue)
        if self._commit(outcome, editors=True):
            self.status_label.setText(strings.MANUSCRIPT_IGNORED)
            self._advance_after_decision(issue)
            return
        self._decision_refused(outcome)

    # -- segments --------------------------------------------------------------
    def bookmarked_segment(self) -> int | None:
        # A row number can refer to another passage after an insertion.
        # Never let a regrouping turn a selection into a larger retranslation.
        for editor in (self.source_edit, self.target_edit):
            if (span := editor.bookmark) and (pairs := self._controller.edits.current_pairs()):
                index = self._pair_index_at(pairs, editor.side, span[0])
                region = getattr(pairs[index], editor.side)
                return index if span == (region.core_start, region.core_end) else None
        return None

    def _bookmark_segment(self, index: int | None) -> None:
        self.source_edit.bookmark = self.target_edit.bookmark = None
        if index is not None and 0 <= index < len(pairs := self._controller.edits.current_pairs()):
            pair = pairs[index]
            if pair.source.core_start < pair.source.core_end:
                self.source_edit.bookmark = pair.source.core_start, pair.source.core_end
            else:
                self.target_edit.bookmark = pair.target.core_start, pair.target.core_end

    def _segment_row(self, pair, records, status: str) -> ReviewRow:
        target_info = self._session.targets.get(pair.index)
        text = strings.MANUSCRIPT_SEGMENT_ITEM.format(
            number=pair.index + 1,
            status=self._segment_row_status(pair, records, status, completed=self._segment_completed_cache),
            source=pair.source.core_end - pair.source.core_start,
            target=pair.target.core_end - pair.target.core_start,
        )
        reasons = tr.format_target_reasons(target_info) if target_info is not None else ""
        tooltip = f"{text}\n{reasons}" if reasons else text
        return ReviewRow(
            # A row displays a window number. Its absolute offsets move with edits.
            row_id=pair.index,
            text=text,
            state=review_states.for_segment(status),
            state_label=strings.MANUSCRIPT_SEGMENT_STATUS[status],
            tooltip=tooltip,
        )

    def _refresh_segments(self, changed_index: int | None = None, *, follow_caret: bool = False) -> list[str] | None:
        pairs = self._controller.edits.current_pairs()
        records = self._controller.reviews.segment_records()
        completed = frozenset(sr.parts_of(self._payload).progress["completed"]) if records is not None else frozenset()
        listing = self.segments_page.segment_list
        row = listing.currentRow()
        # A click on stale text has a current index but no accepted selection.
        stale = pairs.revision is not self.segments_page.rendered_revision
        clicked = stale and row >= 0 and not listing.selectionModel().isSelected(listing.currentIndex())
        if not clicked and (row < 0 or stale):
            if follow_caret and pairs and not self.composing:
                row = self._pair_index_at(pairs, self._caret_side, self._caret_offset(self._caret_side))
            else:
                row = current if (current := self.bookmarked_segment()) is not None else -1
        self._segment_completed_cache = completed
        try:
            with QSignalBlocker(listing):
                states = self.segments_page.refresh_rows(
                    pairs, self._segment_statuses,
                    lambda pair, status: self._segment_row(pair, records, status),
                    changed_index)
                listing.setCurrentRow(row if row < len(pairs) else -1)
        finally:
            self._segment_completed_cache = None
        pair = self._current_segment()
        if clicked and pair:
            self._bookmark_segment(pair.index)
            self._select_cores(pair)
        if stale or changed_index is None or (pair and pair.index == changed_index):
            self._render_segment(pair, status=states[pair.index] if pair and states else None,
                                 refresh_memory=changed_index is None)
        return states

    def _segment_row_status(
        self, pair, records: list | None, state: str, *, completed: frozenset[int] | None = None,
    ) -> str:
        """The row's state, its finished mark and its choices, in words."""
        status = strings.MANUSCRIPT_SEGMENT_STATUS[state]
        if pair.hard_cut:
            status += strings.MANUSCRIPT_SEGMENT_HARD_CUT
        target_info = self._session.targets.get(pair.index)
        if target_info is not None:
            status += strings.MANUSCRIPT_SEGMENT_TARGET_MARK.format(priority=target_info.priority)
        if records is not None:
            record = records[pair.index]
            done = completed if completed is not None else frozenset(sr.parts_of(self._payload).progress["completed"])
            if pair.index in done:
                status += strings.MANUSCRIPT_SEGMENT_FINISHED_MARK
            if record["result"] is not None and record["result"]["truncated"]:
                status += strings.MANUSCRIPT_SEGMENT_TRUNCATED_MARK.format(count=len(record["result"]["findings"]))
            if record["choices"]:
                status += strings.MANUSCRIPT_SEGMENT_CHOICES_MARK.format(count=len(record["choices"]))
                unconfirmed = sum(1 for choice in record["choices"] if not choice["confirmed"])
                if record["status"] == "pending":
                    status += strings.MANUSCRIPT_SEGMENT_WAITING_MARK
                elif unconfirmed:
                    status += strings.MANUSCRIPT_SEGMENT_RECONFIRM_MARK.format(count=unconfirmed)
        return status

    def _current_segment(self):
        """The selected row's pair, only while the rows list the current
        pairing. Until the list is rebuilt after an edit, a row's offsets and
        index belong to the old text: selecting, finishing or translating it
        would act on the wrong range."""
        pairs = self._controller.edits.cached_pairs()
        if pairs is None or pairs.revision is not self.segments_page.rendered_revision:
            return None
        row = self.segments_page.segment_list.currentRow()
        return pairs[row] if 0 <= row < len(pairs) else None

    def _render_segment(self, pair, *, refresh_memory: bool = True, status: str | None = None) -> None:
        records = self._controller.reviews.segment_records() if pair is not None else None
        record = records[pair.index] if records is not None and pair.index < len(records) else None
        if pair is None:
            self.segments_page.segment_hint.clear()
            self.segments_page.translate_segment_button.hide()
        else:
            status = status or self._segment_status(pair)
            hints = []
            if status in strings.MANUSCRIPT_SEGMENT_HINT:
                hints.append(strings.MANUSCRIPT_SEGMENT_HINT[status])
            if pair.hard_cut:
                hints.append(strings.MANUSCRIPT_SEGMENT_HINT["hard_cut"])
            result = self._session.result_for(pair, self._payload["source"], self._payload["target"])
            if result and result.report:
                if count := result.report["omitted_issues"]:
                    hints.append(strings.MANUSCRIPT_SEGMENT_HINT["truncated"].format(count=count))
                if count := result.report["dropped_unanchored"]:
                    hints.append(strings.MANUSCRIPT_SEGMENT_HINT["dropped"].format(count=count))
            if record is not None and status != "reviewed" and pair.index in sr.parts_of(self._payload).progress["completed"]:
                hints.append(strings.MANUSCRIPT_SEGMENT_HINT["finished_recheck"])
            if record is not None and record["result"] is not None and record["result"]["truncated"]:
                hints.append(strings.MANUSCRIPT_SEGMENT_TERMS_TRUNCATED.format(
                    number=pair.index + 1, count=len(record["result"]["findings"])))
            self.segments_page.segment_hint.setText("\n".join(hints))
            can_retranslate = (
                pair.status == STATUS_READY
                and not pair.hard_cut
                and 0 < pair.source.core_end - pair.source.core_start <= SEGMENT_LIMIT
            )
            self.segments_page.translate_segment_button.setVisible(pair.status == STATUS_UNTRANSLATED or can_retranslate)
        finished = record is not None and pair.index in sr.parts_of(self._payload).progress["completed"]
        self.segments_page.finish_button.setText(strings.MANUSCRIPT_SEGMENT_UNFINISH if finished else strings.MANUSCRIPT_SEGMENT_FINISH)
        long = self._controller.edits.long_now()
        self.segments_page.finish_button.setVisible(long)
        self.segments_page.next_pending_button.setVisible(long)
        self._render_segment_choices(pair.index if record is not None else None)
        self._update_segment_actions()
        self._render_translate_offer()
        if refresh_memory:
            self._refresh_tm_panel()

    def _render_segment_choices(self, index: int | None) -> None:
        """The segment's choices, then history choices that can come back to it.

        SPEC "Segment choice": in a pending record (no result) every choice
        waits for the segment's check, which realigns it (Runtime step 7), even
        one still confirmed after an edit of the translation alone; the Web
        shows them all as waiting. Only an unconfirmed choice of a record with a
        result needs reconfirmation."""
        choice_model_rows: list[ReviewRow] = []
        if index is not None:
            record = self._payload["segments"][index]
            pending = record["status"] == "pending"
            for choice in record["choices"]:
                template = (strings.MANUSCRIPT_SEGMENT_CHOICE_WAITING if pending
                            else strings.MANUSCRIPT_SEGMENT_CHOICE_ITEM if choice["confirmed"]
                            else strings.MANUSCRIPT_SEGMENT_CHOICE_UNCONFIRMED)
                text = template.format(
                    text=choice["source_span"]["text"], choice=self.terms_page.describe_choice(choice))
                choice_model_rows.append(
                    ReviewRow(user_data=("choice", choice), text=text, tooltip=text)
                )
            history = sr.parts_of(self._payload).history
            for position, _ in sr.restorable(self._payload, index):
                entry = history[position]
                text = strings.MANUSCRIPT_SEGMENT_CHOICE_HISTORY.format(
                    text=entry["source_span"]["text"], choice=self.terms_page.describe_choice(entry))
                choice_model_rows.append(
                    ReviewRow(user_data=("history", position), text=text, tooltip=text)
                )
        self.segments_page.segment_choices.set_rows(choice_model_rows)
        for widget in (self.segments_page.segment_choices, self.segments_page.segment_choice_action, self.segments_page.segment_choice_remove):
            widget.setVisible(bool(choice_model_rows))

    def _selected_segment_choice(self) -> tuple | None:
        row = self.segments_page.segment_choices.current_row_data()
        return row.user_data if row is not None else None

    def _update_segment_actions(self) -> None:
        pair = self._current_segment()
        records = self._controller.reviews.segment_records() if pair is not None else None
        self.segments_page.set_busy(self._translating(), self.composing, pair=pair, records=records,
                                    reconfirmable=self._controller.reconfirmable, ready=self._translate_ready())

    def _segment_choice_primary(self) -> None:
        """Confirm an unconfirmed choice again, or bring a history choice back."""
        selected, pair = self._selected_segment_choice(), self._current_segment()
        if selected is None or pair is None or not self._input_ready():
            return
        if selected[0] == "history":
            self._finish_choice(self._controller.edits.restore_choice(selected[1], pair.index),
                                strings.MANUSCRIPT_SEGMENT_CHOICE_RESTORED)
            return
        self._finish_choice(self._controller.confirm_choice(pair.index, selected[1]),
                            strings.MANUSCRIPT_TERM_CHOICE_RECORDED)

    def _segment_choice_removed(self) -> None:
        selected, pair = self._selected_segment_choice(), self._current_segment()
        if selected is None or selected[0] != "choice" or pair is None or not self._input_ready():
            return
        span = selected[1]["source_span"]
        self._apply_parts_edit(self._controller.edits.unchoose_term(pair.index, span["start"], span["end"]),
                               strings.MANUSCRIPT_TERM_CHOICE_REMOVED)

    def _toggle_finished(self) -> None:
        pair = self._current_segment()
        if pair is None or not self._input_ready() or self._controller.edits.records(self._term_basis) is None:
            return
        finished = pair.index in sr.parts_of(self._payload).progress["completed"]
        outcome = self._controller.edits.set_finished(pair.index, not finished)
        if outcome.reason == REASON_NOT_APPLICABLE:
            return
        self._apply_parts_edit(outcome, strings.MANUSCRIPT_SEGMENT_UNFINISHED if finished
                               else strings.MANUSCRIPT_SEGMENT_FINISHED)

    def _next_pending(self) -> None:
        """The next segment that still needs something: a check, a re-check, a
        retry or a choice to confirm again; wraps around."""
        if not self._input_ready():
            return
        self._show_track(TRACK_SEGMENTS)
        pairs, records = self._controller.edits.current_pairs(), self._controller.reviews.segment_records()
        start = self.segments_page.segment_list.currentRow()
        states = self._segment_statuses(pairs)
        for offset in range(1, len(pairs) + 1):
            row = (start + offset) % len(pairs)
            pair = pairs[row]
            unconfirmed = records is not None and any(not c["confirmed"] for c in records[pair.index]["choices"])
            if states[row] not in ("reviewed", "saved", "screened") or unconfirmed:
                self.segments_page.segment_list.setCurrentRow(row)
                return
        self.status_label.setText(strings.MANUSCRIPT_NO_PENDING_SEGMENT)

    def _select_segment(self, row: int) -> None:
        pair = self._current_segment()
        if pair is not None:
            self._bookmark_segment(pair.index)
            self._select_cores(pair)
        elif row >= 0:
            # Keep Qt's current index. Its offsets are unsafe until refresh.
            self.segments_page.segment_list.clearSelection()
        self._render_segment(pair)
        self._show_position()

    def _select_cores(self, pair) -> None:
        """Select the pair's source and target cores in the editors."""
        self._select_ranges((pair.source.core_start, pair.source.core_end), (pair.target.core_start, pair.target.core_end))

    def _select_ranges(self, source: tuple[int, int], target: tuple[int, int]) -> None:
        with self.scroll_sync.suspended():
            for editor, (start, end) in ((self.source_edit, source), (self.target_edit, target)):
                if end > start:
                    editor.select_raw_span(dict(start=start, end=end, text=self._payload[editor.side][start:end]))
                else:
                    editor.set_raw_cursor_offset(editor.raw_cursor_offset())
                    editor.setExtraSelections([])
        if self._inspector_layout_pending:
            self._recenter_editors_after_layout = True

    def _update_tracks(self) -> None:
        pairs = self._controller.edits.cached_pairs()
        segments = strings.MANUSCRIPT_TRACK_SEGMENTS.format(count=len(pairs) if pairs is not None else "").strip()
        term_total = self._term_summary.count if self._term_summary else 0
        pending = self._controller.reviews.summary.pending_count if self.inspector_scroll.isVisibleTo(self) else 0
        for button, text in (
            (self.semantic_track_button, strings.MANUSCRIPT_TRACK_SEMANTIC.format(count=pending)),
            (self.terms_track_button, strings.MANUSCRIPT_TRACK_TERMS.format(count=term_total)),
            (self.segments_track_button, segments),
        ):
            if button.text() != text:
                button.setText(text)
                button.setAccessibleName(text)
        show_semantic = self._semantic_available() or bool(self.semantic_page.semantic_list.count()) or bool(self._decisions())
        self.semantic_track_button.setVisible(show_semantic)
        if not show_semantic and self.track_group.checkedId() == TRACK_SEMANTIC:
            self.terms_track_button.setChecked(True)
        self._show_position()

    def _show_position(self) -> None:
        listing = (self.terms_page.findings, self.semantic_page.semantic_list, self.segments_page.segment_list)[self.track_group.checkedId()]
        current, total = listing.currentRow(), listing.count()
        self.finding_count.setText(strings.MANUSCRIPT_FINDING_COUNT.format(
            current=current + 1 if 0 <= current < total else 0, total=total))

    def focus_input(self) -> None:
        self.source_edit.setFocus()

    @property
    def document_title(self) -> str:
        return self._path.name if self._path is not None else strings.MANUSCRIPT_UNTITLED

    @property
    def document_path(self) -> Path | None:
        return self._path

    @property
    def document_dirty(self) -> bool:
        return self._controller.edits.dirty

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        # Keep the current context and its replacement visible in short windows.
        rows = 2 if event.size().height() < 650 else 3
        if rows != self.terms_page.findings.fit_rows:
            self.terms_page.findings.fit_rows = rows
            self.terms_page.findings.fit_height()
        compact = event.size().width() < 900
        # Short workspaces need the available height for both editing areas.
        # On a narrow but tall workspace, stacking still offers wider lines.
        stacked = compact and event.size().height() >= 560
        orientation = Qt.Orientation.Vertical if stacked else Qt.Orientation.Horizontal
        if self.editor_splitter.orientation() != orientation:
            self.editor_splitter.setOrientation(orientation)
        if compact != self._compact:
            self._compact = compact
            self.pair_button.setText("" if compact else "调整对应")
            # On a small workspace make room for the manuscript. The action
            # remains available so the inspector can be opened deliberately.
            self.inspector.setVisible(self._inspector_requested and not compact)
            self.inspector_button.setText("" if compact else strings.MANUSCRIPT_RESOURCES)
            self._update_inspector_button()
            self._flush_deferred_inspector_refresh()

    def _toggle_inspector(self) -> None:
        self.set_inspector_visible(self.inspector.isHidden())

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
            self._inspector_layout_pending = False
            self._recenter_editors_after_layout = False
        self._update_inspector_button()

    def _flush_deferred_inspector_refresh(self) -> None:
        """Compute deferred inspector-only cards once the visible tab needs them."""
        if self.reference_scroll.isVisibleTo(self):
            self._refresh_my_terms(derived=True)
        if self.memory_scroll.isVisibleTo(self):
            self._refresh_tm_panel(following=True)
        if not self.inspector_scroll.isVisibleTo(self):
            return
        self._refresh_subtitle_qa()
        if self.terms_page.isVisibleTo(self):
            self._flush_terms()
        else:
            self._restore_segment_terms()
        self._render_structure()
        if (self.semantic_page.isVisibleTo(self)
                and self.semantic_page.rendered_revision != self._controller.reviews.revision):
            self._refresh_semantic()
        self._update_tracks()
        if self._showing_segments():
            self._refresh_segments()

    def _flush_terms(self) -> None:
        self._restore_segment_terms()
        if not self.terms_page.isVisibleTo(self):
            return
        if self._terms is None:
            if self._term_rows_dirty:
                self._clear_term_rows(force=True)
        elif (self._term_rows_dirty or (
                not self.terms_page.findings.source_model.rowCount()
                and (self._terms.places or (self._terms.ambiguous and not self.terms_page.ambiguous_list.count())))):
            self._show_term_rows(quiet=True)
        self._refresh_consistency_lqa(defer=True)

    def _update_inspector_button(self) -> None:
        showing = not self.inspector.isHidden()
        description = strings.MANUSCRIPT_INSPECTOR_HIDE if showing else strings.MANUSCRIPT_INSPECTOR_SHOW
        self.inspector_button.setIcon(icon("panel-right-close" if showing else "panel-right-open"))
        self.inspector_button.setIconSize(QSize(18, 18))
        self.inspector_button.setToolTip(description)
        self.inspector_button.setAccessibleName(description)

    def current_finding_index(self) -> int:
        """Business finding index of the currently selected findings row, or -1."""
        return self.terms_page.findings.current_source_row()

    def select_finding_index(self, index: int) -> bool:
        """Select the findings row for business finding ``index`` (or clear when < 0)."""
        proxy_row = self.terms_page.findings.proxy_row_for_source(index) if index >= 0 else -1
        self.terms_page.findings.setCurrentRow(proxy_row)
        return proxy_row >= 0

    def is_finding_visible(self, index: int) -> bool:
        """Whether business finding ``index`` is currently visible in the findings view."""
        if self._report is None or not 0 <= index < len(self._report["findings"]):
            return False
        return self.terms_page.findings.proxy_row_for_source(index) >= 0

    def _on_finding_row_changed(self, proxy_row: int) -> None:
        self._select_finding(self.terms_page.findings.source_row_for_proxy(proxy_row))

    def _effective_term_view(self) -> str:
        if self._term_view_override is not None:
            return self._term_view_override
        return "grouped" if self._controller.edits.long_now() else "order"

    def _on_term_view_changed(self) -> None:
        self._term_view_override = self.terms_page.term_view_combo.currentData()
        self._refresh_term_list(quiet=True, preferred_index=self.current_finding_index())

    def _on_term_filter_changed(self) -> None:
        self._refresh_term_list(preferred_index=self.current_finding_index())

    def _render_finding(self, index: int) -> None:
        report = self._report
        finding = report["findings"][index] if report is not None and 0 <= index < len(report["findings"]) else None
        self._show_position()
        self._show_distribution(index)
        self._render_inspector_hint()
        reliable = finding is not None and self.target_edit.matches_span(self._terms.places[index]["target_span"])
        self.terms_page.render_finding(self._terms, index, self._payload["segments"], self.report_label.text(),
                                      verified=self._term_basis is not None, reliable=reliable)
        if finding is None:
            self._update_replacement()
            return
        self._update_term_actions()
        self._offer_replacement(index)

    # -- long manuscripts: term choices ------------------------------------------
    def _finding_record(self, index: int) -> tuple[int, int, int] | None:
        """(record, start, end) of a listed long-manuscript finding."""
        if self._terms is not None and 0 <= index < len(self._terms.places):
            return self._terms.places[index]["ref"]
        return None

    def _choice_at(self, index: int) -> dict | None:
        if self._terms is not None and 0 <= index < len(self._terms.places):
            return self._terms.places[index]["choice"]
        return None

    def _update_term_actions(self) -> None:
        index = self.current_finding_index()
        current = self._current_ambiguous()
        self.terms_page.set_busy(
            self._translating(), self.composing,
            can_choose=self._term_basis is not None and self._finding_record(index) is not None,
            can_remove=self._term_basis is not None and self._choice_at(index) is not None,
            can_resolve=current is not None and self._ambiguous_choosable(current[1]),
        )

    def _apply_parts_edit(self, outcome: CommandOutcome, message: str) -> None:
        """A change of choices, history or finished marks as one undoable edit;
        the editors and their caret are left alone."""
        self._commit(outcome, editors=False)
        self.status_label.setText(message)
        if self._controller.edits.long_now():
            self._show_segment_term_report()
        states = self._refresh_segments() if self._showing_segments() else None
        self._update_tracks()
        self._render_semantic_progress(states)

    def _finish_choice(self, outcome: CommandOutcome, message: str) -> None:
        """Show a choice or a restored history entry; a refusal says so instead."""
        if outcome.reason == REASON_FAILED:
            self.status_label.setText(strings.MANUSCRIPT_TERM_CHOICE_FAILED)
            return
        if outcome.reason == REASON_NOT_APPLICABLE:
            return
        self._apply_parts_edit(outcome, message)

    def _choose_term(self) -> None:
        if not self._input_ready() or self._term_basis is None:
            return
        ref = self._finding_record(self.current_finding_index())
        if ref is None:
            return
        candidate_id = self.terms_page.choice_combo.currentData()
        choice = sr.OFFICIAL_PAIR if candidate_id else sr.NOT_A_TERM
        self._finish_choice(self._controller.edits.choose_term(*ref, choice, candidate_id or None),
                            strings.MANUSCRIPT_TERM_CHOICE_RECORDED)

    # -- ambiguous one-character names (ambiguous-mention-v1) -----------------
    def _ambiguous_toggled(self, _open: bool) -> None:
        self._render_ambiguous()

    def _ambiguous_choice(self, finding: dict, ref: tuple[int, int, int] | None) -> dict | None:
        """The owner's choice at an ambiguous name: the segment choice there, or
        the document choice whose span now reads it."""
        if ref is not None:
            segments = self._payload.get("segments") or []
            if ref[0] >= len(segments):
                return None
            return next((c for c in segments[ref[0]]["choices"]
                         if (c["source_span"]["start"], c["source_span"]["end"]) == ref[1:]), None)
        return self._controller.edits.document_choice_at(finding)

    def _ambiguous_row_text(self, finding: dict, ref: tuple[int, int, int] | None) -> str:
        span = finding["source_span"]
        if ref is not None:
            text = strings.MANUSCRIPT_AMBIGUOUS_ITEM.format(text=span["text"], number=ref[0] + 1)
        else:
            text = strings.MANUSCRIPT_AMBIGUOUS_ITEM_DOCUMENT.format(text=span["text"], start=span["start"] + 1,
                                                                    end=span["end"])
        choice = self._ambiguous_choice(finding, ref)
        if choice is not None:
            staged = (strings.MANUSCRIPT_FINDING_CHOSEN if ref is not None and choice["confirmed"]
                      else strings.MANUSCRIPT_FINDING_RECONFIRM if ref is not None
                      else strings.MANUSCRIPT_AMBIGUOUS_STAGED)
            text += f"\n{self.terms_page.describe_choice(choice)} · {staged}"
        return text

    def _render_ambiguous(self) -> None:
        """The folded list of ambiguous names, after the judged findings."""
        items = self._terms.ambiguous if self._terms is not None else []
        count = len(items)
        expanded = self.terms_page.ambiguous_toggle.isChecked()
        self.terms_page.ambiguous_toggle.setText((strings.MANUSCRIPT_AMBIGUOUS_HIDE if expanded
                                       else strings.MANUSCRIPT_AMBIGUOUS_SHOW).format(count=count))
        self.terms_page.ambiguous_toggle.setIcon(icon("chevron-down" if expanded else "chevron-right"))
        self.terms_page.ambiguous_toggle.setVisible(bool(count))
        row = self.terms_page.ambiguous_list.currentRow()
        self.terms_page.ambiguous_list.blockSignals(True)
        self.terms_page.ambiguous_list.set_rows([
            ReviewRow(
                text=self._ambiguous_row_text(finding, ref),
                state=review_states.UNEVALUATED,
                state_label=strings.MANUSCRIPT_VERDICT_NOT_EVALUATED,
            )
            for finding, ref in items
        ])
        self.terms_page.ambiguous_list.setCurrentRow(row if 0 <= row < count else (0 if count else -1))
        self.terms_page.ambiguous_list.blockSignals(False)
        self.terms_page.ambiguous_area.setVisible(bool(count) and expanded)
        # As tall as its rows (a usual report has one or two), at most three.
        self.terms_page.ambiguous_list.fit_height()
        self._render_ambiguous_actions()

    def _current_ambiguous(self) -> tuple[dict, tuple[int, int, int] | None] | None:
        row = self.terms_page.ambiguous_list.currentRow()
        return self._terms.ambiguous[row] if self._terms and 0 <= row < len(self._terms.ambiguous) else None

    def _ambiguous_choosable(self, ref: tuple[int, int, int] | None) -> bool:
        composing = self.composing
        if composing or self._translating():
            return False
        if ref is not None:
            return self._term_basis is not None
        latest = self._controller.edits.latest_trusted()
        return latest is not None and not latest["report"]["truncated"]

    def _render_ambiguous_actions(self) -> None:
        current = self._current_ambiguous()
        self.terms_page.ambiguous_actions.setVisible(current is not None)
        if current is None:
            self.terms_page.ambiguous_combo.clear()
            self.terms_page.ambiguous_state.clear()
            self.terms_page.ambiguous_state.hide()
            return
        finding, ref = current
        choice = self._ambiguous_choice(finding, ref)
        self.terms_page.fill_candidates(self.terms_page.ambiguous_combo, finding["candidates"], choice)
        self._update_term_actions()
        free = self._ambiguous_choosable(ref)
        if not free and (ref is None or self._term_basis is None):
            state = strings.MANUSCRIPT_TERM_CHOICE_WAIT
        elif choice is None:
            state = strings.MANUSCRIPT_AMBIGUOUS_NONE
        else:
            state = strings.MANUSCRIPT_TERM_CHOICE_CHOSEN.format(choice=self.terms_page.describe_choice(choice))
        self.terms_page.ambiguous_state.setText(state)
        self.terms_page.ambiguous_state.show()

    def _adopt_ambiguous(self) -> None:
        current = self._current_ambiguous()
        if current is None:
            return
        wanted = self.terms_page.ambiguous_combo.currentData()
        candidate = next((c for c in current[0]["candidates"] if c["candidate_id"] == wanted), None)
        if candidate is not None:
            self._choose_ambiguous(candidate)

    def _select_ambiguous(self, _row: int) -> None:
        self._render_ambiguous_actions()
        current = self._current_ambiguous()
        if current is None:
            return
        with self.scroll_sync.suspended():
            located = self.source_edit.select_raw_span(current[0]["source_span"])
        self.target_edit.setExtraSelections([])
        self.status_label.setText(strings.MANUSCRIPT_LOCATED if located else strings.MANUSCRIPT_PARTIAL_LOCATION)

    def _choose_ambiguous(self, candidate: dict | None) -> None:
        """Adopt a candidate pair, or mark the character an ordinary word. The
        choice goes out as a resolution with the next check."""
        current = self._current_ambiguous()
        if current is None or not self._input_ready():
            return
        finding, ref = current
        if not self._ambiguous_choosable(ref):
            return
        span = finding["source_span"]
        message = (strings.MANUSCRIPT_AMBIGUOUS_ADOPTED.format(zh=candidate["zh"], en=candidate["en"])
                   if candidate is not None else strings.MANUSCRIPT_AMBIGUOUS_IGNORED.format(text=span["text"]))
        row = self.terms_page.ambiguous_list.currentRow()
        if ref is not None:
            choice = sr.OFFICIAL_PAIR if candidate is not None else sr.NOT_A_TERM
            self._finish_choice(self._controller.edits.choose_term(
                *ref, choice, candidate["candidate_id"] if candidate is not None else None), message)
        else:
            latest = self._controller.edits.latest_trusted()
            outcome = self._controller.edits.choose_document(finding, candidate)
            if outcome.reason == REASON_FULL:
                self.status_label.setText(strings.MANUSCRIPT_TERM_CHOICE_FAILED)
                return
            if not outcome.committed or latest is None:
                return
            self._commit(outcome, editors=False)
            # The text is what the report was made for: it stays listed, and
            # the staged choice goes out with the next check.
            self._show_term_report(latest["report"])
            self.status_label.setText(message)
        if 0 <= row < self.terms_page.ambiguous_list.count():
            self.terms_page.ambiguous_list.setCurrentRow(row)

    def _unchoose_term(self) -> None:
        if not self._input_ready():
            return
        index = self.current_finding_index()
        ref = self._finding_record(index)
        if ref is None or self._choice_at(index) is None:
            return
        self._apply_parts_edit(self._controller.edits.unchoose_term(*ref), strings.MANUSCRIPT_TERM_CHOICE_REMOVED)

    def _request_lookup(self) -> None:
        if not self._input_ready():
            return
        index = self.current_finding_index()
        if self._report is not None and 0 <= index < len(self._report["findings"]):
            source = self._report["findings"][index].get("source_span") or {}
            term = source.get("text")
            if isinstance(term, str) and term:
                self.lookup_requested.emit(term)

    def _sync_primary_cta(self) -> None:
        translate_primary = self._controller.edits.ownership.info["pending"] or not self._payload["target"] or self._translate_state in ("paused", "failed")
        changed = False
        for button, target_name in (
            (self.translate_button, "primaryButton" if translate_primary else "commandButton"),
            (self.review_button, "commandButton" if translate_primary else "primaryButton"),
        ):
            if button.objectName() != target_name:
                button.setObjectName(target_name)
                button.style().unpolish(button)
                button.style().polish(button)
                changed = True
        if changed:
            icon_color = "accent-fg" if translate_primary else ""
            self.translate_button.setIcon(icon("languages", icon_color or None))
            self.translate_button.setProperty("iconColor", icon_color)

    def _render_delivery_hint(self, ready: bool, blocked: bool) -> None:
        hint = self._controller.edits.ownership.delivery_check
        if hint and not blocked:
            if self.delivery_banner is None:
                self.delivery_banner = Banner(self)
                self._page_layout.insertWidget(self._page_layout.indexOf(self.work_splitter), self.delivery_banner)
            banner = self.delivery_banner
            repeated = "focus" in hint
            why = "译文有一行和上一段末尾相同，请对照原文。" if repeated else "译文与原文用字相同，可能漏译了。"
            message = f"第 {hint['index'] + 1} 段{why}"
            retry = ready and hint['source'][1] - hint['source'][0] <= SEGMENT_LIMIT
            tag = f"{hint['id']}/{retry}"
            if banner.message_text != message or banner.property("passage") != tag:
                banner.setProperty("passage", tag)

                def choose(action):
                    current = self._controller.edits.ownership
                    active = current.delivery_check
                    if active and active["id"] == hint["id"]:
                        self._pair_selection(current, action, active["source"], active.get("focus", active["target"]))

                actions = [("对照这段", lambda: choose("locate"))]
                if retry:
                    actions.append((strings.MANUSCRIPT_RETRANSLATE_SEGMENT, lambda: choose("translate")))
                actions.append(("保留这段译文" if repeated else "这次保留原文", lambda: choose("keep")))
                banner.show_message(message, SEVERITY_WARN, actions=actions, closable=False, primary=True)
        elif self.delivery_banner is not None and self.delivery_banner.is_showing():
            self.delivery_banner.clear()

    def _update_controls(self, *, states: list[str] | None = None, editing: bool = False) -> None:
        self._sync_translation()
        self._sync_primary_cta()
        busy = self._busy()
        if self._translating():
            self._clear_translation_error()
        composing = self.composing
        valid = self._payload["source"] and self._payload["target"]
        self.review_button.setEnabled(bool(self._api_client.is_configured and valid and not busy and not composing))
        self.check_screened_button.setEnabled(self.review_button.isEnabled())
        ready = self._translate_ready()
        self.translate_button.setEnabled(not busy and not composing and (
            self._controller.edits.ownership.needs_pairing or ready
            or isinstance(self._api_client, DirectClient) and not _blank(self._payload["source"])
        ))
        self.copy_result_button.setEnabled(bool(self._payload["target"]) and not composing)
        self._render_delivery_hint(ready, busy or composing)
        self._render_translate_offer()
        doc = self._controller.edits.ownership
        self.pair_button.setVisible(doc.needs_pairing or doc.info["count"] > 1)
        if self.find_bar.isVisible():
            self.find_bar.update_controls()
        self._update_replacement()
        self.undo_button.setEnabled(self._controller.edits.can_undo() and not composing)
        self.redo_button.setEnabled(self._controller.edits.can_redo() and not composing)
        self._update_segment_actions()
        if self.inspector_scroll.isVisibleTo(self):
            self.layers_card.set_busy(composing or self._translating(), self._controller.reviews)
        self._sync_review_changed_button()
        if editing:
            return
        self.retrieval_bar.set_busy(busy)
        self.review_button.setVisible(not busy)
        self.cancel_button.setEnabled(busy)
        self.cancel_button.setVisible(busy)
        self.cancel_button.setText(strings.MANUSCRIPT_REVIEW_PAUSE if self._semantic_running() or self._translating()
                                   else strings.CANCEL_BUTTON)
        self.pair_button.setEnabled(not busy and not composing)
        self.pair_action.setEnabled(not busy and not composing)
        self.inspect_button.setEnabled(not composing)
        self.promote_editor_button.setEnabled(not composing)
        if self.conflict_list is not None:
            self.resolve_conflicts_save_button.setEnabled(not composing and not busy)
            self.export_prose_button.setEnabled(not composing)
        self.entity_profiles_button.setEnabled(not composing and not self._translating())
        self._update_term_actions()
        self._update_tracks()
        self._update_semantic_actions()
        self._render_semantic_progress(states)

    def _render_document_labels(self) -> None:
        source_language, target_language = (("EN", "ZH") if self._payload["direction"] == "zh" else ("ZH", "EN"))
        auto = self.direction_combo.currentData() == "auto"
        self.source_header_label.set_full_text(strings.INPUT_LABEL if auto else f"{strings.INPUT_LABEL} · {source_language}")
        if self.preview.isHidden():
            self.target_header_label.set_full_text(strings.RESULT_LABEL if auto else f"{strings.RESULT_LABEL} · {target_language}")
        self.entity_profiles_button.setText(
            strings.ENTITY_PROFILES_EDIT.format(count=len(self._payload.get("entity_profiles") or ())))
        choices, history = len(self._payload["choices"]), len(self._payload["history"])
        self.history_label.setVisible(bool(choices or history))
        self.history_label.setText(strings.MANUSCRIPT_SAVED_DETAILS.format(choices=choices, history=history))

    def _document_changed(self, review=None) -> None:
        self.segments_page.document_changed(review)
        if review is None:
            self._render_document_labels()
        dirty = self.document_dirty
        self.document_label.set_full_text(self.document_title + (" *" if dirty else ""))
        # Later edits must not postpone the first recoverable snapshot.
        if not dirty:
            self._clear_recovery_draft()
        elif self._draft_job is not None:
            self._draft_pending = True
        elif self._recovery_path is not None and not self._recovery_timer.isActive() and not self._closed:
            # After exhaustion, only a new edit can arm this one delayed probe.
            cooldown = int(1000 * (self._draft_resume_at - monotonic()))
            self._recovery_timer.start(max(1500, cooldown))
        self.documentChanged.emit()

    def _render_review_state(self) -> None:
        labels = {
            "none": strings.MANUSCRIPT_NO_REPORT,
            "history": strings.MANUSCRIPT_HISTORY,
            "reviewing": strings.MANUSCRIPT_REVIEWING,
            "stale": strings.MANUSCRIPT_REPORT_STALE,
            "stopped": strings.MANUSCRIPT_REVIEW_STOPPED,
            "cancelled": strings.STATUS_CANCELLED_NOTE,
            "error": self._controller.reviews.review_detail,
        }
        tooltip = strings.MANUSCRIPT_REPORT_NOTE
        summary = self._term_summary
        if self._review_state == "saved" and summary is not None:
            label = strings.MANUSCRIPT_SAVED_REPORT.format(count=summary.count)
        elif self._review_state == "current" and summary is not None:
            if 0 <= summary.checked < summary.total:
                label = strings.MANUSCRIPT_SCOPED_REPORT.format(
                    checked=summary.checked, total=summary.total,
                    count=summary.count, not_evaluated=summary.not_evaluated,
                )
                tooltip = strings.MANUSCRIPT_SCOPED_REPORT_NOTE.format(
                    checked=summary.checked, total=summary.total,
                )
            else:
                label = strings.MANUSCRIPT_CURRENT_REPORT.format(
                    count=summary.count, not_evaluated=summary.not_evaluated,
                )
            if summary.truncated:
                label += strings.MANUSCRIPT_REPORT_TRUNCATED
            if summary.stale:
                label += strings.MANUSCRIPT_REPORT_RECHECK.format(count=summary.stale)
        else:
            label = labels.get(self._review_state, strings.MANUSCRIPT_NO_REPORT)
        self.report_label.setText(label)
        self.report_label.setVisible(bool(label) and label != strings.MANUSCRIPT_NO_REPORT)
        self.report_label.setToolTip(tooltip)
        request_id = self._controller.reviews.request_id or strings.REQUEST_ID_PLACEHOLDER
        self.request_id_label.setText(strings.REQUEST_ID_LABEL.format(request_id=request_id))

    def _set_review_state(self, state: str, *, detail: str = "", request_id: str | None = None) -> None:
        if state != self._review_state:
            self.segments_page.document_changed(None)
        self._controller.reviews.set_review_state(state, detail=detail, request_id=request_id)

    def _editor_state(self) -> dict:
        return {"side": self._last_side,
                "source": self.source_edit.last_edit_view or self.source_edit.view_state(),
                "target": self.target_edit.last_edit_view or self.target_edit.view_state()}

    def _restore_editor_state(self, state: dict) -> None:
        editor = self.source_edit if state["side"] == "source" else self.target_edit
        editor.setFocus(Qt.FocusReason.OtherFocusReason)
        with self.scroll_sync.suspended():
            for side, widget in (("source", self.source_edit), ("target", self.target_edit)):
                widget.restore_view_state(state[side])

    def _commit(self, outcome: CommandOutcome, *, editors: bool) -> bool:
        """Only write back commands whose edits did not originate in the editors."""
        self._finish(outcome.edit, editors=editors)
        return outcome.committed

    def _finish(self, edit: EditOutcome | None, *, editors: bool) -> None:
        """Write a committed edit into the editors and refresh what it changed."""
        if edit is None or not edit.committed:
            return
        if self.status_label.text().startswith(strings.MANUSCRIPT_SAVE_DONE):
            self.status_label.setText(strings.MANUSCRIPT_UNSAVED)
        if editors:
            with self.scroll_sync.suspended():
                self.preview.write_through(lambda: self._show_payload(keep_view=True, changes=edit.changes, splices=edit.splices))
        elif not self.preview.isHidden():
            self.preview.display(None)
        self._after_edit(edit)

    def _after_edit(self, outcome: EditOutcome) -> None:
        self._clear_translation_feedback()
        self._hide_tm_promote_bar()
        self._consistency_feedback = ""
        self._changed_review = None
        self.consistency_card.invalidate_actions()
        if self._structured is not None and self._structured.kind == "srt":
            self.subtitle_qa_card.invalidate()
        if outcome.semantic_cleared:
            self.status_label.setText(strings.MANUSCRIPT_SEMANTIC_DIRECTION_CHANGED)
        plain = not (self._term_summary or self._session.results or self.semantic_page.has_rendered_summary
                     or self._busy() or self.composing or outcome.semantic_cleared)
        if outcome.review_inputs_changed:
            self._invalidate_report(update_controls=False)
        if self._conflict_mode:
            self._refresh_conflicts()
        self._derived_timer.start()
        self._render_structure(text_changed=True, refresh_progress=False)
        self.find_bar.invalidate()
        self._update_controls(editing=plain)
        if self.tm_panel.summary:
            self.tm_panel.clear_reuse()
        if not self._translating():
            self._render_prompt_references()
        elif self.prompt_references_panel.record:
            self.prompt_references_panel.set_stale(True)

    def _apply_edit(self, value: dict, *, editors_already_updated: bool = False, edits: list | None = None,
                    landing: Document | None = None) -> None:
        outcome = self._controller.edits.apply_edit(value, edits=edits, landing=landing)
        self._finish(outcome, editors=not editors_already_updated)

    def _apply_endpoint_state(self) -> None:
        self._render_inspector_hint()
        if self.knowledge_panel._task is None:
            self.knowledge_panel._sync_controls()
        self._update_controls()

    def _on_composition_changed(self) -> None:
        composing = self.composing
        if not composing:
            self._controller.edits.end_composition()
        if self.target_edit._ime_active:
            self.preview.dismiss()
        elif self.preview.isHidden() and self.target_edit.document().isEmpty():
            self.preview.display(None)
        if composing and self._review_state == "reviewing":
            self._invalidate_report()
        index = self.current_finding_index()
        if self._report is not None and 0 <= index < len(self._report["findings"]):
            finding = self._report["findings"][index]
            for editor, key in ((self.source_edit, "source_span"), (self.target_edit, "target_span")):
                if editor._ime_active:
                    # A selected span can collapse while Qt displays preedit.
                    editor.setExtraSelections([])
                elif not composing:
                    editor.select_raw_span(finding.get(key), move_cursor=False)
        self._update_controls()

    @property
    def composing(self) -> bool:
        return self.source_edit._ime_active or self.target_edit._ime_active

    def _input_ready(self) -> bool:
        if self.composing:
            self.status_label.setText(strings.MANUSCRIPT_FINISH_INPUT)
            return False
        return True

    def closeEvent(self, event) -> None:
        self.cancel_background_work()
        super().closeEvent(event)

    def cancel_background_work(self, *, clear_recovery_draft: bool = False) -> None:
        """Stop every request this view started (window close)."""
        self._closed = True
        self._cancel_consistency_scan()
        self._controller.edits.end_group()
        self._clear_transient_views()

        self._recovery_timer.stop()
        self._draft_job = None
        if clear_recovery_draft:
            self._clear_recovery_draft()
        self._release_offer()
        self._controller.reviews.cancel_pending()
        self._stop_semantic()
        self._stop_translation()
        self.provenance.reset_collisions()
        # A Layer 1 check or repair preview in flight would otherwise answer into a closed view.
        self._controller.reviews.cancel_structure_check()
        self._controller.reviews.cancel_repair_preview()
        if hasattr(self, "knowledge_panel"):
            self.knowledge_panel.cancel_background_work()

    @staticmethod
    def _has_recovery_content(payload: dict) -> bool:
        return has_recovery_content(payload)

    def _offer_recovery_draft(self, after: Path | None = None, *, again: bool = False) -> None:
        """Offer a draft whose window is gone, the next one after ``after``.
        ``again``: one was just dealt with, so say which this one is."""
        self._release_offer()
        self.recovery_banner.clear()
        if self._recovery_path is None:
            return
        offer = self._offer = offer_draft(self._recovery_path, self._has_recovery_content, after)
        if offer is None:
            return
        state = offer.state
        discard = (strings.RECOVERY_DISCARD_BUTTON, self._discard_recovery_draft)
        if state.payload is not None:
            message = (
                strings.RECOVERY_DRAFT_BANNER.format(time=state.saved_at)
                if state.saved_at
                else strings.RECOVERY_DRAFT_BANNER_NO_TIME
            )
            if state.dropped_conflicting_choices > 0:
                message += strings.RECOVERY_DROPPED_CONFLICTS_NOTE.format(
                    count=state.dropped_conflicting_choices
                )
            severity = SEVERITY_INFO
            actions = [(strings.RECOVERY_RESTORE_BUTTON, lambda s=state: self._restore_recovery_draft(s)),
                       discard]
        else:
            message, severity, actions = strings.RECOVERY_DRAFT_CORRUPT_BANNER, SEVERITY_WARN, [discard]
        payload = state.payload or {}
        start = (payload.get("source") or payload.get("target") or "").strip().partition("\n")[0][:20]
        if offer.others:
            note = strings.RECOVERY_OTHER_DRAFTS_NOTE if start else strings.RECOVERY_OTHER_DRAFTS_COUNT_NOTE
            message += note.format(count=offer.others, start=start)
            actions.append((strings.RECOVERY_NEXT_BUTTON,
                            lambda path=offer.path: self._offer_recovery_draft(path)))
        elif again and start:
            message += strings.RECOVERY_ANOTHER_DRAFT_NOTE.format(start=start)
        self.recovery_banner.show_message(message, severity, actions=actions, closable=True)

    def _release_offer(self) -> None:
        if self._offer is not None:
            self._offer.release()
            self._offer = None

    def _restore_recovery_draft(self, state: RecoveryState) -> None:
        if state.payload is None:
            return
        payload = dict(state.payload)
        if "translation_state" not in payload and state.translation_state is not None:
            payload["translation_state"] = state.translation_state
        if not self.source_edit.can_display(payload["source"]) or not self.target_edit.can_display(payload["target"]):
            self.status_label.setText(strings.MANUSCRIPT_UNSUPPORTED_TEXT)
            return
        offered = self._offer is not None and self._offer.state is state
        if offered and not self.confirm_discard():
            return
        self.recovery_banner.clear()
        self._replace_document(payload, Path(state.source_path) if state.source_path else None, recovered=True)
        if offered:
            self._take_draft()
        else:
            self._save_recovery_snapshot()
        self._offer_recovery_draft(again=True)  # the next one, if there is one

    def _take_draft(self) -> None:
        """Make the restored draft this window's, with no moment without one on
        disk. One of this version stays where it is: its file and its lock become
        ours. The single draft of 0.26.0 is written anew before it is removed."""
        offer, self._offer = self._offer, None
        if offer.path.name == LEGACY_DRAFT_NAME:
            offer.copied(self._save_recovery_snapshot() and self._drafts.wait())
            return
        self._recovery_path, self._draft_lock = offer.path, offer.lock
        self._save_recovery_snapshot()

    def _discard_recovery_draft(self) -> None:
        if self._offer is not None:
            self._offer.discard()
            self._offer = None
        self._offer_recovery_draft(again=True)

    def _draft_result(self, job) -> None:
        if job is not self._draft_job:
            return
        self._draft_job = None
        pending, self._draft_pending = self._draft_pending, False
        written = job.result()
        if written is True:
            if pending:
                self._save_recovery_snapshot()
            else:
                self._draft_settled()
        else:
            self._draft_missed(written, pending=pending)

    def _draft_missed(self, result=False, *, pending=False) -> None:
        self._draft_misses += 1
        if result is False and self._draft_misses <= len(_DRAFT_RETRIES_MS):
            self._recovery_timer.start(_DRAFT_RETRIES_MS[self._draft_misses - 1])
            if self._draft_misses < _DRAFT_MISSES_TOLD:
                return
        else:
            self._draft_resume_at = monotonic() + _DRAFT_COOLDOWN
            if pending:
                self._recovery_timer.start(_DRAFT_COOLDOWN * 1000)
        message = strings.RECOVERY_TOO_LARGE if result is None else strings.RECOVERY_SAVE_FAILED
        if self.draft_warning is None:
            self.draft_warning = Banner(self)
            self._page_layout.insertWidget(self._page_layout.indexOf(self.recovery_banner) + 1, self.draft_warning)
        if self.draft_warning.message_text != message:
            self.status_label.setText(message)
            self.draft_warning.show_message(message, SEVERITY_WARN, actions=[
                ("重试自动保存", self._retry_draft),
                ("另存为", lambda: self.save_document(save_as=True)),
            ], closable=False)

    def _retry_draft(self) -> None:
        self._recovery_timer.stop()
        self._save_recovery_snapshot()

    def retry_unprotected_draft(self) -> None:
        if (self._draft_resume_at and monotonic() >= self._draft_resume_at
                and self._draft_job is None and not self._recovery_timer.isActive() and self.document_dirty):
            self._retry_draft()

    def _draft_settled(self) -> None:
        """The latest draft reached disk, or none is needed."""
        self._draft_misses = 0
        self._draft_resume_at = 0.0
        if self.draft_warning is not None:
            self.draft_warning.clear()
        if self.status_label.text() in (strings.RECOVERY_SAVE_FAILED, strings.RECOVERY_TOO_LARGE):
            self.status_label.setText("")

    def _clear_recovery_draft(self) -> None:
        self._recovery_timer.stop()
        self._draft_job = None
        self._draft_pending = False
        if self._draft_lock is not None:
            self._recovery_path = self._drafts.retire(self._recovery_path, self._draft_lock)
            self._draft_lock = None
        self._draft_settled()

    def _save_recovery_snapshot(self) -> bool:
        """Queue at most one detached snapshot, even during streamed edits."""
        if self._recovery_path is None or self._closed:
            return False
        if self._draft_job is not None:
            if not self._draft_job.done():
                return False
            self._draft_result(self._draft_job)
            return self._draft_job is not None
        if self._draft_misses and self._recovery_timer.isActive():
            return False
        self._recovery_timer.stop()
        if self.document_dirty and self._has_recovery_content(self._payload):
            try:
                if self._draft_lock is None:
                    self._draft_lock = claim_draft(self._recovery_path, writing=True)
                if self._draft_lock is None:
                    self._draft_missed()
                    return False
                snapshot = copy_payload(self._controller.reviews.file_payload(self.bookmarked_segment()))
                # The native session advances in place. Read it here without
                # forking (which would also close the user's undo group).
                frozen = freeze(self._controller.edits.ownership, draft=True)
            except WorkfileError as exc:
                self._draft_missed(None if exc.code == "workfile_too_large" else REFUSED)
                return False
            except (PermissionError, ValueError, TypeError, OverflowError, RecursionError, RuntimeError):
                self._draft_missed(REFUSED)
                return False
            except OSError:
                self._draft_missed()
                return False
            path, source_path = self._recovery_path, self._path

            # Keep the lock alive even if Qt destroys the owner mid-write.
            def write_draft(_lock=self._draft_lock) -> None:
                to_write, _ = sr.with_file_parts(snapshot)
                to_write.update(frozen.fields())
                save_recovery(path, to_write, source_path=source_path)

            owner = weakref.ref(self)

            def finished(job):
                view = owner()
                if view is not None and not job.cancelled():
                    try:
                        view._draft_finished.emit(job)
                    except RuntimeError:  # Qt already destroyed this window
                        pass

            self._draft_job = self._drafts.submit(write_draft)
            self._draft_job.add_done_callback(finished)
            return True
        return False

    def _invalidate_report(self, *, update_controls: bool = True, force_clear: bool = False) -> None:
        previous = self._review_state
        self._controller.reviews.cancel_pending()
        # A caret highlight can be left by any track, even without a report.
        self.source_edit.setExtraSelections([])
        self.target_edit.setExtraSelections([])
        if previous in ("current", "stale", "saved"):
            state = "stale"
        elif previous == "reviewing":
            state = "stopped"
        else:
            state = "history" if self._payload["history"] else "none"
        if self._term_summary is None and state == previous and not force_clear:
            return
        self._clear_term_rows(force=force_clear)
        self._set_review_state(state)
        if update_controls:
            self._update_controls()

    def set_api_client(self, api_client) -> None:
        """Replace the active client across controller, runners and knowledge panel."""
        self._controller.api_client = api_client
        self.knowledge_panel.set_api_client(api_client)
        self._update_controls()

    def _clear_transient_views(self):
        self._clear_pair_menu()
        self._clear_translation_feedback()
        self.preview.display(None)
        for picker in self.findChildren(PairingDialog):
            picker.reject()
        if self.context_dialog is not None:
            self.context_dialog.reject()

    def reset_for_endpoint_change(self) -> None:
        self._clear_transient_views()
        self.clear_llm_hint_banner()
        self._invalidate_report(update_controls=False)
        self._stop_translation()
        self._payload.update(self._controller.reviews.file_payload())
        self._controller.reviews.reset_session()
        self._capabilities = None
        self._clear_prompt_references()
        if hasattr(self, "knowledge_panel"):
            self.knowledge_panel.reset_for_endpoint_change()
        self.provenance.reset()
        # Another service: its basis is unknown until its first check.
        states = self._refresh_segments() if self._showing_segments() else None
        self._render_structure(text_changed=True, refresh_progress=False)
        if isinstance(self._api_client, DirectClient):
            self.status_label.setText(strings.MANUSCRIPT_LOCAL_RECHECK if self._payload["target"] else "")
        else:
            self.status_label.setText(strings.MANUSCRIPT_ENDPOINT_CHANGED)
        self._update_controls(states=states)

    def _direction_changed(self) -> None:
        if self._updating:
            return
        self.preview.display(None)
        direction = self.direction_combo.currentData()
        if direction == "auto" and self._payload["source"].strip():
            self._resolve_direction()
        elif direction != "auto" and direction != self._payload["direction"]:
            self._finish(self._controller.edits.set_direction(direction), editors=False)
        else:
            self._render_document_labels()

    def _resolve_direction(self) -> None:
        # Resolve once per new draft, before the runner selects direction-specific
        # memory and glossary entries. Count Han ranges separately to exclude Hangul.
        if self.direction_combo.currentData() == "auto" and self._payload["source"].strip():
            text = unicodedata.normalize("NFKC", self._payload["source"])
            cjk = len(re.findall(
                r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002ebef]", text
            ))
            direction = "zh" if not cjk or len(re.findall("[a-zA-Z]", text)) > 4 * cjk else "en"
            self.direction_combo.setCurrentIndex(self.direction_combo.findData(direction))

    def _on_edit(self, editor: LosslessEditor) -> None:
        if self._updating:
            return
        self.preview.display(None)
        side, reported = editor.side, editor.last_edit
        text = editor.raw_text()
        outcome = self._controller.edits.edit_text(
            side, text, edit=reported, transfer=editor.transfer, pasted=editor.pasting,
            composing=editor.composition_continues,
        )
        self._finish(outcome, editors=False)

    def _check_screened(self) -> None:
        if self._input_ready() and not self._busy() and self._api_client.is_configured:
            self._controller.reviews.check_screened()

    def _start_review(self) -> None:
        """Start the document review from the text as it is now."""
        if not self.review_button.isEnabled() or not self._input_ready():
            return
        self._resolve_direction()
        self._open_inspector(self.inspector_scroll)
        self.inspector_scroll.verticalScrollBar().setValue(0)
        self._controller.reviews.start_review()

    def _clear_pair_menu(self) -> None:
        menu = self.pair_button.menu()
        for action in menu.actions():
            menu.removeAction(action)
            # Qt hides a menu before emitting triggered for the chosen action.
            if action.parent() is menu:
                action.deleteLater()

    def _pair_menu(self, menu: QMenu, *, navigation: bool = False) -> None:
        if navigation:
            menu.clear()
        if self._busy() or self.composing:
            return
        edits = self._controller.edits
        shown, revision = edits.ownership, edits.document_revision

        def current():
            return (shown is edits.ownership and revision == edits.document_revision
                    and not self._busy() and self._input_ready())

        def selection(editor):
            span = editor.raw_selection()
            if span and editor.raw_text()[slice(*span)].strip():
                return span

        source, target = selection(self.source_edit), selection(self.target_edit)
        menu.addAction(self.pair_action)
        if navigation:
            progress = shown.planned
            for title, spans in (("下一处待确认", progress.unresolved), ("下一处已跳过", progress.omitted)):
                if not spans:
                    continue
                offset = source[1] if source else self.source_edit.raw_cursor_offset()
                span = next((s for s in spans if s[0] >= offset), spans[0])

                def locate(_checked=False, span=span):
                    if current():
                        self._select_ranges(span, (0, 0))
                        self.source_edit.setFocus()

                menu.addAction(f"{title}（{len(spans)}）").triggered.connect(locate)
            if menu.actions():
                menu.addSeparator()
        if not source:
            if navigation:
                menu.addAction("请先选中原文，可跨段选择").setEnabled(False)
            return

        for kind, label in (("align", "将两侧选区配对"), ("order", "按顺序逐段配对"),
                            ("release", "解除所选对应"), ("pending", "留待翻译"), ("omit", "跳过所选原文")):
            if kind in ("align", "order") and not target:
                if navigation and kind == "align":
                    menu.addAction("选中对应的译文即可配对").setEnabled(False)
                continue
            menu.addAction(label).triggered.connect(partial(self._pair_selection, shown, kind, source, target))

    def _cancel_review(self) -> None:
        """The cancel button: pause what is in flight, in the order a press means
        it (see DocumentRunController.cancel_review)."""
        self._controller.cancel_review()

    # -- segmented term and semantic run --------------------------------------
    def _stop_semantic(self, state: str | None = None) -> None:
        """Hard stop of the segmented run; results already stored stay."""
        self._controller.reviews.stop_semantic(state)

    # -- translation in the manuscript ---------------------------------------
    def _translate_ready(self) -> bool:
        composing = self.composing
        return bool(self._api_client.is_configured and not self._busy() and not composing
                    and not _blank(self._payload["source"]))

    def _stop_translation(self) -> None:
        """Hard stop: nothing is written and nothing is offered afterwards."""
        self.preview.display(None)
        self._controller.translator.stop_translation()

    def _sync_translation(self) -> None:
        """An edit, an undo or a redo withdraws the offer to continue."""
        self._controller.translator.sync_edits()
        previous = self._controller.translator.withdraw_translation_offer()
        if previous is not None and self.status_label.text() == previous:
            self.status_label.setText(strings.MANUSCRIPT_REPORT_NOTE)

    def _can_repeat_translation(self) -> bool:
        doc = self._controller.edits.ownership
        if doc.info["pending"] or doc.info["count"] != 1 or not doc.target:
            return False
        stats = doc.stats
        return stats["machine"] == 1 and not stats["protected"] and not stats["orphans"]

    def _render_translate_offer(self) -> None:
        """Both translate buttons say what the next press does."""
        offer = {"paused": strings.MANUSCRIPT_TRANSLATE_CONTINUE,
                 "failed": strings.MANUSCRIPT_TRANSLATE_RETRY}.get(self._translate_state)
        button_offer = offer or (
            strings.MANUSCRIPT_TRANSLATE_RESUME if self._controller.translator.has_resumable_remainder() else None
        )
        button = self.translate_button
        label = button_offer or ("核对对应" if self._controller.edits.ownership.needs_pairing else strings.MANUSCRIPT_TRANSLATE)
        if not button_offer and self._can_repeat_translation():
            label = strings.TRANSLATE_AGAIN
        button.setText(label)
        tip = strings.TRANSLATE_AGAIN_TIP if label == strings.TRANSLATE_AGAIN else strings.TRANSLATE_COST_NOTE
        button.setToolTip(f"{label}（Ctrl+Shift+T）\n{tip}")
        button.setAccessibleName(label)
        pair = self._current_segment()
        segment_default = (
            strings.MANUSCRIPT_RETRANSLATE_SEGMENT
            if pair is not None and pair.status == STATUS_READY
            else strings.MANUSCRIPT_TRANSLATE_SEGMENT
        )
        self.segments_page.translate_segment_button.setText(offer or segment_default)

    def _clear_translation_feedback(self) -> None:
        if not self.kind_badge.isHidden():
            self.kind_badge.hide()
            self.copy_request_button.hide()
            self.copy_request_button.setProperty("requestId", None)
            self.copy_request_button.setToolTip("")
        self._clear_translation_error()

    def _clear_translation_error(self) -> None:
        if self.llm_hint_banner.property("translationError"):
            self.clear_llm_hint_banner()

    def show_translation_error(self, exc: ClientError) -> None:
        presentation = error_presentation.presentation_for(exc.code)
        callback = {
            error_presentation.ACTION_ENTER_TOKEN: self._on_enter_token,
            error_presentation.ACTION_OPEN_SETTINGS: self.connect_requested.emit,
            error_presentation.ACTION_RETRY: self._translate,
        }.get(presentation.action)
        actions = ((presentation.action_label, callback),) if callback and presentation.action_label else ()
        self.llm_hint_banner.setProperty("translationError", True)
        self.llm_hint_banner.show_message(exc.message, presentation.severity, actions, request_id=exc.request_id)
        if presentation.surface == error_presentation.SURFACE_FIELD:
            self.focus_input()

    def _show_dictionary_hint(self) -> None:
        hint, action = self._dictionary_hint()
        self.llm_hint_banner.setProperty("translationError", False)
        if self.llm_hint_banner.message_text != hint:
            self.llm_hint_banner.show_message(
                hint, SEVERITY_INFO, actions=((action, self.connect_requested.emit),) if action else (),
            )

    def _translate(self) -> None:
        """Retry interrupted work or explicitly replace an untouched single answer."""
        if not self._input_ready() or self._busy():
            return
        runner = self._controller.translator
        if self._controller.edits.ownership.needs_pairing and runner.resumable() is None:
            self._show_pairing()
            return
        if isinstance(self._api_client, DirectClient) and not self._api_client.is_configured:
            if not _blank(self._payload["source"]):
                self._show_dictionary_hint()
            return
        if self._translate_ready():
            self.preview.display(None)
            self._resolve_direction()
            if self._can_repeat_translation() and runner.resumable() is None:
                runner.translate_range(0, len(self._payload["source"]), whole=True)
            else:
                runner.start_translation()

    def _show_pairing(self):
        if self._busy() or not self._input_ready():
            return
        PairingDialog(self, self._controller.edits, self._translate_ready(), self._pair_selection).open()

    def _pair_selection(self, shown, action, source, target):
        edits = self._controller.edits
        if shown is not edits.ownership or self._busy() or not self._input_ready():
            return
        if action == "translate":
            if source and self._translate_ready():
                self.preview.display(None)
                self._controller.translator.translate_range(*source)
            return
        if action == "locate":
            self._select_ranges(source or (0, 0), target or (0, 0))
            (self.source_edit if source else self.target_edit).setFocus()
            return
        if action == "keep":
            edits.protect(shown.delivery_check["id"], self._payload["direction"])
            self._approval_applied()
            self.status_label.setText("已在本稿保留这段文字，可撤销。")
            return
        if action in ("undo", "redo"):
            self._step_history(undo=action == "undo")
            return edits.ownership
        result = edits.record_alignment(shown, action, source, target)
        if result is None:
            return shown
        self._finish(result, editors=False)
        self.status_label.setText({"release": "已解除对应，两侧文字均保留", "pending": "所选原文已列为待译",
                                   "omit": "续译时将跳过所选原文"}.get(action, "已确认对应关系") + "，可撤销。")
        return edits.ownership

    def _confirm_retranslate_protected(self, count: int) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle(strings.MANUSCRIPT_RETRANSLATE_PROTECTED_TITLE)
        box.setText(
            strings.MANUSCRIPT_RETRANSLATE_PROTECTED_QUESTION.format(count=count)
            if count > 0
            else strings.MANUSCRIPT_RETRANSLATE_HAND_QUESTION
        )
        box.setStandardButtons(QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        box.button(QMessageBox.StandardButton.Ok).setText(strings.MANUSCRIPT_RETRANSLATE_PROTECTED_YES)
        box.button(QMessageBox.StandardButton.Cancel).setText(strings.CANCEL_BUTTON)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        try:
            return box.exec() == QMessageBox.StandardButton.Ok
        finally:
            box.deleteLater()

    def _translate_range(self, whole: bool) -> None:
        if not self._translate_ready():
            return
        span = (0, len(self._payload["source"])) if whole else self.source_edit.raw_selection()
        if not span:
            return
        self.preview.display(None)
        start, end = span
        self._resolve_direction()
        self._controller.translator.translate_range(start, end, whole=whole)

    def _translate_segment(self) -> None:
        """Translate the selected untranslated segment or re-translate a ready one."""
        if not self._input_ready() or not self._translate_ready():
            return
        self.preview.display(None)
        self._resolve_direction()
        self._controller.translator.start_translation(single_segment=True)

    def _update_replacement(self) -> None:
        index = self.current_finding_index()
        span = self._report["findings"][index].get("target_span") if self._report and 0 <= index < len(self._report["findings"]) else None
        value = self.terms_page.replacement_edit.text()
        self.terms_page.replace_button.setEnabled(bool(value and span and value != span.get("text")
                                            and not self.source_edit._ime_active and not self.target_edit._ime_active
                                            and self.target_edit.matches_span(span)))

    def _preview_term_choice(self, option: int) -> None:
        """Only a user activation can suggest a replacement. Keep any typed revision."""
        index = self.current_finding_index()
        if (self.terms_page.replacement_area.isHidden() or self.terms_page.replacement_edit.isModified()
                or self._report is None or not 0 <= index < len(self._report["findings"])):
            return
        finding = self._report["findings"][index]
        if not self.target_edit.matches_span(finding.get("target_span")):
            return
        chosen = self.terms_page.choice_combo.itemData(option)
        offer = next((c[self._payload["direction"]] for c in finding["candidates"] if c["candidate_id"] == chosen), "")
        self.terms_page.replacement_edit.setText(offer)

    def _offer_replacement(self, index: int) -> None:
        finding = self._report["findings"][index]
        candidates = finding["candidates"]
        offer = candidates[0][self._payload["direction"]] if len(candidates) == 1 else ""
        owner = (self.terms_page.findings.current_row_id(), finding["source_span"]["text"], offer)
        if owner != self._replacement_owner:
            self._replacement_owner = owner
            with QSignalBlocker(self.terms_page.replacement_edit):
                self.terms_page.replacement_edit.setText(offer)
        self._update_replacement()

    def _reveal_finding(self, index: int) -> None:
        if not self.is_finding_visible(index):
            self.terms_page.term_filter_combo.setCurrentIndex(max(0, self.terms_page.term_filter_combo.findData("all")))
        if self.current_finding_index() == index or not self.select_finding_index(index):
            self._select_finding(index)

    def _select_finding(self, index: int) -> None:
        self._render_finding(index)
        if self._report is None or not 0 <= index < len(self._report["findings"]):
            return
        finding = self._report["findings"][index]
        with self.scroll_sync.suspended():
            source_ok = self.source_edit.select_raw_span(finding.get("source_span"))
            target_ok = self.target_edit.select_raw_span(finding.get("target_span"))
            passage = self._terms.places[index]["passage"]
            if source_ok and not target_ok and passage:
                self.target_edit.set_raw_cursor_offset(passage[0])
        if self._inspector_layout_pending:
            self._recenter_editors_after_layout = True
        self.status_label.setText(strings.MANUSCRIPT_LOCATED if source_ok and target_ok
                                  else strings.MANUSCRIPT_TERM_PAIRED_NOTE if source_ok and passage
                                  else strings.MANUSCRIPT_PARTIAL_LOCATION)

    def _replace_one(self) -> None:
        if not self._input_ready():
            return
        index = self.current_finding_index()
        if self._report is None or not 0 <= index < len(self._report["findings"]):
            return
        span = self._report["findings"][index].get("target_span")
        if not span or not self.target_edit.select_raw_span(span):
            self.status_label.setText(strings.MANUSCRIPT_PARTIAL_LOCATION)
            return
        replacement = self.terms_page.replacement_edit.text()
        if not replacement or replacement == span["text"]:
            return
        raw = self._payload["target"]
        changed = raw[:span["start"]] + replacement + raw[span["end"]:]
        if not self.target_edit.can_display(changed, splice=(span["start"], span["end"], replacement)):
            self.status_label.setText(strings.MANUSCRIPT_EDIT_REJECTED)
            return
        edits = [("target", span["start"], span["end"], len(replacement))]
        self._replacement_owner = None
        self._apply_edit({"target": changed}, edits=edits)
        self.status_label.setText(strings.MANUSCRIPT_REPLACED)

    def _undo_replace(self) -> None:
        self._step_history(undo=True)

    def _redo_edit(self) -> None:
        self._step_history(undo=False)

    def _step_history(self, *, undo: bool) -> None:
        """Undo and redo restore text, decisions and the semantic positions together."""
        if not (self._controller.edits.can_undo() if undo else self._controller.edits.can_redo()) or not self._input_ready():
            return
        outcome = self._controller.undo() if undo else self._controller.redo()
        if outcome is None:
            return
        self._finish(outcome.edit, editors=True)
        self.status_label.setText(strings.MANUSCRIPT_UNDONE if undo else strings.MANUSCRIPT_REDONE)
        if outcome.entry.view is not None:
            self._restore_editor_state(outcome.entry.view)
        self.find_bar.refresh_pending()

    def _show_payload(self, *, keep_view: bool, changes=None, splices=()) -> None:
        value = self._payload
        self._updating = True
        try:
            with self.scroll_sync.suspended():
                by_side: dict[str, list[tuple[int, int, str]]] | None = None
                if splices:
                    by_side = {"source": [], "target": []}
                    for side, a, b, text in splices:
                        by_side[side].append((a, b, text))
                for side, editor in (("source", self.source_edit), ("target", self.target_edit)):
                    editor.set_raw_text(
                        value[side],
                        keep_view=keep_view,
                        changes=changes and changes.get(side),
                        splices=by_side[side] if by_side else (),
                    )
            if not keep_view or value["target"] or self.direction_combo.currentData() != "auto":
                self.direction_combo.setCurrentIndex(self.direction_combo.findData(value["direction"]))
        finally:
            self._updating = False

    def set_lookup_official_matches(self, matches) -> None:
        self._lookup_official_matches = tuple(matches or ())
        if hasattr(self, "my_terms"):
            self._refresh_my_terms()

    @property
    def document_token(self) -> int:
        return self._document_token

    def lookup_selection_in_terms(self, *, side: str | None = None, source_lang: str | None = None) -> bool:
        """Open official term lookup for the current editor selection with return context."""
        if not self._input_ready():
            return False
        resolved_side = side if side in ("source", "target") else (
            self._last_side if self._last_side in ("source", "target") else "source"
        )
        primary = self.source_edit if resolved_side == "source" else self.target_edit
        other_side = "target" if resolved_side == "source" else "source"
        secondary = self.target_edit if resolved_side == "source" else self.source_edit
        selected = primary.selected_raw_text().strip()
        if not selected:
            selected = secondary.selected_raw_text().strip()
            if selected:
                resolved_side = other_side
        if not selected:
            self.status_label.setText(strings.MANUSCRIPT_LOOKUP_NO_SELECTION)
            return False
        context = ManuscriptLookupContext(
            document_token=self._document_token,
            document_path=str(self.document_path) if self.document_path is not None else None,
            document_revision=self._controller.edits.document_revision,
            document_title=self.document_title,
            direction=str(self._payload.get("direction") or "en"),
            side=resolved_side,
            query=selected,
            source_lang=source_lang,
            editor_view_state=self._editor_state(),
        )
        self._open_inspector(self.reference_scroll)
        self.manuscript_lookup_requested.emit(context)
        return True

    def _current_manuscript_identity(self) -> tuple[int, str | None, int, str]:
        current_path = str(self.document_path) if self.document_path is not None else None
        return (
            self._document_token,
            current_path,
            self._controller.edits.document_revision,
            str(self._payload.get("direction") or ""),
        )

    def matches_lookup_context(self, context: ManuscriptLookupContext) -> bool:
        return (
            context.document_token,
            context.document_path,
            context.document_revision,
            context.direction,
        ) == self._current_manuscript_identity()

    def restore_lookup_view_state(self, context: ManuscriptLookupContext) -> None:
        if self.matches_lookup_context(context) and context.editor_view_state is not None:
            self._restore_editor_state(context.editor_view_state)

    @staticmethod
    def _collision_state_notice(state: str, source_label: str) -> str | None:
        template = strings.MANUSCRIPT_CONSISTENCY_WARNINGS.get(state)
        return template.format(source=source_label) if template else None

    def retry_official_collision_check(self, source: str | None = None) -> None:
        self.provenance.retry_collisions(source, self._payload["direction"])

    def _on_official_collision_state_changed(self) -> None:
        self._refresh_my_terms(completed=True)

    def _collect_official_terms(self) -> clqa.OfficialTermIndex:
        reports = list(self._payload.get("history") or ())
        reports.append({"direction": self._payload["direction"], "report": {"findings": self._reference_findings()}})
        return clqa.collect_session_official_terms(
            reports=reports,
            segments=self._payload.get("segments"),
            prompt_records=(
                self._segment_prompt_refs[key] for key in self._controller.edits.ownership.query("receipts")
                if key in self._segment_prompt_refs
            ) if self._segment_prompt_refs else (),
            lookup_matches=self._lookup_official_matches,
            extra_terms=self.provenance.official_terms(),
        )

    def _cancel_consistency_scan(self) -> None:
        task, self._consistency_scan_task = self._consistency_scan_task, None
        self._consistency_scan_revision = None
        if task is not None and not task.done():
            task.cancel()

    def _apply_consistency_scan(
        self,
        scan: clqa.ConsistencyScanResult,
        revision: tuple[object, int],
        personal_entries,
        official: clqa.OfficialTermIndex,
        *,
        schedule_lookup: bool,
    ) -> None:
        self.consistency_card.rendered_revision = revision
        self._consistency_scan = scan
        self.layers_card.consistency_overview.setText(
            strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_COUNT.format(n=len(scan.issues))
            if scan.issues else strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_NONE)
        self.consistency_card.render_scan(
            scan,
            on_unify=self._open_consistency_preview,
            on_jump=self._jump_to_span,
            feedback_text=self._consistency_feedback,
            enabled=not self._translating(),
            collisions=self.provenance.scan_collisions(
                personal_entries, scan, official, self._payload["direction"], schedule=schedule_lookup,
            ),
            on_retry_collision=self.retry_official_collision_check,
        )
        self._sync_review_changed_button()
        self._sync_active_consistency_preview(official)

    def _refresh_consistency_lqa(
        self,
        *,
        official: clqa.OfficialTermIndex | None = None,
        schedule_lookup: bool = True,
        force: bool = False,
        defer: bool = False,
    ) -> None:
        revision = self._controller.consistency_revision
        if not force and (not self.terms_page.isVisibleTo(self) or
                          self.consistency_card.rendered_revision == revision):
            return
        personal_entries = tuple(self._termbase_store.entries) if self._termbase_store.usable else ()
        if official is None:
            official = self._collect_official_terms()
        direction = self._payload.get("direction")
        if direction not in ("en", "zh"):
            self._cancel_consistency_scan()
            self._apply_consistency_scan(
                clqa.EMPTY_CONSISTENCY_SCAN, revision, personal_entries, official,
                schedule_lookup=schedule_lookup,
            )
            return
        if defer and not force and self._controller.edits.long_now():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                if (self._consistency_scan_task is not None
                        and not self._consistency_scan_task.done()
                        and self._consistency_scan_revision == revision):
                    return
                self._cancel_consistency_scan()
                # Read immutable review_links on the main thread without calling
                # edits.fork() (which would close an active native typing group).
                rules = clqa._prepare_rules(direction, personal_entries, official)
                reviewed_snapshot = self._controller.consistency_snapshot().reviewed(rules)
                previous = self._consistency_scan
                self._consistency_scan = clqa.EMPTY_CONSISTENCY_SCAN
                self.consistency_card.clear_scan_results()
                self.layers_card.consistency_overview.setText(strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_CHECKING)
                self._consistency_scan_revision = revision

                async def _run_deferred() -> None:
                    try:
                        scan = await asyncio.to_thread(
                            clqa.scan_consistency_lqa,
                            reviewed_snapshot,
                            personal_terms=personal_entries,
                            official_terms=official,
                            previous=previous,
                        )
                    except asyncio.CancelledError:
                        return
                    except Exception:
                        logging.getLogger(__name__).exception("deferred consistency LQA scan failed")
                        if self._consistency_scan_revision == revision:
                            self._consistency_scan_revision = None
                            self._consistency_scan_task = None
                        if (self._closed
                                or self._controller.consistency_revision != revision
                                or not self.terms_page.isVisibleTo(self)):
                            return
                        self._consistency_scan = clqa.EMPTY_CONSISTENCY_SCAN
                        self.consistency_card.clear_scan_results()
                        self.layers_card.consistency_overview.setText(strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_FAILED)
                        return
                    if (self._closed
                            or self._controller.consistency_revision != revision
                            or not self.terms_page.isVisibleTo(self)):
                        return
                    self._apply_consistency_scan(
                        scan, revision, personal_entries, official,
                        schedule_lookup=schedule_lookup,
                    )

                task = loop.create_task(_run_deferred())
                self._consistency_scan_task = task
                return
        self._cancel_consistency_scan()
        snapshot = self._controller.consistency_snapshot()
        scan = clqa.scan_consistency_lqa(
            snapshot, personal_terms=personal_entries, official_terms=official, previous=self._consistency_scan,
        )
        self._apply_consistency_scan(
            scan, revision, personal_entries, official,
            schedule_lookup=schedule_lookup,
        )

    def _jump_to_span(
        self, source_span: clqa.DocSpan | Mapping[str, Any] | None,
        target_span: clqa.DocSpan | Mapping[str, Any] | None
    ) -> None:
        located = False
        with self.scroll_sync.suspended():
            if target_span is not None:
                located = self.target_edit.select_raw_span(
                    _span_mapping(target_span), pulse=True
                )
                if source_span is not None:
                    located = self.source_edit.select_raw_span(_span_mapping(source_span)) and located
                else:
                    self.source_edit.setExtraSelections([])
            elif source_span is not None:
                located = self.source_edit.select_raw_span(
                    _span_mapping(source_span), pulse=True
                )
                self.target_edit.setExtraSelections([])
        if self._inspector_layout_pending:
            self._recenter_editors_after_layout = True
        self.status_label.setText(strings.MANUSCRIPT_LOCATED if located else strings.MANUSCRIPT_PARTIAL_LOCATION)

    def _jump_to_subtitle_finding(self, finding: sf.SubtitleQaFinding) -> None:
        """The validated subtitle slot is a file position, not a memory pair."""
        slot = finding.slot_start
        if slot is None or slot < 0:
            self.status_label.setText(strings.MANUSCRIPT_PARTIAL_LOCATION)
            return
        doc = self._controller.edits.ownership
        ranges = doc.query("layout")[0]
        if slot >= len(ranges):
            self.status_label.setText(strings.MANUSCRIPT_PARTIAL_LOCATION)
            return
        a, b = ranges[slot]["span"]
        link = translation_of(doc, a, b)
        target = None
        if link:
            x, y = link
            target = dict(start=x, end=y, text=doc.target[x:y])
        self._jump_to_span(dict(start=a, end=b, text=doc.source[a:b]), target)

    def _effective_subtitle_qa_preset(self) -> str:
        if self._subtitle_qa_preset in (
            "cjk_standard", "latin_standard", "cjk_strict", "latin_strict"
        ):
            return self._subtitle_qa_preset
        return "cjk_standard" if self._payload.get("direction") == "zh" else "latin_standard"

    def _on_subtitle_qa_preset_changed(self, preset: str) -> None:
        if preset not in ("cjk_standard", "latin_standard", "cjk_strict", "latin_strict"):
            return
        self._open_inspector(self.inspector_scroll)
        self._subtitle_qa_preset = preset
        self._refresh_subtitle_qa()

    def _refresh_subtitle_qa(self) -> None:
        """Run the deterministic subtitle QA for an SRT draft and render the card."""
        envelope = self._structured
        if envelope is None or envelope.kind != "srt":
            return
        if not self.inspector_scroll.isVisibleTo(self):
            return
        preset = self._effective_subtitle_qa_preset()
        key = self._controller.edits.document_revision, preset
        if self._subtitle_qa_key == key:
            return
        self._subtitle_qa_key = key
        try:
            report = sf.run_srt_qa(
                envelope,
                self._payload["target"],
                preset=preset,
                source_text=self._payload["source"],
                alignments=self._controller.edits.ownership.query("slots"),
                report_untranslated=True,
            )
        except sf.StructuredFormatError as exc:
            self.subtitle_qa_card.render_error(
                strings.SUBTITLE_QA_ERROR.format(reason=structured_error_text(exc.code)),
                on_jump=self._jump_to_subtitle_finding,
            )
            return
        self.subtitle_qa_card.render_report(
            report, preset=preset, on_jump=self._jump_to_subtitle_finding
        )

    def _proofsheet_segment_notes(self, envelope: sf.StructuredEnvelope) -> dict[int, str]:
        """Current consistency-LQA and structure-check notes, keyed by slot index."""
        slot_count = envelope.slot_count
        notes: dict[int, list[str]] = {}

        def add(index: int, text: str) -> None:
            if isinstance(index, bool) or not isinstance(index, int):
                return
            if not 0 <= index < slot_count or not text:
                return
            bucket = notes.setdefault(index, [])
            if text not in bucket:
                bucket.append(text)

        self._refresh_consistency_lqa(schedule_lookup=False, force=True)
        scan = self._consistency_scan
        for issue in scan.issues:
            if isinstance(issue, clqa.SourceInconsistencyIssue):
                message = strings.PROOFSHEET_NOTE_INCONSISTENCY.format(
                    source=issue.source, n=len(issue.variants)
                )
                indices = issue.segment_indices
            else:
                template = (
                    strings.PROOFSHEET_NOTE_GLOSSARY_AVOID
                    if issue.entry_kind == "avoid"
                    else strings.PROOFSHEET_NOTE_GLOSSARY
                )
                message = template.format(
                    source=issue.source, target=issue.expected_target
                )
                indices = issue.segment_indices
            for index in indices:
                add(index, message)

        pairs = self._controller.edits.current_pairs()
        views = self._controller.reviews.structure_views(pairs)
        for view in views:
            if not view.result:
                continue
            messages: list[str] = []
            if view.layout_differs:
                layout = view.result["layout"]
                messages.append(strings.PROOFSHEET_NOTE_LAYOUT.format(
                    sp=layout["source_paragraphs"], tp=layout["target_paragraphs"],
                    sl=layout["source_lines"], tl=layout["target_lines"],
                ))
            labels: list[str] = []
            for finding in view.result["findings"]:
                label = strings.MANUSCRIPT_L1_RULES.get(finding["rule_id"])
                if label and label not in labels:
                    labels.append(label)
            if labels:
                messages.append(strings.PROOFSHEET_NOTE_STRUCTURE.format(rules="、".join(labels)))
            if messages:
                add(view.index, strings.PROOFSHEET_NOTE_JOINER.join(messages))

        return {
            index: strings.PROOFSHEET_NOTE_JOINER.join(parts)
            for index, parts in sorted(notes.items())
        }

    def _collision_gate_state_for_request(
        self,
        request: clqa.ConsistencyPropagationRequest,
        direction: str,
        personal_entries,
        official: clqa.OfficialTermIndex,
    ) -> str:
        if direction not in ("en", "zh"):
            return "checked"
        if clqa.find_official_term_collision(request.source, direction, official) is not None:
            return "checked"
        needs_collision_gate = (
            request.kind == "personal_glossary_drift"
            or any(e["direction"] == direction and clqa._collision_key(e["source"]) == clqa._collision_key(request.source)
                   for e in personal_entries)
        )
        if not needs_collision_gate:
            return "checked"
        state = self.provenance.official_collision_state(request.source, direction)
        if state == "unscheduled":
            self.provenance.check_terms([(request.source, direction)])
            state = self.provenance.official_collision_state(request.source, direction)
        return state

    def _changed_review_targets(self) -> tuple[int, ...]:
        if self._changed_review and self._changed_review[0] is self._controller.edits.ownership.revision:
            return self._changed_review[1]
        return ()

    def _review_changed_covers_whole_document(self) -> bool:
        return sum(pair.status == STATUS_READY for pair in self._controller.edits.current_pairs()) <= 1

    def _sync_review_changed_button(self) -> None:
        if hasattr(self, "consistency_card"):
            targets = self._changed_review_targets()
            self.consistency_card.set_review_changed_action(
                len(targets),
                enabled=self._api_client.is_configured and not self._busy(),
                tooltip="" if self._api_client.is_configured else strings.TOOLTIP_NEEDS_ENDPOINT,
                whole_document=bool(targets) and self._review_changed_covers_whole_document(),
            )

    def _sync_active_consistency_preview(self, official: clqa.OfficialTermIndex) -> None:
        preview = self.consistency_card.active_preview
        if preview is not None and not preview.stale:
            self._open_consistency_preview(
                preview.request, preview.source_label, preview.target_label, refresh=official,
            )

    def _open_consistency_preview(
        self,
        request: clqa.ConsistencyPropagationRequest,
        source_label: str,
        target_label: str,
        *,
        refresh: clqa.OfficialTermIndex | None = None,
    ) -> clqa.ConsistencyPropagationPreview | None:
        if refresh is None and (not self._input_ready() or self._translating()):
            return None
        personal_entries = self._termbase_store.entries if self._termbase_store.usable else ()
        official = self._collect_official_terms() if refresh is None else refresh
        direction = self._payload.get("direction")
        if direction not in ("en", "zh"):
            return None
        collision_state = self._collision_gate_state_for_request(
            request, direction, personal_entries, official
        )
        reviewed = self._consistency_scan.snapshot
        previous = self.consistency_card.active_preview if refresh is not None else None
        if (previous and reviewed and previous.snapshot == reviewed and previous.snapshot.rules == reviewed.rules
                and previous.collision_state == collision_state
                and previous.official_collision == clqa.find_official_term_collision(request.source, direction, official)):
            preview = previous
        else:
            if reviewed is not None and reviewed == request.expected_snapshot:
                request = replace(request, expected_snapshot=reviewed)
            preview = self._controller.preview_consistency_fix(
                request, source_label=source_label, target_label=target_label,
                personal_terms=personal_entries, official_terms=official, collision_state=collision_state,
            )
        if preview is None:
            return None
        if preview.stale:
            if refresh is not None:
                self.consistency_card.mark_preview_stale()
            else:
                self._consistency_feedback = strings.MANUSCRIPT_CONSISTENCY_STALE
                self._refresh_consistency_lqa(schedule_lookup=False, force=True)
                self.status_label.setText(self._consistency_feedback)
            return None
        notice_override = ""
        if request.kind == "personal_glossary_drift" and request.entry_kind == "avoid":
            notice_override = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_AVOID_BLOCK.format(source=source_label)
        self.consistency_card.render_preview(
            preview,
            enabled=not self._translating(),
            on_apply=self._apply_active_consistency_preview,
            on_recheck=self._recheck_active_consistency_preview,
            on_cancel=self._cancel_active_consistency_preview,
            on_jump=self._jump_to_span,
            on_goto_official=lambda s=preview.source_label: self._goto_official_term_finding(s),
            refresh=refresh is not None,
            notice_override=notice_override,
        )
        if refresh is not None:
            return preview
        self.terms_track_button.setChecked(True)
        self._open_inspector(self.inspector_scroll, self.consistency_card)
        if preview.official_collision is not None:
            self.status_label.setText(strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source=source_label))
        elif preview.truncated:
            self.status_label.setText(strings.MANUSCRIPT_CONSISTENCY_TRUNCATED)
        elif (notice := self._collision_state_notice(preview.collision_state, source_label)) is not None:
            self.status_label.setText(notice)
        return preview

    def _open_termbase_entry_preview(
        self,
        entry: TermbaseEntry,
        *,
        expected_identity: tuple[int, str | None, int, str] | None = None,
    ) -> clqa.ConsistencyPropagationPreview | None:
        if expected_identity is not None and expected_identity != self._current_manuscript_identity():
            return None
        direction = self._payload.get("direction")
        if entry.get("direction") != direction or direction not in ("en", "zh"):
            feedback = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_DIRECTION_MISMATCH
            self._consistency_feedback = feedback
            self._refresh_consistency_lqa(schedule_lookup=False, force=True)
            self.status_label.setText(feedback)
            return None
        source = str(entry.get("source") or "").strip()
        raw_target = str(entry.get("target") or "").strip()
        kind = entry.get("kind") or "preferred_term"
        expected_target = source if kind == "do_not_translate" else raw_target
        request = clqa.ConsistencyPropagationRequest(
            kind="personal_glossary_drift",
            source=source,
            entry_id=str(entry.get("id") or ""),
            raw_target=raw_target,
            expected_target=expected_target,
            entry_kind=kind,  # type: ignore[arg-type]
            segment_indices=None,
            expected_snapshot=self._controller.consistency_snapshot(),
        )
        return self._open_consistency_preview(request, source, expected_target)

    def _recheck_active_consistency_preview(self) -> None:
        preview = self.consistency_card.active_preview
        if preview is None or not self._input_ready() or self._translating():
            return
        direction = self._payload.get("direction")
        if direction in ("en", "zh"):
            state = self.provenance.official_collision_state(preview.request.source, direction)
            if state == "failed":
                self.retry_official_collision_check(preview.request.source)
        fresh_request = replace(preview.request, expected_snapshot=self._controller.consistency_snapshot())
        self._open_consistency_preview(fresh_request, preview.source_label, preview.target_label)

    def _cancel_active_consistency_preview(self) -> None:
        self.consistency_card.clear_preview()

    def _goto_official_term_finding(self, source_term: str) -> None:
        self._show_track(TRACK_TERMS)
        target_key = clqa._collision_key(source_term)
        if not target_key or self._report is None:
            return
        matches = [
            row_idx for row_idx, finding in enumerate(self._report.get("findings") or ())
            if isinstance(finding, Mapping) and isinstance(span := finding.get("source_span"), Mapping)
            and clqa._collision_key(str(span.get("text") or "")) == target_key
        ]
        if matches:
            self._reveal_finding(next(filter(self.is_finding_visible, matches), matches[0]))

    def _apply_active_consistency_preview(self, selected_segments: tuple[int, ...]) -> None:
        preview = self.consistency_card.active_preview
        if preview is None or not self._input_ready() or self._translating():
            return
        personal_entries = self._termbase_store.entries if self._termbase_store.usable else ()
        official = self._collect_official_terms()
        direction = self._payload.get("direction")
        if direction not in ("en", "zh"):
            return
        collision_state = self._collision_gate_state_for_request(
            preview.request, direction, personal_entries, official
        )
        if collision_state != "checked":
            feedback = self._collision_state_notice(collision_state, preview.source_label) or (
                strings.MANUSCRIPT_CONSISTENCY_COLLISION_FAILED.format(source=preview.source_label)
            )
            self._sync_active_consistency_preview(official)
            self.status_label.setText(feedback)
            return

        result, edit_outcome = self._controller.apply_consistency_preview(
            preview,
            selected_segments,
            personal_terms=personal_entries,
            official_terms=official,
            can_display=self.target_edit.can_display,
            structured_envelope=self._structured,
        )
        if result.rejected:
            self.status_label.setText(strings.MANUSCRIPT_EDIT_REJECTED)
            return
        if result.applied == 0:
            if any(s.reason == "stale_selection" for s in result.skipped_segments):
                self.consistency_card.mark_preview_stale()
                self.status_label.setText(strings.MANUSCRIPT_CONSISTENCY_PREVIEW_STALE)
                return
            if result.truncated:
                feedback = strings.MANUSCRIPT_CONSISTENCY_TRUNCATED
            elif any(s.reason == "official_collision" for s in result.skipped_segments):
                feedback = strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source=preview.source_label)
            else:
                feedback = strings.MANUSCRIPT_CONSISTENCY_NONE_APPLIED.format(
                    source=preview.source_label,
                    skipped=result.skipped,
                )
            self._consistency_feedback = feedback
            self._refresh_consistency_lqa(official=official, schedule_lookup=False, force=True)
            self.status_label.setText(feedback)
            return

        unchecked_count = max(0, len(preview.patches) - result.applied)
        skipped_count = len(preview.skipped_segments)
        if unchecked_count > 0 or skipped_count > 0:
            parts = [strings.MANUSCRIPT_CONSISTENCY_PREVIEW_PART_APPLIED.format(n=result.applied)]
            if unchecked_count > 0:
                parts.append(strings.MANUSCRIPT_CONSISTENCY_PREVIEW_PART_UNCHECKED.format(n=unchecked_count))
            if skipped_count > 0:
                parts.append(strings.MANUSCRIPT_CONSISTENCY_PREVIEW_PART_SKIPPED.format(n=skipped_count))
            feedback = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_APPLIED_PARTS.format(
                source=preview.source_label,
                target=preview.target_label,
                parts="，".join(parts),
            )
        else:
            feedback = strings.MANUSCRIPT_CONSISTENCY_APPLIED.format(
                source=preview.source_label,
                target=preview.target_label,
                applied=result.applied,
            )

        self.consistency_card.clear_preview()
        self._finish(edit_outcome, editors=True)
        self._save_recovery_snapshot()
        self._changed_review = (
            self._controller.edits.ownership.revision,
            clqa.map_lqa_segments_to_review_pairs(self._controller.edits.current_pairs(), result.post_target_spans),
        )
        self._consistency_feedback = feedback
        self._refresh_derived()
        self.status_label.setText(feedback)

    def _review_last_applied_consistency_segments(self) -> bool:
        """Explicit on-demand scoped re-review for segments changed by the last batch apply."""
        if not self._input_ready() or self._busy() or not self._api_client.is_configured:
            return False
        targets = self._changed_review_targets()
        if not targets:
            self._sync_review_changed_button()
            return False
        whole_document = self._review_changed_covers_whole_document()
        started = self._controller.reviews.start_scoped_review(targets)
        if not started:
            return False
        self._open_inspector(self.inspector_scroll)
        self._changed_review = None
        self._sync_review_changed_button()
        self.status_label.setText(
            strings.MANUSCRIPT_CONSISTENCY_REVIEW_WHOLE_STARTED
            if whole_document
            else strings.MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED_STARTED.format(n=len(targets))
        )
        return True

    def _refresh_my_terms(self, *, completed=False, derived=False) -> None:
        """The person's own terms found in the source text now on screen."""
        if not derived:
            self.consistency_card.rendered_revision = None
        if self.reference_scroll.isVisibleTo(self):
            official = self._collect_official_terms()
            self.my_terms.set_context_and_official_terms(self._payload["source"], self._payload["direction"], official)
            queries = [(hit.entry["source"], hit.entry["direction"]) for hit in self.my_terms.matches.matches]
            if queries:
                self.provenance.check_terms(queries)
            if self._active_termbase_dialog is not None:
                self._active_termbase_dialog.set_official_terms(official)
        elif self._active_termbase_dialog is not None:
            self._active_termbase_dialog.set_official_terms(self._collect_official_terms())
        if completed or not self._derived_timer.isActive():
            self._refresh_consistency_lqa()

    def show_termbase_dialog(
        self,
        _checked: bool = False,
        *,
        source: str = "",
        target: str = "",
        direction: str | None = None,
        kind: str | None = None,
        note: str = "",
    ) -> None:
        """Manage the termbase; the list of hits follows every change."""
        self._open_inspector(self.reference_scroll)
        official = self._collect_official_terms()
        origin_identity = self._current_manuscript_identity()
        preview_entry: list[TermbaseEntry] = []

        def _capture_preview_entry(entry: TermbaseEntry) -> None:
            if self._current_manuscript_identity() != origin_identity:
                return
            preview_entry.append(entry)

        dialog = TermbaseDialog(
            self._termbase_store,
            self,
            official_terms=official,
            official_query_requester=lambda s, d: self.provenance.check_terms([(s, d)]),
            on_save_and_preview=_capture_preview_entry,
        )
        if source or target or direction is not None or kind is not None or note:
            dialog.prefill(
                source=source,
                target=target,
                direction=direction or self._payload["direction"],
                kind=kind or "preferred_term",
                note=note,
            )
        # A termbase change through this dialog can stale a pending offer
        # (its target entry may have moved); drop the bar before refreshing.
        dialog.changed.connect(self._hide_tm_promote_bar)
        dialog.changed.connect(self._refresh_my_terms)
        self._active_termbase_dialog = dialog
        try:
            dialog.exec()
        finally:
            if self._active_termbase_dialog is dialog:
                self._active_termbase_dialog = None
            dialog.deleteLater()
        self._refresh_my_terms()
        if preview_entry and self._current_manuscript_identity() == origin_identity:
            self._open_termbase_entry_preview(preview_entry[-1], expected_identity=origin_identity)

    # -- translation memory (confirmed pairs, a reference) --------------------
    def show_tm_dialog(self, _checked: bool = False) -> None:
        """Manage the confirmed pairs; the listed candidates follow every change."""
        self._open_inspector(self.memory_scroll)
        memory = self._translation_memory
        if memory is None:
            self.status_label.setText(strings.TM_PANEL_NO_MEMORY)
            return
        dialog = TranslationMemoryDialog(memory, self)
        dialog.changed.connect(self._refresh_tm_panel)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()
        self._refresh_tm_panel()

    def set_service_meta(self, meta: MetaResult | None) -> None:
        """Update the live service metadata from ``GET /v1/meta``."""
        if self.provenance.set_service_meta(meta):
            self._capabilities = None

    def reset_for_credential_change(self) -> None:
        """Clear live service provenance and advance both review generations so
        in-flight requests issued under the previous credential cannot commit."""
        self._clear_transient_views()
        self._controller.invalidate_provenance_for_credential_change()
        self._capabilities = None
        self._clear_prompt_references()
        if hasattr(self, "knowledge_panel"):
            self.knowledge_panel.reset_for_endpoint_change()
        if self._review_state == "reviewing":
            self._set_review_state("stopped")
        self._update_controls()

    def set_capabilities(self, capabilities: frozenset[str] | None) -> None:
        """Apply externally fetched server capabilities to the workbench."""
        previous = self._capabilities
        self._capabilities = capabilities
        if previous != capabilities and ((capabilities or frozenset()) ^ (previous or frozenset())) & {
            oc.CAPABILITY_OFFICIAL_TERM_COLLISIONS
        }:
            self._on_official_collision_state_changed()
        self._update_controls()

    def set_send_user_memory_references(self, enabled: bool) -> None:
        """Mirror the persisted authorization onto the context control."""
        if hasattr(self, "retrieval_bar"):
            self.retrieval_bar.set_send_user_memory_references(bool(enabled))
            self._controller.translator.sync_edits()

    def _on_memory_toggle_changed(self, checked: bool) -> None:
        # A user toggle is the authorization itself: hand it to the owner of
        # the persisted config (MainWindow) so settings and workbench can
        # never disagree about whether local memory content may be sent.
        self._controller.translator.sync_edits()
        callback = getattr(self, "_on_send_user_memory_toggled", None)
        if callable(callback):
            callback(bool(checked))

    def _on_capabilities_updated(self, capabilities: frozenset[str] | None) -> None:
        if hasattr(self, "retrieval_bar"):
            self.retrieval_bar.set_capabilities(capabilities)
            self.precedents_check.setVisible(bool(capabilities and {
                semantic.CAPABILITY_SEMANTIC_REVIEW, semantic.CAPABILITY_TRANSLATION_CONTEXT} & capabilities))
        if hasattr(self, "knowledge_panel"):
            self.knowledge_panel.set_capabilities(capabilities)
        if hasattr(self, "prompt_references_panel"):
            prompt_refs_on = (
                capabilities is not None and knowledge.CAPABILITY_PROMPT_REFERENCES in capabilities
            )
            self.prompt_references_panel.set_enabled_capability(prompt_refs_on)
            self._render_prompt_references()
        self.capabilitiesChanged.emit(capabilities)

    def _on_knowledge_panel_toggled(self, expanded: bool) -> None:
        if not expanded or self.knowledge_panel.query_edit.text().strip():
            return
        editor = self.source_edit if self._last_side == "source" else self.target_edit
        selected = editor.textCursor().selectedText().strip()
        if selected:
            self.knowledge_panel.prefill(selected, expand=True, submit=False)

    def _active_reference(self, active: ActiveSegment | None):
        pair = active.occurrence if active else None
        if not isinstance(pair, MemoryPair) or pair.status != STATUS_READY:
            return None
        record = self._segment_prompt_refs.get(pair.record["receipt"])
        if record and record.segment_index != pair.index:
            return replace(record, segment_index=pair.index)
        return record

    def _record_prompt_references(self, record: knowledge.PromptReferenceRecord) -> None:
        if record.scope == "segment" and record.receipt:
            self._segment_prompt_refs[record.receipt] = record
            self._prompt_ref_scope = "segment"
        else:
            self._document_prompt_ref = record
            self._prompt_ref_scope = "document"
        # Several units can land in one response. The scheduled editor refresh
        # already follows the caret and rebuilds the current terminology once.
        if not self._derived_timer.isActive():
            self._refresh_my_terms()
        if record.scope == "document" or not self._caret_timer.isActive():
            self._render_prompt_references()

    def _clear_prompt_references(self) -> None:
        self._document_prompt_ref = None
        self._segment_prompt_refs.clear()
        if run := self._controller.translator.translate_run:
            run.deliveries.clear()
        self._prompt_ref_scope = "document"
        if hasattr(self, "prompt_references_panel"):
            self.prompt_references_panel.set_scope_options(
                has_document=False, segment_index=None, active_scope="document"
            )
            self.prompt_references_panel.clear_record()

    def _on_prompt_ref_scope_changed(self, scope: str) -> None:
        if scope in ("document", "segment"):
            self._prompt_ref_scope = scope
            self._render_prompt_references()

    def _render_prompt_references(self, active: ActiveSegment | None = None) -> None:
        if not self._segment_prompt_refs and self._document_prompt_ref is None:
            return
        if active is None and self._segment_prompt_refs:
            active = self._active_segment_context()
        seg_record = self._active_reference(active)
        doc_record = self._document_prompt_ref
        single = bool(seg_record and doc_record and seg_record.receipt == doc_record.receipt
                      and self._controller.edits.ownership.info["count"] == 1)
        if single:
            seg_record = None  # One delivery needs no whole/segment switch.

        use_segment = seg_record is not None and (doc_record is None or self._prompt_ref_scope == "segment")
        chosen = seg_record if use_segment else doc_record
        active_scope = "segment" if use_segment else "document"

        self.prompt_references_panel.set_scope_options(
            has_document=doc_record is not None,
            segment_index=seg_record.segment_index if seg_record is not None else None,
            active_scope=active_scope,
        )
        if chosen is None:
            self.prompt_references_panel.clear_record()
            return
        if chosen.scope == "segment" and active is not None:
            stale = chosen.is_stale(source_text=active.source, target_text=active.target)
        else:
            stale = chosen.is_stale(
                source_text=self._payload["source"],
                target_text=self._payload["target"],
                document_revision=None if single else self._controller.edits.document_revision,
            )
        self.prompt_references_panel.set_record(chosen, stale=stale)

    def _active_memory_triple(self):
        """``(pair, prev_source, next_source)`` for the selected row when it
        matches a memory pair exactly, else the pair at the caret."""
        row = self._current_segment()
        if row is not None:
            if row.source.core_start == row.source.core_end:
                return row, None, None
            found = self._controller.edits.active_memory_context("source", row.source.core_start)
            if found is not None:
                pair = found[0]
                if sr.pair_core(pair) == sr.pair_core(row):
                    return found
        side = self._caret_side
        return self._controller.edits.active_memory_context(side, self._caret_offset(side))

    def _active_segment_context(self, *, settle: bool = False) -> ActiveSegment | None:
        """Read the unit, its neighbours and its write identity together."""
        if settle and (self._caret_timer.isActive() or self._derived_timer.isActive()):
            self._caret_timer.stop()
            self._follow_caret()
            return self.tm_panel.active
        triple = self._active_memory_triple()
        if triple is None:
            return None
        pair, prev_raw, next_raw = triple
        source, target = self._payload["source"], self._payload["target"]

        prev_text, prev_unhashable = tm.memory_neighbour(prev_raw)
        next_text, next_unhashable = tm.memory_neighbour(next_raw)
        return ActiveSegment(
            source=source[pair.source.core_start:pair.source.core_end],
            target=target[pair.target.core_start:pair.target.core_end],
            direction=self._payload["direction"],
            prev_source=prev_text,
            next_source=next_text,
            prev_unhashable=prev_unhashable,
            next_unhashable=next_unhashable,
            terms_db_revision=self.provenance.terms_db_revision(),
            game_version=self.provenance.game_version(),
            confirmable=pair.status == STATUS_READY,
            occurrence=pair,
        )

    def _refresh_tm_panel(self, *, following: bool = False) -> None:
        """Only caret movement may reuse a reading. Edits and store changes refresh it."""
        active = self._active_segment_context()
        if self._tm_promote_candidate is not None and self._tm_promote_segment != active:
            self._hide_tm_promote_bar()
        if not following or active != self.tm_panel.active:
            self.tm_panel.set_context(active)
        self._render_prompt_references(active)

    def _memory_problem(self) -> str | None:
        """Why the memory cannot be written to, in the workbench's words."""
        memory = self._translation_memory
        if memory is None:
            return strings.TM_PANEL_NO_MEMORY
        if not memory.usable:
            return strings.TM_PANEL_UNUSABLE.format(reason=tm_refusal_text(memory.error))
        return None

    def _apply_tm_match(self, match) -> None:
        """Adopt one confirmed candidate into the active segment's target.

        One edit and one history step: Ctrl+Z puts the previous translation
        back, including the alignments the edit moved. A candidate that only
        references (its numbers changed, or it was confirmed under another
        dictionary) is still the person's choice; the status line says what
        the memory warned about it.
        """
        if not self._input_ready():
            return
        problem = self._memory_problem()
        if problem is not None:
            self.status_label.setText(problem)
            return
        displayed = self.tm_panel.active
        active = self._active_segment_context(settle=True)
        pair = active.occurrence if active else None
        target_span = None if pair is None else self._controller.edits.replaceable_target(pair)
        if target_span is None:
            self.status_label.setText(strings.TM_PANEL_APPLY_NO_SEGMENT if pair is None else strings.TM_PANEL_APPLY_NOT_PAIRED)
            return
        if active != displayed or not any(candidate is match for candidate in self.tm_panel.matches):
            if active != self.tm_panel.active:
                self._refresh_tm_panel()
            self.status_label.setText(strings.TM_PANEL_APPLY_MOVED)
            return
        span = pair.source.core_start, pair.source.core_end
        if not self._use_memory([(span, target_span or None, match.entry.target_text)]):
            return
        if match.needs_recheck:
            self.status_label.setText(strings.TM_PANEL_APPLIED_RECHECK.format(
                reasons="、".join(stale_labels(match.stale_reasons))))
        else:
            self.status_label.setText(strings.TM_PANEL_APPLIED)

    def _approval_applied(self) -> None:
        if self._consistency_scan.issues or self.consistency_card.active_preview is not None:
            self._refresh_consistency_lqa(schedule_lookup=False)
        self._update_controls()
        self._refresh_tm_panel()
        self.workbenchStatusChanged.emit()

    def _confirm_segment_to_memory(self) -> None:
        """Record the active segment as a confirmed pair, because the person said so.

        This is the only path from the workbench into the memory: a finished
        translation, a review verdict or an accepted suggestion never writes
        one, so unconfirmed machine output cannot become a trusted pair.
        """
        if not self._input_ready():
            return
        problem = self._memory_problem()
        if problem is not None:
            self.status_label.setText(problem)
            return
        active = self._active_segment_context(settle=True)
        pair = active.occurrence if active else None
        if pair is None or active is None:
            self.status_label.setText(strings.TM_PANEL_CONFIRM_NO_SEGMENT)
            return
        if pair.status == STATUS_NEEDS_MANUAL_SPLIT:
            self.status_label.setText(strings.TM_PANEL_CONFIRM_NOT_READY)
            return
        if not active.source.strip() or not active.target.strip():
            self.status_label.setText(strings.TM_PANEL_CONFIRM_EMPTY)
            return
        if pair.status != STATUS_READY:
            self.status_label.setText(strings.TM_PANEL_CONFIRM_NOT_READY)
            return

        def apply_confirmed_protection() -> None:
            if self._controller.edits.confirm(pair, active.direction):
                self._approval_applied()
            else:
                self._refresh_tm_panel()

        too_long = (
            len(active.source) > tm.SOURCE_SCALARS[1]
            or len(active.target) > tm.TARGET_SCALARS[1]
        )
        if too_long:
            apply_confirmed_protection()
            self.status_label.setText(strings.TM_PANEL_CONFIRMED_PROTECTED_ONLY.format(max=tm.SOURCE_SCALARS[1]))
            return
        prev_source = None if (active.prev_unhashable or active.next_unhashable) else active.prev_source
        next_source = None if (active.prev_unhashable or active.next_unhashable) else active.next_source
        try:
            entry = self._translation_memory.add(
                active.source,
                active.target,
                active.direction,
                prev_source=prev_source,
                next_source=next_source,
                origin=tm.TM_ORIGIN_HUMAN,
                terms_db_revision=active.terms_db_revision,
                game_version=active.game_version,
            )
        except (tm.TmError, OSError) as error:
            self.status_label.setText(strings.TM_PANEL_CONFIRM_FAILED.format(reason=tm_refusal_text(error)))
            self._refresh_tm_panel()
            return
        before = pair.record["previous"]
        apply_confirmed_protection()
        self.status_label.setText(strings.TM_PANEL_CONFIRMED.format(count=entry.use_count))
        self._offer_term_promotion(active, before)

    # -- one-click promotion of a confirmed edit into the personal termbase ----

    def _tm_promote_term_references(self, active: ActiveSegment) -> list[tuple[str, str]]:
        """Known ``(source, target)`` pairs for this segment, for aligning the edit."""
        references: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def offer(source_text: str, target_text: str) -> None:
            key = (source_text, target_text)
            if source_text and target_text and key not in seen:
                seen.add(key)
                references.append(key)

        record = self._active_reference(active)
        if record and record.references:
            for item in record.references.items:
                if item.kind != "memory_reference":
                    offer(item.source, item.en if active.direction == "en" else item.zh)
        for finding in self._reference_findings():
            source_span = finding.get("source_span") or {}
            target_span = finding.get("target_span") or {}
            source_text, target_text = source_span.get("text"), target_span.get("text")
            if isinstance(source_text, str) and isinstance(target_text, str):
                offer(source_text, target_text)
        return references

    def _offer_term_promotion(self, active: ActiveSegment, before: str | None) -> None:
        """After a successful confirmation, offer one clean lexical save.

        Runs after the panel refresh, so the refresh's own cleanup cannot hide
        the bar it is about to show. The confirmed text becomes the new
        baseline either way: confirming the same text again offers nothing.
        """
        store = self._termbase_store
        if before is None or store is None or not store.usable:
            return
        candidate = extract_term_promotion_candidate(
            source_text=active.source,
            before_target=before,
            after_target=active.target,
            direction=active.direction,
            existing_entries=store.entries,
            term_references=self._tm_promote_term_references(active),
        )
        if candidate is None:
            return
        self._tm_promote_candidate = candidate
        self._tm_promote_segment = self.tm_panel.active
        if candidate.action == "update":
            self.tm_promote_label.setText(strings.TM_PROMOTE_HINT_UPDATE.format(
                source=candidate.source, target=candidate.target))
            self.tm_promote_button.setText(strings.TM_PROMOTE_UPDATE_BUTTON)
        else:
            self.tm_promote_label.setText(strings.TM_PROMOTE_HINT.format(
                source=candidate.source, target=candidate.target))
            self.tm_promote_button.setText(strings.TM_PROMOTE_ADD_BUTTON)
        self.tm_promote_bar.show()

    def _hide_tm_promote_bar(self) -> None:
        """Drop any pending promotion offer. Text edits and segment changes call this."""
        self._tm_promote_candidate = None
        self._tm_promote_segment = None
        bar = getattr(self, "tm_promote_bar", None)
        if bar is not None:
            bar.hide()

    def _dismiss_tm_promote_bar(self) -> None:
        """Ignore the offer. Nothing is written and the confirmation stands."""
        self._hide_tm_promote_bar()

    @staticmethod
    def _termbase_failure_reason(error: BaseException) -> str:
        """Why a termbase write failed, in the person's words.

        A refused file gets the termbase refusal wording; an ``OSError``
        (a failed write, e.g. a read-only folder) gets its reason without
        any path -- the same rule the termbase dialog applies -- and is
        never reported as a read failure.
        """
        if isinstance(error, TermbaseError):
            return termbase_refusal_text(error)
        if isinstance(error, OSError):
            return error.strerror or type(error).__name__
        return termbase_refusal_text(error)

    def _promote_tm_candidate_to_termbase(self) -> None:
        """Write the offered pair into the personal termbase, in place if it updates one."""
        candidate = self._tm_promote_candidate
        if candidate is None:
            return
        store = self._termbase_store
        if store is None or not store.usable:
            reason = self._termbase_failure_reason(store.error) if store is not None and store.error is not None else ""
            self.status_label.setText(strings.TM_PROMOTE_FAILED.format(reason=reason))
            self._hide_tm_promote_bar()
            return
        try:
            _entry, updated = store.promote(
                source=candidate.source,
                target=candidate.target,
                direction=candidate.direction,
                kind=candidate.kind,
                existing_entry_id=candidate.existing_entry_id,
                expected_target=candidate.existing_target,
            )
        except (TermbaseError, OSError) as error:
            self.status_label.setText(strings.TM_PROMOTE_FAILED.format(reason=self._termbase_failure_reason(error)))
            return
        self._hide_tm_promote_bar()
        self._refresh_my_terms()
        template = strings.TM_PROMOTE_DONE_UPDATE if updated else strings.TM_PROMOTE_DONE_ADD
        self.status_label.setText(template.format(source=candidate.source, target=candidate.target))

    def _check_memory_reuse(self) -> None:
        """Count what the memory offers for the current pairing. Reads the memory only.

        仅词库来源已核验且双侧上下文一致的匹配才计为可信复用；
        其余（上下文不同/未知、版本未知或已过期、数值变体或规范化匹配）仅作参考，
        从不进入批量填充。
        """
        problem = self._memory_problem()
        if problem is not None:
            self.status_label.setText(problem)
            return
        try:
            classes, matches = self._controller.translator.memory_offers(*self.provenance.tm_provenance())
            unpaired = sum(p.status == STATUS_UNPAIRED_TARGET for p in self._controller.edits.current_pairs())
            if not classes and not unpaired:
                self.status_label.setText(strings.TM_PANEL_CHECK_EMPTY)
                return
        except (tm.TmError, OSError) as error:
            self.status_label.setText(strings.TM_PANEL_UNUSABLE.format(reason=tm_refusal_text(error)))
            return
        classified = [item for item in classes if item is not None]
        # Only context-exact + verified-fresh entries qualify for trusted batch reuse;
        # context-less exact matches (TM_STATUS_EXACT_FRESH) stay reference-only.
        fresh = sum(1 for item in classified if item.status == tm.TM_STATUS_CONTEXT_EXACT_FRESH)
        stale = sum(
            1 for item in classified
            if item.status in (tm.TM_STATUS_EXACT_FRESH, tm.TM_STATUS_STALE_OR_NUMERIC_REFERENCE)
        )
        unmatched = len(classified) - fresh - stale
        skipped = len(classes) - len(classified) + unpaired
        self.tm_panel.show_reuse(ReuseSummary(fresh, stale, unmatched, tuple(matches), skipped))
        self.status_label.setText(self.tm_panel.reuse_label.text())

    def _use_memory(self, matches) -> bool:
        try:
            document, edits = self._controller.edits.fork().reuse(matches)
        except ValueError:
            self._refresh_tm_panel()
            self.status_label.setText(strings.TM_PANEL_APPLY_MOVED)
            return False
        if not self.target_edit.can_display(document.target):
            self.status_label.setText(strings.MANUSCRIPT_EDIT_REJECTED)
            return False
        self._apply_edit({"target": document.target}, edits=edits, landing=document)
        return True

    def _fill_from_memory(self) -> None:
        """Fill the empty targets the reuse check certified, as one undoable edit."""
        if not self._input_ready():
            return
        summary = self.tm_panel.summary
        if not summary or not summary.matches:
            self.status_label.setText(strings.TM_PANEL_CHECK_NOTHING)
            return
        plan = summary.matches
        if not self._use_memory(plan):
            return
        l1_started = self._controller.reviews.start_structure_check(restart=True)
        if l1_started:
            progress = strings.TM_PANEL_CHECK_FILLED_CHECKING.format(n=len(plan))
            self.status_label.setText(progress)
            self._controller.reviews.note_structure_progress(progress)
        elif self._controller.reviews.structure_known_unavailable():
            self.status_label.setText(strings.TM_PANEL_CHECK_FILLED_UNAVAILABLE.format(n=len(plan)))
        else:
            self.status_label.setText(strings.TM_PANEL_CHECK_FILLED.format(n=len(plan)))

    def _promote_from_term_finding(self) -> None:
        if not self._input_ready():
            return
        index = self.current_finding_index()
        if self._report is None or not 0 <= index < len(self._report["findings"]):
            return
        finding = self._report["findings"][index]
        direction = self._payload["direction"]
        source_text = (finding.get("source_span") or {}).get("text") or ""
        target_text = self.terms_page.replacement_edit.text().strip()
        if not target_text:
            target_span = finding.get("target_span")
            if isinstance(target_span, dict) and isinstance(target_span.get("text"), str):
                target_text = target_span["text"]
            elif len(finding.get("candidates") or ()) == 1:
                target_text = finding["candidates"][0].get(direction, "")
        self.show_termbase_dialog(
            source=source_text,
            target=target_text,
            direction=direction,
            kind="preferred_term",
        )

    def _promote_from_semantic_issue(self) -> None:
        if not self._input_ready():
            return
        issue = self._current_issue()
        if issue is None:
            return
        direction = self._payload["direction"]
        source_text = (
            issue.source_span["text"]
            if issue.source_span and issue.source_span.get("text")
            else (issue.issue.get("source_excerpt") or "")
        )
        decision = sessions.decision_for(issue, self._controller.edits.decision_index())
        option = self._selected_option(issue)
        if self.semantic_page.adjust_area.isVisible() and self.semantic_page.adjust_edit.toPlainText().strip():
            target_text = self.semantic_page.adjust_edit.toPlainText().strip()
        elif decision is not None and decision.get("applied_text"):
            target_text = decision["applied_text"]
        elif option is not None:
            target_text = option[0]
        elif issue.target_span and issue.target_span.get("text"):
            target_text = issue.target_span["text"]
        else:
            target_text = issue.issue.get("target_excerpt") or ""
        self.show_termbase_dialog(
            source=source_text,
            target=target_text,
            direction=direction,
            kind="preferred_term",
        )

    def _promote_from_editor(self, side: str | None = None) -> None:
        if not self._input_ready():
            return
        source_selected = self.source_edit.selected_raw_text().strip()
        target_selected = self.target_edit.selected_raw_text().strip()
        if not source_selected and not target_selected:
            match = self.find_bar.current_match()
            if match is not None:
                if match.side == "source":
                    source_selected = match.text.strip()
                else:
                    target_selected = match.text.strip()
            elif self.semantic_page.isVisibleTo(self) and self._current_issue() is not None:
                self._promote_from_semantic_issue()
                return
            elif self.terms_page.isVisibleTo(self) and 0 <= self.current_finding_index() < (
                len(self._report["findings"]) if self._report is not None else 0
            ):
                self._promote_from_term_finding()
                return
        self.show_termbase_dialog(
            source=source_selected,
            target=target_selected,
            direction=self._payload["direction"],
            kind="preferred_term",
        )

    def _build_conflict_actions(self) -> None:
        self.conflict_label = QLabel(strings.MANUSCRIPT_CHOICES_CONFLICT, self)
        self.conflict_label.setWordWrap(True)
        self.conflict_list = ModelListView(self)
        self.conflict_list.setMaximumHeight(110)
        self.conflict_list.currentRowChanged.connect(
            lambda row: self.remove_choice_button.setEnabled(row >= 0))
        self.remove_choice_button = QPushButton(strings.MANUSCRIPT_REMOVE_CHOICE, self)
        self.remove_choice_button.clicked.connect(self._remove_conflicting_choice)
        self.remove_choice_button.setEnabled(False)
        self.resolve_conflicts_save_button = QPushButton(strings.MANUSCRIPT_RESOLVE_CONFLICTS_SAVE, self)
        self.resolve_conflicts_save_button.setObjectName("primaryButton")
        self.resolve_conflicts_save_button.clicked.connect(lambda: self.save_document(resolve_conflicts=True))
        self.export_prose_button = QPushButton(strings.MANUSCRIPT_EXPORT_PROSE, self)
        self.export_prose_button.clicked.connect(self.export_prose)
        layout = self.inspector_scroll.widget().layout()
        for widget in (self.conflict_label, self.conflict_list, self.remove_choice_button,
                       self.resolve_conflicts_save_button, self.export_prose_button):
            layout.insertWidget(layout.indexOf(self.layers_card), widget)

    def _refresh_conflicts(self) -> None:
        history = sr.parts_of(self._payload).history if self._history_removal else []
        self._history_removal = len(history) > MAX_SEGMENT_CHOICE_HISTORY
        groups = choice_conflict_groups(self._payload) if self._conflict_mode else []
        conflicts = bool(groups) or (self._conflict_mode and bool(sanitize_duplicate_choices(self._payload)[1]))
        if self.conflict_list is None:
            if not (self._history_removal or conflicts):
                return
            self._build_conflict_actions()

        # History overflow and legacy duplicates share the same removal UI.
        rows = []
        if self._history_removal:
            self.conflict_label.setText(strings.MANUSCRIPT_HISTORY_FULL.format(
                count=len(history), limit=MAX_SEGMENT_CHOICE_HISTORY))
            self.remove_choice_button.setText(strings.MANUSCRIPT_REMOVE_HISTORY_CHOICE)
            rows = [ReviewRow(user_data=i, text=strings.MANUSCRIPT_HISTORY_ITEM.format(
                number=i + 1, text=entry["source_span"]["text"], choice=self.terms_page.describe_choice(entry)))
                for i, entry in enumerate(history)]
        elif conflicts:
            self.conflict_label.setText(strings.MANUSCRIPT_CHOICES_CONFLICT)
            self.remove_choice_button.setText(strings.MANUSCRIPT_REMOVE_CHOICE)
            for number, group in enumerate(groups, 1):
                for index in group:
                    choice = self._payload["choices"][index]
                    span = choice["source_span"]
                    start, end = int(span["start"]), int(span["end"])
                    decision = (strings.MANUSCRIPT_CHOICE_OFFICIAL.format(**choice["candidate"])
                                if choice["choice"] == "official_pair" else strings.MANUSCRIPT_CHOICE_NOT_TERM)
                    context = choice["source"][max(0, start - 16):end + 16]
                    rows.append(ReviewRow(user_data=index, text=strings.MANUSCRIPT_CHOICE_ITEM.format(
                        group=number, number=index + 1, decision=decision, start=start + 1, end=end,
                        context=re.sub(r"\r\n?|\n", " ↵ ", context))))
        self.conflict_list.set_rows(rows)
        self.remove_choice_button.setEnabled(False)
        self.conflict_label.setVisible(self._history_removal or conflicts)
        self.conflict_list.setVisible(bool(rows))
        self.remove_choice_button.setVisible(bool(rows))
        self.resolve_conflicts_save_button.setVisible(conflicts and not self._history_removal)
        self.export_prose_button.setVisible(conflicts and not self._history_removal)
        if self._history_removal or conflicts:
            self._open_inspector(self.inspector_scroll, self.conflict_label)

    def _remove_conflicting_choice(self) -> None:
        if not self._input_ready():
            return
        row = self.conflict_list.currentRow()
        if (item := self.conflict_list.current_row_data()) is None:
            return
        if self._history_removal:
            self._apply_parts_edit(self._controller.edits.remove_history_choice(item.user_data),
                                   strings.MANUSCRIPT_HISTORY_CHOICE_REMOVED)
            self._refresh_conflicts()
            self.conflict_list.setCurrentRow(min(row, self.conflict_list.count() - 1))
            return
        self._commit(self._controller.edits.remove_choice(item.user_data), editors=True)
        self.status_label.setText(strings.MANUSCRIPT_CHOICE_REMOVED)

    def _export(self, title, suggested, filters, *, content, overwrite, failed, done) -> bool:
        """Choose the destination once and protect the open manuscript for every export."""
        name, _ = QFileDialog.getSaveFileName(self, title, suggested, filters)
        if not name:
            return False
        destination = Path(name)
        if self._path is not None and destination.resolve() == self._path.resolve():
            self.status_label.setText(overwrite)
            return False
        try:
            atomic_write_bytes(destination, content(destination))
        except sf.StructuredFormatError as exc:
            self.status_label.setText(failed.format(reason=structured_error_text(exc.code)))
            return False
        except OSError as exc:
            self.status_label.setText(failed.format(reason=str(exc)))
            return False
        self.status_label.setText(done)
        return True

    def export_prose(self, _checked: bool = False) -> bool:
        return self._input_ready() and self._export(
            strings.MANUSCRIPT_EXPORT_PROSE, "wuwaterm-prose.txt", strings.MANUSCRIPT_PROSE_FILTER,
            content=lambda _: build_prose_export(self._payload),
            overwrite=strings.MANUSCRIPT_EXPORT_PROSE_OVER_MANUSCRIPT,
            failed=strings.MANUSCRIPT_EXPORT_PROSE_FAILED, done=strings.MANUSCRIPT_EXPORT_PROSE_DONE)

    def _ledger_supported(self) -> bool:
        """Whether the serving backend advertises ``long-doc-ledger-v1``."""
        return self._capabilities is not None and knowledge.CAPABILITY_LONG_DOC_LEDGER in self._capabilities

    def edit_entity_profiles(self, _checked: bool = False) -> None:
        """Edit the v7 character profiles as one undoable document edit.

        The dialog trims and validates first; the payload is only written when
        the result differs from the saved list, so opening and closing the
        dialog never makes the manuscript dirty.
        """
        if not self._input_ready():
            return
        before = [dict(profile) for profile in self._payload.get("entity_profiles") or ()]
        dialog = EntityProfilesDialog(before, ledger_supported=self._ledger_supported(), parent=self)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            profiles = dialog.profiles()
        finally:
            dialog.deleteLater()
        if profiles == before:
            return
        self._apply_edit({"entity_profiles": profiles}, editors_already_updated=True)
        self.status_label.setText(strings.ENTITY_PROFILES_SAVED.format(count=len(profiles))
                                  if profiles else strings.ENTITY_PROFILES_CLEARED)

    def confirm_discard(self) -> bool:
        if not self._input_ready():
            return False
        if not self.document_dirty:
            return True
        box = QMessageBox(self)
        box.setWindowTitle(strings.MANUSCRIPT_UNSAVED_TITLE)
        box.setText(strings.MANUSCRIPT_UNSAVED_QUESTION)
        box.setStandardButtons(QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel)
        box.button(QMessageBox.StandardButton.Save).setText(strings.MANUSCRIPT_SAVE)
        box.button(QMessageBox.StandardButton.Discard).setText(strings.MANUSCRIPT_DISCARD)
        box.button(QMessageBox.StandardButton.Cancel).setText(strings.CANCEL_BUTTON)
        try:
            result = box.exec()
        finally:
            box.deleteLater()
        if result == QMessageBox.StandardButton.Save:
            return self.save_document()
        return result == QMessageBox.StandardButton.Discard

    def _write_manuscript(self, path: Path, data: bytes, *, expected: bytes | None) -> None:
        with atomic_writer(path, replace_guard=_guard_replacement(path, expected)) as file:
            file.write(data)
        self._disk_baseline = path, hashlib.sha256(data).digest()

    def _offer_save_as(self, reason: str) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle(strings.MANUSCRIPT_SAVE)
        box.setText(reason)
        box.setStandardButtons(QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel)
        box.button(QMessageBox.StandardButton.Save).setText(strings.MANUSCRIPT_SAVE_AS)
        box.button(QMessageBox.StandardButton.Cancel).setText(strings.CANCEL_BUTTON)
        box.setDefaultButton(QMessageBox.StandardButton.Save)
        try:
            return box.exec() == QMessageBox.StandardButton.Save
        finally:
            box.deleteLater()

    def save_document(self, _checked: bool = False, *, save_as: bool = False, resolve_conflicts: bool = False) -> bool:
        if not self._input_ready():
            return False
        path = None if save_as else self._path
        # Recovery retains the original name but cannot attest to its contents.
        if path is not None and self._disk_baseline == (path, None):
            self.status_label.setText(strings.MANUSCRIPT_RECOVERED_SAVE)
            if not self._offer_save_as(strings.MANUSCRIPT_RECOVERED_SAVE):
                return False
            path = None
        picked = path is None
        expected = None
        if path is None:
            name, _ = QFileDialog.getSaveFileName(self, strings.MANUSCRIPT_SAVE_AS, "", strings.MANUSCRIPT_FILE_FILTER)
            if not name:
                return False
            path = Path(name)
            # The native picker confirms replacement. Snapshot its choice before
            # projecting the document, which can take time on a long manuscript.
            try:
                expected = _disk_digest(path)
            except OSError as exc:
                self.status_label.setText(strings.MANUSCRIPT_SAVE_FAILED.format(reason=str(exc)))
                return False
        elif self._disk_baseline is not None and self._disk_baseline[0] == path:
            expected = self._disk_baseline[1]
        self._resolve_direction()
        # Records follow the text being saved; the selected segment becomes
        # progress.current only now, so navigating alone never looked edited.
        edits = self._controller.edits
        payload = edits.payload
        # Project file-only fields without touching the live draft on failure.
        cursor = self.bookmarked_segment()
        to_write = self._controller.reviews.file_payload(cursor)
        dropped = 0
        if resolve_conflicts:
            to_write, dropped = sanitize_duplicate_choices(to_write)
        to_write.update(file_fields(edits.ownership, draft=False))
        if self._structured is not None:
            to_write["format_envelope"] = format_envelope_payload(self._structured)
        try:
            original = None if dropped else edits.unchanged_parts(cursor)
            written, adopted_parts, features, checks_left_out = save_manuscript_file(
                path, to_write, original, write=partial(self._write_manuscript, expected=expected),
            )
        except _SaveConflict as exc:
            self.status_label.setText(str(exc))
            if not picked and self._offer_save_as(str(exc)):
                return self.save_document(save_as=True, resolve_conflicts=resolve_conflicts)
            return False
        except WorkfileError as exc:
            if exc.code == "workfile_duplicate_choices":
                self._conflict_mode = True
                self._refresh_conflicts()
                self.status_label.setText(strings.MANUSCRIPT_CHOICES_CONFLICT)
            else:
                backup = strings.PROSE_BACKUP_HINT if exc.code == "workfile_too_large" else ""
                self.status_label.setText(strings.MANUSCRIPT_SAVE_FAILED.format(reason=str(exc)) + backup)
                if len(payload.get("segment_choice_history") or ()) > MAX_SEGMENT_CHOICE_HISTORY:
                    self._history_removal = True
                    self._refresh_conflicts()
            return False
        except OSError as exc:
            self.status_label.setText(strings.MANUSCRIPT_SAVE_FAILED.format(reason=str(exc)))
            return False
        self._conflict_mode = False
        if dropped:
            # Only commit the choices after the atomic replacement. A cancelled
            # picker or failed write must not consume the reader's undo or redo.
            choices = {key: to_write[key] for key in ("choices", "semantic_decisions", "segments") if key in to_write}
            self._finish(edits.apply_edit(choices), editors=False)
        self._payload.update({key: written[key] for key in (
            "semantic_decisions", "semantic_texts", "semantic_history", "format_envelope", "entity_profiles",
        )})
        self._payload["review_features"] = list(features)
        if payload.get("segments"):
            edits.put_parts(adopted_parts)
        self._refresh_conflicts()
        self._path = path
        edits.mark_saved(original, cursor)
        saved = strings.MANUSCRIPT_CONFLICTS_RESOLVED_SAVED if dropped else strings.MANUSCRIPT_SAVE_DONE
        self.status_label.setText(f"{saved} {strings.MANUSCRIPT_SAVE_CHECKS_LEFT_OUT}" if checks_left_out else saved)
        self.documentSaved.emit()
        return True

    def open_document(self, _checked: bool = False) -> None:
        if not self._input_ready():
            return
        name, _ = QFileDialog.getOpenFileName(self, strings.MANUSCRIPT_OPEN, "", strings.MANUSCRIPT_FILE_FILTER)
        if name:
            self.open_path(name)

    def open_path(self, name: str | Path) -> bool:
        """The one way a workfile is opened: dialog, drop and recent list."""
        if not self._input_ready():
            return False
        name = str(name)
        def read_candidate() -> tuple[dict, bytes]:
            value, digest = load_workfile_with_digest(name)
            if not self.source_edit.can_display(value["source"]) or not self.target_edit.can_display(value["target"]):
                raise ValueError(strings.MANUSCRIPT_UNSUPPORTED_TEXT)
            return value, digest
        try:
            value, digest = read_candidate()
            # Only a dirty document can open a dialog that changes the selected
            # file. Validate before asking, then honor what is on disk afterwards.
            if self.document_dirty:
                if not self.confirm_discard():
                    return False
                value, digest = read_candidate()
        except (OSError, WorkfileError, ValueError) as exc:
            self.status_label.setText(strings.MANUSCRIPT_REPORT_NOT_MANUSCRIPT if is_report_file(Path(name))
                                      else strings.MANUSCRIPT_OPEN_FAILED.format(reason=str(exc)))
            return False
        self._replace_document(value, Path(name), disk_digest=digest)
        self.documentOpened.emit(name)
        return True

    def _restore_structure(self) -> tuple[sf.StructuredEnvelope | None, str | None]:
        """Only keep a reproducible skeleton alongside the two editable texts."""
        stored = self._payload.get("format_envelope")
        if stored is None:
            return None, None
        parsed, _reason = restore_structured_envelope(stored)
        if parsed is None or not (self.source_edit.can_display(parsed.source)
                                  and self.target_edit.can_display(parsed.target)):
            # The raw text is user data, but a skeleton that does not reproduce
            # cannot be trusted, so it leaves the draft instead of riding along
            # in every later save (the Web does the same). The original file on
            # disk still holds it, and the bilingual source and target stay
            # untouched.
            self._payload["format_envelope"] = None
            return None, strings.MANUSCRIPT_SKELETON_REJECTED
        return parsed.envelope, strings.MANUSCRIPT_SKELETON_RESTORED

    def new_document(self, _checked: bool = False) -> bool:
        if not self.confirm_discard():
            return False
        self.set_inspector_visible(False)
        self._replace_document(empty_workfile(), None)
        self.direction_combo.setCurrentIndex(self.direction_combo.findData("auto"))
        return True

    def _replace_document(self, value: dict, path: Path | None = None, read: Document | None = None,
                          *, recovered: bool = False, imported: sf.StructuredEnvelope | None = None,
                          disk_digest: bytes | None = None) -> None:
        """Install a new, opened, recovered or imported document before projecting any rows."""
        self.documentLeaving.emit()
        self._clear_recovery_draft()
        self._clear_transient_views()
        self.status_label.setText("")
        self._document_token += 1
        self._changed_review = None
        self._cancel_consistency_scan()
        self._consistency_scan = clqa.EMPTY_CONSISTENCY_SCAN
        self.consistency_card.reset()
        self.layers_card.consistency_overview.setText(strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_NONE)
        self.layers_card.l1_run_button.setText(strings.MANUSCRIPT_L1_RUN.format(count=0))
        self._pending_issue_id = None
        self._restore_serial += 1
        self._invalidate_report(update_controls=False, force_clear=True)
        self._stop_translation()
        self._controller.reviews.reset_session()
        self._clear_prompt_references()
        self._conflict_mode = self._history_removal = False
        self._term_view_override = None
        with QSignalBlocker(self.terms_page.term_filter_combo):
            self.terms_page.term_filter_combo.setCurrentIndex(self.terms_page.term_filter_combo.findData(_DEFAULT_TERM_FILTER))
        self._reset_term_selection()
        with QSignalBlocker(self.semantic_page.handled_toggle):
            self.semantic_page.handled_toggle.setChecked(False)
        self.find_bar.close_bar(restore_focus=False)
        self._lookup_official_matches = ()
        self.my_terms.clear_context()
        self.provenance.reset_collisions()
        self._path = path
        self._disk_baseline = (path, disk_digest) if path is not None else None
        edits = self._controller.edits
        unreadable = edits.open_document(value, read)
        self._show_payload(keep_view=False)
        self._controller.reviews.restore_semantic()
        if imported is not None:
            self._structured = replace(imported, import_revision=edits.ownership.revision)
            self._payload["format_envelope"] = format_envelope_payload(imported)
            notice = None
        else:
            self._structured, notice = self._restore_structure()

        # Resolve sparse progress before showing the new rows. The programmatic
        # caret move at offset zero is not a change of the user's reading place.
        self._caret_timer.stop()
        self._derived_timer.stop()
        self._hide_tm_promote_bar()
        self._caret_side = "source"
        with QSignalBlocker(self.segments_page.segment_list):
            self.segments_page.segment_list.clear()
        cursor = edits.restore_progress(self._term_basis)
        self._bookmark_segment(cursor)
        states = None
        if self._showing_segments() or cursor is not None:
            states = self._refresh_segments()
        else:
            self._refresh_tm_panel()
        self._render_structure(text_changed=True, refresh_progress=False)
        self._consistency_feedback = ""
        self.subtitle_qa_card.reset()
        self._refresh_subtitle_qa()
        if imported is not None and imported.kind == "srt":
            self._open_inspector(self.inspector_scroll, self.subtitle_qa_card)
        self._conflict_mode = bool(value["choices"] and choice_conflict_groups(value))
        self._refresh_conflicts()
        self._set_review_state("history" if value["history"] else "none")
        if path or recovered:
            if (self._show_segment_term_report() or self._has_results()
                    or value["history"] or value["choices"] or self._decisions()):
                self._open_inspector(self.inspector_scroll)
            label = notice or (strings.RECOVERY_RESTORED_STATUS if recovered else strings.MANUSCRIPT_OPENED)
            self.status_label.setText(label + (strings.MANUSCRIPT_STATE_UNREADABLE if unreadable else ""))
        self._refresh_my_terms()
        if not recovered and imported is None:
            edits.mark_saved(sr.parts_of(value), cursor)
        self._render_document_labels()
        self._update_controls(states=states)
        self.workbenchStatusChanged.emit()

    # -- report export ----------------------------------------------------------
    def report_markdown(self) -> str:
        return render_report_markdown(self._controller)

    def export_report(self, _checked: bool = False) -> bool:
        return self._input_ready() and self._export(
            strings.MANUSCRIPT_EXPORT_REPORT, "wuwaterm-report.md", strings.MANUSCRIPT_REPORT_FILTER,
            content=lambda _: self.report_markdown().encode("utf-8"),
            overwrite=strings.MANUSCRIPT_EXPORT_OVER_MANUSCRIPT,
            failed=strings.MANUSCRIPT_EXPORT_FAILED, done=strings.MANUSCRIPT_EXPORT_DONE)

    def _build_find_bar(self) -> None:
        self.find_bar = FindReplaceBar(
            self,
            get_editor=self._editor,
            get_last_side=lambda: self._last_side,
            segment=self._find_segment,
            is_composing=lambda: self.composing,
            is_input_ready=self._input_ready,
            suspend_scroll_sync=self.scroll_sync.suspended,
            set_status=self.status_label.setText,
            apply_edit=self._apply_edit,
        )

    def _find_segment(self, side: str, offset: int) -> tuple[int, int] | None:
        pairs = self._controller.edits.current_pairs()
        if not pairs:
            return None
        region = getattr(pairs[self._pair_index_at(pairs, side, offset)], side)
        return region.core_start, region.core_end

    # -- file continuity: import, clipboard, work position -------------------
    def _guard_text_inputs(self) -> None:
        """Inspector text fields take a dropped file as a file, not as typed text,
        and a character typed with AltGr as text, not as a Ctrl+Alt shortcut.

        QLineEdit and the adjust box accept drops by default and would type
        the file's path into a field that can later be written into the draft.
        """
        for widget in (*self.findChildren(QLineEdit), self.semantic_page.adjust_edit,
                       self.find_bar, *self.find_bar.findChildren(QWidget),
                       self.source_edit, self.target_edit):
            widget.installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.KeyPress:
            if (
                event.key() == Qt.Key.Key_Escape
                and self.find_bar.isVisible()
                and not self.composing
            ):
                self.find_bar.close_bar()
                return True
            if watched is self.find_bar.find_query_edit and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.find_bar.step(not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier))
                return True
        if watched in (self.source_edit, self.target_edit):
            return super().eventFilter(watched, event)
        if event.type() == QEvent.Type.ShortcutOverride and LosslessEditor.typed_with_altgr(event):
            event.accept()
            return True
        if event.type() in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop):
            files = LosslessEditor.local_files(event.mimeData())
            if files:
                event.acceptProposedAction()
                if event.type() == QEvent.Type.Drop:
                    self._files_dropped(files, "source")
                return True
        return super().eventFilter(watched, event)

    def _files_dropped(self, paths: list[str], side: str) -> None:
        self._after_layout(lambda: self.import_files(paths, side))

    def _after_layout(self, callback) -> None:
        token = self._document_token

        def run():
            if not self._closed and token == self._document_token:
                callback()

        QTimer.singleShot(0, self, run)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if LosslessEditor.local_files(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if LosslessEditor.local_files(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        files = LosslessEditor.local_files(event.mimeData())
        if not files:
            super().dropEvent(event)
            return
        event.acceptProposedAction()
        self._files_dropped(files, "source")

    def import_files(self, paths: list[str], side: str = "source") -> bool:
        """What dropped files mean: a WuwaTerm document opens, text replaces one
        side, and a structured source (SRT/CSV/TSV/key-value JSON) replaces the
        whole document while keeping its skeleton for the export."""
        if not self._input_ready():
            return False
        if len(paths) != 1:
            self.status_label.setText(strings.IMPORT_ONE_FILE_ONLY)
            return False
        path = Path(paths[0])
        suffix = path.suffix.lower()
        if suffix == ".wuwaterm":
            return self.open_path(path)
        if suffix == ".json":
            kind, parsed, error = read_json_import(path)
            if error is not None:
                self.status_label.setText(error)
                return False
            if kind == "structured" and parsed is not None:
                return self._import_structured(parsed)
            # A manuscript opens as itself; a report, termbase or memory file
            # is refused there with its own message.
            return bool(self.open_path(path))
        if suffix in _STRUCTURED_SUFFIXES:
            parsed, error = read_structured_import(path)
            if parsed is None:
                self.status_label.setText(error or strings.IMPORT_UNSUPPORTED_TYPE)
                return False
            return self._import_structured(parsed)
        if suffix in _TEXT_SUFFIXES:
            text = self._read_import_text(path)
            return text is not None and self._replace_side(side, text)
        self.status_label.setText(strings.IMPORT_UNSUPPORTED_TYPE)
        return False

    def _import_structured(self, parsed: sf.ParsedStructured) -> bool:
        """Hold an imported structured file: its text as paragraphs, its skeleton for export."""
        # Checked here first so the owner is never asked to save a draft that
        # would then be refused; the replacement entry checks again because a
        # column switch reaches it without passing through this method.
        if not self._structured_texts_displayable(parsed):
            return False
        if not self.confirm_discard():
            return False
        return self._replace_with_structured(parsed, strings.IMPORT_STRUCTURED_DONE.format(
            kind=_structured_kind_label(parsed.envelope.kind),
            segments=parsed.envelope.segment_count,
        ))

    def _structured_texts_displayable(self, parsed: sf.ParsedStructured) -> bool:
        """Whether both editors hold the import's texts unchanged.

        Qt normalises a few characters and ``set_raw_text`` refuses a text it
        would change, which would happen after the old draft, its skeleton and
        its undo history were gone. Every path that replaces the draft with an
        import asks this first.
        """
        if not self.source_edit.can_display(parsed.source) or not self.target_edit.can_display(parsed.target):
            self.status_label.setText(strings.MANUSCRIPT_UNSUPPORTED_TEXT)
            return False
        return True

    def _replace_with_structured(self, parsed: sf.ParsedStructured, notice: str) -> bool:
        """The one way an imported structured file replaces the open draft."""
        if not self._structured_texts_displayable(parsed):
            return False
        value = empty_workfile()
        value.update(
            source=parsed.source,
            target=parsed.target,
            direction=self._payload["direction"],
            alignments=parsed.alignments,
        )
        cells = Document.seed(parsed.source, parsed.target, parsed.cell_pairs) if parsed.cell_pairs else None
        self._replace_document(value, None, cells, imported=parsed.envelope)
        self.status_label.setText(notice)
        return True

    def export_structured(self, _checked: bool = False) -> bool:
        if not self._input_ready():
            return False
        envelope = self._structured
        if envelope is None:
            self.status_label.setText(strings.MANUSCRIPT_EXPORT_STRUCTURED_NONE)
            return False
        # Validate slot alignment before offering to save.
        try:
            content, suggested = build_structured_export(self._controller.edits.ownership, envelope)
        except sf.StructuredFormatError as exc:
            self.status_label.setText(strings.MANUSCRIPT_EXPORT_STRUCTURED_FAILED.format(
                reason=structured_error_text(exc.code)))
            return False
        return self._export(
            strings.MANUSCRIPT_EXPORT_STRUCTURED, suggested,
            strings.MANUSCRIPT_STRUCTURED_FILTERS.get(envelope.kind, strings.MANUSCRIPT_PROSE_FILTER),
            content=lambda _: content, overwrite=strings.MANUSCRIPT_EXPORT_STRUCTURED_OVER_MANUSCRIPT,
            failed=strings.MANUSCRIPT_EXPORT_STRUCTURED_FAILED,
            done=strings.MANUSCRIPT_EXPORT_STRUCTURED_DONE.format(kind=_structured_kind_label(envelope.kind)))

    def export_proofsheet(self, _checked: bool = False) -> bool:
        if not self._input_ready():
            return False
        envelope = self._structured
        if envelope is None:
            self.status_label.setText(strings.MANUSCRIPT_PROOFSHEET_NONE)
            return False
        qa = {"preset": self._effective_subtitle_qa_preset()} if envelope.kind == "srt" else None
        notes = self._proofsheet_segment_notes(envelope)

        def build(destination):
            return build_proofsheet_export(self._controller.edits.ownership, envelope, destination=destination,
                                           segment_notes=notes, header_locale="zh", qa_config=qa)

        try:
            csv, suggested = build("proofsheet.csv")
        except sf.StructuredFormatError as exc:
            self.status_label.setText(strings.MANUSCRIPT_PROOFSHEET_FAILED.format(
                reason=structured_error_text(exc.code)))
            return False
        return self._export(
            strings.MANUSCRIPT_EXPORT_PROOFSHEET, suggested, strings.MANUSCRIPT_PROOFSHEET_FILTER,
            content=lambda path: build(path)[0] if path.suffix.lower() == ".tsv" else csv,
            overwrite=strings.MANUSCRIPT_PROOFSHEET_OVER_MANUSCRIPT, failed=strings.MANUSCRIPT_PROOFSHEET_FAILED,
            done=strings.MANUSCRIPT_PROOFSHEET_DONE.format(kind=_structured_kind_label(envelope.kind)))

    def choose_structured_columns(self, _checked: bool = False) -> bool:
        """Re-read the imported table under another source/target column pair."""
        if not self._input_ready():
            return False
        envelope = self._structured
        if envelope is None or not envelope.is_table:
            self.status_label.setText(strings.STRUCTURED_COLUMNS_NOT_TABLE)
            return False
        dialog = StructuredColumnsDialog(
            envelope.headers,
            envelope.source_col_index if envelope.source_col_index is not None else 0,
            envelope.target_col_index if envelope.target_col_index is not None else -1,
            self,
        )
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return False
            source_col, target_col = dialog.selection()
        finally:
            dialog.deleteLater()
        if (source_col, target_col) == (envelope.source_col_index, envelope.target_col_index):
            self.status_label.setText(strings.STRUCTURED_COLUMNS_UNCHANGED)
            return False
        try:
            parsed = sf.reconfigure_csv_columns(envelope, source_col, target_col)
        except sf.StructuredFormatError as exc:
            self.status_label.setText(
                strings.STRUCTURED_COLUMNS_FAILED.format(reason=structured_error_text(exc.code))
            )
            return False
        # Refused before the question and before anything is cleared: asking to
        # discard a draft for a switch that would fail would be a trap.
        if not self._structured_texts_displayable(parsed):
            return False
        if self._structured_switch_loses_work(envelope) and not self._confirm_structured_switch():
            return False
        return self._replace_with_structured(parsed, strings.STRUCTURED_COLUMNS_DONE.format(
            count=parsed.envelope.segment_count))

    def _structured_switch_loses_work(self, envelope: sf.StructuredEnvelope) -> bool:
        """Whether this draft holds work a column switch would replace.

        The same test the Web applies: any text or review state that differs from
        what the import put there. Untouched imports switch without a question.
        """
        records = self._payload.get("segments") or ()
        return bool(
            self._controller.edits.ownership.revision is not envelope.import_revision
            or self._payload["choices"]
            or self._payload["history"]
            or self._decisions()
            or self._payload.get("entity_profiles")
            or any(record.get("result") is not None for record in records)
        )

    def _confirm_structured_switch(self) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle(strings.STRUCTURED_COLUMNS_CONFIRM_TITLE)
        box.setText(strings.STRUCTURED_COLUMNS_CONFIRM)
        box.setStandardButtons(QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        box.button(QMessageBox.StandardButton.Ok).setText(strings.STRUCTURED_COLUMNS_CONFIRM_YES)
        box.button(QMessageBox.StandardButton.Cancel).setText(strings.CANCEL_BUTTON)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        try:
            return box.exec() == QMessageBox.StandardButton.Ok
        finally:
            box.deleteLater()

    def _read_import_text(self, path: Path) -> str | None:
        text, error = read_import_text(path)
        if error is not None:
            self.status_label.setText(error)
        return text

    def _replace_side(self, side: str, text: str) -> bool:
        """One undoable import. Text alone cannot transfer links from the old side."""
        editor = self.target_edit if side == "target" else self.source_edit
        if not editor.can_display(text):
            self.status_label.setText(strings.MANUSCRIPT_UNSUPPORTED_TEXT)
            return False
        if self._payload[side] == text:
            self.status_label.setText(strings.IMPORT_UNCHANGED)
            return False
        self._finish(self._controller.edits.replace_side(side, text), editors=True)
        self.status_label.setText(strings.IMPORT_REPLACED[side])
        return True

    @staticmethod
    def _clipboard_files() -> list[str]:
        """Local files on the clipboard, also when only spelled as file URLs.

        Copying a file in Explorer puts its URL on the clipboard, and the
        plain-text form of that is the full path. A path is never manuscript
        text: it would be saved, exported and sent with the next review.
        """
        mime = QApplication.clipboard().mimeData()
        files = LosslessEditor.local_files(mime)
        if files or mime is None or not mime.hasText():
            return files
        lines = [line.strip() for line in mime.text().splitlines() if line.strip()]
        if lines and all(line.lower().startswith("file:") for line in lines):
            return [QUrl(line).toLocalFile() or line for line in lines]
        return []

    def paste_as(self, side: str) -> bool:
        if not self._input_ready():
            return False
        files = self._clipboard_files()
        if files:
            # The same rules as dropping that file onto this side.
            return self.import_files(files, side)
        text = QApplication.clipboard().text()
        if not text:
            self.status_label.setText(strings.CLIPBOARD_EMPTY)
            return False
        return self._replace_side(side, text)

    def copy_target(self) -> bool:
        text = self.target_edit.raw_text()
        if not text:
            self.status_label.setText(strings.COPY_TARGET_EMPTY)
            return False
        QApplication.clipboard().setText(text)
        self.status_label.setText(strings.COPY_TARGET_DONE)
        return True

    def new_from_clipboard(self) -> bool:
        if not self._input_ready():
            return False
        files = self._clipboard_files()
        if files:
            if len(files) != 1 or Path(files[0]).suffix.lower() not in _TEXT_SUFFIXES:
                # A workfile opens as itself; anything else is refused there.
                return self.import_files(files, "source")
            text = self._read_import_text(Path(files[0]))
            if text is None:
                return False
        else:
            text = QApplication.clipboard().text()
        return self.new_from_text(text)

    def new_from_text(self, text: str) -> bool:
        if not text:
            self.status_label.setText(strings.CLIPBOARD_EMPTY)
            return False
        # Checked before the old draft is given up, not after.
        if not self.source_edit.can_display(text):
            self.status_label.setText(strings.MANUSCRIPT_UNSUPPORTED_TEXT)
            return False
        if not self.new_document():
            return False
        return self._replace_side("source", text)

    def work_position(self) -> dict:
        """Where the owner was, as plain data for the recent list.

        Pure reads of widget state; called on save, leave and close, never
        while typing.
        """
        editor = self.source_edit if self._last_side == "source" else self.target_edit
        issue = self._current_issue()
        width = None
        if not self.inspector.isHidden():
            value = self.work_splitter.sizes()[1]
            if MIN_PANEL_WIDTH <= value <= MAX_PANEL_WIDTH:
                width = value
        return {
            "cursor": {"side": editor.side, "offset": editor.raw_cursor_offset()},
            "scroll": {"source": self.source_edit.verticalScrollBar().value(),
                       "target": self.target_edit.verticalScrollBar().value()},
            "selected_issue_id": self._issue_anchor(issue) if issue is not None else self._pending_issue_id,
            "panel_width": width,
        }

    def restore_work_position(self, entry: dict) -> None:
        """Apply a stored position to the open document; clamps if it changed."""
        cursor = entry.get("cursor")
        if isinstance(cursor, dict) and cursor.get("side") in ("source", "target") \
                and isinstance(cursor.get("offset"), int):
            editor = self.source_edit if cursor["side"] == "source" else self.target_edit
            editor.set_raw_cursor_offset(cursor["offset"])
            self._last_side = cursor["side"]
        width = entry.get("panel_width")
        if isinstance(width, int) and not isinstance(width, bool) and not self.inspector.isHidden():
            self.work_splitter.setSizes([max(1, sum(self.work_splitter.sizes()) - width), width])
        issue_id = entry.get("selected_issue_id")
        self._pending_issue_id = issue_id if isinstance(issue_id, str) else None
        scroll = entry.get("scroll")
        if isinstance(scroll, dict):
            # After layout: before it the scrollbars have no range to clamp to,
            # and setting the caret above scrolls to make it visible.
            self._restore_serial += 1
            serial = self._restore_serial
            self._after_layout(lambda: self._restore_scroll(serial, scroll))

    def _restore_scroll(self, serial: int, scroll: dict) -> None:
        if serial != self._restore_serial:
            return
        with self.scroll_sync.suspended():
            for side, editor in (("source", self.source_edit), ("target", self.target_edit)):
                value = scroll.get(side)
                if isinstance(value, int) and not isinstance(value, bool):
                    editor.verticalScrollBar().setValue(value)

    def _texts_tag(self) -> str:
        return sessions.revision(self._payload["source"] + "\0" + self._payload["target"])[:16]

    @staticmethod
    def _occurrence(issue: sessions.LiveIssue) -> str:
        def bounds(span: dict | None) -> str:
            return "-" if span is None else f'{span["start"]}-{span["end"]}'

        return "|".join((issue.issue["fingerprint"], bounds(issue.source_span), bounds(issue.target_span)))

    def _issue_anchor(self, issue: sessions.LiveIssue) -> str:
        """One occurrence of an issue: the texts it was measured in, its
        fingerprint and both spans in whole-text coordinates.

        The fingerprint alone repeats for identical paragraphs, so restoring
        by it selected the first copy rather than the one the owner was on.
        """
        return f"{self._texts_tag()}|{self._occurrence(issue)}"

    def _select_pending_issue(self) -> None:
        if self._pending_issue_id is None or self._current_issue() is not None or not self.semantic_page.semantic_list.count():
            return
        tag, _, occurrence = self._pending_issue_id.partition("|")
        if tag != self._texts_tag():
            # Other texts (or an older bare fingerprint): never guess.
            self._pending_issue_id = None
            return
        matches = [row for row, item in enumerate(self.semantic_page.semantic_list.source_model)
                   if self._occurrence(item.row_id) == occurrence]
        # Only an exact, unique occurrence; otherwise nothing is selected.
        if len(matches) == 1:
            self._pending_issue_id = None
            self.semantic_page.semantic_list.setCurrentRow(matches[0])
