"""Async HTTP client for the wuwaterm API.

Calls the API and validates responses directly without duplicating server-side
dictionary lookup, direction detection, or translation pipeline logic.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import ssl
import threading
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Callable, Literal
from uuid import UUID

import certifi
import httpx

from . import official_collisions
from .config import ClientConfig, usable_base_url
from .credentials import (
    CredentialStoreUnavailable,
    call_with_origin,
    credential_origin,
    read_token,
)
from .errors import (
    ERROR_CANCELLED,
    ERROR_INSECURE_ENDPOINT,
    ERROR_KNOWLEDGE_UNAVAILABLE,
    ERROR_LOCALIZED_TERMS_UNAVAILABLE,
    ERROR_NOT_CONFIGURED,
    ERROR_OFFLINE,
    ERROR_TIMEOUT,
    ERROR_UNAUTHORIZED,
    ERROR_UNKNOWN,
    ERROR_UNSUPPORTED_CORE,
    ClientError,
)
from .knowledge import (
    DEFAULT_TOP_K,
    KnowledgeQueryRequest,
    KnowledgeQueryResponse,
    PromptReferences,
    merge_prompt_references,
    validate_retrieval_mode,
)
from .localized_terms import (
    LOCALIZED_TERM_LIMIT,
    LocalizedMatchMode,
    LocalizedTermCandidatesResult,
    LocalizedTermsResult,
    is_match_mode as is_localized_match_mode,
    is_source_lang as is_localized_source_lang,
    valid_limit as valid_localized_limit,
)
from .manuscript import REVIEW_FEATURE_AMBIGUOUS_MENTION, ReviewReport, valid_report
# Re-exported alongside `get_dictionary` so callers read the capability from the same module.
from .semantic import (
    CAPABILITY_DICTIONARY_IDENTITY,
    SemanticReviewReport,
    encode_request,
    parse_capabilities,
    valid_semantic_report,
)
from .services.streaming import DocumentText, pending_ranges, references
from .targeted_review import (
    CAPABILITY_TARGETED_REPAIR,
    CAPABILITY_TARGETED_REVIEW,
    TargetedRepairEdit,
    TargetedRepairPreviewResult,
    TargetedRepairSpan as TargetedRepairSpan,
    TargetedRepairStructureDelta as TargetedRepairStructureDelta,
    TargetedReviewResult,
    TargetedReviewSegment,
    TargetedReviewTarget as TargetedReviewTarget,
    build_repair_preview_request,
    build_targets_request,
    encode as encode_targeted,
)
from .translation_memory import normalize_provenance_value

TokenProvider = Callable[..., "str | None"]

_BEARER_PREFIX = "Bearer "
_JSON_HEADERS = {"Content-Type": "application/json"}

SUPPORTED_API_VERSIONS: tuple[str, ...] = ("v1",)
REVIEW_FEATURES_V2 = "dense-128,reason-v1"
CAPABILITY_DOCUMENT = "document-translation-v1"
CAPABILITY_INSPECT = "knowledge-inspect-v1"

_REVISION_HEX64 = re.compile(r"[0-9a-f]{64}")
_MAX_STALLED_RETRIES = 3
_MAX_RATE_WAIT = 60


def core_version_too_old(version: str) -> bool:
    """Only a known release below the minimum proves incompatibility."""
    match = re.match(r"v?([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})(?![0-9])", version)
    return match is not None and tuple(map(int, match.groups())) < (0, 32, 0)


def review_feature_header(features=()) -> str:
    """Build ``X-WuwaTerm-Review-Features``: ``dense-128,reason-v1`` plus optional session features."""
    extra = [REVIEW_FEATURE_AMBIGUOUS_MENTION] if REVIEW_FEATURE_AMBIGUOUS_MENTION in tuple(features or ()) else []
    return ",".join([REVIEW_FEATURES_V2, *extra])


def default_token_provider(origin: str | None = None) -> str | None:
    return read_token(origin=origin)


# -- Wire-type checks ------------------------------------------------------


def _as_str(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} is not a string")
    return value


def _as_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field} is not a boolean")
    return value


def _as_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} is not an integer")
    return value


def _as_float(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} is not a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field} is not a finite number")
    return number


def _as_optional_str(value: Any, field: str) -> "str | None":
    return None if value is None else _as_str(value, field)


def _normalize_optional_meta_version(value: Any, field: str) -> "str | None":
    text = _as_optional_str(value, field)
    return None if text is None else normalize_provenance_value(text)


# -- Response models (direct pass-through of the wire schema) --------------


@dataclass(frozen=True)
class TranslationResult:
    kind: str
    text: str
    direction: str
    dictionary_miss: bool
    request_id: str
    prompt_references: PromptReferences | None = None


@dataclass
class QuickDraft:
    """Only checked text survives a quick translation interruption."""

    direction: str | None = None
    done: list[dict] = field(default_factory=list)
    output: list[str] = field(default_factory=list)
    request_id: str = ""
    references: list[PromptReferences] = field(default_factory=list)
    kind: str = ""
    dictionary_miss: bool = False
    replacement: UUID | None = None

    def text(self):
        return "".join(self.output)


@dataclass(frozen=True)
class TermMatch:
    zh: str
    en: str
    category: str
    score: float
    reason: str


@dataclass(frozen=True)
class TermsResult:
    query: str
    matches: tuple[TermMatch, ...]
    request_id: str

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "TermsResult":
        if not isinstance(data["matches"], list):
            raise ValueError("matches is not a list")
        return cls(
            query=_as_str(data["query"], "query"),
            matches=tuple(
                TermMatch(
                    zh=_as_str(match["zh"], "zh"),
                    en=_as_str(match["en"], "en"),
                    category=_as_str(match["category"], "category"),
                    score=_as_float(match["score"], "score"),
                    reason=_as_str(match["reason"], "reason"),
                )
                for match in data["matches"]
            ),
            request_id=_as_str(data["request_id"], "request_id"),
        )


@dataclass(frozen=True)
class MetaResult:
    service_version: str
    api_version: str
    schema_version: str | None
    source_profile: str | None
    source_commit: str | None
    term_count: int
    llm_configured: bool
    request_id: str
    source_game_version: str | None = None

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "MetaResult":
        return cls(
            service_version=_as_str(data["service_version"], "service_version"),
            api_version=_as_str(data["api_version"], "api_version"),
            schema_version=_as_optional_str(data["schema_version"], "schema_version"),
            source_profile=_as_optional_str(data["source_profile"], "source_profile"),
            source_commit=_as_optional_str(data["source_commit"], "source_commit"),
            term_count=_as_int(data["term_count"], "term_count"),
            llm_configured=_as_bool(data["llm_configured"], "llm_configured"),
            request_id=_as_str(data["request_id"], "request_id"),
            source_game_version=_normalize_optional_meta_version(
                data.get("source_game_version"), "source_game_version"
            ),
        )


_DICTIONARY_IDENTITY_FIELDS = frozenset(
    {"revision", "schema_version", "source_commit", "source_game_version", "term_count", "request_id"}
)


@dataclass(frozen=True)
class DictionaryIdentityResult:
    """Authoritative dictionary identity and provenance from ``GET /v1/dictionary`` (ADR 0023)."""

    revision: str
    schema_version: str | None
    source_commit: str | None
    source_game_version: str | None
    term_count: int
    request_id: str

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "DictionaryIdentityResult":
        if not isinstance(data, dict) or data.keys() != _DICTIONARY_IDENTITY_FIELDS:
            raise ValueError("dictionary identity body has the wrong keys")
        revision = _as_str(data["revision"], "revision")
        if _REVISION_HEX64.fullmatch(revision) is None:
            raise ValueError("revision is not a lowercase hex SHA-256 digest")
        term_count = _as_int(data["term_count"], "term_count")
        if term_count < 0:
            raise ValueError("term_count is negative")
        return cls(
            revision=revision,
            schema_version=_as_optional_str(data["schema_version"], "schema_version"),
            source_commit=_as_optional_str(data["source_commit"], "source_commit"),
            source_game_version=_normalize_optional_meta_version(
                data["source_game_version"], "source_game_version"
            ),
            term_count=term_count,
            request_id=_as_str(data["request_id"], "request_id"),
        )


def _review_report(
    data: Any, source: str, target: str, *, ambiguous: bool = False,
) -> ReviewReport:
    """Accept a review-v2 report only when it matches the submitted text and revisions."""
    if not valid_report(data, source, target, v4=True, v5=ambiguous):
        raise ValueError("review is not a supported report")
    for side, text in (("source", source), ("target", target)):
        if data[f"{side}_revision"] != hashlib.sha256(text.encode("utf-8")).hexdigest():
            raise ValueError(f"{side} revision does not match")
    if data["rule_version"] != "review-v2":
        raise ValueError("unexpected review version")
    if "matcher_revision" not in data:
        raise ValueError("missing matcher revision")
    return data


def _normalized(base_url: str | None) -> str | None:
    return base_url.strip() if isinstance(base_url, str) else base_url


def _require_confidential_endpoint(base_url: str) -> None:
    """Refuse any address that fails ``usable_base_url`` before transport creation."""
    if not usable_base_url(base_url):
        raise ClientError(ERROR_INSECURE_ENDPOINT)


async def _sse_lines(response: httpx.Response) -> AsyncIterator[str]:
    # httpx.aiter_lines splits on Unicode separators inside JSON strings.
    fragments: list[str] = []
    after_cr = False
    async for chunk in response.aiter_text():
        if not chunk:
            continue
        if after_cr:
            chunk = chunk.removeprefix("\n")
        after_cr = chunk.endswith("\r")
        start = 0
        for boundary in re.finditer(r"\r\n?|\n", chunk):
            fragments.append(chunk[start:boundary.start()])
            yield "".join(fragments)
            fragments.clear()
            start = boundary.end()
        if start < len(chunk):
            fragments.append(chunk[start:])
    if fragments:
        yield "".join(fragments)


async def _read_document(response, body, receive, ranges):
    lines = _sse_lines(response)
    try:
        return await _read_events(lines, body, receive, iter(ranges))
    finally:
        # Close while ``lines`` still holds the readers (qasync has no GC close hook).
        await response.aclose()


async def _read_events(lines, body, receive, ranges):
    event, data = "", []
    pending = {}
    remaining = None
    delivered = 0
    gap = next(ranges, None)
    source = body["source"]
    async for line in lines:
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line and data:
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            try:
                item = json.loads("\n".join(data))
            except ValueError:
                if event == "draft":
                    continue
                raise
            finally:
                data = []
            if not isinstance(item, dict):
                raise ValueError
            if event == "error":
                detail = item.get("detail")
                request_id = item.get("request_id")
                raise ClientError(
                    _as_str(item["code"], "code"),
                    detail=detail if isinstance(detail, str) else None,
                    request_id=request_id if isinstance(request_id, str) else None,
                )
            if event == "start":
                if remaining is not None or item["direction"] not in ("en", "zh"):
                    raise ValueError
                _as_str(item["request_id"], "request_id")
                remaining = _as_int(item["remaining"], "remaining")
                if remaining < 0 or body.get("to", item["direction"]) != item["direction"]:
                    raise ValueError
            elif remaining is None:
                raise ValueError
            elif event == "complete":
                while gap and not source[gap[0]:gap[1]].strip():
                    gap = next(ranges, None)
                if item["status"] == "done" and (gap or pending or delivered != remaining):
                    raise ClientError("document_incomplete")
                await receive(event, item)
                if item["status"] == "done":
                    return None
                if item["status"] != "partial":
                    raise ValueError
                if delivered == remaining and not gap and not pending:
                    return None
                if item.get("reason") == "rate_limited":
                    if item.get("retry_after", 0) > 0:
                        return item["retry_after"], delivered
                    if not delivered:
                        raise ClientError("rate_limited")
                if not delivered:
                    raise ClientError("document_no_progress")
                return 0, delivered
            elif event == "draft":
                if not pending or next(iter(pending)) != item.get("start") or not isinstance(item.get("text"), str):
                    continue
            elif event in ("unit", "segment"):
                bounds = tuple(_as_int(item[k], k) for k in ("start", "core_start", "core_end", "end"))
                a, lo, hi, b = bounds
                if event == "unit":
                    while gap and a >= gap[1] and not source[gap[0]:gap[1]].strip():
                        gap = next(ranges, None)
                    if (
                        not gap
                        or not gap[0] <= a <= lo <= hi <= b <= gap[1]
                        or a == b
                        or source[gap[0]:lo].strip()
                        or source[hi:b].strip()
                    ):
                        raise ClientError("document_incomplete")
                    pending[a] = bounds
                    gap = next(ranges, None) if b == gap[1] else (b, gap[1])
                else:
                    if next(iter(pending), None) != a or pending.pop(a) != bounds or delivered >= remaining:
                        raise ClientError("document_incomplete")
                    if not _as_str(item["text"], "text").strip() and source[lo:hi].strip():
                        raise ClientError("document_incomplete")
                    _as_str(item["kind"], "kind")
                    _as_bool(item["dictionary_miss"], "dictionary_miss")
                    delivered += 1
            else:
                continue
            restart = await receive(event, item)
            if restart == "replan" and event == "unit":
                return 0, delivered
            if restart and event == "segment" and delivered < remaining:
                return 0, delivered
            event = ""
    raise ClientError(ERROR_OFFLINE)


_tls_lock = threading.Lock()
_tls_context: ssl.SSLContext | None = None


def _verified_context() -> ssl.SSLContext:
    global _tls_context
    with _tls_lock:
        if _tls_context is None:
            _tls_context = ssl.create_default_context(cafile=certifi.where())
        return _tls_context


class DesktopTransport(httpx.AsyncBaseTransport):
    """Choose a pool by the actual request scheme, including after address edits."""

    def __init__(self) -> None:
        self._pools: dict[str, httpx.AsyncHTTPTransport] = {}
        self._closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        scheme = request.url.scheme
        if scheme not in self._pools:
            try:
                context = (
                    ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                    if scheme == "http"
                    else await asyncio.to_thread(_verified_context)
                )
            except OSError as exc:
                raise httpx.ConnectError("Cannot load trusted certificates", request=request) from exc
            if self._closed:
                raise httpx.TransportError("Transport closed", request=request)
            if scheme not in self._pools:
                self._pools[scheme] = httpx.AsyncHTTPTransport(verify=context, trust_env=False)
        return await self._pools[scheme].handle_async_request(request)

    async def aclose(self) -> None:
        self._closed = True
        for pool in self._pools.values():
            await pool.aclose()
        self._pools.clear()


class ApiClient:
    """Bearer-authenticated async client for the wuwaterm HTTP API.

    ``base_url=None`` constructs an unconfigured client whose every request
    fails with ``ERROR_NOT_CONFIGURED`` before touching the network.
    """

    def __init__(
        self,
        base_url: str | None,
        *,
        token_provider: TokenProvider = default_token_provider,
        timeout: float = 10.0,
        translate_timeout: float | None = None,
        _test_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        base_url = _normalized(base_url)
        if base_url is not None:
            _require_confidential_endpoint(base_url)
        self._unsupported_core = False
        self._configured = base_url is not None
        self._capabilities: frozenset[str] | None = None
        self._dictionary_revision: str | None = None
        self._dictionary_ready = True
        self._token_provider = token_provider
        self._timeout = timeout
        self._translate_timeout = translate_timeout if translate_timeout is not None else timeout
        self._client = httpx.AsyncClient(
            base_url=base_url if base_url is not None else "",
            timeout=timeout,
            transport=_test_transport if _test_transport is not None else DesktopTransport(),
            follow_redirects=False,
            trust_env=False,
        )

    @property
    def is_configured(self) -> bool:
        """Whether this client has a server address it may send requests to."""
        return self._configured

    @property
    def current_origin(self) -> str | None:
        """Normalized origin for credential scoping, or ``None`` while unconfigured."""
        return credential_origin(str(self._client.base_url)) if self._configured else None

    @classmethod
    def from_config(cls, config: ClientConfig) -> "ApiClient":
        return cls(
            config.base_url,
            timeout=config.request_timeout_seconds,
            translate_timeout=config.translate_timeout_seconds,
        )

    def update_base_url(self, base_url: str | None) -> None:
        """Point the live client at a new address, or raise and keep the old one."""
        base_url = _normalized(base_url)
        if base_url is None:
            raise ClientError(ERROR_NOT_CONFIGURED)
        _require_confidential_endpoint(base_url)
        self._client.base_url = httpx.URL(base_url)
        self._configured = True
        self._unsupported_core = False
        self._capabilities = None
        self._dictionary_revision = None
        self._dictionary_ready = True

    def update_timeouts(self, timeout: float, translate_timeout: float) -> None:
        self._timeout = timeout
        self._translate_timeout = translate_timeout

    async def aclose(self) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        try:
            token = call_with_origin(self._token_provider, origin=self.current_origin)
        except CredentialStoreUnavailable:
            raise ClientError(ERROR_UNAUTHORIZED) from None
        if not token:
            raise ClientError(ERROR_UNAUTHORIZED)
        try:
            token.encode("ascii")
        except UnicodeEncodeError:
            raise ClientError(ERROR_UNAUTHORIZED) from None
        return {"Authorization": f"{_BEARER_PREFIX}{token}"}

    def _guard_request_target(self, url: str) -> None:
        """Ensure the resolved target matches the configured origin with no userinfo/query/fragment."""
        target = self._client.base_url.join(url)
        base = self._client.base_url
        if target.userinfo or target.query or target.fragment:
            raise ClientError(ERROR_INSECURE_ENDPOINT)
        same_origin = (
            target.scheme == base.scheme
            and target.host == base.host
            and target.port == base.port
        )
        origin = f"{target.scheme}://{target.netloc.decode('ascii')}"
        if not same_origin or not usable_base_url(origin):
            raise ClientError(ERROR_INSECURE_ENDPOINT)

    async def _request(
        self,
        method: str,
        url: str,
        *,
        timeout: float | None = None,
        matcher_basis: bool = False,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        if not self._configured:
            raise ClientError(ERROR_NOT_CONFIGURED)
        self._guard_request_target(url)
        if self._unsupported_core and url != "/v1/meta":
            await self._recheck_core_version()
        try:
            # Extra headers first so they can never overwrite Authorization.
            merged = dict(headers) if headers else {}
            merged.update(self._headers())
            if matcher_basis:
                merged["X-WuwaTerm-Matcher-Basis"] = "1"
            response = await self._client.request(
                method,
                url,
                headers=merged,
                timeout=timeout if timeout is not None else self._timeout,
                **kwargs,
            )
        except asyncio.CancelledError:
            # Consumed deliberately so UI tasks receive a renderable ClientError(ERROR_CANCELLED).
            raise ClientError(ERROR_CANCELLED) from None
        except httpx.TimeoutException as exc:
            raise ClientError(ERROR_TIMEOUT) from exc
        except httpx.TransportError as exc:
            raise ClientError(ERROR_OFFLINE) from exc
        except httpx.HTTPError as exc:
            raise ClientError(ERROR_UNKNOWN) from exc
        if response.status_code >= 400:
            raise self._error_from_response(response)
        return response

    async def _request_json(
        self,
        method: str,
        url: str,
        parser: Callable[[Any], Any] | None = None,
        *,
        not_found_none: bool = False,
        **kwargs: Any,
    ) -> Any:
        try:
            response = await self._request(method, url, **kwargs)
        except ClientError as exc:
            if not_found_none and exc.status_code == 404:
                return None
            raise
        payload = self._json(response)
        return self._parsed(parser, payload) if parser is not None else payload

    def _error_from_response(self, response: httpx.Response) -> ClientError:
        try:
            payload = response.json()
            error_obj = payload["error"]
            code = error_obj["code"]
            if not isinstance(code, str):
                raise ValueError
            detail = error_obj.get("detail") if isinstance(error_obj, dict) else None
            request_id = payload.get("request_id")
        except (ValueError, KeyError, TypeError):
            return ClientError(
                self._code_for_status(response.status_code, ERROR_UNKNOWN),
                status_code=response.status_code,
            )
        return ClientError(
            self._code_for_status(response.status_code, code),
            detail=detail if isinstance(detail, str) else None,
            request_id=request_id if isinstance(request_id, str) else None,
            status_code=response.status_code,
        )

    @staticmethod
    def _code_for_status(status_code: int, code: str) -> str:
        """Map HTTP 504 (server deadline reported as `internal`) to ``ERROR_TIMEOUT``."""
        return ERROR_TIMEOUT if status_code == 504 else code

    @staticmethod
    def _parsed(build, payload):
        try:
            return build(payload)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ClientError(ERROR_UNKNOWN) from exc

    @staticmethod
    def _json(response: httpx.Response):
        try:
            return response.json()
        except (ValueError, httpx.HTTPError) as exc:
            raise ClientError(ERROR_UNKNOWN) from exc

    async def translate(
        self,
        text,
        *,
        to=None,
        retrieval_mode="auto",
        include_prompt_references=False,
        on_preview=None,
        on_wait=None,
        draft: QuickDraft | None = None,
    ) -> TranslationResult:
        """Quick translation uses the same checked segments as the editor."""
        if len(text) > 200_000:
            raise ClientError("document_too_long")
        doc = DocumentText(text)
        draft = draft or QuickDraft()
        body = dict(
            **doc.fields(),
            done=draft.done,
            include_drafts=bool(on_preview),
            retrieval_mode=validate_retrieval_mode(retrieval_mode),
            include_prompt_references=include_prompt_references,
        )
        if draft.direction or to:
            body["to"] = draft.direction or to
        prefix = None

        async def receive(event, item):
            nonlocal prefix
            if event == "start":
                body["to"] = draft.direction = item["direction"]
                draft.request_id = item["request_id"]
            elif event == "complete" and on_wait and item.get("reason") == "rate_limited" and item.get("retry_after"):
                on_wait(math.ceil(item["retry_after"]))
            elif event == "draft" and on_preview:
                if prefix is None:
                    prefix = draft.text()
                on_preview(item["text"], prefix=prefix)
            elif event == "segment":
                a, b = item["start"], item["end"]
                record, evidence = references(item, body["to"])
                prefix = None
                draft.output.append(doc.restore(item))
                if record:
                    draft.references.append(record)
                body["done"].append(dict(start=a, end=b, origin="machine", target=item["text"], refs=evidence))
                if item["kind"] == "llm" or not draft.kind:
                    draft.kind = item["kind"]
                draft.dictionary_miss |= item["dictionary_miss"]

        async def prepare():
            return body

        try:
            await self.translate_document(prepare, receive, preference=draft.replacement or "resume")
        finally:
            if on_preview:
                on_preview(None)
        return TranslationResult(
            text=draft.text() or text,
            kind=draft.kind or "noop",
            direction=draft.direction,
            dictionary_miss=draft.dictionary_miss,
            request_id=draft.request_id,
            prompt_references=merge_prompt_references(draft.references) if draft.references else None,
        )

    async def translate_document(
        self, prepare, receive, *, capabilities_changed=None, preference: UUID | Literal["resume"] | None = None,
    ):
        """Keep all partial responses on this connection's Core generation."""
        url = "/v1/documents/translations"
        if not self._configured:
            raise ClientError(ERROR_NOT_CONFIGURED)
        self._guard_request_target(url)
        try:
            if self._unsupported_core:
                await self._recheck_core_version()
            caps = self._capabilities
            if caps is None or CAPABILITY_DOCUMENT not in caps:
                caps = await self.get_capabilities()
            if capabilities_changed:
                capabilities_changed(caps)
            if CAPABILITY_DOCUMENT not in caps:
                raise ClientError("document_core_required")
            stalled = waited = 0
            while True:
                body = await prepare()
                ranges = pending_ranges(body)
                if body["done"] and not ranges:
                    return
                if len(body["source"]) > 200_000:
                    raise ClientError("document_too_long")
                headers = self._headers()
                if isinstance(preference, UUID):
                    headers["Prefer"] = "retranslate=" + preference.hex
                elif preference == "resume" and body["done"]:
                    headers["Prefer"] = "resume"
                async with self._client.stream(
                    "POST",
                    url,
                    json=body,
                    headers=headers,
                    timeout=self._translate_timeout,
                ) as response:
                    if response.status_code == 404:
                        self._capabilities = None
                        raise ClientError("document_core_required")
                    if response.status_code >= 400:
                        await response.aread()
                        raise self._error_from_response(response)
                    retry = await _read_document(response, body, receive, ranges)
                if retry is None:
                    return
                delay, delivered = retry
                if delivered:
                    stalled = waited = 0
                elif delay:
                    stalled += 1
                    waited += delay
                    if stalled > _MAX_STALLED_RETRIES or waited > _MAX_RATE_WAIT:
                        raise ClientError("rate_limited")
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise ClientError(ERROR_CANCELLED) from None
        except httpx.TimeoutException as exc:
            raise ClientError(ERROR_TIMEOUT) from exc
        except httpx.HTTPError as exc:
            raise ClientError(ERROR_OFFLINE) from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise ClientError(ERROR_UNKNOWN) from exc

    async def inspect_knowledge(self, surface: str, direction: str, context_excerpt: str) -> dict:
        return await self._request_json(
            "POST",
            "/v1/knowledge/inspect",
            json={"surface": surface, "direction": direction, "context_excerpt": context_excerpt},
        )

    async def query_knowledge(
        self,
        query: str,
        *,
        top_k: int = DEFAULT_TOP_K,
        categories: Sequence[str] | None = None,
    ) -> KnowledgeQueryResponse:
        """Read-only companion domain knowledge lookup (``POST /v1/knowledge/query``)."""
        request_model = KnowledgeQueryRequest.build(query, top_k=top_k, categories=categories)
        try:
            return await self._request_json(
                "POST",
                "/v1/knowledge/query",
                lambda payload: KnowledgeQueryResponse.from_json(
                    payload, query=request_model.query, top_k=request_model.top_k
                ),
                json=request_model.to_json_dict(),
            )
        except ClientError as exc:
            if exc.status_code == 503 and exc.code == ERROR_UNKNOWN:
                raise ClientError(
                    ERROR_KNOWLEDGE_UNAVAILABLE, request_id=exc.request_id, status_code=503
                ) from None
            raise

    async def lookup_terms(self, query: str) -> TermsResult:
        return await self._request_json("GET", "/v1/terms", TermsResult.from_json, params={"q": query})

    async def lookup_localized_terms(
        self,
        query: str,
        source_lang: str,
        limit: int = LOCALIZED_TERM_LIMIT,
        match: LocalizedMatchMode = "exact",
    ) -> LocalizedTermsResult | LocalizedTermCandidatesResult:
        """Cross-language term lookup (``localized-terms-v1`` / candidates)."""
        if not is_localized_source_lang(source_lang):
            raise ValueError("source_lang must be one of zh, en, ja, ko")
        if not valid_localized_limit(limit):
            raise ValueError(f"limit must be between 1 and {LOCALIZED_TERM_LIMIT}")
        if not is_localized_match_mode(match):
            raise ValueError("match must be one of exact, candidates")
        cleaned = query.strip()
        params: dict[str, Any] = {"q": cleaned, "source_lang": source_lang, "limit": limit}
        if match == "candidates":
            params["match"] = "candidates"
        result_cls = LocalizedTermCandidatesResult if match == "candidates" else LocalizedTermsResult
        try:
            return await self._request_json(
                "GET",
                "/v1/terms/localized",
                lambda payload: result_cls.from_json(
                    payload, expected_query=cleaned, expected_source_lang=source_lang, limit=limit
                ),
                params=params,
            )
        except ClientError as exc:
            if exc.status_code == 503:
                raise ClientError(
                    ERROR_LOCALIZED_TERMS_UNAVAILABLE, request_id=exc.request_id, status_code=503
                ) from None
            raise

    async def review_pair(
        self,
        source: str,
        target: str,
        direction: str,
        *,
        alignments: list[dict[str, Any]] | None = None,
        resolutions: list[dict[str, Any]] | None = None,
        resolution_context: dict[str, str] | None = None,
        features: Any = (),
    ) -> ReviewReport:
        """Run one review-v2 term check."""
        if resolutions and resolution_context is None:
            raise ValueError("resolutions need a resolution_context")
        body: dict[str, Any] = {
            "source": source,
            "target": target,
            "direction": direction,
            "review_version": "review-v2",
        }
        if alignments is not None:
            body["alignments"] = alignments
        if resolutions:
            body["resolutions"] = list(resolutions)
            body["resolution_context"] = resolution_context
        ambiguous = REVIEW_FEATURE_AMBIGUOUS_MENTION in tuple(features or ())
        return await self._request_json(
            "POST",
            "/v1/reviews",
            lambda data: _review_report(data, source, target, ambiguous=ambiguous),
            json=body,
            matcher_basis=True,
            headers={"X-WuwaTerm-Review-Features": review_feature_header(features)},
        )

    async def _recheck_core_version(self) -> None:
        endpoint = self._client.base_url
        await self.get_meta()
        # Never forward a pending draft to an address selected during the probe.
        if endpoint != self._client.base_url:
            raise ClientError(ERROR_CANCELLED)

    async def get_meta(self) -> MetaResult:
        response = await self._request("GET", "/v1/meta")
        meta = self._parsed(MetaResult.from_json, self._json(response))
        unsupported = core_version_too_old(meta.service_version)
        if response.request.url == self._client.base_url.join("v1/meta"):
            self._unsupported_core = unsupported
        if unsupported:
            raise ClientError(ERROR_UNSUPPORTED_CORE, request_id=meta.request_id)
        return meta

    async def get_dictionary(self) -> DictionaryIdentityResult | None:
        """Return ``GET /v1/dictionary`` identity, or ``None`` on 404 (older server)."""
        identity = await self._request_json(
            "GET", "/v1/dictionary", DictionaryIdentityResult.from_json, not_found_none=True
        )
        if identity is not None:
            self._dictionary_revision = identity.revision
        return identity

    async def get_capabilities(self) -> frozenset[str]:
        """Optional features of a supported Core server."""
        try:
            capabilities = await self._request_json("GET", "/v1/capabilities", parse_capabilities)
        except ClientError as exc:
            if exc.status_code == 404:
                raise ClientError(ERROR_UNSUPPORTED_CORE, status_code=404) from exc
            raise
        self._capabilities = capabilities
        return capabilities

    @property
    def capabilities(self) -> frozenset[str]:
        """The last capability list fetched; empty before the first."""
        return self._capabilities or frozenset()

    # -- Official collisions and dictionary state -------------------------

    @property
    def dictionary_revision(self) -> str | None:
        """The served dictionary's last known generation, or ``None``."""
        return self._dictionary_revision

    def set_dictionary_ready(self, ready: bool) -> None:
        self._dictionary_ready = bool(ready)

    def invalidate_dictionary_revision(self) -> None:
        self._dictionary_revision = None

    def official_collision_source(
        self,
    ) -> official_collisions.OfficialCollisionSource:
        """Whether this client can check the full official dictionary."""
        if not self._dictionary_ready:
            return official_collisions.OfficialCollisionSource(
                scope="dictionary", ready=False, revision=self._dictionary_revision
            )
        if official_collisions.CAPABILITY_OFFICIAL_TERM_COLLISIONS not in (self._capabilities or ()):
            return official_collisions.OfficialCollisionSource(scope="session", ready=False)
        return official_collisions.OfficialCollisionSource(
            scope="dictionary", ready=True, revision=self._dictionary_revision
        )

    async def _official_collision_revision(self) -> str | None:
        if CAPABILITY_DICTIONARY_IDENTITY not in (self._capabilities or ()):
            return self._dictionary_revision
        try:
            identity = await self.get_dictionary()
        except ClientError as exc:
            if exc.code == ERROR_CANCELLED:
                raise
            self.invalidate_dictionary_revision()
            return None
        if identity is None:
            self.invalidate_dictionary_revision()
            return None
        return identity.revision

    async def lookup_official_collisions(
        self, queries: Sequence[tuple[str, str]]
    ) -> tuple[str | None, dict[tuple[str, str], dict[str, str]]]:
        """Exact official terms for a batch of sources (``official-term-collisions-v1``)."""
        batches = official_collisions.request_batches(official_collisions.normalize_queries(queries))
        if not batches:
            return self._dictionary_revision, {}
        hits: dict[tuple[str, str], dict[str, str]] = {}
        for wire, target_direction, sources in batches:
            hits.update(
                await self._request_json(
                    "POST",
                    "/v1/terms/official-collisions",
                    lambda data: official_collisions.parse_response(
                        data, wire=wire, target_direction=target_direction, requested=sources
                    ),
                    json={"direction": wire, "sources": list(sources)},
                )
            )
        return await self._official_collision_revision(), hits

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
        content = encode_request(
            source,
            target,
            direction,
            explain_language=explain_language,
            before=before,
            precedents=precedents,
        )

        def accept(data: Any) -> SemanticReviewReport:
            if not valid_semantic_report(data, source, target):
                raise ValueError("review is not a supported semantic report")
            return data

        return await self._request_json(
            "POST",
            "/v1/semantic-reviews",
            accept,
            content=content,
            headers=_JSON_HEADERS,
            timeout=self._translate_timeout,
        )

    async def _post_targeted(
        self,
        url: str,
        capability: str,
        body: Mapping[str, Any],
        parser: Callable[[Any], Any],
        *,
        capabilities: Collection[str] | None,
    ) -> Any:
        if capabilities is not None and capability not in capabilities:
            return None
        return await self._request_json(
            "POST",
            url,
            parser,
            not_found_none=True,
            content=encode_targeted(body),
            headers=_JSON_HEADERS,
        )

    async def review_targets(
        self,
        direction: str,
        segments: Sequence[TargetedReviewSegment | Mapping[str, Any]],
        *,
        capabilities: Collection[str] | None = None,
    ) -> TargetedReviewResult | None:
        """Deterministic targeted segment selection (``POST /v1/reviews/targets``)."""
        if capabilities is not None and CAPABILITY_TARGETED_REVIEW not in capabilities:
            return None
        body = build_targets_request(direction, segments)
        return await self._post_targeted(
            "/v1/reviews/targets",
            CAPABILITY_TARGETED_REVIEW,
            body,
            lambda data: TargetedReviewResult.from_json(data, request=body),
            capabilities=capabilities,
        )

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
        """Deterministic candidate repair preview (``POST /v1/reviews/repair-preview``)."""
        if capabilities is not None and CAPABILITY_TARGETED_REPAIR not in capabilities:
            return None
        body, normalized_edit = build_repair_preview_request(
            source, target, direction, edit, segment_id=segment_id
        )
        return await self._post_targeted(
            "/v1/reviews/repair-preview",
            CAPABILITY_TARGETED_REPAIR,
            body,
            lambda data: TargetedRepairPreviewResult.from_json(
                data, target=target, edit=normalized_edit, segment_id=segment_id
            ),
            capabilities=capabilities,
        )
