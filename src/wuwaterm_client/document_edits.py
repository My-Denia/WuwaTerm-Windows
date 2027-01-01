"""Undo restores native edits, review evidence and the editor state together.
Reports, the saved baseline and the file path survive history navigation.
"""
from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field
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
# How many steps undo keeps (contracts/workbench-state/edit-transactions.json R8).
HISTORY_LIMIT = 50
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


def copy_payload(value: Mapping[str, Any]) -> dict[str, Any]:
    """A deep copy that shares the immutable long-mode parts."""
    return {key: item if key in PART_KEYS else copy.deepcopy(item) for key, item in value.items()}


def draft_of(payload: Mapping[str, Any]) -> dict[str, Any]:
    keys = (*DRAFT_KEYS, "entity_profiles", "semantic_decisions", *PART_KEYS)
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
    """Keep the native position, retaining full documents only across replacements."""

    def __init__(self, doc: Document, *, replacement=False):
        self.held = ref(doc)
        self.replacement = doc if replacement else None
        self.step_id, self.revision = doc.step_id, doc.revision
        self.request, self.protection = doc.request, doc.restored_protection

    def restore(self, current, *, undo):
        from .document.ownership import Document, splice_texts
        if self.replacement is not None:
            return self.replacement, ()
        native = current.native
        # Decision-only commands leave the text journal at the same position.
        step = current.step if current.step_id == self.step_id else (native.undo() if undo else native.redo())
        splices = () if step is current.step else tuple(step["splices"])
        # Undo consecutive insertions with a single cut in both Python and Qt.
        if len(splices) > 1:
            side, _, end, _ = splices[0]
            if all(row == (side, end - i - 1, end - i, "") for i, row in enumerate(splices)):
                splices = ((side, end - len(splices), end, ""),)
        doc = self.held()
        if doc is None or doc.session is not native:
            doc = Document(*splice_texts(current.source, current.target, splices), native, step,
                           self.request, self.revision, self.protection, current.journal)
        return doc, splices


@dataclass(frozen=True)
class HistoryEntry:
    """A snapshot and a token identifying its originating command."""

    value: dict[str, Any]
    session: dict[str, Any]
    view: dict[str, Any] | None
    point: Checkpoint
    token: object = field(default_factory=object)


@dataclass(frozen=True)
class HistoryOutcome:
    """One undo or redo: the step the host restores, and what it refreshes."""

    entry: HistoryEntry
    edit: EditOutcome


class EditHistory:
    """Bounded user history, with one entry per command or typing group."""

    def __init__(self, limit: int = HISTORY_LIMIT) -> None:
        self.limit = limit
        self.undo: list[HistoryEntry] = []
        self.redo: list[HistoryEntry] = []

    def record(self, entry: HistoryEntry) -> None:
        self.undo.append(entry)
        del self.undo[:-self.limit]
        self.redo.clear()

    def step(self, *, undo: bool, current: HistoryEntry) -> HistoryEntry | None:
        source = self.undo if undo else self.redo
        if not source:
            return None
        entry = source.pop()
        target = self.redo if undo else self.undo
        target.append(current)
        return entry

    def clear(self) -> None:
        self.undo, self.redo = [], []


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
