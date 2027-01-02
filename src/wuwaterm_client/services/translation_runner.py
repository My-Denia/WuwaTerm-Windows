"""Pure-Python translation execution runner with TM incremental prefill (no Qt, no HTTP).

Owns whole-manuscript translation, continuation, single-segment
translation/retranslation, dictionary-identity provenance probing before reuse,
and trusted translation-memory prefill transactions. Which source a translated
character belongs to is decided only by ``document.ownership``.
"""
from __future__ import annotations

import asyncio
import itertools
import re
from bisect import bisect_right
from math import ceil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID, uuid4

from .. import knowledge, strings
from .. import semantic_session as sessions
from .. import translation_memory as tm
from ..document.edit_store import DocumentEditStore
from ..document.ownership import (
    Document,
    Notice,
    asked,
    edit as edit_ownership,
    land_over,
    mark,
    plan,
    translation_of,
)
from ..errors import ERROR_CANCELLED, ERROR_CORE_DISCONNECTED, ERROR_LLM_UNAVAILABLE, ClientError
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
from .streaming import DocumentText, pending_ranges, references, visible


TRANSLATION_RESUMABLE = ("paused", "failed")
TRANSLATION_IDLE = "idle"
TRANSLATION_PROBING = "probing"


def blank(text: str) -> bool:
    return all(char in WHITESPACE for char in text)


def _landing_text(raw: str, added: str) -> str:
    """``added``, the translation of the unit ``raw``, as the module takes it.

    Core starts a continuation on one line with a space. Keep it, past the
    source's own indentation: the module decides where it is written."""
    core = added.strip()
    return " " + core if added.removeprefix(raw[:len(raw) - len(raw.lstrip())]).startswith(" ") else core


def _within(slots: Sequence[Any], source: str, start: int, end: int) -> list[tuple[int, int]]:
    """The untranslated parts of source ``[start, end)``."""
    spans = [(max(slot.start, start), min(slot.end, end)) for slot in slots]
    return [(a, b) for a, b in spans if a < b and not blank(source[a:b])]


def _line(text: str, offset: int) -> int:
    return len(re.findall(r"\r\n|\r|\n", text[:offset])) + 1


# The hints that say a line is still waiting.
_WAITING_KINDS = ("blocked", "short", "ambiguous", "align")


def _note(notices: Sequence[Notice]) -> str:
    """Every hint of a press on one line; the first three in full, those about
    a line still waiting ahead of the rest."""
    ranked = sorted(notices, key=lambda notice: notice.kind not in _WAITING_KINDS)
    messages = list(dict.fromkeys(notice.message for notice in ranked))
    more = len(messages) - 3
    return "".join(messages[:3]) + (strings.MANUSCRIPT_TRANSLATE_MORE_NOTICES.format(count=more) if more > 0 else "")


class _NothingLeft(Exception):
    """The live manuscript no longer has anything pending for this run."""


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
    deliveries: list[knowledge.PromptReferenceRecord] = field(default_factory=list)
    request_id: str | None = None
    single_result: tuple[str, bool] | None = None
    # The request identity the pending source pieces carry.
    mark: int | None = None
    notices: list[Notice] = field(default_factory=list)
    spot: tuple | None = None
    # Whole-document replacement requires exactly this editor revision.
    # For a selection the live ticket can authorize a shift to a newer revision.
    replace_revision: object | None = None
    replacement_id: UUID | None = None
    staged: Document | None = None
    revision: int = 0
    authorized: bool = False
    memory: bool = False
    writes: set[object] = field(default_factory=set)
    rescoped: bool = False
    examples: dict[str, list[dict]] = field(default_factory=dict)
    example_basis: tuple | None = None
    probed: bool = False
    tm_reused: int = 0
    tm_revision: str | None = None
    tm_game_version: str | None = None
    tm_model_calls: int = 0
    state_key: tuple[Any, int] | None = None


