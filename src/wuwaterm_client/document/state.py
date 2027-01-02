"""Portable manuscript snapshots. Only the shared kernel reads historical layouts."""
import json
from typing import NamedTuple

from .ownership import Document

VERSION = 3


def encode(doc: Document, *, draft: bool = True) -> dict:
    return json.loads(doc.native.save_state_json(draft))


class FileSnapshot(NamedTuple):
    """Detached JSON strings, safe to unpack after the native session advances."""

    state: str
    protection: str

    def protection_entries(self) -> list[dict]:
        return [] if self.protection == "[]" else json.loads(self.protection)

    def fields(self) -> dict:
        return {"translation_state": json.loads(self.state), "alignments": None,
                "paragraph_protection": self.protection_entries()}


class _FrozenSnapshot(FileSnapshot):
    """Snapshot produced directly by the native kernel via ``freeze()``."""

    __slots__ = ()


def freeze(doc: Document, *, draft: bool) -> FileSnapshot:
    # State v3 covers every linked unit. Only restored, unpaired paragraphs
    # can carry confirmations outside those units.
    return _FrozenSnapshot(doc.native.save_state_json(draft),
                           doc.protection_json(listed=True) if doc.restored_protection else "[]")


def file_fields(doc: Document, *, draft: bool) -> dict:
    return freeze(doc, draft=draft).fields()


def decode(state, source: str, target: str, entries=None, *, key=None, format_envelope=None) -> Document | None:
    if not isinstance(state, dict):
        return None
    try:
        return Document.open(source, target, state=state, key=key, format_envelope=format_envelope).restore(
            entries, state.get("version"))
    except (ValueError, TypeError, OverflowError, RecursionError):
        return None
