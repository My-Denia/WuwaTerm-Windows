"""Local SQLite adapter for confirmed translations (ADR 0023).

The shared Rust kernel owns the portable file, confirmation, merge, lookup
and reference rules. Windows supplies the clock, persistent row IDs and
indexes, and a read-only view of older multi-paragraph confirmations.
No manuscript, credential, network or model access belongs here.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, fields, replace
from itertools import batched
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple

from wuwaterm.native_kernel import require_native_module

from .file_io import atomic_write_bytes

_kernel = require_native_module()

TM_FORMAT: Final = "wuwaterm-tm-v1"
TM_SCHEMA_VERSION: Final = 1
TM_FILE_NAME: Final = "tm.sqlite3"

TM_DIRECTION_VALUES: Final[tuple[str, ...]] = ("en", "zh")
TM_ORIGIN_HUMAN: Final = "human_confirmed"
TM_ORIGIN_IMPORTED: Final = "imported_confirmed"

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
TM_FEW_SHOT_MAX_REFERENCES: Final = 3
_FEW_SHOT_STRATA: Final = 8
_FEW_SHOT_PER_STRATUM: Final = 2
_FEW_SHOT_MAX_TRIGRAMS: Final = _FEW_SHOT_STRATA * _FEW_SHOT_PER_STRATUM
_FEW_SHOT_CANDIDATE_LIMIT: Final = 50
_FEW_SHOT_FALLBACK_SCAN_LIMIT: Final = 2_000
_FEW_SHOT_MAX_TOTAL_SCALARS: Final = 1_200
_SPECIAL_CASEFOLD_MERGE_CAP: Final = 512
_FEW_SHOT_ELIGIBLE: Final = (
    "length(source_text) <= 400 AND length(target_text) <= 400"
    " AND (? IS NULL OR terms_db_revision IS NULL OR terms_db_revision = ?)"
    " AND (? IS NULL OR game_version IS NULL OR game_version = ?)"
)
_FEW_SHOT_ELIGIBLE_E: Final = (
    "length(e.source_text) <= 400 AND length(e.target_text) <= 400"
    " AND (? IS NULL OR e.terms_db_revision IS NULL OR e.terms_db_revision = ?)"
    " AND (? IS NULL OR e.game_version IS NULL OR e.game_version = ?)"
)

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


def _dispatch(op: str, **payload: Any) -> Any:
    """Only stable kernel error codes cross the UI boundary."""
    try:
        request = json.dumps({"op": op, **payload}, ensure_ascii=False, separators=(",", ":"))
        result = json.loads(_kernel.tm_dispatch(request))
    except UnicodeEncodeError:
        raise TmError("tm_surrogate") from None
    if not result["ok"]:
        raise TmError(result["error"]["code"])
    return result["data"]


def _keys(source: str) -> dict[str, str]:
    keys = _dispatch("keys", source=source)
    del keys["context_hash"]
    return keys


def source_hash(text: str) -> str:
    return _keys(text)["source_hash"]


def normalize_source(text: str) -> str:
    return _keys(text)["source_norm"]


def numeric_mask(text: str) -> str:
    return _keys(text)["source_masked"]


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


# Filter unusable editor text before batching so one control character
# cannot invalidate the other segments in the same native request.
_UNUSABLE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]")


def normalize_provenance_value(value: object) -> str | None:
    """Map unavailable or unusable service metadata to missing evidence."""
    if not isinstance(value, str) or _UNUSABLE.search(value):
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() == "unavailable" or len(cleaned) > REVISION_SCALARS[1]:
        return None
    return cleaned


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


_ENTRY_KEYS = tuple(field.name for field in fields(TmJsonEntry))


def _portable(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in _ENTRY_KEYS}


def _parse(data: bytes) -> list[dict[str, Any]]:
    if len(data) > MAX_TM_BYTES:
        raise TmError("tm_too_large")
    try:
        raw = data.decode("utf-8")
    except UnicodeDecodeError:
        raise TmError("tm_not_json") from None
    return _dispatch("parse", raw=raw)["entries"]


def parse_tm_json_bytes(data: bytes) -> list[TmJsonEntry]:
    return [TmJsonEntry(**entry) for entry in _parse(data)]


@dataclass(frozen=True)
class TmSkipped:
    number: int  # SQLite ID on export, one-based file position on import.
    preview: str


@dataclass(frozen=True)
class TmTransfer:
    count: int
    skipped: tuple[TmSkipped, ...] = ()


class TmExport(NamedTuple):
    data: bytes | None
    report: TmTransfer


# Windows 1.1.12 accepted these in text fields. NUL was already forbidden.
_LEGACY_CONTROL = re.compile(r"[\x01-\x08\x0b\x0c\x0e-\x1f]")
_TEXT_FIELDS = ("source_text", "target_text", "note", "terms_db_revision", "game_version")


def _partition(entries: Iterable[tuple[int, dict]]) -> tuple[list[dict], TmTransfer]:
    kept, skipped = [], []
    for number, entry in entries:
        if any(_LEGACY_CONTROL.search(entry[key] or "") for key in _TEXT_FIELDS):
            source = entry["source_text"]
            preview = "".join(chr(0x2400 + ord(c)) if ord(c) < 32 else c for c in source[:32])
            skipped.append(TmSkipped(number, preview + ("…" if len(source) > 32 else "")))
        else:
            kept.append(entry)
    return kept, TmTransfer(len(kept), tuple(skipped))


def _format(file: dict) -> bytes:
    data = _dispatch("format", file=file).encode("utf-8")
    if len(data) > MAX_TM_BYTES:
        raise TmError("tm_too_large")
    return data


def _legacy_import(data: bytes) -> tuple[list[dict], TmTransfer]:
    # Validate the *entire* original JSON structure in Rust, including skipped
    # entries. Only mask escaped controls for this check. Consume escaped
    # backslashes in pairs so literal text like "\\u0001" stays literal.
    raw = data.decode("utf-8")
    # Distinct candidates must stay distinct even when a real translation
    # contains a control picture or a JSON-escaped version of the mask.
    used = set(raw)
    used.update(chr(int(m[1], 16)) for m in re.finditer(r"\\u([0-9a-fA-F]{4})", raw))
    available = (chr(i) for i in range(0x100, 0xD800) if chr(i) not in used and not chr(i).isspace())
    masks: dict[int, str] = {}
    extra_bytes = 0

    def mask(match: re.Match[str]) -> str:
        nonlocal extra_bytes
        escape = match[0]
        if escape == r"\\":
            return escape
        code = {"\\b": 8, "\\f": 12}.get(escape)
        if code is None:
            code = int(escape[2:], 16)
        if code not in masks:
            replacement = next(available, None)
            if replacement is None:
                raise TmError("tm_invalid_content")
            masks[code] = replacement
        # The canonical encoder uses short escapes only for backspace and form feed.
        extra_bytes += (2 if code in (8, 12) else 6) - len(masks[code].encode())
        return masks[code]

    probe = re.sub(r"\\(?:\\|[bf]|u00(?:0[1-8bBcCeEfF]|1[0-9a-fA-F]))", mask, raw)
    if probe == raw:
        raise TmError("tm_invalid_content")
    checked = _dispatch("parse", raw=probe)
    if extra_bytes and len(_format(checked)) + extra_bytes > MAX_TM_BYTES:
        raise TmError("tm_too_large")
    # No masked value is ever stored. Only parse the original after the
    # kernel has checked syntax, duplicate keys, types, depth and limits.
    entries = json.loads(raw)["entries"]
    return _partition(enumerate(entries, start=1))


def _serialize_rows(rows: Iterable[sqlite3.Row], stamp: str) -> TmExport:
    entries, result = _partition((row["id"], _portable(row)) for row in rows)
    if result.skipped and not entries:
        return TmExport(None, result)
    data = _format({
        "format": TM_FORMAT, "schema_version": TM_SCHEMA_VERSION, "exported_at": stamp,
        "entries": entries,
    })
    return TmExport(data, result)


def read_tm_file_bytes(path: Path) -> bytes:
    """The file's bytes, at most one byte past the limit, so an oversized file
    is refused by ``parse_tm_json_bytes`` without being loaded whole."""
    with Path(path).open("rb") as handle:
        return handle.read(MAX_TM_BYTES + 1)


def write_tm_file_atomically(path: Path, data: bytes) -> None:
    """Writes ``data`` through a temporary file in the same directory, flushed
    and fsynced before one ``os.replace``; a failure leaves the previous file."""
    path = Path(path)
    atomic_write_bytes(path, data)


def _check_export(connection: sqlite3.Connection, stamp: str) -> None:
    # Skip full serialization when the SQLite snapshot is guaranteed to fit.
    # Allow 256 bytes for the envelope, 600 per row for indentation, field
    # names, hashes, timestamps and scalars, and up to six bytes per input
    # byte for JSON escapes. Only the canonical encoder can reject a size.
    count, raw, uses = connection.execute(
        "SELECT COUNT(*), COALESCE(SUM(length(CAST(source_text AS BLOB))"
        " + length(CAST(target_text AS BLOB)) + length(CAST(note AS BLOB))"
        " + length(CAST(COALESCE(terms_db_revision, '') AS BLOB))"
        " + length(CAST(COALESCE(game_version, '') AS BLOB))), 0), MAX(use_count) FROM tm_entries"
    ).fetchone()
    if count > MAX_TM_ENTRIES:
        raise TmError("tm_too_many_entries", f"{count} entries")
    if (uses is not None and uses > 2_147_483_647) or 256 + 600 * count + 6 * raw > MAX_TM_BYTES:
        _serialize_rows(connection.execute("SELECT * FROM tm_entries"), stamp)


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
# Legacy multi-paragraph confirmations contain LF in both columns; a partial
# index keeps the lookup off a full table scan when few or none exist.
_MULTILINE_INDEX = (
    "CREATE INDEX IF NOT EXISTS tm_entries_multiline ON tm_entries"
    " (direction, use_count DESC, updated_at DESC, id DESC)"
    " WHERE instr(source_text, char(10)) > 0 AND instr(target_text, char(10)) > 0"
)
_DIR_UPDATED_INDEX = (
    "CREATE INDEX IF NOT EXISTS tm_entries_dir_updated ON tm_entries"
    " (direction, updated_at DESC, id DESC)"
)
_UPDATED_INDEX = "CREATE INDEX IF NOT EXISTS tm_entries_updated ON tm_entries (updated_at DESC, id DESC)"
_FTS_TABLE = """
CREATE VIRTUAL TABLE IF NOT EXISTS tm_fts USING fts5(
  source_text, target_text,
  content='tm_entries', content_rowid='id',
  tokenize='trigram case_sensitive 0',
  detail='column'
)
"""
_FTS_VOCAB_TABLE = "CREATE VIRTUAL TABLE IF NOT EXISTS tm_fts_v USING fts5vocab(tm_fts, col)"
_FTS_TRIGGER_AI = """
CREATE TRIGGER IF NOT EXISTS tm_entries_ai AFTER INSERT ON tm_entries BEGIN
  INSERT INTO tm_fts(rowid, source_text, target_text)
  VALUES (new.id, new.source_text, new.target_text);