class TranslationRunner:
    """Runs document translation, retranslation, continuation, and TM prefill."""

    def __init__(
        self,
        *,
        get_api_client: Callable[[], Any],
        host: Any,
        edits: DocumentEditStore,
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
        self.translation_memory = translation_memory
        self._tm_provenance = tm_provenance
        self._refresh_identity = refresh_identity
        self._set_capabilities = set_capabilities
        self._structure_known_unavailable = structure_known_unavailable
        self._start_structure_check = start_structure_check
        self._note_structure_progress = note_structure_progress

        self._capabilities: frozenset[str] = frozenset()
        self.translate_generation = 0

        # The step in which the person last said what is missing, and what was paired for it.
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

    def covers(self, start: int, end: int) -> bool:
        """Only advertise pending work inside the active request's ordered source ranges."""
        run = self.translate_run
        if run is None or run.rescoped or not self.translating():
            return False
        i = bisect_right(run.scope, (end,))
        return i > 0 and run.scope[i - 1][1] > start

    def stop_translation(self) -> None:
        if self.translate_run is not None:
            self._edits.end_group(self.translate_run)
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
        if run.staged and run.replace_revision is not self._edits.ownership.revision:
            return None
        return run if run.revision == self._edits.document_revision and self.translation_basis_unchanged(run) else None

    def has_resumable_remainder(self) -> bool:
        if self.translating():
            return False
        if not (self._edits.has_non_blank("source") and self._edits.has_non_blank("target")):
            return False
        return self._edits.ownership.resumable

    def withdraw_translation_offer(self) -> str | None:
        if self.translate_state in TRANSLATION_RESUMABLE and self.resumable() is None:
            previous = self.translate_status
            self.translate_run, self.translate_state = None, TRANSLATION_IDLE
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

    def _record_segment(self, run: Translation, start: int, kind: str, refs) -> None:
        doc = run.staged or self._edits.ownership
        found = doc.query("receipt", start=start)
        if found:
            record = knowledge.PromptReferenceRecord(
                scope="segment", receipt=found["receipt"], segment_index=found["index"],
                entry_kind="translation", translation_kind=kind, references=refs, request_id=run.request_id,
                source_text=doc.read_slice("source", *found["source"]),
                target_text=doc.read_slice("target", *found["target"]),
            )
            run.deliveries.append(record)
            if run.staged is None:
                self._record_prompt_references(record)

    def _termbase_entries(self) -> list[Mapping[str, Any]]:
        getter = getattr(self.host, "termbase_entries", None)
        if not callable(getter):
            return []
        try:
            entries = getter()
        except Exception:  # a broken local store must not stop a translation
            return []
        return [entry for entry in entries or () if isinstance(entry, Mapping)]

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

    def memory_offers(self, terms_rev: str | None, game_ver: str | None):
        """The panel and prefill use the same confirmed memory and neighbours."""
        memory = self.translation_memory
        assert memory is not None
        doc = self._edits.ownership
        units = self._edits.memory_units()
        spans = [tuple(u["source"]) for u in units]
        classes = tm.classify_manuscript(
            memory, [doc.read_slice("source", a, b) for a, b in spans],
            self._edits.meta("direction"), terms_rev, game_ver,
        )
        matches = [
            (span, None, item.match.entry.target_text)
            for unit, span, item in zip(units, spans, classes)
            if item is not None and item.status == tm.TM_STATUS_CONTEXT_EXACT_FRESH
            and item.match is not None and item.match.entry.target_text.strip()
            and unit["fillable"]
        ]
        return classes, matches

    def _prefill_from_translation_memory(self, terms_rev: str, game_ver: str | None) -> tuple[bool, int]:
        memory = self.translation_memory
        if memory is None or not memory.usable or not self._edits.ownership.resumable:
            return False, 0
        try:
            _, matches = self.memory_offers(terms_rev, game_ver)
            if not matches:
                return False, 0
            doc, edits = self._edits.fork().reuse(matches)
            ok = self.host.apply_target_edits(doc, edits)
            return (not ok), (len(matches) if ok else 0)
        except (tm.TmError, OSError, ValueError):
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
        if self._edits.ownership.text_len("source") > 200_000:
            self.host.report_status(ClientError("document_too_long").message)
            return
        if self._needs_dictionary_identity(single_segment=single_segment):
            self._launch_translation_after_identity()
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
        if not (not self._edits.has_non_blank("target") or self._edits.ownership.resumable):
            return False
        return self.resumable() is None

    def _launch_translation_after_identity(self) -> None:
        current = self.translate_task
        if current is not None and current is self.provenance_task and not current.done():
            return
        basis = self._edits.document_revision
        probe = asyncio.ensure_future(self._start_translation_after_identity(basis))
        self.provenance_task = probe
        self.translate_task = probe
        self.translate_state = TRANSLATION_PROBING
        self.host.report_status(strings.MANUSCRIPT_TRANSLATE_PROVENANCE)
        self._translation_ui()

    async def _start_translation_after_identity(self, basis: int) -> None:
        generation = self.translate_generation
        await self._refresh_identity()
        await self._wait_for_composition()
        if generation != self.translate_generation:
            return
        if self.provenance_task is asyncio.current_task():
            self.provenance_task = None
        if self.translate_task is asyncio.current_task():
            self.translate_task = None
        if self._edits.document_revision != basis:
            self.translate_run, self.translate_state = None, TRANSLATION_IDLE
            self.host.report_status(strings.MANUSCRIPT_TRANSLATE_CHANGED)
            self._translation_ui()
            return
        self._start_translation(probed=True)
        if self.translate_state == TRANSLATION_PROBING:
            self.translate_state = TRANSLATION_IDLE
            self._translation_ui()

    def _start_translation(self, *, single_segment: bool = False, probed: bool = False) -> None:
        # A resume belongs to this document revision. A sequential review
        # window may have no row for a moved occurrence.
        cursor = self.resumable()
        if cursor is not None:
            retry = self.translate_state == "failed"
            if cursor.replace_revision is not None and cursor.segment is not None:
                self.stop_translation()  # a refusal or a cancel must not leave this run on offer
                self._retranslate(*cursor.scope[0], segment=cursor.segment, retry=retry,
                                  attempt=cursor.replacement_id)
                self._translation_ui()
                return
            self.stop_translation()
            self._launch(replace(cursor, generation=self.translate_generation, retry=retry,
                                 writes=set(cursor.writes),
                                 probed=False, examples={}, example_basis=None, spot=None))
            return
        if self.translate_state in TRANSLATION_RESUMABLE:  # a resume that cannot resume is a fresh press
            self.stop_translation()
            self._translation_ui()
        if single_segment:
            self._translate_selected(probed)
            return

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
        planned = plan(self._edits.ownership, split=bool(self._edits.meta("format_envelope")))
        notices = planned.notices
        if not planned.pending and not tm_reused:
            self.host.report_status(_note(notices) or strings.MANUSCRIPT_TRANSLATE_ONLY_BLANK)
            return
        self.stop_translation()
        if not planned.pending:
            self._report_reused(tm_reused, tm_revision, tm_game_version, notices, complete=not planned.unresolved)
            return
        self._launch(Translation(
            self.translate_generation, source, direction, target,
            scope=[(slot.start, slot.end) for slot in planned.pending], notices=notices,
            probed=probed, tm_reused=tm_reused, tm_revision=tm_revision, tm_game_version=tm_game_version,
            state_key=self._state_key(self._edits.ownership),
        ))

    def _report_reused(self, reused: int, revision: str | None, game_version: str | None,
                       notices: Sequence[Notice], *, complete: bool = True) -> None:
        """Memory alone finished the manuscript."""
        pairs = self._edits.current_pairs()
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
                    document_revision=self._edits.document_revision,
                    state_rev=self._edits.ownership.state_rev,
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
        planned = plan(self._edits.ownership)
        scope = _within(planned.pending, payload["source"], start, end)
        if not scope:
            self.host.report_status(_note(planned.notices) or strings.MANUSCRIPT_TRANSLATE_ONLY_BLANK)
            return
        self.stop_translation()
        self._launch(Translation(
            self.translate_generation, payload["source"], payload["direction"], payload["target"],
            segment=start, scope=scope, notices=list(planned.notices), probed=probed,
            state_key=self._state_key(self._edits.ownership),
        ))

    def _launch(self, run: Translation) -> None:
        self.translate_run = run
        self.translate_state = "retrying" if run.retry else "waiting"
        self.translate_task = asyncio.ensure_future(self.run_translation(run))
        self.translate_task.add_done_callback(lambda _task: self.translation_done(run))
        self._translation_ui()

    def translate_range(self, start: int, end: int, *, whole: bool = False) -> None:
        """An explicit replacement requires an unambiguous destination."""
        self.sync_edits()
        source_len = self._edits.ownership.text_len("source")
        if source_len > 200_000:
            self.host.report_status(ClientError("document_too_long").message)
            return
        if 0 <= start < end <= source_len:
            # Selecting even the only source unit must not replace
            # unattached target notes. Only the whole-document action can.
            self._retranslate(start, end, segment=None if whole else start)

    def _retranslate(
        self, start: int, end: int, *, segment: int | None = None,
        retry: bool = False, attempt: UUID | None = None,
    ) -> None:
        """Translate source ``[start, end)`` again, over exactly its own translation."""
        payload = self._edits.payload
        source, target = payload["source"], payload["target"]
        shown = self._edits.ownership
        notices = [Notice(**row) for row in shown.native.overview()["notices"]]
        staged = None
        replacement, scope = None, [(start, end)]
        if segment is None and (start, end) == (0, len(source)):
            # A paused replacement can resume on another run. Its private
            # journal is installed only when the complete target is ready.
            staged = replace(self._edits.fork(), journal=object()).change(
                "replace_target", target="", units=[], texts=(source, ""))
            if not staged.info["pending"]:
                self.host.report_status("没有需要重译的内容。")
                return
            replacement = (0, len(target))
        else:
            segment = start
            replacement = translation_of(shown, start, end)
            if replacement is None:
                self.host.report_status(strings.MANUSCRIPT_TRANSLATE_WHOLE_PARAGRAPHS)
                return
            if not replacement:
                replacement, scope = None, _within(plan(shown).pending, source, start, end)
                if not scope:
                    self.host.report_status(_note(notices) or strings.MANUSCRIPT_TRANSLATE_ONLY_BLANK)
                    return
        if replacement is not None:
            x, y = replacement
            touched = shown.query("protection", range=(x, y))
            needs_ask = touched > 0 or shown.query("edited", source=(start, end), target=(x, y))
            if needs_ask:
                snap_rev = self._edits.document_revision
                confirm = getattr(self.host, "confirm_retranslate_protected", None)
                if confirm is None or not confirm(touched):
                    self.host.report_status(
                        strings.MANUSCRIPT_RETRANSLATE_PROTECTED_CANCELLED
                        + _note([n for n in notices if n.kind == "counted"])
                    )
                    return
                if self._edits.document_revision != snap_rev or self._edits.ownership is not shown:
                    self.host.report_status(strings.MANUSCRIPT_TRANSLATE_CHANGED)
                    return
        self.stop_translation()
        run = Translation(
            self.translate_generation, source, payload["direction"], target, segment=segment,
            scope=scope, retry=retry, staged=staged, revision=self._edits.document_revision,
            notices=notices, state_key=self._state_key(shown),
        )
        if replacement is not None:
            run.replace_revision = shown.revision
            run.replacement_id = attempt or uuid4()
            if staged is None:
                run.mark = next(self._marks)
                self._edits.ownership = mark(shown, run.mark, scope, over=replacement)
        self._launch(run)

    def _stop_changed(self) -> None:
        self.stop_translation()
        self.host.report_status(strings.MANUSCRIPT_REVIEW_PAIRING if self._edits.ownership.needs_pairing
                                else strings.MANUSCRIPT_TRANSLATE_CHANGED)
        getattr(self.host, "show_translation_preview", lambda _: None)(None)

    def stop_for_history(self, *, undo: bool = True) -> None:
        """Stop when history takes back what this run wrote, or alters an
        explicit single-segment/range replacement. Undoing or redoing the user's
        own edit lets a whole-manuscript run continue on the restored text."""
        run = self.translate_run
        if not (run and self.translating()):
            return
        if (
            run.replace_revision is not None
            or run.segment is not None
            or (undo and self._edits.ownership.transaction in run.writes)
        ):
            self._stop_changed()

    @staticmethod
    def _state_key(doc: Document) -> tuple[Any, int]:
        return doc.session, doc.state_rev

    @staticmethod
    def _state_matches(run: Translation, doc: Document) -> bool:
        return run.state_key is not None and run.state_key[0] is doc.session and run.state_key[1] == doc.state_rev

    def _source_matches(self, run: Translation, doc: Document | None = None) -> bool:
        doc = doc or self._edits.ownership
        if self._state_matches(run, doc):
            return True
        return doc.text_len("source") == len(run.source) and doc.source == run.source

    def _target_matches(self, run: Translation, doc: Document | None = None) -> bool:
        doc = doc or self._edits.ownership
        if self._state_matches(run, doc):
            return True
        return doc.text_len("target") == len(run.target) and doc.target == run.target

    def _destination_current(self, run: Translation) -> bool:
        doc = self._edits.ownership
        if run.replace_revision is None:
            return run.segment is None or self._source_matches(run, doc)
        if doc.revision is run.replace_revision:
            return True
        if run.segment is None or doc.request != run.mark or not doc.query("preview", range=run.scope[0]):
            return False
        run.replace_revision = doc.revision
        return True

    def sync_edits(self, *, history: bool = False) -> None:
        run = self.translate_run
        if not (run and self.translating()):
            return
        if (
            self._edits.meta("direction") != run.direction
            or not self._destination_current(run)
            or (run.authorized and not self._memory_authorized())
            or (run.memory and not self.host.precedents_selected())
        ):
            self._stop_changed()
            return
        if run.replace_revision is None and (history or not self._source_matches(run)):
            run.rescoped = True
            run.spot = None
            getattr(self.host, "show_translation_preview", lambda _: None)(None)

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
        if (run.segment is None and run.replace_revision is None and run.revision != self._edits.document_revision
                and asked(self._edits.ownership, run.mark)):
            raise ClientError("destination_changed")
        if not self._destination_current(run):
            raise ClientError("destination_changed")
        if not self._target_matches(run):
            # A manual change leaves per-unit evidence available (and marked
            # stale), but the machine no longer supplied this entire target.
            run.deliveries.clear()
            run.target = self._edits.payload["target"]
            if run.staged is None and self._source_matches(run):
                run.state_key = self._state_key(self._edits.ownership)

    def _done_rows(self, run: Translation) -> list[dict]:
        """What is already translated, in editor offsets."""
        current = run.staged or self._edits.ownership
        if run.replace_revision is not None and run.staged is None:
            if run.done:
                raise _NothingLeft()
            # The editor can move the selection before capabilities arrive.
            # Only a new request needs offsets in that newer source.
            planned = plan(current)
            if not self._source_matches(run, current):
                moved = current.query("preview", range=run.scope[0])
                run.source = current.source
                run.scope = [tuple(moved["source"])]
                run.segment = run.scope[0][0]
                run.mark = next(self._marks)
                self._edits.ownership = mark(current, run.mark, run.scope, over=moved["over"])
                run.state_key = self._state_key(self._edits.ownership)
            lo, hi = run.scope[0]
            return [row for row in planned.done if row["end"] <= lo or row["start"] >= hi]
        planned = plan(current, split=bool(self._edits.meta("format_envelope")))
        run.notices = list(dict.fromkeys((*run.notices, *planned.notices)))
        if not self._source_matches(run, current):
            run.source = current.source
        if run.segment is None:
            run.scope = [(s.start, s.end) for s in planned.pending]
        else:
            run.scope = [part for a, b in run.scope for part in _within(planned.pending, run.source, a, b)]
        run.units.clear()
        run.spot = None
        run.rescoped = False
        run.mark = next(self._marks)
        requested = mark(current, run.mark, run.scope)
        if run.staged is not None:
            run.staged = requested
        else:
            self._edits.ownership = requested
            run.state_key = self._state_key(requested)
        return planned.done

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
                    refs=[
                        ref for ref in row.get("refs", ())
                        if run.authorized or ref["kind"] not in ("user_glossary", "memory_reference")
                    ],
                )
                if "baseline" in row:
                    item["baseline"] = visible(row["baseline"]).strip()
            body["done"].append(item)
        if run.memory:
            body["profiles"] = list(p.get("entity_profiles") or ())
            pairs = self._edits.current_pairs()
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
            ends = [item["end"] for item, _ in history]
            for pos, _ in pending_ranges(body):
                for index in range(bisect_right(ends, pos) - 1, -1, -1):
                    item, text = history[index]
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
        pending = pending_ranges(body)
        if not pending:
            body.update(glossary=[], examples=[])
            return
        ends = [end for _, end in pending]
        hits, spans = set(), []
        if self._source_matches(run):
            source_spans = [u["source"] for u in self._edits.memory_units()]
        else:
            source_spans = [seg_core(run.source, start, end) for start, end in seg_paragraph_ranges(run.source)]
        for a, b in source_spans:
            if run.generation != self.translate_generation:
                return
            start, end = doc.offset(a), doc.offset(b)
            index = bisect_right(ends, start)
            if index == len(pending) or pending[index][0] >= end:
                continue
            text = doc.source[start:end]
            if not text:
                continue
            if entries:
                hits.update(m.entry["id"] for m in _match_termbase(entries, text, run.direction).matches)
            if memory is not None and memory.usable and tm.memory_neighbour(text)[0] is not None:
                spans.append((start, end, text))

        # Send distinct pending texts together so each memory snapshot crosses
        # the native boundary once, then attach the results to every occurrence.
        missing = list(dict.fromkeys(text for _, _, text in spans if text not in run.examples))
        if missing:
            try:
                rows = memory.few_shot_batch(missing, run.direction, *provenance)
            except (tm.TmError, OSError):
                # Local examples are optional. A refused store must not block translation.
                rows = [[] for _ in missing]
            run.examples.update(zip(missing, rows, strict=True))
        examples = []
        for start, end, text in spans:
            for ref in run.examples[text]:
                src, tgt = visible(ref["source"]), visible(ref["target"])
                if src.strip() and tgt.strip():
                    examples.append(
                        dict(
                            start=start,
                            end=end,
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
        if run.staged is not None:
            return None if run.done else (0, len(run.target), "", "")
        # Only the outside characters of a draft can affect its spacing.
        edge = draft[:2] + draft[-1:]
        key = (run.mark, unit["start"], self._edits.document_revision, edge)
        if run.spot is None or run.spot[0] != key:
            doc = self._edits.ownership
            probe = doc.query("preview", range=[a, b], text=edge) if doc.request == run.mark else None
            spot = None
            if probe:
                x = probe["at"]
                spot = ((0, doc.text_len("target"), "", "") if not doc.has_non_blank("target") else
                        (*(probe["over"] or (x, x)), probe["prefix"], probe["suffix"]))
            run.spot = (key, spot)
        return run.spot[1]

    def _write_segment(self, run: Translation, a: int, b: int, added: str, evidence: list[dict]) -> tuple[str, int, int] | None:
        """Land one translated unit as a single undoable write: (target, live_a, live_b),
        or None when a source edit or history step invalidated this unit."""
        ownership = self._edits.ownership
        text = _landing_text(run.source[a:b], added)
        changed = self._edits.document_revision != run.revision or run.rescoped
        base = run.staged or ownership
        source_ok = not run.rescoped and self._source_matches(run, ownership)
        own_target_len = ownership.text_len("target")
        preview = (base.query("preview", range=[a, b], text=text)
                   if run.staged is None and base.request == run.mark else None)
        whitespace = preview and base.text_len("target") and not base.has_non_blank("target")
        if whitespace:
            base = self._edits.fork()
        with self._edits.group(base, run, joining=not changed):
            if whitespace:
                # Clear and deliver on the same isolated step so a rejected
                # write leaves both the live ticket and redo stack untouched.
                base = mark(edit_ownership(base, "target", 0, base.text_len("target"), ""), run.mark, run.scope or None)
            elif preview:
                x = preview["at"]
                end = preview["over"][1] if preview["over"] else x
                candidate = base.target[:x] + preview["written"] + base.target[end:]
                if not self.host.can_display_target(candidate):
                    raise ClientError("write_rejected")
            base_target_len = base.text_len("target")
            landed = land_over(base, run.mark, run.source, a, b, text, evidence)
            if landed is None:
                if run.replace_revision is not None:
                    raise ClientError("destination_changed")
                if not self._source_matches(run, ownership) or run.rescoped:
                    return None
                current = plan(ownership)
                if _within(current.pending, run.source, a, b) or any(x < b and a < y for x, y in current.unresolved):
                    raise ClientError("destination_changed")
                return None
            landing = landed.document
            target = landing.target
            if run.staged is not None:
                if landing.info["pending"]:
                    run.staged = landing
                    return run.target, a, b
                x, y = 0, own_target_len
            else:
                x, y = landed.over or (landed.at, landed.at + own_target_len - base_target_len)
                if run.replace_revision is not None:
                    run.scope = [landed.source]
            length = landing.text_len("target") - own_target_len + (y - x)
            if run.replace_revision is not None:
                # Qt refreshes controls synchronously inside the commit.
                run.replace_revision = landing.revision
            prev_key = run.state_key
            run.state_key = self._state_key(landing) if source_ok else None
            if not self.host.apply_target_edits(landing, [("target", x, y, length)]):
                run.state_key = prev_key
                raise ClientError("write_rejected")
            run.writes.add(self._edits.ownership.transaction)
            if run.staged is not None:
                run.staged = None
                for record in run.deliveries:
                    self._record_prompt_references(record)
            return target, *landed.source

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
        if self._edits.meta("direction") != run.direction:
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
                and run.replace_revision is None
                and (not self._source_matches(run) or run.rescoped)
            ):
                a, b = self._unit_span(run, doc, item)
                current = self._edits.ownership
                if current.request != run.mark or not current.query("preview", range=[a, b]):
                    getattr(self.host, "show_translation_preview", lambda _: None)(None)
                    return "replan"
            template = strings.MANUSCRIPT_TRANSLATE_RETRYING if run.retry else strings.MANUSCRIPT_TRANSLATING
            self.host.report_status(template.format(index=run.done + 1, total=run.count))
        elif event in ("draft", "segment"):
            unit = run.units[item["start"]]
            a, b = self._unit_span(run, doc, unit)
            target_edited = not self._target_matches(run)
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
                    if run.staged is None:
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
                if (run.segment is None and not run.done and (live_a, live_b) == (0, len(run.source))
                        and not changed and (not before or run.replace_revision is not None)):
                    run.single_result = (item["kind"], item.get("dictionary_miss", False))
                run.target = target
                if self._include_prompt_references() and (refs or item["kind"] in ("exact", "fuzzy", "noop", "tm")):
                    self._record_segment(run, live_a, item["kind"], refs)
            run.revision = self._edits.document_revision
            run.units.pop(item["start"])
            run.done += 1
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
                    if not self._edits.ownership.resumable:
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
                    preference=run.replacement_id or ("resume" if run.segment is None else None),
                )
                if run.generation != self.translate_generation:
                    return
                if run.staged is not None:
                    if not req_landed:
                        raise ClientError("document_no_progress")
                    continue
                if run.segment is not None or run.replace_revision is not None:
                    break
                await self._wait_for_composition()
                if run.generation != self.translate_generation:
                    return
                settle_request()
                if not self._edits.ownership.resumable:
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
                run.segment is None and run.replace_revision is None and asked(self._edits.ownership, run.mark)
            ):
                self.translate_task = None
                self._stop_changed()
                return
            reason = exc.message
            if self._is_direct_llm_unconfigured(exc):
                self._notify_llm_not_configured()
                reason = strings.DIRECT_LLM_MISSING_KEY_STATUS
            elif exc.code != ERROR_CANCELLED and exc.code not in QUOTA_CODES:
                report = getattr(self.host, "report_translation_error", None)
                if report:
                    report(exc)
            paused = exc.code in QUOTA_CODES or exc.code == ERROR_CANCELLED
            self.translation_stopped(run, "paused" if paused else "failed", reason, quota=exc.code in QUOTA_CODES)
            return
        finally:
            self._edits.end_group(run)
            if run.generation == self.translate_generation:
                getattr(self.host, "show_translation_preview", lambda _: None)(None)
        if run.generation != self.translate_generation:
            return
        self.translate_task = self.translate_run = None
        self.translate_state = TRANSLATION_IDLE
        # One pending range might be the very last gap of a much larger
        # document. Only a run covering every current delivery has a summary.
        doc = self._edits.ownership
        records = run.deliveries
        if (records and run.segment is None and self._include_prompt_references()
                and len(records) == doc.info["count"] and not doc.info["pending"]
                and self._source_matches(run, doc) and self._target_matches(run, doc)
                and doc.query("receipts") == [r.receipt for r in records]):
            refs = [r.references for r in records if r.references is not None]
            summary = knowledge.merge_prompt_references(refs) if len(refs) > 1 else next(iter(refs), None)
            self._record_prompt_references(replace(
                records[-1], scope="document", segment_index=None,
                receipt=records[0].receipt if len(records) == 1 else None,
                references=summary,
                source_text="", target_text="",
                document_revision=self._edits.document_revision,
                state_rev=doc.state_rev,
            ))
        await self._wait_for_composition()
        if run.generation != self.translate_generation:
            return
        if (run.single_result and run.done == 1 and self.translation_basis_unchanged(run)
                and run.revision == self._edits.document_revision and not run.rescoped):
            receipt = getattr(self.host, "report_translation_receipt", None)
            if receipt:
                receipt(*run.single_result, run.request_id)
        planned = plan(self._edits.ownership, split=bool(self._edits.meta("format_envelope")))
        notices = planned.notices
        unchanged = self._edits.ownership.info.get("unchanged")
        if run.segment is not None and run.replace_revision is not None and run.done and not unchanged:
            self.host.report_status(strings.MANUSCRIPT_RETRANSLATED + _note(notices))
            return
        live_source = self._edits.payload["source"]
        left = (
            [(slot.start, slot.end) for slot in planned.pending]
            if run.segment is None and run.replace_revision is None
            else [part for a, b in run.scope for part in _within(planned.pending, live_source, a, b)]
        )
        if left:
            start, end = left[0]
            first = end - len(live_source[start:end].lstrip())
            self.host.report_status(
                strings.MANUSCRIPT_TRANSLATE_LEFT.format(line=_line(live_source, first)) + _note(notices))
            self._translation_ui()
        elif unchanged or blank(live_source) or planned.unresolved or (not run.done and not run.tm_reused):
            self.host.report_status(_note(notices))
            self._translation_ui()
        else:
            self._report_complete(sum(p.status == STATUS_NEEDS_MANUAL_SPLIT for p in self._edits.current_pairs()), notices)
        if run.tm_reused and not blank(live_source):
            started = self._start_structure_check(restart=True)
            summary = self._record_tm_summary(
                reused=run.tm_reused,
                translated=run.done,
                model_calls=run.tm_model_calls,
                terms_rev=run.tm_revision,
                game_ver=run.tm_game_version,
                l1_started=started,
                pairs=self._edits.current_pairs(),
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
        if self._edits.meta("direction") != run.direction:
            return False
        doc = self._edits.ownership
        if self._state_matches(run, doc):
            return True
        return (
            doc.text_len("source") == len(run.source)
            and doc.text_len("target") == len(run.target)
            and doc.source == run.source
            and doc.target == run.target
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
        if run.segment is not None or run.replace_revision is not None:
            invalidated = not self.translation_basis_unchanged(run)
        else:
            invalidated = self._edits.meta("direction") != run.direction
            if not invalidated and not self.translation_basis_unchanged(run):
                payload = self._edits.payload
                run.source = payload["source"]
                run.target = payload["target"]
                run.state_key = self._state_key(self._edits.ownership)
                run.rescoped = True
        if invalidated:
            show(None)
            self.translate_run, self.translate_state = None, TRANSLATION_IDLE
            self.host.report_status(strings.MANUSCRIPT_TRANSLATE_CHANGED)
            self._translation_ui()
            return
        segment = run.segment is not None
        show(None)  # the run is over: what the reader chose during it is forgotten
        if run.staged and run.done:
            text = f"{reason} 原译文已保留，已译好 {run.done}/{run.count} 段。继续时只翻译剩余部分。".strip()
        elif state == "failed" and segment and not run.done:
            template = (strings.MANUSCRIPT_RETRANSLATE_FAILED if run.replace_revision is not None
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
        run.revision = self._edits.document_revision
        self.translate_run, self.translate_state, self.translate_status = run, state, text
        self.host.report_status(text)
        self._translation_ui()
