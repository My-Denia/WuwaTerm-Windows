"""Local-first workbench shell and online configuration flows.

The manuscript owns its file state and canonical actions. Navigation keeps the
existing page indices and keyboard shortcuts; endpoint metadata is local state,
not a claim that a service connection has been tested.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import os
from collections.abc import Callable

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import __version__, recent, strings
from ..recovery import default_recovery_path
from ..translation_memory import TmError, TranslationMemory, default_tm_path
from ..api import CAPABILITY_DICTIONARY_IDENTITY, ApiClient, DictionaryIdentityResult
from ..config import (
    ClientConfig,
    RecentEntry,
    sanitize_recent_entry,
    stored_file_is_replaceable,
    usable_base_url,
)
from ..credentials import (
    CredentialStoreUnavailable,
    call_with_origin,
    credential_origin,
    has_token,
    migrate_legacy_token,
    read_token,
    store_token,
)
_REAL_STORE_TOKEN = store_token
from ..errors import (
    ERROR_INSECURE_ENDPOINT,
    ERROR_NOT_CONFIGURED,
    ClientError,
    message_for,
)
from . import error_presentation
from .components import Banner, ElidedLabel, EmptyStateCard, EndpointChip, fit_to_workspace
from .first_run_dialog import FirstRunDialog
from .icons import icon
from .manuscript_view import ManuscriptView
from .settings_dialog import SettingsDialog
from .shortcut_sheet import ShortcutSheet
from .status_view import StatusView
from .terms_view import TermsView
from .token_dialog import TokenDialog
from .translate_view import TranslateView

# The navigation column is fixed: it is a landmark, and a landmark that
# resizes with the window stops being one. The content area takes the rest.
NAV_BAR_WIDTH = 60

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


class MainWindow(QMainWindow):
    def __init__(
        self, config: ClientConfig | None = None, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(strings.APP_TITLE)
        self.config = config if config is not None else ClientConfig.load()
        self.api_client = ApiClient.from_config(self.config)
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
            on_enter_token=self.enter_token,
        )
        self.terms_view = TermsView(
            self.api_client, self, on_enter_token=self.enter_token
        )
        self.status_view = StatusView(
            self.api_client, self, on_enter_token=self.enter_token
        )
        self.manuscript_view = ManuscriptView(
            self.api_client, self, recovery_path=default_recovery_path(),
            translation_memory=open_translation_memory(),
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
        nav_bar = self._build_navigation()

        # Above every area rather than inside one: what it says - no address,
        # or an address that was refused - is true of all three, and while it
        # is showing it is the only thing on screen worth acting on.
        self.global_banner = Banner(self)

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
        footer.setObjectName("workbenchToolbar")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(12, 2, 12, 2)
        footer_layout.setSpacing(6)
        self.endpoint_button = QPushButton(footer)
        self.endpoint_button.setObjectName("commandButton")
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
        self.shortcuts_button = QPushButton(strings.STATUS_BAR_SHORTCUTS, footer)
        self.shortcuts_button.setObjectName("commandButton")
        self.shortcuts_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.shortcuts_button.setToolTip(strings.MENU_SHORTCUTS)
        self.shortcuts_button.clicked.connect(self.show_shortcuts)
        self.diagnostics_button = QPushButton(strings.WORKBENCH_DIAGNOSTICS, footer)
        self.diagnostics_button.setObjectName("commandButton")
        self.diagnostics_button.clicked.connect(lambda: self.show_page(PAGE_STATUS))
        footer_layout.addWidget(self.endpoint_button)
        footer_layout.addWidget(self.dictionary_label, 1)
        footer_layout.addWidget(self.document_stats_label, 3)
        footer_layout.addWidget(self.scroll_sync_button)
        footer_layout.addWidget(self.shortcuts_button)
        footer_layout.addWidget(self.diagnostics_button)
        content_layout.addWidget(footer)
        self._meta = None
        self._closed = False
        self._auto_meta_requested = False
        self._credential_changed_for_active_origin = False
        self._setup_dismissed = False
        self._open_pairing_after_settings = False
        # The live dictionary identity (``GET /v1/dictionary``) and the refresh
        # that fetches it. Generation-guarded like every other answer in this
        # window: a reply for the previous address must never describe this one.
        self._dictionary_task: asyncio.Task | None = None
        self._dictionary_generation = 0
        self._shortcut_sheet: ShortcutSheet | None = None

        central = QWidget(self)
        central_layout = QHBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)
        central_layout.addWidget(nav_bar)
        central_layout.addWidget(content, 1)
        self.setCentralWidget(central)

        self._build_menu()
        self._build_shortcuts()
        self._connect_translate_bridge()
        lookup_signal = getattr(self.manuscript_view, "lookup_requested", None)
        if lookup_signal is not None:
            lookup_signal.connect(self._on_lookup_requested)
        self.manuscript_view.documentChanged.connect(self._update_window_title)
        self.manuscript_view.documentLeaving.connect(self._remember_position)
        self.manuscript_view.documentSaved.connect(self._remember_position)
        self.manuscript_view.documentOpened.connect(self._on_document_opened)
        # Only the debounced signal: documentChanged fires on every keystroke.
        self.manuscript_view.workbenchStatusChanged.connect(self._refresh_status_bar)
        self.manuscript_view.serviceMetaRefreshRequested.connect(self._on_service_meta_refresh_requested)
        self.manuscript_view.capabilitiesChanged.connect(self._on_capabilities_broadcast)
        self.manuscript_view.connect_requested.connect(self.open_connection_setup)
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
        self._schedule_initial_meta_refresh()

    # -- construction ------------------------------------------------------

    def _build_navigation(self) -> QFrame:
        """A narrow activity rail; service status stays in diagnostics."""
        nav_bar = QFrame(self)
        nav_bar.setObjectName("navBar")
        nav_bar.setFixedWidth(NAV_BAR_WIDTH)
        layout = QVBoxLayout(nav_bar)
        layout.setContentsMargins(5, 12, 5, 8)
        layout.setSpacing(4)
        for page, label, name in (
            (PAGE_MANUSCRIPT, strings.NAV_ITEM_MANUSCRIPT, "file-text"),
            (PAGE_TERMS, strings.NAV_ITEM_TERMS, "book-open"),
            (PAGE_TRANSLATE, strings.NAV_ITEM_TRANSLATE, "languages"),
        ):
            button = QPushButton(nav_bar)
            button.setObjectName("activityItem")
            button.setCheckable(True)
            button.setIcon(icon(name))
            button.setIconSize(QSize(22, 22))
            button.setFixedSize(50, 46)
            button.setToolTip(label)
            button.setAccessibleName(label)
            button.clicked.connect(lambda _checked=False, target=page: self.show_page(target))
            layout.addWidget(button)
            self._nav_by_page[page] = button
            self.nav_buttons.append(button)
        layout.addStretch(1)
        settings = QPushButton(nav_bar)
        settings.setObjectName("activityItem")
        settings.setIcon(icon("settings"))
        settings.setIconSize(QSize(22, 22))
        settings.setFixedSize(50, 46)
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
        add(file_menu, strings.MANUSCRIPT_EXPORT_REPORT, None, view.export_report)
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
        focus_shortcut = QShortcut(QKeySequence("Ctrl+K"), self)
        focus_shortcut.activated.connect(self.focus_current_input)
        self._shortcuts.append(focus_shortcut)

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

    def _has_service_credential(self) -> bool:
        if not self.api_client.is_configured:
            return False
        if self.status_view.credential_status_value.text() == strings.SETTINGS_TOKEN_STATUS_UNKNOWN:
            return False
        try:
            return bool(call_with_origin(has_token, origin=self.config.base_url))
        except CredentialStoreUnavailable:
            return False

    def _schedule_initial_meta_refresh(self) -> None:
        if self._auto_meta_requested or self._meta is not None:
            return
        if self.stack.currentIndex() != PAGE_MANUSCRIPT:
            return
        if not self._has_service_credential():
            return
        self._schedule_silent_meta_refresh()

    def _schedule_silent_meta_refresh(self) -> None:
        if self._closed or not self._has_service_credential():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            QTimer.singleShot(0, self._trigger_silent_meta_refresh)
        else:
            loop.call_soon(self._trigger_silent_meta_refresh)

    def _trigger_silent_meta_refresh(self) -> None:
        if self._closed or not self._has_service_credential():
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
        if self._closed or not self.api_client.is_configured:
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
        if client.current_origin != origin:
            # The address changed while the request was in flight; the reply
            # describes the previous service.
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
        # GET /v1/meta succeeds.
        if self._has_service_credential():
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

    def _dictionary_facts(self) -> tuple[str, str]:
        """The dictionary this window last heard of: the service's own metadata
        (diagnostics) first, else the basis of the last term review."""
        if self._meta is not None:
            commit, schema, count = self._meta.source_commit, self._meta.schema_version, self._meta.term_count
        else:
            dictionary = self.manuscript_view.status_summary().get("dictionary") if hasattr(
                self, "manuscript_view") else None
            if not dictionary:
                return strings.STATUS_BAR_DICTIONARY_UNKNOWN, strings.STATUS_BAR_DICTIONARY_UNKNOWN_TOOLTIP
            commit, schema, count = (dictionary.get("source_commit"), dictionary.get("schema_version"),
                                     dictionary.get("term_count"))
        unknown = strings.STATUS_UNKNOWN_VALUE
        short = (commit or unknown)[:12]
        return (strings.STATUS_BAR_DICTIONARY.format(version=short),
                strings.STATUS_BAR_DICTIONARY_TOOLTIP.format(commit=commit or unknown, schema=schema or unknown,
                                                             count=unknown if count is None else count))

    def _refresh_status_bar(self) -> None:
        """Restate the status bar from the views; it never asks the service."""
        if not hasattr(self, "dictionary_label"):
            return
        text, tooltip = self._dictionary_facts()
        self.dictionary_label.set_full_text(text, tooltip)
        on_manuscript = self.stack.currentIndex() == PAGE_MANUSCRIPT
        self.document_stats_label.setVisible(on_manuscript)
        self.scroll_sync_button.setVisible(on_manuscript)
        if not on_manuscript:
            return
        summary = self.manuscript_view.status_summary()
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
        for page, button in self._nav_by_page.items():
            button.setChecked(page == index)
        self._refresh_status_bar()
        self._refresh_setup_card()
        # The footer and each online page already state an unconfigured
        # service; preserve the banner space for actual refusals or errors.
        standing_notice = self.global_banner.message_text == strings.GLOBAL_BANNER_NOT_CONFIGURED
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

    def _on_lookup_requested(self, query: str) -> None:
        self.show_page(PAGE_TERMS)
        self.terms_view.query_edit.setText(query)
        self.terms_view.query_edit.setFocus()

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
        """Restate the address everywhere it is claimed, from one reading.

        The chip, the global banner and the checklist are three views of a
        single fact. Refreshing them together is what keeps them from
        disagreeing - a window that says "not configured" in one corner and
        shows an address in another is worse than one that says nothing.
        """
        self._refresh_endpoint_chip()
        self._refresh_global_banner()
        self._refresh_setup_card()

    def _refresh_endpoint_chip(self) -> None:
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
        # The chip is short by necessity; the full sentence is what a screen
        # reader gets, so the state is not only available to someone who can
        # read an elided address.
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

    def _refresh_global_banner(self) -> None:
        """Show the standing "nothing will be sent" notice, or take it down.

        Not closable: it does not report an event that has passed, it reports
        the condition the client is in, and dismissing it would leave a
        window that sends nothing and does not say so.
        """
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
        return self.config.base_url is not None and self._has_service_credential()

    def _on_endpoint_button_clicked(self) -> None:
        if not self._is_service_ready():
            self.open_connection_setup()
            return
        self._on_settings_clicked()

    def _dismiss_setup_card(self) -> None:
        self._setup_dismissed = True
        self.setup_card.setVisible(False)

    def _refresh_setup_card(self) -> None:
        has_base_url = self.config.base_url is not None
        has_credential = self._has_service_credential()
        ready = has_base_url and has_credential
        self.manuscript_view.set_connection_ready(ready)
        if ready:
            self._setup_dismissed = False
            self.setup_card.setVisible(False)
            return
        # Show the inline pairing card only on pages that depend on Core online
        # services; the local manuscript workbench stays unobstructed.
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
        presentation = error_presentation.presentation_for(exc.code)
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
        self.manuscript_view.cancel_background_work(clear_recovery_draft=True)
        self.translate_view.knowledge_panel.cancel_background_work()
        self.terms_view.knowledge_panel.cancel_background_work()
        super().closeEvent(event)

    # -- settings ----------------------------------------------------------

    def _on_settings_clicked(self) -> None:
        had_credential = self._has_service_credential()
        token_before = self._current_service_token()
        self._credential_changed_for_active_origin = False
        self._open_pairing_after_settings = False
        dialog = self._new_settings_dialog()
        has_credential_signal = getattr(dialog, "credentialChanged", None) is not None
        applied_address_change = False
        if dialog.exec() == QDialog.DialogCode.Accepted:
            previous_base_url = self.config.base_url
            self._apply_settings(dialog.result_config())
            applied_address_change = self.config.base_url != previous_base_url
        # Whether or not the dialog was accepted: entering, changing or
        # forgetting a token inside it writes to the credential store
        # immediately, and Cancel does not undo that.
        self.status_view.refresh_credential_state()
        self._refresh_endpoint_chip()
        self._refresh_setup_card()
        if not applied_address_change and not self._credential_changed_for_active_origin:
            has_credential_now = self._has_service_credential()
            token_after = self._current_service_token()
            token_changed = (
                (token_before != token_after)
                or (
                    not has_credential_signal
                    and bool(getattr(dialog, "credential_modified", False))
                )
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
        """Hand the dialog the address check, so it can refuse before closing.

        This is the whole of the control-flow change behind the inlined
        refusal: the check used to run after `exec()` returned, by which time
        the dialog - and the field the owner would have to correct - was
        already gone.
        """
        if _accepts_validator(SettingsDialog):
            dialog = SettingsDialog(self.config, self, validator=base_url_refusal)
        else:
            dialog = SettingsDialog(self.config, self)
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
        return dialog

    def _apply_settings(self, new_config: ClientConfig) -> None:
        """Adopt an accepted settings change, or refuse it whole.

        The address goes to the live transport FIRST, because it is the only
        part the client can refuse: an address that would carry the device
        token in the clear is rejected there. Adopting such a configuration -
        or writing it to disk, where it would come back at the next launch -
        would leave settings that do not describe the running client, so the
        refusal keeps the previous address in effect and says why.

        Zero half-application is the invariant, and the ordering is what
        enforces it: on the refusal path `self.config`, the timeouts, the
        in-flight requests and the file on disk are all still untouched,
        because every one of them is written after the raising call.
        """
        previous_base_url = self.config.base_url
        if new_config.base_url != previous_base_url:
            try:
                self.api_client.update_base_url(new_config.base_url)
            except ClientError as exc:
                self._show_refusal(exc)
                return
        self.config = new_config
        # Timeouts too, or the saved settings and the running client
        # disagree until the next launch.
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
        # ...and the address on screen, which is the whole point of showing
        # it: a client that has just been configured must stop saying it is
        # not. This also takes down any refusal banner the last attempt left.
        self._refresh_endpoint_state()
        if address_changed:
            # Three areas going empty at once reads as data loss unless
            # something says it was deliberate. Informational, and closable:
            # it reports something that has already finished happening.
            self.global_banner.show_message(
                strings.ENDPOINT_CHANGED_BANNER,
                error_presentation.SEVERITY_INFO,
            )
            self.endpoint_chip.flash()
        try:
            self.config.save()
        except OSError:
            # The settings still take effect for this session; what the
            # owner must not be left believing is that they were kept. It
            # replaces the address-changed notice above because it is the
            # more consequential of the two, and the banner holds one
            # message at a time by design.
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
        if _accepts_kwarg(FirstRunDialog, "initial_base_url"):
            kwargs["initial_base_url"] = initial_base_url
        if _accepts_kwarg(FirstRunDialog, "validator"):
            kwargs["validator"] = base_url_refusal
        return FirstRunDialog(self, **kwargs)

    def _run_pairing_dialog(self, *, initial_base_url: str | None) -> bool:
        dialog = self._build_pairing_dialog(initial_base_url)
        while dialog.exec() == QDialog.DialogCode.Accepted:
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
                # The dialog refuses an empty token before it accepts, so
                # this is a dialog that is not behaving like one; retrying it
                # would spin rather than get anywhere.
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
            address_changed = entered_url != self.config.base_url
            if address_changed:
                self._apply_settings(dataclasses.replace(self.config, base_url=entered_url))
                if self.config.base_url != entered_url:
                    return False
                self._refresh_endpoint_state()
                return True
            self.status_view.refresh_credential_state()
            self._refresh_endpoint_state()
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
