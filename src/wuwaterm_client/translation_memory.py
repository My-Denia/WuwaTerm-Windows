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
from collections import OrderedDict, defaultdict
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
_FEW_SHOT_CANDIDATE_LIMIT: Final = 50
_FEW_SHOT_MAX_TOTAL_SCALARS: Final = 1_200
_FEW_SHOT_ELIGIBLE: Final = (
    "e.direction = ? AND length(e.source_text) <= 400 AND length(e.target_text) <= 400"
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
_ENTRY_FIELDS = tuple(field.name for field in fields(TmEntry))
_ENTRY_SELECT = ", ".join(f"e.{k}" for k in _ENTRY_FIELDS)


def _to_entry(row: sqlite3.Row) -> TmEntry:
    return TmEntry(*(row[k] for k in _ENTRY_FIELDS))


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
            code = int(escape.removeprefix(r"\u"), 16)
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
  updated_at TEXT NOT NULL,
  source_fold TEXT,
  target_fold TEXT
)
"""
_LEGACY_ENTRIES_TABLE = _ENTRIES_TABLE.replace(",\n  source_fold TEXT,\n  target_fold TEXT", "")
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
_UNFOLDED_INDEX = (
    "CREATE INDEX IF NOT EXISTS tm_entries_unfolded ON tm_entries (id)"
    " WHERE source_fold IS NULL OR target_fold IS NULL"
)
_FTS_TABLE = """
CREATE VIRTUAL TABLE IF NOT EXISTS tm_fts USING fts5(
  source_fold, target_fold,
  content='tm_entries', content_rowid='id',
  tokenize='trigram case_sensitive 1',
  detail='column'
)
"""
_FTS_VOCAB_TABLE = "CREATE VIRTUAL TABLE IF NOT EXISTS tm_fts_v USING fts5vocab(tm_fts, col)"
_FTS_TRIGGER_AI = """
CREATE TRIGGER IF NOT EXISTS tm_entries_ai AFTER INSERT ON tm_entries BEGIN
  INSERT INTO tm_fts(rowid, source_fold, target_fold)
  VALUES (new.id, new.source_fold, new.target_fold);
END
"""
_FTS_TRIGGER_AD = """
CREATE TRIGGER IF NOT EXISTS tm_entries_ad AFTER DELETE ON tm_entries BEGIN
  INSERT INTO tm_fts(tm_fts, rowid, source_fold, target_fold)
  VALUES ('delete', old.id, old.source_fold, old.target_fold);
END
"""
_FTS_TRIGGER_AU = """
CREATE TRIGGER IF NOT EXISTS tm_entries_au
AFTER UPDATE OF source_fold, target_fold ON tm_entries
WHEN old.source_fold IS NOT new.source_fold OR old.target_fold IS NOT new.target_fold
BEGIN
  INSERT INTO tm_fts(tm_fts, rowid, source_fold, target_fold)
  VALUES ('delete', old.id, old.source_fold, old.target_fold);
  INSERT INTO tm_fts(rowid, source_fold, target_fold)
  VALUES (new.id, new.source_fold, new.target_fold);
END
"""
_FTS_TRIGGER_AU_RAW = """
CREATE TRIGGER IF NOT EXISTS tm_entries_au_raw
AFTER UPDATE OF source_text, target_text ON tm_entries
WHEN (old.source_text IS NOT new.source_text AND old.source_fold IS new.source_fold AND new.source_fold IS NOT NULL AND lower(new.source_text) IS NOT new.source_fold)
  OR (old.target_text IS NOT new.target_text AND old.target_fold IS new.target_fold AND new.target_fold IS NOT NULL AND lower(new.target_text) IS NOT new.target_fold)
BEGIN
  UPDATE tm_entries SET
    source_fold = CASE WHEN old.source_text IS NOT new.source_text AND old.source_fold IS new.source_fold AND lower(new.source_text) IS NOT new.source_fold THEN NULL ELSE source_fold END,
    target_fold = CASE WHEN old.target_text IS NOT new.target_text AND old.target_fold IS new.target_fold AND lower(new.target_text) IS NOT new.target_fold THEN NULL ELSE target_fold END
  WHERE id = new.id;
