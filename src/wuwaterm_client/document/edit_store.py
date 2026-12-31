"""Document edits, history and decisions. The native session owns text and review geometry."""
from __future__ import annotations

import copy
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .. import markdown_report as mdr
from .. import segment_records as sr
from .. import semantic
from .. import semantic_session as sessions
from ..document_edits import (
    Checkpoint,
    HISTORY_LIMIT,
    REASON_FAILED,
    REASON_FULL,
    REASON_NOT_APPLICABLE,
    REVIEW_KEYS,
    TYPING_COALESCE_MS,
    CommandOutcome,
    EditHistory,
    EditOutcome,
    HistoryEntry,
    HistoryOutcome,
    compute_minimal_splice,
    copy_payload,
    draft_of,
    merge_draft,
    narrow_splice,
    restore_draft_into,
)
from ..manuscript import (
    MAX_V4_CHOICES,
    WORKFILE_FORMAT_V8,
    WorkfileError,
    empty_workfile,
    language_direction_of,
    recover_span,
)
from ..segmentation import (
    STATUS_NEEDS_MANUAL_SPLIT,
    STATUS_READY,
    STATUS_UNPAIRED_TARGET,
    STATUS_UNTRANSLATED,
    Region,
    SegmentPair,
)
from .ownership import Document, realign
from .ownership import edit as edit_ownership
from .state import decode


@dataclass(frozen=True)
class MemoryPair(SegmentPair):
    revision: object
    record: dict


def _draft(value: dict[str, Any]) -> dict[str, Any]:
    """Give new and historical drafts the same empty fields as undo snapshots."""
    return {"semantic_decisions": [], "semantic_texts": [], "semantic_history": [],
            "entity_profiles": [], "segments": [], "segment_choice_history": [],
            "progress": {"current": None, "completed": []}, "format_envelope": None, "review_features": [],
            **copy_payload(value), "format": WORKFILE_FORMAT_V8}


def ownership_of(value: Mapping[str, Any], *, key=None) -> Document:
    """Read a legacy file. Only explicit links can carry an approval."""
    records = value.get("segments") or ()
    finished = [(records[i]["target_start"], records[i]["target_end"])
                for i in (value.get("progress") or {}).get("completed", ())
                if i < len(records) and sr.content_current(records[i], value)]
    return Document.open(value["source"], value["target"], key=key, alignments=value.get("alignments"),
                         confirmed=finished).restore(value.get("paragraph_protection"))


def _splices(side: str, before: str, after: str, edits: list[tuple[Any, ...]] | None):
    """Exact Qt replacements in reverse order, checked against final text."""
    right, tail = len(before), len(after)
    rows = []
    for field, a, b, n, *_ in edits or ():
        if field != side:
            continue
        end = tail - (right - b)
        if not (0 <= a <= b <= right and 0 <= n <= end and before[b:right] == after[end:tail]):
            break
        rows.append((a, b, after[end - n:end]))
        right, tail = a, end - n
    else:
        if rows and right == tail and before[:right] == after[:tail]:
            return rows
    change = compute_minimal_splice(before, after)
    if not change:
        return []
    a, b, n = change
    return [(a, b, after[a:a + n])]


def _compose(span: tuple[int, int, int] | None, start: int, old_end: int, new_length: int) -> tuple[int, int, int]:
    """One splice over a composition's base text covering ``span`` and this edit.

    ``span`` is ``(start, base_end, length)``: base[start:base_end] currently
    reads as ``length`` characters from ``start``.
    """
    if span is None:
        return start, old_end, new_length
    first, base_end, length = span
    low, high = min(first, start), max(first + length, old_end)
    return low, high - length + base_end - first, high - low + new_length - (old_end - start)


