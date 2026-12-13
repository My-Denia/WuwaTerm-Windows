"""The local user termbase, format ``wuwaterm-termbase-v1``.

The contract is Web's ``contracts/termbase-v1/SPEC.md`` (pinned in
``contracts/sources.json``) and Core's ADR 0021. This module is the Windows
reader, writer and reference matcher, plus the one file the desktop keeps.

What a termbase is: a list of terms one person keeps for themself. A match is
shown to that person as their own reference. Three things never happen, and
this module is written so none of them can:

* A termbase is never written into a ``.wuwaterm`` manuscript. Nothing here
  imports ``manuscript`` and nothing in ``manuscript`` imports this module.
* A termbase never leaves the machine. This module imports no HTTP, socket or
  API code; it reads and writes one local file and takes text as an argument.
* A match never changes an official dictionary result, a review verdict or a
  translation, and never locks a term. Matching is a pure function of the
  entries and the text.

The file lives next to ``config.json`` in the per-user app data directory and
shares nothing with the device credential: no import of ``credentials`` or
``keyring``, no token in any structure here.

The reader is hand-written rather than built on ``json.loads`` because the
contract fixes WHICH refusal a file gets when it breaks several rules (the
first one met while reading), and ``json.loads`` reports duplicate keys and
non-finite numbers through hooks that run in a different order.
"""

from __future__ import annotations

import datetime
import difflib
import json
import os
import re
import tempfile
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, TypedDict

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
    """A refused file. ``detail`` names the offending location (for example
    ``entries[3].source``); it never carries file content."""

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


def is_termbase_timestamp(value: object) -> bool:
    """An RFC 3339 UTC instant: uppercase ``T`` and ``Z``, an optional fraction
    of one to nine digits, and a day that exists in its month."""
    if not isinstance(value, str):
        return False
    match = _TIMESTAMP.fullmatch(value)
    # ``\d`` would also accept non-ASCII digits; the contract is ASCII only.
    if match is None or not value.isascii():
        return False
    return int(match.group(3)) <= _days_in(int(match.group(1)), int(match.group(2)))


def termbase_now(now: datetime.datetime | None = None) -> str:
    """The current UTC instant to the second, the form every timestamp written here takes."""
    moment = now if now is not None else datetime.datetime.now(datetime.UTC)
    return moment.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- strict JSON reader -------------------------------------------------------

_FORBIDDEN_KEYS = frozenset({"__proto__", "constructor", "prototype"})
_WHITESPACE = frozenset(" \t\n\r")
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_HEX4 = re.compile(r"[0-9a-fA-F]{4}")
_LOW_SURROGATE_ESCAPE = re.compile(r"\\u([dD][c-fC-F][0-9a-fA-F]{2})")


def _not_json(text: str, at: int, what: str) -> TermbaseError:
    return TermbaseError("termbase_not_json", f"{what} at character {at} of {len(text)}")


def _read_json(text: str):
    """RFC 8259 JSON with the refusals a termbase needs, each with its own code."""
    length = len(text)
    position = 0

    def skip() -> None:
        nonlocal position
        while position < length and text[position] in _WHITESPACE:
            position += 1

    def read_string() -> str:
        nonlocal position
        position += 1  # opening quote
        out: list[str] = []
        while True:
            if position >= length:
                raise _not_json(text, position, "unterminated string")
            ch = text[position]
            if ch == '"':
                position += 1
                return "".join(out)
            if ch == "\u0000":
                raise TermbaseError("termbase_nul", f"character {position}")
            if ch < " ":
                raise _not_json(text, position, "control character in string")
            if ch != "\\":
                out.append(ch)
                position += 1
                continue
            escape = text[position + 1] if position + 1 < length else None
            if escape is None:
                raise _not_json(text, position, "unterminated escape")
            if escape != "u":
                if escape not in _ESCAPES:
                    raise _not_json(text, position, "unknown escape")
                out.append(_ESCAPES[escape])
                position += 2
                continue
            digits = text[position + 2 : position + 6]
            if not _HEX4.fullmatch(digits):
                raise _not_json(text, position, "bad unicode escape")
            unit = int(digits, 16)
            position += 6
            if unit == 0:
                raise TermbaseError("termbase_nul", f"escape at character {position - 6}")
            if 0xD800 <= unit <= 0xDBFF:
                following = _LOW_SURROGATE_ESCAPE.match(text, position)
                if following is None:
                    raise TermbaseError("termbase_surrogate", f"escape at character {position - 6}")
                low = int(following.group(1), 16)
                out.append(chr(0x10000 + ((unit - 0xD800) << 10) + (low - 0xDC00)))
                position += 6
            elif 0xDC00 <= unit <= 0xDFFF:
                raise TermbaseError("termbase_surrogate", f"escape at character {position - 6}")
            else:
                out.append(chr(unit))

    def read_value(depth: int):
        nonlocal position
        if depth > _MAX_DEPTH:
            raise TermbaseError("termbase_invalid_content", f"nesting deeper than {_MAX_DEPTH}")
        skip()
        if position >= length:
            raise _not_json(text, position, "unexpected end")
        ch = text[position]
        if ch == "{":
            position += 1
            result: dict[str, object] = {}
            skip()
            if position < length and text[position] == "}":
                position += 1
                return result
            while True:
                skip()
                if position >= length or text[position] != '"':
                    raise _not_json(text, position, "expected a key")
                key = read_string()
                if key in _FORBIDDEN_KEYS:
                    raise TermbaseError("termbase_forbidden_key", key)
                if key in result:
                    raise TermbaseError("termbase_duplicate_key", key[:40])
                skip()
                if position >= length or text[position] != ":":
                    raise _not_json(text, position, "expected a colon")
                position += 1
                result[key] = read_value(depth + 1)
                skip()
                if position < length and text[position] == ",":
                    position += 1
                    continue
                if position < length and text[position] == "}":
                    position += 1
                    return result
                raise _not_json(text, position, "expected a comma or a closing brace")
        if ch == "[":
            position += 1
            items: list[object] = []
            skip()
            if position < length and text[position] == "]":
                position += 1
                return items
            while True:
                items.append(read_value(depth + 1))
                skip()
                if position < length and text[position] == ",":
                    position += 1
                    continue
                if position < length and text[position] == "]":
                    position += 1
                    return items
                raise _not_json(text, position, "expected a comma or a closing bracket")
        if ch == '"':
            return read_string()
        for word, value in (("true", True), ("false", False), ("null", None)):
            if text.startswith(word, position):
                position += len(word)
                return value
        for word in ("NaN", "Infinity", "-Infinity"):
            if text.startswith(word, position):
                raise TermbaseError("termbase_non_finite", word)
        match = _NUMBER.match(text, position)
        if match is None:
            raise _not_json(text, position, "unexpected character")
        position += match.end() - match.start()
        literal = match.group(0)
        number = float(literal)
        if number in (float("inf"), float("-inf")):
            raise TermbaseError("termbase_non_finite", "number out of range")
        return int(literal) if len(literal) < 30 and not any(c in literal for c in ".eE") else number

    value = read_value(0)
    skip()
    if position < length:
        raise _not_json(text, position, "content after the value")
    return value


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


