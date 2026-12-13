"""One-step Core server pairing dialog, invoked on demand from online entry points.

Collects the Core server address and device token on the same screen, supports
a live ``GET /v1/meta`` connection check, and defers cleanly to offline
manuscript editing when cancelled. The caller remains responsible for persisting
both settings and keeping the dialog open if OS keyring storage fails.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .. import strings
from ..api import SUPPORTED_API_VERSIONS, ApiClient, MetaResult
from ..config import usable_base_url
from ..credentials import (
    CredentialStoreUnavailable,
    call_with_origin,
    credential_origin,
    has_token,
    read_token,
)
from ..errors import ClientError
from . import error_presentation
from .components import (
    Banner,
    FieldError,
    ProgressLine,
    fit_to_workspace,
    mark_field_invalid,
)
from .error_presentation import SEVERITY_DANGER, SEVERITY_INFO, SEVERITY_WARN
from .token_dialog import TokenField

BaseUrlValidator = Callable[[str], "str | None"]
ConnectionTester = Callable[[str, str], Awaitable[MetaResult]]

PAIRING_PREFERRED_MINIMUM = (480, 380)
PAIRING_DEFAULT_SIZE = (580, 480)
PAIRING_ABSOLUTE_MINIMUM = (320, 240)


async def _default_test_connection(base_url: str, token: str) -> MetaResult:
    client = ApiClient(base_url, token_provider=lambda: token)
    try:
        return await client.get_meta()
    finally:
        await client.aclose()


class FirstRunDialog(QDialog):
    """One-step Core server address and device token pairing wizard."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        initial_base_url: str | None = None,
        validator: BaseUrlValidator | None = None,
        connection_tester: ConnectionTester | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(strings.FIRST_RUN_TITLE)
        self._validator = validator
        self._connection_tester = connection_tester or _default_test_connection
        self._test_task: asyncio.Task | None = None
        self._test_generation = 0

        body = QWidget(self)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(10)

        headline = QLabel(strings.FIRST_RUN_HEADLINE, body)
        headline.setObjectName("pageTitle")
        headline.setWordWrap(True)

        message_label = QLabel(strings.FIRST_RUN_MESSAGE, body)
        message_label.setWordWrap(True)

        # Where the secret ends up, said before it is typed rather than after.
        # It is the difference between pasting a credential into an
        # application and pasting one into a file.
        storage_note = QLabel(strings.FIRST_RUN_STORAGE_NOTE, body)
        storage_note.setObjectName("emptySubtitle")
        storage_note.setWordWrap(True)

        base_url_label = QLabel(strings.SETTINGS_BASE_URL_LABEL, body)
        self.base_url_edit = QLineEdit(initial_base_url or "", body)
        self.base_url_edit.setPlaceholderText(strings.SETTINGS_BASE_URL_PLACEHOLDER)
        base_url_label.setBuddy(self.base_url_edit)
        self.base_url_edit.textChanged.connect(self._on_base_url_changed)
        self.base_url_error = FieldError(body)

        field_label = QLabel(strings.TOKEN_DIALOG_LABEL, body)
        self._field = TokenField(body)
        self.token_edit = self._field.edit
        field_label.setBuddy(self.token_edit)
        self.token_edit.textChanged.connect(self._on_token_changed)

        self._existing_token_note = QLabel(strings.FIRST_RUN_EXISTING_TOKEN_NOTE, body)
        self._existing_token_note.setObjectName("secondaryText")
        self._existing_token_note.setWordWrap(True)
        self._existing_token_note.setVisible(False)

        self._progress = ProgressLine(body)
        # Reports connection-test results and retryable credential-store errors
        # inside the dialog so entered fields stay intact.
        self._banner = Banner(body)

        body_layout.addWidget(headline)
        body_layout.addWidget(message_label)
        body_layout.addWidget(storage_note)
        body_layout.addWidget(base_url_label)
        body_layout.addWidget(self.base_url_edit)
        body_layout.addWidget(self.base_url_error)
        body_layout.addWidget(field_label)
        body_layout.addWidget(self._field)
        body_layout.addWidget(self._existing_token_note)
        body_layout.addWidget(self._progress)
        body_layout.addWidget(self._banner)
        body_layout.addStretch(1)

        self.scroll_area = QScrollArea(self)
        self.scroll_area.setWidget(body)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.quit_button = QPushButton(strings.FIRST_RUN_QUIT_BUTTON, self)
        self.quit_button.setObjectName("secondaryButton")
        self.quit_button.clicked.connect(self.reject)
        self.later_button = self.quit_button

        self.test_connection_button = QPushButton(strings.FIRST_RUN_TEST_BUTTON, self)
        self.test_connection_button.setObjectName("secondaryButton")
        self.test_connection_button.clicked.connect(self._on_test_connection_clicked)

        self.continue_button = QPushButton(strings.FIRST_RUN_CONTINUE_BUTTON, self)
        self.continue_button.setObjectName("primaryButton")
        self.continue_button.setDefault(True)
        self.continue_button.clicked.connect(self._on_continue_clicked)

        button_row = QHBoxLayout()
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setSpacing(8)
        button_row.addWidget(self.quit_button)
        button_row.addStretch(1)
        button_row.addWidget(self.test_connection_button)
        button_row.addWidget(self.continue_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        layout.addWidget(self.scroll_area, 1)
        layout.addLayout(button_row)

        fit_to_workspace(
            self,
            PAIRING_PREFERRED_MINIMUM,
            PAIRING_DEFAULT_SIZE,
            PAIRING_ABSOLUTE_MINIMUM,
        )
        self._sync_token_state()

    # -- public API --------------------------------------------------------

    def base_url(self) -> str:
        return self.base_url_edit.text().strip()

    def token(self) -> str:
        return self.token_edit.text().strip()

    def uses_existing_token(self) -> bool:
        return not self.token() and self._has_stored_token_for(self.base_url())

    def show_base_url_error(self, text: str) -> None:
        self.base_url_error.show_error(text)
        mark_field_invalid(self.base_url_edit, True)
        self.base_url_edit.setFocus()

    def show_store_error(self, text: str) -> None:
        """Report that the credential could not be stored, and stay open."""
        self._banner.show_message(text, SEVERITY_DANGER)

    def reject(self) -> None:
        self._cancel_test_connection()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._cancel_test_connection()
        super().closeEvent(event)

    # -- internals ---------------------------------------------------------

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

    def _sync_token_state(self) -> None:
        stored_available = self.uses_existing_token()
        self._existing_token_note.setVisible(stored_available)
        self.continue_button.setEnabled(bool(self.token() or stored_available))

    def _on_base_url_changed(self) -> None:
        self.base_url_error.clear()
        mark_field_invalid(self.base_url_edit, False)
        self._cancel_test_connection(clear_banner=True)
        self._sync_token_state()

    def _on_token_changed(self) -> None:
        self._cancel_test_connection(clear_banner=True)
        self._sync_token_state()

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
        coro = self._run_test_connection(generation, candidate, secret)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(coro)
        else:
            self._test_task = asyncio.ensure_future(coro)

    async def _run_test_connection(
        self, generation: int, base_url: str, secret: str
    ) -> None:
        try:
            meta = await self._connection_tester(base_url, secret)
        except asyncio.CancelledError:
            return
        except ClientError as exc:
            if generation != self._test_generation:
                return
            presentation = error_presentation.presentation_for(exc.code)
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

    def _on_continue_clicked(self) -> None:
        """Accept only when both a usable server address and a token are ready."""
        if not self.token() and not self.uses_existing_token():
            self.token_edit.setFocus()
            return
        if self._validate_base_url() is None:
            return
        self._cancel_test_connection()
        self.accept()
