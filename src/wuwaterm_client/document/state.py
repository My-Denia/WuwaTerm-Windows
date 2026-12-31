"""Portable manuscript snapshots. Only the shared kernel reads historical layouts."""
import json

from .ownership import Document

VERSION = 3


def encode(doc: Document, *, draft: bool = True) -> dict:
    return json.loads(doc.native.save_state_json(draft))


def file_fields(doc: Document, *, draft: bool) -> dict:
    """All persisted pairing fields come from the same immutable revision."""
    # State v3 covers every linked unit. Only restored, unpaired paragraphs
    # can carry confirmations outside those units.
    return {"translation_state": encode(doc, draft=draft), "alignments": None,
            "paragraph_protection": doc.protection(listed=True) if doc.restored_protection else []}


def decode(state, source: str, target: str, entries=None, *, key=None) -> Document | None:
    if not isinstance(state, dict):
        return None
    try:
        return Document.open(source, target, state=state, key=key).restore(entries, state.get("version"))
    except (ValueError, TypeError, OverflowError, RecursionError):
        return None
