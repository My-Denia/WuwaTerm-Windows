"""The local translation memory, format ``wuwaterm-tm-v1``.

A translation memory here is a store of CONFIRMED translations: pairs a person
accepted, or confirmed pairs imported from another machine. It exists so a
later pass over a changed manuscript can reuse what was already trusted instead
of asking for the same translation again.

Three things never happen, and this module is written so none of them can:

* A memory is never written into a ``.wuwaterm`` manuscript. Nothing here
  imports ``manuscript`` and nothing in ``manuscript`` imports this module.
* A memory never leaves the machine by itself. This module imports no HTTP,
  socket or API code; it reads and writes one local SQLite file and the files
  the person picks.
* A match never changes a translation, a review verdict or a dictionary
  result. It is a reference with a reason attached: a source that differs only
  in its numbers is never certified, and a match recorded under a different
  terms revision or game version says so.

Confirmed means confirmed. ``origin`` is an allow-list of two values -
``human_confirmed`` and ``imported_confirmed`` - and machine output, drafts and
anything else are refused by the database itself as well as by this module.

The store is SQLite so a changed manuscript does not rewrite the whole file for
every confirmed segment: an entry is one row and a lookup is an indexed read.
The journal is WAL and every commit is synchronous, so a crash part-way through
a write leaves the previous state rather than a half-written file. It lives
next to ``config.json`` in the per-user app data directory, in ``tm.sqlite3``,
and shares nothing with the device credential.

The same source text can hold several confirmed translations: one per distinct
target and one per distinct surrounding context (the hashes of the previous and
next segment). A new candidate never overwrites a different one; asking again
for the exact same candidate only records that it was used again.

An exported file carries those neighbour hashes, not the neighbours' text: a
lookup hashes the actual neighbour it is given, so the file stays portable
without copying a surrounding paragraph into it.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final, Literal

TM_FORMAT: Final = "wuwaterm-tm-v1"
TM_SCHEMA_VERSION: Final = 1
TM_FILE_NAME: Final = "tm.sqlite3"

TM_DIRECTION_VALUES: Final[tuple[str, ...]] = ("en", "zh")
TM_ORIGIN_HUMAN: Final = "human_confirmed"
TM_ORIGIN_IMPORTED: Final = "imported_confirmed"
# The only origins a memory accepts. A machine translation, a saved draft or a
# rejected candidate is not a memory and has no way in.
TM_ORIGIN_VALUES: Final[tuple[str, ...]] = (TM_ORIGIN_HUMAN, TM_ORIGIN_IMPORTED)

TM_MATCH_CONTEXT_EXACT: Final = "context_exact"
TM_MATCH_EXACT: Final = "exact"
TM_MATCH_NUMERIC_VARIANT: Final = "numeric_variant"
TM_MATCH_NORMALIZED_EXACT: Final = "normalized_exact"

TM_STATUS_CONTEXT_EXACT_FRESH: Final = "context_exact_fresh"
TM_STATUS_EXACT_FRESH: Final = "exact_fresh"
TM_STATUS_STALE_OR_NUMERIC_REFERENCE: Final = "stale_or_numeric_reference"
TM_STATUS_UNMATCHED: Final = "unmatched"

TM_FRESHNESS_VERIFIED: Final = "verified_fresh"
TM_FRESHNESS_STALE: Final = "known_stale"
TM_FRESHNESS_UNKNOWN: Final = "provenance_unknown"

TM_STALE_TERMS_REVISION: Final = "terms_revision_changed"
TM_STALE_GAME_VERSION: Final = "game_version_changed"
TM_STALE_NUMERIC: Final = "numeric_changed"
TM_STALE_PROVENANCE_UNKNOWN: Final = "provenance_unknown"

# A segment core is 1..2000 scalars in the manuscript contract; a memory stores
# the same text, so it uses the same bound rather than inventing a second one.
SOURCE_SCALARS: Final = (1, 2_000)
TARGET_SCALARS: Final = (1, 2_000)
NOTE_SCALARS: Final = (0, 160)
REVISION_SCALARS: Final = (1, 128)
MAX_TM_ENTRIES: Final = 10_000
MAX_TM_BYTES: Final = 8 * 1_048_576
MAX_LOOKUP_LIMIT: Final = 50
# Rows read per match kind before ranking; a numbered template can make every
# entry in the table a rank-3 candidate, and the useful answer is the most used
# and most recent handful, not ten thousand references.
MAX_LOOKUP_CANDIDATES: Final = 200
_MAX_USE_COUNT: Final = 2_147_483_647

TM_ERROR_CODES: Final[tuple[str, ...]] = (
    "tm_not_json",
    "tm_too_large",
    "tm_too_many_entries",
    "tm_duplicate_key",
    "tm_forbidden_key",
    "tm_nul",
    "tm_surrogate",
    "tm_non_finite",
    "tm_invalid_content",
    "tm_unconfirmed_origin",
    "tm_duplicate_entry",
    "tm_schema_mismatch",
    "tm_unreadable",
    "tm_unavailable",
    "tm_store_error",
)

TmDirection = Literal["en", "zh"]
TmOrigin = Literal["human_confirmed", "imported_confirmed"]


class TmError(ValueError):
    """A refused value, file or entry. ``detail`` names the location (for
    example ``entries[3].source_text``); it never carries file content."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


# -- timestamps ---------------------------------------------------------------

_TIMESTAMP = re.compile(
    r"(\d{4})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])T([01]\d|2[0-3]):([0-5]\d):([0-5]\d)(?:\.\d{1,9})?Z"
)


def _days_in(year: int, month: int) -> int:
    if month == 2:
        return 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28
    return 30 if month in (4, 6, 9, 11) else 31


def is_tm_timestamp(value: object) -> bool:
    """An RFC 3339 UTC instant: uppercase ``T`` and ``Z``, an optional fraction
    of one to nine digits, and a day that exists in its month."""
    if not isinstance(value, str):
        return False
    match = _TIMESTAMP.fullmatch(value)
    # ``\d`` would also accept non-ASCII digits; the stored form is ASCII only.
    if match is None or not value.isascii():
        return False
    return int(match.group(3)) <= _days_in(int(match.group(1)), int(match.group(2)))


def tm_now(now: datetime.datetime | None = None) -> str:
    """The current UTC instant to the second, the form every timestamp takes."""
    moment = now if now is not None else datetime.datetime.now(datetime.UTC)
    return moment.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- the local file -----------------------------------------------------------


def default_tm_path(base_dir: Path | None = None) -> Path:
    """``%APPDATA%/WuwaTerm/tm.sqlite3`` beside ``config.json``; never a place the credential lives."""
    if base_dir is None:
        # Imported here so the engine loads without the HTTP client the
        # configuration module pulls in.
        from .config import app_data_dir

        base_dir = app_data_dir()
    return base_dir / TM_FILE_NAME


# -- normalisation, hashing and the numeric mask ------------------------------


