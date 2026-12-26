"""Pure-Python translation execution runner with TM incremental prefill (no Qt, no HTTP).

Owns whole-manuscript translation, continuation, single-segment
translation/retranslation, dictionary-identity provenance probing before reuse,
and trusted translation-memory prefill transactions. Which source a translated
character belongs to is decided only by ``document.ownership``.
"""
from __future__ import annotations

import asyncio
import copy
import itertools
import re
from math import ceil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from .. import gc_pause, knowledge, strings
from .. import semantic_session as sessions
from .. import translation_memory as tm
from ..document.alignment_state import AlignmentState
from ..document.edit_store import DocumentEditStore
from ..document.ownership import (
    Document,
    Notice,
    Short,
    asked,
    edit as edit_ownership,
    kept_notices,
    land,
    land_over,
    mark,
    plan,
    replace_pair,
    target_lines,
    translation_of,
    unpaired,
    untranslated,
    _rows,
    untranslated_spans,
)
from ..document_edits import (
    MAX_SPAN_SCALARS,
    AlignmentRemap,
    paragraph_separator,
    remap_for_target_fill,
    remap_splice,
)
from ..errors import ERROR_CANCELLED, ERROR_CORE_DISCONNECTED, ERROR_LLM_UNAVAILABLE, ClientError
from ..document.protection import holding, protected_lines, standing
from ..manuscript import _paragraphs, valid_alignments
from ..termbase import match_termbase as _match_termbase
from ..segmentation import (
    SEGMENT_LIMIT,
    STATUS_NEEDS_MANUAL_SPLIT,
    STATUS_READY,
    STATUS_UNTRANSLATED,
    WHITESPACE,
    _core as seg_core,
    _paragraph_ranges as seg_paragraph_ranges,
)
from .review_coordinator import QUOTA_CODES
from .streaming import DocumentText, references, visible


TRANSLATION_RESUMABLE = ("paused", "failed")
TRANSLATION_IDLE = "idle"
TRANSLATION_PROBING = "probing"
_UNSET = object()


def blank(text: str) -> bool:
    return all(char in WHITESPACE for char in text)


def _common(a: str, b: str, *, suffix: bool = False) -> int:
    """How many characters two texts share at the start, or at the end."""
    low, high = 0, min(len(a), len(b))
    while low < high:
        middle = (low + high + 1) // 2
        same = (a[len(a) - middle:len(a) - low] == b[len(b) - middle:len(b) - low]) if suffix else (
            a[low:middle] == b[low:middle])
        if same:
            low = middle
        else:
            high = middle - 1
    return low


def _insertion(before: str, after: str, text: str) -> tuple[int, str]:
    """Where ``after`` is ``before`` with one run inserted, and that run."""
    first = max(0, len(before) - _common(before, after, suffix=True))
    at = min(_common(before, after), after.find(text, first))
    return at, after[at:at + len(after) - len(before)]


def _landing_base(ownership: Document) -> Document:
    """A translation of nothing but whitespace is no translation: the first unit replaces it."""
    if ownership.target and blank(ownership.target):
        return edit_ownership(ownership, "target", 0, len(ownership.target), "")
    return ownership


def _landing_text(raw: str, added: str) -> str:
    """``added``, the translation of the unit ``raw``, as the module takes it.

    Core starts a continuation on one line with a space. Keep it, past the
    source's own indentation: the module decides where it is written."""
    core = added.strip()
    return " " + core if added.removeprefix(raw[:len(raw) - len(raw.lstrip())]).startswith(" ") else core


def _human_written_in(
    doc: Document,
    done_rows: Sequence[Mapping[str, Any]],
    source_span: tuple[int, int],
    target_span: tuple[int, int],
) -> bool:
    """Whether ``target_span`` (for ``source_span``) holds user-written, pasted,
    or TM-filled text rather than pure machine output or an untouched paired
    translation from an older file (matches Web ``editedByHand``)."""
    sx, sy = source_span
    tx, ty = target_span
    if all(ln.by == "machine" or not (ln.start < ty and tx < ln.end) for ln in target_lines(doc)):
        return False
    if any(row.get("origin") == "human" and row["start"] < sy and sx < row["end"] for row in done_rows):
        return True
    pos = 0
    for part in doc.tgt:
        end = pos + len(part.text)
        if pos < ty and tx < end and (not part.original or not part.owners) and part.text.strip():
            return True
        pos = end
    return False


def _within(slots: Sequence[Any], source: str, start: int, end: int) -> list[tuple[int, int]]:
    """The untranslated parts of source ``[start, end)``."""
    spans = [(max(slot.start, start), min(slot.end, end)) for slot in slots]
    return [(a, b) for a, b in spans if a < b and not blank(source[a:b])]


def _line(text: str, offset: int) -> int:
    return len(re.findall(r"\r\n|\r|\n", text[:offset])) + 1


def _overstates(held: list[dict], waiting: list[tuple[int, int]], source: str) -> bool:
    """Whether the ``held`` alignments call translated some text that is not."""
    return any(
        not blank(source[max(a, item["source"]["start"]):min(b, item["source"]["end"])])
        for item in held if item["target"] is not None
        for a, b in waiting
    )


# The hints that say a line is still waiting.
_WAITING_KINDS = ("blocked", "short", "ambiguous", "mixed", "align")


def _note(notices: Sequence[Notice]) -> str:
    """Every hint of a press on one line; the first three in full, those about
    a line still waiting ahead of the rest."""
    ranked = sorted(notices, key=lambda notice: notice.kind not in _WAITING_KINDS)
    messages = list(dict.fromkeys(notice.message for notice in ranked))
    more = len(messages) - 3
    return "".join(messages[:3]) + (strings.MANUSCRIPT_TRANSLATE_MORE_NOTICES.format(count=more) if more > 0 else "")


class _NothingLeft(Exception):
    """The live manuscript no longer has anything pending for this run."""


def _live_span(doc: Document, request: int | None, start: int, end: int) -> tuple[int, int]:
    """Where sent range ``[start, end)`` marked with ``request`` stands in ``doc.source``."""
    pos = 0
    for part in doc.src:
        if part.request == request and part.offset <= start < part.offset + len(part.text):
            live_a = pos + start - part.offset
            return live_a, live_a + (end - start)
        pos += len(part.text)
    return start, end


@dataclass
class Translation:
    """One translation run and, once it stops, the cursor to resume it."""

    generation: int
    source: str
    direction: str
    target: str
    segment: int | None = None
    retry: bool = False
    done: int = 0
    count: int = 0
    scope: list[tuple[int, int]] = field(default_factory=list)
    units: dict[int, dict] = field(default_factory=dict)
    references: list[knowledge.PromptReferences] = field(default_factory=list)
    kind: str = ""
    request_id: str | None = None
    # The request identity the pending source pieces carry.
    mark: int | None = None
    landed: set[tuple[int, int]] = field(default_factory=set)
    notices: list[Notice] = field(default_factory=list)
    spot: tuple | None = None
    retranslate: bool = False
    replacement: tuple[int, int] | None = None
    revision: int = 0
    authorized: bool = False
    memory: bool = False
    undo_serial: int | None = None
    serials: set[int] = field(default_factory=set)
    rescoped: bool = False
    examples: dict[str, list[dict]] = field(default_factory=dict)
    example_basis: tuple | None = None
    probed: bool = False
    tm_reused: int = 0
    tm_revision: str | None = None
    tm_game_version: str | None = None
    tm_model_calls: int = 0
    alignments: Any = _UNSET


