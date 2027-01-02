"""Translation memory panel, prompt references and confirmed-edit term promotion."""
from __future__ import annotations

from dataclasses import replace

from .. import knowledge, strings
from .. import segment_records as sr
from .. import translation_memory as tm
from ..document.edit_store import MemoryPair
from ..segmentation import STATUS_NEEDS_MANUAL_SPLIT, STATUS_READY, STATUS_UNPAIRED_TARGET
from ..termbase import TermbaseError, extract_term_promotion_candidate
from .termbase_dialog import refusal_text as termbase_refusal_text
from .tm_dialog import TranslationMemoryDialog
from .tm_dialog import refusal_text as tm_refusal_text
from .tm_panel import ActiveSegment, ReuseSummary, stale_labels


class MemoryReferencesMixin:
    """Coordinate the Memory tab, prompt references panel and TM-to-termbase promotion."""

    def show_tm_dialog(self, _checked: bool = False) -> None:
        """Manage the confirmed pairs; the listed candidates follow every change."""
        self._open_inspector(self.memory_scroll)
        memory = self._translation_memory
        if memory is None:
            self.status_label.setText(strings.TM_PANEL_NO_MEMORY)
            return
        dialog = TranslationMemoryDialog(memory, self)
        dialog.changed.connect(self._refresh_tm_panel)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()
        self._refresh_tm_panel()

    def _has_prompt_references(self) -> bool:
        return self._document_prompt_ref is not None or bool(self._segment_prompt_refs)

    def _active_reference(self, active: ActiveSegment | None):
        pair = active.occurrence if active else None
        if not isinstance(pair, MemoryPair) or pair.status != STATUS_READY:
            return None
        record = self._segment_prompt_refs.get(pair.record["receipt"])
        if record and record.segment_index != pair.index:
            return replace(record, segment_index=pair.index)
        return record

    def _record_prompt_references(self, record: knowledge.PromptReferenceRecord) -> None:
        if record.scope == "segment" and record.receipt:
            self._segment_prompt_refs[record.receipt] = record
            self._prompt_ref_scope = "segment"
        else:
            self._document_prompt_ref = record
            self._prompt_ref_scope = "document"
        self._prompt_refs_dirty = True
        # Several units can land in one response. The scheduled editor refresh
        # already follows the caret and rebuilds the current terminology once.
        if not self._derived_timer.isActive():
            self._refresh_my_terms()
        if record.scope == "document" or not self._caret_timer.isActive():
            self._render_prompt_references()

    def _clear_prompt_references(self) -> None:
        self._document_prompt_ref = None
        self._segment_prompt_refs.clear()
        self._prompt_refs_dirty = False
        if run := self._controller.translator.translate_run:
            run.deliveries.clear()
        self._prompt_ref_scope = "document"
        if hasattr(self, "prompt_references_panel"):
            self.prompt_references_panel.set_scope_options(
                has_document=False, segment_index=None, active_scope="document"
            )
            self.prompt_references_panel.clear_record()

    def _on_prompt_ref_scope_changed(self, scope: str) -> None:
        if scope in ("document", "segment"):
            self._prompt_ref_scope = scope
            self._render_prompt_references()

    def _render_prompt_references(self, active: ActiveSegment | None = None) -> None:
        if not self._has_prompt_references():
            self._prompt_refs_dirty = False
            return
        if not self.reference_scroll.isVisibleTo(self):
            self._prompt_refs_dirty = True
            return
        self._prompt_refs_dirty = False
        if active is None and self._segment_prompt_refs:
            active = self._active_segment_context()
        seg_record = self._active_reference(active)
        doc_record = self._document_prompt_ref
        single = bool(seg_record and doc_record and seg_record.receipt == doc_record.receipt
                      and self._controller.edits.ownership.info["count"] == 1)
        if single:
            seg_record = None  # One delivery needs no whole/segment switch.

        use_segment = seg_record is not None and (doc_record is None or self._prompt_ref_scope == "segment")
        chosen = seg_record if use_segment else doc_record
        active_scope = "segment" if use_segment else "document"

        self.prompt_references_panel.set_scope_options(
            has_document=doc_record is not None,
            segment_index=seg_record.segment_index if seg_record is not None else None,
            active_scope=active_scope,
        )
        if chosen is None:
            self.prompt_references_panel.clear_record()
            return
        if chosen.scope == "segment" and active is not None:
            stale = chosen.is_stale(source_text=active.source, target_text=active.target)
        elif chosen.state_digest is not None:
            doc_rev = None if single else self._controller.edits.document_revision
            rev_changed = (
                chosen.document_revision is not None
                and doc_rev is not None
                and doc_rev != chosen.document_revision
            )
            stale = chosen.is_stale(
                state_digest=None if rev_changed else self._controller.edits.ownership.state_digest(),
                document_revision=doc_rev,
            )
        else:
            stale = chosen.is_stale(
                source_text=self._payload["source"],
                target_text=self._payload["target"],
                document_revision=None if single else self._controller.edits.document_revision,
            )
        self.prompt_references_panel.set_record(chosen, stale=stale)

    def _active_memory_triple(self):
        """``(pair, prev_source, next_source)`` for the selected row when it
        matches a memory pair exactly, else the pair at the caret."""
        row = self._current_segment()
        if row is not None:
            if row.source.core_start == row.source.core_end:
                return row, None, None
            found = self._controller.edits.active_memory_context("source", row.source.core_start)
            if found is not None:
                pair = found[0]
                if sr.pair_core(pair) == sr.pair_core(row):
                    return found
        side = self._caret_side
        return self._controller.edits.active_memory_context(side, self._caret_offset(side))

    def _active_segment_context(self, *, settle: bool = False) -> ActiveSegment | None:
        """Read the unit, its neighbours and its write identity together."""
        if settle and (self._caret_timer.isActive() or self._derived_timer.isActive()):
            self._caret_timer.stop()
            self._follow_caret()
            return self.tm_panel.active
        triple = self._active_memory_triple()
        if triple is None:
            return None
        pair, prev_raw, next_raw = triple
        prev_text, prev_unhashable = tm.memory_neighbour(prev_raw)
        next_text, next_unhashable = tm.memory_neighbour(next_raw)
        doc = self._controller.edits.ownership
        return ActiveSegment(
            source=doc.read_slice("source", pair.source.core_start, pair.source.core_end),
            target=doc.read_slice("target", pair.target.core_start, pair.target.core_end),
            direction=self._controller.edits.meta("direction"), occurrence=pair, confirmable=pair.status == STATUS_READY,
            prev_source=prev_text, prev_unhashable=prev_unhashable,
            next_source=next_text, next_unhashable=next_unhashable,
            terms_db_revision=self.provenance.terms_db_revision(), game_version=self.provenance.game_version(),
        )

    def _follow_references(self) -> None:
        if self.memory_scroll.isVisibleTo(self) or self._tm_promote_candidate is not None:
            self._refresh_tm_panel(following=True)
            if not self.reference_scroll.isVisibleTo(self) and self._segment_prompt_refs:
                self._prompt_refs_dirty = True
        elif self.reference_scroll.isVisibleTo(self):
            self._render_prompt_references()
        elif self._segment_prompt_refs:
            self._prompt_refs_dirty = True

    def _refresh_tm_panel(self, *, following: bool = False) -> None:
        """Only caret movement may reuse a reading. Edits and store changes refresh it."""
        active = self._active_segment_context()
        if self._tm_promote_candidate is not None and self._tm_promote_segment != active:
            self._hide_tm_promote_bar()
        if not following or active != self.tm_panel.active:
            self.tm_panel.set_context(active)
        if self.reference_scroll.isVisibleTo(self):
            self._render_prompt_references(active)

    def _memory_problem(self) -> str | None:
        """Why the memory cannot be written to, in the workbench's words."""
        memory = self._translation_memory
        if memory is None:
            return strings.TM_PANEL_NO_MEMORY
        if not memory.usable:
            return strings.TM_PANEL_UNUSABLE.format(reason=tm_refusal_text(memory.error))
        return None

    def _apply_tm_match(self, match) -> None:
        """Adopt one confirmed candidate into the active segment's target.

        One edit and one history step: Ctrl+Z puts the previous translation
        back, including the alignments the edit moved. A candidate that only
        references (its numbers changed, or it was confirmed under another
        dictionary) is still the person's choice; the status line says what
        the memory warned about it.
        """
        if not self._input_ready():
            return
        problem = self._memory_problem()
        if problem is not None:
            self.status_label.setText(problem)
            return
        displayed = self.tm_panel.active
        active = self._active_segment_context(settle=True)
        pair = active.occurrence if active else None
        target_span = None if pair is None else self._controller.edits.replaceable_target(pair)
        if target_span is None:
            self.status_label.setText(strings.TM_PANEL_APPLY_NO_SEGMENT if pair is None else strings.TM_PANEL_APPLY_NOT_PAIRED)
            return
        if active != displayed or not any(candidate is match for candidate in self.tm_panel.matches):
            if active != self.tm_panel.active:
                self._refresh_tm_panel()
            self.status_label.setText(strings.TM_PANEL_APPLY_MOVED)
            return
        span = pair.source.core_start, pair.source.core_end
        if not self._use_memory([(span, target_span or None, match.entry.target_text)]):
            return
        if match.needs_recheck:
            self.status_label.setText(strings.TM_PANEL_APPLIED_RECHECK.format(
                reasons="、".join(stale_labels(match.stale_reasons))))
        else:
            self.status_label.setText(strings.TM_PANEL_APPLIED)

    def _approval_applied(self) -> None:
        if self._consistency_scan.issues or self.consistency_card.active_preview is not None:
            self._refresh_consistency_lqa(schedule_lookup=False)
        self._update_controls()
        self._refresh_tm_panel()
        self.workbenchStatusChanged.emit()

    def _confirm_segment_to_memory(self) -> None:
        """Record the active segment as a confirmed pair, because the person said so.

        This is the only path from the workbench into the memory: a finished
        translation, a review verdict or an accepted suggestion never writes
        one, so unconfirmed machine output cannot become a trusted pair.
        """
        if not self._input_ready():
            return
        problem = self._memory_problem()
        if problem is not None:
            self.status_label.setText(problem)
            return
        active = self._active_segment_context(settle=True)
        pair = active.occurrence if active else None
        if pair is None or active is None:
            self.status_label.setText(strings.TM_PANEL_CONFIRM_NO_SEGMENT)
            return
        if pair.status == STATUS_NEEDS_MANUAL_SPLIT:
            self.status_label.setText(strings.TM_PANEL_CONFIRM_NOT_READY)
            return
        if not active.source.strip() or not active.target.strip():
            self.status_label.setText(strings.TM_PANEL_CONFIRM_EMPTY)
            return
        if pair.status != STATUS_READY:
            self.status_label.setText(strings.TM_PANEL_CONFIRM_NOT_READY)
            return

        def apply_confirmed_protection() -> None:
            if self._controller.edits.confirm(pair, active.direction):
                self._approval_applied()
            else:
                self._refresh_tm_panel()

        too_long = (
            len(active.source) > tm.SOURCE_SCALARS[1]
            or len(active.target) > tm.TARGET_SCALARS[1]
        )
        if too_long:
            apply_confirmed_protection()
            self.status_label.setText(strings.TM_PANEL_CONFIRMED_PROTECTED_ONLY.format(max=tm.SOURCE_SCALARS[1]))
            return
        prev_source = None if (active.prev_unhashable or active.next_unhashable) else active.prev_source
        next_source = None if (active.prev_unhashable or active.next_unhashable) else active.next_source
        try:
            entry = self._translation_memory.add(
                active.source,
                active.target,
                active.direction,
                prev_source=prev_source,
                next_source=next_source,
                origin=tm.TM_ORIGIN_HUMAN,
                terms_db_revision=active.terms_db_revision,
                game_version=active.game_version,
            )
        except (tm.TmError, OSError) as error:
            self.status_label.setText(strings.TM_PANEL_CONFIRM_FAILED.format(reason=tm_refusal_text(error)))
            self._refresh_tm_panel()
            return
        before = pair.record["previous"]
        apply_confirmed_protection()
        self.status_label.setText(strings.TM_PANEL_CONFIRMED.format(count=entry.use_count))
        self._offer_term_promotion(active, before)

    # -- one-click promotion of a confirmed edit into the personal termbase ----

    def _tm_promote_term_references(self, active: ActiveSegment) -> list[tuple[str, str]]:
        """Known ``(source, target)`` pairs for this segment, for aligning the edit."""
        references: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def offer(source_text: str, target_text: str) -> None:
            key = (source_text, target_text)
            if source_text and target_text and key not in seen:
                seen.add(key)
                references.append(key)

        record = self._active_reference(active)
        if record and record.references:
            for item in record.references.items:
                if item.kind != "memory_reference":
                    offer(item.source, item.en if active.direction == "en" else item.zh)
        for finding in self._reference_findings():
            source_span = finding.get("source_span") or {}
            target_span = finding.get("target_span") or {}
            source_text, target_text = source_span.get("text"), target_span.get("text")
            if isinstance(source_text, str) and isinstance(target_text, str):
                offer(source_text, target_text)
        return references

    def _offer_term_promotion(self, active: ActiveSegment, before: str | None) -> None:
        """After a successful confirmation, offer one clean lexical save.

        Runs after the panel refresh, so the refresh's own cleanup cannot hide
        the bar it is about to show. The confirmed text becomes the new
        baseline either way: confirming the same text again offers nothing.
        """
        store = self._termbase_store
        if before is None or store is None or not store.usable:
            return
        candidate = extract_term_promotion_candidate(
            source_text=active.source,
            before_target=before,
            after_target=active.target,
            direction=active.direction,
            existing_entries=store.entries,
            term_references=self._tm_promote_term_references(active),
        )
        if candidate is None:
            return
        self._tm_promote_candidate = candidate
        self._tm_promote_segment = self.tm_panel.active
        if candidate.action == "update":
            self.tm_promote_label.setText(strings.TM_PROMOTE_HINT_UPDATE.format(
                source=candidate.source, target=candidate.target))
            self.tm_promote_button.setText(strings.TM_PROMOTE_UPDATE_BUTTON)
        else:
            self.tm_promote_label.setText(strings.TM_PROMOTE_HINT.format(
                source=candidate.source, target=candidate.target))
            self.tm_promote_button.setText(strings.TM_PROMOTE_ADD_BUTTON)
        self.tm_promote_bar.show()

    def _hide_tm_promote_bar(self) -> None:
        """Drop any pending promotion offer. Text edits and segment changes call this."""
        self._tm_promote_candidate = None
        self._tm_promote_segment = None
        bar = getattr(self, "tm_promote_bar", None)
        if bar is not None:
            bar.hide()

    def _dismiss_tm_promote_bar(self) -> None:
        """Ignore the offer. Nothing is written and the confirmation stands."""
        self._hide_tm_promote_bar()

    @staticmethod
    def _termbase_failure_reason(error: BaseException) -> str:
        """Why a termbase write failed, in the person's words.

        A refused file gets the termbase refusal wording; an ``OSError``
        (a failed write, e.g. a read-only folder) gets its reason without
        any path -- the same rule the termbase dialog applies -- and is
        never reported as a read failure.
        """
        if isinstance(error, TermbaseError):
            return termbase_refusal_text(error)
        if isinstance(error, OSError):
            return error.strerror or type(error).__name__
        return termbase_refusal_text(error)

    def _promote_tm_candidate_to_termbase(self) -> None:
        """Write the offered pair into the personal termbase, in place if it updates one."""
        candidate = self._tm_promote_candidate
        if candidate is None:
            return
        store = self._termbase_store
        if store is None or not store.usable:
            reason = self._termbase_failure_reason(store.error) if store is not None and store.error is not None else ""
            self.status_label.setText(strings.TM_PROMOTE_FAILED.format(reason=reason))
            self._hide_tm_promote_bar()
            return
        try:
            _entry, updated = store.promote(
                source=candidate.source,
                target=candidate.target,
                direction=candidate.direction,
                kind=candidate.kind,
                existing_entry_id=candidate.existing_entry_id,
                expected_target=candidate.existing_target,
            )
        except (TermbaseError, OSError) as error:
            self.status_label.setText(strings.TM_PROMOTE_FAILED.format(reason=self._termbase_failure_reason(error)))
            return
        self._hide_tm_promote_bar()
        self._refresh_my_terms()
        template = strings.TM_PROMOTE_DONE_UPDATE if updated else strings.TM_PROMOTE_DONE_ADD
        self.status_label.setText(template.format(source=candidate.source, target=candidate.target))

    def _check_memory_reuse(self) -> None:
        """Count what the memory offers for the current pairing. Reads the memory only.

        仅词库来源已核验且双侧上下文一致的匹配才计为可信复用；
        其余（上下文不同/未知、版本未知或已过期、数值变体或规范化匹配）仅作参考，
        从不进入批量填充。
        """
        problem = self._memory_problem()
        if problem is not None:
            self.status_label.setText(problem)
            return
        try:
            classes, matches = self._controller.translator.memory_offers(*self.provenance.tm_provenance())
            unpaired = sum(p.status == STATUS_UNPAIRED_TARGET for p in self._controller.edits.current_pairs())
            if not classes and not unpaired:
                self.status_label.setText(strings.TM_PANEL_CHECK_EMPTY)
                return
        except (tm.TmError, OSError) as error:
            self.status_label.setText(strings.TM_PANEL_UNUSABLE.format(reason=tm_refusal_text(error)))
            return
        classified = [item for item in classes if item is not None]
        fresh = sum(1 for item in classified if item.status == tm.TM_STATUS_CONTEXT_EXACT_FRESH)
        stale = sum(
            1 for item in classified
            if item.status in (tm.TM_STATUS_EXACT_FRESH, tm.TM_STATUS_STALE_OR_NUMERIC_REFERENCE)
        )
        unmatched = len(classified) - fresh - stale
        skipped = len(classes) - len(classified) + unpaired
        self.tm_panel.show_reuse(ReuseSummary(fresh, stale, unmatched, tuple(matches), skipped))
        self.status_label.setText(self.tm_panel.reuse_label.text())

    def _use_memory(self, matches) -> bool:
        try:
            document, edits = self._controller.edits.fork().reuse(matches)
        except ValueError:
            self._refresh_tm_panel()
            self.status_label.setText(strings.TM_PANEL_APPLY_MOVED)
            return False
        if not self.target_edit.can_display(document.target):
            self.status_label.setText(strings.MANUSCRIPT_EDIT_REJECTED)
            return False
        self._apply_edit({"target": document.target}, edits=edits, landing=document)
        return True

    def _fill_from_memory(self) -> None:
        """Fill the empty targets the reuse check certified, as one undoable edit."""
        if not self._input_ready():
            return
        summary = self.tm_panel.summary
        if not summary or not summary.matches:
            self.status_label.setText(strings.TM_PANEL_CHECK_NOTHING)
            return
        plan = summary.matches
        if not self._use_memory(plan):
            return
        l1_started = self._controller.reviews.start_structure_check(restart=True)
        if l1_started:
            progress = strings.TM_PANEL_CHECK_FILLED_CHECKING.format(n=len(plan))
            self.status_label.setText(progress)
            self._controller.reviews.note_structure_progress(progress)
        elif self._controller.reviews.structure_known_unavailable():
            self.status_label.setText(strings.TM_PANEL_CHECK_FILLED_UNAVAILABLE.format(n=len(plan)))
        else:
            self.status_label.setText(strings.TM_PANEL_CHECK_FILLED.format(n=len(plan)))
