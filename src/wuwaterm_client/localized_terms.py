"""Client side of Core's ``localized-terms-v1`` wire contract (Core ADR 0027).

Core ADR 0028 adds an opt-in ``match=candidates`` sibling
(``localized-terms-candidates-v1``) whose rows carry a required
``match_kind`` tier; the exact body and its closed key set stay unchanged.

Standard library only, so a pure test environment can run it and the view, the
HTTP client and the direct-mode adapter can share one statement of the
contract. It owns three things: the endpoint's constants, the closed-body
validation that refuses any reply that is not the contract's for the request
that was sent, and the projection of a reply into the immutable rows the views
render.

The endpoint is ``GET /v1/terms/localized?q=...&source_lang=...&limit=...``.
``source_lang`` is explicit and never inferred from the query's script: 今汐 is
a valid Chinese name and a valid Japanese one, so a heuristic would misread a
kanji-only query. ``ja``/``ko`` are ``null`` on a match the source does not
localize; the surface of the language that was queried is never null.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

CAPABILITY_LOCALIZED_TERMS = "localized-terms-v1"
CAPABILITY_LOCALIZED_TERMS_CANDIDATES = "localized-terms-candidates-v1"

# The four languages a query may be typed in, and the four surfaces a match
# carries. The order is the wire enum's order and the order the table shows.
LOCALIZED_SOURCE_LANGS: tuple[str, ...] = ("zh", "en", "ja", "ko")
LocalizedSourceLang = Literal["zh", "en", "ja", "ko"]

# Core's match mode (ADR 0028) and the tiers a candidate answer can carry,
# strongest first. ``exact`` is the default request and the unchanged body.
LOCALIZED_MATCH_MODES: tuple[str, ...] = ("exact", "candidates")
LocalizedMatchMode = Literal["exact", "candidates"]
LOCALIZED_MATCH_KINDS: tuple[str, ...] = ("exact", "prefix", "contains")
LocalizedMatchKind = Literal["exact", "prefix", "contains"]

# Core's ceiling for one lookup, shared with GET /v1/terms.
LOCALIZED_TERM_LIMIT = 5
# Core counts TERM_QUERY_MAX_LENGTH in Unicode scalars after stripping.
LOCALIZED_QUERY_MAX_SCALARS = 200
# A pasted value longer than this is refused before it is even counted.
LOCALIZED_QUERY_RAW_MAX_CHARS = 4096
# The OpenAPI schema bounds every surface field to a plain unbounded string;
# these ceilings only keep a hostile or unrelated body from being projected.
_MAX_SURFACE_SCALARS = 2000
_MAX_CATEGORY_SCALARS = 256
_MAX_REQUEST_ID_SCALARS = 256

_RESPONSE_KEYS = frozenset({"query", "source_lang", "matches", "request_id"})
_MATCH_KEYS = frozenset({"zh", "en", "ja", "ko", "category"})
_CANDIDATE_MATCH_KEYS = frozenset({"zh", "en", "ja", "ko", "category", "match_kind"})


@dataclass(frozen=True)
class LocalizedTermMatch:
    """One official term row with every surface the source localizes."""

    zh: str
    en: str
    ja: str | None
    ko: str | None
    category: str

    def surface(self, lang: str) -> str | None:
        """The surface for ``lang``, or ``None`` when it is not localized."""
        if lang not in LOCALIZED_SOURCE_LANGS:
            return None
        value = getattr(self, lang, None)
        return value if isinstance(value, str) and value else None


@dataclass(frozen=True)
class LocalizedTermsResult:
    """A validated ``LocalizedTermsResponseBody``."""

    query: str
    source_lang: LocalizedSourceLang
    matches: tuple[LocalizedTermMatch, ...]
    request_id: str

    @classmethod
    def from_json(
        cls,
        data: Any,
        *,
        expected_query: str | None = None,
        expected_source_lang: str | None = None,
        limit: int | None = None,
    ) -> "LocalizedTermsResult":
        """Validate one reply, optionally against what this client sent.

        Every key set is exact and every type is checked, so a 2xx from an
        unrelated local service cannot be projected into a table. When
        ``expected_query``/``expected_source_lang`` are given the reply must
        echo them: a server answering a different question is not this
        answer.
        """
        if not isinstance(data, Mapping) or frozenset(data) != _RESPONSE_KEYS:
            raise ValueError("localized terms body has the wrong keys")
        query = data["query"]
        if not valid_query(query):
            raise ValueError("localized terms query is not a bounded non-empty string")
        if query != query.strip():
            raise ValueError("localized terms query is not stripped")
        if expected_query is not None and query != expected_query:
            raise ValueError("localized terms query does not echo the request")
        source_lang = data["source_lang"]
        if not is_source_lang(source_lang):
            raise ValueError("localized terms source_lang is not zh/en/ja/ko")
        if expected_source_lang is not None and source_lang != expected_source_lang:
            raise ValueError("localized terms source_lang does not echo the request")
        matches = data["matches"]
        if not isinstance(matches, list):
            raise ValueError("localized terms matches is not a list")
        ceiling = limit if limit is not None and valid_limit(limit) else LOCALIZED_TERM_LIMIT
        if len(matches) > ceiling:
            raise ValueError("localized terms returned more matches than asked")
        projected = tuple(_match(match, source_lang) for match in matches)
        request_id = data["request_id"]
        if not _bounded_text(request_id, _MAX_REQUEST_ID_SCALARS):
            raise ValueError("localized terms request_id is not a bounded string")
        return cls(
            query=query,
            source_lang=source_lang,
            matches=projected,
            request_id=request_id,
        )


def _match(value: Any, source_lang: str) -> LocalizedTermMatch:
    if not isinstance(value, Mapping) or frozenset(value) != _MATCH_KEYS:
        raise ValueError("localized term match has the wrong keys")
    zh = value["zh"]
    en = value["en"]
    ja = value["ja"]
    ko = value["ko"]
    category = value["category"]
    if not _bounded_text(zh, _MAX_SURFACE_SCALARS):
        raise ValueError("localized term match has no usable zh surface")
    if not _bounded_text(en, _MAX_SURFACE_SCALARS):
        raise ValueError("localized term match has no usable en surface")
    for surface in (ja, ko):
        if surface is not None and not _bounded_text(surface, _MAX_SURFACE_SCALARS):
            raise ValueError("localized term match has an unusable ja/ko surface")
    if not _bounded_text(category, _MAX_CATEGORY_SCALARS):
        raise ValueError("localized term match has no usable category")
    match = LocalizedTermMatch(zh=zh, en=en, ja=ja, ko=ko, category=category)
    # The language that was asked for must actually be present: a null there
    # would render as "not localized" for the one surface the query matched.
    if match.surface(source_lang) is None:
        raise ValueError("localized term match does not carry the queried language")
    return match


@dataclass(frozen=True)
class LocalizedTermCandidateMatch(LocalizedTermMatch):
    """One candidate row plus the tier that produced it (Core ADR 0028)."""

    match_kind: LocalizedMatchKind


@dataclass(frozen=True)
class LocalizedTermCandidatesResult:
    """A validated ``LocalizedTermCandidatesResponseBody``.

    Separate from :class:`LocalizedTermsResult` on purpose: the exact body is
    closed at five match keys and must keep refusing any extra key, including
    ``match_kind``. The candidate body requires ``match_kind`` on every row.
    """

    query: str
    source_lang: LocalizedSourceLang
    matches: tuple[LocalizedTermCandidateMatch, ...]
    request_id: str

    @classmethod
    def from_json(
        cls,
        data: Any,
        *,
        expected_query: str | None = None,
        expected_source_lang: str | None = None,
        limit: int | None = None,
    ) -> "LocalizedTermCandidatesResult":
        if not isinstance(data, Mapping) or frozenset(data) != _RESPONSE_KEYS:
            raise ValueError("localized term candidates body has the wrong keys")
        query = data["query"]
        if not valid_query(query):
            raise ValueError("localized term candidates query is not a bounded non-empty string")
        if query != query.strip():
            raise ValueError("localized term candidates query is not stripped")
        if expected_query is not None and query != expected_query:
            raise ValueError("localized term candidates query does not echo the request")
        source_lang = data["source_lang"]
        if not is_source_lang(source_lang):
            raise ValueError("localized term candidates source_lang is not zh/en/ja/ko")
        if expected_source_lang is not None and source_lang != expected_source_lang:
            raise ValueError("localized term candidates source_lang does not echo the request")
        matches = data["matches"]
        if not isinstance(matches, list):
            raise ValueError("localized term candidates matches is not a list")
        ceiling = limit if limit is not None and valid_limit(limit) else LOCALIZED_TERM_LIMIT
        if len(matches) > ceiling:
            raise ValueError("localized term candidates returned more matches than asked")
        projected = tuple(_candidate_match(match, source_lang) for match in matches)
        request_id = data["request_id"]
        if not _bounded_text(request_id, _MAX_REQUEST_ID_SCALARS):
            raise ValueError("localized term candidates request_id is not a bounded string")
        return cls(
            query=query,
            source_lang=source_lang,
            matches=projected,
            request_id=request_id,
        )


def _candidate_match(value: Any, source_lang: str) -> LocalizedTermCandidateMatch:
    if not isinstance(value, Mapping) or frozenset(value) != _CANDIDATE_MATCH_KEYS:
        raise ValueError("localized term candidate match has the wrong keys")
    zh = value["zh"]
    en = value["en"]
    ja = value["ja"]
    ko = value["ko"]
    category = value["category"]
    if not _bounded_text(zh, _MAX_SURFACE_SCALARS):
        raise ValueError("localized term candidate match has no usable zh surface")
    if not _bounded_text(en, _MAX_SURFACE_SCALARS):
        raise ValueError("localized term candidate match has no usable en surface")
    for surface in (ja, ko):
        if surface is not None and not _bounded_text(surface, _MAX_SURFACE_SCALARS):
            raise ValueError("localized term candidate match has an unusable ja/ko surface")
    if not _bounded_text(category, _MAX_CATEGORY_SCALARS):
        raise ValueError("localized term candidate match has no usable category")
    match_kind = value["match_kind"]
    if not is_match_kind(match_kind):
        raise ValueError("localized term candidate match_kind is not exact/prefix/contains")
    match = LocalizedTermCandidateMatch(
        zh=zh, en=en, ja=ja, ko=ko, category=category, match_kind=match_kind
    )
    if match.surface(source_lang) is None:
        raise ValueError("localized term candidate match does not carry the queried language")
    return match


def filter_exact_localized_matches(
    matches: Any,
) -> tuple[LocalizedTermMatch, ...]:
    """Only exact matches may feed the official-term collision index.

    Legacy exact replies carry no ``match_kind`` at all and are exact by
    contract; candidate replies must say ``match_kind == "exact"``. Prefix and
    contains rows are lexical suggestions and are never exact official hits.
    """
    if not matches:
        return ()
    return tuple(
        match
        for match in matches
        if getattr(match, "match_kind", "exact") == "exact"
    )


def is_source_lang(value: Any) -> bool:
    return isinstance(value, str) and value in LOCALIZED_SOURCE_LANGS


def is_match_mode(value: Any) -> bool:
    return isinstance(value, str) and value in LOCALIZED_MATCH_MODES


def is_match_kind(value: Any) -> bool:
    return isinstance(value, str) and value in LOCALIZED_MATCH_KINDS


def valid_limit(value: Any) -> bool:
    return type(value) is int and 1 <= value <= LOCALIZED_TERM_LIMIT


def valid_query(value: Any) -> bool:
    """A query the endpoint accepts: non-empty, bounded, no lone surrogate."""
    if not isinstance(value, str):
        return False
    if not value.strip() or len(value) > LOCALIZED_QUERY_RAW_MAX_CHARS:
        return False
    if _has_isolated_surrogate(value):
        return False
    return len(value.strip()) <= LOCALIZED_QUERY_MAX_SCALARS


def _bounded_text(value: Any, maximum: int) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= maximum
        and not _has_isolated_surrogate(value)
        and not _has_control_char(value)
    )


def _has_isolated_surrogate(value: str) -> bool:
    return any("\ud800" <= char <= "\udfff" for char in value)


def _has_control_char(value: str) -> bool:
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)
