"""Direct-mode client: the shared Core engine running in this process.

This is the second implementation of the same client surface ``api.py``
serves over HTTP, and it exists for one reason: a single-machine install has
no server to talk to. It therefore does NOT re-implement translation,
lookup, review, structure checks or knowledge retrieval. Every operation is
delegated to the same ``wuwaterm`` application entry points the HTTP service
calls (``wuwaterm.application``, ``wuwaterm.lookup``,
``wuwaterm.knowledge_runtime``), and the wire-shaped results are produced by
the same projections the service publishes, then accepted by this client's
own validators (``structure``, ``semantic``, ``targeted_review``,
``manuscript``). Nothing about the engine lives here: this module is the
adapter between Qt's event loop, the local files, and Core.

Two properties are deliberate:

* **The event loop is never blocked.** Every SQLite read, dictionary match,
  build and review runs through ``asyncio.to_thread``; Core's own objects are
  thread-safe snapshots.
* **One revision at a time.** The dictionary files are swapped underneath a
  running client by ``DictionaryBootstrapService``. The runtime here is
  reference-counted: a switch retires the old handles and closes them when
  the last in-flight call finishes, never in the middle of one.

The remote client stays exactly as it is; ``client_factory`` chooses between
the two from configuration.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import sys
import uuid
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import official_collisions, structure
from .api import (
    CAPABILITY_STREAM, Preview,
    CAPABILITY_LONG_TEXT,
    CAPABILITY_PROTECTED,
    ProtectedText,
    DictionaryIdentityResult,
    MetaResult,
    TermMatch,
    TermsResult,
    TranslationResult,
)
from .config import ClientConfig, usable_base_url
from .credentials import CredentialStoreUnavailable, credential_origin, read_llm_api_key
from .errors import (
    ERROR_CANCELLED,
    ERROR_INVALID_REQUEST,
    ERROR_KNOWLEDGE_UNAVAILABLE,
    ERROR_LLM_UNAVAILABLE,
    ERROR_LOCALIZED_TERMS_UNAVAILABLE,
    ERROR_NOT_CONFIGURED,
    ERROR_UNKNOWN,
    ClientError,
)
from .knowledge import (
    DEFAULT_TOP_K,
    KnowledgeQueryRequest,
    KnowledgeQueryResponse,
    PromptReferences,
    RENDERING_AUTHORITY_AUTO,
    degrade_document_anchor,
    validate_translation_context,
)
from .localized_terms import (
    CAPABILITY_LOCALIZED_TERMS,
    CAPABILITY_LOCALIZED_TERMS_CANDIDATES,
    LOCALIZED_TERM_LIMIT,
    LocalizedMatchMode,
    LocalizedTermCandidateMatch,
    LocalizedTermCandidatesResult,
    LocalizedTermMatch,
    LocalizedTermsResult,
    is_match_mode as is_localized_match_mode,
    is_source_lang as is_localized_source_lang,
    valid_limit as valid_localized_limit,
)
from .manuscript import ReviewReport, valid_report
from .semantic import SemanticReviewReport, valid_semantic_report
from .services.dictionary_bootstrap import (
    DictionaryBootstrapService,
    DictionarySnapshot,
)
from .targeted_review import (
    REPAIR_VERSION,
    TARGET_REASONS,
    TARGETS_VERSION,
    TargetedRepairEdit,
    TargetedRepairPreviewResult,
    TargetedReviewResult,
    TargetedReviewSegment,
    build_repair_preview_request,
    build_targets_request,
)
from .translation_memory import normalize_provenance_value

# The local service speaks the same v1 application contract as the HTTP API.
LOCAL_API_VERSION = "v1"


def _request_id() -> str:
    """A local correlation id in the same shape the service returns."""
    return f"local-{uuid.uuid4().hex}"


def _application():
    from wuwaterm import application

    return application


def _core_version() -> str:
    """The embedded Core's distribution version, or ``unknown``.

    A frozen build may not carry the wheel's metadata; the version is then
    reported as unknown rather than guessed from a hard-coded string that
    would drift from the wheel actually embedded.
    """
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("wuwaterm")
    except PackageNotFoundError:
        return "unknown"


def _provider_profile(preset: str):
    from wuwaterm.provider_capabilities import (
        BUILTIN_PROVIDER_PROFILES,
        DEFAULT_PROVIDER_PROFILE,
    )

    return BUILTIN_PROVIDER_PROFILES.get(preset, DEFAULT_PROVIDER_PROFILE)


def _cancellation_as_error(method):
    """Mirror ``ApiClient``: a cancelled call completes with a ClientError.

    The HTTP client consumes the cancellation and reports ``cancelled`` rather
    than re-raising it, because the workbench renders an outcome for every
    call and a task that simply vanishes leaves its status line "in progress".
    Direct mode owes its callers the same shape.
    """

    @functools.wraps(method)
    async def wrapper(self, *args, **kwargs):
        try:
            return await method(self, *args, **kwargs)
        except asyncio.CancelledError:
            raise ClientError(ERROR_CANCELLED) from None

    return wrapper


class _CoreRuntime:
    """The Core handles for one published dictionary revision."""

    def __init__(
        self,
        *,
        revision: str | None,
        terms_db: Path,
        knowledge_db: Path | None,
        service: Any,
        translator: Any,
        llm_config: Any,
    ) -> None:
        self.revision = revision
        self.terms_db = terms_db
        self.knowledge_db = knowledge_db
        self.service = service
        self.translator = translator
        self.llm_config = llm_config
        self.capabilities: frozenset[str] = frozenset()
        self.in_flight = 0
        self.retired = False
        self.closing = False
        self._closed = False

    def matches(self, snapshot: DictionarySnapshot) -> bool:
        return (
            self.terms_db == snapshot.terms_db
            and self.knowledge_db == snapshot.knowledge_db
            and self.revision == snapshot.revision
        )


    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            await self.translator.aclose()
        with contextlib.suppress(Exception):
            self.service.close()


class LocalCoreClient:
    """The workbench client served by the embedded Core engine.

    It offers the same public surface as :class:`wuwaterm_client.api.ApiClient`
    (and so satisfies the narrower ``WorkbenchApiClient`` protocol), with one
    honest difference: ``current_origin`` is ``None``, because direct mode has
    no server origin and no device token. The model credential is scoped to
    the model endpoint's own origin inside the request path, never exposed as
    "the origin of this client".
    """

    def __init__(
        self,
        config: ClientConfig,
        *,
        bootstrap: DictionaryBootstrapService | None = None,
        data_dir: Path | None = None,
        llm_key_reader=read_llm_api_key,
    ) -> None:
        self._config = config
        self._bootstrap = bootstrap if bootstrap is not None else DictionaryBootstrapService(
            data_dir=data_dir
        )
        self._timeout = config.request_timeout_seconds
        self._translate_timeout = config.translate_timeout_seconds
        self._runtime: _CoreRuntime | None = None
        self._config_generation = 0
        self._switch_lock = asyncio.Lock()
        self._counts_lock = asyncio.Lock()
        self._closed = False
        self._llm_key_reader = llm_key_reader

    # -- Construction ------------------------------------------------------

    @classmethod
    def from_config(
        cls,
        config: ClientConfig,
        *,
        bootstrap: DictionaryBootstrapService | None = None,
    ) -> LocalCoreClient:
        return cls(config, bootstrap=bootstrap)

    @property
    def config(self) -> ClientConfig:
        return self._config

    @property
    def bootstrap(self) -> DictionaryBootstrapService:
        return self._bootstrap

    # -- Lifecycle ---------------------------------------------------------

    async def aclose(self) -> None:
        async with self._counts_lock:
            self._closed = True
            runtime, self._runtime = self._runtime, None
        if runtime is not None:
            # Retire instead of closing outright: a call already in flight
            # finishes on its handles and the last one closes them.
            await self._retire(runtime)

    def update_timeouts(self, timeout: float, translate_timeout: float) -> None:
        self._timeout = timeout
        self._translate_timeout = translate_timeout
        runtime = self._runtime
        if runtime is not None:
            runtime.translator.llm_timeout_seconds = translate_timeout
            # Core prefers the per-request config's timeout over the
            # translator's, so both have to move or the edit does nothing.
            runtime.llm_config = dataclasses.replace(
                runtime.llm_config, timeout_seconds=translate_timeout
            )

    def invalidate_runtime(self, config: ClientConfig | None = None) -> asyncio.Task | None:
        """Apply updated direct-mode settings and retire the active runtime.

        Called synchronously from the Qt UI thread after editing LLM settings
        or the stored API key. The next Core call builds a fresh runtime with
        the updated endpoint, model, preset and keyring secret; the retired
        runtime closes as soon as any in-flight call completes.
        """
        if config is not None:
            self._config = config
            self._timeout = config.request_timeout_seconds
            self._translate_timeout = config.translate_timeout_seconds
        self._config_generation += 1
        old, self._runtime = self._runtime, None
        if old is None:
            return None
        old.retired = True
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if old.in_flight == 0 and not old.closing:
                old.closing = True
                with contextlib.suppress(Exception):
                    old.service.close()
            return None
        return asyncio.ensure_future(self._retire(old))

    async def refresh_runtime(self, config: ClientConfig | None = None) -> None:
        """Async counterpart to ``invalidate_runtime``: retire and close now."""
        async with self._switch_lock:
            if config is not None:
                self._config = config
                self._timeout = config.request_timeout_seconds
                self._translate_timeout = config.translate_timeout_seconds
            async with self._counts_lock:
                self._config_generation += 1
                old, self._runtime = self._runtime, None
        if old is not None:
            await self._retire(old)

    # -- Identity ----------------------------------------------------------

    @property
    def is_configured(self) -> bool:
        """Whether a dictionary is active; nothing is sent anywhere either way."""
        if self._closed:
            return False
        return self._bootstrap.snapshot().terms_ready

    def has_llm_configured(self) -> bool:
        """Whether direct mode currently has a usable LLM endpoint, model, and API key."""
        if self._closed:
            return False
        runtime = self._runtime
        if runtime is not None and not runtime.retired:
            return bool(runtime.llm_config.is_configured())
        return bool(self._read_llm_config().is_configured())

    @property
    def current_origin(self) -> str | None:
        """Always ``None``: direct mode has no server origin.

        Returning the model endpoint's origin here would be wrong in a way
        that matters: the window uses this value to scope the *device token*
        of remote mode, and a direct-mode client has none to migrate or
        delete.
        """
        return None

    # -- Runtime management ------------------------------------------------

    @staticmethod
    def _unconfigured_llm_config() -> Any:
        """An explicit empty model configuration.

        ``None`` means "fall back to the process environment", which is how
        the server reads its own deployment settings - but this desktop
        process must never pick up a host ``OPENAI_API_KEY``/``OPENAI_BASE_URL``
        the owner did not enter in this application. An explicit empty config
        is the Core-supported way to say "no model" and keeps the fallback
        closed.
        """
        from wuwaterm.llm_transport import LlmRuntimeConfig

        return LlmRuntimeConfig(
            base_url="", api_key="", model="", semantic_review_enabled=False
        )

    def _read_llm_config(self) -> Any:
        from wuwaterm.llm_transport import LlmRuntimeConfig

        base_url = self._config.llm_base_url
        model = self._config.llm_model
        if not base_url or not model or not usable_base_url(base_url):
            return self._unconfigured_llm_config()
        origin = credential_origin(base_url)
        if origin is None:
            return self._unconfigured_llm_config()
        try:
            api_key = self._llm_key_reader(origin=origin)
        except CredentialStoreUnavailable:
            return self._unconfigured_llm_config()
        if not api_key:
            return self._unconfigured_llm_config()

        return LlmRuntimeConfig(
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout_seconds=self._translate_timeout,
        )

    async def _build_runtime(self, snapshot: DictionarySnapshot) -> _CoreRuntime:
        application = _application()
        assert snapshot.terms_db is not None
        llm_config = await asyncio.to_thread(self._read_llm_config)
        service = application.build_term_service(snapshot.terms_db)
        translator = application.build_translator(
            snapshot.terms_db,
            service=service,
            timeout=self._translate_timeout,
            en_zh_protocol=True,
            provider_profile=_provider_profile(self._config.llm_provider_preset),
            knowledge_db_path=snapshot.knowledge_db,
            llm_config=llm_config,
        )
        return _CoreRuntime(
            revision=snapshot.revision,
            terms_db=snapshot.terms_db,
            knowledge_db=snapshot.knowledge_db,
            service=service,
            translator=translator,
            llm_config=llm_config,
        )

    async def _ensure_runtime(self) -> _CoreRuntime:
        if self._closed:
            raise ClientError(ERROR_NOT_CONFIGURED)
        snapshot = self._bootstrap.snapshot()
        if not snapshot.terms_ready:
            raise ClientError(ERROR_NOT_CONFIGURED)
        current = self._runtime
        if current is not None and not current.retired and current.matches(snapshot):
            return current
        async with self._switch_lock:
            while True:
                if self._closed:
                    raise ClientError(ERROR_NOT_CONFIGURED)
                snapshot = self._bootstrap.snapshot()
                if not snapshot.terms_ready:
                    raise ClientError(ERROR_NOT_CONFIGURED)
                current = self._runtime
                if current is not None and not current.retired and current.matches(snapshot):
                    return current
                generation = self._config_generation
                try:
                    runtime = await self._build_runtime(snapshot)
                except ClientError:
                    raise
                except Exception as exc:  # one error shape reaches the UI
                    raise self._client_error(exc) from exc
                stale_generation = False
                async with self._counts_lock:
                    # ``aclose`` may have run while the runtime was being built:
                    # publishing it now would resurrect a closed client. Likewise
                    # a config/key update during build must not publish stale
                    # model settings.
                    if self._closed:
                        runtime.closing = True
                        close_new = True
                    elif generation != self._config_generation:
                        runtime.closing = True
                        close_new = True
                        stale_generation = True
                    else:
                        self._runtime = runtime
                        close_new = False
                if close_new:
                    await runtime.close()
                    if stale_generation:
                        continue
                    raise ClientError(ERROR_NOT_CONFIGURED)
                if current is not None:
                    # Retire rather than close: a call already holding the old
                    # runtime finishes on it, and the last one closes it.
                    await self._retire(current)
                return runtime

    @staticmethod
    async def _knowledge_ready(runtime: _CoreRuntime) -> bool:
        """Whether the companion knowledge database is ready right now.

        The translator owns the revision-matched runtime check, and it touches
        the filesystem, so it runs in a worker thread like every other Core
        read.
        """
        return bool(await asyncio.to_thread(runtime.translator.knowledge_retrieval_available))

    async def _retire(self, runtime: _CoreRuntime) -> None:
        """Mark a runtime unusable and close it once nobody is using it."""
        close = False
        async with self._counts_lock:
            runtime.retired = True
            if runtime.in_flight == 0 and not runtime.closing:
                runtime.closing = True
                close = True
        if close:
            await runtime.close()

    @contextlib.asynccontextmanager
    async def _slot(self) -> AsyncIterator[_CoreRuntime]:
        while True:
            runtime = await self._ensure_runtime()
            async with self._counts_lock:
                if self._closed:
                    raise ClientError(ERROR_NOT_CONFIGURED)
                if runtime.retired:
                    # Retired between the two steps; take the next one.
                    continue
                runtime.in_flight += 1
                break
        try:
            yield runtime
        finally:
            close = False
            async with self._counts_lock:
                runtime.in_flight -= 1
                if runtime.retired and runtime.in_flight == 0 and not runtime.closing:
                    runtime.closing = True
                    close = True
            if close:
                await runtime.close()

    # -- Context conversion ------------------------------------------------

    @staticmethod
    def _context_before(raw: Any) -> Any:
        if not isinstance(raw, Mapping):
            return None
        source, target = raw.get("source"), raw.get("target")
        if not isinstance(source, str) or not isinstance(target, str):
            return None
        if not source and not target:
            return None
        from wuwaterm.semantic_review import ContextBefore

        return ContextBefore(source=source, target=target)

    @staticmethod
    def _precedents(raw: Any) -> tuple[Any, ...]:
        if not raw:
            return ()
        from wuwaterm.semantic_review import Precedent

        kept: list[Any] = []
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            anchor = item.get("anchor")
            if not isinstance(anchor, Mapping):
                anchor = {}
            kept.append(
                Precedent(
                    surface=str(item.get("surface", "")),
                    choice=str(item.get("choice", "")),
                    rendering=item.get("rendering"),
                    snippet=str(item.get("snippet", "")),
                    segment_index=int(anchor.get("segment_index", 0) or 0),
                    source_start=int(anchor.get("source_start", 0) or 0),
                    source_end=int(anchor.get("source_end", 0) or 0),
                )
            )
        return tuple(kept)

    @staticmethod
    def _document_anchor(raw: Any) -> Any:
        """Map the wire anchor onto the installed Core's dataclass.

        Core <= 0.24 knows only topic/heading/entities/pairs; long-doc-ledger
        fields are filtered by dataclass field so an older embedded Core keeps
        working instead of raising a TypeError on an unexpected keyword.
        """
        if not isinstance(raw, Mapping):
            return None
        application = _application()
        anchor_fields = getattr(application.DocumentAnchor, "__dataclass_fields__", {})
        wide = "section_path" in anchor_fields and "entity_profiles" in anchor_fields
        if not wide:
            # An older embedded Core rejects the wide shape (more than six
            # pairs, 420 scalars, unknown fields); project it down first.
            degraded = degrade_document_anchor(raw)
            if degraded is None:
                return None
            raw = degraded
        if wide:
            renderings = tuple(
                (
                    str(pair.get("source", "")),
                    str(pair.get("target", "")),
                    str(pair.get("authority", RENDERING_AUTHORITY_AUTO)),
                )
                for pair in raw.get("established_renderings") or ()
                if isinstance(pair, Mapping)
            )
        else:
            renderings = tuple(
                (str(pair.get("source", "")), str(pair.get("target", "")))
                for pair in raw.get("established_renderings") or ()
                if isinstance(pair, Mapping)
            )
        section_path = tuple(str(level) for level in raw.get("section_path") or ())
        heading = str(raw.get("section_heading", "") or "")
        kwargs: dict[str, Any] = {
            "topic": str(raw.get("topic", "") or ""),
            "section_heading": heading,
            "active_entities": tuple(
                str(entity) for entity in raw.get("active_entities") or ()
            ),
            "established_renderings": renderings,
        }
        if wide:
            kwargs["section_path"] = section_path
            kwargs["entity_profiles"] = tuple(
                {
                    key: value
                    for key, value in (
                        ("name", str(profile.get("name", "") or "")),
                        ("rendering", str(profile.get("rendering", "") or "")),
                        ("pronoun", str(profile.get("pronoun", "") or "")),
                        ("address", str(profile.get("address", "") or "")),
                    )
                    if value
                }
                for profile in raw.get("entity_profiles") or ()
                if isinstance(profile, Mapping) and profile.get("name")
            )
        return application.DocumentAnchor(**kwargs)

    @staticmethod
    def _user_glossary_references(raw: Any) -> tuple[Any, ...]:
        if not raw:
            return ()
        application = _application()
        kept: list[Any] = []
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            kept.append(
                application.UserGlossaryReference(
                    id=str(item.get("id", "")),
                    source=str(item.get("source", "")),
                    target=str(item.get("target", "")),
                    direction=str(item.get("direction", "")),
                    kind=str(item.get("kind", "")),
                    note=str(item.get("note", "") or ""),
                )
            )
        return tuple(kept)

    @staticmethod
    def _memory_references(raw: Any) -> tuple[Any, ...]:
        if not raw:
            return ()
        application = _application()
        kept: list[Any] = []
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            kept.append(
                application.MemoryReference(
                    source=str(item.get("source", "")),
                    target=str(item.get("target", "")),
                    match_kind=str(item.get("match_kind", "")),
                )
            )
        return tuple(kept)

    def _translation_context(self, context: Mapping[str, Any] | None):
        validated = dict(context) if context is not None else None
        if not validated:
            return None
        application = _application()
        before = self._context_before(validated.get("before"))
        precedents = self._precedents(validated.get("precedents"))
        retrieval = validated.get("retrieval_mode") or "auto"
        return application.TranslationContext(
            before=before,
            precedents=precedents,
            document_anchor=self._document_anchor(validated.get("document_anchor")),
            user_glossary_references=self._user_glossary_references(
                validated.get("user_glossary_references")
            ),
            memory_references=self._memory_references(validated.get("memory_references")),
            retrieval_mode=retrieval,
        )

    # -- Translation -------------------------------------------------------

    @_cancellation_as_error
    async def translate(
        self,
        text: str,
        *,
        to: str | None = None,
        context: dict[str, Any] | None = None,
        include_prompt_references: bool = False,
        on_preview: Preview | None = None,
    ) -> TranslationResult:
        if to not in (None, "zh", "en"):
            raise ClientError(ERROR_INVALID_REQUEST)
        validated = validate_translation_context(context) if context is not None else None
        application = _application()
        async with self._slot() as runtime:
            protected = ProtectedText.split(text, runtime.capabilities)
            long_text = (not protected and len(text) > application.LLM_INPUT_CHAR_LIMIT
                         and CAPABILITY_LONG_TEXT in runtime.capabilities)
            options = dict(
                forced_to_chinese=True if to == "zh" else (False if to == "en" else None),
                context=self._translation_context(validated),
            )
            if protected:
                translate = application.translate_protected_request_async
                job = application.ProtectedTranslationJob(
                    visible_segments=protected.segments,
                    structures=tuple(application.ProtectedStructure(original="", visible_context="")
                                     for _ in protected.boundaries),
                    **options,
                )
                limits = {}
            else:
                translate = application.translate_request_async
                job = application.TranslationJob(text=text, **options)
                # Match the v1 server default for an in-process Core.
                limits = {"input_limit": 4096 if long_text else application.LLM_INPUT_CHAR_LIMIT}
            if long_text and on_preview and CAPABILITY_STREAM in runtime.capabilities:
                def emit(segment, translated):
                    if segment.core_start != segment.core_end:
                        translated = (text[segment.start:segment.core_start] + translated
                                      + text[segment.core_end:segment.end])
                    on_preview(segment.start, segment.end, translated)

                limits["on_segment"] = emit
            collector_cm = (
                application.collect_prompt_references()
                if include_prompt_references
                else contextlib.nullcontext()
            )
            try:
                with collector_cm as collector:
                    outcome = await translate(
                        runtime.service,
                        runtime.translator,
                        job,
                        **limits,
                        offload=asyncio.to_thread,
                        retrieval_mode=(validated or {}).get("retrieval_mode") or "auto",
                        llm_config=runtime.llm_config,
                    )
                    prompt_snapshot = collector.snapshot() if collector is not None else None
            except Exception as exc:
                raise self._client_error(exc) from exc
            if outcome.failed:
                raise ClientError(outcome.error_code or ERROR_UNKNOWN)
            if (
                outcome.kind == application.KIND_LLM
                and not runtime.llm_config.is_configured()
            ):
                # Without a model Core passes the text through unchanged. The
                # HTTP route answers llm_unavailable for the same request, and
                # a silent untranslated answer would look like success.
                raise ClientError(ERROR_LLM_UNAVAILABLE)
            request_id = _request_id()
            prompt_references = None
            if prompt_snapshot is not None:
                if protected or long_text:
                    projected = application.project_prompt_references(
                        prompt_snapshot,
                        max_attachment_bytes=application.PROMPT_REFERENCES_MAX_ATTACHMENT_BYTES,
                    )
                else:
                    projected = application.project_prompt_references(
                        prompt_snapshot,
                        base_response={
                            "kind": outcome.kind,
                            "text": outcome.text,
                            "direction": outcome.direction,
                            "dictionary_miss": outcome.dictionary_miss,
                            "request_id": request_id,
                        },
                        max_response_bytes=application.PROMPT_REFERENCES_MAX_RESPONSE_BYTES,
                    )
                try:
                    prompt_references = PromptReferences.from_json(projected)
                except (ValueError, KeyError, TypeError) as exc:
                    raise ClientError(ERROR_UNKNOWN) from exc
            try:
                translated = (protected.restore(outcome.protected_used, outcome.translated_segments)
                              if protected else outcome.text)
            except ValueError as exc:
                raise ClientError(ERROR_UNKNOWN) from exc
            return TranslationResult(
                kind=outcome.kind,
                text=translated,
                direction=outcome.direction,
                dictionary_miss=outcome.dictionary_miss,
                request_id=request_id,
                prompt_references=prompt_references,
            )

    # -- Dictionary lookups ------------------------------------------------

    @_cancellation_as_error
    async def lookup_terms(self, query: str) -> TermsResult:
        application = _application()
        async with self._slot() as runtime:
            try:
                matches = await asyncio.to_thread(
                    application.lookup_terms, runtime.service, query
                )
            except Exception as exc:
                raise self._client_error(exc) from exc
            return TermsResult(
                query=query,
                matches=tuple(
                    TermMatch(
                        zh=match.zh,
                        en=match.en,
                        category=match.category,
                        score=match.score,
                        reason=match.reason,
                    )
                    for match in matches
                ),
                request_id=_request_id(),
            )

    @_cancellation_as_error
    async def lookup_localized_terms(
        self,
        query: str,
        source_lang: str,
        limit: int = LOCALIZED_TERM_LIMIT,
        match: LocalizedMatchMode = "exact",
    ) -> LocalizedTermsResult | LocalizedTermCandidatesResult:
        """Cross-language term lookup against the embedded dictionary.

        The same Core entry points the HTTP route calls, so a schema-2
        dictionary answers with the explicit unavailable error here exactly
        as it answers 503 over HTTP - never with an empty match list. On an
        embedded Core that predates ``localized-terms-candidates-v1`` a
        candidate request falls back to the exact lookup and labels those
        rows ``exact`` instead of failing.
        """
        if not is_localized_source_lang(source_lang):
            raise ValueError("source_lang must be one of zh, en, ja, ko")
        if not valid_localized_limit(limit):
            raise ValueError(f"limit must be between 1 and {LOCALIZED_TERM_LIMIT}")
        if not is_localized_match_mode(match):
            raise ValueError("match must be one of exact, candidates")
        application = _application()
        cleaned = query.strip()
        async with self._slot() as runtime:
            use_candidates = match == "candidates" and _localized_candidates_supported(
                application, runtime.service
            )
            try:
                if use_candidates:
                    matches = await asyncio.to_thread(
                        application.lookup_localized_term_candidates,
                        runtime.service,
                        cleaned,
                        source_lang=source_lang,
                        limit=limit,
                    )
                else:
                    matches = await asyncio.to_thread(
                        application.lookup_localized_terms,
                        runtime.service,
                        cleaned,
                        source_lang=source_lang,
                        limit=limit,
                    )
            except Exception as exc:
                raise self._client_error(exc) from exc
        if match == "candidates":
            return LocalizedTermCandidatesResult(
                query=cleaned,
                source_lang=source_lang,
                matches=tuple(
                    LocalizedTermCandidateMatch(
                        zh=candidate.zh,
                        en=candidate.en,
                        ja=candidate.ja,
                        ko=candidate.ko,
                        category=candidate.category,
                        match_kind=getattr(candidate, "match_kind", "exact"),
                    )
                    for candidate in matches
                ),
                request_id=_request_id(),
            )
        return LocalizedTermsResult(
            query=cleaned,
            source_lang=source_lang,
            matches=tuple(
                LocalizedTermMatch(
                    zh=match_item.zh,
                    en=match_item.en,
                    ja=match_item.ja,
                    ko=match_item.ko,
                    category=match_item.category,
                )
                for match_item in matches
            ),
            request_id=_request_id(),
        )

    def official_collision_source(
        self,
    ) -> official_collisions.OfficialCollisionSource:
        """The in-process dictionary can answer for the whole official dictionary.

        Readiness is the active revision's, not the last attempt's: a failed
        update keeps the previous revision usable (see ``DictionarySnapshot``),
        while a first-run machine with no revision at all is honestly unready
        and blocks automatic propagation.
        """
        snapshot = self._bootstrap.snapshot()
        return official_collisions.OfficialCollisionSource(
            scope="dictionary",
            ready=snapshot.terms_ready,
            revision=snapshot.revision,
        )

    @_cancellation_as_error
    async def lookup_official_collisions(
        self,
        queries: Sequence[tuple[str, str]],
    ) -> tuple[str | None, dict[tuple[str, str], dict[str, str]]]:
        """Batch-check exact official dictionary collisions for local UI hints on a worker thread."""
        deduped: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for raw_source, direction in queries:
            clean_source = str(raw_source or "").strip()
            if not clean_source or direction not in ("en", "zh"):
                continue
            key = (clean_source, direction)
            if key not in seen:
                seen.add(key)
                deduped.append(key)
        if not deduped:
            snap = self._bootstrap.snapshot()
            return getattr(snap, "revision", None), {}
        async with self._slot() as runtime:
            try:
                hits = await asyncio.to_thread(
                    _lookup_official_collisions_sync,
                    runtime.service,
                    tuple(deduped),
                )
            except Exception as exc:
                raise self._client_error(exc) from exc
            return runtime.revision, hits

    @_cancellation_as_error
    async def inspect_knowledge(self, surface: str, direction: str, context_excerpt: str) -> dict:
        async with self._slot() as runtime:
            try:
                result = await asyncio.to_thread(
                    _application().inspect_knowledge, runtime.service,
                    runtime.translator.knowledge_runtime, surface,
                    direction=direction, context_excerpt=context_excerpt,
                )
                return dataclasses.asdict(result)
            except Exception as exc:
                raise self._client_error(exc) from exc

    async def query_knowledge(
        self,
        query: str,
        *,
        top_k: int = DEFAULT_TOP_K,
        categories: Sequence[str] | None = None,
    ) -> KnowledgeQueryResponse:
        request_model = KnowledgeQueryRequest.build(
            query, top_k=top_k, categories=categories
        )
        application = _application()
        async with self._slot() as runtime:
            if not await self._knowledge_ready(runtime):
                raise ClientError(ERROR_KNOWLEDGE_UNAVAILABLE)
            try:
                result = await asyncio.to_thread(
                    application.query_domain_knowledge,
                    runtime.service,
                    runtime.translator.knowledge_runtime,
                    request_model.query,
                    top_k=request_model.top_k,
                    mode="lexical",
                    categories=request_model.categories,
                )
            except Exception as exc:
                raise self._client_error(exc) from exc
            # The shared Core projection (#513) owns the wire shape and its
            # caps; this adapter only adds the local request id. One anchor
            # compatibility step stays: our validator accepts graph anchors
            # only on a graph-boosted hit, so a non-boosted hit's anchors are
            # cleared here instead of failing the whole response.
            payload = application.project_knowledge_query_result(
                result, request_id=_request_id()
            )
            for hit in payload["hits"]:
                if not hit["match_reason"]["graph_boosted"]:
                    hit["match_reason"]["anchor_entity_ids"] = []
        try:
            return KnowledgeQueryResponse.from_json(
                payload, query=request_model.query, top_k=request_model.top_k
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise ClientError(ERROR_UNKNOWN) from exc

    # -- Reviews -----------------------------------------------------------

    @_cancellation_as_error
    async def review_pair(
        self,
        source: str,
        target: str,
        direction: str,
        *,
        alignments: list[dict[str, Any]] | None = None,
        resolutions: list[dict[str, Any]] | None = None,
        resolution_context: dict[str, str] | None = None,
        review_version: str = "review-v2",
        features: Any = (),
    ) -> ReviewReport:
        if resolutions and resolution_context is None:
            raise ValueError("resolutions need a resolution_context")
        application = _application()
        v2 = review_version == "review-v2"
        ambiguous = v2 and "ambiguous-mention-v1" in tuple(features or ())
        async with self._slot() as runtime:
            try:
                report = await asyncio.to_thread(
                    application.review_pair,
                    runtime.service,
                    source,
                    target,
                    direction,
                    tuple(resolutions or ()),
                    review_version=review_version,
                    alignments=alignments,
                    resolution_context=resolution_context,
                    ambiguous_mentions=ambiguous,
                )
            except Exception as exc:
                raise self._client_error(exc) from exc
            body = application.project_review_report(
                report,
                _request_id(),
                max_findings=application.REVIEW_DENSE_MAX_FINDINGS if v2 else application.REVIEW_MAX_FINDINGS,
                include_reason=v2,
            )
        if not valid_report(body, source, target, v4=v2, v5=ambiguous):
            raise ClientError(ERROR_UNKNOWN)
        return body

    @_cancellation_as_error
    async def structure_check(self, body: dict[str, Any]) -> dict[str, Any]:
        if not structure.valid_request(body):
            raise ValueError("not a structure-check-v1 request")
        application = _application()
        segments = tuple(
            application.StructureCheckSegment(
                segment_id=segment.get("segment_id"),
                source=segment["source"],
                target=segment["target"],
            )
            for segment in body["segments"]
        )
        async with self._slot():
            try:
                results = await asyncio.to_thread(application.check_structure, segments)
            except Exception as exc:
                raise self._client_error(exc) from exc
        payload = {
            "request_id": _request_id(),
            "check_version": structure.STRUCTURE_CHECK_VERSION,
            "checks": list(structure.STRUCTURE_CHECKS),
            "segments": [
                {
                    "index": result.index,
                    "segment_id": result.segment_id,
                    "findings": [
                        {
                            "rule_id": finding.rule_id,
                            "source_span": _span(finding.source_span),
                            "target_span": _span(finding.target_span),
                        }
                        for finding in result.findings
                    ],
                    "omitted_findings": result.omitted_findings,
                    "layout": {
                        "source_paragraphs": result.layout.source_paragraphs,
                        "target_paragraphs": result.layout.target_paragraphs,
                        "source_lines": result.layout.source_lines,
                        "target_lines": result.layout.target_lines,
                    },
                }
                for result in results
            ],
        }
        if not structure.valid_response(payload, body):
            raise ClientError(ERROR_UNKNOWN)
        return payload

    @_cancellation_as_error
    async def semantic_review(
        self,
        source: str,
        target: str,
        direction: str,
        *,
        explain_language: str = "zh",
        before: dict[str, str] | None = None,
        precedents: Any = (),
    ) -> SemanticReviewReport:
        application = _application()
        from wuwaterm.semantic_review import SemanticReviewJob

        job = SemanticReviewJob(
            source=source,
            target=target,
            direction=direction,
            explain_language=explain_language,
            context_before=self._context_before(before),
            precedents=self._precedents(precedents),
        )
        request_id = _request_id()
        async with self._slot() as runtime:
            try:
                outcome = await application.semantic_review_async(
                    runtime.service,
                    runtime.translator,
                    job,
                    request_id=request_id,
                    offload=asyncio.to_thread,
                    llm_config=runtime.llm_config,
                )
            except Exception as exc:
                raise self._client_error(exc) from exc
            if outcome.error_code is not None or outcome.body is None:
                raise ClientError(outcome.error_code or ERROR_UNKNOWN)
            body = outcome.body
        if not valid_semantic_report(body, source, target):
            raise ClientError(ERROR_UNKNOWN)
        return body

    @_cancellation_as_error
    async def review_targets(
        self,
        direction: str,
        segments: Sequence[TargetedReviewSegment | Mapping[str, Any]],
        *,
        capabilities: Collection[str] | None = None,
    ) -> TargetedReviewResult | None:
        from .targeted_review import CAPABILITY_TARGETED_REVIEW

        if capabilities is not None and CAPABILITY_TARGETED_REVIEW not in capabilities:
            return None
        body = build_targets_request(direction, segments)
        application = _application()
        core_segments = tuple(
            application.TargetedReviewSegment(
                segment_id=segment.get("segment_id"),
                source=segment["source"],
                target=segment["target"],
            )
            for segment in body["segments"]
        )
        async with self._slot() as runtime:
            try:
                targets = await asyncio.to_thread(
                    application.select_review_targets,
                    runtime.service,
                    core_segments,
                    direction,
                )
            except Exception as exc:
                raise self._client_error(exc) from exc
        payload = {
            "request_id": _request_id(),
            "targets_version": TARGETS_VERSION,
            "reasons": list(TARGET_REASONS),
            "segments_checked": len(core_segments),
            "targets": [
                {
                    "index": target.index,
                    "segment_id": target.segment_id,
                    "priority": target.priority,
                    "reasons": list(target.reasons),
                }
                for target in targets
            ],
        }
        try:
            return TargetedReviewResult.from_json(payload, request=body)
        except (ValueError, KeyError, TypeError) as exc:
            raise ClientError(ERROR_UNKNOWN) from exc

    @_cancellation_as_error
    async def review_repair_preview(
        self,
        source: str,
        target: str,
        direction: str,
        edit: TargetedRepairEdit | Mapping[str, Any],
        *,
        segment_id: str | None = None,
        capabilities: Collection[str] | None = None,
    ) -> TargetedRepairPreviewResult | None:
        from .targeted_review import CAPABILITY_TARGETED_REPAIR

        if capabilities is not None and CAPABILITY_TARGETED_REPAIR not in capabilities:
            return None
        _body, normalized = build_repair_preview_request(
            source, target, direction, edit, segment_id=segment_id
        )
        application = _application()
        span = normalized.target_span
        core_edit = application.RepairEdit(
            start=span.start,
            end=span.end,
            text=span.text,
            replacement=normalized.replacement,
        )
        async with self._slot() as runtime:
            try:
                preview = await asyncio.to_thread(
                    application.preview_targeted_repair,
                    runtime.service,
                    source,
                    target,
                    direction,
                    core_edit,
                )
            except Exception as exc:
                raise self._client_error(exc) from exc
        payload = {
            "request_id": _request_id(),
            "repair_version": REPAIR_VERSION,
            "segment_id": segment_id,
            "repaired_target": preview.repaired_target,
            "target_revision_before": preview.target_revision_before,
            "target_revision_after": preview.target_revision_after,
            "term_effect": preview.term_effect,
            "structure_delta": {
                "resolved_rules": list(preview.resolved_rules),
                "introduced_rules": list(preview.introduced_rules),
            },
            "attribution_cleared": preview.attribution_cleared,
            "safe_to_apply": preview.safe_to_apply,
        }
        try:
            return TargetedRepairPreviewResult.from_json(
                payload, target=target, edit=normalized, segment_id=segment_id
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise ClientError(ERROR_UNKNOWN) from exc

    # -- Service facts -----------------------------------------------------

    @_cancellation_as_error
    async def get_meta(self) -> MetaResult:
        application = _application()
        async with self._slot() as runtime:
            try:
                metadata = await asyncio.to_thread(
                    application.service_metadata, runtime.service
                )
            except Exception as exc:
                raise self._client_error(exc) from exc
            return MetaResult(
                service_version=_core_version(),
                api_version=LOCAL_API_VERSION,
                schema_version=metadata.schema_version,
                source_profile=metadata.source_profile,
                source_commit=metadata.source_commit,
                term_count=metadata.term_count,
                llm_configured=runtime.llm_config.is_configured(),
                request_id=_request_id(),
                source_game_version=normalize_provenance_value(metadata.source_game_version),
            )

    @_cancellation_as_error
    async def get_dictionary(self) -> DictionaryIdentityResult | None:
        application = _application()
        async with self._slot() as runtime:
            try:
                identity = await asyncio.to_thread(
                    application.dictionary_identity, runtime.service
                )
            except Exception as exc:
                raise self._client_error(exc) from exc
        return DictionaryIdentityResult(
            revision=identity.revision,
            schema_version=identity.schema_version,
            source_commit=identity.source_commit,
            source_game_version=normalize_provenance_value(identity.source_game_version),
            term_count=identity.term_count,
            request_id=_request_id(),
        )

    @_cancellation_as_error
    async def get_capabilities(self) -> frozenset[str]:
        application = _application()
        async with self._slot() as runtime:
            try:
                knowledge_available = await self._knowledge_ready(runtime)
                # The capability is data-gated (ADR 0027): a schema-2 or
                # unlocalized dictionary must not advertise it, and the
                # question belongs to the service's current snapshot.
                localized_available = bool(
                    await asyncio.to_thread(runtime.service.localized_terms_available)
                )
                capabilities = await asyncio.to_thread(
                    application.service_capabilities,
                    knowledge_retrieval_available=knowledge_available,
                    localized_terms_available=localized_available,
                    llm_config=runtime.llm_config,
                )
            except Exception as exc:
                raise self._client_error(exc) from exc
            candidates_supported = _localized_candidates_supported(
                application, runtime.service
            )
        served = frozenset(capabilities)
        if not hasattr(application, "translate_protected_request_async"):
            served -= {CAPABILITY_PROTECTED}
        if CAPABILITY_LOCALIZED_TERMS_CANDIDATES in served and (
            CAPABILITY_LOCALIZED_TERMS not in served or not candidates_supported
        ):
            # An embedded Core that declares the capability but cannot serve
            # it must not advertise it: the UI would send match=candidates to
            # a service that has no candidate lookup.
            served = served - {CAPABILITY_LOCALIZED_TERMS_CANDIDATES}
        runtime.capabilities = served
        return served

    # -- Error mapping -----------------------------------------------------

    @staticmethod
    def _client_error(exc: BaseException) -> ClientError:
        """One ``ClientError`` for every Core failure.

        Core's contract error codes are the same enumerated strings this
        client already mirrors in ``errors.py``; anything else (a broken
        database, a programming error) is reported as ``unknown`` rather
        than leaked as a traceback into a Qt callback.
        """
        from .errors import MESSAGE_BY_CODE

        if isinstance(exc, ClientError):
            return exc
        # Core's own "the companion knowledge database is not usable" carries
        # no contract code; map it to the one this client already renders.
        from wuwaterm.knowledge_runtime import KnowledgeUnavailableError

        if isinstance(exc, KnowledgeUnavailableError):
            return ClientError(ERROR_KNOWLEDGE_UNAVAILABLE)
        # Same shape for a schema-2 dictionary: Core raises this instead of
        # answering an empty list, and the client must not turn it into
        # "no matching term". Guarded because an older embedded Core does
        # not define it at all.
        try:
            from wuwaterm.lookup import LocalizedTermsUnavailableError
        except ImportError:
            pass
        else:
            if isinstance(exc, LocalizedTermsUnavailableError):
                return ClientError(ERROR_LOCALIZED_TERMS_UNAVAILABLE)
        code = getattr(exc, "code", None)
        if isinstance(code, str) and code in MESSAGE_BY_CODE:
            return ClientError(code)
        return ClientError(ERROR_UNKNOWN)


def _localized_candidates_supported(application: Any, service: Any) -> bool:
    """Whether the embedded Core actually implements candidate lookup.

    Capability announcement alone is not enough: the newer application and
    service entry points have to exist too, so an older embedded Core wheel
    keeps advertising only ``localized-terms-v1`` and the adapter falls back
    to exact lookup cleanly.
    """
    if not callable(
        getattr(application, "lookup_localized_term_candidates", None)
    ) or not callable(getattr(service, "lookup_localized_candidates", None)):
        return False
    declared = getattr(
        application, "CAPABILITY_LOCALIZED_TERMS_CANDIDATES", None
    )
    if declared is not None:
        return declared == CAPABILITY_LOCALIZED_TERMS_CANDIDATES
    # A minimal application wrapper may not carry the constant; ask its
    # capability list whether it declares the capability for localized data.
    try:
        capabilities = application.service_capabilities(
            localized_terms_available=bool(service.localized_terms_available())
        )
    except Exception:
        return False
    return CAPABILITY_LOCALIZED_TERMS_CANDIDATES in capabilities


def _lookup_official_collisions_sync(
    service: Any,
    queries: tuple[tuple[str, str], ...],
) -> dict[tuple[str, str], dict[str, str]]:
    from wuwaterm.normalize import normalize_text
    from wuwaterm.term_classification import select_preferred_exact_entry

    hits: dict[tuple[str, str], dict[str, str]] = {}
    for clean_source, direction in queries:
        q_norm = normalize_text(clean_source)
        if not q_norm:
            continue
        result = service.lookup_exact(clean_source, limit=sys.maxsize)
        if not result.exact or not result.candidates:
            continue
        directional = tuple(
            cand
            for cand in result.candidates
            if (normalize_text(cand.entry.zh) if direction == "en" else normalize_text(cand.entry.en)) == q_norm
        )
        entry = select_preferred_exact_entry(directional)
        if entry is None:
            continue
        hits[(clean_source, direction)] = {
            "zh": str(entry.zh or ""),
            "en": str(entry.en or ""),
            "source": clean_source,
            "direction": direction,
        }
    return hits


def _span(span: Any) -> dict[str, Any] | None:
    if span is None:
        return None
    return {"start": span.start, "end": span.end, "text": span.text}
