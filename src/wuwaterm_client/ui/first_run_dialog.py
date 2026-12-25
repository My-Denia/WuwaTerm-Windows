"""Dual-mode onboarding dialog: direct managed Core (default) or remote Core pairing.

Defaults to single-machine direct mode (DeepSeek / OpenAI / custom OpenAI-compatible
endpoint, API key stored in its own ``llm-api-key@<origin>`` keyring slot, live
connectivity probe and staged ``ManagedDictionary`` initialization). The
advanced remote self-hosted Core one-step pairing flow stays intact alongside it.

Cancelling the dialog propagates a real cancellation signal to
``ManagedDictionary`` when this dialog started a bootstrap task so no
uncontrolled background build survives cancellation.
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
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
    Banner,
    ChevronComboBox,
    FieldError,
    ProgressLine,
    fit_to_workspace,
    mark_field_invalid,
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

_PROVIDER_LABELS = {
    "deepseek": strings.LLM_PROVIDER_DEEPSEEK,
    "openai": strings.LLM_PROVIDER_OPENAI,
    "custom": strings.LLM_PROVIDER_CUSTOM,
}


class _BootstrapBridge(QObject):
    """Marshals worker-thread dictionary progress onto the Qt main thread."""

    progressReceived = Signal(object)


async def _default_test_connection(base_url: str, token: str) -> MetaResult:
    client = ApiClient(base_url, token_provider=lambda: token)
    try:
        return await client.get_meta()
    finally:
        await client.aclose()


def _extract_model_ids(payload: object) -> list[str] | None:
    """Extract non-empty model IDs from a standard OpenAI ``/models`` response."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        return None
    ids = [
        item["id"].strip()
        for item in data
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and item["id"].strip()
    ]
    return ids if ids else None


async def _default_test_llm_connection(
    base_url: str,
    model: str,
    api_key: str,
    *,
    _test_transport: httpx.AsyncBaseTransport | None = None,
) -> LlmTestOutcome:
    """Verify an OpenAI-compatible endpoint with the lowest-cost authenticated call."""
    if not usable_base_url(base_url):
        return LlmTestOutcome(
            ok=False,
            message=strings.FIRST_RUN_DIRECT_INVALID_BASE_URL,
            severity=SEVERITY_DANGER,
        )
    root = base_url.strip().rstrip("/")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    try:
        # Match Core's environment/system proxy selection for model requests.
        context = await asyncio.to_thread(httpx.create_ssl_context)
        async with httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=False,
            verify=context,
            transport=_test_transport,
        ) as client:
            response = await client.get(f"{root}/models", headers=headers)
            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                model_ids = _extract_model_ids(payload)
                if model_ids is None:
                    return LlmTestOutcome(
                        ok=True,
                        message=strings.FIRST_RUN_DIRECT_TEST_ENDPOINT_REACHABLE,
                        severity=SEVERITY_INFO,
                    )
                if model in model_ids:
                    return LlmTestOutcome(
                        ok=True,
                        message=strings.FIRST_RUN_DIRECT_TEST_SUCCESS.format(model=model),
                        severity=SEVERITY_INFO,
                    )
                return LlmTestOutcome(
                    ok=False,
                    message=strings.FIRST_RUN_DIRECT_TEST_MODEL_NOT_FOUND.format(
                        model=model
                    ),
                    severity=SEVERITY_WARN,
                )
            if response.status_code in (401, 403):
                return LlmTestOutcome(
                    ok=False,
                    message=strings.FIRST_RUN_DIRECT_TEST_AUTH_ERROR.format(
                        status=response.status_code
                    ),
                    severity=SEVERITY_DANGER,
                )
            if response.status_code in (404, 405):
                # Some compatible gateways do not expose GET /models.
                probe = await client.post(
                    f"{root}/chat/completions",
                    headers=headers,
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": "ping"}],
                        "max_tokens": 1,
                    },
                )
                if probe.status_code == 200:
                    return LlmTestOutcome(
                        ok=True,
                        message=strings.FIRST_RUN_DIRECT_TEST_SUCCESS.format(model=model),
                        severity=SEVERITY_INFO,
                    )
                if probe.status_code in (401, 403):
                    return LlmTestOutcome(
                        ok=False,
                        message=strings.FIRST_RUN_DIRECT_TEST_AUTH_ERROR.format(
                            status=probe.status_code
                        ),
                        severity=SEVERITY_DANGER,
                    )
                return LlmTestOutcome(
                    ok=False,
                    message=strings.FIRST_RUN_DIRECT_TEST_HTTP_ERROR.format(
                        status=probe.status_code
                    ),
                    severity=SEVERITY_WARN,
                )
            return LlmTestOutcome(
                ok=False,
                message=strings.FIRST_RUN_DIRECT_TEST_HTTP_ERROR.format(
                    status=response.status_code
                ),
                severity=SEVERITY_WARN,
            )
    except httpx.TimeoutException:
        return LlmTestOutcome(
            ok=False,
            message=strings.FIRST_RUN_DIRECT_TEST_TIMEOUT,
            severity=SEVERITY_WARN,
        )
    except httpx.HTTPError:
        return LlmTestOutcome(
            ok=False,
            message=strings.FIRST_RUN_DIRECT_TEST_OFFLINE,
            severity=SEVERITY_WARN,
        )


