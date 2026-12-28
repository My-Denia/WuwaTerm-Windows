"""Portable manuscript snapshots. Only the shared kernel reads historical layouts."""
from .ownership import Document

VERSION = 3


def encode(doc: Document, *, draft: bool = True) -> dict:
    return doc.query("save", draft=draft)


def decode(state, source: str, target: str, entries=None) -> Document | None:
    if not isinstance(state, dict):
        return None
    try:
        return Document.open(source, target, state=state).restore(entries, state.get("version"))
    except (ValueError, TypeError, OverflowError, RecursionError):
        return None
