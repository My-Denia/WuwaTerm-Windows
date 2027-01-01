"""Service/meta status: version, data profile/commit, term count, model state,
and the active credential-store backend.
"""

from __future__ import annotations

import asyncio

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from .. import strings
from ..api import SUPPORTED_API_VERSIONS, ApiClient, MetaResult
from ..client_factory import DirectClient
from ..credentials import (
    CredentialStoreUnavailable,
    active_backend_name,
    call_with_origin,
    read_token,
)
from ..errors import ERROR_UNSUPPORTED_CORE, ClientError
from ..managed_client import ManagedClient
from . import error_presentation
from .components import (
    Banner,
    EmptyStateCard,
    ProgressLine,
    StatusStrip,
    apply_credential_backend,
    make_button,
    make_card,
    make_scroll_area,
)


class StatusView(QWidget):
    metaChanged = Signal(object)

    def __init__(
        self,
        api_client: ApiClient,
        parent: QWidget | None = None,
        *,
        on_enter_token: "object | None" = None,
        on_open_dictionary_settings: "object | None" = None,
    ) -> None:
        super().__init__(parent)
        self._on_enter_token = on_enter_token
        self._on_open_dictionary_settings = on_open_dictionary_settings
        self._api_client = api_client
        self._task: asyncio.Task | None = None
        self._generation = 0
        self._has_data = False
        self._endpoint_changed = False
        self._api_version_warned = False
        self._pending_manual_feedback = False
        self._active_silent = True

        self.service_version_value = QLabel(strings.STATUS_UNKNOWN_VALUE, self)
        self.data_profile_value = QLabel(strings.STATUS_UNKNOWN_VALUE, self)
        self.data_commit_value = QLabel(strings.STATUS_UNKNOWN_VALUE, self)
        self.term_count_value = QLabel(strings.STATUS_UNKNOWN_VALUE, self)
        self.model_configured_value = QLabel(strings.STATUS_UNKNOWN_VALUE, self)
        self._meta_value_labels = (
            self.service_version_value,
            self.data_profile_value,
            self.data_commit_value,
            self.term_count_value,
            self.model_configured_value,
        )
        self.keyring_backend_value = QLabel(self)
        self.credential_status_value = QLabel(self)

        self.refresh_button = make_button(
            strings.STATUS_REFRESH_BUTTON, self, object_name="primaryButton", clicked=self._on_refresh_clicked
        )
        self._progress = ProgressLine(self)
        self._banner = Banner(self)
        self._empty_card = EmptyStateCard(self)
        self.status_label = StatusStrip(self)

        self._service_card, service_layout = make_card(strings.STATUS_TAB_TITLE, self, spacing=12)
        service_form = self._make_form(
            (strings.STATUS_SERVICE_VERSION_LABEL, self.service_version_value),
            (strings.STATUS_DATA_PROFILE_LABEL, self.data_profile_value),
            (strings.STATUS_DATA_COMMIT_LABEL, self.data_commit_value),
            (strings.STATUS_TERM_COUNT_LABEL, self.term_count_value),
            (strings.STATUS_MODEL_CONFIGURED_LABEL, self.model_configured_value),
        )
        service_layout.addLayout(service_form)
        diagnostics = make_button(strings.TRANSLATE_DIAGNOSTICS, self._service_card, object_name="linkButton", checkable=True)
        service_layout.addWidget(diagnostics)
        for field in (self.service_version_value, self.data_profile_value, self.data_commit_value):
            service_form.setRowVisible(field, False)
            diagnostics.toggled.connect(lambda visible, row=field: service_form.setRowVisible(row, visible))

        self._credential_card, credential_layout = make_card(strings.SETTINGS_CREDENTIAL_SECTION_TITLE, self, spacing=12)
        credential_layout.addLayout(
            self._make_form(
                (strings.STATUS_KEYRING_BACKEND_LABEL, self.keyring_backend_value),
                (strings.SETTINGS_CREDENTIAL_SECTION_TITLE, self.credential_status_value),
            )
        )

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(8)
        action_row.addStretch(1)
        action_row.addWidget(self.refresh_button)

        body = QWidget(self)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(12, 12, 12, 12)
        body_layout.setSpacing(12)
        body_layout.addWidget(self._progress)
        body_layout.addWidget(self._banner)
        body_layout.addLayout(action_row)
        body_layout.addWidget(self._empty_card)
        body_layout.addWidget(self._service_card)
        body_layout.addWidget(self._credential_card)
        body_layout.addStretch(1)

        self.scroll_area = make_scroll_area(body, self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.scroll_area, 1)
        layout.addWidget(self.status_label)

        self._refresh_credential_labels()
        self._apply_empty_state()
        self._apply_endpoint_state()

    @staticmethod
    def _make_form(*rows: tuple[str, QWidget]) -> QFormLayout:
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(8)
        for label_text, widget in rows:
            form.addRow(label_text, widget)
        return form

    # -- public API --------------------------------------------------------

    def focus_input(self) -> None:
        self.refresh_button.setFocus()

    def set_api_client(self, api_client: ApiClient | DirectClient) -> None:
        self._api_client = api_client
        self._refresh_credential_labels()
        self._apply_empty_state()
        self._apply_endpoint_state()

    def refresh_credential_state(self) -> None:
        self._refresh_credential_labels()
        self._apply_empty_state()

    def _reset_meta_display(self, *, endpoint_changed: bool) -> None:
        self._generation += 1
        if self._task is not None and (endpoint_changed or not self._task.done()):
            self._task.cancel()
        self._task = None
        for label in self._meta_value_labels:
            label.setText(strings.STATUS_UNKNOWN_VALUE)
        if endpoint_changed:
            self.status_label.clear()
            self._banner.clear()
            self._api_version_warned = False
            self._endpoint_changed = True
        else:
            if self.status_label.text() == strings.STATUS_LOADING:
                self.status_label.clear()
            if self._api_version_warned:
                self._banner.clear()
                self._api_version_warned = False
        self._pending_manual_feedback = False
        self._active_silent = True
        self._progress.stop()
        self._has_data = False
        self._apply_empty_state()
        self._apply_endpoint_state()
        if endpoint_changed:
            self.metaChanged.emit(None)

    def reset_for_endpoint_change(self) -> None:
        self._reset_meta_display(endpoint_changed=True)

    def clear_stale_meta(self) -> None:
        self._reset_meta_display(endpoint_changed=False)

    def cancel_refresh(self) -> None:
        self._generation += 1
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None

    # -- internals ---------------------------------------------------------

    def _refresh_credential_labels(self) -> None:
        direct = isinstance(self._api_client, DirectClient)
        self._credential_card.setVisible(not direct)
        if direct:
            self.credential_status_value.clear()
            self.keyring_backend_value.clear()
            self.keyring_backend_value.setToolTip("")
            return
        try:
            apply_credential_backend(self.keyring_backend_value, active_backend_name())
        except Exception:
            self.keyring_backend_value.setText(strings.STATUS_UNKNOWN_VALUE)
            self.keyring_backend_value.setToolTip("")
        try:
            stored = call_with_origin(read_token, origin=self._api_client.current_origin) is not None
        except CredentialStoreUnavailable:
            credential_status = strings.SETTINGS_TOKEN_STATUS_UNKNOWN
        else:
            credential_status = strings.SETTINGS_TOKEN_STATUS_STORED if stored else strings.SETTINGS_TOKEN_STATUS_MISSING
        self.credential_status_value.setText(credential_status)

    def refresh_for_dictionary_state(self) -> None:
        self._apply_empty_state()
        self._apply_endpoint_state()

    def _can_refresh(self) -> bool:
        return self._api_client.is_configured and not getattr(self._api_client, "core_down", False)

    def _apply_endpoint_state(self) -> None:
        configured = self._can_refresh()
        if getattr(self._api_client, "core_down", False):
            self._banner.clear()
        busy_manual = (
            self._task is not None
            and not self._task.done()
            and (not self._active_silent or self._pending_manual_feedback)
        )
        self.refresh_button.setEnabled(configured and not busy_manual)
        unconfigured_tip = (
            strings.TOOLTIP_NEEDS_LOCAL_DICTIONARY
            if isinstance(self._api_client, DirectClient)
            else strings.TOOLTIP_NEEDS_ENDPOINT
        )
        self.refresh_button.setToolTip("" if configured else unconfigured_tip)

    def _apply_empty_state(self) -> None:
        if self._has_data:
            self._empty_card.setVisible(False)
            self._service_card.setVisible(True)
            return
        if not self._can_refresh():
            if isinstance(self._api_client, DirectClient):
                action = (
                    (strings.ACTION_OPEN_DICTIONARY_SETTINGS, self._on_open_dictionary_settings)
                    if callable(self._on_open_dictionary_settings)
                    else None
                )
                subtitle = (
                    strings.DICTIONARY_CORE_DISCONNECTED
                    if getattr(self._api_client, "core_down", False)
                    else strings.EMPTY_DIRECT_DICTIONARY_SUBTITLE
                )
                self._empty_card.set_content(strings.EMPTY_STATUS_UNCONFIGURED_TITLE, subtitle, action)
            else:
                self._empty_card.set_content(strings.EMPTY_STATUS_UNCONFIGURED_TITLE, strings.EMPTY_UNCONFIGURED_SUBTITLE)
        elif self._endpoint_changed:
            self._empty_card.set_content(
                strings.ENDPOINT_CHANGED_TITLE,
                strings.ENDPOINT_CHANGED_SUBTITLE,
                (strings.STATUS_REFRESH_BUTTON, self._on_refresh_clicked),
            )
        else:
            self._empty_card.set_content(
                strings.EMPTY_STATUS_TITLE,
                strings.EMPTY_STATUS_SUBTITLE,
                (strings.STATUS_REFRESH_BUTTON, self._on_refresh_clicked),
            )
        self._empty_card.setVisible(True)
        self._service_card.setVisible(False)

    def refresh_meta(self, *, silent: bool = False) -> None:
        if not silent:
            self._pending_manual_feedback = True
            if self._task is not None and not self._task.done():
                if self._active_silent:
                    self._active_silent = False
                    self.refresh_button.setEnabled(False)
                    self._banner.clear()
                    self._progress.start()
                    self.status_label.set_text(strings.STATUS_LOADING)
                return
        elif self._task is not None and not self._task.done():
            return
        if not self._can_refresh():
            self._pending_manual_feedback = False
            return
        self._generation += 1
        self._task = asyncio.ensure_future(self._run_refresh(self._generation, silent=silent))

    def _on_refresh_clicked(self) -> None:
        self.refresh_meta(silent=False)

    async def _run_refresh(self, generation: int, *, silent: bool = False) -> None:
        self._active_silent = silent and not self._pending_manual_feedback
        self.refresh_button.setEnabled(self._active_silent and self._can_refresh())
        if not self._active_silent:
            self._banner.clear()
            self._progress.start()
            self.status_label.set_text(strings.STATUS_LOADING)
        try:
            meta = await self._api_client.get_meta()
        except ClientError as exc:
            if generation != self._generation:
                return
            if not self._active_silent or exc.code == ERROR_UNSUPPORTED_CORE:
                self._show_error(exc)
            elif self.status_label.text() == strings.STATUS_LOADING:
                self.status_label.clear()
        else:
            if generation != self._generation:
                return
            self._show_meta(meta)
            if not self._active_silent:
                self.status_label.set_text(strings.STATUS_BAR_DONE)
            elif self.status_label.text() == strings.STATUS_LOADING:
                self.status_label.clear()
        finally:
            if generation == self._generation:
                self._pending_manual_feedback = False
                self._active_silent = True
                self._progress.stop()
                self._task = None
                self._refresh_credential_labels()
                self._apply_empty_state()
                self._apply_endpoint_state()

    def _show_error(self, exc: ClientError) -> None:
        presentation = error_presentation.presentation_for(exc.code)
        if presentation.surface == error_presentation.SURFACE_STATUS:
            self.status_label.set_text(presentation.message)
            return
        actions: tuple = ()
        label = presentation.action_label
        if presentation.action == error_presentation.ACTION_RETRY and label:
            actions = ((label, self._on_refresh_clicked),)
        elif (
            presentation.action == error_presentation.ACTION_ENTER_TOKEN
            and label
            and self._on_enter_token is not None
        ):
            actions = ((label, self._on_enter_token),)
        self._banner.show_message(
            presentation.message, presentation.severity, actions=actions, request_id=exc.request_id
        )
        self.status_label.set_text(strings.STATUS_BAR_LAST_REQUEST_FAILED)

    def _show_meta(self, meta: MetaResult) -> None:
        self.service_version_value.setText(meta.service_version)
        self.data_profile_value.setText(meta.source_profile or strings.STATUS_UNKNOWN_VALUE)
        self.data_commit_value.setText(meta.source_commit or strings.STATUS_UNKNOWN_VALUE)
        self.term_count_value.setText(str(meta.term_count))
        if isinstance(self._api_client, ManagedClient) and self._api_client.model_pending:
            model_configured = strings.DIRECT_MODEL_APPLYING
        else:
            model_configured = strings.STATUS_YES if meta.llm_configured else strings.STATUS_NO
        self.model_configured_value.setText(model_configured)
        self._has_data = True
        self._endpoint_changed = False
        self._apply_api_version(meta)
        self.metaChanged.emit(meta)

    def _apply_api_version(self, meta: MetaResult) -> None:
        if meta.api_version in SUPPORTED_API_VERSIONS:
            if self._api_version_warned:
                self._banner.clear()
                self._api_version_warned = False
            return
        self._banner.show_message(
            strings.STATUS_API_VERSION_UNSUPPORTED.format(
                reported=meta.api_version,
                supported=strings.LIST_SEPARATOR.join(SUPPORTED_API_VERSIONS),
            ),
            error_presentation.SEVERITY_WARN,
            request_id=meta.request_id,
        )
        self._api_version_warned = True
