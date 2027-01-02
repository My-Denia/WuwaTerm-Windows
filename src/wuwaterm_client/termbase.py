"""The local user termbase, format ``wuwaterm-termbase-v1``.

The contract is Web's ``contracts/termbase-v1/SPEC.md`` (pinned in
``contracts/sources.json``) and Core's ADR 0021. This module is the Windows
reader, writer and reference matcher, plus the one file the desktop keeps.

A termbase is never written into a ``.wuwaterm`` manuscript, never leaves the
machine, and never alters official dictionary results, review verdicts or
translations. The file lives next to ``config.json`` in per-user app data and
shares nothing with device credentials.
"""

from __future__ import annotations

import datetime
import difflib
import json
import math
import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Final, Literal, TypedDict

from wuwaterm.native_kernel import TermScanner, utf16_to_scalar

from .file_io import atomic_write_bytes

TERMBASE_FORMAT: Final = "wuwaterm-termbase-v1"
TERMBASE_SCHEMA_VERSION: Final = 1
TERMBASE_FILE_NAME: Final = "termbase.json"

TERMBASE_DIRECTION_VALUES: Final[tuple[str, ...]] = ("en", "zh")
TERMBASE_KIND_VALUES: Final[tuple[str, ...]] = ("community_term", "preferred_term", "do_not_translate")

MAX_TERMBASE_BYTES: Final = 1_048_576
MAX_TERMBASE_ENTRIES: Final = 2000
ID_SCALARS: Final = (1, 64)
SOURCE_SCALARS: Final = (1, 120)
TARGET_SCALARS: Final = (1, 160)
NOTE_SCALARS: Final = (0, 160)
# Nesting deeper than a termbase can legitimately be (file, entries, entry).
_MAX_DEPTH: Final = 8

TERMBASE_ERROR_CODES: Final[tuple[str, ...]] = (
    "termbase_not_json",
    "termbase_too_large",
    "termbase_too_many_entries",
    "termbase_duplicate_key",
    "termbase_forbidden_key",
    "termbase_nul",
    "termbase_surrogate",
    "termbase_non_finite",
    "termbase_invalid_content",
)

TermbaseDirection = Literal["en", "zh"]
TermbaseKind = Literal["community_term", "preferred_term", "do_not_translate"]


class TermbaseEntry(TypedDict):
    id: str
    source: str
    target: str
    direction: TermbaseDirection
    kind: TermbaseKind
    note: str
    updated_at: str


class Termbase(TypedDict):
    format: Literal["wuwaterm-termbase-v1"]
    schema_version: Literal[1]
    updated_at: str
    entries: list[TermbaseEntry]


