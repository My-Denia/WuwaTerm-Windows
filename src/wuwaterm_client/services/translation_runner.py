"""Pure-Python translation execution runner with TM incremental prefill (no Qt, no HTTP).

Owns whole-manuscript translation, partial-prefix continuation, single-segment
translation/retranslation, dictionary-identity provenance probing before reuse,
and trusted translation-memory prefill transactions.
"""
from __future__ import annotations

import asyncio
import copy
from math import ceil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from .. import knowledge, strings
from .. import semantic_session as sessions
from .. import translation_memory as tm
from ..document.alignment_state import AlignmentState
from ..document.edit_store import DocumentEditStore
from ..document_edits import (
    MAX_SPAN_SCALARS,
    AlignmentRemap,
    build_target_fill_transaction,
    Receipt,
    remap_for_target_fill,
    remap_splice,
)
from ..errors import ERROR_CANCELLED, ERROR_CORE_DISCONNECTED, ERROR_LLM_UNAVAILABLE, ClientError
from ..manuscript import valid_alignments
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


def blank(text: str) -> bool:
    return all(char in WHITESPACE for char in text)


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
    append_start: int | None = None
    append_prefix: str = ""
    retranslate: bool = False
    replacement: tuple[int, int] | None = None
    revision: int = 0
    authorized: bool = False
    memory: bool = False
    undo_serial: int | None = None
    completed: tuple[tuple[int, int], ...] = ()
    examples: dict[str, list[dict]] = field(default_factory=dict)
    example_basis: tuple | None = None
    probed: bool = False
    tm_reused: int = 0
    tm_revision: str | None = None
    tm_game_version: str | None = None
    tm_model_calls: int = 0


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
        self.translate_task: asyncio.Task | None = None
        self.provenance_task: asyncio.Task | None = None
        self.translate_state = TRANSLATION_IDLE
        self.translate_run: Translation | None = None
        self.translate_status = ""
        self.translation_withdrawn = False
        self.last_tm_translation_summary: dict[str, Any] | None = None
        # The two texts the last partial-prefix answer was computed from, and that
        # answer (see resumable_partial_prefix): identity-compared, never mutated.
        self._partial_prefix_cache: tuple[str, str, Any] | None = None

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

    def resumable_partial_prefix(self) -> tuple[int, int, str] | None:
        payload = self._edits.payload
        source, target = payload["source"], payload["target"]
        if payload["alignments"] is not None or blank(source) or blank(target):
            return None
        # Both the button's label and the offer's text ask this about the same
        # payload in one refresh, and it pairs the whole document: two paragraph
        # scans per side. The answer follows from the two texts, so it is kept
        # while they are the texts that produced it.
        stored = self._partial_prefix_cache
        if stored is not None and stored[0] is source and stored[1] is target:
            return stored[2]
        result = self._compute_partial_prefix(source, target)
        self._partial_prefix_cache = (source, target, result)
        return result

    def _compute_partial_prefix(
        self, source: str, target: str,
    ) -> tuple[int, int, str] | None:
        payload = self._edits.payload
        if len(source) <= SEGMENT_LIMIT:
            return None
        if any(p.status == STATUS_UNTRANSLATED for p in self._alignment.current_pairs(payload)):
            return None
        s_paras = seg_paragraph_ranges(source)
        t_paras = seg_paragraph_ranges(target)
        if not (1 <= len(t_paras) < len(s_paras)):
            return None
        prefix_count = len(t_paras)
        tail_start = s_paras[prefix_count][0]
        _, s_prev_ce = seg_core(source, *s_paras[prefix_count - 1])
        _, t_last_ce = seg_core(target, *t_paras[-1])
        sep = source[s_prev_ce:tail_start]
        if target[t_last_ce:] == sep:
            append_start = len(target)
            append_prefix = ""
        else:
            append_start = t_last_ce
            append_prefix = sep
        return tail_start, append_start, append_prefix

    def _receipt_gaps(self, *, adopt=False) -> list[tuple[int, int]] | None:
        """Pair hand-written paragraphs only within their own source gap."""
        p = self._edits.payload
        source, target = p["source"], p["target"]
        if any(r.needs_alignment for r in self._edits.receipts):
            return None
        gaps, manual = [], []
        prev = None
        for following in [*self._edits.receipts, None]:
            a, x = (prev.end, prev.right) if prev else (0, 0)
            b, y = (following.start, following.left) if following else (len(source), len(target))
            if prev and not prev.open_end:
                if "\n" not in source[a-1:a]:
                    newline = source.find("\n", a, b)
                    a = b if newline < 0 else newline + 1
                while a < b and source[a] in "\r\n":
                    a += 1
            if following and not following.open_start and "\n" not in source[b:b+1]:
                newline = source.rfind("\n", a, b)
                b = a if newline < 0 else newline + 1
            prev = following
            if blank(source[a:b]):
                continue
            if not blank(target[x:y]):
                sources = seg_paragraph_ranges(source[a:b])
                targets = seg_paragraph_ranges(target[x:y])
                if len(targets) > len(sources):
                    return None
                for (lo, hi), (left, right) in zip(sources, targets):
                    manual.append(Receipt(a+lo, a+hi, x+left, x+right))
                a += sources[len(targets)-1][1]
            if not blank(source[a:b]):
                gaps.append((a, b))
        if adopt and manual:
            self._edits.receipts = sorted(self._edits.receipts + manual, key=lambda r: r.start)
        return gaps

    def has_resumable_remainder(self) -> bool:
        if self.translating():
            return False
        payload = self._edits.payload
        if blank(payload["source"]) or blank(payload["target"]):
            return False
        if self._edits.had_receipts and not payload["alignments"]:
            return bool(self._receipt_gaps())
        if self.translation_withdrawn:
            return False
        return any(p.status == STATUS_UNTRANSLATED for p in self._alignment.current_pairs(payload)) or (
            self.resumable_partial_prefix() is not None
        )

    def withdraw_translation_offer(self) -> str | None:
        if self.translate_state in TRANSLATION_RESUMABLE and self.resumable() is None:
            previous = self.translate_status
            self.translate_run, self.translate_state = None, TRANSLATION_IDLE
            self.translation_withdrawn = not self._edits.had_receipts
            return previous
        return None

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

    def _apply_tm_fill_transaction(
        self,
        raw_target: str,
        alignments: list[dict[str, Any]] | None,
        fills: Sequence[tuple[int, int, str, int, int]],
    ) -> bool:
        current, edits, combined_remap = build_target_fill_transaction(
            self._edits.payload["source"],
            raw_target,
            copy.deepcopy(alignments),
            fills,
            whitespace=WHITESPACE,
            separate_paragraphs=True,
        )
        multi = getattr(self.host, "apply_target_edits", None)
        if callable(multi):
            return bool(multi(current, edits, remap=combined_remap))
        if len(edits) == 1:
            return self.host.apply_target_write(current, edits[0], remap=combined_remap)
        value = self._edits.draft_snapshot()
        value["target"] = current
        value["alignments"] = combined_remap.alignments
        outcome = self._edits.apply_edit(value, edits=edits, remap=combined_remap)
        return outcome.committed

    def _prefill_from_translation_memory(self, terms_rev: str, game_ver: str | None) -> tuple[bool, int]:
        memory = self.translation_memory
        if memory is None or not memory.usable:
            return False, 0
        payload = self._edits.payload
        source, target, direction = payload["source"], payload["target"], payload["direction"]
        if blank(source):
            return False, 0
        try:
            if payload["alignments"] is not None:
                pairs = self._alignment.current_pairs(payload)
                if not pairs:
                    return False, 0
                sources = [source[p.source.core_start:p.source.core_end] for p in pairs]
                classes = self.classify_tm_sources(sources, direction, terms_rev, game_ver)
                fills: list[tuple[int, int, str, int, int]] = []
                for p, item in zip(pairs, classes):
                    if p.status != STATUS_UNTRANSLATED:
                        continue
                    if item is None or item.status != tm.TM_STATUS_CONTEXT_EXACT_FRESH or item.match is None:
                        continue
                    text = item.match.entry.target_text
                    if text.strip():
                        fills.append((p.target.core_start, p.target.core_end, text, p.source.start, p.source.end))
                if not fills:
                    return False, 0
                fills.sort(key=lambda item: (item[0], item[1], item[3], item[4]))
                if not self._apply_tm_fill_transaction(target, payload["alignments"], fills):
                    return True, 0
                return False, len(fills)

            if blank(target):
                para_ranges = seg_paragraph_ranges(source)
                if not para_ranges:
                    return False, 0
                para_cores = [seg_core(source, ps, pe) for ps, pe in para_ranges]
                sources = [source[cs:ce] for cs, ce in para_cores]
                classes = self.classify_tm_sources(sources, direction, terms_rev, game_ver)
                matched = [
                    i
                    for i, item in enumerate(classes)
                    if item is not None
                    and item.status == tm.TM_STATUS_CONTEXT_EXACT_FRESH
                    and item.match is not None
                    and item.match.entry.target_text.strip()
                ]
                if not matched:
                    return False, 0
                if len(para_cores) > 64:
                    if len(matched) == len(para_cores):
                        changed = "\n\n".join(classes[i].match.entry.target_text for i in matched)  # type: ignore[union-attr]
                        ok = self.host.apply_target_write(
                            changed, ("target", 0, 0, len(changed)), remap=AlignmentRemap(None),
                            clear_protection=True,
                        )
                        return (not ok), (len(matched) if ok else 0)
                    return False, 0
                align_cores = [(cs, ce) for cs, ce in para_cores if 0 < ce - cs <= MAX_SPAN_SCALARS]
                base_alignments = [
                    {"source": {"start": cs, "end": ce, "text": source[cs:ce]}, "target": None}
                    for cs, ce in align_cores
                ]
                fills = [
                    (0, 0, classes[i].match.entry.target_text, para_cores[i][0], para_cores[i][1])  # type: ignore[union-attr]
                    for i in matched
                ]
                if not self._apply_tm_fill_transaction("", base_alignments, fills):
                    return True, 0
                return False, len(fills)

            partial = self.resumable_partial_prefix()
            if partial is not None:
                s_paras = seg_paragraph_ranges(source)
                t_paras = seg_paragraph_ranges(target)
                if not (1 <= len(t_paras) < len(s_paras)) or len(s_paras) > 64:
                    return False, 0
                s_cores = [seg_core(source, ps, pe) for ps, pe in s_paras]
                t_cores = [seg_core(target, ps, pe) for ps, pe in t_paras]
                if any(ce - cs > MAX_SPAN_SCALARS for cs, ce in (*s_cores, *t_cores)):
                    return False, 0
                sources = [source[cs:ce] for cs, ce in s_cores]
                classes = self.classify_tm_sources(sources, direction, terms_rev, game_ver)
                matched = [
                    i
                    for i in range(len(t_cores), len(s_cores))
                    if classes[i] is not None
                    and classes[i].status == tm.TM_STATUS_CONTEXT_EXACT_FRESH  # type: ignore[union-attr]
                    and classes[i].match is not None
                    and classes[i].match.entry.target_text.strip()  # type: ignore[union-attr]
                ]
                if not matched:
                    return False, 0
                base_alignments = [
                    {
                        "source": {"start": cs, "end": ce, "text": source[cs:ce]},
                        "target": {"start": tcs, "end": tce, "text": target[tcs:tce]},
                    }
                    for (cs, ce), (tcs, tce) in zip(s_cores[: len(t_cores)], t_cores, strict=True)
                ] + [
                    {"source": {"start": cs, "end": ce, "text": source[cs:ce]}, "target": None}
                    for cs, ce in s_cores[len(t_cores) :]
                ]
                insert_at = t_cores[-1][1]
                fills = [
                    (insert_at, insert_at, classes[i].match.entry.target_text, s_cores[i][0], s_cores[i][1])  # type: ignore[union-attr]
                    for i in matched
                ]
                if not self._apply_tm_fill_transaction(target, base_alignments, fills):
                    return True, 0
                return False, len(fills)
        except (tm.TmError, OSError):
            return False, 0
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
        if single_segment or (self._edits.had_receipts and not self._edits.payload["alignments"]):
            return False
        memory = self.translation_memory
        if memory is None or not memory.usable:
            return False
        if not self.client_configured():
            return False
        if not (blank(self._edits.payload["target"]) or not self.translation_withdrawn):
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
        payload = self._edits.payload
        source, target, direction = payload["source"], payload["target"], payload["direction"]
        cursor, pair, _wanted = self._resume_for_press()

        partial_tail = None
        batch_spans: list[tuple[int, int]] = []
        retranslate_pair = None
        tm_reused = 0
        tm_revision: str | None = None
        tm_game_version: str | None = None
        if (cursor is None and not single_segment and self._edits.had_receipts
                and not payload["alignments"]):
            gaps = self._receipt_gaps(adopt=True)
            if not gaps:
                self.host.report_status(strings.MANUSCRIPT_TRANSLATE_ONLY_BLANK if gaps == []
                                        else strings.MANUSCRIPT_SEGMENT_HINT[STATUS_NEEDS_MANUAL_SPLIT])
                return
            self.stop_translation()
            self._launch(Translation(self.translate_generation, source, direction, target, scope=gaps, probed=probed))
            return
        if cursor is None and not single_segment and (blank(target) or not self.translation_withdrawn):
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

        if tm_reused > 0:
            self.stop_translation()
            self.translation_withdrawn = False
            pairs = self._alignment.current_pairs(payload)
            remaining = [p for p in pairs if p.status == STATUS_UNTRANSLATED]
            if not remaining:
                mismatched = sum(1 for p in pairs if p.status == STATUS_NEEDS_MANUAL_SPLIT)
                self.host.report_translation_complete(mismatched)
                l1_started = self._start_structure_check(restart=True)
                summary_text = self._record_tm_summary(
                    reused=tm_reused,
                    translated=0,
                    model_calls=0,
                    terms_rev=tm_revision,
                    game_ver=tm_game_version,
                    l1_started=l1_started,
                    pairs=pairs,
                )
                self.host.report_status(summary_text)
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
                return
            pair = remaining[0]
            batch_spans = [(p.source.core_start, p.source.core_end) for p in remaining]
        elif cursor is None and blank(target) and not single_segment:
            self.translation_withdrawn = False
        elif cursor is None:
            selected = self.host.selected_segment()
            pairs = self._alignment.current_pairs(payload)
            if single_segment:
                if selected is not None and selected.status == STATUS_UNTRANSLATED:
                    pair = selected
                elif (
                    selected is not None
                    and selected.status == STATUS_READY
                    and not selected.hard_cut
                    and 0 < selected.source.core_end - selected.source.core_start <= SEGMENT_LIMIT
                ):
                    retranslate_pair = selected
                else:
                    self.host.report_status(strings.MANUSCRIPT_TRANSLATE_ONLY_BLANK)
                    return
            else:
                if self.translation_withdrawn:
                    self.host.report_status(strings.MANUSCRIPT_TRANSLATE_ONLY_BLANK)
                    return
                untranslated = [p for p in pairs if p.status == STATUS_UNTRANSLATED]
                if untranslated:
                    pair = untranslated[0]
                    batch_spans = [(p.source.core_start, p.source.core_end) for p in untranslated]
                else:
                    partial_tail = self.resumable_partial_prefix()
                    if partial_tail is None:
                        self.host.report_status(strings.MANUSCRIPT_TRANSLATE_ONLY_BLANK)
                        return

        if retranslate_pair is not None:
            self.retranslate_segment(retranslate_pair)
            return

        retry = cursor is not None and self.translate_state == "failed"
        if tm_reused == 0:
            self.stop_translation()
            self.translation_withdrawn = False
        if cursor is not None:
            self._launch(replace(cursor, generation=self.translate_generation, retry=retry, undo_serial=None, probed=False,
                                 examples={}, example_basis=None))
            return
        run = Translation(self.translate_generation, source, direction, target,
                          probed=probed, tm_reused=tm_reused, tm_revision=tm_revision, tm_game_version=tm_game_version)
        if partial_tail:
            tail, run.append_start, run.append_prefix = partial_tail
            run.scope = [(tail, len(source))]
        elif batch_spans:
            run.scope = batch_spans
        elif pair:
            run.segment = pair.source.core_start
            run.scope = [(run.segment, pair.source.core_end)]
        else:
            run.scope = [(0, len(source))]
        self._launch(run)

    def _launch(self, run: Translation) -> None:
        self._edits.receipts = self._history(run)
        self._edits.had_receipts |= bool(self._edits.receipts)
        run.completed = self._completed_spans()
        self.translate_run = run
        self.translate_state = "retrying" if run.retry else "waiting"
        self.translate_task = asyncio.ensure_future(self.run_translation(run))
        self.translate_task.add_done_callback(lambda _task: self.translation_done(run))
        self._translation_ui()

    def translate_range(self, start: int, end: int) -> None:
        """An explicit replacement requires an unambiguous destination."""
        self.sync_edits()
        p = self._edits.payload
        source, target = p["source"], p["target"]
        if len(source) > 200_000:
            self.host.report_status(ClientError("document_too_long").message)
            return
        if p.get("paragraph_protection"):
            self.host.report_status("稿件里有受保护的段落，请先解除保护再重译。")
            return
        if not 0 <= start < end <= len(source):
            return
        run = Translation(0, source, p["direction"], target, scope=[(start, end)])
        history = self._history(run)
        if (start, end) == (0, len(source)):
            run.replacement = (0, len(target))
        elif not blank(target):
            inside = [r for r in history if r.start < end and r.end > start]
            if inside:
                if seg_core(source, inside[0].start, inside[-1].end) != seg_core(source, start, end):
                    self.host.report_status("请选中对应的完整原文段落再重译。")
                    return
                run.replacement = seg_core(target, inside[0].left, inside[-1].right)
            elif not history:
                self.host.report_status("请先确认原文和译文的对应位置。")
                return
        self.stop_translation()
        run.generation = self.translate_generation
        run.retranslate = run.replacement is not None
        self._launch(run)

    def retranslate_segment(self, pair=None):
        pair = pair or self.host.selected_segment()
        if pair is None or pair.status != STATUS_READY or pair.hard_cut:
            self.host.report_status(strings.MANUSCRIPT_TRANSLATE_ONLY_BLANK)
            return
        self.stop_translation()
        p = self._edits.payload
        a, b = pair.source.core_start, pair.source.core_end
        self._launch(
            Translation(
                self.translate_generation,
                p["source"],
                p["direction"],
                p["target"],
                segment=a,
                scope=[(a, b)],
                retranslate=True,
                replacement=(pair.target.core_start, pair.target.core_end),
            )
        )

    def _history(self, run: Translation) -> list[Receipt]:
        p = self._edits.payload
        if run.done or (self._edits.had_receipts and not run.tm_reused and not p["alignments"]):
            return list(self._edits.receipts)
        if blank(run.target):
            return []
        if p["alignments"]:
            return [
                Receipt(x["source"]["start"], x["source"]["end"], x["target"]["start"], x["target"]["end"])
                for x in p["alignments"]
                if x["target"]
            ]
        sources = seg_paragraph_ranges(run.source)
        targets = seg_paragraph_ranges(run.target)
        if len(targets) <= len(sources):
            return [Receipt(a, b, x, y) for (a, b), (x, y) in zip(sources, targets)]
        return [
            Receipt(pair.source.core_start, pair.source.core_end, pair.target.core_start, pair.target.core_end)
            for pair in self._alignment.current_pairs(p)
            if pair.status == STATUS_READY
        ]

    def sync_edits(self) -> None:
        p = self._edits.payload
        run = self.translate_run
        if (
            run
            and self.translating()
            and not self._edits.writing_translation
            and (
                (p["source"], p["direction"]) != (run.source, run.direction)
                or (run.authorized and not self._memory_authorized())
                or (run.memory and not self.host.precedents_selected())
            )
        ):
            self.stop_translation()
            self.host.report_status(strings.MANUSCRIPT_TRANSLATE_CHANGED)
            getattr(self.host, "show_translation_preview", lambda _: None)(None)

    def _completed_spans(self):
        return tuple((r.start, r.end) for r in self._edits.receipts)

    def _completed_intact(self, run):
        if not run.completed or self._completed_spans() != run.completed:
            return False
        # Text outside a receipt can be a hand-filled gap, including a
        # memory adoption. Never append another translation to it.
        target = self._edits.payload["target"]
        left = 0
        for r in self._edits.receipts:
            if not blank(target[left:r.left]):
                return False
            left = r.right
        return blank(target[left:])

    def _refresh_target(self, run):
        target = self._edits.payload["target"]
        if target == run.target and (run.revision == self._edits.document_revision or self._completed_spans() == run.completed):
            return
        if run.replacement or not self._completed_intact(run):
            raise ClientError("destination_changed")
        if run.append_start is not None:
            run.append_start += len(target) - len(run.target)
        run.target = target

    def alignments_for_save(self) -> list[dict] | None:
        self.sync_edits()
        p = self._edits.payload
        if p["alignments"] is not None or not self._edits.receipts or len(self._edits.receipts) > 64:
            return p["alignments"]
        source, target = p["source"], p["target"]
        pairs = []
        previous = 0
        inferable = True
        for r in self._edits.receipts:
            a, b = seg_core(source, r.start, r.end)
            x, y = seg_core(target, r.left, r.right)
            if (
                source[previous:a].strip()
                or (len(seg_paragraph_ranges(source[a:b])) != len(seg_paragraph_ranges(target[x:y])))
                or (b < len(source) and source[b : r.end].count("\n") == 0 and not source[b:].startswith("\n"))
            ):
                inferable = False
            previous = r.end
            pairs.append(
                dict(source=dict(start=a, end=b, text=source[a:b]), target=dict(start=x, end=y, text=target[x:y]))
            )
        if not inferable and valid_alignments(pairs, source, target):
            return pairs
        return None

    async def _prepare(self, run: Translation, doc: DocumentText) -> dict:
        while True:
            body = self._document_body(run, doc)
            if not run.authorized:
                return body
            entries = self._termbase_entries()
            memory = self.translation_memory
            provenance = self._tm_provenance()
            await asyncio.to_thread(self._personal_references, run, doc, body, entries, memory, provenance)
            self.sync_edits()
            if run.generation != self.translate_generation:
                raise ClientError(ERROR_CANCELLED)
            if (run.revision == self._edits.document_revision and self._memory_authorized()
                    and run.memory == self.host.precedents_selected()):
                return body

    def _document_body(self, run: Translation, doc: DocumentText) -> dict:
        self.sync_edits()
        if run.generation != self.translate_generation:
            raise ClientError(ERROR_CANCELLED)
        p = self._edits.payload
        self._refresh_target(run)
        run.revision = self._edits.document_revision
        run.authorized = self._memory_authorized()
        run.memory = self.host.precedents_selected()
        scope = [
            dict(start=doc.offset(a), end=doc.offset(b)) for a, b in run.scope if doc.offset(a) < doc.offset(b)
        ]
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
        for r in self._edits.receipts:
            if run.replacement and r.start < run.scope[0][1] and r.end > run.scope[0][0]:
                continue
            a, b = doc.offset(r.start), doc.offset(r.end)
            if a >= b:
                continue
            item = dict(start=a, end=b, origin="human" if r.human else "machine")
            text = r.baseline if not r.human else visible(run.target[r.left : r.right]).strip()
            history.append((item, text))
            if run.memory:
                item.update(
                    target=text, refs=[ref for ref in r.refs if run.authorized or ref["kind"] != "user_glossary"]
                )
                if r.human and r.baseline is not None:
                    item["baseline"] = r.baseline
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
                    if doc.source[item["end"] : pos].strip():
                        break
                    item["target"] = text
                    pos = item["start"]
        return body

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
        for start, end in seg_paragraph_ranges(run.source):
            if run.generation != self.translate_generation:
                return
            a, b = seg_core(run.source, start, end)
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

    def _destination(self, run, a, b):
        if run.replacement is not None:
            return (*run.replacement, "", "")
        if not self._edits.receipts and blank(run.target):
            return 0, len(run.target), "", ""
        prev = next((r for r in reversed(self._edits.receipts) if r.end <= a), None)
        after = next((r for r in self._edits.receipts if r.start >= b), None)
        if run.append_start is not None:
            return run.append_start, len(run.target), run.append_prefix, ""
        if prev and prev.end == a:
            pos = prev.right
        elif after:
            pos = after.left
        else:
            pos = len(run.target)
        # Within a single scope Core supplies the exact separator, even
        # when a later unit arrives first. Only editor gaps need separators.
        lo, hi = next((lo, hi) for lo, hi in run.scope if lo <= a and b <= hi)
        adjacent_left = prev and (prev.end == a or prev.start >= lo)
        adjacent_right = after and (after.start == b or after.end <= hi)
        left = "\n\n" if not adjacent_left and pos and run.target[pos - 1] not in WHITESPACE else ""
        if prev and pos and run.target[pos - 1] not in WHITESPACE:
            raw = run.source[prev.start:a]
            separator = raw[len(raw.rstrip()):]
            if "\n" in separator:
                left = separator
        right = (
            "\n\n" if not adjacent_right and pos < len(run.target) and run.target[pos] not in WHITESPACE else ""
        )
        if right and run.source[b - 1] in WHITESPACE:
            right = ""
        # A cleared line may still own its trailing separator. Reuse it
        # rather than inserting a second blank line beside the translation.
        if after and after.left == pos and b == after.start:
            raw = run.source[a:b]
            suffix = raw[len(raw.rstrip()):]
            cut = pos - len(suffix)
            if suffix and cut >= 0 and run.target[cut:pos] == suffix and (
                not prev or (cut > prev.right and run.target[cut-1] in WHITESPACE)
            ):
                return cut, pos, "", ""
        return pos, pos, left, right

    def _receive(self, run: Translation, doc: DocumentText, event: str, item: dict) -> bool | None:
        if run.generation != self.translate_generation:
            raise ClientError(ERROR_CANCELLED)
        p = self._edits.payload
        if (p["source"], p["direction"]) != (run.source, run.direction):
            raise ClientError(ERROR_CANCELLED)
        if event == "start":
            run.count = run.done + item["remaining"]
            run.request_id = item["request_id"]
        elif event == "complete":
            run.tm_model_calls += item["usage"]["model_calls"]
            if item.get("reason") == "rate_limited" and item.get("retry_after", 0) > 0:
                self.host.report_status(strings.TRANSLATE_RETRY_AFTER.format(seconds=ceil(item["retry_after"])))
        elif event == "unit":
            run.units[item["start"]] = item
            template = strings.MANUSCRIPT_TRANSLATE_RETRYING if run.retry else strings.MANUSCRIPT_TRANSLATING
            self.host.report_status(template.format(index=run.done + 1, total=run.count))
        elif event in ("draft", "segment"):
            unit = run.units[item["start"]]
            a, b = doc.original(unit["start"]), doc.original(unit["end"])
            # A tag exactly on an editor boundary belongs to that scope,
            # even when the adjoining visible string is outside it.
            if doc.tags:
                lo, hi = next(
                    (x, y) for x, y in run.scope if doc.offset(x) <= unit["start"] and unit["end"] <= doc.offset(y)
                )
                a = lo if doc.offset(lo) == unit["start"] else a
                b = hi if doc.offset(hi) == unit["end"] else b
            changed = self._edits.document_revision != run.revision
            self._refresh_target(run)
            x, y, left, right = self._destination(run, a, b)
            show = getattr(self.host, "show_translation_preview", None)
            if event == "draft":
                if show:
                    show(
                        item["text"],
                        x,
                        y,
                        prefix=left + doc.source[unit["start"] : unit["core_start"]],
                        suffix=right,
                    )
                return
            refs, evidence = references(item, run.direction)
            added = doc.restore(item, start=a, end=b)
            inserted = left + added + right
            target = run.target[:x] + inserted + run.target[y:]
            edit = ("target", x, y, len(inserted))
            if run.replacement == (0, len(run.target)) and run.scope == [(0, len(run.source))]:
                remap = AlignmentRemap(None)
            elif x == y and added:
                remap = remap_for_target_fill(
                    p["alignments"],
                    run.source,
                    target,
                    a,
                    b,
                    x,
                    x + len(left),
                    x + len(left) + len(added),
                    len(inserted),
                )
            else:
                remap = remap_splice(p["alignments"], "target", run.source, target, x, y, len(inserted))
            self._edits.writing_translation = True
            self._edits.join_translation = run.undo_serial if not changed else None
            try:
                if not self.host.apply_target_write(target, edit, remap=remap):
                    raise ClientError("write_rejected")
            finally:
                self._edits.writing_translation = False
                self._edits.join_translation = None
            run.undo_serial = self._edits.history.top_serial() if target != run.target else None
            if run.replacement:
                lo, hi = run.scope[0]
                self._edits.receipts = [r for r in self._edits.receipts if r.end <= lo or r.start >= hi]
            delta = len(target) - len(run.target)
            moved = []
            for r in self._edits.receipts:
                if r.end <= a:
                    moved.append(replace(r, right=min(x, r.right)))
                elif r.start >= b:
                    moved.append(replace(r, left=r.left + delta, right=r.right + delta))
            open_start = a > 0 and "\n" not in run.source[a-1:a+1]
            open_end = b < len(run.source) and "\n" not in run.source[b-1:b+1]
            for i, r in enumerate(moved):
                if r.end == a:
                    moved[i] = replace(r, open_end=False)
                    open_start = False
                elif r.start == b:
                    moved[i] = replace(r, open_start=False)
                    open_end = False
            moved.append(Receipt(a, b, x + len(left), x + len(left) + len(added),
                                 False, item["text"], evidence, open_start, open_end))
            self._edits.receipts = sorted(moved, key=lambda r: r.start)
            self._edits.had_receipts = True
            run.target = target
            run.append_start = None
            run.replacement = None
            run.revision = self._edits.document_revision
            run.completed = self._completed_spans()
            run.units.pop(item["start"])
            run.done += 1
            if refs:
                run.references.append(refs)
                if len(run.scope) > 1:
                    snap = self._segment_snapshot_for_start(a)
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
                changed
                or run.authorized != self._memory_authorized()
                or run.memory != self.host.precedents_selected()
            )

    async def _wait_for_composition(self):
        wait = getattr(self.host, "wait_for_composition", None)
        if wait is not None:
            await wait()

    async def run_translation(self, run: Translation) -> None:
        doc = DocumentText(run.source)

        async def receive(event, item):
            if event == "segment":
                await self._wait_for_composition()
            return self._receive(run, doc, event, item)

        def capabilities_changed(caps):
            self._capabilities = caps
            self._set_capabilities(caps)

        try:
            if run.probed and getattr(self._api_client, "core_down", False):
                raise ClientError(ERROR_CORE_DISCONNECTED)
            await self._api_client.translate_document(
                lambda: self._prepare(run, doc),
                receive,
                capabilities_changed=capabilities_changed,
            )
        except ClientError as exc:
            if run.generation != self.translate_generation:
                return
            if exc.code in ("write_rejected", "destination_changed"):
                getattr(self.host, "show_translation_preview", lambda _: None)(None)
                self.translate_task = None
                self.stop_translation()
                self.host.report_status(
                    strings.MANUSCRIPT_EDIT_REJECTED
                    if exc.code == "write_rejected"
                    else strings.MANUSCRIPT_TRANSLATE_CHANGED
                )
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
        if self._include_prompt_references() and len(run.scope) == 1:
            snap = self._segment_snapshot_for_start(run.segment)
            self._record_prompt_references(
                knowledge.PromptReferenceRecord(
                    scope="segment" if snap else "document",
                    segment_index=snap[0] if snap else None,
                    entry_kind="translation",
                    translation_kind=run.kind,
                    references=knowledge.merge_prompt_references(run.references) if run.references else None,
                    request_id=run.request_id,
                    source_text=snap[1] if snap else run.source,
                    target_text=snap[2] if snap else run.target,
                    document_revision=None if snap else self._edits.document_revision,
                )
            )
        pairs = self._alignment.current_pairs(self._edits.payload)
        mismatched = sum(p.status == STATUS_NEEDS_MANUAL_SPLIT for p in pairs)
        self.host.report_translation_complete(mismatched)
        if run.retranslate and run.segment is not None and not mismatched:
            self.host.report_status(strings.MANUSCRIPT_RETRANSLATED)
        if run.tm_reused:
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
            self.host.report_status(summary)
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
        if not self.translation_basis_unchanged(run):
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
        self.translate_run, self.translate_state, self.translate_status = run, state, text
        self.host.report_status(text)
        self._translation_ui()
