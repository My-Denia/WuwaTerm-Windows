"""Local SQLite adapter for confirmed translations (ADR 0023).

The shared Rust kernel owns the portable file, confirmation, merge, lookup
and reference rules. Windows supplies the clock, persistent row IDs and
indexes, and a read-only view of older multi-paragraph confirmations.
No manuscript, credential, network or model access belongs here.
"""

from __future__ import annotations

import array
import contextlib
import datetime
import json
import re
import sqlite3
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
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
_SRC_TAIL2_INDEX = (
    "CREATE INDEX IF NOT EXISTS tm_entries_src_tail2 ON tm_entries (lower(substr(source_text, -2)))"
)
_TGT_TAIL2_INDEX = (
    "CREATE INDEX IF NOT EXISTS tm_entries_tgt_tail2 ON tm_entries (lower(substr(target_text, -2)))"
)
_UNICODE_FOLD_TABLE = """
CREATE TABLE IF NOT EXISTS tm_unicode_fold (
  id INTEGER PRIMARY KEY,
  source_fold TEXT NOT NULL,
  target_fold TEXT NOT NULL
)
"""
_UNICODE_FOLD_TRIGGER_AD = """
CREATE TRIGGER IF NOT EXISTS tm_entries_uf_ad AFTER DELETE ON tm_entries BEGIN
  DELETE FROM tm_unicode_fold WHERE id = old.id;
END
"""
_UNICODE_FOLD_TRIGGER_AU = """
CREATE TRIGGER IF NOT EXISTS tm_entries_uf_au
AFTER UPDATE OF source_text, target_text ON tm_entries
WHEN old.source_text IS NOT new.source_text OR old.target_text IS NOT new.target_text
BEGIN
  DELETE FROM tm_unicode_fold WHERE id = old.id;
END
"""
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
# SQLite folds ASCII. The other ranges are uncased typography, kana and
# CJK shared by Python regex and SQLite GLOB. Exclude µ (U+00B5 folds to μ).
# Only built-ins in the index predicate, so external writers maintain it too.
_NON_BASIC = (
    "[^\t\n\r -~\u00a0-\u00b4\u00b6-\u00bf\u00d7\u00f7\u2000-\u206f"
    "\u3000-\u30ff\u3400-\u9fff\ufe30-\ufe6f\uff01-\uff20\uff3b-\uff40\uff5b-\uff65]"
)
_NON_BASIC_RE = re.compile(_NON_BASIC)
_EXTRA_ROWS = f"(source_text GLOB '*{_NON_BASIC}*' OR target_text GLOB '*{_NON_BASIC}*')"
_EXTRA_INDEX = f"CREATE INDEX tm_entries_unicode ON tm_entries(id) WHERE {_EXTRA_ROWS}"
_FTS_TRIGGER_NAMES: Final = {"tm_entries_ai", "tm_entries_ad", "tm_entries_au"}
_UNICODE_FOLD_TRIGGER_NAMES: Final = {"tm_entries_uf_ad", "tm_entries_uf_au"}
_UNICODE_FOLD_PRED: Final = (
    "((uf.id IS NOT NULL AND (instr(uf.source_fold, :q) OR instr(uf.target_fold, :q)))"
    " OR (uf.id IS NULL AND contains_folded(e.source_text, e.target_text, :q)))"
)


def _next_prefix_bound(prefix: str) -> str | None:
    """Smallest valid UTF-8 scalar string strictly greater than every string starting with ``prefix``."""
    for i in range(len(prefix) - 1, -1, -1):
        cp = ord(prefix[i])
        if cp < 0x10FFFF:
            nxt = 0xE000 if cp == 0xD7FF else cp + 1
            return prefix[:i] + chr(nxt)
    return None


def _basic_predicate(needle: str, alias: str = "e.") -> tuple[str, dict[str, object], bool]:
    """Pure-C SQLite substring predicate for basic (non-``_NON_BASIC``) needles.

    Omits ``ESCAPE`` when the needle contains no LIKE wildcards.
    """
    caseless = not any("a" <= ch <= "z" for ch in needle)
    if caseless:
        return (
            f"(instr({alias}source_text, :q) OR instr({alias}target_text, :q))",
            {"q": needle},
            True,
        )
    if "%" in needle or "_" in needle:
        return (
            f"({alias}source_text LIKE :pattern ESCAPE '!' OR {alias}target_text LIKE :pattern ESCAPE '!')",
            {"pattern": f"%{_escape_like(needle)}%"},
            False,
        )
    return (
        f"({alias}source_text LIKE :pattern OR {alias}target_text LIKE :pattern)",
        {"pattern": f"%{needle}%"},
        False,
    )


