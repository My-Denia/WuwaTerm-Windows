"""Exact dictionary term lookup: a query field and a results table.

A search starts when the owner asks for one - the button or Enter - and at no
other moment. There is no timer in this module and nothing here reacts to
``textChanged``; a lookup that searched while the query was being typed lived
here for part of this branch's history and was withdrawn whole, because the
machinery it needed (a debounce, a monotonic generation to drop replies from
superseded searches, an invalidation path on every keystroke) kept removing
behaviours this file had before it. See the ``instant search`` issue for what
would have to be settled before it comes back.

One request at a time, guarded the way it was before: the button is disabled
while a search runs, but Enter in the field reaches the handler directly, so
the handler itself refuses to start a second task. Without that guard each
press starts another request and overwrites ``_task``, and replies can land
out of order with the table showing an older query's results.

A request cancelled by this view - which happens only when the address
changes - is not an event the owner caused, so its outcome is not rendered.
``ApiClient._request`` CONSUMES ``CancelledError`` and raises
``ClientError(ERROR_CANCELLED)`` instead, so the cancelled task returns
normally and arrives here looking like an outcome; drawing it would put a
failure on top of the empty state the address change just produced.

Two lookup modes share the one request slot. The default keeps the historical
Chinese/English smart lookup (``GET /v1/terms``: exact, pinyin and fuzzy);
naming a language in the mode selector switches to four-language EXACT lookup
(``GET /v1/terms/localized``). The language is always explicit and never
guessed from the query's script, and a Japanese or Korean query is never
answered by the smart endpoint - when the capability is absent the area says
so and offers the dictionary settings instead of searching anyway. When the
server also advertises ``localized-terms-candidates-v1`` (Core ADR 0028) the
same request opts into ``match=candidates`` and shows exact/prefix/contains
tiers; an older server keeps the exact-only request. A miss can only be put
on the session's in-memory review list by an explicit click, never stored.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from .. import strings
from ..api import ApiClient, TermsResult
from ..errors import ERROR_CANCELLED, ERROR_LOCALIZED_TERMS_UNAVAILABLE, ClientError
from ..client_factory import DirectClient
from ..services.dictionary_bootstrap import STATE_ERROR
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
from .components import (
    NO_REQUEST,
    Banner,
    ChevronComboBox,
    EmptyStateCard,
    FieldError,
    ProgressLine,
    StatusStrip,
    mark_field_invalid,
)
from .error_presentation import (
    ACTION_ENTER_TOKEN,
    ACTION_RETRY,
    SURFACE_FIELD,
    presentation_for,
)
from .knowledge_panel import KnowledgePanel, category_display_label

_COLUMNS = (
    strings.TERMS_COLUMN_ZH,
    strings.TERMS_COLUMN_EN,
    strings.TERMS_COLUMN_CATEGORY,
    strings.TERMS_COLUMN_SCORE,
    strings.TERMS_COLUMN_REASON,
)

# The same five columns in four-language mode: the two extra official
# surfaces replace the match score and reason, which the exact endpoint does
# not rank. The order is the one a reader compares in - Chinese first, since
# it is the pivot every other surface is paired with.
_LOCALIZED_COLUMNS = (
    strings.TERMS_COLUMN_ZH,
    strings.TERMS_COLUMN_EN,
    strings.TERMS_COLUMN_JA,
    strings.TERMS_COLUMN_KO,
    strings.TERMS_COLUMN_CATEGORY,
)

# Candidate results add the tier column after the four surfaces and category.
_LOCALIZED_CANDIDATE_COLUMNS = (
    *_LOCALIZED_COLUMNS,
    strings.TERMS_COLUMN_MATCH_KIND,
)

# Which language a localized table column carries, for per-language copy.
_KOREAN_FONT = "Malgun Gothic"
_LOCALIZED_COLUMN_LANGS = {0: "zh", 1: "en", 2: "ja", 3: "ko"}

_LOCALIZED_LANG_LABELS = {
    "zh": strings.TERMS_COLUMN_ZH,
    "en": strings.TERMS_COLUMN_EN,
    "ja": strings.TERMS_COLUMN_JA,
    "ko": strings.TERMS_COLUMN_KO,
}

# Candidate tiers are shown with words, never the wire enum value.
_MATCH_KIND_LABELS = {
    "exact": strings.TERMS_MATCH_KIND_EXACT,
    "prefix": strings.TERMS_MATCH_KIND_PREFIX,
    "contains": strings.TERMS_MATCH_KIND_CONTAINS,
}


def _localized_match_kind(match: object) -> str:
    if not hasattr(match, "match_kind"):
        # Legacy localized-terms-v1 rows carry no match_kind and are exact.
        return "exact"
    kind = getattr(match, "match_kind", None)
    return kind if isinstance(kind, str) and kind in LOCALIZED_MATCH_KINDS else "other"


def _match_kind_label(kind: str) -> str:
    return _MATCH_KIND_LABELS.get(kind, strings.TERMS_MATCH_KIND_OTHER)

# Past this many characters, or with a line break anywhere in it, the text is
# a sentence rather than a term. `GET /v1/terms` would answer it with an empty
# table, which reads as "no such term" instead of "wrong tool". Checked when
# the search is submitted, so it costs nothing until then.
MAX_TERM_LENGTH = 40

# How much room the bridge button gives the query before shortening it. The
# button restates what the owner typed, and a pasted sentence would otherwise
# stretch the card past the window.
BRIDGE_QUERY_PIXELS = 160

# The service's own vocabulary for WHY a row matched (src/wuwaterm/lookup.py):
# an exact hit, one of four pinyin routes, a similarity match, or a score too
# low to mean anything.
_REASON_LABELS = {
    "exact": strings.REASON_LABEL_EXACT,
    "pinyin": strings.REASON_LABEL_PINYIN_FULL,
    "pinyin-abbrev": strings.REASON_LABEL_PINYIN_INITIALS,
    "pinyin-prefix": strings.REASON_LABEL_PINYIN_PREFIX,
    "pinyin-substring": strings.REASON_LABEL_PINYIN_CONTAINS,
    "fuzzy": strings.REASON_LABEL_FUZZY,
    "low-score": strings.REASON_LABEL_LOW_SCORE,
}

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
    clean_zh = zh.strip()
    clean_en = en.strip()
    if direction == "zh":
        return clean_en, clean_zh
    return clean_zh, clean_en


class _TermsTableModel(QAbstractTableModel):
    """Single result model for smart, four-language exact and candidate lookups."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._matches: tuple = ()
        self._columns: tuple[str, ...] = _COLUMNS
        self._mode: str = "smart"
        self._localized_result: LocalizedTermsResult | LocalizedTermCandidatesResult | None = None
        self._localized_has_exact: bool = False
        self._korean_font = QFont(_KOREAN_FONT)

    @property
    def matches(self) -> tuple:
        return self._matches

    @property
    def localized_result(self) -> LocalizedTermsResult | LocalizedTermCandidatesResult | None:
        return self._localized_result

    @property
    def localized_has_exact(self) -> bool:
        return self._localized_has_exact

    def match_at(self, row: int) -> Any:
        return self._matches[row] if 0 <= row < len(self._matches) else None

    def categories(self) -> list[str]:
        return sorted({match.category for match in self._matches})

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self._matches)

    def columnCount(self, parent: QModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self._columns)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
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
        row = index.row()
        col = index.column()
        if not (0 <= row < len(self._matches) and 0 <= col < len(self._columns)):
            return None
        match = self._matches[row]
        if role == Qt.ItemDataRole.UserRole:
            return match
        if role == Qt.ItemDataRole.FontRole:
            if (
                self._mode != "smart"
                and _LOCALIZED_COLUMN_LANGS.get(col) == "ko"
                and getattr(match, "ko", None)
            ):
                return self._korean_font
            return None
        if role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return None
        if self._mode == "smart":
            if col == 0:
                return match.zh
            if col == 1:
                return match.en
            if col == 2:
                return category_display_label(match.category)
            if col == 3:
                return f"{match.score:.2f}"
            return _REASON_LABELS.get(match.reason, match.reason)
        if col == 0:
            return match.zh
        if col == 1:
            return match.en
        if col == 2:
            return match.ja or strings.TERMS_MISSING_SURFACE
        if col == 3:
            return match.ko or strings.TERMS_MISSING_SURFACE
        if col == 4:
            return category_display_label(match.category)
        return _match_kind_label(_localized_match_kind(match))

    def set_columns(
        self,
        mode: str,
        columns: tuple[str, ...],
        *,
        clear_rows: bool = False,
    ) -> None:
        drop_rows = (clear_rows or self._mode != mode) and bool(self._matches)
        if not drop_rows and self._mode == mode and self._columns == columns:
            if clear_rows:
                self._localized_result = None
                self._localized_has_exact = False
            return
        self.beginResetModel()
        self._mode = mode
        self._columns = columns
        if drop_rows or clear_rows:
            self._matches = ()
            self._localized_result = None
            self._localized_has_exact = False
        self.endResetModel()

    def set_smart_matches(self, matches: tuple) -> None:
        self.beginResetModel()
        self._mode = "smart"
        self._columns = _COLUMNS
        self._matches = matches
        self._localized_result = None
        self._localized_has_exact = False
        self.endResetModel()

    def set_localized_result(
        self,
        result: LocalizedTermsResult | LocalizedTermCandidatesResult,
        *,
        has_exact: bool,
        is_candidate: bool,
    ) -> None:
        self.beginResetModel()
        self._mode = "localized_candidates" if is_candidate else "localized"
        self._columns = _LOCALIZED_CANDIDATE_COLUMNS if is_candidate else _LOCALIZED_COLUMNS
        self._matches = result.matches
        self._localized_result = result
        self._localized_has_exact = has_exact
        self.endResetModel()

    def clear_localized_metadata(self) -> None:
        self._localized_result = None
        self._localized_has_exact = False

    def clear_rows(self) -> None:
        self._localized_result = None
        self._localized_has_exact = False
        if not self._matches:
            return
        self.beginResetModel()
        self._matches = ()
        self.endResetModel()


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
        category = self._category
        if category is None:
            return True
        match = self._source.match_at(source_row)
        return match is not None and match.category == category

    def match_at_proxy(self, proxy_row: int) -> Any:
        if not 0 <= proxy_row < self.rowCount():
            return None
        src = self.mapToSource(self.index(proxy_row, 0))
        return self._source.match_at(src.row()) if src.isValid() else None