class DocumentEditStore:
    """Transactional editing, undo/redo history, and choice mutations for a manuscript."""

    def __init__(
        self,
        session: sessions.Session,
        *,
        editor_state_provider: Callable[[], dict[str, Any]],
        on_direction_changed: Callable[[], bool],
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._session = session
        self._editor_state_provider = editor_state_provider
        self._on_direction_changed = on_direction_changed
        self.clock: Callable[[], float] = clock or (lambda: time.monotonic() * 1000.0)

        self._projection_due = False
        self._payload = _draft(empty_workfile())
        self._review: sr.Windows | None = None
        self._memory: tuple[object, list[dict]] | None = None
        self.ownership: Document = ownership_of(self._payload)
        self.on_changed: Callable[[dict | None], None] | None = None
        self.mark_saved()
        self.history = EditHistory()
        self._stream_start = None
        self.document_revision = 0
        self._typing: tuple[str, float, int, int] | None = None
        # Side, initial document and net splice for one composition.
        self._composition: tuple[str, Document, tuple[int, int, int]] | None = None
        self.decision_cache: sessions.DecisionIndex | None = None
        self._basis = None
        self._screening = None
        self.session_choices: list[dict[str, Any]] = []
        self.trusted_snapshots: list[dict[str, Any]] = []
        self._service_start = 0

    # -- payload & ownership ------------------------------------------------

    @property
    def payload(self) -> dict[str, Any]:
        self._project_records()
        return self._payload

    def _project_records(self):
        if self._projection_due:
            self._payload["segments"] = self.current_pairs().project(self._payload["segments"])
            self._projection_due = False

    def open_document(self, value: dict[str, Any], read: Document | None = None) -> bool:
        """Open files and drafts alike. Report unreadable links without losing either text."""
        payload = dict(value)
        saved = "translation_state" in payload
        state = payload.pop("translation_state", None)
        if saved:
            read = decode(state, value["source"], value["target"], value.get("paragraph_protection"))
        if read and (read.source, read.target) != (value["source"], value["target"]):
            read = None
        self.ownership = read or ownership_of(payload)
        # Legacy projections stop at the file boundary. Do not copy their
        # offsets into the live draft, history, or the dirty baseline.
        payload["alignments"] = None
        payload.pop("paragraph_protection", None)
        self._projection_due = False
        self._payload = _draft(payload)
        self.clear_history()
        self.saved_payload = None
        self._opened_parts = None
        self.trusted_snapshots.clear()
        self._service_start = 0
        self._memory = self._review = None
        self._basis = None
        self._screening = None
        if self._payload["segments"]:
            self.records(None, reopening=True)
        self.changed()
        return saved and read is None

    def unchanged_parts(self, cursor: int | None) -> sr.Parts | None:
        if self._opened_parts and cursor == self._opened_cursor and not self.dirty:
            return self._opened_parts
        return None

    def mark_saved(self, original: sr.Parts | None = None, cursor: int | None = None) -> None:
        # The current review partition can invalidate an imported result.
        # Keep the immutable file records for an unedited save only.
        self._opened_parts = original if original and original != sr.parts_of(self.payload) else None
        self._opened_cursor = cursor
        self.saved_payload = copy_payload(self.payload)
        self._saved_revision = self.ownership.revision
        self.changed(revise=False)

    def changed(self, review: dict | None = None, *, revise: bool = True) -> None:
        """Notify only after text, ownership and review evidence agree."""
        if revise:
            self.document_revision += 1
        if self.on_changed:
            self.on_changed(review)

    @property
    def dirty(self) -> bool:
        return self.ownership.revision is not self._saved_revision or self.payload != self.saved_payload

    def replace_side(self, side: str, text: str) -> EditOutcome:
        """File and clipboard replacements use the same transaction as typing, never join it."""
        if text == self.payload[side]:
            return EditOutcome()
        self._typing = None
        outcome = self.edit_text(side, text, edit=(0, len(self.payload[side]), len(text)), pasted=True)
        self._typing = None
        return outcome

    def record_alignment(self, shown: Document, action="align", source=None, target=None):
        """Commit the decision against the exact snapshot the author inspected."""
        if shown is not self.ownership:
            return None
        self.prepare_step()
        ranges = [(r.source_core, r.target_core) for r in self._session.results if not r.invalid]
        before = set(shown.native.review_keys_for_ranges(ranges)) - {None} if ranges else set()
        try:
            if action == "confirm":
                snapshot = shown.change("confirm_order")
            elif source:
                pairs = [{"source": dict(start=source[0], end=source[1]),
                          "target": dict(start=target[0], end=target[1]) if target and action in ("align", "order") else None}]
                snapshot = realign(shown, pairs, action=action)
            else:
                return None
        except ValueError:
            return None
        outcome = self.apply_edit(None, landing=snapshot)
        if self._session.results:
            pairs = self.current_pairs()
            keys = pairs.keys()
            retained = {result for p, result in self._session.live_results(pairs, shown.source, shown.target)
                        if keys.get(p.index) in before}
            for result in self._session.results:
                if result not in retained:
                    result.invalidate()
        return outcome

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

    def put_parts(self, parts: sr.Parts) -> None:
        """Hold ``parts`` in the payload, in place; not an undo step of its own."""
        self.payload.update(sr.with_parts(self.payload, parts))

    def long_now(self) -> bool:
        return self.ownership.info["segmented"]

    def context_for(self, pair: SegmentPair):
        if not pair.index:
            return None
        prev = self.current_pairs()[pair.index - 1]
        if prev.status != STATUS_READY:
            return None
        return semantic.context_before(
            self.ownership.source[prev.source.core_start:prev.source.core_end],
            self.ownership.target[prev.target.core_start:prev.target.core_end],
        )

    def cached_pairs(self):
        if self._review is not None and self._review.doc.revision is self.ownership.revision:
            return self._review
        return None

    def current_pairs(self) -> sr.Windows:
        if self.cached_pairs() is None:
            self._review = sr.Windows(self.ownership)
        if self._screening is not None:
            positions = self._review.positions()
            self._session.remap({i: positions[k] for i, k in self._screening.items() if k in positions})
            self._screening = None
        return self._review

    @property
    def pairs_version(self) -> str:
        return self.current_pairs().version

    def review_rows(self):
        doc = self.ownership
        if doc.info["segmented"] or not self.current_pairs().explicit:
            return None
        return sr.request_rows([[a, b, x, y] for _, (a, b), (x, y), _ in doc.query("review_links")],
                               doc.source, doc.target)

    def dispatch_keys(self):
        return self.ownership.info["id"], self.ownership.revision, self.payload["direction"], self.current_pairs().keys()

    def locations(self, sent):
        document, identity, direction, keys = sent
        if document != self.ownership.info["id"] or direction != self.payload["direction"]:
            return {}
        if identity is self.ownership.revision:
            return {i: i for i in keys}
        current = self.current_pairs().positions()
        return {i: current[k] for i, k in keys.items() if k is not None and k in current}

    def review_payload(self) -> dict:
        return {**self.payload, "alignments": self.review_rows(), "review_windows": self.current_pairs()}

    def records(self, term_basis, *, reopening=False):
        long = self.long_now()
        if not long and not self.payload["segments"]:
            return None
        self._basis = term_basis
        if reopening or not long or not self.payload["segments"]:
            self.put_parts(sr.rebuild(self.payload, self.current_pairs() if long else [], term_basis,
                                      check_limits=False, version=self.pairs_version, reopening=reopening))
        return self.payload["segments"] if long else None

    def restore_progress(self, term_basis: dict[str, Any] | None) -> int | None:
        parts = sr.parts_of(self.payload)
        if not parts.segments:
            return None
        self.records(term_basis)
        current = sr.parts_of(self.payload).progress["current"]
        # A reading position alone is not a session of checks. Discard
        # only empty placeholders, after mapping the sparse file position.
        if not parts.history and not parts.progress["completed"] and all(
            r["status"] == "pending" and not r["choices"] and not r.get("features") for r in parts.segments
        ):
            self.put_parts(sr.without_records(self.payload))
        return current

    def reset_session_tracking(self) -> None:
        self._basis = self._screening = None
        self.session_choices = []
        # Older reports still came from this session (for export), but a different
        # service must never use their choices or evidence as current.
        self._service_start = len(self.trusted_snapshots)

    # -- text edits & undo/redo transactions --------------------------------

    def _checkpoint(self) -> HistoryEntry:
        fields = self.draft_snapshot()
        del fields["source"], fields["target"]
        return HistoryEntry(
            fields, self._session.snapshot(),
            self._editor_state_provider(),
            Checkpoint(self.ownership),
        )

    def prepare_step(self, *, joining=False, stream=False):
        """Grouped landings can displace a native step before its UI entry expires."""
        doc = self.ownership
        self._project_records()
        self._preserve_expiring(joining)
        if stream and not joining:
            self._stream_start = Checkpoint(doc)
            self._stream_start.preserve(doc)

    def _preserve_expiring(self, joining):
        doc = self.ownership
        if doc.depth < HISTORY_LIMIT:
            return
        undo = self.history.undo
        # A new UI command also discards the oldest entry at capacity.
        keep = undo[1:] if not joining and len(undo) == HISTORY_LIMIT else undo
        for entry in keep:
            point = entry.point
            if point.session is doc.session and doc.depth - point.depth >= HISTORY_LIMIT:
                point.preserve(doc)

    def memory_units(self) -> list[dict]:
        """The complete unit table is needed only for batch operations."""
        if self._memory is None or self._memory[0] is not self.ownership.revision:
            self._memory = self.ownership.revision, self.ownership.query("memory")
        return self._memory[1]

    def replaceable_target(self, pair: SegmentPair) -> tuple[int, int] | tuple[()] | None:
        if not isinstance(pair, MemoryPair) or pair.revision is not self.ownership.revision:
            return None
        if pair.record["trusted"]:
            return tuple(pair.record["target"])
        return () if pair.record["fillable"] else None

    def active_memory_context(self, side: str | None, offset: int):
        """Resolve the selected occurrence and its two neighbours in the document."""
        doc = self.ownership
        focus = doc.native.focus(side, offset)
        if not focus:
            return None
        if "loose" in focus:
            a, b = focus["loose"]
            return SegmentPair(-1, STATUS_UNPAIRED_TARGET, False, Region(0, 0, 0, 0), Region(a, b, a, b)), None, None
        row, at = focus["row"], focus["anchor"]
        a, b = row["source"]
        x, y = row["target"] or (at, at)
        status = STATUS_READY if row["trusted"] else STATUS_UNTRANSLATED if row["fillable"] else STATUS_NEEDS_MANUAL_SPLIT
        pair = MemoryPair(focus["index"], status, False, Region(a, b, a, b), Region(x, y, x, y), doc.revision, row)

        def neighbour(span):
            return doc.source[slice(*span)] if span else None

        return pair, neighbour(focus["prev"]), neighbour(focus["next"])

    def confirm(self, pair: SegmentPair, direction: str) -> bool:
        """Approve the selected occurrence, never a neighbour with the same wording."""
        if not self.replaceable_target(pair):
            return False
        row = pair.record
        if row["confirmed"] == language_direction_of(direction):
            return False
        return self.protect(row["id"], direction)

    def protect(self, identity: str, direction: str) -> bool:
        """A local approval does not by itself write an entry into translation memory."""
        self.prepare_step()
        checkpoint = self._checkpoint()
        updated = self.ownership.change("approve", ids=[identity], direction=language_direction_of(direction))
        self.history.record(checkpoint)
        if self.cached_pairs() is not None:
            self._review.doc = updated
        self._memory = None
        self.ownership, self._typing, self._composition = updated, None, None
        # Protection changes dirty state, not the text revision of a pending retry.
        self.changed(revise=False)
        return True

    def apply_edit(
        self,
        value: dict[str, Any] | sr.Parts | None,
        *,
        edits: list[tuple[Any, ...]] | None = None,
        exempt: sessions.LiveIssue | None = None,
        landing: Document | None = None,
        join: int | None = None,
    ) -> EditOutcome:
        # Commands describe the change, never a second copy of the workfile.
        # An in-flight translation needs one undo checkpoint for the whole run.
        if landing is None:
            self.prepare_step()
        before = self.payload
        if isinstance(value, sr.Parts):
            merged = sr.with_parts(before, value)
        else:
            merged = before if value is None else merge_draft(before, value)
        if landing is not None and (landing.source, landing.target) != (merged["source"], merged["target"]):
            return EditOutcome()
        same_text = merged == before
        if same_text and (landing is None or landing is self.ownership):
            return EditOutcome()
        self._typing = None
        self._composition = None
        # Consecutive checked segments form one undo step until a person edits.
        if join is None or join != self.history.top_serial():
            checkpoint = self._checkpoint()
            start = self._stream_start
            if start and start.revision is self.ownership.revision:
                checkpoint.point.backup = start.backup
            self._stream_start = None
            if landing is not None and landing.session is not self.ownership.session:
                checkpoint.point.preserve(self.ownership)
            self.history.record(checkpoint)
        if same_text and landing is not None:
            self._advance(landing, {}, exempt)
            self.changed()
            return EditOutcome(committed=True, review_inputs_changed=True)
        # Check editor ranges once, before committing. A native landing already
        # contains its edits. Never replay those on a second document.
        batches = {}
        rows = []
        for side in ("source", "target"):
            if landing is not None:
                changes = [(a, b, n) for field, a, b, n in reversed(edits or ()) if field == side]
                if not changes and before[side] == merged[side]:
                    continue
            elif before[side] == merged[side]:
                continue
            else:
                replacements = _splices(side, before[side], merged[side], edits)
                rows.extend(dict(side=side, start=a, end=b, text=text) for a, b, text in replacements)
                changes = [(a, b, len(text)) for a, b, text in reversed(replacements)]
            batches[side] = changes or [(0, len(before[side]), len(merged[side]))]

        updated = landing or edit_ownership(self.ownership, rows, texts=(merged["source"], merged["target"]))
        self._payload = merged
        cleared = False
        if before["direction"] != merged["direction"]:
            cleared = bool(self._on_direction_changed())
            self.ownership = updated
            if merged["segments"]:
                self.put_parts(sr.rebuild(merged, self.current_pairs(), self._basis, check_limits=False,
                                          version=self.pairs_version, reopening=False, batches=batches))
        elif updated is not self.ownership:
            self._advance(updated, batches, exempt)
        changed = landing is not None or any(before[key] != merged[key] for key in REVIEW_KEYS)
        self.changed(updated.step.get("review") if batches and not cleared and landing is None else None)
        return EditOutcome(True, cleared, changed, batches if edits else None)

    def _advance(self, updated, batches, exempt):
        old, self._review = self._review, None
        self.ownership = updated
        review = updated.step.get("review")
        structural = not review or review["window_structural_change"]
        if self.payload["segments"]:
            windows = self._review = sr.Windows(updated, old)
            parts = sr.parts_of(self.payload)
            if structural or not self.long_now() or len(parts.segments) != review["window_count"]:
                parts = sr.rebuild(self.payload, windows if self.long_now() else [], self._basis,
                                   check_limits=False, version=windows.version, reopening=False, batches=batches)
            else:
                parts = sr.update_windows(parts, windows, review, batches)
            self.put_parts(parts)
            self._projection_due = not structural and bool(parts.segments) and any(
                a + n != b for changes in batches.values() for a, b, n in changes)
        if self._session.targets or self._session.failures or self._screening:
            if self._screening is None:
                self._screening = old.identities if old else {}
            if structural:
                # Two successive pane edits can temporarily leave no sendable
                # windows. Resolve the dispatch keys when the table is read.
                self._review = None
            else:
                keep = {i: key for i, key in self._screening.items() if i not in review["changed_windows"]}
                self._screening = None
                self.current_pairs().identities = keep
                self._session.remap({i: i for i in keep})
        self._session.update(review, batches, exempt)
        if updated.request is not None and updated.step.get("splices"):
            # A landing may be followed immediately by another one in this group.
            self._preserve_expiring(joining=True)

    def edit_text(
        self,
        side: str,
        text: str,
        *,
        edit: tuple[int, int, int] | None = None,
        composing: bool = False,
        transfer: str | None = None,
        pasted: bool = False,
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
        # Ignore repeated notifications, but an actual paste over a selected
        # occurrence revokes outstanding requests even when the text is equal.
        if open_ is None and text == current and not (
            pasted and edit and 0 <= edit[0] < edit[1] <= len(text) and edit[1] - edit[0] == edit[2]
        ):
            return EditOutcome()
        held = self.ownership
        splice = edit
        if edit is not None and not (pasted or transfer):
            splice = narrow_splice(current, text, *edit)
        if splice is None:
            splice = compute_minimal_splice(current, text) or (0, 0, 0)
        start, old_end, new_length = splice
        texts = (text, self.payload["target"]) if side == "source" else (self.payload["source"], text)
        delta = max(old_end - start, new_length)
        line_break = "\n" in current[start:old_end] or "\n" in text[start:start + new_length]
        now = self.clock()
        typing = self._typing
        can_join = (
            open_ is None
            and not composing
            and not line_break
            and typing is not None
            and not (transfer or pasted)
            and typing[0] == side
            and typing[3] in (start, old_end)
            and now - typing[1] <= TYPING_COALESCE_MS
            and delta <= 1
            and self.history.top_serial() == typing[2]
        )
        if open_ is None:
            self.prepare_step(joining=can_join)
        if open_ is None and not can_join:
            serial = self.history.record(self._checkpoint())
        else:
            serial = typing[2] if typing is not None else 0
            self.history.drop_redo()
        self._typing = (
            (side, now, serial, start + new_length)
            if not (transfer or pasted) and not composing and open_ is None and not line_break and delta <= 1
            else None
        )
        if open_ is not None or composing:
            # A whole composition is one replacement of its net change.
            _, owned, span = open_ if open_ is not None else (side, held, None)
            if open_ is not None:
                owned.session.undo_to(owned.step_id)
                original = self.history.undo[-1]
                restore_draft_into(self.payload, original.value)
                self._session.restore(original.session)
                self.ownership = owned
                self._review = None
            span = _compose(span, *(edit if edit is not None else (start, old_end, new_length)))
            final = narrow_splice(getattr(owned, side), text, *span)
            if final is None:
                landing = owned
            else:
                first, base_end, length = final
                landing = edit_ownership(owned, side, first, base_end, text[first:first + length],
                                         texts=texts)
            self._composition = (side, owned, span) if composing else None
        else:
            # With a real selection the range, not the longest common prefix,
            # identifies a cut. Unlocated edits cannot choose among duplicates.
            a, b, n = splice
            if transfer or pasted or (edit is None and not can_join and delta > 1):
                update = dict(side=side, start=a, end=b, text=text[a:a + n],
                              transfer=transfer, pasted=pasted, inferred=edit is None)
                landing = edit_ownership(held, [update], texts=texts)
            else:
                landing = edit_ownership(held, side, a, b, text[a:a + n], texts=texts, coalesce=can_join)
        # Native edit and editor text are already authoritative. Only the
        # start of an undo group needs a draft. Restoring every other field
        # here also threw away the decision index on every keystroke.
        self.payload[side] = text
        if landing is not self.ownership:
            self._advance(landing, {side: [final if open_ is not None else splice]}, exempt)
        self.changed(landing.step.get("review") if landing is not held and open_ is None else None)
        return EditOutcome(committed=True, review_inputs_changed=True)

    def end_composition(self) -> None:
        """The input method closed; what comes next is a new step."""
        if self._composition is not None:
            self._composition = None
            self._typing = None

    def set_direction(self, direction: str) -> EditOutcome:
        return self.apply_edit({"direction": direction})

    def apply_parts_edit(self, parts: sr.Parts) -> CommandOutcome:
        return CommandOutcome(True, edit=self.apply_edit(parts))

    def can_undo(self) -> bool:
        return self.history.can_undo()

    def can_redo(self) -> bool:
        return self.history.can_redo()

    def clear_history(self) -> None:
        self.history.clear()
        self._stream_start = None
        self._typing = None
        self._composition = None

    def step_history(self, *, undo: bool) -> HistoryOutcome | None:
        current = self._checkpoint()
        before = current.value
        entry = self.history.step(undo=undo, current=current)
        if entry is None:
            return None
        self._typing = None
        self._composition = None
        previous = self.ownership
        switched = before["direction"] != entry.value["direction"]
        latest = {}
        if not switched and any(r["status"] == "done" for r in before["segments"]):
            latest = {key: before["segments"][i] for i, key in self.current_pairs().keys().items()
                      if key is not None and i < len(before["segments"]) and before["segments"][i]["status"] == "done"}
        self.ownership, splices = entry.point.restore(previous, current.point)
        restore_draft_into(self.payload, entry.value)
        self.payload.update(source=self.ownership.source, target=self.ownership.target)
        if latest and self.long_now():
            records = self.records(self._basis).copy()
            for i, key in self.current_pairs().keys().items():
                row, result = records[i], latest.get(key)
                if row["status"] == "pending" and result and all(
                        row[k] == result[k] for k in ("source_hash", "target_hash", "choices")):
                    records[i] = {**result, **{k: row[k] for k in (
                        "index", "source_start", "source_end", "target_start", "target_end")}}
            self.payload["segments"] = records
        self._session.restore(entry.session)
        self._screening = None
        cleared = switched and bool(self._on_direction_changed())
        changed = previous.revision is not self.ownership.revision or switched or before["choices"] != entry.value["choices"]
        self.changed()
        return HistoryOutcome(entry, EditOutcome(True, cleared, changed, splices=splices))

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
            or not any(self.trusted_snapshots[i] == latest
                       for i in range(len(self.trusted_snapshots) - 1, self._service_start - 1, -1))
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
            "scope": mdr.scope_of(self.review_rows(), span),
            "choice": sr.OFFICIAL_PAIR if candidate is not None else sr.NOT_A_TERM,
            "candidate": None
            if candidate is None
            else {key: candidate[key] for key in ("candidate_id", "zh", "en", "category")},
            "basis": mdr.basis_of(report),
        }
        existing = self.document_choice_at({"source_span": span})
        choices = [c for c in self.payload["choices"] if c != existing]
        if existing is None and len(choices) >= MAX_V4_CHOICES:
            return CommandOutcome(reason=REASON_FULL)
        choices.append(made)
        self.session_choices = [c for c in self.session_choices if c != existing] + [copy.deepcopy(made)]
        return CommandOutcome(True, edit=self.apply_edit({"choices": choices}))

    def document_resolutions(self) -> tuple[list[dict[str, Any]], dict[str, str] | None]:
        latest = self.latest_trusted()
        own = [c for c in self.payload["choices"] if self.is_session_choice(c)]
        if latest is None or not own:
            return [], None
        report = latest["report"]
        reconciled = mdr.reconcile_choices(
            own,
            self.review_payload(),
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
        choices = list(self.payload["choices"])
        choices.pop(index)
        return CommandOutcome(True, edit=self.apply_edit({"choices": choices}))