def source_hash(text: str) -> str:
    """The SHA-256 of the exact source text, as lowercase hexadecimal."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_source(text: str) -> str:
    """Line endings, tabs and runs of spaces collapsed to single spaces, without
    leading or trailing whitespace. This is the lookup key for rank 4."""
    return " ".join(text.split())


_NUMBERS = re.compile(r"[0-9]+")


def numeric_mask(text: str) -> str:
    """Every run of ASCII digits replaced by one marker, for comparing two
    sources that differ ONLY in their numbers."""
    return _NUMBERS.sub("\u0000", text)


# -- strict JSON reader -------------------------------------------------------

_FORBIDDEN_KEYS = frozenset({"__proto__", "constructor", "prototype"})


def _finite_float(literal: str) -> float:
    number = float(literal)
    if math.isinf(number) or math.isnan(number):
        raise TmError("tm_non_finite", "number out of range")
    return number


def _read_json(text: str) -> object:
    """RFC 8259 JSON with the refusals a memory file needs, each with its code.

    ``json.loads`` parses in one pass, so the refusal order between two
    independent faults is the library's; every fault on its own still gets its
    own code, which is what the export is checked against.
    """

    def pairs(items: Sequence[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in _FORBIDDEN_KEYS:
                raise TmError("tm_forbidden_key", key[:40])
            if "\u0000" in key:
                raise TmError("tm_nul", "key")
            if _has_lone_surrogate(key):
                raise TmError("tm_surrogate", "key")
            if key in result:
                raise TmError("tm_duplicate_key", key[:40])
            result[key] = value
        return result

    def constant(word: str) -> float:
        raise TmError("tm_non_finite", word)

    try:
        return json.loads(text, object_pairs_hook=pairs, parse_constant=constant, parse_float=_finite_float)
    except TmError:
        raise
    except json.JSONDecodeError as exc:
        raise TmError("tm_not_json", f"character {exc.pos} of {len(text)}") from None
    except RecursionError:
        raise TmError("tm_invalid_content", "nesting deeper than a translation memory") from None


# -- validation ---------------------------------------------------------------

_TOP_KEYS = ("format", "schema_version", "exported_at", "entries")
_ENTRY_KEYS = (
    "direction",
    "source_text",
    "target_text",
    "prev_source_hash",
    "next_source_hash",
    "origin",
    "terms_db_revision",
    "game_version",
    "note",
    "use_count",
    "created_at",
    "updated_at",
)
_HASH = re.compile(r"[0-9a-f]{64}")


def _invalid(path: str, why: str) -> TmError:
    return TmError("tm_invalid_content", f"{path}: {why}")


def _exact_keys(value: Mapping[str, object], keys: Sequence[str], path: str) -> None:
    for key in value:
        if key not in keys:
            raise _invalid(f"{path}.{key}", "unknown key")
    for key in keys:
        if key not in value:
            raise _invalid(f"{path}.{key}", "missing key")


def _has_lone_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def _bounded_string(value: object, path: str, bounds: tuple[int, int]) -> str:
    if not isinstance(value, str):
        raise _invalid(path, "expected a string")
    if "\u0000" in value:
        raise TmError("tm_nul", path)
    if _has_lone_surrogate(value):
        raise TmError("tm_surrogate", path)
    # Python counts Unicode scalars directly, as the rest of the client does.
    count = len(value)
    low, high = bounds
    if count < low or count > high:
        raise _invalid(path, f"expected {low}..{high} characters, got {count}")
    return value


def _optional_string(value: object, path: str, bounds: tuple[int, int]) -> str | None:
    return None if value is None else _bounded_string(value, path, bounds)


def normalize_provenance_value(value: object) -> str | None:
    """Normalize an optional provenance scalar (terms revision or game version).

    Returns ``None`` for non-strings, blank or ``"unavailable"`` values, values
    containing NUL or lone UTF-16 surrogates, or values exceeding
    ``REVISION_SCALARS[1]`` scalars so untrusted metadata never breaks a healthy TM.
    """
    if not isinstance(value, str):
        return None
    if "\u0000" in value or _has_lone_surrogate(value):
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() == "unavailable" or len(cleaned) > REVISION_SCALARS[1]:
        return None
    return cleaned


def _hash_or_none(value: object, path: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _HASH.fullmatch(value) is None:
        raise _invalid(path, "expected a lowercase SHA-256 digest or null")
    return value


def _direction(value: object, path: str) -> TmDirection:
    if not isinstance(value, str) or value not in TM_DIRECTION_VALUES:
        raise _invalid(path, 'expected "en" or "zh"')
    return value  # type: ignore[return-value]


def _origin(value: object, path: str) -> TmOrigin:
    if not isinstance(value, str) or value not in TM_ORIGIN_VALUES:
        raise TmError("tm_unconfirmed_origin", path)
    return value  # type: ignore[return-value]


def _instant(value: object, path: str) -> str:
    if not is_tm_timestamp(value):
        raise _invalid(path, "expected an RFC 3339 UTC timestamp")
    return value  # type: ignore[return-value]


def _use_count(value: object, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_USE_COUNT:
        raise _invalid(path, f"expected an integer in 0..{_MAX_USE_COUNT}")
    return value


@dataclass(frozen=True)
class TmJsonEntry:
    """One entry read from a ``wuwaterm-tm-v1`` file, already checked."""

    direction: TmDirection
    source_text: str
    target_text: str
    prev_source_hash: str | None
    next_source_hash: str | None
    origin: TmOrigin
    terms_db_revision: str | None
    game_version: str | None
    note: str
    use_count: int
    created_at: str
    updated_at: str


def _validated_json_entry(value: object, index: int) -> TmJsonEntry:
    path = f"entries[{index}]"
    if not isinstance(value, dict):
        raise _invalid(path, "expected an object")
    _exact_keys(value, _ENTRY_KEYS, path)
    source_text = _bounded_string(value["source_text"], f"{path}.source_text", SOURCE_SCALARS)
    target_text = _bounded_string(value["target_text"], f"{path}.target_text", TARGET_SCALARS)
    if not normalize_source(source_text) or not normalize_source(target_text):
        raise _invalid(path, "expected non-blank source and target text")
    return TmJsonEntry(
        direction=_direction(value["direction"], f"{path}.direction"),
        source_text=source_text,
        target_text=target_text,
        prev_source_hash=_hash_or_none(value["prev_source_hash"], f"{path}.prev_source_hash"),
        next_source_hash=_hash_or_none(value["next_source_hash"], f"{path}.next_source_hash"),
        origin=_origin(value["origin"], f"{path}.origin"),
        terms_db_revision=_optional_string(value["terms_db_revision"], f"{path}.terms_db_revision",
                                           REVISION_SCALARS),
        game_version=_optional_string(value["game_version"], f"{path}.game_version", REVISION_SCALARS),
        note=_bounded_string(value["note"], f"{path}.note", NOTE_SCALARS),
        use_count=_use_count(value["use_count"], f"{path}.use_count"),
        created_at=_instant(value["created_at"], f"{path}.created_at"),
        updated_at=_instant(value["updated_at"], f"{path}.updated_at"),
    )


def validate_tm_export(value: object) -> tuple[str, list[TmJsonEntry]]:
    """Checks a whole exported file and returns its ``exported_at`` and entries;
    anything else raises ``TmError``."""
    if not isinstance(value, dict):
        raise _invalid("$", "expected an object")
    _exact_keys(value, _TOP_KEYS, "$")
    if value["format"] != TM_FORMAT or not isinstance(value["format"], str):
        raise _invalid("$.format", f'expected "{TM_FORMAT}"')
    version = value["schema_version"]
    if isinstance(version, bool) or not isinstance(version, (int, float)) or version != TM_SCHEMA_VERSION:
        raise _invalid("$.schema_version", f"expected {TM_SCHEMA_VERSION}")
    exported_at = _instant(value["exported_at"], "$.exported_at")
    entries = value["entries"]
    if not isinstance(entries, list):
        raise _invalid("$.entries", "expected an array")
    if len(entries) > MAX_TM_ENTRIES:
        raise TmError("tm_too_many_entries", f"{len(entries)} entries")
    seen: set[tuple[str, str, str, str, str]] = set()
    clean: list[TmJsonEntry] = []
    for index, item in enumerate(entries):
        entry = _validated_json_entry(item, index)
        identity = (
            entry.direction,
            source_hash(entry.source_text),
            entry.prev_source_hash or "",
            entry.next_source_hash or "",
            entry.target_text,
        )
        if identity in seen:
            raise _invalid(f"entries[{index}]", "duplicate candidate")
        seen.add(identity)
        clean.append(entry)
    return exported_at, clean


def parse_tm_json_bytes(data: bytes) -> list[TmJsonEntry]:
    """Reads an exported memory from the file's exact bytes. The 8 MiB limit
    applies to these bytes, before anything is decoded."""
    if len(data) > MAX_TM_BYTES:
        raise TmError("tm_too_large", f"{len(data)} bytes")
    try:
        # A byte order mark stays as U+FEFF and ``json.loads`` refuses it: the format is plain UTF-8.
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise TmError("tm_not_json", "not valid UTF-8") from None
    if "\u0000" in text:
        raise TmError("tm_nul", "NUL byte")
    _, entries = validate_tm_export(_read_json(text))
    return entries


def read_tm_file_bytes(path: Path) -> bytes:
    """The file's bytes, at most one byte past the limit, so an oversized file
    is refused by ``parse_tm_json_bytes`` without being loaded whole."""
    with Path(path).open("rb") as handle:
        return handle.read(MAX_TM_BYTES + 1)


def write_tm_file_atomically(path: Path, data: bytes) -> None:
    """Writes ``data`` through a temporary file in the same directory, flushed
    and fsynced before one ``os.replace``; a failure leaves the previous file."""
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        try:
            handle = os.fdopen(descriptor, "wb")
        except BaseException:
            os.close(descriptor)
            raise
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def serialize_tm_export(exported_at: str, entries: Iterable[TmJsonEntry]) -> bytes:
    """The canonical file: key order as in ``_ENTRY_KEYS``, two-space indent, LF,
    one trailing newline, UTF-8 without a byte order mark."""
    clean = list(entries)
    if len(clean) > MAX_TM_ENTRIES:
        raise TmError("tm_too_many_entries", f"{len(clean)} entries")
    text = (
        json.dumps(
            {
                "format": TM_FORMAT,
                "schema_version": TM_SCHEMA_VERSION,
                "exported_at": exported_at,
                "entries": [
                    {
                        "direction": entry.direction,
                        "source_text": entry.source_text,
                        "target_text": entry.target_text,
                        "prev_source_hash": entry.prev_source_hash,
                        "next_source_hash": entry.next_source_hash,
                        "origin": entry.origin,
                        "terms_db_revision": entry.terms_db_revision,
                        "game_version": entry.game_version,
                        "note": entry.note,
                        "use_count": entry.use_count,
                        "created_at": entry.created_at,
                        "updated_at": entry.updated_at,
                    }
                    for entry in clean
                ],
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )
    data = text.encode("utf-8")
    if len(data) > MAX_TM_BYTES:
        raise TmError("tm_too_large", f"{len(data)} bytes")
    return data


# -- the records a lookup returns ---------------------------------------------


@dataclass(frozen=True)
class TmEntry:
    id: int
    direction: TmDirection
    source_text: str
    source_norm: str
    source_masked: str
    source_hash: str
    target_text: str
    prev_source_hash: str | None
    next_source_hash: str | None
    origin: TmOrigin
    terms_db_revision: str | None
    game_version: str | None
    note: str
    use_count: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class TmMatch:
    entry: TmEntry
    match_kind: str
    stale_reasons: tuple[str, ...]
    numeric_changed: bool
    needs_recheck: bool
    freshness: str = TM_FRESHNESS_VERIFIED


@dataclass(frozen=True)
class TmSegmentClassification:
    index: int
    source: str
    status: str
    match: TmMatch | None

@dataclass(frozen=True)
class TmQuery:
    """One validated lookup: its keys, its context and how many matches it wants.

    ``lookup_segment`` makes one; a manuscript pass makes one per segment and
    answers them together, with the same four indexed reads per segment on one
    connection instead of one connection per segment.
    """

    direction: TmDirection
    source_hash: str
    source_norm: str
    source_masked: str
    prev_hash: str | None
    next_hash: str | None
    prev_unhashable: bool
    next_unhashable: bool
    terms: str | None
    game: str | None
    limit: int

    @property
    def needs_context(self) -> bool:
        """Whether rank 1 can be asked for: a neighbour to compare, on a side
        that could be hashed."""
        return (self.prev_hash is not None or self.next_hash is not None) \
            and not (self.prev_unhashable or self.next_unhashable)

    @property
    def row_limit(self) -> int:
        """Rows one read may return for this query: more than the answer needs,
        so the most-used, most-recent candidates survive a source with many."""
        return min(MAX_LOOKUP_CANDIDATES, self.limit * 8 + 8)


_RANK = {
    TM_MATCH_CONTEXT_EXACT: 0,
    TM_MATCH_EXACT: 1,
    TM_MATCH_NUMERIC_VARIANT: 2,
    TM_MATCH_NORMALIZED_EXACT: 3,
}

# Bounded read-only few-shot references for user-memory-context-v1: at most
# three confirmed pairs, each side inside Core's 400-scalar wire cap and the
# whole list inside 1200 scalars. These bounds belong to the wire shape, not
# to the memory itself, whose entries may be longer.
TM_FEW_SHOT_MAX_REFERENCES: Final = 3
TM_FEW_SHOT_MAX_SIDE_SCALARS: Final = 400
TM_FEW_SHOT_MAX_SCALARS: Final = 1200
TM_FEW_SHOT_MIN_JACCARD: Final = 0.35
TM_FEW_SHOT_NORMALIZED: Final = "normalized"
TM_FEW_SHOT_MASKED: Final = "masked"
TM_FEW_SHOT_SIMILAR: Final = "similar"

_SCHEMA_TABLE = """
CREATE TABLE IF NOT EXISTS tm_schema (
  key TEXT PRIMARY KEY NOT NULL,
  value TEXT NOT NULL
)
"""
_ENTRIES_TABLE = """
CREATE TABLE IF NOT EXISTS tm_entries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  direction TEXT NOT NULL CHECK (direction IN ('en', 'zh')),
  source_text TEXT NOT NULL,
  source_norm TEXT NOT NULL,
  source_masked TEXT NOT NULL,
  source_hash TEXT NOT NULL,
  target_text TEXT NOT NULL,
  prev_source_hash TEXT,
  next_source_hash TEXT,
  origin TEXT NOT NULL CHECK (origin IN ('human_confirmed', 'imported_confirmed')),
  terms_db_revision TEXT,
  game_version TEXT,
  note TEXT NOT NULL DEFAULT '',
  use_count INTEGER NOT NULL DEFAULT 1 CHECK (use_count >= 0),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
)
"""
# SQLite compares NULLs as distinct in a UNIQUE index, so two context-free
# candidates would not collide. The empty string stands in for "no context".
_CANDIDATE_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS tm_entries_candidate ON tm_entries (
  direction,
  source_hash,
  COALESCE(prev_source_hash, ''),
  COALESCE(next_source_hash, ''),
  target_text
)
"""
_NORM_INDEX = "CREATE INDEX IF NOT EXISTS tm_entries_norm ON tm_entries (direction, source_norm)"
# Rank 3 compares sources with their numbers masked; the mask is derived from
# ``source_text``, never exported, and indexed so a lookup is not a table scan.
_MASK_INDEX = "CREATE INDEX IF NOT EXISTS tm_entries_masked ON tm_entries (direction, source_masked)"