class TermbaseError(ValueError):
    """A refused file. ``detail`` names the offending location; it never carries file content."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


# -- timestamps ---------------------------------------------------------------

_TIMESTAMP = re.compile(
    r"(\d{4})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])T([01]\d|2[0-3]):([0-5]\d):([0-5]\d)(?:\.\d{1,9})?Z"
)
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _days_in(year: int, month: int) -> int:
    if month == 2:
        return 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28
    return 30 if month in (4, 6, 9, 11) else 31


def is_termbase_timestamp(value: object) -> bool:
    """RFC 3339 UTC instant: uppercase ``T``/``Z``, optional 1..9 digit fraction, valid calendar day."""
    if not isinstance(value, str) or not value.isascii():
        return False
    match = _TIMESTAMP.fullmatch(value)
    return match is not None and int(match.group(3)) <= _days_in(int(match.group(1)), int(match.group(2)))


def termbase_now(now: datetime.datetime | None = None) -> str:
    """The current UTC instant to the second."""
    moment = now if now is not None else datetime.datetime.now(datetime.UTC)
    return moment.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- strict JSON reader -------------------------------------------------------

_FORBIDDEN_KEYS = frozenset({"__proto__", "constructor", "prototype"})
_WS_RE = re.compile(r"[ \t\n\r]*")
_NUM_RE = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_STR_BODY_RE = re.compile(r'[^"\\\x00-\x1f]*')
_HEX4_RE = re.compile(r"[0-9a-fA-F]{4}")
_LOW_SURR_RE = re.compile(r"\\u([dD][c-fC-F][0-9a-fA-F]{2})")
_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


class _JsonRefusal(Exception):
    """Sentinel triggering left-to-right first-error diagnosis on rejected JSON."""


def _has_lone_surrogate(text: str) -> bool:
    return _LONE_SURROGATE.search(text) is not None


def _check_json_string(value: str, where: str) -> None:
    if "\u0000" in value:
        raise TermbaseError("termbase_nul", where)
    if _has_lone_surrogate(value):
        raise TermbaseError("termbase_surrogate", where)


def _fast_parse_constant(_word: str) -> object:
    raise _JsonRefusal


def _fast_parse_float(literal: str) -> float:
    number = float(literal)
    if not math.isfinite(number):
        raise _JsonRefusal
    return number


def _fast_parse_int(literal: str) -> int:
    if len(literal) > 308 and not math.isfinite(float(literal)):
        raise _JsonRefusal
    return int(literal)


def _fast_object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if ("\u0000" in key or _has_lone_surrogate(key) or key in _FORBIDDEN_KEYS or key in obj
                or (isinstance(value, str) and ("\u0000" in value or _has_lone_surrogate(value)))):
            raise _JsonRefusal
        obj[key] = value
    return obj


def _first_json_error(text: str) -> TermbaseError:
    """Walk ``text`` strictly left-to-right to report the first contract refusal."""
    n = len(text)
    pos = 0

    def not_json(what: str) -> TermbaseError:
        return TermbaseError("termbase_not_json", f"{what} at character {pos} of {n}")

    def skip() -> None:
        nonlocal pos
        pos = _WS_RE.match(text, pos).end()  # type: ignore[union-attr]

    def read_str() -> str:
        nonlocal pos
        pos += 1
        out: list[str] = []
        while True:
            chunk = _STR_BODY_RE.match(text, pos)
            if chunk and chunk.end() > pos:
                out.append(text[pos:chunk.end()])
                pos = chunk.end()
            if pos >= n:
                raise not_json("unterminated string")
            ch = text[pos]
            if ch == '"':
                pos += 1
                return "".join(out)
            if ch == "\u0000":
                raise TermbaseError("termbase_nul", f"character {pos}")
            if ch < " ":
                raise not_json("control character in string")
            esc = text[pos + 1] if pos + 1 < n else None
            if esc is None:
                raise not_json("unterminated escape")
            if esc != "u":
                if esc not in _ESCAPES:
                    raise not_json("unknown escape")
                out.append(_ESCAPES[esc])
                pos += 2
                continue
            digits = text[pos + 2 : pos + 6]
            if not _HEX4_RE.fullmatch(digits):
                raise not_json("bad unicode escape")
            unit, at = int(digits, 16), pos
            pos += 6
            if unit == 0:
                raise TermbaseError("termbase_nul", f"escape at character {at}")
            if 0xD800 <= unit <= 0xDBFF:
                low_m = _LOW_SURR_RE.match(text, pos)
                if low_m is None:
                    raise TermbaseError("termbase_surrogate", f"escape at character {at}")
                out.append(chr(0x10000 + ((unit - 0xD800) << 10) + (int(low_m.group(1), 16) - 0xDC00)))
                pos += 6
            elif 0xDC00 <= unit <= 0xDFFF:
                raise TermbaseError("termbase_surrogate", f"escape at character {at}")
            else:
                out.append(chr(unit))

    def walk(depth: int) -> None:
        nonlocal pos
        if depth > _MAX_DEPTH:
            raise TermbaseError("termbase_invalid_content", f"nesting deeper than {_MAX_DEPTH}")
        skip()
        if pos >= n:
            raise not_json("unexpected end")
        ch = text[pos]
        if ch == "{":
            pos += 1
            seen: set[str] = set()
            skip()
            if pos < n and text[pos] == "}":
                pos += 1
                return
            while True:
                skip()
                if pos >= n or text[pos] != '"':
                    raise not_json("expected a key")
                key = read_str()
                if key in _FORBIDDEN_KEYS:
                    raise TermbaseError("termbase_forbidden_key", key)
                if key in seen:
                    raise TermbaseError("termbase_duplicate_key", key[:40])
                seen.add(key)
                skip()
                if pos >= n or text[pos] != ":":
                    raise not_json("expected a colon")
                pos += 1
                walk(depth + 1)
                skip()
                if pos < n and text[pos] == ",":
                    pos += 1
                    continue
                if pos < n and text[pos] == "}":
                    pos += 1
                    return
                raise not_json("expected a comma or a closing brace")
        if ch == "[":
            pos += 1
            skip()
            if pos < n and text[pos] == "]":
                pos += 1
                return
            while True:
                walk(depth + 1)
                skip()
                if pos < n and text[pos] == ",":
                    pos += 1
                    continue
                if pos < n and text[pos] == "]":
                    pos += 1
                    return
                raise not_json("expected a comma or a closing bracket")
        if ch == '"':
            read_str()
            return
        for word in ("true", "false", "null"):
            if text.startswith(word, pos):
                pos += len(word)
                return
        for word in ("NaN", "Infinity", "-Infinity"):
            if text.startswith(word, pos):
                raise TermbaseError("termbase_non_finite", word)
        m = _NUM_RE.match(text, pos)
        if m is None:
            raise not_json("unexpected character")
        pos = m.end()
        if not math.isfinite(float(m.group(0))):
            raise TermbaseError("termbase_non_finite", "number out of range")

    try:
        walk(0)
        skip()
        if pos < n:
            raise not_json("content after the value")
    except TermbaseError as err:
        return err
    return TermbaseError("termbase_not_json", "invalid JSON")


def _read_json(text: str) -> object:
    """RFC 8259 JSON via stdlib ``json.loads`` fast path with left-to-right refusal order."""
    try:
        root = json.loads(
            text,
            object_pairs_hook=_fast_object_pairs,
            parse_float=_fast_parse_float,
            parse_int=_fast_parse_int,
            parse_constant=_fast_parse_constant,
        )
        stack: list[tuple[object, int]] = [(root, 0)]
        while stack:
            val, depth = stack.pop()
            if depth > _MAX_DEPTH:
                raise _JsonRefusal
            if isinstance(val, str):
                if "\u0000" in val or _has_lone_surrogate(val):
                    raise _JsonRefusal
            elif isinstance(val, list):
                next_depth = depth + 1
                stack.extend((item, next_depth) for item in val)
            elif isinstance(val, dict):
                next_depth = depth + 1
                for item in val.values():
                    if isinstance(item, (list, dict)):
                        stack.append((item, next_depth))
                    elif next_depth > _MAX_DEPTH:
                        raise _JsonRefusal
        return root
    except (_JsonRefusal, json.JSONDecodeError, RecursionError):
        raise _first_json_error(text) from None


# -- validation ---------------------------------------------------------------

_TOP_KEYS = ("format", "schema_version", "updated_at", "entries")
_ENTRY_KEYS = ("id", "source", "target", "direction", "kind", "note", "updated_at")


def _invalid(path: str, why: str) -> TermbaseError:
    return TermbaseError("termbase_invalid_content", f"{path}: {why}")


def _exact_keys(value: dict, keys: Sequence[str], path: str) -> None:
    for key in value:
        if key not in keys:
            raise _invalid(f"{path}.{key}", "unknown key")
    for key in keys:
        if key not in value:
            raise _invalid(f"{path}.{key}", "missing key")


def _bounded_string(value: object, path: str, bounds: tuple[int, int]) -> str:
    if not isinstance(value, str):
        raise _invalid(path, "expected a string")
    _check_json_string(value, path)
    low, high = bounds
    if not low <= len(value) <= high:
        raise _invalid(path, f"expected {low}..{high} characters, got {len(value)}")
    return value


def validate_entry(value: object, index: int = 0) -> TermbaseEntry:
    path = f"entries[{index}]"
    if not isinstance(value, dict):
        raise _invalid(path, "expected an object")
    _exact_keys(value, _ENTRY_KEYS, path)
    direction, kind = value["direction"], value["kind"]
    if not isinstance(direction, str) or direction not in TERMBASE_DIRECTION_VALUES:
        raise _invalid(f"{path}.direction", 'expected "en" or "zh"')
    if not isinstance(kind, str) or kind not in TERMBASE_KIND_VALUES:
        raise _invalid(f"{path}.kind", "unknown kind")
    if not is_termbase_timestamp(value["updated_at"]):
        raise _invalid(f"{path}.updated_at", "expected an RFC 3339 UTC timestamp")
    return {
        "id": _bounded_string(value["id"], f"{path}.id", ID_SCALARS),
        "source": _bounded_string(value["source"], f"{path}.source", SOURCE_SCALARS),
        "target": _bounded_string(value["target"], f"{path}.target", TARGET_SCALARS),
        "direction": direction,  # type: ignore[typeddict-item]
        "kind": kind,  # type: ignore[typeddict-item]
        "note": _bounded_string(value["note"], f"{path}.note", NOTE_SCALARS),
        "updated_at": value["updated_at"],
    }


def validate_termbase(value: object) -> Termbase:
    """Checks a termbase value against the contract and returns a clean copy."""
    if not isinstance(value, dict):
        raise _invalid("$", "expected an object")
    _exact_keys(value, _TOP_KEYS, "$")
    if value["format"] != TERMBASE_FORMAT or not isinstance(value["format"], str):
        raise _invalid("$.format", f'expected "{TERMBASE_FORMAT}"')
    version = value["schema_version"]
    if isinstance(version, bool) or not isinstance(version, (int, float)) or version != TERMBASE_SCHEMA_VERSION:
        raise _invalid("$.schema_version", f"expected {TERMBASE_SCHEMA_VERSION}")
    if not is_termbase_timestamp(value["updated_at"]):
        raise _invalid("$.updated_at", "expected an RFC 3339 UTC timestamp")
    entries = value["entries"]
    if not isinstance(entries, list):
        raise _invalid("$.entries", "expected an array")
    if len(entries) > MAX_TERMBASE_ENTRIES:
        raise TermbaseError("termbase_too_many_entries", f"{len(entries)} entries")
    seen: set[str] = set()
    clean: list[TermbaseEntry] = []
    for index, item in enumerate(entries):
        entry = validate_entry(item, index)
        if entry["id"] in seen:
            raise _invalid(f"entries[{index}].id", "duplicate id")
        seen.add(entry["id"])
        clean.append(entry)
    return {
        "format": TERMBASE_FORMAT,
        "schema_version": TERMBASE_SCHEMA_VERSION,
        "updated_at": value["updated_at"],
        "entries": clean,
    }


# -- reading and writing ------------------------------------------------------


def parse_termbase_bytes(data: bytes) -> Termbase:
    """Reads a termbase from exact bytes; the 1 MiB limit applies before decoding."""
    if len(data) > MAX_TERMBASE_BYTES:
        raise TermbaseError("termbase_too_large", f"{len(data)} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise TermbaseError("termbase_not_json", "not valid UTF-8") from None
    if "\u0000" in text:
        raise TermbaseError("termbase_nul", "NUL byte")
    return validate_termbase(_read_json(text))


def _serialize_clean(clean: Termbase) -> bytes:
    text = (
        json.dumps(
            {
                "format": clean["format"],
                "schema_version": clean["schema_version"],
                "updated_at": clean["updated_at"],
                "entries": [
                    {key: entry[key] for key in _ENTRY_KEYS}  # type: ignore[literal-required]
                    for entry in clean["entries"]
                ],
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )
    data = text.encode("utf-8")
    if len(data) > MAX_TERMBASE_BYTES:
        raise TermbaseError("termbase_too_large", f"{len(data)} bytes")
    return data


def serialize_termbase(termbase: Termbase) -> bytes:
    """Canonical file bytes: contract key order, 2-space indent, LF, trailing newline, UTF-8 no BOM."""
    return _serialize_clean(validate_termbase(termbase))


def empty_termbase(now: str | None = None) -> Termbase:
    return {
        "format": TERMBASE_FORMAT,
        "schema_version": TERMBASE_SCHEMA_VERSION,
        "updated_at": now or termbase_now(),
        "entries": [],
    }


def next_entry_id(entries: Iterable[TermbaseEntry]) -> str:
    """The next free ``tb-NNN`` id for a list of entries."""
    taken = {entry["id"] for entry in entries}
    number = len(taken) + 1
    while (candidate := f"tb-{number:03d}") in taken:
        number += 1
    return candidate


# -- the file the desktop keeps -----------------------------------------------


def termbase_path(base_dir: Path | None = None) -> Path:
    """``%APPDATA%/WuwaTerm/termbase.json`` beside ``config.json``; never a place the credential lives."""
    if base_dir is None:
        from .config import app_data_dir

        base_dir = app_data_dir()
    return base_dir / TERMBASE_FILE_NAME


def write_file_atomically(path: Path, data: bytes, *, make_parents: bool = False) -> None:
    """Write ``data`` to ``path`` via same-directory temp file, fsync, and atomic replace."""
    if make_parents:
        path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, data)


class TermbaseUnavailable(RuntimeError):
    """The stored file is refused or unreadable, so it is never overwritten by a single edit."""


def _read_file_bytes(path: Path) -> bytes | None:
    try:
        with path.open("rb") as handle:
            return handle.read(MAX_TERMBASE_BYTES + 1)
    except FileNotFoundError:
        return None


class TermbaseStore:
    """The person's termbase: loaded from one local file, saved atomically on every change."""

    def __init__(self, path: Path | None = None, *, clock: Callable[[], str] = termbase_now) -> None:
        self.path = path if path is not None else termbase_path()
        self._clock = clock
        self._termbase: Termbase = empty_termbase(self._clock())
        self.error: TermbaseError | OSError | None = None
        self.version: int = 0
        self.reload()

    def reload(self) -> None:
        try:
            data = _read_file_bytes(self.path)
            self._termbase = empty_termbase(self._clock()) if data is None else parse_termbase_bytes(data)
            self.error = None
        except (TermbaseError, OSError) as exc:
            self._termbase, self.error = empty_termbase(self._clock()), exc
        self.version += 1

    @property
    def entries(self) -> list[TermbaseEntry]:
        return [dict(entry) for entry in self._termbase["entries"]]  # type: ignore[misc]

    @property
    def raw_entries(self) -> Sequence[TermbaseEntry]:
        """Read-only view of stored entries without copying every dict."""
        return self._termbase["entries"]

    @property
    def termbase(self) -> Termbase:
        return validate_termbase(self._termbase)

    @property
    def usable(self) -> bool:
        return self.error is None

    def __len__(self) -> int:
        return len(self._termbase["entries"])

    def _commit(self, candidate: Termbase) -> None:
        clean = validate_termbase(candidate)
        write_file_atomically(self.path, _serialize_clean(clean), make_parents=True)
        self._termbase = clean
        self.error = None
        self.version += 1

    def _require_usable(self) -> None:
        if self.error is not None:
            raise TermbaseUnavailable(str(self.error))

    def _next(self, entries: list[TermbaseEntry]) -> Termbase:
        return {
            "format": TERMBASE_FORMAT,
            "schema_version": TERMBASE_SCHEMA_VERSION,
            "updated_at": self._clock(),
            "entries": entries,
        }

    def add(self, *, source: str, target: str, direction: str, kind: str, note: str = "") -> TermbaseEntry:
        self._require_usable()
        entries = self.entries
        entry: TermbaseEntry = {
            "id": next_entry_id(entries),
            "source": source,
            "target": target,
            "direction": direction,  # type: ignore[typeddict-item]
            "kind": kind,  # type: ignore[typeddict-item]
            "note": note,
            "updated_at": self._clock(),
        }
        entries.append(entry)
        self._commit(self._next(entries))
        return dict(entry)  # type: ignore[return-value]

    def update(self, entry_id: str, *, source: str, target: str, direction: str, kind: str, note: str = "") -> TermbaseEntry:
        self._require_usable()
        entries = self.entries
        for index, existing in enumerate(entries):
            if existing["id"] == entry_id:
                entries[index] = {
                    "id": entry_id,
                    "source": source,
                    "target": target,
                    "direction": direction,  # type: ignore[typeddict-item]
                    "kind": kind,  # type: ignore[typeddict-item]
                    "note": note,
                    "updated_at": self._clock(),
                }
                self._commit(self._next(entries))
                return dict(entries[index])  # type: ignore[return-value]
        raise KeyError(entry_id)

    def remove(self, entry_id: str) -> None:
        self._require_usable()
        entries = self.entries
        kept = [entry for entry in entries if entry["id"] != entry_id]
        if len(kept) == len(entries):
            raise KeyError(entry_id)
        self._commit(self._next(kept))

    def promote(
        self,
        *,
        source: str,
        target: str,
        direction: str,
        kind: str = "preferred_term",
        note: str = "",
        existing_entry_id: str | None = None,
        expected_target: str | None = None,
    ) -> tuple[TermbaseEntry, bool]:
        """Saves one extracted lexical pair, updating one entry in place when it still matches."""
        self._require_usable()
        clean_source, clean_target, clean_note = source.strip(), target.strip(), note.strip()
        entries = self._termbase["entries"]
        exact = find_matching_termbase_entry(entries, source=clean_source, target=clean_target, direction=direction)
        if exact is not None:
            return dict(exact), False  # type: ignore[return-value]
        if existing_entry_id is not None:
            existing = next((entry for entry in entries if entry["id"] == existing_entry_id), None)
            if existing is not None and self._promote_target_still_matches(
                existing, source=clean_source, direction=direction, expected_target=expected_target
            ):
                effective_kind = existing["kind"] if kind != "do_not_translate" else kind
                updated = self.update(
                    existing_entry_id,
                    source=clean_source,
                    target=clean_target,
                    direction=direction,
                    kind=effective_kind,
                    note=clean_note or existing["note"],
                )
                return updated, True
        return self.add(
            source=clean_source, target=clean_target, direction=direction, kind=kind, note=clean_note,
        ), False

    @staticmethod
    def _promote_target_still_matches(
        existing: TermbaseEntry, *, source: str, direction: str, expected_target: str | None
    ) -> bool:
        return (
            existing["direction"] == direction
            and existing["source"].strip().lower() == source.lower()
            and (expected_target is None or existing["target"].strip() == expected_target.strip())
        )

    def replace(self, termbase: Termbase) -> None:
        self._commit(termbase)

    def reset(self) -> None:
        self._commit(empty_termbase(self._clock()))