def _has_lone_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def _bounded_string(value: object, path: str, bounds: tuple[int, int]) -> str:
    if not isinstance(value, str):
        raise _invalid(path, "expected a string")
    if "\u0000" in value:
        raise TermbaseError("termbase_nul", path)
    if _has_lone_surrogate(value):
        raise TermbaseError("termbase_surrogate", path)
    # Python counts Unicode scalars directly, as the contract does.
    count = len(value)
    low, high = bounds
    if count < low or count > high:
        raise _invalid(path, f"expected {low}..{high} characters, got {count}")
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
    """Checks a termbase value against the contract and returns a clean copy;
    anything else raises ``TermbaseError``."""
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
    """Reads a termbase from the file's exact bytes. The 1 MiB limit applies to
    these bytes, before anything is decoded."""
    if len(data) > MAX_TERMBASE_BYTES:
        raise TermbaseError("termbase_too_large", f"{len(data)} bytes")
    try:
        # A byte order mark stays as U+FEFF so the reader refuses it: the format is plain UTF-8.
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise TermbaseError("termbase_not_json", "not valid UTF-8") from None
    if "\u0000" in text:
        raise TermbaseError("termbase_nul", "NUL byte")
    return validate_termbase(_read_json(text))


def serialize_termbase(termbase: Termbase) -> bytes:
    """The canonical file: key order as in the contract, two-space indent, LF,
    one trailing newline, UTF-8 without a byte order mark."""
    clean = validate_termbase(termbase)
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
    while True:
        candidate = f"tb-{number:03d}"
        if candidate not in taken:
            return candidate
        number += 1


# -- the file the desktop keeps -----------------------------------------------


def termbase_path(base_dir: Path | None = None) -> Path:
    """``%APPDATA%/WuwaTerm/termbase.json`` beside ``config.json``; never a place the credential lives."""
    if base_dir is None:
        # Imported here so the pure reader, writer and matcher load without the
        # HTTP client the configuration module pulls in.
        from .config import app_data_dir

        base_dir = app_data_dir()
    return base_dir / TERMBASE_FILE_NAME


def write_file_atomically(path: Path, data: bytes, *, make_parents: bool = False) -> None:
    """Writes ``data`` to ``path`` through a temporary file in the same directory.

    The bytes are flushed and fsynced to the device and only then replace the
    target in one ``os.replace``, so a crash or a full disk part-way through
    can never leave a truncated termbase; the previous file stays as it was
    unless the replace itself succeeds. There is no parent-directory fsync (a
    directory cannot be opened for one on Windows).
    """
    if make_parents:
        path.parent.mkdir(parents=True, exist_ok=True)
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


class TermbaseUnavailable(RuntimeError):
    """The stored file is refused or unreadable, so it is never overwritten by a single edit."""


def _read_file_bytes(path: Path) -> bytes | None:
    """The file's bytes, at most one byte past the limit, or None when there is no file."""
    try:
        with path.open("rb") as handle:
            return handle.read(MAX_TERMBASE_BYTES + 1)
    except FileNotFoundError:
        return None


