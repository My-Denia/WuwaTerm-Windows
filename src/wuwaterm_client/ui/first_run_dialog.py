"""Dual-mode onboarding dialog: direct managed Core (default) or remote Core pairing.

Defaults to single-machine direct mode (DeepSeek / OpenAI / custom OpenAI-compatible
endpoint, API key stored in ``llm-api-key@<origin>``, live connectivity probe and
staged ``ManagedDictionary`` initialization), alongside the remote Core pairing flow.
Cancelling the dialog cancels any bootstrap task owned by this dialog.
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QRadioButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import strings
from ..api import SUPPORTED_API_VERSIONS, ApiClient, MetaResult
from ..config import (
    DEFAULT_LLM_PROVIDER_PRESET,
    LLM_PROVIDER_PRESETS,
    MODE_DIRECT,
    MODE_REMOTE,
    normalize_mirror_prefix,
    provider_preset_key,
    provider_preset_spec,
    usable_base_url,
    usable_llm_model,
    usable_mirror_prefix,
)
from ..credentials import (
    CredentialStoreUnavailable,
    call_with_origin,
    credential_origin,
    has_llm_api_key,
    has_token,
    read_llm_api_key,
    read_token,
)
from ..errors import ClientError
from ..managed_client import ManagedDictionary
from ..services.dictionary_bootstrap import (
    STATE_ADOPTING,
    STATE_BUILDING_KNOWLEDGE,
    STATE_BUILDING_TERMS,
    STATE_CANCELLED,
    STATE_DOWNLOADING,
    STATE_ERROR,
    STATE_READY,
    STATE_UNREADY,
    BootstrapProgress,
    DictionaryImportError,
    DictionarySnapshot,
)
from . import error_presentation
from .components import (
    PROVIDER_LABELS,
    Banner,
    BootstrapBridge,
    ChevronComboBox,
    FieldError,
    ProgressLine,
    clear_field_error,
    fit_to_workspace,
    make_button,
    make_card,
    make_label,
    make_scroll_area,
    show_field_error,
)
from .error_presentation import SEVERITY_DANGER, SEVERITY_INFO, SEVERITY_WARN
from .token_dialog import TokenField

BaseUrlValidator = Callable[[str], "str | None"]
ConnectionTester = Callable[[str, str], Awaitable[MetaResult]]


@dataclasses.dataclass(frozen=True)
class LlmTestOutcome:
    """Result of a live OpenAI-compatible model endpoint probe."""

    ok: bool
    message: str
    severity: str = SEVERITY_INFO


LlmConnectionTester = Callable[[str, str, str], Awaitable[LlmTestOutcome]]

PAIRING_PREFERRED_MINIMUM = (520, 440)
PAIRING_DEFAULT_SIZE = (600, 500)
PAIRING_ABSOLUTE_MINIMUM = (320, 240)

_DATA_SOURCE_NETWORK_LABELS = frozenset(
    {
        "DataSourceError: download timed out",
        "DataSourceError: could not connect to the download server",
        "DataSourceError: download failed with an HTTP error",
    }
)
_DATA_SOURCE_LABEL_MAP = {
    "DataSourceError: downloaded data failed validation": strings.DICTIONARY_VALIDATION_RETRY,
    "DataSourceError: download was interrupted": strings.DICTIONARY_DOWNLOAD_INTERRUPTED,
}
_PASSTHROUGH_DICT_ERRORS = frozenset(
    {
        strings.DICTIONARY_IMPORT_RETRY,
        strings.DICTIONARY_CORE_DISCONNECTED,
        strings.DICTIONARY_DIRECT_REQUIRED,
        strings.ERROR_MSG_UNSUPPORTED_CORE,
    }
)


async def _default_test_connection(base_url: str, token: str) -> MetaResult:
    client = ApiClient(base_url, token_provider=lambda: token)
    try:
        return await client.get_meta()
    finally:
        await client.aclose()


def _extract_model_ids(payload: object) -> list[str] | None:
    """Extract non-empty model IDs from a standard OpenAI ``/models`` response."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return None
    ids = [
        item["id"].strip()
        for item in payload["data"]
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip()
    ]
    return ids or None


def _http_probe_failure(status_code: int) -> LlmTestOutcome:
    if status_code in (401, 403):
        return LlmTestOutcome(
            False, strings.FIRST_RUN_DIRECT_TEST_AUTH_ERROR.format(status=status_code), SEVERITY_DANGER
        )
    return LlmTestOutcome(
        False, strings.FIRST_RUN_DIRECT_TEST_HTTP_ERROR.format(status=status_code), SEVERITY_WARN
    )


