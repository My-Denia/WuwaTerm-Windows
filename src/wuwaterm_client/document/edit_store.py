"""Document edits, history and decisions. The native session owns text and review geometry."""
from __future__ import annotations

import copy
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from .. import markdown_report as mdr
from .. import segment_records as sr
from .. import semantic
from .. import semantic_session as sessions
from ..document_edits import (
    PART_KEYS,
    REASON_FAILED,
    REASON_FULL,
    REASON_NOT_APPLICABLE,
    REVIEW_KEYS,
    TYPING_COALESCE_MS,
    Checkpoint,
    CommandOutcome,
    EditOutcome,
    HistoryOutcome,
    _clone,
    compute_minimal_splice,
    copy_payload,
    draft_of,
    merge_draft,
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


_TEXT_KEYS = frozenset(("source", "target"))


def _meta_snapshot(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Deep-copy only non-text metadata so save baselines never pin full texts."""
    return {k: v if k in PART_KEYS else _clone(v) for k, v in payload.items() if k not in _TEXT_KEYS}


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
                         confirmed=finished, format_envelope=value.get("format_envelope")).restore(
                             value.get("paragraph_protection"))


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

        self._payload = _draft(empty_workfile())
        self._stale_sides: set[str] = set()
        self._review: sr.Windows | None = None
        self._memory: tuple[object, list[dict]] | None = None
        self.ownership: Document = ownership_of(self._payload)
        self.on_changed: Callable[[dict | None], None] | None = None
        self._group = None
        self._typing: tuple[str, float, int] | None = None
        self._saved_journal: object | None = None
        self.mark_saved()
        self._checkpoints: dict[tuple[object, int], Checkpoint] = {}
        self._can_undo = self._can_redo = False
        self.document_revision = 0
        self.source_revision = 0
        self._review_results_version = 0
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
        if self._stale_sides:
            for side in tuple(self._stale_sides):
                self._payload[side] = getattr(self.ownership, side)
            self._stale_sides.clear()
        return self._payload

    @payload.setter
    def payload(self, value: dict[str, Any]) -> None:
        self._payload = value
        self._stale_sides.clear()

    def has_text(self, side: str) -> bool:
        return self.ownership.text_len(side) > 0

    def has_non_blank(self, side: str) -> bool:
        return self.ownership.has_non_blank(side)

    def meta(self, key: str, default: Any = None) -> Any:
        """Read a non-text payload field without materializing lazy text sides."""
        return self._payload.get(key, default)

    def release_cached_text(self) -> None:
        """Drop Python full-text mirrors once Qt and Rust hold the document."""
        for side in _TEXT_KEYS:
            object.__setattr__(self.ownership, f"_{side}", None)
            self._payload[side] = None
            self._stale_sides.add(side)

    def clear_saved(self) -> None:
        self.ownership.clear_saved()
        self._saved_journal = None
        self.saved_baseline: tuple[int, dict[str, Any]] | None = None

    def open_document(self, value: dict[str, Any], read: Document | None = None) -> bool:
        """Open files and drafts alike. Report unreadable links without losing either text."""
        payload = dict(value)
        saved = "translation_state" in payload
        state = payload.pop("translation_state", None)
        if saved:
            read = decode(state, value["source"], value["target"], value.get("paragraph_protection"),
                          format_envelope=value.get("format_envelope"))
        if read and (read.source, read.target) != (value["source"], value["target"]):
            read = None
        self.ownership = read or ownership_of(payload)
        # Legacy projections stop at the file boundary. Do not copy their
        # offsets into the live draft, history, or the dirty baseline.
        payload["alignments"] = None
        payload.pop("paragraph_protection", None)
        self.payload = _draft(payload)
        self.source_revision += 1
        self.clear_history()
        self.clear_saved()
        self._opened_parts = None
        self.trusted_snapshots.clear()
        self._service_start = 0
        self._review_results_version = 0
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
        self.end_group()
        self._opened_parts = original if original and original != sr.parts_of(self._payload) else None
        self._opened_cursor = cursor
        ownership = self.ownership
        ownership.mark_saved()
        self._saved_journal = ownership.journal
        self.saved_baseline = (ownership.state_rev, _meta_snapshot(self._payload))
        self.changed(revise=False)

    def changed(self, review: dict | None = None, *, revise: bool = True) -> None:
        """Notify only after text, ownership and review evidence agree."""
        if revise:
            self.document_revision += 1
        if self.on_changed:
            self.on_changed(review)

    @property
    def dirty(self) -> bool:
        saved = self.saved_baseline
        if saved is None or self.ownership.journal is not self._saved_journal or self.ownership.is_dirty():
            return True
        saved_meta = saved[1]
        payload = self._payload
        return (
            sum(1 for k in payload if k not in _TEXT_KEYS) != len(saved_meta)
            or any(payload.get(k) is not v and payload.get(k) != v for k, v in saved_meta.items())
        )

    def replace_side(self, side: str, text: str) -> EditOutcome:
        """File and clipboard replacements use the same transaction as typing, never join it."""
        current_len = self.ownership.text_len(side)
        if current_len == len(text) and text == self.payload[side]:
            return EditOutcome()
        return self.edit_text(side, text, edit=(0, current_len, len(text)), pasted=True)

    def record_alignment(self, shown: Document, action="align", source=None, target=None):
        """Commit the decision against the exact snapshot the author inspected."""
        if shown is not self.ownership:
            return None
        self.end_group()
        _ = self.payload
        ranges = [(r.source_core, r.target_core) for r in self._session.results if not r.invalid]
        before = set(shown.native.review_keys_for_ranges(ranges)) - {None} if ranges else set()
        try:
            if action == "confirm":
                snapshot = shown.change("confirm_order")
            elif source:
                pairs = [{"source": {"start": source[0], "end": source[1]},
                          "target": {"start": target[0], "end": target[1]} if target and action in ("align", "order") else None}]
                snapshot = realign(shown, pairs, action=action)
            else:
                return None
        except ValueError:
            return None
        outcome = self.apply_edit(None, landing=snapshot)
        if self._session.results:
            pairs = self.current_pairs()
            keys = pairs.keys()
            retained = {result for p, result in self._session.live_results(pairs, self.ownership.source, self.ownership.target)
                        if keys.get(p.index) in before}
            for result in self._session.results:
                if result not in retained:
                    result.invalidate()
        return outcome

    # -- snapshots & normalization ------------------------------------------

    def decisions(self) -> list[dict[str, Any]]:
        return self._payload.get("semantic_decisions", [])

    def decision_index(self) -> sessions.DecisionIndex:
        decisions = self.decisions()
        if self.decision_cache is None or self.decision_cache.decisions is not decisions:
            self.decision_cache = sessions.DecisionIndex(decisions)
        return self.decision_cache

    def draft_snapshot(self) -> dict[str, Any]:
        return draft_of(self.payload)

    def _set_parts(self, parts: sr.Parts) -> None:
        """Hold ``parts`` in the payload without marking new review responses."""
        self._payload.update(sr.with_parts(self._payload, parts))

    def put_parts(self, parts: sr.Parts) -> None:
        """Hold ``parts`` in the payload, in place; not an undo step of its own."""
        self._set_parts(parts)
        self._review_results_version += 1

    def long_now(self) -> bool:
        return self.ownership.info["segmented"]

    def context_for(self, pair: SegmentPair):
        if not pair.index:
            return None
        prev = self.current_pairs()[pair.index - 1]
        if prev.status != STATUS_READY:
            return None
        return semantic.context_before(
            self.ownership.read_slice("source", prev.source.core_start, prev.source.core_end),
            self.ownership.read_slice("target", prev.target.core_start, prev.target.core_end),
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
        return sr.request_rows([[a, b, x, y] for _, (a, b), (x, y), _ in doc.review_links],
                               doc.source, doc.target)

    def dispatch_keys(self):
        return self.ownership.info["id"], self.ownership.revision, self._payload["direction"], self.current_pairs().keys()

    def locations(self, sent):
        document, identity, direction, keys = sent
        if document != self.ownership.info["id"] or direction != self._payload["direction"]:
            return {}
        if identity is self.ownership.revision:
            return {i: i for i in keys}
        current = self.current_pairs().positions()
        return {i: current[k] for i, k in keys.items() if k is not None and k in current}

    def review_payload(self) -> dict:
        return {**self.payload, "alignments": self.review_rows(), "review_windows": self.current_pairs()}

    def records(self, term_basis, *, reopening=False):
        long = self.long_now()
        if not long and not self._payload["segments"]:
            return None
        self._basis = term_basis
        if reopening or not long or not self._payload["segments"]:
            self._set_parts(sr.rebuild(self.payload, self.current_pairs() if long else [], term_basis,
                                       check_limits=False, version=self.pairs_version, reopening=reopening))
        return self._payload["segments"] if long else None

    def restore_progress(self, term_basis: dict[str, Any] | None) -> int | None:
        parts = sr.parts_of(self._payload)
        if not parts.segments:
            return None
        self.records(term_basis)
        current = sr.parts_of(self._payload).progress["current"]
        # A reading position alone is not a session of checks. Discard
        # only empty placeholders, after mapping the sparse file position.
        if not parts.history and not parts.progress["completed"] and all(
            r["status"] == "pending" and not r["choices"] and not r.get("features") for r in parts.segments
        ):
            self._set_parts(sr.without_records(self._payload))
        return current

    def reset_session_tracking(self) -> None:
        self._basis = self._screening = None
        self.session_choices = []
        # Older reports still came from this session (for export), but a different
        # service must never use their choices or evidence as current.
        self._service_start = len(self.trusted_snapshots)

    # -- text edits & undo/redo transactions --------------------------------

    def _checkpoint(self, *, replacement=False) -> Checkpoint:
        fields = draft_of(self._payload, include_text=False)
        return Checkpoint(self.ownership, fields, self._session.snapshot(), self._editor_state_provider(),
                          self._review_results_version, replacement=replacement)

    def _receipt(self, doc, step):
        for name in ("evicted_tx_ids", "truncated_tx_ids"):
            for tx_id in step[name]:
                self._checkpoints.pop((doc.journal, tx_id), None)
        self._can_undo = step["can_undo"]
        self._can_redo = step["can_redo"]
        return doc.journal, step["tx_id"]

    def _record(self, updated, checkpoint=None):
        previous = self.ownership
        replacement = updated.journal is not previous.journal
        # Rust cannot truncate a future living in a different session.
        points = self._checkpoints
        if self._can_redo and (replacement or next(reversed(points))[0] is not previous.journal):
            while points and next(reversed(points)) != previous.transaction:
                points.popitem()
        if replacement:
            # The staged session's own steps are private. Its entry point
            # represents exactly one visible replacement.
            self._can_undo = self._can_redo = False
            key = updated.transaction
        else:
            key = self._receipt(updated, updated.step)
            if key == previous.transaction:
                return
        points[key] = checkpoint or self._checkpoint(replacement=replacement)
        # A replacement and the older session share R8's 50 slots. Within
        # one session the kernel already evicts before we get here.
        if len(points) > 50:
            del points[next(iter(points))]

    def end_group(self, owner=None):
        if owner is None:
            self._typing = None
        if self._group and (owner is None or self._group[1] is owner):
            session, _ = self._group
            self._group = self._typing = None
            session.end_group()

    @contextmanager
    def group(self, doc, owner, *, joining):
        """Keep a typing sequence or stream open only while it owns the journal."""
        joined = joining and self._group is not None and self._group[0] is doc.session and self._group[1] is owner
        if not joined:
            self.end_group()
            if owner is not None:
                doc.native.begin_group()
                self._group = doc.session, owner
        try:
            yield joined
            # An empty group would turn the next request mark into an edit.
            if not joined and owner is not None and doc.session.step_id == doc.step_id:
                self.end_group(owner)
        except BaseException:
            self.end_group(owner)
            raise

    def fork(self):
        # The native fork inherits the journal, including an open group.
        self.end_group()
        return self.ownership.fork()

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
            return doc.read_slice("source", *span) if span else None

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
        self.end_group()
        checkpoint = self._checkpoint()
        updated = self.ownership.change("approve", ids=[identity], direction=language_direction_of(direction))
        self._record(updated, checkpoint)
        if self.cached_pairs() is not None:
            self._review.doc = updated
        self._memory = None
        self.ownership, self._composition = updated, None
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
    ) -> EditOutcome:
        # Commands describe the change, never a second copy of the workfile.
        # An in-flight translation needs one undo checkpoint for the whole run.
        if landing is not None and landing.session is self.ownership.session and self._stale_sides:
            for side in tuple(self._stale_sides):
                cached = getattr(self.ownership, f"_{side}")
                self._payload[side] = cached if cached is not None else getattr(landing, side)
                self._stale_sides.discard(side)
        before = self.payload
        if isinstance(value, sr.Parts):
            merged = sr.with_parts(before, value)
            same_text = all(before.get(k) == merged[k] for k in ("segments", "segment_choice_history", "progress"))
        elif value is None:
            merged = before
            same_text = True
        else:
            same_text = all(before.get(k) == v for k, v in value.items())
            merged = before if same_text else merge_draft(before, value)
        if landing is not None and (landing.source, landing.target) != (merged["source"], merged["target"]):
            return EditOutcome()
        if same_text and (landing is None or landing is self.ownership):
            return EditOutcome()
        if landing is None or (self._group and self._group[0] is not landing.session):
            self.end_group()
        self._typing = None
        self._composition = None
        # Check editor ranges once, before committing. A native landing already
        # contains its edits. Never replay those on a second document.
        batches = {}
        rows = []
        for side in (() if same_text else ("source", "target")):
            if landing is not None:
                changes = [(a, b, n) for field, a, b, n in reversed(edits or ()) if field == side]
                if not changes and before[side] == merged[side]:
                    continue
            elif before[side] == merged[side]:
                continue
            else:
                replacements = _splices(side, before[side], merged[side], edits)
                rows.extend({"side": side, "start": a, "end": b, "text": text} for a, b, text in replacements)
                changes = [(a, b, len(text)) for a, b, text in reversed(replacements)]
            batches[side] = changes or [(0, len(before[side]), len(merged[side]))]

        if landing is None and not rows:
            updated = self.ownership.mark_step()
            if self.cached_pairs() is not None:
                self._review.doc = updated
        else:
            updated = landing or edit_ownership(self.ownership, rows, texts=(merged["source"], merged["target"]))
        self._record(updated)
        self.payload = merged
        cleared = False
        if before["direction"] != merged["direction"]:
            cleared = bool(self._on_direction_changed())
            self.ownership = updated
            if "source" in batches:
                self.source_revision += 1
            if merged["segments"]:
                self._set_parts(sr.rebuild(merged, self.current_pairs(), self._basis, check_limits=False,
                                           version=self.pairs_version, reopening=False, batches=batches))
        elif updated.revision is self.ownership.revision:
            self.ownership = updated
        else:
            self._advance(updated, batches, exempt)
        changed = landing is not None or any(before[key] != merged[key] for key in REVIEW_KEYS)
        self.changed(updated.step.get("review") if batches and not cleared and landing is None else None)
        return EditOutcome(True, cleared, changed, batches if edits else None)

    def _advance(self, updated, batches, exempt):
        old, self._review = self._review, None
        self.ownership = updated
        if "source" in batches:
            self.source_revision += 1
        review = updated.step.get("review")
        # For batches the kernel conservatively reports every window. Remap
        # by occurrence to keep untouched reviews and completed positions.
        structural = not review or review["window_structural_change"] or sum(map(len, batches.values())) > 1
        if self._payload["segments"]:
            windows = self._review = sr.Windows(updated, old)
            parts = sr.parts_of(self._payload)
            if structural or not self.long_now() or len(parts.segments) != review["window_count"]:
                parts = sr.rebuild(self.payload, windows if self.long_now() else [], self._basis,
                                   check_limits=False, version=windows.version, reopening=False, batches=batches)
            else:
                parts = sr.update_windows(parts, windows, review, batches)
            self._set_parts(parts)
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

    def _commit_edit(
        self,
        side: str,
        start: int,
        old_end: int,
        removed: str,
        inserted: str,
        *,
        u16: tuple[int, int] | None = None,
        texts: tuple[str | None, str | None] | None = None,
        transfer: str | None = None,
        pasted: bool = False,
        inferred: bool = False,
        exempt: sessions.LiveIssue | None = None,
    ) -> EditOutcome:
        held = self.ownership
        new_length = len(inserted)
        delta = max(old_end - start, new_length)
        now = self.clock()
        typing = self._typing
        typing_edit = (delta == 1 and not (transfer or pasted)
                       and "\n" not in removed and "\n" not in inserted)
        can_join = (
            typing_edit and typing is not None and typing[0] == side
            and typing[2] in (start, old_end) and now - typing[1] <= TYPING_COALESCE_MS
        )
        # A one-character selection overwrite is not a native keystroke.
        overwrite = typing_edit and old_end > start and new_length == 1
        joining = can_join and self._group == (held.session, self)
        with self.group(held, self if overwrite or joining else None, joining=joining):
            if u16 is not None and not transfer:
                landing = held.edit_utf16(
                    side, u16[0], u16[1], inserted, coalesce=can_join,
                    pasted=pasted, inferred=inferred and delta > 1,
                )
            elif transfer or pasted or (inferred and delta > 1):
                update = {"side": side, "start": start, "end": old_end, "text": inserted,
                          "transfer": transfer, "pasted": pasted, "inferred": inferred}
                landing = edit_ownership(held, [update], texts=texts)
            else:
                landing = edit_ownership(held, side, start, old_end, inserted, texts=texts, coalesce=can_join)
            if landing is not self.ownership:
                self._record(landing)
            self._typing = (side, now, start + new_length) if typing_edit else None
            if texts is None:
                self._payload[side] = None
                self._stale_sides.add(side)
            else:
                self._payload[side] = texts[0] if side == "source" else texts[1]
                self._stale_sides.discard(side)
            if landing is not self.ownership:
                self._advance(landing, {side: [(start, old_end, new_length)]}, exempt)
            self.changed(landing.step.get("review") if landing is not held else None)
            return EditOutcome(committed=True, review_inputs_changed=True)

    @staticmethod
    def _trim_within(before: str, after: str, span: tuple[int, int, int]) -> tuple[int, int, int] | None:
        s, e, n = span
        if (0 <= s <= e <= len(before) and n >= 0 and len(after) - n == len(before) - (e - s)
                and before[:s] == after[:s] and before[e:] == after[s + n:]):
            sub = compute_minimal_splice(before[s:e], after[s:s + n])
            return (s + sub[0], s + sub[1], sub[2]) if sub is not None else None
        return compute_minimal_splice(before, after)

    def edit_utf16(
        self,
        side: str,
        from_u16: int,
        to_u16: int,
        inserted: str,
        *,
        transfer: str | None = None,
        pasted: bool = False,
        exempt: sessions.LiveIssue | None = None,
    ) -> EditOutcome:
        if side not in ("source", "target"):
            return EditOutcome()
        self._composition = None
        held = self.ownership
        start, old_end = held.utf16_to_scalar(side, from_u16), held.utf16_to_scalar(side, to_u16)
        removed = held.read_slice(side, start, old_end) if start < old_end else ""
        if removed == inserted and not (pasted and start < old_end):
            return EditOutcome()
        return self._commit_edit(
            side, start, old_end, removed, inserted,
            u16=(from_u16, to_u16), transfer=transfer, pasted=pasted, exempt=exempt,
        )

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
            return EditOutcome()
        if open_ is None and text == current and not (
            pasted and edit and 0 <= edit[0] < edit[1] <= len(text) and edit[1] - edit[0] == edit[2]
        ):
            return EditOutcome()
        if edit is None:
            splice = compute_minimal_splice(current, text) or (0, 0, 0)
        elif pasted or transfer:
            splice = edit
        else:
            splice = self._trim_within(current, text, edit) or compute_minimal_splice(current, text) or (0, 0, 0)
        start, old_end, new_length = splice
        held = self.ownership
        texts = (text, held._target) if side == "source" else (held._source, text)
        if open_ is None and not composing:
            return self._commit_edit(
                side, start, old_end, current[start:old_end], text[start:start + new_length],
                texts=texts, transfer=transfer, pasted=pasted, inferred=edit is None, exempt=exempt,
            )
        with self.group(held, None, joining=False):
            checkpoint = None
            _, owned, span = open_ if open_ is not None else (side, held, None)
            if owned.step_id != held.step_id:
                checkpoint = self._checkpoints.pop(held.transaction)
                self._receipt(held, held.native.undo())
                self._can_redo = False
                restore_draft_into(self._payload, checkpoint.value)
                self._session.restore(checkpoint.session)
                self.ownership = owned
                self._review = None
            span = _compose(span, *(edit if edit is not None else splice))
            final = self._trim_within(getattr(owned, side), text, span)
            landing = (owned if final is None else
                       edit_ownership(owned, side, final[0], final[1], text[final[0]:final[0] + final[2]], texts=texts))
            self._composition = (side, owned, span) if composing else None
            if landing is not self.ownership:
                self._record(landing, checkpoint)
            self._typing = None
            self._payload[side] = text
            self._stale_sides.discard(side)
            if landing is not self.ownership:
                self._advance(landing, {side: [final if open_ is not None else splice]}, exempt)
            elif side == "source" and owned.step_id != held.step_id:
                self.source_revision += 1
            self.changed(landing.step.get("review") if landing is not held and open_ is None else None)
            return EditOutcome(committed=True, review_inputs_changed=True)

    def end_composition(self) -> None:
        """The next input starts a new step."""
        self._composition = None

    def set_direction(self, direction: str) -> EditOutcome:
        return self.apply_edit({"direction": direction})

    def apply_parts_edit(self, parts: sr.Parts) -> CommandOutcome:
        return CommandOutcome(True, edit=self.apply_edit(parts))

    def can_undo(self) -> bool:
        # Imported protection and staged translations can have private
        # native steps before the first visible transaction.
        point = self._checkpoints.get(self.ownership.transaction)
        return point is not None and (self._can_undo or point.replacement is not None)

    def can_redo(self) -> bool:
        return self._can_redo

    def clear_history(self) -> None:
        self._checkpoints.clear()
        self._can_undo = self._can_redo = False
        self.end_group()
        self._composition = None

    def _next_transaction(self):
        # Review migration needs the destination metadata before Rust moves.
        # Receipts are inserted in commit order, including across replacements.
        keys = iter(self._checkpoints)
        current = self.ownership.transaction
        if current in self._checkpoints:
            for key in keys:
                if key == current:
                    break
        return next(keys, None)

    def step_history(self, *, undo: bool) -> HistoryOutcome | None:
        self.end_group()
        if not (self.can_undo() if undo else self.can_redo()):
            return None
        transaction = self.ownership.transaction if undo else self._next_transaction()
        entry = self._checkpoints[transaction]
        current = self._checkpoint(replacement=entry.replacement is not None)
        before = current.value
        self._composition = None
        previous = self.ownership
        previous_review = self._review
        switched = before["direction"] != entry.value["direction"]
        before_segs = before["segments"]
        entry_segs = entry.value["segments"]
        local_candidates: dict[int, tuple[dict, str]] = {}
        full_migration = False
        if not switched and before_segs and before_segs is not entry_segs:
            b_rows = before_segs.rows if isinstance(before_segs, sr._Records) else before_segs
            e_rows = entry_segs.rows if isinstance(entry_segs, sr._Records) else entry_segs
            if entry.results_version == self._review_results_version and entry_segs and len(b_rows) == len(e_rows):
                changed_slots = [i for i, (b, e) in enumerate(zip(b_rows, e_rows)) if b is not e]
                if len(changed_slots) <= 8:
                    candidates = [
                        (i, before_segs[i])
                        for i in changed_slots
                        if b_rows[i]["status"] == "done"
                        and e_rows[i]["status"] == "pending"
                        and b_rows[i]["source_hash"] == e_rows[i]["source_hash"]
                        and b_rows[i]["target_hash"] == e_rows[i]["target_hash"]
                        and b_rows[i]["choices"] == e_rows[i]["choices"]
                    ]
                    if candidates:
                        ranges = [
                            ((row["source_start"], row["source_end"]), (row["target_start"], row["target_end"]))
                            for _, row in candidates
                        ]
                        keys = previous.native.review_keys_for_ranges(ranges)
                        for (i, row), key in zip(candidates, keys, strict=True):
                            if key is not None:
                                local_candidates[i] = (row, key)
                else:
                    full_migration = any(r["status"] == "done" for r in b_rows) and any(
                        r["status"] == "pending" for r in e_rows
                    )
            else:
                full_migration = any(r["status"] == "done" for r in b_rows)
        latest = {}
        if full_migration:
            latest = {key: before_segs[i] for i, key in self.current_pairs().keys().items()
                      if key is not None and i < len(before_segs) and before_segs[i]["status"] == "done"}
        if entry.replacement is not None:
            self.ownership = entry.replacement
            splices, utf16_splices, review_delta = (), (), None
            self._can_undo = self.ownership.transaction in self._checkpoints
            self._can_redo = undo or self._next_transaction() is not None
        else:
            step = previous.native.undo() if undo else previous.native.redo()
            moved = self._receipt(previous, step)
            assert moved == transaction
            self.ownership = entry.restore(previous, step)
            splices = tuple(step["splices"])
            utf16_splices = tuple(step.get("utf16_splices") or ())
            review_delta = None if switched else step.get("review")
        self._checkpoints[transaction] = current
        if not undo and entry.replacement is None:
            # The next visible command may cross sessions, or the native
            # redo tail may consist solely of a cancelled composition.
            following = self._checkpoints.get(self._next_transaction())
            self._can_redo = following is not None and (self._can_redo or following.replacement is not None)
        if previous_review is not None and review_delta and not review_delta["window_structural_change"]:
            self._review = sr.Windows(self.ownership, previous_review, review=review_delta)
        elif previous.revision is not self.ownership.revision:
            self._review = None
        elif self._review is not None:
            self._review.doc = self.ownership
        restore_draft_into(self._payload, entry.value)
        touched_sides = _TEXT_KEYS if entry.replacement is not None else {side for side, *_ in splices}
        if "source" in touched_sides:
            self.source_revision += 1
        for side in touched_sides:
            self._payload[side] = None
            self._stale_sides.add(side)
        if local_candidates and self.long_now():
            live_records = self.records(self._basis)
            if live_records is not None:
                indices = [i for i in local_candidates if i < len(live_records)]
                if indices:
                    target_rows = [live_records[i] for i in indices]
                    after_keys = self.ownership.native.review_keys_for_ranges([
                        ((row["source_start"], row["source_end"]), (row["target_start"], row["target_end"]))
                        for row in target_rows
                    ])
                    records_copy: list[dict] | None = None
                    for i, row, after_key in zip(indices, target_rows, after_keys, strict=True):
                        result, before_key = local_candidates[i]
                        if (after_key == before_key
                                and row["status"] == "pending"
                                and all(row[k] == result[k] for k in ("source_hash", "target_hash", "choices"))):
                            if records_copy is None:
                                records_copy = list(live_records)
                            records_copy[i] = {**result, **{k: row[k] for k in (
                                "index", "source_start", "source_end", "target_start", "target_end")}}
                    if records_copy is not None:
                        self._payload["segments"] = records_copy
        elif latest and self.long_now():
            records = list(self.records(self._basis))
            migrated = False
            for i, key in self.current_pairs().keys().items():
                row, result = records[i], latest.get(key)
                if row["status"] == "pending" and result and all(
                        row[k] == result[k] for k in ("source_hash", "target_hash", "choices")):
                    records[i] = {**result, **{k: row[k] for k in (
                        "index", "source_start", "source_end", "target_start", "target_end")}}
                    migrated = True
            if migrated:
                self._payload["segments"] = records
        self._session.restore(entry.session)
        self._screening = None
        cleared = switched and bool(self._on_direction_changed())
        changed = previous.revision is not self.ownership.revision or switched or before["choices"] != entry.value["choices"]
        self.changed(review_delta)
        return HistoryOutcome(entry, EditOutcome(True, cleared, changed, splices=splices, utf16_splices=utf16_splices))

    # -- term choices & document choices ------------------------------------

    def reconfirmable(self, index: int, choice: dict[str, Any], term_basis: dict[str, Any] | None) -> bool:
        return sr.choice_reconfirmable(self._payload["segments"][index], choice, term_basis)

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
            parts = sr.set_finished(sr.parts_of(self._payload), index, finished)
        except ValueError:
            return CommandOutcome(reason=REASON_NOT_APPLICABLE)
        return self.apply_parts_edit(parts)

    def remove_history_choice(self, position: int) -> CommandOutcome:
        parts = sr.parts_of(self._payload)
        history = [entry for number, entry in enumerate(parts.history) if number != position]
        return self.apply_parts_edit(parts._replace(history=history))

    def latest_trusted(self) -> dict[str, Any] | None:
        history = self.meta("history")
        latest = history[-1] if history else None
        if (
            latest is None
            or latest["direction"] != self.meta("direction")
            or not any(self.trusted_snapshots[i] == latest
                       for i in range(len(self.trusted_snapshots) - 1, self._service_start - 1, -1))
            or latest["source"] != self.payload["source"]
        ):
            return None
        return latest

    def document_choice_at(self, finding: Mapping[str, Any]) -> dict[str, Any] | None:
        choices = self.meta("choices")
        if not choices:
            return None
        span, source = finding["source_span"], self.payload["source"]
        for choice in choices:
            recovered = recover_span(choice["source"], choice["source_span"], source)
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
        own = [c for c in self.meta("choices") if self.is_session_choice(c)]
        if not own or (latest := self.latest_trusted()) is None:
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
        choices = list(self.meta("choices"))
        choices.pop(index)
        return CommandOutcome(True, edit=self.apply_edit({"choices": choices}))
