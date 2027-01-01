"""Local-first workbench shell and online configuration flows.

The manuscript owns its file state and canonical actions. Navigation and
numbered shortcuts follow the same page order.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QEvent, QSize, Qt, QTimer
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
from ..api import ApiClient as ApiClient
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
from ..errors import ERROR_INSECURE_ENDPOINT, ERROR_NOT_CONFIGURED, ClientError, message_for
from ..managed_client import ManagedClient, ManagedDictionary
from ..recovery import default_recovery_path
from ..services.dictionary_bootstrap import (
    STATE_ADOPTING,
    STATE_BUILDING_KNOWLEDGE,
    STATE_BUILDING_TERMS,
    STATE_DOWNLOADING,
    STATE_ERROR,
    BootstrapProgress,
    DictionaryImportError,
)
from ..translation_memory import TmError, TranslationMemory, default_tm_path
from . import error_presentation
from .components import (
    Banner,
    BootstrapBridge,
    ElidedLabel,
    EmptyStateCard,
    EndpointChip,
    fit_to_workspace,
    make_button,
)
from .core_settings import core_serving, fallback_notice
from .first_run_dialog import FirstRunDialog, describe_dictionary_snapshot
from .icons import icon
from .manuscript_view import ManuscriptView
from .settings_dialog import SettingsDialog
from .shortcut_sheet import ShortcutSheet
from .status_view import StatusView
from .terms_view import ManuscriptLookupContext, TermsView, pair_for_direction
from .token_dialog import TokenDialog

_REAL_STORE_TOKEN = store_token

WINDOW_PREFERRED_MINIMUM = (960, 640)
WINDOW_DEFAULT_SIZE = (1440, 900)
WINDOW_ABSOLUTE_MINIMUM = (640, 380)

PAGE_TRANSLATE = 0
PAGE_TERMS = 1
PAGE_STATUS = 2


def open_translation_memory() -> TranslationMemory | None:
    """Open local confirmed-translation memory, or return None on I/O or TM error."""
    try:
        return TranslationMemory(default_tm_path())
    except (TmError, OSError):
        return None


def endpoint_status_text(base_url: str | None) -> str:
    """One-sentence accessible description of the configured server endpoint."""
    if base_url is None:
        return strings.ENDPOINT_NOT_CONFIGURED
    return strings.ENDPOINT_CONFIGURED.format(base_url=base_url)


def base_url_refusal(base_url: str | None) -> str | None:
    """Pre-flight refusal reason matching ``ApiClient``'s ``usable_base_url`` check."""
    if base_url is None or not str(base_url).strip():
        return message_for(ERROR_NOT_CONFIGURED)
    if not usable_base_url(base_url):
        return message_for(ERROR_INSECURE_ENDPOINT)
    return None


