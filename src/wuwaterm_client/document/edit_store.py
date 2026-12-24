"""Pure-Python manuscript edit store: payload, revision, history, and transactions.

Owns the editable manuscript draft, undo/redo history, typing coalescing,
input-method composition grouping, alignment invalidations, segment record
normalization, term choices, and document-mode choices. Holds no Qt and no HTTP
dependencies.
"""
from __future__ import annotations

import copy
import re
import time
from dataclasses import replace
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .. import markdown_report as mdr
from .. import segment_records as sr
from .. import semantic_session as sessions
from ..document_edits import (
    PART_KEYS,
    REASON_FAILED,
    REASON_FULL,
    REASON_NOT_APPLICABLE,
    REVIEW_KEYS,
    TYPING_COALESCE_MS,
    AlignmentRemap,
    CommandOutcome,
    EditHistory,
    EditOutcome,
    HistoryEntry,
    HistoryOutcome,
    Receipt,
    append_invalidations,
    compute_minimal_splice,
    draft_of,
    merge_draft,
    narrow_splice,
    remap_for_edit,
    remap_for_free_edit,
    restore_draft_into,
    valid_invalidation,
)
from ..manuscript import (
    MAX_V4_CHOICES,
    WorkfileError,
    empty_workfile,
    minimal_splice,
    recover_span,
    remap_paragraph_protection,
    sanitize_duplicate_choices,
)
from ..segmentation import SEGMENTATION_VERSION
from .alignment_state import AlignmentState


def _lines(text, start, end):
    """Non-empty physical lines in editor coordinates, excluding separators."""
    return [m.span() for m in _LINE.finditer(text, start, end) if m.group().strip()]


_LINE = re.compile(r"[^\r\n]+")


def _split_receipt(r, side, start, end, inserted, source, target):
    """Expose a new source line or a cleared target line before moving spans."""
    if side == "source":
        if not inserted.strip() or source[start:end].strip():
            return [r]
        # The first character typed on a previously empty line also counts.
        src = _lines(source, r.start, r.end)
        lo = hi = sum(b <= start for a, b in src)
        if not 0 < lo < len(src) or src[lo][0] < end:
            return [r]
        gap = source[src[lo-1][1]:start] + inserted + source[end:src[lo][0]]
        if not any(line.strip() for line in gap.split("\n")[1:-1]):
            return [r]
        tgt = _lines(target, r.left, r.right)
    else:
        if start == end or inserted.strip():
            return [r]
        tgt = _lines(target, r.left, r.right)
        removed = [i for i, (a, b) in enumerate(tgt)
                   if start < b and end > a and not target[a:max(a, start)].strip()
                   and not target[min(b, end):b].strip()]
        if not removed or len(removed) == len(tgt):
            return [r]
        lo, hi = removed[0], removed[-1] + 1
        src = _lines(source, r.start, r.end)
    if len(src) != len(tgt):
        return [replace(r, needs_alignment=True)]
    baseline = r.baseline or ""
    base = _lines(baseline, 0, len(baseline))
    parts = []
    for a, b in ((0, lo), (hi, len(src))):
        if a == b:
            continue
        original = baseline[base[a][0]:base[b-1][1]] if len(base) == len(src) else None
        parts.append(replace(
            r, start=r.start if not a else src[a][0], end=r.end if b == len(src) else src[b-1][1],
            left=r.left if not a else tgt[a][0], right=r.right if b == len(src) else tgt[b-1][1],
            baseline=original, human=r.human or original is None,
            open_start=not a and r.open_start, open_end=b == len(src) and r.open_end,
        ))
    return parts