def _entry_from_row(row: sqlite3.Row) -> TmEntry:
    return TmEntry(
        id=int(row["id"]),
        direction=row["direction"],
        source_text=row["source_text"],
        source_norm=row["source_norm"],
        source_masked=row["source_masked"],
        source_hash=row["source_hash"],
        target_text=row["target_text"],
        prev_source_hash=row["prev_source_hash"],
        next_source_hash=row["next_source_hash"],
        origin=row["origin"],
        terms_db_revision=row["terms_db_revision"],
        game_version=row["game_version"],
        note=row["note"],
        use_count=int(row["use_count"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _draft(
    source_text: str,
    target_text: str,
    direction: str,
    prev_source: str | None,
    next_source: str | None,
    origin: str,
    terms_db_revision: str | None,
    game_version: str | None,
    note: str,
) -> dict[str, Any]:
    """The checked column values for one entry, with derived keys computed."""
    source = _bounded_string(source_text, "source_text", SOURCE_SCALARS)
    target = _bounded_string(target_text, "target_text", TARGET_SCALARS)
    if not normalize_source(source):
        raise _invalid("source_text", "expected non-blank text")
    if not normalize_source(target):
        raise _invalid("target_text", "expected non-blank text")
    return {
        "direction": _direction(direction, "direction"),
        "source_text": source,
        "source_norm": normalize_source(source),
        "source_masked": numeric_mask(source),
        "source_hash": source_hash(source),
        "target_text": target,
        "prev_source_hash": _context_hash(prev_source, "prev_source"),
        "next_source_hash": _context_hash(next_source, "next_source"),
        "origin": _origin(origin, "origin"),
        "terms_db_revision": _optional_string(terms_db_revision, "terms_db_revision", REVISION_SCALARS),
        "game_version": _optional_string(game_version, "game_version", REVISION_SCALARS),
        "note": _bounded_string(note, "note", NOTE_SCALARS),
    }


def _char_grams(text: str) -> set[str]:
    """Character 2-/3-grams of the normalized, case-folded text."""
    folded = normalize_source(text).casefold()
    if len(folded) < 2:
        return {folded} if folded else set()
    grams = {folded[index : index + 2] for index in range(len(folded) - 1)}
    grams.update(folded[index : index + 3] for index in range(len(folded) - 2))
    return grams


def _context_hash(value: str | None, path: str) -> str | None:
    if value is None:
        return None
    text = _bounded_string(value, path, (0, SOURCE_SCALARS[1]))
    # An empty neighbour is no context, not the hash of an empty segment.
    return None if not text.strip() else source_hash(text)


class _Unspecified:
    """An argument the caller did not pass, as distinct from an explicit None."""

    __slots__ = ()


_UNSPECIFIED: Final = _Unspecified()


class TranslationMemory:
    """Confirmed translations in one local SQLite file.

    Every mutation is one transaction; a refused value or a failed write leaves
    the previous state. Reads open a short-lived connection each time, so the
    file can be copied or reopened while the application runs.
    """

    def __init__(self, path: Path | None = None, *, clock: Callable[[], str] = tm_now) -> None:
        self.path = Path(path) if path is not None else default_tm_path()
        self._clock = clock
        # (cache key, (eligible, grams, gram index)) for select_tm_few_shot_references.
        # Keyed by this instance's write version plus the main/-wal file stats,
        # so a write through this instance or through another connection
        # (WAL sidecar included) invalidates instead of serving stale pairs.
        self._few_shot_cache: Any = None
        self._few_shot_version = 0
        # A refused or unreadable file is kept as it is: ``error`` says why and
        # every read is empty until the person replaces the file or clears it.
        self.error: TmError | OSError | None = None
        if self.path.exists():
            try:
                if not self._verify_existing():
                    # An empty file (a crash before the first write) has no
                    # schema yet; create it now rather than fail every query.
                    connection = self._write_connection()
                    connection.close()
            except (TmError, OSError) as exc:
                self.error = exc

    @property
    def usable(self) -> bool:
        return self.error is None

    def _require_usable(self) -> None:
        if self.error is not None:
            raise self.error

    # -- connections -------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
        except sqlite3.Error:
            connection.close()
            raise
        return connection

    def _verify_existing(self) -> bool:
        """Refuses a file that is not this format instead of writing into it.

        Returns False for an empty file, which has no schema to verify yet.
        """
        try:
            connection = self._connect()
        except sqlite3.Error as exc:
            raise TmError("tm_unreadable", type(exc).__name__) from None
        try:
            names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if not names:
                return False
            if "tm_schema" not in names or "tm_entries" not in names:
                raise TmError("tm_schema_mismatch", "not a translation memory")
            meta = {row[0]: row[1] for row in connection.execute("SELECT key, value FROM tm_schema")}
            if meta.get("format") != TM_FORMAT:
                raise TmError("tm_schema_mismatch", "format")
            if meta.get("schema_version") != str(TM_SCHEMA_VERSION):
                raise TmError("tm_schema_mismatch", f"schema version {meta.get('schema_version')!r}")
            return True
        except sqlite3.Error as exc:
            raise TmError("tm_unreadable", type(exc).__name__) from None
        finally:
            connection.close()

    def _write_connection(self) -> sqlite3.Connection:
        # Every write path goes through here: retire derived read indexes now,
        # before the write lands, so no later read can serve pre-write pairs
        # (the WAL sidecar stat in the key covers other connections).
        self._few_shot_cache = None
        self._legacy_split_cache = None
        self._few_shot_version = getattr(self, "_few_shot_version", 0) + 1
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = self._connect()
        try:
            mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise TmError("tm_unavailable", "the file system does not support WAL")
            connection.execute("PRAGMA synchronous = FULL")
            self._ensure_schema(connection)
        except sqlite3.Error as exc:
            connection.close()
            raise TmError("tm_store_error", type(exc).__name__) from None
        except BaseException:
            connection.close()
            raise
        return connection

    def _ensure_schema(self, connection: sqlite3.Connection) -> None:
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if names:
            if "tm_schema" not in names or "tm_entries" not in names:
                raise TmError("tm_schema_mismatch", "not a translation memory")
            meta = {row[0]: row[1] for row in connection.execute("SELECT key, value FROM tm_schema")}
            if meta.get("format") != TM_FORMAT:
                raise TmError("tm_schema_mismatch", "format")
            if meta.get("schema_version") != str(TM_SCHEMA_VERSION):
                raise TmError("tm_schema_mismatch", f"schema version {meta.get('schema_version')!r}")
            with connection:
                connection.execute(_CANDIDATE_INDEX)
                connection.execute(_NORM_INDEX)
                connection.execute(_MASK_INDEX)
            return
        with connection:
            connection.execute(_SCHEMA_TABLE)
            connection.execute(_ENTRIES_TABLE)
            connection.execute(_CANDIDATE_INDEX)
            connection.execute(_NORM_INDEX)
            connection.execute(_MASK_INDEX)
            connection.execute("INSERT INTO tm_schema (key, value) VALUES (?, ?)", ("format", TM_FORMAT))
            connection.execute("INSERT INTO tm_schema (key, value) VALUES (?, ?)",
                               ("schema_version", str(TM_SCHEMA_VERSION)))

    # -- reading -----------------------------------------------------------

    @contextlib.contextmanager
    def _read_connection(self) -> Iterator[sqlite3.Connection | None]:
        """One read connection for a whole pass; ``None`` when there is nothing
        to read (a refused file, or no file yet)."""
        if self.error is not None or not self.path.exists():
            yield None
            return
        try:
            connection = self._connect()
        except sqlite3.Error as exc:
            raise TmError("tm_unreadable", type(exc).__name__) from None
        try:
            yield connection
        except sqlite3.Error as exc:
            raise TmError("tm_store_error", type(exc).__name__) from None
        finally:
            connection.close()

    def _rows(self, sql: str, parameters: Sequence[object] = ()) -> list[sqlite3.Row]:
        with self._read_connection() as opened:
            return [] if opened is None else opened.execute(sql, parameters).fetchall()

    def __len__(self) -> int:
        rows = self._rows("SELECT COUNT(*) FROM tm_entries")
        return int(rows[0][0]) if rows else 0

    def entry(self, entry_id: int) -> TmEntry | None:
        rows = self._rows("SELECT * FROM tm_entries WHERE id = ?", (int(entry_id),))
        return _entry_from_row(rows[0]) if rows else None

    def sources_for_target(self, target: str, direction: str) -> list[str]:
        """Reverse lookup for a selected translation, without loading the whole memory."""
        rows = self._rows(
            "SELECT source_text FROM tm_entries WHERE direction = ? AND target_text = ? "
            "ORDER BY updated_at DESC, id DESC LIMIT 5",
            (direction, target),
        )
        return [row[0] for row in rows]

    def entries(
        self,
        *,
        query: str | None = None,
        direction: str | None = None,
        limit: int | None = None,
    ) -> list[TmEntry]:
        """Entries for the manager, newest first, filtered by text and direction.

        ``query`` is a case-insensitive substring of the source or the target,
        compared in Python because SQLite's ``lower()`` only folds ASCII.
        """
        if direction is not None:
            _direction(direction, "direction")
        needle = None
        if query is not None:
            text = _bounded_string(query, "query", (0, 400))
            needle = text.strip().casefold() or None
        if limit is not None:
            _bounded_limit(limit)
        sql = "SELECT * FROM tm_entries"
        parameters: tuple[object, ...] = ()
        if direction is not None:
            sql += " WHERE direction = ?"
            parameters = (direction,)
        sql += " ORDER BY updated_at DESC, id DESC"
        found = []
        for row in self._rows(sql, parameters):
            entry = _entry_from_row(row)
            if needle is not None and needle not in entry.source_text.casefold() \
                    and needle not in entry.target_text.casefold():
                continue
            found.append(entry)
        return found if limit is None else found[:limit]

    # -- writing -----------------------------------------------------------

    def _stored(self, connection: sqlite3.Connection, entry_id: int) -> TmEntry:
        row = connection.execute("SELECT * FROM tm_entries WHERE id = ?", (entry_id,)).fetchone()
        if row is None:  # pragma: no cover - the id came from this transaction
            raise KeyError(entry_id)
        return _entry_from_row(row)

    def add(
        self,
        source_text: str,
        target_text: str,
        direction: str,
        *,
        prev_source: str | None = None,
        next_source: str | None = None,
        origin: str = TM_ORIGIN_HUMAN,
        terms_db_revision: str | None = None,
        game_version: str | None = None,
        note: str = "",
    ) -> TmEntry:
        """Records one confirmed candidate, or counts a repeat use of it.

        A different target for the same source, or the same target under a
        different surrounding context, is a separate candidate and is kept.
        """
        values = _draft(source_text, target_text, direction, prev_source, next_source, origin,
                        terms_db_revision, game_version, note)
        self._require_usable()
        now = self._clock()
        connection = self._write_connection()
        try:
            with _sqlite_guard(), connection:
                row = connection.execute(
                    "SELECT * FROM tm_entries WHERE direction = ? AND source_hash = ?"
                    " AND COALESCE(prev_source_hash, '') = ? AND COALESCE(next_source_hash, '') = ?"
                    " AND target_text = ?",
                    (values["direction"], values["source_hash"], values["prev_source_hash"] or "",
                     values["next_source_hash"] or "", values["target_text"]),
                ).fetchone()
                if row is not None:
                    # A repeat use refreshes what the caller knows and keeps what
                    # it does not: an omitted revision, note or human origin is
                    # not erased by a pass that did not have them.
                    existing = _entry_from_row(row)
                    connection.execute(
                        "UPDATE tm_entries SET origin = ?, terms_db_revision = ?, game_version = ?,"
                        " note = ?, use_count = use_count + 1, updated_at = ? WHERE id = ?",
                        (
                            TM_ORIGIN_HUMAN if TM_ORIGIN_HUMAN in (existing.origin, values["origin"])
                            else TM_ORIGIN_IMPORTED,
                            values["terms_db_revision"] if values["terms_db_revision"] is not None
                            else existing.terms_db_revision,
                            values["game_version"] if values["game_version"] is not None
                            else existing.game_version,
                            values["note"] or existing.note,
                            now,
                            existing.id,
                        ),
                    )
                    entry_id = existing.id
                else:
                    count = int(connection.execute("SELECT COUNT(*) FROM tm_entries").fetchone()[0])
                    if count >= MAX_TM_ENTRIES:
                        raise TmError("tm_too_many_entries", f"{count} entries")
                    cursor = connection.execute(
                        "INSERT INTO tm_entries (direction, source_text, source_norm, source_masked, source_hash,"
                        " target_text, prev_source_hash, next_source_hash, origin, terms_db_revision, game_version,"
                        " note, use_count, created_at, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                        (values["direction"], values["source_text"], values["source_norm"], values["source_masked"],
                         values["source_hash"], values["target_text"], values["prev_source_hash"],
                         values["next_source_hash"], values["origin"], values["terms_db_revision"],
                         values["game_version"], values["note"], now, now),
                    )
                    entry_id = int(cursor.lastrowid or 0)
                stored = self._stored(connection, entry_id)
            return stored
        finally:
            connection.close()

    def update(
        self,
        entry_id: int,
        source_text: str,
        target_text: str,
        direction: str,
        *,
        prev_source: str | None | _Unspecified = _UNSPECIFIED,
        next_source: str | None | _Unspecified = _UNSPECIFIED,
        origin: str = TM_ORIGIN_HUMAN,
        terms_db_revision: str | None = None,
        game_version: str | None = None,
        note: str = "",
    ) -> TmEntry:
        """Rewrites an entry's text and provenance, keeping its use count, its
        creation time and, unless the caller passes them, its context hashes.

        ``prev_source`` and ``next_source`` are the surrounding source texts; an
        explicit ``None`` clears that side of the context, while omitting the
        argument keeps what the entry already had. Editing one candidate into
        another that exists is refused.
        """
        keep_prev = isinstance(prev_source, _Unspecified)
        keep_next = isinstance(next_source, _Unspecified)
        values = _draft(source_text, target_text, direction,
                        None if keep_prev else prev_source,
                        None if keep_next else next_source,
                        origin, terms_db_revision, game_version, note)
        self._require_usable()
        entry_id = int(entry_id)
        connection = self._write_connection()
        try:
            with _sqlite_guard(), connection:
                row = connection.execute("SELECT * FROM tm_entries WHERE id = ?", (entry_id,)).fetchone()
                if row is None:
                    raise KeyError(entry_id)
                existing = _entry_from_row(row)
                if keep_prev:
                    values["prev_source_hash"] = existing.prev_source_hash
                if keep_next:
                    values["next_source_hash"] = existing.next_source_hash
                clash = connection.execute(
                    "SELECT id FROM tm_entries WHERE direction = ? AND source_hash = ?"
                    " AND COALESCE(prev_source_hash, '') = ? AND COALESCE(next_source_hash, '') = ?"
                    " AND target_text = ? AND id <> ?",
                    (values["direction"], values["source_hash"], values["prev_source_hash"] or "",
                     values["next_source_hash"] or "", values["target_text"], entry_id),
                ).fetchone()
                if clash is not None:
                    raise TmError("tm_duplicate_entry", f"entries[{entry_id}]")
                connection.execute(
                    "UPDATE tm_entries SET direction = ?, source_text = ?, source_norm = ?, source_masked = ?,"
                    " source_hash = ?, target_text = ?, prev_source_hash = ?, next_source_hash = ?, origin = ?,"
                    " terms_db_revision = ?, game_version = ?, note = ?, updated_at = ? WHERE id = ?",
                    (values["direction"], values["source_text"], values["source_norm"], values["source_masked"],
                     values["source_hash"], values["target_text"], values["prev_source_hash"],
                     values["next_source_hash"], values["origin"], values["terms_db_revision"],
                     values["game_version"], values["note"], self._clock(), entry_id),
                )
                stored = self._stored(connection, entry_id)
            return stored
        finally:
            connection.close()

    def remove(self, entry_id: int) -> None:
        self._require_usable()
        entry_id = int(entry_id)
        connection = self._write_connection()
        try:
            with _sqlite_guard(), connection:
                cursor = connection.execute("DELETE FROM tm_entries WHERE id = ?", (entry_id,))
                if cursor.rowcount == 0:
                    raise KeyError(entry_id)
        finally:
            connection.close()

    def clear(self) -> int:
        """Deletes every entry and returns how many were deleted."""
        self._require_usable()
        connection = self._write_connection()
        try:
            with _sqlite_guard(), connection:
                count = int(connection.execute("SELECT COUNT(*) FROM tm_entries").fetchone()[0])
                connection.execute("DELETE FROM tm_entries")
            return count
        finally:
            connection.close()

    # -- lookup ------------------------------------------------------------

    def lookup_segment(
        self,
        source: str,
        direction: str,
        *,
        prev_source: str | None = None,
        next_source: str | None = None,
        prev_unhashable: bool = False,
        next_unhashable: bool = False,
        current_terms_db_revision: str | None = None,
        current_game_version: str | None = None,
        limit: int = 5,
    ) -> list[TmMatch]:
        """Confirmed candidates for ``source``, best kind first.

        Rank 1 is the same text in the same surrounding context, rank 2 the same
        text anywhere, rank 3 a source that differs only in its numbers (a
        reference, never certified), rank 4 the same text once whitespace and
        line endings are collapsed. Every match carries the reasons it may not
        still hold; ``limit`` caps the list after ranking.

        When ``prev_unhashable`` or ``next_unhashable`` is True (an existing
        neighbour exceeded ``SOURCE_SCALARS[1]`` and could not be hashed), that
        side cannot be verified as a manuscript boundary so ``context_exact`` is
        never returned.
        """
        text = _checked_source(source, "source")
        query = _query(
            text,
            direction,
            prev_hash=None if prev_unhashable else _context_hash(prev_source, "prev_source"),
            next_hash=None if next_unhashable else _context_hash(next_source, "next_source"),
            prev_unhashable=prev_unhashable,
            next_unhashable=next_unhashable,
            terms=current_terms_db_revision,
            game=current_game_version,
            limit=limit,
        )
        # One connection for every read this lookup needs.
        with self._read_connection() as connection:
            return self._ranked([query], connection)[0]

    def select_tm_few_shot_references(
        self,
        source: str,
        direction: str,
        *,
        current_terms_db_revision: str | None = None,
        current_game_version: str | None = None,
        limit: int = TM_FEW_SHOT_MAX_REFERENCES,
    ) -> tuple[dict[str, str], ...]:
        """Bounded confirmed pairs to show a model as style references.

        This is the user-memory-context-v1 read side of the memory: it never
        certifies a translation and never feeds the ``context_exact`` +
        ``verified_fresh`` reuse boundary above (ADR 0023) — it only picks
        read-only examples for one prompt. Eligible entries are confirmed
        (``human_confirmed`` / ``imported_confirmed`` — the only origins the
        store accepts) in the requested direction and not known-stale under
        the current terms revision / game version; an entry whose provenance
        is simply unknown stays eligible, exactly as a stale *reason* would
        say so without forbidding the read. Selection is exact-normalized
        first, then the numeric template, then — through a per-call inverted
        index over character 2-/3-grams — the most similar remaining sources
        at Jaccard >= 0.35. The result is wire-ready ``{source, target,
        match_kind}`` dicts capped at three pairs / 1200 scalars total.

        The eligible list and its gram index are cached on the instance
        under the store file's stat signature, so a manuscript-sized run
        builds them once per revision instead of once per segment; a write
        changes the signature and the next call rebuilds.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            return ()
        effective_limit = min(limit, TM_FEW_SHOT_MAX_REFERENCES)
        checked_direction = _direction(direction, "direction")
        terms = _optional_string(
            current_terms_db_revision, "current_terms_db_revision", REVISION_SCALARS
        )
        game = _optional_string(
            current_game_version, "current_game_version", REVISION_SCALARS
        )
        text = _checked_source(source, "source")
        eligible, entry_grams, gram_index = self._few_shot_index(
            checked_direction, terms, game
        )
        normalized = normalize_source(text)
        masked = numeric_mask(text)
        ordered: list[tuple[TmEntry, str]] = [
            (entry, TM_FEW_SHOT_NORMALIZED)
            for entry in eligible
            if entry.source_norm == normalized
        ]
        ordered.extend(
            (entry, TM_FEW_SHOT_MASKED)
            for entry in eligible
            if entry.source_masked == masked and entry.source_norm != normalized
        )
        if len(ordered) < effective_limit:
            chosen_ids = {entry.id for entry, _kind in ordered}
            current_grams = _char_grams(text)
            candidate_positions = {
                position
                for gram in current_grams
                for position in gram_index.get(gram, ())
                if eligible[position].id not in chosen_ids
            }
            scored: list[tuple[float, int]] = []
            for position in candidate_positions:
                grams = entry_grams[position]
                union = len(current_grams | grams)
                if not union:
                    continue
                score = len(current_grams & grams) / union
                if score >= TM_FEW_SHOT_MIN_JACCARD:
                    scored.append((score, position))
            # Stable sort: equal scores keep the eligible order (most used,
            # then most recent), which is the ranking the rows arrived in.
            scored.sort(key=lambda scored_item: -scored_item[0])
            ordered.extend(
                (eligible[position], TM_FEW_SHOT_SIMILAR) for _score, position in scored
            )
        selected: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        total_scalars = 0
        for entry, match_kind in ordered:
            if len(selected) >= effective_limit:
                break
            key = (entry.source_text.strip().casefold(), entry.target_text.strip().casefold())
            if key in seen:
                continue
            cost = len(entry.source_text) + len(entry.target_text)
            if total_scalars + cost > TM_FEW_SHOT_MAX_SCALARS:
                continue
            seen.add(key)
            total_scalars += cost
            selected.append(
                {
                    "source": entry.source_text,
                    "target": entry.target_text,
                    "match_kind": match_kind,
                }
            )
        return tuple(selected)

    def reference_revision(self):
        """Changes when the eligible example pool may have changed."""
        def _sig(path: Path) -> tuple[int, int] | None:
            try:
                stat = path.stat()
            except OSError:
                return None
            # Opening the store to read leaves a new, empty -wal beside it.
            return (stat.st_mtime_ns, stat.st_size) if stat.st_size else None

        # WAL commits land in the -wal sidecar and may leave the main file
        # untouched, so both stats (plus this instance's write version)
        # belong to the key; a checkpoint moves bytes between the two and
        # changes at least one signature either way.
        return (
            getattr(self, "_few_shot_version", 0),
            _sig(self.path),
            _sig(self.path.with_name(self.path.name + "-wal")),
        )

    def _few_shot_index(
        self, direction: str, terms: str | None, game: str | None
    ) -> tuple[list[TmEntry], dict[int, set[str]], dict[str, list[int]]]:
        """Eligible entries plus their gram inverted index, cached per file stat."""
        cache_key = (direction, terms, game, self.reference_revision())
        cached = getattr(self, "_few_shot_cache", None)
        if cached is not None and cached[0] == cache_key:
            return cached[1]
        rows = self._rows(
            "SELECT * FROM tm_entries WHERE direction = ?"
            " ORDER BY use_count DESC, updated_at DESC, id ASC",
            (direction,),
        )
        eligible: list[TmEntry] = []
        for row in rows:
            entry = _entry_from_row(row)
            if entry.origin not in TM_ORIGIN_VALUES:
                continue
            if (
                terms is not None
                and entry.terms_db_revision is not None
                and entry.terms_db_revision != terms
            ):
                continue
            if (
                game is not None
                and entry.game_version is not None
                and entry.game_version != game
            ):
                continue
            if not (
                1 <= len(entry.source_text) <= TM_FEW_SHOT_MAX_SIDE_SCALARS
                and 1 <= len(entry.target_text) <= TM_FEW_SHOT_MAX_SIDE_SCALARS
            ):
                continue
            if not entry.source_text.strip() or not entry.target_text.strip():
                continue
            eligible.append(entry)
        entry_grams: dict[int, set[str]] = {}
        gram_index: dict[str, list[int]] = {}
        for position, entry in enumerate(eligible):
            grams = _char_grams(entry.source_text)
            entry_grams[position] = grams
            for gram in grams:
                gram_index.setdefault(gram, []).append(position)
        built = (eligible, entry_grams, gram_index)
        self._few_shot_cache = (cache_key, built)  # one cached index at a time
        return built

    def classify_segments_for_tm(
        self,
        segments: Iterable[str | Mapping[str, object]],
        direction: str,
        *,
        current_terms_db_revision: str | None = None,
        current_game_version: str | None = None,
    ) -> list[TmSegmentClassification]:
        """Classifies each segment of a revised manuscript against the memory.

        A plain sequence of strings uses its neighbours as the context, which is
        what a manuscript pass wants. A mapping may instead name
        ``prev_source`` and ``next_source`` explicitly (``None`` clears the
        context), plus ``prev_unhashable`` / ``next_unhashable`` when an
        existing neighbour could not be hashed. Statuses:

        * ``context_exact_fresh`` - the same text with the same neighbours,
          recorded under the current terms revision and game version;
        * ``exact_fresh`` - the same text, but a different or unknown context;
        * ``stale_or_numeric_reference`` - a reference only: the numbers changed,
          or the entry was recorded under another revision, or provenance is
          unknown, or the text matches only after normalising whitespace;
        * ``unmatched`` - nothing to reuse.
        """
        direction = _direction(direction, "direction")
        terms = _optional_string(current_terms_db_revision, "current_terms_db_revision", REVISION_SCALARS)
        game = _optional_string(current_game_version, "current_game_version", REVISION_SCALARS)
        sources: list[str] = []
        explicit: list[tuple[object, object, bool, bool]] = []
        for index, item in enumerate(segments):
            if isinstance(item, str):
                raw_source: object = item
                previous, following = _UNSPECIFIED, _UNSPECIFIED
                prev_unhashable, next_unhashable = False, False
            elif isinstance(item, Mapping):
                raw_source = item["source"] if "source" in item else item.get("source_text")
                previous = item["prev_source"] if "prev_source" in item else _UNSPECIFIED
                following = item["next_source"] if "next_source" in item else _UNSPECIFIED
                raw_prev_u = item.get("prev_unhashable", False)
                raw_next_u = item.get("next_unhashable", False)
                if not isinstance(raw_prev_u, bool):
                    raise _invalid(f"segments[{index}].prev_unhashable", "expected a boolean")
                if not isinstance(raw_next_u, bool):
                    raise _invalid(f"segments[{index}].next_unhashable", "expected a boolean")
                prev_unhashable, next_unhashable = raw_prev_u, raw_next_u
                for path, value in ((f"segments[{index}].prev_source", previous),
                                    (f"segments[{index}].next_source", following)):
                    if value is _UNSPECIFIED or value is None:
                        continue
                    _bounded_string(value, path, (0, SOURCE_SCALARS[1]))
            else:
                raise _invalid(f"segments[{index}]", "expected a string or an object")
            sources.append(_checked_source(raw_source, f"segments[{index}].source"))
            explicit.append((previous, following, prev_unhashable, next_unhashable))
        # A neighbour is usually another segment of this pass, so its hash is
        # computed once; every segment then becomes one query of the batch.
        neighbour_hashes: dict[str, str | None] = {}
        wanted: list[TmQuery] = []
        for index, source in enumerate(sources):
            previous, following, prev_unhashable, next_unhashable = explicit[index]
            if previous is _UNSPECIFIED:
                previous = sources[index - 1] if index > 0 else None
            if following is _UNSPECIFIED:
                following = sources[index + 1] if index + 1 < len(sources) else None
            wanted.append(_query(
                source,
                direction,
                prev_hash=None if prev_unhashable else _neighbour_hash(neighbour_hashes, previous),
                next_hash=None if next_unhashable else _neighbour_hash(neighbour_hashes, following),
                prev_unhashable=prev_unhashable,
                next_unhashable=next_unhashable,
                terms=terms,
                game=game,
                limit=1,
            ))
        # One connection for the whole pass: the connection, not the four reads
        # a segment makes, is what a large manuscript was paying for. An empty
        # manuscript opens none.
        if not wanted:
            return []
        with self._read_connection() as connection:
            found = self._ranked(wanted, connection)
        results: list[TmSegmentClassification] = []
        for index, matches in enumerate(found):
            best = matches[0] if matches else None
            if best is None:
                status = TM_STATUS_UNMATCHED
            elif best.match_kind == TM_MATCH_CONTEXT_EXACT and best.freshness == TM_FRESHNESS_VERIFIED:
                status = TM_STATUS_CONTEXT_EXACT_FRESH
            elif best.match_kind == TM_MATCH_EXACT and best.freshness == TM_FRESHNESS_VERIFIED:
                status = TM_STATUS_EXACT_FRESH
            else:
                status = TM_STATUS_STALE_OR_NUMERIC_REFERENCE
            results.append(TmSegmentClassification(index=index, source=sources[index], status=status, match=best))
        return results

    def _legacy_split_index(
        self, connection: sqlite3.Connection | None,
    ) -> dict[str, dict[tuple[object, ...], list[TmEntry]]]:
        """In-memory paragraph/line lookup index derived from legacy multi-paragraph
        TM entries without mutating the SQLite store or competing for the
        ``MAX_TM_ENTRIES`` cap. Cached by ``reference_revision()``."""
        if connection is None:
            return {}
        rev = self.reference_revision()
        cached = getattr(self, "_legacy_split_cache", None)
        if cached is not None and cached[0] == rev:
            return cached[1]
        rows = connection.execute(
            "SELECT * FROM tm_entries"
            " WHERE instr(source_text, char(10)) > 0 AND instr(target_text, char(10)) > 0"
            f" ORDER BY {_LOOKUP_ORDER}"
        ).fetchall()
        by_ctx: dict[tuple[object, ...], list[TmEntry]] = {}
        by_hash: dict[tuple[object, ...], list[TmEntry]] = {}
        by_mask: dict[tuple[object, ...], list[TmEntry]] = {}
        by_norm: dict[tuple[object, ...], list[TmEntry]] = {}
        parsed: list[tuple[TmEntry, list[str], list[str], list[str]]] = []
        chunk_ends: dict[tuple[str, str], tuple[str, str]] = {}
        for row in rows:
            entry = _entry_from_row(row)
            parts = _split_legacy_pair(entry.source_text, entry.target_text)
            if not parts:
                continue
            src_parts, tgt_parts = parts
            hashes = [source_hash(p) for p in src_parts]
            parsed.append((entry, src_parts, tgt_parts, hashes))
            chunk_ends.setdefault((entry.direction, entry.source_hash), (hashes[0], hashes[-1]))
        seq = 0
        for entry, src_parts, tgt_parts, hashes in parsed:
            last_i = len(src_parts) - 1
            for i, (sp, tp) in enumerate(zip(src_parts, tgt_parts)):
                seq += 1
                if i > 0:
                    prev_h = hashes[i - 1]
                elif entry.prev_source_hash is None:
                    prev_h = None
                else:
                    prev_end = chunk_ends.get((entry.direction, entry.prev_source_hash))
                    prev_h = prev_end[1] if prev_end is not None else entry.prev_source_hash
                if i < last_i:
                    next_h = hashes[i + 1]
                elif entry.next_source_hash is None:
                    next_h = None
                else:
                    next_end = chunk_ends.get((entry.direction, entry.next_source_hash))
                    next_h = next_end[0] if next_end is not None else entry.next_source_hash
                derived = TmEntry(
                    id=-seq,
                    direction=entry.direction,
                    source_text=sp,
                    target_text=tp,
                    prev_source_hash=prev_h,
                    next_source_hash=next_h,
                    origin=entry.origin,
                    terms_db_revision=entry.terms_db_revision,
                    game_version=entry.game_version,
                    note=entry.note,
                    use_count=entry.use_count,
                    created_at=entry.created_at,
                    updated_at=entry.updated_at,
                    source_hash=hashes[i],
                    source_norm=normalize_source(sp),
                    source_masked=numeric_mask(sp),
                )
                by_ctx.setdefault((entry.direction, derived.source_hash, prev_h, next_h), []).append(derived)
                by_hash.setdefault((entry.direction, derived.source_hash), []).append(derived)
                by_mask.setdefault((entry.direction, derived.source_masked), []).append(derived)
                by_norm.setdefault((entry.direction, derived.source_norm), []).append(derived)
        index = {
            TM_MATCH_CONTEXT_EXACT: by_ctx,
            TM_MATCH_EXACT: by_hash,
            TM_MATCH_NUMERIC_VARIANT: by_mask,
            TM_MATCH_NORMALIZED_EXACT: by_norm,
        }
        self._legacy_split_cache = (rev, index)
        return index

    def _ranked(
        self,
        queries: Sequence[TmQuery],
        connection: sqlite3.Connection | None,
    ) -> list[list[TmMatch]]:
        """Every query's candidates, ranked and capped at its own ``limit``.

        The order is the one ``lookup_segment`` documents: best kind first, then
        most used, most recent, then the lowest id. Rows are ordered before they
        are read into records, so only the matches an answer keeps are built.
        Legacy multi-paragraph entries with matching paragraph/line counts are
        also searched via an in-memory split index without touching the DB.
        """
        found: list[list[tuple[int, str, TmEntry]]] = [[] for _ in queries]
        seen_pairs: list[set[tuple[str, str]]] = [set() for _ in queries]
        for position, kind, row in _lookup_rows(connection, queries):
            entry = _entry_from_row(row)
            found[position].append((_RANK[kind], kind, entry))
            seen_pairs[position].add((entry.source_text, entry.target_text))
        split_index = self._legacy_split_index(connection)
        if any(split_index.values()):
            for kind, _columns, key_fn in _LOOKUP_READS:
                bucket_map = split_index[kind]
                if not bucket_map:
                    continue
                for position, query in enumerate(queries):
                    if kind == TM_MATCH_CONTEXT_EXACT and not query.needs_context:
                        continue
                    for entry in bucket_map.get((query.direction, *key_fn(query)), ()):
                        pair_key = (entry.source_text, entry.target_text)
                        if pair_key in seen_pairs[position]:
                            continue
                        seen_pairs[position].add(pair_key)
                        found[position].append((_RANK[kind], kind, entry))
        instants: dict[str, datetime.datetime] = {}
        best: list[list[TmMatch]] = []
        for candidates, query in zip(found, queries):
            # Real stored entries (id > 0) rank ahead of derived splits (id < 0) on ties.
            ranked = sorted(
                candidates,
                key=lambda candidate: (
                    candidate[0],
                    -candidate[2].use_count,
                    -_timestamp(instants, candidate[2].updated_at),
                    0 if candidate[2].id > 0 else 1,
                    abs(candidate[2].id),
                ),
            )
            terms, game = query.terms, query.game
            best.append([
                self._match(entry, kind, terms, game)
                for _, kind, entry in ranked[:query.limit]
            ])
        return best

    def _match(self, entry: TmEntry, kind: str, terms: str | None, game: str | None) -> TmMatch:
        """Build a ``TmMatch`` with three-state freshness and full evidence.

        Freshness precedence:
        1. ``known_stale`` when any verified provenance dimension explicitly
           mismatches (``terms_db_revision`` or ``game_version``) or when the
           match is a numeric variant.
        2. ``provenance_unknown`` when not known stale, and ``terms_db_revision``
           is missing or ``game_version`` is one-sided.
        3. ``verified_fresh`` only when terms revision matches, game version is
           both absent or equal, and the match is not a numeric variant.

        ``stale_reasons`` always preserves ``TM_STALE_PROVENANCE_UNKNOWN`` when
        any provenance dimension is missing, even alongside a known mismatch.
        """
        reasons: list[str] = []
        terms_stale = terms is not None and entry.terms_db_revision is not None and entry.terms_db_revision != terms
        game_stale = game is not None and entry.game_version is not None and entry.game_version != game
        if terms_stale:
            reasons.append(TM_STALE_TERMS_REVISION)
        if game_stale:
            reasons.append(TM_STALE_GAME_VERSION)
        numeric = kind == TM_MATCH_NUMERIC_VARIANT
        if numeric:
            reasons.append(TM_STALE_NUMERIC)
        terms_unknown = terms is None or entry.terms_db_revision is None
        game_unknown = (game is None) != (entry.game_version is None)
        has_unknown = terms_unknown or game_unknown
        if has_unknown:
            reasons.append(TM_STALE_PROVENANCE_UNKNOWN)
        if terms_stale or game_stale or numeric:
            freshness = TM_FRESHNESS_STALE
        elif has_unknown:
            freshness = TM_FRESHNESS_UNKNOWN
        else:
            freshness = TM_FRESHNESS_VERIFIED
        return TmMatch(
            entry=entry,
            match_kind=kind,
            stale_reasons=tuple(reasons),
            numeric_changed=numeric,
            needs_recheck=freshness != TM_FRESHNESS_VERIFIED or numeric,
            freshness=freshness,
        )

    # -- portable files ----------------------------------------------------

    def export_tm_json(self) -> bytes:
        """The whole memory as one canonical ``wuwaterm-tm-v1`` file."""
        self._require_usable()
        rows = self._rows(
            "SELECT * FROM tm_entries ORDER BY direction, source_hash,"
            " COALESCE(prev_source_hash, ''), COALESCE(next_source_hash, ''), target_text"
        )
        entries = [
            TmJsonEntry(
                direction=entry.direction,
                source_text=entry.source_text,
                target_text=entry.target_text,
                prev_source_hash=entry.prev_source_hash,
                next_source_hash=entry.next_source_hash,
                origin=entry.origin,
                terms_db_revision=entry.terms_db_revision,
                game_version=entry.game_version,
                note=entry.note,
                use_count=entry.use_count,
                created_at=entry.created_at,
                updated_at=entry.updated_at,
            )
            for entry in (_entry_from_row(row) for row in rows)
        ]
        return serialize_tm_export(self._clock(), entries)

    def import_tm_json_bytes(self, data: bytes, *, replace: bool = False) -> int:
        """Merges a checked ``wuwaterm-tm-v1`` file into the memory (or replaces
        it) and returns how many entries the file held.

        Merging twice gives the same memory: a candidate that is already there
        keeps the larger use count, the earlier creation time and the later
        update, and a human-confirmed origin is never downgraded to imported.
        """
        entries = parse_tm_json_bytes(data)
        self._require_usable()
        connection = self._write_connection()
        try:
            with _sqlite_guard(), connection:
                if replace:
                    connection.execute("DELETE FROM tm_entries")
                for entry in entries:
                    identity = (entry.direction, source_hash(entry.source_text),
                                entry.prev_source_hash or "", entry.next_source_hash or "", entry.target_text)
                    row = connection.execute(
                        "SELECT * FROM tm_entries WHERE direction = ? AND source_hash = ?"
                        " AND COALESCE(prev_source_hash, '') = ? AND COALESCE(next_source_hash, '') = ?"
                        " AND target_text = ?",
                        identity,
                    ).fetchone()
                    if row is not None:
                        existing = _entry_from_row(row)
                        connection.execute(
                            "UPDATE tm_entries SET origin = ?, terms_db_revision = ?, game_version = ?,"
                            " note = ?, use_count = ?, created_at = ?, updated_at = ? WHERE id = ?",
                            (
                                TM_ORIGIN_HUMAN
                                if TM_ORIGIN_HUMAN in (existing.origin, entry.origin) else TM_ORIGIN_IMPORTED,
                                existing.terms_db_revision if existing.terms_db_revision is not None
                                else entry.terms_db_revision,
                                existing.game_version if existing.game_version is not None else entry.game_version,
                                existing.note or entry.note,
                                max(existing.use_count, entry.use_count),
                                _earlier(existing.created_at, entry.created_at),
                                _later(existing.updated_at, entry.updated_at),
                                existing.id,
                            ),
                        )
                        continue
                    count = int(connection.execute("SELECT COUNT(*) FROM tm_entries").fetchone()[0])
                    if count >= MAX_TM_ENTRIES:
                        raise TmError("tm_too_many_entries", f"{count} entries")
                    connection.execute(
                        "INSERT INTO tm_entries (direction, source_text, source_norm, source_masked, source_hash,"
                        " target_text, prev_source_hash, next_source_hash, origin, terms_db_revision, game_version,"
                        " note, use_count, created_at, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (entry.direction, entry.source_text, normalize_source(entry.source_text),
                         numeric_mask(entry.source_text), source_hash(entry.source_text), entry.target_text,
                         entry.prev_source_hash, entry.next_source_hash, entry.origin, entry.terms_db_revision,
                         entry.game_version, entry.note, entry.use_count, entry.created_at, entry.updated_at),
                    )
            return len(entries)
        finally:
            connection.close()


def export_tm_file(memory: TranslationMemory, path: Path) -> None:
    """Writes the canonical file to a path the person chose, atomically."""
    write_tm_file_atomically(Path(path), memory.export_tm_json())


def _instant_key(value: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))


def _earlier(first: str, second: str) -> str:
    return first if _instant_key(first) <= _instant_key(second) else second


def _later(first: str, second: str) -> str:
    return first if _instant_key(first) >= _instant_key(second) else second


def _bounded_limit(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_LOOKUP_LIMIT:
        raise _invalid("limit", f"expected an integer in 1..{MAX_LOOKUP_LIMIT}")
    return value


def _query(
    text: str,
    direction: str,
    *,
    prev_hash: str | None,
    next_hash: str | None,
    prev_unhashable: bool,
    next_unhashable: bool,
    terms: str | None,
    game: str | None,
    limit: object,
) -> TmQuery:
    """Everything a lookup takes from its caller, checked once, then its keys."""
    return TmQuery(
        direction=_direction(direction, "direction"),
        source_hash=source_hash(text),
        source_norm=normalize_source(text),
        source_masked=numeric_mask(text),
        prev_hash=prev_hash,
        next_hash=next_hash,
        prev_unhashable=prev_unhashable,
        next_unhashable=next_unhashable,
        terms=_optional_string(terms, "current_terms_db_revision", REVISION_SCALARS),
        game=_optional_string(game, "current_game_version", REVISION_SCALARS),
        limit=_bounded_limit(limit),
    )


def _checked_source(value: object, path: str) -> str:
    text = _bounded_string(value, path, SOURCE_SCALARS)
    if not normalize_source(text):
        raise _invalid(path, "expected non-blank source text")
    return text


def _timestamp(known: dict[str, datetime.datetime], value: str) -> float:
    """The instant a stored timestamp names, as a number, memoised per call."""
    if value not in known:
        known[value] = _instant_key(value)
    return known[value].timestamp()


def _neighbour_hash(hashes: dict[str, str | None], value: object) -> str | None:
    """A neighbour's hash, memoised: in a manuscript a neighbour is usually
    another segment of the same pass."""
    if not isinstance(value, str):
        return None
    if value not in hashes:
        hashes[value] = _context_hash(value, "neighbour")
    return hashes[value]


# A read keeps the most-used, most-recent rows of its key, in this order. A
# match that two reads hold keeps the kind of the earlier read, so the order is
# also the order a candidate's kind is decided in.
_LOOKUP_ORDER: Final = "use_count DESC, updated_at DESC, id DESC"

# The reads one lookup makes, each an indexed selection on ``tm_entries``: the
# same text in the same context, the same text anywhere, the same text with only
# its numbers changed, and the same text once normalised. The columns name the
# key each read selects by; a row an earlier read already returned keeps its
# kind.
#
# The order is ``_RANK``'s and must stay so: a read stops being made once a
# query's answer is full, which is only sound when every kind it has not been
# read for ranks below the ones it has.
_LOOKUP_READS: Final[tuple[tuple[str, tuple[str, ...], Callable[[TmQuery], tuple[object, ...]]], ...]] = (
    (TM_MATCH_CONTEXT_EXACT,
     ("source_hash", "prev_source_hash", "next_source_hash"),
     lambda query: (query.source_hash, query.prev_hash, query.next_hash)),
    (TM_MATCH_EXACT, ("source_hash",), lambda query: (query.source_hash,)),
    (TM_MATCH_NUMERIC_VARIANT, ("source_masked",), lambda query: (query.source_masked,)),
    (TM_MATCH_NORMALIZED_EXACT, ("source_norm",), lambda query: (query.source_norm,)),
)


def _lookup_rows(
    connection: sqlite3.Connection | None,
    queries: Sequence[TmQuery],
) -> Iterator[tuple[int, str, sqlite3.Row]]:
    """``(query position, kind, row)`` for every candidate the queries match.

    This is what a ``lookup_segment`` per query does, batched. The four reads a
    lookup makes are made for every query that wants them, in the order that
    decides a candidate's kind, with the cap and the order each read had - but
    on the connection the pass already holds, and a key is read once however
    many queries ask about it: a manuscript's segments share their text far more
    often than not.

    A row two reads both return is one candidate, and it keeps the kind of the
    read that comes first, which is the branch a single lookup's kind test took.
    A query whose answer is already full stops being read: every later kind
    ranks lower, so it cannot take one of its places.
    """
    if connection is None or not queries:
        return
    seen: list[set[int]] = [set() for _ in queries]
    taken = [0] * len(queries)
    for kind, columns, key in _LOOKUP_READS:
        rows_by_key: dict[tuple[object, ...], list[sqlite3.Row]] = {}
        for position, query in enumerate(queries):
            # A query whose answer is already full keeps nothing from this kind
            # or the kinds below it: they all rank lower.
            if taken[position] >= query.limit or (kind == TM_MATCH_CONTEXT_EXACT and not query.needs_context):
                continue
            # The cap is part of the read: how many candidates it may keep is
            # what ``row_limit`` asks for, and a query that wants fifty must not
            # be served another query's sixteen.
            read_key = (query.direction, *key(query), query.row_limit)
            if read_key not in rows_by_key:
                rows_by_key[read_key] = _lookup_read(connection, columns, query, key(query))
            for row in rows_by_key[read_key]:
                row_id = int(row["id"])
                if row_id in seen[position]:
                    continue
                seen[position].add(row_id)
                taken[position] += 1
                yield position, kind, row


def _lookup_read(
    connection: sqlite3.Connection,
    columns: tuple[str, ...],
    query: TmQuery,
    values: tuple[object, ...],
) -> list[sqlite3.Row]:
    """The rows one kind of one key has, capped and ordered as one read did.

    ``IS`` rather than ``=``: a context hash may be NULL, which ``=`` never
    matches.
    """
    on = " AND ".join(f"{column} IS ?" for column in columns)
    return connection.execute(
        f"SELECT * FROM tm_entries WHERE direction = ? AND {on}"
        f" ORDER BY {_LOOKUP_ORDER} LIMIT ?",
        (query.direction, *values, query.row_limit),
    ).fetchall()


_LEGACY_BLANK = re.compile(r"(?:\r\n|\r(?!\n)|\n)[^\S\r\n]*(?:\r\n|\r|\n)")
_LEGACY_LINE = re.compile(r"\r\n|\r|\n")


def _split_legacy_pair(source: str, target: str) -> tuple[list[str], list[str]] | None:
    """Split a legacy multi-paragraph or multi-line TM entry into matching parts,
    or None when the two sides do not share the same structure or count."""
    s_blank = bool(_LEGACY_BLANK.search(source))
    t_blank = bool(_LEGACY_BLANK.search(target))
    if s_blank != t_blank:
        return None
    splitter = _LEGACY_BLANK if s_blank else _LEGACY_LINE
    s_parts = [part.strip() for part in splitter.split(source) if part.strip()]
    t_parts = [part.strip() for part in splitter.split(target) if part.strip()]
    if len(s_parts) <= 1 or len(s_parts) != len(t_parts):
        return None
    return s_parts, t_parts


@contextlib.contextmanager
def _sqlite_guard():
    """Turns a SQLite failure into a code the screens can name, without a path."""
    try:
        yield
    except sqlite3.Error as exc:
        raise TmError("tm_store_error", type(exc).__name__) from None

def memory_neighbour(text: str | None) -> tuple[str | None, bool]:
    """Keep an unhashable neighbour distinct from a missing one."""
    if not text or not text.strip():
        return None, False
    return (None, True) if len(text) > SOURCE_SCALARS[1] else (text, False)


def classify_manuscript(
    memory: TranslationMemory, sources: Sequence[str], direction: str,
    terms_rev: str | None, game_ver: str | None,
) -> list[TmSegmentClassification | None]:
    """Batch readable segments with their original neighbours, even across skipped rows."""
    context = [(None, False), *(memory_neighbour(text) for text in sources), (None, False)]
    items = []
    positions = []
    for index, text in enumerate(sources):
        if context[index + 1][0] is None:
            continue
        prev, prev_unknown = context[index]
        following, next_unknown = context[index + 2]
        items.append({
            "source": text, "prev_source": prev, "next_source": following,
            "prev_unhashable": prev_unknown, "next_unhashable": next_unknown,
        })
        positions.append(index)
    result: list[TmSegmentClassification | None] = [None] * len(sources)
    if items:
        matches = memory.classify_segments_for_tm(
            items, direction, current_terms_db_revision=terms_rev, current_game_version=game_ver,
        )
        for pos, item in zip(positions, matches, strict=True):
            result[pos] = item if item.index == pos else replace(item, index=pos)
    return result