END
"""
_FTS_TRIGGER_NAMES: Final = {"tm_entries_ai", "tm_entries_ad", "tm_entries_au", "tm_entries_au_raw"}


def _fts_quote(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def _trigrams_unique(text: str) -> list[str]:
    return list(dict.fromkeys(text[i:i + 3] for i in range(len(text) - 2)))


def _cover_trigrams(text: str) -> list[str]:
    """Non-overlapping trigrams plus final trigram covering the whole substring."""
    tokens = [text[i:i + 3] for i in range(0, len(text) - 2, 3)]
    tokens.append(text[-3:])
    return list(dict.fromkeys(tokens))


def _select_stratified_trigrams(
    present: Sequence[str],
    df_cache: Mapping[str, int],
) -> list[str]:
    """Pick the rarest trigrams evenly across positional strata of the query.

    Prevents a single rare clause from consuming the whole trigram budget and
    starving other clauses of a long query.
    """
    n = len(present)
    strata, per_stratum = _FEW_SHOT_STRATA, _FEW_SHOT_PER_STRATUM
    max_total = strata * per_stratum
    if n <= max_total:
        return list(present)
    chosen: list[str] = []
    for idx in range(strata):
        bucket = present[idx * n // strata:(idx + 1) * n // strata]
        chosen.extend(sorted(bucket, key=lambda t: (df_cache[t], t))[:per_stratum])
    return chosen


def _instant_key(value: str) -> str:
    """Match Rust ``schema::instant`` for RFC 3339 UTC timestamp tie-breaking."""
    utc = value.rstrip("Z")
    return utc.rstrip("0").rstrip(".") if "." in utc else utc


def _candidate(connection: sqlite3.Connection, entry: dict, keys: dict) -> sqlite3.Row | None:
    # Use the expression index as stored, including its NULL convention.
    return connection.execute(
        "SELECT * FROM tm_entries WHERE direction = :direction AND source_hash = :source_hash"
        " AND COALESCE(prev_source_hash, '') = COALESCE(:prev_source_hash, '')"
        " AND COALESCE(next_source_hash, '') = COALESCE(:next_source_hash, '')"
        " AND target_text = :target_text", entry | keys,
    ).fetchone()


_COLUMNS = (*_ENTRY_KEYS, "source_hash", "source_norm", "source_masked", "source_fold", "target_fold")
_META_COLUMNS = tuple(k for k in _COLUMNS if k not in ("source_text", "target_text", "source_fold", "target_fold"))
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
    base = entry | keys
    values = base | {
        "source_fold": entry["source_text"].casefold(),
        "target_fold": entry["target_text"].casefold(),
    }
    if row_id is None:
        row_id = connection.execute(_INSERT, values).lastrowid
    else:
        connection.execute(_UPDATE if text_changed else _UPDATE_META, dict(values, id=row_id))
        if text_changed and (not entry["source_text"].isascii() or not entry["target_text"].isascii()):
            connection.execute(
                "UPDATE tm_entries SET source_fold = :source_fold, target_fold = :target_fold"
                " WHERE id = :id AND (source_fold IS NULL OR target_fold IS NULL)",
                dict(values, id=row_id),
            )
    return TmEntry(id=row_id, **base)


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
    the previous state. The manager keeps its temporary row map on a dedicated
    connection, with no read transaction open between page requests.
    """

    def __init__(self, path: Path | None = None, *, clock: Callable[[], str] = tm_now) -> None:
        self.path = Path(path) if path is not None else default_tm_path()
        self._clock = clock
        self._write_version = 0
        self._legacy_split_cache = None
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
            connection.execute("PRAGMA mmap_size = 0")
        except sqlite3.Error:
            connection.close()
            raise
        return connection

    def _verify_existing(self) -> Literal["empty", "needs_fts", "ready"]:
        try:
            with contextlib.closing(self._connect()) as connection:
                schema = self._schema(connection)
                if not schema:
                    return "empty"
                return "needs_fts" if self._ensure_fts(connection, schema, apply=False) else "ready"
        except sqlite3.Error as exc:
            raise TmError("tm_unreadable", type(exc).__name__) from None

    def _try_migrate_fts(self) -> None:
        """Leave locked and read-only v1 files readable until migration succeeds."""
        if self._fts_pending and self.usable and self.path.exists():
            try:
                with self._write_transaction(busy_timeout_ms=0):
                    pass
            except TmError as exc:
                if exc.code not in ("tm_store_error", "tm_unavailable"):
                    raise
            except OSError:
                pass

    def _sync_unfolded(self, db: sqlite3.Connection) -> bool:
        """Backfill NULL fold columns from external raw SQL writes; True if any remain."""
        probe = "SELECT 1 FROM tm_entries WHERE source_fold IS NULL OR target_fold IS NULL LIMIT 1"
        if db.execute(probe).fetchone() is None:
            return False
        try:
            with self._write_transaction(busy_timeout_ms=0) as conn:
                rows = conn.execute(
                    "SELECT id, source_text, target_text FROM tm_entries WHERE source_fold IS NULL OR target_fold IS NULL"
                ).fetchall()
                if rows:
                    conn.executemany(
                        "UPDATE tm_entries SET source_fold = ?, target_fold = ? WHERE id = ?",
                        [(r["source_text"].casefold(), r["target_text"].casefold(), r["id"]) for r in rows],
                    )
        except (TmError, OSError):
            return True
        return db.execute(probe).fetchone() is not None

    @staticmethod
    def _ensure_fts(connection: sqlite3.Connection, schema: dict, *, apply: bool) -> bool:
        """Check (apply=False) or apply (apply=True) folded-column + FTS5 cs=1 migration."""
        cols = {r[1] for r in connection.execute("PRAGMA table_info(tm_entries)")}
        missing_cols = [c for c in ("source_fold", "target_fold") if cols and c not in cols]
        indexes, tables, triggers = schema["index"], schema["table"], schema["trigger"]
        stmts = [f"ALTER TABLE tm_entries ADD COLUMN {c} TEXT" for c in missing_cols]
        if "tm_entries_unicode" in indexes:
            stmts.append("DROP INDEX tm_entries_unicode")
        for name, ddl in (
            ("tm_entries_dir_updated", _DIR_UPDATED_INDEX),
            ("tm_entries_updated", _UPDATED_INDEX),
            ("tm_entries_unfolded", _UNFOLDED_INDEX),
        ):
            if name not in indexes:
                stmts.append(ddl)
        fts_sql = tables.get("tm_fts", "").lower()
        rebuild = bool(missing_cols) or "source_fold" not in fts_sql or "case_sensitive 1" not in fts_sql or (
            not _FTS_TRIGGER_NAMES <= triggers.keys() or "source_fold" not in triggers.get("tm_entries_au", "").lower()
        )
        vocab_ok = not rebuild and "col" in tables.get("tm_fts_v", "").lower()
        if not vocab_ok and "tm_fts_v" in tables:
            stmts.append("DROP TABLE tm_fts_v")
        if rebuild:
            if "tm_fts" in tables:
                stmts.append("DROP TABLE tm_fts")
            stmts.extend(f"DROP TRIGGER {n}" for n in _FTS_TRIGGER_NAMES if n in triggers)
            stmts.append(_FTS_TABLE)
        if not vocab_ok:
            stmts.append(_FTS_VOCAB_TABLE)
        if not apply:
            return bool(stmts or rebuild)
        for stmt in stmts:
            connection.execute(stmt)
        if rebuild:
            dirty = [
                (sf, tf, rid)
                for rid, s, t, cur_sf, cur_tf in connection.execute(
                    "SELECT id, source_text, target_text, source_fold, target_fold FROM tm_entries"
                )
                if ((sf := s.casefold()), (tf := t.casefold())) != (cur_sf, cur_tf)
            ]
            if dirty:
                connection.executemany("UPDATE tm_entries SET source_fold = ?, target_fold = ? WHERE id = ?", dirty)
            for trigger in (_FTS_TRIGGER_AI, _FTS_TRIGGER_AD, _FTS_TRIGGER_AU, _FTS_TRIGGER_AU_RAW):
                connection.execute(trigger)
            connection.execute("INSERT INTO tm_fts(tm_fts) VALUES('rebuild')")
        return True

    @contextlib.contextmanager
    def _write_transaction(
        self,
        *,
        preserve_empty_legacy: bool = False,
        busy_timeout_ms: int = 5000,
    ) -> Iterator[sqlite3.Connection]:
        prior_cache = self._legacy_split_cache if preserve_empty_legacy else None
        prior_rev = self.reference_revision() if prior_cache is not None else None
        self._legacy_split_cache = None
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
                schema = self._schema(connection)
                if not schema:
                    connection.execute(_SCHEMA_TABLE)
                    connection.execute(_ENTRIES_TABLE)
                    connection.executemany("INSERT INTO tm_schema (key, value) VALUES (?, ?)", [
                        ("format", TM_FORMAT), ("schema_version", str(TM_SCHEMA_VERSION)),
                    ])
                for ddl in (_CANDIDATE_INDEX, _NORM_INDEX, _MASK_INDEX, _MULTILINE_INDEX):
                    connection.execute(ddl)
                self._ensure_fts(connection, schema, apply=True)
                yield connection
        except BaseException:
            self._write_version = prev_version
            if prior_cache is not None:
                self._legacy_split_cache = prior_cache
            raise
        self._fts_pending = False
        if prior_cache is not None:
            (cached_dir, cached_rev), cached_entries = prior_cache
            if not cached_entries and cached_rev == prior_rev:
                self._legacy_split_cache = (cached_dir, self.reference_revision()), []

    @staticmethod
    def _schema(connection: sqlite3.Connection) -> dict:
        objects = connection.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'"
        ).fetchall()
        schema = defaultdict(dict)
        if not objects:
            return schema
        for kind, name, sql in objects:
            schema[kind][name] = sql or ""
        tables = schema["table"]
        if "tm_schema" not in tables:
            raise TmError("tm_schema_mismatch", "not a translation memory")
        meta = dict(connection.execute("SELECT key, value FROM tm_schema"))
        if not meta:
            # Older clients committed DDL before inserting metadata. Only finish
            # our own empty schema, never adopt foreign tables or unversioned data.
            known = {sql.strip().replace(" IF NOT EXISTS", "") for sql in (
                _SCHEMA_TABLE, _ENTRIES_TABLE, _LEGACY_ENTRIES_TABLE,
                _CANDIDATE_INDEX, _NORM_INDEX, _MASK_INDEX, _MULTILINE_INDEX,
            )}
            if all(isinstance(sql, str) and sql.strip() in known for _, _, sql in objects) and (
                "tm_entries" not in tables or not connection.execute("SELECT 1 FROM tm_entries LIMIT 1").fetchone()
            ):
                return defaultdict(dict)
        if "tm_entries" not in tables or meta.get("format") != TM_FORMAT:
            raise TmError("tm_schema_mismatch", "format")
        if meta.get("schema_version") != str(TM_SCHEMA_VERSION):
            raise TmError("tm_schema_mismatch", f"schema version {meta.get('schema_version')!r}")
        return schema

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
        rows = self._rows(f"SELECT {_ENTRY_SELECT} FROM tm_entries e WHERE e.id = ?", (int(entry_id),))
        return _to_entry(rows[0]) if rows else None

    def sources_for_target(self, target: str, direction: str) -> list[str]:
        """Reverse lookup for a selected translation, without loading the whole memory."""
        rows = self._rows(
            "SELECT source_text FROM tm_entries WHERE direction = ? AND target_text = ? "
            "ORDER BY updated_at DESC, id DESC LIMIT 5",
            (direction, target),
        )
        return [row[0] for row in rows]

    @staticmethod
    def _fts_plan_query(db: sqlite3.Connection, needle: str) -> tuple[bool, bool, str]:
        """Return (empty, use_fts, expr) via O(1) tm_fts_v lookup for len >= 3."""
        if len(needle) < 3:
            return False, False, ""
        trigrams = _cover_trigrams(needle)
        placeholders = ",".join("?" for _ in trigrams)
        counts: dict[str, int] = {}
        for term, doc in db.execute(f"SELECT term, doc FROM tm_fts_v WHERE term IN ({placeholders})", trigrams):
            counts[term] = counts.get(term, 0) + doc
        min_df = min(counts.get(t, 0) for t in trigrams)
        if min_df == 0:
            return True, False, ""
        use_fts = min_df <= ManagerRows._FTS_CAP
        return False, use_fts, (" AND ".join(map(_fts_quote, trigrams)) if use_fts else "")

    @staticmethod
    def _filter_sql(
        columns: str, needle: str, direction: str | None, *,
        use_fts: bool = False, expr: str = "", bound: str = "", indexed: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        conds, params = [], {}
        if use_fts:
            conds.append("tm_fts MATCH :expr")
            params["expr"] = expr
        if direction is not None:
            conds.append("e.direction = :direction")
            params["direction"] = direction
        if bound:
            conds.append(bound)
        if needle:
            conds.append("(instr(e.source_fold, :q) > 0 OR instr(e.target_fold, :q) > 0)")
            params["q"] = needle
        src = (
            f"SELECT {columns} FROM tm_fts f CROSS JOIN tm_entries e ON e.id = f.rowid" if use_fts else
            f"SELECT {columns} FROM tm_entries e INDEXED BY {'tm_entries_dir_updated' if direction else 'tm_entries_updated'}"
            if indexed else f"SELECT {columns} FROM tm_entries e"
        )
        return (f"{src} WHERE {' AND '.join(conds)}" if conds else src), params

    @staticmethod
    def _scan_fallback(db: sqlite3.Connection, columns: str, needle: str, direction: str | None) -> list[sqlite3.Row]:
        where = " WHERE e.direction = ?" if direction else ""
        rows = db.execute(
            f"SELECT {columns} FROM tm_entries e{where} ORDER BY e.updated_at DESC, e.id DESC",
            (direction,) if direction else (),
        )
        return [r for r in rows if not needle or needle in r["source_text"].casefold() or needle in r["target_text"].casefold()]

    def entries(self, *, query: str | None = None, direction: str | None = None,
                limit: int | None = None) -> list[TmEntry]:
        """Newest first, with the limit applied after exact substring verification."""
        if direction is not None and direction not in TM_DIRECTION_VALUES:
            raise TmError("tm_invalid_content", "direction")
        if query is not None:
            if not isinstance(query, str) or len(query) > 400:
                raise TmError("tm_invalid_content", "query")
            if "\0" in query:
                raise TmError("tm_nul", "query")
            if re.search(r"[\ud800-\udfff]", query):
                raise TmError("tm_surrogate", "query")
        if limit is not None:
            _bounded_limit(limit)
        self._try_migrate_fts()
        needle = (query or "").strip().casefold()
        with self._read_connection() as db:
            if db is None:
                return []
            if needle and (self._fts_pending or self._sync_unfolded(db)):
                matched = self._scan_fallback(db, _ENTRY_SELECT, needle, direction)
                return [_to_entry(r) for r in (matched[:limit] if limit is not None else matched)]
            empty, use_fts, expr = self._fts_plan_query(db, needle)
            if empty:
                return []
            sql, params = self._filter_sql(
                _ENTRY_SELECT, needle, direction,
                use_fts=use_fts, expr=expr, indexed=bool(needle) and not use_fts and limit is not None,
            )
            tail = " ORDER BY e.updated_at DESC, e.id DESC"
            if limit is not None:
                params["limit"] = limit
                tail += " LIMIT :limit"
            return [_to_entry(row) for row in db.execute(sql + tail, params)]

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
        with self._write_transaction(preserve_empty_legacy=single_line) as connection:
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
        with self._write_transaction(preserve_empty_legacy=single_line) as connection:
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
        with self._write_transaction(preserve_empty_legacy=True) as connection:
            cursor = connection.execute("DELETE FROM tm_entries WHERE id = ?", (entry_id,))
            if cursor.rowcount == 0:
                raise KeyError(entry_id)

    def clear(self) -> int:
        """Deletes every entry and returns how many were deleted."""
        self._require_usable()
        with self._write_transaction(preserve_empty_legacy=True) as connection:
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
        entries = [_to_entry(found[i]) for i in sorted(found)]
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

    @staticmethod
    def _fts_few_shot_ids(db: sqlite3.Connection, trigrams: Sequence[str], eligibility: tuple) -> set[int]:
        expr = "source_fold : (" + " OR ".join(map(_fts_quote, trigrams)) + ")"
        return {row[0] for row in db.execute(
            "SELECT f.rowid FROM tm_fts f CROSS JOIN tm_entries e ON e.id = f.rowid"
            f" WHERE tm_fts MATCH ? AND {_FEW_SHOT_ELIGIBLE} ORDER BY bm25(tm_fts) LIMIT ?",
            (expr, *eligibility, _FEW_SHOT_CANDIDATE_LIMIT),
        )}

    def _few_shot_candidates(
        self, db: sqlite3.Connection, source: str, eligibility: tuple,
        df_cache: dict[str, int],
    ) -> tuple[set[int], list[str], int]:
        keys = _keys(source)
        norm, mask = keys["source_norm"], keys["source_masked"]
        if not norm:
            return set(), [], 0
        folded = norm.casefold()
        base = f"SELECT id FROM tm_entries e WHERE {_FEW_SHOT_ELIGIBLE} AND "
        # Exact and numeric hits are uncapped: a verified row may come last.
        # Separate probes keep both composite indexes usable on SQLite.
        ids = {row[0] for row in db.execute(base + "source_norm = ?", (*eligibility, norm))}
        if "\0" in mask:
            ids.update(row[0] for row in db.execute(base + "source_masked = ?", (*eligibility, mask)))

        # A two-character source has just one bigram. Repetitions like 好好好
        # can also pass Rust's threshold against 好好 without sharing a trigram.
        if len(folded) == 2 or (len(folded) > 2 and len(set(folded)) == 1):
            pair = folded[:2]
            repeated = len(folded) > 2
            test = "length(trim(source_fold)) = 2 AND trim(source_fold) = ?" if repeated else "instr(source_fold, ?) > 0"
            ids.update(row[0] for row in db.execute(
                base + test + " ORDER BY length(source_norm), use_count DESC, updated_at DESC, id LIMIT ?",
                (*eligibility, pair, _FEW_SHOT_CANDIDATE_LIMIT),
            ))
        if len(folded) < 3:
            return ids, [], 0

        # Only source-column frequencies count. Preserve first occurrence across
        # normalized and original folded spellings for stratification.
        variants = dict.fromkeys((folded, source.strip().casefold()))
        trigrams = dict.fromkeys(t for variant in variants for t in _trigrams_unique(variant))
        for chunk in batched((t for t in trigrams if t not in df_cache), 500):
            placeholders = ",".join("?" for _ in chunk)
            df_cache.update(dict.fromkeys(chunk, 0))
            df_cache.update(db.execute(
                f"SELECT term, doc FROM tm_fts_v WHERE col = 'source_fold' AND term IN ({placeholders})", chunk,
            ))
        present = [t for t in trigrams if df_cache[t]]
        if not present:
            return ids, [], 0
        chosen = _select_stratified_trigrams(present, df_cache)
        ids.update(self._fts_few_shot_ids(db, chosen, eligibility))
        return ids, [t for t in present if t not in chosen], max(df_cache[t] for t in chosen)

    @staticmethod
    def _dispatch_few_shot_single(entries: list[dict[str, Any]], query: dict[str, Any]) -> list[dict]:
        """Rank one query's candidate pool in Rust without hitting the 10k wire cap."""
        if len(entries) <= MAX_TM_ENTRIES:
            return _dispatch("few_shot", entries=entries, queries=[query])[0]
        target_limit = min(int(query.get("limit", TM_FEW_SHOT_MAX_REFERENCES)), TM_FEW_SHOT_MAX_REFERENCES)
        if target_limit <= 0:
            return _dispatch("few_shot", entries=[], queries=[query])[0]
        cur_terms, cur_game = query.get("current_terms_db_revision"), query.get("current_game_version")

        def stale(item: dict[str, Any]) -> bool:
            et, eg = item.get("terms_db_revision"), item.get("game_version")
            return (cur_terms is not None and et is not None and cur_terms != et) or (
                cur_game is not None and eg is not None and cur_game != eg
            )

        def fresh(item: dict[str, Any]) -> bool:
            et, eg = item.get("terms_db_revision"), item.get("game_version")
            return cur_terms is not None and et == cur_terms and (
                (cur_game is None and eg is None) or (cur_game is not None and eg == cur_game)
            )

        def beats(cand: tuple[int, dict[str, Any]], prev: tuple[int, dict[str, Any]]) -> bool:
            (ci, c), (bi, b) = cand, prev
            c_key = (0 if fresh(c) else 1, -c["use_count"])
            b_key = (0 if fresh(b) else 1, -b["use_count"])
            if c_key != b_key:
                return c_key < b_key
            c_inst, b_inst = _instant_key(c["updated_at"]), _instant_key(b["updated_at"])
            return c_inst > b_inst if c_inst != b_inst else ci < bi

        selected: list[dict] = []
        chosen_keys: set[tuple[str, str]] = set()
        remaining_budget = _FEW_SHOT_MAX_TOTAL_SCALARS
        round_query = dict(query, limit=1)
        for _ in range(target_limit):
            if remaining_budget <= 0:
                break
            config = {"max_total_scalars": remaining_budget}
            eligible = entries if not chosen_keys else [
                item for item in entries
                if (item["source_text"].strip().casefold(), item["target_text"].strip().casefold()) not in chosen_keys
            ]
            if not eligible:
                break
            if len(eligible) <= MAX_TM_ENTRIES:
                winner = _dispatch("few_shot", entries=eligible, queries=[round_query], config=config)[0]
            else:
                round_winners: list[dict[str, Any]] = []
                offset = 0
                for chunk in batched(eligible, MAX_TM_ENTRIES):
                    chunk_list = list(chunk)
                    hits = _dispatch("few_shot", entries=chunk_list, queries=[round_query], config=config)[0]
                    if hits:
                        win_pair = (hits[0]["source"], hits[0]["target"])
                        best_cand: tuple[int, dict[str, Any]] | None = None
                        for local_idx, item in enumerate(chunk_list):
                            if (item["source_text"], item["target_text"]) == win_pair and not stale(item):
                                cand = (offset + local_idx, item)
                                if best_cand is None or beats(cand, best_cand):
                                    best_cand = cand
                        if best_cand is not None:
                            round_winners.append(best_cand[1])
                    offset += len(chunk_list)
                winner = _dispatch("few_shot", entries=round_winners, queries=[round_query], config=config)[0] if round_winners else []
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
        limit = min(limit, TM_FEW_SHOT_MAX_REFERENCES)
        queries = {
            text: {"source": text, "direction": direction, "current_terms_db_revision": terms,
                   "current_game_version": game, "limit": limit}
            for text in dict.fromkeys(sources)
        }
        sql_terms = terms if isinstance(terms, str) else None
        sql_game = game if isinstance(game, str) else None
        eligibility = (direction, sql_terms, sql_terms, sql_game, sql_game)
        self._try_migrate_fts()
        results = {}
        with self._read_connection() as db:
            unfolded = db is not None and not self._fts_pending and self._sync_unfolded(db)
            if db is not None:
                db.execute("BEGIN")
            if db is None or direction not in TM_DIRECTION_VALUES or self._fts_pending or unfolded:
                entries = []
                if db is not None and direction in TM_DIRECTION_VALUES:
                    entries = [_portable(row) for row in db.execute(
                        f"SELECT * FROM tm_entries e WHERE {_FEW_SHOT_ELIGIBLE} ORDER BY id", eligibility,
                    )]
                for text, query in queries.items():
                    results[text] = self._dispatch_few_shot_single(entries, query)
                return [list(results[text]) for text in sources]

            df_cache: dict[str, int] = {}
            candidates = {
                text: self._few_shot_candidates(db, text, eligibility, df_cache)
                for text in queries
            }
            rows = {}

            def load_rows(ids: set[int]) -> None:
                for chunk in batched(sorted(ids.difference(rows)), 500):
                    placeholders = ",".join("?" for _ in chunk)
                    for row in db.execute(f"SELECT * FROM tm_entries WHERE id IN ({placeholders})", chunk):
                        rows[row["id"]] = _portable(row)

            load_rows(set().union(*(ids for ids, _, _ in candidates.values())))
            for text, (ids, remaining, floor) in candidates.items():
                query = queries[text]
                hits = self._dispatch_few_shot_single([rows[i] for i in sorted(ids)], query)
                # Retry empty Rust results, prioritizing higher frequencies.
                # Similar-only hits get one more pass to find stronger overlaps.
                extra_pass = False
                while limit > 0 and remaining:
                    higher = [t for t in remaining if df_cache[t] > floor]
                    if hits:
                        if (extra_pass or any(h["match_kind"] != "similar" for h in hits)
                                or (len(hits) >= limit and not higher)):
                            break
                        extra_pass = True
                    chosen = _select_stratified_trigrams(higher or remaining, df_cache)
                    remaining = [t for t in remaining if t not in chosen]
                    floor = max(df_cache[t] for t in chosen)
                    new = self._fts_few_shot_ids(db, chosen, eligibility) - ids
                    if new:
                        ids.update(new)
                        load_rows(new)
                        hits = self._dispatch_few_shot_single([rows[i] for i in sorted(ids)], query)
                results[text] = hits
        return [list(results[text]) for text in sources]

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


class ManagerRows:
    """One filter generation. Only the reader thread touches its connection."""

    PAGE, _FTS_CAP, _MAX_ANCHORS, _PREVIEW_CHARS = 96, 2_048, 256, 240
    _RAW_DISPLAY = "e.id, e.updated_at, e.source_text, e.target_text, e.direction, e.use_count, e.note"
    _DISPLAY = (
        "e.id, e.updated_at, "
        f"CASE WHEN length(e.source_text) > {_PREVIEW_CHARS} "
        f"THEN substr(e.source_text, 1, {_PREVIEW_CHARS}) || '…' ELSE e.source_text END AS source_text, "
        f"CASE WHEN length(e.target_text) > {_PREVIEW_CHARS} "
        f"THEN substr(e.target_text, 1, {_PREVIEW_CHARS}) || '…' ELSE e.target_text END AS target_text, "
        "e.direction, e.use_count, e.note"
    )

    def __init__(self, memory: TranslationMemory):
        self.memory, self.db = memory, None
        self._query, self._direction, self._use_fts, self._expr = "", None, False, ""
        self._anchors: OrderedDict[int, tuple[tuple[str, int], tuple[str, int]]] = OrderedDict()
        self._data_version = self._fallback = None
        self._count = 0
        self.stale = False

    def adopt(self, other: ManagerRows) -> None:
        if other.db is not None:
            self.close()
            self.db, other.db = other.db, None

    def close(self) -> None:
        self._anchors.clear()
        self._fallback = None
        self._count = 0
        db, self.db = self.db, None
        if db is not None:
            try:
                db.set_progress_handler(None, 0)
                if db.in_transaction:
                    db.rollback()
            except sqlite3.Error:
                pass
            finally:
                db.close()

    @staticmethod
    @contextlib.contextmanager
    def _read_tx(db: sqlite3.Connection) -> Iterator[None]:
        db.execute("BEGIN")
        try:
            yield
        finally:
            if db.in_transaction:
                db.rollback()

    @classmethod
    def _preview_row(cls, row: sqlite3.Row) -> dict[str, Any]:
        limit = cls._PREVIEW_CHARS
        src, tgt = row["source_text"], row["target_text"]
        return {
            "id": row["id"],
            "updated_at": row["updated_at"],
            "source_text": src[:limit] + "…" if len(src) > limit else src,
            "target_text": tgt[:limit] + "…" if len(tgt) > limit else tgt,
            "direction": row["direction"],
            "use_count": row["use_count"],
            "note": row["note"],
        }

    def _record_anchor(self, page_index: int, rows: Sequence[Any]) -> None:
        if not rows:
            return
        first = (rows[0]["updated_at"], rows[0]["id"])
        last = (rows[-1]["updated_at"], rows[-1]["id"])
        self._anchors[page_index] = (first, last)
        self._anchors.move_to_end(page_index)
        while len(self._anchors) > self._MAX_ANCHORS:
            self._anchors.popitem(last=False)

    def _fetch_slice(
        self,
        db: sqlite3.Connection,
        *,
        bound: str = "",
        bound_params: Mapping[str, Any] = (),
        ascending: bool = False,
        limit: int,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        if limit <= 0:
            return []
        order = "ORDER BY e.updated_at ASC, e.id ASC" if ascending else "ORDER BY e.updated_at DESC, e.id DESC"
        if offset > 0 and not self._query:
            # Deferred covering-index jump: walk only (updated_at, id) in the index,
            # then hydrate display columns for at most one page by primary key.
            id_sql, params = self.memory._filter_sql(
                "e.id", self._query, self._direction,
                use_fts=False, expr="", bound=bound, indexed=True,
            )
            params.update(bound_params)
            params["limit"], params["offset"] = limit, offset
            return db.execute(
                f"SELECT {self._DISPLAY} FROM ({id_sql} {order} LIMIT :limit OFFSET :offset) k "
                "JOIN tm_entries e ON e.id = k.id ORDER BY e.updated_at DESC, e.id DESC",
                params,
            ).fetchall()
        sql, params = self.memory._filter_sql(
            self._DISPLAY, self._query, self._direction,
            use_fts=self._use_fts, expr=self._expr, bound=bound, indexed=not self._use_fts,
        )
        params.update(bound_params)
        params["limit"] = limit
        tail = f" {order} LIMIT :limit"
        if offset > 0:
            params["offset"] = offset
            tail += " OFFSET :offset"
        rows = db.execute(sql + tail, params).fetchall()
        if ascending:
            rows.reverse()
        return rows

    def _fetch_page(self, db: sqlite3.Connection, page_index: int) -> list[sqlite3.Row]:
        start_row = page_index * self.PAGE
        if page_index < 0 or start_row >= self._count:
            return []
        page_end = min(self._count, start_row + self.PAGE)
        page_len = page_end - start_row

        if page_index in self._anchors:
            first_key = self._anchors[page_index][0]
            rows = self._fetch_slice(
                db,
                bound="(e.updated_at, e.id) <= (:k_ts, :k_id)",
                bound_params={"k_ts": first_key[0], "k_id": first_key[1]},
                ascending=False,
                limit=page_len,
            )
            self._record_anchor(page_index, rows)
            return rows

        best_dist = start_row
        best_plan: tuple[bool, str, dict[str, Any], int] = (False, "", {}, start_row)

        tail_dist = self._count - page_end
        if tail_dist < best_dist:
            best_dist = tail_dist
            best_plan = (True, "", {}, tail_dist)

        for anchor_page, (first_key, last_key) in self._anchors.items():
            if anchor_page < page_index:
                dist = (page_index - anchor_page - 1) * self.PAGE
                if dist < best_dist:
                    best_dist = dist
                    best_plan = (
                        False,
                        "(e.updated_at, e.id) < (:k_ts, :k_id)",
                        {"k_ts": last_key[0], "k_id": last_key[1]},
                        dist,
                    )
            elif anchor_page > page_index:
                dist = (anchor_page - page_index - 1) * self.PAGE
                if dist < best_dist:
                    best_dist = dist
                    best_plan = (
                        True,
                        "(e.updated_at, e.id) > (:k_ts, :k_id)",
                        {"k_ts": first_key[0], "k_id": first_key[1]},
                        dist,
                    )
            if best_dist == 0:
                break

        ascending, bound, bound_params, offset = best_plan
        rows = self._fetch_slice(
            db,
            bound=bound,
            bound_params=bound_params,
            ascending=ascending,
            limit=page_len,
            offset=offset,
        )
        self._record_anchor(page_index, rows)
        return rows

    def _locate_selected(
        self, db: sqlite3.Connection, select_id: int | None, *, page0: list[sqlite3.Row] | None = None
    ) -> tuple[int, list[sqlite3.Row], int | None]:
        if select_id is None or self._count == 0:
            return 0, (page0 if page0 is not None else self._fetch_page(db, 0)), None
        target = db.execute(
            "SELECT updated_at, direction, source_fold, target_fold FROM tm_entries WHERE id = ?",
            (int(select_id),),
        ).fetchone()
        if (
            target is None
            or (self._direction is not None and target["direction"] != self._direction)
            or (
                self._query
                and self._query not in (target["source_fold"] or "")
                and self._query not in (target["target_fold"] or "")
            )
        ):
            return 0, (page0 if page0 is not None else self._fetch_page(db, 0)), None
        rank_sql, rank_params = self.memory._filter_sql(
            "COUNT(*)",
            self._query,
            self._direction,
            use_fts=self._use_fts,
            expr=self._expr,
            bound="(e.updated_at, e.id) > (:t_ts, :t_id)",
            indexed=not self._query,
        )
        t_ts, t_id = target["updated_at"], int(select_id)
        rank_params["t_ts"], rank_params["t_id"] = t_ts, t_id
        row_index = int(db.execute(rank_sql, rank_params).fetchone()[0])
        page_index, offset_in_page = divmod(row_index, self.PAGE)
        if page_index == 0:
            return 0, self._fetch_page(db, 0), row_index
        before = self._fetch_slice(
            db,
            bound="(e.updated_at, e.id) > (:t_ts, :t_id)",
            bound_params={"t_ts": t_ts, "t_id": t_id},
            ascending=True,
            limit=offset_in_page,
        )
        after = self._fetch_slice(
            db,
            bound="(e.updated_at, e.id) <= (:t_ts, :t_id)",
            bound_params={"t_ts": t_ts, "t_id": t_id},
            ascending=False,
            limit=self.PAGE - offset_in_page,
        )
        page = before + after
        self._record_anchor(page_index, page)
        return page_index, page, row_index

    def load(self, query: str, direction: str | None, select_id: int | None, cancelled: Callable[[], bool]):
        if not self.memory.usable or not self.memory.path.exists():
            self.close()
            return 0, [], 0, 0, None
        try:
            return self._load(query.strip(), direction, select_id, cancelled)
        except BaseException:
            self.close()
            raise

    def _load(self, query: str, direction: str | None, select_id: int | None, cancelled: Callable[[], bool]):
        db = self.db
        if db is None:
            db = self.db = self.memory._connect()
            db.execute("PRAGMA cache_size = -8000")
            db.execute("PRAGMA temp_store = MEMORY")
        db.set_progress_handler(cancelled, 8000)
        needle = query.casefold()
        self._query, self._direction, self._use_fts, self._expr = needle, direction, False, ""
        self._anchors.clear()
        self._data_version = self._fallback = None
        self._count = 0
        self.stale = False

        unfolded = not self.memory._fts_pending and self.memory._sync_unfolded(db)
        with self._read_tx(db):
            self._data_version = db.execute("PRAGMA data_version").fetchone()[0]
            total = int(db.execute("SELECT COUNT(*) FROM tm_entries").fetchone()[0])
            if self.memory._fts_pending or unfolded:
                matched = [
                    self._preview_row(r)
                    for r in self.memory._scan_fallback(db, self._RAW_DISPLAY, needle, direction)
                ]
                self._fallback = matched
                self._count = len(matched)
                selected = (
                    next((i for i, r in enumerate(matched) if r["id"] == select_id), None)
                    if select_id is not None
                    else None
                )
                page_index = (selected // self.PAGE) if selected is not None else 0
                start = page_index * self.PAGE
                return page_index, matched[start:start + self.PAGE], self._count, total, selected
            if needle and "\0" in needle:
                return 0, [], 0, total, None
            empty, self._use_fts, self._expr = self.memory._fts_plan_query(db, needle)
            if empty:
                return 0, [], 0, total, None
            if not needle and direction is None:
                self._count = total
                page_index, page, selected = self._locate_selected(db, select_id)
                return page_index, page, self._count, total, selected
            # Probe the first page (+1) before running COUNT(*): selective searches
            # (<= PAGE matches) get both exact count and page 0 in a single query.
            probe = self._fetch_slice(db, limit=self.PAGE + 1)
            if len(probe) <= self.PAGE:
                self._count = len(probe)
                self._record_anchor(0, probe)
                selected = (
                    next((i for i, r in enumerate(probe) if r["id"] == select_id), None)
                    if select_id is not None
                    else None
                )
                return 0, probe, self._count, total, selected
            page0 = probe[:self.PAGE]
            self._record_anchor(0, page0)
            csql, cparams = self.memory._filter_sql(
                "COUNT(*)", needle, direction, use_fts=self._use_fts, expr=self._expr,
                indexed=not needle and direction is not None,
            )
            self._count = int(db.execute(csql, cparams).fetchone()[0])
            if select_id is None:
                return 0, page0, self._count, total, None
            if (hit := next((i for i, r in enumerate(page0) if r["id"] == select_id), None)) is not None:
                return 0, page0, self._count, total, hit
            page_index, page, selected = self._locate_selected(db, select_id, page0=page0)
            return page_index, page, self._count, total, selected

    def page(self, page_index: int) -> list:
        if (db := self.db) is None or page_index < 0 or page_index * self.PAGE >= self._count:
            return []
        with self._read_tx(db):
            if self._data_version is not None and db.execute("PRAGMA data_version").fetchone()[0] != self._data_version:
                self.stale = True
                return []
            if self._fallback is not None:
                start = page_index * self.PAGE
                return self._fallback[start:start + self.PAGE]
            return self._fetch_page(db, page_index)

    def detail(self, entry_id: int | None) -> TmEntry | None:
        if (db := self.db) is None or entry_id is None:
            return None
        with self._read_tx(db):
            row = db.execute(f"SELECT {_ENTRY_SELECT} FROM tm_entries e WHERE e.id = ?", (int(entry_id),)).fetchone()
            return _to_entry(row) if row else None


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