END
"""
_FTS_TRIGGER_AD = """
CREATE TRIGGER IF NOT EXISTS tm_entries_ad AFTER DELETE ON tm_entries BEGIN
  INSERT INTO tm_fts(tm_fts, rowid, source_text, target_text)
  VALUES ('delete', old.id, old.source_text, old.target_text);
END
"""
_FTS_TRIGGER_AU = """
CREATE TRIGGER IF NOT EXISTS tm_entries_au
AFTER UPDATE OF source_text, target_text ON tm_entries
WHEN old.source_text IS NOT new.source_text OR old.target_text IS NOT new.target_text
BEGIN
  INSERT INTO tm_fts(tm_fts, rowid, source_text, target_text)
  VALUES ('delete', old.id, old.source_text, old.target_text);
  INSERT INTO tm_fts(rowid, source_text, target_text)
  VALUES (new.id, new.source_text, new.target_text);
END
"""
_FTS_TABLE_NAMES: Final = frozenset({"tm_fts", "tm_fts_v"})
_FTS_TRIGGER_NAMES: Final = frozenset({"tm_entries_ai", "tm_entries_ad", "tm_entries_au"})
_FTS_INDEX_NAMES: Final = frozenset({"tm_entries_dir_updated", "tm_entries_updated"})


def _fts_quote(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def _trigrams_unique(text: str) -> list[str]:
    low = text.lower()
    return list(dict.fromkeys(low[i : i + 3] for i in range(max(0, len(low) - 2))))


def _cover_trigrams(text: str) -> list[str]:
    """Non-overlapping trigrams plus final trigram covering the whole substring."""
    n = len(text)
    if n < 3:
        return []
    tokens = [text[i : i + 3] for i in range(0, n - 2, 3)]
    last = text[n - 3 : n]
    if tokens[-1] != last:
        tokens.append(last)
    seen: set[str] = set()
    unique: list[str] = []
    for token in tokens:
        key = token.lower()
        if key not in seen:
            seen.add(key)
            unique.append(token)
    return unique


def _escape_like(text: str) -> str:
    return text.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _is_caseless_non_ascii(text: str) -> bool:
    return not text.isascii() and all(ch.lower() == ch.upper() == ch.casefold() for ch in text)


def _has_special_casefold(text: str) -> bool:
    """True when ``text`` contains any non-ASCII character with case or special
    Unicode casefolding (e.g. ``ß``, ``ﬁ``, ``ſ``, ``İ``, ``K``, ``Ა``/``ა``),
    since SQLite does not perform full Unicode case folding on all scripts."""
    if text.isascii():
        return False
    return any(
        ord(ch) > 127 and (ch.lower() != ch.upper() or ch.casefold() != ch.lower())
        for ch in text
    )


def _select_stratified_trigrams(
    present: Sequence[str],
    df_cache: Mapping[str, int],
    *,
    strata: int = _FEW_SHOT_STRATA,
    per_stratum: int = _FEW_SHOT_PER_STRATUM,
) -> list[str]:
    """Pick the rarest trigrams evenly across positional strata of the query.

    Prevents a single rare clause from consuming the whole trigram budget and
    starving other clauses of a long query.
    """
    n = len(present)
    max_total = strata * per_stratum
    if n <= max_total:
        return list(present)
    chosen: list[str] = []
    seen: set[str] = set()
    for idx in range(strata):
        start = (idx * n) // strata
        end = ((idx + 1) * n) // strata
        bucket = sorted(present[start:end], key=lambda t: (df_cache[t], t))
        for tok in bucket[:per_stratum]:
            if tok not in seen:
                seen.add(tok)
                chosen.append(tok)
    return chosen


def _instant_key(value: str) -> str:
    """Match Rust ``schema::instant`` for RFC 3339 UTC timestamp tie-breaking."""
    utc = value.rstrip("Z")
    return utc.rstrip("0").rstrip(".") if "." in utc else utc


def _casefold_grams(text: str) -> set[str]:
    folded = text.casefold()
    n = len(folded)
    grams = {folded[i : i + 2] for i in range(max(0, n - 1))}
    grams.update(folded[i : i + 3] for i in range(max(0, n - 2)))
    return grams


def _candidate(connection: sqlite3.Connection, entry: dict, keys: dict) -> sqlite3.Row | None:
    # Use the expression index as stored, including its NULL convention.
    return connection.execute(
        "SELECT * FROM tm_entries WHERE direction = :direction AND source_hash = :source_hash"
        " AND COALESCE(prev_source_hash, '') = COALESCE(:prev_source_hash, '')"
        " AND COALESCE(next_source_hash, '') = COALESCE(:next_source_hash, '')"
        " AND target_text = :target_text", entry | keys,
    ).fetchone()


_COLUMNS = (*_ENTRY_KEYS, "source_hash", "source_norm", "source_masked")
_META_COLUMNS = tuple(k for k in _COLUMNS if k not in ("source_text", "target_text"))
_INSERT = f"INSERT INTO tm_entries ({', '.join(_COLUMNS)}) VALUES ({', '.join(':' + k for k in _COLUMNS)})"
_UPDATE = "UPDATE tm_entries SET " + ", ".join(f"{k} = :{k}" for k in _COLUMNS) + " WHERE id = :id"
_UPDATE_META = "UPDATE tm_entries SET " + ", ".join(f"{k} = :{k}" for k in _META_COLUMNS) + " WHERE id = :id"


def _save(
    connection: sqlite3.Connection,
    entry: dict,
    keys: dict,
    row_id: int | None,
    *,
    text_changed: bool = True,
) -> TmEntry:
    values = entry | keys
    if row_id is None:
        row_id = connection.execute(_INSERT, values).lastrowid
    else:
        connection.execute(_UPDATE if text_changed else _UPDATE_META, dict(values, id=row_id))
    return TmEntry(id=row_id, **values)


def _confirmation(source, target, direction, prev, following, origin, terms, game, note):
    candidate = {
        "source_text": source, "target_text": target, "direction": direction,
        "prev_source": prev, "next_source": following, "origin": origin, "note": note,
    }
    # The desktop API uses None for unknown evidence. Explicit JSON null
    # would instead tell the kernel to erase an earlier confirmation.
    if terms is not None:
        candidate["terms_db_revision"] = terms
    if game is not None:
        candidate["game_version"] = game
    return candidate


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
        self._write_version = 0
        self._legacy_split_cache = None
        self._special_casefold_cache: tuple[object, tuple[int, ...], dict[str, tuple[int, ...]]] | None = None
        self._fts_pending = False
        # A refused or unreadable file is kept as it is: ``error`` says why and
        # every read is empty until the person replaces the file or clears it.
        self.error: TmError | OSError | None = None
        if self.path.exists():
            try:
                state = self._verify_existing()
            except (TmError, OSError) as exc:
                self.error = exc
            else:
                if state == "empty":
                    # An empty file (a crash before the first write) has no
                    # schema yet; create it now rather than fail every query.
                    try:
                        with self._write_transaction():
                            pass
                    except (TmError, OSError) as exc:
                        self.error = exc
                elif state == "needs_fts":
                    self._fts_pending = True
                    self._try_migrate_fts()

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

    def _verify_existing(self) -> Literal["empty", "needs_fts", "ready"]:
        """Refuses a file that is not this format instead of writing into it.

        Distinguishes an empty/interrupted initialization from a valid older v1
        database missing the FTS5 trigram index / triggers.
        """
        try:
            connection = self._connect()
        except sqlite3.Error as exc:
            raise TmError("tm_unreadable", type(exc).__name__) from None
        try:
            if not self._schema_ready(connection):
                return "empty"
            return "ready" if self._fts_ready(connection) else "needs_fts"
        except sqlite3.Error as exc:
            raise TmError("tm_unreadable", type(exc).__name__) from None
        finally:
            connection.close()

    def _try_migrate_fts(self) -> bool:
        """Opportunistically add FTS5 to a valid legacy v1 DB.

        If the file is read-only or write-locked, keeps the store usable in
        read-only fallback mode so a later call can retry once writable.
        """
        if not self._fts_pending or self.error is not None or not self.path.exists():
            return not self._fts_pending
        try:
            with self._write_transaction(busy_timeout_ms=0):
                pass
        except TmError as exc:
            if exc.code in ("tm_store_error", "tm_unavailable"):
                return False
            raise
        except OSError:
            return False
        self._fts_pending = False
        return True

    @staticmethod
    def _fts_ready(connection: sqlite3.Connection) -> bool:
        rows = connection.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'trigger', 'index')"
        ).fetchall()
        tables = {name: (sql or "") for kind, name, sql in rows if kind == "table"}
        triggers = {name for kind, name, _ in rows if kind == "trigger"}
        indexes = {name for kind, name, _ in rows if kind == "index"}
        vocab_sql = tables.get("tm_fts_v", "").lower()
        return (
            _FTS_TABLE_NAMES <= set(tables)
            and "col" in vocab_sql
            and _FTS_TRIGGER_NAMES <= triggers
            and _FTS_INDEX_NAMES <= indexes
        )

    @staticmethod
    def _ensure_fts(connection: sqlite3.Connection) -> None:
        rows = connection.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'trigger', 'index')"
        ).fetchall()
        tables = {name: (sql or "") for kind, name, sql in rows if kind == "table"}
        triggers = {name for kind, name, _ in rows if kind == "trigger"}
        indexes = {name for kind, name, _ in rows if kind == "index"}
        if _FTS_INDEX_NAMES - indexes:
            connection.execute(_DIR_UPDATED_INDEX)
            connection.execute(_UPDATED_INDEX)
        needs_rebuild = "tm_fts" not in tables or not (_FTS_TRIGGER_NAMES <= triggers)
        vocab_ready = "tm_fts_v" in tables and "col" in tables["tm_fts_v"].lower()
        if needs_rebuild or not vocab_ready:
            connection.execute(_FTS_TABLE)
            if "tm_fts_v" in tables and not vocab_ready:
                connection.execute("DROP TABLE tm_fts_v")
            connection.execute(_FTS_VOCAB_TABLE)
            connection.execute(_FTS_TRIGGER_AI)
            connection.execute(_FTS_TRIGGER_AD)
            connection.execute(_FTS_TRIGGER_AU)
            if needs_rebuild:
                connection.execute("INSERT INTO tm_fts(tm_fts) VALUES('rebuild')")

    @contextlib.contextmanager
    def _write_transaction(
        self,
        *,
        preserve_empty_legacy: bool = False,
        preserve_no_special_casefold: bool = False,
        busy_timeout_ms: int = 5000,
    ) -> Iterator[sqlite3.Connection]:
        prior_cache = self._legacy_split_cache if preserve_empty_legacy else None
        prior_special = self._special_casefold_cache if preserve_no_special_casefold else None
        prior_rev = (
            self.reference_revision()
            if prior_cache is not None or prior_special is not None
            else None
        )
        self._legacy_split_cache = None
        self._special_casefold_cache = None
        prev_version = self._write_version
        self._write_version += 1
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with _sqlite_guard(), contextlib.closing(self._connect()) as connection, connection:
                if busy_timeout_ms != 5000:
                    connection.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
                mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                if str(mode).lower() != "wal":
                    raise TmError("tm_unavailable", "the file system does not support WAL")
                connection.execute("PRAGMA synchronous = FULL")
                # Reserve the writer before checking schema, candidate identity or capacity.
                connection.execute("BEGIN IMMEDIATE")
                if not self._schema_ready(connection):
                    connection.execute(_SCHEMA_TABLE)
                    connection.execute(_ENTRIES_TABLE)
                    connection.executemany("INSERT INTO tm_schema (key, value) VALUES (?, ?)", [
                        ("format", TM_FORMAT), ("schema_version", str(TM_SCHEMA_VERSION)),
                    ])
                connection.execute(_CANDIDATE_INDEX)
                connection.execute(_NORM_INDEX)
                connection.execute(_MASK_INDEX)
                connection.execute(_MULTILINE_INDEX)
                self._ensure_fts(connection)
                yield connection
        except BaseException:
            self._write_version = prev_version
            if prior_cache is not None:
                self._legacy_split_cache = prior_cache
            if prior_special is not None:
                self._special_casefold_cache = prior_special
            raise
        self._fts_pending = False
        new_rev = self.reference_revision()
        if prior_cache is not None:
            (cached_dir, cached_rev), cached_entries = prior_cache
            if not cached_entries and cached_rev == prior_rev:
                self._legacy_split_cache = (cached_dir, new_rev), []
        if prior_special is not None:
            cached_rev, special_any_ids, _by_dir = prior_special
            if not special_any_ids and cached_rev == prior_rev:
                self._special_casefold_cache = (new_rev, (), {})

    @staticmethod
    def _schema_ready(connection: sqlite3.Connection) -> bool:
        objects = connection.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'"
        ).fetchall()
        if not objects:
            return False
        tables = {name for kind, name, _ in objects if kind == "table"}
        if "tm_schema" not in tables:
            raise TmError("tm_schema_mismatch", "not a translation memory")
        meta = dict(connection.execute("SELECT key, value FROM tm_schema"))
        if not meta:
            # Older clients committed DDL before inserting metadata. Only finish
            # our own empty schema, never adopt foreign tables or unversioned data.
            known = {sql.strip().replace(" IF NOT EXISTS", "") for sql in (
                _SCHEMA_TABLE, _ENTRIES_TABLE, _CANDIDATE_INDEX, _NORM_INDEX, _MASK_INDEX, _MULTILINE_INDEX,
            )}
            if all(isinstance(sql, str) and sql.strip() in known for _, _, sql in objects) and (
                "tm_entries" not in tables or not connection.execute("SELECT 1 FROM tm_entries LIMIT 1").fetchone()
            ):
                return False
        if "tm_entries" not in tables or meta.get("format") != TM_FORMAT:
            raise TmError("tm_schema_mismatch", "format")
        if meta.get("schema_version") != str(TM_SCHEMA_VERSION):
            raise TmError("tm_schema_mismatch", f"schema version {meta.get('schema_version')!r}")
        return True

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
        return TmEntry(**rows[0]) if rows else None

    def sources_for_target(self, target: str, direction: str) -> list[str]:
        """Reverse lookup for a selected translation, without loading the whole memory."""
        rows = self._rows(
            "SELECT source_text FROM tm_entries WHERE direction = ? AND target_text = ? "
            "ORDER BY updated_at DESC, id DESC LIMIT 5",
            (direction, target),
        )
        return [row[0] for row in rows]

    def _special_casefold_state(
        self,
        connection: sqlite3.Connection,
        revision: object,
    ) -> tuple[tuple[int, ...], dict[str, tuple[int, ...]]]:
        cached = self._special_casefold_cache
        if cached is not None and cached[0] == revision:
            return cached[1], cached[2]
        any_ids: list[int] = []
        by_dir: dict[str, list[int]] = {}
        for rid, row_dir, src, tgt in connection.execute(
            "SELECT id, direction, source_text, target_text FROM tm_entries"
        ):
            src_special = _has_special_casefold(src)
            if src_special:
                any_ids.append(rid)
                by_dir.setdefault(row_dir, []).append(rid)
            elif _has_special_casefold(tgt):
                any_ids.append(rid)
        frozen_any = tuple(any_ids)
        frozen_dir = {d: tuple(ids) for d, ids in by_dir.items()}
        self._special_casefold_cache = (revision, frozen_any, frozen_dir)
        return frozen_any, frozen_dir

    def entries(
        self,
        *,
        query: str | None = None,
        direction: str | None = None,
        limit: int | None = None,
    ) -> list[TmEntry]:
        """Entries for the manager, newest first, filtered by text and direction.

        Uses the FTS5 trigram index (``CROSS JOIN`` to force FTS5 as the outer
        loop) with exact Python ``casefold()`` verification for queries of 3+
        characters, a streaming SQLite fallback for shorter queries, and exact
        ``casefold()`` merging/scanning whenever Unicode special-casefold rows
        could affect recall or ordering.
        """
        if direction is not None and direction not in TM_DIRECTION_VALUES:
            raise TmError("tm_invalid_content", "direction")
        raw_query = ""
        needle = None
        if query is not None:
            if not isinstance(query, str) or len(query) > 400:
                raise TmError("tm_invalid_content", "query")
            if "\0" in query:
                raise TmError("tm_nul", "query")
            if re.search(r"[\ud800-\udfff]", query):
                raise TmError("tm_surrogate", "query")
            raw_query = query.strip()
            needle = raw_query.casefold() or None
        if limit is not None:
            _bounded_limit(limit)
        if needle is None:
            sql = "SELECT * FROM tm_entries"
            parameters: list[object] = []
            if direction is not None:
                sql += " WHERE direction = ?"
                parameters.append(direction)
            sql += " ORDER BY updated_at DESC, id DESC"
            if limit is not None:
                sql += " LIMIT ?"
                parameters.append(limit)
            return [TmEntry(**row) for row in self._rows(sql, parameters)]
        if self._fts_pending:
            self._try_migrate_fts()
        with self._read_connection() as connection:
            if connection is None:
                return []
            # When the query itself contains a non-ASCII cased/special-casefold
            # char, or the store has too many special rows to merge cheaply,
            # stream full casefold(). Otherwise keep the FTS5/SQLite fast path
            # and merge exact casefold() matches from the small special-row set.
            merge_special_ids: tuple[int, ...] = ()
            if _has_special_casefold(raw_query):
                needs_casefold_scan = True
            elif _is_caseless_non_ascii(raw_query):
                needs_casefold_scan = False
            else:
                special_any_ids, _ = self._special_casefold_state(connection, self.reference_revision())
                if len(special_any_ids) > _SPECIAL_CASEFOLD_MERGE_CAP:
                    needs_casefold_scan = True
                else:
                    needs_casefold_scan = False
                    merge_special_ids = special_any_ids

            found: list[TmEntry]
            if not self._fts_pending and not needs_casefold_scan and len(raw_query) >= 3:
                expr = " AND ".join(_fts_quote(token) for token in _cover_trigrams(raw_query))
                # CROSS JOIN forces SQLite to drive from tm_fts rather than scanning
                # tm_entries_dir_updated and probing the virtual table per row.
                sql = (
                    "SELECT e.* FROM tm_fts f CROSS JOIN tm_entries e ON e.id = f.rowid"
                    " WHERE tm_fts MATCH ?"
                )
                parameters = [expr]
                if direction is not None:
                    sql += " AND e.direction = ?"
                    parameters.append(direction)
                sql += " ORDER BY e.updated_at DESC, e.id DESC"
                found = []
                for row in connection.execute(sql, parameters):
                    if needle in row["source_text"].casefold() or needle in row["target_text"].casefold():
                        found.append(TmEntry(**row))
                        if limit is not None and len(found) >= limit:
                            break
            else:
                clauses: list[str] = []
                parameters = []
                if direction is not None:
                    clauses.append("direction = ?")
                    parameters.append(direction)
                if not needs_casefold_scan and len(raw_query) < 3 and raw_query.isascii():
                    pattern = f"%{_escape_like(raw_query)}%"
                    clauses.append("(source_text LIKE ? ESCAPE '!' OR target_text LIKE ? ESCAPE '!')")
                    parameters.extend((pattern, pattern))
                    sql = "SELECT * FROM tm_entries WHERE " + " AND ".join(clauses)
                    sql += " ORDER BY updated_at DESC, id DESC"
                    if limit is not None:
                        sql += " LIMIT ?"
                        parameters.append(limit)
                    found = [TmEntry(**row) for row in connection.execute(sql, parameters)]
                elif not needs_casefold_scan and len(raw_query) < 3 and _is_caseless_non_ascii(raw_query):
                    clauses.append("(instr(source_text, ?) > 0 OR instr(target_text, ?) > 0)")
                    parameters.extend((raw_query, raw_query))
                    sql = "SELECT * FROM tm_entries WHERE " + " AND ".join(clauses)
                    sql += " ORDER BY updated_at DESC, id DESC"
                    if limit is not None:
                        sql += " LIMIT ?"
                        parameters.append(limit)
                    found = [TmEntry(**row) for row in connection.execute(sql, parameters)]
                else:
                    sql = "SELECT * FROM tm_entries"
                    if clauses:
                        sql += " WHERE " + " AND ".join(clauses)
                    sql += " ORDER BY updated_at DESC, id DESC"
                    found = []
                    for row in connection.execute(sql, parameters):
                        if needle in row["source_text"].casefold() or needle in row["target_text"].casefold():
                            found.append(TmEntry(**row))
                            if limit is not None and len(found) >= limit:
                                break
                    return found

            if not merge_special_ids:
                return found
            merged: dict[int, TmEntry] = {entry.id: entry for entry in found}
            for chunk in batched(merge_special_ids, 500):
                placeholders = ",".join("?" for _ in chunk)
                sql = f"SELECT * FROM tm_entries WHERE id IN ({placeholders})"
                params: list[object] = list(chunk)
                if direction is not None:
                    sql += " AND direction = ?"
                    params.append(direction)
                for row in connection.execute(sql, params):
                    if needle in row["source_text"].casefold() or needle in row["target_text"].casefold():
                        merged[row["id"]] = TmEntry(**row)
            ordered = sorted(merged.values(), key=lambda entry: (entry.updated_at, entry.id), reverse=True)
            return ordered[:limit] if limit is not None else ordered

    # -- writing -----------------------------------------------------------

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
        candidate = _confirmation(source_text, target_text, direction, prev_source, next_source,
                                  origin, terms_db_revision, game_version, note)
        self._require_usable()
        stamp = self._clock()
        entry = _dispatch("confirm_entry", candidate=candidate, stamp=stamp)
        keys = _keys(source_text)
        single_line = "\n" not in source_text or "\n" not in target_text
        no_special = not (_has_special_casefold(source_text) or _has_special_casefold(target_text))
        with self._write_transaction(
            preserve_empty_legacy=single_line,
            preserve_no_special_casefold=no_special,
        ) as connection:
            row = _candidate(connection, entry, keys)
            if row is not None:
                entry = _dispatch("confirm_entry", existing=_portable(row), candidate=candidate, stamp=stamp)
            elif connection.execute("SELECT COUNT(*) FROM tm_entries").fetchone()[0] >= MAX_TM_ENTRIES:
                raise TmError("tm_too_many_entries")
            stored = _save(
                connection,
                entry,
                keys,
                row["id"] if row else None,
                text_changed=(
                    row is None
                    or row["source_text"] != entry["source_text"]
                    or row["target_text"] != entry["target_text"]
                ),
            )
            _check_export(connection, stamp)
            return stored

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
        candidate = _confirmation(source_text, target_text, direction,
                                  None if keep_prev else prev_source, None if keep_next else next_source,
                                  origin, terms_db_revision, game_version, note)
        self._require_usable()
        entry_id = int(entry_id)
        single_line = "\n" not in source_text or "\n" not in target_text
        no_special = not (_has_special_casefold(source_text) or _has_special_casefold(target_text))
        with self._write_transaction(
            preserve_empty_legacy=single_line,
            preserve_no_special_casefold=no_special,
        ) as connection:
            row = connection.execute("SELECT * FROM tm_entries WHERE id = ?", (entry_id,)).fetchone()
            if row is None:
                raise KeyError(entry_id)
            stamp = self._clock()
            entry = _dispatch("confirm_entry", candidate=candidate, stamp=stamp)
            entry.update(created_at=row["created_at"], use_count=row["use_count"])
            if keep_prev:
                entry["prev_source_hash"] = row["prev_source_hash"]
            if keep_next:
                entry["next_source_hash"] = row["next_source_hash"]
            keys = _keys(source_text)
            clash = _candidate(connection, entry, keys)
            if clash and clash["id"] != entry_id:
                raise TmError("tm_duplicate_entry", f"entries[{entry_id}]")
            stored = _save(
                connection,
                entry,
                keys,
                entry_id,
                text_changed=(
                    row["source_text"] != entry["source_text"]
                    or row["target_text"] != entry["target_text"]
                ),
            )
            _check_export(connection, stamp)
            return stored

    def remove(self, entry_id: int) -> None:
        self._require_usable()
        entry_id = int(entry_id)
        with self._write_transaction(
            preserve_empty_legacy=True,
            preserve_no_special_casefold=True,
        ) as connection:
            cursor = connection.execute("DELETE FROM tm_entries WHERE id = ?", (entry_id,))
            if cursor.rowcount == 0:
                raise KeyError(entry_id)

    def clear(self) -> int:
        """Deletes every entry and returns how many were deleted."""
        self._require_usable()
        with self._write_transaction(
            preserve_empty_legacy=True,
            preserve_no_special_casefold=True,
        ) as connection:
            count = int(connection.execute("SELECT COUNT(*) FROM tm_entries").fetchone()[0])
            connection.execute("DELETE FROM tm_entries")
            return count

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
        count_out: list[int] | None = None,
    ) -> list[TmMatch]:
        query = {
            "source": source, "direction": direction, "limit": _bounded_limit(limit),
            "current_terms_db_revision": current_terms_db_revision, "current_game_version": current_game_version,
            "prev_source": None if prev_unhashable else prev_source,
            "next_source": None if next_unhashable else next_source,
            "prev_unhashable": prev_unhashable, "next_unhashable": next_unhashable,
        }
        return self._lookup([query], direction, count_out=count_out)[0]

    def _lookup(self, queries: list[dict], direction: str, *, count_out: list[int] | None = None) -> list[list[TmMatch]]:
        if direction not in TM_DIRECTION_VALUES:
            raise TmError("tm_invalid_content", "direction")
        if not queries:
            return []
        if not all(isinstance(q["source"], str) for q in queries):
            raise TmError("tm_invalid_content")
        for query in queries:
            for side in ("prev_source", "next_source"):
                neighbour = query[side]
                if neighbour is not None and (not isinstance(neighbour, str) or len(neighbour) > SOURCE_SCALARS[1]):
                    raise TmError("tm_invalid_content", side)
        # Together, the indexes cover every kernel candidate. Never apply
        # LIMIT here: an infrequent context match can outrank every exact hit.
        keys = [_keys(source) for source in dict.fromkeys(q["source"] for q in queries)]
        norms = {key["source_norm"] for key in keys}
        masks = {key["source_masked"] for key in keys if "\0" in key["source_masked"]}
        found = {}
        with self._read_connection() as connection:
            if connection is not None:
                revision = self.reference_revision()
                connection.execute("BEGIN")
                if count_out is not None:
                    count_out.append(int(connection.execute("SELECT COUNT(*) FROM tm_entries").fetchone()[0]))
                for column, values in (("source_norm", norms), ("source_masked", masks)):
                    for chunk in batched(values, 500):
                        rows = connection.execute(
                            f"SELECT * FROM tm_entries WHERE direction = ? AND {column} IN "
                            f"({','.join('?' for _ in chunk)})", (direction, *chunk),
                        )
                        for row in rows:
                            found[row["id"]] = row
                legacy = self._legacy_entries(connection, direction, revision)
            else:
                if count_out is not None:
                    count_out.append(0)
                legacy = []
        entries = [TmEntry(**found[i]) for i in sorted(found)]
        # Real rows take priority over virtual copies of the same pair.
        if legacy:
            pairs = {(e.source_text, e.target_text) for e in entries}
            seen = set()
            for e in legacy:
                if e.source_norm not in norms and e.source_masked not in masks:
                    continue
                if (e.source_text, e.target_text) in pairs:
                    continue
                identity = _dispatch("identity", entry=_portable(vars(e)))
                if identity not in seen:
                    seen.add(identity)
                    entries.append(e)
        return _matches(entries, queries)

    def _legacy_entries(self, connection: sqlite3.Connection, direction: str, revision: tuple) -> list[TmEntry]:
        """Expose older aligned paragraphs as virtual rows. Never export or persist them."""
        key = direction, revision
        cached = self._legacy_split_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        rows = connection.execute(
            "SELECT * FROM tm_entries WHERE direction = ?"
            " AND instr(source_text, char(10)) > 0 AND instr(target_text, char(10)) > 0"
            " ORDER BY use_count DESC, updated_at DESC, id DESC", (direction,),
        )
        chunks, first, last = [], {}, {}
        for row in rows:
            parts = _split_legacy_pair(row["source_text"], row["target_text"])
            if parts:
                sources, targets = parts
                keys = [_keys(source) for source in sources]
                first[row["source_hash"]] = keys[0]["source_hash"]
                last[row["source_hash"]] = keys[-1]["source_hash"]
                chunks.append((row, sources, targets, keys))
        entries = []
        for row, sources, targets, keys in chunks:
            prev, following = row["prev_source_hash"], row["next_source_hash"]
            hashes = [last.get(prev, prev), *(k["source_hash"] for k in keys), first.get(following, following)]
            for i, (source, target) in enumerate(zip(sources, targets, strict=True)):
                values = dict(_portable(row), source_text=source, target_text=target,
                              prev_source_hash=hashes[i], next_source_hash=hashes[i + 2])
                entries.append(TmEntry(id=-len(entries) - 1, **values, **keys[i]))
        self._legacy_split_cache = key, entries
        return entries

    def select_tm_few_shot_references(
        self,
        source: str,
        direction: str,
        *,
        current_terms_db_revision: str | None = None,
        current_game_version: str | None = None,
        limit: int = TM_FEW_SHOT_MAX_REFERENCES,
    ) -> tuple[dict[str, str], ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            return ()
        return tuple(self.few_shot_batch([source], direction, current_terms_db_revision,
                                         current_game_version, limit)[0])

    def _few_shot_candidates(
        self,
        connection: sqlite3.Connection,
        source: str,
        direction: str,
        terms: str | None,
        game: str | None,
        df_cache: dict[str, int],
        special_source_ids: tuple[int, ...],
    ) -> tuple[list[int], bool]:
        keys = _keys(source)
        norm = keys["source_norm"]
        masked = keys["source_masked"]
        if not norm:
            return [], False
        norm_cf = norm.casefold()
        sql_terms = terms if isinstance(terms, str) else None
        sql_game = game if isinstance(game, str) else None

        # 1. Exact normalized & numeric-masked hits via B-tree indexes.
        # Never cap exact matches with LIMIT: Rust ranks verified_fresh ahead of
        # provenance_unknown regardless of use_count or recency.
        exact_ids: list[int] = [
            row[0]
            for row in connection.execute(
                f"SELECT id FROM tm_entries"
                f" WHERE direction = ? AND source_norm = ? AND {_FEW_SHOT_ELIGIBLE}"
                f" ORDER BY id ASC",
                (direction, norm, sql_terms, sql_terms, sql_game, sql_game),
            )
        ]
        if "\0" in masked:
            exact_ids.extend(
                row[0]
                for row in connection.execute(
                    f"SELECT id FROM tm_entries"
                    f" WHERE direction = ? AND source_masked = ? AND {_FEW_SHOT_ELIGIBLE}"
                    f" ORDER BY id ASC",
                    (direction, masked, sql_terms, sql_terms, sql_game, sql_game),
                )
            )

        # Include eligible special-casefold source rows (e.g. ß/ﬁ/K/Ა) when the query
        # could match their expanded Unicode casefold (never needed for pure CJK).
        special_ids: list[int] = []
        if special_source_ids and not _is_caseless_non_ascii(norm):
            q_grams = _casefold_grams(norm_cf)
            if q_grams:
                scored_special: list[tuple[float, int]] = []
                for chunk in batched(special_source_ids, 500):
                    placeholders = ",".join("?" for _ in chunk)
                    for rid, cand_norm in connection.execute(
                        f"SELECT id, source_norm FROM tm_entries"
                        f" WHERE id IN ({placeholders}) AND {_FEW_SHOT_ELIGIBLE}",
                        (*chunk, sql_terms, sql_terms, sql_game, sql_game),
                    ):
                        c_grams = _casefold_grams(cand_norm)
                        inter = len(q_grams & c_grams)
                        if inter:
                            score = inter / (len(q_grams) + len(c_grams) - inter)
                            scored_special.append((score, rid))
                scored_special.sort(key=lambda item: (-item[0], item[1]))
                special_ids = [rid for _score, rid in scored_special[:_FEW_SHOT_CANDIDATE_LIMIT]]

        # 2. Short query (<3 casefolded chars): 1-char sources have no n-grams in
        # Rust few_shot; 2-char sources (including single-char expansions like "ß"->"ss")
        # have one bigram, so ordering shortest source_norm first keeps every candidate
        # able to reach the 0.35 Jaccard threshold inside LIMIT.
        if len(norm_cf) < 3:
            if len(norm_cf) < 2:
                return sorted(set(exact_ids + special_ids)), False
            if norm_cf.isascii() or _is_caseless_non_ascii(norm_cf):
                pattern = f"%{_escape_like(norm_cf)}%"
                like_ids = [
                    row[0]
                    for row in connection.execute(
                        f"SELECT id FROM tm_entries"
                        f" WHERE direction = ? AND {_FEW_SHOT_ELIGIBLE}"
                        f" AND source_norm LIKE ? ESCAPE '!'"
                        f" ORDER BY length(source_norm) ASC, use_count DESC, updated_at DESC, id ASC LIMIT ?",
                        (direction, sql_terms, sql_terms, sql_game, sql_game, pattern, _FEW_SHOT_CANDIDATE_LIMIT),
                    )
                ]
            else:
                like_ids = []
                cursor = connection.execute(
                    f"SELECT id, source_norm FROM tm_entries"
                    f" WHERE direction = ? AND {_FEW_SHOT_ELIGIBLE}"
                    f" ORDER BY length(source_norm) ASC, use_count DESC, updated_at DESC, id ASC",
                    (direction, sql_terms, sql_terms, sql_game, sql_game),
                )
                for rid, candidate_norm in cursor:
                    if norm_cf in candidate_norm.casefold():
                        like_ids.append(rid)
                        if len(like_ids) >= _FEW_SHOT_CANDIDATE_LIMIT:
                            break
            return sorted(set(exact_ids + special_ids + like_ids)), False

        # 3. Repeated-char queries of length >= 3 (e.g. "好好好" -> 2 unique grams) can
        # match a 2-char stored entry ("好好", 1 bigram, Jaccard = 0.50 >= 0.35) that
        # has zero FTS5 trigrams. Recall those 2-char entries directly.
        bigram_ids: list[int] = []
        if len(set(norm_cf)) == 1:
            pair = norm_cf[:2]
            if pair.isascii() or _is_caseless_non_ascii(pair):
                bigram_ids = [
                    row[0]
                    for row in connection.execute(
                        f"SELECT id FROM tm_entries"
                        f" WHERE direction = ? AND {_FEW_SHOT_ELIGIBLE}"
                        f" AND length(source_norm) = 2 AND source_norm LIKE ? ESCAPE '!'"
                        f" ORDER BY use_count DESC, updated_at DESC, id ASC LIMIT ?",
                        (direction, sql_terms, sql_terms, sql_game, sql_game, _escape_like(pair), _FEW_SHOT_CANDIDATE_LIMIT),
                    )
                ]
            else:
                for rid, cand_norm in connection.execute(
                    f"SELECT id, source_norm FROM tm_entries"
                    f" WHERE direction = ? AND {_FEW_SHOT_ELIGIBLE} AND length(source_norm) = 2"
                    f" ORDER BY use_count DESC, updated_at DESC, id ASC",
                    (direction, sql_terms, sql_terms, sql_game, sql_game),
                ):
                    if cand_norm.casefold() == pair:
                        bigram_ids.append(rid)
                        if len(bigram_ids) >= _FEW_SHOT_CANDIDATE_LIMIT:
                            break

        # 4. Long query (>=3 chars): look up source_text-only trigram document
        # frequencies via fts5vocab(tm_fts, col) so target_text never crowds out
        # source_text, and select rarest trigrams across positional strata so
        # one rare clause cannot starve the rest of a long sentence.
        trigrams = _trigrams_unique(norm)
        seen_tri = set(trigrams)
        if norm_cf != norm.lower():
            for t in _trigrams_unique(norm_cf):
                if t not in seen_tri:
                    seen_tri.add(t)
                    trigrams.append(t)
        stripped = source.strip()
        if stripped != norm:
            for t in _trigrams_unique(stripped):
                if t not in seen_tri:
                    seen_tri.add(t)
                    trigrams.append(t)
        if not trigrams:
            return sorted(set(exact_ids + special_ids + bigram_ids)), False
        missing = [t for t in trigrams if t not in df_cache]
        for chunk in batched(missing, 500):
            placeholders = ",".join("?" for _ in chunk)
            found_df = dict(
                connection.execute(
                    f"SELECT term, doc FROM tm_fts_v WHERE col = 'source_text' AND term IN ({placeholders})",
                    chunk,
                ).fetchall()
            )
            for t in chunk:
                df_cache[t] = found_df.get(t, 0)
        present = [t for t in trigrams if df_cache[t] > 0]
        if not present:
            return sorted(set(exact_ids + special_ids + bigram_ids)), False
        chosen = _select_stratified_trigrams(present, df_cache)
        fts_sql = (
            f"SELECT f.rowid FROM tm_fts f CROSS JOIN tm_entries e ON e.id = f.rowid"
            f" WHERE tm_fts MATCH ? AND e.direction = ? AND {_FEW_SHOT_ELIGIBLE_E}"
            f" ORDER BY bm25(tm_fts) LIMIT ?"
        )
        expr = "source_text : (" + " OR ".join(_fts_quote(t) for t in chosen) + ")"
        fts_ids = [
            row[0]
            for row in connection.execute(
                fts_sql,
                (expr, direction, sql_terms, sql_terms, sql_game, sql_game, _FEW_SHOT_CANDIDATE_LIMIT),
            )
        ]
        # Bounded second pass if the first stratified batch yielded fewer than 3
        # eligible hits (e.g. chosen low-df trigrams belonged to stale or
        # other-direction rows) and additional present trigrams remain unqueried.
        if len(fts_ids) < TM_FEW_SHOT_MAX_REFERENCES and len(chosen) < len(present):
            chosen_set = set(chosen)
            remaining = [t for t in present if t not in chosen_set]
            # If pass 1 returned zero eligible rows (e.g. a stale r0 exact entry
            # monopolized all doc=1 trigrams), jump past that df floor first.
            if not fts_ids:
                max_failed_df = max(df_cache[t] for t in chosen)
                higher_df = [t for t in remaining if df_cache[t] > max_failed_df]
                second_pool = higher_df if higher_df else remaining
            else:
                second_pool = remaining
            second = _select_stratified_trigrams(second_pool, df_cache)
            if second:
                expr2 = "source_text : (" + " OR ".join(_fts_quote(t) for t in second) + ")"
                fts_ids.extend(
                    row[0]
                    for row in connection.execute(
                        fts_sql,
                        (expr2, direction, sql_terms, sql_terms, sql_game, sql_game, _FEW_SHOT_CANDIDATE_LIMIT),
                    )
                )
        return sorted(set(exact_ids + special_ids + bigram_ids + fts_ids)), True

    def _few_shot_fallback_candidates(
        self,
        connection: sqlite3.Connection,
        source: str,
        direction: str,
        terms: str | None,
        game: str | None,
    ) -> list[int]:
        """Bounded non-stale scan used only when Rust returns zero valid references
        from FTS5 candidates despite query trigrams existing in the index."""
        norm = _keys(source)["source_norm"]
        q_grams = _casefold_grams(norm)
        if not q_grams:
            return []
        sql_terms = terms if isinstance(terms, str) else None
        sql_game = game if isinstance(game, str) else None
        scored_fb: list[tuple[float, int]] = []
        for rid, cand_norm in connection.execute(
            f"SELECT id, source_norm FROM tm_entries"
            f" WHERE direction = ? AND {_FEW_SHOT_ELIGIBLE}"
            f" ORDER BY use_count DESC, updated_at DESC, id ASC LIMIT ?",
            (direction, sql_terms, sql_terms, sql_game, sql_game, _FEW_SHOT_FALLBACK_SCAN_LIMIT),
        ):
            c_grams = _casefold_grams(cand_norm)
            inter = len(q_grams & c_grams)
            if inter:
                score = inter / (len(q_grams) + len(c_grams) - inter)
                if score >= 0.35:
                    scored_fb.append((score, rid))
        scored_fb.sort(key=lambda item: (-item[0], item[1]))
        return [rid for _score, rid in scored_fb[:_FEW_SHOT_CANDIDATE_LIMIT]]

    @staticmethod
    def _dispatch_few_shot_single(entries: list[dict[str, Any]], query: dict[str, Any]) -> list[dict]:
        """Rank one query's candidate pool in Rust without hitting the 10k wire cap."""
        if len(entries) <= MAX_TM_ENTRIES:
            return _dispatch("few_shot", entries=entries, queries=[query])[0]
        target_limit = min(int(query.get("limit", TM_FEW_SHOT_MAX_REFERENCES)), TM_FEW_SHOT_MAX_REFERENCES)
        if target_limit <= 0:
            return _dispatch("few_shot", entries=[], queries=[query])[0]
        cur_terms = query.get("current_terms_db_revision")
        cur_game = query.get("current_game_version")

        def is_known_stale(item: dict[str, Any]) -> bool:
            e_terms = item.get("terms_db_revision")
            e_game = item.get("game_version")
            return (
                (cur_terms is not None and e_terms is not None and cur_terms != e_terms)
                or (cur_game is not None and e_game is not None and cur_game != e_game)
            )

        def is_verified_fresh(item: dict[str, Any]) -> bool:
            e_terms = item.get("terms_db_revision")
            e_game = item.get("game_version")
            if cur_terms is None or e_terms is None or cur_terms != e_terms:
                return False
            return (cur_game is None and e_game is None) or (
                cur_game is not None and e_game is not None and cur_game == e_game
            )

        def same_pair_beats(
            cand: tuple[int, dict[str, Any]],
            prev: tuple[int, dict[str, Any]],
        ) -> bool:
            c_idx, c_item = cand
            b_idx, b_item = prev
            c_fresh = 0 if is_verified_fresh(c_item) else 1
            b_fresh = 0 if is_verified_fresh(b_item) else 1
            if c_fresh != b_fresh:
                return c_fresh < b_fresh
            if c_item["use_count"] != b_item["use_count"]:
                return c_item["use_count"] > b_item["use_count"]
            c_inst = _instant_key(c_item["updated_at"])
            b_inst = _instant_key(b_item["updated_at"])
            if c_inst != b_inst:
                return c_inst > b_inst
            return c_idx < b_idx

        # Exact multi-round greedy selection using Rust's own limit=1 and
        # max_total_scalars=remaining_budget: mathematically identical to a
        # single full-table Rust few_shot call with zero Python re-ranking.
        selected: list[dict] = []
        chosen_keys: set[tuple[str, str]] = set()
        remaining_budget = _FEW_SHOT_MAX_TOTAL_SCALARS
        round_query = dict(query, limit=1)
        for _ in range(target_limit):
            if remaining_budget <= 0:
                break
            config = {"max_total_scalars": remaining_budget}
            eligible = (
                entries
                if not chosen_keys
                else [
                    item
                    for item in entries
                    if (item["source_text"].strip().casefold(), item["target_text"].strip().casefold())
                    not in chosen_keys
                ]
            )
            if not eligible:
                break
            if len(eligible) <= MAX_TM_ENTRIES:
                winner = _dispatch("few_shot", entries=eligible, queries=[round_query], config=config)[0]
            else:
                round_winners: list[tuple[int, dict[str, Any]]] = []
                offset = 0
                for chunk in batched(eligible, MAX_TM_ENTRIES):
                    chunk_list = list(chunk)
                    hits = _dispatch("few_shot", entries=chunk_list, queries=[round_query], config=config)[0]
                    if hits:
                        win_pair = (hits[0]["source"], hits[0]["target"])
                        best_cand: tuple[int, dict[str, Any]] | None = None
                        for local_idx, item in enumerate(chunk_list):
                            if (item["source_text"], item["target_text"]) != win_pair or is_known_stale(item):
                                continue
                            cand = (offset + local_idx, item)
                            if best_cand is None or same_pair_beats(cand, best_cand):
                                best_cand = cand
                        if best_cand is not None:
                            round_winners.append(best_cand)
                    offset += len(chunk_list)
                if not round_winners:
                    break
                round_pool = [item for _idx, item in round_winners]
                winner = _dispatch("few_shot", entries=round_pool, queries=[round_query], config=config)[0]
            if not winner:
                break
            best = winner[0]
            selected.append(best)
            chosen_keys.add((best["source"].strip().casefold(), best["target"].strip().casefold()))
            remaining_budget -= len(best["source"]) + len(best["target"])
        return selected

    def few_shot_batch(self, sources: Sequence[str], direction: str, terms: str | None,
                       game: str | None, limit: int = TM_FEW_SHOT_MAX_REFERENCES) -> list[list[dict]]:
        """One SQLite snapshot for all requested read-only model examples."""
        if not sources:
            return []
        if not all(isinstance(text, str) for text in sources):
            raise TmError("tm_invalid_content")
        unique_sources = list(dict.fromkeys(sources))
        eff_limit = min(limit, TM_FEW_SHOT_MAX_REFERENCES)
        if self._fts_pending:
            self._try_migrate_fts()
        results_by_source: dict[str, list[dict]] = {}
        with self._read_connection() as connection:
            if connection is None or direction not in TM_DIRECTION_VALUES:
                for text in unique_sources:
                    query = {
                        "source": text,
                        "direction": direction,
                        "current_terms_db_revision": terms,
                        "current_game_version": game,
                        "limit": eff_limit,
                    }
                    results_by_source[text] = self._dispatch_few_shot_single([], query)
                return [list(results_by_source[text]) for text in sources]

            revision = self.reference_revision()
            connection.execute("BEGIN")
            if self._fts_pending:
                sql_terms = terms if isinstance(terms, str) else None
                sql_game = game if isinstance(game, str) else None
                fallback_entries = [
                    _portable(row)
                    for row in connection.execute(
                        f"SELECT * FROM tm_entries"
                        f" WHERE direction = ? AND {_FEW_SHOT_ELIGIBLE} ORDER BY id ASC",
                        (direction, sql_terms, sql_terms, sql_game, sql_game),
                    )
                ]
                for text in unique_sources:
                    query = {
                        "source": text,
                        "direction": direction,
                        "current_terms_db_revision": terms,
                        "current_game_version": game,
                        "limit": eff_limit,
                    }
                    results_by_source[text] = self._dispatch_few_shot_single(fallback_entries, query)
                return [list(results_by_source[text]) for text in sources]

            if all(_is_caseless_non_ascii(text.strip()) for text in unique_sources if text.strip()):
                special_ids: tuple[int, ...] = ()
            else:
                _, special_by_dir = self._special_casefold_state(connection, revision)
                special_ids = special_by_dir.get(direction, ())
            df_cache: dict[str, int] = {}
            per_source_ids: dict[str, list[int]] = {}
            per_source_has_present: dict[str, bool] = {}
            union_ids: set[int] = set()
            for text in unique_sources:
                cands, has_present = self._few_shot_candidates(
                    connection, text, direction, terms, game, df_cache, special_ids,
                )
                per_source_ids[text] = cands
                per_source_has_present[text] = has_present
                union_ids.update(cands)
            rows_by_id: dict[int, dict[str, Any]] = {}

            def load_rows(ids: Iterable[int]) -> None:
                missing_ids = sorted(rid for rid in ids if rid not in rows_by_id)
                for chunk in batched(missing_ids, 500):
                    placeholders = ",".join("?" for _ in chunk)
                    for row in connection.execute(
                        f"SELECT * FROM tm_entries WHERE id IN ({placeholders}) ORDER BY id",
                        chunk,
                    ):
                        rows_by_id[row["id"]] = _portable(row)

            load_rows(union_ids)

            # Rank each unique query strictly against its own candidates. Only if
            # Rust returns zero valid references despite query trigrams existing
            # in the index do we run the bounded non-stale fallback scan.
            for text in unique_sources:
                query = {
                    "source": text,
                    "direction": direction,
                    "current_terms_db_revision": terms,
                    "current_game_version": game,
                    "limit": eff_limit,
                }
                cands = per_source_ids[text]
                hits = self._dispatch_few_shot_single([rows_by_id[rid] for rid in cands], query)
                if not hits and eff_limit > 0 and per_source_has_present[text]:
                    fb_ids = self._few_shot_fallback_candidates(connection, text, direction, terms, game)
                    if fb_ids:
                        load_rows(fb_ids)
                        merged_ids = sorted(set(cands) | set(fb_ids))
                        hits = self._dispatch_few_shot_single([rows_by_id[rid] for rid in merged_ids], query)
                results_by_source[text] = hits
        return [list(results_by_source[text]) for text in sources]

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
            self._write_version,
            _sig(self.path),
            _sig(self.path.with_name(self.path.name + "-wal")),
        )

    def classify_segments_for_tm(
        self,
        segments: Iterable[str | Mapping[str, object]],
        direction: str,
        *,
        current_terms_db_revision: str | None = None,
        current_game_version: str | None = None,
    ) -> list[TmSegmentClassification]:
        items = [{"source": s} if isinstance(s, str) else s for s in segments]
        if not all(isinstance(s, Mapping) for s in items):
            raise TmError("tm_invalid_content")
        sources = [s.get("source", s.get("source_text")) for s in items]
        queries = []
        for i, item in enumerate(items):
            queries.append({
                "source": sources[i], "direction": direction, "limit": 1,
                "prev_source": item.get("prev_source", sources[i - 1] if i else None),
                "next_source": item.get("next_source", sources[i + 1] if i + 1 < len(items) else None),
                "prev_unhashable": item.get("prev_unhashable", False),
                "next_unhashable": item.get("next_unhashable", False),
                "current_terms_db_revision": current_terms_db_revision, "current_game_version": current_game_version,
            })
        found = self._lookup(queries, direction)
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

    # -- portable files ----------------------------------------------------

    def export_tm_json(self) -> TmExport:
        """Preserve lookup tie order. Never replace a backup if all rows were skipped."""
        self._require_usable()
        rows = self._rows("SELECT * FROM tm_entries ORDER BY id ASC")
        return _serialize_rows(rows, self._clock())

    def import_tm_json_bytes(self, data: bytes, *, replace: bool = False) -> TmTransfer:
        try:
            incoming = _parse(data)
            result = TmTransfer(len(incoming))
        except TmError as error:
            # A partial backup must never be used to replace a whole library.
            if replace or error.code != "tm_invalid_content":
                raise
            incoming, result = _legacy_import(data)
        self._require_usable()
        if result.skipped and not incoming:
            return result
        with self._write_transaction() as connection:
            if replace:
                connection.execute("DELETE FROM tm_entries")
            for entry in incoming:
                keys = _keys(entry["source_text"])
                row = None if replace else _candidate(connection, entry, keys)
                if row is not None:
                    entry = _dispatch("merge_pair", existing=_portable(row), incoming=entry)
                _save(
                    connection,
                    entry,
                    keys,
                    row["id"] if row else None,
                    text_changed=(
                        row is None
                        or row["source_text"] != entry["source_text"]
                        or row["target_text"] != entry["target_text"]
                    ),
                )
            _check_export(connection, self._clock())
        return result


