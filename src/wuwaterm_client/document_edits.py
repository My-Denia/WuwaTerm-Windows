"""The workbench document's editable state: drafts, history and edit results.

Pure Python: no Qt, no HTTP, standard library only. ``DocumentRunController``
owns one document and composes these pieces with the runs; the commands
themselves are methods there, because an edit must commit through the same
payload and the same semantic session a run does.

A *draft* is what undo and redo restore: the editable keys of the manuscript,
the semantic decisions, the v6 paragraph protection, the v7 entity
profiles, and - by reference, as
the payload holds them - the long-mode parts (``segment_records``). Reports,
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
from typing import Any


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


def normalize_semantic(payload: dict) -> dict:
    """Semantic keys are present together, and only with semantic data.

    A manuscript without semantic data stays byte-for-byte a v1 workfile, so
    an untouched draft never looks edited because of an empty list.
    """
    decisions = payload.get("semantic_decisions") or []
    history = payload.get("semantic_history") or []
    if decisions or history:
        payload["semantic_decisions"], payload["semantic_history"] = decisions, history
        payload["semantic_texts"] = payload.get("semantic_texts") or []
    else:
        for key in ("semantic_decisions", "semantic_texts", "semantic_history"):
            payload.pop(key, None)
    return payload


def draft_of(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The undoable draft of ``payload``: editable keys and decisions copied,
    the long-mode parts shared by reference. The history entry itself holds
    the immutable unit snapshot, including pairing and approval."""
    value = {key: payload[key] for key in DRAFT_KEYS}
    if payload.get("entity_profiles"):
        value["entity_profiles"] = payload["entity_profiles"]
    # Decisions are part of the draft, so undo and redo take them back too.
    value["semantic_decisions"] = payload.get("semantic_decisions", [])
    value = copy.deepcopy(value)
    for key in PART_KEYS:
        if key in payload:
            value[key] = payload[key]
    return value


def restore_draft_into(payload: dict[str, Any], value: Mapping[str, Any]) -> None:
    """Write ``value`` into ``payload`` in place, normalized as the payload
    holds semantic keys."""
    value = copy_payload(dict(value))
    decisions = value.pop("semantic_decisions", [])
    for key in PART_KEYS:
        payload.pop(key, None)
    payload.update(value)
    if not value.get("entity_profiles"):
        # An empty list and an absent key are the same file state: only a
        # non-empty list is kept, so clearing profiles is never a phantom edit.
        payload.pop("entity_profiles", None)
    payload["semantic_decisions"] = decisions
    payload.setdefault("semantic_history", [])
    payload.setdefault("semantic_texts", [])
    normalize_semantic(payload)


def merge_draft(before: Mapping[str, Any], value: Mapping[str, Any]) -> dict[str, Any]:
    """``value`` laid over ``before``: keys the draft does not carry keep their
    current value, and a draft without long-mode parts leaves long mode."""
    merged: dict[str, Any] = {**before, **copy_payload(dict(value))}
    for key in PART_KEYS:
        if key not in value:
            merged.pop(key, None)
    return merged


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
    # Reuse original-coordinate ranges for the editor, never for undo.
    changes: dict[str, list[tuple[int, int, int]]] | None = None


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


@dataclass(frozen=True)
class HistoryEntry:
    """One step of the undo/redo history: the draft, the semantic session at
    that step, and the host's own view state (opaque here).

    ``serial`` names the step; a typing run joins the step it opened only
    while that step is still the newest one.
    """

    value: dict[str, Any]
    session: dict[str, Any]
    view: dict[str, Any] | None = None
    serial: int = 0
    ownership: Any = None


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