def _fts_quote(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def _trigrams_unique(text: str) -> list[str]:
    return list(dict.fromkeys(text[i:i + 3] for i in range(len(text) - 2)))


def _cover_trigrams(text: str) -> list[str]:
    """Non-overlapping trigrams plus final trigram covering the whole substring."""
    tokens = [text[i:i + 3] for i in range(0, len(text) - 2, 3)]
    tokens.append(text[-3:])
    return list(dict.fromkeys(tokens))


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
    if text_changed:
        src = entry["source_text"]
        tgt = entry["target_text"]
        if _NON_BASIC_RE.search(src) or _NON_BASIC_RE.search(tgt):
            connection.execute(
                "INSERT OR REPLACE INTO tm_unicode_fold (id, source_fold, target_fold) VALUES (?, ?, ?)",
                (row_id, src.casefold(), tgt.casefold()),
            )
    return TmEntry(id=row_id, **values)


def _sync_unicode_fold_backfill(connection: sqlite3.Connection) -> None:
    """Backfill sparse ``tm_unicode_fold`` rows for exceptional Unicode entries only."""
    connection.execute(
        "DELETE FROM tm_unicode_fold WHERE id NOT IN ("
        f"SELECT id FROM tm_entries INDEXED BY tm_entries_unicode WHERE {_EXTRA_ROWS})"
    )
    missing = connection.execute(
        "SELECT e.id, e.source_text, e.target_text FROM tm_entries e"
        " INDEXED BY tm_entries_unicode"
        " LEFT JOIN tm_unicode_fold uf ON uf.id = e.id"
        f" WHERE {_EXTRA_ROWS} AND uf.id IS NULL"
    ).fetchall()
    if missing:
        connection.executemany(
            "INSERT OR REPLACE INTO tm_unicode_fold (id, source_fold, target_fold) VALUES (?, ?, ?)",
            [(r[0], r[1].casefold(), r[2].casefold()) for r in missing],
        )


def _close_manager_connection(connection: sqlite3.Connection) -> None:
    """Release read transactions and Windows mmap handles before closing."""
    try:
        if connection.in_transaction:
            connection.rollback()
        connection.set_progress_handler(None, 0)
        connection.execute("PRAGMA mmap_size = 0")
    except sqlite3.Error:
        pass
    finally:
        connection.close()


@dataclass
class _ReaderCache:
    """Per-connection metadata cache invalidated automatically by ``PRAGMA data_version``."""

    data_version: int = -1
    has_unicode: bool | None = None
    counts: dict[str | None, int] = field(default_factory=dict)
    landmarks: dict[str | None, list[tuple[str, int]]] = field(default_factory=dict)
    landmarks_complete: dict[str | None, bool] = field(default_factory=dict)

    def sync(self, db: sqlite3.Connection) -> int:
        dv = int(db.execute("PRAGMA data_version").fetchone()[0])
        if dv != self.data_version:
            self.data_version = dv
            self.has_unicode = None
            self.counts.clear()
            self.landmarks.clear()
            self.landmarks_complete.clear()
        return dv


def _has_unicode_rows(db: sqlite3.Connection, cache: _ReaderCache | None = None) -> bool:
    if cache is not None and cache.has_unicode is not None:
        return cache.has_unicode
    found = db.execute(
        f"SELECT 1 FROM tm_entries INDEXED BY tm_entries_unicode WHERE {_EXTRA_ROWS} LIMIT 1"
    ).fetchone() is not None
    if cache is not None:
        cache.has_unicode = found
    return found


def _count_entries(
    db: sqlite3.Connection,
    direction: str | None,
    cache: _ReaderCache | None = None,
) -> int:
    if cache is not None and direction in cache.counts:
        return cache.counts[direction]
    if direction is None:
        count = int(db.execute("SELECT COUNT(*) FROM tm_entries").fetchone()[0])
    else:
        count = int(
            db.execute("SELECT COUNT(*) FROM tm_entries WHERE direction = ?", (direction,)).fetchone()[0]
        )
    if cache is not None:
        cache.counts[direction] = count
    return count


def _keyset_after(
    db: sqlite3.Connection,
    direction: str | None,
    cursor: tuple[str, int] | None,
    limit: int,
    *,
    inclusive: bool = False,
    offset: int = 0,
) -> list[tuple[int, str]]:
    """Return up to ``limit`` ``(id, updated_at)`` pairs in (updated_at DESC, id DESC) order.

    Splits equal-timestamp and strictly-older seeks so tied timestamps stay
    O(log N + offset + limit) on the covering index.
    """
    if limit <= 0:
        return []
    dir_arg = (direction,) if direction else ()
    if cursor is None:
        where_sql = " WHERE direction = ?" if direction else ""
        return [
            (r[0], r[1])
            for r in db.execute(
                f"SELECT id, updated_at FROM tm_entries{where_sql}"
                " ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
                (*dir_arg, limit, offset),
            )
        ]
    dir_sql = "direction = ? AND " if direction else ""
    u0, id0 = cursor
    cmp_op = "<=" if inclusive else "<"
    part1 = [
        (r[0], r[1])
        for r in db.execute(
            f"SELECT id, updated_at FROM tm_entries WHERE {dir_sql}updated_at = ? AND id {cmp_op} ?"
            " ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
            (*dir_arg, u0, id0, limit, offset),
        )
    ]
    if len(part1) >= limit:
        return part1
    if offset > 0:
        same_count = int(
            db.execute(
                f"SELECT COUNT(*) FROM tm_entries WHERE {dir_sql}updated_at = ? AND id {cmp_op} ?",
                (*dir_arg, u0, id0),
            ).fetchone()[0]
        )
        rem_offset = max(0, offset - same_count)
    else:
        rem_offset = 0
    need = limit - len(part1)
    part2 = [
        (r[0], r[1])
        for r in db.execute(
            f"SELECT id, updated_at FROM tm_entries WHERE {dir_sql}updated_at < ?"
            " ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
            (*dir_arg, u0, need, rem_offset),
        )
    ]
    return part1 + part2


def _fts_min_df(db: sqlite3.Connection, trigrams: Sequence[str]) -> int:
    """Minimum document frequency across ``trigrams`` from ``tm_fts_v`` (summed across columns)."""
    placeholders = ",".join("?" for _ in trigrams)
    df_map = dict.fromkeys(trigrams, 0)
    for term, doc_sum in db.execute(
        f"SELECT term, SUM(doc) FROM tm_fts_v WHERE term IN ({placeholders}) GROUP BY term",
        trigrams,
    ):
        df_map[term] = int(doc_sum)
    return min(df_map.values())


def _bigram_vocab_terms(
    db: sqlite3.Connection,
    needle: str,
    max_terms: int,
    max_docs: int,
) -> list[str] | None:
    """Return all FTS5 trigrams starting with 2-char ``needle`` if selective, else ``None``."""
    hi = _next_prefix_bound(needle)
    if hi is not None:
        vocab_rows = db.execute(
            "SELECT term, doc FROM tm_fts_v WHERE term >= ? AND term < ? LIMIT 129",
            (needle, hi),
        ).fetchall()
    else:
        vocab_rows = db.execute(
            "SELECT term, doc FROM tm_fts_v WHERE term >= ? LIMIT 129",
            (needle,),
        ).fetchall()
    if len(vocab_rows) >= 129:
        return None
    term_docs: dict[str, int] = {}
    for term, doc in vocab_rows:
        term_docs[term] = term_docs.get(term, 0) + int(doc)
    if len(term_docs) > max_terms or sum(term_docs.values()) > max_docs:
        return None
    return list(term_docs.keys())


def _query_tail2_rows(
    db: sqlite3.Connection,
    direction: str | None,
    needle: str,
    columns: str,
) -> list[sqlite3.Row]:
    """Query both 2-char suffix expression indexes for rows ending in ``needle``."""
    tail_where = " AND e.direction = :direction" if direction else ""
    tail_params = {"direction": direction, "q": needle}
    rows: list[sqlite3.Row] = []
    for col, tail_idx in (
        ("source_text", "tm_entries_src_tail2"),
        ("target_text", "tm_entries_tgt_tail2"),
    ):
        rows.extend(
            db.execute(
                f"SELECT {columns} FROM tm_entries e INDEXED BY {tail_idx}"
                f" WHERE lower(substr(e.{col}, -2)) = :q{tail_where}",
                tail_params,
            )
        )
    return rows


def _query_unicode_rows(
    db: sqlite3.Connection,
    direction: str | None,
    needle: str,
    columns: str,
    limit: int | None = None,
) -> list[sqlite3.Row]:
    where = "e.direction = :direction AND " if direction else ""
    params: dict[str, object] = {"direction": direction, "q": needle}
    lim = ""
    if limit is not None:
        lim = " LIMIT :limit"
        params["limit"] = limit
    return db.execute(
        f"SELECT {columns} FROM tm_entries e INDEXED BY tm_entries_unicode"
        f" LEFT JOIN tm_unicode_fold uf ON uf.id = e.id"
        f" WHERE {where}{_EXTRA_ROWS} AND {_UNICODE_FOLD_PRED}"
        f" ORDER BY e.updated_at DESC, e.id DESC{lim}",
        params,
    ).fetchall()


def _advance_index_cursor(
    db: sqlite3.Connection,
    direction: str | None,
    cursor: tuple[str, int],
    step: int,
) -> tuple[str, int] | None:
    """Advance ``step`` entries (1-based: ``step=1024`` lands 1024 rows later) on the covering index."""
    dir_sql = "direction = ? AND " if direction else ""
    dir_arg = (direction,) if direction else ()
    u0, id0 = cursor
    offset = step - 1
    nxt = db.execute(
        f"SELECT updated_at, id FROM tm_entries WHERE {dir_sql}updated_at = ? AND id < ?"
        " ORDER BY updated_at DESC, id DESC LIMIT 1 OFFSET ?",
        (*dir_arg, u0, id0, offset),
    ).fetchone()
    if nxt is not None:
        return (nxt[0], int(nxt[1]))
    same_count = int(
        db.execute(
            f"SELECT COUNT(*) FROM tm_entries WHERE {dir_sql}updated_at = ? AND id < ?",
            (*dir_arg, u0, id0),
        ).fetchone()[0]
    )
    nxt = db.execute(
        f"SELECT updated_at, id FROM tm_entries WHERE {dir_sql}updated_at < ?"
        " ORDER BY updated_at DESC, id DESC LIMIT 1 OFFSET ?",
        (*dir_arg, u0, max(0, offset - same_count)),
    ).fetchone()
    return (nxt[0], int(nxt[1])) if nxt is not None else None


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
    the previous state. The manager reuses a single read-only connection on its
    worker thread, with no read transaction open when idle.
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
            connection.create_function("contains_folded", 3, lambda s, t, q: q in s.casefold() or q in t.casefold())
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
        except sqlite3.Error:
            connection.close()
            raise
        return connection

    def _open_manager_connection(self) -> sqlite3.Connection:
        """Persistent read-only connection tuned for interactive TM browsing."""
        connection = self._connect()
        try:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("PRAGMA temp_store = MEMORY")
            connection.execute("PRAGMA cache_size = -32000")
            connection.execute("PRAGMA mmap_size = 134217728")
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
                return "needs_fts" if self._fts_setup(schema) else "ready"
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

    @staticmethod
    def _fts_setup(schema: dict) -> list[str]:
        """Use the same schema snapshot for readiness and transactional repair."""
        statements = []
        indexes = schema["index"]
        if not {"tm_entries_dir_updated", "tm_entries_updated"} <= indexes.keys():
            statements.extend((_DIR_UPDATED_INDEX, _UPDATED_INDEX))
        if "tm_entries_src_tail2" not in indexes:
            statements.append(_SRC_TAIL2_INDEX)
        if "tm_entries_tgt_tail2" not in indexes:
            statements.append(_TGT_TAIL2_INDEX)
        # INDEXED BY requires the persisted partial predicate to match the query.
        if indexes.get("tm_entries_unicode") != _EXTRA_INDEX:
            if "tm_entries_unicode" in indexes:
                statements.append("DROP INDEX tm_entries_unicode")
            statements.append(_EXTRA_INDEX)
        tables = schema["table"]
        triggers = schema["trigger"]
        rebuild = "tm_fts" not in tables or not _FTS_TRIGGER_NAMES <= triggers.keys()
        if rebuild:
            statements.append(_FTS_TABLE)
        if "col" not in tables.get("tm_fts_v", "").lower():
            if "tm_fts_v" in tables:
                statements.append("DROP TABLE tm_fts_v")
            statements.append(_FTS_VOCAB_TABLE)
        if rebuild:
            statements.extend((_FTS_TRIGGER_AI, _FTS_TRIGGER_AD, _FTS_TRIGGER_AU,
                               "INSERT INTO tm_fts(tm_fts) VALUES('rebuild')"))
        if "tm_unicode_fold" not in tables or not _UNICODE_FOLD_TRIGGER_NAMES <= triggers.keys():
            statements.extend((_UNICODE_FOLD_TABLE, _UNICODE_FOLD_TRIGGER_AD, _UNICODE_FOLD_TRIGGER_AU))
        return statements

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
                connection.execute(_CANDIDATE_INDEX)
                connection.execute(_NORM_INDEX)
                connection.execute(_MASK_INDEX)
                connection.execute(_MULTILINE_INDEX)
                setup_stmts = self._fts_setup(schema)
                needs_uf_backfill = (
                    "tm_unicode_fold" not in schema["table"]
                    or not _UNICODE_FOLD_TRIGGER_NAMES <= schema["trigger"].keys()
                    or schema["index"].get("tm_entries_unicode") != _EXTRA_INDEX
                )
                for statement in setup_stmts:
                    connection.execute(statement)
                if needs_uf_backfill:
                    _sync_unicode_fold_backfill(connection)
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
                _SCHEMA_TABLE, _ENTRIES_TABLE, _CANDIDATE_INDEX, _NORM_INDEX, _MASK_INDEX, _MULTILINE_INDEX,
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

    def _query_entries(
        self,
        db: sqlite3.Connection,
        query: str,
        direction: str | None,
        limit: int | None,
    ) -> list[sqlite3.Row]:
        """Three-path selectivity-aware entry lookup with exact substring verification."""
        needle = query.strip().casefold()
        where = "e.direction = :direction AND " if direction else ""
        limit_sql = " LIMIT :limit" if limit is not None else ""
        base_params: dict[str, object] = {"direction": direction, "q": needle}
        if limit is not None:
            base_params["limit"] = limit

        # Path 1: empty query or direction-only filter.
        if not needle:
            where_only = " WHERE e.direction = :direction" if direction else ""
            return db.execute(
                f"SELECT e.* FROM tm_entries e{where_only}"
                f" ORDER BY e.updated_at DESC, e.id DESC{limit_sql}",
                base_params,
            ).fetchall()

        # Legacy read-only / locked DB before migration, or NUL needle fallback.
        if self._fts_pending or "\0" in needle:
            return db.execute(
                f"SELECT e.* FROM tm_entries e WHERE {where}contains_folded(e.source_text, e.target_text, :q)"
                f" ORDER BY e.updated_at DESC, e.id DESC{limit_sql}",
                base_params,
            ).fetchall()

        # Path 2A: query itself contains non-basic Unicode characters.
        if _NON_BASIC_RE.search(needle):
            return _query_unicode_rows(db, direction, needle, "e.*", limit)

        basic_pred, pred_params, caseless = _basic_predicate(needle)
        need_unicode = (not caseless) and _has_unicode_rows(db)

        def merge_with_unicode(primary: list[sqlite3.Row]) -> list[sqlite3.Row]:
            if not need_unicode:
                return primary
            extra = _query_unicode_rows(db, direction, needle, "e.*", limit)
            if not extra:
                return primary
            by_id: dict[int, sqlite3.Row] = {row["id"]: row for row in primary}
            for row in extra:
                by_id[row["id"]] = row
            merged = sorted(by_id.values(), key=lambda r: (r["updated_at"], r["id"]), reverse=True)
            return merged[:limit] if limit is not None else merged

        # Path 2B: 3+ characters via fts5vocab selectivity check + FTS5 CROSS JOIN.
        if len(needle) >= 3:
            trigrams = _cover_trigrams(needle)
            min_df = _fts_min_df(db, trigrams)
            if min_df == 0:
                return _query_unicode_rows(db, direction, needle, "e.*", limit) if need_unicode else []
            if min_df <= ManagerRows._FTS_MAX_MIN_DF:
                params = base_params | pred_params | {"expr": " AND ".join(map(_fts_quote, trigrams))}
                primary = db.execute(
                    f"SELECT e.* FROM tm_fts f CROSS JOIN tm_entries e ON e.id = f.rowid"
                    f" WHERE tm_fts MATCH :expr AND {where}{basic_pred}"
                    f" ORDER BY e.updated_at DESC, e.id DESC{limit_sql}",
                    params,
                ).fetchall()
                return merge_with_unicode(primary)

        # Path 2C: selective 2-char query via fts5vocab prefix range + tail2 expression indexes.
        elif len(needle) == 2:
            terms = _bigram_vocab_terms(
                db, needle, ManagerRows._BIGRAM_MAX_TERMS, ManagerRows._BIGRAM_MAX_DOCS
            )
            if terms is not None:
                by_id: dict[int, sqlite3.Row] = {}
                if terms:
                    params = base_params | pred_params | {"expr": " OR ".join(map(_fts_quote, terms))}
                    for row in db.execute(
                        f"SELECT e.* FROM tm_fts f CROSS JOIN tm_entries e ON e.id = f.rowid"
                        f" WHERE tm_fts MATCH :expr AND {where}{basic_pred}",
                        params,
                    ):
                        by_id[row["id"]] = row
                for row in _query_tail2_rows(db, direction, needle, "e.*"):
                    by_id[row["id"]] = row
                if need_unicode:
                    for row in _query_unicode_rows(db, direction, needle, "e.*"):
                        by_id[row["id"]] = row
                merged = sorted(by_id.values(), key=lambda r: (r["updated_at"], r["id"]), reverse=True)
                return merged[:limit] if limit is not None else merged

        # Path 3: short / high-frequency / low-selectivity pure-C scan.
        idx_hint = ""
        if limit is not None:
            idx_hint = (
                " INDEXED BY tm_entries_dir_updated" if direction else " INDEXED BY tm_entries_updated"
            )
        elif not direction:
            idx_hint = " NOT INDEXED"
        params = base_params | pred_params
        primary = db.execute(
            f"SELECT e.* FROM tm_entries e{idx_hint}"
            f" WHERE {where}{basic_pred}"
            f" ORDER BY e.updated_at DESC, e.id DESC{limit_sql}",
            params,
        ).fetchall()
        return merge_with_unicode(primary)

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
        with self._read_connection() as db:
            if db is None:
                return []
            db.execute("BEGIN")
            try:
                return [TmEntry(**row) for row in self._query_entries(db, query or "", direction, limit)]
            finally:
                if db.in_transaction:
                    db.rollback()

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

    @staticmethod
    def _fts_few_shot_ids(db: sqlite3.Connection, trigrams: Sequence[str], eligibility: tuple) -> set[int]:
        expr = "source_text : (" + " OR ".join(map(_fts_quote, trigrams)) + ")"
        return {row[0] for row in db.execute(
            "SELECT f.rowid FROM tm_fts f CROSS JOIN tm_entries e ON e.id = f.rowid"
            f" WHERE tm_fts MATCH ? AND {_FEW_SHOT_ELIGIBLE} ORDER BY bm25(tm_fts) LIMIT ?",
            (expr, *eligibility, _FEW_SHOT_CANDIDATE_LIMIT),
        )}

    def _few_shot_candidates(
        self, db: sqlite3.Connection, source: str, eligibility: tuple,
        df_cache: dict[str, int], special: list[tuple[int, str]],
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

        if special and not _is_caseless_non_ascii(norm):
            grams = _casefold_grams(norm)
            scored = []
            for rid, candidate in special:
                other = _casefold_grams(candidate)
                overlap = len(grams & other)
                if overlap:
                    scored.append((-overlap / (len(grams) + len(other) - overlap), rid))
            ids.update(rid for _, rid in sorted(scored)[:_FEW_SHOT_CANDIDATE_LIMIT])

        # A two-character source has just one bigram. Repetitions like 好好好
        # can also pass Rust's threshold against 好好 without sharing a trigram.
        if len(folded) == 2 or (len(folded) > 2 and len(set(folded)) == 1):
            pair = folded[:2]
            repeated = len(folded) > 2
            if pair.isascii() or _is_caseless_non_ascii(pair):
                test = "source_norm LIKE ? ESCAPE '!'"
                value = _escape_like(pair)
                if not repeated:
                    value = f"%{value}%"
            else:
                db.create_function("casefold", 1, str.casefold)
                test = "casefold(source_norm) = ?" if repeated else "instr(casefold(source_norm), ?)"
                value = pair
            if repeated:
                test = "length(source_norm) = 2 AND " + test
            ids.update(row[0] for row in db.execute(
                base + test + " ORDER BY length(source_norm), use_count DESC, updated_at DESC, id LIMIT ?",
                (*eligibility, value, _FEW_SHOT_CANDIDATE_LIMIT),
            ))
        if len(folded) < 3:
            return ids, [], 0

        # Only source-column frequencies count. Preserve first occurrence
        # across normalized, folded and original spellings for stratification.
        variants = dict.fromkeys((norm.lower(), folded.lower(), source.strip().lower()))
        trigrams = dict.fromkeys(t for variant in variants for t in _trigrams_unique(variant))
        for chunk in batched((t for t in trigrams if t not in df_cache), 500):
            placeholders = ",".join("?" for _ in chunk)
            df_cache.update(dict.fromkeys(chunk, 0))
            df_cache.update(db.execute(
                f"SELECT term, doc FROM tm_fts_v WHERE col = 'source_text' AND term IN ({placeholders})", chunk,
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
            if db is not None:
                db.execute("BEGIN")
            if db is None or direction not in TM_DIRECTION_VALUES or self._fts_pending:
                entries = []
                if db is not None and direction in TM_DIRECTION_VALUES:
                    entries = [_portable(row) for row in db.execute(
                        f"SELECT * FROM tm_entries e WHERE {_FEW_SHOT_ELIGIBLE} ORDER BY id", eligibility,
                    )]
                for text, query in queries.items():
                    results[text] = self._dispatch_few_shot_single(entries, query)
                return [list(results[text]) for text in sources]

            special = []
            if any(text.strip() and not _is_caseless_non_ascii(text.strip()) for text in queries):
                special = [
                    (rid, norm) for rid, src, norm in db.execute(
                        "SELECT id, source_text, source_norm FROM tm_entries e INDEXED BY tm_entries_unicode"
                        f" WHERE {_EXTRA_ROWS} AND {_FEW_SHOT_ELIGIBLE}", eligibility,
                    ) if _has_special_casefold(src)
                ]
            df_cache: dict[str, int] = {}
            candidates = {
                text: self._few_shot_candidates(db, text, eligibility, df_cache, special)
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
    """One filter generation without ``TEMP TABLE hits``.

    Uses a three-path selectivity-aware engine:
    1. Empty / direction-only: keyset pagination + sparse covering-index landmarks.
    2. High-selectivity filters (3+ char ``min_df <= 4096``, selective 2-char
       prefix+tail2, or non-basic Unicode): compact worker-memory ``array('q')``.
    3. Short / low-selectivity filters: immediate exact Page 0 (``LIMIT 96``)
       plus yieldable chunked streaming into ``array('q')``.

    Only the reader thread touches its connection, and no read transaction stays
    open when idle.
    """

    PAGE = 96
    _LANDMARK_STRIDE = 1024
    _LANDMARK_BATCH = 8
    _FTS_MAX_MIN_DF = 4096
    _BIGRAM_MAX_TERMS = 64
    _BIGRAM_MAX_DOCS = 2048
    _STREAM_CHUNK = 4096
    _STREAM_ROWID_CHUNK = 8192
    _PROGRESS_STEPS = 1000
    _MAX_PAGE_ID_CACHE = 64
    _DISPLAY = "e.id, e.source_text, e.target_text, e.direction, e.use_count, e.note"

    def __init__(
        self,
        memory: TranslationMemory,
        *,
        db: sqlite3.Connection | None = None,
        cache: _ReaderCache | None = None,
    ) -> None:
        self.memory = memory
        self._owns_db = db is None
        self.db: sqlite3.Connection | None = db
        self._cache: _ReaderCache = cache if cache is not None else _ReaderCache()
        self.incremental: bool = False
        self._mode: Literal["none", "keyset", "ids", "stream"] = "none"
        self._query: str = ""
        self._needle: str = ""
        self._direction: str | None = None
        self._count: int = 0
        self._total: int = 0
        self._selected: int | None = None
        self._ids: array.array = array.array("q")
        # Path 1 (keyset) per-generation state
        self._page0_ids: array.array | None = None
        self._cursor_version = -1
        self._page_cursors: dict[int, tuple[str, int]] = {}
        self._page_ids_cache: OrderedDict[int, list[int]] = OrderedDict()
        # Path 3 (streaming) continuation state
        self._stream_done: bool = True
        self._stream_strategy: Literal["index", "rowid"] = "index"
        self._stream_cursor: tuple[str, int] | None = None
        self._stream_pred_sql: str = ""
        self._stream_params: dict[str, object] = {}
        self._stream_extra: list[tuple[str, int]] = []
        self._stream_extra_idx: int = 0
        self._stream_seen_extra: set[int] = set()
        self._stream_select_id: int | None = None
        self._stream_rowid_floor = 0
        self._stream_rowid_hi: int = 0
        self._stream_rowid_acc: list[tuple[str, int]] = []

    @property
    def count(self) -> int:
        return self._count

    @property
    def total(self) -> int:
        return self._total

    @property
    def selected(self) -> int | None:
        return self._selected

    @property
    def stream_done(self) -> bool:
        return self._stream_done

    @property
    def needs_landmarks(self) -> bool:
        return (
            self._mode == "keyset"
            and self.db is not None
            and self._count > self._LANDMARK_STRIDE
            and not self._cache.landmarks_complete.get(self._direction, False)
        )

    def attach(self, db: sqlite3.Connection, cache: _ReaderCache) -> None:
        """Bind a persistent reader connection owned by the dialog worker."""
        self.db = db
        self._owns_db = False
        self._cache = cache

    def close(self) -> None:
        if self.db is not None:
            if self._owns_db:
                _close_manager_connection(self.db)
            self.db = None

    def _reset_generation(self) -> None:
        self._mode = "none"
        self._count = 0
        self._total = 0
        self._selected = None
        self._ids = array.array("q")
        self._page0_ids = None
        self._page_cursors.clear()
        self._page_ids_cache.clear()
        self._stream_done = True
        self._stream_strategy = "index"
        self._stream_cursor = None
        self._stream_pred_sql = ""
        self._stream_params = {}
        self._stream_extra = []
        self._stream_extra_idx = 0
        self._stream_seen_extra = set()
        self._stream_select_id = None
        self._stream_rowid_hi = 0
        self._stream_rowid_acc = []

    def load(
        self,
        query: str,
        direction: str | None,
        select_id: int | None,
        cancelled: Callable[[], bool],
        preview: Callable | None,
    ) -> tuple[int, int, int | None]:
        # Do not retry schema writes from the reader. Pending migrations use
        # the same casefold scan as other reads of a locked or read-only file.
        if not self.memory.usable or not self.memory.path.exists():
            self._reset_generation()
            return 0, 0, None
        try:
            return self._load(
                query.strip(), direction, select_id, cancelled, preview, incremental=self.incremental
            )
        except BaseException:
            if self._owns_db:
                self.close()
            elif self.db is not None:
                try:
                    if self.db.in_transaction:
                        self.db.rollback()
                    self.db.set_progress_handler(None, 0)
                except sqlite3.Error:
                    pass
            raise

    @contextlib.contextmanager
    def _read_snapshot(
        self, db: sqlite3.Connection, cancelled: Callable[[], bool] | None = None,
    ) -> Iterator[None]:
        if cancelled is not None:
            db.set_progress_handler(cancelled, self._PROGRESS_STEPS)
        try:
            db.execute("BEGIN")
            yield
        finally:
            if cancelled is not None:
                db.set_progress_handler(None, 0)
            if db.in_transaction:
                db.rollback()

    def _load(
        self,
        query: str,
        direction: str | None,
        select_id: int | None,
        cancelled: Callable[[], bool],
        preview: Callable | None,
        *,
        incremental: bool,
    ) -> tuple[int, int, int | None]:
        if self.db is None:
            self.db = self.memory._open_manager_connection()
            self._owns_db = True
        db = self.db
        self._reset_generation()
        self._query = query
        self._needle = query.casefold()
        self._direction = direction
        self._stream_select_id = select_id

        with self._read_snapshot(db, cancelled):
            self._cursor_version = self._cache.sync(db)
            needle = self._needle
            total = _count_entries(db, None, self._cache)
            self._total = total

            if not needle:
                # Path 1: empty query or direction-only filter (covering index keyset).
                self._mode = "keyset"
                count = total if direction is None else _count_entries(db, direction, self._cache)
                self._count = count
                if count > 0:
                    page0 = _keyset_after(db, direction, None, self.PAGE)
                    self._page0_ids = array.array("q", (rid for rid, _ in page0))
                    self._cache_page_ids(0, list(self._page0_ids))
                    if len(page0) == self.PAGE:
                        self._page_cursors[0] = (page0[-1][1], page0[-1][0])
                    if page0 and direction not in self._cache.landmarks:
                        self._cache.landmarks[direction] = [(page0[0][1], page0[0][0])]
                        self._cache.landmarks_complete[direction] = count <= self._LANDMARK_STRIDE
                else:
                    self._page0_ids = array.array("q")
                    self._cache_page_ids(0, [])
                    self._cache.landmarks[direction] = []
                    self._cache.landmarks_complete[direction] = True
                self._selected = self._find_keyset_rank(db, direction, select_id) if select_id is not None else None
                self._stream_done = True
                if (
                    not incremental
                    and preview is not None
                    and select_id is None
                    and not self.memory._fts_pending
                    and self._page0_ids
                ):
                    preview(self._fetch_display_rows(db, self._page0_ids))
                return self._count, self._total, self._selected

            if self.memory._fts_pending or "\0" in needle:
                self._mode = "ids"
                where = "e.direction = :direction AND " if direction else ""
                rows = db.execute(
                    f"SELECT e.id FROM tm_entries e"
                    f" WHERE {where}contains_folded(e.source_text, e.target_text, :q)"
                    " ORDER BY e.updated_at DESC, e.id DESC",
                    {"direction": direction, "q": needle},
                ).fetchall()
                self._ids = array.array("q", (r[0] for r in rows))
                self._count = len(self._ids)
                self._selected = self._find_id_index(select_id)
                self._stream_done = True
                return self._count, self._total, self._selected

            # Path 2A: non-basic Unicode needle -> only tm_entries_unicode rows can match.
            if _NON_BASIC_RE.search(needle):
                self._mode = "ids"
                extra = self._query_unicode_pairs(db, direction, needle)
                self._ids = array.array("q", (rid for _, rid in extra))
                self._count = len(self._ids)
                self._selected = self._find_id_index(select_id)
                self._stream_done = True
                return self._count, self._total, self._selected

            basic_pred, pred_params, caseless = _basic_predicate(needle)
            need_unicode = (not caseless) and _has_unicode_rows(db, self._cache)

            # Path 2B: 3+ chars with selective FTS5 trigram frequency.
            if len(needle) >= 3:
                trigrams = _cover_trigrams(needle)
                min_df = _fts_min_df(db, trigrams)
                if min_df == 0 and not need_unicode:
                    self._mode = "ids"
                    self._count = 0
                    self._stream_done = True
                    return 0, self._total, None
                if min_df <= self._FTS_MAX_MIN_DF:
                    self._mode = "ids"
                    matched: list[tuple[str, int]] = []
                    if min_df > 0:
                        where = "e.direction = :direction AND " if direction else ""
                        params = {"direction": direction, "q": needle, "expr": " AND ".join(map(_fts_quote, trigrams))}
                        params.update(pred_params)
                        matched = [
                            (r[0], int(r[1]))
                            for r in db.execute(
                                f"SELECT e.updated_at, e.id FROM tm_fts f CROSS JOIN tm_entries e ON e.id = f.rowid"
                                f" WHERE tm_fts MATCH :expr AND {where}{basic_pred}"
                                " ORDER BY e.updated_at DESC, e.id DESC",
                                params,
                            )
                        ]
                    if need_unicode:
                        matched = self._merge_pairs(matched, self._query_unicode_pairs(db, direction, needle))
                    self._ids = array.array("q", (rid for _, rid in matched))
                    self._count = len(self._ids)
                    self._selected = self._find_id_index(select_id)
                    self._stream_done = True
                    return self._count, self._total, self._selected

            # Path 2C: selective 2-char query via fts5vocab prefix range + tail2 suffix indexes.
            elif len(needle) == 2:
                terms = _bigram_vocab_terms(db, needle, self._BIGRAM_MAX_TERMS, self._BIGRAM_MAX_DOCS)
                if terms is not None:
                    self._mode = "ids"
                    by_id: dict[int, str] = {}
                    where = "e.direction = :direction AND " if direction else ""
                    if terms:
                        params = {
                            "direction": direction,
                            "q": needle,
                            "expr": " OR ".join(map(_fts_quote, terms)),
                        }
                        params.update(pred_params)
                        for u, rid in db.execute(
                            f"SELECT e.updated_at, e.id FROM tm_fts f CROSS JOIN tm_entries e ON e.id = f.rowid"
                            f" WHERE tm_fts MATCH :expr AND {where}{basic_pred}",
                            params,
                        ):
                            by_id[int(rid)] = u
                    for row in _query_tail2_rows(db, direction, needle, "e.updated_at, e.id"):
                        by_id[int(row[1])] = row[0]
                    if need_unicode:
                        for u, rid in self._query_unicode_pairs(db, direction, needle):
                            by_id[rid] = u
                    ordered = sorted(((u, rid) for rid, u in by_id.items()), reverse=True)
                    self._ids = array.array("q", (rid for _, rid in ordered))
                    self._count = len(self._ids)
                    self._selected = self._find_id_index(select_id)
                    self._stream_done = True
                    if not incremental and preview is not None and select_id is None and self._ids:
                        preview(self._fetch_display_rows(db, self._ids[:self.PAGE]))
                    return self._count, self._total, self._selected

            # Path 3: short / high-frequency / low-selectivity streaming scan.
            self._start_stream(db, direction, needle, basic_pred, pred_params, need_unicode)
            if not incremental and preview is not None and select_id is None and self._ids:
                preview(self._fetch_display_rows(db, self._ids[:self.PAGE]))

        if not incremental:
            while not self._stream_done and not cancelled():
                self.step_scan(cancelled)
        return self._count, self._total, self._selected

    def _start_stream(
        self,
        db: sqlite3.Connection,
        direction: str | None,
        needle: str,
        basic_pred: str,
        pred_params: dict[str, object],
        need_unicode: bool,
    ) -> None:
        self._mode = "stream"
        self._stream_pred_sql = basic_pred
        self._stream_params = {"direction": direction, "q": needle, **pred_params}
        if need_unicode:
            self._stream_extra = self._query_unicode_pairs(db, direction, needle)
            self._stream_seen_extra = {rid for _, rid in self._stream_extra}
        else:
            self._stream_extra = []
            self._stream_seen_extra = set()
        self._stream_extra_idx = 0

        idx_name = "tm_entries_dir_updated" if direction else "tm_entries_updated"
        where = "e.direction = :direction AND " if direction else ""
        batch_params = dict(self._stream_params, limit=self.PAGE)
        rows = db.execute(
            f"SELECT e.id, e.updated_at FROM tm_entries e INDEXED BY {idx_name}"
            f" WHERE {where}{basic_pred}"
            " ORDER BY e.updated_at DESC, e.id DESC LIMIT :limit",
            batch_params,
        ).fetchall()

        self._append_stream_rows(rows)
        if len(rows) < self.PAGE:
            self._flush_stream_extra(None)
            self._stream_done = True
            self._stream_cursor = None
        else:
            last_cursor = (rows[-1][1], int(rows[-1][0]))
            self._flush_stream_extra(last_cursor)
            self._stream_cursor = last_cursor
            self._stream_done = False
            # Detect heavily out-of-order updated_at vs rowid to avoid O(N) random B-tree probes.
            batch_ids = [int(r[0]) for r in rows]
            inversions = sum(1 for a, b in zip(batch_ids, batch_ids[1:]) if b > a)
            if len(batch_ids) >= 8 and inversions > len(batch_ids) // 5:
                self._stream_strategy = "rowid"
                # Separate extrema let SQLite seek both ends instead of scanning the table.
                first, last = db.execute(
                    "SELECT (SELECT MIN(id) FROM tm_entries), (SELECT MAX(id) FROM tm_entries)"
                ).fetchone()
                self._stream_rowid_floor = first - 1
                self._stream_rowid_hi = last
                self._stream_rowid_acc = []
            else:
                self._stream_strategy = "index"

        self._count = len(self._ids)
        if self._stream_select_id is not None:
            self._selected = self._find_id_index(self._stream_select_id)

    def _append_stream_rows(self, rows: Sequence[sqlite3.Row]) -> None:
        extra = self._stream_extra
        extra_len = len(extra)
        e_idx = self._stream_extra_idx
        seen = self._stream_seen_extra
        ids = self._ids
        select_id = self._stream_select_id
        for row in rows:
            rid = int(row[0])
            u = row[1]
            if rid in seen:
                continue
            key = (u, rid)
            while e_idx < extra_len and extra[e_idx] > key:
                eid = extra[e_idx][1]
                if select_id is not None and eid == select_id and self._selected is None:
                    self._selected = len(ids)
                ids.append(eid)
                e_idx += 1
            if select_id is not None and rid == select_id and self._selected is None:
                self._selected = len(ids)
            ids.append(rid)
        self._stream_extra_idx = e_idx

    def _flush_stream_extra(self, floor: tuple[str, int] | None) -> None:
        extra = self._stream_extra
        extra_len = len(extra)
        e_idx = self._stream_extra_idx
        ids = self._ids
        select_id = self._stream_select_id
        while e_idx < extra_len and (floor is None or extra[e_idx] >= floor):
            eid = extra[e_idx][1]
            if select_id is not None and eid == select_id and self._selected is None:
                self._selected = len(ids)
            ids.append(eid)
            e_idx += 1
        self._stream_extra_idx = e_idx

    def step_scan(self, cancelled: Callable[[], bool]) -> bool:
        """Process one yieldable chunk of a Path 3 streaming scan. Returns True when complete."""
        if self._stream_done or self.db is None or self._mode != "stream":
            self._stream_done = True
            return True
        if cancelled():
            return False
        db = self.db
        with self._read_snapshot(db, cancelled):
            if self._stream_strategy == "rowid":
                self._step_stream_rowid(db)
            else:
                self._step_stream_index(db)
        self._count = len(self._ids)
        return self._stream_done

    def _step_stream_index(self, db: sqlite3.Connection) -> None:
        cursor = self._stream_cursor
        if cursor is None:
            self._flush_stream_extra(None)
            self._stream_done = True
            return
        direction = self._direction
        idx_name = "tm_entries_dir_updated" if direction else "tm_entries_updated"
        where = "e.direction = :direction AND " if direction else ""
        pred = self._stream_pred_sql
        cur_u, cur_id = cursor
        end = _advance_index_cursor(db, direction, cursor, self._STREAM_CHUNK)
        rows: list[sqlite3.Row] = []
        if end is not None:
            end_u, end_id = end
            if cur_u == end_u:
                rows.extend(
                    db.execute(
                        f"SELECT e.id, e.updated_at FROM tm_entries e INDEXED BY {idx_name}"
                        f" WHERE {where}e.updated_at = :cur_u AND e.id < :cur_id AND e.id >= :end_id AND {pred}"
                        " ORDER BY e.updated_at DESC, e.id DESC",
                        {**self._stream_params, "cur_u": cur_u, "cur_id": cur_id, "end_id": end_id},
                    ).fetchall()
                )
            else:
                rows.extend(
                    db.execute(
                        f"SELECT e.id, e.updated_at FROM tm_entries e INDEXED BY {idx_name}"
                        f" WHERE {where}e.updated_at = :cur_u AND e.id < :cur_id AND {pred}"
                        " ORDER BY e.updated_at DESC, e.id DESC",
                        {**self._stream_params, "cur_u": cur_u, "cur_id": cur_id},
                    ).fetchall()
                )
                rows.extend(
                    db.execute(
                        f"SELECT e.id, e.updated_at FROM tm_entries e INDEXED BY {idx_name}"
                        f" WHERE {where}e.updated_at < :cur_u AND e.updated_at > :end_u AND {pred}"
                        " ORDER BY e.updated_at DESC, e.id DESC",
                        {**self._stream_params, "cur_u": cur_u, "end_u": end_u},
                    ).fetchall()
                )
                rows.extend(
                    db.execute(
                        f"SELECT e.id, e.updated_at FROM tm_entries e INDEXED BY {idx_name}"
                        f" WHERE {where}e.updated_at = :end_u AND e.id >= :end_id AND {pred}"
                        " ORDER BY e.updated_at DESC, e.id DESC",
                        {**self._stream_params, "end_u": end_u, "end_id": end_id},
                    ).fetchall()
                )
            self._append_stream_rows(rows)
            self._flush_stream_extra(end)
            self._stream_cursor = end
        else:
            rows.extend(
                db.execute(
                    f"SELECT e.id, e.updated_at FROM tm_entries e INDEXED BY {idx_name}"
                    f" WHERE {where}e.updated_at = :cur_u AND e.id < :cur_id AND {pred}"
                    " ORDER BY e.updated_at DESC, e.id DESC",
                    {**self._stream_params, "cur_u": cur_u, "cur_id": cur_id},
                ).fetchall()
            )
            rows.extend(
                db.execute(
                    f"SELECT e.id, e.updated_at FROM tm_entries e INDEXED BY {idx_name}"
                    f" WHERE {where}e.updated_at < :cur_u AND {pred}"
                    " ORDER BY e.updated_at DESC, e.id DESC",
                    {**self._stream_params, "cur_u": cur_u},
                ).fetchall()
            )
            self._append_stream_rows(rows)
            self._flush_stream_extra(None)
            self._stream_cursor = None
            self._stream_done = True

    def _step_stream_rowid(self, db: sqlite3.Connection) -> None:
        cursor = self._stream_cursor
        if cursor is None or self._stream_rowid_hi <= self._stream_rowid_floor:
            self._finalize_rowid_stream()
            return
        hi = self._stream_rowid_hi
        lo = max(self._stream_rowid_floor, hi - self._STREAM_ROWID_CHUNK)
        direction = self._direction
        where = "e.direction = :direction AND " if direction else ""
        pred = self._stream_pred_sql
        cur_u, cur_id = cursor
        part = db.execute(
            f"SELECT e.updated_at, e.id FROM tm_entries e"
            f" WHERE e.id > :lo AND e.id <= :hi AND {where}(e.updated_at, e.id) < (:cur_u, :cur_id) AND {pred}",
            {**self._stream_params, "lo": lo, "hi": hi, "cur_u": cur_u, "cur_id": cur_id},
        ).fetchall()
        seen = self._stream_seen_extra
        acc = self._stream_rowid_acc
        for u, rid in part:
            rid_i = int(rid)
            if rid_i not in seen:
                acc.append((u, rid_i))
        self._stream_rowid_hi = lo
        if lo <= self._stream_rowid_floor:
            self._finalize_rowid_stream()

    def _finalize_rowid_stream(self) -> None:
        acc = self._stream_rowid_acc
        if self._stream_extra_idx < len(self._stream_extra):
            acc.extend(self._stream_extra[self._stream_extra_idx:])
            self._stream_extra_idx = len(self._stream_extra)
        acc.sort(reverse=True)
        ids = self._ids
        select_id = self._stream_select_id
        for _, rid in acc:
            if select_id is not None and rid == select_id and self._selected is None:
                self._selected = len(ids)
            ids.append(rid)
        self._stream_rowid_acc = []
        self._stream_cursor = None
        self._stream_done = True

    def step_landmarks(self, cancelled: Callable[[], bool]) -> bool:
        """Incrementally build sparse covering-index landmarks (every 1024 rows) for Path 1."""
        if not self.needs_landmarks or self.db is None:
            return True
        if cancelled():
            return False
        db = self.db
        direction = self._direction
        with self._read_snapshot(db, cancelled):
            self._cache.sync(db)
            landmarks = self._cache.landmarks.setdefault(direction, [])
            if not landmarks:
                first = _keyset_after(db, direction, None, 1)
                if not first:
                    self._cache.landmarks_complete[direction] = True
                    return True
                landmarks.append((first[0][1], first[0][0]))
            cur = landmarks[-1]
            for _ in range(self._LANDMARK_BATCH):
                if cancelled():
                    return False
                nxt = _advance_index_cursor(db, direction, cur, self._LANDMARK_STRIDE)
                if nxt is None:
                    self._cache.landmarks_complete[direction] = True
                    return True
                landmarks.append(nxt)
                cur = nxt
            return False

    def page(self, start: int) -> list[sqlite3.Row | None]:
        if self.db is None or start < 0:
            return []
        db = self.db
        with self._read_snapshot(db):
            if self._mode in ("ids", "stream"):
                page_ids = self._ids[start : start + self.PAGE]
                return self._fetch_display_rows(db, page_ids)
            if self._mode != "keyset":
                return []
            if start >= self._count:
                return []
            version = self._cache.sync(db)
            if version != self._cursor_version:
                self._page_cursors.clear()
                self._page0_ids = None
                self._page_ids_cache.clear()
                self._cursor_version = version
            if start == 0 and self._page0_ids is not None:
                self._cache_page_ids(0, list(self._page0_ids))
                return self._fetch_display_rows(db, self._page0_ids)
            rows = self._keyset_page_rows(db, start)
            page_ids = [rid for rid, _ in rows]
            self._cache_page_ids(start, page_ids)
            if len(rows) == self.PAGE:
                self._page_cursors[start] = (rows[-1][1], rows[-1][0])
            page = self._fetch_display_rows(db, page_ids)
            # Missing rows after external deletions are stable holes, not a growing stream tail.
            page.extend([None] * (min(self.PAGE, self._count - start) - len(page)))
            return page

    def _keyset_page_rows(self, db: sqlite3.Connection, start: int) -> list[tuple[int, str]]:
        direction = self._direction
        prev_cursor = self._page_cursors.get(start - self.PAGE)
        if prev_cursor is not None:
            return _keyset_after(db, direction, prev_cursor, self.PAGE)
        landmarks = self._cache.landmarks.get(direction)
        if landmarks:
            idx = start // self._LANDMARK_STRIDE
            if idx < len(landmarks):
                rem = start % self._LANDMARK_STRIDE
                return _keyset_after(db, direction, landmarks[idx], self.PAGE, inclusive=True, offset=rem)
            last_idx = len(landmarks) - 1
            rem = start - last_idx * self._LANDMARK_STRIDE
            return _keyset_after(db, direction, landmarks[last_idx], self.PAGE, inclusive=True, offset=rem)
        return _keyset_after(db, direction, None, self.PAGE, offset=start)

    def detail(self, index: int) -> TmEntry | None:
        if self.db is None or index < 0:
            return None
        with self._read_snapshot(self.db):
            return self._read_detail(self.db, index)

    def _read_detail(self, db: sqlite3.Connection, index: int) -> TmEntry | None:
        row_id: int | None = None
        if self._mode in ("ids", "stream"):
            if index < len(self._ids):
                row_id = int(self._ids[index])
        elif self._mode == "keyset":
            start = index - index % self.PAGE
            cached_ids = self._page_ids_cache.get(start)
            if cached_ids is not None:
                offset = index - start
                if offset < len(cached_ids):
                    row_id = cached_ids[offset]
            elif index < self._count:
                self._cache.sync(db)
                landmarks = self._cache.landmarks.get(self._direction)
                if landmarks:
                    idx = index // self._LANDMARK_STRIDE
                    if idx < len(landmarks):
                        rem = index % self._LANDMARK_STRIDE
                        hit = _keyset_after(
                            db, self._direction, landmarks[idx], 1, inclusive=True, offset=rem
                        )
                    else:
                        last_idx = len(landmarks) - 1
                        rem = index - last_idx * self._LANDMARK_STRIDE
                        hit = _keyset_after(
                            db, self._direction, landmarks[last_idx], 1, inclusive=True, offset=rem
                        )
                else:
                    hit = _keyset_after(db, self._direction, None, 1, offset=index)
                if hit:
                    row_id = hit[0][0]
        if row_id is None:
            return None
        return self.detail_by_id(row_id)

    def detail_by_id(self, entry_id: int) -> TmEntry | None:
        """Resolve the identity displayed by the view, independent of the current sort order."""
        if self.db is None:
            return None
        row = self.db.execute("SELECT * FROM tm_entries WHERE id = ?", (entry_id,)).fetchone()
        return TmEntry(**row) if row else None

    def _cache_page_ids(self, start: int, ids: list[int]) -> None:
        self._page_ids_cache[start] = ids
        self._page_ids_cache.move_to_end(start)
        while len(self._page_ids_cache) > self._MAX_PAGE_ID_CACHE:
            self._page_ids_cache.popitem(last=False)

    def _find_id_index(self, target_id: int | None) -> int | None:
        if target_id is None:
            return None
        try:
            return self._ids.index(target_id)
        except ValueError:
            return None

    @staticmethod
    def _find_keyset_rank(db: sqlite3.Connection, direction: str | None, select_id: int) -> int | None:
        row = db.execute("SELECT updated_at, direction FROM tm_entries WHERE id = ?", (select_id,)).fetchone()
        if row is None or (direction is not None and row[1] != direction):
            return None
        u_sel = row[0]
        dir_sql = "direction = ? AND " if direction else ""
        dir_arg = (direction,) if direction else ()
        higher_u = int(
            db.execute(
                f"SELECT COUNT(*) FROM tm_entries WHERE {dir_sql}updated_at > ?",
                (*dir_arg, u_sel),
            ).fetchone()[0]
        )
        same_u_higher_id = int(
            db.execute(
                f"SELECT COUNT(*) FROM tm_entries WHERE {dir_sql}updated_at = ? AND id > ?",
                (*dir_arg, u_sel, select_id),
            ).fetchone()[0]
        )
        return higher_u + same_u_higher_id

    @staticmethod
    def _query_unicode_pairs(
        db: sqlite3.Connection, direction: str | None, needle: str
    ) -> list[tuple[str, int]]:
        return [
            (r[0], int(r[1]))
            for r in _query_unicode_rows(db, direction, needle, "e.updated_at, e.id")
        ]

    @staticmethod
    def _merge_pairs(
        primary: list[tuple[str, int]], extra: list[tuple[str, int]]
    ) -> list[tuple[str, int]]:
        if not extra:
            return primary
        by_id: dict[int, str] = {rid: u for u, rid in primary}
        for u, rid in extra:
            by_id[rid] = u
        return sorted(((u, rid) for rid, u in by_id.items()), reverse=True)

    @classmethod
    def _fetch_display_rows(
        cls, db: sqlite3.Connection, page_ids: Sequence[int]
    ) -> list[sqlite3.Row | None]:
        if not page_ids:
            return []
        ordered_unique = sorted(set(page_ids))
        placeholders = ",".join("?" for _ in ordered_unique)
        by_id = {
            row["id"]: row
            for row in db.execute(
                f"SELECT {cls._DISPLAY} FROM tm_entries e WHERE e.id IN ({placeholders})",
                ordered_unique,
            )
        }
        return [by_id.get(row_id) for row_id in page_ids]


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