def _dictionary_failure_detail(error: str | None) -> str:
    # The managed endpoint supplies Core's fixed labels, optionally suffixed
    # with a resource name. Do not infer connectivity from a generic failure.
    if error in (
        strings.DICTIONARY_IMPORT_RETRY,
        strings.DICTIONARY_CORE_DISCONNECTED,
        strings.DICTIONARY_DIRECT_REQUIRED,
        strings.ERROR_MSG_UNSUPPORTED_CORE,
    ):
        return error
    label = (error or "").partition(" (")[0]
    if label in {
        "DataSourceError: download timed out",
        "DataSourceError: could not connect to the download server",
        "DataSourceError: download failed with an HTTP error",
    }:
        return strings.DICTIONARY_NETWORK_RETRY
    if match := re.fullmatch(r"DataSourceError: download failed with HTTP ([1-5][0-9]{2})", label):
        return strings.DICTIONARY_HTTP_RETRY.format(status=match[1])
    if label == "DataSourceError: downloaded data failed validation":
        return strings.DICTIONARY_VALIDATION_RETRY
    if label == "DataSourceError: download was interrupted":
        return strings.DICTIONARY_DOWNLOAD_INTERRUPTED
    return strings.DICTIONARY_SOURCE_RETRY


def describe_dictionary_snapshot(
    snapshot: DictionarySnapshot, download_detail: str = ""
) -> str:
    """User-facing one-line summary of the local dictionary state.

    ``download_detail`` is the live ``done/total · downloaded`` readout Core
    reports through the bootstrap progress callback; it only ever appends to
    the localized downloading line, never replaces another state's text.
    """
    if snapshot.waiting_for_peer:
        return strings.DICTIONARY_BUSY_RETRY if snapshot.terms_ready else strings.DICTIONARY_PEER_PREPARING
    if snapshot.state == STATE_ADOPTING:
        return strings.DICTIONARY_ADOPTING
    if snapshot.state == STATE_DOWNLOADING:
        if download_detail:
            return f"{strings.DICTIONARY_STATE_DOWNLOADING} {download_detail}"
        return strings.DICTIONARY_STATE_DOWNLOADING
    if snapshot.state == STATE_BUILDING_TERMS:
        return strings.DICTIONARY_STATE_BUILDING_TERMS
    if snapshot.state == STATE_BUILDING_KNOWLEDGE:
        return strings.DICTIONARY_STATE_BUILDING_KNOWLEDGE
    if snapshot.state == STATE_ERROR:
        error = _dictionary_failure_detail(snapshot.error)
        if snapshot.terms_ready:
            return strings.DICTIONARY_STATE_ERROR_KEEPING_ACTIVE.format(error=error)
        return strings.DICTIONARY_STATE_ERROR.format(error=error)
    # Cancellation describes the attempt, not the published revision.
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
        self._bridge = _BootstrapBridge(self)
        self._bridge.progressReceived.connect(self._on_bootstrap_progress)
        self._listener_attached = False

        body = QWidget(self)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(10)

        self._headline = QLabel(strings.FIRST_RUN_DIRECT_HEADLINE, body)
        self._headline.setObjectName("pageTitle")
        self._headline.setWordWrap(True)

        # -- mode selector -------------------------------------------------
        mode_card = QFrame(body)
        mode_card.setObjectName("card")
        mode_layout = QHBoxLayout(mode_card)
        mode_layout.setContentsMargins(0, 0, 0, 0)
        mode_layout.setSpacing(6)
        mode_caption = QLabel(strings.FIRST_RUN_MODE_LABEL, mode_card)
        mode_caption.setObjectName("cardTitle")
        self.direct_mode_radio = QRadioButton(strings.MODE_DIRECT_LABEL, mode_card)
        self.remote_mode_radio = QRadioButton(strings.MODE_REMOTE_LABEL, mode_card)
        self._mode_group = QButtonGroup(self)
        self._mode_group.addButton(self.direct_mode_radio)
        self._mode_group.addButton(self.remote_mode_radio)
        mode_layout.addWidget(mode_caption)
        mode_layout.addStretch(1)
        self.advanced_remote = QPushButton(strings.ADVANCED_REMOTE, mode_card)
        self.advanced_remote.setObjectName("linkButton")
        self.advanced_remote.clicked.connect(self.remote_mode_radio.click)
        mode_layout.addWidget(self.advanced_remote)
        mode_layout.addWidget(self.direct_mode_radio)
        mode_layout.addWidget(self.remote_mode_radio)

        # -- direct mode page ----------------------------------------------
        direct_page = QWidget(body)
        direct_layout = QVBoxLayout(direct_page)
        direct_layout.setContentsMargins(0, 0, 0, 0)
        direct_layout.setSpacing(8)

        direct_message = QLabel(strings.FIRST_RUN_DIRECT_MESSAGE, direct_page)
        direct_message.setWordWrap(True)

        direct_storage_note = QLabel(strings.FIRST_RUN_DIRECT_STORAGE_NOTE, direct_page)
        direct_storage_note.setObjectName("emptySubtitle")
        direct_storage_note.setWordWrap(True)

        provider_label = QLabel(strings.FIRST_RUN_DIRECT_PROVIDER_LABEL, direct_page)
        self.llm_provider_combo = ChevronComboBox(direct_page)
        for spec in LLM_PROVIDER_PRESETS:
            self.llm_provider_combo.addItem(_PROVIDER_LABELS[spec.key], spec.key)
        provider_label.setBuddy(self.llm_provider_combo)

        llm_url_label = QLabel(strings.FIRST_RUN_DIRECT_BASE_URL_LABEL, direct_page)
        self.llm_base_url_edit = QLineEdit(direct_page)
        self.llm_base_url_edit.setPlaceholderText(strings.FIRST_RUN_DIRECT_BASE_URL_PLACEHOLDER)
        llm_url_label.setBuddy(self.llm_base_url_edit)
        self.llm_base_url_error = FieldError(direct_page)

        llm_model_label = QLabel(strings.FIRST_RUN_DIRECT_MODEL_LABEL, direct_page)
        self.llm_model_edit = QLineEdit(direct_page)
        self.llm_model_edit.setPlaceholderText(strings.FIRST_RUN_DIRECT_MODEL_PLACEHOLDER)
        llm_model_label.setBuddy(self.llm_model_edit)
        self.llm_model_error = FieldError(direct_page)

        llm_key_label = QLabel(strings.FIRST_RUN_DIRECT_API_KEY_LABEL, direct_page)
        self._llm_key_field = TokenField(direct_page)
        self.llm_api_key_edit = self._llm_key_field.edit
        self.llm_api_key_edit.setPlaceholderText(strings.FIRST_RUN_DIRECT_API_KEY_PLACEHOLDER)
        llm_key_label.setBuddy(self.llm_api_key_edit)

        self._existing_llm_key_note = QLabel(
            strings.FIRST_RUN_DIRECT_EXISTING_KEY_NOTE, direct_page
        )
        self._existing_llm_key_note.setObjectName("secondaryText")
        self._existing_llm_key_note.setWordWrap(True)
        self._existing_llm_key_note.setVisible(False)

        # Local dictionary bootstrap progress card
        dict_card = QFrame(direct_page)
        dict_card.setObjectName("card")
        dict_layout = QVBoxLayout(dict_card)
        dict_layout.setContentsMargins(0, 0, 0, 0)
        dict_layout.setSpacing(6)
        dict_title = QLabel(strings.FIRST_RUN_DIRECT_DICT_SECTION, dict_card)
        dict_title.setObjectName("cardTitle")
        self.dictionary_status_label = QLabel(strings.DICTIONARY_STATE_UNREADY, dict_card)
        self.dictionary_status_label.setWordWrap(True)
        self.dictionary_progress = ProgressLine(dict_card)
        self.dictionary_banner = Banner(dict_card)
        dict_action_row = QHBoxLayout()
        dict_action_row.setContentsMargins(0, 0, 0, 0)
        dict_action_row.setSpacing(8)
        self.dictionary_import_button = QPushButton(
            strings.FIRST_RUN_DIRECT_DICT_IMPORT_BUTTON, dict_card
        )
        self.dictionary_import_button.setObjectName("secondaryButton")
        self.dictionary_import_button.clicked.connect(self._on_import_dictionary_clicked)
        self.dictionary_retry_button = QPushButton(
            strings.FIRST_RUN_DIRECT_DICT_RETRY_BUTTON, dict_card
        )
        self.dictionary_retry_button.setObjectName("secondaryButton")
        self.dictionary_retry_button.setVisible(False)
        self.dictionary_retry_button.clicked.connect(self._on_retry_bootstrap_clicked)
        self.dictionary_cancel_button = QPushButton(
            strings.FIRST_RUN_DIRECT_DICT_CANCEL_BUTTON, dict_card
        )
        self.dictionary_cancel_button.setObjectName("secondaryButton")
        self.dictionary_cancel_button.setVisible(False)
        self.dictionary_cancel_button.clicked.connect(self._on_cancel_bootstrap_clicked)
        dict_action_row.addWidget(self.dictionary_import_button)
        dict_action_row.addWidget(self.dictionary_retry_button)
        dict_action_row.addWidget(self.dictionary_cancel_button)
        dict_action_row.addStretch(1)

        # Collapsible custom data source mirror prefix
        self.mirror_toggle_button = QPushButton(
            strings.FIRST_RUN_DIRECT_MIRROR_TOGGLE_SHOW, dict_card
        )
        self.mirror_toggle_button.setObjectName("linkButton")
        self.mirror_toggle_button.setCheckable(True)
        self.mirror_toggle_button.toggled.connect(self._on_mirror_toggled)

        self.mirror_container = QWidget(dict_card)
        mirror_layout = QVBoxLayout(self.mirror_container)
        mirror_layout.setContentsMargins(0, 4, 0, 0)
        mirror_layout.setSpacing(4)
        mirror_label = QLabel(strings.DICTIONARY_MIRROR_PREFIX_LABEL, self.mirror_container)
        self.mirror_prefix_edit = QLineEdit(
            initial_dictionary_mirror_prefix or "", self.mirror_container
        )
        self.mirror_prefix_edit.setPlaceholderText(strings.DICTIONARY_MIRROR_PREFIX_PLACEHOLDER)
        mirror_label.setBuddy(self.mirror_prefix_edit)
        self.mirror_prefix_edit.textChanged.connect(self._on_mirror_prefix_changed)
        mirror_hint = QLabel(strings.DICTIONARY_MIRROR_PREFIX_HINT, self.mirror_container)
        mirror_hint.setObjectName("secondaryText")
        mirror_hint.setWordWrap(True)
        self.mirror_prefix_error = FieldError(self.mirror_container)
        mirror_layout.addWidget(mirror_label)
        mirror_layout.addWidget(self.mirror_prefix_edit)
        mirror_layout.addWidget(self.mirror_prefix_error)
        mirror_layout.addWidget(mirror_hint)
        has_initial_mirror = bool((initial_dictionary_mirror_prefix or "").strip())
        self.mirror_toggle_button.setChecked(has_initial_mirror)
        self.mirror_container.setVisible(has_initial_mirror)
        if has_initial_mirror:
            self.mirror_toggle_button.setText(strings.FIRST_RUN_DIRECT_MIRROR_TOGGLE_HIDE)

        dict_layout.addWidget(dict_title)
        dict_layout.addWidget(self.dictionary_status_label)
        dict_layout.addWidget(self.dictionary_progress)
        dict_layout.addWidget(self.dictionary_banner)
        dict_layout.addLayout(dict_action_row)
        dict_layout.addWidget(self.mirror_toggle_button, 0, Qt.AlignmentFlag.AlignLeft)
        dict_layout.addWidget(self.mirror_container)

        direct_layout.addWidget(direct_message)
        direct_layout.addWidget(dict_card)
        self.model_toggle = QPushButton(strings.FIRST_RUN_MODEL_OPTION, direct_page)
        self.model_toggle.setCheckable(True)
        self.model_toggle.setObjectName("linkButton")
        self.model_toggle.toggled.connect(self._apply_mode_ui)
        direct_layout.addWidget(self.model_toggle, 0, Qt.AlignmentFlag.AlignLeft)
        self.model_fields = QWidget(direct_page)
        model_layout = QVBoxLayout(self.model_fields)
        model_layout.setContentsMargins(0, 0, 0, 0)
        model_layout.addWidget(direct_storage_note)
        model_layout.addWidget(provider_label)
        model_layout.addWidget(self.llm_provider_combo)
        model_layout.addWidget(llm_url_label)
        model_layout.addWidget(self.llm_base_url_edit)
        model_layout.addWidget(self.llm_base_url_error)
        model_layout.addWidget(llm_model_label)
        model_layout.addWidget(self.llm_model_edit)
        model_layout.addWidget(self.llm_model_error)
        model_layout.addWidget(llm_key_label)
        model_layout.addWidget(self._llm_key_field)
        model_layout.addWidget(self._existing_llm_key_note)
        direct_layout.addWidget(self.model_fields)
        direct_layout.addStretch(1)

        # -- remote mode page ----------------------------------------------
        remote_page = QWidget(body)
        remote_layout = QVBoxLayout(remote_page)
        remote_layout.setContentsMargins(0, 0, 0, 0)
        remote_layout.setSpacing(8)

        message_label = QLabel(strings.FIRST_RUN_MESSAGE, remote_page)
        message_label.setWordWrap(True)

        storage_note = QLabel(strings.FIRST_RUN_STORAGE_NOTE, remote_page)
        storage_note.setObjectName("emptySubtitle")
        storage_note.setWordWrap(True)

        base_url_label = QLabel(strings.SETTINGS_BASE_URL_LABEL, remote_page)
        self.base_url_edit = QLineEdit(initial_base_url or "", remote_page)
        self.base_url_edit.setPlaceholderText(strings.SETTINGS_BASE_URL_PLACEHOLDER)
        base_url_label.setBuddy(self.base_url_edit)
        self.base_url_edit.textChanged.connect(self._on_base_url_changed)
        self.base_url_error = FieldError(remote_page)

        field_label = QLabel(strings.TOKEN_DIALOG_LABEL, remote_page)
        self._field = TokenField(remote_page)
        self.token_edit = self._field.edit
        field_label.setBuddy(self.token_edit)
        self.token_edit.textChanged.connect(self._on_token_changed)

        self._existing_token_note = QLabel(
            strings.FIRST_RUN_EXISTING_TOKEN_NOTE, remote_page
        )
        self._existing_token_note.setObjectName("secondaryText")
        self._existing_token_note.setWordWrap(True)
        self._existing_token_note.setVisible(False)

        remote_layout.addWidget(message_label)
        remote_layout.addWidget(storage_note)
        remote_layout.addWidget(base_url_label)
        remote_layout.addWidget(self.base_url_edit)
        remote_layout.addWidget(self.base_url_error)
        remote_layout.addWidget(field_label)
        remote_layout.addWidget(self._field)
        remote_layout.addWidget(self._existing_token_note)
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

        self.scroll_area = QScrollArea(self)
        self.scroll_area.setWidget(body)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.quit_button = QPushButton(strings.FIRST_RUN_QUIT_BUTTON, self)
        self.quit_button.setObjectName("secondaryButton")
        self.quit_button.clicked.connect(self.reject)
        self.later_button = self.quit_button

        self.test_connection_button = QPushButton(strings.FIRST_RUN_DIRECT_TEST_BUTTON, self)
        self.test_connection_button.setObjectName("secondaryButton")
        self.test_connection_button.clicked.connect(self._on_test_connection_clicked)

        self.continue_button = QPushButton(strings.FIRST_RUN_DIRECT_CONTINUE_BUTTON, self)
        self.continue_button.setObjectName("primaryButton")
        self.continue_button.setDefault(True)
        self.continue_button.clicked.connect(self._on_continue_clicked)

        self.local_only_button = QPushButton(strings.FIRST_RUN_DIRECT_LOCAL_ONLY_BUTTON, self)
        self.local_only_button.setObjectName("primaryButton")
        self.local_only_button.clicked.connect(self._on_local_only_clicked)

        button_row = QHBoxLayout()
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setSpacing(8)
        button_row.addWidget(self.quit_button)
        button_row.addStretch(1)
        button_row.addWidget(self.local_only_button)
        button_row.addWidget(self.test_connection_button)
        button_row.addWidget(self.continue_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        layout.addWidget(self.scroll_area, 1)
        layout.addLayout(button_row)

        # Initialize direct-mode fields from preset or saved values.
        preset_key = provider_preset_key(initial_llm_provider_preset)
        preset_index = max(0, self.llm_provider_combo.findData(preset_key))
        self.llm_provider_combo.setCurrentIndex(preset_index)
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

        effective_mode = MODE_REMOTE if initial_mode == MODE_REMOTE else MODE_DIRECT
        self.select_mode(effective_mode)

        if self._dictionary_bootstrap is not None:
            self._dictionary_bootstrap.add_progress_listener(self._bridge.progressReceived.emit)
            self._listener_attached = True
            self._render_dictionary_snapshot(self._dictionary_bootstrap.snapshot())

        fit_to_workspace(
            self,
            PAIRING_PREFERRED_MINIMUM,
            PAIRING_DEFAULT_SIZE,
            PAIRING_ABSOLUTE_MINIMUM,
        )

    # -- public API --------------------------------------------------------

    def selected_mode(self) -> str:
        return MODE_REMOTE if self.remote_mode_radio.isChecked() else MODE_DIRECT

    def select_mode(self, mode: str) -> None:
        is_remote = mode == MODE_REMOTE
        self.remote_mode_radio.blockSignals(True)
        self.direct_mode_radio.blockSignals(True)
        self.remote_mode_radio.setChecked(is_remote)
        self.direct_mode_radio.setChecked(not is_remote)
        self.remote_mode_radio.blockSignals(False)
        self.direct_mode_radio.blockSignals(False)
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
        """Whether the dialog was accepted via the local-dictionary-only path."""
        return self._accepted_local_only

    def dictionary_mirror_prefix(self) -> str | None:
        raw = self.mirror_prefix_edit.text().strip()
        if not raw:
            return None
        return normalize_mirror_prefix(raw) or raw

    def bootstrap_started(self) -> bool:
        return self._bootstrap_started_by_dialog

    def show_mirror_prefix_error(self, text: str) -> None:
        self.select_mode(MODE_DIRECT)
        if not self.mirror_toggle_button.isChecked():
            self.mirror_toggle_button.setChecked(True)
        self.mirror_container.setVisible(True)
        self.mirror_prefix_error.show_error(text)
        mark_field_invalid(self.mirror_prefix_edit, True)
        self.mirror_prefix_edit.setFocus()

    def show_base_url_error(self, text: str) -> None:
        self.select_mode(MODE_REMOTE)
        self.base_url_error.show_error(text)
        mark_field_invalid(self.base_url_edit, True)
        self.base_url_edit.setFocus()

    def show_llm_base_url_error(self, text: str) -> None:
        self.select_mode(MODE_DIRECT)
        self.model_toggle.setChecked(True)
        self.llm_base_url_error.show_error(text)
        mark_field_invalid(self.llm_base_url_edit, True)
        self.llm_base_url_edit.setFocus()

    def show_llm_model_error(self, text: str) -> None:
        self.select_mode(MODE_DIRECT)
        self.model_toggle.setChecked(True)
        self.llm_model_error.show_error(text)
        mark_field_invalid(self.llm_model_edit, True)
        self.llm_model_edit.setFocus()

    def show_store_error(self, text: str) -> None:
        """Report that the credential could not be stored, and stay open."""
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
        if not checked:
            return
        self._cancel_test_connection(clear_banner=True)
        self._apply_mode_ui()

    def _apply_mode_ui(self) -> None:
        is_remote = self.selected_mode() == MODE_REMOTE
        self.advanced_remote.setVisible(not is_remote)
        self.remote_mode_radio.setVisible(is_remote)
        configure_model = self.model_toggle.isChecked()
        self.model_fields.setVisible(configure_model)
        self.model_toggle.setText(strings.FIRST_RUN_MODEL_HIDE if configure_model else strings.FIRST_RUN_MODEL_OPTION)
        self.test_connection_button.setVisible(is_remote or configure_model)
        self.continue_button.setVisible(is_remote or configure_model)
        self.continue_button.setDefault(is_remote or configure_model)
        self.local_only_button.setDefault(not is_remote and not configure_model)
        self.local_only_button.setVisible(not is_remote and not configure_model)
        self.mode_stack.setCurrentIndex(1 if is_remote else 0)
        if is_remote:
            self.setWindowTitle(strings.FIRST_RUN_TITLE)
            self._headline.setText(strings.FIRST_RUN_HEADLINE)
            self.test_connection_button.setText(strings.FIRST_RUN_TEST_BUTTON)
            self.continue_button.setText(strings.FIRST_RUN_CONTINUE_BUTTON)
        else:
            self.setWindowTitle(strings.FIRST_RUN_DIRECT_HEADLINE)
            self._headline.setText(strings.FIRST_RUN_DIRECT_HEADLINE)
            self.test_connection_button.setText(
                "测试模型连接" if self._dictionary_bootstrap is not None
                and self._dictionary_bootstrap.owner is None else strings.FIRST_RUN_DIRECT_TEST_BUTTON
            )
            self.continue_button.setText(strings.FIRST_RUN_DIRECT_CONTINUE_BUTTON)
        self._sync_action_state()

    # -- direct preset & field handlers ------------------------------------

    def _clear_llm_key_for_origin_change(self, *, force: bool = False) -> None:
        """Bind an unbound pending key to the first valid origin; clear on cross-origin."""
        raw_key = self.llm_api_key_edit.text()
        if not raw_key.strip():
            if force and raw_key:
                self.llm_api_key_edit.blockSignals(True)
                self.llm_api_key_edit.clear()
                self.llm_api_key_edit.blockSignals(False)
            self._llm_key_origin = None
            return
        current_origin = credential_origin(self.llm_base_url_edit.text())
        if force:
            self.llm_api_key_edit.blockSignals(True)
            self.llm_api_key_edit.clear()
            self.llm_api_key_edit.blockSignals(False)
            self._llm_key_origin = None
            return
        if self._llm_key_origin is None:
            if current_origin is not None:
                self._llm_key_origin = current_origin
            return
        if current_origin != self._llm_key_origin:
            self.llm_api_key_edit.blockSignals(True)
            self.llm_api_key_edit.clear()
            self.llm_api_key_edit.blockSignals(False)
            self._llm_key_origin = None

    def _on_provider_changed(self) -> None:
        key = str(self.llm_provider_combo.currentData() or "deepseek")
        spec = provider_preset_spec(key)
        known_urls = {p.default_base_url for p in LLM_PROVIDER_PRESETS}
        known_models = {p.default_model for p in LLM_PROVIDER_PRESETS}
        previous_origin = credential_origin(self.llm_base_url_edit.text())
        if key != "custom":
            self.llm_base_url_edit.setText(spec.default_base_url)
            self.llm_model_edit.setText(spec.default_model)
        else:
            if self.llm_base_url_edit.text().strip() in known_urls:
                self.llm_base_url_edit.clear()
            if self.llm_model_edit.text().strip() in known_models:
                self.llm_model_edit.clear()
        new_origin = credential_origin(self.llm_base_url_edit.text())
        if new_origin != previous_origin or key == "custom":
            self._clear_llm_key_for_origin_change(force=True)
        self._cancel_test_connection(clear_banner=True)
        self._sync_action_state()

    def _on_llm_base_url_changed(self) -> None:
        self.llm_base_url_error.clear()
        mark_field_invalid(self.llm_base_url_edit, False)
        self._clear_llm_key_for_origin_change()
        self._cancel_test_connection(clear_banner=True)
        self._sync_action_state()

    def _on_llm_model_changed(self) -> None:
        self.llm_model_error.clear()
        mark_field_invalid(self.llm_model_edit, False)
        self._cancel_test_connection(clear_banner=True)
        self._sync_action_state()

    def _on_llm_key_changed(self) -> None:
        if self.llm_api_key_edit.text().strip():
            if self._llm_key_origin is None:
                self._llm_key_origin = credential_origin(self.llm_base_url_edit.text())
        else:
            self._llm_key_origin = None
        self._cancel_test_connection(clear_banner=True)
        self._sync_action_state()

    def _on_mirror_toggled(self, checked: bool) -> None:
        self.mirror_container.setVisible(checked)
        self.mirror_toggle_button.setText(
            strings.FIRST_RUN_DIRECT_MIRROR_TOGGLE_HIDE
            if checked
            else strings.FIRST_RUN_DIRECT_MIRROR_TOGGLE_SHOW
        )

    def _on_mirror_prefix_changed(self) -> None:
        self.mirror_prefix_error.clear()
        mark_field_invalid(self.mirror_prefix_edit, False)

    # -- remote field handlers ---------------------------------------------

    def _on_base_url_changed(self) -> None:
        self.base_url_error.clear()
        mark_field_invalid(self.base_url_edit, False)
        self._cancel_test_connection(clear_banner=True)
        self._sync_action_state()

    def _on_token_changed(self) -> None:
        self._cancel_test_connection(clear_banner=True)
        self._sync_action_state()

    # -- credential lookup helpers -----------------------------------------

    def _has_stored_token_for(self, url: str) -> bool:
        if not url or not usable_base_url(url):
            return False
        origin = credential_origin(url)
        if origin is None:
            return False
        try:
            return bool(call_with_origin(has_token, origin=origin))
        except CredentialStoreUnavailable:
            return False

    def _effective_token(self) -> str | None:
        entered = self.token()
        if entered:
            return entered
        url = self.base_url()
        if not url or not usable_base_url(url):
            return None
        origin = credential_origin(url)
        if origin is None:
            return None
        try:
            stored = call_with_origin(read_token, origin=origin)
        except CredentialStoreUnavailable:
            return None
        return stored or None

    def _has_stored_llm_key_for(self, url: str) -> bool:
        if not url or not usable_base_url(url):
            return False
        origin = credential_origin(url)
        if origin is None:
            return False
        try:
            return bool(has_llm_api_key(origin=origin))
        except CredentialStoreUnavailable:
            return False

    def _effective_llm_api_key(self) -> str | None:
        entered = self.llm_api_key()
        if entered:
            return entered
        url = self.llm_base_url()
        if not url or not usable_base_url(url):
            return None
        origin = credential_origin(url)
        if origin is None:
            return None
        try:
            stored = read_llm_api_key(origin=origin)
        except CredentialStoreUnavailable:
            return None
        return stored or None

    def _sync_action_state(self) -> None:
        stored_token = self.uses_existing_token()
        self._existing_token_note.setVisible(stored_token)
        stored_key = self.uses_existing_llm_api_key()
        self._existing_llm_key_note.setVisible(stored_key)
        importing = self._importing_dictionary
        self.local_only_button.setEnabled(not importing)
        if self.selected_mode() == MODE_REMOTE:
            self.continue_button.setEnabled((not importing) and bool(self.token() or stored_token))
        else:
            self.continue_button.setEnabled(
                (not importing) and bool(self.llm_api_key() or stored_key)
            )

    # -- validation --------------------------------------------------------

    def _validate_base_url(self) -> str | None:
        candidate = self.base_url()
        if not candidate:
            self.show_base_url_error(strings.FIELD_ERROR_BASE_URL_REQUIRED)
            return None
        if not usable_base_url(candidate):
            self.show_base_url_error(strings.SETTINGS_INVALID_BASE_URL_MESSAGE)
            return None
        if self._validator is not None:
            message = self._validator(candidate)
            if message:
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
            return
        self._start_remote_test()

    def _start_remote_test(self) -> None:
        candidate = self._validate_base_url()
        if candidate is None:
            return
        secret = self._effective_token()
        if not secret:
            self._banner.show_message(strings.FIELD_ERROR_TOKEN_REQUIRED, SEVERITY_WARN)
            self.token_edit.setFocus()
            return
        self._cancel_test_connection()
        generation = self._test_generation
        self._progress.start()
        self.test_connection_button.setEnabled(False)
        self._banner.show_message(strings.FIRST_RUN_TESTING_MESSAGE, SEVERITY_INFO)
        self._schedule_or_run_test(
            lambda _inline: self._run_remote_test(generation, candidate, secret)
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
        self._cancel_test_connection()
        generation = self._test_generation
        self._progress.start()
        self.test_connection_button.setEnabled(False)
        self._banner.show_message(strings.FIRST_RUN_DIRECT_TESTING_MESSAGE, SEVERITY_INFO)
        self._schedule_or_run_test(
            lambda inline: self._run_direct_test(
                generation, base_url, model, secret, await_bootstrap=inline
            )
        )

    def _schedule_or_run_test(self, factory: Callable[[bool], Awaitable[None]]) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(factory(True))
        else:
            self._test_task = asyncio.ensure_future(factory(False))

    async def _run_direct_test(
        self,
        generation: int,
        base_url: str,
        model: str,
        secret: str,
        *,
        await_bootstrap: bool = False,
    ) -> None:
        try:
            outcome = await self._llm_connection_tester(base_url, model, secret)
        except asyncio.CancelledError:
            return
        except Exception:  # noqa: BLE001 - network errors surface inside the dialog
            if generation != self._test_generation:
                return
            self._banner.show_message(strings.FIRST_RUN_DIRECT_TEST_OFFLINE, SEVERITY_DANGER)
        else:
            if generation != self._test_generation:
                return
            self._banner.show_message(outcome.message, outcome.severity)
            if outcome.ok:
                self._maybe_start_dictionary_bootstrap()
                if await_bootstrap and self._bootstrap_task is not None:
                    await self._bootstrap_task
        finally:
            if generation == self._test_generation:
                self._progress.stop()
                self.test_connection_button.setEnabled(True)
                self._test_task = None

    async def _run_remote_test(
        self, generation: int, base_url: str, secret: str
    ) -> None:
        try:
            meta = await self._connection_tester(base_url, secret)
        except asyncio.CancelledError:
            return
        except ClientError as exc:
            if generation != self._test_generation:
                return
            presentation = error_presentation.presentation_for(exc.code, exc.detail)
            severity = (
                SEVERITY_DANGER
                if presentation.severity == SEVERITY_DANGER
                else SEVERITY_WARN
            )
            self._banner.show_message(
                presentation.message,
                severity,
                request_id=exc.request_id,
            )
        except Exception:  # noqa: BLE001 - network/transport errors surface inside the dialog
            if generation != self._test_generation:
                return
            self._banner.show_message(strings.ERROR_MSG_UNKNOWN, SEVERITY_DANGER)
        else:
            if generation != self._test_generation:
                return
            revision = meta.source_commit or strings.STATUS_UNKNOWN_VALUE
            short_revision = revision[:12] if meta.source_commit else revision
            if meta.api_version in SUPPORTED_API_VERSIONS:
                message = strings.FIRST_RUN_TEST_SUCCESS.format(
                    service_version=meta.service_version,
                    revision=short_revision,
                    term_count=meta.term_count,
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
            self._banner.show_message(
                message,
                severity,
                request_id=meta.request_id,
            )
        finally:
            if generation == self._test_generation:
                self._progress.stop()
                self.test_connection_button.setEnabled(True)
                self._test_task = None

    # -- local dictionary bootstrap ----------------------------------------

    def _effective_bootstrap(self) -> ManagedDictionary:
        if self._dictionary_bootstrap is None:
            self._dictionary_bootstrap = ManagedDictionary()
            self._dictionary_bootstrap.add_progress_listener(
                self._bridge.progressReceived.emit
            )
            self._listener_attached = True
        return self._dictionary_bootstrap

    def _maybe_start_dictionary_bootstrap(self) -> None:
        if self._importing_dictionary:
            return
        bootstrap = self._dictionary_bootstrap
        if bootstrap is None:
            return
        snap = bootstrap.snapshot()
        if (
            bootstrap.owner is None or bootstrap.owner.manager.data_status is None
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
            snapshot = asyncio.run(bootstrap.update(base_url_prefix=prefix))
            self._render_dictionary_snapshot(snapshot)
        else:
            self._bootstrap_task = asyncio.ensure_future(
                self._run_dictionary_bootstrap(base_url_prefix=prefix)
            )

    def _on_import_dictionary_clicked(self) -> None:
        chosen, _selected_filter = QFileDialog.getOpenFileName(
            self,
            strings.SETTINGS_DICTIONARY_IMPORT_TITLE,
            "",
            strings.SETTINGS_DICTIONARY_IMPORT_FILTER,
        )
        if not chosen:
            return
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
            self._import_task = asyncio.ensure_future(
                self._run_dictionary_import(bootstrap, source)
            )

    async def _run_dictionary_import(
        self, bootstrap: ManagedDictionary, source: Path
    ) -> None:
        try:
            snapshot = await bootstrap.import_terms_db(source)
        except asyncio.CancelledError:
            self._importing_dictionary = False
            self._sync_action_state()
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
        self.dictionary_banner.show_message(
            template.format(revision=short_rev),
            SEVERITY_INFO,
        )

    def _finish_dictionary_import_error(self, exc: BaseException) -> None:
        self._importing_dictionary = False
        if self._dictionary_bootstrap is not None:
            self._render_dictionary_snapshot(self._dictionary_bootstrap.snapshot())
        else:
            self.dictionary_progress.stop()
            self.dictionary_import_button.setEnabled(True)
        self._sync_action_state()
        self.dictionary_banner.show_message(
            strings.SETTINGS_DICTIONARY_IMPORT_FAILED.format(error=str(exc)),
            SEVERITY_DANGER,
        )

    async def _run_dictionary_bootstrap(
        self, *, base_url_prefix: str | None = None
    ) -> None:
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
        # The download readout rides on the progress event, not the snapshot:
        # keep the latest one (and drop it outside a download) so every
        # snapshot render while downloading shows the live counts.
        if progress.state == STATE_DOWNLOADING and progress.fraction is not None:
            self._download_detail = progress.message or ""
        else:
            self._download_detail = ""
        if progress.state == STATE_CANCELLED:
            self.dictionary_progress.stop()
            self.dictionary_cancel_button.setVisible(False)
            self.dictionary_retry_button.setVisible(True)
            self.dictionary_import_button.setEnabled(not self._importing_dictionary)
            self.dictionary_status_label.setText(strings.DICTIONARY_STATE_CANCELLED)
            return
        bootstrap = self._dictionary_bootstrap
        if bootstrap is not None:
            self._render_dictionary_snapshot(bootstrap.snapshot())

    def _render_dictionary_snapshot(self, snapshot: DictionarySnapshot) -> None:
        bootstrap = self._dictionary_bootstrap
        if bootstrap is not None and bootstrap.owner is None:
            self.dictionary_status_label.setText("进入本机直连模式后检查已有词库，缺少时自动下载。")
            self.dictionary_retry_button.hide()
            self.dictionary_cancel_button.hide()
            return
        self.dictionary_status_label.setText(
            describe_dictionary_snapshot(
                snapshot,
                self._download_detail if snapshot.state == STATE_DOWNLOADING else "",
            )
        )
        running = snapshot.preparing
        busy = running or self._importing_dictionary or self._bootstrap_task is not None
        if busy:
            self.dictionary_progress.start()
        else:
            self.dictionary_progress.stop()
        self.dictionary_import_button.setEnabled(not busy)
        self.dictionary_cancel_button.setVisible(running)
        self.dictionary_retry_button.setText(
            "重新连接" if bootstrap is not None and bootstrap.disconnected
            else strings.FIRST_RUN_DIRECT_DICT_RETRY_BUTTON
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
            self._dictionary_bootstrap.remove_progress_listener(
                self._bridge.progressReceived.emit
            )
            self._listener_attached = False

    # -- acceptance --------------------------------------------------------

    def _on_local_only_clicked(self) -> None:
        """Enter direct mode with local dictionary only (model API key configured later)."""
        if self._importing_dictionary:
            return
        ok, _prefix = self._validate_mirror_prefix()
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
        ok, _prefix = self._validate_mirror_prefix()
        if not ok:
            return
        self.accept()
