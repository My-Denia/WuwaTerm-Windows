"""Local Core versions on the dictionary settings page."""

from __future__ import annotations

import asyncio

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .. import __version__, core_updates, strings
from ..managed_client import ManagedDictionary
from .components import ChevronComboBox, ProgressLine


def core_serving(manager) -> bool:
    """Whether a Core passed every startup check and is still alive. The
    handshake arrives before those checks; the client only after them."""
    return manager is not None and manager.running and manager.client is not None


def fallback_notice(choice: core_updates.RuntimeChoice) -> str:
    """What an automatic fallback did. Say it only while a Core is serving: until
    then nothing has been fallen back to."""
    template = strings.CORE_FALLBACK if choice.recorded else strings.CORE_FALLBACK_UNSAVED
    target = strings.CORE_FALLBACK_BUILTIN if choice.origin == "builtin" else f" {choice.version}"
    return template.format(version=choice.fallback_from, target=target)


class _CoreActions(QObject):
    """Keep one operation and its result across modal settings dialogs."""

    changed = Signal()

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.task: asyncio.Task | None = None
        self.versions: tuple[core_updates.CoreVersion, ...] = ()
        self.message = strings.CORE_UNCHECKED

    def start(
        self, service: core_updates.CoreUpdateService, version: str | None
    ) -> None:
        if self.task is not None:
            return
        self.message = (
            strings.CORE_INSTALLING.format(version=version)
            if version
            else strings.CORE_CHECKING
        )
        self.task = asyncio.create_task(self._run(service, version))
        self.changed.emit()

    async def _run(
        self, service: core_updates.CoreUpdateService, version: str | None
    ) -> None:
        try:
            if version is None:
                self.versions = await service.available()
                self.message = (
                    strings.CORE_LATEST.format(version=self.versions[0].version)
                    if self.versions
                    else strings.CORE_NO_RELEASES
                )
            else:
                await service.install(version)
                self.message = strings.CORE_SAVED
        except (core_updates.CoreUpdateError, OSError) as exc:
            if version is not None:
                self.message = strings.CORE_INSTALL_FAILED
            elif isinstance(exc, core_updates.CoreCheckError):
                self.message = strings.CORE_CHECK_ERRORS.get(exc.category, strings.CORE_CHECK_FAILED)
                if exc.category == "http" and exc.status is not None:
                    self.message = strings.CORE_CHECK_HTTP.format(status=exc.status)
                elif exc.category == "certificate" and exc.verify_code is not None:
                    self.message += strings.CORE_CHECK_CERTIFICATE_CODE.format(code=exc.verify_code)
            else:
                self.message = strings.CORE_CHECK_FAILED
        finally:
            self.task = None
            self.changed.emit()

    def select(self, service: core_updates.CoreUpdateService, *, builtin: bool) -> None:
        if self.task is not None:
            return
        try:
            if builtin:
                service.restore_builtin()
            else:
                service.rollback()
        except (core_updates.CoreUpdateError, OSError):
            self.message = strings.CORE_SELECT_FAILED
        else:
            self.message = strings.CORE_SAVED
        self.changed.emit()