def _report_pairing_error(dialog: QDialog, method_name: str, message: str) -> bool:
    reporter = getattr(dialog, method_name, None)
    if callable(reporter):
        reporter(message)
        return True
    return False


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
        self._bootstrap_bridge = BootstrapBridge(self)
        self._bootstrap_bridge.progressReceived.connect(self._on_dictionary_progress)
        self.dictionary_bootstrap.add_progress_listener(self._bootstrap_bridge.progressReceived.emit)
        self._bootstrap_listener_attached = True
        self._last_model_revision: int | None = None
        initial_snap = self.dictionary_bootstrap.snapshot()
        self._last_dictionary_revision: str | None = initial_snap.revision
        self._last_dictionary_knowledge_ready: bool = initial_snap.knowledge_ready
        self.api_client = starting_client or create_api_client(
            self.config, bootstrap=self.dictionary_bootstrap
        )
        self._migrate_legacy_token(self.api_client.current_origin)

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
            self.api_client,
            self,
            recovery_path=default_recovery_path(),
            translation_memory=open_translation_memory(),
            on_open_settings=self._open_llm_settings,
            on_enter_token=self.enter_token,
            on_send_user_memory_toggled=self._on_workbench_memory_toggled,
        )
        self.manuscript_view.set_send_user_memory_references(self.config.send_user_memory_references)

        self.stack = QStackedWidget(self)
        self.stack.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        for view in (self.manuscript_view, self.terms_view, self.status_view):
            self.stack.addWidget(view)

        self.nav_buttons: list[QPushButton] = []
        self._nav_by_page: dict[int, QPushButton] = {}
        self.menuBar().setCornerWidget(self._build_navigation())

        self.global_banner = Banner(self)
        self._dismissed_dictionary_notices: set[tuple[str, bool]] = set()
        self.global_banner.dismissed.connect(self._dismiss_dictionary_notice)
        self.setup_card = EmptyStateCard(self)

        content = QWidget(self)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        content_layout.addWidget(self.global_banner)
        content_layout.addWidget(self.setup_card)
        content_layout.addWidget(self.stack, 1)
        content_layout.addWidget(self._build_footer(content))

        self._meta = None
        self._closed = False
        self._config_timer = QTimer(self)
        self._config_timer.setSingleShot(True)
        self._config_timer.timeout.connect(self._flush_preferences)
        QApplication.instance().applicationStateChanged.connect(self._on_application_state_changed)
        self._auto_meta_requested = False
        self._credential_changed_for_active_origin = False
        self._llm_credential_changed = False
        self._setup_dismissed = False
        self._open_pairing_after_settings = False
        self._dictionary_task: asyncio.Task | None = None
        self._dictionary_generation = 0
        self._shortcut_sheet: ShortcutSheet | None = None

        self.setCentralWidget(content)
        self._build_menu()
        self._build_shortcuts()
        self._connect_view_signals()
        self._update_window_title()

        self.show_page(PAGE_TRANSLATE)
        self._refresh_endpoint_state()
        self._fit_to_workspace()
        if starting_client is None:
            self._start_managed_client()
        self._schedule_initial_meta_refresh()

    @staticmethod
    def _migrate_legacy_token(origin: str | None) -> None:
        if origin is not None:
            with contextlib.suppress(CredentialStoreUnavailable):
                migrate_legacy_token(origin)

    def _build_footer(self, parent: QWidget) -> QFrame:
        footer = QFrame(parent)
        footer.setObjectName("workspaceStatus")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(12, 2, 12, 2)
        footer_layout.setSpacing(6)

        self.mode_switch_button = make_button(
            "", footer, object_name="commandButton", focus_policy=Qt.FocusPolicy.TabFocus
        )
        self.mode_switch_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.mode_menu = QMenu(self)
        self._mode_action_group = QActionGroup(self)
        self._mode_action_group.setExclusive(True)
        self.action_switch_direct = self._add_action(
            self.mode_menu, strings.WORKBENCH_MODE_MENU_DIRECT, lambda: self.switch_mode(MODE_DIRECT), checkable=True
        )
        self.action_switch_remote = self._add_action(
            self.mode_menu, strings.WORKBENCH_MODE_MENU_REMOTE, lambda: self.switch_mode(MODE_REMOTE), checkable=True
        )
        self._mode_action_group.addAction(self.action_switch_direct)
        self._mode_action_group.addAction(self.action_switch_remote)
        self.mode_menu.addSeparator()
        self.action_open_mode_setup = self._add_action(
            self.mode_menu, strings.WORKBENCH_MODE_MENU_SETUP, self.open_connection_setup
        )
        self.mode_switch_button.setMenu(self.mode_menu)

        self.endpoint_button = make_button(
            "", footer, object_name="commandButton", clicked=self._on_endpoint_button_clicked
        )
        self.endpoint_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.dictionary_label = ElidedLabel(footer)
        self.dictionary_label.setObjectName("secondaryText")
        self.dictionary_label.setMinimumWidth(48)
        self.document_stats_label = ElidedLabel(footer)
        self.document_stats_label.setObjectName("secondaryText")
        self.document_stats_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.scroll_sync_button = make_button(
            "",
            footer,
            object_name="commandButton",
            checkable=True,
            tooltip=strings.STATUS_BAR_SCROLL_SYNC_TOOLTIP,
            focus_policy=Qt.FocusPolicy.TabFocus,
        )
        self.scroll_sync_button.setAccessibleName(strings.STATUS_BAR_SCROLL_SYNC)

        footer_layout.addWidget(self.mode_switch_button)
        footer_layout.addWidget(self.endpoint_button)
        footer_layout.addWidget(self.manuscript_view.feedback, 3)
        footer_layout.addWidget(self.dictionary_label, 1)
        footer_layout.addWidget(self.document_stats_label, 3)
        footer_layout.addWidget(self.scroll_sync_button)
        footer_layout.addStretch(0)
        return footer

    def _connect_view_signals(self) -> None:
        self.terms_view.translate_requested.connect(self._on_translate_requested)
        self.terms_view.official_matches_updated.connect(self.manuscript_view.set_lookup_official_matches)
        self.terms_view.personal_term_requested.connect(self._on_terms_personal_term_requested)
        self.terms_view.candidate_pair_selected.connect(self._on_terms_candidate_pair_selected)
        self.terms_view.manuscript_return_requested.connect(self._on_terms_manuscript_return)
        for attr, slot in (
            ("lookup_requested", self._on_lookup_requested),
            ("manuscript_lookup_requested", self._on_manuscript_lookup_requested),
        ):
            if (sig := getattr(self.manuscript_view, attr, None)) is not None:
                sig.connect(slot)
        self.manuscript_view.documentChanged.connect(self._update_window_title)
        self.manuscript_view.documentChanged.connect(self._on_manuscript_document_changed)
        self.manuscript_view.documentLeaving.connect(self._on_manuscript_document_leaving)
        self.manuscript_view.documentSaved.connect(self._remember_position)
        self.manuscript_view.documentOpened.connect(self._on_document_opened)
        self.manuscript_view.workbenchStatusChanged.connect(self._refresh_status_bar)
        self.manuscript_view.serviceMetaRefreshRequested.connect(self._on_service_meta_refresh_requested)
        self.manuscript_view.capabilitiesChanged.connect(self.terms_view.set_capabilities)
        self.manuscript_view.connect_requested.connect(self._on_endpoint_button_clicked)
        self.status_view.metaChanged.connect(self._on_meta_changed)
        sync = self.manuscript_view.scroll_sync
        self.scroll_sync_button.setChecked(sync.is_enabled())
        self.scroll_sync_button.toggled.connect(sync.set_enabled)
        sync.toggled.connect(self._on_scroll_sync_toggled)
        self._on_scroll_sync_toggled(sync.is_enabled())

    def _start_managed_client(self) -> None:
        if isinstance(self.api_client, ManagedClient):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return
            self._track_closing_task(self.api_client.start_background())

    # -- construction ------------------------------------------------------

    def _build_navigation(self) -> QFrame:
        nav_bar = QFrame(self)
        nav_bar.setObjectName("navBar")
        layout = QHBoxLayout(nav_bar)
        layout.setContentsMargins(0, 2, 8, 2)
        layout.setSpacing(4)
        for page, label, name in (
            (PAGE_TRANSLATE, strings.NAV_ITEM_TRANSLATE, "languages"),
            (PAGE_TERMS, strings.NAV_ITEM_TERMS, "book-open"),
            (PAGE_STATUS, strings.NAV_ITEM_STATUS, "waves-horizontal"),
        ):
            button = make_button(
                label,
                nav_bar,
                object_name="activityItem",
                checkable=True,
                tooltip=label,
                clicked=lambda _checked=False, target=page: self.show_page(target),
            )
            button.setIcon(icon(name))
            button.setIconSize(QSize(16, 16))
            button.setAccessibleName(label)
            layout.addWidget(button)
            self._nav_by_page[page] = button
            self.nav_buttons.append(button)
        settings = make_button(
            "",
            nav_bar,
            object_name="activityItem",
            tooltip=strings.SETTINGS_TITLE,
            clicked=self._on_settings_clicked,
        )
        settings.setIcon(icon("settings"))
        settings.setIconSize(QSize(17, 17))
        settings.setAccessibleName(strings.SETTINGS_TITLE)
        layout.addWidget(settings)
        self.settings_button = settings
        self.endpoint_chip = EndpointChip(nav_bar)
        self.endpoint_chip.hide()
        return nav_bar

    def _add_action(
        self,
        menu: QMenu,
        text: str,
        handler: Callable[[], object],
        *,
        shortcut: str | None = None,
        checkable: bool = False,
        manuscript: bool = False,
    ) -> QAction:
        action = QAction(text, self)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        if checkable:
            action.setCheckable(True)
        if manuscript:
            action.triggered.connect(lambda _checked=False, cb=handler: self._run_manuscript_action(cb))
        else:
            action.triggered.connect(lambda _checked=False, cb=handler: cb())
        menu.addAction(action)
        return action

    def _build_menu(self) -> None:
        file_menu = self.menuBar().addMenu(strings.MENU_FILE)
        view = self.manuscript_view

        for text, shortcut, handler in (
            (strings.MANUSCRIPT_NEW, "Ctrl+N", view.new_document),
            (strings.MANUSCRIPT_OPEN, "Ctrl+O", view.open_document),
            (strings.MANUSCRIPT_SAVE, "Ctrl+S", view.save_document),
            (strings.MANUSCRIPT_SAVE_AS, "Ctrl+Shift+S", lambda: view.save_document(save_as=True)),
            (strings.MANUSCRIPT_EXPORT_PROSE, None, view.export_prose),
            (strings.MANUSCRIPT_EXPORT_REPORT, None, view.export_report),
            (strings.MANUSCRIPT_EXPORT_STRUCTURED, None, view.export_structured),
            (strings.MANUSCRIPT_EXPORT_PROOFSHEET, None, view.export_proofsheet),
            (strings.STRUCTURED_COLUMNS, None, view.choose_structured_columns),
        ):
            self._add_action(file_menu, text, handler, shortcut=shortcut, manuscript=True)
        file_menu.addSeparator()
        self._add_action(file_menu, strings.MANUSCRIPT_NEW_FROM_CLIPBOARD, view.new_from_clipboard, manuscript=True)
        self.recent_menu = file_menu.addMenu(strings.RECENT_MENU)
        self.recent_menu.setToolTipsVisible(True)
        self.recent_menu.aboutToShow.connect(self._rebuild_recent_menu)

        edit_menu = self.menuBar().addMenu(strings.MENU_EDIT)
        self._add_action(edit_menu, strings.EDIT_PASTE_SOURCE, lambda: view.paste_as("source"), manuscript=True)
        self._add_action(edit_menu, strings.EDIT_PASTE_TARGET, lambda: view.paste_as("target"), manuscript=True)
        self._add_action(edit_menu, strings.EDIT_COPY_TARGET, self._copy_current_translation, shortcut="Ctrl+Shift+C")
        edit_menu.addSeparator()
        self._add_action(edit_menu, strings.TERMBASE_MENU, view.show_termbase_dialog, manuscript=True)
        self._add_action(edit_menu, strings.TM_MENU, view.show_tm_dialog, shortcut="Ctrl+M", manuscript=True)

        file_menu.addSeparator()
        self.connect_action = self._add_action(file_menu, strings.MENU_CONNECT_SERVER, self.open_connection_setup)
        self._add_action(file_menu, strings.SETTINGS_MENU_LABEL, self._on_settings_clicked)
        self.status_action = self._add_action(
            file_menu, strings.WORKBENCH_DIAGNOSTICS, lambda: self.show_page(PAGE_STATUS)
        )
        self._add_action(file_menu, strings.MENU_QUIT, self.close)

        help_menu = self.menuBar().addMenu(strings.MENU_HELP)
        self.shortcuts_action = self._add_action(help_menu, strings.MENU_SHORTCUTS, self.show_shortcuts, shortcut="F1")
        self._add_action(help_menu, strings.MENU_ABOUT, self._on_about_clicked)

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
                lambda _checked=False, path=entry.path: self._run_manuscript_action(lambda: self._open_recent(path))
            )
            menu.addAction(action)
        menu.addSeparator()
        remove = menu.addAction(strings.RECENT_REMOVE_MISSING)
        remove.setEnabled(any_missing)
        remove.triggered.connect(self._remove_missing_recent)
        menu.addAction(strings.RECENT_CLEAR).triggered.connect(self._clear_recent)

    def _open_recent(self, path: str) -> None:
        if not recent.file_exists(path):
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
        if entries != self.config.recent:
            self.config = dataclasses.replace(self.config, recent=entries)
            self._flush_preferences()

    def _flush_preferences(self) -> None:
        self._config_timer.stop()
        if stored_file_is_replaceable():
            with contextlib.suppress(OSError):
                self.config.save()

    def _save_config_with_banner(self) -> None:
        try:
            self.config.save()
            self._config_timer.stop()
        except OSError:
            self.global_banner.show_message(strings.SETTINGS_NOT_SAVED_MESSAGE, error_presentation.SEVERITY_WARN)

    def _remember_position(self, *, leaving=False) -> None:
        path = self.manuscript_view.document_path
        if path is not None:
            self._store_recent(os.path.abspath(path), self.manuscript_view.work_position(), leaving=leaving)

    def _store_recent(self, path: str, position: dict | None, *, leaving=False) -> None:
        previous = recent.find(self.config.recent, path)
        merged = dataclasses.asdict(previous) if previous is not None else {}
        for key, value in (position or {}).items():
            if key != "panel_width" or value is not None:
                merged[key] = value
        merged["path"] = path
        if previous is None or position is None:
            merged["opened_at"] = recent.utc_now()
        entry = sanitize_recent_entry(merged)
        if entry is None or (position is not None and entry == previous):
            return
        entries = recent.upsert(self.config.recent, entry)
        if leaving or (position is not None and previous is not None):
            self.config = dataclasses.replace(self.config, recent=entries)
            self._config_timer.start(0)
        else:
            self._set_recent(entries)

    def _on_document_opened(self, name: str) -> None:
        path = os.path.abspath(name)
        previous = recent.find(self.config.recent, path)
        if previous is not None:
            self.manuscript_view.restore_work_position(dataclasses.asdict(previous))
        self._store_recent(path, None)

    def _copy_current_translation(self) -> None:
        if self.stack.currentWidget() is self.manuscript_view and self.manuscript_view._input_ready():
            self.manuscript_view.copy_target()

    def _run_manuscript_action(self, handler: Callable[[], object]) -> None:
        if not self.manuscript_view._input_ready():
            if self.stack.currentIndex() != PAGE_TRANSLATE:
                self._show_global_banner(strings.MANUSCRIPT_FINISH_INPUT, error_presentation.SEVERITY_WARN)
            return
        self.show_page(PAGE_TRANSLATE)
        handler()

    def _build_shortcuts(self) -> None:
        self._shortcuts: list[QShortcut] = []
        bindings: list[tuple[str, Callable[[], object]]] = [
            (f"Ctrl+{page + 1}", lambda target=page: self.show_page(target)) for page in self._nav_by_page
        ]
        bindings.extend((seq, lambda step=delta: self._zoom(step)) for seq, delta in (("Ctrl+=", 10), ("Ctrl+-", -10), ("Ctrl+0", 0)))
        bindings.append(("Ctrl+K", self.focus_current_input))
        for sequence, callback in bindings:
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)

    def _zoom(self, step: int) -> None:
        zoom = min(150, max(90, self.config.zoom_percent + step)) if step else 100
        if zoom == self.config.zoom_percent:
            return
        self.config = dataclasses.replace(self.config, zoom_percent=zoom)
        theme.apply_theme(QApplication.instance(), self.config.appearance, zoom=zoom)
        self._config_timer.start(300)

    # -- status bar and shortcut sheet ------------------------------------

    def show_shortcuts(self) -> None:
        if self._shortcut_sheet is None:
            self._shortcut_sheet = ShortcutSheet(self)
        self._shortcut_sheet.show()
        self._shortcut_sheet.raise_()
        self._shortcut_sheet.activateWindow()
        self._shortcut_sheet.table.setFocus()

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
        if (
            not self._auto_meta_requested
            and self._meta is None
            and self.stack.currentIndex() == PAGE_TRANSLATE
            and self._can_fetch_meta()
        ):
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
            with contextlib.suppress(CredentialStoreUnavailable):
                return read_llm_api_key(origin=llm_url)
            return None
        if not self.api_client.is_configured:
            return None
        with contextlib.suppress(CredentialStoreUnavailable):
            return call_with_origin(read_token, origin=self.config.base_url)
        return None

    def _invalidate_meta_state(self, *, cancel_identity: bool = True) -> None:
        self._auto_meta_requested = False
        self._meta = None
        if cancel_identity:
            self._cancel_dictionary_identity_refresh()
        self.status_view.clear_stale_meta()

    def _on_meta_changed(self, meta) -> None:
        self._meta = meta
        self.manuscript_view.set_service_meta(meta)
        self._refresh_status_bar()
        if meta is None:
            self._cancel_dictionary_identity_refresh()
            return
        self._schedule_dictionary_identity_refresh()

    # -- the live dictionary's own identity ---------------------------------

    def _schedule_dictionary_identity_refresh(self) -> None:
        if self._closed or not self.api_client.is_configured or self.dictionary_bootstrap.disconnected:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._dictionary_task is not None and not self._dictionary_task.done():
            self._cancel_dictionary_identity_refresh()
        self._dictionary_generation += 1
        self._dictionary_task = asyncio.ensure_future(
            self._refresh_dictionary_identity(self._dictionary_generation)
        )

    def _cancel_dictionary_identity_refresh(self) -> None:
        self._dictionary_generation += 1
        task, self._dictionary_task = self._dictionary_task, None
        if task is not None and not task.done():
            task.cancel()

    async def _refresh_dictionary_identity(self, generation: int) -> None:
        client = self.api_client
        origin = client.current_origin
        await self.manuscript_view.provenance.refresh_live_dictionary_identity(
            client,
            on_capabilities=self.manuscript_view.set_capabilities,
            current=lambda: (
                not self._closed
                and self._dictionary_generation == generation
                and self.api_client is client
                and client.current_origin == origin
            ),
        )

    def _on_service_meta_refresh_requested(self) -> None:
        if self._can_fetch_meta():
            self._schedule_silent_meta_refresh()

    def _on_credential_changed(self, *, has_credential: bool) -> None:
        self._invalidate_meta_state()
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
            strings.STATUS_BAR_SCROLL_SYNC_ON if enabled else strings.STATUS_BAR_SCROLL_SYNC_OFF
        )

    def _dictionary_facts(self, summary: dict | None = None) -> tuple[str, str]:
        if self.config.is_direct_mode:
            snap = self.dictionary_bootstrap.snapshot()
            ready_word = strings.STATUS_BAR_LOCAL_DICT_READY_WORD
            unready_word = strings.STATUS_BAR_LOCAL_DICT_UNREADY_WORD
            tooltip = strings.STATUS_BAR_LOCAL_DICT_TOOLTIP.format(
                game_version=snap.source_game_version or strings.STATUS_UNKNOWN_VALUE,
                terms_status=ready_word if snap.terms_ready else unready_word,
                knowledge_status=ready_word if snap.knowledge_ready else unready_word,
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
        if not hasattr(self, "dictionary_label"):
            return
        on_manuscript = self.stack.currentIndex() == PAGE_TRANSLATE
        summary = self.manuscript_view.status_summary() if on_manuscript else None
        text, tooltip = self._dictionary_facts(summary)
        self.dictionary_label.set_full_text(text, tooltip)
        self.dictionary_label.setVisible(
            not self.config.is_direct_mode or self.dictionary_bootstrap.snapshot().terms_ready
        )
        for widget in (self.manuscript_view.feedback, self.document_stats_label, self.scroll_sync_button):
            widget.setVisible(on_manuscript)
        if not on_manuscript or summary is None:
            return
        parts = [
            strings.STATUS_BAR_CHARS.format(
                source=f"{summary['source_chars']:,}", target=f"{summary['target_chars']:,}"
            )
        ]
        segments = summary["segments"]
        if summary["current_segment"] is not None and segments:
            parts.append(strings.STATUS_BAR_SEGMENT_AT.format(current=summary["current_segment"], count=segments))
        else:
            parts.append(strings.STATUS_BAR_SEGMENTS.format(count=segments))
        self.document_stats_label.set_full_text(" · ".join(parts))

    # -- navigation --------------------------------------------------------

    def show_page(self, index: int) -> None:
        if not 0 <= index < self.stack.count():
            return
        self.stack.setCurrentIndex(index)
        self._resume_shared_update()
        for page, button in self._nav_by_page.items():
            button.setChecked(page == index)
        self._refresh_status_bar()
        self._refresh_setup_card()
        standing_notice = self.global_banner.message_text in (
            strings.GLOBAL_BANNER_NOT_CONFIGURED,
            strings.GLOBAL_BANNER_DIRECT_NOT_READY,
        )
        self.global_banner.setVisible(self.global_banner.is_showing() and not standing_notice)

    def _fit_to_workspace(self) -> None:
        fit_to_workspace(
            self, WINDOW_PREFERRED_MINIMUM, WINDOW_DEFAULT_SIZE, WINDOW_ABSOLUTE_MINIMUM
        )

    def focus_current_input(self) -> None:
        page = self.stack.currentWidget()
        if page is None:
            return
        focuser = getattr(page, "focus_input", None)
        focuser() if callable(focuser) else page.setFocus()

    def _update_window_title(self) -> None:
        title = f"{self.manuscript_view.document_label.full_text()} — {strings.APP_TITLE}"
        if title != self.windowTitle():
            self.setWindowTitle(title)

    def _on_lookup_requested(self, query: str) -> None:
        self.show_page(PAGE_TERMS)
        self.terms_view.query_edit.setText(query)
        self.terms_view.query_edit.setFocus()

    def _on_manuscript_lookup_requested(self, context: ManuscriptLookupContext) -> None:
        self.show_page(PAGE_TERMS)
        self.terms_view.begin_manuscript_lookup(context)

    def _on_manuscript_document_leaving(self) -> None:
        self._remember_position(leaving=True)
        self.terms_view.clear_manuscript_context()

    def _on_manuscript_document_changed(self) -> None:
        ctx = self.terms_view.manuscript_context
        if ctx is not None and not self.manuscript_view.matches_lookup_context(ctx):
            self.terms_view.clear_manuscript_context()

    def _on_terms_manuscript_return(self, context: ManuscriptLookupContext) -> None:
        if self.terms_view.manuscript_context != context:
            return
        self.terms_view.clear_manuscript_context()
        self.show_page(PAGE_TRANSLATE)
        if self.manuscript_view.matches_lookup_context(context):
            self.manuscript_view.restore_lookup_view_state(context)

    def _on_terms_candidate_pair_selected(
        self, zh: str, en: str, _match_kind: str, context: ManuscriptLookupContext | None
    ) -> None:
        if context is not None:
            if self.terms_view.manuscript_context != context:
                return
            self.terms_view.clear_manuscript_context()
            if not self.manuscript_view.matches_lookup_context(context):
                return
            direction = (
                context.direction
                if context.direction in ("en", "zh")
                else self.manuscript_view._payload["direction"]
            )
            self.show_page(PAGE_TRANSLATE)
            self.manuscript_view.restore_lookup_view_state(context)
        else:
            self.terms_view.clear_manuscript_context()
            direction = self.manuscript_view._payload["direction"]
            if direction not in ("en", "zh"):
                direction = "en"
        source, target = pair_for_direction(zh, en, direction)
        if source and target:
            self.manuscript_view.show_termbase_dialog(
                source=source, target=target, direction=direction, kind="preferred_term", note=""
            )

    def _on_terms_personal_term_requested(self, source: str, direction: str) -> None:
        context = self.terms_view.manuscript_context
        if context is not None:
            self.terms_view.clear_manuscript_context()
            if not self.manuscript_view.matches_lookup_context(context):
                return
            self.show_page(PAGE_TRANSLATE)
            self.manuscript_view.restore_lookup_view_state(context)
        self.manuscript_view.show_termbase_dialog(source=source, direction=direction, kind="preferred_term")

    def _on_translate_requested(self, query: str) -> None:
        self.show_page(PAGE_TRANSLATE)
        view = self.manuscript_view
        if view.source_edit.raw_text() == query or view.new_from_text(query):
            view.focus_input()

    # -- endpoint state ----------------------------------------------------

    def _refresh_endpoint_state(self) -> None:
        self._refresh_endpoint_chip()
        self._refresh_global_banner()
        self._refresh_setup_card()
        self._refresh_status_bar()

    @staticmethod
    def _set_button_tip_and_name(button: QPushButton, text: str, tip: str) -> None:
        button.setText(text)
        button.setToolTip(tip)
        button.setAccessibleName(tip)

    def _refresh_endpoint_chip(self) -> None:
        if self.config.is_direct_mode:
            self._set_button_tip_and_name(
                self.mode_switch_button, strings.WORKBENCH_MODE_DIRECT, strings.WORKBENCH_MODE_TOOLTIP_DIRECT
            )
            self.action_switch_direct.setChecked(True)
            snap = self.dictionary_bootstrap.snapshot()
            terms_ready = snap.terms_ready
            if terms_ready and self._has_direct_llm_ready():
                summary = strings.ENDPOINT_DIRECT_READY.format(
                    model=self.config.llm_model or "", base_url=self.config.llm_base_url or ""
                )
                self.endpoint_chip.set_state(
                    True, strings.MODE_DIRECT_SHORT, self.config.llm_model or strings.MODE_DIRECT_SHORT, summary
                )
                button_text = strings.WORKBENCH_DIRECT_READY
            elif terms_ready:
                applying = isinstance(self.api_client, ManagedClient) and self.api_client.model_pending
                summary = strings.DIRECT_MODEL_APPLYING if applying else strings.ENDPOINT_DIRECT_NO_LLM
                self.endpoint_chip.set_state(True, strings.MODE_DIRECT_SHORT, strings.MODE_DIRECT_SHORT, summary)
                button_text = strings.DIRECT_MODEL_APPLYING if applying else strings.WORKBENCH_DIRECT_TERMS_ONLY
            else:
                if snap.waiting_for_peer:
                    button_text, summary = strings.ACTION_OPEN_DICTIONARY_SETTINGS, strings.DICTIONARY_PEER_PREPARING
                elif snap.preparing:
                    button_text = summary = describe_dictionary_snapshot(snap)
                elif snap.state == STATE_ERROR:
                    button_text, summary = strings.ACTION_OPEN_DICTIONARY_SETTINGS, strings.STATUS_BAR_LOCAL_DICT_ERROR
                else:
                    button_text, summary = strings.WORKBENCH_DIRECT_NEEDS_SETUP, strings.ENDPOINT_DIRECT_NOT_READY
                self.endpoint_chip.set_state(
                    False, strings.ENDPOINT_CHIP_NOT_CONFIGURED, strings.ENDPOINT_CHIP_NO_ADDRESS, summary
                )
            self.endpoint_chip.setAccessibleName(summary)
            self.endpoint_button.setEnabled(not snap.preparing or terms_ready)
            self._set_button_tip_and_name(self.endpoint_button, button_text, summary)
            return

        self.endpoint_button.setEnabled(True)
        self._set_button_tip_and_name(
            self.mode_switch_button, strings.WORKBENCH_MODE_REMOTE, strings.WORKBENCH_MODE_TOOLTIP_REMOTE
        )
        self.action_switch_remote.setChecked(True)

        base_url = self.config.base_url
        configured = base_url is not None
        if configured:
            state_text, address_text = strings.ENDPOINT_CHIP_CONFIGURED, base_url
            tooltip = strings.ENDPOINT_CHIP_TOOLTIP_CONFIGURED.format(base_url=base_url)
        else:
            state_text, address_text = strings.ENDPOINT_CHIP_NOT_CONFIGURED, strings.ENDPOINT_CHIP_NO_ADDRESS
            tooltip = strings.ENDPOINT_CHIP_TOOLTIP_NOT_CONFIGURED
        status_desc = endpoint_status_text(base_url)
        self.endpoint_chip.set_state(configured, state_text, address_text, tooltip)
        self.endpoint_chip.setAccessibleName(status_desc)
        if not configured:
            button_text = strings.WORKBENCH_ENDPOINT_UNCONFIGURED
        elif not self._has_service_credential():
            button_text = strings.WORKBENCH_ENDPOINT_NEEDS_TOKEN
        else:
            button_text = strings.WORKBENCH_ENDPOINT_CONFIGURED
        self._set_button_tip_and_name(self.endpoint_button, button_text, status_desc)

    def _dismiss_dictionary_notice(self, key: tuple[str, bool] | None) -> None:
        if key is not None:
            self._dismissed_dictionary_notices.add(key)

    def _refresh_global_banner(self) -> None:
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
            choice = core_updates.session_runtime()
            if (
                choice.fallback_from
                and not snap.preparing
                and snap.state != STATE_ERROR
                and isinstance(self.api_client, ManagedClient)
                and core_serving(self.api_client.manager)
                and (key := (f"core-fallback:{choice.fallback_from}", False)) not in self._dismissed_dictionary_notices
            ):
                self.global_banner.show_message(
                    fallback_notice(choice), error_presentation.SEVERITY_WARN, dismissal_key=key
                )
                return
            if snap.terms_ready and (version := choice.dictionary_update_for(snap)):
                failed = snap.state == STATE_ERROR
                supplement = version == core_updates.DICTIONARY_UPDATE_SUPPLEMENT
                key = (version, failed)
                if key in self._dismissed_dictionary_notices:
                    self.global_banner.clear()
                    return
                if snap.preparing:
                    msg = (
                        "正在补充官方词库内容，仍可查询当前词库。"
                        if supplement
                        else f"正在更新到 {version} 词库，仍可查询当前词库。"
                    )
                    self.global_banner.show_message(msg, error_presentation.SEVERITY_INFO, dismissal_key=key)
                else:
                    msg = (
                        describe_dictionary_snapshot(snap)
                        if failed
                        else "官方词库有补充内容。更新期间仍可查词。"
                        if supplement
                        else f"官方词库 {version} 可用。更新期间仍可查词。"
                    )
                    self.global_banner.show_message(
                        msg,
                        error_presentation.SEVERITY_WARN if failed else error_presentation.SEVERITY_INFO,
                        actions=(
                            (
                                strings.SETTINGS_DICTIONARY_UPDATE_BUTTON,
                                lambda: self._finish_dictionary_setup(update_existing=True),
                            ),
                        ),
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
            return self.dictionary_bootstrap.snapshot().terms_ready and self._has_direct_llm_ready()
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
        if ready or self.stack.currentIndex() == PAGE_TRANSLATE or self._setup_dismissed:
            self.setup_card.setVisible(False)
            return
        self.setup_card.set_content(strings.SETUP_CARD_TITLE, strings.SETUP_CARD_SUBTITLE)
        self.setup_card.set_steps(
            ((strings.SETUP_STEP_BASE_URL, has_base_url), (strings.SETUP_STEP_TOKEN, has_credential)),
            action=(strings.SETUP_CARD_CONNECT_BUTTON, self.open_connection_setup),
            secondary_action=(strings.SETUP_CARD_DISMISS_BUTTON, self._dismiss_setup_card),
        )
        self.setup_card.setVisible(True)

    def _show_global_banner(
        self, text: str, severity: str, action: str | None = None, closable: bool = True
    ) -> None:
        actions: tuple[tuple[str, Callable[[], None]], ...] = ()
        if action is not None:
            label = error_presentation.ACTION_LABEL_BY_ACTION.get(action)
            handler = self._handler_for_action(action)
            if label is not None and handler is not None:
                actions = ((label, handler),)
        self.global_banner.show_message(text, severity, actions=actions, closable=closable)

    def _handler_for_action(self, action: str) -> Callable[[], None] | None:
        if action == error_presentation.ACTION_OPEN_SETTINGS:
            return self._on_settings_clicked
        if action == error_presentation.ACTION_ENTER_TOKEN:
            return self.enter_token
        return None

    def enter_token(self) -> None:
        """Replace the stored credential, reachable from all three pages on 401/403."""
        dialog = TokenDialog(self)
        while dialog.exec() == QDialog.DialogCode.Accepted:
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
                dialog.show_store_error(strings.CREDENTIAL_STORE_ERROR_MESSAGE)
                continue
            self.status_view.refresh_credential_state()
            self._on_credential_changed(has_credential=self._has_service_credential())
            return

    def _show_refusal(self, exc: ClientError) -> None:
        presentation = error_presentation.presentation_for(exc.code)
        self._show_global_banner(
            exc.message,
            presentation.severity,
            action=presentation.action,
            closable=self.config.base_url is not None,
        )

    def _discard_previous_endpoint_state(self) -> None:
        self._auto_meta_requested = False
        self._cancel_dictionary_identity_refresh()
        for view in (self.terms_view, self.status_view, self.manuscript_view):
            view.reset_for_endpoint_change()
        self._meta = None
        self._refresh_status_bar()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            self.manuscript_view.retry_unprotected_draft()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if not self.manuscript_view.confirm_discard():
            event.ignore()
            return
        self._closed = True
        self._remember_position()
        if self._config_timer.isActive():
            self._flush_preferences()
        self.status_view.cancel_refresh()
        self._cancel_dictionary_identity_refresh()
        if self._bootstrap_listener_attached:
            self.dictionary_bootstrap.remove_progress_listener(self._bootstrap_bridge.progressReceived.emit)
            self._bootstrap_listener_attached = False
        if self._bootstrap_task is not None and not self._bootstrap_task.done():
            self.dictionary_bootstrap.cancel_update()
            self._bootstrap_task.cancel()
            self._bootstrap_task = None
        self.manuscript_view.cancel_background_work(clear_recovery_draft=True)
        self.terms_view.cancel_background_work()
        self._schedule_client_close(self.api_client)
        super().closeEvent(event)

    # -- async client teardown & hot switching -----------------------------

    def _track_closing_task(self, task: asyncio.Task | None) -> None:
        if task is not None:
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
        if not callable(getattr(client, "aclose", None)):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            with contextlib.suppress(Exception):
                asyncio.run(self._close_client_safely(client))
        else:
            self._track_closing_task(asyncio.ensure_future(self._close_client_safely(client)))

    async def drain_closing_clients(self) -> None:
        while self._closing_clients:
            pending = list(self._closing_clients)
            await asyncio.gather(*pending, return_exceptions=True)
            self._closing_clients.difference_update(pending)

    def switch_mode(self, target_mode: str) -> bool:
        if target_mode not in (MODE_DIRECT, MODE_REMOTE) or client_mode(self.config) == target_mode:
            return False
        self._apply_settings(dataclasses.replace(self.config, mode=target_mode))
        return client_mode(self.config) == target_mode

    def _on_application_state_changed(self, state: Qt.ApplicationState) -> None:
        if state == Qt.ApplicationState.ApplicationActive:
            self._resume_shared_update()

    def _resume_shared_update(self) -> None:
        if self._closed or not self.config.is_direct_mode or self._bootstrap_task is not None:
            return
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
                return
            finally:
                self._bootstrap_task = None

        self._bootstrap_task = loop.create_task(prepare())

    def _on_dictionary_progress(self, _progress: BootstrapProgress) -> None:
        if not self._closed:
            self._sync_after_dictionary_change()

    def _on_dictionary_changed(self) -> None:
        if not self._closed:
            self._sync_after_dictionary_change(force_meta_refresh=True)

    def _sync_after_dictionary_change(self, *, force_meta_refresh: bool = False) -> None:
        if not self.config.is_direct_mode:
            return
        snap = self.dictionary_bootstrap.snapshot()
        if isinstance(self.api_client, ManagedClient) and not snap.terms_ready and self._meta:
            self._meta = None
            self._cancel_dictionary_identity_refresh()
            self.status_view.clear_stale_meta()
            self.manuscript_view.provenance.clear_live_provenance()
        if isinstance(self.api_client, ManagedClient):
            revision = self.api_client.model_revision
            force_meta_refresh |= revision != self._last_model_revision
            self._last_model_revision = revision
        revision_changed = (
            snap.revision != self._last_dictionary_revision
            or snap.knowledge_ready != self._last_dictionary_knowledge_ready
        )
        self._last_dictionary_revision = snap.revision
        self._last_dictionary_knowledge_ready = snap.knowledge_ready
        self.terms_view.refresh_for_dictionary_state()
        self.status_view.refresh_for_dictionary_state()
        self.manuscript_view._apply_endpoint_state()
        self._refresh_endpoint_state()
        if snap.terms_ready and (revision_changed or force_meta_refresh or self._meta is None):
            self._invalidate_meta_state()
            self._schedule_silent_meta_refresh()

    def _invalidate_direct_runtime(self, *, clear_hint: bool = False) -> None:
        self._track_closing_task(self.api_client.invalidate_runtime(self.config))
        if clear_hint:
            self.manuscript_view.clear_llm_hint_banner()
        self._invalidate_meta_state(cancel_identity=False)
        self.status_view.refresh_credential_state()
        self._refresh_endpoint_state()
        if self._can_fetch_meta():
            self._schedule_silent_meta_refresh()

    def _on_dialog_llm_credential_changed(self, _origin: str) -> None:
        self._llm_credential_changed = True
        if self.config.is_direct_mode and isinstance(self.api_client, DirectClient):
            self._invalidate_direct_runtime(clear_hint=True)

    # -- settings ----------------------------------------------------------

    def _open_llm_settings(self) -> None:
        self._on_settings_clicked(initial_category=1)

    def _open_dictionary_settings(self) -> None:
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
            if initial_category is not None and callable(selector := getattr(dialog, "_select_category", None)):
                selector(initial_category)
            has_credential_signal = getattr(dialog, "credentialChanged", None) is not None
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            new_config = dialog.result_config() if accepted else None
            llm_modified = bool(getattr(dialog, "llm_credential_modified", False))
            credential_modified = bool(getattr(dialog, "credential_modified", False))
        finally:
            if (dispose := getattr(dialog, "dispose", None)) is not None:
                dispose()

        applied_address_or_mode_change = False
        if new_config is not None:
            previous_base_url = self.config.base_url
            previous_mode = client_mode(self.config)
            self._apply_settings(new_config)
            applied_address_or_mode_change = (
                self.config.base_url != previous_base_url or client_mode(self.config) != previous_mode
            )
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
            self._invalidate_direct_runtime()
        elif (
            self.config.is_remote_mode
            and not applied_address_or_mode_change
            and not self._credential_changed_for_active_origin
        ):
            has_credential_now = self._has_service_credential()
            token_changed = (
                token_before != self._current_service_token()
                or (not has_credential_signal and credential_modified)
                or had_credential != has_credential_now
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
        dialog = SettingsDialog(
            self.config, self, validator=base_url_refusal, dictionary_bootstrap=self.dictionary_bootstrap
        )
        for attr, handler in (
            ("diagnosticsRequested", lambda: self.show_page(PAGE_STATUS)),
            ("pairingRequested", lambda: setattr(self, "_open_pairing_after_settings", True)),
            ("credentialChanged", self._on_dialog_credential_changed),
            ("llmCredentialChanged", self._on_dialog_llm_credential_changed),
            ("dictionaryUpdateRequested", self._dismissed_dictionary_notices.clear),
            ("dictionaryChanged", self._on_dictionary_changed),
        ):
            if (signal := getattr(dialog, attr, None)) is not None:
                signal.connect(handler)
        return dialog

    def _apply_settings(self, new_config: ClientConfig) -> None:
        """Adopt an accepted settings change or hot-switch mode, or refuse it whole."""
        previous_config = self.config
        previous_mode = client_mode(previous_config)
        target_mode = client_mode(new_config)
        mode_changed = target_mode != previous_mode

        if target_mode == MODE_REMOTE and new_config.base_url is not None and not usable_base_url(new_config.base_url):
            self._show_refusal(ClientError(ERROR_INSECURE_ENDPOINT))
            return
        if target_mode == MODE_DIRECT and new_config.llm_base_url is not None and not usable_base_url(new_config.llm_base_url):
            self._show_refusal(ClientError(ERROR_INSECURE_ENDPOINT))
            return
        if new_config.dictionary_mirror_prefix is not None:
            if not usable_mirror_prefix(new_config.dictionary_mirror_prefix):
                self._show_refusal(ClientError(ERROR_INSECURE_ENDPOINT))
                return
            normalized_mirror = normalize_mirror_prefix(new_config.dictionary_mirror_prefix)
            if normalized_mirror != new_config.dictionary_mirror_prefix:
                new_config = dataclasses.replace(new_config, dictionary_mirror_prefix=normalized_mirror)

        self.dictionary_bootstrap.set_base_url_prefix(new_config.dictionary_mirror_prefix)

        if mode_changed:
            new_client = create_api_client(new_config, bootstrap=self.dictionary_bootstrap)
            old_client = self.api_client
            self.config = new_config
            self.api_client = new_client
            for view in (self.terms_view, self.status_view, self.manuscript_view):
                view.set_api_client(new_client)
            self._setup_dismissed = False
            self._discard_previous_endpoint_state()
            self._schedule_client_close(old_client)
            self._start_managed_client()
            if new_config.is_remote_mode:
                self._migrate_legacy_token(new_client.current_origin)
            self.status_view.refresh_credential_state()
            self._refresh_endpoint_state()
            if self._can_fetch_meta():
                self._schedule_silent_meta_refresh()
            self.global_banner.show_message(
                strings.MODE_SWITCHED_DIRECT_BANNER if target_mode == MODE_DIRECT else strings.MODE_SWITCHED_REMOTE_BANNER,
                error_presentation.SEVERITY_INFO,
            )
            self.endpoint_chip.flash()
        elif target_mode == MODE_REMOTE:
            previous_base_url = previous_config.base_url
            address_changed = new_config.base_url != previous_base_url
            if address_changed:
                try:
                    self.api_client.update_base_url(new_config.base_url)
                except ClientError as exc:
                    self._show_refusal(exc)
                    return
            self.config = new_config
            self.api_client.update_timeouts(
                self.config.request_timeout_seconds, self.config.translate_timeout_seconds
            )
            if address_changed:
                self._setup_dismissed = False
                self._discard_previous_endpoint_state()
                self.status_view.refresh_credential_state()
                if self._has_service_credential():
                    self._schedule_silent_meta_refresh()
            self._refresh_endpoint_state()
            if address_changed:
                self.global_banner.show_message(strings.ENDPOINT_CHANGED_BANNER, error_presentation.SEVERITY_INFO)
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
                    self._track_closing_task(self.api_client.invalidate_runtime(self.config))
                    self.manuscript_view.clear_llm_hint_banner()
                    self._invalidate_meta_state()
                    self.status_view.refresh_credential_state()
                else:
                    self._track_closing_task(
                        self.api_client.update_timeouts(
                            self.config.request_timeout_seconds, self.config.translate_timeout_seconds
                        )
                    )
            self._refresh_endpoint_state()
            if (llm_changed or self._llm_credential_changed) and self._can_fetch_meta():
                self._schedule_silent_meta_refresh()

        self.manuscript_view.set_send_user_memory_references(new_config.send_user_memory_references)
        self._save_config_with_banner()

    def _on_workbench_memory_toggled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self.config.send_user_memory_references == enabled:
            return
        self.config = dataclasses.replace(self.config, send_user_memory_references=enabled)
        self._save_config_with_banner()

    def _on_about_clicked(self) -> None:
        about = QMessageBox(self)
        about.setWindowTitle(strings.MENU_ABOUT)
        about.setText(strings.ABOUT_TEXT)
        about.setInformativeText(strings.ABOUT_VERSION.format(version=__version__))
        about.setIcon(QMessageBox.Icon.Information)
        about.setStandardButtons(QMessageBox.StandardButton.Ok)
        about.button(QMessageBox.StandardButton.Ok).setText(strings.DIALOG_OK_BUTTON)
        try:
            about.exec()
        finally:
            about.deleteLater()

    # -- first run / pairing -----------------------------------------------

    def _build_pairing_dialog(self, initial_base_url: str | None) -> QDialog:
        return FirstRunDialog(
            self,
            initial_mode=client_mode(self.config),
            initial_base_url=initial_base_url,
            initial_llm_provider_preset=self.config.llm_provider_preset,
            initial_llm_base_url=self.config.llm_base_url,
            initial_llm_model=self.config.llm_model,
            initial_dictionary_mirror_prefix=self.config.dictionary_mirror_prefix,
            validator=base_url_refusal,
            dictionary_bootstrap=self.dictionary_bootstrap,
        )

    def _accept_direct_pairing(self, dialog: QDialog) -> str:
        """Returns ``'ok'``, ``'retry'``, or ``'abort'``."""
        mirror_reader = getattr(dialog, "dictionary_mirror_prefix", None)
        raw_mirror = mirror_reader() if callable(mirror_reader) else self.config.dictionary_mirror_prefix
        if raw_mirror is not None and not usable_mirror_prefix(raw_mirror):
            return "retry" if _report_pairing_error(dialog, "show_mirror_prefix_error", strings.DICTIONARY_MIRROR_PREFIX_INVALID) else "abort"
        mirror_prefix = normalize_mirror_prefix(raw_mirror) if raw_mirror is not None else None

        local_only_reader = getattr(dialog, "accepted_without_llm", None)
        if callable(local_only_reader) and local_only_reader():
            self._apply_settings(
                dataclasses.replace(self.config, mode=MODE_DIRECT, dictionary_mirror_prefix=mirror_prefix)
            )
            self._setup_dismissed = True
            self._refresh_setup_card()
            self._finish_dictionary_setup(dialog)
            return "ok"

        llm_url = dialog.llm_base_url()
        llm_model = dialog.llm_model()
        preset = dialog.llm_provider_preset()
        api_key = dialog.llm_api_key()
        existing_reader = getattr(dialog, "uses_existing_llm_api_key", None)
        keep_existing_key = bool(callable(existing_reader) and existing_reader())
        if not llm_url or not usable_base_url(llm_url):
            return "retry" if _report_pairing_error(dialog, "show_llm_base_url_error", strings.FIRST_RUN_DIRECT_INVALID_BASE_URL) else "abort"
        if not llm_model or not usable_llm_model(llm_model):
            return "retry" if _report_pairing_error(dialog, "show_llm_model_error", strings.FIRST_RUN_DIRECT_MODEL_INVALID) else "abort"
        if not api_key and not keep_existing_key:
            return "abort"
        if api_key:
            try:
                store_llm_api_key(api_key, origin=llm_url)
            except (CredentialStoreUnavailable, ValueError):
                return "retry" if _report_pairing_error(dialog, "show_store_error", strings.LLM_KEY_STORE_ERROR_MESSAGE) else "abort"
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
        return "ok"

    def _accept_remote_pairing(self, dialog: QDialog) -> str:
        """Returns ``'ok'``, ``'retry'``, or ``'abort'``."""
        url_reader = getattr(dialog, "base_url", None)
        entered_url = url_reader().strip() or None if callable(url_reader) else self.config.base_url
        if (refusal := base_url_refusal(entered_url)) is not None:
            if _report_pairing_error(dialog, "show_base_url_error", refusal) or _report_pairing_error(
                dialog, "show_store_error", refusal
            ):
                return "retry"
            return "abort"
        token = dialog.token()
        existing_reader = getattr(dialog, "uses_existing_token", None)
        keep_existing = bool(callable(existing_reader) and existing_reader())
        if not token and not keep_existing:
            return "abort"
        if token:
            if store_token is _REAL_STORE_TOKEN and credential_origin(entered_url) is None:
                return "retry" if _report_pairing_error(dialog, "show_store_error", strings.CREDENTIAL_NEEDS_SERVER_MESSAGE) else "abort"
            try:
                call_with_origin(store_token, token, origin=entered_url)
            except (CredentialStoreUnavailable, ValueError):
                return "retry" if _report_pairing_error(dialog, "show_store_error", strings.CREDENTIAL_STORE_ERROR_MESSAGE) else "abort"
        self._setup_dismissed = False
        if entered_url != self.config.base_url or client_mode(self.config) != MODE_REMOTE:
            self._apply_settings(dataclasses.replace(self.config, mode=MODE_REMOTE, base_url=entered_url))
            return "ok" if self.config.base_url == entered_url else "abort"
        self.status_view.refresh_credential_state()
        self._refresh_endpoint_state()
        if token:
            self._on_credential_changed(has_credential=self._has_service_credential())
        return "ok"

    def _run_pairing_dialog(self, *, initial_base_url: str | None) -> bool:
        dialog = self._build_pairing_dialog(initial_base_url)
        while dialog.exec() == QDialog.DialogCode.Accepted:
            mode_reader = getattr(dialog, "selected_mode", None)
            chosen_mode = mode_reader() if callable(mode_reader) else MODE_REMOTE
            outcome = (
                self._accept_direct_pairing(dialog)
                if chosen_mode == MODE_DIRECT
                else self._accept_remote_pairing(dialog)
            )
            if outcome == "ok":
                return True
            if outcome == "abort":
                return False
        return False

    def open_connection_setup(self) -> bool:
        return self._run_pairing_dialog(initial_base_url=self.config.base_url)

    def ensure_credential(self) -> bool:
        if self._is_service_ready():
            return True
        return self._run_pairing_dialog(initial_base_url=self.config.base_url)
