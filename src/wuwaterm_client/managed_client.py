"""Desktop lifetime and dictionary UI adapter for the bundled Core."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
from functools import wraps
from pathlib import Path

from . import core_updates, strings
from .api import ApiClient, CAPABILITY_DOCUMENT
from .config import ClientConfig, usable_base_url
from .core_manager import (
    CORE_EXECUTABLE_ENV,
    CoreDataStatus,
    CoreManager,
    CoreManagerError,
    CoreTooOldError,
    _valid_revision_name,
)
from .credentials import CredentialStoreUnavailable, credential_origin, read_llm_api_key
from .errors import (
    ERROR_CORE_DISCONNECTED,
    ERROR_CORE_START_FAILED,
    ERROR_LLM_UNAVAILABLE,
    ERROR_OFFLINE,
    ERROR_UNSUPPORTED_CORE,
    ClientError,
)
from .knowledge import CAPABILITY_LONG_DOC_LEDGER, CAPABILITY_USER_MEMORY_CONTEXT
from .official_collisions import OfficialCollisionSource
from .semantic import CAPABILITY_SEMANTIC_REVIEW, CAPABILITY_TRANSLATION_CONTEXT
from .services.dictionary_bootstrap import (
    STATE_ADOPTING,
    STATE_DOWNLOADING,
    STATE_READY,
    STATE_READY_TERMS_ONLY,
    STATE_UNREADY,
    STATE_ERROR,
    DictionaryFeed,
    DictionaryImportError,
    DictionarySnapshot,
    _UNSET,
)


# Core can still advertise the previous model while a settings change is pending or failed.
_MODEL_CAPABILITIES = frozenset({
    CAPABILITY_SEMANTIC_REVIEW,
    CAPABILITY_TRANSLATION_CONTEXT,
    CAPABILITY_USER_MEMORY_CONTEXT,
    CAPABILITY_LONG_DOC_LEDGER,
    CAPABILITY_DOCUMENT,
})


class ManagedDictionary(DictionaryFeed):
    """One status feed for the window and both dialogs, across mode changes."""

    owner: ManagedClient | None = None
    retiring: asyncio.Event | None = None

    def publish(self, status: CoreDataStatus) -> None:
        rev = status.revision
        if rev is not None and not _valid_revision_name(rev):
            raise CoreManagerError("invalid revision")
        progress = status.progress or {}
        # During adoption Core reports the old generation's readiness
        # alongside updating=True until the new generation is live.
        state = status.state
        if status.updating and state in (STATE_UNREADY, STATE_READY_TERMS_ONLY, STATE_READY):
            state = STATE_ADOPTING
        self._report(
            state,
            revision=rev,
            terms_db=self.terms_db_path(rev) if rev and status.terms_ready else None,
            knowledge_db=self.knowledge_db_path(rev)
            if rev and status.knowledge_ready
            else None,
            source_game_version=status.source_game_version,
            pinned_commit=status.pinned_commit,
            data_current=status.data_current,
            error=status.error,
        )

        if status.state == STATE_DOWNLOADING and "total_files" in progress:
            self._download_progress(
                progress.get("completed_files", 0),
                progress["total_files"],
                progress.get("downloaded_bytes", 0),
            )

    def fail(self, message: str) -> None:
        self._report(
            **dataclasses.asdict(
                dataclasses.replace(self.snapshot(), state=STATE_ERROR, error=message)
            )
        )

    @property
    def disconnected(self) -> bool:
        return self.owner is not None and not self.owner.manager.running

    @property
    def updates(self) -> core_updates.CoreUpdateService | None:
        """The Core version manager, when this feed is attached to a client.

        The settings page already holds this bootstrap object, so Core
        versions are managed through it rather than a second app-wide
        singleton.
        """
        return self.owner.updates if self.owner is not None else None

    def reconnect(self) -> asyncio.Task | None:
        # The child and its HTTP client must outlive the click handler.
        # A temporary asyncio.run() loop would strand them on a closed loop.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        return loop.create_task(self.owner.start()) if self.disconnected else None

    def is_updating(self) -> bool:
        return self.owner is not None and self.owner.update_task is not None

    def cancel_update(self) -> bool:
        if not self.is_updating():
            return False
        self.owner.cancel_requested = True
        return True

    async def update(
        self, *, force=False, base_url_prefix=_UNSET
    ) -> DictionarySnapshot:
        owner = self.owner
        if owner is None:
            self.fail(strings.DICTIONARY_DIRECT_REQUIRED)
            return self.snapshot()
        if owner.update_task is None:
            prefix = (
                self.base_url_prefix if base_url_prefix is _UNSET else base_url_prefix
            )
            owner.cancel_requested = False
            owner.update_task = asyncio.create_task(owner.update(force, prefix))
        owner.waiters += 1
        try:
            await asyncio.shield(owner.update_task)
        finally:
            owner.waiters -= 1
            if not owner.waiters and owner.update_task is not None:
                owner.cancel_requested = True
        return self.snapshot()

    async def import_terms_db(self, source: Path) -> DictionarySnapshot:
        owner = self.owner
        if owner is None:
            raise DictionaryImportError(strings.DICTIONARY_DIRECT_REQUIRED)
        try:
            await owner.connect()
            status = await owner.manager.import_dictionary(
                source.resolve(), protected_revisions=None
            )
            owner.publish(status)
        except (ClientError, CoreManagerError):
            raise DictionaryImportError("本地 Core 无法导入该词库。") from None
        return self.snapshot()


def _model_settings(config: ClientConfig) -> dict:
    url = config.llm_base_url
    origin = credential_origin(url) if url and usable_base_url(url) else None
    key = None
    if origin and config.llm_model:
        with contextlib.suppress(CredentialStoreUnavailable):
            key = read_llm_api_key(origin=origin)
    if key and not all("!" <= char <= "~" for char in key):
        key = None
    return dict(
        base_url=url if key else "",
        model=config.llm_model if key else "",
        api_key=key or "",
        provider_preset=config.llm_provider_preset or "",
        timeout_seconds=min(config.translate_timeout_seconds, 300),
    )


def _command(choice: core_updates.RuntimeChoice) -> tuple[str, ...] | None:
    """A downloaded runtime is named; the manager finds every other one itself."""
    if choice.origin == "selected" and choice.executable is not None:
        return (str(choice.executable),)
    return None


@contextlib.contextmanager
def _local_transport():
    """The peer is the Core on this machine; there is no server address to check."""
    try:
        yield
    except ClientError as exc:
        if exc.code != ERROR_OFFLINE:
            raise
        raise ClientError(ERROR_CORE_DISCONNECTED) from None


def _forward(method, *, uses_model=False, restarts=True):
    """Preserve API signatures used by the workbench's feature negotiation."""

    @wraps(method)
    async def request(self, *args, **kwargs):
        if uses_model:
            # A saved model setting may still be switching, so wait for it. The switch
            # runs in the client's own task: cancelling this request must not abort it.
            while self.active and not self._exited and self.model_pending:
                await asyncio.shield(self.start_background())
        client = await self._connect_for_request(restarts=restarts)
        if not uses_model:
            with _local_transport():
                return await method(client, *args, **kwargs)
        if self._applied != self._generation:
            raise ClientError(ERROR_LLM_UNAVAILABLE)
        self.model_requests += 1
        try:
            with _local_transport():
                return await method(client, *args, **kwargs)
        finally:
            self.model_requests -= 1

    return request