def import_termbase_file(path: Path) -> Termbase:
    data = _read_file_bytes(Path(path))
    if data is None:
        raise FileNotFoundError(str(path))
    return parse_termbase_bytes(data)


def export_termbase_file(termbase: Termbase, path: Path) -> None:
    write_file_atomically(Path(path), serialize_termbase(termbase))


# -- reference matching -------------------------------------------------------

MATCH_TEXT_LIMIT: Final = 100_000
MATCH_SPANS_PER_ENTRY: Final = 20

# Script blocks without inter-word spaces (Han, Hiragana, Katakana, Hangul).
_CJK_RANGES: Final[tuple[tuple[int, int], ...]] = (
    (0x1100, 0x11FF), (0x2E80, 0x2FDF), (0x3005, 0x3007), (0x3021, 0x3029), (0x3038, 0x303B),
    (0x3041, 0x3096), (0x309D, 0x309F), (0x30A1, 0x30FA), (0x30FD, 0x30FF), (0x3105, 0x312F),
    (0x3131, 0x318E), (0x31A0, 0x31BF), (0x31F0, 0x31FF), (0x3200, 0x321E), (0x3220, 0x3247),
    (0x3260, 0x327E), (0x32D0, 0x32FE), (0x3300, 0x3357), (0x3400, 0x4DBF), (0x4E00, 0x9FFF),
    (0xA960, 0xA97C), (0xAC00, 0xD7A3), (0xD7B0, 0xD7C6), (0xD7CB, 0xD7FB), (0xF900, 0xFAFF),
    (0xFF66, 0xFF9D), (0xFFA0, 0xFFDC), (0x1B000, 0x1B16F), (0x1F200, 0x1F200),
    (0x20000, 0x2FA1F), (0x30000, 0x323AF),
)


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return code >= 0x1100 and any(low <= code <= high for low, high in _CJK_RANGES)


