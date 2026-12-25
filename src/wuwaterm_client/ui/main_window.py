"""Local-first workbench shell and online configuration flows.

The manuscript owns its file state and canonical actions. Navigation keeps the
existing page indices and keyboard shortcuts; endpoint metadata is local state,
not a claim that a service connection has been tested.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import os
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import __version__, core_updates, recent, strings, theme
from ..recovery import default_recovery_path
from ..translation_memory import TmError, TranslationMemory, default_tm_path
from ..api import CAPABILITY_DICTIONARY_IDENTITY, ApiClient, DictionaryIdentityResult
from ..client_factory import DirectClient, client_mode, create_api_client, create_dictionary_service
from ..config import (
    MODE_DIRECT,
    MODE_REMOTE,
    ClientConfig,
    RecentEntry,
    normalize_mirror_prefix,
    sanitize_recent_entry,
    stored_file_is_replaceable,
    usable_base_url,
    usable_llm_model,
    usable_mirror_prefix,
)
from ..credentials import (
    CredentialStoreUnavailable,
    call_with_origin,
    credential_origin,
    has_token,
    migrate_legacy_token,
    read_llm_api_key,
    read_token,
    store_llm_api_key,
    store_token,
)
_REAL_STORE_TOKEN = store_token
from ..errors import (
    ERROR_INSECURE_ENDPOINT,
    ERROR_NOT_CONFIGURED,
    ClientError,
    message_for,
)
from ..managed_client import ManagedClient, ManagedDictionary
from ..services.dictionary_bootstrap import (
    STATE_ADOPTING,
    STATE_BUILDING_KNOWLEDGE,
    STATE_BUILDING_TERMS,
    STATE_DOWNLOADING,
    STATE_ERROR,
    BootstrapProgress,
    DictionaryImportError,
    DictionarySnapshot,
)
from . import error_presentation
from .components import Banner, ElidedLabel, EmptyStateCard, EndpointChip, fit_to_workspace
from .first_run_dialog import FirstRunDialog, describe_dictionary_snapshot
from .icons import icon
from .manuscript_view import ManuscriptView
from .settings_dialog import SettingsDialog
from .shortcut_sheet import ShortcutSheet
from .status_view import StatusView
from .terms_view import ManuscriptLookupContext, TermsView, pair_for_direction
from .token_dialog import TokenDialog
from .translate_view import TranslateView

# What the widest area (the term table's five columns) wants before a
# horizontal scrollbar appears. A PREFERENCE, not a floor: see
# `_fit_to_workspace`.
WINDOW_PREFERRED_MINIMUM = (960, 640)
WINDOW_DEFAULT_SIZE = (1440, 900)

# The smallest useful client size when the workspace permits it. On smaller
# workspaces even this preference must give way to the visible window frame.
WINDOW_ABSOLUTE_MINIMUM = (640, 380)

# The order the owner meets the areas in, and the index each keeps for the
# lifetime of the window: term lookup first because it is the reflex action,
# translation second because it is the one that spends money, and service status
# third. The manuscript workbench follows without changing existing shortcuts.
PAGE_TERMS = 0
PAGE_TRANSLATE = 1
PAGE_STATUS = 2
PAGE_MANUSCRIPT = 3


def open_translation_memory() -> TranslationMemory | None:
    """The local confirmed-translation memory, or None when it cannot be opened.

    A missing, moved or unreadable file is not a reason to refuse to start: the
    workbench opens without a memory, its panel says so, and nothing is read or
    written. An unusable file (the constructor keeps ``error``) still opens so
    the panel and the manager can say why the file is untouched.
    """
    try:
        return TranslationMemory(default_tm_path())
    except (TmError, OSError):
        return None


def endpoint_status_text(base_url: str | None) -> str:
    """The one-sentence description of where this client's requests go.

    A separate function, and the only place the two states are turned into a
    sentence, so the state logic can be exercised without driving the widget.

    An unconfigured client has to LOOK unconfigured. The address used to be
    substituted silently when `config.json` went missing, and the owner then
    read a connection error - about a machine-local development port they had
    never chosen - as the service being down.

    The chip shows a short word and a shortened address because it has to fit
    a 168px column; this sentence is what the window reports to assistive
    technology, so the state is never only available to someone who can read
    an elided string in a small font.
    """
    if base_url is None:
        return strings.ENDPOINT_NOT_CONFIGURED
    return strings.ENDPOINT_CONFIGURED.format(base_url=base_url)


def base_url_refusal(base_url: str | None) -> str | None:
    """Why this address would be refused, or None if it would be accepted.

    The transport is still the authority - `_apply_settings` below keeps its
    own try/except around `update_base_url`, and that is what actually
    protects the running client. This exists so the refusal can be shown
    where the owner can act on it: on the field they typed it into, WHILE the
    dialog is still open, instead of after it has closed over a value the
    client will never use.

    Two checks, in the order the transport makes them, and against the SAME
    predicate `ApiClient` applies (`usable_base_url`) rather than a second
    copy of the confidentiality rule - a pre-flight that can disagree with the
    thing it stands in front of is worse than no pre-flight.
    """
    if base_url is None or not str(base_url).strip():
        return message_for(ERROR_NOT_CONFIGURED)
    if not usable_base_url(base_url):
        return message_for(ERROR_INSECURE_ENDPOINT)
    return None


def _accepts_kwarg(factory: object, name: str) -> bool:
    """Whether `factory` accepts keyword argument `name`.

    Used when constructing dialogs that may be replaced by minimal test doubles
    in unit tests, so extra keyword arguments never raise TypeError.
    """
    try:
        parameters = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        return False
    if name in parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _accepts_validator(factory: object) -> bool:
    return _accepts_kwarg(factory, "validator")


class _WindowBootstrapBridge(QObject):
    """Marshals dictionary-bootstrap progress events onto the Qt main thread."""

    progressReceived = Signal(object)


class MainWindow(QMainWindow):
    @classmethod
    async def launch(cls, config: ClientConfig, *, data_dir: Path | None = None) -> MainWindow:
        """Let the local process initialize while Qt constructs the workbench."""
        if not config.is_direct_mode:
            return cls(config)
        feed = create_dictionary_service(config, data_dir=data_dir)
        client = create_api_client(config, bootstrap=feed)
        assert isinstance(client, ManagedClient)
        startup = client.start_background()
        # Wait only for the stdin handoff, never the handshake. A slow
        # credential store or spawn must not hold back the local editor.
        spawned = asyncio.create_task(client.manager.first_spawn.wait())
        try:
            await asyncio.wait((startup, spawned), timeout=0.1, return_when=asyncio.FIRST_COMPLETED)
            window = cls(config, starting_client=client)
            window._track_closing_task(startup)
            return window
        except BaseException:
            await client.aclose()
            raise
        finally:
            spawned.cancel()

    def __init__(
        self,
        config: ClientConfig | None = None,
        parent: QWidget | None = None,
        *,
        dictionary_bootstrap: ManagedDictionary | None = None,
        starting_client: ManagedClient | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(strings.APP_TITLE)
        self.config = config if config is not None else ClientConfig.load()
        if starting_client is not None:
            dictionary_bootstrap = starting_client.bootstrap
        self.dictionary_bootstrap = (
            dictionary_bootstrap
            if dictionary_bootstrap is not None
            else create_dictionary_service(self.config)
        )
        self._closing_clients: set[asyncio.Task] = set()
        self._bootstrap_task: asyncio.Task | None = None
        self._bootstrap_bridge = _WindowBootstrapBridge(self)
        self._bootstrap_bridge.progressReceived.connect(self._on_dictionary_progress)
        self.dictionary_bootstrap.add_progress_listener(
            self._bootstrap_bridge.progressReceived.emit
        )
        self._bootstrap_listener_attached = True
        self._last_model_revision: int | None = None
        self._last_dictionary_revision: str | None = (
            self.dictionary_bootstrap.snapshot().revision
        )
        self._last_dictionary_knowledge_ready: bool = (
            self.dictionary_bootstrap.snapshot().knowledge_ready
        )
        self.api_client = starting_client or create_api_client(
            self.config, bootstrap=self.dictionary_bootstrap
        )
        if self.api_client.current_origin is not None:
            try:
                migrate_legacy_token(self.api_client.current_origin)
            except CredentialStoreUnavailable:
                pass

        # The two credential-shaped actions the dispatch table classifies are
        # handed down here. Both dialogs belong to this window, so a view can
        # only offer them if it is given a way in - and an action the table
        # names but no view can draw is a promise nothing keeps.
        self.translate_view = TranslateView(
            self.api_client,
            self,
            on_open_settings=self._on_settings_clicked,
            on_open_llm_settings=self._open_llm_settings,
            on_enter_token=self.enter_token,
        )
        self.terms_view = TermsView(
            self.api_client,
            self,
            on_enter_token=self.enter_token,
            on_prepare_dictionary=self._prepare_dictionary,
            on_open_dictionary_settings=self._open_dictionary_settings,
        )
        self.status_view = StatusView(
            self.api_client,
            self,
            on_enter_token=self.enter_token,
            on_open_dictionary_settings=self._open_dictionary_settings,
        )
        self.manuscript_view = ManuscriptView(
            self.api_client, self, recovery_path=default_recovery_path(),
            translation_memory=open_translation_memory(),
            on_open_settings=self._open_llm_settings,
            on_send_user_memory_toggled=self._on_workbench_memory_toggled,
        )
        self.translate_view.open_manuscript.clicked.connect(self._continue_in_manuscript)
        self.manuscript_view.set_inspector_visible(False)
        self.manuscript_view.my_terms.set_expanded(False)
        self.manuscript_view.tm_panel.set_expanded(False)
        self.manuscript_view.set_send_user_memory_references(
            self.config.send_user_memory_references
        )

        self.stack = QStackedWidget(self)
        # The pages adapt or scroll internally on a small workspace. Do not
        # let an inactive page impose its full size hint on the whole window.
        self.stack.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        # Index order is the contract PAGE_* above states; the views are
        # inserted in that order and never reordered afterwards.
        self.stack.addWidget(self.terms_view)
        self.stack.addWidget(self.translate_view)
        self.stack.addWidget(self.status_view)
        self.stack.addWidget(self.manuscript_view)

        self.nav_buttons: list[QPushButton] = []
        self._nav_by_page: dict[int, QPushButton] = {}
        self.menuBar().setCornerWidget(self._build_navigation())

        # Above every area rather than inside one: what it says - no address,
        # or an address that was refused - is true of all three, and while it
        # is showing it is the only thing on screen worth acting on.
        self.global_banner = Banner(self)
        self._dismissed_dictionary_notices: set[tuple[str, bool]] = set()
        self.global_banner.dismissed.connect(self._dismiss_dictionary_notice)

        # The same fact as a checklist, for the state where the client cannot
        # send anything at all. Drawn from configuration and the credential
        # store only; it costs no request to show.
        self.setup_card = EmptyStateCard(self)

        content = QWidget(self)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        content_layout.addWidget(self.global_banner)
        content_layout.addWidget(self.setup_card)
        content_layout.addWidget(self.stack, 1)

        # The status bar: the connection and the dictionary on the left, the
        # open manuscript's counts and the workbench switches on the right.
        # One line; the counts elide before anything is pushed off screen.
        footer = QFrame(content)
        footer.setObjectName("workspaceStatus")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(12, 2, 12, 2)
        footer_layout.setSpacing(6)
        self.mode_switch_button = QPushButton(footer)
        self.mode_switch_button.setObjectName("commandButton")
        self.mode_switch_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.mode_switch_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.mode_menu = QMenu(self)
        self._mode_action_group = QActionGroup(self)
        self._mode_action_group.setExclusive(True)
        self.action_switch_direct = QAction(strings.WORKBENCH_MODE_MENU_DIRECT, self)
        self.action_switch_direct.setCheckable(True)
        self.action_switch_direct.triggered.connect(lambda: self.switch_mode(MODE_DIRECT))
        self.action_switch_remote = QAction(strings.WORKBENCH_MODE_MENU_REMOTE, self)
        self.action_switch_remote.setCheckable(True)
        self.action_switch_remote.triggered.connect(lambda: self.switch_mode(MODE_REMOTE))
        self._mode_action_group.addAction(self.action_switch_direct)
        self._mode_action_group.addAction(self.action_switch_remote)
        self.mode_menu.addAction(self.action_switch_direct)
        self.mode_menu.addAction(self.action_switch_remote)
        self.mode_menu.addSeparator()
        self.action_open_mode_setup = QAction(strings.WORKBENCH_MODE_MENU_SETUP, self)
        self.action_open_mode_setup.triggered.connect(self.open_connection_setup)
        self.mode_menu.addAction(self.action_open_mode_setup)
        self.mode_switch_button.setMenu(self.mode_menu)

        self.endpoint_button = QPushButton(footer)
        self.endpoint_button.setObjectName("commandButton")
        self.endpoint_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.endpoint_button.clicked.connect(self._on_endpoint_button_clicked)
        self.dictionary_label = ElidedLabel(footer)
        self.dictionary_label.setObjectName("secondaryText")
        self.dictionary_label.setMinimumWidth(48)
        self.document_stats_label = ElidedLabel(footer)
        self.document_stats_label.setObjectName("secondaryText")
        self.document_stats_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.scroll_sync_button = QPushButton(footer)
        self.scroll_sync_button.setObjectName("commandButton")
        self.scroll_sync_button.setCheckable(True)
        self.scroll_sync_button.setToolTip(strings.STATUS_BAR_SCROLL_SYNC_TOOLTIP)
        self.scroll_sync_button.setAccessibleName(strings.STATUS_BAR_SCROLL_SYNC)
        # A status-bar click must not end an input-method composition.
        self.scroll_sync_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        footer_layout.addWidget(self.mode_switch_button)
        footer_layout.addWidget(self.endpoint_button)
        self.status_button = QPushButton(strings.STATUS_TAB_TITLE, footer)
        self.status_button.setObjectName("statusChip")
        self.status_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.status_button.clicked.connect(lambda: self.show_page(PAGE_STATUS))
        footer_layout.addWidget(self.status_button)
        footer_layout.addWidget(self.dictionary_label, 1)
        footer_layout.addWidget(self.document_stats_label, 3)
        footer_layout.addWidget(self.scroll_sync_button)
        footer_layout.addStretch(0)
        content_layout.addWidget(footer)
        self._meta = None
        self._closed = False
        QApplication.instance().applicationStateChanged.connect(self._on_application_state_changed)
        self._auto_meta_requested = False
        self._credential_changed_for_active_origin = False
        self._llm_credential_changed = False
        self._setup_dismissed = False
        self._open_pairing_after_settings = False
        # The live dictionary identity (``GET /v1/dictionary``) and the refresh
        # that fetches it. Generation-guarded like every other answer in this
        # window: a reply for the previous address must never describe this one.
        self._dictionary_task: asyncio.Task | None = None
        self._dictionary_generation = 0
        self._shortcut_sheet: ShortcutSheet | None = None
        self._manuscript_lookup_context: ManuscriptLookupContext | None = None

        self.setCentralWidget(content)

        self._build_menu()
        self._build_shortcuts()
        self._connect_translate_bridge()
        self.terms_view.official_matches_updated.connect(self.manuscript_view.set_lookup_official_matches)
        self.terms_view.personal_term_requested.connect(self._on_terms_personal_term_requested)
        self.terms_view.candidate_pair_selected.connect(self._on_terms_candidate_pair_selected)
        self.terms_view.manuscript_return_requested.connect(self._on_terms_manuscript_return)
        self.terms_view.manuscript_context_invalidated.connect(self._on_terms_manuscript_context_invalidated)
        lookup_signal = getattr(self.manuscript_view, "lookup_requested", None)
        if lookup_signal is not None:
            lookup_signal.connect(self._on_lookup_requested)
        manuscript_lookup_signal = getattr(self.manuscript_view, "manuscript_lookup_requested", None)
        if manuscript_lookup_signal is not None:
            manuscript_lookup_signal.connect(self._on_manuscript_lookup_requested)
        self.manuscript_view.documentChanged.connect(self._update_window_title)
        self.manuscript_view.documentChanged.connect(self._on_manuscript_document_changed)
        self.manuscript_view.documentLeaving.connect(self._remember_position)
        self.manuscript_view.documentLeaving.connect(self._on_manuscript_document_leaving)
        self.manuscript_view.documentSaved.connect(self._remember_position)
        self.manuscript_view.documentOpened.connect(self._on_document_opened)
        # Only the debounced signal: documentChanged fires on every keystroke.
        self.manuscript_view.workbenchStatusChanged.connect(self._refresh_status_bar)
        self.manuscript_view.serviceMetaRefreshRequested.connect(self._on_service_meta_refresh_requested)
        self.manuscript_view.capabilitiesChanged.connect(self._on_capabilities_broadcast)
        self.manuscript_view.connect_requested.connect(self._on_endpoint_button_clicked)
        self.status_view.metaChanged.connect(self._on_meta_changed)
        sync = self.manuscript_view.scroll_sync
        self.scroll_sync_button.setChecked(sync.is_enabled())
        self.scroll_sync_button.toggled.connect(sync.set_enabled)
        sync.toggled.connect(self._on_scroll_sync_toggled)
        self._on_scroll_sync_toggled(sync.is_enabled())
        self._update_window_title()

        self.show_page(PAGE_MANUSCRIPT)
        self._refresh_endpoint_state()
        self._fit_to_workspace()
        if starting_client is None:
            self._start_managed_client()
        self._schedule_initial_meta_refresh()

    def _start_managed_client(self) -> None:
        if isinstance(self.api_client, ManagedClient):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return
            self._track_closing_task(self.api_client.start_background())

    # -- construction ------------------------------------------------------

    def _build_navigation(self) -> QFrame:
        """Workspace tabs share the menu row, keeping the full width for the draft."""
        nav_bar = QFrame(self)
        nav_bar.setObjectName("navBar")
        layout = QHBoxLayout(nav_bar)
        layout.setContentsMargins(0, 2, 8, 2)
        layout.setSpacing(4)
        for page, label, name in (
            (PAGE_MANUSCRIPT, strings.NAV_ITEM_MANUSCRIPT, "file-text"),
            (PAGE_TERMS, strings.NAV_ITEM_TERMS, "book-open"),
            (PAGE_TRANSLATE, strings.NAV_ITEM_TRANSLATE, "languages"),
        ):
            button = QPushButton(label, nav_bar)
            button.setObjectName("activityItem")
            button.setCheckable(True)
            button.setIcon(icon(name))
            button.setIconSize(QSize(16, 16))
            button.setToolTip(label)
            button.setAccessibleName(label)
            button.clicked.connect(lambda _checked=False, target=page: self.show_page(target))
            layout.addWidget(button)
            self._nav_by_page[page] = button
            self.nav_buttons.append(button)
        settings = QPushButton(nav_bar)
        settings.setObjectName("activityItem")
        settings.setIcon(icon("settings"))
        settings.setIconSize(QSize(17, 17))
        settings.setToolTip(strings.SETTINGS_TITLE)
        settings.setAccessibleName(strings.SETTINGS_TITLE)
        settings.clicked.connect(self._on_settings_clicked)
        layout.addWidget(settings)
        self.settings_button = settings
        # Keep the full, accessible endpoint state in one existing component.
        # Its compact visual representation lives in the footer instead.
        self.endpoint_chip = EndpointChip(nav_bar)
        self.endpoint_chip.hide()
        return nav_bar

    def _build_menu(self) -> None:
        file_menu = self.menuBar().addMenu(strings.MENU_FILE)
        view = self.manuscript_view

        def add(menu, text, shortcut, handler):
            action = QAction(text, self)
            if shortcut:
                action.setShortcut(QKeySequence(shortcut))
            action.triggered.connect(
                lambda _checked=False, callback=handler: self._run_manuscript_action(callback)
            )
            menu.addAction(action)
            return action

        add(file_menu, strings.MANUSCRIPT_NEW, "Ctrl+N", view.new_document)
        add(file_menu, strings.MANUSCRIPT_OPEN, "Ctrl+O", view.open_document)
        add(file_menu, strings.MANUSCRIPT_SAVE, "Ctrl+S", view.save_document)
        add(file_menu, strings.MANUSCRIPT_SAVE_AS, "Ctrl+Shift+S", lambda: view.save_document(save_as=True))
        add(file_menu, strings.MANUSCRIPT_SAVE_COMPATIBLE_COPY, None, view.save_compatible_copy)
        add(file_menu, strings.MANUSCRIPT_EXPORT_REPORT, None, view.export_report)
        add(file_menu, strings.MANUSCRIPT_EXPORT_STRUCTURED, None, view.export_structured)
        add(file_menu, strings.MANUSCRIPT_EXPORT_PROOFSHEET, None, view.export_proofsheet)
        add(file_menu, strings.STRUCTURED_COLUMNS, None, view.choose_structured_columns)
        file_menu.addSeparator()
        add(file_menu, strings.MANUSCRIPT_NEW_FROM_CLIPBOARD, None, view.new_from_clipboard)
        self.recent_menu = file_menu.addMenu(strings.RECENT_MENU)
        self.recent_menu.setToolTipsVisible(True)
        self.recent_menu.aboutToShow.connect(self._rebuild_recent_menu)

        edit_menu = self.menuBar().addMenu(strings.MENU_EDIT)
        add(edit_menu, strings.EDIT_PASTE_SOURCE, None, lambda: view.paste_as("source"))
        add(edit_menu, strings.EDIT_PASTE_TARGET, None, lambda: view.paste_as("target"))
        # Ctrl+Shift+C is free (the manuscript uses Ctrl+Shift+E/I/R/T/S).
        add(edit_menu, strings.EDIT_COPY_TARGET, "Ctrl+Shift+C", view.copy_target)
        edit_menu.addSeparator()
        add(edit_menu, strings.TERMBASE_MENU, None, view.show_termbase_dialog)
        add(edit_menu, strings.TM_MENU, "Ctrl+M", view.show_tm_dialog)
        file_menu.addSeparator()
        connect_action = QAction(strings.MENU_CONNECT_SERVER, self)
        connect_action.triggered.connect(self.open_connection_setup)
        file_menu.addAction(connect_action)
        self.connect_action = connect_action
        settings_action = QAction(strings.SETTINGS_MENU_LABEL, self)
        settings_action.triggered.connect(self._on_settings_clicked)
        file_menu.addAction(settings_action)
        status_action = QAction(strings.WORKBENCH_DIAGNOSTICS, self)
        status_action.triggered.connect(lambda: self.show_page(PAGE_STATUS))
        file_menu.addAction(status_action)
        self.status_action = status_action
        quit_action = QAction(strings.MENU_QUIT, self)
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)

        help_menu = self.menuBar().addMenu(strings.MENU_HELP)
        shortcuts_action = QAction(strings.MENU_SHORTCUTS, self)
        shortcuts_action.setShortcut(QKeySequence("F1"))
        shortcuts_action.triggered.connect(self.show_shortcuts)
        help_menu.addAction(shortcuts_action)
        self.shortcuts_action = shortcuts_action
        about_action = QAction(strings.MENU_ABOUT, self)
        about_action.triggered.connect(self._on_about_clicked)
        help_menu.addAction(about_action)

    # -- recent files and work position ------------------------------------

    def _rebuild_recent_menu(self) -> None:
        menu = self.recent_menu
        menu.clear()
        entries = self.config.recent
        if not entries:
            menu.addAction(strings.RECENT_NONE).setEnabled(False)
            return
        any_missing = False
        for entry in entries:
            present = recent.file_exists(entry.path)
            any_missing = any_missing or not present
            label = recent.menu_label(entry.path)
            action = QAction(label if present else label + strings.RECENT_MISSING_SUFFIX, menu)
            action.setToolTip(entry.path)
            action.setStatusTip(entry.path)
            action.setEnabled(present)
            action.triggered.connect(
                lambda _checked=False, path=entry.path: self._run_manuscript_action(
                    lambda: self._open_recent(path)
                )
            )
            menu.addAction(action)
        menu.addSeparator()
        remove = menu.addAction(strings.RECENT_REMOVE_MISSING)
        remove.setEnabled(any_missing)
        remove.triggered.connect(self._remove_missing_recent)
        menu.addAction(strings.RECENT_CLEAR).triggered.connect(self._clear_recent)

    def _open_recent(self, path: str) -> None:
        if not recent.file_exists(path):
            # Gone since the menu was drawn. The entry stays; the menu marks it.
            self.manuscript_view.status_label.setText(
                strings.RECENT_FILE_MISSING.format(name=os.path.basename(path))
            )
            return
        self.manuscript_view.open_path(path)

    def _remove_missing_recent(self) -> None:
        self._set_recent(recent.without_missing(self.config.recent, recent.file_exists))

    def _clear_recent(self) -> None:
        self._set_recent(())

    def _set_recent(self, entries: tuple[RecentEntry, ...]) -> None:
        self.config = dataclasses.replace(self.config, recent=entries)
        if not stored_file_is_replaceable():
            return
        try:
            self.config.save()
        except OSError:
            # The list is a convenience; settings saves keep their own banner.
            pass

    def _remember_position(self) -> None:
        """Record the open document's path and work position.

        Called when it is saved or left and when the window closes - never
        while typing, so no config write sits on the keystroke path.
        """
        path = self.manuscript_view.document_path
        if path is None:
            return
        self._store_recent(os.path.abspath(path), self.manuscript_view.work_position())

    def _store_recent(self, path: str, position: dict | None) -> None:
        """Upsert `path` on top, keeping what an earlier entry knew.

        A position of None (just opened) keeps the old one; a hidden
        inspector reports no width, so the stored width stays.
        """
        previous = recent.find(self.config.recent, path)
        merged = dataclasses.asdict(previous) if previous is not None else {}
        for key, value in (position or {}).items():
            if key != "panel_width" or value is not None:
                merged[key] = value
        merged.update(path=path, opened_at=recent.utc_now())
        # The loader's own check, so nothing is stored that would not load.
        entry = sanitize_recent_entry(merged)
        if entry is not None:
            self._set_recent(recent.upsert(self.config.recent, entry))

    def _on_document_opened(self, name: str) -> None:
        path = os.path.abspath(name)
        previous = recent.find(self.config.recent, path)
        if previous is not None:
            self.manuscript_view.restore_work_position(dataclasses.asdict(previous))
        self._store_recent(path, None)

    def _run_manuscript_action(self, handler: Callable[[], object]) -> None:
        # Do not change focus while an IME composition is pending. The
        # canonical handlers repeat the same guard before touching the file.
        if not self.manuscript_view._input_ready():
            if self.stack.currentIndex() != PAGE_MANUSCRIPT:
                self._show_global_banner(
                    strings.MANUSCRIPT_FINISH_INPUT,
                    error_presentation.SEVERITY_WARN,
                )
            return
        self.show_page(PAGE_MANUSCRIPT)
        handler()

    def _build_shortcuts(self) -> None:
        """Reaching an area, and its input, without the mouse.

        Kept together because they are one feature: switching areas from the
        keyboard is pointless if the caret then has to be placed by hand.
        """
        self._shortcuts: list[QShortcut] = []
        for sequence, page in (
            ("Ctrl+1", PAGE_TERMS),
            ("Ctrl+2", PAGE_TRANSLATE),
            ("Ctrl+3", PAGE_STATUS),
            ("Ctrl+4", PAGE_MANUSCRIPT),
        ):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.activated.connect(lambda target=page: self.show_page(target))
            self._shortcuts.append(shortcut)
        for sequence, delta in (("Ctrl+=", 10), ("Ctrl+-", -10), ("Ctrl+0", 0)):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.activated.connect(lambda step=delta: self._zoom(step))
            self._shortcuts.append(shortcut)
        focus_shortcut = QShortcut(QKeySequence("Ctrl+K"), self)
        focus_shortcut.activated.connect(self.focus_current_input)
        self._shortcuts.append(focus_shortcut)

    def _zoom(self, step: int) -> None:
        zoom = min(150, max(90, self.config.zoom_percent + step)) if step else 100
        if zoom == self.config.zoom_percent:
            return
        self.config = dataclasses.replace(self.config, zoom_percent=zoom)
        theme.apply_theme(QApplication.instance(), self.config.appearance, zoom=zoom)
        if stored_file_is_replaceable():
            with contextlib.suppress(OSError):
                self.config.save()

    def _connect_translate_bridge(self) -> None:
        """Carry a term-lookup query over to translation, if the lookup area
        offers one.

        The bridge closes the one gap the layout leaves open: a lookup that
        found nothing is exactly the moment the owner wants the model, and
        without this they retype the query in another area. It is connected
        defensively because the signal belongs to the lookup area, and a
        window that refuses to construct because a signal has not been added
        yet takes the whole application with it.
        """
        signal = getattr(self.terms_view, "translate_requested", None)
        connect = getattr(signal, "connect", None)
        if callable(connect):
            connect(self._on_translate_requested)

    # -- status bar and shortcut sheet ------------------------------------

    def show_shortcuts(self) -> None:
        """F1: the shortcut sheet, one window that stays open beside the work."""
        if self._shortcut_sheet is None:
            self._shortcut_sheet = ShortcutSheet(self)
        self._shortcut_sheet.show()
        self._shortcut_sheet.raise_()
        self._shortcut_sheet.activateWindow()

    def _has_direct_llm_ready(self) -> bool:
        return self.api_client.has_llm_configured()

    def _has_service_credential(self) -> bool:
        if self.config.is_direct_mode:
            return self._has_direct_llm_ready()
        if not self.api_client.is_configured:
            return False
        if self.status_view.credential_status_value.text() == strings.SETTINGS_TOKEN_STATUS_UNKNOWN:
            return False
        try:
            return bool(call_with_origin(has_token, origin=self.config.base_url))
        except CredentialStoreUnavailable:
            return False

    def _can_fetch_meta(self) -> bool:
        if self.config.is_direct_mode:
            if isinstance(self.api_client, ManagedClient) and self.api_client.model_pending:
                return False
            return bool(self.api_client.is_configured)
        return self._has_service_credential()

    def _schedule_initial_meta_refresh(self) -> None:
        if self._auto_meta_requested or self._meta is not None:
            return
        if self.stack.currentIndex() != PAGE_MANUSCRIPT:
            return
        if not self._can_fetch_meta():
            return
        self._schedule_silent_meta_refresh()

    def _schedule_silent_meta_refresh(self) -> None:
        if self._closed or not self._can_fetch_meta():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            QTimer.singleShot(0, self._trigger_silent_meta_refresh)
        else:
            loop.call_soon(self._trigger_silent_meta_refresh)

    def _trigger_silent_meta_refresh(self) -> None:
        if self._closed or not self._can_fetch_meta():
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self.status_view._task is not None and not self.status_view._task.done():
            return
        self._auto_meta_requested = True
        self.status_view.refresh_meta(silent=True)

    def _current_service_token(self) -> str | None:
        if self.config.is_direct_mode:
            llm_url = self.config.llm_base_url
            if llm_url is None:
                return None
            try:
                return read_llm_api_key(origin=llm_url)
            except CredentialStoreUnavailable:
                return None
        if not self.api_client.is_configured:
            return None
        try:
            return call_with_origin(read_token, origin=self.config.base_url)
        except CredentialStoreUnavailable:
            return None

    def _on_meta_changed(self, meta) -> None:
        self._meta = meta
        self.manuscript_view.set_service_meta(meta)
        self._refresh_status_bar()
        if meta is None:
            # No service described. This is the endpoint leaving (or a credential
            # that took the service with it), and `set_service_meta(None)` has
            # already dropped every statement about the old one. Asking here
            # would probe an address this window was just told to forget - and,
            # after a switch to an unconfigured address, would have no service to
            # ask at all.
            self._cancel_dictionary_identity_refresh()
            return
        self._schedule_dictionary_identity_refresh()

    # -- the live dictionary's own identity ---------------------------------

    def _schedule_dictionary_identity_refresh(self) -> None:
        """Fetch the served dictionary's identity alongside the meta refresh.

        ``GET /v1/dictionary`` (``dictionary-identity-v1``, ADR 0023) is what
        lets the workbench know the running revision without a term review
        first, and the revision - not the ``(schema_version, source_commit,
        term_count)`` tuple - is what changes when an entry does.

        Scheduled from the meta refresh because that is when this window has
        just learned the service is reachable, and it costs nothing on a server
        that does not list the capability (one probe). Never awaited: the
        meta reply is already on screen, and the identity arrives when it
        arrives.
        """
        if self._closed or not self.api_client.is_configured or self.dictionary_bootstrap.disconnected:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # Nothing can be scheduled without a running loop; the next meta
            # refresh (the one that starts one) schedules it instead.
            return
        if self._dictionary_task is not None and not self._dictionary_task.done():
            # A newer meta is a newer question. The pending answer describes the
            # dictionary state this refresh has just replaced, so it is dropped
            # rather than allowed to land after the identity it would overwrite
            # was cleared.
            self._cancel_dictionary_identity_refresh()
        self._dictionary_generation += 1
        self._dictionary_task = asyncio.ensure_future(
            self._refresh_dictionary_identity(self._dictionary_generation)
        )

    def _cancel_dictionary_identity_refresh(self) -> None:
        """Drop the pending identity request and any reply it would deliver."""
        self._dictionary_generation += 1
        task, self._dictionary_task = self._dictionary_task, None
        if task is not None and not task.done():
            task.cancel()

    async def _refresh_dictionary_identity(self, generation: int) -> None:
        """One identity probe, delivered only if it still describes this window.

        Two answers are not the same thing and are not treated as one:

        * the server does not serve the endpoint (no capability, or a 404) - the
          identity is cleared, and the older `/v1/meta` + `/v1/reviews`
          statements stay in charge, as ADR 0023 requires;
        * the request failed (503, a timeout, a broken body) - the identity *and*
          this session's review dictionary are cleared, because neither is a
          substitute for the answer that did not arrive; a stale one would let a
          memory entry confirmed under another dictionary count as fresh.
        """
        client = self.api_client
        origin = client.current_origin
        # Reserve a monotonic request ordinal before awaiting the network so a
        # newer request (e.g. a foreground press) is never overwritten by an
        # older request arriving late.
        seq = self.manuscript_view.begin_dictionary_identity_request()
        identity: "DictionaryIdentityResult | None" = None
        capabilities: frozenset[str] | None = None
        failed = False
        try:
            capabilities = await client.get_capabilities()
            if CAPABILITY_DICTIONARY_IDENTITY in capabilities:
                # Re-reserve the ordinal at the moment the dictionary request
                # itself is issued so any answer installed while capabilities
                # were in flight does not falsely mark this request stale.
                seq = self.manuscript_view.begin_dictionary_identity_request()
                identity = await client.get_dictionary()
        except Exception:  # noqa: BLE001 - the probe is optional: a failure means "nothing verified"
            failed = True
        if generation != self._dictionary_generation or self._closed:
            return
        if self.api_client is not client or client.current_origin != origin:
            # The mode or address changed while the request was in flight; the
            # reply describes the previous service.
            return
        if capabilities is not None:
            self.manuscript_view.set_capabilities(capabilities)
        if failed:
            self.manuscript_view.clear_live_provenance(seq=seq)
            return
        self.manuscript_view.apply_dictionary_identity(identity, seq=seq)

    def _on_capabilities_broadcast(self, capabilities: frozenset[str] | None) -> None:
        self.translate_view.set_capabilities(capabilities)
        self.terms_view.set_capabilities(capabilities)

    def _on_service_meta_refresh_requested(self) -> None:
        # Non-destructive: retain known _meta / _service_meta until a fresh
        # meta call succeeds.
        if self._can_fetch_meta():
            self._schedule_silent_meta_refresh()

    def _on_credential_changed(self, *, has_credential: bool) -> None:
        self._auto_meta_requested = False
        self._meta = None
        self._cancel_dictionary_identity_refresh()
        self.status_view.clear_stale_meta()
        self.manuscript_view.reset_for_credential_change()
        self._refresh_status_bar()
        if not has_credential:
            self._setup_dismissed = False
        self._refresh_endpoint_chip()
        self._refresh_setup_card()
        if has_credential:
            self._schedule_silent_meta_refresh()

    def _on_dialog_credential_changed(self, origin: str) -> None:
        active_origin = self.api_client.current_origin
        if active_origin is None or origin != active_origin:
            return
        self._credential_changed_for_active_origin = True
        self.status_view.refresh_credential_state()
        self._refresh_setup_card()
        self._on_credential_changed(has_credential=self._has_service_credential())

    def _on_scroll_sync_toggled(self, enabled: bool) -> None:
        self.scroll_sync_button.blockSignals(True)
        self.scroll_sync_button.setChecked(enabled)
        self.scroll_sync_button.blockSignals(False)
        self.scroll_sync_button.setText(
            strings.STATUS_BAR_SCROLL_SYNC_ON if enabled else strings.STATUS_BAR_SCROLL_SYNC_OFF)

    def _dictionary_facts(self, summary: dict | None = None) -> tuple[str, str]:
        """The dictionary this window last heard of, per active mode."""
        if self.config.is_direct_mode:
            snap = self.dictionary_bootstrap.snapshot()
            tooltip = strings.STATUS_BAR_LOCAL_DICT_TOOLTIP.format(
                game_version=snap.source_game_version or strings.STATUS_UNKNOWN_VALUE,
                terms_status=(
                    strings.STATUS_BAR_LOCAL_DICT_READY_WORD
                    if snap.terms_ready
                    else strings.STATUS_BAR_LOCAL_DICT_UNREADY_WORD
                ),
                knowledge_status=(
                    strings.STATUS_BAR_LOCAL_DICT_READY_WORD
                    if snap.knowledge_ready
                    else strings.STATUS_BAR_LOCAL_DICT_UNREADY_WORD
                ),
            )
            if snap.state == STATE_DOWNLOADING:
                return strings.STATUS_BAR_LOCAL_DICT_DOWNLOADING, tooltip
            if snap.state == STATE_BUILDING_TERMS:
                return strings.STATUS_BAR_LOCAL_DICT_BUILDING_TERMS, tooltip
            if snap.state == STATE_BUILDING_KNOWLEDGE:
                return describe_dictionary_snapshot(snap), tooltip
            if snap.knowledge_ready:
                return strings.STATUS_BAR_LOCAL_DICT_READY, tooltip
            if snap.terms_ready:
                return strings.STATUS_BAR_LOCAL_DICT_TERMS_ONLY, tooltip
            if snap.state == STATE_ERROR:
                return strings.STATUS_BAR_LOCAL_DICT_ERROR, tooltip
            return strings.STATUS_BAR_LOCAL_DICT_UNREADY, tooltip

        if self._meta is not None:
            count = self._meta.term_count
        else:
            dictionary = summary.get("dictionary") if summary is not None else (
                self.manuscript_view.status_summary().get("dictionary") if hasattr(self, "manuscript_view") else None
            )
            if not dictionary:
                return strings.STATUS_BAR_DICTIONARY_UNKNOWN, strings.STATUS_BAR_DICTIONARY_UNKNOWN_TOOLTIP
            count = dictionary.get("term_count")
        return strings.STATUS_BAR_DICTIONARY, strings.STATUS_BAR_DICTIONARY_TOOLTIP.format(
            count=strings.STATUS_UNKNOWN_VALUE if count is None else count
        )

    def _refresh_status_bar(self) -> None:
        """Restate the status bar from the views; it never asks the service."""
        if not hasattr(self, "dictionary_label"):
            return
        self.status_button.setText(
            strings.STATUS_CONNECTED if self._meta is not None else strings.STATUS_TAB_TITLE
        )
        on_manuscript = self.stack.currentIndex() == PAGE_MANUSCRIPT
        summary = self.manuscript_view.status_summary() if on_manuscript else None
        text, tooltip = self._dictionary_facts(summary)
        self.dictionary_label.set_full_text(text, tooltip)
        self.dictionary_label.setVisible(
            not self.config.is_direct_mode or self.dictionary_bootstrap.snapshot().terms_ready
        )
        self.document_stats_label.setVisible(on_manuscript)
        self.scroll_sync_button.setVisible(on_manuscript)
        if not on_manuscript or summary is None:
            return
        parts = [strings.STATUS_BAR_CHARS.format(source=f"{summary['source_chars']:,}",
                                                 target=f"{summary['target_chars']:,}")]
        segments = summary["segments"]
        if segments is None:
            parts.append(strings.STATUS_BAR_SEGMENTS_PENDING)
        elif summary["current_segment"] is not None and segments:
            parts.append(strings.STATUS_BAR_SEGMENT_AT.format(current=summary["current_segment"], count=segments))
        else:
            parts.append(strings.STATUS_BAR_SEGMENTS.format(count=segments))
        self.document_stats_label.set_full_text(" · ".join(parts))

    # -- navigation --------------------------------------------------------

    def show_page(self, index: int) -> None:
        """Bring one area to the front and mark its navigation item.

        Both halves in one place: a shortcut that changed the stack without
        the button, or a button that changed the button without the stack,
        would leave the column naming an area that is not on screen.
        """
        if not 0 <= index < self.stack.count():
            return
        self.stack.setCurrentIndex(index)
        self._resume_shared_update()
        for page, button in self._nav_by_page.items():
            button.setChecked(page == index)
        self._refresh_status_bar()
        self._refresh_setup_card()
        # The footer and each online page already state an unconfigured
        # service; preserve the banner space for actual refusals or errors.
        standing_notice = self.global_banner.message_text in (
            strings.GLOBAL_BANNER_NOT_CONFIGURED,
            strings.GLOBAL_BANNER_DIRECT_NOT_READY,
        )
        self.global_banner.setVisible(self.global_banner.is_showing() and not standing_notice)

    def _fit_to_workspace(self) -> None:
        """Size the window against the desktop it will actually appear on.

        The minimum used to be a fixed 960x640, described in a comment as
        "no larger than a 1366x768 laptop can show". That is true at 100%
        scaling and false at every other setting - see `fit_to_workspace`,
        which holds the clamp itself. It lives in components.py because the
        settings dialog needs the same treatment, and a second copy would
        have been a second thing to forget.
        """
        fit_to_workspace(
            self,
            WINDOW_PREFERRED_MINIMUM,
            WINDOW_DEFAULT_SIZE,
            WINDOW_ABSOLUTE_MINIMUM,
        )

    def focus_current_input(self) -> None:
        """Put the caret in whatever the current area's main input is.

        The area knows which of its widgets that is; this asks it and falls
        back to focusing the area itself, so an area that has not published a
        `focus_input` still ends up somewhere the keyboard can work.
        """
        page = self.stack.currentWidget()
        if page is None:
            return
        focuser = getattr(page, "focus_input", None)
        if callable(focuser):
            focuser()
            return
        page.setFocus()

    def _update_window_title(self) -> None:
        title = self.manuscript_view.document_title
        dirty = " *" if self.manuscript_view.document_dirty else ""
        self.setWindowTitle(f"{title}{dirty} — {strings.APP_TITLE}")

    def _continue_in_manuscript(self) -> None:
        source, target, direction, segments = self.translate_view.manuscript_draft()
        view = self.manuscript_view
        if not source.strip() or not view._input_ready():
            return
        if (
            not view.source_edit.can_display(source)
            or not view.target_edit.can_display(target)
            or any(not view.target_edit.can_display(seg[2]) for seg in segments)
        ):
            self.translate_view.status_label.set_text(strings.MANUSCRIPT_UNSUPPORTED_TEXT)
            return
        if not view.new_document():
            return
        if direction in ("en", "zh"):
            view.direction_combo.setCurrentIndex(view.direction_combo.findData(direction))
        view._replace_side("source", source)
        if target:
            view._replace_side("target", target)
        if segments:
            view.take_translation(segments)
        self.show_page(PAGE_MANUSCRIPT)

    def _on_lookup_requested(self, query: str) -> None:
        self.show_page(PAGE_TERMS)
        self.terms_view.query_edit.setText(query)
        self.terms_view.query_edit.setFocus()

    def _on_manuscript_lookup_requested(self, context: ManuscriptLookupContext) -> None:
        self._manuscript_lookup_context = context
        self.show_page(PAGE_TERMS)
        self.terms_view.begin_manuscript_lookup(context)

    def _on_manuscript_document_leaving(self) -> None:
        self._manuscript_lookup_context = None
        self.terms_view.invalidate_manuscript_context()

    def _on_manuscript_document_changed(self) -> None:
        ctx = self._manuscript_lookup_context
        if ctx is not None and not self.manuscript_view.matches_lookup_context(ctx):
            self._manuscript_lookup_context = None
            self.terms_view.invalidate_manuscript_context()

    def _on_terms_manuscript_context_invalidated(self) -> None:
        self._manuscript_lookup_context = None

    def _on_terms_manuscript_return(self, context: ManuscriptLookupContext) -> None:
        active = self._manuscript_lookup_context
        self._manuscript_lookup_context = None
        if active is not None and active != context:
            return
        self.show_page(PAGE_MANUSCRIPT)
        if self.manuscript_view.matches_lookup_context(context):
            self.manuscript_view.restore_lookup_view_state(context)

    def _on_terms_candidate_pair_selected(
        self, zh: str, en: str, _match_kind: str, context: ManuscriptLookupContext | None
    ) -> None:
        """Prefill TermbaseDialog with an explicitly chosen official zh/en pair."""
        active = self._manuscript_lookup_context
        self._manuscript_lookup_context = None
        if context is not None:
            if active is None or active != context:
                return
            if not self.manuscript_view.matches_lookup_context(context):
                return
            direction = context.direction if context.direction in ("en", "zh") else self.manuscript_view._payload["direction"]
            self.show_page(PAGE_MANUSCRIPT)
            self.manuscript_view.restore_lookup_view_state(context)
        else:
            direction = self.manuscript_view._payload["direction"]
            if direction not in ("en", "zh"):
                direction = "en"
        source, target = pair_for_direction(zh, en, direction)
        if not source or not target:
            return
        self.manuscript_view.show_termbase_dialog(
            source=source,
            target=target,
            direction=direction,
            kind="preferred_term",
            note="",
        )

    def _on_terms_personal_term_requested(self, source: str, direction: str) -> None:
        """Reuse the existing personal-termbase dialog for a zh/en term miss."""
        context = self._manuscript_lookup_context
        if context is not None:
            self._manuscript_lookup_context = None
            self.terms_view.clear_manuscript_context()
            if not self.manuscript_view.matches_lookup_context(context):
                return
            self.show_page(PAGE_MANUSCRIPT)
            self.manuscript_view.restore_lookup_view_state(context)
        self.manuscript_view.show_termbase_dialog(
            source=source,
            direction=direction,
            kind="preferred_term",
        )

    def _on_translate_requested(self, query: str) -> None:
        self.show_page(PAGE_TRANSLATE)
        prefill = getattr(self.translate_view, "prefill", None)
        if callable(prefill):
            prefill(query)
            return
        editor = getattr(self.translate_view, "input_edit", None)
        if editor is not None:
            editor.setPlainText(query)
            editor.setFocus()

    # -- endpoint state ----------------------------------------------------

    def _refresh_endpoint_state(self) -> None:
        """Restate the mode and endpoint everywhere it is claimed, from one reading."""
        self._refresh_endpoint_chip()
        self._refresh_global_banner()
        self._refresh_setup_card()
        self._refresh_status_bar()

    def _refresh_endpoint_chip(self) -> None:
        if self.config.is_direct_mode:
            self.mode_switch_button.setText(strings.WORKBENCH_MODE_DIRECT)
            self.mode_switch_button.setToolTip(strings.WORKBENCH_MODE_TOOLTIP_DIRECT)
            self.mode_switch_button.setAccessibleName(strings.WORKBENCH_MODE_TOOLTIP_DIRECT)
            self.action_switch_direct.setChecked(True)

            snap = self.dictionary_bootstrap.snapshot()
            terms_ready = snap.terms_ready
            llm_ready = self._has_direct_llm_ready()
            if terms_ready and llm_ready:
                summary = strings.ENDPOINT_DIRECT_READY.format(
                    model=self.config.llm_model or "",
                    base_url=self.config.llm_base_url or "",
                )
                self.endpoint_chip.set_state(
                    True,
                    strings.MODE_DIRECT_SHORT,
                    self.config.llm_model or strings.MODE_DIRECT_SHORT,
                    summary,
                )
                button_text = strings.WORKBENCH_DIRECT_READY
            elif terms_ready:
                applying = isinstance(self.api_client, ManagedClient) and self.api_client.model_pending
                summary = strings.DIRECT_MODEL_APPLYING if applying else strings.ENDPOINT_DIRECT_NO_LLM
                self.endpoint_chip.set_state(
                    True,
                    strings.MODE_DIRECT_SHORT,
                    strings.MODE_DIRECT_SHORT,
                    summary,
                )
                button_text = (
                    strings.DIRECT_MODEL_APPLYING if applying else strings.WORKBENCH_DIRECT_TERMS_ONLY
                )
            else:
                if snap.waiting_for_peer:
                    button_text = strings.ACTION_OPEN_DICTIONARY_SETTINGS
                    summary = strings.DICTIONARY_PEER_PREPARING
                elif snap.preparing:
                    button_text = summary = describe_dictionary_snapshot(snap)
                elif snap.state == STATE_ERROR:
                    button_text = strings.ACTION_OPEN_DICTIONARY_SETTINGS
                    summary = strings.STATUS_BAR_LOCAL_DICT_ERROR
                else:
                    button_text = strings.WORKBENCH_DIRECT_NEEDS_SETUP
                    summary = strings.ENDPOINT_DIRECT_NOT_READY
                self.endpoint_chip.set_state(
                    False,
                    strings.ENDPOINT_CHIP_NOT_CONFIGURED,
                    strings.ENDPOINT_CHIP_NO_ADDRESS,
                    summary,
                )
            self.endpoint_chip.setAccessibleName(summary)
            self.endpoint_button.setEnabled(not snap.preparing or terms_ready)
            self.endpoint_button.setText(button_text)
            self.endpoint_button.setToolTip(summary)
            self.endpoint_button.setAccessibleName(summary)
            return

        self.endpoint_button.setEnabled(True)
        self.mode_switch_button.setText(strings.WORKBENCH_MODE_REMOTE)
        self.mode_switch_button.setToolTip(strings.WORKBENCH_MODE_TOOLTIP_REMOTE)
        self.mode_switch_button.setAccessibleName(strings.WORKBENCH_MODE_TOOLTIP_REMOTE)
        self.action_switch_remote.setChecked(True)

        base_url = self.config.base_url
        configured = base_url is not None
        if configured:
            state_text = strings.ENDPOINT_CHIP_CONFIGURED
            address_text = base_url
            tooltip = strings.ENDPOINT_CHIP_TOOLTIP_CONFIGURED.format(
                base_url=base_url
            )
        else:
            state_text = strings.ENDPOINT_CHIP_NOT_CONFIGURED
            address_text = strings.ENDPOINT_CHIP_NO_ADDRESS
            tooltip = strings.ENDPOINT_CHIP_TOOLTIP_NOT_CONFIGURED
        self.endpoint_chip.set_state(configured, state_text, address_text, tooltip)
        self.endpoint_chip.setAccessibleName(endpoint_status_text(base_url))
        has_cred = self._has_service_credential()
        if not configured:
            button_text = strings.WORKBENCH_ENDPOINT_UNCONFIGURED
        elif not has_cred:
            button_text = strings.WORKBENCH_ENDPOINT_NEEDS_TOKEN
        else:
            button_text = strings.WORKBENCH_ENDPOINT_CONFIGURED
        self.endpoint_button.setText(button_text)
        self.endpoint_button.setToolTip(endpoint_status_text(base_url))
        self.endpoint_button.setAccessibleName(endpoint_status_text(base_url))

    def _dismiss_dictionary_notice(self, key: tuple[str, bool] | None) -> None:
        if key is not None:
            self._dismissed_dictionary_notices.add(key)

    def _refresh_global_banner(self) -> None:
        """Show the standing "nothing will be sent" notice, or take it down."""
        if self.config.is_direct_mode:
            snap = self.dictionary_bootstrap.snapshot()
            if not snap.terms_ready and not snap.preparing:
                self._show_global_banner(
                    strings.GLOBAL_BANNER_DIRECT_NOT_READY,
                    error_presentation.SEVERITY_WARN,
                    action=error_presentation.ACTION_OPEN_SETTINGS,
                    closable=False,
                )
                self.global_banner.hide()
                return
            if isinstance(self.api_client, ManagedClient) and self.api_client.model_failed:
                self._show_global_banner(
                    "模型设置尚未生效，已暂停发稿。可继续查词，或在设置中重新保存。",
                    error_presentation.SEVERITY_WARN,
                    action=error_presentation.ACTION_OPEN_SETTINGS,
                )
                return
            if snap.state == STATE_ADOPTING:
                self.global_banner.clear()
                return
            if snap.terms_ready and (version := core_updates.session_runtime().dictionary_update_for(snap)):
                failed = snap.state == STATE_ERROR
                supplement = version == core_updates.DICTIONARY_UPDATE_SUPPLEMENT
                key = (version, failed)
                if key in self._dismissed_dictionary_notices:
                    self.global_banner.clear()
                    return
                if snap.preparing:
                    self.global_banner.show_message(
                        "正在补充官方词库内容，仍可查询当前词库。" if supplement
                        else f"正在更新到 {version} 词库，仍可查询当前词库。",
                        error_presentation.SEVERITY_INFO,
                        dismissal_key=key,
                    )
                else:
                    self.global_banner.show_message(
                        describe_dictionary_snapshot(snap) if failed
                        else "官方词库有补充内容。更新期间仍可查词。" if supplement
                        else f"官方词库 {version} 可用。更新期间仍可查词。",
                        error_presentation.SEVERITY_WARN if failed else error_presentation.SEVERITY_INFO,
                        actions=((strings.SETTINGS_DICTIONARY_UPDATE_BUTTON,
                                  lambda: self._finish_dictionary_setup(update_existing=True)),),
                        dismissal_key=key,
                    )
                return
            self.global_banner.clear()
            return
        if self.config.base_url is None:
            self._show_global_banner(
                strings.GLOBAL_BANNER_NOT_CONFIGURED,
                error_presentation.SEVERITY_WARN,
                action=error_presentation.ACTION_OPEN_SETTINGS,
                closable=False,
            )
            self.global_banner.hide()
            return
        self.global_banner.clear()

    def _is_service_ready(self) -> bool:
        if self.config.is_direct_mode:
            return (
                self.dictionary_bootstrap.snapshot().terms_ready
                and self._has_direct_llm_ready()
            )
        return self.config.base_url is not None and self._has_service_credential()

    def _prepare_dictionary(self) -> None:
        if not self.config.is_direct_mode:
            return
        if self.dictionary_bootstrap.snapshot().state == STATE_ERROR:
            self._open_dictionary_settings()
        else:
            self._finish_dictionary_setup()

    def _on_endpoint_button_clicked(self) -> None:
        if self.config.is_direct_mode:
            if self.dictionary_bootstrap.snapshot().terms_ready:
                self._open_llm_settings()
            else:
                self._prepare_dictionary()
            return
        if not self._is_service_ready():
            self.open_connection_setup()
            return
        self._on_settings_clicked()

    def _dismiss_setup_card(self) -> None:
        self._setup_dismissed = True
        self.setup_card.setVisible(False)

    def _refresh_setup_card(self) -> None:
        if self.config.is_direct_mode:
            self.manuscript_view.set_connection_ready(self.dictionary_bootstrap.snapshot().terms_ready)
            self.setup_card.hide()
            return

        has_base_url = self.config.base_url is not None
        has_credential = self._has_service_credential()
        ready = has_base_url and has_credential
        self.manuscript_view.set_connection_ready(ready)
        if ready:
            self._setup_dismissed = False
            self.setup_card.setVisible(False)
            return
        on_online_page = self.stack.currentIndex() in (
            PAGE_TERMS,
            PAGE_TRANSLATE,
            PAGE_STATUS,
        )
        if not on_online_page or self._setup_dismissed:
            self.setup_card.setVisible(False)
            return
        self.setup_card.set_content(
            strings.SETUP_CARD_TITLE,
            strings.SETUP_CARD_SUBTITLE,
        )
        self.setup_card.set_steps(
            (
                (strings.SETUP_STEP_BASE_URL, has_base_url),
                (strings.SETUP_STEP_TOKEN, has_credential),
            ),
            action=(strings.SETUP_CARD_CONNECT_BUTTON, self.open_connection_setup),
            secondary_action=(
                strings.SETUP_CARD_DISMISS_BUTTON,
                self._dismiss_setup_card,
            ),
        )
        self.setup_card.setVisible(True)

    def _show_global_banner(
        self,
        text: str,
        severity: str,
        action: str | None = None,
        closable: bool = True,
    ) -> None:
        actions: tuple[tuple[str, Callable[[], None]], ...] = ()
        if action is not None:
            label = error_presentation.ACTION_LABEL_BY_ACTION.get(action)
            handler = self._handler_for_action(action)
            if label is not None and handler is not None:
                actions = ((label, handler),)
        self.global_banner.show_message(
            text, severity, actions=actions, closable=closable
        )

    def _handler_for_action(self, action: str) -> Callable[[], None] | None:
        if action == error_presentation.ACTION_OPEN_SETTINGS:
            return self._on_settings_clicked
        if action == error_presentation.ACTION_ENTER_TOKEN:
            return self.enter_token
        return None

    def enter_token(self) -> None:
        """Replace the stored credential, from wherever the refusal appeared.

        The dispatch table has always classified `unauthorized` and
        `forbidden` as "enter a new token", but no view could act on it: this
        window owns the dialog and the credential store, and the views were
        left dropping the classified action on the floor. So the table
        promised a button that nothing drew.

        Reached from an area's banner, so it goes straight to the token
        dialog rather than to Settings: the thing to fix is one field, and
        routing through a settings dialog to find it is the extra hop this
        classification exists to remove.
        """
        dialog = TokenDialog(self)
        while True:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            token = dialog.token()
            if not token:
                return
            origin = self.config.base_url
            if store_token is _REAL_STORE_TOKEN and credential_origin(origin) is None:
                dialog.show_store_error(strings.CREDENTIAL_NEEDS_SERVER_MESSAGE)
                continue
            try:
                call_with_origin(store_token, token, origin=origin)
            except (CredentialStoreUnavailable, ValueError):
                # Re-shown with the token still in it, rather than reporting
                # the failure somewhere else and dropping what was typed.
                # The credential store being briefly unavailable is the one
                # failure here that retrying actually fixes, and making the
                # owner paste a long secret again to retry is the opposite of
                # what the dialog's own show_store_error was built for.
                dialog.show_store_error(strings.CREDENTIAL_STORE_ERROR_MESSAGE)
                continue
            break
        # The status area reports whether a credential is stored; it read that
        # when it was built, which was before this.
        self.status_view.refresh_credential_state()
        self._on_credential_changed(has_credential=self._has_service_credential())

    def _show_refusal(self, exc: ClientError) -> None:
        """Report an address the transport would not take.

        On the global banner because that is where the dispatch table puts
        both address refusals, and because the refusal is true of every area
        rather than of one request. It stays until the address is settled
        while the client has none - closing it would hide the only remaining
        statement that nothing is being sent - and is dismissable once there
        is a working address to fall back on.
        """
        presentation = error_presentation.presentation_for(exc.code, exc.detail)
        self._show_global_banner(
            exc.message,
            presentation.severity,
            action=presentation.action,
            closable=self.config.base_url is not None,
        )

    def _discard_previous_endpoint_state(self) -> None:
        """Nothing on screen may outlive the address it came from.

        Changing the server address does not stop a request already on its
        way to the old one, and a reply carries no marking that would let a
        view know it is stale. Without this, an answer from the PREVIOUS
        service renders under the new address in the chip - the most
        misleading thing this window can display, and the same class of
        defect as the silent fallback this whole change exists to remove.

        Each view cancels its own in-flight task through the mechanism it
        already had, and clears the state that belonged to that endpoint.
        Nothing here coordinates the cancellations or waits for them: they
        are fire-and-forget, exactly as the Cancel button's are.
        """
        self._auto_meta_requested = False
        # The identity names the OLD service's dictionary; even a reply already
        # in flight belongs to that one.
        self._cancel_dictionary_identity_refresh()
        for view in (self.translate_view, self.terms_view, self.status_view, self.manuscript_view):
            view.reset_for_endpoint_change()
        self._meta = None
        self._refresh_status_bar()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if not self.manuscript_view.confirm_discard():
            event.ignore()
            return
        self._closed = True
        self._remember_position()
        self.status_view.cancel_refresh()
        self._cancel_dictionary_identity_refresh()
        if self._bootstrap_listener_attached:
            self.dictionary_bootstrap.remove_progress_listener(
                self._bootstrap_bridge.progressReceived.emit
            )
            self._bootstrap_listener_attached = False
        if self._bootstrap_task is not None and not self._bootstrap_task.done():
            self.dictionary_bootstrap.cancel_update()
            self._bootstrap_task.cancel()
            self._bootstrap_task = None
        self.manuscript_view.cancel_background_work(clear_recovery_draft=True)
        self.translate_view.cancel_background_work()
        self.terms_view.knowledge_panel.cancel_background_work()
        self._schedule_client_close(self.api_client)
        super().closeEvent(event)

    # -- async client teardown & hot switching -----------------------------

    def _track_closing_task(self, task: asyncio.Task | None) -> None:
        if task is None:
            return
        self._closing_clients.add(task)
        task.add_done_callback(self._closing_clients.discard)

    @staticmethod
    async def _close_client_safely(client: object) -> None:
        closer = getattr(client, "aclose", None)
        if callable(closer):
            with contextlib.suppress(Exception):
                await closer()

    def _schedule_client_close(self, client: object) -> None:
        if isinstance(client, ManagedClient):
            client.detach()
        closer = getattr(client, "aclose", None)
        if not callable(closer):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            with contextlib.suppress(Exception):
                asyncio.run(self._close_client_safely(client))
        else:
            task = asyncio.ensure_future(self._close_client_safely(client))
            self._track_closing_task(task)

    async def drain_closing_clients(self) -> None:
        """Await every scheduled old-client ``aclose()`` task (useful for tests/teardown)."""
        while self._closing_clients:
            pending = list(self._closing_clients)
            await asyncio.gather(*pending, return_exceptions=True)
            # gather can return synchronously for already-finished tasks.
            # Do not spin waiting for their queued discard callbacks.
            self._closing_clients.difference_update(pending)

    def switch_mode(self, target_mode: str) -> bool:
        """Hot-switch between ``direct`` and ``remote`` modes safely."""
        if target_mode not in (MODE_DIRECT, MODE_REMOTE):
            return False
        if client_mode(self.config) == target_mode:
            return False
        self._apply_settings(dataclasses.replace(self.config, mode=target_mode))
        return client_mode(self.config) == target_mode

    def _on_application_state_changed(self, state: Qt.ApplicationState) -> None:
        if state == Qt.ApplicationState.ApplicationActive:
            self._resume_shared_update()

    def _resume_shared_update(self) -> None:
        # Core keeps its own live generation. On return to a losing window,
        # a normal update adopts the peer's completed revision from disk.
        if self._closed or not self.config.is_direct_mode or self._bootstrap_task is not None:
            return
        # Core drains model requests before switching dictionaries. Starting
        # that drain mid-translation would also block unrelated lookups.
        # Retire this guard and the ManagedClient request count once the
        # minimum supported Core includes My-Denia/WuwaTerm#714.
        if not isinstance(self.api_client, ManagedClient) or self.api_client.model_requests:
            return
        feed = self.dictionary_bootstrap
        snap = feed.snapshot()
        if not snap.waiting_for_peer or feed.is_updating():
            return
        if core_updates.session_runtime().has_published_update(feed.data_dir, snap):
            self._finish_dictionary_setup(update_existing=True)

    def _finish_dictionary_setup(self, dialog: QDialog | None = None, *, update_existing: bool = False) -> None:
        bootstrap = self.dictionary_bootstrap
        client = self.api_client
        if update_existing:
            self._dismissed_dictionary_notices.clear()
        source = getattr(dialog, "pending_import", None)
        if bootstrap.is_updating() or (not update_existing and source is None and bootstrap.snapshot().terms_ready):
            return
        if self._bootstrap_task is not None and not self._bootstrap_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def prepare() -> None:
            try:
                if isinstance(client, ManagedClient):
                    await client.connect()
                    status = client.manager.data_status
                    if not client.active or status is None:
                        return
                    if source is not None:
                        await bootstrap.import_terms_db(source)
                        return
                    if status.updating or not (update_existing or status.bootstrap_required):
                        return
                if not bootstrap.is_updating():
                    await bootstrap.update()
            except DictionaryImportError as exc:
                if not self._closed and client is self.api_client:
                    self.global_banner.show_message(str(exc), error_presentation.SEVERITY_DANGER)
            except ClientError:
                # connect() already published the disconnected state.
                return
            finally:
                self._bootstrap_task = None

        self._bootstrap_task = loop.create_task(prepare())

    def _on_dictionary_progress(self, _progress: BootstrapProgress) -> None:
        if self._closed:
            return
        self._sync_after_dictionary_change()

    def _on_dictionary_changed(self) -> None:
        if self._closed:
            return
        self._sync_after_dictionary_change(force_meta_refresh=True)

    def _sync_after_dictionary_change(self, *, force_meta_refresh: bool = False) -> None:
        if not self.config.is_direct_mode:
            return
        snap = self.dictionary_bootstrap.snapshot()
        if isinstance(self.api_client, ManagedClient) and not snap.terms_ready and self._meta:
            self._meta = None
            self._cancel_dictionary_identity_refresh()
            self.status_view.clear_stale_meta()
            self.manuscript_view.clear_live_provenance()
        if isinstance(self.api_client, ManagedClient):
            # A model swap leaves the dictionary revision unchanged. Supersede
            # even a manual meta request made while the swap was in flight.
            revision = self.api_client.model_revision
            force_meta_refresh |= revision != self._last_model_revision
            self._last_model_revision = revision
        revision_changed = (
            snap.revision != self._last_dictionary_revision
            or snap.knowledge_ready != self._last_dictionary_knowledge_ready
        )
        self._last_dictionary_revision = snap.revision
        self._last_dictionary_knowledge_ready = snap.knowledge_ready
        self.translate_view._apply_endpoint_state()
        self.terms_view.refresh_for_dictionary_state()
        self.status_view.refresh_for_dictionary_state()
        self.manuscript_view._update_controls()
        self._refresh_endpoint_state()
        if snap.terms_ready and (revision_changed or force_meta_refresh or self._meta is None):
            self._auto_meta_requested = False
            self._meta = None
            self._cancel_dictionary_identity_refresh()
            self.status_view.clear_stale_meta()
            self._schedule_silent_meta_refresh()

    def _on_dialog_llm_credential_changed(self, _origin: str) -> None:
        self._llm_credential_changed = True
        if self.config.is_direct_mode and isinstance(self.api_client, DirectClient):
            self._track_closing_task(self.api_client.invalidate_runtime(self.config))
            self.manuscript_view.clear_llm_hint_banner()
            self._auto_meta_requested = False
            self._meta = None
            self.status_view.clear_stale_meta()
            self.status_view.refresh_credential_state()
            self._refresh_endpoint_state()
            if self._can_fetch_meta():
                self._schedule_silent_meta_refresh()

    # -- settings ----------------------------------------------------------

    def _open_llm_settings(self) -> None:
        """Open Settings directly on the Mode & Connection page to configure direct LLM."""
        self._on_settings_clicked(initial_category=1)

    def _open_dictionary_settings(self) -> None:
        """Open Settings directly on the Local Dictionary management page."""
        self._on_settings_clicked(initial_category=3)

    def _on_settings_clicked(self, *, initial_category: int | None = None) -> None:
        had_credential = self._has_service_credential()
        token_before = self._current_service_token()
        self._credential_changed_for_active_origin = False
        self._llm_credential_changed = False
        self._open_pairing_after_settings = False
        self._resume_shared_update()
        dialog = self._new_settings_dialog()
        try:
            if initial_category is not None:
                selector = getattr(dialog, "_select_category", None)
                if callable(selector):
                    selector(initial_category)
            has_credential_signal = getattr(dialog, "credentialChanged", None) is not None
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            new_config = dialog.result_config() if accepted else None
            llm_modified = bool(getattr(dialog, "llm_credential_modified", False))
            credential_modified = bool(getattr(dialog, "credential_modified", False))
        finally:
            dispose = getattr(dialog, "dispose", None)
            if dispose is not None:
                dispose()

        applied_address_or_mode_change = False
        if new_config is not None:
            previous_base_url = self.config.base_url
            previous_mode = client_mode(self.config)
            self._apply_settings(new_config)
            applied_address_or_mode_change = (
                self.config.base_url != previous_base_url
                or client_mode(self.config) != previous_mode
            )
        # Whether or not the dialog was accepted: entering, changing or
        # forgetting a credential writes to the OS store immediately.
        self.status_view.refresh_credential_state()
        self._refresh_endpoint_chip()
        self._refresh_setup_card()
        if (
            self.config.is_direct_mode
            and isinstance(self.api_client, DirectClient)
            and (self._llm_credential_changed or llm_modified)
            and not (accepted and self._llm_credential_changed)
            and not applied_address_or_mode_change
        ):
            self._track_closing_task(self.api_client.invalidate_runtime(self.config))
            self._auto_meta_requested = False
            self._meta = None
            self.status_view.clear_stale_meta()
            self.status_view.refresh_credential_state()
            self._refresh_endpoint_state()
            if self._can_fetch_meta():
                self._schedule_silent_meta_refresh()
        elif (
            self.config.is_remote_mode
            and not applied_address_or_mode_change
            and not self._credential_changed_for_active_origin
        ):
            has_credential_now = self._has_service_credential()
            token_after = self._current_service_token()
            token_changed = (
                (token_before != token_after)
                or (not has_credential_signal and credential_modified)
                or (had_credential != has_credential_now)
                or (not has_credential_now and self._meta is not None)
            )
            if token_changed:
                self._on_credential_changed(has_credential=has_credential_now)
            elif has_credential_now and self._meta is None and not self._auto_meta_requested:
                self._schedule_silent_meta_refresh()
        if self._open_pairing_after_settings:
            self._open_pairing_after_settings = False
            self.open_connection_setup()

    def _new_settings_dialog(self) -> QDialog:
        """Hand the dialog the address check and shared bootstrap service."""
        kwargs: dict[str, object] = {}
        if _accepts_validator(SettingsDialog):
            kwargs["validator"] = base_url_refusal
        if _accepts_kwarg(SettingsDialog, "dictionary_bootstrap"):
            kwargs["dictionary_bootstrap"] = self.dictionary_bootstrap
        dialog = SettingsDialog(self.config, self, **kwargs)
        signal = getattr(dialog, "diagnosticsRequested", None)
        if signal is not None:
            signal.connect(lambda: self.show_page(PAGE_STATUS))
        pairing_signal = getattr(dialog, "pairingRequested", None)
        if pairing_signal is not None:
            pairing_signal.connect(
                lambda: setattr(self, "_open_pairing_after_settings", True)
            )
        credential_signal = getattr(dialog, "credentialChanged", None)
        if credential_signal is not None:
            credential_signal.connect(self._on_dialog_credential_changed)
        llm_credential_signal = getattr(dialog, "llmCredentialChanged", None)
        if llm_credential_signal is not None:
            llm_credential_signal.connect(self._on_dialog_llm_credential_changed)
        update_signal = getattr(dialog, "dictionaryUpdateRequested", None)
        if update_signal is not None:
            update_signal.connect(self._dismissed_dictionary_notices.clear)
        dictionary_signal = getattr(dialog, "dictionaryChanged", None)
        if dictionary_signal is not None:
            dictionary_signal.connect(self._on_dictionary_changed)
        return dialog

    def _apply_settings(self, new_config: ClientConfig) -> None:
        """Adopt an accepted settings change or hot-switch mode, or refuse it whole."""
        previous_config = self.config
        previous_mode = client_mode(previous_config)
        target_mode = client_mode(new_config)
        mode_changed = target_mode != previous_mode

        # Pre-validate before mutating any live state (zero half-application).
        if target_mode == MODE_REMOTE and new_config.base_url is not None:
            if not usable_base_url(new_config.base_url):
                self._show_refusal(ClientError(ERROR_INSECURE_ENDPOINT))
                return
        if target_mode == MODE_DIRECT and new_config.llm_base_url is not None:
            if not usable_base_url(new_config.llm_base_url):
                self._show_refusal(ClientError(ERROR_INSECURE_ENDPOINT))
                return
        if new_config.dictionary_mirror_prefix is not None:
            if not usable_mirror_prefix(new_config.dictionary_mirror_prefix):
                self._show_refusal(ClientError(ERROR_INSECURE_ENDPOINT))
                return
            normalized_mirror = normalize_mirror_prefix(new_config.dictionary_mirror_prefix)
            if normalized_mirror != new_config.dictionary_mirror_prefix:
                new_config = dataclasses.replace(
                    new_config, dictionary_mirror_prefix=normalized_mirror
                )

        self.dictionary_bootstrap.set_base_url_prefix(new_config.dictionary_mirror_prefix)

        if mode_changed:
            new_client = create_api_client(
                new_config, bootstrap=self.dictionary_bootstrap
            )
            old_client = self.api_client
            self.config = new_config
            self.api_client = new_client
            for view in (
                self.translate_view,
                self.terms_view,
                self.status_view,
                self.manuscript_view,
            ):
                view.set_api_client(new_client)
            self._setup_dismissed = False
            self._discard_previous_endpoint_state()
            self._schedule_client_close(old_client)
            self._start_managed_client()
            if new_config.is_remote_mode and new_client.current_origin is not None:
                try:
                    migrate_legacy_token(new_client.current_origin)
                except CredentialStoreUnavailable:
                    pass
            self.status_view.refresh_credential_state()
            self._refresh_endpoint_state()
            if self._can_fetch_meta():
                self._schedule_silent_meta_refresh()
            self.global_banner.show_message(
                strings.MODE_SWITCHED_DIRECT_BANNER
                if target_mode == MODE_DIRECT
                else strings.MODE_SWITCHED_REMOTE_BANNER,
                error_presentation.SEVERITY_INFO,
            )
            self.endpoint_chip.flash()
        elif target_mode == MODE_REMOTE:
            previous_base_url = previous_config.base_url
            if new_config.base_url != previous_base_url:
                try:
                    self.api_client.update_base_url(new_config.base_url)
                except ClientError as exc:
                    self._show_refusal(exc)
                    return
            self.config = new_config
            self.api_client.update_timeouts(
                self.config.request_timeout_seconds,
                self.config.translate_timeout_seconds,
            )
            address_changed = new_config.base_url != previous_base_url
            if address_changed:
                self._setup_dismissed = False
                self._discard_previous_endpoint_state()
                self.status_view.refresh_credential_state()
                if self._has_service_credential():
                    self._schedule_silent_meta_refresh()
            self._refresh_endpoint_state()
            if address_changed:
                self.global_banner.show_message(
                    strings.ENDPOINT_CHANGED_BANNER,
                    error_presentation.SEVERITY_INFO,
                )
                self.endpoint_chip.flash()
        else:
            llm_changed = (
                new_config.llm_base_url != previous_config.llm_base_url
                or new_config.llm_model != previous_config.llm_model
                or new_config.llm_provider_preset != previous_config.llm_provider_preset
            )
            self.config = new_config
            if isinstance(self.api_client, DirectClient):
                if llm_changed or self._llm_credential_changed or self.api_client.model_failed:
                    self._track_closing_task(
                        self.api_client.invalidate_runtime(self.config)
                    )
                    self.manuscript_view.clear_llm_hint_banner()
                    self._auto_meta_requested = False
                    self._meta = None
                    self._cancel_dictionary_identity_refresh()
                    self.status_view.clear_stale_meta()
                    self.status_view.refresh_credential_state()
                else:
                    self._track_closing_task(self.api_client.update_timeouts(
                        self.config.request_timeout_seconds,
                        self.config.translate_timeout_seconds,
                    ))
            self._refresh_endpoint_state()
            if (llm_changed or self._llm_credential_changed) and self._can_fetch_meta():
                self._schedule_silent_meta_refresh()

        self.manuscript_view.set_send_user_memory_references(
            new_config.send_user_memory_references
        )
        try:
            self.config.save()
        except OSError:
            self.global_banner.show_message(
                strings.SETTINGS_NOT_SAVED_MESSAGE,
                error_presentation.SEVERITY_WARN,
            )

    def _on_workbench_memory_toggled(self, enabled: bool) -> None:
        """Persist a workbench authorization toggle immediately.

        The config is the single authority for sending local memory content:
        the workbench switch writes through here (and saves), so a later
        Settings visit starts from this value instead of resurrecting the
        pre-toggle one when an unrelated setting is saved.
        """
        enabled = bool(enabled)
        if self.config.send_user_memory_references == enabled:
            return
        self.config = dataclasses.replace(
            self.config, send_user_memory_references=enabled
        )
        try:
            self.config.save()
        except OSError:
            self.global_banner.show_message(
                strings.SETTINGS_NOT_SAVED_MESSAGE,
                error_presentation.SEVERITY_WARN,
            )

    def _on_about_clicked(self) -> None:
        # Built rather than called through the static helper, so its one
        # button carries this application's wording instead of the English
        # Qt supplies for a translation that is not installed.
        about = QMessageBox(self)
        about.setWindowTitle(strings.MENU_ABOUT)
        about.setText(strings.ABOUT_TEXT)
        # Which build this is, answers "what are you running" before the owner
        # has to open a ZIP name or a release page to say so.
        about.setInformativeText(strings.ABOUT_VERSION.format(version=__version__))
        about.setIcon(QMessageBox.Icon.Information)
        about.setStandardButtons(QMessageBox.StandardButton.Ok)
        about.button(QMessageBox.StandardButton.Ok).setText(strings.DIALOG_OK_BUTTON)
        about.exec()

    # -- first run / pairing -----------------------------------------------

    def _build_pairing_dialog(self, initial_base_url: str | None) -> QDialog:
        kwargs: dict[str, object] = {}
        if _accepts_kwarg(FirstRunDialog, "initial_mode"):
            kwargs["initial_mode"] = client_mode(self.config)
        if _accepts_kwarg(FirstRunDialog, "initial_base_url"):
            kwargs["initial_base_url"] = initial_base_url
        if _accepts_kwarg(FirstRunDialog, "initial_llm_provider_preset"):
            kwargs["initial_llm_provider_preset"] = self.config.llm_provider_preset
        if _accepts_kwarg(FirstRunDialog, "initial_llm_base_url"):
            kwargs["initial_llm_base_url"] = self.config.llm_base_url
        if _accepts_kwarg(FirstRunDialog, "initial_llm_model"):
            kwargs["initial_llm_model"] = self.config.llm_model
        if _accepts_kwarg(FirstRunDialog, "initial_dictionary_mirror_prefix"):
            kwargs["initial_dictionary_mirror_prefix"] = self.config.dictionary_mirror_prefix
        if _accepts_kwarg(FirstRunDialog, "validator"):
            kwargs["validator"] = base_url_refusal
        if _accepts_kwarg(FirstRunDialog, "dictionary_bootstrap"):
            kwargs["dictionary_bootstrap"] = self.dictionary_bootstrap
        return FirstRunDialog(self, **kwargs)

    def _run_pairing_dialog(self, *, initial_base_url: str | None) -> bool:
        dialog = self._build_pairing_dialog(initial_base_url)
        while dialog.exec() == QDialog.DialogCode.Accepted:
            mode_reader = getattr(dialog, "selected_mode", None)
            chosen_mode = (
                mode_reader() if callable(mode_reader) else MODE_REMOTE
            )
            if chosen_mode == MODE_DIRECT:
                mirror_reader = getattr(dialog, "dictionary_mirror_prefix", None)
                raw_mirror = (
                    mirror_reader()
                    if callable(mirror_reader)
                    else self.config.dictionary_mirror_prefix
                )
                if raw_mirror is not None and not usable_mirror_prefix(raw_mirror):
                    mirror_reporter = getattr(dialog, "show_mirror_prefix_error", None)
                    if callable(mirror_reporter):
                        mirror_reporter(strings.DICTIONARY_MIRROR_PREFIX_INVALID)
                        continue
                    return False
                mirror_prefix = (
                    normalize_mirror_prefix(raw_mirror) if raw_mirror is not None else None
                )

                local_only_reader = getattr(dialog, "accepted_without_llm", None)
                local_only = bool(callable(local_only_reader) and local_only_reader())
                if local_only:
                    self._apply_settings(
                        dataclasses.replace(
                            self.config,
                            mode=MODE_DIRECT,
                            dictionary_mirror_prefix=mirror_prefix,
                        )
                    )
                    self._setup_dismissed = True
                    self._refresh_setup_card()
                    self._finish_dictionary_setup(dialog)
                    return True

                llm_url = dialog.llm_base_url()
                llm_model = dialog.llm_model()
                preset = dialog.llm_provider_preset()
                api_key = dialog.llm_api_key()
                existing_key_reader = getattr(dialog, "uses_existing_llm_api_key", None)
                keep_existing_key = bool(
                    callable(existing_key_reader) and existing_key_reader()
                )
                if not llm_url or not usable_base_url(llm_url):
                    reporter = getattr(dialog, "show_llm_base_url_error", None)
                    if callable(reporter):
                        reporter(strings.FIRST_RUN_DIRECT_INVALID_BASE_URL)
                        continue
                    return False
                if not llm_model or not usable_llm_model(llm_model):
                    reporter = getattr(dialog, "show_llm_model_error", None)
                    if callable(reporter):
                        reporter(strings.FIRST_RUN_DIRECT_MODEL_INVALID)
                        continue
                    return False
                if not api_key and not keep_existing_key:
                    return False
                if api_key:
                    try:
                        store_llm_api_key(api_key, origin=llm_url)
                    except (CredentialStoreUnavailable, ValueError):
                        reporter = getattr(dialog, "show_store_error", None)
                        if not callable(reporter):
                            return False
                        reporter(strings.LLM_KEY_STORE_ERROR_MESSAGE)
                        continue
                self._setup_dismissed = False
                self._llm_credential_changed = bool(api_key)
                self._apply_settings(
                    dataclasses.replace(
                        self.config,
                        mode=MODE_DIRECT,
                        llm_provider_preset=preset,
                        llm_base_url=llm_url,
                        llm_model=llm_model,
                        dictionary_mirror_prefix=mirror_prefix,
                    )
                )
                self._llm_credential_changed = False
                self._finish_dictionary_setup(dialog)
                return True

            url_reader = getattr(dialog, "base_url", None)
            entered_url = (
                url_reader().strip() or None
                if callable(url_reader)
                else self.config.base_url
            )
            refusal = base_url_refusal(entered_url)
            if refusal is not None:
                url_reporter = getattr(dialog, "show_base_url_error", None)
                if callable(url_reporter):
                    url_reporter(refusal)
                    continue
                store_reporter = getattr(dialog, "show_store_error", None)
                if callable(store_reporter):
                    store_reporter(refusal)
                    continue
                return False
            token = dialog.token()
            existing_reader = getattr(dialog, "uses_existing_token", None)
            keep_existing = bool(callable(existing_reader) and existing_reader())
            if not token and not keep_existing:
                return False
            if token:
                if store_token is _REAL_STORE_TOKEN and credential_origin(entered_url) is None:
                    reporter = getattr(dialog, "show_store_error", None)
                    if not callable(reporter):
                        return False
                    reporter(strings.CREDENTIAL_NEEDS_SERVER_MESSAGE)
                    continue
                try:
                    call_with_origin(store_token, token, origin=entered_url)
                except (CredentialStoreUnavailable, ValueError):
                    reporter = getattr(dialog, "show_store_error", None)
                    if not callable(reporter):
                        return False
                    reporter(strings.CREDENTIAL_STORE_ERROR_MESSAGE)
                    continue
            self._setup_dismissed = False
            needs_apply = (
                entered_url != self.config.base_url
                or client_mode(self.config) != MODE_REMOTE
            )
            if needs_apply:
                self._apply_settings(
                    dataclasses.replace(
                        self.config, mode=MODE_REMOTE, base_url=entered_url
                    )
                )
                if self.config.base_url != entered_url:
                    return False
                return True
            self.status_view.refresh_credential_state()
            self._refresh_endpoint_state()
            if token:
                self._on_credential_changed(has_credential=self._has_service_credential())
            return True
        return False

    def open_connection_setup(self) -> bool:
        """Open the one-step Core pairing wizard from any onboarding entry point."""
        return self._run_pairing_dialog(initial_base_url=self.config.base_url)

    def ensure_credential(self) -> bool:
        """Run the pairing wizard when server address or device credential is missing.

        Returns True once both server address and credential are present; False if
        the user deferred setup for offline manuscript editing.
        """
        if self._is_service_ready():
            return True
        return self._run_pairing_dialog(initial_base_url=self.config.base_url)
