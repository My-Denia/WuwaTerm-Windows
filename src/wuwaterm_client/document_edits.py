"""Undo restores native edits, review evidence and the editor state together.
Reports, the saved baseline and the file path survive history navigation.
"""
from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from weakref import ref

if TYPE_CHECKING:
    from .document.ownership import Document


# The editable keys of a draft, in the order a draft is written.
DRAFT_KEYS = ("source", "target", "direction", "choices")
# The keys a review's answer depends on: a change to one makes the report stale.
REVIEW_KEYS = DRAFT_KEYS
# The v3 long-mode parts. Their values are never changed in place, so copies of
# the payload share them instead of copying hundreds of records on every keystroke.
PART_KEYS = ("segments", "segment_choice_history", "progress")
# A one-scalar edit on the same side within this many milliseconds of the last
# one joins its undo step (R8).
TYPING_COALESCE_MS = 1200
# Why a command changed nothing. The host turns these into the workbench's own
# wording; nothing here is a message.
REASON_NOT_APPLICABLE = "not_applicable"  # the command does not apply right now
REASON_RECONFIRM = "reconfirm"  # the basis or the span is no longer executable
REASON_STALE = "stale"  # the span moved while the command was being applied
REASON_REJECTED = "rejected"  # the editor cannot display the result
REASON_FULL = "full"  # the manuscript's decision or size cap would be exceeded
REASON_FAILED = "failed"  # the segment records refused the change
REASON_UNSAFE_REPAIR = "unsafe_repair"  # targeted repair preview reported safe_to_apply=False