async def _default_test_llm_connection(
    base_url: str,
    model: str,
    api_key: str,
    *,
    _test_transport: httpx.AsyncBaseTransport | None = None,
) -> LlmTestOutcome:
    """Verify an OpenAI-compatible endpoint with the lowest-cost authenticated call."""
    if not usable_base_url(base_url):
        return LlmTestOutcome(False, strings.FIRST_RUN_DIRECT_INVALID_BASE_URL, SEVERITY_DANGER)
    root = base_url.strip().rstrip("/")
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    try:
        context = await asyncio.to_thread(httpx.create_ssl_context)
        async with httpx.AsyncClient(
            timeout=15.0, follow_redirects=False, verify=context, transport=_test_transport
        ) as client:
            response = await client.get(f"{root}/models", headers=headers)
            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                model_ids = _extract_model_ids(payload)
                if model_ids is None:
                    return LlmTestOutcome(True, strings.FIRST_RUN_DIRECT_TEST_ENDPOINT_REACHABLE, SEVERITY_INFO)
                if model in model_ids:
                    return LlmTestOutcome(
                        True, strings.FIRST_RUN_DIRECT_TEST_SUCCESS.format(model=model), SEVERITY_INFO
                    )
                return LlmTestOutcome(
                    False, strings.FIRST_RUN_DIRECT_TEST_MODEL_NOT_FOUND.format(model=model), SEVERITY_WARN
                )
            if response.status_code in (404, 405):
                probe = await client.post(
                    f"{root}/chat/completions",
                    headers=headers,
                    json={"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1},
                )
                if probe.status_code == 200:
                    return LlmTestOutcome(
                        True, strings.FIRST_RUN_DIRECT_TEST_SUCCESS.format(model=model), SEVERITY_INFO
                    )
                return _http_probe_failure(probe.status_code)
            return _http_probe_failure(response.status_code)
    except httpx.TimeoutException:
        return LlmTestOutcome(False, strings.FIRST_RUN_DIRECT_TEST_TIMEOUT, SEVERITY_WARN)
    except httpx.HTTPError:
        return LlmTestOutcome(False, strings.FIRST_RUN_DIRECT_TEST_OFFLINE, SEVERITY_WARN)


def _dictionary_failure_detail(error: str | None) -> str:
    if error in _PASSTHROUGH_DICT_ERRORS:
        return error
    label = (error or "").partition(" (")[0]
    if label in _DATA_SOURCE_NETWORK_LABELS:
        return strings.DICTIONARY_NETWORK_RETRY
    if match := re.fullmatch(r"DataSourceError: download failed with HTTP ([1-5][0-9]{2})", label):
        return strings.DICTIONARY_HTTP_RETRY.format(status=match[1])
    return _DATA_SOURCE_LABEL_MAP.get(label, strings.DICTIONARY_SOURCE_RETRY)


def describe_dictionary_snapshot(snapshot: DictionarySnapshot, download_detail: str = "") -> str:
    """User-facing one-line summary of the local dictionary state."""
    if snapshot.waiting_for_peer:
        return strings.DICTIONARY_BUSY_RETRY if snapshot.terms_ready else strings.DICTIONARY_PEER_PREPARING
    if snapshot.state == STATE_ADOPTING:
        return strings.DICTIONARY_ADOPTING
    if snapshot.state == STATE_DOWNLOADING:
        return f"{strings.DICTIONARY_STATE_DOWNLOADING} {download_detail}" if download_detail else strings.DICTIONARY_STATE_DOWNLOADING
    if snapshot.state == STATE_BUILDING_TERMS:
        return strings.DICTIONARY_STATE_BUILDING_TERMS
    if snapshot.state == STATE_BUILDING_KNOWLEDGE:
        return strings.DICTIONARY_STATE_BUILDING_KNOWLEDGE
    if snapshot.state == STATE_ERROR:
        error = _dictionary_failure_detail(snapshot.error)
        template = strings.DICTIONARY_STATE_ERROR_KEEPING_ACTIVE if snapshot.terms_ready else strings.DICTIONARY_STATE_ERROR
        return template.format(error=error)
    if snapshot.knowledge_ready:
        return strings.DICTIONARY_STATE_READY
    if snapshot.terms_ready:
        return strings.DICTIONARY_STATE_READY_TERMS_ONLY
    return strings.DICTIONARY_STATE_UNREADY


class FirstRunDialog(QDialog):
    """Dual-mode onboarding wizard: direct mode (default) and remote Core pairing."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        initial_mode: str | None = None,
        initial_base_url: str | None = None,
        initial_llm_provider_preset: str = DEFAULT_LLM_PROVIDER_PRESET,
        initial_llm_base_url: str | None = None,
        initial_llm_model: str | None = None,
        initial_dictionary_mirror_prefix: str | None = None,
        validator: BaseUrlValidator | None = None,
        connection_tester: ConnectionTester | None = None,
        llm_connection_tester: LlmConnectionTester | None = None,
        dictionary_bootstrap: ManagedDictionary | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(strings.FIRST_RUN_DIRECT_HEADLINE)
        self._validator = validator
        self._connection_tester = connection_tester or _default_test_connection
        self._llm_connection_tester = llm_connection_tester or _default_test_llm_connection
        self._dictionary_bootstrap = dictionary_bootstrap
        self.pending_import: Path | None = None
        self._test_task: asyncio.Task | None = None
        self._test_generation = 0
        self._bootstrap_task: asyncio.Task | None = None
        self._download_detail = ""
        self._import_task: asyncio.Task | None = None
        self._importing_dictionary = False
        self._bootstrap_started_by_dialog = False
        self._accepted_local_only = False
        self._stored_custom_profile = initial_llm_provider_preset
        self._llm_key_origin: str | None = None
        self._bridge = BootstrapBridge(self)
        self._bridge.progressReceived.connect(self._on_bootstrap_progress)
        self._listener_attached = False

        body = QWidget(self)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(10)

        self._headline = make_label(
            strings.FIRST_RUN_DIRECT_HEADLINE, body, object_name="pageTitle", word_wrap=True
        )

        # -- mode selector -------------------------------------------------
        mode_card = QFrame(body)
        mode_card.setObjectName("card")
        mode_layout = QHBoxLayout(mode_card)
        mode_layout.setContentsMargins(0, 0, 0, 0)
        mode_layout.setSpacing(6)
        mode_caption = make_label(strings.FIRST_RUN_MODE_LABEL, mode_card, object_name="cardTitle")
        self.direct_mode_radio = QRadioButton(strings.MODE_DIRECT_LABEL, mode_card)
        self.remote_mode_radio = QRadioButton(strings.MODE_REMOTE_LABEL, mode_card)
        self._mode_group = QButtonGroup(self)
        self._mode_group.addButton(self.direct_mode_radio)
        self._mode_group.addButton(self.remote_mode_radio)
        self.advanced_remote = make_button(
            strings.ADVANCED_REMOTE, mode_card, object_name="linkButton", clicked=self.remote_mode_radio.click
        )
        mode_layout.addWidget(mode_caption)
        mode_layout.addStretch(1)
        for widget in (self.advanced_remote, self.direct_mode_radio, self.remote_mode_radio):
            mode_layout.addWidget(widget)

        # -- direct mode page ----------------------------------------------
        direct_page = QWidget(body)
        direct_layout = QVBoxLayout(direct_page)
        direct_layout.setContentsMargins(0, 0, 0, 0)
        direct_layout.setSpacing(8)

        direct_message = make_label(strings.FIRST_RUN_DIRECT_MESSAGE, direct_page, word_wrap=True)
        direct_storage_note = make_label(
            strings.FIRST_RUN_DIRECT_STORAGE_NOTE, direct_page, object_name="emptySubtitle", word_wrap=True
        )

        self.llm_provider_combo = ChevronComboBox(direct_page)
        for spec in LLM_PROVIDER_PRESETS:
            self.llm_provider_combo.addItem(PROVIDER_LABELS[spec.key], spec.key)
        provider_label = make_label(
            strings.FIRST_RUN_DIRECT_PROVIDER_LABEL, direct_page, buddy=self.llm_provider_combo
        )

        self.llm_base_url_edit = QLineEdit(direct_page)
        self.llm_base_url_edit.setPlaceholderText(strings.FIRST_RUN_DIRECT_BASE_URL_PLACEHOLDER)
        llm_url_label = make_label(
            strings.FIRST_RUN_DIRECT_BASE_URL_LABEL, direct_page, buddy=self.llm_base_url_edit
        )
        self.llm_base_url_error = FieldError(direct_page)

        self.llm_model_edit = QLineEdit(direct_page)
        self.llm_model_edit.setPlaceholderText(strings.FIRST_RUN_DIRECT_MODEL_PLACEHOLDER)
        llm_model_label = make_label(
            strings.FIRST_RUN_DIRECT_MODEL_LABEL, direct_page, buddy=self.llm_model_edit
        )
        self.llm_model_error = FieldError(direct_page)

        self._llm_key_field = TokenField(direct_page)
        self.llm_api_key_edit = self._llm_key_field.edit
        self.llm_api_key_edit.setPlaceholderText(strings.FIRST_RUN_DIRECT_API_KEY_PLACEHOLDER)
        llm_key_label = make_label(
            strings.FIRST_RUN_DIRECT_API_KEY_LABEL, direct_page, buddy=self.llm_api_key_edit
        )
        self._existing_llm_key_note = make_label(
            strings.FIRST_RUN_DIRECT_EXISTING_KEY_NOTE,
            direct_page,
            object_name="secondaryText",
            word_wrap=True,
            visible=False,
        )

        # Local dictionary bootstrap progress card
        dict_card, dict_layout = make_card(strings.FIRST_RUN_DIRECT_DICT_SECTION, direct_page, spacing=6)
        self.dictionary_status_label = make_label(strings.DICTIONARY_STATE_UNREADY, dict_card, word_wrap=True)
        self.dictionary_progress = ProgressLine(dict_card)
        self.dictionary_banner = Banner(dict_card)

        dict_action_row = QHBoxLayout()
        dict_action_row.setContentsMargins(0, 0, 0, 0)
        dict_action_row.setSpacing(8)
        self.dictionary_import_button = make_button(
            strings.FIRST_RUN_DIRECT_DICT_IMPORT_BUTTON,
            dict_card,
            object_name="secondaryButton",
            clicked=self._on_import_dictionary_clicked,
        )
        self.dictionary_retry_button = make_button(
            strings.FIRST_RUN_DIRECT_DICT_RETRY_BUTTON,
            dict_card,
            object_name="secondaryButton",
            visible=False,
            clicked=self._on_retry_bootstrap_clicked,
        )
        self.dictionary_cancel_button = make_button(
            strings.FIRST_RUN_DIRECT_DICT_CANCEL_BUTTON,
            dict_card,
            object_name="secondaryButton",
            visible=False,
            clicked=self._on_cancel_bootstrap_clicked,
        )
        for btn in (self.dictionary_import_button, self.dictionary_retry_button, self.dictionary_cancel_button):
            dict_action_row.addWidget(btn)
        dict_action_row.addStretch(1)

        has_initial_mirror = bool((initial_dictionary_mirror_prefix or "").strip())
        self.mirror_toggle_button = make_button(
            strings.FIRST_RUN_DIRECT_MIRROR_TOGGLE_HIDE if has_initial_mirror else strings.FIRST_RUN_DIRECT_MIRROR_TOGGLE_SHOW,
            dict_card,
            object_name="linkButton",
            checkable=True,
        )
        self.mirror_toggle_button.setChecked(has_initial_mirror)
        self.mirror_toggle_button.toggled.connect(self._on_mirror_toggled)

        self.mirror_container = QWidget(dict_card)
        self.mirror_container.setVisible(has_initial_mirror)
        mirror_layout = QVBoxLayout(self.mirror_container)
        mirror_layout.setContentsMargins(0, 4, 0, 0)
        mirror_layout.setSpacing(4)
        self.mirror_prefix_edit = QLineEdit(initial_dictionary_mirror_prefix or "", self.mirror_container)
        self.mirror_prefix_edit.setPlaceholderText(strings.DICTIONARY_MIRROR_PREFIX_PLACEHOLDER)
        self.mirror_prefix_edit.textChanged.connect(self._on_mirror_prefix_changed)
        mirror_label = make_label(
            strings.DICTIONARY_MIRROR_PREFIX_LABEL, self.mirror_container, buddy=self.mirror_prefix_edit
        )
        mirror_hint = make_label(
            strings.DICTIONARY_MIRROR_PREFIX_HINT, self.mirror_container, object_name="secondaryText", word_wrap=True
        )
        self.mirror_prefix_error = FieldError(self.mirror_container)
        for widget in (mirror_label, self.mirror_prefix_edit, self.mirror_prefix_error, mirror_hint):
            mirror_layout.addWidget(widget)

        for widget in (self.dictionary_status_label, self.dictionary_progress, self.dictionary_banner):
            dict_layout.addWidget(widget)
        dict_layout.addLayout(dict_action_row)
        dict_layout.addWidget(self.mirror_toggle_button, 0, Qt.AlignmentFlag.AlignLeft)
        dict_layout.addWidget(self.mirror_container)

        self.model_toggle = make_button(
            strings.FIRST_RUN_MODEL_OPTION, direct_page, object_name="linkButton", checkable=True
        )
        self.model_toggle.toggled.connect(self._apply_mode_ui)
        self.model_fields = QWidget(direct_page)
        model_layout = QVBoxLayout(self.model_fields)
        model_layout.setContentsMargins(0, 0, 0, 0)
        for widget in (
            direct_storage_note,
            provider_label,
            self.llm_provider_combo,
            llm_url_label,
            self.llm_base_url_edit,
            self.llm_base_url_error,
            llm_model_label,
            self.llm_model_edit,
            self.llm_model_error,
            llm_key_label,
            self._llm_key_field,
            self._existing_llm_key_note,
        ):
            model_layout.addWidget(widget)

        direct_layout.addWidget(direct_message)
        direct_layout.addWidget(dict_card)
        direct_layout.addWidget(self.model_toggle, 0, Qt.AlignmentFlag.AlignLeft)
        direct_layout.addWidget(self.model_fields)
        direct_layout.addStretch(1)

        # -- remote mode page ----------------------------------------------
        remote_page = QWidget(body)
        remote_layout = QVBoxLayout(remote_page)
        remote_layout.setContentsMargins(0, 0, 0, 0)
        remote_layout.setSpacing(8)

        message_label = make_label(strings.FIRST_RUN_MESSAGE, remote_page, word_wrap=True)
        storage_note = make_label(
            strings.FIRST_RUN_STORAGE_NOTE, remote_page, object_name="emptySubtitle", word_wrap=True
        )
        self.base_url_edit = QLineEdit(initial_base_url or "", remote_page)
        self.base_url_edit.setPlaceholderText(strings.SETTINGS_BASE_URL_PLACEHOLDER)
        self.base_url_edit.textChanged.connect(self._on_base_url_changed)
        base_url_label = make_label(strings.SETTINGS_BASE_URL_LABEL, remote_page, buddy=self.base_url_edit)
        self.base_url_error = FieldError(remote_page)

        self._field = TokenField(remote_page)
        self.token_edit = self._field.edit
        self.token_edit.textChanged.connect(self._on_token_changed)
        field_label = make_label(strings.TOKEN_DIALOG_LABEL, remote_page, buddy=self.token_edit)
        self._existing_token_note = make_label(
            strings.FIRST_RUN_EXISTING_TOKEN_NOTE,
            remote_page,
            object_name="secondaryText",
            word_wrap=True,
            visible=False,
        )

        for widget in (
            message_label,
            storage_note,
            base_url_label,
            self.base_url_edit,
            self.base_url_error,
            field_label,
            self._field,
            self._existing_token_note,
        ):
            remote_layout.addWidget(widget)
        remote_layout.addStretch(1)

        self.mode_stack = QStackedWidget(body)
        self.mode_stack.addWidget(direct_page)
        self.mode_stack.addWidget(remote_page)

        self._progress = ProgressLine(body)
        self._banner = Banner(body)

        body_layout.addWidget(self._headline)
        body_layout.addWidget(mode_card)
        body_layout.addWidget(self.mode_stack, 1)
        body_layout.addWidget(self._progress)
        body_layout.addWidget(self._banner)

        self.scroll_area = make_scroll_area(body, self)

        self.quit_button = make_button(
            strings.FIRST_RUN_QUIT_BUTTON, self, object_name="secondaryButton", clicked=self.reject
        )
        self.later_button = self.quit_button
        self.test_connection_button = make_button(
            strings.FIRST_RUN_DIRECT_TEST_BUTTON,
            self,
            object_name="secondaryButton",
            clicked=self._on_test_connection_clicked,
        )
        self.continue_button = make_button(
            strings.FIRST_RUN_DIRECT_CONTINUE_BUTTON,
            self,
            object_name="primaryButton",
            clicked=self._on_continue_clicked,
        )
        self.continue_button.setDefault(True)
        self.local_only_button = make_button(
            strings.FIRST_RUN_DIRECT_LOCAL_ONLY_BUTTON,
            self,
            object_name="primaryButton",
            clicked=self._on_local_only_clicked,
        )

        button_row = QHBoxLayout()
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setSpacing(8)
        button_row.addWidget(self.quit_button)
        button_row.addStretch(1)
        for btn in (self.local_only_button, self.test_connection_button, self.continue_button):
            button_row.addWidget(btn)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        layout.addWidget(self.scroll_area, 1)
        layout.addLayout(button_row)

        # Initialize direct-mode fields from preset or saved values.
        preset_key = provider_preset_key(initial_llm_provider_preset)
        self.llm_provider_combo.setCurrentIndex(max(0, self.llm_provider_combo.findData(preset_key)))
        spec = provider_preset_spec(preset_key)
        self.llm_base_url_edit.setText(
            initial_llm_base_url if initial_llm_base_url is not None else spec.default_base_url
        )
        self.llm_model_edit.setText(
            initial_llm_model if initial_llm_model is not None else spec.default_model
        )

        self.llm_provider_combo.currentIndexChanged.connect(self._on_provider_changed)
        self.llm_base_url_edit.textChanged.connect(self._on_llm_base_url_changed)
        self.llm_model_edit.textChanged.connect(self._on_llm_model_changed)
        self.llm_api_key_edit.textChanged.connect(self._on_llm_key_changed)
        self.direct_mode_radio.toggled.connect(self._on_mode_toggled)
        self.remote_mode_radio.toggled.connect(self._on_mode_toggled)

        self.select_mode(MODE_REMOTE if initial_mode == MODE_REMOTE else MODE_DIRECT)

        if self._dictionary_bootstrap is not None:
            self._dictionary_bootstrap.add_progress_listener(self._bridge.progressReceived.emit)
            self._listener_attached = True
            self._render_dictionary_snapshot(self._dictionary_bootstrap.snapshot())

        fit_to_workspace(
            self, PAIRING_PREFERRED_MINIMUM, PAIRING_DEFAULT_SIZE, PAIRING_ABSOLUTE_MINIMUM
        )

    # -- public API --------------------------------------------------------

    def selected_mode(self) -> str:
        return MODE_REMOTE if self.remote_mode_radio.isChecked() else MODE_DIRECT

    def select_mode(self, mode: str) -> None:
        is_remote = mode == MODE_REMOTE
        for radio, checked in ((self.remote_mode_radio, is_remote), (self.direct_mode_radio, not is_remote)):
            radio.blockSignals(True)
            radio.setChecked(checked)
            radio.blockSignals(False)
        self._apply_mode_ui()

    def base_url(self) -> str:
        return self.base_url_edit.text().strip()

    def token(self) -> str:
        return self.token_edit.text().strip()

    def uses_existing_token(self) -> bool:
        return not self.token() and self._has_stored_token_for(self.base_url())

    def llm_provider_preset(self) -> str:
        key = self.llm_provider_combo.currentData() or "deepseek"
        if key == "custom" and provider_preset_key(self._stored_custom_profile) == "custom":
            return self._stored_custom_profile
        return provider_preset_spec(str(key)).core_profile

    def llm_base_url(self) -> str:
        return self.llm_base_url_edit.text().strip()

    def llm_model(self) -> str:
        return self.llm_model_edit.text().strip()

    def llm_api_key(self) -> str:
        return self.llm_api_key_edit.text().strip()

    def uses_existing_llm_api_key(self) -> bool:
        return not self.llm_api_key() and self._has_stored_llm_key_for(self.llm_base_url())

    def accepted_without_llm(self) -> bool:
        return self._accepted_local_only

    def dictionary_mirror_prefix(self) -> str | None:
        raw = self.mirror_prefix_edit.text().strip()
        return (normalize_mirror_prefix(raw) or raw) if raw else None

    def bootstrap_started(self) -> bool:
        return self._bootstrap_started_by_dialog

    def show_mirror_prefix_error(self, text: str) -> None:
        self.select_mode(MODE_DIRECT)
        if not self.mirror_toggle_button.isChecked():
            self.mirror_toggle_button.setChecked(True)
        self.mirror_container.setVisible(True)
        show_field_error(self.mirror_prefix_edit, self.mirror_prefix_error, text)

    def show_base_url_error(self, text: str) -> None:
        self.select_mode(MODE_REMOTE)
        show_field_error(self.base_url_edit, self.base_url_error, text)

    def show_llm_base_url_error(self, text: str) -> None:
        self.select_mode(MODE_DIRECT)
        self.model_toggle.setChecked(True)
        show_field_error(self.llm_base_url_edit, self.llm_base_url_error, text)

    def show_llm_model_error(self, text: str) -> None:
        self.select_mode(MODE_DIRECT)
        self.model_toggle.setChecked(True)
        show_field_error(self.llm_model_edit, self.llm_model_error, text)

    def show_store_error(self, text: str) -> None:
        self._banner.show_message(text, SEVERITY_DANGER)

    def accept(self) -> None:
        self._cancel_test_connection()
        self._detach_bootstrap_listener()
        super().accept()

    def reject(self) -> None:
        self._cancel_test_connection()
        self._cancel_owned_bootstrap()
        self._detach_bootstrap_listener()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._cancel_test_connection()
        if self.result() != QDialog.DialogCode.Accepted:
            self._cancel_owned_bootstrap()
        self._detach_bootstrap_listener()
        super().closeEvent(event)

    # -- mode switching ----------------------------------------------------

    def _on_mode_toggled(self, checked: bool) -> None:
        if checked:
            self._cancel_test_connection(clear_banner=True)
            self._apply_mode_ui()

    def _apply_mode_ui(self) -> None:
        is_remote = self.selected_mode() == MODE_REMOTE
        configure_model = self.model_toggle.isChecked()
        show_actions = is_remote or configure_model
        self.advanced_remote.setVisible(not is_remote)
        self.remote_mode_radio.setVisible(is_remote)
        self.model_fields.setVisible(configure_model)
        self.model_toggle.setText(strings.FIRST_RUN_MODEL_HIDE if configure_model else strings.FIRST_RUN_MODEL_OPTION)
        self.test_connection_button.setVisible(show_actions)
        self.continue_button.setVisible(show_actions)
        self.continue_button.setDefault(show_actions)
        self.local_only_button.setDefault(not show_actions)
        self.local_only_button.setVisible(not show_actions)
        self.mode_stack.setCurrentIndex(1 if is_remote else 0)
        if is_remote:
            self.setWindowTitle(strings.FIRST_RUN_TITLE)
            self._headline.setText(strings.FIRST_RUN_HEADLINE)
            self.test_connection_button.setText(strings.FIRST_RUN_TEST_BUTTON)
            self.continue_button.setText(strings.FIRST_RUN_CONTINUE_BUTTON)
        else:
            self.setWindowTitle(strings.FIRST_RUN_DIRECT_HEADLINE)
            self._headline.setText(strings.FIRST_RUN_DIRECT_HEADLINE)
            unowned = self._dictionary_bootstrap is not None and self._dictionary_bootstrap.owner is None
            self.test_connection_button.setText("测试模型连接" if unowned else strings.FIRST_RUN_DIRECT_TEST_BUTTON)
            self.continue_button.setText(strings.FIRST_RUN_DIRECT_CONTINUE_BUTTON)
        self._sync_action_state()

    # -- direct preset & field handlers ------------------------------------

    def _reset_llm_key_field(self) -> None:
        self.llm_api_key_edit.blockSignals(True)
        self.llm_api_key_edit.clear()
        self.llm_api_key_edit.blockSignals(False)
        self._llm_key_origin = None

    def _clear_llm_key_for_origin_change(self, *, force: bool = False) -> None:
        """Bind an unbound pending key to the first valid origin; clear on cross-origin."""
        raw_key = self.llm_api_key_edit.text()
        if not raw_key.strip():
            if force and raw_key:
                self._reset_llm_key_field()
            else:
                self._llm_key_origin = None
            return
        if force:
            self._reset_llm_key_field()
            return
        current_origin = credential_origin(self.llm_base_url_edit.text())
        if self._llm_key_origin is None:
            if current_origin is not None:
                self._llm_key_origin = current_origin
        elif current_origin != self._llm_key_origin:
            self._reset_llm_key_field()

    def _on_provider_changed(self) -> None:
        key = str(self.llm_provider_combo.currentData() or "deepseek")
        spec = provider_preset_spec(key)
        previous_origin = credential_origin(self.llm_base_url_edit.text())
        if key != "custom":
            self.llm_base_url_edit.setText(spec.default_base_url)
            self.llm_model_edit.setText(spec.default_model)
        else:
            if self.llm_base_url_edit.text().strip() in {p.default_base_url for p in LLM_PROVIDER_PRESETS}:
                self.llm_base_url_edit.clear()
            if self.llm_model_edit.text().strip() in {p.default_model for p in LLM_PROVIDER_PRESETS}:
                self.llm_model_edit.clear()
        if credential_origin(self.llm_base_url_edit.text()) != previous_origin or key == "custom":
            self._clear_llm_key_for_origin_change(force=True)
        self._on_field_edited()

    def _on_field_edited(self) -> None:
        self._cancel_test_connection(clear_banner=True)
        self._sync_action_state()

    def _on_llm_base_url_changed(self) -> None:
        clear_field_error(self.llm_base_url_edit, self.llm_base_url_error)
        self._clear_llm_key_for_origin_change()
        self._on_field_edited()

    def _on_llm_model_changed(self) -> None:
        clear_field_error(self.llm_model_edit, self.llm_model_error)
        self._on_field_edited()

    def _on_llm_key_changed(self) -> None:
        if self.llm_api_key_edit.text().strip():
            if self._llm_key_origin is None:
                self._llm_key_origin = credential_origin(self.llm_base_url_edit.text())
        else:
            self._llm_key_origin = None
        self._on_field_edited()

    def _on_mirror_toggled(self, checked: bool) -> None:
        self.mirror_container.setVisible(checked)
        self.mirror_toggle_button.setText(
            strings.FIRST_RUN_DIRECT_MIRROR_TOGGLE_HIDE if checked else strings.FIRST_RUN_DIRECT_MIRROR_TOGGLE_SHOW
        )

    def _on_mirror_prefix_changed(self) -> None:
        clear_field_error(self.mirror_prefix_edit, self.mirror_prefix_error)

    def _on_base_url_changed(self) -> None:
        clear_field_error(self.base_url_edit, self.base_url_error)
        self._on_field_edited()

    def _on_token_changed(self) -> None:
        self._on_field_edited()

    # -- credential lookup helpers -----------------------------------------

    @staticmethod
    def _origin_for_url(url: str) -> str | None:
        return credential_origin(url) if url and usable_base_url(url) else None

    def _query_stored_secret(self, url: str, reader: Callable[..., object], *, use_call_with_origin: bool) -> object:
        origin = self._origin_for_url(url)
        if origin is None:
            return None
        try:
            return call_with_origin(reader, origin=origin) if use_call_with_origin else reader(origin=origin)
        except CredentialStoreUnavailable:
            return None

    def _has_stored_token_for(self, url: str) -> bool:
        return bool(self._query_stored_secret(url, has_token, use_call_with_origin=True))

    def _effective_token(self) -> str | None:
        return self.token() or (self._query_stored_secret(self.base_url(), read_token, use_call_with_origin=True) or None)

    def _has_stored_llm_key_for(self, url: str) -> bool:
        return bool(self._query_stored_secret(url, has_llm_api_key, use_call_with_origin=False))

    def _effective_llm_api_key(self) -> str | None:
        return self.llm_api_key() or (
            self._query_stored_secret(self.llm_base_url(), read_llm_api_key, use_call_with_origin=False) or None
        )

    def _sync_action_state(self) -> None:
        stored_token = self.uses_existing_token()
        self._existing_token_note.setVisible(stored_token)
        stored_key = self.uses_existing_llm_api_key()
        self._existing_llm_key_note.setVisible(stored_key)
        importing = self._importing_dictionary
        self.local_only_button.setEnabled(not importing)
        has_secret = bool(self.token() or stored_token) if self.selected_mode() == MODE_REMOTE else bool(self.llm_api_key() or stored_key)
        self.continue_button.setEnabled((not importing) and has_secret)

    # -- validation --------------------------------------------------------

    def _validate_base_url(self) -> str | None:
        candidate = self.base_url()
        if not candidate:
            self.show_base_url_error(strings.FIELD_ERROR_BASE_URL_REQUIRED)
            return None
        if not usable_base_url(candidate):
            self.show_base_url_error(strings.SETTINGS_INVALID_BASE_URL_MESSAGE)
            return None
        if self._validator is not None and (message := self._validator(candidate)):
            self.show_base_url_error(message)
            return None
        return candidate

    def _validate_direct_inputs(self) -> tuple[str, str] | None:
        candidate_url = self.llm_base_url()
        if not candidate_url or not usable_base_url(candidate_url):
            self.show_llm_base_url_error(strings.FIRST_RUN_DIRECT_INVALID_BASE_URL)
            return None
        candidate_model = self.llm_model()
        if not candidate_model:
            self.show_llm_model_error(strings.FIRST_RUN_DIRECT_MODEL_REQUIRED)
            return None
        if not usable_llm_model(candidate_model):
            self.show_llm_model_error(strings.FIRST_RUN_DIRECT_MODEL_INVALID)
            return None
        return candidate_url, candidate_model

    def _validate_mirror_prefix(self) -> tuple[bool, str | None]:
        raw = self.mirror_prefix_edit.text().strip()
        if not raw:
            return True, None
        if not usable_mirror_prefix(raw):
            self.show_mirror_prefix_error(strings.DICTIONARY_MIRROR_PREFIX_INVALID)
            return False, None
        return True, normalize_mirror_prefix(raw)

    # -- connectivity testing ----------------------------------------------

    def _cancel_test_connection(self, *, clear_banner: bool = False) -> None:
        self._test_generation += 1
        task, self._test_task = self._test_task, None
        if task is not None and not task.done():
            task.cancel()
        self._progress.stop()
        self.test_connection_button.setEnabled(True)
        if clear_banner and self._banner.is_showing():
            self._banner.clear()

    def _on_test_connection_clicked(self) -> None:
        if self.selected_mode() == MODE_DIRECT:
            self._start_direct_test()
        else:
            self._start_remote_test()

    def _begin_connection_test(self, message: str, factory: Callable[[int, bool], Awaitable[None]]) -> None:
        self._cancel_test_connection()
        generation = self._test_generation
        self._progress.start()
        self.test_connection_button.setEnabled(False)
        self._banner.show_message(message, SEVERITY_INFO)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(factory(generation, True))
        else:
            self._test_task = asyncio.ensure_future(factory(generation, False))

    def _start_remote_test(self) -> None:
        candidate = self._validate_base_url()
        if candidate is None:
            return
        secret = self._effective_token()
        if not secret:
            self._banner.show_message(strings.FIELD_ERROR_TOKEN_REQUIRED, SEVERITY_WARN)
            self.token_edit.setFocus()
            return
        self._begin_connection_test(
            strings.FIRST_RUN_TESTING_MESSAGE,
            lambda gen, _inline: self._run_remote_test(gen, candidate, secret),
        )

    def _start_direct_test(self) -> None:
        validated = self._validate_direct_inputs()
        if validated is None:
            return
        base_url, model = validated
        secret = self._effective_llm_api_key()
        if not secret:
            self._banner.show_message(strings.FIRST_RUN_DIRECT_KEY_REQUIRED, SEVERITY_WARN)
            self.llm_api_key_edit.setFocus()
            return
        self._begin_connection_test(
            strings.FIRST_RUN_DIRECT_TESTING_MESSAGE,
            lambda gen, inline: self._run_direct_test(gen, base_url, model, secret, await_bootstrap=inline),
        )

    def _finish_connection_test(self, generation: int) -> None:
        if generation == self._test_generation:
            self._progress.stop()
            self.test_connection_button.setEnabled(True)
            self._test_task = None

    async def _run_direct_test(
        self, generation: int, base_url: str, model: str, secret: str, *, await_bootstrap: bool = False
    ) -> None:
        try:
            outcome = await self._llm_connection_tester(base_url, model, secret)
        except asyncio.CancelledError:
            return
        except Exception:  # noqa: BLE001 - network errors surface inside the dialog
            if generation == self._test_generation:
                self._banner.show_message(strings.FIRST_RUN_DIRECT_TEST_OFFLINE, SEVERITY_DANGER)
        else:
            if generation == self._test_generation:
                self._banner.show_message(outcome.message, outcome.severity)
                if outcome.ok:
                    self._maybe_start_dictionary_bootstrap()
                    if await_bootstrap and self._bootstrap_task is not None:
                        await self._bootstrap_task
        finally:
            self._finish_connection_test(generation)

    async def _run_remote_test(self, generation: int, base_url: str, secret: str) -> None:
        try:
            meta = await self._connection_tester(base_url, secret)
        except asyncio.CancelledError:
            return
        except ClientError as exc:
            if generation == self._test_generation:
                presentation = error_presentation.presentation_for(exc.code)
                severity = SEVERITY_DANGER if presentation.severity == SEVERITY_DANGER else SEVERITY_WARN
                self._banner.show_message(presentation.message, severity, request_id=exc.request_id)
        except Exception:  # noqa: BLE001 - network/transport errors surface inside the dialog
            if generation == self._test_generation:
                self._banner.show_message(strings.ERROR_MSG_UNKNOWN, SEVERITY_DANGER)
        else:
            if generation == self._test_generation:
                revision = meta.source_commit or strings.STATUS_UNKNOWN_VALUE
                short_revision = revision[:12] if meta.source_commit else revision
                if meta.api_version in SUPPORTED_API_VERSIONS:
                    message = strings.FIRST_RUN_TEST_SUCCESS.format(
                        service_version=meta.service_version, revision=short_revision, term_count=meta.term_count
                    )
                    severity = SEVERITY_INFO
                else:
                    message = strings.FIRST_RUN_TEST_VERSION_WARN.format(
                        service_version=meta.service_version,
                        revision=short_revision,
                        reported=meta.api_version,
                        supported=strings.LIST_SEPARATOR.join(SUPPORTED_API_VERSIONS),
                    )
                    severity = SEVERITY_WARN
                self._banner.show_message(message, severity, request_id=meta.request_id)
        finally:
            self._finish_connection_test(generation)

    # -- local dictionary bootstrap ----------------------------------------

    def _effective_bootstrap(self) -> ManagedDictionary:
        if self._dictionary_bootstrap is None:
            self._dictionary_bootstrap = ManagedDictionary()
            self._dictionary_bootstrap.add_progress_listener(self._bridge.progressReceived.emit)
            self._listener_attached = True
        return self._dictionary_bootstrap

    def _maybe_start_dictionary_bootstrap(self) -> None:
        bootstrap = self._dictionary_bootstrap
        if self._importing_dictionary or bootstrap is None:
            return
        snap = bootstrap.snapshot()
        if (
            bootstrap.owner is None
            or bootstrap.owner.manager.data_status is None
            or (snap.terms_ready and snap.state != STATE_ERROR)
        ):
            return
        if snap.state == STATE_READY:
            self._render_dictionary_snapshot(snap)
            return
        if self._bootstrap_task is not None and not self._bootstrap_task.done():
            return
        ok, prefix = self._validate_mirror_prefix()
        if not ok:
            return
        self._bootstrap_started_by_dialog = True
        self.dictionary_banner.clear()
        self.dictionary_import_button.setEnabled(False)
        self.dictionary_retry_button.setVisible(False)
        self.dictionary_cancel_button.setVisible(True)
        self.dictionary_progress.start()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._render_dictionary_snapshot(asyncio.run(bootstrap.update(base_url_prefix=prefix)))
        else:
            self._bootstrap_task = asyncio.ensure_future(self._run_dictionary_bootstrap(base_url_prefix=prefix))

    def _on_import_dictionary_clicked(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self, strings.SETTINGS_DICTIONARY_IMPORT_TITLE, "", strings.SETTINGS_DICTIONARY_IMPORT_FILTER
        )
        if chosen:
            self.import_dictionary_file(Path(chosen))

    def import_dictionary_file(self, source: Path) -> None:
        """Import a local ``terms.db`` (and matched companion ``knowledge.db``) read-only."""
        bootstrap = self._effective_bootstrap()
        if self._importing_dictionary or self._bootstrap_task is not None:
            return
        if bootstrap.owner is None:
            self.pending_import = source
            self.dictionary_status_label.setText("已选择词库，确认进入本机直连模式后导入。")
            return
        self._importing_dictionary = True
        self.dictionary_retry_button.hide()
        self._sync_action_state()
        self.dictionary_banner.clear()
        self.dictionary_progress.start()
        self.dictionary_import_button.setEnabled(False)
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
            self._import_task = asyncio.ensure_future(self._run_dictionary_import(bootstrap, source))

    async def _run_dictionary_import(self, bootstrap: ManagedDictionary, source: Path) -> None:
        try:
            snapshot = await bootstrap.import_terms_db(source)
        except asyncio.CancelledError:
            raise
        except (DictionaryImportError, OSError) as exc:
            self._finish_dictionary_import_error(exc)
        else:
            self._finish_dictionary_import(snapshot)
        finally:
            self._importing_dictionary = False
            self._import_task = None
            self._sync_action_state()

    def _finish_dictionary_import(self, snapshot: DictionarySnapshot) -> None:
        self._importing_dictionary = False
        self._render_dictionary_snapshot(snapshot)
        self._sync_action_state()
        short_rev = (snapshot.revision or strings.STATUS_UNKNOWN_VALUE)[:16]
        template = (
            strings.SETTINGS_DICTIONARY_IMPORT_SUCCESS_WITH_KB
            if snapshot.knowledge_ready
            else strings.SETTINGS_DICTIONARY_IMPORT_SUCCESS
        )
        self.dictionary_banner.show_message(template.format(revision=short_rev), SEVERITY_INFO)

    def _finish_dictionary_import_error(self, exc: BaseException) -> None:
        self._importing_dictionary = False
        if self._dictionary_bootstrap is not None:
            self._render_dictionary_snapshot(self._dictionary_bootstrap.snapshot())
        else:
            self.dictionary_progress.stop()
            self.dictionary_import_button.setEnabled(True)
        self._sync_action_state()
        self.dictionary_banner.show_message(
            strings.SETTINGS_DICTIONARY_IMPORT_FAILED.format(error=str(exc)), SEVERITY_DANGER
        )

    async def _run_dictionary_bootstrap(self, *, base_url_prefix: str | None = None) -> None:
        bootstrap = self._dictionary_bootstrap
        if bootstrap is None:
            return
        try:
            await bootstrap.update(base_url_prefix=base_url_prefix)
        except asyncio.CancelledError:
            return
        finally:
            if self._bootstrap_task is asyncio.current_task():
                self._bootstrap_task = None
                self._render_dictionary_snapshot(bootstrap.snapshot())

    def _on_bootstrap_progress(self, progress: BootstrapProgress) -> None:
        self._download_detail = (
            (progress.message or "")
            if progress.state == STATE_DOWNLOADING and progress.fraction is not None
            else ""
        )
        if progress.state == STATE_CANCELLED:
            self.dictionary_progress.stop()
            self.dictionary_cancel_button.setVisible(False)
            self.dictionary_retry_button.setVisible(True)
            self.dictionary_import_button.setEnabled(not self._importing_dictionary)
            self.dictionary_status_label.setText(strings.DICTIONARY_STATE_CANCELLED)
            return
        if self._dictionary_bootstrap is not None:
            self._render_dictionary_snapshot(self._dictionary_bootstrap.snapshot())

    def _render_dictionary_snapshot(self, snapshot: DictionarySnapshot) -> None:
        bootstrap = self._dictionary_bootstrap
        if bootstrap is not None and bootstrap.owner is None:
            self.dictionary_status_label.setText("进入本机直连模式后检查已有词库，缺少时自动下载。")
            self.dictionary_retry_button.hide()
            self.dictionary_cancel_button.hide()
            return
        self.dictionary_status_label.setText(
            describe_dictionary_snapshot(
                snapshot, self._download_detail if snapshot.state == STATE_DOWNLOADING else ""
            )
        )
        running = snapshot.preparing
        busy = running or self._importing_dictionary or self._bootstrap_task is not None
        self.dictionary_progress.start() if busy else self.dictionary_progress.stop()
        self.dictionary_import_button.setEnabled(not busy)
        self.dictionary_cancel_button.setVisible(running)
        self.dictionary_retry_button.setText(
            "重新连接" if bootstrap is not None and bootstrap.disconnected else strings.FIRST_RUN_DIRECT_DICT_RETRY_BUTTON
        )
        retry = snapshot.state in (STATE_ERROR, STATE_CANCELLED) or (
            bootstrap is not None and snapshot.state == STATE_UNREADY
        )
        self.dictionary_retry_button.setVisible(retry and not busy)

    def _on_retry_bootstrap_clicked(self) -> None:
        bootstrap = self._dictionary_bootstrap
        if self._importing_dictionary or self._bootstrap_task is not None:
            return
        if bootstrap is not None and bootstrap.disconnected:
            self._bootstrap_task = bootstrap.reconnect()
            if self._bootstrap_task is not None:
                self.dictionary_banner.clear()
                self._bootstrap_task.add_done_callback(self._finish_reconnect)
                self._render_dictionary_snapshot(bootstrap.snapshot())
                self.dictionary_status_label.setText(strings.DICTIONARY_RECONNECTING)
            return
        self._maybe_start_dictionary_bootstrap()

    def _finish_reconnect(self, task: asyncio.Task) -> None:
        if task is self._bootstrap_task:
            self._bootstrap_task = None
            self._render_dictionary_snapshot(self._dictionary_bootstrap.snapshot())

    def _on_cancel_bootstrap_clicked(self) -> None:
        self._cancel_owned_bootstrap()

    def _cancel_owned_bootstrap(self) -> None:
        """Cancel only this dialog's wait task, never a shared update with other waiters."""
        task, self._bootstrap_task = self._bootstrap_task, None
        if task is not None and not task.done():
            task.cancel()
        self.dictionary_progress.stop()
        self.dictionary_cancel_button.setVisible(False)

    def _detach_bootstrap_listener(self) -> None:
        if self._listener_attached and self._dictionary_bootstrap is not None:
            self._dictionary_bootstrap.remove_progress_listener(self._bridge.progressReceived.emit)
            self._listener_attached = False

    # -- acceptance --------------------------------------------------------

    def _on_local_only_clicked(self) -> None:
        if self._importing_dictionary:
            return
        ok, _ = self._validate_mirror_prefix()
        if not ok:
            return
        self._accepted_local_only = True
        self.accept()

    def _on_continue_clicked(self) -> None:
        if self._importing_dictionary:
            return
        self._accepted_local_only = False
        if self.selected_mode() == MODE_REMOTE:
            if not self.token() and not self.uses_existing_token():
                self.token_edit.setFocus()
                return
            if self._validate_base_url() is None:
                return
            self.accept()
            return
        if not self.llm_api_key() and not self.uses_existing_llm_api_key():
            self.llm_api_key_edit.setFocus()
            return
        if self._validate_direct_inputs() is None:
            return
        ok, _ = self._validate_mirror_prefix()
        if ok:
            self.accept()