def _is_word(ch: str) -> bool:
    """A letter, digit or underscore that is not CJK."""
    return (ch.isalnum() or ch == "_") and not _is_cjk(ch)


@dataclass(frozen=True)
class TermbaseSpan:
    start: int
    end: int


@dataclass(frozen=True)
class TermbaseMatch:
    entry: TermbaseEntry
    count: int
    spans: tuple[TermbaseSpan, ...]


@dataclass(frozen=True)
class TermbaseMatches:
    matches: tuple[TermbaseMatch, ...]
    truncated: bool


def _utf16_cut(text: str, limit: int) -> tuple[str, bool]:
    """``text`` cut to at most ``limit`` UTF-16 code units via Rust, never splitting an astral char."""
    if len(text) <= limit // 2:
        return text, False
    cut = utf16_to_scalar(text, limit)
    return (text[:cut], True) if cut < len(text) else (text, False)


_SCAN_CHUNK_SCALARS: Final = 1024

# Exact 1-to-1 Python ``re.IGNORECASE`` canonical folding map beyond ``str.lower()``.
_EXTRA_CASE_FOLD: dict[int, int] = {
    0x0131: 0x0069, 0x017F: 0x0073, 0x03BC: 0x00B5, 0x03B9: 0x0345, 0x1FBE: 0x0345,
    0x1FD3: 0x0390, 0x1FE3: 0x03B0, 0x03D0: 0x03B2, 0x03F5: 0x03B5, 0x03D1: 0x03B8,
    0x03F0: 0x03BA, 0x03D6: 0x03C0, 0x03F1: 0x03C1, 0x03C3: 0x03C2, 0x03D5: 0x03C6,
    0x1C80: 0x0432, 0x1C81: 0x0434, 0x1C82: 0x043E, 0x1C83: 0x0441, 0x1C84: 0x0442,
    0x1C85: 0x0442, 0x1C86: 0x044A, 0x1C87: 0x0463, 0xA64B: 0x1C88, 0x1E9B: 0x1E61,
    0xFB06: 0xFB05,
}
try:
    import re._casefix as _re_casefix  # type: ignore[import-not-found]

    for _cp, _others in _re_casefix._EXTRA_CASES.items():
        _rep = min(_cp, *_others)
        if _cp != _rep:
            _EXTRA_CASE_FOLD[_cp] = _rep
