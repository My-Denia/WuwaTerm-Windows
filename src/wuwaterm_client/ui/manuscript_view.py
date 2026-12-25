"""Local manuscript workbench backed by the shared review API.

A QTextDocument normalises several characters. LosslessEditor retains the
original text and maps each real edit through the document's UTF-16 offsets;
opening and saving without editing therefore does not rewrite a manuscript.

This is the Qt half of the workbench. The runs themselves — what is requested,
in what order, whether an answer still belongs to the run that asked, and how a
finished answer is committed — live in ``document_controller``, which imports
no Qt. The view is its host: it triggers commands, renders the state the
controller holds (through the properties below ``__init__``), and performs the
one write a run cannot do itself, the editor's own translation edit.
"""
from __future__ import annotations

import asyncio
import bisect
import copy
from collections.abc import Callable, Collection, Hashable, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton,
    QSizePolicy, QSplitter, QVBoxLayout, QWidget,
)

from .. import consistency_lqa as clqa
from .. import knowledge
from .. import official_collisions as oc
from .. import segment_records as sr
from .. import semantic, strings
from .. import structure as l1
from .. import structured_formats as sf
from .. import translation_memory as tm
from ..api import DictionaryIdentityResult, MetaResult
from ..client_factory import DirectClient
from ..config import MAX_PANEL_WIDTH, MIN_PANEL_WIDTH
from ..errors import ClientError
from .error_presentation import SEVERITY_INFO, SEVERITY_WARN
from .. import semantic_session as sessions
from ..document.ownership import Document, numbered, partial_correspondence, release, translations_of
from ..document.protection import (
    listed_protection, open_protection, paragraph_protection_of, protected_paragraphs,
)
from ..document.state import decode, encode
from ..document_controller import (
    DOCUMENT_REVIEW_LIMIT as _DOCUMENT_REVIEW_LIMIT, Translation as _Translation,
    DocumentRunController, blank as _blank,
)
from ..document_edits import (
    NOTICE_ALL, NOTICE_PARTIAL, REASON_FAILED, REASON_FULL, REASON_NOT_APPLICABLE, REASON_RECONFIRM,
    REASON_REJECTED, REASON_STALE, REASON_UNSAFE_REPAIR, AlignmentRemap, CommandOutcome, EditOutcome,
    build_target_fill_transaction, copy_payload as _copy_payload, normalize_semantic as _normalize_semantic,
    remap_for_free_edit, remap_for_target_fill, remap_splice,
)
from ..manuscript import (
    MAX_PROTECTED_PARAGRAPHS, MAX_SEGMENT_CHOICE_HISTORY, WorkfileError, choice_conflict_groups,
    empty_workfile, is_ambiguous_mention, load_workfile,
    parse_workfile, restore_paragraph_protection,
    sanitize_duplicate_choices, save_workfile, serialize_workfile, _paragraphs as _manuscript_paragraphs,
)
from ..recovery import (LEGACY_DRAFT_NAME, DraftOffer, DraftWriter, RecoveryState, claim_draft,
                        offer_draft, remove_draft, save_recovery)