class DocumentEditStore:
    """Transactional editing, undo/redo history, and choice mutations for a manuscript."""

    def __init__(
        self,
        alignment: AlignmentState,
        session: sessions.Session,
        *,
        editor_state_provider: Callable[[], dict[str, Any]],
        on_direction_changed: Callable[[], bool],
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._alignment = alignment
        self.receipts: list[Receipt] = []
        self.had_receipts = False
        self.writing_translation = False
        self.join_translation: int | None = None
        self._session = session
        self._editor_state_provider = editor_state_provider
        self._on_direction_changed = on_direction_changed
        self.clock: Callable[[], float] = clock or (lambda: time.monotonic() * 1000.0)

        self.payload: dict[str, Any] = empty_workfile()
        self.history = EditHistory()
        self.document_revision = 0
        self.alignment_invalidations: list[dict[str, Any]] = []
        self._typing: tuple[str, float, int] | None = None
        self._composition: tuple[str, dict[str, Any], list[dict[str, Any]]] | None = None
        self.decision_cache: sessions.DecisionIndex | None = None
        self.records_seen: tuple[Any, ...] | None = None
        self.session_choices: list[dict[str, Any]] = []
        self.trusted_snapshots: list[dict[str, Any]] = []

    # -- snapshots & normalization ------------------------------------------

    def decisions(self) -> list[dict[str, Any]]:
        return self.payload.get("semantic_decisions", [])

    def decision_index(self) -> sessions.DecisionIndex:
        decisions = self.decisions()
        if self.decision_cache is None or self.decision_cache.decisions is not decisions:
            self.decision_cache = sessions.DecisionIndex(decisions)
        return self.decision_cache

    def draft_snapshot(self) -> dict[str, Any]:
        return draft_of(self.payload)

    def restore_draft(self, value: dict[str, Any]) -> None:
        restore_draft_into(self.payload, value)

    def put_parts(self, parts: sr.Parts) -> None:
        """Hold ``parts`` in the payload, in place; not an undo step of its own."""
        value = sr.with_parts(self.payload, parts)
        for key in PART_KEYS:
            if key in value:
                self.payload[key] = value[key]
            else:
                self.payload.pop(key, None)

    def records(self, term_basis: dict[str, Any] | None) -> list[dict[str, Any]] | None:
        """Normalize and return long-mode segment records, or None in document mode."""
        payload = self.payload
        long = self._alignment.long_now(payload)
        if not long and not payload.get("segments"):
            return None
        pairs = self._alignment.current_pairs(payload) if long else []

        def now() -> tuple[Any, ...]:
            return (
                payload["source"],
                payload["target"],
                payload["alignments"],
                term_basis,
                pairs,
                *(payload.get(key) for key in PART_KEYS),
            )

        seen = self.records_seen
        if seen is None or seen[-1] != payload["direction"] or any(a is not b for a, b in zip(seen, now())):
            self.put_parts(
                sr.normalize(
                    payload,
                    pairs,
                    term_basis,
                    check_limits=False,
                    version=self._alignment.pairs_version if long else SEGMENTATION_VERSION,
                )
            )
            self.records_seen = (*now(), payload["direction"])
        return payload.get("segments") or [] if long else None

    def reset_session_tracking(self) -> None:
        self.records_seen = None
        self.session_choices = []
        self.trusted_snapshots = []

    # -- text edits & undo/redo transactions --------------------------------

    def _record_step(self, before: dict[str, Any], view_state: dict[str, Any] | None) -> int:
        return self.history.record(
            HistoryEntry(
                before,
                self._session.snapshot(),
                self._editor_state_provider() if view_state is None else view_state,
                tuple(self.alignment_invalidations),
                receipts=tuple(self.receipts),
                had_receipts=self.had_receipts,
            )
        )

    def _move_receipts(self, side, start, end, length, source, target, inserted):
        """Splice the actual editor ranges. Boundary insertions stay in gaps."""
        delta = length - (end - start)
        src = side == "source"
        before, touched, after = [], [], []
        pieces = []
        for r in self.receipts:
            a, b = (r.start, r.end) if src else (r.left, r.right)
            if start < b and end > a and ("\n" in source[r.start:r.end] or "\n" in target[r.left:r.right]):
                pieces.extend(_split_receipt(r, side, start, end, inserted, source, target))
            else:
                pieces.append(r)
        for r in pieces:
            a, b = (r.start, r.end) if src else (r.left, r.right)
            # A separator owned by Core is not translated content. Inserting
            # a paragraph inside that separator must leave a real source gap.
            if src and a < start < b and not source[start:b].strip():
                r = replace(r, end=start)
                b = start
            if b <= start:
                before.append(r)
            elif end <= a:
                if delta:
                    r = (replace(r, start=a + delta, end=b + delta) if src
                         else replace(r, left=a + delta, right=b + delta))
                after.append(r)
            else:
                touched.append(r)

        if not touched:
            # A target insertion next to a missing paragraph is a manual
            # fill, not an edit of the translated paragraph beside it.
            if not src and start == end:
                lo = before[-1].end if before else 0
                hi = after[0].start if after else len(source)
                if not source[lo:hi].strip():
                    if after and after[0].left == start + length:
                        after[0] = replace(after[0], left=start, human=True)
                    elif before and before[-1].right == start:
                        before[-1] = replace(before[-1], right=start + length, human=True)
            self.receipts = before + after
            return

        first, last = touched[0], touched[-1]
        gaps = [source[a.end:b.start] for a, b in zip(touched, touched[1:])]
        middle = []
        if src and any(g.strip() for g in gaps):
            if first.start < start:
                middle.append(replace(first, end=start, human=True))
            if last.end > end:
                middle.append(replace(last, start=start + length, end=last.end + delta, human=True))
        else:
            a, b = (first.start, last.end) if src else (first.left, last.right)
            lo, hi = min(a, start), max(b, end) + delta
            if hi > lo:
                merged = first
                if len(touched) > 1:
                    baseline = first.baseline or ""
                    for previous, current in zip(touched, touched[1:]):
                        # Include the separator owned by the previous unit.
                        raw = source[previous.start:previous.end]
                        sep = raw[len(raw.rstrip()):] + source[previous.end:current.start]
                        baseline += (sep if not sep.strip() else "\n\n") + (current.baseline or "")
                    merged = replace(first, end=last.end, right=last.right, open_end=last.open_end,
                                     refs=[ref for r in touched for ref in r.refs], baseline=baseline or None)
                if src and not inserted.strip() and any(
                    start <= a and b <= end for a, b in _lines(source, first.start, last.end)
                ):
                    merged = replace(merged, needs_alignment=True)
                middle.append(replace(merged, start=lo, end=hi, human=True) if src
                              else replace(merged, left=lo, right=hi, human=True))
        if not middle and not src:
            # Keep the empty slot until all splices have their final offsets.
            middle.append(replace(first, end=last.end, left=start, right=start))
        self.receipts = before + middle + after

    def _apply_text_edits(
        self,
        before: dict[str, Any],
        after: dict[str, Any],
        edits: list[tuple[Any, ...]] | None,
        exempt: sessions.LiveIssue | None,
    ) -> None:
        if edits is None:
            edits = [
                (side, 0, len(before[side]), len(after[side]))
                for side in ("source", "target")
                if before[side] != after[side]
            ]
        parts = sr.parts_of(self.payload) if "segments" in self.payload else None
        # Splices run right to left. In the final text, replacements to
        # the left have also shifted the inserted text of each earlier edit.
        shift = {side: len(after[side]) - len(before[side]) for side in ("source", "target")}
        for side, start, old_end, new_length in edits:
            if self.receipts and not self.writing_translation:
                shift[side] -= new_length - (old_end - start)
                pos = start + shift[side]
                self._move_receipts(side, start, old_end, new_length, before["source"], before["target"],
                                    after[side][pos:pos + new_length])
            self._session.apply_edit(side, start, old_end, new_length, exempt=exempt)
            if parts is not None:
                parts = sr.apply_edit(parts, before[side], side, start, old_end, new_length)
        if self.receipts and not self.writing_translation:
            # Only the final text has the coordinates of all the splices.
            source, target = after["source"], after["target"]
            kept = []
            reopen = None
            for r in self.receipts:
                if not source[r.start:r.end].strip() or not target[r.left:r.right].strip():
                    if kept and kept[-1].end == r.start and "\n" not in source[r.start-1:r.start+1]:
                        kept[-1] = replace(kept[-1], open_end=True)
                    reopen = r.end
                    continue
                if reopen == r.start and "\n" not in source[r.start-1:r.start+1]:
                    r = replace(r, open_start=True)
                kept.append(r)
            self.receipts = kept
        if parts is not None:
            self.put_parts(parts)

    def _remap_protection(
        self,
        before_target: str,
        after_target: str,
        edits: list[tuple[Any, ...]] | None,
        entries: list[dict[str, Any]],
        *,
        protect_touched: bool,
        clear_protection: bool,
    ) -> None:
        """Carry v6 paragraph protection across a target edit.

        ``clear_protection`` is set only by a whole-document machine
        retranslation, which replaces the target: the v6 SPEC clears the list
        then. Every other edit remaps each entry by paragraph content, never by
        a bare index. ``protect_touched`` is set only by a person's edit, so a
        touched paragraph becomes a manual protection; an automatic write
        keeps only entries that were already protected.
        """
        if clear_protection:
            self.payload.pop("paragraph_protection", None)
            return
        envelope = self.payload.get("format_envelope")
        if not entries and envelope is None:
            self.payload.pop("paragraph_protection", None)
            return
        steps = self._protection_steps(before_target, after_target, edits)
        if steps is None:
            splice = minimal_splice(before_target, after_target)
            if splice is None:
                return
            steps = [(before_target, after_target, splice)]
        protection = entries
        for current, following, splice in steps:
            protection = remap_paragraph_protection(
                current, following, protection, splice=splice, protect_touched=protect_touched)
        if protection:
            self.payload["paragraph_protection"] = protection
        else:
            self.payload.pop("paragraph_protection", None)

    @staticmethod
    def _protection_steps(
        before_target: str,
        after_target: str,
        edits: list[tuple[Any, ...]] | None,
    ) -> list[tuple[str, str, dict[str, int]]] | None:
        """Each target edit with the text before and after it, in applied order.

        The edits are non-overlapping and in the order the editor applied
        them, so each one's offsets are in the text the previous ones left.
        The inserted text is read from the final text, shifted by the edits
        still to come (the ones earlier in the document). ``None`` when there
        is no edit list, or when it does not reproduce the final text exactly;
        the caller then falls back to one minimal splice.
        """
        if edits is None:
            return None
        target = [(item[1], item[2], item[3]) for item in edits if item[0] == "target"]
        if not target:
            return None
        remaining = sum(new - (old_end - start) for start, old_end, new in target)
        steps: list[tuple[str, str, dict[str, int]]] = []
        current = before_target
        for start, old_end, new_length in target:
            remaining -= new_length - (old_end - start)
            inserted = after_target[start + remaining:start + remaining + new_length]
            following_text = current[:start] + inserted + current[old_end:]
            steps.append((current, following_text,
                          {"start": start, "old_end": old_end, "new_end": start + new_length}))
            current = following_text
        return steps if current == after_target else None

    def _commit_edit(
        self,
        before: dict[str, Any],
        merged: dict[str, Any],
        edits: list[tuple[Any, ...]] | None,
        exempt: sessions.LiveIssue | None,
        remap: AlignmentRemap | None,
        reset: bool,
        base_invalidations: list[dict[str, Any]],
        *,
        protect_touched: bool = False,
        clear_protection: bool = False,
    ) -> EditOutcome:
        protection_before = list(before.get("paragraph_protection") or ())
        target_changed = before["target"] != merged["target"]
        self.restore_draft(merged)
        self.document_revision += 1
        cleared = False
        if before["direction"] != merged["direction"]:
            self.receipts.clear()
            self.had_receipts = False
            cleared = bool(self._on_direction_changed())
        elif edits is not None or before["source"] != merged["source"] or before["target"] != merged["target"]:
            self._apply_text_edits(before, merged, edits, exempt)
        if target_changed:
            self._remap_protection(before["target"], merged["target"], edits, protection_before,
                                   protect_touched=protect_touched, clear_protection=clear_protection)
        if reset:
            self.alignment_invalidations = []
        else:
            self.alignment_invalidations = append_invalidations(
                base_invalidations,
                remap.invalidated if remap is not None else (),
            )
        kept = len(merged["alignments"] or ())
        if remap is None:
            return EditOutcome(True, cleared, any(before[key] != merged[key] for key in REVIEW_KEYS), kept=kept)
        return EditOutcome(
            True,
            cleared,
            any(before[key] != merged[key] for key in REVIEW_KEYS),
            alignment_notice=remap.notice(before["alignments"]),
            invalidated=len(remap.invalidated),
            emptied_targets=len(remap.emptied_targets),
            kept=kept,
        )

    def apply_edit(
        self,
        value: dict[str, Any],
        *,
        view_state: dict[str, Any] | None = None,
        edits: list[tuple[Any, ...]] | None = None,
        exempt: sessions.LiveIssue | None = None,
        remap: AlignmentRemap | None = None,
        alignment_reset: bool = False,
        protect_touched: bool = False,
        clear_protection: bool = False,
    ) -> EditOutcome:
        before = self.draft_snapshot()
        merged = merge_draft(before, value)
        if merged == before:
            return EditOutcome()
        self._typing = None
        self._composition = None
        # Consecutive checked segments form one undo step until a person edits.
        serial = self.join_translation
        if serial is None or serial != self.history.top_serial():
            self._record_step(before, view_state)
        return self._commit_edit(
            before,
            merged,
            edits,
            exempt,
            remap,
            alignment_reset or before["direction"] != merged["direction"],
            self.alignment_invalidations,
            protect_touched=protect_touched,
            clear_protection=clear_protection,
        )

    def edit_text(
        self,
        side: str,
        text: str,
        *,
        edit: tuple[int, int, int] | None = None,
        composing: bool = False,
        view_state: dict[str, Any] | None = None,
        exempt: sessions.LiveIssue | None = None,
    ) -> EditOutcome:
        if side not in ("source", "target"):
            return EditOutcome()
        if self._composition is not None and self._composition[0] != side:
            self._composition = None
        open_ = self._composition
        current = self.payload[side]
        if open_ is not None and not composing and text == current:
            self._composition = None
            self._typing = None
            return EditOutcome()
        if open_ is None and text == current:
            return EditOutcome()
        before = self.draft_snapshot()
        base = open_[1] if open_ is not None else before
        base_invalidations = open_[2] if open_ is not None else self.alignment_invalidations
        next_source = text if side == "source" else before["source"]
        next_target = text if side == "target" else before["target"]
        if open_ is not None:
            remap = remap_for_free_edit(
                base["alignments"], side, base["source"], base["target"], next_source, next_target
            )
        else:
            remap = remap_for_edit(
                base["alignments"], side, base["source"], base["target"], next_source, next_target, edit
            )
        value = dict(before)
        value[side] = text
        value["alignments"] = remap.alignments
        splice = narrow_splice(current, text, *edit) if edit is not None else compute_minimal_splice(current, text)
        if splice is None:
            splice = compute_minimal_splice(current, text) or (0, 0, 0)
        start, old_end, new_length = splice
        delta = max(old_end - start, new_length)
        line_break = "\n" in current[start:old_end] or "\n" in text[start:start + new_length]
        now = self.clock()
        typing = self._typing
        can_join = (
            open_ is None
            and not composing
            and not remap.touched
            and not line_break
            and typing is not None
            and typing[0] == side
            and now - typing[1] <= TYPING_COALESCE_MS
            and delta <= 1
            and self.history.top_serial() == typing[2]
        )
        if open_ is None and not can_join:
            serial = self._record_step(before, view_state)
        else:
            serial = typing[2] if typing is not None else 0
            self.history.drop_redo()
        self._typing = (
            (side, now, serial)
            if not composing and open_ is None and not remap.touched and not line_break and delta <= 1
            else None
        )
        if composing:
            self._composition = open_ if open_ is not None else (side, before, list(base_invalidations))
        else:
            self._composition = None
        edits = [(side, *edit)] if edit is not None else [(side, start, old_end, new_length)]
        merged = merge_draft(before, value)
        return self._commit_edit(before, merged, edits, exempt, remap, False, base_invalidations,
                                 protect_touched=True)

    def set_direction(self, direction: str, *, view_state: dict[str, Any] | None = None) -> EditOutcome:
        value = self.draft_snapshot()
        value["direction"] = direction
        if value["alignments"] is not None:
            value["alignments"] = []
        return self.apply_edit(value, view_state=view_state)

    def note_edit(self, edit: tuple[Any, ...]) -> None:
        self._session.apply_edit(*edit)

    def apply_parts_edit(self, parts: sr.Parts, *, view_state: dict[str, Any] | None = None) -> CommandOutcome:
        return CommandOutcome(True, edit=self.apply_edit(sr.with_parts(self.draft_snapshot(), parts), view_state=view_state))

    def can_undo(self) -> bool:
        return self.history.can_undo()

    def can_redo(self) -> bool:
        return self.history.can_redo()

    def clear_history(self) -> None:
        self.history.clear()
        self.alignment_invalidations = []
        self._typing = None
        self._composition = None

    def restore_invalidations(self, items: Sequence[Mapping[str, Any]]) -> None:
        self.alignment_invalidations = [
            copy.deepcopy(dict(item)) for item in items if valid_invalidation(item)
        ][-64:]

    def step_history(self, *, undo: bool, view_state: dict[str, Any] | None = None) -> HistoryOutcome | None:
        before = self.draft_snapshot()
        entry = self.history.step(
            undo=undo,
            current=HistoryEntry(
                before,
                self._session.snapshot(),
                self._editor_state_provider() if view_state is None else view_state,
                tuple(self.alignment_invalidations),
                receipts=tuple(self.receipts),
                had_receipts=self.had_receipts,
            ),
        )
        if entry is None:
            return None
        self._typing = None
        self._composition = None
        later = sr.parts_of(self.payload)
        self.restore_draft(entry.value)
        self.receipts = list(entry.receipts)
        self.had_receipts = entry.had_receipts
        self.alignment_invalidations = [copy.deepcopy(item) for item in entry.invalidations]
        if "segments" in self.payload:
            # Only write the parts back when a result made after the snapshot
            # is carried into them. Writing them unconditionally would let
            # ``with_parts`` drop the three keys of a segmented-but-empty
            # draft, and the undo would look like an edit (a dirty document
            # against the baseline it was opened with).
            restored = sr.parts_of(self.payload)
            carried = sr.carry_results(restored, later)
            if carried != restored:
                self.put_parts(carried)
        self._session.restore(entry.session)
        cleared = False
        if before["direction"] != entry.value["direction"]:
            cleared = bool(self._on_direction_changed())
        return HistoryOutcome(
            entry,
            EditOutcome(True, cleared, any(before[key] != entry.value[key] for key in REVIEW_KEYS)),
        )

    # -- term choices & document choices ------------------------------------

    def reconfirmable(self, index: int, choice: dict[str, Any], term_basis: dict[str, Any] | None) -> bool:
        return sr.choice_reconfirmable(self.payload["segments"][index], choice, term_basis)

    def choose_term(
        self,
        index: int,
        start: int,
        end: int,
        choice: str,
        candidate_id: str | None = None,
    ) -> CommandOutcome:
        try:
            parts = sr.choose(self.payload, index, start, end, choice, candidate_id)
        except (ValueError, WorkfileError):
            return CommandOutcome(reason=REASON_FAILED)
        return self.apply_parts_edit(parts)

    def unchoose_term(self, index: int, start: int, end: int) -> CommandOutcome:
        return self.apply_parts_edit(sr.unchoose(self.payload, index, start, end))

    def restore_choice(self, position: int, index: int) -> CommandOutcome:
        try:
            parts = sr.restore(self.payload, position, index)
        except (ValueError, WorkfileError):
            return CommandOutcome(reason=REASON_FAILED)
        return self.apply_parts_edit(parts)

    def confirm_choice(
        self,
        index: int,
        choice: dict[str, Any],
        term_basis: dict[str, Any] | None,
    ) -> CommandOutcome:
        if not self.reconfirmable(index, choice, term_basis):
            return CommandOutcome(reason=REASON_NOT_APPLICABLE)
        span = choice["source_span"]
        candidate = choice["candidate"]["candidate_id"] if choice["choice"] == sr.OFFICIAL_PAIR else None
        return self.choose_term(index, span["start"], span["end"], choice["choice"], candidate)

    def set_finished(self, index: int, finished: bool) -> CommandOutcome:
        try:
            parts = sr.set_finished(sr.parts_of(self.payload), index, finished)
        except ValueError:
            return CommandOutcome(reason=REASON_NOT_APPLICABLE)
        return self.apply_parts_edit(parts)

    def remove_history_choice(self, position: int) -> CommandOutcome:
        parts = sr.parts_of(self.payload)
        history = [entry for number, entry in enumerate(parts.history) if number != position]
        return self.apply_parts_edit(parts._replace(history=history))

    def latest_trusted(self) -> dict[str, Any] | None:
        history = self.payload["history"]
        latest = history[-1] if history else None
        if (
            latest is None
            or latest not in self.trusted_snapshots
            or latest["source"] != self.payload["source"]
            or latest["direction"] != self.payload["direction"]
        ):
            return None
        return latest

    def document_choice_at(self, finding: Mapping[str, Any]) -> dict[str, Any] | None:
        span = finding["source_span"]
        for choice in self.payload["choices"]:
            recovered = recover_span(choice["source"], choice["source_span"], self.payload["source"])
            if recovered is not None and sr.mention_id(recovered) == sr.mention_id(span):
                return choice
        return None

    def is_session_choice(self, choice: Mapping[str, Any] | None) -> bool:
        return choice is not None and choice in self.session_choices

    def choose_document(
        self,
        finding: Mapping[str, Any],
        candidate: Mapping[str, Any] | None,
        *,
        view_state: dict[str, Any] | None = None,
    ) -> CommandOutcome:
        latest = self.latest_trusted()
        if latest is None or latest["report"]["truncated"]:
            return CommandOutcome(reason=REASON_NOT_APPLICABLE)
        span = recover_span(latest["source"], finding["source_span"], self.payload["source"])
        if span is None or (
            candidate is not None
            and not any(c["candidate_id"] == candidate["candidate_id"] for c in finding["candidates"])
        ):
            return CommandOutcome(reason=REASON_NOT_APPLICABLE)
        report = latest["report"]
        made = {
            "source": self.payload["source"],
            "direction": self.payload["direction"],
            "source_span": dict(span),
            "scope": mdr.scope_of(self.payload["alignments"], span),
            "choice": sr.OFFICIAL_PAIR if candidate is not None else sr.NOT_A_TERM,
            "candidate": None
            if candidate is None
            else {key: candidate[key] for key in ("candidate_id", "zh", "en", "category")},
            "basis": mdr.basis_of(report),
        }
        value = self.draft_snapshot()
        existing = self.document_choice_at({"source_span": span})
        choices = [c for c in value["choices"] if c != existing]
        if existing is None and len(choices) >= MAX_V4_CHOICES:
            return CommandOutcome(reason=REASON_FULL)
        value["choices"] = [*choices, made]
        self.session_choices = [c for c in self.session_choices if c != existing] + [copy.deepcopy(made)]
        return CommandOutcome(True, edit=self.apply_edit(value, view_state=view_state))

    def document_resolutions(self) -> tuple[list[dict[str, Any]], dict[str, str] | None]:
        latest = self.latest_trusted()
        own = [c for c in self.payload["choices"] if self.is_session_choice(c)]
        if latest is None or not own:
            return [], None
        report = latest["report"]
        reconciled = mdr.reconcile_choices(
            own,
            self.payload,
            {**latest, "trusted": True},
            imported=False,
            submits=True,
        )
        resolutions: list[dict[str, Any]] = []
        for choice, item in zip(own, reconciled, strict=True):
            if item["status"] != "applicable":
                continue
            resolution: dict[str, Any] = {"mention_id": sr.mention_id(item["span"]), "choice": choice["choice"]}
            if choice["choice"] == sr.OFFICIAL_PAIR:
                resolution["candidate_id"] = choice["candidate"]["candidate_id"]
            resolutions.append(resolution)
        if not resolutions or "matcher_revision" not in report or "revision" not in report["dictionary"]:
            return [], None
        return resolutions, {
            "source_revision": report["source_revision"],
            "rule_version": report["rule_version"],
            "dictionary_revision": report["dictionary"]["revision"],
            "matcher_revision": report["matcher_revision"],
        }

    def remove_choice(self, index: int) -> CommandOutcome:
        value = self.draft_snapshot()
        value["choices"].pop(index)
        return CommandOutcome(True, edit=self.apply_edit(value))

    def resolve_conflicting_choices_for_save(self) -> CommandOutcome:
        cleaned, dropped = sanitize_duplicate_choices(self.payload)
        if dropped <= 0:
            return CommandOutcome(reason=REASON_NOT_APPLICABLE)
        return CommandOutcome(True, edit=self.apply_edit(draft_of(cleaned)))