class TermbaseStore:
    """The person's termbase: loaded from one local file, saved atomically on every change.

    A file that is refused or cannot be read is kept as it is: ``error`` says
    why, ``entries`` is empty, and an edit raises ``TermbaseUnavailable``
    until the person replaces the termbase (import) or resets it on purpose.
    """

    def __init__(self, path: Path | None = None, *, clock: Callable[[], str] = termbase_now) -> None:
        self.path = path if path is not None else termbase_path()
        self._clock = clock
        self._termbase: Termbase = empty_termbase(self._clock())
        self.error: TermbaseError | OSError | None = None
        self.reload()

    # -- reading ---------------------------------------------------------

    def reload(self) -> None:
        try:
            data = _read_file_bytes(self.path)
            if data is None:
                self._termbase, self.error = empty_termbase(self._clock()), None
                return
            self._termbase, self.error = parse_termbase_bytes(data), None
        except TermbaseError as exc:
            self._termbase, self.error = empty_termbase(self._clock()), exc
        except OSError as exc:
            self._termbase, self.error = empty_termbase(self._clock()), exc

    @property
    def entries(self) -> list[TermbaseEntry]:
        return [dict(entry) for entry in self._termbase["entries"]]  # type: ignore[misc]

    @property
    def termbase(self) -> Termbase:
        return validate_termbase(self._termbase)

    @property
    def usable(self) -> bool:
        return self.error is None

    def __len__(self) -> int:
        return len(self._termbase["entries"])

    # -- writing ---------------------------------------------------------

    def _commit(self, candidate: Termbase) -> None:
        data = serialize_termbase(candidate)
        write_file_atomically(self.path, data, make_parents=True)
        self._termbase = validate_termbase(candidate)
        self.error = None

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
        """Saves one extracted lexical pair, updating one entry in place when asked.

        An identical ``(source, target, direction)`` entry already present is
        returned unchanged with ``updated`` False and nothing is written. When
        ``existing_entry_id`` names the entry the caller saw, and that entry
        still carries the same direction, source (case-insensitively) and --
        when given -- ``expected_target``, only that entry changes: its
        position and note stay (an empty ``note`` keeps the old one), its
        ``kind`` stays too unless the candidate is keep-as-written, and every
        other entry -- including other same-source entries with their own
        notes -- is left exactly as it was. An ``existing_entry_id`` that no
        longer exists, or whose entry has since been rewritten into a
        different term, is never overwritten: the candidate falls back to
        being added as its own entry (after the duplicate check above).
        Field bounds are the store's own, enforced by the same commit every
        other edit uses, because the write reuses ``add`` / ``update``.
        """
        self._require_usable()
        clean_source = source.strip()
        clean_target = target.strip()
        clean_note = note.strip()
        entries = self.entries
        exact = find_matching_termbase_entry(
            entries, source=clean_source, target=clean_target, direction=direction
        )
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
        added = self.add(
            source=clean_source, target=clean_target, direction=direction, kind=kind, note=clean_note,
        )
        return added, False

    @staticmethod
    def _promote_target_still_matches(
        existing: TermbaseEntry, *, source: str, direction: str, expected_target: str | None
    ) -> bool:
        """Whether the entry at the offered id is still the term the offer was made for."""
        if existing["direction"] != direction:
            return False
        if existing["source"].strip().lower() != source.lower():
            return False
        return expected_target is None or existing["target"].strip() == expected_target.strip()

    def replace(self, termbase: Termbase) -> None:
        """Replaces the whole termbase with an already validated one (an import), or resets it."""
        self._commit(validate_termbase(termbase))

    def reset(self) -> None:
        self._commit(empty_termbase(self._clock()))


def import_termbase_file(path: Path) -> Termbase:
    """Reads a termbase file the person chose; refused whole or accepted whole."""
    data = _read_file_bytes(Path(path))
    if data is None:
        raise FileNotFoundError(str(path))
    return parse_termbase_bytes(data)


def export_termbase_file(termbase: Termbase, path: Path) -> None:
    """Writes the canonical file to a path the person chose, atomically."""
    write_file_atomically(Path(path), serialize_termbase(termbase))


# -- reference matching -------------------------------------------------------

# Longest text the matcher reads, in UTF-16 code units, as in Web; the rest of
# a very long manuscript is not scanned.
MATCH_TEXT_LIMIT: Final = 100_000
# Spans kept per entry; ``count`` still counts every occurrence.
MATCH_SPANS_PER_ENTRY: Final = 20

# Script blocks whose characters have no spaces between words, so a neighbour
# in one of them never makes a Latin surface part of a longer word. Block
# ranges stand in for the Han, Hiragana, Katakana and Hangul scripts.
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
    return any(low <= code <= high for low, high in _CJK_RANGES)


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
    """``text`` cut to at most ``limit`` UTF-16 code units, never inside an astral character."""
    if len(text) <= limit // 2:
        return text, False
    units = 0
    for index, ch in enumerate(text):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > limit:
            return text[:index], True
    return text, False