def _clone(value: Any) -> Any:
    """Fast deep copy for JSON-shaped draft values without deepcopy overhead on primitives."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_clone(item) for item in value] if value else []
    if isinstance(value, dict):
        return {k: _clone(v) for k, v in value.items()} if value else {}
    return copy.deepcopy(value)


def copy_payload(value: Mapping[str, Any]) -> dict[str, Any]:
    """A deep copy that shares the immutable long-mode parts."""
    return {key: item if key in PART_KEYS else _clone(item) for key, item in value.items()}


def draft_of(payload: Mapping[str, Any], *, include_text: bool = True) -> dict[str, Any]:
    draft_keys = DRAFT_KEYS if include_text else ("direction", "choices")
    keys = (*draft_keys, "entity_profiles", "semantic_decisions", *PART_KEYS)
    return copy_payload({key: payload[key] for key in keys if key in payload})


def restore_draft_into(payload: dict[str, Any], value: Mapping[str, Any]) -> None:
    """Restore editable fields without replacing later review history."""
    payload.update(copy_payload(value))


def merge_draft(before: Mapping[str, Any], value: Mapping[str, Any]) -> dict[str, Any]:
    """Copy changed fields. Only an explicit parts edit can clear long-mode records."""
    return {**before, **copy_payload(value)}


@dataclass(frozen=True)
class EditOutcome:
    """What a committed edit means to the host.

    ``committed`` False: nothing changed and nothing is to be shown.
    ``semantic_cleared``: the semantic results of the previous direction were
    dropped, so the host says so. ``review_inputs_changed``: something a
    report was computed from changed, so the listed report is stale.
    """

    committed: bool = False
    semantic_cleared: bool = False
    review_inputs_changed: bool = False
    # Batch edits use original coordinates, native history splices are sequential.
    changes: dict[str, list[tuple[int, int, int]]] | None = None
    splices: tuple = ()


@dataclass(frozen=True)
class CommandOutcome:
    """The result of one document command: whether it committed and why not.

    ``edit`` is the commit it made, when it made one, so the host applies the
    same effects (refresh, stale report) an edit by hand does.
    """

    committed: bool = False
    reason: str = ""
    edit: EditOutcome | None = None

    @property
    def changed(self) -> bool:
        """Whether the document itself changed (a command can commit without
        changing anything, when the records already held that state)."""
        return self.edit is not None and self.edit.committed

    def __bool__(self) -> bool:
        return self.committed


class Checkpoint:
    """Client state opposite the current side of a native transaction."""

    def __init__(self, doc: Document, value, session, view, results_version, *, replacement=False):
        self.value, self.session, self.view = value, session, view
        self.results_version = results_version
        self.held = ref(doc)
        self.replacement = doc if replacement else None
        self.revision = doc.revision
        self.request, self.protection = doc.request, doc.restored_protection

    def restore(self, current, step):
        from .document.ownership import Document, splice_texts
        doc = self.held()
        if doc is None or doc.session is not current.session:
            doc = Document(*splice_texts(current.source, current.target, step["splices"]), current.session, step,
                           self.request, self.revision, self.protection, current.journal)
        return doc


@dataclass(frozen=True)
class HistoryOutcome:
    """One undo or redo: the step the host restores, and what it refreshes."""

    entry: Checkpoint
    edit: EditOutcome


def move_span(span, edits):
    """Map one selection or local annotation through original-coordinate splices."""
    start, end = span
    hit = False
    for a, b, n in reversed(edits):
        if a >= end and a > start:
            continue
        if b <= start:
            start, end = start + n - (b - a), end + n - (b - a)
        elif a < end:
            hit = True
            start, end = min(start, a), a + n + max(0, end - b)
    return start, end, hit


_CHUNK = 4096


def _common_prefix(a: str, b: str, limit: int) -> int:
    """The length of the longest common prefix of ``a`` and ``b``, at most ``limit``.

    Compares whole chunks first, so a keystroke in a long manuscript costs a
    few C-level slice comparisons instead of a Python loop over every scalar.
    """
    at = 0
    while at < limit:
        step = min(_CHUNK, limit - at)
        if a[at:at + step] == b[at:at + step]:
            at += step
            continue
        while at < limit and a[at] == b[at]:
            at += 1
        return at
    return at


def _common_suffix(a: str, b: str, limit: int) -> int:
    """The length of the longest common suffix of ``a`` and ``b``, at most ``limit``."""
    at = 0
    la, lb = len(a), len(b)
    while at < limit:
        step = min(_CHUNK, limit - at)
        if a[la - at - step:la - at] == b[lb - at - step:lb - at]:
            at += step
            continue
        while at < limit and a[la - 1 - at] == b[lb - 1 - at]:
            at += 1
        return at
    return at


def compute_minimal_splice(before: str, after: str) -> tuple[int, int, int] | None:
    """Minimal ``(start, end, replacement_len)`` scalar splice transforming ``before`` to ``after``.

    The splice rule of the contract: the longest common prefix first, then the
    longest common suffix of the rest. The Web counts the prefix in UTF-16
    units and backs off a split surrogate pair; on well-formed text that is
    exactly the scalar prefix and suffix taken here.
    """
    if before == after:
        return None
    prefix = _common_prefix(before, after, min(len(before), len(after)))
    suffix = _common_suffix(before, after, min(len(before), len(after)) - prefix)
    return prefix, len(before) - suffix, len(after) - suffix - prefix


def narrow_splice(before: str, after: str, start: int, end: int, replacement_len: int) -> tuple[int, int, int] | None:
    """The minimal splice inside a reported edit range.

    An editor can report a wider range than the text it changed (Qt may report
    a whole block). Trimming what the old and the new text share inside that
    range, prefix first, keeps the edit where the owner made it without letting
    unchanged text cross an alignment boundary. Returns None when nothing changed.
    """
    if (not (0 <= start <= end <= len(before)) or replacement_len < 0
            or len(after) - replacement_len != len(before) - (end - start)
            or before[:start] != after[:start] or before[end:] != after[start + replacement_len:]):
        # The report does not describe this change: judge the texts themselves.
        return compute_minimal_splice(before, after)
    removed = before[start:end]
    inserted = after[start:start + replacement_len]
    if removed == inserted:
        return None
    prefix = _common_prefix(removed, inserted, min(len(removed), len(inserted)))
    suffix = _common_suffix(removed, inserted, min(len(removed), len(inserted)) - prefix)
    return start + prefix, end - suffix, replacement_len - prefix - suffix
