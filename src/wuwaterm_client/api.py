"""Async HTTP client for the wuwaterm API.

This module only calls the API and parses what comes back. It never
re-implements dictionary lookup, direction detection, or any other
translation pipeline step; every field below is a direct pass-through of the
service's response (docs/api/openapi.json).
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
from .localized_terms import (
    LOCALIZED_TERM_LIMIT,
    LocalizedMatchMode,
    LocalizedTermCandidatesResult,
    LocalizedTermsResult,
    is_match_mode as is_localized_match_mode,
    is_source_lang as is_localized_source_lang,
    valid_limit as valid_localized_limit,
)
from . import official_collisions
from .services.streaming import DocumentText, pending_ranges, references
from .knowledge import (
    merge_prompt_references,
    DEFAULT_TOP_K,
    KnowledgeQueryRequest,
    KnowledgeQueryResponse,
    PromptReferences,
    validate_retrieval_mode,
)
from .manuscript import REVIEW_FEATURE_AMBIGUOUS_MENTION, ReviewReport, valid_report
# ``CAPABILITY_DICTIONARY_IDENTITY`` is re-exported on purpose: `get_dictionary`
# below is the endpoint that capability turns on, so a caller holding this client
# reads the name from the same module as the call.
from .semantic import (
    CAPABILITY_DICTIONARY_IDENTITY,
    SemanticReviewReport,
    encode_request,
    parse_capabilities,
    valid_semantic_report,
)
from .targeted_review import (
    CAPABILITY_TARGETED_REPAIR,
    CAPABILITY_TARGETED_REVIEW,
    TargetedRepairEdit,
    TargetedRepairPreviewResult,
    TargetedRepairSpan,
    TargetedRepairStructureDelta,
    TargetedReviewResult,
    TargetedReviewSegment,
    TargetedReviewTarget,
    build_repair_preview_request,
    build_targets_request,
    encode as encode_targeted,
)
from .translation_memory import normalize_provenance_value

TokenProvider = Callable[..., "str | None"]

_BEARER_PREFIX = "Bearer "

# The HTTP API versions this client release speaks.
#
# The contract, stated once and in full: client 0.2.x speaks HTTP API `v1` -
# the `/v1/*` paths every method below calls, and the `api_version` field of
# `GET /v1/meta` - as served by wuwaterm >= 0.3.0. The constant lives in this
# module because this module is the one that owns the protocol: it builds the
# paths and it parses the replies, so a version the client no longer speaks
# would be a change HERE, not in a view.
#
# It is checked on the `/v1/meta` reply the status view ALREADY fetches when
# the owner presses 刷新. Nothing about this check sends a request - not at
# startup, not on a timer, not anywhere else. The unconfigured client still
# sends nothing at all, which is a tested invariant of this application
# (issues #68 / #80) and not something a compatibility check may spend.
#
# A mismatch is a WARNING, never a refusal: see
# StatusView._apply_api_version, reached from _show_meta.
SUPPORTED_API_VERSIONS: tuple[str, ...] = ("v1",)
REVIEW_FEATURES_V2 = "dense-128,reason-v1"


def core_version_too_old(version: str) -> bool:
    """Only a known release below the minimum proves incompatibility."""
    match = re.match(r"v?([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})(?![0-9])", version)
    return match is not None and tuple(map(int, match.groups())) < (0, 32, 0)


def review_feature_header(features=()) -> str:
    """The ``X-WuwaTerm-Review-Features`` value of a review-v2 request: always
    ``dense-128`` and ``reason-v1``, then the session's recorded features.
    ``ambiguous-mention-v1`` needs ``reason-v1``, which is always there."""
    extra = [REVIEW_FEATURE_AMBIGUOUS_MENTION] if REVIEW_FEATURE_AMBIGUOUS_MENTION in tuple(features or ()) else []
    return ",".join([REVIEW_FEATURES_V2, *extra])


def default_token_provider(origin: str | None = None) -> str | None:
    return read_token(origin=origin)


# -- Wire-type checks ------------------------------------------------------
#
# Annotations are not runtime validation. A 2xx body can carry every required
# key with the wrong primitive underneath - `"text": []` - and the failure then
# surfaces inside a Qt call rather than as the client's own error state. These
# raise ValueError, which the parse wrapper turns into a ClientError.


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
    # NaN and the infinities are not numbers this client can render. Python's
    # json accepts all three (they are not JSON, but the parser emits them),
    # and they pass every check above - then reach a widget, where `round()`
    # raises deep inside a paint or a layout, OUTSIDE the wrapper that exists
    # to turn an unusable body into a reported error. Refusing here is what
    # keeps that promise: the same ValueError every other malformed field
    # raises, which `_parsed` turns into ClientError(unknown).
    if not math.isfinite(number):
        raise ValueError(f"{field} is not a finite number")
    return number


def _as_optional_str(value: Any, field: str) -> "str | None":
    if value is None:
        return None
    return _as_str(value, field)


def _normalize_optional_meta_version(value: Any, field: str) -> "str | None":
    text = _as_optional_str(value, field)
    if text is None:
        return None
    return normalize_provenance_value(text)


# The dictionary revision is the wire's own contract: 64 lowercase hex
# characters, the deterministic SHA-256 `wuwaterm-review-dictionary-v1` digest.
# Anything else is not a revision this client can compare a memory entry with,
# and comparing it would classify every confirmed segment as stale (or, worse,
# as fresh) on a value nobody computed.
_REVISION_HEX64 = re.compile(r"[0-9a-f]{64}")


# -- Response models (direct pass-through of the wire schema) --------------


CAPABILITY_DOCUMENT = "document-translation-v1"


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
        # A string or an object is iterable too, and would produce nonsense
        # matches instead of an error.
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
            # Nullable, but REQUIRED by the contract: a body that omits them
            # is not this service's, and .get() would have made it look like
            # one with unknown provenance.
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


# `GET /v1/dictionary` (Core ADR 0023, `dictionary-identity-v1`). The wire body
# is closed: `additionalProperties: false` in the published schema, and this
# service names every field it sends. A body with an extra key is therefore not
# this endpoint's answer, and reading the fields it happens to share would let
# an unrelated local service's JSON pass as dictionary provenance.
_DICTIONARY_IDENTITY_FIELDS = frozenset(
    {"revision", "schema_version", "source_commit", "source_game_version", "term_count", "request_id"}
)


@dataclass(frozen=True)
class DictionaryIdentityResult:
    """The served dictionary's authoritative identity and provenance.

    ``revision`` is the digest the memory compares entries against, and unlike
    the `(schema_version, source_commit, term_count)` tuple the same value on
    two servers means the same dictionary *content*: changing one entry
    changes the revision while that tuple can stay identical (ADR 0023).
    """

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
    """Accept a report only for the exact text and locations submitted.

    A successful HTTP response alone does not prove that a report belongs to
    the current draft. Offsets are Unicode scalar indices, not Qt positions.
    An ``ambiguous_mention`` finding is accepted only when the request asked
    for ``ambiguous-mention-v1`` (``ambiguous``).
    """
    if not valid_report(data, source, target, v4=True, v5=ambiguous):
        raise ValueError("review is not a supported report")
    for side, text in (("source", source), ("target", target)):
        revision = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if data[f"{side}_revision"] != revision:
            raise ValueError(f"{side} revision does not match")
    if data["rule_version"] != "review-v2":
        raise ValueError("unexpected review version")
    # The v2 matcher basis is essential to bind a report to the algorithm
    # that produced it, and the requested capability guarantees this field.
    if "matcher_revision" not in data:
        raise ValueError("missing matcher revision")
    return data


def _normalized(base_url: str | None) -> str | None:
    """The exact string that is validated is the string that is used.

    `usable_base_url` strips before parsing, so a value with surrounding
    whitespace is approved in its stripped form; handing httpx the raw one
    would mean the approved address and the configured address are not the
    same address.

    `None` - an unconfigured client - passes straight through, and so does
    anything that is not a string at all: annotations are not runtime
    validation, and returning such a value unchanged is what lets the checks
    below refuse it as an unusable ADDRESS rather than mistaking it for an
    absent one.
    """
    return base_url.strip() if isinstance(base_url, str) else base_url


def _require_confidential_endpoint(base_url: str) -> None:
    """Refuse an address that would put the device token on the wire in the
    clear, before the transport exists and before any request is built.

    The check is unconditional: it does not consult a setting, and there is
    no parameter anywhere in this client that turns it off. It runs here as
    well as in the settings dialog because this constructor is reachable
    without that dialog - a hand-edited configuration file, a future caller,
    a test - and a refusal that only lives in the UI is not a transport
    guarantee.

    It applies `usable_base_url`, the SAME predicate the settings dialog and
    the on-disk loader use, rather than the narrower confidentiality rule it
    contains. The layer closest to the network must not be the most
    permissive one: embedded credentials, a query or a fragment are refused
    here too, so an address cannot become acceptable merely by arriving
    through a different door.
    """
    if not usable_base_url(base_url):
        raise ClientError(ERROR_INSECURE_ENDPOINT)


CAPABILITY_INSPECT = "knowledge-inspect-v1"


async def _sse_lines(response: httpx.Response) -> AsyncIterator[str]:
    # httpx.aiter_lines also splits on Unicode separators inside JSON strings.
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


_MAX_STALLED_RETRIES = 3
_MAX_RATE_WAIT = 60


async def _read_document(response, body, receive, ranges):
    lines = _sse_lines(response)
    try:
        return await _read_events(lines, body, receive, iter(ranges))
    finally:
        # Close while ``lines`` still holds the readers. Dropped first, they are
        # closed by the garbage collector where the loop has no hook for that
        # (qasync), and the connection stays open with its request still running.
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
                if remaining < 0:
                    raise ValueError
                if body.get("to", item["direction"]) != item["direction"]:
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
                    if (not gap or not gap[0] <= a <= lo <= hi <= b <= gap[1] or a == b
                            or source[gap[0]:lo].strip() or source[hi:b].strip()):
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
    # Only the immutable trust configuration is shared, never connections
    # or credentials. Concurrent first requests may use different event loops.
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
            # HTTPX requires a context even for a plaintext pool. Leave its
            # trust store empty and its verification requirements intact.
            try:
                context = (
                    ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT) if scheme == "http"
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

    ``base_url=None`` builds the client in an explicitly UNCONFIGURED state.
    It is a real state of this application, not a degenerate one: the owner's
    ``config.json`` disappeared across a reboot once, and every launch after
    that has to produce a window the owner can open Settings from. So the
    object is constructible, and every request path refuses with
    ``ERROR_NOT_CONFIGURED`` - a code of its own, whose message names
    Settings - instead of the client silently talking to a development
    address that had been standing in for "no setting".

    Nothing is relaxed to make that state constructible. An address that IS
    supplied goes through exactly the same `usable_base_url` check as before,
    the underlying httpx client is given no origin at all until one is
    configured, and `_request` refuses before it builds anything - so even if
    that refusal were removed, `_guard_request_target` would still refuse the
    empty origin below it.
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
        # The last capability list ``get_capabilities`` actually returned.
        # None means nothing has been asked yet.
        self._capabilities: frozenset[str] | None = None
        # What the served dictionary last said about itself: its generation
        # (the 64-hex content digest from GET /v1/dictionary) and whether it
        # is readable at all. Official collision answers are cached against
        # the generation, so a stale one must never be reported as current.
        # A managed Core's DIRECTORY revision name is a different thing and
        # stays in CoreManager; it never lands in this field.
        self._dictionary_revision: str | None = None
        self._dictionary_ready = True
        self._token_provider = token_provider
        self._timeout = timeout
        self._translate_timeout = translate_timeout if translate_timeout is not None else timeout
        self._client = httpx.AsyncClient(
            # No origin while unconfigured. Every request path refuses first,
            # and this is the second refusal underneath it: an empty origin
            # cannot pass `_guard_request_target`, so there is no arrangement
            # of this object that sends the device token anywhere.
            base_url=base_url if base_url is not None else "",
            timeout=timeout,
            transport=_test_transport if _test_transport is not None else DesktopTransport(),
            follow_redirects=False,
            # httpx trusts HTTP_PROXY by default, so a machine with a proxy
            # configured and no NO_PROXY entry for the configured host would
            # send every request - bearer credential included - to that proxy
            # instead of to the service. The address the owner configured is
            # the address this client talks to.
            trust_env=False,
        )

    @property
    def is_configured(self) -> bool:
        """Whether this client has a server address it may send requests to."""
        return self._configured

    @property
    def current_origin(self) -> str | None:
        """Normalized origin for credential scoping, or ``None`` while unconfigured."""
        if not self._configured:
            return None
        return credential_origin(str(self._client.base_url))

    @classmethod
    def from_config(cls, config: ClientConfig) -> "ApiClient":
        """Build a client for a stored configuration.

        An unconfigured configuration produces an unconfigured client, and
        that client refuses every request with ``ERROR_NOT_CONFIGURED``
        rather than sending one. It does NOT quietly acquire an address of
        its own: `ClientConfig.load` no longer has one to give it.
        """
        return cls(
            config.base_url,
            timeout=config.request_timeout_seconds,
            translate_timeout=config.translate_timeout_seconds,
        )

    def update_base_url(self, base_url: str | None) -> None:
        """Point the live client at a new address, or refuse and keep the old.

        Raises ClientError(ERROR_INSECURE_ENDPOINT) rather than switching to
        an address that is not protected in transit, and
        ClientError(ERROR_NOT_CONFIGURED) for no address at all. The previous
        address stays in effect either way, so a refusal leaves a working
        client rather than a half-configured one - and this is also how an
        unconfigured client becomes a configured one when the owner sets an
        address in Settings.

        The address is normalised the same way it was validated. They used to
        differ: the check strips before parsing, so `" https://host "` passed,
        and the RAW string then went to httpx - which reads a leading space as
        the start of a relative URL and silently produced a base address that
        was not the one approved.
        """
        base_url = _normalized(base_url)
        if base_url is None:
            raise ClientError(ERROR_NOT_CONFIGURED)
        _require_confidential_endpoint(base_url)
        self._client.base_url = httpx.URL(base_url)
        self._configured = True
        self._unsupported_core = False
        # Capabilities are per-server: forget the old server's list so a
        # switch back to an older server cannot inherit user-memory fields
        # it would reject until its own list is fetched again.
        self._capabilities = None
        # The dictionary generation and readiness belong to the old server too.
        self._dictionary_revision = None
        self._dictionary_ready = True

    def update_timeouts(self, timeout: float, translate_timeout: float) -> None:
        """Apply edited timeouts to the live client.

        Both are captured per call rather than held only on the underlying
        httpx client, so a value changed in Settings has to be pushed here or
        the saved configuration and the running client silently disagree until
        the next launch.
        """
        self._timeout = timeout
        self._translate_timeout = translate_timeout

    async def aclose(self) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        try:
            token = call_with_origin(self._token_provider, origin=self.current_origin)
        except CredentialStoreUnavailable:
            # Reported like any other unusable credential rather than escaping
            # into whichever view happens to be running, which would leave its
            # status line saying the work is still in progress.
            raise ClientError(ERROR_UNAUTHORIZED) from None
        if not token:
            raise ClientError(ERROR_UNAUTHORIZED)
        try:
            token.encode("ascii")
        except UnicodeEncodeError:
            # A pasted credential can carry a character that cannot go in a
            # header at all, and httpx would raise from inside whichever
            # coroutine happened to be running. The service refuses such a
            # secret at registration, so a stored one is a paste error: report
            # it as the credential being unusable, which is also the message
            # that tells the owner where to fix it.
            raise ClientError(ERROR_UNAUTHORIZED) from None
        return {"Authorization": f"{_BEARER_PREFIX}{token}"}

    def _guard_request_target(self, url: str) -> None:
        """Refuse to send this request anywhere but the configured origin.

        `httpx` resolves the request `url` against `base_url`, and an ABSOLUTE
        url overrides the base entirely - origin and all. Every caller in this
        client passes a fixed relative path, but the Bearer credential is
        attached unconditionally a line below, so an absolute (or otherwise
        origin-changing) url would put the token on the wire to another host,
        in the clear if it were plain http. The resolved target is therefore
        re-validated against the SAME policy the constructor used - the whole
        of `usable_base_url`, not the narrower confidentiality rule inside it -
        and required to be the origin the client was built for, BEFORE any
        header is attached.

        Embedded credentials are why the two must be the same policy. The guard
        used to apply only `endpoint_is_confidential`, and it read the origin
        back out of `netloc`, which httpx reports WITHOUT the userinfo. So
        `https://user:pw@same-host/v1/x` passed every check here - same scheme,
        same host, same port, an https origin - and then httpx turned that
        userinfo into a `Basic` credential and OVERWROTE the `Authorization`
        header a line below, silently replacing the device token with someone
        else's. The userinfo is now refused explicitly, on the target, where it
        is still visible; a query or fragment goes with it, because the
        constructor refuses those on an address too.
        """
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
        # Before the target is resolved, before a header is attached, before
        # anything reaches the network: a client with no configured address
        # has nowhere legitimate to send this, and saying so is the whole
        # point of the unconfigured state.
        if not self._configured:
            raise ClientError(ERROR_NOT_CONFIGURED)
        self._guard_request_target(url)
        if self._unsupported_core and url != "/v1/meta":
            await self._recheck_core_version()
        try:
            # Extra headers first, so they can never replace the credential.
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
            # A caller cancelled the in-flight task (e.g. the Cancel button).
            # Report it as a distinct, non-alarming state rather than a
            # generic transport failure.
            #
            # NOTE for future callers: the cancellation is CONSUMED here, not
            # re-raised. A task awaiting this method therefore completes with
            # a ClientError instead of being cancelled, so wrapping these
            # calls in asyncio.wait_for or gather(...) will not see normal
            # cancel semantics. That is deliberate - the UI needs a rendered
            # outcome - but it has to be known before it is relied on.
            raise ClientError(ERROR_CANCELLED) from None
        except httpx.TimeoutException as exc:
            raise ClientError(ERROR_TIMEOUT) from exc
        except httpx.TransportError as exc:
            # Includes connect-refused and every other network-level failure.
            raise ClientError(ERROR_OFFLINE) from exc
        except httpx.HTTPError as exc:
            # Everything else httpx can raise, notably a body this client
            # cannot decode because the service or something in front of it
            # produced a malformed compressed response. It is not a transport
            # failure and not a timeout; it is simply unusable.
            raise ClientError(ERROR_UNKNOWN) from exc
        if response.status_code >= 400:
            raise self._error_from_response(response)
        return response

    def _error_from_response(self, response: httpx.Response) -> ClientError:
        try:
            payload = response.json()
            error_obj = payload["error"]
            code = error_obj["code"]
            detail = error_obj.get("detail") if isinstance(error_obj, dict) else None
            request_id = payload.get("request_id")
        except (ValueError, KeyError, TypeError):
            return ClientError(
                self._code_for_status(response.status_code, ERROR_UNKNOWN),
                status_code=response.status_code,
            )
        if not isinstance(code, str):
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
        """The service reports its own deadline as 504 with code `internal`.

        The contract says so deliberately: the status is what distinguishes a
        server-side timeout from a genuine failure, and reusing `internal`
        keeps the code enumeration closed. Rendering "something went wrong on
        the server" for a timeout would misdescribe it to the one person who
        can act on it, so the status wins here.
        """
        if status_code == 504:
            return ERROR_TIMEOUT
        return code

    @staticmethod
    def _parsed(build, payload):
        """Build a result from a body that is only supposed to be ours.

        A 2xx from an unrelated local service - a proxy, another app on the
        port - parses as JSON or not at all, and either way it must arrive as
        the client's own error state rather than as a KeyError from inside a
        view's coroutine.
        """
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
                body["to"] = item["direction"]
                draft.request_id = item["request_id"]
                draft.direction = item["direction"]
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
        response = await self._request("POST", "/v1/knowledge/inspect", json={
            "surface": surface, "direction": direction, "context_excerpt": context_excerpt,
        })
        return self._json(response)

    async def query_knowledge(
        self,
        query: str,
        *,
        top_k: int = DEFAULT_TOP_K,
        categories: Sequence[str] | None = None,
    ) -> KnowledgeQueryResponse:
        """Read-only companion domain knowledge lookup (``POST /v1/knowledge/query``).

        Always sends ``mode="lexical"`` and refuses any hit claiming
        ``lock_eligible=True``.
        """
        request_model = KnowledgeQueryRequest.build(
            query, top_k=top_k, categories=categories
        )
        try:
            response = await self._request(
                "POST",
                "/v1/knowledge/query",
                json=request_model.to_json_dict(),
            )
        except ClientError as exc:
            if exc.status_code == 503 and exc.code == ERROR_UNKNOWN:
                raise ClientError(
                    ERROR_KNOWLEDGE_UNAVAILABLE,
                    request_id=exc.request_id,
                    status_code=503,
                ) from None
            raise
        return self._parsed(
            lambda payload: KnowledgeQueryResponse.from_json(
                payload, query=request_model.query, top_k=request_model.top_k
            ),
            self._json(response),
        )

    async def lookup_terms(self, query: str) -> TermsResult:
        response = await self._request("GET", "/v1/terms", params={"q": query})
        return self._parsed(TermsResult.from_json, self._json(response))

    async def lookup_localized_terms(
        self,
        query: str,
        source_lang: str,
        limit: int = LOCALIZED_TERM_LIMIT,
        match: LocalizedMatchMode = "exact",
    ) -> LocalizedTermsResult | LocalizedTermCandidatesResult:
        """Cross-language term lookup (``localized-terms-v1`` / candidates).

        ``source_lang`` is explicit - the script of the query never decides
        it - and must be one of ``zh``/``en``/``ja``/``ko``. The default
        ``match="exact"`` keeps the original request (no ``match`` query
        parameter) and the original closed five-key reply validation.
        ``match="candidates"`` opts into ``localized-terms-candidates-v1``:
        it sends ``match=candidates`` and requires ``match_kind`` on every
        row. A 503 from the endpoint means the mounted dictionary carries no
        usable localized data; it is reported as its own code rather than as
        an empty match list, which would read as "no such term".
        """
        if not is_localized_source_lang(source_lang):
            raise ValueError("source_lang must be one of zh, en, ja, ko")
        if not valid_localized_limit(limit):
            raise ValueError(f"limit must be between 1 and {LOCALIZED_TERM_LIMIT}")
        if not is_localized_match_mode(match):
            raise ValueError("match must be one of exact, candidates")
        cleaned = query.strip()
        params: dict[str, Any] = {
            "q": cleaned,
            "source_lang": source_lang,
            "limit": limit,
        }
        if match == "candidates":
            params["match"] = "candidates"
        try:
            response = await self._request(
                "GET",
                "/v1/terms/localized",
                params=params,
            )
        except ClientError as exc:
            if exc.status_code == 503:
                raise ClientError(
                    ERROR_LOCALIZED_TERMS_UNAVAILABLE,
                    request_id=exc.request_id,
                    status_code=503,
                ) from None
            raise
        if match == "candidates":
            return self._parsed(
                lambda payload: LocalizedTermCandidatesResult.from_json(
                    payload,
                    expected_query=cleaned,
                    expected_source_lang=source_lang,
                    limit=limit,
                ),
                self._json(response),
            )
        return self._parsed(
            lambda payload: LocalizedTermsResult.from_json(
                payload,
                expected_query=cleaned,
                expected_source_lang=source_lang,
                limit=limit,
            ),
            self._json(response),
        )

    async def review_pair(
        self, source: str, target: str, direction: str, *,
        alignments: list[dict[str, Any]] | None = None,
        resolutions: list[dict[str, Any]] | None = None,
        resolution_context: dict[str, str] | None = None,
        features: Any = (),
    ) -> ReviewReport:
        """One term check. ``resolutions`` and ``resolution_context`` go out
        only when there are resolutions: review-v2 rejects a null field, and
        non-empty resolutions need their context. ``features``: the session's
        recorded review features (``ambiguous-mention-v1`` when the server
        lists it), sent after ``dense-128,reason-v1``."""
        if resolutions and resolution_context is None:
            raise ValueError("resolutions need a resolution_context")
        body: dict[str, Any] = {
            "source": source, "target": target, "direction": direction,
            "review_version": "review-v2",
        }
        if alignments is not None:
            body["alignments"] = alignments
        if resolutions:
            body["resolutions"] = list(resolutions)
            body["resolution_context"] = resolution_context
        ambiguous = REVIEW_FEATURE_AMBIGUOUS_MENTION in tuple(features or ())
        extra_headers = {"X-WuwaTerm-Review-Features": review_feature_header(features)}
        response = await self._request(
            "POST", "/v1/reviews", json=body, matcher_basis=True, headers=extra_headers,
        )
        return self._parsed(
            lambda data: _review_report(data, source, target, ambiguous=ambiguous),
            self._json(response),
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
        # HTTP v1 spans multiple incompatible generations of Core.
        unsupported = core_version_too_old(meta.service_version)
        if response.request.url == self._client.base_url.join("v1/meta"):
            self._unsupported_core = unsupported
        if unsupported:
            raise ClientError(ERROR_UNSUPPORTED_CORE, request_id=meta.request_id)
        return meta

    async def get_dictionary(self) -> DictionaryIdentityResult | None:
        """The served dictionary's authoritative identity (``GET /v1/dictionary``).

        Needs the ``dictionary-identity-v1`` capability (ADR 0023). A server
        that predates the endpoint answers 404, which is reported as ``None`` -
        "this server has no identity to give" - rather than as a failure, so
        every caller keeps the older `/v1/meta` provenance path instead of
        reporting the service as broken. Every other failure (401, 429, a
        malformed body) is raised: an unusable credential is not a server
        without the endpoint, and pretending otherwise would silently downgrade
        provenance.

        The request is built by the same ``_request`` as every other call, so
        the bearer credential, the origin guard and the unconfigured-client
        refusal all apply unchanged: an unconfigured client still sends
        nothing.
        """
        try:
            response = await self._request("GET", "/v1/dictionary")
        except ClientError as exc:
            if exc.status_code == 404:
                return None
            raise
        identity = self._parsed(DictionaryIdentityResult.from_json, self._json(response))
        # One generation, one owner: every reader of the revision (official
        # collisions, the status view) sees what the server last said.
        self._dictionary_revision = identity.revision
        return identity

    async def get_capabilities(self) -> frozenset[str]:
        """Optional features of a supported Core server."""
        try:
            response = await self._request("GET", "/v1/capabilities")
        except ClientError as exc:
            if exc.status_code == 404:
                raise ClientError(ERROR_UNSUPPORTED_CORE, status_code=404) from exc
            raise
        capabilities = self._parsed(parse_capabilities, self._json(response))
        self._capabilities = capabilities
        return capabilities

    @property
    def capabilities(self) -> frozenset[str]:
        """The last capability list fetched; empty before the first.

        A server that lists none and one not asked yet are the same here:
        callers that need to tell them apart are looking at the wrong layer,
        because an unfetched list is not an answer.
        """
        return self._capabilities or frozenset()

    # -- Official collisions and dictionary state -------------------------

    @property
    def dictionary_revision(self) -> str | None:
        """The served dictionary's last known generation, or ``None``."""
        return self._dictionary_revision

    def set_dictionary_ready(self, ready: bool) -> None:
        """Record whether the served dictionary can answer requests now.

        A managed Core knows this from ``GET /v1/local/data/status`` without
        a request of its own. Readiness is separate from the generation: the
        revision is what the dictionary IS, readiness is whether it can be
        read at all right now.
        """
        self._dictionary_ready = bool(ready)

    def invalidate_dictionary_revision(self) -> None:
        """Forget the dictionary generation because a new one is served.

        The next ``GET /v1/dictionary`` is the only thing that may fill it
        again; callers must never substitute another identifier (a managed
        Core's directory revision name, a timestamp) for the content digest.
        """
        self._dictionary_revision = None

    def official_collision_source(
        self,
    ) -> official_collisions.OfficialCollisionSource:
        """Whether this client can check the full official dictionary.

        Decided by mode and capability: a server that does not advertise
        ``official-term-collisions-v1`` keeps the session-scoped index of the
        terms already seen in this document, exactly as before the endpoint
        existed. Advertising it is not the same as being ready - an unready
        dictionary reports ``ready=False`` so propagation is blocked instead
        of passing as collision-free.
        """
        if not self._dictionary_ready:
            # Known unready (a managed Core with no usable revision, or one
            # that just exited): there is nothing to check against, and "no
            # answer" must block propagation rather than pass as
            # collision-free with only this session's terms.
            return official_collisions.OfficialCollisionSource(
                scope="dictionary", ready=False, revision=self._dictionary_revision
            )
        if (
            official_collisions.CAPABILITY_OFFICIAL_TERM_COLLISIONS
            not in (self._capabilities or ())
        ):
            # An older server keeps the session index of the official terms
            # this document already saw - and ``ready`` is False because there
            # is no dictionary answer to schedule or wait for.
            return official_collisions.OfficialCollisionSource(
                scope="session", ready=False
            )
        return official_collisions.OfficialCollisionSource(
            scope="dictionary", ready=True, revision=self._dictionary_revision
        )

    async def _official_collision_revision(self) -> str | None:
        """The dictionary generation the just-finished batch can be cached under.

        Fetched after the batch on purpose: if the dictionary changed at any
        point before this answer, the returned generation differs from the
        one the batch was scheduled under and the caller discards the hits
        instead of mixing two dictionaries. When the server cannot name its
        dictionary (no capability, a 404, or a failed identity read) the
        answer is ``None`` rather than the last known generation: a failed
        read says nothing about which dictionary answered the batch, and an
        old name would cache new hits under the wrong one.
        """
        if CAPABILITY_DICTIONARY_IDENTITY not in (self._capabilities or ()):
            return self._dictionary_revision
        try:
            identity = await self.get_dictionary()
        except ClientError as exc:
            if exc.code == ERROR_CANCELLED:
                raise
            # The hits stand, but no generation can be claimed for them:
            # keeping the last known one would mix two dictionaries.
            self.invalidate_dictionary_revision()
            return None
        if identity is None:
            # The capability promised an identity and the endpoint gave
            # none; nothing verified survives, including the old digest.
            self.invalidate_dictionary_revision()
            return None
        return identity.revision

    async def lookup_official_collisions(
        self, queries: Sequence[tuple[str, str]]
    ) -> tuple[str | None, dict[tuple[str, str], dict[str, str]]]:
        """Exact official terms for a batch of sources (``official-term-collisions-v1``).

        ``queries`` carries ``(source, direction)`` with ``direction`` being the
        workbench's target language; the request direction is the language the
        sources are written in (see :mod:`official_collisions`). Returns the
        dictionary generation the hits belong to (``None`` when the server
        cannot name one) and the hits keyed by ``(source, direction)``.
        """
        batches = official_collisions.request_batches(
            official_collisions.normalize_queries(queries)
        )
        if not batches:
            return self._dictionary_revision, {}
        hits: dict[tuple[str, str], dict[str, str]] = {}
        for wire, target_direction, sources in batches:
            response = await self._request(
                "POST",
                "/v1/terms/official-collisions",
                json={"direction": wire, "sources": list(sources)},
            )
            hits.update(
                self._parsed(
                    lambda data: official_collisions.parse_response(
                        data,
                        wire=wire,
                        target_direction=target_direction,
                        requested=sources,
                    ),
                    self._json(response),
                )
            )
        return await self._official_collision_revision(), hits

    async def semantic_review(
        self, source: str, target: str, direction: str, *,
        explain_language: str = "zh",
        before: dict[str, str] | None = None,
        precedents: Any = (),
    ) -> SemanticReviewReport:
        content = encode_request(
            source, target, direction,
            explain_language=explain_language, before=before, precedents=precedents,
        )
        response = await self._request(
            "POST", "/v1/semantic-reviews",
            content=content,
            headers={"Content-Type": "application/json"},
            timeout=self._translate_timeout,
        )

        def accept(data: Any) -> SemanticReviewReport:
            if not valid_semantic_report(data, source, target):
                raise ValueError("review is not a supported semantic report")
            return data

        return self._parsed(accept, self._json(response))

    async def review_targets(
        self,
        direction: str,
        segments: Sequence[TargetedReviewSegment | Mapping[str, Any]],
        *,
        capabilities: Collection[str] | None = None,
    ) -> TargetedReviewResult | None:
        """Deterministic targeted segment selection (``POST /v1/reviews/targets``).

        Gated by ``targeted-review-v1`` in ``GET /v1/capabilities``: when
        ``capabilities`` is supplied without that name, or when an older server
        answers 404, returns ``None`` so callers fall back cleanly without error.
        """
        if capabilities is not None and CAPABILITY_TARGETED_REVIEW not in capabilities:
            return None
        body = build_targets_request(direction, segments)
        try:
            response = await self._request(
                "POST",
                "/v1/reviews/targets",
                content=encode_targeted(body),
                headers={"Content-Type": "application/json"},
            )
        except ClientError as exc:
            if exc.status_code == 404:
                return None
            raise
        return self._parsed(
            lambda data: TargetedReviewResult.from_json(data, request=body),
            self._json(response),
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
        """Deterministic candidate repair preview (``POST /v1/reviews/repair-preview``).

        Gated by ``targeted-repair-v1`` in ``GET /v1/capabilities``: when
        ``capabilities`` is supplied without that name, or when an older server
        answers 404, returns ``None`` so callers fall back cleanly without error.
        """
        if capabilities is not None and CAPABILITY_TARGETED_REPAIR not in capabilities:
            return None
        body, normalized_edit = build_repair_preview_request(
            source, target, direction, edit, segment_id=segment_id
        )
        try:
            response = await self._request(
                "POST",
                "/v1/reviews/repair-preview",
                content=encode_targeted(body),
                headers={"Content-Type": "application/json"},
            )
        except ClientError as exc:
            if exc.status_code == 404:
                return None
            raise
        return self._parsed(
            lambda data: TargetedRepairPreviewResult.from_json(
                data, target=target, edit=normalized_edit, segment_id=segment_id
            ),
            self._json(response),
        )