def _matches(entries: list[TmEntry], queries: list[dict]) -> list[list[TmMatch]]:
    # A full store plus virtual legacy paragraphs can exceed the wire cap.
    # Only each chunk's winners can win overall. Let Rust rank those too.
    if len(entries) > MAX_TM_ENTRIES:
        winners = [[] for _ in queries]
        for chunk in batched(entries, MAX_TM_ENTRIES):
            for group, hits in zip(winners, _matches(list(chunk), queries), strict=True):
                group.extend(hit.entry for hit in hits)
        return [_matches(group, [query])[0] for group, query in zip(winners, queries, strict=True)]
    wire = [_portable(vars(e)) for e in entries]
    result = []
    for chunk in batched(queries, MAX_TM_ENTRIES):
        for hits in _dispatch("lookup", entries=wire, queries=chunk):
            result.append([
                TmMatch(entry=entries[hit.pop("entry_index")],
                        stale_reasons=tuple(hit.pop("stale_reasons")), **hit)
                for hit in hits
            ])
    return result


def export_tm_file(memory: TranslationMemory, path: Path) -> TmTransfer:
    """Writes the canonical file to a path the person chose, atomically."""
    data, result = memory.export_tm_json()
    if data is not None:
        write_tm_file_atomically(Path(path), data)
    return result


def _bounded_limit(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_LOOKUP_LIMIT:
        raise TmError("tm_invalid_content", "limit")
    return value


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
    return (None, True) if len(text) > SOURCE_SCALARS[1] or _UNUSABLE.search(text) else (text, False)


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