def match_termbase(entries: Iterable[TermbaseEntry], text: str, direction: str) -> TermbaseMatches:
    """The entries of one direction whose source surface occurs literally in ``text``.

    Case-insensitive and, where the surface begins or ends with a letter or
    digit that is not CJK, only as a whole word. Offsets are scalar offsets
    into the scanned text. This is a reading aid and nothing else: a match
    changes no translation, review verdict or dictionary lookup.
    """
    entries = list(entries)
    if not entries or not text:
        return TermbaseMatches((), False)
    scanned, truncated = _utf16_cut(text, MATCH_TEXT_LIMIT)
    # A plain substring test in C rejects the entries that do not occur at all
    # before the regular expression runs; it only applies while lower-casing
    # keeps every character one character, so it can never reject a real hit.
    lowered = scanned.lower()
    prefilter = len(lowered) == len(scanned)
    found: list[TermbaseMatch] = []
    for entry in entries:
        if entry["direction"] != direction:
            continue
        surface = entry["source"]
        if prefilter and surface.lower() not in lowered:
            continue
        check_before = _is_word(surface[0])
        check_after = _is_word(surface[-1])
        pattern = re.compile(re.escape(surface), re.IGNORECASE)
        spans: list[TermbaseSpan] = []
        count = 0
        at = 0
        while True:
            hit = pattern.search(scanned, at)
            if hit is None:
                break
            start, end = hit.start(), hit.end()
            if (check_before and start > 0 and _is_word(scanned[start - 1])) or (
                check_after and end < len(scanned) and _is_word(scanned[end])
            ):
                at = start + 1
                continue
            count += 1
            if len(spans) < MATCH_SPANS_PER_ENTRY:
                spans.append(TermbaseSpan(start, end))
            at = end
        if count:
            found.append(TermbaseMatch(entry, count, tuple(spans)))
    found.sort(key=lambda match: match.spans[0].start)
    return TermbaseMatches(tuple(found), truncated)


# -- one-click promotion from a confirmed segment edit -------------------------
#
# When a person edits one segment's translation and then confirms that segment
# into translation memory, a single clean word-level change in the edit is a
# term worth keeping in their own termbase. The extractor below is the Windows
# counterpart of the Web workbench's TM term promotion (Web PR #123): pure,
# deterministic, no UI and no storage beyond the texts and entries it is
# handed. It is deliberately conservative -- a whole-sentence rewrite,
# scattered edits, a punctuation-only tweak, an oversized phrase or a pair
# already in the termbase all return None, because offering a wrong term for
# one-click saving is worse than offering none.

_MAX_PROMOTE_SOURCE_SCALARS: Final = min(40, SOURCE_SCALARS[1])
_MAX_PROMOTE_TARGET_SCALARS: Final = min(48, TARGET_SCALARS[1])
_MAX_PROMOTE_CJK_SCALARS: Final = 20
_MAX_PROMOTE_LATIN_WORDS: Final = 6
_MAX_SHORT_TERM_CJK_SCALARS: Final = 10
_MAX_SHORT_TERM_LATIN_WORDS: Final = 4
_MAX_REWRITE_RATIO: Final = 0.6

_ENGLISH_FUNCTION_WORDS: Final = frozenset(
    """a about across after again against all along also although among an and another any are
    around as at be because before behind being below beside between beyond both but by can
    could despite did do does during each either else even every except far few for from
    further had has have he her here hers herself him himself his how however i if in inside
    into is it its itself just may me might more most much must my myself neither no nor not
    now of off on once only or other our ours ourselves out over own same she should since so
    some still such than that the their theirs them themselves then there these they this those
    though through thus to today too toward towards under unless until up upon us very was we
    were what when where whether which while who whom why will with within without would yet
    you your yours yourself yourselves""".split()
)
_ENGLISH_CLAUSE_WORDS: Final = frozenset(
    "i you we they he she it me him her us them my your our their am is are was were be been do "
    "does did have has had will would can could shall should may might must want wants wanted "
    "need needs go going went take took make made get got let don't doesn't didn't won't can't "
    "couldn't i'm you're we're they're it's that's let's "
    # Action verbs: a phrase built on one is a predicative clause ("open the
    # gate"), never a nominal term, so the short-segment path refuses it.
    "open opens opened close closes closed attack attacks defend defends "
    "enter enters leave leaves arrive arrives return returns start starts stop stops "
    "begin begins continue continues follow follows lead leads bring brings send sends "
    "meet meets find finds search searches gather gathers travel travels use uses "
    "cast casts strike strikes hit hits throw throws hold holds stand stands sit sits "
    "speak speaks say says tell tells ask asks look looks watch watches wait waits "
    "stay stays escape escapes defeat defeats win wins lose loses release releases "
    "summon summons destroy destroys break breaks move moves run runs walk walks "
    "jump jumps fly flies shoot shoots answer answers shout shouts whisper whispers "
    "laugh laughs cry cries smile smiles nod nods wave waves point points push pushes "
    "pull pulls lift lifts drop drops".split()
)
_CJK_CLAUSE_MARKERS: Final = frozenset("我你您他她它咱了吗呢吧啊呀哦哈")
_NON_SPEAKER_LABELS: Final = frozenset(
    "note notes tip tips warning caution summary example examples effect effects description "
    "details title time date location condition target step steps reason result conclusion "
    "source translation context reference references status type kind mode".split()
) | frozenset(
    ["注意", "提示", "警告", "说明", "效果", "简介", "备注", "总结", "示例", "例子",
     "标题", "时间", "日期", "地点", "条件", "目标", "步骤", "原因", "结果", "结论",
     "原文", "译文", "参考", "状态", "类型", "模式", "来源"]
)
_SENTENCE_PUNCT: Final = frozenset("。！？!?；;\n\r")
_SPEAKER_BAD_PUNCT: Final = frozenset("。！？.!?,，;；\n\r")
_HAN_RANGES: Final = ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF), (0x20000, 0x2FA1F), (0x30000, 0x323AF))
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
        """``update`` when the candidate would replace an existing entry's rendering."""
        return "update" if self.existing_entry_id is not None else "add"


