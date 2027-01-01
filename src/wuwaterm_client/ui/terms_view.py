"""Exact dictionary term lookup: a query field, mode selector, and results table.

Submit-driven (button or Enter), single in-flight request guarded by a monotonic
generation counter so superseded or cancelled replies never paint over current
state. Supports smart zh/en lookup (``GET /v1/terms``) and explicit four-language
exact/candidate lookup (``GET /v1/terms/localized``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from .. import strings
from ..api import ApiClient, TermsResult
from ..client_factory import DirectClient
from ..errors import ERROR_CANCELLED, ERROR_LOCALIZED_TERMS_UNAVAILABLE, ClientError
from ..localized_terms import (
    CAPABILITY_LOCALIZED_TERMS,
    CAPABILITY_LOCALIZED_TERMS_CANDIDATES,
    LOCALIZED_MATCH_KINDS,
    LOCALIZED_TERM_LIMIT,
    LocalizedTermCandidateMatch,
    LocalizedTermCandidatesResult,
    LocalizedTermMatch,
    LocalizedTermsResult,
    filter_exact_localized_matches,
    is_source_lang as is_localized_source_lang,
)
from ..services.dictionary_bootstrap import STATE_ERROR
from .components import (
    NO_REQUEST,
    Banner,
    ChevronComboBox,
    EmptyStateCard,
    FieldError,
    ProgressLine,
    StatusStrip,
    clear_field_error,
    copy_to_clipboard,
    make_button,
    make_label,
    make_scroll_area,
    show_field_error,
)
from .error_presentation import ACTION_ENTER_TOKEN, ACTION_RETRY, SURFACE_FIELD, presentation_for
from .knowledge_panel import KnowledgePanel, category_display_label

_COLUMNS = (
    strings.TERMS_COLUMN_ZH,
    strings.TERMS_COLUMN_EN,
    strings.TERMS_COLUMN_CATEGORY,
    strings.TERMS_COLUMN_SCORE,
    strings.TERMS_COLUMN_REASON,
)
_LOCALIZED_COLUMNS = (
    strings.TERMS_COLUMN_ZH,
    strings.TERMS_COLUMN_EN,
    strings.TERMS_COLUMN_JA,
    strings.TERMS_COLUMN_KO,
    strings.TERMS_COLUMN_CATEGORY,
)
_LOCALIZED_CANDIDATE_COLUMNS = (*_LOCALIZED_COLUMNS, strings.TERMS_COLUMN_MATCH_KIND)

_KOREAN_FONT = "Malgun Gothic"
_LOCALIZED_COLUMN_LANGS = {0: "zh", 1: "en", 2: "ja", 3: "ko"}
_LOCALIZED_LANG_LABELS = {
    "zh": strings.TERMS_COLUMN_ZH,
    "en": strings.TERMS_COLUMN_EN,
    "ja": strings.TERMS_COLUMN_JA,
    "ko": strings.TERMS_COLUMN_KO,
}
_MATCH_KIND_LABELS = {
    "exact": strings.TERMS_MATCH_KIND_EXACT,
    "prefix": strings.TERMS_MATCH_KIND_PREFIX,
    "contains": strings.TERMS_MATCH_KIND_CONTAINS,
}
_REASON_LABELS = {
    "exact": strings.REASON_LABEL_EXACT,
    "pinyin": strings.REASON_LABEL_PINYIN_FULL,
    "pinyin-abbrev": strings.REASON_LABEL_PINYIN_INITIALS,
    "pinyin-prefix": strings.REASON_LABEL_PINYIN_PREFIX,
    "pinyin-substring": strings.REASON_LABEL_PINYIN_CONTAINS,
    "fuzzy": strings.REASON_LABEL_FUZZY,
    "low-score": strings.REASON_LABEL_LOW_SCORE,
}

MAX_TERM_LENGTH = 40
BRIDGE_QUERY_PIXELS = 160


def _localized_match_kind(match: object) -> str:
    if not hasattr(match, "match_kind"):
        return "exact"
    kind = getattr(match, "match_kind", None)
    return kind if isinstance(kind, str) and kind in LOCALIZED_MATCH_KINDS else "other"


def _match_kind_label(kind: str) -> str:
    return _MATCH_KIND_LABELS.get(kind, strings.TERMS_MATCH_KIND_OTHER)


@dataclass(frozen=True)
class ManuscriptLookupContext:
    """Identity and return position captured when looking up a manuscript selection."""

    document_token: int
    document_path: str | None
    document_revision: int
    document_title: str
    direction: str
    side: str
    query: str
    source_lang: str | None = None
    editor_view_state: dict[str, Any] | None = None


def pair_for_direction(zh: str, en: str, direction: str) -> tuple[str, str]:
    """Order an official ``(zh, en)`` pair into ``(source, target)`` for ``direction``."""
    clean_zh, clean_en = zh.strip(), en.strip()
    return (clean_en, clean_zh) if direction == "zh" else (clean_zh, clean_en)


class _TermsTableModel(QAbstractTableModel):
    """Single result model for smart, four-language exact and candidate lookups."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._columns = _COLUMNS
        self._result: TermsResult | LocalizedTermsResult | LocalizedTermCandidatesResult | None = None
        self.localized_has_exact = False
        self._korean_font = QFont(_KOREAN_FONT)

    @property
    def matches(self) -> tuple:
        return self._result.matches if self._result is not None else ()

    @property
    def localized_result(self) -> LocalizedTermsResult | LocalizedTermCandidatesResult | None:
        return self._result if isinstance(self._result, (LocalizedTermsResult, LocalizedTermCandidatesResult)) else None

    def match_at(self, row: int) -> Any:
        return self.matches[row] if 0 <= row < len(self.matches) else None

    def categories(self) -> list[str]:
        return sorted({match.category for match in self.matches})

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self.matches)

    def columnCount(self, parent: QModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self._columns)

    def headerData(
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ) -> Any:
        if (
            orientation == Qt.Orientation.Horizontal
            and role == Qt.ItemDataRole.DisplayRole
            and 0 <= section < len(self._columns)
        ):
            return self._columns[section]
        return super().headerData(section, orientation, role)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        row, col = index.row(), index.column()
        if not (0 <= row < len(self.matches) and 0 <= col < len(self._columns)):
            return None
        match = self.matches[row]
        if role == Qt.ItemDataRole.UserRole:
            return match
        if role == Qt.ItemDataRole.FontRole:
            if (
                self._columns is not _COLUMNS
                and _LOCALIZED_COLUMN_LANGS.get(col) == "ko"
                and getattr(match, "ko", None)
            ):
                return self._korean_font
            return None
        if role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return None
        if self._columns is _COLUMNS:
            return (
                match.zh,
                match.en,
                category_display_label(match.category),
                f"{match.score:.2f}",
                _REASON_LABELS.get(match.reason, match.reason),
            )[col]
        if col < 5:
            return (
                match.zh,
                match.en,
                match.ja or strings.TERMS_MISSING_SURFACE,
                match.ko or strings.TERMS_MISSING_SURFACE,
                category_display_label(match.category),
            )[col]
        return _match_kind_label(_localized_match_kind(match))

    def set_result(
        self,
        result: TermsResult | LocalizedTermsResult | LocalizedTermCandidatesResult | None,
        *,
        empty_columns: tuple[str, ...] = _COLUMNS,
        has_exact: bool = False,
    ) -> None:
        if result is None:
            columns = empty_columns
        elif isinstance(result, TermsResult):
            columns = _COLUMNS
        elif isinstance(result, LocalizedTermCandidatesResult) or any(
            isinstance(match, LocalizedTermCandidateMatch) for match in result.matches
        ):
            columns = _LOCALIZED_CANDIDATE_COLUMNS
        else:
            columns = _LOCALIZED_COLUMNS
        if self._columns is columns and self._result is result:
            return
        self.beginResetModel()
        self._columns = columns
        self._result = result
        self.localized_has_exact = has_exact
        self.endResetModel()

    def clear_rows(self) -> None:
        self.set_result(None, empty_columns=self._columns)


