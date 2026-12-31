"""The workbench document's editable state: drafts, history and edit results.

Pure Python: no Qt, no HTTP, standard library only. ``DocumentRunController``
owns one document and composes these pieces with the runs; the commands
themselves are methods there, because an edit must commit through the same
payload and the same semantic session a run does.

A *draft* is what undo and redo restore: the editable keys of the manuscript,
the semantic decisions, entity profiles and the immutable long-mode parts (``segment_records``). Reports,
the saved baseline and the path are deliberately not part of it: undoing an
edit must never erase a report added afterwards or undo a save.

The Qt half keeps nothing of this: it hands its own view state (caret, focus,
scroll) in as an opaque value, gets it back on undo or redo, and renders what
an :class:`EditOutcome` says changed.
"""
from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, replace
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
    """The undoable draft of ``payload``: editable keys and decisions copied,
    the long-mode parts shared by reference. The history entry itself holds
    a native undo position including pairing and approval."""
    value = {key: payload[key] for key in DRAFT_KEYS}
    value["entity_profiles"] = payload.get("entity_profiles", [])
    # Decisions are part of the draft, so undo and redo take them back too.
    value["semantic_decisions"] = payload.get("semantic_decisions", [])
    value = copy.deepcopy(value)
    for key in PART_KEYS:
        if key in payload:
            value[key] = payload[key]
    return value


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
    """A native history position. Flat texts are only retained for overflow."""

    def __init__(self, doc: Document):
        self.held = ref(doc)
        self.session, self.step_id, self.depth = doc.session, doc.step_id, doc.depth
        self.revision, self.request = doc.revision, doc.request
        self.protection = doc.restored_protection
        self.backup = None

    def preserve(self, current):
        """Save a visible history step before a grouped translation evicts it."""
        from .document.ownership import splice_texts
        if self.backup is not None:
            return
        session = current.native
        step = session.undo_to(self.step_id)
        try:
            texts = splice_texts(current.source, current.target, step["splices"])
            self.backup = (*texts, session.save_state_json(True))
        finally:
            while session.step_id != current.step_id:
                session.redo()

    def restore(self, current, reverse):
        from .document.ownership import Document, ManuscriptSession, splice_texts
        native = self.session
        splices = []
        if native is current.session and current.depth - self.depth <= HISTORY_LIMIT:
            if self.depth < current.depth:
                splices = native.undo_to(self.step_id)["splices"]
            else:
                while native.step_id != self.step_id:
                    splices.extend(native.redo()["splices"])
            if (doc := self.held()) is None:
                doc = Document(*splice_texts(current.source, current.target, splices), native,
                               {"step_id": self.step_id}, self.request, self.revision, self.protection, self.depth)
            return doc, tuple(splices)
        reverse.preserve(current)
        source, target, state = self.backup
        if native.step_id == self.step_id:
            doc = self.held() or Document(source, target, native, {"step_id": self.step_id}, self.request,
                                          self.revision, self.protection, self.depth)
            return doc, ()
        session = ManuscriptSession.from_v8_state(current.info["id"], source, target, state)
        return Document(source, target, session, {"step_id": session.step_id},
                        revision=self.revision, restored_protection=self.protection), ()


@dataclass(frozen=True)
class HistoryEntry:
    """One step of the undo/redo history: the draft, the semantic session at
    that step, and the host's own view state (opaque here).

    ``serial`` names the step; a typing run joins the step it opened only
    while that step is still the newest one.
    """

    value: dict[str, Any]
    session: dict[str, Any]
    view: dict[str, Any] | None
    point: Checkpoint
    serial: int = 0


@dataclass(frozen=True)
class HistoryOutcome:
    """One undo or redo: the step the host restores, and what it refreshes."""

    entry: HistoryEntry
    edit: EditOutcome


class EditHistory:
    """The undo and redo stacks of one document, bounded to ``limit`` steps.

    ``record`` is what an edit does; ``step`` is what undo and redo do, and it
    records the state it leaves on the other stack, so both directions keep
    working after a mix of edits, undos and redos.
    """

    def __init__(self, limit: int = HISTORY_LIMIT) -> None:
        self.limit = limit
        self.undo: list[HistoryEntry] = []
        self.redo: list[HistoryEntry] = []
        self._serial = 0

    def record(self, entry: HistoryEntry) -> int:
        """Push ``entry`` as a new step; a new step clears the redo steps.
        Returns the step's serial."""
        self._serial += 1
        self.undo = (self.undo + [replace(entry, serial=self._serial)])[-self.limit:]
        self.redo = []
        return self._serial

    def drop_redo(self) -> None:
        """An edit joined the newest step: what was undone cannot come back."""
        self.redo = []

    def top_serial(self) -> int | None:
        """The serial of the newest undo step, if there is one."""
        return self.undo[-1].serial if self.undo else None

    def step(self, *, undo: bool, current: HistoryEntry) -> HistoryEntry | None:
        source = self.undo if undo else self.redo
        if not source:
            return None
        entry = source.pop()
        target = self.redo if undo else self.undo
        self._serial += 1
        target[:] = (target + [replace(current, serial=self._serial)])[-self.limit:]
        return entry

    def clear(self) -> None:
        self.undo, self.redo = [], []

    def can_undo(self) -> bool:
        return bool(self.undo)

    def can_redo(self) -> bool:
        return bool(self.redo)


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