class _AlignedButRefused(Exception):
    """An alignment was found, but the termbase already holds the pair (or the
    update target cannot be told apart from other same-source entries).

    Raised out of ``finalize`` inside ``extract_term_promotion_candidate`` so
    the search stops there: falling through to the weaker short-segment or
    verbatim heuristics after a real alignment matched a duplicate would
    offer a bogus whole-sentence term instead of nothing.
    """


def find_matching_termbase_entry(
    entries: Iterable[TermbaseEntry], *, source: str, target: str, direction: str
) -> TermbaseEntry | None:
    """The first entry with exactly this source, target and direction, if one sits there."""
    clean_source, clean_target = source.strip(), target.strip()
    if not clean_source or not clean_target:
        return None
    for entry in entries:
        if entry["direction"] == direction and entry["source"].strip().lower() == clean_source.lower() and entry["target"].strip() == clean_target:
            return entry
    return None


def _has_han(text: str) -> bool:
    return any(low <= ord(ch) <= high for ch in text for low, high in _HAN_RANGES)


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
    """Whole-word (for a Latin edge) case-insensitive literal spans of ``needle`` in ``text``."""
    if not text or not needle:
        return []
    check_before, check_after = _is_word(needle[0]), _is_word(needle[-1])
    spans: list[tuple[int, int, str]] = []
    for hit in re.finditer(re.escape(needle), text, re.IGNORECASE):
        start, end = hit.start(), hit.end()
        if (check_before and start > 0 and _is_word(text[start - 1])) or (
            check_after and end < len(text) and _is_word(text[end])
        ):
            continue
        spans.append((start, end, hit.group(0)))
    return spans


def _surface_match(text: str, needle: str) -> str | None:
    spans = _find_surface_spans(text, needle)
    return spans[0][2] if spans else None


def _surface_cuts_han(text: str, surface: str) -> bool:
    """Whether ``surface`` as matched in ``text`` slices a Han run.

    A one-character Han surface, or one sitting directly against another CJK
    character in the source, is a cut through a longer word (``岸`` inside
    ``黑海岸``), not a term surface of its own.
    """
    if not _has_han(surface):
        return False
    spans = _find_surface_spans(text, surface)
    if not spans:
        return False
    start, end, _matched = spans[0]
    if end - start == 1:
        return True
    return (start > 0 and _is_cjk(text[start - 1])) or (end < len(text) and _is_cjk(text[end]))


def _is_scattered_token_edit(before: str, after: str) -> bool:
    """Whether the word-token diff changes in more than one separated place.

    One contiguous replacement group (however many tokens it spans, as in
    ``Dark Coast`` -> ``Black Shores``) is a single edit; two changes with
    an unchanged token between them (``Red Iron Gate`` -> ``Blue Iron
    Door``) are scattered edits, never one lexical change.
    """
    old_tokens, new_tokens = before.split(), after.split()
    if len(old_tokens) < 2 or len(new_tokens) < 2:
        return False
    opcodes = difflib.SequenceMatcher(a=old_tokens, b=new_tokens, autojunk=False).get_opcodes()
    return sum(1 for tag, *_rest in opcodes if tag != "equal") > 1


def _single_token_group_edit(before: str, after: str) -> bool:
    """Whether the word-token diff is one contiguous replacement group.

    Common prefix/suffix tokens are stripped; what remains on either side
    must be a single token. Two separated word changes
    (``Attack the red target`` -> ``Defend the blue target``) leave a
    multi-token middle group and are refused. Space-free (CJK) texts are
    one token each here and are judged by the phrase checks instead.
    """
    old_words, new_words = before.split(), after.split()
    if len(old_words) < 2 or len(new_words) < 2:
        return True
    prefix = 0
    while prefix < min(len(old_words), len(new_words)) and old_words[prefix] == new_words[prefix]:
        prefix += 1
    suffix = 0
    while (prefix + suffix < min(len(old_words), len(new_words))
           and old_words[-1 - suffix] == new_words[-1 - suffix]):
        suffix += 1
    old_mid = old_words[prefix:len(old_words) - suffix if suffix else None]
    new_mid = new_words[prefix:len(new_words) - suffix if suffix else None]
    return len(old_mid) <= 1 and len(new_mid) <= 1