class ManagedClient:
    """A stable workbench handle. Never expose the ephemeral device origin."""

    current_origin = None

    def __init__(self, config: ClientConfig, bootstrap: ManagedDictionary):
        self.config = config
        self.bootstrap = bootstrap
        self.manager = CoreManager(
            data_dir=bootstrap.data_dir,
            on_exit=self._offline,
            request_timeout=config.request_timeout_seconds,
            translate_timeout=config.translate_timeout_seconds,
        )
        self.updates = core_updates.CoreUpdateService()
        self._lock = asyncio.Lock()
        self._previous = bootstrap.retiring
        self._stopped = asyncio.Event()
        self._generation = 0
        self._applied = -1
        self._failed = -1
        self._configured = False
        self._startup: asyncio.Task | None = None
        # A Core that was serving stopped; the next user request starts it again.
        self._exited = False
        self._restart: asyncio.Task | None = None
        self.update_task: asyncio.Task | None = None
        self.model_requests = 0
        self.waiters = 0
        self.cancel_requested = False
        bootstrap.owner = self

    @property
    def active(self):
        return self.bootstrap.owner is self

    @property
    def is_configured(self):
        return self.active and (
            self._exited
            or (self.manager.running and self.bootstrap.snapshot().terms_ready)
        )

    @property
    def core_down(self):
        """It was serving, it stopped, and no restart has succeeded."""
        return self._exited

    @property
    def model_pending(self):
        return self.manager.running and self._generation not in (self._applied, self._failed)

    @property
    def model_failed(self):
        return self.manager.running and self._failed == self._generation

    @property
    def model_revision(self):
        """Only a settled configuration can supply authoritative metadata."""
        return None if self.model_pending else self._generation

    def has_llm_configured(self):
        return self.active and self._applied == self._generation and self._configured

    def _offline(self):
        if self.active:
            self._exited = self._exited or self.bootstrap.snapshot().terms_ready
            self._configured = False
            self.bootstrap._report(
                STATE_ERROR, error=strings.DICTIONARY_CORE_DISCONNECTED
            )

    def publish(self, status):
        if self.active and self.manager.running:
            self.bootstrap.publish(status)

    async def connect(self, *, refresh_model=False) -> ApiClient:
        if self._previous is not None:
            await self._previous.wait()
        # A model swap can wait for a long translation. Local reads must
        # neither wait for that swap nor retry a rejected configuration.
        if (
            not refresh_model
            and self.active
            and self.manager.running
            and self.manager.client is not None
        ):
            return self.manager.client
        async with self._lock:
            if not self.active:
                raise ClientError(ERROR_OFFLINE)
            while self.active and (
                not self.manager.running or self.model_pending
            ):
                generation = self._generation
                fields = await asyncio.to_thread(_model_settings, self.config)
                if generation != self._generation or not self.active:
                    continue
                try:
                    if not self.manager.running:
                        configured = await self._start_core(fields)
                        self._exited = False
                    else:
                        result = await self.manager.update_llm_config(**fields)
                        configured = result["configured"]
                except CoreTooOldError:
                    error = ClientError(ERROR_UNSUPPORTED_CORE)
                    if self.active:
                        self._configured = False
                        self.bootstrap._report(STATE_ERROR, error=error.message)
                    raise error from None
                except (CoreManagerError, ClientError):
                    if not self.manager.running:
                        self._offline()
                        error = ClientError(ERROR_CORE_START_FAILED)
                        if self.active:
                            self.bootstrap._report(STATE_ERROR, error=error.message)
                        raise error from None
                    if generation != self._generation:
                        continue
                    # The child may still hold the old provider. Leave this
                    # generation unapplied until an explicit retry succeeds.
                    self._failed = generation
                    self._configured = False
                    self.publish(self.manager.data_status)
                    break
                if generation != self._generation:
                    continue
                self._failed = -1
                self._configured = configured
                self._applied = generation
                self.publish(self.manager.data_status)
                if not self.manager.running:
                    raise ClientError(ERROR_OFFLINE)
            if not self.active or not self.manager.running:
                raise ClientError(ERROR_OFFLINE)
            client = self.manager.client
            client.update_timeouts(
                self.config.request_timeout_seconds,
                self.config.translate_timeout_seconds,
            )
            return client

    async def _connect_for_request(self, *, restarts=True) -> ApiClient:
        with _local_transport():
            if not self._exited:
                return await self.connect()
            if not restarts:
                raise ClientError(ERROR_CORE_DISCONNECTED)
            # One launch for everything that is waiting, and one answer if it fails.
            if self._restart is None or self._restart.done():
                self._restart = asyncio.create_task(self.connect())
            return await asyncio.shield(self._restart)

    async def _start_core(self, fields: dict) -> bool:
        """Start this session's Core, trialling a pending version only once.

        A pending runtime starts WITHOUT model configuration. Only after its
        handshake names that version and the existing dictionary revisions
        are still ready (an empty dictionary may bootstrap) is it promoted
        and the model configuration sent. A failed trial stops the child
        first, records why, and continues on the restored confirmed runtime
        (or the built-in). A downloaded runtime that is not on trial and cannot
        start gives way to the built-in too. Later starts and reconnects reuse
        the session's choice.
        """
        choice = core_updates.session_runtime()
        override = os.environ.get(CORE_EXECUTABLE_ENV, "").strip()
        trial = core_updates.session_trial_version()
        if trial is None or choice.version != trial or override:
            await self._start_or_use_builtin(choice, fields)
            return bool(fields["api_key"])
        # Read the floor BEFORE the child can change active.json.
        floor = core_updates.readiness_floor(self.bootstrap.data_dir)
        try:
            await self.manager.start(llm_config={}, command=_command(choice))
            status = self.manager.data_status
            problem = core_updates.trial_problem(
                expected_version=choice.version,
                reported_version=(
                    self.manager.handshake.core_version
                    if self.manager.handshake is not None
                    else None
                ),
                status_terms_ready=status.terms_ready if status is not None else None,
                status_knowledge_ready=(
                    status.knowledge_ready if status is not None else None
                ),
                floor=floor,
            )
            if problem is not None:
                raise CoreManagerError(problem)
        except asyncio.CancelledError:
            # Shutdown is not a verdict on the version: leave it pending so
            # the next launch can trial it again.
            await self.manager.stop()
            raise
        except (CoreManagerError, ClientError) as exc:
            # Retire the failed runtime before anything else can start.
            await self.manager.stop()
            restored = core_updates.trial_failed(str(exc) or "the Core failed to start")
            if restored is None:
                raise
            await self._start_or_use_builtin(
                restored, fields, builtin_failed=choice.origin == "builtin"
            )
            return bool(fields["api_key"])
        core_updates.trial_succeeded()
        result = await self.manager.update_llm_config(**fields)
        return result["configured"]

    async def _start_or_use_builtin(
        self, choice: core_updates.RuntimeChoice, fields: dict, *, builtin_failed: bool = False
    ) -> None:
        """Start a runtime that is not on trial, or else the built-in one."""
        try:
            await self.manager.start(llm_config=fields, command=_command(choice))
        except (CoreManagerError, ClientError):
            if choice.origin != "selected" or builtin_failed:
                raise
            await self.manager.start(llm_config=fields, command=None)
            core_updates.fell_back_to_builtin(choice.version)

    def start_background(self) -> asyncio.Task:
        if self._startup is None or self._startup.done():
            self._startup = asyncio.create_task(self.start())
        return self._startup

    async def start(self):
        with contextlib.suppress(ClientError):
            await self.connect(refresh_model=True)

    def invalidate_runtime(self, config):
        self.config = config
        self._generation += 1
        self._configured = False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._failed = self._generation
            return None
        return loop.create_task(self.start())

    def update_timeouts(self, timeout, translate_timeout):
        if (timeout, translate_timeout) != (
            self.config.request_timeout_seconds,
            self.config.translate_timeout_seconds,
        ):
            return self.invalidate_runtime(
                dataclasses.replace(
                    self.config,
                    request_timeout_seconds=timeout,
                    translate_timeout_seconds=translate_timeout,
                )
            )

    def official_collision_source(self):
        if self._exited or not self.is_configured:
            return OfficialCollisionSource(scope="dictionary", ready=False)
        return self.manager.client.official_collision_source()

    async def get_meta(self):
        client = await self._connect_for_request(restarts=False)
        with _local_transport():
            meta = await client.get_meta()
        if meta.llm_configured and not self.has_llm_configured():
            return dataclasses.replace(meta, llm_configured=False)
        return meta

    async def get_capabilities(self) -> frozenset[str]:
        client = await self._connect_for_request()
        with _local_transport():
            capabilities = await client.get_capabilities()
        if not self.has_llm_configured():
            return capabilities - _MODEL_CAPABILITIES
        return capabilities

    # The identity probe follows capabilities on the same press.
    get_dictionary = _forward(ApiClient.get_dictionary, restarts=False)
    lookup_terms = _forward(ApiClient.lookup_terms)
    lookup_localized_terms = _forward(ApiClient.lookup_localized_terms)
    lookup_official_collisions = _forward(ApiClient.lookup_official_collisions, restarts=False)
    inspect_knowledge = _forward(ApiClient.inspect_knowledge)
    query_knowledge = _forward(ApiClient.query_knowledge)
    translate_document = _forward(ApiClient.translate_document, uses_model=True)
    translate = _forward(ApiClient.translate, uses_model=True)
    review_pair = _forward(ApiClient.review_pair)
    semantic_review = _forward(ApiClient.semantic_review, uses_model=True)
    review_targets = _forward(ApiClient.review_targets)
    review_repair_preview = _forward(ApiClient.review_repair_preview)

    async def update(self, force, prefix):
        try:
            await self.connect()
            # A 409 means another update is already running. Join its status feed.
            await self.manager.request_dictionary_update(
                force=force, base_url_prefix=prefix, protected_revisions=None
            )

            def progress(status):
                self.publish(status)
                if self.cancel_requested and status.updating:
                    raise _CancelUpdate

            try:
                await self.manager.wait_until_data_settles(on_status=progress)
            except _CancelUpdate:
                await self.manager.cancel_dictionary_update()
                await self.manager.wait_until_data_settles(on_status=self.publish)
        except (ClientError, CoreManagerError):
            if self.active and self.bootstrap.snapshot().state != STATE_ERROR:
                self.bootstrap.fail(strings.DICTIONARY_SOURCE_RETRY)
        finally:
            self.update_task = None

    def detach(self):
        if self.active:
            self.bootstrap.owner = None
            self.bootstrap.retiring = self._stopped
            self.bootstrap._store_snapshot(DictionarySnapshot())

    async def aclose(self):
        self.detach()
        # A window closed during launch must not wait for a silent child's
        # handshake deadline. CoreManager.start reaps on cancellation.
        if self._startup is not None and not self._startup.done():
            self._startup.cancel()
            await asyncio.gather(self._startup, return_exceptions=True)
        for task in (self.update_task, self._restart):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        try:
            if self._previous is not None:
                await self._previous.wait()
            async with self._lock:
                await self.manager.stop()
        finally:
            self._stopped.set()


class _CancelUpdate(Exception):
    pass