class CoreSettings(QFrame):
    """Display the live handshake separately from the next launch choice."""

    def __init__(self, feed: ManagedDictionary, host: QWidget):
        super().__init__(host)
        self.setObjectName("card")
        self.feed = feed
        service = feed.updates
        assert service is not None
        self.service = service
        self.actions = host.findChild(_CoreActions) or _CoreActions(host)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        title = QLabel(strings.CORE_TITLE, self)
        title.setObjectName("cardTitle")
        self.check = QPushButton(strings.CORE_CHECK, self)
        self.check.setObjectName("secondaryButton")
        self.check.clicked.connect(lambda: self.actions.start(service, None))
        header = QHBoxLayout()
        header.addWidget(title, 1)
        header.addWidget(self.check)
        layout.addLayout(header)

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(6)
        self.running = QLabel(self)
        self.next_start = QLabel(self)
        for label, value in (
            (strings.CORE_RUNNING, self.running),
            (strings.CORE_NEXT, self.next_start),
        ):
            value.setTextFormat(Qt.TextFormat.PlainText)
            value.setWordWrap(True)
            form.addRow(label, value)
        self.kernel = core_updates.editor_kernel_version()
        self.editor = QLabel(self)
        self.editor.setTextFormat(Qt.TextFormat.RichText)
        self.editor.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.editor.setOpenExternalLinks(True)
        self.editor.setWordWrap(True)
        form.addRow(strings.CORE_EDITOR, self.editor)
        layout.addLayout(form)

        self.notice = QLabel(self)
        self.notice.setWordWrap(True)
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.notice)
        self.status = QLabel(self)
        self.status.setObjectName("secondaryText")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self.progress = ProgressLine(self)
        layout.addWidget(self.progress)

        self.versions = ChevronComboBox(self)
        self.versions.setAccessibleName(strings.CORE_VERSIONS)
        self.install = QPushButton(strings.CORE_INSTALL, self)
        self.install.setObjectName("primaryButton")
        self.install.clicked.connect(
            lambda: self.actions.start(service, self.versions.currentData())
        )
        self.versions.setPlaceholderText(strings.CORE_VERSIONS)
        self.versions.currentIndexChanged.connect(self._enable_install)
        install_row = QHBoxLayout()
        install_row.addWidget(self.versions, 1)
        install_row.addWidget(self.install)
        layout.addLayout(install_row)

        self.rollback = QPushButton(self)
        self.restore = QPushButton(self)
        self.rollback.clicked.connect(
            lambda: self.actions.select(service, builtin=False)
        )
        self.restore.clicked.connect(lambda: self.actions.select(service, builtin=True))
        recovery = QHBoxLayout()
        for button in (self.rollback, self.restore):
            button.setObjectName("secondaryButton")
            recovery.addWidget(button)
        recovery.addStretch(1)
        layout.addLayout(recovery)
        self.actions.changed.connect(self.refresh)
        self.refresh()

    def _enable_install(self) -> None:
        self.install.setEnabled(self.versions.isEnabled() and self.versions.currentIndex() >= 0)

    def refresh_running(self) -> None:
        # Dictionary downloads publish frequent progress events. Only revisit
        # the on-disk selection on a session change (e.g. a failed trial).
        if core_updates.session_runtime() != self._choice:
            self.refresh()
        else:
            self._show_live_version()

    def _show_live_version(self) -> None:
        owner = self.feed.owner
        manager = owner.manager if owner is not None else None
        live = manager.handshake if manager and manager.running else None
        if live is None:
            self.running.setText(strings.CORE_OFFLINE)
        else:
            self.running.setText(
                f"{live.core_version}（{strings.CORE_ORIGINS[self._choice.origin]}）"
            )
        if self._choice.fallback_from and core_serving(manager):
            notice = fallback_notice(self._choice)
        else:
            notice = "" if self._choice.recorded else strings.CORE_RECORD_UNSAVED
        self.notice.setText(notice)
        self.notice.setVisible(bool(notice))

    def refresh(self) -> None:
        self._choice = choice = core_updates.session_runtime()
        self._show_live_version()
        state = self.service.state(list_installed=bool(self.actions.versions))
        upcoming = state.upcoming
        next_label = strings.CORE_ORIGINS[upcoming.origin]
        if upcoming.version:
            next_label = f"{upcoming.version}（{next_label}）"
            if bundled := upcoming.bundled_web_version():
                next_label += strings.CORE_BUNDLED_WEB.format(version=bundled)
        self.next_start.setText(next_label)
        label = strings.CORE_EDITOR_VERSION.format(
            version=__version__, kernel=self.kernel or strings.STATUS_UNKNOWN_VALUE
        )
        if self.kernel and self.actions.versions and self.actions.versions[0].offers_newer_kernel(self.kernel):
            label += strings.CORE_EDITOR_LINK
        self.editor.setText(label)
        managed = choice.origin in ("builtin", "selected") and bool(
            state.builtin_version
        )
        self.status.setText(
            self.actions.message
            if managed
            else strings.CORE_UNMANAGED.get(choice.origin, strings.CORE_MISSING_BUILTIN)
        )
        busy = self.actions.task is not None
        if busy:
            self.progress.start()
        else:
            self.progress.stop()
        self.check.setVisible(managed)
        self.check.setEnabled(managed and not busy)
        selected = self.versions.currentData()
        self.versions.clear()
        for release in self.actions.versions:
            if release.version in (upcoming.version, state.builtin_version):
                continue
            label = release.tag
            if release.version in state.installed_versions:
                label += strings.CORE_INSTALLED_SUFFIX
            self.versions.addItem(label, release.version)
        # Never preselect a downgrade after filtering out the current release.
        if not (selected or busy or state.selection.pending) and self.actions.versions and upcoming.version:
            latest = self.actions.versions[0].version
            if core_updates.version_key(latest) > core_updates.version_key(upcoming.version):
                selected = latest
        self.versions.setCurrentIndex(self.versions.findData(selected) if selected else -1)
        for control in (self.versions, self.install):
            control.setVisible(managed and self.versions.count() > 0)
        self.versions.setEnabled(managed and not busy)
        self._enable_install()
        selection = state.selection
        restore = managed and (selection.confirmed is not None or selection.pending is not None)
        self.restore.setText(strings.CORE_RESTORE.format(version=state.builtin_version))
        self.restore.setVisible(restore)
        previous = selection.previous
        self.rollback.setVisible(
            managed and previous is not None and previous != upcoming.version
            and not (restore and previous == state.builtin_version)
        )
        self.rollback.setText(strings.CORE_ROLLBACK.format(version=previous))
        self.rollback.setEnabled(managed and not busy)
        self.restore.setEnabled(managed and not busy)