except (ImportError, AttributeError):
    pass
_EXTRA_CASE_FOLD_RE = re.compile("[" + "".join(re.escape(chr(cp)) for cp in sorted(_EXTRA_CASE_FOLD)) + "]")


def _fold_ignorecase(text: str) -> str:
    """Exact 1-to-1 length-preserving case fold matching Python ``re.IGNORECASE``."""
    if text.isascii():
        return text.lower()
    if "\u0130" in text:
        text = text.replace("\u0130", "i")
    folded = text.lower()
    if _EXTRA_CASE_FOLD_RE.search(folded):
        folded = folded.translate(_EXTRA_CASE_FOLD)
    return folded


@lru_cache(maxsize=16)
def _term_scanner(surfaces: tuple[str, ...]) -> TermScanner:
    return TermScanner(surfaces)


def match_termbase(entries: Iterable[TermbaseEntry], text: str, direction: str) -> TermbaseMatches:
    """Entries of ``direction`` whose source surface occurs literally in ``text``.

    Uses a chunked Rust Aho-Corasick ``TermAutomaton`` over exact 1-to-1
    ``re.IGNORECASE``-folded surfaces so peak memory stays bounded even on
    pathologically overlapping patterns.
    """
    if not text:
        return TermbaseMatches((), False)
    dir_entries = [entry for entry in entries if entry["direction"] == direction]
    if not dir_entries:
        return TermbaseMatches((), False)
    scanned, truncated = _utf16_cut(text, MATCH_TEXT_LIMIT)
    folded = _fold_ignorecase(scanned)

    groups: dict[str, dict[tuple[bool, bool], list[tuple[int, TermbaseEntry]]]] = {}
    for order, entry in enumerate(dir_entries):
        surface = entry["source"]
        key = _fold_ignorecase(surface)
        bounds = (_is_word(surface[0]), _is_word(surface[-1]))
        groups.setdefault(key, {}).setdefault(bounds, []).append((order, entry))

    surfaces = tuple(groups)
    scanner = _term_scanner(surfaces)
    pat_specs: list[list[tuple[bool, bool, list[tuple[int, TermbaseEntry]]]]] = [
        [(cb, ca, bucket) for (cb, ca), bucket in by_bounds.items()]
        for by_bounds in groups.values()
    ]
    # Per (pat_id, spec_idx) state: [last_end, count, spans]
    states: dict[tuple[int, int], list] = {}
    scanned_len = len(scanned)
    max_len = max(len(s) for s in surfaces)

    for emit_start in range(0, scanned_len, _SCAN_CHUNK_SCALARS):
        emit_end = min(emit_start + _SCAN_CHUNK_SCALARS, scanned_len)
        win_end = min(emit_end + max_len - 1, scanned_len)
        window = folded if (emit_start == 0 and win_end == scanned_len) else folded[emit_start:win_end]
        limit_local = emit_end - emit_start
        for ls, le, pat_id in scanner.find_all(window):
            if ls >= limit_local:
                continue
            start, end = emit_start + ls, emit_start + le
            for spec_idx, (check_before, check_after, _) in enumerate(pat_specs[pat_id]):
                state_key = (pat_id, spec_idx)
                state = states.get(state_key)
                if state is not None and start < state[0]:
                    continue
                if (check_before and start > 0 and _is_word(scanned[start - 1])) or (
                    check_after and end < scanned_len and _is_word(scanned[end])
                ):
                    continue
                if state is None:
                    state = [end, 1, [TermbaseSpan(start, end)]]
                    states[state_key] = state
                else:
                    state[0] = end
                    state[1] += 1
                    if len(state[2]) < MATCH_SPANS_PER_ENTRY:
                        state[2].append(TermbaseSpan(start, end))

    ordered_hits: list[tuple[int, int, TermbaseMatch]] = []
    for (pat_id, spec_idx), state in states.items():
        spans_t = tuple(state[2])
        first_start = spans_t[0].start
        for order, entry in pat_specs[pat_id][spec_idx][2]:
            ordered_hits.append((first_start, order, TermbaseMatch(entry, state[1], spans_t)))

    ordered_hits.sort(key=lambda item: (item[0], item[1]))
    return TermbaseMatches(tuple(item[2] for item in ordered_hits), truncated)


# -- one-click promotion from a confirmed segment edit -------------------------

_MAX_PROMOTE_SOURCE_SCALARS: Final = min(40, SOURCE_SCALARS[1])
_MAX_PROMOTE_TARGET_SCALARS: Final = min(48, TARGET_SCALARS[1])
_MAX_PROMOTE_CJK_SCALARS: Final = 20
_MAX_PROMOTE_LATIN_WORDS: Final = 6
_MAX_SHORT_TERM_CJK_SCALARS: Final = 10
_MAX_SHORT_TERM_LATIN_WORDS: Final = 4
_MAX_REWRITE_RATIO: Final = 0.6

