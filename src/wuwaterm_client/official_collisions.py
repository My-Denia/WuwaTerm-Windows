"""Client side of Core's ``official-term-collisions-v1`` wire contract.

The workbench checks a source surface against the *whole* official dictionary
before it propagates a personal term across a manuscript. Two clients serve
that check - the in-process adapter and the HTTP client - so the contract
lives here once, free of Qt and of any transport, and both import it.

``POST /v1/terms/official-collisions`` takes one direction and a bounded batch
of source surfaces::

    {"direction": "en_to_zh", "sources": ["Wuwa", ...]}
    {"direction": ..., "matches": [{"source", "zh", "en", "direction"}],
     "request_id": ...}

The direction names the language the *sources* are written in, while every
workbench direction names the *target* language (``en`` means "translate to
English", so the sources are Chinese). :func:`source_language` is that one
mapping, and :func:`wire_direction` composes it with Core's request enum:
``direction == "zh"`` (to Chinese, English sources) is ``en_to_zh``.

The reply is validated as a closed body: anything that is not exactly this
contract for the request that was sent is refused rather than projected, so an
unrelated local service answering on the same port cannot pass as Core.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

CAPABILITY_OFFICIAL_TERM_COLLISIONS = "official-term-collisions-v1"

OfficialCollisionDirection = Literal["en", "zh"]
OfficialCollisionScope = Literal["dictionary", "session"]

# Core bounds one request: the batch keeps a manuscript walk from turning into
# an unbounded sequence of database reads.
MAX_SOURCES_PER_REQUEST = 256

# Workbench direction (the target language) -> the language its sources are
# written in. The two directions are exact complements.
SOURCE_LANGUAGE_FOR_TARGET: Mapping[str, str] = {"en": "zh", "zh": "en"}
# Core's request enum names the source side: "<source>_to_<target>".
_WIRE_DIRECTION_FOR_SOURCE: Mapping[str, str] = {"en": "en_to_zh", "zh": "zh_to_en"}

_RESPONSE_KEYS = frozenset({"direction", "matches", "request_id"})
_MATCH_KEYS = frozenset({"source", "zh", "en", "direction"})
_MAX_REQUEST_ID_SCALARS = 256


@dataclass(frozen=True)
class OfficialCollisionSource:
    """What the attached client can answer about official collisions.

    ``scope`` is the whole decision: ``dictionary`` means the client can check
    the complete official dictionary, ``session`` means only the terms the
    current session already saw. It is decided from the client's mode and the
    capability the service advertised - never from whether some method happens
    to exist on the object.

    ``ready`` is the dictionary's own readiness. A dictionary-scoped source
    that is not ready must block automatic propagation: "no answer yet" is not
    "no collision". A session-scoped source is never ready - it has no
    dictionary answer to schedule - and callers keep using the session index
    they already collected. ``revision`` identifies the dictionary generation
    the cached answers belong to; a change discards them.
    """

    scope: OfficialCollisionScope
    ready: bool = True
    revision: str | None = None

    @property
    def uses_dictionary(self) -> bool:
        return self.scope == "dictionary"


def source_language(target_direction: object) -> str | None:
    """The language the sources of a workbench direction are written in."""
    if not isinstance(target_direction, str):
        return None
    return SOURCE_LANGUAGE_FOR_TARGET.get(target_direction)


def wire_direction(target_direction: object) -> str | None:
    """Core's ``direction`` value for a workbench (target) direction."""
    lang = source_language(target_direction)
    return _WIRE_DIRECTION_FOR_SOURCE.get(lang) if lang is not None else None


def normalize_queries(
    queries: Iterable[tuple[str, str]],
) -> tuple[tuple[str, str], ...]:
    """Stripped, de-duplicated ``(source, target direction)`` pairs, in order.

    Blank sources and directions outside ``en``/``zh`` are dropped instead of
    being sent: Core ignores them too, and a caller should not have to know.
    """
    seen: set[tuple[str, str]] = set()
    kept: list[tuple[str, str]] = []
    for raw_source, raw_direction in queries:
        source = str(raw_source or "").strip()
        direction = str(raw_direction or "")
        if not source or direction not in SOURCE_LANGUAGE_FOR_TARGET:
            continue
        key = (source, direction)
        if key in seen:
            continue
        seen.add(key)
        kept.append(key)
    return tuple(kept)


def request_batches(
    queries: Sequence[tuple[str, str]],
) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """Split normalized queries into Core requests.

    Returns ``(wire direction, target direction, sources)`` triples: one
    direction per request because Core's body carries exactly one, and at most
    :data:`MAX_SOURCES_PER_REQUEST` sources per request.
    """
    grouped: dict[str, list[str]] = {}
    for source, direction in queries:
        wire = wire_direction(direction)
        if wire is None:
            continue
        grouped.setdefault(direction, []).append(source)
    batches: list[tuple[str, str, tuple[str, ...]]] = []
    for direction in ("en", "zh"):
        sources = grouped.get(direction)
        if not sources:
            continue
        wire = wire_direction(direction)
        assert wire is not None
        for start in range(0, len(sources), MAX_SOURCES_PER_REQUEST):
            batches.append(
                (
                    wire,
                    direction,
                    tuple(sources[start : start + MAX_SOURCES_PER_REQUEST]),
                )
            )
    return tuple(batches)


def parse_response(
    payload: Any,
    *,
    wire: str,
    target_direction: str,
    requested: Sequence[str],
) -> dict[tuple[str, str], dict[str, str]]:
    """Validate one reply and project it onto ``(source, target direction)``.

    Raises ``ValueError`` when the body is not this contract's answer for this
    request: unknown or missing keys, a different direction, a match that was
    not asked for, or the same match twice. The caller turns that into its own
    error state; it must never be read as "no collision".
    """
    if not isinstance(payload, Mapping) or frozenset(payload) != _RESPONSE_KEYS:
        raise ValueError("official collisions body has the wrong keys")
    if payload["direction"] != wire:
        raise ValueError("official collisions body answers another direction")
    request_id = payload["request_id"]
    if (
        not isinstance(request_id, str)
        or len(request_id) > _MAX_REQUEST_ID_SCALARS
    ):
        raise ValueError("official collisions request_id is not a bounded string")
    matches = payload["matches"]
    if not isinstance(matches, list):
        raise ValueError("official collisions matches is not a list")
    source_lang = source_language(target_direction)
    if source_lang is None:
        raise ValueError("official collisions target direction is unknown")
    wanted = set(requested)
    hits: dict[tuple[str, str], dict[str, str]] = {}
    for match in matches:
        if not isinstance(match, Mapping) or frozenset(match) != _MATCH_KEYS:
            raise ValueError("official collisions match has the wrong keys")
        source, zh, en, matched_side = (
            match["source"],
            match["zh"],
            match["en"],
            match["direction"],
        )
        if not all(isinstance(value, str) for value in (source, zh, en, matched_side)):
            raise ValueError("official collisions match is not all strings")
        if matched_side != source_lang:
            raise ValueError("official collisions match is on another side")
        if source not in wanted:
            raise ValueError("official collisions match was not requested")
        key = (source, target_direction)
        if key in hits:
            raise ValueError("official collisions match is repeated")
        hits[key] = {
            "zh": zh,
            "en": en,
            "source": source,
            "direction": target_direction,
        }
    return hits