class TranslationRunner:
    """Runs document translation, retranslation, continuation, and TM prefill."""

    def __init__(
        self,
        *,
        get_api_client: Callable[[], Any],
        host: Any,
        edits: DocumentEditStore,
        alignment: AlignmentState,
        translation_memory: tm.TranslationMemory | None,
        tm_provenance: Callable[[], tuple[str | None, str | None]],
        refresh_identity: Callable[[], Awaitable[Any]],
        set_capabilities: Callable[[frozenset[str]], None],
        structure_known_unavailable: Callable[[], bool],
        start_structure_check: Callable[..., bool],
        note_structure_progress: Callable[[str], None],
    ) -> None:
        self._get_api_client = get_api_client
        self.host = host
        self._edits = edits
        self._alignment = alignment
        self.translation_memory = translation_memory
        self._tm_provenance = tm_provenance
        self._refresh_identity = refresh_identity
        self._set_capabilities = set_capabilities
        self._structure_known_unavailable = structure_known_unavailable
        self._start_structure_check = start_structure_check
        self._note_structure_progress = note_structure_progress

        self._capabilities: frozenset[str] = frozenset()
        self.translate_generation = 0
        self._remainder: tuple[Any, bool] = (None, False)  # the last document asked about
        # The step in which the person last said what is missing, and what was paired for it.
        self._answered: tuple[int | None, list[Notice]] = (None, [])
        self.translate_task: asyncio.Task | None = None
        self.provenance_task: asyncio.Task | None = None
        self.translate_state = TRANSLATION_IDLE
        self.translate_run: Translation | None = None
        self.translate_status = ""
        self.last_tm_translation_summary: dict[str, Any] | None = None
        self._marks = itertools.count(1)

    @property
    def _api_client(self) -> Any:
        return self._get_api_client()

    def client_configured(self) -> bool:
        client = self._api_client
        if hasattr(client, "is_configured"):
            return bool(client.is_configured)
        if hasattr(client, "configured"):
            return bool(client.configured)
        return True

    def translating(self) -> bool:
        return self.translate_task is not None and not self.translate_task.done()

    def stop_translation(self) -> None:
        self.translate_generation += 1
        task, self.translate_task = self.translate_task, None
        self.provenance_task = None
        self.translate_run, self.translate_state = None, TRANSLATION_IDLE
        if task is not None and not task.done():
            task.cancel()

    def resumable(self) -> Translation | None:
        run = self.translate_run
        if run is None or self.translate_state not in TRANSLATION_RESUMABLE or self.translating():
            return None
        return run if self.translation_basis_unchanged(run) else None

    def has_resumable_remainder(self) -> bool:
        if self.translating():
            return False
        payload = self._edits.payload
        if blank(payload["source"]) or blank(payload["target"]):
            return False
        ownership = self._edits.ownership
        if ownership.uncertain:
            return False
        if self._remainder[0] is not ownership:  # asked twice a keystroke; a Document never changes
            with gc_pause.paused():  # what it reads dies with it, yet would start a full collection
                self._remainder = (ownership, untranslated(ownership))
        return self._remainder[1]

    def withdraw_translation_offer(self) -> str | None:
        if self.translate_state in TRANSLATION_RESUMABLE and self.resumable() is None:
            previous = self.translate_status
            self.translate_run, self.translate_state = None, TRANSLATION_IDLE
            return previous
        return None

    def question(self) -> Short | None:
        """The first stretch with fewer paragraphs of translation than of source,
        while nobody has said which are missing. Reads the whole manuscript: not
        for every keystroke."""
        if self.translating() or self.resumable() is not None or not unpaired(self._edits.ownership):
            return None
        return next(iter(plan(self._edits.ownership).short), None)

    def answer(self, missing: tuple[int, int]) -> None:
        """Which paragraphs the translation lacks (``plan``): the rest of that stretch
        are paired and these translated, as one step that undo takes back whole."""
        self.sync_edits()
        planned = plan(self._edits.ownership, missing=missing)
        if planned.document is self._edits.ownership:
            return
        self._answered = self._edits.answer(planned.document), [n for n in planned.notices if n.kind in ("manual", "counted")]
        self.start_translation()

    def _plan(self, _run: Translation | None = None):
        """What still needs a model, adopting what the module decided on the way."""
        planned = plan(self._edits.ownership)
        self._edits.ownership = planned.document
        return planned

    def _retrieval_mode(self) -> str:
        getter = getattr(self.host, "retrieval_mode", None)
        if not callable(getter):
            return "auto"
        try:
            return knowledge.validate_retrieval_mode(getter())
        except ValueError:
            return "auto"

    def _memory_authorized(self) -> bool:
        """Whether the user opted in to sending local memory content.

        Default-off and fail-closed: a host without the switch (older hosts,
        test doubles) counts as not authorized, so personal termbase entries
        and confirmed memory pairs are never attached unless the user
        explicitly turned the switch on.
        """
        getter = getattr(self.host, "send_user_memory_references", None)
        if not callable(getter):
            return False
        return knowledge.CAPABILITY_USER_MEMORY_CONTEXT in self._capabilities and bool(getter())

    def _include_prompt_references(self) -> bool:
        getter = getattr(self.host, "include_prompt_references", None)
        return bool(getter()) if callable(getter) else False

    def _record_prompt_references(self, record: knowledge.PromptReferenceRecord) -> None:
        recorder = getattr(self.host, "record_prompt_references", None)
        if callable(recorder):
            recorder(record)

    def _segment_snapshot_for_start(self, source_start: int | None) -> tuple[int, str, str] | None:
        if source_start is None:
            return None
        payload = self._edits.payload
        source, target = payload["source"], payload["target"]
        pairs = self._alignment.current_pairs(payload)
        for index, pair in enumerate(pairs):
            if pair.source.core_start == source_start:
                return (
                    index,
                    source[pair.source.core_start:pair.source.core_end],
                    target[pair.target.core_start:pair.target.core_end],
                )
        return None

    def _termbase_entries(self) -> list[Mapping[str, Any]]:
        getter = getattr(self.host, "termbase_entries", None)
        if not callable(getter):
            return []
        try:
            entries = getter()
        except Exception:  # a broken local store must not stop a translation
            return []
        return [entry for entry in entries or () if isinstance(entry, Mapping)]

    @staticmethod
    def _memory_references(memory, text, direction, provenance):
        if memory is None or not memory.usable:
            return []
        if not text.strip() or len(text) > tm.SOURCE_SCALARS[1]:
            return []
        terms_rev, game_ver = provenance
        try:
            references = memory.select_tm_few_shot_references(
                text,
                direction,
                current_terms_db_revision=terms_rev,
                current_game_version=game_ver,
            )
        except Exception:
            return []
        return [dict(reference) for reference in references]

    def _translation_ui(self) -> None:
        self.host.refresh_segments_if_shown()
        self.host.update_controls()

    @staticmethod
    def tm_revision_label(revision: str | None) -> str:
        if not revision:
            return strings.TM_NOT_RECORDED
        return revision if len(revision) <= 16 else revision[:12]

    def _tm_l1_status_note(self, l1_started: bool) -> str:
        if l1_started:
            return strings.MANUSCRIPT_TRANSLATE_TM_L1_RUNNING
        if self._structure_known_unavailable():
            return strings.MANUSCRIPT_TRANSLATE_TM_L1_UNAVAILABLE
        return ""

    def classify_tm_sources(
        self,
        sources: Sequence[str],
        direction: str,
        terms_rev: str | None,
        game_ver: str | None,
    ) -> list[tm.TmSegmentClassification | None]:
        memory = self.translation_memory
        assert memory is not None

        def readable(text: str) -> bool:
            return bool(text.strip()) and len(text) <= tm.SOURCE_SCALARS[1]

        def neighbour(index: int) -> tuple[str | None, bool]:
            if not 0 <= index < len(sources):
                return None, False
            text = sources[index]
            if not text.strip():
                return None, False
            if len(text) > tm.SOURCE_SCALARS[1]:
                return None, True
            return text, False

        classes: list[tm.TmSegmentClassification | None] = [None] * len(sources)
        run: list[int] = []

        def flush() -> None:
            if not run:
                return
            items = []
            for index in run:
                prev_src, prev_unhashable = neighbour(index - 1)
                next_src, next_unhashable = neighbour(index + 1)
                items.append({
                    "source": sources[index],
                    "prev_source": prev_src,
                    "next_source": next_src,
                    "prev_unhashable": prev_unhashable,
                    "next_unhashable": next_unhashable,
                })
            found = memory.classify_segments_for_tm(
                items,
                direction,
                current_terms_db_revision=terms_rev,
                current_game_version=game_ver,
            )
            for index, item in zip(run, found):
                classes[index] = item
            run.clear()

        for position, text in enumerate(sources):
            if readable(text):
                run.append(position)
            else:
                flush()
        flush()
        return classes

    def _adopt_from_memory(
        self, matches: Sequence[tuple[int, int, str]], rows: list[dict[str, Any]] | None,
    ) -> int | None:
        """Write reused translations into their pending places as one undo step.

        ``matches`` are ``(source_start, source_end, text)`` in source order;
        ``rows`` the alignments to fill, or None to leave pairing to inference.
        The module places each translation as it places a unit from Core, and it
        is the person's: they confirmed it before. The count written, or None
        when the editor refused the write.
        """
        payload = self._edits.payload
        source, raw = payload["source"], payload["target"]
        base = _landing_base(self._edits.ownership)
        key = next(self._marks)
        doc = mark(plan(base), key)
        written: list[tuple[int, int]] = []  # position in ``base``, length
        grown = 0
        for a, b, text in matches:
            text = text.strip()
            # Spaces before a sentence are part of its unit, as in Core's: they
            # are what separates the two translations on one line.
            a = len(source[:a].rstrip(" \t\u3000"))
            landed = land(doc, key, source, a, b, text)
            if landed is None:
                continue
            at, added = _insertion(doc.target, landed.target, text)
            x = landed.target.find(text, at)
            rows = remap_for_target_fill(
                rows, source, landed.target, a, b, at, x, x + len(text), len(added)
            ).alignments
            doc = replace_pair(landed, a, b, x, x + len(text), text, human=True)
            written.append((at - grown, len(added)))
            grown += len(added)
        if not written:
            return 0
        # Last first, so every offset is in the text before it. A target of only
        # whitespace is replaced by the first one.
        cleared = len(raw) - len(base.target)
        edits = [("target", at + cleared, at + cleared, length) for at, length in reversed(written[1:])]
        edits.append(("target", written[0][0], written[0][0] + cleared, written[0][1]))
        remap = AlignmentRemap(rows)
        self._edits.landing = doc
        try:
            multi = getattr(self.host, "apply_target_edits", None)
            if callable(multi):
                ok = multi(doc.target, edits, remap=remap)
            elif len(edits) == 1:
                ok = self.host.apply_target_write(doc.target, edits[0], remap=remap)
            else:
                value = self._edits.draft_snapshot()
                value["target"] = doc.target
                value["alignments"] = rows
                ok = self._edits.apply_edit(value, edits=edits, remap=remap).committed
        finally:
            self._edits.landing = None
        return len(written) if ok else None

    def _prefill_from_translation_memory(self, terms_rev: str, game_ver: str | None) -> tuple[bool, int]:
        """Reuse confirmed translations for what has none yet: (refused, filled)."""
        memory = self.translation_memory
        if memory is None or not memory.usable:
            return False, 0
        payload = self._edits.payload
        source, target, direction = payload["source"], payload["target"], payload["direction"]
        if blank(source):
            return False, 0
        try:
            planned = self._plan()
            if not planned.pending:
                return False, 0
            explicit = payload["alignments"] is not None
            pairs = self._edits.memory_pairs()
            cores = [(p.source.core_start, p.source.core_end) for p in pairs]
            # Over 64 paragraphs, more than alignments name, reuse only into an empty translation.
            whole = not explicit and len(cores) > 64
            if whole and not blank(target):
                return False, 0
            waiting = {
                (p.source.core_start, p.source.core_end)
                for p in pairs
                if self._edits.replaceable_target(p) == ()
                and p.source.core_start < p.source.core_end
                and any(
                    slot.start <= p.source.core_start and p.source.core_end <= slot.end and not slot.replace
                    for slot in planned.pending
                )
            }
            if not waiting:
                return False, 0
            # All of them: a match in context is judged by the neighbours too.
            classes = self.classify_tm_sources(
                [source[cs:ce] for cs, ce in cores], direction, terms_rev, game_ver
            )
            matches = [
                (cs, ce, item.match.entry.target_text)
                for (cs, ce), item in zip(cores, classes)
                if (cs, ce) in waiting
                and item is not None
                and item.status == tm.TM_STATUS_CONTEXT_EXACT_FRESH
                and item.match is not None
                and item.match.entry.target_text.strip()
            ]
            if not matches:
                return False, 0
            if not whole:
                rows = payload["alignments"]
                if not explicit and blank(target):
                    rows = [{"source": {"start": cs, "end": ce, "text": source[cs:ce]}, "target": None}
                            for cs, ce in cores if 0 < ce - cs <= MAX_SPAN_SCALARS]
                filled = self._adopt_from_memory(matches, rows)
                return (True, 0) if filled is None else (False, filled)
            if len(matches) != len(cores):
                return False, 0
            texts = [text for _, _, text in matches]
            sep = paragraph_separator(source)
            changed = sep.join(texts)
            units, left = [], 0
            for (cs, ce), text in zip(cores, texts):
                units.append(dict(start=cs, end=ce, left=left, right=left + len(text), human=True))
                left += len(text) + len(sep)
            self._edits.landing = Document.seed(source, changed, units)
            try:
                ok = self.host.apply_target_write(
                    changed, ("target", 0, 0, len(changed)), remap=AlignmentRemap(None),
                )
            finally:
                self._edits.landing = None
            return (not ok), (len(matches) if ok else 0)
        except (tm.TmError, OSError):
            return False, 0

    def _record_tm_summary(
        self,
        *,
        reused: int,
        translated: int,
        model_calls: int,
        terms_rev: str | None,
        game_ver: str | None,
        l1_started: bool,
        pairs: Sequence[Any],
    ) -> str:
        total = reused + translated
        mismatched = sum(1 for p in pairs if p.status == STATUS_NEEDS_MANUAL_SPLIT)
        pending_other = sum(1 for p in pairs if p.status not in (STATUS_READY, STATUS_NEEDS_MANUAL_SPLIT))
        self.last_tm_translation_summary = {
            "reused_segments": reused,
            "translated_segments": translated,
            "total_segments": total,
            "model_calls": model_calls,
            "terms_db_revision": terms_rev,
            "game_version": game_ver,
            "l1_triggered": l1_started,
            "mismatched_segments": mismatched,
            "pending_segments": pending_other,
        }
        rev_label = self.tm_revision_label(terms_rev)
        l1_note = self._tm_l1_status_note(l1_started)
        tail_parts: list[str] = []
        if mismatched > 0:
            tail_parts.append(strings.MANUSCRIPT_TRANSLATE_TM_MISMATCH_NOTE.format(count=mismatched))
        if pending_other > 0:
            tail_parts.append(strings.MANUSCRIPT_TRANSLATE_TM_PENDING_NOTE.format(count=pending_other))
        tail_note = "".join(tail_parts)
        return strings.MANUSCRIPT_TRANSLATE_TM_SUMMARY.format(
            reused=reused, total=total, translated=translated, actual=model_calls,
            revision=rev_label, l1_note=l1_note, tail_note=tail_note,
        )

    def start_translation(self, *, single_segment: bool = False) -> None:
        self.sync_edits()
        if len(self._edits.payload["source"]) > 200_000:
            self.host.report_status(ClientError("document_too_long").message)
            return
        if self._needs_dictionary_identity(single_segment=single_segment):
            self._launch_translation_after_identity(single_segment)
            return
        self._start_translation(single_segment=single_segment)

    def _needs_dictionary_identity(self, *, single_segment: bool) -> bool:
        if single_segment:
            return False
        memory = self.translation_memory
        if memory is None or not memory.usable:
            return False
        if not self.client_configured():
            return False
        if not (blank(self._edits.payload["target"]) or untranslated(self._edits.ownership)):
            return False
        resumed, _pair, _wanted = self._resume_for_press()
        return resumed is None

    def _resume_for_press(self) -> tuple[Translation | None, Any, str | None]:
        cursor = self.resumable()
        if cursor is None:
            return None, None, None
        if cursor.segment is None:
            return cursor, None, None
        wanted = STATUS_READY if cursor.retranslate else STATUS_UNTRANSLATED
        pair = next(
            (p for p in self._alignment.current_pairs(self._edits.payload) if p.status == wanted and p.source.core_start == cursor.segment),
            None,
        )
        if pair is None:
            return None, None, None
        return cursor, pair, wanted

    def _launch_translation_after_identity(self, single_segment: bool) -> None:
        current = self.translate_task
        if current is not None and current is self.provenance_task and not current.done():
            return
        payload = self._edits.payload
        basis = (
            payload["source"],
            payload["target"],
            payload["direction"],
            copy.deepcopy(payload["alignments"]),
        )
        probe = asyncio.ensure_future(self._start_translation_after_identity(single_segment, basis))
        self.provenance_task = probe
        self.translate_task = probe
        self.translate_state = TRANSLATION_PROBING
        self.host.report_status(strings.MANUSCRIPT_TRANSLATE_PROVENANCE)
        self._translation_ui()

    async def _start_translation_after_identity(self, single_segment: bool, basis: tuple[Any, ...]) -> None:
        generation = self.translate_generation
        await self._refresh_identity()
        await self._wait_for_composition()
        if generation != self.translate_generation:
            return
        if self.provenance_task is asyncio.current_task():
            self.provenance_task = None
        if self.translate_task is asyncio.current_task():
            self.translate_task = None
        payload = self._edits.payload
        if (payload["source"], payload["target"], payload["direction"], payload["alignments"]) != basis:
            self.translate_run, self.translate_state = None, TRANSLATION_IDLE
            self.host.report_status(strings.MANUSCRIPT_TRANSLATE_CHANGED)
            self._translation_ui()
            return
        self._start_translation(single_segment=single_segment, probed=True)
        if self.translate_state == TRANSLATION_PROBING:
            self.translate_state = TRANSLATION_IDLE
            self._translation_ui()

    def _start_translation(self, *, single_segment: bool = False, probed: bool = False) -> None:
        cursor, _pair, _wanted = self._resume_for_press()
        if cursor is not None:
            retry = self.translate_state == "failed"
            if cursor.replacement is not None:  # nothing written over yet: ask as the first press did
                self.stop_translation()  # a refusal or a cancel must not leave this run on offer
                self._retranslate(*cursor.scope[0], segment=cursor.segment, retry=retry)
                self._translation_ui()
                return
            self.stop_translation()
            self._launch(replace(cursor, generation=self.translate_generation, retry=retry, undo_serial=None,
                                 serials=set(cursor.serials),
                                 probed=False, examples={}, example_basis=None, spot=None))
            return
        if single_segment:
            self._translate_selected(probed)
            return

        # A look before anything below adopts: what it says once (a hand
        # translation taken as is, a pairing kept) would not be said again.
        look = plan(self._edits.ownership)
        answered, paired = self._answered if self._answered[0] == self._edits.history.top_serial() else (None, [])
        once = [*paired, *(n for n in look.notices if n.kind in ("manual", "counted", "kept"))]
        if self._edits.inferred and look.pending:
            # A reopened or imported translation: say which of it is taken as done.
            once = [n for n in once if n.kind != "kept"] + kept_notices(self._edits.payload["source"], look)
            self._edits.inferred = False
        tm_reused = 0
        tm_revision: str | None = None
        tm_game_version: str | None = None
        if self.translation_memory is not None and self.translation_memory.usable:
            terms_rev, game_ver = self._tm_provenance()
            if terms_rev is not None:
                rejected, tm_reused = self._prefill_from_translation_memory(terms_rev, game_ver)
                if rejected:
                    self.host.report_status(strings.MANUSCRIPT_EDIT_REJECTED)
                    self._translation_ui()
                    return
                if tm_reused > 0:
                    tm_revision, tm_game_version = terms_rev, game_ver
        payload = self._edits.payload
        source, target, direction = payload["source"], payload["target"], payload["direction"]
        planned = self._plan()
        told = {n.kind for n in once}
        notices = [*once, *(n for n in planned.notices if n.kind not in told)]
        if not planned.pending and not tm_reused:
            self.host.report_status(_note(notices) or strings.MANUSCRIPT_TRANSLATE_ONLY_BLANK)
            return
        self.stop_translation()
        if not planned.pending:
            self._report_reused(tm_reused, tm_revision, tm_game_version, notices, complete=not planned.short)
            return
        self._launch(Translation(
            self.translate_generation, source, direction, target,
            scope=[(slot.start, slot.end) for slot in planned.pending], notices=notices,
            undo_serial=answered,
            probed=probed, tm_reused=tm_reused, tm_revision=tm_revision, tm_game_version=tm_game_version,
        ))

    def _report_reused(self, reused: int, revision: str | None, game_version: str | None,
                       notices: Sequence[Notice], *, complete: bool = True) -> None:
        """Memory alone finished the manuscript."""
        pairs = self._alignment.current_pairs(self._edits.payload)
        if complete:
            self._report_complete(sum(1 for p in pairs if p.status == STATUS_NEEDS_MANUAL_SPLIT), notices)
        l1_started = self._start_structure_check(restart=True)
        summary_text = self._record_tm_summary(
            reused=reused,
            translated=0,
            model_calls=0,
            terms_rev=revision,
            game_ver=game_version,
            l1_started=l1_started,
            pairs=pairs,
        )
        self.host.report_status(summary_text + _note(notices))
        if l1_started:
            self._note_structure_progress(summary_text)
        if self._include_prompt_references():
            self._record_prompt_references(
                knowledge.PromptReferenceRecord(
                    scope="document",
                    segment_index=None,
                    entry_kind="tm_reuse",
                    translation_kind="tm",
                    references=None,
                    request_id=None,
                    source_text=self._edits.payload["source"],
                    target_text=self._edits.payload["target"],
                    document_revision=self._edits.document_revision,
                )
            )
        self._translation_ui()

    def _report_complete(self, mismatched: int, notices: Sequence[Notice]) -> None:
        note = _note(notices)
        if note:
            self.host.report_translation_complete(mismatched, note)
        else:
            self.host.report_translation_complete(mismatched)

    def _translate_selected(self, probed: bool) -> None:
        pair = self.host.selected_segment()
        if pair is not None and pair.status == STATUS_READY:
            if pair.hard_cut or not 0 < pair.source.core_end - pair.source.core_start <= SEGMENT_LIMIT:
                pair = None
        elif pair is not None and pair.status != STATUS_UNTRANSLATED:
            pair = None
        if pair is None:
            self.host.report_status(strings.MANUSCRIPT_TRANSLATE_ONLY_BLANK)
            return
        start, end = pair.source.core_start, pair.source.core_end
        if pair.status == STATUS_READY:
            self._retranslate(start, end, segment=start)
            return
        payload = self._edits.payload
        planned = self._plan()
        scope = _within(planned.pending, payload["source"], start, end)
        if not scope:
            self.host.report_status(_note(planned.notices) or strings.MANUSCRIPT_TRANSLATE_ONLY_BLANK)
            return
        self.stop_translation()
        self._launch(Translation(
            self.translate_generation, payload["source"], payload["direction"], payload["target"],
            segment=start, scope=scope, notices=list(planned.notices), probed=probed,
            alignments=copy.deepcopy(payload["alignments"]),
        ))

    def _launch(self, run: Translation) -> None:
        self._edits.ownership = standing(self._edits.ownership, self._edits.protecting())
        if run.alignments is _UNSET:
            run.alignments = copy.deepcopy(self._edits.payload["alignments"])
        run.mark = next(self._marks)
        self.translate_run = run
        self.translate_state = "retrying" if run.retry else "waiting"
        self.translate_task = asyncio.ensure_future(self.run_translation(run))
        self.translate_task.add_done_callback(lambda _task: self.translation_done(run))
        self._translation_ui()

    def translate_range(self, start: int, end: int) -> None:
        """An explicit replacement requires an unambiguous destination."""
        self.sync_edits()
        payload = self._edits.payload
        if len(payload["source"]) > 200_000:
            self.host.report_status(ClientError("document_too_long").message)
            return
        if 0 <= start < end <= len(payload["source"]):
            self._retranslate(start, end)

    def retranslate_segment(self, pair=None):
        pair = pair or self.host.selected_segment()
        if pair is None or pair.status != STATUS_READY or pair.hard_cut:
            self.host.report_status(strings.MANUSCRIPT_TRANSLATE_ONLY_BLANK)
            return
        self._retranslate(pair.source.core_start, pair.source.core_end, segment=pair.source.core_start)

    def _retranslate(self, start: int, end: int, *, segment: int | None = None, retry: bool = False) -> None:
        """Translate source ``[start, end)`` again, over exactly its own translation."""
        payload = self._edits.payload
        source, target = payload["source"], payload["target"]
        planned = self._plan()
        replacement, scope = None, [(start, end)]
        if segment is None and (start, end) == (0, len(source)):
            replacement = (0, len(target))
        else:
            replacement = translation_of(planned.document, start, end)
            if replacement is None:
                self.host.report_status(strings.MANUSCRIPT_TRANSLATE_WHOLE_PARAGRAPHS)
                return
            if not replacement:
                if planned.document.uncertain:
                    self.host.report_status("请先确认原文和译文的对应位置。")
                    return
                replacement, scope = None, _within(planned.pending, source, start, end)
                if not scope:
                    self.host.report_status(_note(planned.notices) or strings.MANUSCRIPT_TRANSLATE_ONLY_BLANK)
                    return
        if replacement is not None:
            x, y = replacement
            hit = [ln for ln in protected_lines(planned.document, self._edits.protecting())
                   if ln.start < y and x < ln.end]
            touched = len({p["index"] for p in holding(_paragraphs(target), hit) if p is not None}) if hit else 0
            needs_ask = touched > 0 or _human_written_in(planned.document, planned.done, (start, end), (x, y))
            if needs_ask:
                snap_rev = self._edits.document_revision
                snap_doc = planned.document
                snap_state = (source, target, payload["direction"], payload.get("alignments"))
                confirm = getattr(self.host, "confirm_retranslate_protected", None)
                if confirm is None or not confirm(touched):
                    self.host.report_status(
                        strings.MANUSCRIPT_RETRANSLATE_PROTECTED_CANCELLED
                        + _note([n for n in planned.notices if n.kind == "counted"])
                    )
                    return
                cur = self._edits.payload
                if (
                    self._edits.document_revision != snap_rev
                    or self._edits.ownership is not snap_doc
                    or (cur["source"], cur["target"], cur["direction"], cur.get("alignments")) != snap_state
                ):
                    self.host.report_status(strings.MANUSCRIPT_TRANSLATE_CHANGED)
                    return
        self.stop_translation()
        self._launch(Translation(
            self.translate_generation, source, payload["direction"], target, segment=segment,
            scope=scope, retry=retry, retranslate=replacement is not None, replacement=replacement,
            notices=list(planned.notices), alignments=copy.deepcopy(payload["alignments"]),
        ))

    def _stop_changed(self) -> None:
        self.stop_translation()
        self.host.report_status(strings.MANUSCRIPT_TRANSLATE_CHANGED)
        getattr(self.host, "show_translation_preview", lambda _: None)(None)

    def stop_for_history(self, *, undo: bool = True) -> None:
        """Stop when history takes back what this run wrote, or alters an
        explicit single-segment/range replacement. Undoing or redoing the user's
        own edit lets a whole-manuscript run continue on the restored text."""
        run = self.translate_run
        if not (run and self.translating()):
            return
        if (
            run.replacement is not None
            or run.segment is not None
            or (undo and self._edits.history.top_serial() in run.serials)
        ):
            self._stop_changed()

    def sync_edits(self, *, history: bool = False) -> None:
        p = self._edits.payload
        run = self.translate_run
        if not (run and self.translating()):
            return
        if (
            p["direction"] != run.direction
            or ((run.replacement is not None or run.segment is not None) and p["source"] != run.source)
            or (run.authorized and not self._memory_authorized())
            or (run.memory and not self.host.precedents_selected())
        ):
            self._stop_changed()
            return
        if history or p["source"] != run.source:
            run.rescoped = True
            run.spot = None
            getattr(self.host, "show_translation_preview", lambda _: None)(None)

    def alignments_for_file(self, *, stateless: bool = False) -> list[dict] | None:
        """The alignments a file may hold. A file without the translation state
        (``stateless``) has nothing else to say what is translated, so there none
        may call untranslated text translated."""
        self.sync_edits()
        p = self._edits.payload
        held = p["alignments"]
        if held is None or not valid_alignments(held, p["source"], p["target"]):
            return None
        if stateless and _overstates(held, untranslated_spans(self._edits.ownership), p["source"]):
            return None
        return held

    async def _prepare(self, run: Translation) -> tuple[DocumentText, dict]:
        while True:
            await self._wait_for_composition()
            doc, body = self._document_body(run)
            if not run.authorized:
                return doc, body
            entries = self._termbase_entries()
            memory = self.translation_memory
            provenance = self._tm_provenance()
            await asyncio.to_thread(self._personal_references, run, doc, body, entries, memory, provenance)
            self.sync_edits()
            if run.generation != self.translate_generation:
                raise ClientError(ERROR_CANCELLED)
            if (run.revision == self._edits.document_revision and not run.rescoped
                    and self._memory_authorized() and run.memory == self.host.precedents_selected()):
                return doc, body

    def _check_destination(self, run: Translation) -> None:
        if run.segment is None and run.replacement is None and asked(self._edits.ownership, run.mark):
            raise ClientError("destination_changed")
        target = self._edits.payload["target"]
        if target != run.target:
            # A replacement was aimed at text that has since changed.
            if run.replacement is not None:
                raise ClientError("destination_changed")
            run.target = target

    def _done_rows(self, run: Translation) -> list[dict]:
        """What is already translated, in editor offsets."""
        if run.replacement is None:
            p = self._edits.payload
            source_changed = p["source"] != run.source
            planned = self._plan(run)
            run.notices = list(dict.fromkeys((*run.notices, *planned.notices)))
            rows = planned.done
            if run.segment is None and (source_changed or run.rescoped):
                run.source = p["source"]
                run.target = p["target"]
                run.scope = [(slot.start, slot.end) for slot in planned.pending]
                run.landed = set()
                run.mark = next(self._marks)
                run.rescoped = False
            elif any((row["start"], row["end"]) not in run.landed
                     and any(row["start"] < b and a < row["end"] for a, b in run.scope) for row in rows):
                # Anything translated in scope that this run did not land (typed by
                # hand meanwhile) leaves a smaller remainder: a new scope.
                run.scope = [part for a, b in run.scope for part in _within(planned.pending, run.source, a, b)]
                run.landed = set()
            run.units.clear()
            run.spot = None
            self._edits.ownership = mark(planned, run.mark)
            return rows
        lo, hi = run.scope[0]
        cleared = plan(edit_ownership(self._edits.ownership, "target", *run.replacement, ""))
        return [row for row in cleared.done if not (row["start"] < hi and row["end"] > lo)]

    def _document_body(self, run: Translation) -> tuple[DocumentText, dict]:
        self.sync_edits()
        if run.generation != self.translate_generation:
            raise ClientError(ERROR_CANCELLED)
        p = self._edits.payload
        self._check_destination(run)
        run.revision = self._edits.document_revision
        run.authorized = self._memory_authorized()
        run.memory = self.host.precedents_selected()
        rows = self._done_rows(run)
        doc = DocumentText(run.source)
        scope = [
            dict(start=doc.offset(a), end=doc.offset(b)) for a, b in run.scope if doc.offset(a) < doc.offset(b)
        ]
        if not scope:
            raise _NothingLeft()
        body = dict(
            **doc.fields(),
            to=run.direction,
            scope=scope,
            done=[],
            include_drafts=True,
            include_prompt_references=self._include_prompt_references(),
            document_memory=run.memory,
            retrieval_mode=self._retrieval_mode(),
        )
        history = []
        for row in rows:
            a, b = doc.offset(row["start"]), doc.offset(row["end"])
            if a >= b:
                continue
            item = dict(start=a, end=b, origin=row["origin"])
            text = visible(row["target"]).strip() if "target" in row else None
            history.append((item, text))
            if run.memory and text is not None:
                item.update(
                    target=text,
                    refs=[ref for ref in row.get("refs", ()) if run.authorized or ref["kind"] != "user_glossary"],
                )
                if "baseline" in row:
                    item["baseline"] = visible(row["baseline"]).strip()
            body["done"].append(item)
        if run.memory:
            body["profiles"] = list(p.get("entity_profiles") or ())
            pairs = self._alignment.current_pairs(p)
            body["choices"] = [
                dict(
                    start=doc.offset(end - len(c["surface"])),
                    end=doc.offset(end),
                    choice=c["choice"],
                    rendering=c["rendering"],
                )
                for end, c in sessions.precedent_candidates(p, pairs)
                if doc.offset(end - len(c["surface"])) < doc.offset(end)
            ]
        else:
            # Core folds contiguous history into bilingual blocks. Include
            # every member of the block immediately before each pending gap.
            completed = {item["start"]: item["end"] for item, _ in history}
            for span in scope:
                pos = span["start"]
                while pos in completed and pos < span["end"]:
                    pos = completed[pos]
                if pos >= span["end"]:
                    continue
                for item, text in reversed(history):
                    if item["end"] > pos:
                        continue
                    if doc.source[item["end"] : pos].strip() or text is None:
                        break
                    item["target"] = text
                    pos = item["start"]
        return doc, body

    def _personal_references(self, run, doc, body, entries, memory, provenance):
        key = (memory, memory.reference_revision() if memory is not None else None, provenance)
        if run.example_basis != key:
            run.examples.clear()
            run.example_basis = key
        pending = []
        completed = {d["start"]: d["end"] for d in body["done"]}
        for span in body["scope"]:
            pos = span["start"]
            while pos in completed and pos < span["end"]:
                pos = completed[pos]
            if pos < span["end"]:
                pending.append((pos, span["end"]))
        hits, examples = set(), []
        payload = self._edits.payload
        if payload["source"] == run.source:
            source_spans = [(p.source.core_start, p.source.core_end) for p in self._edits.memory_pairs()]
        else:
            source_spans = [seg_core(run.source, start, end) for start, end in seg_paragraph_ranges(run.source)]
        for a, b in source_spans:
            if run.generation != self.translate_generation:
                return
            if not any(lo < doc.offset(b) and doc.offset(a) < hi for lo, hi in pending):
                continue
            text = doc.source[doc.offset(a) : doc.offset(b)]
            if not text:
                continue
            if entries:
                hits.update(m.entry["id"] for m in _match_termbase(entries, text, run.direction).matches)
            if text not in run.examples:
                run.examples[text] = self._memory_references(memory, text, run.direction, provenance)
            for ref in run.examples[text]:
                src, tgt = visible(ref["source"]), visible(ref["target"])
                if src.strip() and tgt.strip():
                    examples.append(
                        dict(
                            start=doc.offset(a),
                            end=doc.offset(b),
                            source=src,
                            target=tgt,
                            match_kind=ref["match_kind"],
                        )
                    )
        body["glossary"] = [
            {k: entry[k] for k in ("id", "source", "target", "direction", "kind", "note") if k in entry}
            for entry in entries
            if entry["id"] in hits
        ]
        body["examples"] = examples

    def _draft_spot(
        self, run: Translation, unit: dict, a: int, b: int, draft: str
    ) -> tuple[int, int, str, str] | None:
        """Where a draft will be written: the range and what surrounds it."""
        if run.replacement is not None:
            return (*run.replacement, "", "")
        # Whether a seam takes a space turns on whether the draft starts with
        # ASCII, and on the space Core starts a continuation with.
        stand_in = "\x00" if draft.lstrip()[:1].isascii() else "\ue000"
        sent = " " + stand_in if draft.startswith(" ") else stand_in
        key = (unit["start"], self._edits.document_revision, sent)
        if run.spot is None or run.spot[0] != key:
            ownership = self._edits.ownership
            base = _landing_base(ownership)
            probe, over = land_over(base, run.mark, run.source, a, b, sent) or (None, None)
            spot = None
            if over:
                spot = (*over, "", "")
            elif probe is not None:
                at, inserted = _insertion(base.target, probe.target, stand_in)
                prefix, _, suffix = inserted.partition(stand_in)
                spot = (at, at + len(ownership.target) - len(base.target), prefix, suffix)
            run.spot = (key, spot)
        return run.spot[1]

    def take_translation(self, segments: Sequence[tuple[int, int, str, list[dict]]]) -> None:
        """Write translations made elsewhere of this very source into the empty
        translation, as a run here would have; what is left stays waiting."""
        self._edits.ownership = standing(self._edits.ownership, self._edits.protecting())
        source = self._edits.payload["source"]
        ownership = mark(self._plan(), 0)
        for a, b, added, evidence in segments:
            ownership = land(ownership, 0, source, a, b, _landing_text(source[a:b], added), evidence) or ownership
        if not ownership.target:
            return
        self._edits.landing = ownership
        try:
            self.host.apply_target_write(
                ownership.target, ("target", 0, 0, len(ownership.target)), remap=AlignmentRemap(None))
        finally:
            self._edits.landing = None

    def _write_waiting(self, run: Translation, a: int, b: int, added: str, evidence: list[dict]) -> str:
        """Someone typed a translation for part of this unit while it was on its
        way. Where its lines answer the source one for one, they still fill the
        paragraphs left waiting, so none of them is asked for again."""
        lines, answers = _rows(run.source[a:b]), _rows(added)
        planned = self._plan(run)
        run.notices = list(dict.fromkeys((*run.notices, *planned.notices)))  # adopting is said once
        waiting = _within(planned.pending, run.source, a, b)
        if not waiting:  # all of it was typed: nothing to write, however the answer is cut
            return run.target
        if len(lines) != len(answers) or waiting == [(a, b)]:
            raise ClientError("destination_changed")
        target = run.target
        for start, end in waiting:
            ours = [i for i, (x, y) in enumerate(lines) if start < a + y and a + x < end]
            first, last = a + lines[ours[0]][0], a + lines[ours[-1]][1]
            if first < start or last > end:  # part of a line: no telling which words
                raise ClientError("destination_changed")
            # The line's indentation belongs to it: the module copies it over.
            while first > start and run.source[first - 1] not in "\r\n" and run.source[first - 1].isspace():
                first -= 1
            text = added[answers[ours[0]][0]:answers[ours[-1]][1]]
            written = self._write_segment(run, first, last, text, evidence)
            if written is None:
                raise ClientError("destination_changed")
            target = run.target = written[0]
        return target

    def _write_segment(self, run: Translation, a: int, b: int, added: str, evidence: list[dict]) -> tuple[str, int, int] | None:
        """Land one translated unit as a single undoable write: (target, live_a, live_b),
        or None when a source edit or history step invalidated this unit."""
        p = self._edits.payload
        ownership = self._edits.ownership
        core = added.strip()
        text = _landing_text(run.source[a:b], added)
        changed = self._edits.document_revision != run.revision or run.rescoped
        live_a, live_b = a, b
        if run.replacement == (0, len(ownership.target)) and run.scope == [(0, len(run.source))]:
            target, x, y, length = added, 0, len(ownership.target), len(added)
            lead = len(added) - len(added.lstrip())
            unit = dict(start=a, end=b, left=lead, right=lead + len(core), refs=evidence, drafted=True)
            landing = Document.seed(run.source, added, [unit])
            remap = AlignmentRemap(None)
        elif run.replacement is not None:
            x, y = run.replacement
            landing = replace_pair(ownership, a, b, x, y, text, evidence)
            target = landing.target
            length = len(target) - len(ownership.target) + (y - x)
            remap = remap_splice(p["alignments"], "target", run.source, target, x, y, length)
        else:
            base = _landing_base(ownership)
            landed = land_over(base, run.mark, run.source, a, b, text, evidence)
            if landed is None:
                if p["source"] != run.source or run.rescoped:
                    return None
                return self._write_waiting(run, a, b, added, evidence), a, b
            landing, over = landed
            live_a, live_b = _live_span(base, run.mark, a, b)
            target = landing.target
            if over:  # the source changed since this translation was written
                x, y = over
                length = len(target) - len(base.target) + (y - x)
                remap = remap_splice(p["alignments"], "target", p["source"], target, x, y, length)
            else:
                x, inserted = _insertion(base.target, target, core)
                y, length = x + len(ownership.target) - len(base.target), len(inserted)
                start = target.find(core, x)
                remap = remap_for_target_fill(
                    p["alignments"], p["source"], target, live_a, live_b, x, start, start + len(core), length
                )
        self._edits.landing = landing
        self._edits.join_translation = run.undo_serial if not changed else None
        try:
            if not self.host.apply_target_write(target, ("target", x, y, length), remap=remap):
                raise ClientError("write_rejected")
        finally:
            self._edits.landing = None
            self._edits.join_translation = None
        return target, live_a, live_b

    @staticmethod
    def _unit_span(run: Translation, doc: DocumentText, unit: dict) -> tuple[int, int]:
        a, b = doc.original(unit["start"]), doc.original(unit["end"])
        # A tag exactly on an editor boundary belongs to that scope,
        # even when the adjoining visible string is outside it.
        if doc.tags:
            lo, hi = next(
                (x, y) for x, y in run.scope if doc.offset(x) <= unit["start"] and unit["end"] <= doc.offset(y)
            )
            a = lo if doc.offset(lo) == unit["start"] else a
            b = hi if doc.offset(hi) == unit["end"] else b
        return a, b

    def _receive(self, run: Translation, doc: DocumentText, event: str, item: dict) -> bool | str | None:
        if run.generation != self.translate_generation:
            raise ClientError(ERROR_CANCELLED)
        p = self._edits.payload
        if p["direction"] != run.direction or (
            (run.replacement is not None or run.segment is not None) and p["source"] != run.source
        ):
            raise ClientError(ERROR_CANCELLED)
        if event == "start":
            run.count = run.done + item["remaining"]
            run.request_id = item["request_id"]
        elif event == "complete":
            run.tm_model_calls += item["usage"]["model_calls"]
            if item.get("reason") == "rate_limited" and item.get("retry_after", 0) > 0:
                self.host.report_status(strings.TRANSLATE_RETRY_AFTER.format(seconds=ceil(item["retry_after"])))
        elif event == "unit":
            self._check_destination(run)
            run.units[item["start"]] = item
            if (
                run.segment is None
                and run.replacement is None
                and (p["source"] != run.source or run.rescoped)
            ):
                a, b = self._unit_span(run, doc, item)
                if not land_over(_landing_base(self._edits.ownership), run.mark, run.source, a, b, "x"):
                    getattr(self.host, "show_translation_preview", lambda _: None)(None)
                    return "replan"
            template = strings.MANUSCRIPT_TRANSLATE_RETRYING if run.retry else strings.MANUSCRIPT_TRANSLATING
            self.host.report_status(template.format(index=run.done + 1, total=run.count))
        elif event in ("draft", "segment"):
            unit = run.units[item["start"]]
            a, b = self._unit_span(run, doc, unit)
            target_edited = p["target"] != run.target
            changed = self._edits.document_revision != run.revision or run.rescoped
            self._check_destination(run)
            if event == "draft":
                show = getattr(self.host, "show_translation_preview", None)
                text = item["text"]
                spot = self._draft_spot(run, unit, a, b, text) if show else None
                if spot is not None:
                    x, y, prefix, suffix = spot
                    # A landing spot carries the unit's indentation already, and
                    # says itself whether the seam takes a space.
                    if run.replacement is None:
                        indent, text = "", text.removeprefix(" ")
                    else:
                        indent = doc.source[unit["start"] : unit["core_start"]]
                    show(text, x, y, prefix=prefix + indent, suffix=suffix)
                elif show:
                    show(None)
                return
            refs, evidence = references(item, run.direction)
            added = doc.restore(item, start=a, end=b)
            live_a, live_b = a, b
            if added.strip():
                before = run.target
                written = self._write_segment(run, a, b, added, evidence)
                if written is None:
                    getattr(self.host, "show_translation_preview", lambda _: None)(None)
                    run.units.pop(item["start"])
                    run.revision = self._edits.document_revision
                    return "skipped"
                target, live_a, live_b = written
                run.undo_serial = self._edits.history.top_serial() if target != before else None
                if run.undo_serial is not None:
                    run.serials.add(run.undo_serial)
                run.target = target
                if run.replacement is not None:
                    # What Core has not sent yet lands like any other pending text.
                    run.replacement = None
                    self._edits.ownership = mark(self._plan(run), run.mark)
                if run.segment is None and run.replacement is None:
                    run.alignments = copy.deepcopy(self._edits.payload["alignments"])
            run.landed.add((live_a, live_b))
            run.revision = self._edits.document_revision
            run.units.pop(item["start"])
            run.done += 1
            if refs:
                run.references.append(refs)
                if len(run.scope) > 1:
                    snap = self._segment_snapshot_for_start(live_a)
                    if snap:
                        self._record_prompt_references(
                            knowledge.PromptReferenceRecord(
                                scope="segment",
                                segment_index=snap[0],
                                entry_kind="translation",
                                translation_kind=item["kind"],
                                references=refs,
                                request_id=run.request_id,
                                source_text=snap[1],
                                target_text=snap[2],
                                document_revision=None,
                            )
                        )
            run.kind = item["kind"]
            return (
                target_edited
                or (changed and not run.rescoped)
                or run.authorized != self._memory_authorized()
                or run.memory != self.host.precedents_selected()
            )

    async def _wait_for_composition(self):
        wait = getattr(self.host, "wait_for_composition", None)
        if wait is not None:
            await wait()

    async def run_translation(self, run: Translation) -> None:
        sent_doc: DocumentText | None = None
        req_active = False
        req_landed = 0
        req_skipped = False
        empty_skips = 0

        def settle_request() -> None:
            nonlocal req_active, empty_skips
            if not req_active:
                return
            req_active = False
            self._check_destination(run)
            if req_landed > 0:
                empty_skips = 0
            elif req_skipped:
                empty_skips += 1
                if empty_skips >= 2:
                    if not self._plan(run).pending:
                        raise _NothingLeft()
                    raise ClientError("destination_changed")

        async def prepare() -> dict:
            nonlocal sent_doc, req_active, req_landed, req_skipped
            settle_request()
            req_landed = 0
            req_skipped = False
            sent_doc, body = await self._prepare(run)
            req_active = True
            return body

        async def receive(event, item):
            nonlocal req_landed, req_skipped
            if event == "segment":
                await self._wait_for_composition()
            assert sent_doc is not None
            outcome = self._receive(run, sent_doc, event, item)
            if outcome == "replan":
                req_skipped = True
                return "replan"
            if outcome == "skipped":
                req_skipped = True
                return False
            if event == "segment":
                req_landed += 1
            return bool(outcome)

        def capabilities_changed(caps):
            self._capabilities = caps
            self._set_capabilities(caps)

        try:
            if run.probed and getattr(self._api_client, "core_down", False):
                raise ClientError(ERROR_CORE_DISCONNECTED)
            while True:
                await self._api_client.translate_document(
                    prepare,
                    receive,
                    capabilities_changed=capabilities_changed,
                )
                if run.generation != self.translate_generation:
                    return
                if run.segment is not None or run.replacement is not None:
                    break
                await self._wait_for_composition()
                if run.generation != self.translate_generation:
                    return
                settle_request()
                if not self._plan(run).pending:
                    break
                if not req_landed and not req_skipped:
                    break
        except _NothingLeft:
            pass
        except ClientError as exc:
            if run.generation != self.translate_generation:
                return
            if exc.code == "write_rejected":
                getattr(self.host, "show_translation_preview", lambda _: None)(None)
                self.translate_task = None
                self.stop_translation()
                self.host.report_status(strings.MANUSCRIPT_EDIT_REJECTED)
                return
            if exc.code == "destination_changed" or (
                run.segment is None and run.replacement is None and asked(self._edits.ownership, run.mark)
            ):
                self.translate_task = None
                self._stop_changed()
                return
            reason = exc.message
            if self._is_direct_llm_unconfigured(exc):
                self._notify_llm_not_configured()
                reason = strings.DIRECT_LLM_MISSING_KEY_STATUS
            paused = exc.code in QUOTA_CODES or exc.code == ERROR_CANCELLED
            self.translation_stopped(run, "paused" if paused else "failed", reason, quota=exc.code in QUOTA_CODES)
            return
        finally:
            if run.generation == self.translate_generation:
                getattr(self.host, "show_translation_preview", lambda _: None)(None)
        if run.generation != self.translate_generation:
            return
        self.translate_task = self.translate_run = None
        self.translate_state = TRANSLATION_IDLE
        if (
            run.done
            and not blank(self._edits.payload["source"])
            and self._include_prompt_references()
            and len(run.scope) == 1
        ):
            snap = self._segment_snapshot_for_start(run.segment)
            self._record_prompt_references(
                knowledge.PromptReferenceRecord(
                    scope="segment" if snap else "document",
                    segment_index=snap[0] if snap else None,
                    entry_kind="translation",
                    translation_kind=run.kind,
                    references=knowledge.merge_prompt_references(run.references) if run.references else None,
                    request_id=run.request_id,
                    source_text=snap[1] if snap else self._edits.payload["source"],
                    target_text=snap[2] if snap else self._edits.payload["target"],
                    document_revision=None if snap else self._edits.document_revision,
                )
            )
        await self._wait_for_composition()
        if run.generation != self.translate_generation:
            return
        planned = self._plan(run)
        # What was said of changed or mixed lines before the run may no longer hold.
        before = (n for n in run.notices if n.kind not in ("changed", "rewrite", "mixed"))
        notices = list(dict.fromkeys((*before, *planned.notices)))
        pairs = self._alignment.current_pairs(self._edits.payload)
        mismatched = sum(p.status == STATUS_NEEDS_MANUAL_SPLIT for p in pairs)
        live_source = self._edits.payload["source"]
        left = (
            [(slot.start, slot.end) for slot in planned.pending]
            if run.segment is None and run.replacement is None
            else [part for a, b in run.scope for part in _within(planned.pending, live_source, a, b)]
        )
        if left:
            start, end = left[0]
            first = end - len(live_source[start:end].lstrip())
            self.host.report_status(
                strings.MANUSCRIPT_TRANSLATE_LEFT.format(line=_line(live_source, first)) + _note(notices))
            self._translation_ui()
        elif blank(live_source) or planned.short or (not run.done and not run.tm_reused):
            self.host.report_status(_note(notices))
            self._translation_ui()
        else:
            self._report_complete(mismatched, notices)
            if run.retranslate and run.segment is not None and not mismatched:
                self.host.report_status(strings.MANUSCRIPT_RETRANSLATED + _note(notices))
        if run.tm_reused and not blank(live_source):
            started = self._start_structure_check(restart=True)
            summary = self._record_tm_summary(
                reused=run.tm_reused,
                translated=run.done,
                model_calls=run.tm_model_calls,
                terms_rev=run.tm_revision,
                game_ver=run.tm_game_version,
                l1_started=started,
                pairs=pairs,
            )
            self.host.report_status(summary + _note(notices))
            if started:
                self._note_structure_progress(summary)

    def _is_direct_llm_unconfigured(self, exc: ClientError) -> bool:
        if exc.code != ERROR_LLM_UNAVAILABLE:
            return False
        checker = getattr(self._api_client, "has_llm_configured", None)
        return callable(checker) and not checker()

    def _notify_llm_not_configured(self) -> None:
        notifier = getattr(self.host, "report_llm_not_configured", None)
        if callable(notifier):
            notifier(strings.DIRECT_LLM_MISSING_KEY_BANNER)

    def translation_done(self, run: Translation) -> None:
        if run.generation == self.translate_generation and self.translate_state in ("waiting", "retrying"):
            self.translation_stopped(run, "failed", strings.ERROR_MSG_UNKNOWN)
        self._translation_ui()

    def translation_basis_unchanged(self, run: Translation) -> bool:
        payload = self._edits.payload
        return (
            payload["source"] == run.source
            and payload["direction"] == run.direction
            and payload["target"] == run.target
            and (run.alignments is _UNSET or payload["alignments"] == run.alignments)
        )

    def translation_stopped(
        self,
        run: Translation | None,
        state: str,
        reason: str = "",
        *,
        quota: bool = False,
    ) -> None:
        if run is None:
            self.translate_task = None
            self.provenance_task = None
            self.translate_run = None
            self.translate_state, self.translate_status = TRANSLATION_IDLE, ""
            self.host.report_status(strings.MANUSCRIPT_TRANSLATE_PROVENANCE_CANCELLED)
            self._translation_ui()
            return
        self.translate_task = None
        show = getattr(self.host, "show_translation_preview", None) or (lambda _draft: None)
        payload = self._edits.payload
        if run.segment is not None or run.replacement is not None:
            invalidated = not self.translation_basis_unchanged(run)
        else:
            invalidated = payload["direction"] != run.direction
            if not invalidated and (payload["source"] != run.source or payload["target"] != run.target):
                run.source = payload["source"]
                run.target = payload["target"]
                run.rescoped = True
            if not invalidated:
                run.alignments = copy.deepcopy(payload["alignments"])
        if invalidated:
            show(None)
            self.translate_run, self.translate_state = None, TRANSLATION_IDLE
            self.host.report_status(strings.MANUSCRIPT_TRANSLATE_CHANGED)
            self._translation_ui()
            return
        segment = run.segment is not None
        show(None)  # the run is over: what the reader chose during it is forgotten
        if state == "failed" and segment and not run.done:
            template = (strings.MANUSCRIPT_RETRANSLATE_FAILED if run.retranslate
                        else strings.MANUSCRIPT_TRANSLATE_SEGMENT_EMPTY_FAILED)
            text = template.format(reason=reason)
        elif state == "failed" and not run.count:
            text = reason
        elif state == "failed":
            text = (
                strings.MANUSCRIPT_TRANSLATE_SEGMENT_FAILED if segment else strings.MANUSCRIPT_TRANSLATE_FAILED
            ).format(index=run.done + 1, total=run.count, done=run.done, reason=reason)
        else:
            if segment:
                template = (
                    strings.MANUSCRIPT_TRANSLATE_SEGMENT_QUOTA if quota else strings.MANUSCRIPT_TRANSLATE_SEGMENT_PAUSED
                )
            else:
                template = strings.MANUSCRIPT_TRANSLATE_QUOTA if quota else strings.MANUSCRIPT_TRANSLATE_PAUSED
            text = template.format(done=run.done, total=run.count)
        text += _note(run.notices)
        self.translate_run, self.translate_state, self.translate_status = run, state, text
        self.host.report_status(text)
        self._translation_ui()