class TermsView(QWidget):
    """The term lookup area: one field, one button, one table."""

    # Carries the current query to the translation area. A view that reached
    # for the main window instead would import the window that imports it, and
    # the empty-result bridge is the only thing it needs from up there.
    translate_requested = Signal(str)
    official_matches_updated = Signal(object)
    # (source, direction) for the existing personal glossary dialog. Only
    # zh/en misses emit this; ja/ko never reach the glossary.
    personal_term_requested = Signal(str, str)
    # Explicit adoption of one official row's complete (zh, en) pair plus its
    # match_kind and optional ManuscriptLookupContext. Never carries ja/ko query.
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
        # The credential dialog belongs to the window, not to an area. Without
        # a way to reach it, this view had to drop the "enter a new token"
        # action the dispatch table assigns to `unauthorized` and `forbidden`
        # - so the table classified an action that nothing could offer.
        self._on_enter_token = on_enter_token
        self._on_prepare_dictionary = on_prepare_dictionary
        self._on_open_dictionary_settings = on_open_dictionary_settings
        self._api_client = api_client
        self._task: asyncio.Task | None = None
        self._request_id: str | None = None
        # ``None`` means "not known yet": before the first capability
        # broadcast the four-language mode is attempted, and a server that
        # cannot serve it answers with its explicit 503 instead of an empty
        # table. A known set without the capability blocks the request.
        self._capabilities: frozenset[str] | None = None
        self._localized_blocked = False
        # A response is only allowed to render while it is still the current
        # request generation: a reply from a previous language or query can
        # never be mistaken for a miss or paint over the current table.
        self._request_generation = 0
        # Session-only pending review list, deduplicated by (source_lang, query).
        # Never persisted, never auto-filled; only an explicit click adds one.
        self._pending_items: list[tuple[str, str]] = []
        self._manuscript_context: ManuscriptLookupContext | None = None
        self._manuscript_context_generation: int | None = None

        self.banner = Banner(self)

        self.manuscript_context_bar = QFrame(self)
        self.manuscript_context_bar.setObjectName("editorSurface")
        ctx_layout = QHBoxLayout(self.manuscript_context_bar)
        ctx_layout.setContentsMargins(10, 6, 10, 6)
        ctx_layout.setSpacing(8)
        self.manuscript_context_label = QLabel(self.manuscript_context_bar)
        self.manuscript_context_label.setObjectName("secondaryText")
        self.manuscript_context_label.setWordWrap(True)
        self.manuscript_context_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.return_to_manuscript_button = QPushButton(
            strings.TERMS_MANUSCRIPT_RETURN_BUTTON, self.manuscript_context_bar
        )
        self.return_to_manuscript_button.setObjectName("secondaryButton")
        self.return_to_manuscript_button.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred
        )
        self.return_to_manuscript_button.clicked.connect(self._on_return_to_manuscript_clicked)
        ctx_layout.addWidget(self.manuscript_context_label, 1)
        ctx_layout.addWidget(self.return_to_manuscript_button)
        self.manuscript_context_bar.setVisible(False)

        self.query_edit = QLineEdit(self)
        self.query_edit.setObjectName("searchField")
        self.query_edit.setPlaceholderText(strings.TERMS_QUERY_PLACEHOLDER)
        self.query_edit.returnPressed.connect(self._on_search_clicked)
        # Clears a stale field-level rejection, and does NOTHING else. Read
        # `_on_query_changed` before adding anything to it: this is the one
        # `textChanged` connection in this module, and the reason searching
        # while typing was withdrawn is that starting requests from here needs
        # a debounce, an ordering guard and an invalidation path, none of
        # which exist any more. The same handler, doing the same one thing,
        # is on the translation area's editor.
        self.query_edit.textChanged.connect(self._on_query_changed)

        # One control, not two: the mode IS the language the query is typed
        # in. "Smart" keeps the historical Chinese/English fuzzy + pinyin
        # endpoint; naming a language switches to exact four-language lookup.
        self.mode_label = QLabel(strings.TERMS_MODE_LABEL, self)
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
        self.source_lang_selector.currentIndexChanged.connect(
            self._on_lookup_mode_changed
        )
        self.mode_label.setBuddy(self.source_lang_selector)

        # Disabled while a search runs and while the client has no address.
        # Both are the same statement - a press right now cannot produce an
        # answer - so both go through `_apply_endpoint_state`, which is what
        # the request path calls when it finishes rather than re-enabling the
        # button unconditionally and undoing the unconfigured state.
        self.search_button = QPushButton(strings.TERMS_SEARCH_BUTTON, self)
        self.search_button.setObjectName("secondaryButton")
        self.search_button.clicked.connect(self._on_search_clicked)

        self.field_error = FieldError(self)
        self.progress = ProgressLine(self)
        self.status_label = StatusStrip(self)
        # The status line is one row. Without a fixed vertical policy the
        # empty-state layout gives it the leftover height and pushes the
        # search row down with it.
        self.status_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )

        self.empty_card = EmptyStateCard(self)

        self._results_model = _TermsTableModel(self)
        self._proxy_model = _TermsCategoryProxy(self._results_model, self)
        self.table = QTableView(self)
        self.table.setModel(self._proxy_model)
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)
        self.table.doubleClicked.connect(self._on_index_double_clicked)
        # One line per term, equal row height, elided when wider than its column.
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideRight)

        self._request_id_label = QLabel(self)
        self._request_id_label.setObjectName("captionText")
        self._request_id_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self._copy_button = QPushButton(strings.REQUEST_ID_COPY_BUTTON, self)
        self._copy_button.setObjectName("linkButton")
        self._copy_button.clicked.connect(self._on_copy_request_id)

        # A widget of its own, and deliberately NOT inside the results host.
        # It used to live in there beside the table, and `_show_empty_card`
        # hides that whole host - so a lookup that failed, or found nothing,
        # stored the id and then hid it. The one outcome an operator is most
        # likely to be asked about was the one with no visible handle, which
        # is the opposite of what this row is for.
        self.diagnostics_button = QPushButton(strings.TRANSLATE_DIAGNOSTICS, self)
        self.diagnostics_button.setObjectName("linkButton")
        self.diagnostics_button.setCheckable(True)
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
        results_title = QLabel(strings.TERMS_RESULTS_TITLE, self._results_host)
        results_title.setObjectName("contextTitle")
        results_layout.addWidget(results_title)
        results_layout.addWidget(self.table, 1)

        self.detail_panel = QFrame(self)
        self.detail_panel.setObjectName("reviewInspector")
        detail_layout = QVBoxLayout(self.detail_panel)
        detail_title = QLabel(strings.TERMS_DETAILS_TITLE, self.detail_panel)
        detail_title.setObjectName("contextTitle")
        self.detail_prompt = QLabel(strings.TERMS_DETAILS_PROMPT, self.detail_panel)
        self.detail_prompt.setObjectName("secondaryText")
        self.detail_prompt.setWordWrap(True)
        self.detail_zh = QLabel(self.detail_panel)
        self.detail_zh.setObjectName("findingPair")
        self.detail_en = QLabel(self.detail_panel)
        self.detail_en.setObjectName("findingTitle")
        # Japanese and Korean surfaces exist only in four-language mode; the
        # widgets stay built and are hidden elsewhere, so the normal lookup's
        # detail panel is exactly what it was.
        self.detail_ja = QLabel(self.detail_panel)
        self.detail_ja.setObjectName("findingPair")
        # Framed labels otherwise add a font-dependent half-x indent
        # on top of the same findingPair padding used by the Korean row.
        self.detail_zh.setIndent(0)
        self.detail_ja.setIndent(0)
        # Malgun Gothic has Hangul but lacks the simplified 韩 in the
        # caption. Keep the caption in the body font to avoid another fallback.
        self.detail_ko_row = QFrame(self.detail_panel)
        self.detail_ko_row.setObjectName("findingPair")
        ko_layout = QHBoxLayout(self.detail_ko_row)
        ko_layout.setContentsMargins(0, 0, 0, 0)
        ko_layout.setSpacing(0)
        self.detail_ko_label = QLabel(self.detail_ko_row)
        self.detail_ko = QLabel(self.detail_ko_row)
        self.detail_ko.setTextFormat(Qt.TextFormat.PlainText)
        ko_layout.addWidget(self.detail_ko_label, 0, Qt.AlignmentFlag.AlignTop)
        ko_layout.addWidget(self.detail_ko, 1)
        self.detail_category = QLabel(self.detail_panel)
        self.detail_score = QLabel(self.detail_panel)
        self.detail_reason = QLabel(self.detail_panel)
        # Keep raw values separate for copy/accessibility while presenting a
        # single quiet metadata line below the actual English/Chinese pair.
        for value in (self.detail_category, self.detail_score, self.detail_reason):
            value.hide()
        for value in (self.detail_zh, self.detail_en, self.detail_ja, self.detail_ko):
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.detail_metadata = QLabel(self.detail_panel)
        self.detail_metadata.setObjectName("secondaryText")
        self.detail_metadata.setWordWrap(True)
        self.detail_candidate_note = QLabel(strings.TERMS_ADOPT_PAIR_CANDIDATE_NOTE, self.detail_panel)
        self.detail_candidate_note.setObjectName("noticeText")
        self.detail_candidate_note.setWordWrap(True)
        self.detail_candidate_note.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.detail_candidate_note.hide()
        self.copy_zh_button = QPushButton(strings.TERMS_COPY_ZH, self.detail_panel)
        self.copy_en_button = QPushButton(strings.TERMS_COPY_EN, self.detail_panel)
        self.copy_ja_button = QPushButton(strings.TERMS_COPY_JA, self.detail_panel)
        self.copy_ko_button = QPushButton(strings.TERMS_COPY_KO, self.detail_panel)
        for button in (
            self.copy_zh_button,
            self.copy_en_button,
            self.copy_ja_button,
            self.copy_ko_button,
        ):
            button.setObjectName("linkButton")
        self.copy_zh_button.clicked.connect(lambda: self._copy_detail(self.detail_zh.text()))
        self.copy_en_button.clicked.connect(lambda: self._copy_detail(self.detail_en.text()))
        # The extra languages copy the MATCH, not the label: a missing surface
        # renders as an em dash and its button is disabled, so the dash can
        # never be copied as if it were a term.
        self.copy_ja_button.clicked.connect(lambda: self._copy_detail(self._selected_surface("ja")))
        self.copy_ko_button.clicked.connect(lambda: self._copy_detail(self._selected_surface("ko")))
        self.lookup_knowledge_button = QPushButton(strings.KNOWLEDGE_LOOKUP_FROM_TERM, self.detail_panel)
        self.lookup_knowledge_button.setObjectName("linkButton")
        self.lookup_knowledge_button.setToolTip(strings.KNOWLEDGE_LOOKUP_FROM_TERM_TOOLTIP)
        self.lookup_knowledge_button.setEnabled(False)
        self.lookup_knowledge_button.clicked.connect(self._on_lookup_knowledge_for_selection)
        self.adopt_pair_button = QPushButton(strings.TERMS_ADOPT_PAIR_BUTTON, self.detail_panel)
        self.adopt_pair_button.setObjectName("secondaryButton")
        self.adopt_pair_button.setToolTip(strings.TERMS_ADOPT_PAIR_TOOLTIP)
        self.adopt_pair_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.adopt_pair_button.setEnabled(False)
        self.adopt_pair_button.clicked.connect(self._on_adopt_pair_clicked)
        # Two rows of two, and the knowledge/adopt actions on their own rows:
        # packing buttons into one line does not fit at 1.5x DPI.
        self.copy_actions_host = QFrame(self.detail_panel)
        self.copy_actions_host.setObjectName("termCopyActions")
        copy_grid = QGridLayout(self.copy_actions_host)
        copy_grid.setContentsMargins(0, 0, 0, 0)
        copy_grid.setHorizontalSpacing(8)
        copy_grid.setVerticalSpacing(4)
        copy_grid.addWidget(self.copy_zh_button, 0, 0)
        copy_grid.addWidget(self.copy_en_button, 0, 1)
        copy_grid.addWidget(self.copy_ja_button, 1, 0)
        copy_grid.addWidget(self.copy_ko_button, 1, 1)
        copy_grid.setColumnStretch(2, 1)
        self.adopt_actions_host = QFrame(self.detail_panel)
        self.adopt_actions_host.setObjectName("termAdoptActions")
        adopt_row = QHBoxLayout(self.adopt_actions_host)
        adopt_row.setContentsMargins(0, 0, 0, 0)
        adopt_row.addWidget(self.adopt_pair_button)
        adopt_row.addStretch(1)
        self.knowledge_actions_host = QFrame(self.detail_panel)
        self.knowledge_actions_host.setObjectName("termKnowledgeActions")
        knowledge_row = QHBoxLayout(self.knowledge_actions_host)
        knowledge_row.setContentsMargins(0, 0, 0, 0)
        knowledge_row.addWidget(self.lookup_knowledge_button)
        knowledge_row.addStretch(1)
        self.knowledge_panel = KnowledgePanel(
            api_client,
            self.detail_panel,
            compact=True,
            collapsible=True,
            expanded=False,
            on_enter_token=on_enter_token,
        )
        detail_layout.addWidget(detail_title)
        detail_layout.addWidget(self.detail_prompt)
        detail_layout.addWidget(self.detail_en)
        detail_layout.addWidget(self.detail_zh)
        detail_layout.addWidget(self.detail_ja)
        detail_layout.addWidget(self.detail_ko_row)
        detail_layout.addSpacing(10)
        detail_layout.addWidget(self.detail_metadata)
        detail_layout.addWidget(self.detail_candidate_note)
        detail_layout.addWidget(self.copy_actions_host)
        detail_layout.addWidget(self.adopt_actions_host)
        detail_layout.addWidget(self.knowledge_actions_host)
        detail_layout.addWidget(self.knowledge_panel)
        detail_layout.addStretch(1)
        self._on_selection_changed()

        self.results_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.detail_scroll = QScrollArea(self)
        self.detail_scroll.setWidget(self.detail_panel)
        self.detail_scroll.setWidgetResizable(True)
        self.detail_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.results_splitter.addWidget(self._results_host)
        self.results_splitter.addWidget(self.detail_scroll)
        self.results_splitter.setStretchFactor(0, 3)
        self.results_splitter.setStretchFactor(1, 2)
        self.results_splitter.setChildrenCollapsible(False)

        # The conclusion line and the actions that belong to a miss: copy the
        # conclusion, put the query on the session review list, or hand a
        # zh/en miss to the existing personal glossary dialog.
        self.localized_summary_host = QFrame(self)
        self.localized_summary_host.setObjectName("editorSurface")
        summary_layout = QVBoxLayout(self.localized_summary_host)
        summary_layout.setContentsMargins(12, 10, 12, 10)
        summary_layout.setSpacing(6)
        summary_top = QHBoxLayout()
        summary_top.setContentsMargins(0, 0, 0, 0)
        summary_top.setSpacing(8)
        self.localized_summary_label = QLabel(self.localized_summary_host)
        self.localized_summary_label.setObjectName("contextTitle")
        self.localized_summary_label.setWordWrap(True)
        self.localized_summary_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.copy_summary_button = QPushButton(
            strings.TERMS_COPY_CONCLUSION, self.localized_summary_host
        )
        self.copy_summary_button.setObjectName("linkButton")
        self.copy_summary_button.clicked.connect(self._on_copy_summary)
        summary_top.addWidget(self.localized_summary_label, 1)
        summary_top.addWidget(self.copy_summary_button)
        summary_actions = QHBoxLayout()
        summary_actions.setContentsMargins(0, 0, 0, 0)
        summary_actions.setSpacing(8)
        self.review_later_button = QPushButton(
            strings.TERMS_PENDING_REVIEW_ADD, self.localized_summary_host
        )
        self.review_later_button.setObjectName("secondaryButton")
        self.review_later_button.setToolTip(strings.TERMS_PENDING_REVIEW_NOTE)
        self.review_later_button.clicked.connect(self._on_add_pending_clicked)
        self.add_personal_term_button = QPushButton(
            strings.TERMS_ADD_PERSONAL_TERM, self.localized_summary_host
        )
        self.add_personal_term_button.setObjectName("secondaryButton")
        self.add_personal_term_button.clicked.connect(self._on_add_personal_term_clicked)
        summary_actions.addWidget(self.review_later_button)
        summary_actions.addWidget(self.add_personal_term_button)
        summary_actions.addStretch(1)
        summary_layout.addLayout(summary_top)
        summary_layout.addLayout(summary_actions)
        self.localized_summary_host.setVisible(False)

        # Session-only review list. Hidden until the person explicitly adds a
        # miss; never written to disk and cleared only by the list's buttons or
        # closing the window.
        self.pending_panel = QFrame(self)
        self.pending_panel.setObjectName("editorSurface")
        pending_layout = QVBoxLayout(self.pending_panel)
        pending_layout.setContentsMargins(12, 10, 12, 10)
        pending_layout.setSpacing(4)
        self.pending_title_label = QLabel(self.pending_panel)
        self.pending_title_label.setObjectName("contextTitle")
        self.pending_note_label = QLabel(strings.TERMS_PENDING_REVIEW_NOTE, self.pending_panel)
        self.pending_note_label.setObjectName("secondaryText")
        self.pending_note_label.setWordWrap(True)
        self.pending_scroll = QScrollArea(self.pending_panel)
        self.pending_scroll.setWidgetResizable(True)
        self.pending_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.pending_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.pending_scroll.setMaximumHeight(150)
        self.pending_list_host = QFrame()
        self.pending_rows_layout = QVBoxLayout(self.pending_list_host)
        self.pending_rows_layout.setContentsMargins(0, 0, 0, 0)
        self.pending_rows_layout.setSpacing(4)
        self.pending_rows_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.pending_scroll.setWidget(self.pending_list_host)
        pending_layout.addWidget(self.pending_title_label)
        pending_layout.addWidget(self.pending_note_label)
        pending_layout.addWidget(self.pending_scroll)
        self.pending_panel.setVisible(False)

        query_label = QLabel(strings.TERMS_QUERY_LABEL, self)
        query_label.setBuddy(self.query_edit)
        self.category_filter = ChevronComboBox(self)
        self.category_filter.setAccessibleName(strings.TERMS_FILTER_LABEL)
        self.category_filter.addItem(strings.TERMS_FILTER_ALL, None)
        self.category_filter.currentIndexChanged.connect(self._filter_results)
        # Keyboard order follows the visual row: query, mode, category, search.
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

        title = QLabel(strings.PAGE_TITLE_TERMS, self)
        title.setObjectName("contextTitle")
        # Keep the page title one line high. A plain QLabel can absorb the
        # leftover vertical space in the empty state, which makes the search
        # row look vertically centered instead of attached to the heading.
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

    # -- typing ------------------------------------------------------------

    def _on_query_changed(self) -> None:
        """Drop a field-level rejection that no longer has a subject.

        `invalid_request`, `input_too_long` and `payload_too_large` mark the
        query box itself invalid - a red outline plus a message under it.
        Those belong to the text that was rejected. Once the owner types
        something else, the outline is making a claim about a value the
        service has never seen, and the next submit is a long way off.

        It starts nothing. The area is submit-driven, and this handler exists
        only so a refusal stops describing text it was not about.
        """
        if self.field_error.is_showing():
            self.field_error.clear()
            mark_field_invalid(self.query_edit, False)

    # -- lookup mode -------------------------------------------------------

    def _selected_source_lang(self) -> str | None:
        """The explicitly selected query language, or ``None`` for smart lookup."""
        value = self.source_lang_selector.currentData()
        return value if isinstance(value, str) else None

    def _localized_unavailable(self) -> bool:
        """Whether the known capability set says four-language lookup is absent.

        Unknown (``None``) is not absent: the request is attempted and the
        server's own 503 is rendered, which is the only honest answer while
        the capability list has not arrived.
        """
        return (
            self._capabilities is not None
            and CAPABILITY_LOCALIZED_TERMS not in self._capabilities
        )

    def _localized_candidates_available(self) -> bool:
        """Whether the current service advertised candidate lookup.

        Only a known capability set turns this on; while unknown the exact
        request is used so an older server never receives a parameter it may
        not understand.
        """
        return (
            self._capabilities is not None
            and CAPABILITY_LOCALIZED_TERMS_CANDIDATES in self._capabilities
        )

    def _bump_request_generation(self) -> int:
        self._request_generation += 1
        return self._request_generation

    def _clear_localized_summary(self) -> None:
        self._results_model.clear_localized_metadata()
        self.localized_summary_label.clear()
        self.review_later_button.setVisible(False)
        self.add_personal_term_button.setVisible(False)
        self.localized_summary_host.setVisible(False)

    def _on_lookup_mode_changed(self) -> None:
        """Switch the table's shape and drop results from the other mode.

        A row from smart lookup has a score and no Japanese/Korean surfaces;
        showing it under four-language headers would relabel it as something
        it is not. The query text is kept - the owner is refining the same
        lookup - but the answer is not.
        """
        self._apply_lookup_mode(clear_rows=True)
        self._clear_outcome_surfaces()
        self._clear_localized_summary()
        self._bump_request_generation()
        # A reply that is already on its way belongs to the previous mode: its
        # rows have the other table's shape. Cancel it the way an address
        # change does; `_run_*` drops the resulting `cancelled` silently.
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self.progress.stop()
        self._rebuild_category_filter()
        self._on_selection_changed()
        self._localized_blocked = False
        if self._selected_source_lang() is not None and self._localized_unavailable():
            self._show_localized_unavailable()
        else:
            self._show_idle_state()

    def _apply_lookup_mode(self, *, clear_rows: bool = False) -> None:
        """Make the controls describe the selected mode, not the last one."""
        localized = self._selected_source_lang() is not None
        candidates = localized and self._localized_candidates_available()
        mode = "localized_candidates" if candidates else ("localized" if localized else "smart")
        columns = (
            _LOCALIZED_CANDIDATE_COLUMNS
            if candidates
            else (_LOCALIZED_COLUMNS if localized else _COLUMNS)
        )
        self._results_model.set_columns(mode, columns, clear_rows=clear_rows)
        self.query_edit.setPlaceholderText(
            (
                strings.TERMS_LOCALIZED_CANDIDATES_QUERY_PLACEHOLDER
                if candidates
                else strings.TERMS_LOCALIZED_QUERY_PLACEHOLDER
            )
            if localized
            else strings.TERMS_QUERY_PLACEHOLDER
        )
        for widget in (
            self.detail_ja,
            self.detail_ko_row,
            self.copy_ja_button,
            self.copy_ko_button,
        ):
            widget.setVisible(localized)
        self.table.setToolTip(
            strings.TERMS_COPY_HINT if localized else ""
        )

    def _show_localized_unavailable(self) -> None:
        """Say the four-language dictionary is absent - never search anyway.

        The alternative, quietly running the Chinese/English lookup, would
        answer a Japanese or Korean query with rows that do not contain it:
        an empty or misleading table that reads as "no such term".
        """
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
            strings.TERMS_LOCALIZED_UNAVAILABLE_DIRECT
            if direct
            else strings.TERMS_LOCALIZED_UNAVAILABLE_REMOTE,
            action,
        )
        self._show_empty_card()
        self.status_label.set_text(strings.TERMS_LOCALIZED_UNAVAILABLE_TITLE)

    # -- submitting --------------------------------------------------------

    def _on_search_clicked(self, _checked: bool = False, *, replace_in_flight: bool = False) -> None:
        """The only path that starts a lookup: the button, or Enter.

        The in-flight guard is first and is not an optimisation. The button
        is disabled for the duration of a search, but Enter in the query
        field calls this directly, so without the guard each press starts
        another request and overwrites `_task` - and two replies can then
        land out of order, leaving the table showing the older query.
        When ``replace_in_flight=True`` (a new manuscript selection lookup),
        the active task is superseded by bumping generation and cancelling it.
        """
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
            # The UI is short-circuited here purely to keep the screen quiet;
            # `_request` refuses an unconfigured client on its own, and that
            # refusal - not this line - is what makes the guarantee.
            return
        source_lang = self._selected_source_lang()
        if source_lang is None:
            self._start_search(query)
            return
        # Four-language exact lookup. It never falls back to the smart
        # Chinese/English endpoint: a ja/ko query would then be answered by a
        # table that never contained it.
        if self._localized_unavailable():
            self._clear_outcome_surfaces()
            self._show_localized_unavailable()
            return
        self._start_localized_search(query, source_lang)

    @staticmethod
    def _is_a_sentence(raw: str) -> bool:
        """Whether this text belongs in the translation area instead.

        The line break is tested on the RAW text: stripping would remove a
        trailing one and let a two-line paste through as a single term.
        """
        if "\n" in raw or "\r" in raw:
            return True
        return len(raw.strip()) > MAX_TERM_LENGTH

    # -- the request -------------------------------------------------------

    def _start_search(self, query: str) -> None:
        generation = self._bump_request_generation()
        if self._manuscript_context is not None:
            self._manuscript_context_generation = generation
        self._begin_loading()
        self._task = asyncio.ensure_future(self._run_search(query, generation))

    def _start_localized_search(self, query: str, source_lang: str) -> None:
        generation = self._bump_request_generation()
        if self._manuscript_context is not None:
            self._manuscript_context_generation = generation
        self._begin_loading()
        self._task = asyncio.ensure_future(
            self._run_localized_search(query, source_lang, generation)
        )

    async def _run_localized_search(
        self, query: str, source_lang: str, generation: int
    ) -> None:
        """One four-language lookup, with the same outcome rules.

        A service that advertises ``localized-terms-candidates-v1`` gets an
        opt-in ``match=candidates`` request; an older one keeps the original
        exact request and never sees an extra query parameter. Replies from a
        superseded generation (language switch, new query, endpoint change)
        are dropped before they can paint the table or count as a miss.
        """
        try:
            if self._localized_candidates_available():
                result = await self._api_client.lookup_localized_terms(
                    query,
                    source_lang,
                    limit=LOCALIZED_TERM_LIMIT,
                    match="candidates",
                )
            else:
                result = await self._api_client.lookup_localized_terms(
                    query, source_lang, limit=LOCALIZED_TERM_LIMIT
                )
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
                self._render_localized_result(result)
        finally:
            current = asyncio.current_task()
            if self._task is current or self._task is None:
                self._end_loading()
                if self._task is current:
                    self._task = None

    async def _run_search(self, query: str, generation: int) -> None:
        try:
            result = await self._api_client.lookup_terms(query)
        except ClientError as exc:
            if exc.code == ERROR_CANCELLED:
                # Only `reset_for_endpoint_change` or a superseding lookup
                # cancels. Drop silently, clearing manuscript context only
                # when this generation still owns it.
                if generation == self._manuscript_context_generation:
                    self.clear_manuscript_context()
                return
            if generation == self._request_generation:
                self._render_error(exc)
        except asyncio.CancelledError:
            # Cancelled between awaits, outside the API client's own handler.
            # Same silence, clearing manuscript context only if current.
            if generation == self._manuscript_context_generation:
                self.clear_manuscript_context()
            return
        else:
            if generation == self._request_generation:
                self._render_result(result)
        finally:
            current = asyncio.current_task()
            if self._task is current or self._task is None:
                self._end_loading()
                if self._task is current:
                    self._task = None

    def _clear_outcome_surfaces(self) -> None:
        """Take down everything the PREVIOUS outcome put on screen.

        Shared by the request path and by the local-routing branches that
        never start a request, so a refusal decided here cannot inherit a
        failure reported for different text.
        """
        self.banner.clear()
        self.field_error.clear()
        mark_field_invalid(self.query_edit, False)

    def _clear_stale_candidates(self) -> None:
        """Drop previous rows and selection so old candidates cannot be adopted while loading."""
        self._results_model.clear_rows()
        self.table.clearSelection()
        self._rebuild_category_filter()
        self._on_selection_changed()

    def _begin_loading(self) -> None:
        self._clear_outcome_surfaces()
        # Loading is not a miss: the previous conclusion, miss actions, and
        # previous candidates must not linger over or be adopted for the next query.
        self._clear_localized_summary()
        self._clear_stale_candidates()
        self.search_button.setEnabled(False)
        self.progress.start()
        self.status_label.set_text(
            strings.TERMS_LOCALIZED_SEARCHING
            if self._selected_source_lang() is not None
            else strings.TERMS_SEARCHING
        )

    def _end_loading(self) -> None:
        self.progress.stop()
        # Not `setEnabled(True)`: the button is also the unconfigured state's
        # to disable, and a search that finished must not hand it back when
        # there is still no address to send the next one to.
        self._apply_endpoint_state()

    # -- rendering ---------------------------------------------------------

    def _render_result(self, result: TermsResult) -> None:
        self.banner.clear()
        self._localized_blocked = False
        self._clear_localized_summary()
        self._results_model.set_smart_matches(result.matches)
        self.official_matches_updated.emit(result.matches)
        self._rebuild_category_filter()
        self._apply_request_id(result.request_id)
        if result.matches:
            self._filter_results()
            self._show_results()
            self.status_label.set_text(strings.STATUS_BAR_DONE)
        else:
            # An empty table and a table nobody has filled in yet look the
            # same, so the empty answer gets a card of its own - and the card
            # carries the query onward instead of making the owner retype it
            # in the other area.
            self.empty_card.set_content(
                strings.EMPTY_TERMS_NO_MATCH_TITLE,
                strings.EMPTY_TERMS_NO_MATCH_SUBTITLE,
                self._bridge_action(result.query),
            )
            self._show_empty_card()
            self.status_label.set_text(strings.TERMS_EMPTY)
        # Replacing the model can retain row 0 without emitting a fresh
        # selection change. Details must describe this response anyway.
        self._on_selection_changed()

    def _render_localized_result(
        self, result: LocalizedTermsResult | LocalizedTermCandidatesResult
    ) -> None:
        """Project one four-language answer into the table and the detail panel."""
        self.banner.clear()
        self._localized_blocked = False
        is_candidate_result = isinstance(result, LocalizedTermCandidatesResult) or any(
            isinstance(match, LocalizedTermCandidateMatch) for match in result.matches
        )
        exact_matches = filter_exact_localized_matches(result.matches)
        has_exact = bool(exact_matches)
        # Only exact official hits feed the manuscript's collision index; a
        # prefix/contains candidate is a lexical suggestion, not an exact hit
        # of the query the owner typed (Core ADR 0028).
        self.official_matches_updated.emit(exact_matches)
        self._results_model.set_localized_result(
            result,
            has_exact=has_exact,
            is_candidate=is_candidate_result,
        )
        self._rebuild_category_filter()
        self._apply_request_id(result.request_id)
        self._render_localized_summary(result, has_exact=has_exact)
        if result.matches:
            self._filter_results()
            self._show_results()
            self.status_label.set_text(strings.STATUS_BAR_DONE)
        else:
            self.empty_card.set_content(
                strings.EMPTY_TERMS_NO_MATCH_TITLE,
                strings.TERMS_LOCALIZED_EMPTY,
                self._bridge_action(result.query),
            )
            self._show_empty_card()
            self.status_label.set_text(strings.TERMS_LOCALIZED_EMPTY)
        self._on_selection_changed()

    def _render_localized_summary(
        self,
        result: LocalizedTermsResult | LocalizedTermCandidatesResult,
        *,
        has_exact: bool,
    ) -> None:
        """Put the conclusion first and offer only the actions it supports."""
        total = len(result.matches)
        if has_exact:
            exact_count = len(filter_exact_localized_matches(result.matches))
            extra = total - exact_count
            text = (
                strings.TERMS_LOCALIZED_SUMMARY_EXACT_WITH_CANDIDATES.format(
                    exact=exact_count, extra=extra
                )
                if extra
                else strings.TERMS_LOCALIZED_SUMMARY_EXACT.format(n=exact_count)
            )
        elif total:
            text = strings.TERMS_LOCALIZED_SUMMARY_CANDIDATES_ONLY.format(
                query=result.query, n=total
            )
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
            strings.TERMS_PENDING_REVIEW_ADDED
            if added
            else strings.TERMS_PENDING_REVIEW_ADD
        )
        self.review_later_button.setEnabled(show_miss and not added)
        show_personal = show_miss and result.source_lang in ("zh", "en")
        self.add_personal_term_button.setVisible(show_personal)
        self.add_personal_term_button.setEnabled(show_personal)
        self.copy_summary_button.setEnabled(bool(self.localized_summary_label.text()))

    def _rebuild_category_filter(self) -> None:
        """Repopulate the category filter from the current matches.

        Shared by both lookup modes: the category vocabulary is the
        dictionary's, not the endpoint's, so the two tables filter alike.
        """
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
        if not selected:
            return None
        return self._proxy_model.match_at_proxy(selected[0].row())

    def _on_selection_changed(self) -> None:
        match = self._selected_match()
        self.detail_prompt.setVisible(match is None)
        self.detail_ko_label.setText(
            f"{strings.TERMS_COLUMN_KO}：" if isinstance(match, LocalizedTermMatch) else ""
        )
        self.detail_zh.setText(match.zh if match else "")
        self.detail_en.setText(match.en if match else "")
        self.detail_category.setText(category_display_label(match.category) if match else "")
        if isinstance(match, LocalizedTermMatch):
            # Labeled, not just the value: 今州 is a valid Chinese AND Japanese
            # surface, and two missing languages would otherwise be two
            # identical em dashes with no way to tell which row is which. The
            # copy buttons read the match itself, so the label never reaches
            # the clipboard.
            self.detail_ja.setText(
                f"{strings.TERMS_COLUMN_JA}：{match.ja or strings.TERMS_MISSING_SURFACE}"
            )
            self.detail_ko.setStyleSheet(f'font-family: "{_KOREAN_FONT}";' if match.ko else "")
            self.detail_ko.setText(match.ko or strings.TERMS_MISSING_SURFACE)
            self.detail_score.setText("")
            self.detail_reason.setText("")
            if isinstance(match, LocalizedTermCandidateMatch):
                self.detail_metadata.setText(
                    strings.TERMS_DETAILS_META_CATEGORY_MATCH.format(
                        category=self.detail_category.text(),
                        match_kind=_match_kind_label(_localized_match_kind(match)),
                    )
                )
            else:
                self.detail_metadata.setText(
                    strings.TERMS_DETAILS_META_CATEGORY.format(
                        category=self.detail_category.text()
                    )
                )
        elif match is not None:
            self.detail_ja.setText("")
            self.detail_ko.setText("")
            self.detail_score.setText(f"{match.score:.2f}")
            self.detail_reason.setText(
                _REASON_LABELS.get(match.reason, match.reason)
            )
            self.detail_metadata.setText(
                strings.TERMS_DETAILS_META.format(
                    category=self.detail_category.text(),
                    score=self.detail_score.text(),
                    reason=self.detail_reason.text(),
                )
            )
        else:
            self.detail_ja.setText("")
            self.detail_ko.setText("")
            self.detail_score.setText("")
            self.detail_reason.setText("")
            self.detail_metadata.setText("")
        self.copy_zh_button.setEnabled(match is not None)
        self.copy_en_button.setEnabled(match is not None)
        ja_surface = match.surface("ja") if isinstance(match, LocalizedTermMatch) else None
        ko_surface = match.surface("ko") if isinstance(match, LocalizedTermMatch) else None
        self.copy_ja_button.setEnabled(ja_surface is not None)
        self.copy_ko_button.setEnabled(ko_surface is not None)
        has_zh_en = match is not None and bool(str(match.zh or "").strip()) and bool(str(match.en or "").strip())
        self.adopt_pair_button.setEnabled(has_zh_en)
        show_candidate_note = (
            isinstance(match, LocalizedTermCandidateMatch)
            and _localized_match_kind(match) != "exact"
        )
        self.detail_candidate_note.setVisible(show_candidate_note)
        self.lookup_knowledge_button.setEnabled(
            match is not None
            and self._api_client.is_configured
            and not self.knowledge_panel.is_capability_unavailable()
        )

    def _selected_surface(self, lang: str) -> str:
        """The selected row's surface for ``lang``, or an empty string."""
        match = self._selected_match()
        if not isinstance(match, LocalizedTermMatch):
            return ""
        return match.surface(lang) or ""

    def _on_index_double_clicked(self, index: QModelIndex) -> None:
        if index.isValid():
            self._on_cell_double_clicked(index.row(), index.column())

    def _on_cell_double_clicked(self, row: int, column: int) -> None:
        """Copy one cell's language, in four-language mode only.

        The value comes from the match, not from the cell text: a missing
        surface is drawn as an em dash and must not be copied as though it
        were a term. The smart table's columns are a score and a reason, not
        languages, so a double click there keeps doing nothing.
        """
        if self._selected_source_lang() is None:
            return
        lang = _LOCALIZED_COLUMN_LANGS.get(column)
        if lang is None:
            return
        match = self._proxy_model.match_at_proxy(row)
        if not isinstance(match, LocalizedTermMatch):
            return
        surface = match.surface(lang)
        if surface:
            self._copy_detail(surface)

    def _on_lookup_knowledge_for_selection(self) -> None:
        query = self.detail_zh.text().strip() or self.detail_en.text().strip()
        if not query:
            return
        self.knowledge_panel.prefill(query, expand=True, submit=True)

    @property
    def manuscript_context(self) -> ManuscriptLookupContext | None:
        return self._manuscript_context

    def begin_manuscript_lookup(self, context: ManuscriptLookupContext, *, auto_search: bool = True) -> None:
        """Start a term lookup tied to one manuscript identity and return position."""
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
        direction_text = (
            strings.DIRECTION_TO_ZH if context.direction == "zh" else strings.DIRECTION_TO_EN
        )
        self.manuscript_context_label.setText(
            strings.TERMS_MANUSCRIPT_CONTEXT_LABEL.format(
                title=context.document_title,
                direction=direction_text,
            )
        )
        self.manuscript_context_bar.setVisible(True)
        self.query_edit.setText(context.query)
        self.query_edit.setFocus()
        if auto_search and context.query.strip():
            self._on_search_clicked(replace_in_flight=True)

    def clear_manuscript_context(self) -> None:
        """Drop active manuscript lookup context."""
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
        """Explicitly adopt the selected row's complete zh/en pair (never ja/ko query)."""
        match = self._selected_match()
        if match is None:
            return
        zh = str(getattr(match, "zh", "") or "").strip()
        en = str(getattr(match, "en", "") or "").strip()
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
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None and value:
            clipboard.setText(value)
            self.status_label.set_text(strings.STATUS_COPIED)

    # -- conclusion actions and the session review list --------------------

    def _summary_copy_text(self) -> str:
        lines = [self.localized_summary_label.text()]
        for match in self._results_model.matches:
            if not isinstance(match, LocalizedTermMatch):
                continue
            kind = _match_kind_label(_localized_match_kind(match))
            missing = strings.TERMS_MISSING_SURFACE
            lines.append(
                "{kind} | {zh} | {en} | {ja} | {ko} | {category}".format(
                    kind=kind,
                    zh=match.zh,
                    en=match.en,
                    ja=match.ja or missing,
                    ko=match.ko or missing,
                    category=category_display_label(match.category),
                )
            )
        return "\n".join(line for line in lines if line)

    def _on_copy_summary(self) -> None:
        self._copy_detail(self._summary_copy_text())

    def _on_add_pending_clicked(self) -> None:
        result = self._results_model.localized_result
        if result is None or self._results_model.localized_has_exact:
            return
        self.add_pending_item(result.source_lang, result.query)

    def _on_add_personal_term_clicked(self) -> None:
        result = self._results_model.localized_result
        if result is not None:
            self._request_personal_term(result.source_lang, result.query)

    @property
    def pending_items(self) -> tuple[tuple[str, str], ...]:
        """The session-only pending review list, as ``(source_lang, query)``."""
        return tuple(self._pending_items)

    def add_pending_item(self, source_lang: str, query: str) -> bool:
        """Add one deduplicated miss to the session review list.

        Only an explicit call does this; nothing is collected automatically
        and nothing is written to disk. Returns whether a new item was added.
        """
        if not is_localized_source_lang(source_lang):
            return False
        clean = str(query or "").strip()
        if not clean:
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
        key = (source_lang, str(query or "").strip())
        try:
            index = self._pending_items.index(key)
        except ValueError:
            return False
        del self._pending_items[index]
        item = self.pending_rows_layout.takeAt(index)
        if item is not None:
            widget = item.widget()
            if widget is not None:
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
        label = QLabel(f"{lang_label} · {query}", row)
        label.setObjectName("secondaryText")
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        label.setToolTip(query)
        row_layout.addWidget(label, 1)
        retry_button = QPushButton(strings.TERMS_PENDING_REVIEW_RETRY, row)
        retry_button.setObjectName("linkButton")
        retry_button.clicked.connect(
            lambda _checked=False, lang=source_lang, text=query: self._requery_pending(lang, text)
        )
        copy_button = QPushButton(strings.TERMS_PENDING_REVIEW_COPY, row)
        copy_button.setObjectName("linkButton")
        copy_button.clicked.connect(
            lambda _checked=False, text=query: self._copy_detail(text)
        )
        row_layout.addWidget(retry_button)
        row_layout.addWidget(copy_button)
        if source_lang in ("zh", "en"):
            add_button = QPushButton(strings.TERMS_ADD_PERSONAL_TERM, row)
            add_button.setObjectName("linkButton")
            add_button.clicked.connect(
                lambda _checked=False, lang=source_lang, text=query: self._request_personal_term(lang, text)
            )
            row_layout.addWidget(add_button)
        remove_button = QPushButton(strings.TERMS_PENDING_REVIEW_REMOVE, row)
        remove_button.setObjectName("linkButton")
        remove_button.clicked.connect(
            lambda _checked=False, lang=source_lang, text=query: self.remove_pending_item(lang, text)
        )
        row_layout.addWidget(remove_button)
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
            # An old result state (for example an old smart-lookup table and
            # detail, or the previous word's result) must not stay on screen
            # while the queued query is loading, even when the query edit was
            # already changed to the pending word before this click.
            self._clear_outcome_surfaces()
            self._clear_localized_summary()
            self._show_idle_state()
        self.query_edit.setText(query)
        self._on_search_clicked()

    def _request_personal_term(self, source_lang: str, query: str) -> None:
        """Hand a zh/en miss to the existing personal glossary dialog.

        Japanese and Korean never reach the personal glossary: their
        surfaces are not a glossary field or note (ADR 0021 / ADR 0028). The
        source is passed whole; the dialog shows an over-limit value in full
        and tells the person to shorten it instead of truncating it silently.
        """
        if source_lang not in ("zh", "en"):
            return
        clean = str(query or "").strip()
        if not clean:
            return
        direction = "en" if source_lang == "zh" else "zh"
        self.personal_term_requested.emit(clean, direction)

    def _render_error(self, exc: ClientError) -> None:
        """Put a failed search where its own error code says it belongs."""
        self.clear_manuscript_context()
        presentation = presentation_for(exc.code)
        # The rows on screen answered the PREVIOUS query and this one has no
        # answer at all, so they are taken down before anything else is drawn.
        # Leaving them up under a failure banner lets them be read as this
        # query's results - the behaviour this file had before the redesign,
        # and the one it keeps.
        self._clear_matches()
        self.status_label.set_text(strings.STATUS_BAR_LAST_REQUEST_FAILED)

        if presentation.surface == SURFACE_FIELD:
            # The fault is in the text the owner is looking at, so the message
            # goes against that text and the keyboard goes with it. Without the
            # focus move, a submit from the Search button leaves the caret on
            # the button while the thing to correct is the field - the
            # translation area has moved it all along.
            mark_field_invalid(self.query_edit, True)
            self.field_error.show_error(presentation.message)
            self.query_edit.setFocus()
            self._apply_request_id(exc.request_id)
            return

        actions: list[tuple[str, Callable[[], None]]] = []
        if presentation.action == ACTION_RETRY:
            actions.append((presentation.action_label, self._on_search_clicked))
        if (
            presentation.action == ACTION_ENTER_TOKEN
            and self._on_enter_token is not None
        ):
            actions.append((presentation.action_label, self._on_enter_token))
        if (
            exc.code == ERROR_LOCALIZED_TERMS_UNAVAILABLE
            and isinstance(self._api_client, DirectClient)
            and callable(self._on_open_dictionary_settings)
        ):
            # The one action that can change this answer: retrying the same
            # query against the same dictionary cannot.
            actions.append(
                (strings.ACTION_OPEN_DICTIONARY_SETTINGS, self._on_open_dictionary_settings)
            )
        # A code whose action is "open settings" still arrives with no button:
        # that dialog belongs to the window and this view has no handle on it.
        # An unwired action is left out rather than drawn, because a button
        # that does nothing costs a press to discover.
        # Without the id here: the line below renders it, in the same widget
        # and the same place a successful lookup uses. Two copies of one id,
        # each with its own copy button, read as two different ids.
        self.banner.show_message(
            presentation.message,
            presentation.severity,
            actions=actions,
        )
        self._apply_request_id(exc.request_id)
        if exc.code == ERROR_LOCALIZED_TERMS_UNAVAILABLE:
            # The failure banner names the problem; the card offers the way
            # out. Replacing "this lookup failed, retry" with the actionable
            # state is honest: retrying changes nothing until the dictionary
            # does. The request id is re-applied afterwards so the failed
            # call stays traceable.
            self._show_localized_unavailable()
            self._apply_request_id(exc.request_id)

    # -- states ------------------------------------------------------------

    def _clear_matches(self) -> None:
        """Empty the table and put the card back in front of it.

        The rows and the results host are one statement: an empty table left
        visible reads as "the dictionary answered, with nothing", which is a
        different claim from "there is no answer on this screen".
        """
        self._clear_localized_summary()
        self._results_model.clear_rows()
        self._on_selection_changed()
        # Not the first-launch wording: the owner HAS typed a term and asked
        # for it. "Type any term to start" under a failure banner reads as
        # though the attempt never happened.
        self.empty_card.set_content(
            strings.EMPTY_TERMS_FAILED_TITLE, strings.EMPTY_TERMS_FAILED_SUBTITLE
        )
        self._show_empty_card()

    def _show_idle_state(self, after_endpoint_change: bool = False) -> None:
        """Nothing to show, and why that is not a loss.

        An area that empties itself reads as data disappearing unless it says
        otherwise, so the wording after an address change is not the wording
        at first launch: one of them describes a deliberate discard, the
        other describes a client that has never been asked anything.
        """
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
                    subtitle = strings.WORKBENCH_DIRECT_BOOTSTRAPPING
                    action = None
                elif snapshot.state == STATE_ERROR:
                    subtitle = strings.STATUS_BAR_LOCAL_DICT_ERROR
                elif self._on_prepare_dictionary:
                    action = (strings.WORKBENCH_DIRECT_NEEDS_SETUP, self._on_prepare_dictionary)
                self.empty_card.set_content(
                    strings.EMPTY_TERMS_UNCONFIGURED_TITLE,
                    subtitle,
                    action,
                )
                self.status_label.clear()
            else:
                self.empty_card.set_content(
                    strings.EMPTY_TERMS_UNCONFIGURED_TITLE,
                    strings.EMPTY_UNCONFIGURED_SUBTITLE,
                )
                self.status_label.set_text(strings.STATUS_BAR_NOT_CONFIGURED)
        elif after_endpoint_change:
            self.empty_card.set_content(
                strings.ENDPOINT_CHANGED_TITLE, strings.ENDPOINT_CHANGED_SUBTITLE
            )
            self.status_label.set_text(strings.STATUS_BAR_READY)
        elif self._selected_source_lang() is not None:
            self.empty_card.set_content(
                strings.TERMS_LOCALIZED_IDLE_TITLE,
                (
                    strings.TERMS_LOCALIZED_CANDIDATES_IDLE_SUBTITLE
                    if self._localized_candidates_available()
                    else strings.TERMS_LOCALIZED_IDLE_SUBTITLE
                ),
            )
            self.status_label.set_text(strings.STATUS_BAR_READY)
        else:
            self.empty_card.set_content(
                strings.EMPTY_TERMS_TITLE, strings.EMPTY_TERMS_SUBTITLE
            )
            self.status_label.set_text(strings.STATUS_BAR_READY)
        self._show_empty_card()

    def _show_sentence_state(self, query: str) -> None:
        """The sentence gate, on screen.

        An empty table would have said the dictionary has no such term. What
        is true is that this text was never a term lookup, so the card says
        that and hands the text to the area that can do something with it.

        The previous outcome comes down first. This branch never reaches
        `_begin_loading`, which is where every other path clears the banner
        and the field error - so without this, a failure from the LAST lookup
        stays on screen next to the sentence card, reporting an error for
        text that was never sent anywhere.
        """
        self._clear_outcome_surfaces()
        self._clear_localized_summary()
        self._results_model.clear_rows()
        self._on_selection_changed()
        self._apply_request_id()
        self.empty_card.set_content(
            strings.TERMS_SENTENCE_HINT_TITLE,
            strings.TERMS_SENTENCE_HINT_SUBTITLE,
            self._bridge_action(query),
        )
        self._show_empty_card()
        self.status_label.clear()

    def _bridge_action(self, query: str) -> tuple[str, object]:
        """The button that carries this query into the translation area."""
        shortened = self.fontMetrics().elidedText(
            query, Qt.TextElideMode.ElideRight, BRIDGE_QUERY_PIXELS
        )
        label = strings.TERMS_TRANSLATE_BRIDGE_BUTTON.format(query=shortened)
        return (label, lambda: self.translate_requested.emit(query))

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
        """Refresh buttons and idle card when local dictionary readiness changes.

        A visible four-language refusal is not an idle card: it says the
        dictionary lacks the surfaces this mode needs, and a refresh that
        quietly turned it into "type a term to start" would retract the one
        explanation the owner has.
        """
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
        """The id row, for every request outcome and for nothing else.

        Three states, not two - the same distinction the banner makes, and
        for the same reason. A lookup that FAILED or found nothing still gets
        the row, with a placeholder when it carried no id: it does not move
        between success and failure, because it is the only handle the owner
        has when asking an operator what happened, and a row that appears for
        one outcome and not another is a row nobody learns to look at.

        But a screen where no lookup has happened - first paint, an emptied
        field, a client with no address - has no id to be missing. Printing
        "request ID: -" there invites the owner to go asking about a call this
        client never made.
        """
        applicable = request_id is not NO_REQUEST
        self._request_id = request_id if applicable else None
        self.diagnostics_button.setVisible(applicable)
        self._request_id_row.setVisible(applicable and self.diagnostics_button.isChecked())
        if not applicable:
            return
        shown = self._request_id if self._request_id else strings.REQUEST_ID_PLACEHOLDER
        self._request_id_label.setText(
            strings.REQUEST_ID_LABEL.format(request_id=shown)
        )
        self._request_id_label.setToolTip(shown)
        self._copy_button.setEnabled(self._request_id is not None)

    def _on_copy_request_id(self) -> None:
        if not self._request_id:
            return
        clipboard = QGuiApplication.clipboard()
        if clipboard is None:
            return
        clipboard.setText(self._request_id)
        self.status_label.set_text(strings.STATUS_COPIED)

    # -- endpoint change ---------------------------------------------------

    def focus_input(self) -> None:
        """Where Ctrl+K puts the caret in this area.

        Published as a method because the window must not know which widget
        each area calls its input - and because a window that guesses would
        focus the page container instead, which looks like the shortcut did
        nothing at all.
        """
        self.query_edit.setFocus()
        self.query_edit.selectAll()

    def set_api_client(self, api_client: ApiClient) -> None:
        """Replace the active client during a direct/remote hot switch."""
        self._api_client = api_client
        self.knowledge_panel.set_api_client(api_client)
        self._apply_endpoint_state()

    def reset_for_endpoint_change(self) -> None:
        """Drop everything that came from the previous server address.

        A term's translation belongs to the dictionary one particular service
        was serving; leaving the table populated after the address changes
        shows one server's answers under another's name.

        The in-flight task is cancelled. The `cancelled` that `_request`
        produces from that cancellation is dropped by `_run_search` rather
        than rendered over the empty state left here.
        """
        # `_task` is deliberately NOT cleared here. A cancelled task is not
        # done until it has unwound, and its own `finally` is what releases
        # the slot. Clearing it now would let a submit in that sliver start a
        # second request, and the older task's `finally` would then take down
        # the newer one's loading state - the ordering bug this module no
        # longer has any machinery to defend against. Leaving it set means the
        # in-flight guard refuses that submit, which is what main did too.
        self._bump_request_generation()
        self.clear_manuscript_context()
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self.progress.stop()
        self.banner.clear()
        self.field_error.clear()
        mark_field_invalid(self.query_edit, False)
        self._clear_localized_summary()
        # The capability list belongs to the endpoint that was just left. A
        # retained set would keep gating four-language lookup on the old
        # server, and a retained ``_localized_blocked`` would let the next
        # ``set_capabilities(None)`` broadcast replace the endpoint-changed
        # card below with the idle one.
        self._capabilities = None
        self._localized_blocked = False
        self._apply_lookup_mode(clear_rows=True)
        self.knowledge_panel.reset_for_endpoint_change()
        self._apply_endpoint_state()
        self._show_idle_state(after_endpoint_change=True)