def _split_non_empty_lines(text: str) -> list[tuple[int, str]]:
    """``(start offset, line)`` for each line holding anything but whitespace."""
    lines: list[tuple[int, str]] = []
    cursor = 0
    parts = text.split("\n")
    for index, part in enumerate(parts):
        line = part[:-1] if part.endswith("\r") else part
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
    if not label or _is_pure_number_or_punct(label) or any(ch in _SPEAKER_BAD_PUNCT for ch in label):
        return None
    if label.lower() in _NON_SPEAKER_LABELS:
        return None
    return (line_start + start, line_start + end, label)


def _extract_heading_span(line_start: int, line: str) -> tuple[int, int, str] | None:
    match = _HEADING.match(line)
    if match is None:
        return None
    heading = match.group(2).strip()
    if not heading:
        return None
    at = line.find(heading, len(match.group(1)))
    if at < 0:
        return None
    return (line_start + at, line_start + at + len(heading), heading)


def _extract_quoted_spans(text: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    for match in _QUOTED_SPAN.finditer(text):
        inner = next((group for group in match.groups() if group is not None), "").strip()
        if not inner:
            continue
        at = match.group(0).find(inner)
        if at < 0:
            continue
        spans.append((match.start() + at, match.start() + at + len(inner), inner))
    return spans


def _is_valid_term_side(value: str, max_scalars: int) -> bool:
    trimmed = value.strip()
    if not trimmed or "\u0000" in trimmed or _has_lone_surrogate(trimmed):
        return False
    if _is_pure_number_or_punct(trimmed):
        return False
    if any(ch in _SENTENCE_PUNCT for ch in trimmed) or trimmed.endswith("."):
        return False
    if ", " in trimmed or "，" in trimmed:
        return False
    length = len(trimmed)
    if length > max_scalars:
        return False
    if _has_han(trimmed):
        return length <= _MAX_PROMOTE_CJK_SCALARS
    words = trimmed.split()
    if len(words) > _MAX_PROMOTE_LATIN_WORDS:
        return False
    return not (len(words) == 1 and length < 2)


def _looks_like_short_clause(text: str) -> bool:
    if any(ch in _CJK_CLAUSE_MARKERS for ch in text):
        return True
    return any(word in _ENGLISH_CLAUSE_WORDS for word in text.lower().split())


def _is_concise_nominal_phrase(text: str, max_scalars: int) -> bool:
    if not _is_valid_term_side(text, max_scalars):
        return False
    trimmed = text.strip()
    if "\n" in trimmed or _looks_like_short_clause(trimmed):
        return False
    if _has_han(trimmed):
        return len(trimmed) <= _MAX_SHORT_TERM_CJK_SCALARS
    return 1 <= len(trimmed.split()) <= _MAX_SHORT_TERM_LATIN_WORDS


def _has_shared_lexical_anchor(prefix_text: str, suffix_text: str) -> bool:
    unchanged = f"{prefix_text} {suffix_text}".strip()
    lexical = _strip_noise(unchanged)
    if len(lexical) < 2:
        return False
    if _has_han(lexical):
        return True
    tokens = [word for word in re.split(r"[^a-z0-9'’-]+", unchanged.lower()) if len(word) >= 2 and word not in _ENGLISH_FUNCTION_WORDS]
    return bool(tokens)


def _has_scattered_interior_match(old_text: str, new_text: str) -> bool:
    old_clean, new_clean = old_text.strip(), new_text.strip()
    if not old_clean or not new_clean:
        return False
    old_words, new_words = old_clean.split(), new_clean.split()
    if len(old_words) >= 4 and len(new_words) >= 4:
        new_set = {word.lower() for word in new_words}
        if sum(1 for word in old_words if word.lower() in new_set) >= 3:
            return True
    old_compact = "".join(old_clean.split())
    new_compact = "".join(new_clean.split())
    if len(old_compact) >= 8 and len(new_compact) >= 8:
        return any(old_compact[i:i + 6] in new_compact for i in range(1, len(old_compact) - 6))
    return False


def _is_latin_word_char(ch: str) -> bool:
    return bool(ch) and (ch in "-'’" or _is_word(ch))


def _latin_at(chars: list[str], index: int) -> bool:
    return 0 <= index < len(chars) and _is_latin_word_char(chars[index])


def extract_term_promotion_candidate(
    *,
    source_text: str,
    before_target: str,
    after_target: str,
    direction: str,
    existing_entries: Iterable[TermbaseEntry] = (),
    term_references: Iterable[tuple[str, str]] = (),
) -> TermPromotionCandidate | None:
    """The single clean lexical change between two versions of one segment's translation.

    ``before_target`` is the translation before the person's edit (the machine
    rendering, or the text the segment held when this session opened it) and
    ``after_target`` the confirmed one. ``term_references`` are known
    ``(source surface, target surface)`` pairs for this direction -- prompt
    references or review findings -- whose source occurs in ``source_text``
    and whose target encloses the edit; they align the change to a source
    surface the way a dictionary reference would. ``existing_entries`` aligns
    the same way against the person's own termbase and also decides the
    duplicate (``None``) and in-place update (``existing_entry_id`` set)
    outcomes. Anything that is not one clear word-level change returns None.
    """
    source = source_text.strip()
    before = before_target.strip()
    after = after_target.strip()
    if not source or not before or not after or before == after:
        return None
    if "\n\n" in source or "\n\n" in before or "\n\n" in after:
        return None
    if any("\u0000" in text or _has_lone_surrogate(text) for text in (source, before, after)):
        return None
    if _strip_noise(before) == _strip_noise(after):
        return None
    before_chars, after_chars = list(before), list(after)
    common = min(len(before_chars), len(after_chars))
    prefix = 0
    while prefix < common and before_chars[prefix] == after_chars[prefix]:
        prefix += 1
    suffix = 0
    while prefix + suffix < common and before_chars[-1 - suffix] == after_chars[-1 - suffix]:
        suffix += 1
    raw_old_start, raw_old_end = prefix, len(before_chars) - suffix
    raw_new_end = len(after_chars) - suffix
    delta = len(after_chars) - len(before_chars)
    raw_old = "".join(before_chars[raw_old_start:raw_old_end])
    raw_new = "".join(after_chars[raw_old_start:raw_new_end])
    # A Latin word split by the raw edit is widened back to its whole word, so
    # "carry" -> "DPS" inside a longer word cannot offer half a word.
    exp_start, exp_old_end, exp_new_end = raw_old_start, raw_old_end, raw_new_end
    touches_left = (
        _latin_at(before_chars, raw_old_start)
        or _latin_at(after_chars, raw_old_start)
        or (raw_old_start > 0 and _latin_at(before_chars, raw_old_start - 1) and _latin_at(before_chars, raw_old_end))
    )
    if touches_left:
        while exp_start > 0 and _latin_at(before_chars, exp_start - 1):
            exp_start -= 1
    touches_right = (
        (raw_old_end > raw_old_start and _latin_at(before_chars, raw_old_end - 1))
        or (raw_new_end > raw_old_start and _latin_at(after_chars, raw_new_end - 1))
        or (raw_old_end < len(before_chars) and _latin_at(before_chars, raw_old_end) and raw_old_start > 0 and _latin_at(before_chars, raw_old_start - 1))
    )
    if touches_right:
        while exp_old_end < len(before_chars) and exp_new_end < len(after_chars) and _latin_at(before_chars, exp_old_end):
            exp_old_end += 1
            exp_new_end += 1
    exp_old = "".join(before_chars[exp_start:exp_old_end]).strip()
    exp_new = "".join(after_chars[exp_start:exp_new_end]).strip()
    existing = list(existing_entries)

    def finalize(raw_source: str, raw_target: str, before_fragment: str, kind: str, is_short_segment: bool, hit_entry: TermbaseEntry | None = None) -> TermPromotionCandidate | None:
        cand_source, cand_target, old_fragment = raw_source.strip(), raw_target.strip(), before_fragment.strip()
        if not old_fragment or cand_target == old_fragment:
            return None
        if not _is_valid_term_side(cand_source, _MAX_PROMOTE_SOURCE_SCALARS):
            return None
        if not _is_valid_term_side(cand_target, _MAX_PROMOTE_TARGET_SCALARS):
            return None
        if not is_short_segment:
            changed_old = raw_old_end - raw_old_start
            changed_new = raw_new_end - raw_old_start
            if prefix + suffix < 3:
                return None
            if len(before_chars) >= 16 and (changed_old / len(before_chars) > _MAX_REWRITE_RATIO or changed_new / len(after_chars) > _MAX_REWRITE_RATIO):
                return None
            if _has_scattered_interior_match(raw_old, raw_new):
                return None
        if find_matching_termbase_entry(existing, source=cand_source, target=cand_target, direction=direction) is not None:
            # An alignment matched a pair the termbase already holds. Stop:
            # weaker heuristics downstream must not offer a bogus term.
            raise _AlignedButRefused
        # The entry an update would rewrite. An entry that produced this
        # alignment (strategy 2) is that entry, even among several
        # same-source entries. Otherwise the old rendering must pick the
        # entry out uniquely; with several same-source entries and no
        # unique match the target cannot be told apart, so stop rather
        # than overwrite the first entry that happens to share the source.
        if hit_entry is not None:
            update_entry: TermbaseEntry | None = hit_entry
        else:
            same_source = [
                entry for entry in existing
                if entry["direction"] == direction and entry["source"].strip().lower() == cand_source.lower()
            ]
            if len(same_source) == 1:
                update_entry = same_source[0]
            elif len(same_source) > 1:
                exact = [entry for entry in same_source if entry["target"].strip() == old_fragment]
                if len(exact) != 1:
                    raise _AlignedButRefused
                update_entry = exact[0]
            else:
                update_entry = None
        # Updating an entry keeps its kind (a community term does not become
        # preferred merely because it was re-rendered), except for an
        # explicit keep-as-written candidate.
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
        if span_start > raw_old_start or raw_old_end > span_end:
            return None
        new_end = span_end + delta
        if span_start < 0 or new_end <= span_start or new_end > len(after_chars):
            return None
        return ("".join(before_chars[span_start:span_end]), "".join(after_chars[span_start:new_end]))

    try:
        # 1. A known reference pair whose target surface encloses the whole edit.
        for ref_source, ref_target in term_references:
            ref_source, ref_target = ref_source.strip(), ref_target.strip()
            if not ref_source or not ref_target or _surface_match(source, ref_source) is None:
                continue
            for span_start, span_end, _matched in _find_surface_spans(before, ref_target):
                replacement = enclosing_replacement(span_start, span_end)
                if replacement is not None:
                    hit = finalize(ref_source, replacement[1], replacement[0], "preferred_term", False)
                    if hit is not None:
                        return hit
        # 2. An existing personal entry whose old rendering was edited.
        # Collect every entry whose rendering encloses the edit first: with
        # several same-source entries ("Attacker" and "Main Attacker", or
        # the same rendering twice with different notes) more than one can
        # enclose it, and picking the first in list order would save the
        # wrong slice ("DPS") or update the wrong entry. Ambiguity stops.
        enclosing: list[tuple[TermbaseEntry, tuple[str, str]]] = []
        enclosed_ids: set[str] = set()
        for entry in existing:
            if entry["direction"] != direction or _surface_match(source, entry["source"]) is None:
                continue
            for span_start, span_end, _matched in _find_surface_spans(before, entry["target"]):
                replacement = enclosing_replacement(span_start, span_end)
                if replacement is None or entry["id"] in enclosed_ids:
                    continue
                enclosed_ids.add(entry["id"])
                enclosing.append((entry, replacement))
                break
        if len(enclosing) > 1:
            raise _AlignedButRefused
        if enclosing:
            entry, replacement = enclosing[0]
            hit = finalize(entry["source"], replacement[1], replacement[0], entry["kind"], False, hit_entry=entry)
            if hit is not None:
                return hit
        # 3. Structure both sides share line by line: speaker tag, heading, quotes.
        source_lines = _split_non_empty_lines(source)
        before_lines = _split_non_empty_lines(before)
        if source_lines and len(source_lines) == len(before_lines):
            for (src_start, src_line), (before_start, before_line) in zip(source_lines, before_lines):
                src_speaker = _extract_speaker_span(src_start, src_line)
                before_speaker = _extract_speaker_span(before_start, before_line)
                if src_speaker is not None and before_speaker is not None:
                    replacement = enclosing_replacement(before_speaker[0], before_speaker[1])
                    if replacement is not None:
                        hit = finalize(src_speaker[2], replacement[1], replacement[0], "preferred_term", False)
                        if hit is not None:
                            return hit
                src_heading = _extract_heading_span(src_start, src_line)
                before_heading = _extract_heading_span(before_start, before_line)
                if src_heading is not None and before_heading is not None:
                    replacement = enclosing_replacement(before_heading[0], before_heading[1])
                    if replacement is not None:
                        hit = finalize(src_heading[2], replacement[1], replacement[0], "preferred_term", len(source_lines) == 1)
                        if hit is not None:
                            return hit
                src_quotes = [span for span in _extract_quoted_spans(src_line) if _is_valid_term_side(span[2], _MAX_PROMOTE_SOURCE_SCALARS)]
                before_quotes = [span for span in _extract_quoted_spans(before_line) if _is_valid_term_side(span[2], _MAX_PROMOTE_TARGET_SCALARS)]
                if len(src_quotes) == 1 and len(before_quotes) == 1:
                    quote = before_quotes[0]
                    replacement = enclosing_replacement(before_start + quote[0], before_start + quote[1])
                    # A quoted term changed in two separated places is a
                    # scattered edit, not one lexical save.
                    if replacement is not None and not _is_scattered_token_edit(before, after):
                        standalone = len(source_lines) == 1 and len(before_chars) <= (quote[1] - quote[0]) + 2
                        hit = finalize(src_quotes[0][2], replacement[1], replacement[0], "preferred_term", standalone)
                        if hit is not None:
                            return hit
        # 4. The whole segment is one concise nominal phrase with a shared anchor.
        prefix_text = "".join(before_chars[:prefix])
        suffix_text = "".join(before_chars[len(before_chars) - suffix:]) if suffix else ""
        if (
            _is_concise_nominal_phrase(source, _MAX_PROMOTE_SOURCE_SCALARS)
            and _is_concise_nominal_phrase(before, _MAX_PROMOTE_TARGET_SCALARS)
            and _is_concise_nominal_phrase(after, _MAX_PROMOTE_TARGET_SCALARS)
            and _single_token_group_edit(before, after)
            and _has_shared_lexical_anchor(prefix_text, suffix_text)
        ):
            hit = finalize(source, after, before, "preferred_term", True)
            if hit is not None:
                return hit
        # 5. A surface kept verbatim from the source, or restored to it by the edit.
        if exp_old and exp_new:
            old_in_source = _surface_match(source, exp_old)
            if (
                old_in_source is not None
                and old_in_source.lower() not in _ENGLISH_FUNCTION_WORDS
                and not _surface_cuts_han(source, old_in_source)
            ):
                hit = finalize(old_in_source, exp_new, exp_old, "preferred_term", False)
                if hit is not None:
                    return hit
            new_in_source = _surface_match(source, exp_new)
            if (
                new_in_source is not None
                and new_in_source.lower() not in _ENGLISH_FUNCTION_WORDS
                and not _surface_cuts_han(source, new_in_source)
            ):
                hit = finalize(new_in_source, new_in_source, exp_old, "do_not_translate", False)
                if hit is not None:
                    return hit
    except _AlignedButRefused:
        return None
    return None