_ENGLISH_FUNCTION_WORDS: Final = frozenset({
    "a", "about", "across", "after", "again", "against", "all", "along", "also", "although", "among", "an",
    "and", "another", "any", "are", "around", "as", "at", "be", "because", "before", "behind", "being",
    "below", "beside", "between", "beyond", "both", "but", "by", "can", "could", "despite", "did", "do",
    "does", "during", "each", "either", "else", "even", "every", "except", "far", "few", "for", "from",
    "further", "had", "has", "have", "he", "her", "here", "hers", "herself", "him", "himself", "his", "how",
    "however", "i", "if", "in", "inside", "into", "is", "it", "its", "itself", "just", "may", "me", "might",
    "more", "most", "much", "must", "my", "myself", "neither", "no", "nor", "not", "now", "of", "off", "on",
    "once", "only", "or", "other", "our", "ours", "ourselves", "out", "over", "own", "same", "she", "should",
    "since", "so", "some", "still", "such", "than", "that", "the", "their", "theirs", "them", "themselves",
    "then", "there", "these", "they", "this", "those", "though", "through", "thus", "to", "today", "too",
    "toward", "towards", "under", "unless", "until", "up", "upon", "us", "very", "was", "we", "were", "what",
    "when", "where", "whether", "which", "while", "who", "whom", "why", "will", "with", "within", "without",
    "would", "yet", "you", "your", "yours", "yourself", "yourselves",
})
_ENGLISH_CLAUSE_WORDS: Final = frozenset({
    "i", "you", "we", "they", "he", "she", "it", "me", "him", "her", "us", "them", "my", "your", "our",
    "their", "am", "is", "are", "was", "were", "be", "been", "do", "does", "did", "have", "has", "had",
    "will", "would", "can", "could", "shall", "should", "may", "might", "must", "want", "wants", "wanted",
    "need", "needs", "go", "going", "went", "take", "took", "make", "made", "get", "got", "let", "don't",
    "doesn't", "didn't", "won't", "can't", "couldn't", "i'm", "you're", "we're", "they're", "it's", "that's",
    "let's", "open", "opens", "opened", "close", "closes", "closed", "attack", "attacks", "defend", "defends",
    "enter", "enters", "leave", "leaves", "arrive", "arrives", "return", "returns", "start", "starts", "stop",
    "stops", "begin", "begins", "continue", "continues", "follow", "follows", "lead", "leads", "bring",
    "brings", "send", "sends", "meet", "meets", "find", "finds", "search", "searches", "gather", "gathers",
    "travel", "travels", "use", "uses", "cast", "casts", "strike", "strikes", "hit", "hits", "throw", "throws",
    "hold", "holds", "stand", "stands", "sit", "sits", "speak", "speaks", "say", "says", "tell", "tells",
    "ask", "asks", "look", "looks", "watch", "watches", "wait", "waits", "stay", "stays", "escape", "escapes",
    "defeat", "defeats", "win", "wins", "lose", "loses", "release", "releases", "summon", "summons",
    "destroy", "destroys", "break", "breaks", "move", "moves", "run", "runs", "walk", "walks", "jump",
    "jumps", "fly", "flies", "shoot", "shoots", "answer", "answers", "shout", "shouts", "whisper", "whispers",
    "laugh", "laughs", "cry", "cries", "smile", "smiles", "nod", "nods", "wave", "waves", "point", "points",
    "push", "pushes", "pull", "pulls", "lift", "lifts", "drop", "drops",
})
_CJK_CLAUSE_MARKERS: Final = frozenset("我你您他她它咱了吗呢吧啊呀哦哈")
_NON_SPEAKER_LABELS: Final = frozenset({
    "note", "notes", "tip", "tips", "warning", "caution", "summary", "example", "examples", "effect",
    "effects", "description", "details", "title", "time", "date", "location", "condition", "target", "step",
    "steps", "reason", "result", "conclusion", "source", "translation", "context", "reference", "references",
    "status", "type", "kind", "mode",
    "注意", "提示", "警告", "说明", "效果", "简介", "备注", "总结", "示例", "例子",
    "标题", "时间", "日期", "地点", "条件", "目标", "步骤", "原因", "结果", "结论",
    "原文", "译文", "参考", "状态", "类型", "模式", "来源",
})
_SENTENCE_PUNCT: Final = frozenset("。！？!?；;\n\r")
_SPEAKER_BAD_PUNCT: Final = frozenset("。！？.!?,，;；\n\r")
_HAN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f\U00030000-\U000323af]")
_QUOTED_SPAN = re.compile(r'《([^《》\n]{1,40})》|「([^「」\n]{1,40})」|『([^『』\n]{1,40})』|“([^“”\n]{1,50})”|"([^"\n]{1,50})"')
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_SPEAKER_COLON = re.compile(r"[:：]")
_SPEAKER_WRAPPERS: Final = (("【", "】"), ("[", "]"), ("「", "」"), ("『", "』"), ("《", "》"))


@dataclass(frozen=True)
class TermPromotionCandidate:
    """One clean lexical change worth offering for the personal termbase."""

    source: str
    target: str
    direction: str
    kind: str
    before_fragment: str
    existing_entry_id: str | None = None
    existing_target: str | None = None

    @property
    def action(self) -> str:
        return "update" if self.existing_entry_id is not None else "add"


class _AlignedButRefused(Exception):
    """Stop fallback heuristics once a real alignment matched a duplicate or ambiguous target."""


def find_matching_termbase_entry(
    entries: Iterable[TermbaseEntry], *, source: str, target: str, direction: str
) -> TermbaseEntry | None:
    clean_source, clean_target = source.strip(), target.strip()
    if not clean_source or not clean_target:
        return None
    low_source = clean_source.lower()
    for entry in entries:
        if entry["direction"] == direction and entry["source"].strip().lower() == low_source and entry["target"].strip() == clean_target:
            return entry
    return None


def _has_han(text: str) -> bool:
    return _HAN_RE.search(text) is not None


def _is_pure_number_or_punct(text: str) -> bool:
    return bool(text) and all(
        ch.isspace() or unicodedata.category(ch) == "Nd" or unicodedata.category(ch)[0] in ("P", "S")
        for ch in text
    )


def _strip_noise(text: str) -> str:
    return "".join(
        ch for ch in text if not ch.isspace() and unicodedata.category(ch)[0] not in ("P", "S")
    ).lower()


def _find_surface_spans(text: str, needle: str) -> list[tuple[int, int, str]]:
    if not text or not needle:
        return []
    check_before, check_after = _is_word(needle[0]), _is_word(needle[-1])
    text_len = len(text)
    return [
        (hit.start(), hit.end(), hit.group(0))
        for hit in re.finditer(re.escape(needle), text, re.IGNORECASE)
        if not ((check_before and hit.start() > 0 and _is_word(text[hit.start() - 1]))
                or (check_after and hit.end() < text_len and _is_word(text[hit.end()])))
    ]


def _surface_match(text: str, needle: str) -> str | None:
    spans = _find_surface_spans(text, needle)
    return spans[0][2] if spans else None


def _surface_cuts_han(text: str, surface: str) -> bool:
    if not _has_han(surface):
        return False
    spans = _find_surface_spans(text, surface)
    if not spans:
        return False
    start, end, _ = spans[0]
    return end - start == 1 or (start > 0 and _is_cjk(text[start - 1])) or (end < len(text) and _is_cjk(text[end]))


def _is_scattered_token_edit(before: str, after: str) -> bool:
    old_tokens, new_tokens = before.split(), after.split()
    if len(old_tokens) < 2 or len(new_tokens) < 2:
        return False
    opcodes = difflib.SequenceMatcher(a=old_tokens, b=new_tokens, autojunk=False).get_opcodes()
    return sum(1 for tag, *_ in opcodes if tag != "equal") > 1


def _single_token_group_edit(before: str, after: str) -> bool:
    old_words, new_words = before.split(), after.split()
    if len(old_words) < 2 or len(new_words) < 2:
        return True
    limit = min(len(old_words), len(new_words))
    prefix = 0
    while prefix < limit and old_words[prefix] == new_words[prefix]:
        prefix += 1
    suffix = 0
    while prefix + suffix < limit and old_words[-1 - suffix] == new_words[-1 - suffix]:
        suffix += 1
    return (len(old_words) - prefix - suffix) <= 1 and (len(new_words) - prefix - suffix) <= 1


