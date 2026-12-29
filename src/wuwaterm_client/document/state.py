"""Portable manuscript snapshots. Only the shared kernel reads historical layouts."""
from .ownership import Document

VERSION = 3


def encode(doc: Document, *, draft: bool = True) -> dict:
    return doc.query("save", draft=draft)


def file_fields(doc: Document, *, draft: bool) -> dict:
    """All persisted pairing fields come from the same immutable revision."""
    return {"translation_state": encode(doc, draft=draft), "alignments": doc.query("legacy"),
            "paragraph_protection": doc.protection(listed=True)}


def decode(state, source: str, target: str, entries=None) -> Document | None:
    if not isinstance(state, dict):
        return None
    try:
        return Document.open(source, target, state=state).restore(entries, state.get("version"))
    except (ValueError, TypeError, OverflowError, RecursionError):
        return None
