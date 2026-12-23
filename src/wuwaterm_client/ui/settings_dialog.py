"""Appearance, engine mode, connection, credentials and local dictionary settings.

Appearance is previewed immediately and reverted on cancel. Mode, connection and
direct LLM settings are applied on acceptance; credential and dictionary actions
take effect immediately.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import strings, theme
from ..config import (
    APPEARANCE_DARK,
    APPEARANCE_LIGHT,
    APPEARANCE_SYSTEM,
    APPEARANCE_VALUES,
    DEFAULT_APPEARANCE,
    LLM_PROVIDER_PRESETS,
    MODE_DIRECT,
    MODE_REMOTE,
    ClientConfig,
    normalize_mirror_prefix,
    provider_preset_key,
    provider_preset_spec,
    usable_base_url,
    usable_llm_model,
    usable_mirror_prefix,
)
from ..credentials import (
    CredentialStoreUnavailable,
    active_backend_name,
    call_with_origin,
    credential_origin,
    delete_llm_api_key,
    delete_token,
    read_llm_api_key,
    read_token,
    store_llm_api_key,
    store_token,
)
from ..managed_client import ManagedDictionary
from ..services.dictionary_bootstrap import (
    STATE_CANCELLED,
    STATE_DOWNLOADING,
    BootstrapProgress,
    DictionaryImportError,
    DictionarySnapshot,
)
from .components import (
    Banner,
    ChevronComboBox,
    ChevronDoubleSpinBox,
    FieldError,
    ProgressLine,
    apply_credential_backend,
    fit_to_workspace,
    mark_field_invalid,
)
from .core_settings import CoreSettings
from .error_presentation import SEVERITY_DANGER, SEVERITY_INFO
from .first_run_dialog import describe_dictionary_snapshot
from .icons import icon
from .token_dialog import TokenDialog, TokenField

BaseUrlValidator = Callable[[str], "str | None"]

# What the dialog wants when nothing constrains it; a PREFERENCE, not a floor.
SETTINGS_PREFERRED_MINIMUM = (600, 420)
SETTINGS_DEFAULT_SIZE = (800, 720)
SETTINGS_ABSOLUTE_MINIMUM = (320, 240)

_PROVIDER_LABELS = {
    "deepseek": strings.LLM_PROVIDER_DEEPSEEK,
    "openai": strings.LLM_PROVIDER_OPENAI,
    "custom": strings.LLM_PROVIDER_CUSTOM,
}


class _SettingsBootstrapBridge(QObject):
    """Marshals worker-thread dictionary progress onto the Qt main thread."""

    progressReceived = Signal(object)


def _card(title: str, parent: QWidget) -> tuple[QFrame, QVBoxLayout]:
    """A titled surface, and the layout its content goes in."""
    frame = QFrame(parent)
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)
    caption = QLabel(title, frame)
    caption.setObjectName("cardTitle")
    layout.addWidget(caption)
    return frame, layout


class SettingsDialog(QDialog):
    """Edit client settings, switch direct/remote mode, and manage local dictionary."""

    diagnosticsRequested = Signal()
    pairingRequested = Signal()
    credentialChanged = Signal(str)
    llmCredentialChanged = Signal(str)
    dictionaryChanged = Signal()
    dictionaryUpdateRequested = Signal()

    def __init__(
        self,
        config: ClientConfig,
        parent=None,
        validator: BaseUrlValidator | None = None,
        *,
        dictionary_bootstrap: ManagedDictionary | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(strings.SETTINGS_TITLE)
        self._config = config
        self._validator = validator
        self._dictionary_bootstrap = dictionary_bootstrap
        self._accepted_config: ClientConfig | None = None
        self._llm_key_origin: str | None = None
        self.credential_modified = False
        self.llm_credential_modified = False
        self._disposed = False
        self._dict_task: asyncio.Task | None = None
        self._download_detail = ""
        self._term_count_task: asyncio.Task | None = None
        self._term_count_key: tuple[str, str | None] | None = None
        self._bridge = _SettingsBootstrapBridge(self)
        self._bridge.progressReceived.connect(self._on_bootstrap_progress)
        self._listener_attached = False

        title = QLabel(strings.SETTINGS_TITLE, self)
        title.setObjectName("pageTitle")

        # -- mode & connection (page 1) ------------------------------------

        mode_card, mode_layout = _card(strings.SETTINGS_MODE_SECTION_TITLE, self)
        self.mode_direct_radio = QRadioButton(strings.MODE_DIRECT_LABEL, mode_card)
        self.mode_remote_radio = QRadioButton(strings.MODE_REMOTE_LABEL, mode_card)
        self._mode_group = QButtonGroup(self)
        self._mode_group.addButton(self.mode_direct_radio)
        self._mode_group.addButton(self.mode_remote_radio)
        modes = QHBoxLayout()
        self.advanced_remote = QPushButton(strings.ADVANCED_REMOTE, mode_card)
        self.advanced_remote.setObjectName("linkButton")
        self.advanced_remote.clicked.connect(self.mode_remote_radio.click)
        modes.addWidget(self.mode_direct_radio)
        modes.addWidget(self.mode_remote_radio)
        modes.addWidget(self.advanced_remote)
        modes.addStretch(1)
        mode_layout.addLayout(modes)

        # Privacy authorization (default off, see ClientConfig): only an
        # explicit tick lets matched personal-glossary entries and confirmed
        # memory pairs leave this machine, and only when the serving side
        # lists user-memory-context-v1.
        memory_card, memory_layout = _card(strings.SETTINGS_MEMORY_TITLE, self)
        self.memory_send_check = QCheckBox(
            strings.USER_MEMORY_SEND_TOGGLE, memory_card
        )
        self.memory_send_check.setChecked(config.send_user_memory_references)
        self.memory_send_check.setToolTip(strings.USER_MEMORY_SEND_TOOLTIP)
        memory_layout.addWidget(self.memory_send_check)
        memory_send_note = QLabel(strings.SETTINGS_USER_MEMORY_SEND_NOTE, memory_card)
        memory_send_note.setObjectName("captionText")
        memory_send_note.setWordWrap(True)
        memory_layout.addWidget(memory_send_note)

        # Direct-mode LLM settings card
        self.direct_settings_card, direct_layout = _card(
            strings.SETTINGS_DIRECT_SECTION_TITLE, self
        )
        llm_provider_label = QLabel(
            strings.FIRST_RUN_DIRECT_PROVIDER_LABEL, self.direct_settings_card
        )
        self.llm_provider_combo = ChevronComboBox(self.direct_settings_card)
        for spec in LLM_PROVIDER_PRESETS:
            self.llm_provider_combo.addItem(_PROVIDER_LABELS[spec.key], spec.key)
        llm_provider_label.setBuddy(self.llm_provider_combo)

        llm_base_url_label = QLabel(
            strings.FIRST_RUN_DIRECT_BASE_URL_LABEL, self.direct_settings_card
        )
        self.llm_base_url_edit = QLineEdit(
            config.llm_base_url or "", self.direct_settings_card
        )
        llm_base_url_label.setBuddy(self.llm_base_url_edit)
        self.llm_base_url_error = FieldError(self.direct_settings_card)

        llm_model_label = QLabel(
            strings.FIRST_RUN_DIRECT_MODEL_LABEL, self.direct_settings_card
        )
        self.llm_model_edit = QLineEdit(
            config.llm_model or "", self.direct_settings_card
        )
        self.llm_model_edit.setPlaceholderText(strings.FIRST_RUN_DIRECT_MODEL_PLACEHOLDER)
        llm_model_label.setBuddy(self.llm_model_edit)
        self.llm_model_error = FieldError(self.direct_settings_card)

        llm_api_key_label = QLabel(
            strings.FIRST_RUN_DIRECT_API_KEY_LABEL, self.direct_settings_card
        )
        self._llm_key_field = TokenField(self.direct_settings_card)
        self.llm_api_key_edit = self._llm_key_field.edit
        self.llm_api_key_edit.setPlaceholderText(
            strings.FIRST_RUN_DIRECT_API_KEY_PLACEHOLDER
        )
        llm_api_key_label.setBuddy(self.llm_api_key_edit)

        self.llm_key_status_label = QLabel(self.direct_settings_card)
        self.llm_key_status_label.setObjectName("secondaryText")
        self.llm_key_status_label.setWordWrap(True)

        self.llm_key_banner = Banner(self.direct_settings_card)

        llm_key_row = QHBoxLayout()
        llm_key_row.setContentsMargins(0, 0, 0, 0)
        llm_key_row.setSpacing(8)
        self.forget_llm_key_button = QPushButton(
            strings.SETTINGS_FORGET_LLM_KEY_BUTTON, self.direct_settings_card
        )
        self.forget_llm_key_button.setObjectName("linkButton")
        self.forget_llm_key_button.clicked.connect(self._on_forget_llm_key_clicked)
        llm_key_row.addWidget(self.llm_key_status_label, 1)
        llm_key_row.addWidget(self.forget_llm_key_button)

        self.address_toggle = QPushButton(strings.SETTINGS_EDIT_MODEL_ADDRESS, self.direct_settings_card)
        self.address_toggle.setCheckable(True)
        self.address_toggle.setObjectName("linkButton")
        self.address_toggle.toggled.connect(self._show_model_address)
        self.address_label = llm_base_url_label
        model_form = QFormLayout()
        model_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        model_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        model_form.setVerticalSpacing(8)
        provider_row = QHBoxLayout()
        provider_row.addWidget(self.llm_provider_combo, 1)
        provider_row.addWidget(self.address_toggle)
        model_form.addRow(llm_provider_label, provider_row)
        model_form.addRow(llm_base_url_label, self.llm_base_url_edit)
        model_form.addRow(self.llm_base_url_error)
        model_form.addRow(llm_api_key_label, self._llm_key_field)
        model_form.addRow(llm_model_label, self.llm_model_edit)
        model_form.addRow(self.llm_model_error)
        direct_layout.addLayout(model_form)
        QWidget.setTabOrder(self.llm_api_key_edit, self.llm_model_edit)
        direct_layout.addWidget(self.llm_key_banner)
        direct_layout.addLayout(llm_key_row)

        # Remote server connection card
        self.connection_card, connection_layout = _card(
            strings.SETTINGS_CONNECTION_SECTION_TITLE, self
        )

        base_url_label = QLabel(strings.SETTINGS_BASE_URL_LABEL, self.connection_card)
        self.base_url_edit = QLineEdit(config.base_url or "", self.connection_card)
        self.base_url_edit.setPlaceholderText(strings.SETTINGS_BASE_URL_PLACEHOLDER)
        self.base_url_edit.textChanged.connect(self._on_base_url_changed)
        base_url_label.setBuddy(self.base_url_edit)

        self.base_url_error = FieldError(self.connection_card)

        self.timeout_spin = ChevronDoubleSpinBox(self.connection_card)
        self.timeout_spin.setRange(1.0, 600.0)
        self.timeout_spin.setValue(config.request_timeout_seconds)

        timeout_row = QHBoxLayout()
        timeout_row.setContentsMargins(0, 0, 0, 0)
        timeout_row.setSpacing(8)
        timeout_label = QLabel(strings.SETTINGS_TIMEOUT_LABEL, self.connection_card)
        timeout_label.setBuddy(self.timeout_spin)
        timeout_row.addWidget(timeout_label)
        timeout_row.addStretch(1)
        timeout_row.addWidget(self.timeout_spin)

        connection_layout.addWidget(base_url_label)
        connection_layout.addWidget(self.base_url_edit)
        connection_layout.addWidget(self.base_url_error)
        connection_layout.addLayout(timeout_row)

        self.pairing_button = QPushButton(strings.SETTINGS_OPEN_PAIRING, self.connection_card)
        self.pairing_button.setObjectName("commandButton")
        self.pairing_button.clicked.connect(self._open_pairing)
        connection_layout.addWidget(self.pairing_button)

        self.diagnostics_button = QPushButton(
            strings.SETTINGS_OPEN_DIAGNOSTICS, self.connection_card
        )
        self.diagnostics_button.setObjectName("commandButton")
        self.diagnostics_button.clicked.connect(self._open_diagnostics)
        connection_layout.addWidget(self.diagnostics_button)

        # -- device credential (page 2) ------------------------------------

        credential_card, credential_layout = _card(
            strings.SETTINGS_CREDENTIAL_SECTION_TITLE, self
        )

        self.backend_label = QLabel(credential_card)
        try:
            backend = active_backend_name()
        except Exception:
            self.backend_label.setText(strings.STATUS_UNKNOWN_VALUE)
        else:
            apply_credential_backend(self.backend_label, backend)

        backend_row = QHBoxLayout()
        backend_row.setContentsMargins(0, 0, 0, 0)
        backend_row.setSpacing(8)
        backend_name_label = QLabel(
            strings.STATUS_KEYRING_BACKEND_LABEL, credential_card
        )
        backend_name_label.setBuddy(self.backend_label)
        backend_row.addWidget(backend_name_label)
        backend_row.addStretch(1)
        backend_row.addWidget(self.backend_label)

        self.credential_status_label = QLabel(credential_card)

        self.enter_token_button = QPushButton(credential_card)
        self.enter_token_button.setObjectName("secondaryButton")
        self.enter_token_button.clicked.connect(self._on_enter_token_clicked)
        self.forget_token_button = QPushButton(
            strings.SETTINGS_FORGET_TOKEN_BUTTON, credential_card
        )
        self.forget_token_button.setObjectName("secondaryButton")
        self.forget_token_button.clicked.connect(self._on_forget_token_clicked)

        self.credential_banner = Banner(credential_card)

        credential_row = QHBoxLayout()
        credential_row.setContentsMargins(0, 0, 0, 0)
        credential_row.setSpacing(8)
        credential_row.addWidget(self.enter_token_button)
        credential_row.addStretch(1)
        credential_row.addWidget(self.forget_token_button)

        credential_layout.addLayout(backend_row)
        credential_layout.addWidget(self.credential_status_label)
        credential_layout.addWidget(self.credential_banner)
        credential_layout.addLayout(credential_row)

        # -- local dictionary (page 3) -------------------------------------

        dictionary_card, dictionary_layout = _card(
            strings.SETTINGS_DICTIONARY_SECTION_TITLE, self
        )
        self.dictionary_status_value = QLabel(
            strings.DICTIONARY_STATE_UNREADY, dictionary_card
        )
        self.dictionary_status_value.setWordWrap(True)
        self.dictionary_revision_value = QLabel(
            strings.STATUS_UNKNOWN_VALUE, dictionary_card
        )
        self.dictionary_game_version_value = QLabel(
            strings.STATUS_UNKNOWN_VALUE, dictionary_card
        )
        self.dictionary_term_count_value = QLabel(
            strings.STATUS_UNKNOWN_VALUE, dictionary_card
        )
        self.dictionary_knowledge_value = QLabel(
            strings.STATUS_BAR_LOCAL_DICT_UNREADY_WORD, dictionary_card
        )

        self._dictionary_form = dict_form = QFormLayout()
        dict_form.setContentsMargins(0, 0, 0, 0)
        dict_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        dict_form.setHorizontalSpacing(16)
        dict_form.setVerticalSpacing(6)
        dict_form.addRow(strings.SETTINGS_DICTIONARY_STATUS_LABEL, self.dictionary_status_value)
        dict_form.addRow(strings.SETTINGS_DICTIONARY_REVISION_LABEL, self.dictionary_revision_value)
        dict_form.addRow(
            strings.SETTINGS_DICTIONARY_GAME_VERSION_LABEL,
            self.dictionary_game_version_value,
        )
        dict_form.addRow(
            strings.SETTINGS_DICTIONARY_TERM_COUNT_LABEL,
            self.dictionary_term_count_value,
        )
        dict_form.addRow(
            strings.SETTINGS_DICTIONARY_KNOWLEDGE_LABEL,
            self.dictionary_knowledge_value,
        )

        self.dictionary_progress = ProgressLine(dictionary_card)
        self.dictionary_banner = Banner(dictionary_card)

        self.update_dictionary_button = QPushButton(
            strings.SETTINGS_DICTIONARY_UPDATE_BUTTON, dictionary_card
        )
        self.update_dictionary_button.setObjectName("primaryButton")
        self.update_dictionary_button.clicked.connect(self._focus_dictionary_page)
        self.update_dictionary_button.clicked.connect(
            lambda: self._on_update_dictionary_clicked(force=False)
        )
        self.rebuild_dictionary_button = QPushButton(
            strings.SETTINGS_DICTIONARY_REBUILD_BUTTON, dictionary_card
        )
        self.rebuild_dictionary_button.setObjectName("secondaryButton")
        self.rebuild_dictionary_button.clicked.connect(self._focus_dictionary_page)
        self.rebuild_dictionary_button.clicked.connect(
            lambda: self._on_update_dictionary_clicked(force=True)
        )
        self.cancel_dictionary_button = QPushButton(
            strings.SETTINGS_DICTIONARY_CANCEL_UPDATE_BUTTON, dictionary_card
        )
        self.cancel_dictionary_button.setObjectName("secondaryButton")
        self.cancel_dictionary_button.setVisible(False)
        self.cancel_dictionary_button.clicked.connect(self._focus_dictionary_page)
        self.cancel_dictionary_button.clicked.connect(self._on_cancel_dictionary_clicked)

        self.import_dictionary_button = QPushButton(
            strings.SETTINGS_DICTIONARY_IMPORT_BUTTON, dictionary_card
        )
        self.import_dictionary_button.setObjectName("secondaryButton")
        self.import_dictionary_button.clicked.connect(self._on_import_dictionary_clicked)

        dict_actions = QFormLayout()
        dict_actions.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        dict_actions.setVerticalSpacing(8)
        dict_actions.setHorizontalSpacing(0)
        primary_buttons = QFrame(dictionary_card)
        primary = QHBoxLayout(primary_buttons)
        primary.setContentsMargins(0, 0, 8, 0)
        primary.addWidget(self.update_dictionary_button)
        primary.addWidget(self.rebuild_dictionary_button)
        secondary = QHBoxLayout()
        secondary.addWidget(self.cancel_dictionary_button)
        secondary.addWidget(self.import_dictionary_button)
        secondary.addStretch(1)
        dict_actions.addRow(primary_buttons, secondary)

        mirror_label = QLabel(strings.DICTIONARY_MIRROR_PREFIX_LABEL, dictionary_card)
        self.mirror_prefix_edit = QLineEdit(
            config.dictionary_mirror_prefix or "", dictionary_card
        )
        self.mirror_prefix_edit.setPlaceholderText(strings.DICTIONARY_MIRROR_PREFIX_PLACEHOLDER)
        mirror_label.setBuddy(self.mirror_prefix_edit)
        self.mirror_prefix_edit.textChanged.connect(self._on_mirror_prefix_changed)
        self.mirror_prefix_error = FieldError(dictionary_card)
        mirror_hint = QLabel(strings.DICTIONARY_MIRROR_PREFIX_HINT, dictionary_card)
        mirror_hint.setObjectName("secondaryText")
        mirror_hint.setWordWrap(True)

        dictionary_layout.addLayout(dict_actions)
        dictionary_layout.addWidget(self.dictionary_banner)
        dictionary_layout.addWidget(self.dictionary_progress)
        dictionary_layout.addLayout(dict_form)
        dictionary_layout.addWidget(mirror_label)
        dictionary_layout.addWidget(self.mirror_prefix_edit)
        dictionary_layout.addWidget(self.mirror_prefix_error)
        dictionary_layout.addWidget(mirror_hint)

        # -- appearance (page 0) -------------------------------------------

        appearance_card, appearance_layout = _card(
            strings.SETTINGS_APPEARANCE_SECTION_TITLE, self
        )

        self.theme_system_radio = QRadioButton(
            strings.THEME_OPTION_SYSTEM, appearance_card
        )
        self.theme_light_radio = QRadioButton(
            strings.THEME_OPTION_LIGHT, appearance_card
        )
        self.theme_dark_radio = QRadioButton(strings.THEME_OPTION_DARK, appearance_card)

        self._appearance_buttons = {
            APPEARANCE_SYSTEM: self.theme_system_radio,
            APPEARANCE_LIGHT: self.theme_light_radio,
            APPEARANCE_DARK: self.theme_dark_radio,
        }
        self._appearance_group = QButtonGroup(self)
        for value, button in self._appearance_buttons.items():
            self._appearance_group.addButton(button)
            button.toggled.connect(
                lambda checked, chosen=value: self._on_appearance_toggled(
                    checked, chosen
                )
            )

        self._preview_restore: str | None = None
        initial_appearance = (
            config.appearance
            if config.appearance in APPEARANCE_VALUES
            else DEFAULT_APPEARANCE
        )
        initial_button = self._appearance_buttons[initial_appearance]
        was_blocked = initial_button.blockSignals(True)
        initial_button.setChecked(True)
        initial_button.blockSignals(was_blocked)

        theme_label = QLabel(strings.SETTINGS_THEME_LABEL, appearance_card)
        appearance_layout.addWidget(theme_label)
        for radio in (self.theme_system_radio, self.theme_light_radio, self.theme_dark_radio):
            appearance_layout.addWidget(radio)

        # -- frame ---------------------------------------------------------

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(
            strings.DIALOG_OK_BUTTON
        )
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            strings.DIALOG_CANCEL_BUTTON
        )
        buttons.accepted.connect(self._on_accepted)
        buttons.rejected.connect(self.reject)
        self.rejected.connect(self._restore_initial_appearance)

        self.category_stack = QStackedWidget(self)

        # Page 0: Appearance
        self._add_category_page(
            (appearance_card,), strings.SETTINGS_APPEARANCE_DESCRIPTION
        )
        # Page 1: Mode & Connection (both direct and remote cards live here)
        self._add_category_page(
            (mode_card, self.direct_settings_card, self.connection_card, memory_card),
            strings.SETTINGS_CONNECTION_DESCRIPTION,
        )
        # Page 2: Credentials
        self._add_category_page(
            (credential_card,), strings.SETTINGS_CREDENTIAL_DESCRIPTION
        )
        # Page 3: Local Dictionary
        self.core_settings = None
        local_cards = (dictionary_card,)
        local_title = strings.SETTINGS_DICTIONARY_SECTION_TITLE
        if dictionary_bootstrap is not None and dictionary_bootstrap.updates:
            self.core_settings = CoreSettings(dictionary_bootstrap, parent or self)
            local_cards = (dictionary_card, self.core_settings)
            local_title = strings.CORE_CATEGORY
        self._add_category_page(local_cards, strings.SETTINGS_DICTIONARY_DESCRIPTION)

        categories = (
            (strings.SETTINGS_APPEARANCE_SECTION_TITLE, "panels-top-left"),
            (strings.SETTINGS_CONNECTION_SECTION_TITLE, "link-2"),
            (strings.SETTINGS_CREDENTIAL_SECTION_TITLE, "clipboard"),
            (local_title, "book-open"),
        )
        self.category_sidebar = QFrame(self)
        sidebar_layout = QVBoxLayout(self.category_sidebar)
        sidebar_layout.setContentsMargins(0, 0, 8, 0)
        sidebar_layout.setSpacing(4)
        self.category_buttons = []
        self.category_combo = ChevronComboBox(self)
        self.category_combo.setAccessibleName(strings.SETTINGS_CATEGORY_LABEL)
        for index, (label, icon_name) in enumerate(categories):
            button = QPushButton(label, self.category_sidebar)
            button.setObjectName("activityItem")
            button.setCheckable(True)
            button.setIcon(icon(icon_name))
            button.setIconSize(QSize(17, 17))
            button.clicked.connect(
                lambda _checked=False, page=index: self._select_category(page)
            )
            sidebar_layout.addWidget(button)
            self.category_buttons.append(button)
            self.category_combo.addItem(label, index)
        sidebar_layout.addStretch(1)
        self.category_combo.currentIndexChanged.connect(
            lambda _: self._select_category(self.category_combo.currentData())
        )

        body = QHBoxLayout()
        self._body = body
        body.setSpacing(12)
        body.addWidget(self.category_sidebar)
        body.addWidget(self.category_stack, 1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        layout.addWidget(title)
        layout.addWidget(self.category_combo)
        layout.addLayout(body, 1)
        layout.addWidget(buttons)

        # Initialize preset selection and mode toggle without side effects.
        preset_key = provider_preset_key(config.llm_provider_preset)
        preset_index = max(0, self.llm_provider_combo.findData(preset_key))
        self.llm_provider_combo.setCurrentIndex(preset_index)
        self._sync_model_address()
        self.llm_provider_combo.currentIndexChanged.connect(self._on_llm_provider_changed)
        self.llm_base_url_edit.textChanged.connect(self._on_llm_base_url_changed)
        self.llm_model_edit.textChanged.connect(self._on_llm_model_changed)
        self.llm_api_key_edit.textChanged.connect(self._on_llm_api_key_changed)

        is_remote = config.is_remote_mode
        self.mode_remote_radio.setChecked(is_remote)
        self.mode_direct_radio.setChecked(not is_remote)
        self.mode_direct_radio.toggled.connect(self._on_mode_toggled)
        self.mode_remote_radio.toggled.connect(self._on_mode_toggled)
        self._apply_mode_visibility()

        self._select_category(0)
        self._update_compact_navigation()

        fit_to_workspace(
            self,
            SETTINGS_PREFERRED_MINIMUM,
            SETTINGS_DEFAULT_SIZE,
            SETTINGS_ABSOLUTE_MINIMUM,
        )

        self._refresh_credential_status()
        self._refresh_llm_key_status()
        if self._dictionary_bootstrap is not None:
            self._dictionary_bootstrap.add_progress_listener(
                self._bridge.progressReceived.emit
            )
            self._listener_attached = True
        self._refresh_dictionary_status()

    def _add_category_page(self, cards: tuple[QFrame, ...], description: str) -> None:
        page = QWidget(self.category_stack)
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(8, 8, 8, 8)
        page_layout.setSpacing(14)
        subtitle = QLabel(description, page)
        subtitle.setObjectName("secondaryText")
        subtitle.setWordWrap(True)
        page_layout.addWidget(subtitle)
        for card in cards:
            page_layout.addWidget(card)
        page_layout.addStretch(1)
        # The stack's size hint includes hidden pages. Scroll each page
        # independently so a long form never stretches its shorter siblings.
        area = QScrollArea(self.category_stack)
        area.setObjectName("settingsScroll")
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        area.setWidget(page)
        self.category_stack.addWidget(area)

    @property
    def scroll_area(self) -> QScrollArea:
        return self.category_stack.currentWidget()

    def _select_category(self, index: int) -> None:
        if not isinstance(index, int) or not 0 <= index < self.category_stack.count():
            return
        self.category_stack.setCurrentIndex(index)
        for number, button in enumerate(self.category_buttons):
            button.setChecked(number == index)
        self.category_combo.blockSignals(True)
        self.category_combo.setCurrentIndex(self.category_combo.findData(index))
        self.category_combo.blockSignals(False)
        self.scroll_area.verticalScrollBar().setValue(0)
        if index == 3:
            self._refresh_dictionary_status()
            if self.core_settings is not None:
                self.core_settings.refresh()

    def _update_compact_navigation(self) -> None:
        # Keep navigation stable when switching between short and long forms.
        widest = max(
            self.category_stack.widget(i).widget().minimumSizeHint().width()
            for i in range(self.category_stack.count())
        )
        margins = self.layout().contentsMargins()
        required = (self.category_sidebar.sizeHint().width() + self._body.spacing()
                    + widest
                    + self.scroll_area.verticalScrollBar().sizeHint().width())
        compact = self.width() < required + margins.left() + margins.right()
        self.category_sidebar.setVisible(not compact)
        self.category_combo.setVisible(compact)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "category_sidebar"):
            self._update_compact_navigation()

    def dispose(self) -> None:
        """Retire the UI without cancelling shared dictionary operations."""
        self._disposed = True
        self._detach_bootstrap_listener()
        if self._term_count_task is not None:
            self._term_count_task.cancel()
        self.deleteLater()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._detach_bootstrap_listener()
        super().closeEvent(event)

    def reject(self) -> None:
        self._detach_bootstrap_listener()
        super().reject()

    def accept(self) -> None:
        self._detach_bootstrap_listener()
        super().accept()

    def _detach_bootstrap_listener(self) -> None:
        if self._listener_attached and self.core_settings is not None:
            self.core_settings.actions.changed.disconnect(self.core_settings.refresh)
        if self._listener_attached and self._dictionary_bootstrap is not None:
            self._dictionary_bootstrap.remove_progress_listener(
                self._bridge.progressReceived.emit
            )
            self._listener_attached = False

    def _open_diagnostics(self) -> None:
        self.reject()
        self.diagnosticsRequested.emit()

    def _open_pairing(self) -> None:
        self.reject()
        self.pairingRequested.emit()

    # -- public API --------------------------------------------------------

    def selected_mode(self) -> str:
        return MODE_REMOTE if self.mode_remote_radio.isChecked() else MODE_DIRECT

    def selected_llm_provider_preset(self) -> str:
        key = str(self.llm_provider_combo.currentData() or "deepseek")
        if key == provider_preset_key(self._config.llm_provider_preset):
            return self._config.llm_provider_preset
        return provider_preset_spec(key).core_profile

    def show_base_url_error(self, text: str) -> None:
        """Refuse the remote address on the field itself, with the dialog still open."""
        self._select_category(1)
        self.connection_card.setVisible(True)
        self.base_url_error.show_error(text)
        mark_field_invalid(self.base_url_edit, True)
        self.base_url_edit.setFocus()

    def show_llm_base_url_error(self, text: str) -> None:
        self._select_category(1)
        self.direct_settings_card.setVisible(True)
        self.address_toggle.setChecked(True)
        self.llm_base_url_error.show_error(text)
        mark_field_invalid(self.llm_base_url_edit, True)
        self.llm_base_url_edit.setFocus()

    def show_llm_model_error(self, text: str) -> None:
        self._select_category(1)
        self.direct_settings_card.setVisible(True)
        self.llm_model_error.show_error(text)
        mark_field_invalid(self.llm_model_edit, True)
        self.llm_model_edit.setFocus()

    def show_mirror_prefix_error(self, text: str) -> None:
        self._select_category(3)
        self.mirror_prefix_error.show_error(text)
        mark_field_invalid(self.mirror_prefix_edit, True)
        self.mirror_prefix_edit.setFocus()
        self.scroll_area.widget().layout().activate()
        self.scroll_area.ensureWidgetVisible(self.mirror_prefix_error)

    def _effective_llm_fields(self) -> tuple[str, str, bool]:
        """Return the selected address, model and whether to apply the pair.

        Defaults are suggestions until a key, address or model is supplied.
        Looking up a stored key always uses the selected provider's address.
        """
        preset = provider_preset_spec(self.llm_provider_combo.currentData())
        url = self.llm_base_url_edit.text().strip()
        model = self.llm_model_edit.text().strip()
        original = (self._config.llm_base_url or "", self._config.llm_model or "")
        unchanged = preset.key == provider_preset_key(self._config.llm_provider_preset) and (url, model) == original
        supplied = bool(self.llm_api_key_edit.text().strip() or ((url or model) and not unchanged))
        return url or preset.default_base_url, model or preset.default_model, supplied

    def result_config(self) -> ClientConfig:
        """The edited settings, preserving fields this dialog does not edit."""
        if self._accepted_config is not None:
            return self._accepted_config
        base_url = self.base_url_edit.text().strip() or None
        llm_base_url, llm_model, supplied = self._effective_llm_fields()
        profile = self.selected_llm_provider_preset()
        if not supplied:
            # Clearing the current profile disables it. An empty form for
            # another provider is browsing, not a replacement.
            if (profile == self._config.llm_provider_preset and not self.llm_base_url_edit.text().strip()
                    and not self.llm_model_edit.text().strip()):
                llm_base_url = llm_model = None
            else:
                profile = self._config.llm_provider_preset
                llm_base_url, llm_model = self._config.llm_base_url, self._config.llm_model
        raw_mirror = self.mirror_prefix_edit.text().strip()
        mirror_prefix = normalize_mirror_prefix(raw_mirror) if raw_mirror else None
        return dataclasses.replace(
            self._config,
            mode=self.selected_mode(),
            base_url=base_url,
            llm_provider_preset=profile,
            llm_base_url=llm_base_url,
            llm_model=llm_model,
            dictionary_mirror_prefix=mirror_prefix,
            request_timeout_seconds=self.timeout_spin.value(),
            appearance=self.selected_appearance(),
            send_user_memory_references=self.memory_send_check.isChecked(),
        )

    def selected_appearance(self) -> str:
        for value, button in self._appearance_buttons.items():
            if button.isChecked():
                return value
        return DEFAULT_APPEARANCE

    # -- mode & direct LLM internals ---------------------------------------

    def _on_mode_toggled(self, checked: bool) -> None:
        if not checked:
            return
        self._apply_mode_visibility()

    def _apply_mode_visibility(self) -> None:
        is_direct = self.selected_mode() == MODE_DIRECT
        self.direct_settings_card.setVisible(is_direct)
        self.advanced_remote.setVisible(is_direct)
        self.mode_remote_radio.setVisible(not is_direct)
        self.category_buttons[2].setVisible(not is_direct)
        token_index = self.category_combo.findData(2)
        if is_direct and token_index >= 0:
            self.category_combo.removeItem(token_index)
        elif not is_direct and token_index < 0:
            self.category_combo.insertItem(2, strings.SETTINGS_CREDENTIAL_SECTION_TITLE, 2)
        # Remote connection card stays visible when remote mode is selected, or
        # when it is currently reporting a validation error.
        self.connection_card.setVisible((not is_direct) or self.base_url_error.is_showing())

    def _show_model_address(self, visible: bool) -> None:
        self.address_label.setVisible(visible)
        self.llm_base_url_edit.setVisible(visible)
        self.address_toggle.setText(
            strings.SETTINGS_HIDE_MODEL_ADDRESS if visible else strings.SETTINGS_EDIT_MODEL_ADDRESS
        )

    def _sync_model_address(self, *, editing: bool = False) -> None:
        preset = provider_preset_spec(self.llm_provider_combo.currentData())
        url = self.llm_base_url_edit.text().strip()
        required = preset.key == "custom" or bool(url and url != preset.default_base_url)
        self.llm_model_edit.setPlaceholderText(preset.default_model or strings.FIRST_RUN_DIRECT_MODEL_PLACEHOLDER)
        self.llm_base_url_edit.setPlaceholderText(preset.default_base_url or strings.SETTINGS_CUSTOM_ADDRESS_HINT)
        self.address_toggle.setVisible(not required)
        # Typing the last character of a preset URL must not hide the focused edit.
        visible = required or (editing and self.address_toggle.isChecked())
        self.address_toggle.setChecked(visible)
        self._show_model_address(visible)

    def _on_llm_provider_changed(self) -> None:
        # Changing providers always discards the pending secret. Going back
        # to the configured profile restores its actual endpoint and model.
        self.llm_api_key_edit.clear()
        original = self.llm_provider_combo.currentData() == provider_preset_key(self._config.llm_provider_preset)
        self.llm_base_url_edit.setText((self._config.llm_base_url or "") if original else "")
        self.llm_model_edit.setText((self._config.llm_model or "") if original else "")
        self.llm_base_url_error.clear()
        self.llm_model_error.clear()
        mark_field_invalid(self.llm_base_url_edit, False)
        mark_field_invalid(self.llm_model_edit, False)
        self._sync_model_address()
        self._refresh_llm_key_status()

    def _on_llm_base_url_changed(self) -> None:
        self._sync_model_address(editing=True)
        self.llm_base_url_error.clear()
        mark_field_invalid(self.llm_base_url_edit, False)
        if self.llm_api_key_edit.text().strip():
            origin = self._llm_credential_origin()
            if self._llm_key_origin is None:
                self._llm_key_origin = origin
            elif self._llm_key_origin != origin:
                self.llm_api_key_edit.clear()
        self.llm_key_banner.clear()
        self._refresh_llm_key_status()

    def _on_llm_model_changed(self) -> None:
        self.llm_model_error.clear()
        mark_field_invalid(self.llm_model_edit, False)

    def _on_llm_api_key_changed(self) -> None:
        self._llm_key_origin = self._llm_credential_origin() if self.llm_api_key_edit.text().strip() else None

    def _llm_credential_origin(self) -> str | None:
        candidate, _, _ = self._effective_llm_fields()
        if not candidate or not usable_base_url(candidate):
            return None
        return credential_origin(candidate)

    def _refresh_llm_key_status(self) -> None:
        origin = self._llm_credential_origin()
        if origin is None:
            self.llm_key_status_label.setText(strings.SETTINGS_DIRECT_LLM_KEY_STATUS_MISSING)
            self.forget_llm_key_button.setEnabled(False)
            return
        try:
            stored = read_llm_api_key(origin=origin) is not None
        except CredentialStoreUnavailable:
            self.llm_key_status_label.setText(strings.SETTINGS_DIRECT_LLM_KEY_STATUS_UNKNOWN)
            self.forget_llm_key_button.setEnabled(False)
            return
        self.llm_key_status_label.setText(
            strings.SETTINGS_DIRECT_LLM_KEY_STATUS_STORED
            if stored
            else strings.SETTINGS_DIRECT_LLM_KEY_STATUS_MISSING
        )
        self.forget_llm_key_button.setEnabled(stored)

    def _on_forget_llm_key_clicked(self) -> None:
        origin = self._llm_credential_origin()
        if origin is None:
            self.show_llm_base_url_error(strings.FIRST_RUN_DIRECT_INVALID_BASE_URL)
            return
        question = QMessageBox(self)
        question.setWindowTitle(strings.CONFIRM_FORGET_LLM_KEY_TITLE)
        question.setText(strings.CONFIRM_FORGET_LLM_KEY_MESSAGE)
        question.setIcon(QMessageBox.Icon.Question)
        question.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        question.button(QMessageBox.StandardButton.Yes).setText(strings.DIALOG_YES_BUTTON)
        question.button(QMessageBox.StandardButton.No).setText(strings.DIALOG_NO_BUTTON)
        question.setDefaultButton(QMessageBox.StandardButton.No)
        if question.exec() != QMessageBox.StandardButton.Yes:
            return
        try:
            delete_llm_api_key(origin=origin)
        except CredentialStoreUnavailable:
            self.llm_key_banner.show_message(
                strings.LLM_KEY_FORGET_ERROR_MESSAGE, SEVERITY_DANGER
            )
            return
        self.llm_credential_modified = True
        self.llm_key_banner.clear()
        self._refresh_llm_key_status()
        self.llmCredentialChanged.emit(origin)

    # -- local dictionary internals ----------------------------------------

    def _effective_bootstrap(self) -> ManagedDictionary:
        if self._dictionary_bootstrap is None:
            self._dictionary_bootstrap = ManagedDictionary()
            self._dictionary_bootstrap.add_progress_listener(
                self._bridge.progressReceived.emit
            )
            self._listener_attached = True
        return self._dictionary_bootstrap

    def _refresh_dictionary_status(self) -> None:
        bootstrap = self._dictionary_bootstrap
        if bootstrap is None:
            self._render_dictionary_snapshot(DictionarySnapshot())
            return
        self._render_dictionary_snapshot(bootstrap.snapshot())

    def _render_dictionary_snapshot(self, snapshot: DictionarySnapshot) -> None:
        self.dictionary_status_value.setText(
            describe_dictionary_snapshot(
                snapshot,
                self._download_detail if snapshot.state == STATE_DOWNLOADING else "",
            )
        )
        # Keep the active dictionary visible during an update, even if the update fails.
        for row in range(1, self._dictionary_form.rowCount()):
            self._dictionary_form.setRowVisible(row, snapshot.terms_ready)
        if snapshot.revision:
            self.dictionary_revision_value.setText(snapshot.revision[:16])
            self.dictionary_revision_value.setToolTip(snapshot.revision)
        else:
            self.dictionary_revision_value.setText(strings.STATUS_UNKNOWN_VALUE)
            self.dictionary_revision_value.setToolTip("")
        self.dictionary_game_version_value.setText(
            snapshot.source_game_version or strings.STATUS_UNKNOWN_VALUE
        )
        self.dictionary_knowledge_value.setText(
            strings.STATUS_BAR_LOCAL_DICT_READY_WORD
            if snapshot.knowledge_ready
            else strings.STATUS_BAR_LOCAL_DICT_UNREADY_WORD
        )
        if snapshot.terms_ready and snapshot.terms_db is not None:
            # _render_dictionary_snapshot runs on every download-progress
            # event; the count only changes with the database itself, so key
            # the SQLite read by (path, revision) instead of re-querying per
            # progress tick.
            count_key = (str(snapshot.terms_db), snapshot.revision)
            if count_key != self._term_count_key:
                self._term_count_key = count_key
                self._refresh_term_count(snapshot.terms_db)
        else:
            self._term_count_key = None
            self.dictionary_term_count_value.setText(strings.STATUS_UNKNOWN_VALUE)

        running = snapshot.preparing
        busy = running or self._dict_task is not None
        if busy:
            self.dictionary_progress.start()
        else:
            self.dictionary_progress.stop()
        bootstrap = self._dictionary_bootstrap
        available = bootstrap is not None and bootstrap.owner is not None
        if not available:
            self.dictionary_status_value.setText("切换到本机直连模式后可管理本地词库。")
        self.update_dictionary_button.setText(
            "重新连接" if bootstrap is not None and bootstrap.disconnected else strings.SETTINGS_DICTIONARY_UPDATE_BUTTON
        )
        self.update_dictionary_button.setEnabled(available and not busy)
        self.rebuild_dictionary_button.setEnabled(available and not busy)
        self.import_dictionary_button.setEnabled(available and not busy)
        self.cancel_dictionary_button.setVisible(running)

    def _refresh_term_count(self, terms_db: Path) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            count = ManagedDictionary.read_term_count(terms_db)
            self.dictionary_term_count_value.setText(
                str(count) if count is not None else strings.STATUS_UNKNOWN_VALUE
            )
            return

        async def _load() -> None:
            count = await asyncio.to_thread(
                ManagedDictionary.read_term_count, terms_db
            )
            self.dictionary_term_count_value.setText(
                str(count) if count is not None else strings.STATUS_UNKNOWN_VALUE
            )

        if self._term_count_task is not None and not self._term_count_task.done():
            self._term_count_task.cancel()
        self._term_count_task = asyncio.ensure_future(_load())

    def _on_bootstrap_progress(self, progress: BootstrapProgress) -> None:
        if self.core_settings is not None:
            self.core_settings.refresh_running()
        # Same live download readout as the first-run dialog: the latest
        # Core-reported counts ride here, cleared once downloading ends.
        if progress.state == STATE_DOWNLOADING and progress.fraction is not None:
            self._download_detail = progress.message or ""
        else:
            self._download_detail = ""
        if progress.state == STATE_CANCELLED:
            self.dictionary_progress.stop()
            self.cancel_dictionary_button.setVisible(False)
            self.update_dictionary_button.setEnabled(True)
            self.rebuild_dictionary_button.setEnabled(True)
            self.import_dictionary_button.setEnabled(True)
            self.dictionary_banner.show_message(
                strings.DICTIONARY_STATE_CANCELLED, SEVERITY_INFO
            )
        self._refresh_dictionary_status()

    def _on_mirror_prefix_changed(self) -> None:
        self.mirror_prefix_error.clear()
        mark_field_invalid(self.mirror_prefix_edit, False)

    def _validate_mirror_prefix(self) -> tuple[bool, str | None]:
        raw = self.mirror_prefix_edit.text().strip()
        if not raw:
            return True, None
        if not usable_mirror_prefix(raw):
            self.show_mirror_prefix_error(strings.DICTIONARY_MIRROR_PREFIX_INVALID)
            return False, None
        return True, normalize_mirror_prefix(raw)

    def _focus_dictionary_page(self) -> None:
        # Disabling the focused action otherwise tabs into the mirror field
        # and scrolls the retry controls out of view on small windows.
        self.scroll_area.setFocus(Qt.FocusReason.OtherFocusReason)

    def _on_update_dictionary_clicked(self, *, force: bool) -> None:
        if self._dict_task is not None:
            return
        bootstrap = self._effective_bootstrap()
        if not force and bootstrap.disconnected:
            self.dictionary_banner.clear()
            self._dict_task = bootstrap.reconnect()
            if self._dict_task is not None:
                self._dict_task.add_done_callback(self._finish_reconnect)
                self._refresh_dictionary_status()
                self.dictionary_status_value.setText(strings.DICTIONARY_RECONNECTING)
            return
        ok, mirror_prefix = self._validate_mirror_prefix()
        if not ok:
            return
        self.dictionaryUpdateRequested.emit()
        self.dictionary_banner.clear()
        self.dictionary_progress.start()
        self.update_dictionary_button.setEnabled(False)
        self.rebuild_dictionary_button.setEnabled(False)
        self.import_dictionary_button.setEnabled(False)
        self.cancel_dictionary_button.setVisible(True)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            snapshot = asyncio.run(
                bootstrap.update(force=force, base_url_prefix=mirror_prefix)
            )
            self._finish_dictionary_update(snapshot)
        else:
            self._dict_task = asyncio.ensure_future(
                self._run_dictionary_update(
                    bootstrap, force=force, base_url_prefix=mirror_prefix
                )
            )

    def _finish_reconnect(self, task: asyncio.Task) -> None:
        if not self._disposed and task is self._dict_task:
            self._dict_task = None
            self._refresh_dictionary_status()

    async def _run_dictionary_update(
        self,
        bootstrap: ManagedDictionary,
        *,
        force: bool,
        base_url_prefix: str | None = None,
    ) -> None:
        try:
            snapshot = await bootstrap.update(
                force=force, base_url_prefix=base_url_prefix
            )
        except asyncio.CancelledError:
            return
        else:
            if not self._disposed:
                self._finish_dictionary_update(snapshot)
        finally:
            self._dict_task = None
            if not self._disposed:
                self._refresh_dictionary_status()

    def _finish_dictionary_update(self, snapshot: DictionarySnapshot) -> None:
        self._render_dictionary_snapshot(snapshot)
        if snapshot.terms_ready:
            self.dictionaryChanged.emit()

    def _on_cancel_dictionary_clicked(self) -> None:
        if self._dictionary_bootstrap is not None:
            self._dictionary_bootstrap.cancel_update()

    def _on_import_dictionary_clicked(self) -> None:
        chosen, _selected_filter = QFileDialog.getOpenFileName(
            self,
            strings.SETTINGS_DICTIONARY_IMPORT_TITLE,
            "",
            strings.SETTINGS_DICTIONARY_IMPORT_FILTER,
        )
        if not chosen:
            return
        self._focus_dictionary_page()
        self.import_dictionary_file(Path(chosen))

    def import_dictionary_file(self, source: Path) -> None:
        """Import a local ``terms.db`` read-only via ``ManagedDictionary``."""
        if self._dict_task is not None:
            return
        bootstrap = self._effective_bootstrap()
        self.dictionary_banner.clear()
        self.dictionary_progress.start()
        self.update_dictionary_button.setEnabled(False)
        self.rebuild_dictionary_button.setEnabled(False)
        self.import_dictionary_button.setEnabled(False)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            try:
                snapshot = asyncio.run(bootstrap.import_terms_db(source))
            except (DictionaryImportError, OSError) as exc:
                self._finish_dictionary_import_error(exc)
            else:
                self._finish_dictionary_import(snapshot)
        else:
            self._dict_task = asyncio.ensure_future(
                self._run_dictionary_import(bootstrap, source)
            )

    async def _run_dictionary_import(
        self, bootstrap: ManagedDictionary, source: Path
    ) -> None:
        owner = bootstrap.owner
        try:
            snapshot = await bootstrap.import_terms_db(source)
        except (DictionaryImportError, OSError) as exc:
            if not self._disposed:
                self._finish_dictionary_import_error(exc)
            elif owner is not None and owner.active and owner.manager.running:
                # A rejected import has no Core status event. Keep the
                # failure available when settings are opened again.
                bootstrap.fail(strings.DICTIONARY_IMPORT_RETRY)
        else:
            if not self._disposed:
                self._finish_dictionary_import(snapshot)
        finally:
            self._dict_task = None
            if not self._disposed:
                self._refresh_dictionary_status()

    def _finish_dictionary_import(self, snapshot: DictionarySnapshot) -> None:
        self._render_dictionary_snapshot(snapshot)
        short_rev = (snapshot.revision or strings.STATUS_UNKNOWN_VALUE)[:16]
        template = (
            strings.SETTINGS_DICTIONARY_IMPORT_SUCCESS_WITH_KB
            if snapshot.knowledge_ready
            else strings.SETTINGS_DICTIONARY_IMPORT_SUCCESS
        )
        self.dictionary_banner.show_message(
            template.format(revision=short_rev),
            SEVERITY_INFO,
        )
        self.dictionaryChanged.emit()

    def _finish_dictionary_import_error(self, exc: BaseException) -> None:
        self._refresh_dictionary_status()
        self.dictionary_banner.show_message(
            strings.SETTINGS_DICTIONARY_IMPORT_FAILED.format(error=str(exc)),
            SEVERITY_DANGER,
        )

    # -- remote credential internals ---------------------------------------

    def _credential_origin(self) -> str | None:
        candidate = self.base_url_edit.text().strip()
        if not candidate or not usable_base_url(candidate):
            return None
        return credential_origin(candidate)

    def _refresh_credential_status(self) -> None:
        try:
            stored = call_with_origin(read_token, origin=self._credential_origin()) is not None
        except CredentialStoreUnavailable:
            self.credential_status_label.setText(strings.SETTINGS_TOKEN_STATUS_UNKNOWN)
            self.enter_token_button.setText(strings.SETTINGS_ENTER_TOKEN_BUTTON)
            return
        self.credential_status_label.setText(
            strings.SETTINGS_TOKEN_STATUS_STORED
            if stored
            else strings.SETTINGS_TOKEN_STATUS_MISSING
        )
        self.enter_token_button.setText(
            strings.SETTINGS_CHANGE_TOKEN_BUTTON
            if stored
            else strings.SETTINGS_ENTER_TOKEN_BUTTON
        )

    def _on_base_url_changed(self) -> None:
        self._clear_base_url_error()
        self._refresh_credential_status()

    def _clear_base_url_error(self) -> None:
        self.base_url_error.clear()
        mark_field_invalid(self.base_url_edit, False)

    def _on_appearance_toggled(self, checked: bool, chosen: str) -> None:
        if not checked:
            return
        if self._preview_restore is None:
            self._preview_restore = theme.current_preference()
        theme.apply_theme(QApplication.instance(), chosen)

    def _restore_initial_appearance(self) -> None:
        if self._preview_restore is not None:
            theme.apply_theme(QApplication.instance(), self._preview_restore)
            self._preview_restore = None

    def _on_enter_token_clicked(self) -> None:
        origin = self._credential_origin()
        if origin is None:
            self.show_base_url_error(strings.SETTINGS_INVALID_BASE_URL_MESSAGE)
            return
        dialog = TokenDialog(self)
        while True:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            token = dialog.token()
            if not token:
                return
            try:
                call_with_origin(store_token, token, origin=origin)
            except (CredentialStoreUnavailable, ValueError):
                dialog.show_store_error(strings.CREDENTIAL_STORE_ERROR_MESSAGE)
                continue
            break
        self.credential_modified = True
        self.credential_banner.clear()
        self._refresh_credential_status()
        self.credentialChanged.emit(origin)

    def _on_forget_token_clicked(self) -> None:
        origin = self._credential_origin()
        if origin is None:
            self.show_base_url_error(strings.SETTINGS_INVALID_BASE_URL_MESSAGE)
            return
        question = QMessageBox(self)
        question.setWindowTitle(strings.CONFIRM_FORGET_TOKEN_TITLE)
        question.setText(strings.CONFIRM_FORGET_TOKEN_MESSAGE)
        question.setIcon(QMessageBox.Icon.Question)
        question.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        question.button(QMessageBox.StandardButton.Yes).setText(
            strings.DIALOG_YES_BUTTON
        )
        question.button(QMessageBox.StandardButton.No).setText(
            strings.DIALOG_NO_BUTTON
        )
        question.setDefaultButton(QMessageBox.StandardButton.No)
        confirm = question.exec()
        if confirm == QMessageBox.StandardButton.Yes:
            try:
                call_with_origin(delete_token, origin=origin)
            except CredentialStoreUnavailable:
                self.credential_banner.show_message(
                    strings.CREDENTIAL_STORE_FORGET_ERROR_MESSAGE, SEVERITY_DANGER
                )
                return
            self.credential_modified = True
            self.credential_banner.clear()
            self._refresh_credential_status()
            self.credentialChanged.emit(origin)

    def _on_accepted(self) -> None:
        """Validate edited settings and persist any newly entered LLM API key."""
        self._clear_base_url_error()
        self.llm_base_url_error.clear()
        mark_field_invalid(self.llm_base_url_edit, False)
        self.llm_model_error.clear()
        mark_field_invalid(self.llm_model_edit, False)
        self.mirror_prefix_error.clear()
        mark_field_invalid(self.mirror_prefix_edit, False)
        self.llm_key_banner.clear()

        # Validate remote base URL when entered or when clearing an existing
        # configured remote address in remote mode.
        candidate = self.base_url_edit.text().strip()
        clearing_remote = (
            self.selected_mode() == MODE_REMOTE
            and not candidate
            and self._config.base_url is not None
        )
        if candidate or clearing_remote:
            if not usable_base_url(candidate):
                self.show_base_url_error(strings.SETTINGS_INVALID_BASE_URL_MESSAGE)
                return
            if self._validator is not None:
                message = self._validator(candidate)
                if message:
                    self.show_base_url_error(message)
                    return

        # Validate direct LLM settings when entered.
        llm_url, llm_model, supplied = self._effective_llm_fields()
        entered_llm_key = self.llm_api_key_edit.text().strip()

        if supplied and not usable_base_url(llm_url):
            self.show_llm_base_url_error(strings.FIRST_RUN_DIRECT_INVALID_BASE_URL)
            return
        if supplied and not usable_llm_model(llm_model):
            self.show_llm_model_error(
                strings.FIRST_RUN_DIRECT_MODEL_INVALID if llm_model else strings.FIRST_RUN_DIRECT_MODEL_REQUIRED
            )
            return
        ok_mirror, _mirror = self._validate_mirror_prefix()
        if not ok_mirror:
            return
        if entered_llm_key:
            origin = self._llm_credential_origin()
            if origin is None:
                self.show_llm_base_url_error(strings.FIRST_RUN_DIRECT_INVALID_BASE_URL)
                return
            try:
                store_llm_api_key(entered_llm_key, origin=origin)
            except (CredentialStoreUnavailable, ValueError):
                self._select_category(1)
                self.direct_settings_card.setVisible(True)
                self.llm_key_banner.show_message(
                    strings.LLM_KEY_STORE_ERROR_MESSAGE, SEVERITY_DANGER
                )
                return
            self.llm_credential_modified = True
            self._accepted_config = self.result_config()
            self.llm_api_key_edit.clear()
            self._refresh_llm_key_status()
            self.llmCredentialChanged.emit(origin)

        self.accept()