def _split_non_empty_lines(text: str) -> list[tuple[int, str]]:
    lines: list[tuple[int, str]] = []
    cursor = 0
    parts = text.split("\n")
    for index, part in enumerate(parts):
        line = part.removesuffix("\r")
        if line.strip():
            lines.append((cursor, line))
        cursor += len(part) + (1 if index < len(parts) - 1 else 0)
    return lines


def _extract_speaker_span(line_start: int, line: str) -> tuple[int, int, str] | None:
    if not line or "://" in line:
        return None
    colon = _SPEAKER_COLON.search(line)
    if colon is None or colon.start() <= 0 or not line[colon.start() + 1:].strip():
        return None
    start, end = 0, colon.start()
    while start < end and line[start].isspace():
        start += 1
    while end > start and line[end - 1].isspace():
        end -= 1
    for opening, closing in _SPEAKER_WRAPPERS:
        if end - start > len(opening) + len(closing) and line[start:end].startswith(opening) and line[start:end].endswith(closing):
            start += len(opening)
            end -= len(closing)
            break
    label = line[start:end].strip()
    if not label or _is_pure_number_or_punct(label) or any(ch in _SPEAKER_BAD_PUNCT for ch in label) or label.lower() in _NON_SPEAKER_LABELS:
        return None
    return (line_start + start, line_start + end, label)


def _extract_heading_span(line_start: int, line: str) -> tuple[int, int, str] | None:
    match = _HEADING.match(line)
    if match is None or not (heading := match.group(2).strip()):
        return None
    at = line.find(heading, len(match.group(1)))
    return None if at < 0 else (line_start + at, line_start + at + len(heading), heading)