from ..search_replace import SearchReplaceController
from ..segmentation import (
    SEGMENT_LIMIT, STATUS_NEEDS_MANUAL_SPLIT, STATUS_READY, STATUS_UNTRANSLATED, WHITESPACE,
)
from ..services.dictionary_bootstrap import STATE_ERROR
from ..services.provenance_service import (
    dictionary_matches_meta as _dictionary_matches_meta,
    identity_matches_meta as _identity_matches_meta,
    normalized_game_version as _normalized_game_version,
)
from ..services.review_coordinator import (
    offset_span as _offset,
    project_layer2_rows as _project_layer2_rows,
)
from ..services.workspace_io import (
    COMPATIBLE_COPY_V5,
    COMPATIBLE_COPY_V6,
    MAX_IMPORT_BYTES,
    STRUCTURED_SUFFIXES as _STRUCTURED_SUFFIXES,
    TEXT_SUFFIXES as _TEXT_SUFFIXES,
    WorkspaceState,
    atomic_write_bytes,
    build_proofsheet_export,
    build_prose_export,
    build_report_input,
    build_structured_export,
    compatible_copy_payload,
    format_envelope_payload,
    has_recovery_content,
    is_report_file,
    prepare_recovery_snapshot,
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
from .components import Banner, ChevronComboBox, ChevronSpinBox, TranslationPreview
from .entity_profiles_dialog import EntityProfilesDialog
from .editor_widget import (
    LosslessEditor,
    _astral_indexes,
    _display_map,
    _scalar_boundary,
    _splice_raw,
    _utf16_position,
)
from .find_bar import FindReplaceBar
from .icons import icon
from .context_popover import inspect_selection
from .inspector_panel import InspectorPanelMixin, PRECEDENTS_DEFAULT_ON as PRECEDENTS_DEFAULT_ON
from .review_models import AUX_ROLE, ModelListView, ReviewRow
from .review_tracks import (
    ConsistencyLqaCard,
    LayersCardWidget,
    SemanticTrackWidget,
    SegmentsTrackWidget,
    SubtitleQaCard,
    TermsTrackWidget,
    _ElidedDocumentLabel,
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
# What a finding of a long manuscript still needs, by its record's state.
_RECHECK_STATES = ("stale", "pending", "failed", "not_reviewed", "needs_manual_split", "untranslated",
                   "unpaired_target")
# Pairing verdicts a translation in flight has not settled yet.
_TRANSLATION_PENDING_STATES = (STATUS_NEEDS_MANUAL_SPLIT,)
# Tries in a row without the draft's lock before the person is told.
_DRAFT_MISSES_TOLD = 3


class _ManuscriptNotice(QLabel):
    """Reserve space only when there is feedback to read."""

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        self.setVisible(bool(text) and text not in (
            strings.MANUSCRIPT_REPORT_NOTE, strings.MANUSCRIPT_NO_REPORT, strings.MANUSCRIPT_UNSAVED,
        ))


class ManuscriptView(TermReportMixin, InspectorPanelMixin, QWidget):
    """The manuscript workbench.

    ``TermReportMixin`` (``term_report_view``) owns the terms tab: a report's
    findings, group headers and status filters. ``_WorkbenchHostAdapter``
    (``workbench_host_adapter``) is the Qt boundary a run sees.
    """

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
    # Emitted whenever server capabilities are learned or cleared so sibling
    # views (TranslateView / TermsView) stay in sync without duplicate probes.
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
        on_send_user_memory_toggled: Callable[[bool], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_open_settings = on_open_settings
        self._on_send_user_memory_toggled = on_send_user_memory_toggled
        self._init_state(api_client, recovery_path=recovery_path, termbase_store=termbase_store,
                         translation_memory=translation_memory)
        self._build_editors()
        self._wire_signals()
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
        """Every field the workbench reads, set before a widget exists.

        The controller comes first: the properties after __init__ read the runs
        and the document state from it, and a run's host renders into widgets
        that are built afterwards.
        """
        self._recovery_path = recovery_path
        # The person's own terms: a local reference list. It is read for the
        # source text on screen, and — only when the user explicitly
        # authorized sending local memory content AND the serving side lists
        # user-memory-context-v1 — matched entries ride along on a
        # translation request as non-binding references. It never reaches a
        # review or a manuscript file.
        self._termbase_store = termbase_store if termbase_store is not None else TermbaseStore()
        # Confirmed translations, read for the segment at the caret. None means
        # this workbench was opened without one: the panel then says so and
        # nothing is read or written. Under the same double gate (user
        # authorization + capability) a few confirmed pairs may ride along as
        # read-only style references; they reach no file, and only the
        # person's own confirmation puts text into the memory.
        self._translation_memory = translation_memory
        self._tm_fill_plan: list[tuple[int, int, str, int, int]] = []
        # Pre-edit target text per segment source core, for offering one clean
        # lexical change into the personal termbase after a TM confirmation.
        # Captured when a document replaces the open one and after a run writes
        # a target; refreshed to the confirmed text on every confirmation.
        self._tm_promote_baselines: dict[tuple[int, str], str] = {}
        self._tm_promote_candidate: TermPromotionCandidate | None = None
        self._tm_promote_segment: tuple[int, str] | None = None
        self._my_terms_timer = QTimer(self)
        self._my_terms_timer.setSingleShot(True)
        self._my_terms_timer.setInterval(300)
        self._my_terms_timer.timeout.connect(self._refresh_my_terms)
        # The memory lookup wakes on the same pause as the terms: a caret only
        # passing through a segment does not query it.
        self._tm_timer = QTimer(self)
        self._tm_timer.setSingleShot(True)
        self._tm_timer.setInterval(300)
        self._tm_timer.timeout.connect(self._refresh_tm_panel)
        self._drafts = DraftWriter()
        self._draft_lock = None  # held while this window's draft is on disk
        self._draft_misses = 0  # times in a row that lock was not to be had
        self._offer: DraftOffer | None = None  # another window's, on the banner
        self._recovery_timer = QTimer(self)
        self._recovery_timer.setSingleShot(True)
        self._recovery_timer.setInterval(1500)
        self._recovery_timer.timeout.connect(self._save_recovery_snapshot)
        # The runs and the document state they commit to. Its host is the
        # imported _WorkbenchHostAdapter: it renders state and performs the one
        # edit a run cannot do itself.
        self._controller = DocumentRunController(
            api_client,
            _WorkbenchHostAdapter(self),
            translation_memory=self._translation_memory,
        )
        self._controller.provenance.set_callbacks(
            on_changed=self._on_provenance_changed,
            on_meta_refresh_requested=self.serviceMetaRefreshRequested.emit,
        )
        self._workspace = WorkspaceState(self._payload)
        self._controller.edits.protecting = self._protecting
        self._protected_cache: tuple[Document, bool, set[int]] | None = None
        self._report: dict | None = None
        self._updating = False
        # Document history excludes report snapshots, saved baseline and path:
        # an edit undo must never erase a report added later or undo a save.
        # The steps themselves are the controller's (document_edits.EditHistory);
        # this half only supplies the editor's own view state.
        self._conflict_mode = False
        self._conflict_indexes: list[int] = []
        self._document_state: tuple[Path | None, bool, int] | None = None
        # Work position (see work_position): the editor last focused, an issue
        # fingerprint waiting for its review to come back, and a counter that
        # drops a deferred scroll restore once another document is open.
        self._last_side = "target"
        self._pending_issue_id: str | None = None
        self._restore_serial = 0
        self.setAcceptDrops(True)
        self._compact = False
        self._inspector_requested = True
        self._issue_rows: list[sessions.LiveIssue] = []
        self._row_texts: list[str] = []
        self._rows_dirty = False
        self._segment_rows: list = []
        # The pairing the rows were listed from (identity only).
        self._segment_rows_from: list | None = None
        self._refreshing_lists = False
        # One segment status per pair, valid while the inputs listed in
        # _segment_status are the same objects and values.
        self._segment_status_cache: dict[int, tuple[Any, str]] = {}
        self._segment_status_refs: tuple | None = None
        self._segment_status_vals: tuple | None = None
        self._side_char_counts: dict[str, tuple[str, int] | None] = {"source": None, "target": None}
        self._consistency_lqa_dirty: bool = False
        self._structure_dirty: bool = False
        # Pairing a long manuscript is not free; typing never waits for it.
        self._derived_timer = QTimer(self)
        self._derived_timer.setSingleShot(True)
        self._derived_timer.setInterval(300)
        self._derived_timer.timeout.connect(self._refresh_derived)
        # So does reading which paragraphs go together; the next edit reads it again for nothing.
        self._missing_timer = QTimer(self)
        self._missing_timer.setSingleShot(True)
        self._missing_timer.setInterval(300)
        self._missing_timer.timeout.connect(self._ask_missing)
        self._asked_of: Document | None = None
        # The selected segment: written to progress.current only on save, so
        # navigating never makes the manuscript look edited.
        self._segment_cursor: int | None = None
        # A row chosen in segment_list while it still held an earlier pairing;
        # kept apart from caret-following highlights so _refresh_segments only
        # commits genuine selections.
        self._pending_segment_row: int | None = None
        # For each listed term finding of a long manuscript: (record, start, end)
        # relative to that record's source core, and whether it awaits a re-check.
        self._finding_refs: list[tuple[int, int, int]] = []
        self._finding_recheck: list[bool] = []
        self._finding_saved: list[bool] = []
        self._finding_row_ids: list[Hashable] = []
        self._finding_index_by_id: dict[Hashable, int] = {}
        self._group_row_id_by_finding: dict[Hashable, Hashable] = {}
        self._quiet_row_id: Hashable | None = None
        self._replacement_owner: tuple[Hashable | None, str, str] | None = None
        self._quiet_fallback_index = -1
        self._quiet_ref: tuple[int, int, int] | None = None
        # Term inspector view mode ("grouped" default in long mode, "order" in short)
        # and status filter ("unhandled" default hiding confirmed noise).
        self._term_view_override: str | None = None
        self._term_filter: str = _DEFAULT_TERM_FILTER
        self._term_groups_data: list[dict] = []
        self._finding_group_status: list[frozenset[str]] = []
        self._syncing_term_selection = False
        self._mismatch_prompt_active = False
        # The save-failure list shows history choices instead of conflicts.
        self._history_removal = False
        # Ambiguous one-character names (ambiguous_mention) of the listed
        # report, kept apart from the judged findings and folded by default:
        # (finding with whole-text spans, (record, start, end) or None).
        self._ambiguous: list[tuple[dict, tuple[int, int, int] | None]] = []
        # Layer 1 rows listed: (pair index, finding with whole-text spans), and
        # whether the pairing last rendered had anything to send.
        self._l1_rows: list[tuple[int, dict]] = []
        self._l1_sendable = False
        self._l1_views: list = []
        # Subtitle QA is session-only: the selected preset is never written to
        # the manuscript, and the last report is just this render's result.
        self._subtitle_qa_preset: str | None = None
        self._subtitle_qa_report: sf.SubtitleQaReport | None = None
        # Layer 2: issues left out because Layer 1 covers them, folded
        # low-confidence ones, and hidden handled issues.
        self._covered_count = 0
        self._low_rows: list[sessions.LiveIssue] = []
        self._handled_rows: list[sessions.LiveIssue] = []
        # Every issue Layer 2 lists, folded low-confidence ones included.
        self._layer2_listed: list[sessions.LiveIssue] = []
        self._search_controller = SearchReplaceController()
        self._suppress_find_refresh = False
        # Ephemeral in-memory prompt references (never written to manuscript files).
        self._document_prompt_ref: knowledge.PromptReferenceRecord | None = None
        self._segment_prompt_refs: dict[int, knowledge.PromptReferenceRecord] = {}
        self._prompt_ref_scope: str = "document"
        # Document reports checked in this session (the Web's "trusted"): only
        # these can be current; any other history came from a file.
        self._session_snapshots: list[dict] = []
        # Bumped by every completed Layer 2 rebuild; _after_edit compares it so
        # one keystroke rebuilds the same rows once, not twice.
        self._semantic_refresh_seq = 0
        self._lookup_official_matches: tuple = ()
        self._document_token: int = 1
        self._consistency_scan: clqa.ConsistencyScanResult = clqa.EMPTY_CONSISTENCY_SCAN
        self._consistency_feedback: str = ""
        self._active_consistency_preview: clqa.ConsistencyPropagationPreview | None = None
        self._last_applied_review_segments: tuple[int, ...] = ()
        self._last_applied_revision: int | None = None
        self._last_applied_doc_token: int | None = None
        self._official_collision_revision: str | None = None
        self._official_collision_cache: dict[tuple[str, str], clqa.KnownOfficialTerm | None] = {}
        self._official_collision_pending: set[tuple[str, str]] = set()
        self._official_collision_failed: set[tuple[str, str]] = set()
        self._official_collision_extra_queries: dict[tuple[str, str], str] = {}
        self._last_form_collision_query: tuple[str, str] | None = None
        self._official_collision_task: asyncio.Task[Any] | None = None
        self._collision_reconnect: asyncio.Task[None] | None = None
        self._official_collision_generation: int = 0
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
        self.source_edit = LosslessEditor(
            self,
            promote_label=strings.TERMBASE_PROMOTE_BUTTON,
            lookup_label=strings.MANUSCRIPT_LOOKUP_OFFICIAL,
            lookup_options=lookup_options,
        )
        self.target_edit = LosslessEditor(
            self,
            promote_label=strings.TERMBASE_PROMOTE_BUTTON,
            lookup_label=strings.MANUSCRIPT_LOOKUP_OFFICIAL,
            lookup_options=lookup_options,
        )
        self.source_edit.setPlaceholderText(strings.MANUSCRIPT_SOURCE_PLACEHOLDER)
        self.target_edit.setPlaceholderText(strings.MANUSCRIPT_TARGET_PLACEHOLDER)
        self.target_edit.side = "target"
        self.source_edit.translateRequested.connect(self._translate_range)
        for editor in (self.source_edit, self.target_edit):
            editor.setMinimumHeight(36)
            editor.setMinimumWidth(80)
        # The two editors scroll together, by segment anchors (on by default).
        self._scrolled: tuple = (None, None)  # the last document scrolled
        self.scroll_sync = ScrollSync(
            self.source_edit, self.target_edit, self._scroll_anchors, self,
            paused=lambda: self.source_edit._ime_active or self.target_edit._ime_active)
        # A caret that stops for 300 ms is followed in the segment and issue
        # lists; following never moves the caret or takes the focus.
        self._caret_side = "source"
        self._caret_timer = QTimer(self)
        self._caret_timer.setSingleShot(True)
        self._caret_timer.setInterval(300)
        self._caret_timer.timeout.connect(self._follow_caret)

    def _wire_signals(self) -> None:
        """The editors' signals, connected once both editors exist.

        Nothing connected here fires while the workbench is being built: the
        editors are empty and unfocused until a document is installed.
        """
        for editor in (self.source_edit, self.target_edit):
            editor.filesDropped.connect(self._files_dropped)
            editor.focused.connect(lambda e=editor: setattr(self, "_last_side", e.side))
            editor.promoteRequested.connect(lambda e=editor: self._promote_from_editor(e.side))
            editor.lookupRequested.connect(
                lambda lang, e=editor: self.lookup_selection_in_terms(side=e.side, source_lang=lang)
            )
            editor.rawChanged.connect(lambda side="source" if editor is self.source_edit else "target",
                                      e=editor: self._on_edit(edit=(side, *e.last_edit)))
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
        self.direction_combo.currentIndexChanged.connect(self._on_edit)
        self.review_button = QPushButton(strings.MANUSCRIPT_REVIEW, self)
        self.review_button.setObjectName("primaryButton")
        self.review_button.clicked.connect(self._start_review)
        self.cancel_button = QPushButton(strings.CANCEL_BUTTON, self)
        self.cancel_button.clicked.connect(self._cancel_review)
        self.auto_align_button = QPushButton(strings.MANUSCRIPT_AUTO_ALIGN, self)
        # A report is a read-only snapshot for reading or sharing, never a
        # manuscript: it is written as Markdown and cannot be opened to resume.
        self.export_report_button = QPushButton(strings.MANUSCRIPT_EXPORT_REPORT, self)
        self.export_report_button.clicked.connect(self.export_report)
        self.auto_align_button.clicked.connect(self._use_auto_alignment)

    def _build_term_track(self) -> None:
        """The terms tab and the widget aliases its rows are read from."""
        self._terms_track = TermsTrackWidget(
            self,
            promote_label=strings.TERMBASE_PROMOTE_BUTTON,
            promote_tooltip=strings.TERMBASE_PROMOTE_TOOLTIP,
        )
        self.terms_note = self._terms_track.terms_note
        self.term_toolbar = self._terms_track.term_toolbar
        self.term_view_combo = self._terms_track.term_view_combo
        self.term_view_combo.currentIndexChanged.connect(self._on_term_view_changed)
        self.term_filter_combo = self._terms_track.term_filter_combo
        self.term_filter_combo.currentIndexChanged.connect(self._on_term_filter_changed)
        self.term_groups = self._terms_track.term_groups
        self.term_groups.currentRowChanged.connect(self._on_group_row_changed)
        self.term_groups.itemClicked.connect(self._on_group_item_clicked)
        self.findings = self._terms_track.findings
        self.findings.currentRowChanged.connect(self._on_finding_row_changed)
        self.ambiguous_toggle = self._terms_track.ambiguous_toggle
        self.ambiguous_toggle.toggled.connect(self._ambiguous_toggled)
        self.ambiguous_area = self._terms_track.ambiguous_area
        self.ambiguous_note = self._terms_track.ambiguous_note
        self.ambiguous_list = self._terms_track.ambiguous_list
        self.ambiguous_list.currentRowChanged.connect(self._select_ambiguous)
        self.ambiguous_actions = self._terms_track.ambiguous_actions
        self.ambiguous_combo = self._terms_track.ambiguous_combo
        self.ambiguous_adopt_button = self._terms_track.ambiguous_adopt_button
        self.ambiguous_adopt_button.clicked.connect(self._adopt_ambiguous)
        self.ambiguous_ignore_button = self._terms_track.ambiguous_ignore_button
        self.ambiguous_ignore_button.clicked.connect(lambda: self._choose_ambiguous(None))
        self.ambiguous_state = self._terms_track.ambiguous_state
        self.finding_title = self._terms_track.finding_title
        self.inspector_hint = self._terms_track.inspector_hint
        self.inspector_connect_button = self._terms_track.inspector_connect_button
        self.inspector_connect_button.clicked.connect(self.connect_requested.emit)
        self.finding_pair = self._terms_track.finding_pair
        self.finding_verdict = self._terms_track.finding_verdict
        self.finding_reason = self._terms_track.finding_reason
        self.finding_rule = self._terms_track.finding_rule
        self.finding_positions = self._terms_track.finding_positions
        self.candidates_label = self._terms_track.candidates_label
        self.choice_area = self._terms_track.choice_area
        self.choice_combo = self._terms_track.choice_combo
        self.choice_button = self._terms_track.choice_button
        self.choice_button.clicked.connect(self._choose_term)
        self.unchoice_button = self._terms_track.unchoice_button
        self.unchoice_button.clicked.connect(self._unchoose_term)
        self.choice_state = self._terms_track.choice_state
        self.lookup_button = self._terms_track.lookup_button
        self.lookup_button.clicked.connect(self._request_lookup)
        self.replace_toggle = self._terms_track.replace_toggle
        self.promote_term_button = self._terms_track.promote_term_button
        self.promote_term_button.clicked.connect(self._promote_from_term_finding)
        self.manual_edit_label = self._terms_track.manual_edit_label
        self.replacement_area = self._terms_track.replacement_area
        self.replacement_edit = self._terms_track.replacement_edit
        self.replacement_edit.textChanged.connect(self._update_controls)
        self.replace_button = self._terms_track.replace_button
        self.replace_button.clicked.connect(self._replace_one)

    def _build_document_commands(self) -> None:
        """The document's commands, the status labels and the conflict list."""
        self.undo_button = QPushButton(strings.MANUSCRIPT_UNDO, self)
        self.undo_button.clicked.connect(self._undo_replace)
        self.redo_button = QPushButton(strings.MANUSCRIPT_REDO, self)
        self.redo_button.clicked.connect(self._redo_edit)
        self.new_button = QPushButton(strings.MANUSCRIPT_NEW, self)
        self.new_button.clicked.connect(self.new_document)
        self.open_button = QPushButton(strings.MANUSCRIPT_OPEN, self)
        self.open_button.clicked.connect(self.open_document)
        self.save_button = QPushButton(strings.MANUSCRIPT_SAVE, self)
        # Keep IME preedit in the editor on mouse clicks while retaining Tab navigation.
        self.save_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.save_button.clicked.connect(self.save_document)
        self.save_as_button = QPushButton(strings.MANUSCRIPT_SAVE_AS, self)
        self.save_as_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.save_as_button.clicked.connect(lambda: self.save_document(save_as=True))
        self.status_label = _ManuscriptNotice(self)
        self.status_label.setWordWrap(True)
        self.status_label.setText(strings.MANUSCRIPT_REPORT_NOTE)
        self.report_label = _ManuscriptNotice(self)
        self.report_label.setWordWrap(True)
        self.report_label.setText(strings.MANUSCRIPT_NO_REPORT)
        self.request_id_label = QLabel(strings.REQUEST_ID_LABEL.format(request_id=strings.REQUEST_ID_PLACEHOLDER), self)
        self.history_label = QLabel(self)
        self.history_label.setWordWrap(True)
        self.conflict_label = QLabel(strings.MANUSCRIPT_CHOICES_CONFLICT, self)
        self.conflict_label.setWordWrap(True)
        self.conflict_list = ModelListView(self)
        self.conflict_list.setMaximumHeight(110)
        self.conflict_list.currentRowChanged.connect(self._update_controls)
        self.remove_choice_button = QPushButton(strings.MANUSCRIPT_REMOVE_CHOICE, self)
        self.remove_choice_button.clicked.connect(self._remove_conflicting_choice)
        self.resolve_conflicts_save_button = QPushButton(strings.MANUSCRIPT_RESOLVE_CONFLICTS_SAVE, self)
        self.resolve_conflicts_save_button.setObjectName("primaryButton")
        self.resolve_conflicts_save_button.clicked.connect(self._resolve_conflicting_choices_and_save)
        self.export_prose_button = QPushButton(strings.MANUSCRIPT_EXPORT_PROSE, self)
        self.export_prose_button.clicked.connect(self.export_prose)
        # The document's character profiles (v7): one button, so the inspector
        # never widens. The compatible copy is a file action, in the File menu.
        self.entity_profiles_bar = QFrame(self)
        profiles_row = QHBoxLayout(self.entity_profiles_bar)
        profiles_row.setContentsMargins(0, 0, 0, 0)
        profiles_row.setSpacing(6)
        self.entity_profiles_button = QPushButton(self.entity_profiles_bar)
        self.entity_profiles_button.setObjectName("secondaryButton")
        self.entity_profiles_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.entity_profiles_button.clicked.connect(self.edit_entity_profiles)
        profiles_row.addWidget(self.entity_profiles_button)
        for widget in (
            self.conflict_label,
            self.conflict_list,
            self.remove_choice_button,
            self.resolve_conflicts_save_button,
            self.export_prose_button,
        ):
            widget.setVisible(False)
        self.translate_button = QPushButton(self)
        self.translate_button.clicked.connect(self._translate)
        self.promote_editor_button = QPushButton(self)
        self.promote_editor_button.setObjectName("commandButton")
        self.promote_editor_button.setIcon(icon("book-open"))
        self.promote_editor_button.setIconSize(QSize(16, 16))
        self.promote_editor_button.setFixedWidth(34)
        self.promote_editor_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.promote_editor_button.setToolTip(strings.TERMBASE_PROMOTE_BUTTON)
        self.promote_editor_button.setAccessibleName(strings.TERMBASE_PROMOTE_BUTTON)
        self.promote_editor_button.clicked.connect(lambda: self._promote_from_editor())

    def _build_workspace_widgets(self) -> None:
        """The page itself: the find bar and review cards, the toolbar and the
        two texts. The inspector and the panes that hold them follow."""
        self._build_find_bar()
        self._build_semantic_widgets()
        self._build_layer_widgets()

        self._page_layout = QVBoxLayout(self)
        self._page_layout.setContentsMargins(0, 0, 0, 0)
        self._page_layout.setSpacing(0)

        # These compact, named buttons are actual controls (rather than an
        # icon-only decoration), and keep the save buttons in the tab order.
        self.toolbar = QFrame(self)
        self.toolbar.setObjectName("workbenchToolbar")
        toolbar = QHBoxLayout(self.toolbar)
        toolbar.setContentsMargins(24, 10, 16, 10)
        toolbar.setSpacing(5)
        self.document_label = _ElidedDocumentLabel(self.toolbar)
        self.document_label.setObjectName("contextTitle")
        self.document_label.setMinimumWidth(44)
        self.document_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(self.document_label, 1)
        for button, name, description in (
            (self.new_button, "file-plus", strings.MANUSCRIPT_NEW),
            (self.open_button, "folder-open", strings.MANUSCRIPT_OPEN),
            (self.save_button, "save", strings.MANUSCRIPT_SAVE),
            (self.save_as_button, "save-all", strings.MANUSCRIPT_SAVE_AS),
            (self.undo_button, "undo-2", strings.MANUSCRIPT_UNDO),
            (self.redo_button, "redo-2", strings.MANUSCRIPT_REDO),
        ):
            button.setObjectName("commandButton")
            button.setText("")
            button.setIcon(icon(name))
            button.setProperty("iconName", name)
            button.setIconSize(QSize(18, 18))
            button.setFixedWidth(34)
            button.setToolTip(description)
            button.setAccessibleName(description)
            if button not in (self.undo_button, self.redo_button):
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
        self.inspect_button = QPushButton(self.toolbar)
        self.inspect_button.setAccessibleName("查证选区")
        self.inspect_button.setIcon(icon("book-open"))
        self.inspect_button.setProperty("iconName", "book-open")
        self.inspect_button.setFixedWidth(34)
        self.inspect_button.setObjectName("commandButton")
        self.inspect_button.setToolTip("向当前 Core 查证选区及最多 400 字的上下文，不调用模型")
        self.inspect_button.clicked.connect(lambda: inspect_selection(self))
        toolbar.addWidget(self.review_button)
        toolbar.addWidget(self.cancel_button)
        self.inspector_button = QPushButton(self.toolbar)
        self.inspector_button.setObjectName("commandButton")
        self.inspector_button.setText(strings.MANUSCRIPT_RESOURCES)
        self.inspector_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.inspector_button.clicked.connect(self._toggle_inspector)
        toolbar.addWidget(self.inspector_button)
        self._page_layout.addWidget(self.toolbar)
        self.recovery_banner = Banner(self)
        self.recovery_banner.dismissed.connect(lambda _key: self._release_offer())
        self._page_layout.addWidget(self.recovery_banner)
        self.llm_hint_banner = Banner(self)
        self._page_layout.addWidget(self.llm_hint_banner)
        self.missing_banner = Banner(self)
        self._page_layout.addWidget(self.missing_banner)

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
            label = QLabel(text, header)
            label.setBuddy(editor)
            if editor is self.source_edit:
                self.source_header_label = label
            else:
                self.target_header_label = label
            header_layout.addWidget(label)
            header_layout.addStretch(1)
            if editor is self.target_edit:
                header_layout.addWidget(self.promote_editor_button)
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
        self.work_splitter.addWidget(self.inspector)
        self.work_splitter.setStretchFactor(0, 1)
        self.work_splitter.setStretchFactor(1, 0)
        self.work_splitter.setSizes([1000, 300])
        workspace = QWidget(self)
        workspace_layout = QHBoxLayout(workspace)
        workspace_layout.setContentsMargins(0, 0, 0, 0)
        workspace_layout.addWidget(self.work_splitter)
        self._page_layout.addWidget(workspace, 1)

        footer_layout = QHBoxLayout()
        footer_layout.setContentsMargins(18, 0, 18, 0)
        for notice in (self.status_label, self.report_label):
            notice.setContentsMargins(0, 4, 0, 4)
        self.report_label.setObjectName("secondaryText")
        self.status_label.setObjectName("secondaryText")
        self.limit_label = QLabel(strings.MANUSCRIPT_REVIEW_LIMIT, self)
        self.limit_label.setObjectName("secondaryText")
        self.limit_label.setWordWrap(True)
        footer_layout.setSpacing(16)
        footer_layout.addWidget(self.status_label, 3)
        footer_layout.addWidget(self.limit_label, 3)
        self.report_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        footer_layout.addWidget(self.report_label, 2)
        self._page_layout.addLayout(footer_layout)

    def _finish_init(self) -> None:
        """The first render: empty panels, shortcuts, hints and the recovery draft."""
        self._render_finding(-1)
        self._build_shortcuts()
        self._render_issue(None)
        self._update_inspector_button()
        self._offer_recovery_draft()
        self._update_controls()
        self._guard_text_inputs()

    # -- the controller's state, read here for rendering ---------------------
    #
    # The runs and the document state they commit to belong to
    # ``DocumentRunController``; these properties keep the workbench's existing
    # attribute protocol (rendering reads them, and the tests read them) without
    # duplicating a single field. Writes during a run go through the controller
    # only; the setters exist for the owner's commands (open, new, the term
    # basis a test pins) and delegate there too.
    @property
    def _api_client(self):
        """The client every run uses; the controller's, never a second copy."""
        return self._controller.api_client

    @_api_client.setter
    def _api_client(self, value) -> None:
        self._controller.api_client = value
        if hasattr(self, "knowledge_panel"):
            self.knowledge_panel._api_client = value
            self.knowledge_panel._sync_controls()

    @property
    def _payload(self) -> dict:
        return self._controller.payload

    @_payload.setter
    def _payload(self, value: dict) -> None:
        self._controller.payload = value

    @property
    def _session(self) -> sessions.Session:
        return self._controller.session

    @property
    def _record_views(self) -> sr.RecordViews:
        return self._controller.record_views

    @property
    def _term_basis(self) -> dict | None:
        return self._controller.term_basis

    @_term_basis.setter
    def _term_basis(self, value: dict | None) -> None:
        self._controller.term_basis = value

    @property
    def _segment_failures(self) -> dict[tuple[str, str], str]:
        return self._controller.segment_failures

    @property
    def _segment_notes(self) -> dict[tuple[str, str], list[str]]:
        return self._controller.segment_notes

    @property
    def _known_texts(self) -> dict[str, str]:
        return self._controller.known_texts

    @property
    def _capabilities(self) -> frozenset[str] | None:
        return self._controller.capabilities

    @_capabilities.setter
    def _capabilities(self, value: frozenset[str] | None) -> None:
        self._controller.capabilities = value
        self._on_capabilities_updated(value)

    @property
    def _term_mode(self) -> str:
        return self._controller.term_mode

    @property
    def _review_state(self) -> str:
        return self._controller.review_state

    @property
    def _review_detail(self) -> str:
        return self._controller.review_detail

    @property
    def _request_id(self) -> str | None:
        return self._controller.request_id

    @property
    def _semantic_state(self) -> str:
        return self._controller.semantic_state

    @property
    def _semantic_detail(self) -> str:
        return self._controller.semantic_detail

    @property
    def _translate_state(self) -> str:
        return self._controller.translate_state

    @property
    def _document_revision(self) -> int:
        return self._controller.document_revision

    @_document_revision.setter
    def _document_revision(self, value: int) -> None:
        self._controller.document_revision = value

    # The undo and redo steps are the controller's (document_edits.EditHistory);
    # the view reads them for its buttons and its tests, and never edits them.
    @property
    def _undo_history(self) -> list:
        return self._controller.history.undo

    @property
    def _redo_history(self) -> list:
        return self._controller.history.redo

    # The runs' handles: read by the workbench's tests to await a run, and by
    # nothing in the view (it waits for the controller's callback instead).
    @property
    def _generation(self) -> int:
        return self._controller.generation

    @property
    def _task(self):
        return self._controller.task

    @property
    def _semantic_task(self):
        return self._controller.semantic_task

    @property
    def _translate_task(self):
        return self._controller.translate_task

    # Workspace & provenance single-source-of-truth delegators (no duplicated fields).
    @property
    def _path(self) -> Path | None:
        return self._workspace.path

    @_path.setter
    def _path(self, value: Path | None) -> None:
        self._workspace.path = value

    @property
    def _saved_payload(self) -> dict:
        return self._workspace.saved_payload

    @_saved_payload.setter
    def _saved_payload(self, value: dict) -> None:
        self._workspace.saved_payload = value

    @property
    def _service_meta(self) -> MetaResult | None:
        return self._controller.provenance.service_meta

    @_service_meta.setter
    def _service_meta(self, value: MetaResult | None) -> None:
        self._controller.provenance.service_meta = value

    @property
    def _service_dictionary(self) -> DictionaryIdentityResult | None:
        return self._controller.provenance.service_dictionary

    @_service_dictionary.setter
    def _service_dictionary(self, value: DictionaryIdentityResult | None) -> None:
        self._controller.provenance.service_dictionary = value

    @property
    def _dictionary_request_seq(self) -> int:
        return self._controller.provenance.dictionary_request_seq

    @_dictionary_request_seq.setter
    def _dictionary_request_seq(self, value: int) -> None:
        self._controller.provenance.dictionary_request_seq = value

    @property
    def _applied_dictionary_seq(self) -> int:
        return self._controller.provenance.applied_dictionary_seq

    @_applied_dictionary_seq.setter
    def _applied_dictionary_seq(self, value: int) -> None:
        self._controller.provenance.applied_dictionary_seq = value

    @property
    def _live_review_dictionary(self) -> dict | None:
        return self._controller.provenance.live_review_dictionary

    @_live_review_dictionary.setter
    def _live_review_dictionary(self, value: dict | None) -> None:
        self._controller.provenance.live_review_dictionary = value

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
        self.semantic_track_button.setToolTip(strings.MANUSCRIPT_SEMANTIC_EXPERIMENTAL_NOTE)
        self.semantic_track_button.hide()
        self.track_group.idClicked.connect(self._show_track)

        sem = SemanticTrackWidget(
            self,
            promote_label=strings.TERMBASE_PROMOTE_BUTTON,
            promote_tooltip=strings.TERMBASE_PROMOTE_TOOLTIP,
        )
        self.semantic_page = sem
        self.semantic_badge = sem.semantic_badge
        self.l2_note = sem.l2_note
        self.l2_covered = sem.l2_covered
        self.semantic_note = sem.semantic_note
        self.semantic_progress = sem.semantic_progress
        self.issue_title = sem.issue_title
        self.issue_state = sem.issue_state
        self.issue_confidence = sem.issue_confidence
        self.issue_excerpts = sem.issue_excerpts
        self.issue_rationale = sem.issue_rationale
        self.issue_suggestion = sem.issue_suggestion
        self.issue_term_effect = sem.issue_term_effect
        self.issue_repair_preview = sem.issue_repair_preview
        self.issue_notice = sem.issue_notice
        self.issue_alternative_button = sem.issue_alternative_button
        self.issue_alternative_button.toggled.connect(self._alternative_toggled)
        self.accept_button = sem.accept_button
        self.accept_button.clicked.connect(self._accept_current)
        self.repair_preview_button = sem.repair_preview_button
        self.repair_preview_button.clicked.connect(self._preview_current_repair)
        self.adjust_button = sem.adjust_button
        self.adjust_button.clicked.connect(self._adjust_current)
        self.ignore_button = sem.ignore_button
        self.ignore_button.clicked.connect(self._ignore_current)
        self.semantic_promote_button = sem.semantic_promote_button
        self.semantic_promote_button.clicked.connect(self._promote_from_semantic_issue)
        self.adjust_area = sem.adjust_area
        self.adjust_edit = sem.adjust_edit
        self.adjust_apply_button = sem.adjust_apply_button
        self.adjust_apply_button.clicked.connect(self._apply_adjustment)
        self.semantic_list = sem.semantic_list
        self.semantic_list.currentRowChanged.connect(self._select_issue)
        self.low_toggle = sem.low_toggle
        self.low_toggle.toggled.connect(self._low_toggled)
        self.handled_toggle = sem.handled_toggle
        self.handled_toggle.toggled.connect(self._handled_toggled)
        self.shortcuts_label = sem.shortcuts_label

        seg = SegmentsTrackWidget(self)
        self.segments_page = seg
        self.segments_note = seg.segments_note
        self.segment_list = seg.segment_list
        self.segment_list.currentRowChanged.connect(self._select_segment)
        self.segment_hint = seg.segment_hint
        self.finish_button = seg.finish_button
        self.finish_button.clicked.connect(self._toggle_finished)
        self.next_pending_button = seg.next_pending_button
        self.next_pending_button.clicked.connect(self._next_pending)
        self.segment_choices = seg.segment_choices
        self.segment_choices.currentRowChanged.connect(self._update_segment_choice_actions)
        self.segment_choice_action = seg.segment_choice_action
        self.segment_choice_action.clicked.connect(self._segment_choice_primary)
        self.segment_choice_remove = seg.segment_choice_remove
        self.segment_choice_remove.clicked.connect(self._segment_choice_removed)
        self._segment_choice_rows: list[tuple] = []
        self.translate_segment_button = seg.translate_segment_button
        self.translate_segment_button.clicked.connect(self._translate_segment)

    def _build_layer_widgets(self) -> None:
        """Mount modular LayersCardWidget above the tracks."""
        card = LayersCardWidget(self)
        self.layers_card = card
        self.layers_title = card.layers_title
        self.l1_title = card.l1_title
        self.l1_note = card.l1_note
        self.l1_run_button = card.l1_run_button
        self.l1_run_button.clicked.connect(self._run_structure_check)
        self.l1_status = card.l1_status
        self.l1_list = card.l1_list
        self.l1_list.currentRowChanged.connect(self._select_l1_row)
        self.l2_overview = card.l2_overview
        self.consistency_overview = card.consistency_overview
        self.consistency_card = ConsistencyLqaCard(self)
        self.subtitle_qa_card = SubtitleQaCard(self)
        self.subtitle_qa_card.presetChanged.connect(self._on_subtitle_qa_preset_changed)
        self.subtitle_qa_card.exportRequested.connect(lambda: self.export_proofsheet())

    # -- Layer 1: deterministic structure checks -------------------------------
    def _run_structure_check(self) -> None:
        if not self._input_ready():
            return
        if self._controller.start_structure_check():
            self.status_label.setText(strings.MANUSCRIPT_L1_RUNNING)
            self._controller.note_structure_progress(strings.MANUSCRIPT_L1_RUNNING)

    def _render_structure(self) -> None:
        """The Layer 1 card from the controller's session state. Results follow
        the text: one whose cores changed is no longer listed, and while the
        pairing of a fresh edit is pending nothing old is shown."""
        controller = self._controller
        state = controller.structure
        running = controller.structure_running()
        pairs = self._cached_pairs()
        if pairs is None:
            # The text changed and its pairing comes after the pause: no row
            # may describe text that is gone, so the list empties now and the
            # results still valid come back with the pairing.
            self._derived_timer.start()
            self._l1_views = []
            if self._l1_rows or self.l1_list.count():
                self._l1_rows = []
                self.l1_list.clear()
                self.l1_list.hide()
            return
        if (
            hasattr(self, "inspector")
            and self.inspector.isHidden()
            and not self._covered_count
            and not state.results
        ):
            self._structure_dirty = True
            return
        self._structure_dirty = False
        unavailable = controller.structure_known_unavailable()
        lines: list[str] = []
        items, batches, skipped = controller.structure_plan()
        views = controller.structure_views(pairs)
        self._l1_views = views
        summary = l1.summary(views)
        sendable = len(items) - len(skipped)
        if running:
            self.l1_run_button.setText(strings.MANUSCRIPT_L1_RUNNING)
        else:
            self.l1_run_button.setText((strings.MANUSCRIPT_L1_RERUN if summary.checked else strings.MANUSCRIPT_L1_RUN)
                                       .format(count=sendable))
        self._l1_sendable = bool(batches)
        self.l1_run_button.setEnabled(not running and not unavailable and bool(batches)
                                      and not self._translating())
        if unavailable:
            lines.append(strings.MANUSCRIPT_L1_UNAVAILABLE)
        elif state.phase == "failed" and state.error is not None:
            lines.append(strings.MANUSCRIPT_L1_FAILED.format(reason=state.error[0]))
        if not items:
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
        if skipped:
            lines.append(strings.MANUSCRIPT_L1_SKIPPED.format(count=len(skipped)))
        self.l1_status.setText("\n".join(lines))
        self.l1_status.setVisible(bool(lines))
        self.l1_note.setVisible(not unavailable)
        self.l1_run_button.setVisible(not unavailable)
        rows: list[tuple[int, dict]] = []
        texts: list[str] = []
        for view in views:
            if not view.flagged:
                continue
            number = view.index + 1
            layout = view.result["layout"]
            if view.layout_differs:
                rows.append((view.index, {"rule_id": None, "source_span": None, "target_span": None}))
                texts.append(strings.MANUSCRIPT_L1_LAYOUT.format(
                    number=number, sp=layout["source_paragraphs"], tp=layout["target_paragraphs"],
                    sl=layout["source_lines"], tl=layout["target_lines"]))
            for finding in view.result["findings"]:
                rule = strings.MANUSCRIPT_L1_RULES.get(finding["rule_id"], finding["rule_id"])
                span = finding["source_span"] or finding["target_span"]
                rows.append((view.index, finding))
                if span is None:
                    texts.append(strings.MANUSCRIPT_L1_ITEM_SEGMENT.format(number=number, rule=rule))
                else:
                    side = strings.MANUSCRIPT_L1_SOURCE if finding["source_span"] else strings.MANUSCRIPT_L1_TARGET
                    texts.append(strings.MANUSCRIPT_L1_ITEM.format(number=number, rule=rule, side=side,
                                                                   text=span["text"]))
        if rows != self._l1_rows or self.l1_list.count() != len(rows):
            self._l1_rows = rows
            self.l1_list.blockSignals(True)
            self.l1_list.set_rows([
                ReviewRow(text=text, state=review_states.NEEDS_CHECK, tooltip=text)
                for text in texts
            ])
            self.l1_list.setCurrentRow(-1)
            self.l1_list.blockSignals(False)
        self.l1_list.setVisible(bool(rows) and not unavailable)
        self.l1_list.fit_height()
        self._render_layer_overview()
        if self._covered_count or (state.results and self._session.issues()):
            # What Layer 1 covers decides which semantic issues are listed,
            # folded low-confidence ones included (they are not in _issue_rows).
            self._refresh_semantic()

    def _select_l1_row(self, row: int) -> None:
        """Locate a Layer 1 finding: its span, or the whole segment when the
        finding is about the segment (empty translation, layout counts)."""
        if not 0 <= row < len(self._l1_rows):
            return
        index, finding = self._l1_rows[row]
        pairs = self._cached_pairs() or []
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
        self.status_label.setText(strings.MANUSCRIPT_LOCATED if located else strings.MANUSCRIPT_PARTIAL_LOCATION)

    def _render_layer_overview(self) -> None:
        """The card's Layer 2 line: high and medium issues listed, low folded."""
        if not self._semantic_available() and not self._session.issues():
            self.l2_overview.hide()
            return
        counts = {"high": 0, "medium": 0, "low": 0}
        for issue in self._layer2_listed:
            if self._issue_state(issue) in sessions.UNHANDLED:
                confidence = issue.issue.get("confidence")
                if confidence in counts:
                    counts[confidence] += 1
        text = strings.MANUSCRIPT_L2_OVERVIEW.format(**counts)
        if self._covered_count:
            text += "\n" + strings.MANUSCRIPT_L2_COVERED.format(count=self._covered_count)
        self.l2_overview.setText(text)
        self.l2_overview.setVisible(True)

    def _build_shortcuts(self) -> None:
        self._manuscript_shortcuts: list[QShortcut] = []
        for sequence, handler in (
            ("F8", lambda: self._step_issue(1)),
            ("Shift+F8", lambda: self._step_issue(-1)),
            ("Ctrl+Return", self._accept_current),
            ("Ctrl+Enter", self._accept_current),
            ("Ctrl+Shift+E", self._adjust_current),
            ("Ctrl+Shift+I", self._ignore_current),
            ("Ctrl+Shift+R", self._start_review),
            ("Ctrl+Shift+T", self._translate),
            ("Ctrl+Shift+M", self._jump_first_mismatch),
            ("Alt+Up", lambda: self._jump_segment(-1)),
            ("Alt+Down", lambda: self._jump_segment(1)),
            ("Alt+Left", lambda: self._focus_editor("source")),
            ("Alt+Right", lambda: self._focus_editor("target")),
            ("F7", lambda: self._step_term_problem(1)),
            ("Shift+F7", lambda: self._step_term_problem(-1)),
            ("Ctrl+Alt+1", lambda: self._shortcut_track(TRACK_TERMS)),
            ("Ctrl+Alt+2", lambda: self._shortcut_track(TRACK_SEMANTIC)),
            ("Ctrl+Alt+3", lambda: self._shortcut_track(TRACK_SEGMENTS)),
            ("Ctrl+F", lambda: self._open_find_bar(replace=False)),
            ("Ctrl+H", lambda: self._open_find_bar(replace=True)),
        ):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(handler)
            self._manuscript_shortcuts.append(shortcut)

    def _show_track(self, index: int) -> None:
        button = self.track_group.button(index)
        if button is not None and not button.isChecked():
            button.setChecked(True)
        self.track_stack.setCurrentIndex(index)
        if index == TRACK_SEGMENTS:
            self._refresh_segments()
        if index == TRACK_SEMANTIC and self._rows_dirty:
            self._refresh_semantic()
        self._update_tracks()

    def _showing_segments(self) -> bool:
        """Whether the segments tab is the one on screen."""
        return self.track_stack.currentIndex() == TRACK_SEGMENTS

    # -- keyboard navigation, scroll sync and caret following ----------------
    def _scroll_anchors(self) -> list[tuple[int, int]] | None:
        """Where the two texts correspond: the start of every paired segment
        and both ends. None until the pairing of the current text exists
        (pairing is never forced from a scroll).

        While source is left untranslated, the translated lines themselves say
        where they are, and nothing is guessed past the last of them."""
        ownership = self._controller.edits.ownership
        if self._scrolled[0] is not ownership:  # asked at every scroll step
            self._scrolled = (ownership, partial_correspondence(ownership))
        points = self._scrolled[1]
        if points and (ownership.source, ownership.target) == (self._payload["source"], self._payload["target"]):
            return points
        pairs = self._cached_pairs()
        if not pairs:
            return None
        points = [(0, 0)]
        points.extend((pair.source.start, pair.target.start) for pair in pairs)
        points.append((len(self._payload["source"]), len(self._payload["target"])))
        return points

    @staticmethod
    def _pair_index_at(pairs: list, side: str, offset: int) -> int:
        """The index of the pair whose region on ``side`` holds ``offset``."""
        starts = [getattr(pair, side).start for pair in pairs]
        return max(0, min(len(pairs) - 1, bisect.bisect_right(starts, offset) - 1))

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
        self._caret_timer.start()

    def _follow_caret(self) -> None:
        """Show where the caret is, in the lists beside the editors.

        The segment row, the term finding and the semantic issue at the caret
        become the current rows, and their details are shown. Nothing here
        selects text, moves a caret or takes the focus: the owner keeps typing.
        """
        if not (self.source_edit._ime_active or self.target_edit._ime_active):
            side = self._caret_side
            offset = self._caret_offset(side)
            pairs = self._cached_pairs()
            if pairs:
                self._highlight_segment_row(pairs, self._pair_index_at(pairs, side, offset))
            self._highlight_finding_at(side, offset)
            self._highlight_issue_at(side, offset)
            # The memory panel is not a row of the segment list: when the terms
            # track is the one showing, nothing above would refresh it.
            self._refresh_tm_panel()
        self.workbenchStatusChanged.emit()

    def _highlight_segment_row(self, pairs: list, index: int) -> None:
        if pairs is not self._segment_rows_from or not 0 <= index < self.segment_list.count():
            return
        if self.segment_list.currentRow() == index:
            return
        self._refreshing_lists = True
        try:
            self.segment_list.setCurrentRow(index)
        finally:
            self._refreshing_lists = False
        self.segment_list.scrollToItem(self.segment_list.item(index))
        self._render_segment(self._current_segment())
        self._update_tracks()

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
        self.findings.blockSignals(True)
        self.select_finding_index(index)
        self.findings.blockSignals(False)
        row_id = self._finding_row_id_at(index)
        if row_id is not None:
            self.findings.scroll_to_row_id(row_id)
        else:
            proxy_row = self._proxy_row_for_finding_index(index)
            if proxy_row >= 0:
                self.findings.scrollToItem(self.findings.item(proxy_row))
        self._sync_group_row_to_finding(index)
        self._render_finding(index)
        # What _select_finding does besides locating: the replacement offered
        # is this finding's own, never the previous one's.
        self._offer_replacement(index)
        self._update_controls()

    def _highlight_issue_at(self, side: str, offset: int) -> None:
        key = "source_span" if side == "source" else "target_span"
        current = self._current_issue()
        if current is not None and self._span_holds(getattr(current, key), offset):
            return
        row = next((i for i, issue in enumerate(self._issue_rows)
                    if self._span_holds(getattr(issue, key), offset)), -1)
        if row < 0 or row >= self.semantic_list.count():
            return
        self._refreshing_lists = True
        try:
            self.semantic_list.setCurrentRow(row)
        finally:
            self._refreshing_lists = False
        self.semantic_list.scrollToItem(self.semantic_list.item(row))
        issue = self._current_issue()
        if issue is not None:
            self._pending_issue_id = None
        # What _select_issue does besides locating: the alternative and the
        # adjustment typed for the previous issue never carry over.
        self.issue_alternative_button.blockSignals(True)
        self.issue_alternative_button.setChecked(False)
        self.issue_alternative_button.blockSignals(False)
        self.adjust_area.hide()
        self._render_issue(issue)
        self._update_tracks()

    def _jump_segment(self, step: int) -> None:
        """Alt+Up / Alt+Down: the caret to the start of the previous or next
        segment in the same editor; the other editor follows by scroll sync."""
        if not self._input_ready():
            return
        pairs = self._current_pairs()
        if not pairs:
            self.status_label.setText(strings.MANUSCRIPT_NO_SEGMENTS)
            return
        side = self._last_side
        offset = self._caret_offset(side)
        index = self._pair_index_at(pairs, side, offset)
        here = getattr(pairs[index], side)
        # Alt+Up inside a segment goes to its own start first, as a text editor does.
        target = index if step < 0 and offset > here.core_start else index + step
        if not 0 <= target < len(pairs):
            self.status_label.setText(strings.MANUSCRIPT_SEGMENT_FIRST if step < 0 else strings.MANUSCRIPT_SEGMENT_LAST)
            return
        editor = self._editor(side)
        editor.set_raw_cursor_offset(getattr(pairs[target], side).core_start)
        editor.ensureCursorVisible()
        self._caret_side = side
        self._caret_timer.stop()
        self._follow_caret()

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
        findings = self._report["findings"] if self._report is not None else []
        problems = [i for i, finding in enumerate(findings)
                    if finding["verdict"] in ("confirmed_conflict", "needs_review")]
        if not problems:
            self.status_label.setText(strings.MANUSCRIPT_NO_TERM_PROBLEMS)
            return
        self._show_track(TRACK_TERMS)
        current = self.current_finding_index()
        if step > 0:
            row = next((i for i in problems if i > current), problems[0])
        else:
            row = next((i for i in reversed(problems) if i < current), problems[-1])
        self._reveal_finding(row)
        located = self.status_label.text()
        self.status_label.setText(strings.MANUSCRIPT_TERM_PROBLEM_AT.format(
            current=problems.index(row) + 1, count=len(problems)) + " · " + located)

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
        if self.inspector.isHidden():
            self._toggle_inspector()
        self._show_track(index)

    def show_llm_not_configured_hint(self, message: str | None = None) -> None:
        """Show a gentle banner guiding direct-mode local-only users to configure an API key."""
        actions = (
            ((strings.ACTION_OPEN_LLM_SETTINGS, self._on_open_settings),)
            if callable(self._on_open_settings)
            else ()
        )
        self.llm_hint_banner.show_message(
            message or strings.DIRECT_LLM_MISSING_KEY_BANNER,
            "warn",
            actions=actions,
        )

    def clear_llm_hint_banner(self) -> None:
        if hasattr(self, "llm_hint_banner") and self.llm_hint_banner.is_showing():
            self.llm_hint_banner.clear()

    def status_summary(self) -> dict:
        """What the status bar shows about the open manuscript."""
        payload = self._payload
        pairs = self._cached_pairs()
        if pairs is None:
            # Pairing waits for a pause like the segment track's count does.
            self._derived_timer.start()
        current = None
        if pairs:
            current = self._pair_index_at(pairs, self._caret_side, self._caret_offset(self._caret_side)) + 1
        basis = self._term_basis
        live_dictionary = self._live_review_dictionary
        dictionary = (
            dict(live_dictionary)
            if isinstance(live_dictionary, dict)
            else dict(basis["dictionary"])
            if isinstance(basis, dict) and isinstance(basis.get("dictionary"), dict)
            else None
        )
        return {
            "source_chars": self._char_counts()[0],
            "target_chars": self._char_counts()[1],
            "segments": None if pairs is None else len(pairs),
            "current_segment": current,
            "dictionary": dictionary,
        }

    @staticmethod
    def _non_ws_count(text: str) -> int:
        return sum(len(word) for word in text.split())

    def _update_char_count_for_edit(
        self,
        side: str,
        old_text: str,
        new_text: str,
        edit: tuple[int, int, int] | None,
    ) -> None:
        if edit is None:
            return
        cached = self._side_char_counts.get(side)
        if cached is None or cached[0] is not old_text:
            return
        start, old_end, added = edit
        if not (0 <= start <= old_end <= len(old_text) and start + added <= len(new_text)):
            return
        delta = self._non_ws_count(new_text[start:start + added]) - self._non_ws_count(old_text[start:old_end])
        self._side_char_counts[side] = (new_text, cached[1] + delta)

    def _char_counts(self) -> tuple[int, int]:
        """Non-whitespace scalar counts of both sides.

        Each side is cached independently by string object identity and updated
        in O(|edit|) on keystrokes via the exact splice delta; any full text
        replacement falls back to ``str.split`` on that side only.
        """
        counts = []
        for side in ("source", "target"):
            text = self._payload[side]
            cached = self._side_char_counts.get(side)
            if cached is not None and cached[0] is text:
                counts.append(cached[1])
            else:
                count = self._non_ws_count(text)
                self._side_char_counts[side] = (text, count)
                counts.append(count)
        return counts[0], counts[1]

    # -- semantic review: derived state --------------------------------------
    def _decisions(self) -> list[dict]:
        """The semantic decisions stored in the manuscript (controller state)."""
        return self._controller.decisions()

    def _issue_state(self, issue: sessions.LiveIssue) -> str:
        return self._controller.issue_state(issue)

    def _cached_pairs(self) -> list | None:
        """The pairing of the current text if already computed; never computes."""
        return self._controller.cached_pairs()

    def _refresh_derived(self) -> None:
        self._derived_timer.stop()  # this is that refresh, however it was reached
        self._current_pairs()
        self._records()
        # An edit cleared the list; what is still current comes straight back.
        if self._report is None and self._review_state in ("none", "history", "stale", "saved", "current"):
            self._show_segment_term_report()
        if self.track_stack.currentIndex() == TRACK_SEGMENTS:
            self._refresh_segments()
        self._render_mismatch_prompt()
        self._render_structure()
        # After an edit the terms refresh is due too and ends in this same scan:
        # run that one now rather than scan twice.
        if self._my_terms_timer.isActive():
            self._refresh_my_terms()
        else:
            self._refresh_consistency_lqa()
        self._refresh_subtitle_qa()
        self._update_tracks()
        self._render_semantic_progress()
        self.workbenchStatusChanged.emit()

    def _current_pairs(self) -> list:
        """The segmentation-v1 pairing of the current text (controller state)."""
        return self._controller.current_pairs()

    def _segment_key(self, pair) -> tuple:
        """A pair's identity: where its cores are and what they say. Identical
        paragraphs at different places are different segments."""
        return self._controller.segment_key(pair)

    def _long_now(self) -> bool:
        """Whether the manuscript is reviewed per segment (controller state)."""
        return self._controller.long_now()

    def _put_parts(self, parts: sr.Parts) -> None:
        """Hold ``parts`` in the payload, in place; not an undo step of its own."""
        self._controller.put_parts(parts)

    def _records(self) -> list | None:
        """The long-mode records, one per pair of ``_current_pairs()``, or None
        in document mode. The controller normalizes them whenever the text,
        inputs, pairing, basis or parts changed; normalizing is not an edit, and
        an unchanged file stays unchanged."""
        return self._controller.records()

    def _term_state(self, record: dict) -> str:
        return self._record_views.get(record, self._payload, self._term_basis,
                                      self._controller.review_features()).state

    def _has_results(self) -> bool:
        return bool(self._session.results) or any(r["status"] != "pending" for r in self._payload.get("segments") or ())

    def _segment_status(self, pair) -> str:
        if pair.status != STATUS_READY:
            if pair.status in _TRANSLATION_PENDING_STATES and self._translating():
                # The target is still being written: this pair's verdict says
                # nothing yet, and the run ends by pairing it properly.
                return "translating"
            return pair.status
        records = self._records()
        payload = self._payload
        # One status per pair, kept while everything the status was made from is
        # unchanged. The rows are restated on every refresh (a header, a list, a
        # keystroke), and each restatement used to re-walk every segment through
        # the record view and the semantic session.
        #
        # The inputs are held in two halves. Object identity covers what is
        # replaced on a change; value covers what is changed in place. Neither is
        # enough alone: edited results and issue spans mutate inside the same
        # ``Session``, and a freed object's address can come back on a new one, so
        # both sessions carry a version counter that only ever moves.
        refs = (records, self._report, self._term_basis,
                payload["source"], payload["target"], payload.get("alignments"))
        vals = (
            self._review_state,
            self._capabilities,
            payload["direction"],
            tuple(payload.get("review_features") or ()),
            self._document_revision,
            self._session.version,
            self._controller.reviews.segment_failures_version,
            self._controller.reviews.targeted_state_version,
        )
        stored_refs, stored_vals = self._segment_status_refs, self._segment_status_vals
        if (stored_refs is None or stored_vals != vals
                or any(a is not b for a, b in zip(stored_refs, refs))):
            self._segment_status_cache = {}
            self._segment_status_refs = refs
            self._segment_status_vals = vals
        cached = self._segment_status_cache.get(pair.index)
        if cached is not None and cached[0] == pair:
            return cached[1]
        if records is None:
            if self._review_state == "current" and self._report is not None:
                term = "current"
            elif self._review_state == "stale":
                term = "stale"
            elif self._review_state == "error":
                term = "failed"
            else:
                term = "pending"
        else:
            term = self._term_state(records[pair.index])
        failure = self._segment_failures.get(self._segment_key(pair))
        status = self._controller.segment_review_status(pair, term, failure)
        self._segment_status_cache[pair.index] = (pair, status)
        return status

    def _progress(self) -> tuple[int, int] | None:
        pairs = self._cached_pairs()
        if pairs is None:
            self._derived_timer.start()
            return None
        ready = [pair for pair in pairs if pair.status == STATUS_READY]
        done = sum(1 for pair in ready if self._segment_status(pair) == "reviewed")
        return done, len(ready)

    def _semantic_available(self) -> bool:
        return self._controller.semantic_available()

    def _semantic_running(self) -> bool:
        return self._controller.semantic_running()

    def _translating(self) -> bool:
        return self._controller.translating()

    def _busy(self) -> bool:
        return self._review_state == "reviewing" or self._semantic_running() or self._translating()

    # -- semantic review: rendering ------------------------------------------
    def _issue_row_text(self, issue: sessions.LiveIssue) -> str:
        record = issue.issue
        return strings.MANUSCRIPT_ISSUE_ITEM.format(
            state=strings.MANUSCRIPT_ISSUE_STATE[self._issue_state(issue)],
            category=strings.MANUSCRIPT_CATEGORY.get(record["category"], record["category"]),
            source=record["source_excerpt"] or strings.MANUSCRIPT_ISSUE_NO_SIDE,
            target=record["target_excerpt"] or strings.MANUSCRIPT_ISSUE_NO_SIDE)

    @property
    def hide_handled(self) -> bool:
        return not self.handled_toggle.isChecked()

    @hide_handled.setter
    def hide_handled(self, value: bool) -> None:
        self.handled_toggle.setChecked(not bool(value))

    def _refresh_semantic(self) -> None:
        """Keep the issue rows in step. The list widget is rebuilt only when the
        rows themselves change; otherwise only changed row texts are updated,
        and not at all while the semantic track is hidden."""
        if self._refreshing_lists:
            return
        current = self._current_issue()
        listed, covered = self._layer2_rows()
        open_low = self.low_toggle.isChecked()
        hide_handled = self.hide_handled
        handled = [
            issue for issue in listed
            if self._issue_state(issue) not in sessions.UNHANDLED
        ]
        active_pool = (
            [issue for issue in listed if self._issue_state(issue) in sessions.UNHANDLED]
            if hide_handled else listed
        )
        low = [issue for issue in active_pool if issue.issue.get("confidence") == "low"]
        # High and medium first; low-confidence issues are folded at the end
        # of the list until the owner opens them.
        rows = sorted([issue for issue in active_pool if open_low or issue.issue.get("confidence") != "low"],
                      key=lambda issue: (
            1 if issue.issue.get("confidence") == "low" else 0,
            0 if self._issue_state(issue) in sessions.UNHANDLED else 1,
            issue.segment_index,
            (issue.source_span or issue.target_span or {"start": 0})["start"]))
        self._covered_count, self._low_rows, self._handled_rows, self._layer2_listed = covered, low, handled, listed
        self.l2_covered.setText(strings.MANUSCRIPT_L2_COVERED.format(count=covered))
        self.l2_covered.setVisible(bool(covered))
        self.low_toggle.setText((strings.MANUSCRIPT_L2_LOW_HIDE if open_low else strings.MANUSCRIPT_L2_LOW_SHOW)
                                .format(count=len(low)))
        self.low_toggle.setIcon(icon("chevron-down" if open_low else "chevron-right"))
        self.low_toggle.setVisible(bool(low))
        self.l2_note.setVisible(bool(low) and not open_low)
        show_handled = not hide_handled
        self.handled_toggle.setText(
            (strings.MANUSCRIPT_L2_HANDLED_HIDE if show_handled else strings.MANUSCRIPT_L2_HANDLED_SHOW)
            .format(count=len(handled))
        )
        self.handled_toggle.setIcon(icon("chevron-down" if show_handled else "chevron-right"))
        self.handled_toggle.setVisible(bool(handled))
        same = len(rows) == len(self._issue_rows) and all(a is b for a, b in zip(rows, self._issue_rows))
        visible = self.track_stack.currentIndex() == TRACK_SEMANTIC
        self._refreshing_lists = True
        try:
            if not same:
                self._issue_rows = rows
                self._row_texts = [self._issue_row_text(issue) for issue in rows]
                model_rows = []
                for issue, text in zip(rows, self._row_texts):
                    state = self._issue_state(issue)
                    model_rows.append(
                        ReviewRow(
                            text=text,
                            state=review_states.for_issue(state),
                            state_label=strings.MANUSCRIPT_ISSUE_STATE[state],
                        )
                    )
                self.semantic_list.set_rows(model_rows)
                self.semantic_list.setCurrentRow(rows.index(current) if current in rows else -1)
                self._rows_dirty = False
            elif not visible:
                self._rows_dirty = True
            else:
                for row, issue in enumerate(rows):
                    text = self._issue_row_text(issue)
                    if text != self._row_texts[row]:
                        self._row_texts[row] = text
                        state = self._issue_state(issue)
                        self.semantic_list.update_row(
                            row,
                            ReviewRow(
                                text=text,
                                state=review_states.for_issue(state),
                                state_label=strings.MANUSCRIPT_ISSUE_STATE[state],
                            ),
                        )
                self._rows_dirty = False
        finally:
            self._refreshing_lists = False
        self._select_pending_issue()
        self.semantic_list.setVisible(bool(rows))
        self._render_issue(self._current_issue())
        self._render_semantic_progress()
        self._render_layer_overview()
        self._semantic_refresh_seq += 1

    def _layer2_rows(self) -> tuple[list[sessions.LiveIssue], int]:
        """The semantic issues Layer 2 lists, and how many it leaves out because
        a Layer 1 finding of the same segment already describes the same break
        (ADR 0022 "Layer 1 wins an overlap"). Only an unhandled issue is left
        out; decisions and the saved manuscript are untouched."""
        issues = self._session.issues()
        if not issues or not self._controller.structure.results:
            return list(issues), 0
        pairs = self._cached_pairs()
        views = self._controller.structure_views(pairs) if pairs is not None else self._l1_views
        pairs = pairs if pairs is not None else self._controller.pairs
        return _project_layer2_rows(
            issues,
            self._issue_state,
            pairs,
            views,
            bool(self._controller.structure.results),
        )

    @staticmethod
    def _issue_pair(issue: sessions.LiveIssue, pairs: list) -> int | None:
        """The current pair whose core holds the issue (its source span, else its target span)."""
        span, side = (issue.source_span, "source") if issue.source_span is not None else (issue.target_span, "target")
        if span is None:
            return None
        for pair in pairs:
            region = getattr(pair, side)
            if region.core_start <= span["start"] and span["end"] <= region.core_end:
                return pair.index
        return None

    def _low_toggled(self, _open: bool) -> None:
        self._refresh_semantic()
        self._update_tracks()

    def _handled_toggled(self, _open: bool) -> None:
        self._refresh_semantic()
        self._update_tracks()

    def _render_semantic_progress(self) -> None:
        if self._semantic_state == "error" and not self._semantic_running():
            self._show_status(self._semantic_detail, "danger")
            return
        semantic = self._semantic_available()
        if self._capabilities is not None and not semantic and not self._has_results():
            # The usual state: a short manuscript reviewed for terms only. Its
            # result is the term report; an empty semantic card would be noise.
            self.semantic_progress.setText(strings.MANUSCRIPT_SEMANTIC_UNAVAILABLE)
            self._hide_status()
            return
        if self._semantic_state == "none" and not self._has_results() and not self._semantic_running():
            self.semantic_progress.setText(strings.MANUSCRIPT_SEMANTIC_NOT_RUN)
            self._hide_status()
            return
        progress = self._progress()
        if progress is None:
            return  # refreshed shortly by the derived-state timer
        done, total = progress
        pending = sum(1 for issue in self._session.issues() if self._issue_state(issue) in sessions.UNHANDLED)
        pending = max(0, pending - self._covered_count)  # Layer 1 shows those
        tone, bar = "neutral", None
        if self._semantic_running():
            # Name the segment actually in flight, numbered as in the segment
            # list; the count of segments already reviewed is separate.
            checking = self._session.pending
            pairs = self._cached_pairs() or ()
            text = (strings.MANUSCRIPT_SEMANTIC_RUNNING.format(index=checking.index + 1, count=len(pairs),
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
            text = (strings.MANUSCRIPT_SEMANTIC_PROGRESS.format(done=done, total=total, pending=pending) if semantic
                    else strings.MANUSCRIPT_SEGMENTS_PROGRESS.format(done=done, total=total))
            statuses = [self._segment_status(pair) for pair in self._cached_pairs() or ()]
            failed = sum(1 for status in statuses if status in ("failed", "not_reviewed"))
            if failed:
                text += "\n" + strings.MANUSCRIPT_SEMANTIC_FAILED_SEGMENTS.format(count=failed)
                tone = "warn"
            if "saved" in statuses:
                text += "\n" + strings.MANUSCRIPT_SEGMENTS_SAVED.format(count=statuses.count("saved"))
            elif "stale" in statuses:
                text += "\n" + strings.MANUSCRIPT_SEGMENTS_RECHECK.format(count=statuses.count("stale"))
            finished = len(sr.parts_of(self._payload).progress["completed"])
            if finished:
                text += "\n" + strings.MANUSCRIPT_SEGMENTS_FINISHED.format(count=finished)
            if semantic and not self._session.issues() and done:
                text += "\n" + strings.MANUSCRIPT_SEMANTIC_NONE
        self._show_status(text, tone, bar)

    def _show_status(self, text: str, tone: str, bar: tuple[int, int] | None = None) -> None:
        """One status card for the run: text, a colour for its kind, and the
        segment count as a bar while the run is going or waiting to go on.
        Neutral and done look alike on purpose: no issues is not a pass."""
        self.semantic_progress.setText(text)
        if self.review_status.isHidden():
            self.review_status.show()
        if self.review_status.property("tone") != tone:
            self.review_status.setProperty("tone", tone)
            self.review_status.style().unpolish(self.review_status)
            self.review_status.style().polish(self.review_status)
        show_bar = bar is not None and bar[1] > 0
        if show_bar:
            self.review_progress.setMaximum(bar[1])
            self.review_progress.setValue(bar[0])
        if self.review_progress.isVisibleTo(self.review_status) != show_bar:
            self.review_progress.setVisible(show_bar)

    def _hide_status(self) -> None:
        if not self.review_status.isHidden():
            self.review_status.hide()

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
            self.inspector_hint.hide()
            self.inspector_connect_button.hide()
            return
        configured = self._api_client.is_configured
        ready = getattr(self, "_connection_ready", configured)
        if ready:
            hint, action = strings.MANUSCRIPT_HINT_START, None
        elif isinstance(self._api_client, DirectClient):
            hint, action = self._dictionary_hint()
        else:
            hint, action = strings.MANUSCRIPT_HINT_UNCONFIGURED, strings.SETUP_CARD_CONNECT_BUTTON
        self.inspector_hint.setText(hint)
        self.inspector_hint.show()
        self.inspector_connect_button.setText(action or "")
        self.inspector_connect_button.setVisible(bool(action))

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
        row = self.semantic_list.currentRow()
        return self._issue_rows[row] if 0 <= row < len(self._issue_rows) else None

    def _selected_option(self, issue: sessions.LiveIssue) -> tuple[str, str] | None:
        """(replacement, term_effect) of the suggestion or its chosen alternative."""
        return self._controller.selected_option(issue, self.issue_alternative_button.isChecked())

    def _render_issue(self, issue: sessions.LiveIssue | None) -> None:
        widgets = (self.issue_confidence, self.issue_excerpts, self.issue_rationale, self.issue_suggestion,
                   self.issue_term_effect, self.issue_repair_preview, self.issue_notice)
        if issue is None:
            if self._issue_rows:
                self.issue_title.setText(strings.MANUSCRIPT_SEMANTIC_PROMPT)
            elif self._handled_rows:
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
        state = self._issue_state(issue)
        self.issue_title.setText(strings.MANUSCRIPT_CATEGORY.get(record["category"], record["category"]))
        self.issue_state.setText(strings.MANUSCRIPT_ISSUE_STATE[state])
        self.issue_state.setProperty("reviewState", review_states.for_issue(state))
        self.issue_state.style().unpolish(self.issue_state)
        self.issue_state.style().polish(self.issue_state)
        self.issue_state.show()
        self.issue_confidence.setText(strings.MANUSCRIPT_CONFIDENCE.get(record["confidence"], record["confidence"]))
        self.issue_excerpts.setText(f'{record["source_excerpt"] or strings.MANUSCRIPT_ISSUE_NO_SIDE}\n'
                                    f'→ {record["target_excerpt"] or strings.MANUSCRIPT_ISSUE_NO_SIDE}')
        self.issue_rationale.setText(strings.MANUSCRIPT_ISSUE_RATIONALE.format(rationale=record["rationale"]))
        suggestion = record["suggestion"]
        alternatives = record["alternatives"]
        self.issue_alternative_button.blockSignals(True)
        if suggestion is None or not alternatives:
            self.issue_alternative_button.setChecked(False)
        self.issue_alternative_button.blockSignals(False)
        option = self._selected_option(issue)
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
        notices = []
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
        preview = self._controller.repair_preview_for(issue, alternative=alt_checked)
        preview_error = self._controller.repair_preview_error_for(issue, alternative=alt_checked)
        if preview is not None:
            self.issue_repair_preview.setText(tr.format_repair_preview(preview))
        elif preview_error is not None:
            self.issue_repair_preview.setText(strings.MANUSCRIPT_REPAIR_PREVIEW_FAILED.format(reason=preview_error))
        else:
            self.issue_repair_preview.clear()
        for widget in widgets:
            widget.setVisible(bool(widget.text()))
        self.issue_alternative_button.setVisible(bool(alternatives) and suggestion is not None)
        for button in (self.accept_button, self.adjust_button, self.ignore_button, self.semantic_promote_button):
            button.show()
        # suggestion_withheld leaves only adjust and ignore (plan §2.3).
        self.accept_button.setVisible(suggestion is not None)
        self.repair_preview_button.setVisible(
            suggestion is not None and self._controller.targeted_repair_available()
        )
        self.adjust_area.setVisible(self.adjust_area.isVisible() and self._can_adjust(issue))
        self._update_semantic_actions()

    def _can_accept(self, issue: sessions.LiveIssue | None) -> bool:
        return self._controller.can_accept(issue, alternative=self.issue_alternative_button.isChecked())

    def _can_adjust(self, issue: sessions.LiveIssue | None) -> bool:
        return self._controller.can_adjust(issue)

    def _update_semantic_actions(self) -> None:
        issue = self._current_issue()
        composing = self.source_edit._ime_active or self.target_edit._ime_active
        free = not composing and not self._translating()
        self.accept_button.setEnabled(free and self._can_accept(issue))
        self.repair_preview_button.setEnabled(
            free
            and self._controller.targeted_repair_available()
            and issue is not None
            and issue.issue["suggestion"] is not None
            and self._controller.basis_holds(issue)
            and not self._controller.repair_preview_running()
        )
        self.adjust_button.setEnabled(free and self._can_adjust(issue))
        # A decision already made here stays as history; it is not decided again.
        self.ignore_button.setEnabled(free and self._controller.can_ignore(issue))
        self.adjust_apply_button.setEnabled(free and self._can_adjust(issue))
        self.semantic_promote_button.setEnabled(not composing and issue is not None)
        self.semantic_list.setEnabled(not composing)

    def _preview_current_repair(self) -> None:
        if not self._input_ready():
            return
        issue = self._current_issue()
        if issue is None:
            return
        if self._controller.start_repair_preview(issue, alternative=self.issue_alternative_button.isChecked()):
            self.status_label.setText(strings.MANUSCRIPT_REPAIR_PREVIEW_RUNNING)
            self._update_semantic_actions()

    def _alternative_toggled(self, _checked: bool) -> None:
        self._controller.cancel_repair_preview()
        self._render_issue(self._current_issue())

    def _select_issue(self, _row: int) -> None:
        if self._refreshing_lists:
            return
        self._controller.cancel_repair_preview()
        issue = self._current_issue()
        if issue is not None:
            self._pending_issue_id = None  # the owner chose; do not override
        self.issue_alternative_button.blockSignals(True)
        self.issue_alternative_button.setChecked(False)
        self.issue_alternative_button.blockSignals(False)
        self.adjust_area.hide()
        self._render_issue(issue)
        self._update_tracks()
        if issue is None:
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
        if not self._input_ready() or not self._issue_rows:
            return
        self._show_track(TRACK_SEMANTIC)
        count = len(self._issue_rows)
        start = self.semantic_list.currentRow()
        for offset in range(1, count + 1):
            row = (start + step * offset) % count if start >= 0 else (offset - 1 if step > 0 else count - offset)
            if self._issue_state(self._issue_rows[row]) in sessions.UNHANDLED:
                self.semantic_list.setCurrentRow(row)
                return
        self.status_label.setText(strings.MANUSCRIPT_ALL_HANDLED)

    def _advance_after_decision(self, handled: sessions.LiveIssue) -> None:
        rows = self._issue_rows
        if handled in rows:
            index = rows.index(handled)
            for row in list(range(index + 1, len(rows))) + list(range(0, index)):
                if self._issue_state(rows[row]) in sessions.UNHANDLED:
                    self.semantic_list.setCurrentRow(row)
                    return
        else:
            handled_pos = (
                1 if handled.issue.get("confidence") == "low" else 0,
                handled.segment_index,
                (handled.source_span or handled.target_span or {"start": 0})["start"],
            )
            unhandled_rows = [
                (
                    row,
                    (
                        1 if issue.issue.get("confidence") == "low" else 0,
                        issue.segment_index,
                        (issue.source_span or issue.target_span or {"start": 0})["start"],
                    ),
                )
                for row, issue in enumerate(rows)
                if self._issue_state(issue) in sessions.UNHANDLED
            ]
            if unhandled_rows:
                next_row = next((row for row, pos in unhandled_rows if pos >= handled_pos), unhandled_rows[0][0])
                self.semantic_list.setCurrentRow(next_row)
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
        if self.adjust_area.isVisible() and self.adjust_edit.hasFocus():
            self._apply_adjustment()
            return
        if not self._input_ready():
            return
        issue = self._current_issue()
        if issue is None or not self.accept_button.isEnabled():
            return
        outcome = self._controller.accept_issue(
            issue, alternative=self.issue_alternative_button.isChecked(),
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
        if issue is None or not self.adjust_button.isEnabled():
            return
        option = self._selected_option(issue)
        self.adjust_edit.setPlainText(option[0] if option is not None else issue.edit_span()["text"])
        self.adjust_area.show()
        self.adjust_edit.setFocus()
        self.adjust_edit.selectAll()

    def _apply_adjustment(self) -> None:
        if not self._input_ready():
            return
        issue = self._current_issue()
        if issue is None:
            return
        outcome = self._controller.adjust_issue(issue, self.adjust_edit.toPlainText(),
                                                can_display=self.target_edit.can_display)
        if self._commit(outcome, editors=True):
            self.adjust_area.hide()
            self.status_label.setText(strings.MANUSCRIPT_ADJUSTED)
            self._advance_after_decision(issue)
            return
        self._decision_refused(outcome)

    def _ignore_current(self) -> None:
        if not self._input_ready():
            return
        issue = self._current_issue()
        if issue is None or not self.ignore_button.isEnabled():
            return
        outcome = self._controller.ignore_issue(issue)
        if self._commit(outcome, editors=True):
            self.status_label.setText(strings.MANUSCRIPT_IGNORED)
            self._advance_after_decision(issue)
            return
        self._decision_refused(outcome)

    # -- segments --------------------------------------------------------------
    def _refresh_segments(self) -> None:
        if self._refreshing_lists:
            return
        pairs = self._current_pairs()
        records = self._records()
        pending_row = self._pending_segment_row
        self._pending_segment_row = None
        if pending_row is not None:
            row = pending_row
        else:
            row = self.segment_list.currentRow()
            if row < 0 and self._segment_cursor is not None:
                row = self._segment_cursor  # restored from progress.current on open
        self._refreshing_lists = True
        try:
            self._segment_rows, self._segment_rows_from = list(pairs), pairs
            seg_rows = []
            for pair in pairs:
                target_info = self._controller.target_info_for(pair)
                status = self._segment_status(pair)
                seg_rows.append(
                    ReviewRow(
                        text=strings.MANUSCRIPT_SEGMENT_ITEM.format(
                            number=pair.index + 1,
                            status=self._segment_row_status(pair, records, status),
                            source=pair.source.core_end - pair.source.core_start,
                            target=pair.target.core_end - pair.target.core_start,
                        ),
                        state=review_states.for_segment(status),
                        state_label=strings.MANUSCRIPT_SEGMENT_STATUS[status],
                        tooltip=tr.format_target_reasons(target_info) if target_info is not None else "",
                    )
                )
            self.segment_list.set_rows(seg_rows)
            self.segment_list.setCurrentRow(row if row < len(pairs) else -1)
        finally:
            self._refreshing_lists = False
        pair = self._current_segment()
        if pending_row is not None and pair is not None and pair.index != self._segment_cursor:
            # A row clicked while the list still held the old text: now that
            # it lists this text, the row is the selected segment.
            self._segment_cursor = pair.index
            self._select_cores(pair)
        self._render_segment(pair)

    def _segment_row_status(self, pair, records: list | None, state: str) -> str:
        """The row's state, its finished mark and its choices, in words."""
        status = strings.MANUSCRIPT_SEGMENT_STATUS[state]
        if pair.hard_cut:
            status += strings.MANUSCRIPT_SEGMENT_HARD_CUT
        target_info = self._controller.target_info_for(pair)
        if target_info is not None:
            status += strings.MANUSCRIPT_SEGMENT_TARGET_MARK.format(priority=target_info.priority)
        elif self._controller.segment_target_skipped(pair):
            status += strings.MANUSCRIPT_SEGMENT_TARGET_CLEAN
        if records is not None:
            record = records[pair.index]
            if pair.index in sr.parts_of(self._payload).progress["completed"]:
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
        pairs = self._cached_pairs()
        if pairs is None or pairs is not self._segment_rows_from:
            return None
        row = self.segment_list.currentRow()
        return self._segment_rows[row] if 0 <= row < len(self._segment_rows) else None

    def _render_segment(self, pair) -> None:
        records = self._records() if pair is not None else None
        record = records[pair.index] if records is not None and pair.index < len(records) else None
        if pair is None:
            self.segment_hint.clear()
            self.translate_segment_button.hide()
        else:
            status = self._segment_status(pair)
            hints = []
            if status in strings.MANUSCRIPT_SEGMENT_HINT:
                hints.append(strings.MANUSCRIPT_SEGMENT_HINT[status])
            if pair.hard_cut:
                hints.append(strings.MANUSCRIPT_SEGMENT_HINT["hard_cut"])
            hints.extend(self._segment_notes.get(self._segment_key(pair), []))
            if record is not None and status != "reviewed" and pair.index in sr.parts_of(self._payload).progress["completed"]:
                hints.append(strings.MANUSCRIPT_SEGMENT_HINT["finished_recheck"])
            if record is not None and record["result"] is not None and record["result"]["truncated"]:
                hints.append(strings.MANUSCRIPT_SEGMENT_TERMS_TRUNCATED.format(
                    number=pair.index + 1, count=len(record["result"]["findings"])))
            self.segment_hint.setText("\n".join(hints))
            can_retranslate = (
                pair.status == STATUS_READY
                and not pair.hard_cut
                and 0 < pair.source.core_end - pair.source.core_start <= SEGMENT_LIMIT
            )
            self.translate_segment_button.setVisible(pair.status == STATUS_UNTRANSLATED or can_retranslate)
            self.translate_segment_button.setEnabled(self._translate_ready())
        finished = record is not None and pair.index in sr.parts_of(self._payload).progress["completed"]
        self.finish_button.setText(strings.MANUSCRIPT_SEGMENT_UNFINISH if finished else strings.MANUSCRIPT_SEGMENT_FINISH)
        long = self._long_now()
        self.finish_button.setVisible(long)
        self.next_pending_button.setVisible(long)
        self._render_segment_choices(pair.index if record is not None else None)
        self._update_segment_actions()
        self._render_translate_offer()
        # The memory lists what is confirmed for this segment, so it follows the
        # same event as the segment details. A read of a local file: cheap, and
        # nothing is written.
        self._refresh_tm_panel()

    def _render_segment_choices(self, index: int | None) -> None:
        """The segment's choices, then history choices that can come back to it.

        SPEC "Segment choice": in a pending record (no result) every choice
        waits for the segment's check, which realigns it (Runtime step 7), even
        one still confirmed after an edit of the translation alone; the Web
        shows them all as waiting. Only an unconfirmed choice of a record with a
        result needs reconfirmation."""
        rows: list[tuple] = []
        choice_model_rows: list[ReviewRow] = []
        if index is not None:
            record = self._payload["segments"][index]
            pending = record["status"] == "pending"
            for choice in record["choices"]:
                rows.append(("choice", choice))
                template = (strings.MANUSCRIPT_SEGMENT_CHOICE_WAITING if pending
                            else strings.MANUSCRIPT_SEGMENT_CHOICE_ITEM if choice["confirmed"]
                            else strings.MANUSCRIPT_SEGMENT_CHOICE_UNCONFIRMED)
                choice_model_rows.append(
                    ReviewRow(text=template.format(text=choice["source_span"]["text"],
                                                   choice=self._describe_choice(choice)))
                )
            history = sr.parts_of(self._payload).history
            for position, target in sr.restorable(self._payload):
                if target == index:
                    entry = history[position]
                    rows.append(("history", position))
                    choice_model_rows.append(
                        ReviewRow(text=strings.MANUSCRIPT_SEGMENT_CHOICE_HISTORY.format(
                            text=entry["source_span"]["text"], choice=self._describe_choice(entry)))
                    )
        self.segment_choices.set_rows(choice_model_rows)
        self._segment_choice_rows = rows
        self.segment_choices.setVisible(bool(rows))
        self.segment_choice_action.setVisible(bool(rows))
        self.segment_choice_remove.setVisible(bool(rows))

    def _selected_segment_choice(self) -> tuple | None:
        row = self.segment_choices.currentRow()
        return self._segment_choice_rows[row] if 0 <= row < len(self._segment_choice_rows) else None

    def _reconfirmable(self, index: int, choice: dict) -> bool:
        """An unconfirmed choice can be confirmed again only against a checked
        result that still reports its occurrence and, for an official pair,
        its candidate (SPEC "Runtime" step 7)."""
        return self._controller.reconfirmable(index, choice)

    def _update_segment_actions(self) -> None:
        pair = self._current_segment()
        # Typing never waits for the pairing: until it is current, nothing is enabled.
        records = (self._records() if pair is not None and self._long_now() and self._cached_pairs() is not None
                   else None)
        composing = self.source_edit._ime_active or self.target_edit._ime_active
        free = not composing and not self._translating()
        status = records[pair.index]["status"] if records is not None and pair.index < len(records) else "pending"
        self.finish_button.setEnabled(free and status in ("done", "stale"))
        self.next_pending_button.setEnabled(not composing)
        self._update_segment_choice_actions()

    def _update_segment_choice_actions(self, _row: int = -1) -> None:
        composing = self.source_edit._ime_active or self.target_edit._ime_active
        selected = self._selected_segment_choice()
        pair = self._current_segment()
        primary = False
        if selected is not None and pair is not None and not composing:
            primary = selected[0] == "history" or self._reconfirmable(pair.index, selected[1])
        self.segment_choice_action.setText(strings.MANUSCRIPT_SEGMENT_CHOICE_RESTORE if selected is not None
                                           and selected[0] == "history" else strings.MANUSCRIPT_TERM_CHOICE_RECONFIRM)
        self.segment_choice_action.setEnabled(primary and not self._translating())
        self.segment_choice_remove.setEnabled(selected is not None and selected[0] == "choice" and not composing
                                              and not self._translating())

    def _segment_choice_primary(self) -> None:
        """Confirm an unconfirmed choice again, or bring a history choice back."""
        selected, pair = self._selected_segment_choice(), self._current_segment()
        if selected is None or pair is None or not self._input_ready():
            return
        if selected[0] == "history":
            self._finish_choice(self._controller.restore_choice(selected[1], pair.index),
                                strings.MANUSCRIPT_SEGMENT_CHOICE_RESTORED)
            return
        self._finish_choice(self._controller.confirm_choice(pair.index, selected[1]),
                            strings.MANUSCRIPT_TERM_CHOICE_RECORDED)

    def _segment_choice_removed(self) -> None:
        selected, pair = self._selected_segment_choice(), self._current_segment()
        if selected is None or selected[0] != "choice" or pair is None or not self._input_ready():
            return
        span = selected[1]["source_span"]
        self._apply_parts_edit(self._controller.unchoose_term(pair.index, span["start"], span["end"]),
                               strings.MANUSCRIPT_TERM_CHOICE_REMOVED)

    def _toggle_finished(self) -> None:
        pair = self._current_segment()
        if pair is None or not self._input_ready() or self._records() is None:
            return
        finished = pair.index in sr.parts_of(self._payload).progress["completed"]
        outcome = self._controller.set_finished(pair.index, not finished)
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
        pairs, records = self._segment_rows, self._records()
        start = self.segment_list.currentRow()
        for offset in range(1, len(pairs) + 1):
            row = (start + offset) % len(pairs)
            pair = pairs[row]
            unconfirmed = records is not None and any(not c["confirmed"] for c in records[pair.index]["choices"])
            if self._segment_status(pair) not in ("reviewed", "saved") or unconfirmed:
                self.segment_list.setCurrentRow(row)
                return
        self.status_label.setText(strings.MANUSCRIPT_NO_PENDING_SEGMENT)

    def _select_segment(self, _row: int) -> None:
        if self._refreshing_lists:
            return
        pair = self._current_segment()
        if pair is not None:
            self._pending_segment_row = None
            self._segment_cursor = pair.index
        else:
            self._pending_segment_row = _row if _row >= 0 else None
        self._render_segment(pair)
        self._update_tracks()
        if pair is not None:
            self._select_cores(pair)

    def _select_cores(self, pair) -> None:
        """Select the pair's source and target cores in the editors."""
        source, target = self._payload["source"], self._payload["target"]
        with self.scroll_sync.suspended():
            for editor, text, region in ((self.source_edit, source, pair.source),
                                         (self.target_edit, target, pair.target)):
                if region.core_end > region.core_start:
                    editor.select_raw_span({"start": region.core_start, "end": region.core_end,
                                            "text": text[region.core_start:region.core_end]})
                else:
                    editor.setExtraSelections([])

    def _segments_track_text(self) -> str:
        pairs = self._cached_pairs()
        if pairs is None:
            self._derived_timer.start()
            return strings.MANUSCRIPT_TRACK_SEGMENTS.format(count="").strip()
        return strings.MANUSCRIPT_TRACK_SEGMENTS.format(count=len(pairs))

    def _update_tracks(self) -> None:
        term_total = len(self._report["findings"]) if self._report is not None else 0
        # Issues Layer 1 already shows are not counted again (folded low ones are).
        pending = sum(1 for issue in self._session.issues() if self._issue_state(issue) in sessions.UNHANDLED)
        pending = max(0, pending - self._covered_count)
        for button, text in (
            (self.terms_track_button, strings.MANUSCRIPT_TRACK_TERMS.format(count=term_total)),
            (self.semantic_track_button, strings.MANUSCRIPT_TRACK_SEMANTIC.format(count=pending)),
            (self.segments_track_button, self._segments_track_text()),
        ):
            button.setText(text)
            button.setAccessibleName(text)
        self.segments_track_button.setToolTip(strings.MANUSCRIPT_SEGMENTS_NOTE)
        # Semantic review is an experimental server option, off by default.
        # Without it the track would only ever be empty; it appears once the
        # server offers it, or when the manuscript already carries its data.
        offered = self._capabilities is not None and bool(
            {semantic.CAPABILITY_SEMANTIC_REVIEW, semantic.CAPABILITY_TRANSLATION_CONTEXT} & self._capabilities)
        if self.precedents_check.isVisibleTo(self.more_details) != offered:
            self.precedents_check.setVisible(offered)
        show_semantic = self._semantic_available() or bool(self._issue_rows) or bool(self._decisions())
        if self.semantic_track_button.isVisibleTo(self) != show_semantic:
            self.semantic_track_button.setVisible(show_semantic)
        if not show_semantic and self.track_stack.currentIndex() == TRACK_SEMANTIC:
            self._show_track(TRACK_TERMS)
            return
        track = self.track_stack.currentIndex()
        if track == TRACK_SEMANTIC:
            current, total = self.semantic_list.currentRow(), len(self._issue_rows)
        elif track == TRACK_SEGMENTS:
            current, total = self.segment_list.currentRow(), len(self._segment_rows)
        else:
            current, total = self.current_finding_index(), term_total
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
        return self._payload != self._saved_payload

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        compact = event.size().width() < 900
        # Short workspaces need the available height for both editing areas.
        # On a narrow but tall workspace, stacking still offers wider lines.
        stacked = compact and event.size().height() >= 560
        orientation = Qt.Orientation.Vertical if stacked else Qt.Orientation.Horizontal
        if self.editor_splitter.orientation() != orientation:
            self.editor_splitter.setOrientation(orientation)
        if compact != self._compact:
            self._compact = compact
            # On a small workspace make room for the manuscript. The action
            # remains available so the inspector can be opened deliberately.
            self.inspector.setVisible(False if compact else self._inspector_requested)
            self.inspector_button.setText("" if compact else strings.MANUSCRIPT_RESOURCES)
            self._update_inspector_button()
            if not self.inspector.isHidden():
                self._flush_deferred_inspector_refresh()

    def _toggle_inspector(self) -> None:
        self.set_inspector_visible(self.inspector.isHidden())

    def set_inspector_visible(self, visible: bool) -> None:
        self._inspector_requested = visible
        self.inspector.setVisible(self._inspector_requested)
        if self._inspector_requested:
            self.work_splitter.setSizes([max(1, self.width() - 300), 300])
            self._flush_deferred_inspector_refresh()
        self._update_inspector_button()

    def _flush_deferred_inspector_refresh(self) -> None:
        """Compute deferred inspector-only cards once the sidebar becomes visible."""
        if not hasattr(self, "inspector") or self.inspector.isHidden():
            return
        if self._structure_dirty:
            if self._cached_pairs() is None:
                self._current_pairs()
            self._render_structure()
        if self._consistency_lqa_dirty:
            self._refresh_consistency_lqa()

    def _update_inspector_button(self) -> None:
        showing = not self.inspector.isHidden()
        description = strings.MANUSCRIPT_INSPECTOR_HIDE if showing else strings.MANUSCRIPT_INSPECTOR_SHOW
        self.inspector_button.setIcon(icon("panel-right-close" if showing else "panel-right-open"))
        self.inspector_button.setIconSize(QSize(18, 18))
        self.inspector_button.setToolTip(description)
        self.inspector_button.setAccessibleName(description)

    def _target_span_reliable(self, span: object) -> bool:
        if not isinstance(span, dict):
            return False
        start, end, value = span.get("start"), span.get("end"), span.get("text")
        raw = self.target_edit.raw_text()
        return (type(start) is int and type(end) is int and isinstance(value, str)
                and 0 <= start < end <= len(raw) and raw[start:end] == value
                and start in self.target_edit._bounds and end in self.target_edit._bounds)

    # -- finding & group identity helpers ---------------------------------------

    def _finding_row_id_at(self, index: int) -> Hashable | None:
        if 0 <= index < len(self._finding_row_ids):
            return self._finding_row_ids[index]
        return None

    def _finding_index_for_row_id(self, row_id: Hashable | None) -> int:
        if row_id is None:
            return -1
        return self._finding_index_by_id.get(row_id, -1)

    def _finding_index_for_proxy_row(self, proxy_row: int) -> int:
        row = self.findings.row_at_proxy(proxy_row)
        if row is None:
            return -1
        # By stable row id first: the row payload carries no position, so a
        # finding inserted or removed ahead of this one does not rewrite every
        # row after it (which made one add/remove touch ~100% of the list).
        if row.row_id is not None:
            resolved = self._finding_index_by_id.get(row.row_id, -1)
            if resolved >= 0:
                return resolved
        if isinstance(row.user_data, int):
            return row.user_data
        src_row = self.findings.source_row_for_proxy(proxy_row)
        return src_row if self._report is not None and 0 <= src_row < len(self._report["findings"]) else -1

    def _proxy_row_for_finding_index(self, index: int) -> int:
        row_id = self._finding_row_id_at(index)
        if row_id is not None:
            return self.findings.proxy_row_for_id(row_id)
        if self._report is not None and 0 <= index < len(self._report["findings"]):
            return self.findings.proxy_row_for_source(index)
        return -1

    def current_finding_index(self) -> int:
        """Business finding index of the currently selected findings row, or -1."""
        return self._finding_index_for_proxy_row(self.findings.currentRow())

    def select_finding_index(self, index: int) -> bool:
        """Select the findings row for business finding ``index`` (or clear when < 0)."""
        if index < 0:
            self.findings.setCurrentRow(-1)
            return False
        proxy_row = self._proxy_row_for_finding_index(index)
        if proxy_row < 0:
            self.findings.setCurrentRow(-1)
            return False
        self.findings.setCurrentRow(proxy_row)
        return True

    def is_finding_visible(self, index: int) -> bool:
        """Whether business finding ``index`` is currently visible in the findings view."""
        if self._report is None or not 0 <= index < len(self._report["findings"]):
            return False
        return self._proxy_row_for_finding_index(index) >= 0

    def _on_finding_row_changed(self, proxy_row: int) -> None:
        self._select_finding(self._finding_index_for_proxy_row(proxy_row))

    def _build_finding_row_ids(
        self,
        findings: Sequence[Mapping[str, Any]],
        refs: Sequence[tuple[int, int, int]] | None,
        records: Sequence[Mapping[str, Any]] | None,
    ) -> list[tuple[Any, ...]]:
        """Build stable finding row IDs independent of whole-document offsets or ``finding['id']``."""
        ids: list[tuple[Any, ...]] = []
        if refs is not None:
            source = self._payload["source"]
            seg_identities: dict[int, tuple[str, int]] = {}
            hash_ordinals: dict[str, int] = {}
            for rec_idx, record in enumerate(records or ()):
                s_hash = record.get("source_hash")
                if not isinstance(s_hash, str) or not s_hash:
                    s_start = record.get("source_start", 0)
                    s_end = record.get("source_end", 0)
                    s_hash = sr.content_hash(source[s_start:s_end])
                ordinal = hash_ordinals.get(s_hash, 0)
                hash_ordinals[s_hash] = ordinal + 1
                seg_identities[rec_idx] = (s_hash, ordinal)
            seen_seg_keys: dict[tuple[Any, ...], int] = {}
            for idx, finding in enumerate(findings):
                if idx < len(refs):
                    rec_idx, core_start, core_end = refs[idx]
                    seg_id = seg_identities.get(rec_idx)
                    if seg_id is not None:
                        base: tuple[Any, ...] = ("segment", seg_id[0], seg_id[1], core_start, core_end)
                    else:
                        base = ("segment_ref", rec_idx, core_start, core_end)
                else:
                    span = finding.get("source_span") or {}
                    base = ("segment_fallback", span.get("start"), span.get("end"))
                dup = seen_seg_keys.get(base, 0)
                seen_seg_keys[base] = dup + 1
                ids.append((*base, dup))
            return ids

        seen_doc_spans: dict[tuple[int | None, int | None], int] = {}
        for finding in findings:
            span = finding.get("source_span") or {}
            start = span.get("start") if isinstance(span, Mapping) else None
            end = span.get("end") if isinstance(span, Mapping) else None
            key = (start if isinstance(start, int) else None, end if isinstance(end, int) else None)
            dup = seen_doc_spans.get(key, 0)
            seen_doc_spans[key] = dup + 1
            ids.append(("doc", key[0], key[1], dup))
        return ids

    @staticmethod
    def _group_identity(group: Mapping[str, Any], seen: dict[tuple[Any, ...], int]) -> tuple[Any, ...]:
        """Stable group identity independent of filter, status, counts, or sort order."""
        surface = str(group.get("surface") or "")
        cand_ids = tuple(sorted({
            c["candidate_id"]
            for c in (group.get("candidates") or ())
            if isinstance(c, Mapping) and isinstance(c.get("candidate_id"), str)
        }))
        base: tuple[Any, ...] = ("group", surface, cand_ids)
        ordinal = seen.get(base, 0)
        seen[base] = ordinal + 1
        return base if ordinal == 0 else (*base, ordinal)

    @staticmethod
    def _group_occ_identity(
        group_id: Hashable,
        finding_id: Hashable,
        seen: dict[tuple[Hashable, Hashable], int],
    ) -> tuple[Any, ...]:
        key = (group_id, finding_id)
        ordinal = seen.get(key, 0)
        seen[key] = ordinal + 1
        return ("group_occ", group_id, finding_id) if ordinal == 0 else ("group_occ", group_id, finding_id, ordinal)

    def _finding_index_for_group_row(self, row: ReviewRow | None) -> int:
        if row is None or row.user_data is None:
            return -1
        if isinstance(row.row_id, tuple) and len(row.row_id) >= 3 and row.row_id[0] == "group_occ":
            resolved = self._finding_index_for_row_id(row.row_id[2])
            if resolved >= 0:
                return resolved
        return row.user_data if isinstance(row.user_data, int) else -1

    def _effective_term_view(self) -> str:
        if self._term_view_override is not None:
            return self._term_view_override
        return "grouped" if self._long_now() else "order"

    def _update_term_list_visibility(self) -> None:
        total = len(self._report["findings"]) if self._report is not None else 0
        self.term_toolbar.setVisible(total > 0)
        if total == 0:
            self.findings.hide()
            self.term_groups.hide()
            return
        mode = self._effective_term_view()
        group_has = any(
            self._finding_index_for_group_row(self.term_groups.row_at_proxy(r)) >= 0
            for r in range(self.term_groups.count())
        )
        order_has = self.findings.count() > 0
        show_groups = mode == "grouped" and group_has
        show_order = mode == "order" and order_has
        # Asked of the widgets, not of a field that mirrors them: a report cleared
        # and reloaded between two calls would leave a mirror saying the list was
        # already visible, and its rows would never be measured.
        was_groups = not self.term_groups.isHidden()
        was_order = not self.findings.isHidden()
        self.term_groups.setVisible(show_groups)
        self.findings.setVisible(show_order)
        # Re-laying out a list re-measures its rows through the delegate. This runs
        # on every finding render, so only a list that just appeared is laid out.
        if show_groups and not was_groups:
            self.term_groups.scheduleDelayedItemsLayout()
        elif show_order and not was_order:
            self.findings.scheduleDelayedItemsLayout()

    def _on_term_view_changed(self, _index: int = -1) -> None:
        if self._syncing_term_selection:
            return
        data = self.term_view_combo.currentData()
        if data in ("grouped", "order"):
            self._term_view_override = data
        self._refresh_term_lists(quiet=False, preferred_index=self.current_finding_index())

    def _on_term_filter_changed(self, _index: int = -1) -> None:
        if self._syncing_term_selection:
            return
        data = self.term_filter_combo.currentData()
        if isinstance(data, str):
            self._term_filter = data
        self._refresh_term_lists(quiet=False, preferred_index=self.current_finding_index())

    def _on_group_item_clicked(self, item) -> None:
        if self._syncing_term_selection or not self._input_ready():
            return
        if item.data(Qt.ItemDataRole.UserRole) is None:
            first_row_id = item.data(AUX_ROLE)
            if first_row_id is not None:
                self.term_groups.select_row_id(first_row_id)

    def _on_group_row_changed(self, group_row: int) -> None:
        if self._syncing_term_selection:
            return
        row = self.term_groups.row_at_proxy(group_row)
        finding_index = self._finding_index_for_group_row(row)
        if finding_index < 0:
            return
        self._syncing_term_selection = True
        try:
            if self.current_finding_index() != finding_index:
                if not self.select_finding_index(finding_index):
                    self._select_finding(finding_index)
            else:
                self._select_finding(finding_index)
        finally:
            self._syncing_term_selection = False

    def _sync_group_row_to_finding(self, finding_index: int) -> None:
        target_row = -1
        finding_id = self._finding_row_id_at(finding_index)
        if finding_id is not None:
            occ_row_id = self._group_row_id_by_finding.get(finding_id)
            if occ_row_id is not None:
                target_row = self.term_groups.proxy_row_for_id(occ_row_id)
        if target_row < 0 and finding_index >= 0:
            for r in range(self.term_groups.count()):
                if self._finding_index_for_group_row(self.term_groups.row_at_proxy(r)) == finding_index:
                    target_row = r
                    break
        self.term_groups.blockSignals(True)
        self.term_groups.setCurrentRow(target_row)
        self.term_groups.blockSignals(False)

    def _render_finding(self, index: int) -> None:
        report = self._report
        finding = report["findings"][index] if report is not None and 0 <= index < len(report["findings"]) else None
        total = len(report["findings"]) if report is not None else 0
        self.finding_count.setText(strings.MANUSCRIPT_FINDING_COUNT.format(
            current=index + 1 if finding is not None else 0, total=total))
        self._update_term_list_visibility()
        self._render_inspector_hint()
        self._render_choice(index if finding is not None else -1)
        if finding is None:
            if not self.findings.isHidden() or not self.term_groups.isHidden():
                prompt = strings.MANUSCRIPT_FINDING_PROMPT
            elif total and self._term_filter == "unhandled":
                hidden = sum("confirmed" in keys for keys in self._finding_group_status)
                prompt = (strings.MANUSCRIPT_TERM_FILTER_UNHANDLED_EMPTY.format(count=hidden)
                          if hidden else strings.MANUSCRIPT_TERM_FILTER_EMPTY)
            elif total:
                prompt = strings.MANUSCRIPT_TERM_FILTER_EMPTY
            elif report is not None:
                prompt = strings.MANUSCRIPT_NO_FINDINGS
            else:
                prompt = self.report_label.text()
            self.finding_title.setText(prompt)
            for label in (
                self.finding_verdict, self.finding_pair, self.finding_reason,
                self.finding_rule, self.finding_positions, self.candidates_label,
            ):
                label.clear()
            self.finding_verdict.hide()
            self.finding_pair.hide()
            self.finding_reason.hide()
            self.lookup_button.hide()
            self.promote_term_button.hide()
            self.manual_edit_label.hide()
            self.replace_toggle.hide()
            self.replace_toggle.setChecked(False)
            self.replacement_area.hide()
            return
        source = finding.get("source_span") or {}
        target = finding.get("target_span")
        verdict = finding["verdict"]
        reason = finding.get("reason") if verdict == "not_evaluated" else None
        self.finding_verdict.show()
        self.finding_title.setTextFormat(Qt.TextFormat.PlainText)
        self.finding_title.setText(source.get("text", ""))
        # A saved result is not this session's verification: the badge names the
        # check this place waits for instead of a verdict nothing has confirmed.
        saved_result = 0 <= index < len(self._finding_saved) and self._finding_saved[index]
        self.finding_verdict.setText(strings.MANUSCRIPT_TERM_GROUP_STATUS_SAVED if saved_result
                                     else sr.localized_verdict_label(verdict, reason))
        recheck = 0 <= index < len(self._finding_recheck) and self._finding_recheck[index]
        self.finding_verdict.setProperty("reviewState", review_states.for_verdict(
            verdict, saved=saved_result, recheck=recheck))
        self.finding_verdict.style().unpolish(self.finding_verdict)
        self.finding_verdict.style().polish(self.finding_verdict)
        self.finding_pair.setText(target["text"] if isinstance(target, dict) and isinstance(target.get("text"), str) else "")
        self.finding_pair.setVisible(bool(self.finding_pair.text()))
        if reason:
            self.finding_reason.setText(sr.localized_not_evaluated_detail(reason) or "")
            self.finding_reason.setVisible(bool(self.finding_reason.text()))
        else:
            self.finding_reason.clear()
            self.finding_reason.hide()
        rule = strings.MANUSCRIPT_RULE_TERM_PAIR if finding["rule_id"] == "review.term_pair" else finding["rule_id"]
        self.finding_rule.setText(strings.MANUSCRIPT_RULE.format(rule=rule))
        positions = []
        for side, span in ((strings.INPUT_LABEL, source), (strings.RESULT_LABEL, target)):
            if isinstance(span, dict) and type(span.get("start")) is int and type(span.get("end")) is int:
                positions.append(strings.MANUSCRIPT_POSITION.format(side=side, start=span["start"] + 1, end=span["end"]))
        self.finding_positions.setText("\n".join(positions))
        pairs = [self._candidate_text(item) for item in finding["candidates"]]
        # Choices stay open on what is shown; the notes say what is not.
        notes = [strings.MANUSCRIPT_CANDIDATES_TRUNCATED] if finding["candidates_truncated"] else []
        ref = self._finding_record(index)
        record = self._payload["segments"][ref[0]] if ref is not None else None
        if record is not None and record["result"] is not None and record["result"]["truncated"]:
            notes.append(strings.MANUSCRIPT_SEGMENT_TERMS_TRUNCATED.format(
                number=ref[0] + 1, count=len(record["result"]["findings"])))
        elif ref is None and report is not None and report.get("truncated"):
            notes.append(strings.MANUSCRIPT_DOCUMENT_TERMS_TRUNCATED.format(
                count=len(report["findings"])))
        self.candidates_label.setTextFormat(Qt.TextFormat.PlainText)
        if pairs or notes:
            self.candidates_label.setText("\n".join([strings.MANUSCRIPT_CANDIDATES, *pairs, *notes]))
            self.candidates_label.show()
        else:
            self.candidates_label.clear()
            self.candidates_label.hide()
        self.lookup_button.setVisible(bool(source.get("text")))
        self.promote_term_button.setVisible(bool(source.get("text")))
        reliable = self._target_span_reliable(target)
        skip_manual_notice = verdict == "not_evaluated" and reason in ("not_a_term", "ordinary_word")
        self.manual_edit_label.setVisible(not reliable and not skip_manual_notice)
        self.replace_toggle.setChecked(False)
        self.replace_toggle.setVisible(reliable and verdict not in ("verified_constraint", "not_evaluated"))
        self.replacement_area.hide()

    @staticmethod
    def _candidate_text(item: dict) -> str:
        categories = {"core_term": strings.CATEGORY_LABEL_CORE_TERM,
                      "resonator": strings.CATEGORY_LABEL_RESONATOR,
                      "weapon": strings.CATEGORY_LABEL_WEAPON,
                      "echo": strings.CATEGORY_LABEL_ECHO,
                      "skill": strings.CATEGORY_LABEL_SKILL,
                      "sonata_effect": strings.CATEGORY_LABEL_SONATA_EFFECT,
                      "location": strings.CATEGORY_LABEL_LOCATION,
                      "item": strings.CATEGORY_LABEL_ITEM,
                      "speaker": strings.CATEGORY_LABEL_SPEAKER}
        return f'{item["zh"]} ↔ {item["en"]} · {categories.get(item["category"], item["category"])}'

    def _describe_choice(self, choice: dict) -> str:
        if choice["choice"] == sr.OFFICIAL_PAIR:
            return strings.MANUSCRIPT_CHOICE_OFFICIAL_SHORT.format(candidate=self._candidate_text(choice["candidate"]))
        return strings.MANUSCRIPT_CHOICE_NOT_TERM

    # -- long manuscripts: term choices ------------------------------------------
    def _finding_record(self, index: int) -> tuple[int, int, int] | None:
        """(record, start, end) of a listed long-manuscript finding."""
        if not 0 <= index < len(self._finding_refs):
            return None
        ref = self._finding_refs[index]
        return ref if ref[0] < len(self._payload.get("segments") or ()) else None

    def _choice_at(self, index: int) -> dict | None:
        ref = self._finding_record(index)
        if ref is None:
            return None
        record = self._payload["segments"][ref[0]]
        return next((c for c in record["choices"]
                     if (c["source_span"]["start"], c["source_span"]["end"]) == ref[1:]), None)

    def _render_choice(self, index: int) -> None:
        """The owner's choice at this finding: an official candidate or not a term."""
        report = self._report
        ref = self._finding_record(index)
        if ref is None or report is None or not report["findings"][index]["candidates"]:
            self.choice_area.hide()
            return
        finding = report["findings"][index]
        choice = self._choice_at(index)
        self.choice_combo.blockSignals(True)
        self.choice_combo.clear()
        for item in finding["candidates"]:
            self.choice_combo.addItem(self._candidate_text(item), item["candidate_id"])
        self.choice_combo.addItem(strings.MANUSCRIPT_CHOICE_NOT_TERM, "")
        selected = 0
        if choice is not None:
            ids = [item["candidate_id"] for item in finding["candidates"]]
            if choice["choice"] == sr.NOT_A_TERM:
                selected = len(ids)
            elif choice["candidate"]["candidate_id"] in ids:
                selected = ids.index(choice["candidate"]["candidate_id"])
        self.choice_combo.setCurrentIndex(selected)
        self.choice_combo.blockSignals(False)
        if self._term_basis is None:
            state = strings.MANUSCRIPT_TERM_CHOICE_WAIT
        elif choice is None:
            state = strings.MANUSCRIPT_TERM_CHOICE_NONE
        elif choice["confirmed"]:
            state = strings.MANUSCRIPT_TERM_CHOICE_CHOSEN.format(choice=self._describe_choice(choice))
        else:
            state = strings.MANUSCRIPT_TERM_CHOICE_UNCONFIRMED.format(choice=self._describe_choice(choice))
        self.choice_state.setText(state)
        self.choice_button.setText(strings.MANUSCRIPT_TERM_CHOICE_RECONFIRM if choice is not None
                                   and not choice["confirmed"] else strings.MANUSCRIPT_TERM_CHOICE_RECORD)
        self.choice_area.show()
        self._update_choice_actions()

    def _update_choice_actions(self) -> None:
        composing = self.source_edit._ime_active or self.target_edit._ime_active
        index = self.current_finding_index()
        # Choices are made against a checked result: not before the session's first check.
        free = not composing and not self._translating() and self._term_basis is not None
        ref = self._finding_record(index)
        self.choice_combo.setEnabled(free and ref is not None)
        self.choice_button.setEnabled(free and ref is not None)
        self.unchoice_button.setEnabled(free and self._choice_at(index) is not None)

    def _apply_parts_edit(self, outcome: CommandOutcome, message: str) -> None:
        """A change of choices, history or finished marks as one undoable edit;
        the editors and their caret are left alone."""
        self._commit(outcome, editors=False)
        self.status_label.setText(message)
        if self._long_now():
            self._show_segment_term_report()
        if self.track_stack.currentIndex() == TRACK_SEGMENTS:
            self._refresh_segments()
        self._update_controls()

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
        candidate_id = self.choice_combo.currentData()
        choice = sr.OFFICIAL_PAIR if candidate_id else sr.NOT_A_TERM
        self._finish_choice(self._controller.choose_term(*ref, choice, candidate_id or None),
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
        return self._controller.document_choice_at(finding)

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
            text += f"\n{self._describe_choice(choice)} · {staged}"
        return text

    def _render_ambiguous(self) -> None:
        """The folded list of ambiguous names, after the judged findings."""
        items = self._ambiguous
        count = len(items)
        expanded = self.ambiguous_toggle.isChecked()
        self.ambiguous_toggle.setText((strings.MANUSCRIPT_AMBIGUOUS_HIDE if expanded
                                       else strings.MANUSCRIPT_AMBIGUOUS_SHOW).format(count=count))
        self.ambiguous_toggle.setIcon(icon("chevron-down" if expanded else "chevron-right"))
        self.ambiguous_toggle.setVisible(bool(count))
        row = self.ambiguous_list.currentRow()
        self.ambiguous_list.blockSignals(True)
        self.ambiguous_list.set_rows([
            ReviewRow(
                text=self._ambiguous_row_text(finding, ref),
                state=review_states.UNEVALUATED,
                state_label=strings.MANUSCRIPT_VERDICT_NOT_EVALUATED,
            )
            for finding, ref in items
        ])
        self.ambiguous_list.setCurrentRow(row if 0 <= row < count else (0 if count else -1))
        self.ambiguous_list.blockSignals(False)
        self.ambiguous_area.setVisible(bool(count) and expanded)
        # As tall as its rows (a usual report has one or two), at most three.
        self.ambiguous_list.fit_height()
        self._render_ambiguous_actions()

    def _current_ambiguous(self) -> tuple[dict, tuple[int, int, int] | None] | None:
        row = self.ambiguous_list.currentRow()
        return self._ambiguous[row] if 0 <= row < len(self._ambiguous) else None

    def _ambiguous_choosable(self, ref: tuple[int, int, int] | None) -> bool:
        composing = self.source_edit._ime_active or self.target_edit._ime_active
        if composing or self._translating():
            return False
        if ref is not None:
            return self._term_basis is not None
        latest = self._controller.latest_trusted()
        return latest is not None and not latest["report"]["truncated"]

    def _render_ambiguous_actions(self) -> None:
        current = self._current_ambiguous()
        self.ambiguous_actions.setVisible(current is not None)
        self.ambiguous_combo.blockSignals(True)
        self.ambiguous_combo.clear()
        if current is None:
            self.ambiguous_combo.blockSignals(False)
            self.ambiguous_state.clear()
            self.ambiguous_state.hide()
            return
        finding, ref = current
        choice = self._ambiguous_choice(finding, ref)
        for candidate in finding["candidates"]:
            self.ambiguous_combo.addItem(self._candidate_text(candidate), candidate["candidate_id"])
        chosen = (choice or {}).get("candidate") or {}
        at = self.ambiguous_combo.findData(chosen.get("candidate_id"))
        self.ambiguous_combo.setCurrentIndex(max(0, at))
        self.ambiguous_combo.blockSignals(False)
        self._update_ambiguous_actions()
        free = self._ambiguous_choosable(ref)
        if not free and (ref is None or self._term_basis is None):
            state = strings.MANUSCRIPT_TERM_CHOICE_WAIT
        elif choice is None:
            state = strings.MANUSCRIPT_AMBIGUOUS_NONE
        else:
            state = strings.MANUSCRIPT_TERM_CHOICE_CHOSEN.format(choice=self._describe_choice(choice))
        self.ambiguous_state.setText(state)
        self.ambiguous_state.show()

    def _update_ambiguous_actions(self) -> None:
        """Only the enabled state; the candidates follow the selection."""
        current = self._current_ambiguous()
        free = current is not None and self._ambiguous_choosable(current[1])
        self.ambiguous_combo.setEnabled(free and self.ambiguous_combo.count() > 0)
        self.ambiguous_adopt_button.setEnabled(free and self.ambiguous_combo.count() > 0)
        self.ambiguous_ignore_button.setEnabled(free)

    def _adopt_ambiguous(self) -> None:
        current = self._current_ambiguous()
        if current is None:
            return
        wanted = self.ambiguous_combo.currentData()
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
        row = self.ambiguous_list.currentRow()
        if ref is not None:
            choice = sr.OFFICIAL_PAIR if candidate is not None else sr.NOT_A_TERM
            self._finish_choice(self._controller.choose_term(
                *ref, choice, candidate["candidate_id"] if candidate is not None else None), message)
        else:
            latest = self._controller.latest_trusted()
            outcome = self._controller.choose_document(finding, candidate, view_state=self._editor_state())
            if outcome.reason == REASON_FULL:
                self.status_label.setText(strings.MANUSCRIPT_TERM_CHOICE_FAILED)
                return
            if not outcome.committed or latest is None:
                return
            self._commit(outcome, editors=False)
            # The text is what the report was made for: it stays listed, and
            # the staged choice goes out with the next check.
            self._show_term_report(latest["report"], state="current", refs=None)
            self.status_label.setText(message)
        if 0 <= row < self.ambiguous_list.count():
            self.ambiguous_list.setCurrentRow(row)

    def _unchoose_term(self) -> None:
        if not self._input_ready():
            return
        index = self.current_finding_index()
        ref = self._finding_record(index)
        if ref is None or self._choice_at(index) is None:
            return
        self._apply_parts_edit(self._controller.unchoose_term(*ref), strings.MANUSCRIPT_TERM_CHOICE_REMOVED)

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
        translate_primary = _blank(self._payload["target"]) or self._translate_state in ("paused", "failed")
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

    def _update_controls(self) -> None:
        self._sync_translation()
        self._sync_primary_cta()
        busy = self._busy()
        composing = self.source_edit._ime_active or self.target_edit._ime_active
        # Long manuscripts are reviewed per segmentation-v1 pair, so any
        # non-empty pair of sides can start a review.
        valid = all(len(value) > 0 for value in (self._payload["source"], self._payload["target"]))
        self.review_button.setEnabled(bool(self._api_client.is_configured and valid and not busy and not composing))
        self.review_button.setVisible(not busy)
        progress = self._progress() if self._has_results() else None
        partial = self._semantic_state in ("paused", "quota") or bool(progress and progress[0] < progress[1])
        self.review_button.setText(strings.MANUSCRIPT_REVIEW_CONTINUE if partial else strings.MANUSCRIPT_REVIEW)
        self.cancel_button.setEnabled(busy)
        self.cancel_button.setVisible(busy)
        self.cancel_button.setText(strings.MANUSCRIPT_REVIEW_PAUSE if self._semantic_running() or self._translating()
                                   else strings.CANCEL_BUTTON)
        self.translate_button.setEnabled(self._translate_ready() or (
            isinstance(self._api_client, DirectClient) and not self._api_client.is_configured
            and not busy and not composing and not _blank(self._payload["source"])
        ))
        self.translate_segment_button.setEnabled(self._translate_ready())
        if hasattr(self, "retrieval_bar"):
            self.retrieval_bar.set_busy(busy)
        if hasattr(self, "knowledge_panel") and self.knowledge_panel._task is None:
            self.knowledge_panel._sync_controls()
        self._render_translate_offer()
        if self._controller.edits.ownership is not self._asked_of or busy:
            self._missing_timer.start()
            if busy:
                self.missing_banner.clear()
        self.auto_align_button.setEnabled(self._payload["alignments"] is not None)
        self.findings.setEnabled(not composing)
        self.term_groups.setEnabled(not composing)
        self.term_view_combo.setEnabled(not composing)
        self.term_filter_combo.setEnabled(not composing)
        self.jump_mismatch_button.setEnabled(not composing)
        self._render_mismatch_prompt()
        self.lookup_button.setEnabled(not composing)
        self.inspect_button.setEnabled(not composing)
        self.promote_term_button.setEnabled(not composing)
        self.promote_editor_button.setEnabled(not composing)
        self.replace_toggle.setEnabled(not composing)
        if hasattr(self, "find_bar") and self.find_bar.isVisible() and not self._suppress_find_refresh:
            self._update_find_controls()
        index = self.current_finding_index()
        has_target = (self._report is not None and 0 <= index < len(self._report["findings"])
                      and self._target_span_reliable(self._report["findings"][index].get("target_span")))
        self.replace_button.setEnabled(bool(has_target and self.replacement_edit.text() and not composing))
        self.undo_button.setEnabled(self._controller.can_undo() and not composing)
        self.redo_button.setEnabled(self._controller.can_redo() and not composing)
        self.remove_choice_button.setEnabled(0 <= self.conflict_list.currentRow() < len(self._conflict_indexes))
        self.resolve_conflicts_save_button.setEnabled(not composing and not self._busy())
        self.export_prose_button.setEnabled(not composing)
        self.entity_profiles_button.setText(
            strings.ENTITY_PROFILES_EDIT.format(count=len(self._payload.get("entity_profiles") or ())))
        self.entity_profiles_button.setEnabled(not composing and not self._translating())
        self._update_choice_actions()
        self._update_segment_actions()
        self.l1_run_button.setEnabled(bool(
            self._l1_sendable
            and not composing and not self._translating()
            and not self._controller.structure_running() and not self._controller.structure_known_unavailable()))
        self._update_ambiguous_actions()
        source_language, target_language = (("EN", "ZH") if self._payload["direction"] == "zh" else ("ZH", "EN"))
        self.source_header_label.setText(f"{strings.INPUT_LABEL} · {source_language}")
        if self.preview.isHidden():
            self.target_header_label.setText(f"{strings.RESULT_LABEL} · {target_language}")
        self.limit_label.setVisible(any(len(self._payload[key]) > _DOCUMENT_REVIEW_LIMIT for key in ("source", "target")))
        self.document_label.set_full_text(self.document_title + (" *" if self.document_dirty else ""))
        state = (self._path, self.document_dirty, self._document_revision, self._payload["direction"])
        if state != self._document_state:
            self._document_state = state
            self.documentChanged.emit()
        choices, history = len(self._payload["choices"]), len(self._payload["history"])
        self.history_label.setVisible(bool(choices or history))
        self.history_label.setText(strings.MANUSCRIPT_SAVED_DETAILS.format(choices=choices, history=history))
        self._render_review_state()
        self._update_tracks()
        self._update_semantic_actions()
        self._render_semantic_progress()
        self._sync_review_changed_button()
        self._schedule_recovery_save()

    def _render_review_state(self) -> None:
        labels = {
            "none": strings.MANUSCRIPT_NO_REPORT,
            "history": strings.MANUSCRIPT_HISTORY,
            "reviewing": strings.MANUSCRIPT_REVIEWING,
            "stale": strings.MANUSCRIPT_REPORT_STALE,
            "stopped": strings.MANUSCRIPT_REVIEW_STOPPED,
            "cancelled": strings.STATUS_CANCELLED_NOTE,
            "error": self._review_detail,
        }
        tooltip = strings.MANUSCRIPT_REPORT_NOTE
        if self._review_state == "saved" and self._report is not None:
            label = strings.MANUSCRIPT_SAVED_REPORT.format(count=len(self._report["findings"]))
        elif self._review_state == "current" and self._report is not None:
            report = self._report
            scope = report.get("scope") if isinstance(report, Mapping) else None
            checked_segments = int(scope.get("checked_segments", 0)) if isinstance(scope, Mapping) else 0
            total_segments = int(scope.get("total_segments", 0)) if isinstance(scope, Mapping) else 0
            if total_segments > 0 and 0 <= checked_segments < total_segments:
                label = strings.MANUSCRIPT_SCOPED_REPORT.format(
                    checked=checked_segments,
                    total=total_segments,
                    count=len(report["findings"]),
                    not_evaluated=report["coverage"]["not_evaluated"],
                )
                tooltip = strings.MANUSCRIPT_SCOPED_REPORT_NOTE.format(
                    checked=checked_segments,
                    total=total_segments,
                )
            else:
                label = strings.MANUSCRIPT_CURRENT_REPORT.format(
                    count=len(report["findings"]),
                    not_evaluated=report["coverage"]["not_evaluated"],
                )
            if report["truncated"] or any(f["candidates_truncated"] for f in report["findings"]):
                label += strings.MANUSCRIPT_REPORT_TRUNCATED
            if any(self._finding_recheck):
                label += strings.MANUSCRIPT_REPORT_RECHECK.format(count=sum(self._finding_recheck))
        else:
            label = labels.get(self._review_state, strings.MANUSCRIPT_NO_REPORT)
        self.report_label.setText(label)
        self.report_label.setToolTip(tooltip)
        self.request_id_label.setText(strings.REQUEST_ID_LABEL.format(request_id=self._request_id or strings.REQUEST_ID_PLACEHOLDER))

    def _set_review_state(self, state: str, *, detail: str = "", request_id: str | None = None) -> None:
        self._controller.set_review_state(state, detail=detail, request_id=request_id)

    def _draft_snapshot(self) -> dict:
        """The undoable draft of the document (the controller's)."""
        return self._controller.draft_snapshot()

    def _editor_state(self) -> dict:
        return {"side": self._last_side, "source": self.source_edit.view_state(),
                "target": self.target_edit.view_state()}

    def _restore_editor_state(self, state: dict) -> None:
        editor = self.source_edit if state["side"] == "source" else self.target_edit
        editor.setFocus(Qt.FocusReason.OtherFocusReason)
        with self.scroll_sync.suspended():
            for side, widget in (("source", self.source_edit), ("target", self.target_edit)):
                widget.restore_view_state(state[side])

    def _commit(self, outcome: CommandOutcome, *, editors: bool) -> bool:
        """The host's side of a committed command: the editors, then the refresh.

        ``editors`` is False when the command's caller already put the text
        into the editors (``apply_target_write``, typing, a parts-only edit),
        which is what ``editors_already_updated`` used to say.
        """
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
                self.preview.write_through(lambda: self._set_payload(self._payload, keep_view=True))
        elif not self.preview.isHidden():
            self.preview.display(None)
        self._after_edit(edit)

    def _after_edit(self, outcome: EditOutcome) -> None:
        """What a committed edit means for the workbench, in the order it means it.

        The results and the records have already moved with the edit (the
        controller), so this only says so: the direction's results are gone,
        the listed report is stale, the rows and the buttons follow.
        """
        self._hide_tm_promote_bar()
        self._consistency_feedback = ""
        self._last_applied_review_segments = ()
        self._last_applied_revision = None
        self._last_applied_doc_token = None
        if hasattr(self, "consistency_card"):
            self.consistency_card.invalidate_actions()
            self._active_consistency_preview = self.consistency_card._active_preview
            self.consistency_card.set_review_changed_action(0, enabled=False, on_click=None)
        srt_draft = (
            self._workspace.structured is not None
            and self._workspace.structured.kind == "srt"
        )
        if srt_draft and hasattr(self, "subtitle_qa_card"):
            self._subtitle_qa_report = None
            self.subtitle_qa_card.invalidate()
        if outcome.semantic_cleared:
            self.status_label.setText(strings.MANUSCRIPT_SEMANTIC_DIRECTION_CHANGED)
        if outcome.review_inputs_changed:
            self._invalidate_report(update_controls=False)
        notice = self._alignment_notice_text(outcome)
        if notice:
            self.status_label.setText(notice)
        if self._conflict_mode:
            self._refresh_conflicts()
        # Layer 1 results follow the text: an edited segment's result goes at once.
        # Rendering that card refreshes Layer 2 itself when it may have changed
        # what Layer 1 covers, so the rows are built once per edit, not twice:
        # a second rebuild of the same rows costs a sort and a full row compare
        # and changes nothing.
        refreshes = self._semantic_refresh_seq
        self._render_structure()
        if self._semantic_refresh_seq == refreshes:
            self._refresh_semantic()
        if self.track_stack.currentIndex() == TRACK_SEGMENTS or srt_draft:
            self._derived_timer.start()
        self._update_controls()
        if hasattr(self, "find_bar") and self.find_bar.isVisible() and not self._suppress_find_refresh:
            self._refresh_find_matches(preserve_current=True)
        # The status bar's counts follow on the next pause, not every keystroke.
        self._caret_timer.start()
        self._my_terms_timer.start()
        self._tm_timer.start()
        # An earlier reuse count described text this edit just replaced.
        self._tm_fill_plan = []
        self._render_prompt_references()

    def _alignment_notice_text(self, outcome: EditOutcome) -> str:
        """What an edit did to the explicit alignments, in the workbench's words.

        Only the entries an edit crossed or whose source it deleted are
        invalidated; an entry whose translation it deleted keeps its source
        anchor so the segment can be translated again. Undo restores both.
        """
        parts = []
        if outcome.alignment_notice == NOTICE_ALL:
            parts.append(strings.MANUSCRIPT_ALIGNMENTS_CLEARED)
        elif outcome.alignment_notice == NOTICE_PARTIAL:
            parts.append(strings.MANUSCRIPT_ALIGNMENTS_PARTIAL.format(invalidated=outcome.invalidated,
                                                                      kept=outcome.kept))
        if outcome.emptied_targets:
            parts.append(strings.MANUSCRIPT_ALIGNMENTS_TARGET_EMPTIED.format(count=outcome.emptied_targets))
        if not parts:
            return ""
        recheck = self._records_with_input_change(self._payload["alignments"])
        if recheck:
            parts.append(strings.MANUSCRIPT_TERM_RECHECK_COUNT.format(count=recheck))
        return "".join(parts)

    def _apply_edit(self, value: dict, *, editors_already_updated: bool = False, edits: list | None = None,
                    exempt: sessions.LiveIssue | None = None, remap: AlignmentRemap | None = None,
                    alignment_reset: bool = False, preserve_origin: bool = False) -> None:
        editor_state = self._editor_state()
        if editors_already_updated:
            for side, *_range in edits or []:
                editor = self.source_edit if side == "source" else self.target_edit
                if editor.last_edit_view is not None:
                    editor_state[side] = editor.last_edit_view
        outcome = self._controller.apply_edit(value, view_state=editor_state, edits=edits, exempt=exempt,
                                              remap=remap, alignment_reset=alignment_reset,
                                              preserve_origin=preserve_origin)
        self._finish(outcome, editors=not editors_already_updated)
        # No baseline recapture here: this path is shared with the person's
        # own replacements (find/replace), whose edits must stay visible as
        # the change a later confirmation compares. Machine/external writers
        # recapture their own segments explicitly after landing.

    def _apply_endpoint_state(self) -> None:
        self._render_inspector_hint()
        self._update_controls()

    def _on_composition_changed(self) -> None:
        composing = self.source_edit._ime_active or self.target_edit._ime_active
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

    def _input_ready(self) -> bool:
        if self.source_edit._ime_active or self.target_edit._ime_active:
            self.status_label.setText(strings.MANUSCRIPT_FINISH_INPUT)
            return False
        return True

    def _cancel_pending(self) -> None:
        """Drop the document review in flight; its answer is no longer wanted."""
        self._controller.cancel_pending()

    def cancel_background_work(self, *, clear_recovery_draft: bool = False) -> None:
        """Stop every request this view started (window close)."""
        self._clear_transient_views()
        self._missing_timer.blockSignals(True)  # a run stopped here still refreshes the controls, which start it again
        self._recovery_timer.stop()
        if clear_recovery_draft:
            self._clear_recovery_draft()
        self._release_offer()
        self._cancel_pending()
        self._stop_semantic()
        self._stop_translation()
        self._cancel_official_collision_work()
        # A Layer 1 check or repair preview in flight would otherwise answer into a closed view.
        self._controller.cancel_structure_check()
        self._controller.cancel_repair_preview()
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
        payload = _copy_payload(state.payload)
        if not self.source_edit.can_display(payload["source"]) or not self.target_edit.can_display(payload["target"]):
            self.status_label.setText(strings.MANUSCRIPT_UNSUPPORTED_TEXT)
            return
        offered = self._offer is not None and self._offer.state is state
        if offered and not self.confirm_discard():
            return
        self.recovery_banner.clear()
        read = (None if state.translation_state is None
                else decode(state.translation_state, payload["source"], payload["target"]))
        if read is not None and state.alignments is not None:
            payload["alignments"] = state.alignments
        self._replace_document(payload, (payload.get("progress") or {}).get("current"), read)
        self._controller.reset_known_texts(payload)
        self._controller.restore_invalidations(state.alignment_invalidations)
        structured, v6_notice = self._adopt_v6_state(payload, stated=read is not None)
        self._workspace.mark_recovered(state.source_path, structured)
        self._records()
        self._refresh_subtitle_qa()
        self._set_review_state("history" if payload["history"] else "none")
        self._show_segment_term_report()
        unreadable = state.translation_state is not None and read is None
        self.status_label.setText((v6_notice or strings.RECOVERY_RESTORED_STATUS)
                                  + (strings.MANUSCRIPT_STATE_UNREADABLE if unreadable else ""))
        self._update_controls()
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
        self._clear_recovery_draft()  # what this window had has just been given up
        self._recovery_path, self._draft_lock = offer.path, offer.lock
        self._save_recovery_snapshot()

    def _discard_recovery_draft(self) -> None:
        if self._offer is not None:
            self._offer.discard()
            self._offer = None
        self._offer_recovery_draft(again=True)

    def _hold_draft(self) -> bool:
        """Lock this window's draft. Nothing is written without the lock: another
        window would take the draft for one left behind."""
        if self._draft_lock is None:
            self._draft_lock = claim_draft(self._recovery_path)
        return self._draft_lock is not None

    def _draft_missed(self) -> None:
        self._draft_misses += 1
        if self._draft_misses == _DRAFT_MISSES_TOLD:
            self.status_label.setText(strings.RECOVERY_SAVE_FAILED)
        self._recovery_timer.start()  # try again without waiting for another edit

    def _draft_settled(self) -> None:
        """The draft is held again, or none is needed."""
        self._draft_misses = 0
        if self.status_label.text() == strings.RECOVERY_SAVE_FAILED:
            self.status_label.setText("")

    def _clear_recovery_draft(self) -> None:
        if self._recovery_path is not None:
            self._drafts.cancel()
            remove_draft(self._recovery_path)
        if self._draft_lock is not None:
            self._draft_lock.unlock()
            self._draft_lock = None
        self._draft_settled()

    def _schedule_recovery_save(self) -> None:
        if self._recovery_path is None:
            return
        if self.document_dirty and self._has_recovery_content(self._payload):
            self._recovery_timer.start()
        elif not self.document_dirty:
            self._recovery_timer.stop()
            self._clear_recovery_draft()

    def _save_recovery_snapshot(self) -> bool:
        """Whether a write of the draft was handed to the writer."""
        if self._recovery_path is None:
            return False
        self._recovery_timer.stop()
        if self.document_dirty and self._has_recovery_content(self._payload):
            if not self._hold_draft():
                self._draft_missed()
                return False
            self._draft_settled()
            # Take what may change while this thread goes on; the writer encodes,
            # serializes and syncs. The ownership document is never altered.
            low = self._controller.translator.alignments_for_file(stateless=True)
            try:
                snapshot = prepare_recovery_snapshot({**self._payload, "alignments": low},
                                                     self._controller.semantic_texts)
            except WorkfileError:
                return False
            write = partial(
                save_recovery, self._recovery_path, snapshot, source_path=self._path,
                alignment_invalidations=copy.deepcopy(list(self._controller.alignment_invalidations)),
                alignments=copy.deepcopy(self._payload["alignments"]))
            edits = self._controller.edits
            ownership, inferred, protecting = edits.ownership, edits.inferred, self._protecting()

            def write_draft() -> None:
                state = encode(ownership, inferred)
                protection, state = listed_protection(
                    paragraph_protection_of(ownership, protecting),
                    state, snapshot["source"], snapshot["target"],
                )
                if protection and len(protection) <= MAX_PROTECTED_PARAGRAPHS:
                    snapshot["paragraph_protection"] = protection
                else:
                    snapshot.pop("paragraph_protection", None)
                write(translation_state=state)

            self._drafts.submit(write_draft)
            return True
        return False

    def _invalidate_report(self, *, update_controls: bool = True) -> None:
        previous = self._review_state
        self._cancel_pending()
        current_index = self.current_finding_index()
        self._quiet_row_id = self._finding_row_id_at(current_index)
        self._quiet_fallback_index = current_index
        self._quiet_ref = self._finding_record(current_index)
        self._report = None
        self._finding_refs, self._finding_recheck, self._finding_saved = [], [], []
        self._finding_row_ids, self._finding_index_by_id = [], {}
        self._term_groups_data, self._finding_group_status = [], []
        self._group_row_id_by_finding = {}
        self._ambiguous = []
        self._render_ambiguous()
        # Hold on to nothing of the report that just went away.
        self._segment_status_cache = {}
        self._segment_status_refs = None
        self._segment_status_vals = None
        self.findings.clear()
        self.term_groups.clear()
        self.term_toolbar.hide()
        self.term_groups.hide()
        if previous in ("current", "stale", "saved"):
            state = "stale"
        elif previous == "reviewing":
            state = "stopped"
        else:
            state = "history" if self._payload["history"] else "none"
        self._set_review_state(state)
        self.source_edit.setExtraSelections([])
        self.target_edit.setExtraSelections([])
        if update_controls:
            self._update_controls()

    def set_api_client(self, api_client) -> None:
        """Replace the active client across controller, runners and knowledge panel."""
        self._api_client = api_client
        self._update_controls()

    def _clear_transient_views(self):
        self._missing_timer.stop()
        self._asked_of = None
        self.missing_banner.clear()
        release()
        self.preview.display(None)
        if self.context_dialog is not None:
            self.context_dialog.reject()

    def reset_for_endpoint_change(self) -> None:
        self._clear_transient_views()
        self.clear_llm_hint_banner()
        self._invalidate_report()
        self._stop_translation()
        self._clear_semantic()
        self._capabilities = None
        self._clear_prompt_references()
        if hasattr(self, "knowledge_panel"):
            self.knowledge_panel.reset_for_endpoint_change()
        self._controller.provenance.reset_for_endpoint_change()
        # Another service: its dictionary generation and every answer cached
        # against it are void, and an in-flight check must not land here.
        self._official_collision_revision = None
        self._reset_official_collision_state(clear_cache=True, clear_extra=True)
        # Another service: its basis is unknown until its first check.
        self._reset_term_session(self._segment_cursor)
        if isinstance(self._api_client, DirectClient):
            self.status_label.setText(strings.MANUSCRIPT_LOCAL_RECHECK if self._payload["target"] else "")
        else:
            self.status_label.setText(strings.MANUSCRIPT_ENDPOINT_CHANGED)
        self._update_controls()

    def _reset_term_session(self, cursor: int | None) -> None:
        """A new document or service: no term basis yet, so nothing saved is current."""
        self._controller.reset_term_session()
        self._segment_cursor = cursor if isinstance(cursor, int) else None
        self._pending_segment_row = None
        self.segment_list.setCurrentRow(-1)
        self._render_structure()

    def _on_edit(self, *_args, edit: tuple | None = None) -> None:
        if self._updating:
            return
        self.preview.display(None)
        before = self._draft_snapshot()
        direction = self.direction_combo.currentData()
        if direction != before["direction"]:
            # A new direction clears every explicit alignment (R7).
            self._finish(self._controller.set_direction(direction, view_state=self._editor_state()),
                         editors=False)
            return
        texts = {"source": self.source_edit.raw_text(), "target": self.target_edit.raw_text()}
        if texts["source"] == before["source"] and texts["target"] == before["target"]:
            if edit is not None:
                # Text rewritten with identical text: still an edit of that range.
                self._controller.note_edit(edit)
                self._refresh_semantic()
                self._update_controls()
            return
        for side, editor in (("source", self.source_edit), ("target", self.target_edit)):
            old_text = self._payload[side]
            if texts[side] == old_text:
                continue
            reported = tuple(edit[1:]) if edit is not None and edit[0] == side else None
            self._update_char_count_for_edit(side, old_text, texts[side], reported)
            view_state = self._editor_state()
            if reported is not None and editor.last_edit_view is not None:
                view_state[side] = editor.last_edit_view
            outcome = self._controller.edit_text(side, texts[side], edit=reported, view_state=view_state,
                                                 composing=editor.composition_continues)
            self._finish(outcome, editors=False)

    def _start_review(self) -> None:
        """Start the document review from the text as it is now."""
        if not self.review_button.isEnabled() or not self._input_ready():
            return
        if self.inspector.isHidden():
            self.set_inspector_visible(True)
        self._controller.start_review()

    def _use_auto_alignment(self) -> None:
        if self._payload["alignments"] is None or not self._input_ready():
            return
        recheck = self._records_with_input_change(None)
        value = self._draft_snapshot()
        value["alignments"] = None
        edits = self._controller.edits
        edits.landing, edits.inferred = edits.automatic(), bool(value["target"].strip())
        self._apply_edit(value, editors_already_updated=True, alignment_reset=True)
        self.status_label.setText(strings.MANUSCRIPT_AUTO_ALIGN_RECHECK.format(count=recheck) if recheck
                                  else strings.MANUSCRIPT_AUTO_ALIGN_SET)
        self._update_controls()

    def _records_with_input_change(self, alignments: list | None) -> int:
        """How many segment term results a change to ``alignments`` sends back
        for a re-check: their request's alignment input would differ."""
        payload = {**self._payload, "alignments": alignments}
        return sum(1 for record in self._payload.get("segments") or () if record["result"] is not None
                   and sr.alignment_input(alignments, payload["source"], payload["target"],
                                          (record["source_start"], record["source_end"]),
                                          (record["target_start"], record["target_end"])) != record["alignment_input"])

    def _show_segment_term_report(self) -> None:
        """Long manuscripts: one display report from every segment record whose
        result was computed for exactly the text now there. Before the
        session's first check it reads as saved; afterwards a result that is
        not current is listed as awaiting a re-check, never as current."""
        records = self._records()
        if records is None:
            return
        payload = self._payload
        source, target, basis = payload["source"], payload["target"], self._term_basis
        findings, refs, recheck, saved_flags, ambiguous = [], [], [], [], []
        evaluated = not_evaluated = shown = scoped_shown = 0
        truncated = False
        features = self._controller.review_features()
        report_scope = self._controller.reviews.report_scope_indices
        for index, record in enumerate(records):
            view = self._record_views.get(record, payload, basis, features)
            state = view.state
            if not view.content_current:
                continue
            report = sr.expand_result(record, source, target)
            for finding in report["findings"]:
                placed = {**finding, "source_span": _offset(finding["source_span"], record["source_start"]),
                          "target_span": _offset(finding["target_span"], record["target_start"])}
                ref = (index, finding["source_span"]["start"], finding["source_span"]["end"])
                if is_ambiguous_mention(finding):
                    # Listed apart, folded, never counted with the judged findings.
                    ambiguous.append((placed, ref))
                    not_evaluated -= 1
                    continue
                findings.append(placed)
                refs.append(ref)
                recheck.append(state == "stale")
                saved_flags.append(state == "saved")
            evaluated += report["coverage"]["evaluated"]
            not_evaluated += report["coverage"]["not_evaluated"]
            truncated = truncated or report["truncated"]
            shown += 1
            if report_scope is not None and index in report_scope:
                scoped_shown += 1
        if not shown:
            return
        segment_report: dict[str, Any] = {
            "request_id": None,
            "findings": findings,
            "coverage": {
                "evaluated": evaluated,
                "not_evaluated": max(0, not_evaluated),
                "rules": list(sr.COVERAGE_RULES),
            },
            "truncated": truncated,
        }
        if report_scope is not None:
            if len(report_scope) < len(records) or scoped_shown < len(records):
                segment_report["scope"] = {
                    "checked_segments": scoped_shown,
                    "total_segments": len(records),
                }
        elif shown < len(records):
            segment_report["scope"] = {
                "checked_segments": shown,
                "total_segments": len(records),
            }
        self._show_term_report(
            segment_report,
            state="saved" if basis is None else "current",
            refs=refs,
            recheck=recheck,
            saved=saved_flags,
            ambiguous=ambiguous,
        )

    def _cancel_review(self) -> None:
        """The cancel button: pause what is in flight, in the order a press means
        it (see DocumentRunController.cancel_review)."""
        self._controller.cancel_review()

    # -- segmented term and semantic run --------------------------------------
    def _start_semantic_run(self) -> None:
        """Start the serial segmented run (see the controller)."""
        self._controller.start_semantic_run()

    def _stop_semantic(self, state: str | None = None) -> None:
        """Hard stop of the segmented run; results already stored stay."""
        self._controller.stop_semantic(state)

    def _clear_semantic(self) -> None:
        """A new document, direction or service: no semantic result survives."""
        self._controller.clear_semantic()

    def _basis(self) -> sessions.Basis:
        """The current basis of the semantic reuse rule (``sessions.Basis``)."""
        return self._controller.basis()

    def _alignments_for(self, source_core: tuple[int, int], target_core: tuple[int, int]) -> list | None:
        """The owner's correspondence for one segment's term request
        (``segment_records.alignment_list``): automatic stays automatic, an
        explicit list, even empty, never becomes automatic."""
        return self._controller.alignments_for(source_core, target_core)

    def _semantic_texts(self, payload: dict) -> list[dict]:
        return self._controller.semantic_texts(payload)

    # -- translation in the manuscript ---------------------------------------
    def _translate_ready(self) -> bool:
        composing = self.source_edit._ime_active or self.target_edit._ime_active
        return bool(self._api_client.is_configured and not self._busy() and not composing
                    and not _blank(self._payload["source"]))

    def _stop_translation(self) -> None:
        """Hard stop: nothing is written and nothing is offered afterwards."""
        self.preview.display(None)
        self._controller.stop_translation()

    def _resumable(self) -> _Translation | None:
        """The stopped run, while the text is exactly what it left."""
        return self._controller.resumable()

    def _sync_translation(self) -> None:
        """An edit, an undo or a redo withdraws the offer to continue."""
        self._controller.translator.sync_edits()
        previous = self._controller.withdraw_translation_offer()
        if previous is not None and self.status_label.text() == previous:
            self.status_label.setText(strings.MANUSCRIPT_REPORT_NOTE)

    def _render_translate_offer(self) -> None:
        """Both translate buttons say what the next press does."""
        offer = {"paused": strings.MANUSCRIPT_TRANSLATE_CONTINUE,
                 "failed": strings.MANUSCRIPT_TRANSLATE_RETRY}.get(self._translate_state)
        button_offer = offer or (
            strings.MANUSCRIPT_TRANSLATE_RESUME if self._controller.has_resumable_remainder() else None
        )
        button = self.translate_button
        label = button_offer or strings.MANUSCRIPT_TRANSLATE
        button.setText(label)
        button.setToolTip(f"{label}（Ctrl+Shift+T）")
        button.setAccessibleName(label)
        pair = self._current_segment()
        segment_default = (
            strings.MANUSCRIPT_RETRANSLATE_SEGMENT
            if pair is not None and pair.status == STATUS_READY
            else strings.MANUSCRIPT_TRANSLATE_SEGMENT
        )
        self.translate_segment_button.setText(offer or segment_default)

    def _show_dictionary_hint(self) -> None:
        hint, action = self._dictionary_hint()
        if self.llm_hint_banner.message_text != hint:
            self.llm_hint_banner.show_message(
                hint, SEVERITY_INFO, actions=((action, self.connect_requested.emit),) if action else (),
            )

    def _translate(self) -> None:
        """Translate a blank translation or resume remaining untranslated paragraphs;
        never overwrite text the owner already has."""
        if not self._input_ready() or self._busy():
            return
        if isinstance(self._api_client, DirectClient) and not self._api_client.is_configured:
            if not _blank(self._payload["source"]):
                self._show_dictionary_hint()
            return
        if self._translate_ready():
            if self._ask_missing():
                self.missing_banner.focus_action()  # only its own buttons answer
                return
            self.preview.display(None)
            self._controller.start_translation()

    def _ask_missing(self) -> bool:
        """Ask which paragraphs the translation lacks, while that is not known.
        Nothing is sent before the person answers."""
        self._missing_timer.stop()
        self._asked_of = self._controller.edits.ownership
        short = self._controller.translator.question()
        if short is None:
            self.missing_banner.clear()
            return False
        source = self._payload["source"]
        kind, numbers = numbered(source, short)
        unit = strings.MANUSCRIPT_MISSING_UNIT[kind]

        every = len(short.paragraphs) - short.translated
        ask = strings.MANUSCRIPT_MISSING_ASK.format(first=numbers[0], last=numbers[-1], unit=unit, count=short.translated)

        def others() -> None:
            start, count = ChevronComboBox(self), ChevronSpinBox(self)
            start.setAccessibleName(strings.MANUSCRIPT_MISSING_START.format(unit=unit))
            start.setSizeAdjustPolicy(start.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            start.setMinimumContentsLength(12)
            start.addItems([f"{number} {' '.join(source[a:min(b, a + 16)].split())}"
                            for (a, b), number in zip(short.paragraphs[:short.translated], numbers)])
            count.setAccessibleName(strings.MANUSCRIPT_MISSING_COUNT.format(unit=unit))
            count.setRange(1, every)
            words = [QLabel(text, self) for text in strings.MANUSCRIPT_MISSING_CHOOSE.format(
                start="\n", count="\n", unit=unit).split("\n")]
            self.missing_banner.show_message(
                ask + strings.MANUSCRIPT_MISSING_WHOLE.format(count=len(numbers), unit=unit), SEVERITY_INFO,
                primary=True, fields=(words[0], start, words[1], count, words[2]), actions=(
                    (strings.MANUSCRIPT_TRANSLATE_CONTINUE, lambda: self._answer_missing(
                        (short.paragraphs[start.currentIndex()][0], count.value()))),
                ))
            start.setFocus()

        self.missing_banner.show_message(
            ask, SEVERITY_INFO, primary=True, actions=(
                (strings.MANUSCRIPT_MISSING_LAST.format(number=numbers[short.translated], unit=unit),
                 lambda: self._answer_missing((short.paragraphs[short.translated][0], every))),
                (strings.MANUSCRIPT_MISSING_OTHER.format(some=strings.MANUSCRIPT_MISSING_SOME[every > 1], unit=unit), others),
            ))
        return True

    def _answer_missing(self, missing: tuple[int, int]) -> None:
        if not self._input_ready() or not self._translate_ready():
            return
        if self._controller.edits.ownership is not self._asked_of:
            self._ask_missing()  # edited since: what was asked may no longer hold
            return
        self.missing_banner.clear()
        self.preview.display(None)
        self._controller.translator.answer(missing)

    def _confirm_retranslate_protected(self, count: int) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle(strings.MANUSCRIPT_RETRANSLATE_PROTECTED_TITLE)
        box.setText(strings.MANUSCRIPT_RETRANSLATE_PROTECTED_QUESTION.format(count=count))
        box.setStandardButtons(QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        box.button(QMessageBox.StandardButton.Ok).setText(strings.MANUSCRIPT_RETRANSLATE_PROTECTED_YES)
        box.button(QMessageBox.StandardButton.Cancel).setText(strings.CANCEL_BUTTON)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        return box.exec() == QMessageBox.StandardButton.Ok

    def _translate_range(self, whole: bool) -> None:
        if not self._translate_ready():
            return
        start, end = 0, len(self._payload["source"])
        if not whole:
            cursor = self.source_edit.textCursor()
            start = self.source_edit.raw_offset_at_position(cursor.selectionStart())
            end = self.source_edit.raw_offset_at_position(cursor.selectionEnd())
        self.preview.display(None)
        self._controller.translator.translate_range(start, end)

    def _translate_segment(self) -> None:
        """Translate the selected untranslated segment or re-translate a ready one."""
        if not self._input_ready() or not self._translate_ready():
            return
        self.preview.display(None)
        self._controller.start_translation(single_segment=True)

    def _render_mismatch_prompt(self) -> None:
        if not self._mismatch_prompt_active:
            if not self.mismatch_banner.isHidden():
                self.mismatch_banner.hide()
            return
        pairs = self._cached_pairs()
        if pairs is None:
            pairs = self._current_pairs()
        count = sum(1 for p in pairs if p.status == STATUS_NEEDS_MANUAL_SPLIT)
        if count <= 0:
            self._mismatch_prompt_active = False
            self.mismatch_banner.hide()
            return
        self.mismatch_label.setText(strings.MANUSCRIPT_TRANSLATED_MISMATCH.format(count=count))
        if self.mismatch_banner.isHidden():
            self.mismatch_banner.show()

    def _jump_first_mismatch(self) -> None:
        if not self._input_ready():
            return
        pairs = self._current_pairs()
        target_pair = next((p for p in pairs if p.status == STATUS_NEEDS_MANUAL_SPLIT), None)
        if target_pair is None:
            self._mismatch_prompt_active = False
            self.mismatch_banner.hide()
            self.status_label.setText(strings.MANUSCRIPT_NO_PENDING_SEGMENT)
            return
        if self.inspector.isHidden():
            self.set_inspector_visible(True)
        self._show_track(TRACK_SEGMENTS)
        if self.segment_list.currentRow() == target_pair.index:
            self._segment_cursor = target_pair.index
            self._render_segment(target_pair)
            self._update_tracks()
            self._select_cores(target_pair)
        else:
            self.segment_list.setCurrentRow(target_pair.index)
        self.status_label.setText(strings.MANUSCRIPT_MISMATCH_JUMPED.format(number=target_pair.index + 1))

    def _offer_replacement(self, index: int) -> None:
        finding = self._report["findings"][index] if self._report is not None and 0 <= index < len(self._report["findings"]) else None
        candidates = finding["candidates"] if finding is not None else ()
        offer = candidates[0][self._payload["direction"]] if len(candidates) == 1 else ""
        owner = (self.findings.current_row_id(), str((finding.get("source_span") or {}).get("text") or ""), offer) if finding is not None else None
        if owner != self._replacement_owner or owner is None:
            self._replacement_owner = owner
            self.replacement_edit.setText(offer)

    def _reveal_finding(self, index: int) -> None:
        if not self.is_finding_visible(index):
            self.term_filter_combo.setCurrentIndex(max(0, self.term_filter_combo.findData("all")))
        if self.current_finding_index() == index or not self.select_finding_index(index):
            self._select_finding(index)

    def _select_finding(self, index: int) -> None:
        self._sync_group_row_to_finding(index)
        self._render_finding(index)
        if self._report is None or not 0 <= index < len(self._report["findings"]):
            self._update_controls()
            return
        finding = self._report["findings"][index]
        with self.scroll_sync.suspended():
            source_ok = self.source_edit.select_raw_span(finding.get("source_span"))
            target_ok = self.target_edit.select_raw_span(finding.get("target_span"))
        self.status_label.setText(strings.MANUSCRIPT_LOCATED if source_ok and target_ok else strings.MANUSCRIPT_PARTIAL_LOCATION)
        self._offer_replacement(index)
        self._update_controls()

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
        replacement = self.replacement_edit.text()
        if not replacement:
            return
        raw = self._payload["target"]
        changed = raw[:span["start"]] + replacement + raw[span["end"]:]
        if not self.target_edit.can_display(changed):
            self.status_label.setText(strings.MANUSCRIPT_EDIT_REJECTED)
            return
        value = self._draft_snapshot()
        value["target"] = changed
        remap = remap_splice(value["alignments"], "target", value["source"], changed,
                             span["start"], span["end"], len(replacement))
        value["alignments"] = remap.alignments
        written = self._tm_promote_segment_indexes_for_edits([("target", span["start"], span["end"], len(replacement))])
        self._apply_edit(value, edits=[("target", span["start"], span["end"], len(replacement))], remap=remap)
        self._capture_tm_promote_baselines(written)
        self.status_label.setText(strings.MANUSCRIPT_REPLACED)
        self._update_controls()

    def _undo_replace(self) -> None:
        self._step_history(undo=True)

    def _redo_edit(self) -> None:
        self._step_history(undo=False)

    def _step_history(self, *, undo: bool) -> None:
        """Undo and redo restore text, decisions and the semantic positions together."""
        if not (self._controller.can_undo() if undo else self._controller.can_redo()) or not self._input_ready():
            return
        outcome = (self._controller.undo(view_state=self._editor_state()) if undo
                   else self._controller.redo(view_state=self._editor_state()))
        if outcome is None:
            return
        self._suppress_find_refresh = True
        try:
            self._finish(outcome.edit, editors=True)
            self.status_label.setText(strings.MANUSCRIPT_UNDONE if undo else strings.MANUSCRIPT_REDONE)
            self._update_controls()
            if outcome.entry.view is not None:
                self._restore_editor_state(outcome.entry.view)
        finally:
            self._suppress_find_refresh = False
        self._consistency_feedback = ""
        if not self._my_terms_timer.isActive():  # else the refresh now due ends in this scan
            self._refresh_consistency_lqa()
        if hasattr(self, "find_bar") and self.find_bar.isVisible():
            self._refresh_find_matches(preserve_current=True)

    def _set_payload(self, value: dict, *, keep_view: bool = False) -> None:
        self._updating = True
        try:
            with self.scroll_sync.suspended():
                self.source_edit.set_raw_text(value["source"], keep_view=keep_view)
                self.target_edit.set_raw_text(value["target"], keep_view=keep_view)
            self.direction_combo.setCurrentIndex(self.direction_combo.findData(value["direction"]))
            self._payload = _normalize_semantic(_copy_payload(value))
            self._document_revision += 1
        finally:
            self._updating = False
        self._hide_tm_promote_bar()
        # Programmatic replacements bypass typing signals. Keep caret tracking deferred.
        self.workbenchStatusChanged.emit()
        self._caret_timer.start()
        self._my_terms_timer.start()
        self._tm_timer.start()
        self._tm_fill_plan = []

    def set_lookup_official_matches(self, matches) -> None:
        self._lookup_official_matches = tuple(matches or ())
        if hasattr(self, "my_terms"):
            self._refresh_my_terms()

    def _official_collision_capability(self) -> tuple[bool, bool, str | None]:
        """Return ``(uses_dictionary_lookup, ready, revision)`` for official collision checks.

        The attached client owns the decision: it knows its own mode and the
        capability the service advertised, so a server without the endpoint
        keeps the session index (``uses_dictionary_lookup=False``) and a
        managed or direct dictionary reports its own readiness. When the
        dictionary is the source and it is not ready, collisions must block
        automatic propagation rather than pass as collision-free.
        """
        source = self._api_client.official_collision_source()
        return source.uses_dictionary, source.ready, source.revision

    def _current_official_revision(self) -> tuple[bool, str | None]:
        _, ready, revision = self._official_collision_capability()
        return ready, revision

    def _reset_official_collision_state(self, *, clear_cache: bool, clear_extra: bool) -> None:
        self._official_collision_generation += 1
        self._official_collision_pending.clear()
        self._official_collision_failed.clear()
        if clear_cache:
            self._official_collision_cache.clear()
        if clear_extra:
            # A new dictionary invalidates lookups, including when a restart
            # publishes it. Only leaving this document or service ends the retry.
            if self._collision_reconnect is not None:
                self._collision_reconnect.cancel()
                self._collision_reconnect = None
            self._official_collision_extra_queries.clear()
            self._last_form_collision_query = None
        task = self._official_collision_task
        self._official_collision_task = None
        if task is not None and not task.done():
            task.cancel()

    def _cancel_official_collision_work(self) -> None:
        self._reset_official_collision_state(clear_cache=False, clear_extra=True)

    def _sync_official_collision_state(self) -> tuple[bool, str | None]:
        ready, revision = self._current_official_revision()
        revision_changed = revision != self._official_collision_revision
        became_unready = (not ready) and bool(
            self._official_collision_cache
            or self._official_collision_failed
            or self._official_collision_pending
        )
        if revision_changed or became_unready:
            self._official_collision_revision = revision
            self._reset_official_collision_state(clear_cache=True, clear_extra=False)
        return ready, revision

    def _collision_entry_state(self, source: str, direction: str) -> str:
        uses_local, ready, _ = self._official_collision_capability()
        self._sync_official_collision_state()
        if direction not in ("en", "zh") or not uses_local:
            return "checked"
        if not ready:
            return "unready"
        key = clqa._collision_key(source)
        if not key:
            return "checked"
        cache_key = (key, direction)
        if cache_key in self._official_collision_cache:
            return "checked"
        if cache_key in self._official_collision_pending:
            return "checking"
        if cache_key in self._official_collision_failed:
            return "failed"
        return "unscheduled"

    def _cached_official_collision(self, source: str, direction: str) -> clqa.KnownOfficialTerm | None:
        ready, _ = self._sync_official_collision_state()
        if not ready or direction not in ("en", "zh"):
            return None
        key = clqa._collision_key(source)
        if not key:
            return None
        return self._official_collision_cache.get((key, direction))

    def _collect_unscheduled_collision_queries(self, personal_entries=None) -> list[tuple[str, str]]:
        seen: set[tuple[str, str]] = set()
        pending: list[tuple[str, str]] = []
        for entry in personal_entries or ():
            src = entry.get("source") if isinstance(entry, Mapping) else getattr(entry, "source", "")
            direction = entry.get("direction") if isinstance(entry, Mapping) else getattr(entry, "direction", "")
            clean_source = str(src or "").strip()
            key = clqa._collision_key(clean_source)
            if not key or direction not in ("en", "zh"):
                continue
            cache_key = (key, str(direction))
            if (
                cache_key in seen
                or cache_key in self._official_collision_cache
                or cache_key in self._official_collision_pending
                or cache_key in self._official_collision_failed
            ):
                continue
            seen.add(cache_key)
            pending.append((clean_source, str(direction)))
        for (key, direction), clean_source in self._official_collision_extra_queries.items():
            if (
                (key, direction) in seen
                or (key, direction) in self._official_collision_cache
                or (key, direction) in self._official_collision_pending
                or (key, direction) in self._official_collision_failed
            ):
                continue
            seen.add((key, direction))
            pending.append((clean_source, direction))
        return pending

    def _schedule_pending_official_collisions(
        self,
        expected_revision: str | None,
        personal_entries=None,
    ) -> bool:
        queries = self._collect_unscheduled_collision_queries(personal_entries)
        if not queries:
            return False
        return self._schedule_official_collision_batch(expected_revision, queries)

    def _request_official_collision(self, source: str, direction: str) -> None:
        clean_source = source.strip()
        key = clqa._collision_key(clean_source)
        if not key or direction not in ("en", "zh"):
            self._last_form_collision_query = None
            return
        ready, revision = self._sync_official_collision_state()
        if not ready:
            return
        cache_key = (key, direction)
        changed_query = cache_key != self._last_form_collision_query
        self._last_form_collision_query = cache_key
        # Passive same-term refills never clear failed state; only genuine form changes do.
        if changed_query:
            self._official_collision_failed.discard(cache_key)
        if (
            cache_key in self._official_collision_cache
            or cache_key in self._official_collision_pending
            or cache_key in self._official_collision_failed
        ):
            return
        self._official_collision_extra_queries[cache_key] = clean_source
        self._schedule_official_collision_batch(revision, ((clean_source, direction),))

    def _schedule_official_collision_batch(
        self,
        expected_revision: str | None,
        candidate_queries: Sequence[tuple[str, str]],
    ) -> bool:
        if not candidate_queries:
            return False
        if self._official_collision_task is not None and not self._official_collision_task.done():
            return False
        missing: list[tuple[str, str]] = []
        pending_keys: set[tuple[str, str]] = set()
        for raw_source, direction in candidate_queries:
            clean_source = str(raw_source or "").strip()
            key = clqa._collision_key(clean_source)
            if not key or direction not in ("en", "zh"):
                continue
            cache_key = (key, direction)
            if (
                cache_key in pending_keys
                or cache_key in self._official_collision_cache
                or cache_key in self._official_collision_pending
                or cache_key in self._official_collision_failed
            ):
                continue
            pending_keys.add(cache_key)
            missing.append((clean_source, direction))
        if not missing:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        self._official_collision_pending.update(pending_keys)
        expected_generation = self._official_collision_generation

        async def _run() -> None:
            failed = False
            returned_revision: str | None = None
            hits: Mapping[tuple[str, str], Any] = {}
            try:
                returned_revision, hits = await self._api_client.lookup_official_collisions(
                    tuple(missing)
                )
            except asyncio.CancelledError:
                return
            except (ClientError, OSError):
                failed = True
            finally:
                if self._official_collision_generation == expected_generation:
                    self._official_collision_pending.difference_update(pending_keys)
                    if self._official_collision_task is task:
                        self._official_collision_task = None

            # Check generation and dictionary revision uniformly BEFORE committing either failure or success.
            if self._official_collision_generation != expected_generation:
                return
            now_ready, now_revision = self._sync_official_collision_state()
            if not now_ready:
                self._on_official_collision_state_changed()
                return
            revision_changed = now_revision != expected_revision
            stale_returned_rev = (not failed) and (returned_revision is not None and returned_revision != now_revision)
            if revision_changed or stale_returned_rev:
                if revision_changed:
                    personal_entries = self._termbase_store.entries if self._termbase_store.usable else ()
                    self._schedule_pending_official_collisions(now_revision, personal_entries)
                    self._on_official_collision_state_changed()
                return

            if failed:
                self._official_collision_failed.update(pending_keys)
                personal_entries = self._termbase_store.entries if self._termbase_store.usable else ()
                self._schedule_pending_official_collisions(now_revision, personal_entries)
                self._on_official_collision_state_changed()
                return

            changed = False
            for clean_source, direction in missing:
                key = clqa._collision_key(clean_source)
                if not key:
                    continue
                cache_key = (key, direction)
                self._official_collision_failed.discard(cache_key)
                self._official_collision_extra_queries.pop(cache_key, None)
                raw_hit = hits.get((clean_source, direction))
                if isinstance(raw_hit, clqa.KnownOfficialTerm):
                    cached_hit: clqa.KnownOfficialTerm | None = raw_hit
                elif isinstance(raw_hit, Mapping):
                    cached_hit = clqa.KnownOfficialTerm(
                        zh=str(raw_hit.get("zh") or ""),
                        en=str(raw_hit.get("en") or ""),
                        source=str(raw_hit.get("source") or clean_source),
                        direction=direction,
                    )
                else:
                    cached_hit = None
                if (
                    cache_key not in self._official_collision_cache
                    or self._official_collision_cache.get(cache_key) != cached_hit
                ):
                    self._official_collision_cache[cache_key] = cached_hit
                    changed = True

            personal_entries = self._termbase_store.entries if self._termbase_store.usable else ()
            scheduled_more = self._schedule_pending_official_collisions(now_revision, personal_entries)
            if changed or scheduled_more:
                self._on_official_collision_state_changed()

        task = loop.create_task(_run())
        self._official_collision_task = task
        return True

    def _official_collision_state(self, source: str, direction: str) -> str:
        return self._collision_entry_state(source, direction)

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
            document_revision=self._controller.document_revision,
            document_title=self.document_title,
            direction=str(self._payload.get("direction") or "en"),
            side=resolved_side,
            query=selected,
            source_lang=source_lang,
            editor_view_state=self._editor_state(),
        )
        self.manuscript_lookup_requested.emit(context)
        return True

    def _current_manuscript_identity(self) -> tuple[int, str | None, int, str]:
        current_path = str(self.document_path) if self.document_path is not None else None
        return (
            self._document_token,
            current_path,
            self._controller.document_revision,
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

    def _protecting(self) -> bool:
        return self._workspace.structured is not None

    def _current_protected_segments(self) -> set[int]:
        doc = self._controller.edits.ownership
        protecting = self._protecting()
        cached = self._protected_cache
        if cached is not None and cached[0] is doc and cached[1] is protecting:
            return cached[2]
        result = protected_paragraphs(doc, protecting)
        self._protected_cache = (doc, protecting, result)
        return result

    def _current_consistency_snapshot(self) -> clqa.ConsistencyDraftSnapshot:
        return clqa.make_draft_snapshot(
            self._payload["source"],
            self._payload["target"],
            str(self._payload.get("direction") or ""),
            self._payload.get("alignments"),
            document_revision=self._controller.document_revision,
            document_token=self._document_token,
            protected_segments=self._current_protected_segments(),
        )

    def _has_personal_rule_for_source(self, source: str, direction: str, personal_entries) -> bool:
        target_key = clqa._collision_key(source)
        if not target_key or direction not in ("en", "zh"):
            return False
        for entry in personal_entries or ():
            e_dir = entry.get("direction") if isinstance(entry, Mapping) else getattr(entry, "direction", "")
            if e_dir != direction:
                continue
            src = entry.get("source") if isinstance(entry, Mapping) else getattr(entry, "source", "")
            if clqa._collision_key(str(src or "")) == target_key:
                return True
        return False

    def _collision_status_keys(
        self,
        personal_entries=None,
        *,
        scan: clqa.ConsistencyScanResult | None = None,
        official: clqa.OfficialTermIndex | None = None,
    ) -> tuple[frozenset[str], frozenset[str], frozenset[str], frozenset[str]]:
        uses_local, ready, _ = self._official_collision_capability()
        self._sync_official_collision_state()
        direction = self._payload.get("direction")
        if direction not in ("en", "zh"):
            return frozenset(), frozenset(), frozenset(), frozenset()
        pending: set[str] = set()
        failed: set[str] = set()
        blocked: set[str] = set()
        unready: set[str] = set()
        for entry in personal_entries or ():
            e_dir = entry.get("direction") if isinstance(entry, Mapping) else getattr(entry, "direction", "")
            if e_dir != direction:
                continue
            src = str((entry.get("source") if isinstance(entry, Mapping) else getattr(entry, "source", "")) or "")
            key = clqa._collision_key(src)
            if not key:
                continue
            if official is not None and clqa.find_official_term_collision(src, direction, official) is not None:
                blocked.add(key)
                continue
            if not uses_local:
                continue
            if not ready:
                unready.add(key)
                continue
            cache_key = (key, direction)
            if cache_key in self._official_collision_cache:
                if self._official_collision_cache[cache_key] is not None:
                    blocked.add(key)
                continue
            if cache_key in self._official_collision_failed:
                failed.add(key)
            else:
                pending.add(key)
        if scan is not None and official is not None:
            for issue in scan.issues:
                key = clqa._collision_key(issue.source)
                if key and clqa.find_official_term_collision(issue.source, direction, official) is not None:
                    blocked.add(key)
        return frozenset(pending), frozenset(failed), frozenset(blocked), frozenset(unready)

    def _clear_collision_status_feedback(self) -> None:
        if not self._consistency_feedback:
            return
        checking_prefix = strings.MANUSCRIPT_CONSISTENCY_COLLISION_CHECKING.split("{source}", 1)[0]
        failed_suffix = strings.MANUSCRIPT_CONSISTENCY_COLLISION_FAILED.split("{source}", 1)[-1]
        unready_prefix = strings.MANUSCRIPT_CONSISTENCY_COLLISION_UNREADY.split("{source}", 1)[0]
        if (
            self._consistency_feedback.startswith(checking_prefix)
            or self._consistency_feedback.endswith(failed_suffix)
            or self._consistency_feedback.startswith(unready_prefix)
        ):
            self._consistency_feedback = ""

    def retry_official_collision_check(self, source: str | None = None) -> None:
        if getattr(self._api_client, "core_down", False):
            client = self._api_client

            async def reconnect():
                try:
                    await client.get_capabilities()
                except ClientError as exc:
                    self.status_label.setText(exc.message)
                    return
                finally:
                    if self._collision_reconnect is asyncio.current_task():
                        self._collision_reconnect = None
                if self._api_client is client and not client.core_down:
                    self.retry_official_collision_check(source)

            if self._collision_reconnect is None:
                self._collision_reconnect = asyncio.create_task(reconnect())
            return
        ready, _ = self._sync_official_collision_state()
        if ready:
            if source is None:
                self._official_collision_failed.clear()
            else:
                key = clqa._collision_key(source)
                direction = self._payload.get("direction")
                if key and direction in ("en", "zh"):
                    self._official_collision_failed.discard((key, direction))
                elif key:
                    for d in ("en", "zh"):
                        self._official_collision_failed.discard((key, d))
        self._clear_collision_status_feedback()
        self._refresh_my_terms()

    def _on_official_collision_state_changed(self) -> None:
        personal_entries = self._termbase_store.entries if self._termbase_store.usable else ()
        official = self._collect_official_terms(personal_entries, schedule=False)
        self._clear_collision_status_feedback()
        if hasattr(self, "my_terms"):
            self.my_terms.set_context_and_official_terms(
                self._payload["source"],
                self._payload["direction"],
                official,
                self._cached_official_collision,
            )
        self._refresh_consistency_lqa(official=official, schedule_lookup=False)
        if self._active_termbase_dialog is not None:
            self._active_termbase_dialog.set_official_terms(official, self._cached_official_collision)

    def _collect_official_terms(
        self,
        personal_entries=None,
        *,
        schedule: bool = True,
    ) -> clqa.OfficialTermIndex:
        reports = list(self._payload.get("history") or ())
        if self._report is not None:
            reports.append({"direction": self._payload.get("direction"), "report": self._report})
        ready, revision = self._sync_official_collision_state()
        extra_terms: list[clqa.KnownOfficialTerm] = []
        if ready:
            for cached_hit in self._official_collision_cache.values():
                if cached_hit is not None:
                    extra_terms.append(cached_hit)
            if schedule:
                self._schedule_pending_official_collisions(revision, personal_entries)
        return clqa.collect_session_official_terms(
            reports=reports,
            segments=self._payload.get("segments"),
            document_prompt_ref=self._document_prompt_ref,
            segment_prompt_refs=self._segment_prompt_refs,
            lookup_matches=self._lookup_official_matches,
            extra_terms=extra_terms,
        )

    def _refresh_consistency_lqa(
        self,
        *,
        official: clqa.OfficialTermIndex | None = None,
        schedule_lookup: bool = True,
        force: bool = False,
    ) -> None:
        if not hasattr(self, "consistency_card"):
            return
        if not force and hasattr(self, "inspector") and self.inspector.isHidden():
            self._consistency_scan = clqa.EMPTY_CONSISTENCY_SCAN
            self._consistency_lqa_dirty = True
            return
        self._consistency_lqa_dirty = False
        personal_entries = self._termbase_store.entries if self._termbase_store.usable else ()
        if official is None:
            official = self._collect_official_terms(personal_entries, schedule=schedule_lookup)
        direction = self._payload.get("direction")
        protected = self._current_protected_segments()
        if direction not in ("en", "zh"):
            scan = clqa.EMPTY_CONSISTENCY_SCAN
        else:
            scan = clqa.scan_consistency_lqa(
                self._payload["source"],
                self._payload["target"],
                direction,
                alignments=self._payload.get("alignments"),
                personal_terms=personal_entries,
                official_terms=official,
                protected_segments=protected,
            )
        self._consistency_scan = scan
        snapshot = self._current_consistency_snapshot() if scan.issues else None
        if hasattr(self, "consistency_overview"):
            self.consistency_overview.setText(
                strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_COUNT.format(n=len(scan.issues))
                if scan.issues
                else strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_NONE
            )
        pending_collision_keys, failed_collision_keys, blocked_collision_keys, unready_collision_keys = (
            self._collision_status_keys(
                personal_entries,
                scan=scan,
                official=official,
            )
        )
        self.consistency_card.render_scan(
            scan,
            on_unify=self._open_consistency_preview,
            on_jump=self._jump_to_span,
            feedback_text=self._consistency_feedback,
            enabled=not self._translating(),
            pending_collision_keys=pending_collision_keys,
            failed_collision_keys=failed_collision_keys,
            blocked_collision_keys=blocked_collision_keys,
            unready_collision_keys=unready_collision_keys,
            on_retry_collision=self.retry_official_collision_check,
            draft_snapshot=snapshot,
        )
        self._sync_review_changed_button()
        self._sync_active_consistency_preview(personal_entries=personal_entries, official=official)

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
                    self.source_edit.select_raw_span(
                        _span_mapping(source_span), move_cursor=False
                    )
                else:
                    self.source_edit.setExtraSelections([])
            elif source_span is not None:
                located = self.source_edit.select_raw_span(
                    _span_mapping(source_span), pulse=True
                )
                self.target_edit.setExtraSelections([])
        self.status_label.setText(strings.MANUSCRIPT_LOCATED if located else strings.MANUSCRIPT_PARTIAL_LOCATION)

    @staticmethod
    def _paragraph_core_spans(text: str) -> list[dict[str, Any]]:
        return [
            {"start": int(paragraph["core_start"]), "end": int(paragraph["core_end"]),
             "text": str(paragraph["text"])}
            for paragraph in _manuscript_paragraphs(text)
            if paragraph["core_end"] > paragraph["core_start"]
        ]

    def _jump_to_subtitle_finding(self, finding: sf.SubtitleQaFinding) -> None:
        """Jump to the cue a subtitle QA finding describes through the shared span highlight."""
        slot = finding.slot_start
        source_span = target_span = None
        if slot is not None:
            alignment_hit = False
            alignments = self._payload.get("alignments")
            if isinstance(alignments, list) and 0 <= slot < len(alignments):
                entry = alignments[slot]
                if isinstance(entry, Mapping):
                    alignment_hit = True
                    for side, key in ((entry.get("source"), "source"), (entry.get("target"), "target")):
                        if not isinstance(side, Mapping):
                            continue
                        try:
                            span = {"start": int(side["start"]), "end": int(side["end"]),
                                    "text": str(side["text"])}
                        except (KeyError, TypeError, ValueError):
                            continue
                        if key == "source":
                            source_span = span
                        else:
                            target_span = span
            if not alignment_hit:
                spans_by_side = (
                    ("source", self._paragraph_core_spans(self._payload["source"])),
                    ("target", self._paragraph_core_spans(self._payload["target"])),
                )
                for name, spans in spans_by_side:
                    if 0 <= slot < len(spans):
                        if name == "source" and source_span is None:
                            source_span = spans[slot]
                        elif name == "target" and target_span is None:
                            target_span = spans[slot]
        if source_span is None and target_span is None:
            self.status_label.setText(strings.MANUSCRIPT_PARTIAL_LOCATION)
            return
        self._jump_to_span(source_span, target_span)

    def _effective_subtitle_qa_preset(self) -> str:
        if self._subtitle_qa_preset in (
            "cjk_standard", "latin_standard", "cjk_strict", "latin_strict"
        ):
            return self._subtitle_qa_preset
        return "cjk_standard" if self._payload.get("direction") == "zh" else "latin_standard"

    def _on_subtitle_qa_preset_changed(self, preset: str) -> None:
        if preset not in ("cjk_standard", "latin_standard", "cjk_strict", "latin_strict"):
            return
        self._subtitle_qa_preset = preset
        self._refresh_subtitle_qa()

    def _refresh_subtitle_qa(self) -> None:
        """Run the deterministic subtitle QA for an SRT draft and render the card."""
        if not hasattr(self, "subtitle_qa_card"):
            return
        envelope = self._workspace.structured
        if envelope is None or envelope.kind != "srt":
            self._subtitle_qa_report = None
            self.subtitle_qa_card.clear()
            return
        preset = self._effective_subtitle_qa_preset()
        try:
            report = sf.run_srt_qa(
                envelope,
                self._payload["target"],
                preset=preset,
                source_text=self._payload["source"],
                alignments=self._payload.get("alignments"),
                report_untranslated=True,
            )
        except sf.StructuredFormatError as exc:
            self._subtitle_qa_report = None
            self.subtitle_qa_card.render_error(
                strings.SUBTITLE_QA_ERROR.format(reason=structured_error_text(exc.code)),
                on_jump=self._jump_to_subtitle_finding,
            )
            return
        self._subtitle_qa_report = report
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

        pairs = self._current_pairs()
        views = self._controller.structure_views(pairs)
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
            or self._has_personal_rule_for_source(request.source, direction, personal_entries)
        )
        if not needs_collision_gate:
            return "checked"
        state = self._official_collision_state(request.source, direction)
        if state == "unscheduled":
            self._collect_official_terms(personal_entries, schedule=True)
            state = self._official_collision_state(request.source, direction)
        return state

    def _entry_still_matches_preview(
        self,
        preview: clqa.ConsistencyPropagationPreview,
        personal_entries,
    ) -> bool:
        req = preview.request
        if req.kind != "personal_glossary_drift":
            return True
        req_skey = clqa._source_key(req.source)
        for entry in personal_entries or ():
            if entry.get("direction") != preview.snapshot.direction:
                continue
            if req.entry_id and entry.get("id") != req.entry_id:
                continue
            if clqa._source_key(str(entry.get("source") or "")) != req_skey:
                continue
            kind = entry.get("kind")
            raw_target = str(entry.get("target") or "").strip()
            expected = str(entry.get("source") or "").strip() if kind == "do_not_translate" else raw_target
            if kind == req.entry_kind and expected == req.expected_target:
                return True
        return False

    def _review_changed_covers_whole_document(self) -> bool:
        ready_pairs = [pair for pair in self._current_pairs() if pair.status == STATUS_READY]
        return len(ready_pairs) <= 1

    def _sync_review_changed_button(self) -> None:
        if not hasattr(self, "consistency_card"):
            return
        valid = (
            bool(self._last_applied_review_segments)
            and self._last_applied_doc_token == self._document_token
            and self._last_applied_revision == self._controller.document_revision
        )
        if not valid:
            self._last_applied_review_segments = ()
            self._last_applied_revision = None
            self._last_applied_doc_token = None
            self.consistency_card.set_review_changed_action(0, enabled=False, on_click=None)
            return
        whole_document = self._review_changed_covers_whole_document()
        can_review = bool(self._api_client.is_configured and not self._busy())
        tooltip = (
            (
                strings.MANUSCRIPT_CONSISTENCY_REVIEW_WHOLE_TOOLTIP
                if whole_document
                else strings.MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED_TOOLTIP.format(
                    n=len(self._last_applied_review_segments)
                )
            )
            if self._api_client.is_configured
            else strings.TOOLTIP_NEEDS_ENDPOINT
        )
        self.consistency_card.set_review_changed_action(
            len(self._last_applied_review_segments),
            enabled=can_review,
            on_click=self._review_last_applied_consistency_segments,
            tooltip=tooltip,
            whole_document=whole_document,
        )

    def _sync_active_consistency_preview(
        self,
        *,
        personal_entries,
        official: clqa.OfficialTermIndex,
    ) -> None:
        preview = self._active_consistency_preview
        if preview is None or not hasattr(self, "consistency_card"):
            return
        current_snapshot = self._current_consistency_snapshot()
        if preview.stale or current_snapshot != preview.snapshot or not self._entry_still_matches_preview(
            preview, personal_entries
        ):
            self.consistency_card.mark_preview_stale()
            self._active_consistency_preview = self.consistency_card._active_preview
            return
        unchecked = self.consistency_card.unchecked_preview_segments()
        direction = self._payload.get("direction")
        if direction not in ("en", "zh"):
            return
        collision_state = self._collision_gate_state_for_request(
            preview.request, direction, personal_entries, official
        )
        refreshed = self._controller.preview_consistency_fix(
            preview.request,
            source_label=preview.source_label,
            target_label=preview.target_label,
            personal_terms=personal_entries,
            official_terms=official,
            protected_segments=self._current_protected_segments(),
            document_token=self._document_token,
            collision_state=collision_state,
        )
        if refreshed is not None:
            self._active_consistency_preview = refreshed
            self.consistency_card.render_preview(
                refreshed,
                enabled=not self._translating(),
                on_apply=self._apply_active_consistency_preview,
                on_recheck=self._recheck_active_consistency_preview,
                on_cancel=self._cancel_active_consistency_preview,
                on_jump=self._jump_to_span,
                on_goto_official=lambda s=refreshed.source_label: self._goto_official_term_finding(s),
                unchecked_segments=unchecked,
            )

    def _open_consistency_preview(
        self,
        request: clqa.ConsistencyPropagationRequest,
        source_label: str,
        target_label: str,
        *,
        unchecked_segments: Collection[int] = (),
    ) -> clqa.ConsistencyPropagationPreview | None:
        if not self._input_ready() or self._translating():
            return None
        current_snapshot = self._current_consistency_snapshot()
        if request.expected_snapshot is not None and request.expected_snapshot != current_snapshot:
            feedback = strings.MANUSCRIPT_CONSISTENCY_STALE
            self._consistency_feedback = feedback
            self._refresh_consistency_lqa(schedule_lookup=False, force=True)
            self.status_label.setText(feedback)
            return None
        personal_entries = self._termbase_store.entries if self._termbase_store.usable else ()
        official = self._collect_official_terms(personal_entries)
        direction = self._payload.get("direction")
        if direction not in ("en", "zh"):
            return None
        collision_state = self._collision_gate_state_for_request(
            request, direction, personal_entries, official
        )
        protected = self._current_protected_segments()
        preview = self._controller.preview_consistency_fix(
            request,
            source_label=source_label,
            target_label=target_label,
            personal_terms=personal_entries,
            official_terms=official,
            protected_segments=protected,
            document_token=self._document_token,
            collision_state=collision_state,
        )
        if preview is None:
            return None
        notice_override = ""
        if request.kind == "personal_glossary_drift" and request.entry_kind == "avoid":
            notice_override = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_AVOID_BLOCK.format(source=source_label)
        self._active_consistency_preview = preview
        self.set_inspector_visible(True)
        self.consistency_card.render_preview(
            preview,
            enabled=not self._translating(),
            on_apply=self._apply_active_consistency_preview,
            on_recheck=self._recheck_active_consistency_preview,
            on_cancel=self._cancel_active_consistency_preview,
            on_jump=self._jump_to_span,
            on_goto_official=lambda s=preview.source_label: self._goto_official_term_finding(s),
            unchecked_segments=unchecked_segments,
            notice_override=notice_override,
        )
        if preview.official_collision is not None:
            self.status_label.setText(strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source=source_label))
        elif preview.truncated:
            self.status_label.setText(strings.MANUSCRIPT_CONSISTENCY_TRUNCATED)
        elif preview.collision_state in ("checking", "unscheduled"):
            self.status_label.setText(strings.MANUSCRIPT_CONSISTENCY_COLLISION_CHECKING.format(source=source_label))
        elif preview.collision_state == "unready":
            self.status_label.setText(strings.MANUSCRIPT_CONSISTENCY_COLLISION_UNREADY.format(source=source_label))
        elif preview.collision_state == "failed":
            self.status_label.setText(strings.MANUSCRIPT_CONSISTENCY_COLLISION_FAILED.format(source=source_label))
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
            expected_snapshot=self._current_consistency_snapshot(),
        )
        return self._open_consistency_preview(request, source, expected_target)

    def _recheck_active_consistency_preview(self) -> None:
        preview = self._active_consistency_preview
        if preview is None or not self._input_ready() or self._translating():
            return
        direction = self._payload.get("direction")
        if direction in ("en", "zh"):
            state = self._official_collision_state(preview.request.source, direction)
            if state == "failed":
                self.retry_official_collision_check(preview.request.source)
        fresh_request = clqa.ConsistencyPropagationRequest(
            kind=preview.request.kind,
            source=preview.request.source,
            chosen_target=preview.request.chosen_target,
            entry_id=preview.request.entry_id,
            raw_target=preview.request.raw_target,
            expected_target=preview.request.expected_target,
            entry_kind=preview.request.entry_kind,
            segment_indices=preview.request.segment_indices,
            expected_snapshot=self._current_consistency_snapshot(),
        )
        self._open_consistency_preview(fresh_request, preview.source_label, preview.target_label)

    def _cancel_active_consistency_preview(self) -> None:
        self._active_consistency_preview = None
        if hasattr(self, "consistency_card"):
            self.consistency_card.clear_preview()

    def _goto_official_term_finding(self, source_term: str) -> None:
        self.set_inspector_visible(True)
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
        preview = self._active_consistency_preview
        if preview is None or not self._input_ready() or self._translating():
            return
        if preview.snapshot.document_token is not None and preview.snapshot.document_token != self._document_token:
            self._cancel_active_consistency_preview()
            return
        personal_entries = self._termbase_store.entries if self._termbase_store.usable else ()
        official = self._collect_official_terms(personal_entries)
        direction = self._payload.get("direction")
        if direction not in ("en", "zh"):
            return
        current_snapshot = self._current_consistency_snapshot()
        if (
            preview.stale
            or current_snapshot != preview.snapshot
            or not self._entry_still_matches_preview(preview, personal_entries)
        ):
            self.consistency_card.mark_preview_stale()
            self._active_consistency_preview = self.consistency_card._active_preview
            self.status_label.setText(strings.MANUSCRIPT_CONSISTENCY_PREVIEW_STALE)
            return
        if clqa.find_official_term_collision(preview.request.source, direction, official) is not None:
            feedback = strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source=preview.source_label)
            self._consistency_feedback = feedback
            self._sync_active_consistency_preview(personal_entries=personal_entries, official=official)
            self.status_label.setText(feedback)
            return
        collision_state = self._collision_gate_state_for_request(
            preview.request, direction, personal_entries, official
        )
        if collision_state != "checked":
            if collision_state in ("unscheduled", "checking"):
                feedback = strings.MANUSCRIPT_CONSISTENCY_COLLISION_CHECKING.format(source=preview.source_label)
            elif collision_state == "unready":
                feedback = strings.MANUSCRIPT_CONSISTENCY_COLLISION_UNREADY.format(source=preview.source_label)
            else:
                feedback = strings.MANUSCRIPT_CONSISTENCY_COLLISION_FAILED.format(source=preview.source_label)
            self._consistency_feedback = feedback
            self._sync_active_consistency_preview(personal_entries=personal_entries, official=official)
            self.status_label.setText(feedback)
            return

        result, edit_outcome = self._controller.apply_consistency_preview(
            preview,
            selected_segments,
            personal_terms=personal_entries,
            official_terms=official,
            protected_segments=self._current_protected_segments(),
            document_token=self._document_token,
            can_display=self.target_edit.can_display,
            structured_envelope=self._workspace.structured,
            view_state=self._editor_state(),
        )
        if result.rejected:
            self.status_label.setText(strings.MANUSCRIPT_EDIT_REJECTED)
            return
        if result.applied == 0:
            if any(s.reason == "stale_selection" for s in result.skipped_segments):
                self.consistency_card.mark_preview_stale()
                self._active_consistency_preview = self.consistency_card._active_preview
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

        unchecked_count = max(0, len(preview.items) - result.applied)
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

        self._active_consistency_preview = None
        self.consistency_card.clear_preview()
        if edit_outcome.committed:
            written = self._tm_promote_segment_indexes_for_edits(list(result.edits))
            self._finish(edit_outcome, editors=True)
            self._capture_tm_promote_baselines(written)
            self._save_recovery_snapshot()
            self._update_controls()
        mapped_review_pairs = clqa.map_lqa_segments_to_review_pairs(
            self._payload["source"],
            self._payload["target"],
            applied_lqa_segments=result.applied_segments,
            applied_target_spans=tuple((start, end) for _seg, start, end in result.post_target_spans),
            alignments=self._payload.get("alignments"),
            pairs=self._current_pairs(),
        )
        self._last_applied_review_segments = mapped_review_pairs
        self._last_applied_revision = self._controller.document_revision
        self._last_applied_doc_token = self._document_token
        self._consistency_feedback = feedback
        self._refresh_consistency_lqa()
        self.status_label.setText(feedback)

    def _review_last_applied_consistency_segments(self) -> bool:
        """Explicit on-demand scoped re-review for segments changed by the last batch apply."""
        if not self._input_ready() or self._busy() or not self._api_client.is_configured:
            return False
        if (
            not self._last_applied_review_segments
            or self._last_applied_doc_token != self._document_token
            or self._last_applied_revision != self._controller.document_revision
        ):
            self._sync_review_changed_button()
            return False
        whole_document = self._review_changed_covers_whole_document()
        targets = self._last_applied_review_segments
        started = self._controller.start_scoped_review(targets)
        if not started:
            return False
        self._last_applied_review_segments = ()
        self._last_applied_revision = None
        self._last_applied_doc_token = None
        self._sync_review_changed_button()
        self.status_label.setText(
            strings.MANUSCRIPT_CONSISTENCY_REVIEW_WHOLE_STARTED
            if whole_document
            else strings.MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED_STARTED.format(n=len(targets))
        )
        return True

    def _refresh_my_terms(self) -> None:
        """The person's own terms found in the source text now on screen."""
        self._my_terms_timer.stop()
        personal_entries = self._termbase_store.entries if self._termbase_store.usable else ()
        official = self._collect_official_terms(personal_entries)
        self.my_terms.set_context_and_official_terms(
            self._payload["source"],
            self._payload["direction"],
            official,
            self._cached_official_collision,
        )
        # A derived refresh still to come ends in this same scan. Windows may
        # fire the two timers in either order.
        if not self._derived_timer.isActive():
            self._refresh_consistency_lqa(official=official, schedule_lookup=False)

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
        personal_entries = self._termbase_store.entries if self._termbase_store.usable else ()
        official = self._collect_official_terms(personal_entries)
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
            official_lookup=self._cached_official_collision,
            official_query_requester=self._request_official_collision,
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
            self._official_collision_extra_queries.clear()
            self._last_form_collision_query = None
        self._refresh_my_terms()
        if preview_entry and self._current_manuscript_identity() == origin_identity:
            self._open_termbase_entry_preview(preview_entry[-1], expected_identity=origin_identity)

    # -- translation memory (confirmed pairs, a reference) --------------------
    def show_tm_dialog(self, _checked: bool = False) -> None:
        """Manage the confirmed pairs; the listed candidates follow every change."""
        memory = self._translation_memory
        if memory is None:
            self.status_label.setText(strings.TM_PANEL_NO_MEMORY)
            return
        dialog = TranslationMemoryDialog(memory, self)
        dialog.changed.connect(self._refresh_tm_panel)
        dialog.exec()
        self._refresh_tm_panel()

    def set_service_meta(self, meta: MetaResult | None) -> None:
        """Update the live service metadata from ``GET /v1/meta``."""
        outcome = self._controller.provenance.set_service_meta(meta)
        if outcome.reset_capabilities:
            self._capabilities = None

    def _retire_dictionary_requests(self) -> None:
        self._controller.provenance.retire_requests()

    def begin_dictionary_identity_request(self) -> int:
        return self._controller.provenance.begin_identity_request()

    def apply_dictionary_identity(
        self, identity: "DictionaryIdentityResult | None", *, seq: int | None = None
    ) -> bool:
        return self._controller.provenance.apply_identity(identity, seq=seq)

    def _forget_service_dictionary(self) -> bool:
        return self._controller.provenance.forget_service_dictionary()

    def set_service_dictionary(self, identity: "DictionaryIdentityResult | None") -> None:
        self._controller.provenance.set_service_dictionary(identity)

    def _write_service_dictionary(self, identity: "DictionaryIdentityResult | None") -> None:
        self._controller.provenance._write_service_dictionary(identity)

    def clear_live_provenance(self, *, seq: int | None = None) -> bool:
        return self._controller.provenance.clear_live_provenance(seq=seq)

    def _drop_conflicting_review_dictionary(self, revision: str | None) -> bool:
        return self._controller.provenance._drop_conflicting_review_dictionary(revision)

    def _record_live_review_dictionary(self, dictionary: Mapping[str, Any] | None) -> None:
        self._controller.provenance.record_live_review_dictionary(dictionary)

    def reset_for_credential_change(self) -> None:
        """Clear live service provenance and advance both review generations so
        in-flight requests issued under the previous credential cannot commit."""
        self._controller.provenance.reset_for_credential_change()
        self._clear_transient_views()
        self._controller.invalidate_provenance_for_credential_change()
        # The credential names which dictionary answers, not just which
        # server: cached official-term results belong to the old one.
        self._official_collision_revision = None
        self._reset_official_collision_state(clear_cache=True, clear_extra=True)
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
        # A capability can arrive after the first collection (a remote probe
        # answers later): full-dictionary collision checking turns on then,
        # so the terms already in this manuscript have to be checked instead
        # of staying on the session index.
        if (
            capabilities is not None
            and oc.CAPABILITY_OFFICIAL_TERM_COLLISIONS in capabilities
            and (
                previous is None
                or oc.CAPABILITY_OFFICIAL_TERM_COLLISIONS not in previous
            )
        ):
            ready, revision = self._sync_official_collision_state()
            if ready:
                personal_entries = (
                    self._termbase_store.entries
                    if self._termbase_store.usable
                    else ()
                )
                self._schedule_pending_official_collisions(
                    revision, personal_entries
                )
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

    def _active_segment_index(self) -> int | None:
        pairs = self._current_pairs()
        if not pairs:
            return None
        pair = self._current_segment()
        if pair is not None:
            for idx, candidate in enumerate(pairs):
                if candidate is pair or candidate.source.core_start == pair.source.core_start:
                    return idx
        side = self._caret_side
        return self._pair_index_at(pairs, side, self._caret_offset(side))

    def _record_prompt_references(self, record: knowledge.PromptReferenceRecord) -> None:
        if record.scope == "segment" and record.segment_index is not None:
            self._segment_prompt_refs[record.segment_index] = record
            self._prompt_ref_scope = "segment"
        else:
            self._document_prompt_ref = record
            self._prompt_ref_scope = "document"
        self._render_prompt_references()
        if hasattr(self, "my_terms"):
            self._refresh_my_terms()

    def _clear_prompt_references(self) -> None:
        self._document_prompt_ref = None
        self._segment_prompt_refs.clear()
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

    def _render_prompt_references(self) -> None:
        if not hasattr(self, "prompt_references_panel"):
            return
        active_seg_idx = self._active_segment_index() if self._segment_prompt_refs else None
        seg_record = (
            self._segment_prompt_refs.get(active_seg_idx)
            if active_seg_idx is not None
            else None
        )
        if seg_record is None and self._segment_prompt_refs:
            active_seg_idx, seg_record = next(reversed(self._segment_prompt_refs.items()))
        doc_record = self._document_prompt_ref

        if self._prompt_ref_scope == "segment" and seg_record is not None:
            chosen = seg_record
            active_scope = "segment"
        elif doc_record is not None:
            chosen = doc_record
            active_scope = "document"
        elif seg_record is not None:
            chosen = seg_record
            active_scope = "segment"
        else:
            chosen = None
            active_scope = "document"

        self.prompt_references_panel.set_scope_options(
            has_document=doc_record is not None,
            segment_index=active_seg_idx if seg_record is not None else None,
            active_scope=active_scope,
        )
        if chosen is None:
            self.prompt_references_panel.clear_record()
            return
        if chosen.scope == "segment":
            pairs = self._current_pairs()
            idx = chosen.segment_index
            if idx is not None and 0 <= idx < len(pairs):
                pair = pairs[idx]
                seg_src = self._payload["source"][pair.source.core_start:pair.source.core_end]
                seg_tgt = self._payload["target"][pair.target.core_start:pair.target.core_end]
                stale = chosen.is_stale(
                    source_text=seg_src,
                    target_text=seg_tgt,
                    document_revision=None,
                )
            else:
                stale = True
        else:
            stale = chosen.is_stale(
                source_text=self._payload["source"],
                target_text=self._payload["target"],
                document_revision=self._document_revision,
            )
        self.prompt_references_panel.set_record(chosen, stale=stale)

    def _terms_db_revision(self) -> str | None:
        return self._controller.provenance.terms_db_revision()

    def _game_version(self) -> str | None:
        return self._controller.provenance.game_version()

    def _active_segment_pair(self):
        """The segment the memory is read for: the selected row, else the caret's."""
        pairs = self._current_pairs()
        if not pairs:
            return None
        pair = self._current_segment()
        if pair is not None:
            return pair
        side = self._caret_side
        return pairs[self._pair_index_at(pairs, side, self._caret_offset(side))]

    @staticmethod
    def _memory_text(text: str) -> str | None:
        """A text the store can hold, or None where it cannot.

        The store refuses a blank value and one longer than ``SOURCE_SCALARS``;
        such a neighbour is no context it can hash, which is what None means
        here. Passing the text anyway would raise a refused-value error, and the
        workbench would report the memory file as broken.
        """
        return text if text.strip() and len(text) <= tm.SOURCE_SCALARS[1] else None

    def _active_segment_context(self) -> ActiveSegment | None:
        """The active segment's texts and neighbours, as the memory wants them."""
        pair = self._active_segment_pair()
        if pair is None:
            return None
        pairs = self._current_pairs()
        source, target = self._payload["source"], self._payload["target"]
        index = pair.index

        def core(text: str, region) -> str:
            return text[region.core_start:region.core_end]

        def neighbour(position: int) -> tuple[str | None, bool]:
            if not 0 <= position < len(pairs):
                return None, False
            text = core(source, pairs[position].source)
            if not text.strip():
                return None, False
            if len(text) > tm.SOURCE_SCALARS[1]:
                return None, True
            return text, False

        prev_text, prev_unhashable = neighbour(index - 1)
        next_text, next_unhashable = neighbour(index + 1)
        return ActiveSegment(
            source=core(source, pair.source),
            target=core(target, pair.target),
            direction=self._payload["direction"],
            prev_source=prev_text,
            next_source=next_text,
            prev_unhashable=prev_unhashable,
            next_unhashable=next_unhashable,
            terms_db_revision=self._terms_db_revision(),
            game_version=self._game_version(),
        )

    def _refresh_tm_panel(self) -> None:
        """Re-read the memory for the active segment. Reads only."""
        self._tm_timer.stop()
        # A refresh for the same segment (the caret pause landing just after
        # a confirmation) must not flash-hide the offer it just produced;
        # only an actual segment switch drops it.
        if self._tm_promote_candidate is not None and self._tm_promote_segment_identity() != self._tm_promote_segment:
            self._hide_tm_promote_bar()
        # A fill plan belongs to the text it counted; a refresh is a new reading.
        self._tm_fill_plan = []
        self.tm_panel.set_context(self._active_segment_context())
        self._render_prompt_references()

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
        pair = self._active_segment_pair()
        if pair is None:
            self.status_label.setText(strings.TM_PANEL_APPLY_NO_SEGMENT)
            return
        text = match.entry.target_text
        raw = self._payload["target"]
        start, end = pair.target.core_start, pair.target.core_end
        if start == end:
            # An untranslated segment: this is a fill, and a fill is what tells
            # the alignment which entry it completes (remap_for_target_fill). A
            # plain splice here would leave that entry's target empty and the
            # segment would come back as needing a manual split.
            left = "\n\n" if start > 0 and raw[start - 1] not in WHITESPACE else ""
            right = "\n\n" if start < len(raw) and raw[start] not in WHITESPACE else ""
            inserted = left + text + right
            changed = raw[:start] + inserted + raw[start:]
            fill_start = start + len(left)
            remap = remap_for_target_fill(self._payload["alignments"], self._payload["source"], changed,
                                          pair.source.start, pair.source.end, start,
                                          fill_start, fill_start + len(text), len(inserted))
            edit = ("target", start, start, len(inserted))
        else:
            changed = raw[:start] + text + raw[end:]
            remap = remap_splice(self._payload["alignments"], "target", self._payload["source"], changed,
                                 start, end, len(text))
            edit = ("target", start, end, len(text))
        if not self.target_edit.can_display(changed):
            self.status_label.setText(strings.MANUSCRIPT_EDIT_REJECTED)
            return
        value = self._draft_snapshot()
        value["target"] = changed
        value["alignments"] = remap.alignments
        self._controller.edits.landing = self._controller.edits.adoption(
            raw, changed, [edit], [(start, edit[2], text, pair.source.core_start, pair.source.core_end)])
        self._apply_edit(value, edits=[edit], remap=remap)
        self._capture_tm_promote_baselines({pair.index})
        if match.needs_recheck:
            self.status_label.setText(strings.TM_PANEL_APPLIED_RECHECK.format(
                reasons="、".join(stale_labels(match.stale_reasons))))
        else:
            self.status_label.setText(strings.TM_PANEL_APPLIED)
        self._update_controls()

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
        # Flush a pending caret-follow before reading the active segment:
        # it may switch the segment, and the confirmation, the candidate
        # and the baseline update must all use the one segment it settles on.
        if self._caret_timer.isActive():
            self._caret_timer.stop()
            self._follow_caret()
        active = self._active_segment_context()
        if active is None:
            self.status_label.setText(strings.TM_PANEL_CONFIRM_NO_SEGMENT)
            return
        if not active.source.strip() or not active.target.strip():
            self.status_label.setText(strings.TM_PANEL_CONFIRM_EMPTY)
            return
        if len(active.source) > tm.SOURCE_SCALARS[1]:
            self.status_label.setText(strings.TM_PANEL_CONFIRM_TOO_LONG.format(
                length=len(active.source), max=tm.SOURCE_SCALARS[1]))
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
        self._refresh_tm_panel()
        self.status_label.setText(strings.TM_PANEL_CONFIRMED.format(count=entry.use_count))
        self._offer_term_promotion(active)

    # -- one-click promotion of a confirmed edit into the personal termbase ----

    def _capture_tm_promote_baselines(self, segment_indexes: set[int] | None = None) -> None:
        """Remember segments' current targets as their pre-edit baselines.

        Keyed by segment identity ``(index, source core)``, so two segments
        with the same source text never share a baseline: confirming one
        cannot lend its confirmed text to the other. With no argument every
        baseline is recaptured (a document was opened or a whole side was
        replaced); with segment indexes only those segments refresh, so a
        machine write to one segment never washes another segment's
        unconfirmed manual edit out of its baseline.
        """
        pairs = self._current_pairs()
        source, target = self._payload["source"], self._payload["target"]
        captured: dict[tuple[int, str], str] = {}
        ambiguous: set[tuple[int, str]] = set()
        for pair in pairs:
            if segment_indexes is not None and pair.index not in segment_indexes:
                continue
            src = source[pair.source.core_start:pair.source.core_end]
            if not src.strip():
                continue
            key = (pair.index, src)
            tgt = target[pair.target.core_start:pair.target.core_end]
            if key in captured and captured[key] != tgt:
                ambiguous.add(key)
            captured[key] = tgt
        for key in ambiguous:
            captured.pop(key, None)
        if segment_indexes is None:
            self._tm_promote_baselines = captured
        else:
            self._tm_promote_baselines = {
                key: text for key, text in self._tm_promote_baselines.items() if key[0] not in segment_indexes
            }
            self._tm_promote_baselines.update(captured)

    def _tm_promote_segment_identity(self) -> tuple[int, str] | None:
        """The active segment's baseline/offer identity, or None without a segment."""
        pair = self._active_segment_pair()
        if pair is None:
            return None
        source = self._payload["source"]
        return (pair.index, source[pair.source.core_start:pair.source.core_end])

    def _tm_promote_segment_indexes_for_edits(self, edits) -> set[int]:
        """Segment indexes a set of target edits touches, read before they land."""
        indexes: set[int] = set()
        pairs = self._current_pairs()
        for edit in edits or []:
            if not edit or edit[0] != "target":
                continue
            start, end = int(edit[1]), int(edit[2])
            for pair in pairs:
                if start <= pair.target.core_end and pair.target.core_start <= end:
                    indexes.add(pair.index)
        return indexes

    def _tm_promote_term_references(self, active: ActiveSegment) -> list[tuple[str, str]]:
        """Known ``(source, target)`` pairs for this segment, for aligning the edit."""
        references: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def offer(source_text: str, target_text: str) -> None:
            key = (source_text, target_text)
            if source_text and target_text and key not in seen:
                seen.add(key)
                references.append(key)

        records = []
        pair = self._active_segment_pair()
        if pair is not None:
            records.append(self._segment_prompt_refs.get(pair.index))
        records.append(self._document_prompt_ref)
        for record in records:
            if record is None or record.references is None:
                continue
            for item in record.references.items:
                if item.kind != "memory_reference":
                    offer(item.source, item.en if active.direction == "en" else item.zh)
        if self._report is not None:
            for finding in self._report.get("findings") or ():
                source_span = finding.get("source_span") or {}
                target_span = finding.get("target_span") or {}
                source_text, target_text = source_span.get("text"), target_span.get("text")
                if isinstance(source_text, str) and isinstance(target_text, str):
                    offer(source_text, target_text)
        return references

    def _offer_term_promotion(self, active: ActiveSegment) -> None:
        """After a successful confirmation, offer one clean lexical save.

        Runs after the panel refresh, so the refresh's own cleanup cannot hide
        the bar it is about to show. The confirmed text becomes the new
        baseline either way: confirming the same text again offers nothing.
        """
        identity = self._tm_promote_segment_identity()
        before = self._tm_promote_baselines.get(identity) if identity is not None else None
        if identity is not None:
            self._tm_promote_baselines[identity] = active.target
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
        self._tm_promote_segment = identity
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

    def _classify_reuse(self, sources: list[str]) -> list[tm.TmSegmentClassification | None]:
        """Classify the segments the store can hold, keeping each one's neighbours.

        ``classify_segments_for_tm`` refuses a blank or over-long source (a value
        it cannot store, which is not a broken file), so those segments are
        skipped and the rest are classified in runs. Each run is given its
        neighbours explicitly: a skipped neighbour cannot be hashed by the store
        either, so it is passed as none - the truth about the context - instead
        of the text that would be refused.
        """
        def readable(text: str) -> bool:
            return self._memory_text(text) is not None

        def neighbour(index: int) -> tuple[str | None, bool]:
            if not 0 <= index < len(sources):
                return None, False
            text = sources[index]
            if not text.strip():
                return None, False
            if len(text) > tm.SOURCE_SCALARS[1]:
                return None, True
            return text, False

        classes: list[tm.TmSegmentClassification | None] = [None] * len(sources)
        run: list[int] = []

        def flush() -> None:
            if not run:
                return
            items = []
            for index in run:
                prev_src, prev_unhashable = neighbour(index - 1)
                next_src, next_unhashable = neighbour(index + 1)
                items.append({
                    "source": sources[index],
                    "prev_source": prev_src,
                    "next_source": next_src,
                    "prev_unhashable": prev_unhashable,
                    "next_unhashable": next_unhashable,
                })
            found = self._translation_memory.classify_segments_for_tm(
                items,
                self._payload["direction"],
                current_terms_db_revision=self._terms_db_revision(),
                current_game_version=self._game_version(),
            )
            for index, item in zip(run, found):
                classes[index] = item
            run.clear()

        for position, text in enumerate(sources):
            if readable(text):
                run.append(position)
            else:
                flush()
        flush()
        return classes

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
        pairs = self._current_pairs()
        if not pairs:
            self.status_label.setText(strings.TM_PANEL_CHECK_EMPTY)
            return
        source = self._payload["source"]
        sources = [source[pair.source.core_start:pair.source.core_end] for pair in pairs]
        if all(not text.strip() for text in sources):
            self.status_label.setText(strings.TM_PANEL_CHECK_NO_SOURCE)
            return
        try:
            classes = self._classify_reuse(sources)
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
        skipped = len(classes) - len(classified)
        self._tm_fill_plan = []
        # Only a segment with no translation at all: filling one that has
        # text would replace somebody's work without them choosing it.
        bare = [(item, pair) for item, pair in zip(classes, pairs)
                if item is not None and item.status == tm.TM_STATUS_CONTEXT_EXACT_FRESH
                and pair.target.core_end <= pair.target.core_start]
        held = translations_of(self._controller.edits.ownership,
                               [(pair.source.core_start, pair.source.core_end) for _, pair in bare])
        for (item, pair), translation in zip(bare, held):
            if translation != ():
                continue
            text = item.match.entry.target_text if item.match is not None else ""
            if text.strip():
                self._tm_fill_plan.append((pair.target.core_start, pair.target.core_end, text,
                                           pair.source.start, pair.source.end))
        self.tm_panel.show_reuse(ReuseSummary(fresh=fresh, stale=stale, unmatched=unmatched,
                                              fillable=len(self._tm_fill_plan), skipped=skipped))
        note = strings.TM_PANEL_CHECK_SUMMARY.format(fresh=fresh, stale=stale, unmatched=unmatched)
        if skipped:
            note += strings.TM_PANEL_CHECK_SKIPPED.format(n=skipped, max=tm.SOURCE_SCALARS[1])
        self.status_label.setText(note)

    def _fill_from_memory(self) -> None:
        """Fill the empty targets the reuse check certified, as one undoable edit."""
        if not self._input_ready():
            return
        if not self._tm_fill_plan:
            self.status_label.setText(strings.TM_PANEL_CHECK_NOTHING)
            return
        # Target position, then the source position: several untranslated
        # segments can share one target offset, and sorting on the translation
        # text would write them in the wrong order (and fail the fill remap).
        plan = sorted(self._tm_fill_plan, key=lambda item: (item[0], item[1], item[3], item[4]))
        raw = self._payload["target"]
        source = self._payload["source"]
        changed, edits, combined_remap = build_target_fill_transaction(
            source,
            raw,
            self._payload["alignments"],
            plan,
            separate_paragraphs=False,
        )
        if not self.target_edit.can_display(changed):
            self.status_label.setText(strings.MANUSCRIPT_EDIT_REJECTED)
            return
        value = self._draft_snapshot()
        value["target"] = changed
        value["alignments"] = combined_remap.alignments
        written = self._tm_promote_segment_indexes_for_edits(edits)
        self._controller.edits.landing = self._controller.edits.adoption(raw, changed, edits, plan)
        self._apply_edit(value, edits=edits, remap=combined_remap)
        self._capture_tm_promote_baselines(written)
        self._tm_fill_plan = []
        self.tm_panel.clear_reuse()
        l1_started = self._controller.start_structure_check(restart=True)
        if l1_started:
            progress = strings.TM_PANEL_CHECK_FILLED_CHECKING.format(n=len(plan))
            self.status_label.setText(progress)
            self._controller.note_structure_progress(progress)
        elif self._controller.structure_known_unavailable():
            self.status_label.setText(strings.TM_PANEL_CHECK_FILLED_UNAVAILABLE.format(n=len(plan)))
        else:
            self.status_label.setText(strings.TM_PANEL_CHECK_FILLED.format(n=len(plan)))
        self._update_controls()

    def _promote_from_term_finding(self) -> None:
        if not self._input_ready():
            return
        index = self.current_finding_index()
        if self._report is None or not 0 <= index < len(self._report["findings"]):
            return
        finding = self._report["findings"][index]
        direction = self._payload["direction"]
        source_text = (finding.get("source_span") or {}).get("text") or ""
        target_text = self.replacement_edit.text().strip()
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
        decision = sessions.decision_for(issue, self._controller.decision_index())
        option = self._selected_option(issue)
        if self.adjust_area.isVisible() and self.adjust_edit.toPlainText().strip():
            target_text = self.adjust_edit.toPlainText().strip()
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
            match = self._search_controller.current_match()
            if match is not None:
                if match.side == "source":
                    source_selected = match.text.strip()
                else:
                    target_selected = match.text.strip()
            elif self.track_stack.currentIndex() == TRACK_SEMANTIC and self._current_issue() is not None:
                self._promote_from_semantic_issue()
                return
            elif self.track_stack.currentIndex() == TRACK_TERMS and 0 <= self.current_finding_index() < (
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

    def _refresh_conflicts(self) -> None:
        history = sr.parts_of(self._payload).history if self._history_removal else []
        if len(history) <= MAX_SEGMENT_CHOICE_HISTORY:
            self._history_removal, history = False, []
        if history:
            # The same list, for a save refused because the choice history is
            # over its cap: the owner removes entries until it fits.
            self._conflict_indexes = list(range(len(history)))
            self.conflict_label.setText(strings.MANUSCRIPT_HISTORY_FULL.format(
                count=len(history), limit=MAX_SEGMENT_CHOICE_HISTORY))
            self.remove_choice_button.setText(strings.MANUSCRIPT_REMOVE_HISTORY_CHOICE)
            self.conflict_list.set_rows([
                ReviewRow(
                    text=strings.MANUSCRIPT_HISTORY_ITEM.format(
                        number=number, text=entry["source_span"]["text"], choice=self._describe_choice(entry)
                    )
                )
                for number, entry in enumerate(history, 1)
            ])
            for widget in (self.conflict_label, self.conflict_list, self.remove_choice_button):
                widget.setVisible(True)
            self.resolve_conflicts_save_button.setVisible(False)
            self.export_prose_button.setVisible(False)
            self.set_inspector_visible(True)
            self._update_controls()
            return
        self.conflict_label.setText(strings.MANUSCRIPT_CHOICES_CONFLICT)
        self.remove_choice_button.setText(strings.MANUSCRIPT_REMOVE_CHOICE)
        groups = choice_conflict_groups(self._payload) if self._conflict_mode else []
        remaining_duplicates = 0
        if self._conflict_mode and not groups:
            _, remaining_duplicates = sanitize_duplicate_choices(self._payload)
        has_conflicts = self._conflict_mode and (bool(groups) or remaining_duplicates > 0)
        self._conflict_indexes = [index for group in groups for index in group]
        conflict_rows: list[ReviewRow] = []
        for group_number, group in enumerate(groups, 1):
            for index in group:
                choice = self._payload["choices"][index]
                span = choice["source_span"]
                start, end = int(span["start"]), int(span["end"])
                decision = strings.MANUSCRIPT_CHOICE_NOT_TERM
                if choice["choice"] == "official_pair":
                    decision = strings.MANUSCRIPT_CHOICE_OFFICIAL.format(**choice["candidate"])
                context = choice["source"][max(0, start - 16):end + 16]
                context = context.replace("\r\n", " ↵ ").replace("\n", " ↵ ").replace("\r", " ↵ ")
                conflict_rows.append(
                    ReviewRow(
                        text=strings.MANUSCRIPT_CHOICE_ITEM.format(
                            group=group_number, number=index + 1, decision=decision, context=context,
                            start=start + 1, end=end,
                        )
                    )
                )
        self.conflict_list.set_rows(conflict_rows)
        self.conflict_label.setVisible(has_conflicts)
        self.conflict_list.setVisible(bool(groups))
        self.remove_choice_button.setVisible(bool(groups))
        self.resolve_conflicts_save_button.setVisible(has_conflicts)
        self.export_prose_button.setVisible(has_conflicts)
        if has_conflicts:
            self.set_inspector_visible(True)
        self._update_controls()

    def _remove_conflicting_choice(self) -> None:
        if not self._input_ready():
            return
        row = self.conflict_list.currentRow()
        if not 0 <= row < len(self._conflict_indexes):
            return
        if self._history_removal:
            self._apply_parts_edit(self._controller.remove_history_choice(row),
                                   strings.MANUSCRIPT_HISTORY_CHOICE_REMOVED)
            self._refresh_conflicts()
            self.conflict_list.setCurrentRow(min(row, self.conflict_list.count() - 1))
            return
        self._commit(self._controller.remove_choice(self._conflict_indexes[row]), editors=True)
        self.status_label.setText(strings.MANUSCRIPT_CHOICE_REMOVED)

    def _resolve_conflicting_choices_and_save(self, _checked: bool = False) -> bool:
        """Undoably drop colliding historical choices and save the manuscript."""
        if not self._input_ready():
            return False
        outcome = self._controller.resolve_conflicting_choices_for_save()
        self._conflict_mode = False
        if outcome.committed:
            self._commit(outcome, editors=False)
        self._refresh_conflicts()
        saved = self.save_document()
        if saved and outcome.committed:
            self.status_label.setText(strings.MANUSCRIPT_CONFLICTS_RESOLVED_SAVED)
        return saved

    def export_prose(self, _checked: bool = False) -> bool:
        """Export current source and target prose as plain UTF-8 text (.txt)."""
        if not self._input_ready():
            return False
        name, _ = QFileDialog.getSaveFileName(
            self, strings.MANUSCRIPT_EXPORT_PROSE, "wuwaterm-prose.txt", strings.MANUSCRIPT_PROSE_FILTER
        )
        if not name:
            return False
        destination = Path(name)
        if self._path is not None and destination.resolve() == self._path.resolve():
            self.status_label.setText(strings.MANUSCRIPT_EXPORT_PROSE_OVER_MANUSCRIPT)
            return False
        try:
            atomic_write_bytes(destination, build_prose_export(self._payload))
        except OSError as exc:
            self.status_label.setText(strings.MANUSCRIPT_EXPORT_PROSE_FAILED.format(reason=str(exc)))
            return False
        self.status_label.setText(strings.MANUSCRIPT_EXPORT_PROSE_DONE)
        return True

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
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        profiles = dialog.profiles()
        if profiles == before:
            return
        # The whole draft, not just the profiles: merge_draft drops every
        # long-mode part a partial value does not carry.
        value = self._draft_snapshot()
        value["entity_profiles"] = profiles
        self._apply_edit(value, editors_already_updated=True)
        self.status_label.setText(strings.ENTITY_PROFILES_SAVED.format(count=len(profiles))
                                  if profiles else strings.ENTITY_PROFILES_CLEARED)

    def save_compatible_copy(self, _checked: bool = False) -> bool:
        """Write a copy for older clients; the open manuscript is not touched.

        ``entity_profiles`` is always dropped. The v6 copy keeps the skeleton
        and the protection, the v5 copy drops them too; either way the writer
        picks the lowest format that holds what is left.
        """
        if not self._input_ready():
            return False
        box = QMessageBox(self)
        box.setWindowTitle(strings.MANUSCRIPT_SAVE_COMPATIBLE_COPY_TITLE)
        box.setText(strings.MANUSCRIPT_SAVE_COMPATIBLE_COPY_QUESTION)
        v6_button = box.addButton(strings.MANUSCRIPT_SAVE_COMPATIBLE_COPY_V6, QMessageBox.ButtonRole.AcceptRole)
        v5_button = box.addButton(strings.MANUSCRIPT_SAVE_COMPATIBLE_COPY_V5, QMessageBox.ButtonRole.AcceptRole)
        box.addButton(strings.CANCEL_BUTTON, QMessageBox.ButtonRole.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked is v6_button:
            return self.write_compatible_copy(COMPATIBLE_COPY_V6)
        if clicked is v5_button:
            return self.write_compatible_copy(COMPATIBLE_COPY_V5)
        return False

    def write_compatible_copy(self, target: str) -> bool:
        """Ask for a destination and write the compatible copy there."""
        default_name = ("wuwaterm-manuscript-v6-compatible.json" if target == COMPATIBLE_COPY_V6
                        else "wuwaterm-manuscript-compatible.json")
        name, _ = QFileDialog.getSaveFileName(
            self, strings.MANUSCRIPT_SAVE_COMPATIBLE_COPY_TITLE, default_name,
            strings.MANUSCRIPT_SAVE_COMPATIBLE_COPY_FILTER,
        )
        if not name:
            return False
        destination = Path(name)
        if self._path is not None and destination.resolve() == self._path.resolve():
            self.status_label.setText(strings.MANUSCRIPT_SAVE_COMPATIBLE_COPY_OVER_MANUSCRIPT)
            return False
        copy = compatible_copy_payload(self._payload, target)
        copy["alignments"] = self._controller.translator.alignments_for_file(stateless=True)
        # The copy follows the saved text: its semantic texts and, for the v6
        # target, its protection are the ones the open document would write.
        if "semantic_decisions" in copy:
            copy["semantic_texts"] = self._semantic_texts(copy)
        if target == COMPATIBLE_COPY_V6:
            protection = paragraph_protection_of(self._controller.edits.ownership, self._protecting())
            if len(protection) > MAX_PROTECTED_PARAGRAPHS:
                self.status_label.setText(strings.MANUSCRIPT_SAVE_COMPATIBLE_COPY_V6_TOO_MANY_PROTECTED)
                return False
            if protection:
                copy["paragraph_protection"] = protection
            else:
                copy.pop("paragraph_protection", None)
        try:
            # One serialization: it is also what the format is read from, and
            # the bytes written are exactly those (up to 44 MiB of manuscript).
            content = serialize_workfile(copy)
            written_format = parse_workfile(content)["format"]
            atomic_write_bytes(destination, content.encode("utf-8"))
        except (WorkfileError, OSError) as exc:
            self.status_label.setText(strings.MANUSCRIPT_SAVE_COMPATIBLE_COPY_FAILED.format(reason=str(exc)))
            return False
        self.status_label.setText(strings.MANUSCRIPT_SAVE_COMPATIBLE_COPY_DONE.format(
            format=written_format, path=destination.name))
        return True

    def confirm_discard(self) -> bool:
        if not self._input_ready():
            return False
        if self._payload == self._saved_payload:
            return True
        box = QMessageBox(self)
        box.setWindowTitle(strings.MANUSCRIPT_UNSAVED_TITLE)
        box.setText(strings.MANUSCRIPT_UNSAVED_QUESTION)
        box.setStandardButtons(QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel)
        box.button(QMessageBox.StandardButton.Save).setText(strings.MANUSCRIPT_SAVE)
        box.button(QMessageBox.StandardButton.Discard).setText(strings.MANUSCRIPT_DISCARD)
        box.button(QMessageBox.StandardButton.Cancel).setText(strings.CANCEL_BUTTON)
        result = box.exec()
        if result == QMessageBox.StandardButton.Save:
            return self.save_document()
        return result == QMessageBox.StandardButton.Discard

    def save_document(self, _checked: bool = False, *, save_as: bool = False) -> bool:
        if not self._input_ready():
            return False
        path = None if save_as else self._path
        if path is None:
            name, _ = QFileDialog.getSaveFileName(self, strings.MANUSCRIPT_SAVE_AS, "", strings.MANUSCRIPT_FILE_FILTER)
            if not name:
                return False
            path = Path(name)
        if "semantic_decisions" in self._payload:
            self._payload["semantic_texts"] = self._semantic_texts(self._payload)
        # Records follow the text being saved; the selected segment becomes
        # progress.current only now, so navigating alone never looked edited.
        self._records()
        payload = self._payload
        parts = sr.parts_of(payload)
        cursor = self._segment_cursor
        # v6: anchor the protection and the skeleton on a copy, so a failed save
        # (over a cap, a duplicate choice) leaves the open draft exactly as it
        # was. The memory state changes only after the file is written.
        to_write = _copy_payload(payload)
        to_write["alignments"] = self._controller.translator.alignments_for_file()
        edits = self._controller.edits
        state = encode(edits.ownership, edits.inferred, draft=False)
        protection, state = listed_protection(
            paragraph_protection_of(edits.ownership, self._protecting()),
            state,
            to_write["source"],
            to_write["target"],
        )
        to_write["translation_state"] = state
        if protection:
            to_write["paragraph_protection"] = protection
        else:
            to_write.pop("paragraph_protection", None)
        if self._workspace.structured is not None:
            to_write["format_envelope"] = format_envelope_payload(self._workspace.structured)
        try:
            written, adopted_parts, features = save_manuscript_file(
                path, to_write, segment_cursor=cursor, writer=save_workfile
            )
        except WorkfileError as exc:
            if exc.code == "workfile_duplicate_choices":
                self._conflict_mode = True
                self._refresh_conflicts()
                self.status_label.setText(strings.MANUSCRIPT_CHOICES_CONFLICT)
            else:
                self.status_label.setText(strings.MANUSCRIPT_SAVE_FAILED.format(reason=str(exc)))
                if len(parts.history) > MAX_SEGMENT_CHOICE_HISTORY:
                    self._history_removal = True
                    self._refresh_conflicts()
            return False
        except OSError as exc:
            self.status_label.setText(strings.MANUSCRIPT_SAVE_FAILED.format(reason=str(exc)))
            return False
        if parts.segments and cursor is not None and 0 <= cursor < len(parts.segments):
            self._put_parts(sr.set_current(parts, cursor))
        for key in ("semantic_decisions", "semantic_texts", "semantic_history", "format_envelope",
                    "paragraph_protection", "entity_profiles"):
            # An empty one of these three is the same file state as no key.
            empty = key in ("format_envelope", "paragraph_protection", "entity_profiles") and not written.get(key)
            if key in written and not empty:
                self._payload[key] = written[key]
            else:
                self._payload.pop(key, None)
        if features:
            self._payload["review_features"] = list(features)
        else:
            self._payload.pop("review_features", None)
        if adopted_parts.segments is not sr.parts_of(self._payload).segments:
            self._put_parts(adopted_parts)
        self._conflict_mode = False
        self._refresh_conflicts()
        self._workspace.mark_saved(path, self._payload)
        self._recovery_timer.stop()
        self._clear_recovery_draft()
        self.status_label.setText(strings.MANUSCRIPT_SAVE_DONE)
        self._update_controls()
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
        def read_candidate() -> dict:
            value = load_workfile(name)
            if not self.source_edit.can_display(value["source"]) or not self.target_edit.can_display(value["target"]):
                raise ValueError(strings.MANUSCRIPT_UNSUPPORTED_TEXT)
            return value
        if self._is_report_file(Path(name)):
            self.status_label.setText(strings.MANUSCRIPT_REPORT_NOT_MANUSCRIPT)
            return False
        try:
            read_candidate()
        except (OSError, WorkfileError, ValueError) as exc:
            self.status_label.setText(strings.MANUSCRIPT_OPEN_FAILED.format(reason=str(exc)))
            return False
        if not self.confirm_discard():
            return False
        # Saving the dirty draft may have overwritten the selected file. Read
        # again so the restored draft and the saved baseline reflect disk.
        try:
            value = read_candidate()
        except (OSError, WorkfileError, ValueError) as exc:
            self.status_label.setText(strings.MANUSCRIPT_OPEN_FAILED.format(reason=str(exc)))
            return False
        stated = "translation_state" in value  # only v8 has it, and there null is damage
        state = value.pop("translation_state", None)
        read = None if state is None else decode(state, value["source"], value["target"])
        self._replace_document(value, (value.get("progress") or {}).get("current"), read)
        # The loaded texts are the versions on-file decisions usually refer to;
        # keep them so an edit before the next review does not lose them.
        self._controller.reset_known_texts(value)
        # A file this client wrote normalizes to itself; anything else is
        # mapped now, before the baseline, so opening never looks edited.
        self._records()
        structured, v6_notice = self._adopt_v6_state(value, stated=read is not None)
        self._workspace.mark_opened(Path(name), self._payload, structured)
        self._refresh_subtitle_qa()
        self._recovery_timer.stop()
        self._clear_recovery_draft()
        self._set_review_state("history" if value["history"] else "none")
        # Saved segment results show as saved: nothing is sent until a review.
        self._show_segment_term_report()
        unreadable = strings.MANUSCRIPT_STATE_UNREADABLE if stated and read is None else ""
        self.status_label.setText((v6_notice or strings.MANUSCRIPT_OPENED) + unreadable)
        self._update_controls()
        self.documentOpened.emit(name)
        return True

    def _adopt_v6_state(self, value: dict, *, stated: bool = False) -> tuple[sf.StructuredEnvelope | None, str | None]:
        """Resolve a v6 file's protection and skeleton against this draft.

        Protection is carried over losslessly (exact index, then a unique hash
        relocation, then a downgrade to manual). The skeleton is activated only
        when it re-parses to exactly the stored digests, slot count and columns
        and both texts are displayable; otherwise it stays rejected with a
        notice, and the bilingual source and target open as usual.
        """
        if not self._payload.get("entity_profiles"):
            # An empty v7 list and an absent key are the same file state; the
            # draft keeps only the non-empty one, so an undo never leaves the
            # document looking edited against a baseline that held [] (the v6
            # protection below is normalized the same way).
            self._payload.pop("entity_profiles", None)
        protection = restore_paragraph_protection(value.get("paragraph_protection"), value["target"])
        if stated:
            self._controller.edits.ownership = open_protection(
                self._controller.edits.ownership, protection, stated=True,
            )
        if "format_envelope" not in value and "paragraph_protection" not in value:
            return None, None
        if protection:
            self._payload["paragraph_protection"] = protection
        else:
            self._payload.pop("paragraph_protection", None)
        stored = value.get("format_envelope")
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
        value = empty_workfile()
        self._replace_document(value, None)
        self._controller.reset_known_texts()
        self._workspace.mark_new(_copy_payload(value))
        self._refresh_subtitle_qa()
        self._recovery_timer.stop()
        self._clear_recovery_draft()
        self._set_review_state("none")
        self._update_controls()
        return True

    def _replace_document(self, value: dict, cursor: int | None,
                          read: tuple[Document, bool] | None = None) -> None:
        """Leave the open manuscript and hold ``value`` in its place: the one
        way opening and New replace the whole document."""
        self.documentLeaving.emit()
        self._clear_transient_views()
        self._document_token += 1
        self._controller.edits.forget_ownership()
        self._active_consistency_preview = None
        self._last_applied_review_segments = ()
        self._last_applied_revision = None
        self._last_applied_doc_token = None
        if hasattr(self, "consistency_card"):
            self.consistency_card.clear_preview()
            self.consistency_card.set_review_changed_action(0, enabled=False, on_click=None)
        self._pending_issue_id = None
        self._restore_serial += 1
        self._invalidate_report()
        self._stop_translation()
        self._clear_semantic()
        self._clear_prompt_references()
        self._controller.clear_history()
        self._conflict_mode = self._history_removal = False
        self._mismatch_prompt_active = False
        self._term_view_override = None
        self._term_filter = _DEFAULT_TERM_FILTER
        self.findings.set_filter_key(self._term_filter)
        self.term_groups.set_filter_key(self._term_filter)
        self._quiet_row_id = None
        self._offer_replacement(-1)
        self._quiet_fallback_index = -1
        self._quiet_ref = None
        self.handled_toggle.blockSignals(True)
        self.handled_toggle.setChecked(False)
        self.handled_toggle.blockSignals(False)
        if hasattr(self, "find_bar") and self.find_bar.isVisible():
            self._close_find_bar(restore_focus=False)
        else:
            self._search_controller.clear()
        self._refresh_conflicts()
        self._lookup_official_matches = ()
        self._official_collision_extra_queries.clear()
        self._cancel_official_collision_work()
        if read is not None:
            self._controller.edits.preload_ownership(*read)
        self._set_payload(value)
        # Opening or clearing a document has not moved the caret: cancel the
        # follow timer started by _set_payload so a restored progress.current
        # (or None) is not overwritten by caret offset 0, and update counts now.
        self._caret_timer.stop()
        self._caret_side = "source"
        self._reset_term_session(cursor)
        self._l1_views = []
        self._session_snapshots = []
        # Clearing the runs above listed the outgoing manuscript's segments,
        # and an open caches the new pairing, so no refresh would follow: a
        # stale row selected its old offsets in the new text and marked its
        # index. Rebuilt after the cursor reset, so progress.current is the
        # row selected, never the old one.
        self._refresh_segments()
        self._consistency_feedback = ""
        self._refresh_consistency_lqa()
        self._subtitle_qa_report = None
        if hasattr(self, "subtitle_qa_card"):
            self.subtitle_qa_card.reset()
        self._capture_tm_promote_baselines()
        self.workbenchStatusChanged.emit()

    # -- report export ----------------------------------------------------------
    def _report_input(self) -> dict:
        """What the Markdown report shows, with the Web export's meanings."""
        return build_report_input(
            payload=self._payload,
            review_state=self._review_state,
            session_snapshots=self._session_snapshots,
            long_mode=self._long_now(),
            records=self._records(),
            term_state_fn=self._term_state,
            issues=self._session.issues(),
            decisions=self._decisions(),
            issue_state_fn=self._issue_state,
            pairs=self._current_pairs(),
            session_result_for=self._session.result_for,
            is_session_choice=self._controller.is_session_choice,
        )

    def report_markdown(self) -> str:
        return render_report_markdown(self._report_input())

    def export_report(self, _checked: bool = False) -> bool:
        """Write the Markdown report: a read-only snapshot, not a manuscript.
        It sends nothing and leaves the path, the saved state and the recent
        list alone; the open dialog never offers it as a manuscript."""
        if not self._input_ready():
            return False
        name, _ = QFileDialog.getSaveFileName(self, strings.MANUSCRIPT_EXPORT_REPORT, "wuwaterm-report.md",
                                              strings.MANUSCRIPT_REPORT_FILTER)
        if not name:
            return False
        destination = Path(name)
        if self._path is not None and destination.resolve() == self._path.resolve():
            self.status_label.setText(strings.MANUSCRIPT_EXPORT_OVER_MANUSCRIPT)
            return False
        try:
            atomic_write_bytes(destination, self.report_markdown().encode("utf-8"))
        except OSError as exc:
            self.status_label.setText(strings.MANUSCRIPT_EXPORT_FAILED.format(reason=str(exc)))
            return False
        self.status_label.setText(strings.MANUSCRIPT_EXPORT_DONE)
        return True

    @property
    def _suppress_find_refresh(self) -> bool:
        return self.find_bar.suppress_refresh if hasattr(self, "find_bar") else False

    @_suppress_find_refresh.setter
    def _suppress_find_refresh(self, value: bool) -> None:
        if hasattr(self, "find_bar"):
            self.find_bar.suppress_refresh = value

    def _build_find_bar(self) -> None:
        bar = FindReplaceBar(
            self,
            search_controller=self._search_controller,
            get_payload=lambda: self._payload,
            get_editor=lambda side: self.target_edit if side == "target" else self.source_edit,
            get_last_side=lambda: self._last_side,
            get_segment_context=self._find_segment_context,
            get_caret_offset=lambda side: (
                self.target_edit if side == "target" else self.source_edit
            ).raw_cursor_offset(),
            is_composing=lambda: self.source_edit._ime_active or self.target_edit._ime_active,
            is_input_ready=self._input_ready,
            suspend_scroll_sync=self.scroll_sync.suspended,
            set_status=self.status_label.setText,
            draft_snapshot=self._draft_snapshot,
            apply_edit=self._apply_edit,
        )
        self.find_bar = bar
        self.find_query_edit = bar.find_query_edit
        self.find_side_combo = bar.find_side_combo
        self.find_case_check = bar.find_case_check
        self.find_scope_check = bar.find_scope_check
        self.find_count_label = bar.find_count_label
        self.find_prev_button = bar.find_prev_button
        self.find_next_button = bar.find_next_button
        self.find_replace_toggle = bar.find_replace_toggle
        self.find_close_button = bar.find_close_button
        self.find_replace_row = bar.find_replace_row
        self.find_replace_edit = bar.find_replace_edit
        self.find_replace_one_button = bar.find_replace_one_button
        self.find_replace_segment_button = bar.find_replace_segment_button

    def _set_find_replace_visible(self, visible: bool) -> None:
        self.find_bar.set_replace_visible(visible)

    def _find_segment_context(self, side: str, *, offset: int | None = None) -> tuple[list[tuple[int, int]], int | None]:
        pairs = self._current_pairs()
        ranges = [
            (pair.target.core_start, pair.target.core_end) if side == "target" else (pair.source.core_start, pair.source.core_end)
            for pair in pairs
        ]
        editor = self.target_edit if side == "target" else self.source_edit
        caret = editor.raw_cursor_offset() if offset is None else offset
        seg_idx = self._pair_index_at(pairs, side, caret)
        return ranges, seg_idx

    def _open_find_bar(self, *, replace: bool = False) -> None:
        self.find_bar.open_bar(replace=replace)

    def _close_find_bar(self, *, restore_focus: bool = True) -> None:
        self.find_bar.close_bar(restore_focus=restore_focus)

    def _refresh_find_matches(self, *, preserve_current: bool = True, cursor_offset: int | None = None) -> None:
        self.find_bar.refresh_matches(preserve_current=preserve_current, cursor_offset=cursor_offset)

    def _highlight_find_match(self) -> None:
        self.find_bar.highlight_match()

    def _update_find_controls(self, *, seg_idx: int | None = None) -> None:
        self.find_bar.update_controls(seg_idx=seg_idx)

    def _find_next(self) -> None:
        self.find_bar.find_next()

    def _find_prev(self) -> None:
        self.find_bar.find_prev()

    def _find_replace_current(self) -> None:
        self.find_bar.replace_current()

    def _find_replace_in_segment(self) -> None:
        self.find_bar.replace_in_segment()

    # -- file continuity: import, clipboard, work position -------------------
    def _guard_text_inputs(self) -> None:
        """Inspector text fields take a dropped file as a file, not as typed text,
        and a character typed with AltGr as text, not as a Ctrl+Alt shortcut.

        QLineEdit and the adjust box accept drops by default and would type
        the file's path into a field that can later be written into the draft.
        """
        for widget in (*self.findChildren(QLineEdit), self.adjust_edit,
                       self.find_bar, self.find_side_combo, self.find_case_check,
                       self.find_scope_check, self.find_prev_button, self.find_next_button,
                       self.find_replace_toggle, self.find_close_button,
                       self.find_replace_one_button, self.find_replace_segment_button,
                       self.source_edit, self.target_edit):
            widget.installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.KeyPress:
            if (
                event.key() == Qt.Key.Key_Escape
                and self.find_bar.isVisible()
                and not (self.source_edit._ime_active or self.target_edit._ime_active)
            ):
                self._close_find_bar()
                return True
            if watched is self.find_query_edit and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self._find_prev()
                else:
                    self._find_next()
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
        QTimer.singleShot(0, lambda: self.import_files(paths, side))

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
        self._replace_document(value, None)
        self._controller.reset_known_texts(value)
        # Nothing of this import is on disk yet, so the draft counts as unsaved:
        # leaving the workbench asks before it is thrown away.
        self._saved_payload = empty_workfile()
        self._workspace.mark_structured(parsed.envelope)
        # The skeleton is part of the unsaved draft now: a recovery snapshot and
        # the next save both carry it, and switching columns replaces it.
        self._payload["format_envelope"] = format_envelope_payload(parsed.envelope)
        self._refresh_subtitle_qa()
        self._recovery_timer.stop()
        self._clear_recovery_draft()
        self._set_review_state("none")
        self.status_label.setText(notice)
        self._update_controls()
        return True

    def export_structured(self, _checked: bool = False) -> bool:
        """Write the imported format back with this draft's translation.

        The envelope is built first and the file dialog opens only after it
        succeeded: a draft that no longer lines up with the imported skeleton is
        refused instead of writing a shifted subtitle or an off-by-one row.
        """
        if not self._input_ready():
            return False
        envelope = self._workspace.structured
        if envelope is None:
            self.status_label.setText(strings.MANUSCRIPT_EXPORT_STRUCTURED_NONE)
            return False
        try:
            content, suggested = build_structured_export(self._payload, envelope)
        except sf.StructuredFormatError as exc:
            self.status_label.setText(
                strings.MANUSCRIPT_EXPORT_STRUCTURED_FAILED.format(reason=structured_error_text(exc.code))
            )
            return False
        name, _ = QFileDialog.getSaveFileName(
            self, strings.MANUSCRIPT_EXPORT_STRUCTURED, suggested,
            strings.MANUSCRIPT_STRUCTURED_FILTERS.get(envelope.kind, strings.MANUSCRIPT_PROSE_FILTER),
        )
        if not name:
            return False
        destination = Path(name)
        if self._path is not None and destination.resolve() == self._path.resolve():
            self.status_label.setText(strings.MANUSCRIPT_EXPORT_STRUCTURED_OVER_MANUSCRIPT)
            return False
        try:
            atomic_write_bytes(destination, content)
        except OSError as exc:
            self.status_label.setText(
                strings.MANUSCRIPT_EXPORT_STRUCTURED_FAILED.format(reason=str(exc))
            )
            return False
        self.status_label.setText(strings.MANUSCRIPT_EXPORT_STRUCTURED_DONE.format(
            kind=_structured_kind_label(envelope.kind)))
        return True

    def export_proofsheet(self, _checked: bool = False) -> bool:
        """Write the bilingual LQA proofsheet for the imported structured draft.

        The destination extension selects comma+BOM (``.csv``) or tab without
        BOM (``.tsv``). SRT sheets carry the current preset's QA flags and the
        draft's current consistency/structure notes travel as per-segment
        notes. The sheet is built once before the dialog so a draft that no
        longer maps onto its skeleton is refused without asking for a file.
        """
        if not self._input_ready():
            return False
        envelope = self._workspace.structured
        if envelope is None:
            self.status_label.setText(strings.MANUSCRIPT_PROOFSHEET_NONE)
            return False
        qa_config = (
            {"preset": self._effective_subtitle_qa_preset()}
            if envelope.kind == "srt"
            else None
        )
        notes = self._proofsheet_segment_notes(envelope)
        try:
            default_content, suggested = build_proofsheet_export(
                self._payload,
                envelope,
                destination="proofsheet.csv",
                segment_notes=notes,
                header_locale="zh",
                qa_config=qa_config,
            )
        except sf.StructuredFormatError as exc:
            self.status_label.setText(
                strings.MANUSCRIPT_PROOFSHEET_FAILED.format(reason=structured_error_text(exc.code))
            )
            return False
        name, _ = QFileDialog.getSaveFileName(
            self, strings.MANUSCRIPT_EXPORT_PROOFSHEET, suggested,
            strings.MANUSCRIPT_PROOFSHEET_FILTER,
        )
        if not name:
            return False
        destination = Path(name)
        if self._path is not None and destination.resolve() == self._path.resolve():
            self.status_label.setText(strings.MANUSCRIPT_PROOFSHEET_OVER_MANUSCRIPT)
            return False
        try:
            if destination.suffix.lower() == ".tsv":
                content, _ = build_proofsheet_export(
                    self._payload,
                    envelope,
                    destination=destination,
                    segment_notes=notes,
                    header_locale="zh",
                    qa_config=qa_config,
                )
            else:
                content = default_content
            atomic_write_bytes(destination, content)
        except sf.StructuredFormatError as exc:
            self.status_label.setText(
                strings.MANUSCRIPT_PROOFSHEET_FAILED.format(reason=structured_error_text(exc.code))
            )
            return False
        except OSError as exc:
            self.status_label.setText(
                strings.MANUSCRIPT_PROOFSHEET_FAILED.format(reason=str(exc))
            )
            return False
        self.status_label.setText(strings.MANUSCRIPT_PROOFSHEET_DONE.format(
            kind=_structured_kind_label(envelope.kind)))
        return True

    def choose_structured_columns(self, _checked: bool = False) -> bool:
        """Re-read the imported table under another source/target column pair."""
        if not self._input_ready():
            return False
        envelope = self._workspace.structured
        if envelope is None or not envelope.is_table:
            self.status_label.setText(strings.STRUCTURED_COLUMNS_NOT_TABLE)
            return False
        dialog = StructuredColumnsDialog(
            envelope.headers,
            envelope.source_col_index if envelope.source_col_index is not None else 0,
            envelope.target_col_index if envelope.target_col_index is not None else -1,
            self,
        )
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        source_col, target_col = dialog.selection()
        dialog.deleteLater()
        if not accepted:
            return False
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
            self._payload["source"] != envelope.initial_source
            or self._payload["target"] != envelope.initial_target
            or self._payload["choices"]
            or self._payload["history"]
            or self._decisions()
            or self._payload.get("paragraph_protection")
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
        return box.exec() == QMessageBox.StandardButton.Ok

    def _read_import_text(self, path: Path) -> str | None:
        text, error = read_import_text(path)
        if error is not None:
            self.status_label.setText(error)
        return text

    @staticmethod
    def _is_report_file(path: Path) -> bool:
        return is_report_file(path)

    def take_translation(self, segments) -> None:
        """Parts of this source already translated on another page."""
        self._controller.translator.take_translation(segments)

    def _replace_side(self, side: str, text: str, *, pasted: bool = False) -> bool:
        """Replace one whole side as a single undoable edit. A translation that
        arrives whole pairs by paragraphs, as on reopening; a pasted one is the
        person's."""
        editor = self.target_edit if side == "target" else self.source_edit
        if not editor.can_display(text):
            self.status_label.setText(strings.MANUSCRIPT_UNSUPPORTED_TEXT)
            return False
        value = self._draft_snapshot()
        if value[side] == text:
            self.status_label.setText(strings.IMPORT_UNCHANGED)
            return False
        before_source, before_target = value["source"], value["target"]
        value[side] = text
        remap = remap_for_free_edit(value["alignments"], side, before_source, before_target,
                                    value["source"], value["target"])
        value["alignments"] = remap.alignments
        if side == "target":
            edits = self._controller.edits
            edits.landing = edits.pasted(text) if pasted else open_protection(Document.reopen(value["source"], text), [])
            edits.inferred = True
        self._apply_edit(value, remap=remap)
        self._capture_tm_promote_baselines()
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
        return self._replace_side(side, text, pasted=True)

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
            QTimer.singleShot(0, lambda: self._restore_scroll(serial, scroll))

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
        if self._pending_issue_id is None or self._current_issue() is not None or not self._issue_rows:
            return
        tag, _, occurrence = self._pending_issue_id.partition("|")
        if tag != self._texts_tag():
            # Other texts (or an older bare fingerprint): never guess.
            self._pending_issue_id = None
            return
        matches = [row for row, issue in enumerate(self._issue_rows) if self._occurrence(issue) == occurrence]
        # Only an exact, unique occurrence; otherwise nothing is selected.
        if len(matches) == 1:
            self._pending_issue_id = None
            self.semantic_list.setCurrentRow(matches[0])