class _TermsCategoryProxy(QSortFilterProxyModel):
    """Non-destructive category filter over :class:`_TermsTableModel`."""

    def __init__(self, source: _TermsTableModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._source = source
        self._category: str | None = None
        self.setSourceModel(source)

    def set_category(self, category: str | None) -> None:
        normalized = category if isinstance(category, str) else None
        if normalized == self._category:
            return
        if hasattr(self, "beginFilterChange") and hasattr(self, "endFilterChange"):
            self.beginFilterChange()
            self._category = normalized
            self.endFilterChange(QSortFilterProxyModel.Direction.Rows)
        else:
            self._category = normalized
            self.invalidateFilter()

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        if self._category is None:
            return True
        match = self._source.match_at(source_row)
        return match is not None and match.category == self._category

    def match_at_proxy(self, proxy_row: int) -> Any:
        if not 0 <= proxy_row < self.rowCount():
            return None
        src = self.mapToSource(self.index(proxy_row, 0))
        return self._source.match_at(src.row()) if src.isValid() else None


class TermsView(QWidget):
    """The term lookup area: one field, one button, one table."""

    translate_requested = Signal(str)
    official_matches_updated = Signal(object)
    personal_term_requested = Signal(str, str)
    candidate_pair_selected = Signal(str, str, str, object)
    manuscript_return_requested = Signal(object)

    def __init__(
        self,
        api_client: ApiClient,
        parent: QWidget | None = None,
        *,
        on_enter_token: "object | None" = None,
        on_prepare_dictionary: Callable[[], None] | None = None,
        on_open_dictionary_settings: "Callable[[], None] | None" = None,
    ) -> None:
        super().__init__(parent)
        self._on_enter_token = on_enter_token
        self._on_prepare_dictionary = on_prepare_dictionary
        self._on_open_dictionary_settings = on_open_dictionary_settings
        self._api_client = api_client
        self._task: asyncio.Task | None = None
        self._request_id: str | None = None
        self._capabilities: frozenset[str] | None = None
        self._localized_blocked = False
        self._request_generation = 0
        self._pending_items: list[tuple[str, str]] = []
        self._manuscript_context: ManuscriptLookupContext | None = None
        self._manuscript_context_generation: int | None = None

        self.banner = Banner(self)

        self.manuscript_context_bar = QFrame(self)
        self.manuscript_context_bar.setObjectName("editorSurface")
        ctx_layout = QHBoxLayout(self.manuscript_context_bar)
        ctx_layout.setContentsMargins(10, 6, 10, 6)
        ctx_layout.setSpacing(8)
        self.manuscript_context_label = make_label(
            "", self.manuscript_context_bar, object_name="secondaryText", word_wrap=True
        )
        self.manuscript_context_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.return_to_manuscript_button = make_button(
            strings.TERMS_MANUSCRIPT_RETURN_BUTTON,
            self.manuscript_context_bar,
            object_name="secondaryButton",
            clicked=self._on_return_to_manuscript_clicked,
        )
        self.return_to_manuscript_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        ctx_layout.addWidget(self.manuscript_context_label, 1)
        ctx_layout.addWidget(self.return_to_manuscript_button)
        self.manuscript_context_bar.setVisible(False)

        self.query_edit = QLineEdit(self)
        self.query_edit.setObjectName("searchField")
        self.query_edit.setPlaceholderText(strings.TERMS_QUERY_PLACEHOLDER)
        self.query_edit.returnPressed.connect(self._on_search_clicked)
        self.query_edit.textChanged.connect(self._on_query_changed)

        self.source_lang_selector = ChevronComboBox(self)
        self.source_lang_selector.setAccessibleName(strings.TERMS_MODE_LABEL)
        self.source_lang_selector.addItem(strings.TERMS_MODE_SMART, None)
        for lang, label in (
            ("zh", strings.TERMS_MODE_ZH),
            ("en", strings.TERMS_MODE_EN),
            ("ja", strings.TERMS_MODE_JA),
            ("ko", strings.TERMS_MODE_KO),
        ):
            self.source_lang_selector.addItem(label, lang)
        self.source_lang_selector.currentIndexChanged.connect(self._on_lookup_mode_changed)
        self.mode_label = make_label(strings.TERMS_MODE_LABEL, self, buddy=self.source_lang_selector)

        self.search_button = make_button(
            strings.TERMS_SEARCH_BUTTON, self, object_name="secondaryButton", clicked=self._on_search_clicked
        )
        self.field_error = FieldError(self)
        self.progress = ProgressLine(self)
        self.status_label = StatusStrip(self)
        self.status_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.empty_card = EmptyStateCard(self)

        self._results_model = _TermsTableModel(self)
        self._proxy_model = _TermsCategoryProxy(self._results_model, self)
        self.table = QTableView(self)
        self.table.setModel(self._proxy_model)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)
        self.table.doubleClicked.connect(self._on_index_double_clicked)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideRight)

        self._request_id_label = make_label("", self, object_name="captionText", selectable=True)
        self._copy_button = make_button(
            strings.REQUEST_ID_COPY_BUTTON, self, object_name="linkButton", clicked=self._on_copy_request_id
        )
        self.diagnostics_button = make_button(
            strings.TRANSLATE_DIAGNOSTICS, self, object_name="linkButton", checkable=True
        )
        self._request_id_row = QWidget(self)
        self.diagnostics_button.toggled.connect(self._request_id_row.setVisible)
        request_id_row = QHBoxLayout(self._request_id_row)
        request_id_row.setContentsMargins(0, 0, 0, 0)
        request_id_row.setSpacing(8)
        request_id_row.addWidget(self._request_id_label)
        request_id_row.addWidget(self._copy_button)
        request_id_row.addStretch(1)

        self._results_host = QFrame(self)
        self._results_host.setObjectName("editorSurface")
        results_layout = QVBoxLayout(self._results_host)
        results_layout.setContentsMargins(0, 0, 0, 0)
        results_layout.addWidget(make_label(strings.TERMS_RESULTS_TITLE, self._results_host, object_name="contextTitle"))
        results_layout.addWidget(self.table, 1)

        self._build_detail_panel(api_client, on_enter_token)
        self.results_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.detail_scroll = make_scroll_area(self.detail_panel, self)
        self.results_splitter.addWidget(self._results_host)
        self.results_splitter.addWidget(self.detail_scroll)
        self.results_splitter.setStretchFactor(0, 3)
        self.results_splitter.setStretchFactor(1, 2)
        self.results_splitter.setChildrenCollapsible(False)

        self._build_localized_summary()
        self._build_pending_panel()

        query_label = make_label(strings.TERMS_QUERY_LABEL, self, buddy=self.query_edit)
        self.category_filter = ChevronComboBox(self)
        self.category_filter.setAccessibleName(strings.TERMS_FILTER_LABEL)
        self.category_filter.addItem(strings.TERMS_FILTER_ALL, None)
        self.category_filter.currentIndexChanged.connect(self._filter_results)
        QWidget.setTabOrder(self.query_edit, self.source_lang_selector)
        QWidget.setTabOrder(self.source_lang_selector, self.category_filter)
        QWidget.setTabOrder(self.category_filter, self.search_button)

        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        search_row.addWidget(query_label)
        search_row.addWidget(self.query_edit, 1)
        search_row.addWidget(self.mode_label)
        search_row.addWidget(self.source_lang_selector)
        search_row.addWidget(self.category_filter)
        search_row.addWidget(self.search_button)

        title = make_label(strings.PAGE_TITLE_TERMS, self, object_name="contextTitle")
        title.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 10)
        layout.setSpacing(8)
        layout.addWidget(title)
        layout.addWidget(self.banner)
        layout.addWidget(self.manuscript_context_bar)
        layout.addLayout(search_row)
        layout.addWidget(self.field_error)
        layout.addWidget(self.progress)
        layout.addWidget(self.localized_summary_host)
        layout.addWidget(self.empty_card)
        layout.addWidget(self.results_splitter, 1)
        layout.addWidget(self.pending_panel)
        layout.addWidget(self.diagnostics_button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self._request_id_row)
        layout.addWidget(self.status_label)

        self._apply_request_id()
        self._apply_endpoint_state()
        self._apply_lookup_mode()
        self._show_idle_state()

    def _build_detail_panel(self, api_client: ApiClient, on_enter_token: object | None) -> None:
        self.detail_panel = QFrame(self)
        self.detail_panel.setObjectName("reviewInspector")
        detail_layout = QVBoxLayout(self.detail_panel)
        detail_title = make_label(strings.TERMS_DETAILS_TITLE, self.detail_panel, object_name="contextTitle")
        self.detail_prompt = make_label(
            strings.TERMS_DETAILS_PROMPT, self.detail_panel, object_name="secondaryText", word_wrap=True
        )
        self.detail_zh = make_label("", self.detail_panel, object_name="findingPair", word_wrap=True, selectable=True)
        self.detail_en = make_label("", self.detail_panel, object_name="findingTitle", word_wrap=True, selectable=True)
        self.detail_ja = make_label("", self.detail_panel, object_name="findingPair", word_wrap=True, selectable=True)
        self.detail_zh.setIndent(0)
        self.detail_ja.setIndent(0)
        self.detail_ko_row = QFrame(self.detail_panel)
        self.detail_ko_row.setObjectName("findingPair")
        ko_layout = QHBoxLayout(self.detail_ko_row)
        ko_layout.setContentsMargins(0, 0, 0, 0)
        ko_layout.setSpacing(0)
        self.detail_ko_label = QLabel(self.detail_ko_row)
        self.detail_ko = make_label("", self.detail_ko_row, word_wrap=True, selectable=True)
        self.detail_ko.setTextFormat(Qt.TextFormat.PlainText)
        ko_layout.addWidget(self.detail_ko_label, 0, Qt.AlignmentFlag.AlignTop)
        ko_layout.addWidget(self.detail_ko, 1)

        self.detail_category = make_label("", self.detail_panel, visible=False)
        self.detail_score = make_label("", self.detail_panel, visible=False)
        self.detail_reason = make_label("", self.detail_panel, visible=False)
        self.detail_metadata = make_label("", self.detail_panel, object_name="secondaryText", word_wrap=True)
        self.detail_candidate_note = make_label(
            strings.TERMS_ADOPT_PAIR_CANDIDATE_NOTE,
            self.detail_panel,
            object_name="noticeText",
            word_wrap=True,
            visible=False,
        )
        self.detail_candidate_note.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        self.copy_zh_button = make_button(
            strings.TERMS_COPY_ZH, self.detail_panel, object_name="linkButton",
            clicked=lambda: self._copy_detail(self.detail_zh.text()),
        )
        self.copy_en_button = make_button(
            strings.TERMS_COPY_EN, self.detail_panel, object_name="linkButton",
            clicked=lambda: self._copy_detail(self.detail_en.text()),
        )
        self.copy_ja_button = make_button(
            strings.TERMS_COPY_JA, self.detail_panel, object_name="linkButton",
            clicked=lambda: self._copy_detail(self._selected_surface("ja")),
        )
        self.copy_ko_button = make_button(
            strings.TERMS_COPY_KO, self.detail_panel, object_name="linkButton",
            clicked=lambda: self._copy_detail(self._selected_surface("ko")),
        )
        self.lookup_knowledge_button = make_button(
            strings.KNOWLEDGE_LOOKUP_FROM_TERM,
            self.detail_panel,
            object_name="linkButton",
            enabled=False,
            tooltip=strings.KNOWLEDGE_LOOKUP_FROM_TERM_TOOLTIP,
            clicked=self._on_lookup_knowledge_for_selection,
        )
        self.adopt_pair_button = make_button(
            strings.TERMS_ADOPT_PAIR_BUTTON,
            self.detail_panel,
            object_name="secondaryButton",
            enabled=False,
            tooltip=strings.TERMS_ADOPT_PAIR_TOOLTIP,
            clicked=self._on_adopt_pair_clicked,
        )
        self.adopt_pair_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)

        self.copy_actions_host = QFrame(self.detail_panel)
        self.copy_actions_host.setObjectName("termCopyActions")
        copy_grid = QGridLayout(self.copy_actions_host)
        copy_grid.setContentsMargins(0, 0, 0, 0)
        copy_grid.setHorizontalSpacing(8)
        copy_grid.setVerticalSpacing(4)
        for row_idx, pair in enumerate(((self.copy_zh_button, self.copy_en_button), (self.copy_ja_button, self.copy_ko_button))):
            copy_grid.addWidget(pair[0], row_idx, 0)
            copy_grid.addWidget(pair[1], row_idx, 1)
        copy_grid.setColumnStretch(2, 1)

        def action_row_frame(name: str, button: QPushButton) -> QFrame:
            frame = QFrame(self.detail_panel)
            frame.setObjectName(name)
            row = QHBoxLayout(frame)
            row.setContentsMargins(0, 0, 0, 0)
            row.addWidget(button)
            row.addStretch(1)
            return frame

        self.adopt_actions_host = action_row_frame("termAdoptActions", self.adopt_pair_button)
        self.knowledge_actions_host = action_row_frame("termKnowledgeActions", self.lookup_knowledge_button)
        self.knowledge_panel = KnowledgePanel(
            api_client, self.detail_panel, compact=True, collapsible=True, expanded=False, on_enter_token=on_enter_token
        )
        for widget in (detail_title, self.detail_prompt, self.detail_en, self.detail_zh, self.detail_ja, self.detail_ko_row):
            detail_layout.addWidget(widget)
        detail_layout.addSpacing(10)
        for widget in (
            self.detail_metadata,
            self.detail_candidate_note,
            self.copy_actions_host,
            self.adopt_actions_host,
            self.knowledge_actions_host,
            self.knowledge_panel,
        ):
            detail_layout.addWidget(widget)
        detail_layout.addStretch(1)
        self._on_selection_changed()

    def _build_localized_summary(self) -> None:
        self.localized_summary_host = QFrame(self)
        self.localized_summary_host.setObjectName("editorSurface")
        summary_layout = QVBoxLayout(self.localized_summary_host)
        summary_layout.setContentsMargins(12, 10, 12, 10)
        summary_layout.setSpacing(6)
        summary_top = QHBoxLayout()
        summary_top.setContentsMargins(0, 0, 0, 0)
        summary_top.setSpacing(8)
        self.localized_summary_label = make_label(
            "", self.localized_summary_host, object_name="contextTitle", word_wrap=True
        )
        self.localized_summary_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.copy_summary_button = make_button(
            strings.TERMS_COPY_CONCLUSION,
            self.localized_summary_host,
            object_name="linkButton",
            clicked=self._on_copy_summary,
        )
        summary_top.addWidget(self.localized_summary_label, 1)
        summary_top.addWidget(self.copy_summary_button)
        summary_actions = QHBoxLayout()
        summary_actions.setContentsMargins(0, 0, 0, 0)
        summary_actions.setSpacing(8)
        self.review_later_button = make_button(
            strings.TERMS_PENDING_REVIEW_ADD,
            self.localized_summary_host,
            object_name="secondaryButton",
            tooltip=strings.TERMS_PENDING_REVIEW_NOTE,
            clicked=self._on_add_pending_clicked,
        )
        self.add_personal_term_button = make_button(
            strings.TERMS_ADD_PERSONAL_TERM,
            self.localized_summary_host,
            object_name="secondaryButton",
            clicked=self._on_add_personal_term_clicked,
        )
        summary_actions.addWidget(self.review_later_button)
        summary_actions.addWidget(self.add_personal_term_button)
        summary_actions.addStretch(1)
        summary_layout.addLayout(summary_top)
        summary_layout.addLayout(summary_actions)
        self.localized_summary_host.setVisible(False)

    def _build_pending_panel(self) -> None:
        self.pending_panel = QFrame(self)
        self.pending_panel.setObjectName("editorSurface")
        pending_layout = QVBoxLayout(self.pending_panel)
        pending_layout.setContentsMargins(12, 10, 12, 10)
        pending_layout.setSpacing(4)
        self.pending_title_label = make_label("", self.pending_panel, object_name="contextTitle")
        self.pending_note_label = make_label(
            strings.TERMS_PENDING_REVIEW_NOTE, self.pending_panel, object_name="secondaryText", word_wrap=True
        )
        self.pending_list_host = QFrame()
        self.pending_rows_layout = QVBoxLayout(self.pending_list_host)
        self.pending_rows_layout.setContentsMargins(0, 0, 0, 0)
        self.pending_rows_layout.setSpacing(4)
        self.pending_rows_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.pending_scroll = make_scroll_area(self.pending_list_host, self.pending_panel)
        self.pending_scroll.setMaximumHeight(150)
        pending_layout.addWidget(self.pending_title_label)
        pending_layout.addWidget(self.pending_note_label)
        pending_layout.addWidget(self.pending_scroll)
        self.pending_panel.setVisible(False)

    # -- typing & lookup mode ----------------------------------------------

    def _on_query_changed(self) -> None:
        if self.field_error.is_showing():
            clear_field_error(self.query_edit, self.field_error)

    def _selected_source_lang(self) -> str | None:
        value = self.source_lang_selector.currentData()
        return value if isinstance(value, str) else None

    def _localized_unavailable(self) -> bool:
        return self._capabilities is not None and CAPABILITY_LOCALIZED_TERMS not in self._capabilities

    def _localized_candidates_available(self) -> bool:
        return self._capabilities is not None and CAPABILITY_LOCALIZED_TERMS_CANDIDATES in self._capabilities

    def _bump_request_generation(self) -> int:
        self._request_generation += 1
        return self._request_generation

    def _clear_localized_summary(self) -> None:
        self.localized_summary_label.clear()
        self.review_later_button.setVisible(False)
        self.add_personal_term_button.setVisible(False)
        self.localized_summary_host.setVisible(False)

    def _on_lookup_mode_changed(self) -> None:
        self._apply_lookup_mode(clear_rows=True)
        self._clear_outcome_surfaces()
        self._clear_localized_summary()
        self._cancel_lookup()
        self._rebuild_category_filter()
        self._on_selection_changed()
        self._localized_blocked = False
        if self._selected_source_lang() is not None and self._localized_unavailable():
            self._show_localized_unavailable()
        else:
            self._show_idle_state()

    def _apply_lookup_mode(self, *, clear_rows: bool = False) -> None:
        localized = self._selected_source_lang() is not None
        candidates = localized and self._localized_candidates_available()
        columns = _LOCALIZED_CANDIDATE_COLUMNS if candidates else (_LOCALIZED_COLUMNS if localized else _COLUMNS)
        if clear_rows or (not self._results_model.matches and self._results_model.localized_result is None):
            self._results_model.set_result(None, empty_columns=columns)
        self.query_edit.setPlaceholderText(
            (strings.TERMS_LOCALIZED_CANDIDATES_QUERY_PLACEHOLDER if candidates else strings.TERMS_LOCALIZED_QUERY_PLACEHOLDER)
            if localized
            else strings.TERMS_QUERY_PLACEHOLDER
        )
        for widget in (self.detail_ja, self.detail_ko_row, self.copy_ja_button, self.copy_ko_button):
            widget.setVisible(localized)
        self.table.setToolTip(strings.TERMS_COPY_HINT if localized else "")

    def _show_localized_unavailable(self) -> None:
        self._localized_blocked = True
        self._clear_localized_summary()
        self._results_model.clear_rows()
        self._on_selection_changed()
        self._apply_request_id()
        direct = isinstance(self._api_client, DirectClient)
        action = (
            (strings.ACTION_OPEN_DICTIONARY_SETTINGS, self._on_open_dictionary_settings)
            if direct and callable(self._on_open_dictionary_settings)
            else None
        )
        self.empty_card.set_content(
            strings.TERMS_LOCALIZED_UNAVAILABLE_TITLE,
            strings.TERMS_LOCALIZED_UNAVAILABLE_DIRECT if direct else strings.TERMS_LOCALIZED_UNAVAILABLE_REMOTE,
            action,
        )
        self._show_empty_card()
        self.status_label.set_text(strings.TERMS_LOCALIZED_UNAVAILABLE_TITLE)

    # -- submitting & request execution ------------------------------------

    def _on_search_clicked(self, _checked: bool = False, *, replace_in_flight: bool = False) -> None:
        if self._task is not None and not self._task.done():
            if not replace_in_flight:
                return
            old_task, self._task = self._task, None
            old_task.cancel()
        raw = self.query_edit.text()
        query = raw.strip()
        if not query:
            return
        if self._is_a_sentence(raw):
            self._show_sentence_state(query)
            return
        if not self._api_client.is_configured:
            return
        source_lang = self._selected_source_lang()
        if source_lang is None:
            self._start_search(query)
            return
        if self._localized_unavailable():
            self._clear_outcome_surfaces()
            self._show_localized_unavailable()
            return
        self._start_localized_search(query, source_lang)

    @staticmethod
    def _is_a_sentence(raw: str) -> bool:
        return "\n" in raw or "\r" in raw or len(raw.strip()) > MAX_TERM_LENGTH

    def _start_lookup(self, request: Callable[[], Awaitable[Any]], on_result: Callable[[Any], None]) -> None:
        generation = self._bump_request_generation()
        if self._manuscript_context is not None:
            self._manuscript_context_generation = generation
        self._begin_loading()
        self._task = asyncio.ensure_future(self._run_lookup(generation, request, on_result))

    def _start_search(self, query: str) -> None:
        self._start_lookup(lambda: self._api_client.lookup_terms(query), self._render_result)

    def _start_localized_search(self, query: str, source_lang: str) -> None:
        def request() -> Awaitable[Any]:
            if self._localized_candidates_available():
                return self._api_client.lookup_localized_terms(
                    query, source_lang, limit=LOCALIZED_TERM_LIMIT, match="candidates"
                )
            return self._api_client.lookup_localized_terms(query, source_lang, limit=LOCALIZED_TERM_LIMIT)

        self._start_lookup(request, self._render_localized_result)

    async def _run_lookup(
        self, generation: int, request: Callable[[], Awaitable[Any]], on_result: Callable[[Any], None]
    ) -> None:
        try:
            result = await request()
        except ClientError as exc:
            if exc.code == ERROR_CANCELLED:
                if generation == self._manuscript_context_generation:
                    self.clear_manuscript_context()
                return
            if generation == self._request_generation:
                self._render_error(exc)
        except asyncio.CancelledError:
            if generation == self._manuscript_context_generation:
                self.clear_manuscript_context()
            return
        else:
            if generation == self._request_generation:
                on_result(result)
        finally:
            current = asyncio.current_task()
            if self._task is current or self._task is None:
                self._end_loading()
                if self._task is current:
                    self._task = None

    def _clear_outcome_surfaces(self) -> None:
        self.banner.clear()
        clear_field_error(self.query_edit, self.field_error)

    def _clear_stale_candidates(self) -> None:
        self._results_model.clear_rows()
        self.table.clearSelection()
        self._rebuild_category_filter()
        self._on_selection_changed()

    def _begin_loading(self) -> None:
        self._clear_outcome_surfaces()
        self._clear_localized_summary()
        self._clear_stale_candidates()
        self.search_button.setEnabled(False)
        self.progress.start()
        self.status_label.set_text(
            strings.TERMS_LOCALIZED_SEARCHING if self._selected_source_lang() is not None else strings.TERMS_SEARCHING
        )

    def _end_loading(self) -> None:
        self.progress.stop()
        self._apply_endpoint_state()

    # -- rendering ---------------------------------------------------------

    def _finish_lookup_render(
        self, has_matches: bool, query: str, *, empty_subtitle: str, empty_status: str
    ) -> None:
        if has_matches:
            self._filter_results()
            self._show_results()
            self.status_label.set_text(strings.STATUS_BAR_DONE)
        else:
            self.empty_card.set_content(
                strings.EMPTY_TERMS_NO_MATCH_TITLE, empty_subtitle, self._bridge_action(query)
            )
            self._show_empty_card()
            self.status_label.set_text(empty_status)
        self._on_selection_changed()

    def _render_result(self, result: TermsResult) -> None:
        self.banner.clear()
        self._localized_blocked = False
        self._clear_localized_summary()
        self._results_model.set_result(result)
        self.official_matches_updated.emit(result.matches)
        self._rebuild_category_filter()
        self._apply_request_id(result.request_id)
        self._finish_lookup_render(
            bool(result.matches),
            result.query,
            empty_subtitle=strings.EMPTY_TERMS_NO_MATCH_SUBTITLE,
            empty_status=strings.TERMS_EMPTY,
        )

    def _render_localized_result(
        self, result: LocalizedTermsResult | LocalizedTermCandidatesResult
    ) -> None:
        self.banner.clear()
        self._localized_blocked = False
        exact_matches = filter_exact_localized_matches(result.matches)
        self.official_matches_updated.emit(exact_matches)
        self._results_model.set_result(result, has_exact=bool(exact_matches))
        self._rebuild_category_filter()
        self._apply_request_id(result.request_id)
        self._render_localized_summary(result, exact_count=len(exact_matches))
        self._finish_lookup_render(
            bool(result.matches),
            result.query,
            empty_subtitle=strings.TERMS_LOCALIZED_EMPTY,
            empty_status=strings.TERMS_LOCALIZED_EMPTY,
        )

    def _render_localized_summary(
        self, result: LocalizedTermsResult | LocalizedTermCandidatesResult, *, exact_count: int
    ) -> None:
        total = len(result.matches)
        if exact_count:
            extra = total - exact_count
            text = (
                strings.TERMS_LOCALIZED_SUMMARY_EXACT_WITH_CANDIDATES.format(exact=exact_count, extra=extra)
                if extra
                else strings.TERMS_LOCALIZED_SUMMARY_EXACT.format(n=exact_count)
            )
        elif total:
            text = strings.TERMS_LOCALIZED_SUMMARY_CANDIDATES_ONLY.format(query=result.query, n=total)
        else:
            text = strings.TERMS_LOCALIZED_SUMMARY_EMPTY.format(query=result.query)
        self.localized_summary_label.setText(text)
        self._refresh_summary_action_state()
        self.localized_summary_host.setVisible(True)

    def _refresh_summary_action_state(self) -> None:
        result = self._results_model.localized_result
        if result is None:
            return
        show_miss = (not self._results_model.localized_has_exact) and bool(result.query)
        added = (result.source_lang, result.query) in self._pending_items
        self.review_later_button.setVisible(show_miss)
        self.review_later_button.setText(
            strings.TERMS_PENDING_REVIEW_ADDED if added else strings.TERMS_PENDING_REVIEW_ADD
        )
        self.review_later_button.setEnabled(show_miss and not added)
        show_personal = show_miss and result.source_lang in ("zh", "en")
        self.add_personal_term_button.setVisible(show_personal)
        self.add_personal_term_button.setEnabled(show_personal)
        self.copy_summary_button.setEnabled(bool(self.localized_summary_label.text()))

    def _rebuild_category_filter(self) -> None:
        self.category_filter.blockSignals(True)
        self.category_filter.clear()
        self.category_filter.addItem(strings.TERMS_FILTER_ALL, None)
        for category in self._results_model.categories():
            self.category_filter.addItem(category_display_label(category), category)
        self.category_filter.blockSignals(False)
        self._proxy_model.set_category(None)

    def _filter_results(self) -> None:
        category = self.category_filter.currentData()
        self._proxy_model.set_category(category if isinstance(category, str) else None)
        if self._proxy_model.rowCount() > 0:
            self.table.selectRow(0)
        else:
            self.table.clearSelection()
        self._on_selection_changed()

    def _selected_match(self) -> Any:
        selection = self.table.selectionModel()
        selected = selection.selectedRows() if selection is not None else []
        return self._proxy_model.match_at_proxy(selected[0].row()) if selected else None

    def _on_selection_changed(self) -> None:
        match = self._selected_match()
        localized = isinstance(match, LocalizedTermMatch)
        self.detail_prompt.setVisible(match is None)
        self.detail_ko_label.setText(f"{strings.TERMS_COLUMN_KO}：" if localized else "")
        self.detail_zh.setText(match.zh if match else "")
        self.detail_en.setText(match.en if match else "")
        self.detail_category.setText(category_display_label(match.category) if match else "")
        ja_text = ko_text = score_text = reason_text = meta_text = ""
        if localized:
            ja_text = f"{strings.TERMS_COLUMN_JA}：{match.ja or strings.TERMS_MISSING_SURFACE}"
            self.detail_ko.setStyleSheet(f'font-family: "{_KOREAN_FONT}";' if match.ko else "")
            ko_text = match.ko or strings.TERMS_MISSING_SURFACE
            if isinstance(match, LocalizedTermCandidateMatch):
                meta_text = strings.TERMS_DETAILS_META_CATEGORY_MATCH.format(
                    category=self.detail_category.text(),
                    match_kind=_match_kind_label(_localized_match_kind(match)),
                )
            else:
                meta_text = strings.TERMS_DETAILS_META_CATEGORY.format(category=self.detail_category.text())
        elif match is not None:
            score_text = f"{match.score:.2f}"
            reason_text = _REASON_LABELS.get(match.reason, match.reason)
            meta_text = strings.TERMS_DETAILS_META.format(
                category=self.detail_category.text(), score=score_text, reason=reason_text
            )
        self.detail_ja.setText(ja_text)
        self.detail_ko.setText(ko_text)
        self.detail_score.setText(score_text)
        self.detail_reason.setText(reason_text)
        self.detail_metadata.setText(meta_text)

        self.copy_zh_button.setEnabled(match is not None)
        self.copy_en_button.setEnabled(match is not None)
        self.copy_ja_button.setEnabled(localized and match.surface("ja") is not None)
        self.copy_ko_button.setEnabled(localized and match.surface("ko") is not None)
        has_zh_en = match is not None and bool(str(match.zh or "").strip()) and bool(str(match.en or "").strip())
        self.adopt_pair_button.setEnabled(has_zh_en)
        self.detail_candidate_note.setVisible(
            isinstance(match, LocalizedTermCandidateMatch) and _localized_match_kind(match) != "exact"
        )
        self.lookup_knowledge_button.setEnabled(
            match is not None
            and self._api_client.is_configured
            and not self.knowledge_panel.is_capability_unavailable()
        )

    def _selected_surface(self, lang: str) -> str:
        match = self._selected_match()
        return (match.surface(lang) or "") if isinstance(match, LocalizedTermMatch) else ""

    def _on_index_double_clicked(self, index: QModelIndex) -> None:
        if index.isValid():
            self._on_cell_double_clicked(index.row(), index.column())

    def _on_cell_double_clicked(self, row: int, column: int) -> None:
        if self._selected_source_lang() is None or (lang := _LOCALIZED_COLUMN_LANGS.get(column)) is None:
            return
        match = self._proxy_model.match_at_proxy(row)
        if isinstance(match, LocalizedTermMatch) and (surface := match.surface(lang)):
            self._copy_detail(surface)

    def _on_lookup_knowledge_for_selection(self) -> None:
        query = self.detail_zh.text().strip() or self.detail_en.text().strip()
        if query:
            self.knowledge_panel.prefill(query, expand=True, submit=True)

    @property
    def manuscript_context(self) -> ManuscriptLookupContext | None:
        return self._manuscript_context

    def begin_manuscript_lookup(self, context: ManuscriptLookupContext, *, auto_search: bool = True) -> None:
        generation = self._bump_request_generation()
        old_task, self._task = self._task, None
        if old_task is not None and not old_task.done():
            old_task.cancel()
        self.progress.stop()
        self._clear_outcome_surfaces()
        self._clear_localized_summary()
        self._clear_stale_candidates()
        index = self.source_lang_selector.findData(context.source_lang)
        if index >= 0 and self.source_lang_selector.currentIndex() != index:
            self.source_lang_selector.setCurrentIndex(index)
            generation = self._request_generation
        self._manuscript_context = context
        self._manuscript_context_generation = generation
        direction_text = strings.DIRECTION_TO_ZH if context.direction == "zh" else strings.DIRECTION_TO_EN
        self.manuscript_context_label.setText(
            strings.TERMS_MANUSCRIPT_CONTEXT_LABEL.format(title=context.document_title, direction=direction_text)
        )
        self.manuscript_context_bar.setVisible(True)
        self.query_edit.setText(context.query)
        self.query_edit.setFocus()
        if auto_search and context.query.strip():
            self._on_search_clicked(replace_in_flight=True)

    def clear_manuscript_context(self) -> None:
        self._manuscript_context = None
        self._manuscript_context_generation = None
        self.manuscript_context_bar.setVisible(False)
        self.manuscript_context_label.clear()

    def _on_return_to_manuscript_clicked(self) -> None:
        ctx = self._manuscript_context
        if ctx is not None:
            self.manuscript_return_requested.emit(ctx)
            if self._manuscript_context == ctx:
                self.clear_manuscript_context()

    def _on_adopt_pair_clicked(self) -> None:
        match = self._selected_match()
        if match is None:
            return
        zh, en = str(getattr(match, "zh", "") or "").strip(), str(getattr(match, "en", "") or "").strip()
        if not zh or not en:
            return
        match_kind = (
            _localized_match_kind(match)
            if isinstance(match, LocalizedTermMatch)
            else str(getattr(match, "reason", "exact") or "exact")
        )
        ctx = self._manuscript_context
        self.candidate_pair_selected.emit(zh, en, match_kind, ctx)
        if ctx is not None and self._manuscript_context == ctx:
            self.clear_manuscript_context()

    def set_capabilities(self, capabilities: frozenset[str] | None) -> None:
        self._capabilities = capabilities
        self.knowledge_panel.set_capabilities(capabilities)
        if not self._results_model.matches:
            self._apply_lookup_mode()
        self._on_selection_changed()
        if (
            self._selected_source_lang() is None
            or self._results_model.matches
            or (self._task is not None and not self._task.done())
        ):
            return
        if self._localized_unavailable():
            self._show_localized_unavailable()
        elif self._localized_blocked:
            self._localized_blocked = False
            self._show_idle_state()

    def _copy_detail(self, value: str) -> None:
        if copy_to_clipboard(value):
            self.status_label.set_text(strings.STATUS_COPIED)

    # -- conclusion actions and the session review list --------------------

    def _summary_copy_text(self) -> str:
        lines = [self.localized_summary_label.text()]
        missing = strings.TERMS_MISSING_SURFACE
        for match in self._results_model.matches:
            if isinstance(match, LocalizedTermMatch):
                lines.append(
                    f"{_match_kind_label(_localized_match_kind(match))} | {match.zh} | {match.en} | "
                    f"{match.ja or missing} | {match.ko or missing} | {category_display_label(match.category)}"
                )
        return "\n".join(line for line in lines if line)

    def _on_copy_summary(self) -> None:
        self._copy_detail(self._summary_copy_text())

    def _on_add_pending_clicked(self) -> None:
        result = self._results_model.localized_result
        if result is not None and not self._results_model.localized_has_exact:
            self.add_pending_item(result.source_lang, result.query)

    def _on_add_personal_term_clicked(self) -> None:
        result = self._results_model.localized_result
        if result is not None:
            self._request_personal_term(result.source_lang, result.query)

    @property
    def pending_items(self) -> tuple[tuple[str, str], ...]:
        return tuple(self._pending_items)

    def add_pending_item(self, source_lang: str, query: str) -> bool:
        if not is_localized_source_lang(source_lang) or not (clean := str(query or "").strip()):
            return False
        key = (source_lang, clean)
        if key in self._pending_items:
            self._refresh_summary_action_state()
            return False
        self._pending_items.append(key)
        self.pending_rows_layout.addWidget(self._create_pending_row(source_lang, clean))
        self._update_pending_header()
        self._refresh_summary_action_state()
        self.status_label.set_text(strings.TERMS_PENDING_REVIEW_ADDED_NOTICE)
        return True

    def remove_pending_item(self, source_lang: str, query: str) -> bool:
        try:
            index = self._pending_items.index((source_lang, str(query or "").strip()))
        except ValueError:
            return False
        del self._pending_items[index]
        if (item := self.pending_rows_layout.takeAt(index)) is not None and (widget := item.widget()) is not None:
            widget.setParent(None)
            widget.deleteLater()
        self._update_pending_header()
        self._refresh_summary_action_state()
        self.status_label.set_text(strings.TERMS_PENDING_REVIEW_REMOVED_NOTICE)
        return True

    def _update_pending_header(self) -> None:
        count = len(self._pending_items)
        if count == 0:
            self.pending_panel.setVisible(False)
            return
        self.pending_title_label.setText(strings.TERMS_PENDING_REVIEW_TITLE.format(n=count))
        self.pending_note_label.setText(strings.TERMS_PENDING_REVIEW_NOTE)
        self.pending_panel.setVisible(True)

    def _create_pending_row(self, source_lang: str, query: str) -> QFrame:
        row = QFrame(self.pending_list_host)
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(8)
        lang_label = _LOCALIZED_LANG_LABELS.get(source_lang, source_lang)
        label = make_label(f"{lang_label} · {query}", row, object_name="secondaryText", word_wrap=True, selectable=True)
        label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        label.setToolTip(query)
        row_layout.addWidget(label, 1)
        buttons: list[tuple[str, Callable[..., object]]] = [
            (strings.TERMS_PENDING_REVIEW_RETRY, lambda _c=False, lang=source_lang, text=query: self._requery_pending(lang, text)),
            (strings.TERMS_PENDING_REVIEW_COPY, lambda _c=False, text=query: self._copy_detail(text)),
        ]
        if source_lang in ("zh", "en"):
            buttons.append(
                (strings.TERMS_ADD_PERSONAL_TERM, lambda _c=False, lang=source_lang, text=query: self._request_personal_term(lang, text))
            )
        buttons.append(
            (strings.TERMS_PENDING_REVIEW_REMOVE, lambda _c=False, lang=source_lang, text=query: self.remove_pending_item(lang, text))
        )
        for text, callback in buttons:
            row_layout.addWidget(make_button(text, row, object_name="linkButton", clicked=callback))
        return row

    def _requery_pending(self, source_lang: str, query: str) -> None:
        if self._task is not None and not self._task.done():
            return
        index = self.source_lang_selector.findData(source_lang)
        if index < 0:
            return
        if self.source_lang_selector.currentIndex() != index:
            self.source_lang_selector.setCurrentIndex(index)
        else:
            self._clear_outcome_surfaces()
            self._clear_localized_summary()
            self._show_idle_state()
        self.query_edit.setText(query)
        self._on_search_clicked()

    def _request_personal_term(self, source_lang: str, query: str) -> None:
        if source_lang not in ("zh", "en") or not (clean := str(query or "").strip()):
            return
        self.personal_term_requested.emit(clean, "en" if source_lang == "zh" else "zh")

    def _render_error(self, exc: ClientError) -> None:
        self.clear_manuscript_context()
        presentation = presentation_for(exc.code)
        self._clear_matches()
        self.status_label.set_text(strings.STATUS_BAR_LAST_REQUEST_FAILED)

        if presentation.surface == SURFACE_FIELD:
            show_field_error(self.query_edit, self.field_error, presentation.message)
            self._apply_request_id(exc.request_id)
            return

        actions: list[tuple[str, Callable[[], None]]] = []
        if presentation.action == ACTION_RETRY:
            actions.append((presentation.action_label, self._on_search_clicked))
        if presentation.action == ACTION_ENTER_TOKEN and self._on_enter_token is not None:
            actions.append((presentation.action_label, self._on_enter_token))
        if (
            exc.code == ERROR_LOCALIZED_TERMS_UNAVAILABLE
            and isinstance(self._api_client, DirectClient)
            and callable(self._on_open_dictionary_settings)
        ):
            actions.append((strings.ACTION_OPEN_DICTIONARY_SETTINGS, self._on_open_dictionary_settings))
        self.banner.show_message(presentation.message, presentation.severity, actions=actions)
        self._apply_request_id(exc.request_id)
        if exc.code == ERROR_LOCALIZED_TERMS_UNAVAILABLE:
            self._show_localized_unavailable()
            self._apply_request_id(exc.request_id)

    # -- states ------------------------------------------------------------

    def _clear_matches(self) -> None:
        self._clear_localized_summary()
        self._results_model.clear_rows()
        self._on_selection_changed()
        self.empty_card.set_content(strings.EMPTY_TERMS_FAILED_TITLE, strings.EMPTY_TERMS_FAILED_SUBTITLE)
        self._show_empty_card()

    def _show_idle_state(self, after_endpoint_change: bool = False) -> None:
        self._clear_localized_summary()
        self._results_model.clear_rows()
        self._on_selection_changed()
        self._apply_request_id()
        if not self._api_client.is_configured:
            if isinstance(self._api_client, DirectClient):
                action = (
                    (strings.ACTION_OPEN_DICTIONARY_SETTINGS, self._on_open_dictionary_settings)
                    if callable(self._on_open_dictionary_settings)
                    else None
                )
                subtitle = strings.EMPTY_DIRECT_DICTIONARY_SUBTITLE
                snapshot = self._api_client.bootstrap.snapshot()
                if snapshot.waiting_for_peer:
                    subtitle = strings.DICTIONARY_PEER_PREPARING
                elif snapshot.preparing:
                    subtitle, action = strings.WORKBENCH_DIRECT_BOOTSTRAPPING, None
                elif snapshot.state == STATE_ERROR:
                    subtitle = strings.STATUS_BAR_LOCAL_DICT_ERROR
                elif self._on_prepare_dictionary:
                    action = (strings.WORKBENCH_DIRECT_NEEDS_SETUP, self._on_prepare_dictionary)
                self.empty_card.set_content(strings.EMPTY_TERMS_UNCONFIGURED_TITLE, subtitle, action)
                self.status_label.clear()
            else:
                self.empty_card.set_content(strings.EMPTY_TERMS_UNCONFIGURED_TITLE, strings.EMPTY_UNCONFIGURED_SUBTITLE)
                self.status_label.set_text(strings.STATUS_BAR_NOT_CONFIGURED)
        elif after_endpoint_change:
            self.empty_card.set_content(strings.ENDPOINT_CHANGED_TITLE, strings.ENDPOINT_CHANGED_SUBTITLE)
            self.status_label.set_text(strings.STATUS_BAR_READY)
        elif self._selected_source_lang() is not None:
            self.empty_card.set_content(
                strings.TERMS_LOCALIZED_IDLE_TITLE,
                strings.TERMS_LOCALIZED_CANDIDATES_IDLE_SUBTITLE
                if self._localized_candidates_available()
                else strings.TERMS_LOCALIZED_IDLE_SUBTITLE,
            )
            self.status_label.set_text(strings.STATUS_BAR_READY)
        else:
            self.empty_card.set_content(strings.EMPTY_TERMS_TITLE, strings.EMPTY_TERMS_SUBTITLE)
            self.status_label.set_text(strings.STATUS_BAR_READY)
        self._show_empty_card()

    def _show_sentence_state(self, query: str) -> None:
        self._clear_outcome_surfaces()
        self._clear_localized_summary()
        self._results_model.clear_rows()
        self._on_selection_changed()
        self._apply_request_id()
        self.empty_card.set_content(
            strings.TERMS_SENTENCE_HINT_TITLE, strings.TERMS_SENTENCE_HINT_SUBTITLE, self._bridge_action(query)
        )
        self._show_empty_card()
        self.status_label.clear()

    def _bridge_action(self, query: str) -> tuple[str, object]:
        shortened = self.fontMetrics().elidedText(query, Qt.TextElideMode.ElideRight, BRIDGE_QUERY_PIXELS)
        return (
            strings.TERMS_TRANSLATE_BRIDGE_BUTTON.format(query=shortened),
            lambda: self.translate_requested.emit(query),
        )

    def _show_empty_card(self) -> None:
        self.empty_card.setVisible(True)
        self.results_splitter.setVisible(False)

    def _show_results(self) -> None:
        self.empty_card.setVisible(False)
        self.results_splitter.setVisible(True)

    def _apply_endpoint_state(self) -> None:
        configured = self._api_client.is_configured
        self.search_button.setEnabled(configured)
        unconfigured_tip = (
            strings.TOOLTIP_NEEDS_LOCAL_DICTIONARY
            if isinstance(self._api_client, DirectClient)
            else strings.TOOLTIP_NEEDS_ENDPOINT
        )
        self.search_button.setToolTip("" if configured else unconfigured_tip)
        if hasattr(self, "knowledge_panel"):
            self.knowledge_panel._sync_controls()
            self._on_selection_changed()

    def refresh_for_dictionary_state(self) -> None:
        self._apply_endpoint_state()
        if self._results_model.matches or self.empty_card.isHidden():
            return
        if (
            self._api_client.is_configured
            and self._selected_source_lang() is not None
            and self._localized_unavailable()
        ):
            self._show_localized_unavailable()
            return
        self._show_idle_state()

    def _apply_request_id(self, request_id: str | None = NO_REQUEST) -> None:
        applicable = request_id is not NO_REQUEST
        self._request_id = request_id if applicable else None
        self.diagnostics_button.setVisible(applicable)
        self._request_id_row.setVisible(applicable and self.diagnostics_button.isChecked())
        if not applicable:
            return
        shown = self._request_id if self._request_id else strings.REQUEST_ID_PLACEHOLDER
        self._request_id_label.setText(strings.REQUEST_ID_LABEL.format(request_id=shown))
        self._request_id_label.setToolTip(shown)
        self._copy_button.setEnabled(self._request_id is not None)

    def _on_copy_request_id(self) -> None:
        if self._request_id:
            self._copy_detail(self._request_id)

    # -- endpoint change ---------------------------------------------------

    def focus_input(self) -> None:
        self.query_edit.setFocus()
        self.query_edit.selectAll()

    def set_api_client(self, api_client: ApiClient) -> None:
        self._api_client = api_client
        self.knowledge_panel.set_api_client(api_client)
        self._apply_endpoint_state()

    def _cancel_lookup(self) -> None:
        self._bump_request_generation()
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self.progress.stop()

    def cancel_background_work(self) -> None:
        self._cancel_lookup()
        self.knowledge_panel.cancel_background_work()

    def reset_for_endpoint_change(self) -> None:
        """Drop everything that came from the previous server address."""
        # Leave ``_task`` set until its own ``finally`` releases the slot.
        self._cancel_lookup()
        self.clear_manuscript_context()
        self._clear_outcome_surfaces()
        self._clear_localized_summary()
        self._capabilities = None
        self._localized_blocked = False
        self._apply_lookup_mode(clear_rows=True)
        self.knowledge_panel.reset_for_endpoint_change()
        self._apply_endpoint_state()
        self._show_idle_state(after_endpoint_change=True)