def _extract_quoted_spans(text: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    for match in _QUOTED_SPAN.finditer(text):
        inner = next((g for g in match.groups() if g is not None), "").strip()
        if inner and (at := match.group(0).find(inner)) >= 0:
            spans.append((match.start() + at, match.start() + at + len(inner), inner))
    return spans


def _is_valid_term_side(value: str, max_scalars: int) -> bool:
    trimmed = value.strip()
    if (not trimmed or "\u0000" in trimmed or _has_lone_surrogate(trimmed)
            or _is_pure_number_or_punct(trimmed) or any(ch in _SENTENCE_PUNCT for ch in trimmed)
            or trimmed.endswith(".") or ", " in trimmed or "，" in trimmed or len(trimmed) > max_scalars):
        return False
    if _has_han(trimmed):
        return len(trimmed) <= _MAX_PROMOTE_CJK_SCALARS
    words = trimmed.split()
    return len(words) <= _MAX_PROMOTE_LATIN_WORDS and not (len(words) == 1 and len(trimmed) < 2)


def _is_concise_nominal_phrase(text: str, max_scalars: int) -> bool:
    if not _is_valid_term_side(text, max_scalars):
        return False
    trimmed = text.strip()
    if "\n" in trimmed or any(ch in _CJK_CLAUSE_MARKERS for ch in trimmed) or any(
        word in _ENGLISH_CLAUSE_WORDS for word in trimmed.lower().split()
    ):
        return False
    return len(trimmed) <= _MAX_SHORT_TERM_CJK_SCALARS if _has_han(trimmed) else 1 <= len(trimmed.split()) <= _MAX_SHORT_TERM_LATIN_WORDS


def _has_shared_lexical_anchor(prefix_text: str, suffix_text: str) -> bool:
    unchanged = f"{prefix_text} {suffix_text}".strip()
    lexical = _strip_noise(unchanged)
    if len(lexical) < 2:
        return False
    if _has_han(lexical):
        return True
    return any(
        len(w) >= 2 and w not in _ENGLISH_FUNCTION_WORDS
        for w in re.split(r"[^a-z0-9'’-]+", unchanged.lower())
    )


def _has_scattered_interior_match(old_text: str, new_text: str) -> bool:
    old_clean, new_clean = old_text.strip(), new_text.strip()
    if not old_clean or not new_clean:
        return False
    old_words, new_words = old_clean.split(), new_clean.split()
    if len(old_words) >= 4 and len(new_words) >= 4:
        new_set = {w.lower() for w in new_words}
        if sum(1 for w in old_words if w.lower() in new_set) >= 3:
            return True
    old_compact, new_compact = "".join(old_words), "".join(new_words)
    return len(old_compact) >= 8 and len(new_compact) >= 8 and any(
        old_compact[i : i + 6] in new_compact for i in range(1, len(old_compact) - 6)
    )


def _latin_at(text: str, index: int) -> bool:
    return 0 <= index < len(text) and (text[index] in "-'’" or _is_word(text[index]))


def extract_term_promotion_candidate(
    *,
    source_text: str,
    before_target: str,
    after_target: str,
    direction: str,
    existing_entries: Iterable[TermbaseEntry] = (),
    term_references: Iterable[tuple[str, str]] = (),
) -> TermPromotionCandidate | None:
    """The single clean lexical change between two versions of one segment's translation."""
    source, before, after = source_text.strip(), before_target.strip(), after_target.strip()
    if (not source or not before or not after or before == after
            or any("\n\n" in t or "\u0000" in t or _has_lone_surrogate(t) for t in (source, before, after))
            or _strip_noise(before) == _strip_noise(after)):
        return None
    n_before, n_after = len(before), len(after)
    common = min(n_before, n_after)
    prefix = 0
    while prefix < common and before[prefix] == after[prefix]:
        prefix += 1
    suffix = 0
    while prefix + suffix < common and before[-1 - suffix] == after[-1 - suffix]:
        suffix += 1
    raw_old_start, raw_old_end, raw_new_end = prefix, n_before - suffix, n_after - suffix
    delta = n_after - n_before
    raw_old, raw_new = before[raw_old_start:raw_old_end], after[raw_old_start:raw_new_end]

    exp_start, exp_old_end, exp_new_end = raw_old_start, raw_old_end, raw_new_end
    if (_latin_at(before, raw_old_start) or _latin_at(after, raw_old_start)
            or (raw_old_start > 0 and _latin_at(before, raw_old_start - 1) and _latin_at(before, raw_old_end))):
        while exp_start > 0 and _latin_at(before, exp_start - 1):
            exp_start -= 1
    if ((raw_old_end > raw_old_start and _latin_at(before, raw_old_end - 1))
            or (raw_new_end > raw_old_start and _latin_at(after, raw_new_end - 1))
            or (raw_old_end < n_before and _latin_at(before, raw_old_end) and raw_old_start > 0 and _latin_at(before, raw_old_start - 1))):
        while exp_old_end < n_before and exp_new_end < n_after and _latin_at(before, exp_old_end):
            exp_old_end += 1
            exp_new_end += 1
    exp_old, exp_new = before[exp_start:exp_old_end].strip(), after[exp_start:exp_new_end].strip()
    existing = list(existing_entries)

    def finalize(
        raw_source: str,
        raw_target: str,
        before_fragment: str,
        kind: str,
        is_short_segment: bool,
        hit_entry: TermbaseEntry | None = None,
    ) -> TermPromotionCandidate | None:
        cand_source, cand_target, old_fragment = raw_source.strip(), raw_target.strip(), before_fragment.strip()
        if (not old_fragment or cand_target == old_fragment
                or not _is_valid_term_side(cand_source, _MAX_PROMOTE_SOURCE_SCALARS)
                or not _is_valid_term_side(cand_target, _MAX_PROMOTE_TARGET_SCALARS)):
            return None
        if not is_short_segment and (
            prefix + suffix < 3
            or (n_before >= 16 and ((raw_old_end - raw_old_start) / n_before > _MAX_REWRITE_RATIO
                                    or (raw_new_end - raw_old_start) / n_after > _MAX_REWRITE_RATIO))
            or _has_scattered_interior_match(raw_old, raw_new)
        ):
            return None
        if find_matching_termbase_entry(existing, source=cand_source, target=cand_target, direction=direction) is not None:
            raise _AlignedButRefused
        if hit_entry is not None:
            update_entry: TermbaseEntry | None = hit_entry
        else:
            same_source = [
                e for e in existing
                if e["direction"] == direction and e["source"].strip().lower() == cand_source.lower()
            ]
            if len(same_source) == 1:
                update_entry = same_source[0]
            elif len(same_source) > 1:
                exact = [e for e in same_source if e["target"].strip() == old_fragment]
                if len(exact) != 1:
                    raise _AlignedButRefused
                update_entry = exact[0]
            else:
                update_entry = None
        effective_kind = update_entry["kind"] if update_entry is not None and kind != "do_not_translate" else kind
        return TermPromotionCandidate(
            source=cand_source,
            target=cand_target,
            direction=direction,
            kind=effective_kind,
            before_fragment=old_fragment,
            existing_entry_id=update_entry["id"] if update_entry is not None else None,
            existing_target=update_entry["target"] if update_entry is not None else None,
        )

    def enclosing_replacement(span_start: int, span_end: int) -> tuple[str, str] | None:
        new_end = span_end + delta
        if span_start > raw_old_start or raw_old_end > span_end or span_start < 0 or new_end <= span_start or new_end > n_after:
            return None
        return (before[span_start:span_end], after[span_start:new_end])

    try:
        # 1. Known reference pair enclosing the edit.
        for ref_source, ref_target in term_references:
            ref_source, ref_target = ref_source.strip(), ref_target.strip()
            if not ref_source or not ref_target or _surface_match(source, ref_source) is None:
                continue
            for span_start, span_end, _ in _find_surface_spans(before, ref_target):
                if (
                    (rep := enclosing_replacement(span_start, span_end)) is not None
                    and (hit := finalize(ref_source, rep[1], rep[0], "preferred_term", False)) is not None
                ):
                    return hit
        # 2. Existing personal entry whose rendering encloses the edit uniquely.
        enclosing: list[tuple[TermbaseEntry, tuple[str, str]]] = []
        enclosed_ids: set[str] = set()
        for entry in existing:
            if entry["direction"] != direction or _surface_match(source, entry["source"]) is None:
                continue
            for span_start, span_end, _ in _find_surface_spans(before, entry["target"]):
                if (rep := enclosing_replacement(span_start, span_end)) is not None and entry["id"] not in enclosed_ids:
                    enclosed_ids.add(entry["id"])
                    enclosing.append((entry, rep))
                    break
        if len(enclosing) > 1:
            raise _AlignedButRefused
        if enclosing:
            entry, rep = enclosing[0]
            if (hit := finalize(entry["source"], rep[1], rep[0], entry["kind"], False, hit_entry=entry)) is not None:
                return hit
        # 3. Shared line structure: speaker tag, heading, single quoted span.
        source_lines, before_lines = _split_non_empty_lines(source), _split_non_empty_lines(before)
        if source_lines and len(source_lines) == len(before_lines):
            for (src_start, src_line), (before_start, before_line) in zip(source_lines, before_lines, strict=True):
                for extractor, short_flag in ((_extract_speaker_span, False), (_extract_heading_span, len(source_lines) == 1)):
                    src_span, before_span = extractor(src_start, src_line), extractor(before_start, before_line)
                    if (
                        src_span is not None
                        and before_span is not None
                        and (rep := enclosing_replacement(before_span[0], before_span[1])) is not None
                        and (hit := finalize(src_span[2], rep[1], rep[0], "preferred_term", short_flag)) is not None
                    ):
                        return hit
                src_quotes = [s for s in _extract_quoted_spans(src_line) if _is_valid_term_side(s[2], _MAX_PROMOTE_SOURCE_SCALARS)]
                before_quotes = [s for s in _extract_quoted_spans(before_line) if _is_valid_term_side(s[2], _MAX_PROMOTE_TARGET_SCALARS)]
                if len(src_quotes) == 1 and len(before_quotes) == 1:
                    q = before_quotes[0]
                    if (rep := enclosing_replacement(before_start + q[0], before_start + q[1])) is not None and not _is_scattered_token_edit(before, after):
                        standalone = len(source_lines) == 1 and n_before <= (q[1] - q[0]) + 2
                        if (hit := finalize(src_quotes[0][2], rep[1], rep[0], "preferred_term", standalone)) is not None:
                            return hit
        # 4. Concise nominal phrase with shared lexical anchor.
        if (
            _is_concise_nominal_phrase(source, _MAX_PROMOTE_SOURCE_SCALARS)
            and _is_concise_nominal_phrase(before, _MAX_PROMOTE_TARGET_SCALARS)
            and _is_concise_nominal_phrase(after, _MAX_PROMOTE_TARGET_SCALARS)
            and _single_token_group_edit(before, after)
            and _has_shared_lexical_anchor(before[:prefix], before[n_before - suffix:] if suffix else "")
            and (hit := finalize(source, after, before, "preferred_term", True)) is not None
        ):
            return hit
        # 5. Surface kept verbatim from source, or restored to it.
        if exp_old and exp_new:
            for probe, target_val, kind in ((exp_old, exp_new, "preferred_term"), (exp_new, None, "do_not_translate")):
                matched = _surface_match(source, probe)
                if (
                    matched is not None
                    and matched.lower() not in _ENGLISH_FUNCTION_WORDS
                    and not _surface_cuts_han(source, matched)
                    and (hit := finalize(matched, target_val if target_val is not None else matched, exp_old, kind, False)) is not None
                ):
                    return hit
    except _AlignedButRefused:
        return None
    return None
