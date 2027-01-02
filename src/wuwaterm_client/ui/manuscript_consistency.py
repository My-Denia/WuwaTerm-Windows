"""Consistency LQA, subtitle QA, proofsheet notes and termbase dialog coordination."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from .. import consistency_lqa as clqa
from .. import semantic_session as sessions
from .. import strings
from .. import structured_formats as sf
from ..document.ownership import translation_of
from ..segmentation import STATUS_READY
from ..services.workspace_io import structured_error_text
from ..termbase import TermbaseEntry
from .inspector_panel import TRACK_TERMS
from .termbase_dialog import TermbaseDialog


def _span_mapping(span: clqa.DocSpan | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(span, Mapping):
        return {"start": span["start"], "end": span["end"], "text": span["text"]}
    return {"start": span.start, "end": span.end, "text": span.text}


class ConsistencyLqaMixin:
    """Consistency LQA scans/previews, subtitle QA, proofsheet notes and termbase dialog."""

    @staticmethod
    def _collision_state_notice(state: str, source_label: str) -> str | None:
        template = strings.MANUSCRIPT_CONSISTENCY_WARNINGS.get(state)
        return template.format(source=source_label) if template else None

    def retry_official_collision_check(self, source: str | None = None) -> None:
        self.provenance.retry_collisions(source, self._controller.edits.meta("direction"))

    def _on_official_collision_state_changed(self) -> None:
        self._refresh_my_terms(completed=True)

    def _collect_official_terms(self) -> clqa.OfficialTermIndex:
        edits = self._controller.edits
        reports = list(edits.meta("history") or ())
        reports.append({"direction": edits.meta("direction"), "report": {"findings": self._reference_findings()}})
        return clqa.collect_session_official_terms(
            reports=reports,
            segments=edits.meta("segments"),
            prompt_records=(
                self._segment_prompt_refs[key] for key in self._controller.edits.ownership.query("receipts")
                if key in self._segment_prompt_refs
            ) if self._segment_prompt_refs else (),
            lookup_matches=self._lookup_official_matches,
            extra_terms=self.provenance.official_terms(),
        )

    def _cancel_consistency_scan(self) -> None:
        task, self._consistency_scan_task = self._consistency_scan_task, None
        self._consistency_scan_revision = None
        if task is not None and not task.done():
            task.cancel()

    def _apply_consistency_scan(
        self,
        scan: clqa.ConsistencyScanResult,
        revision: tuple[object, int],
        personal_entries,
        official: clqa.OfficialTermIndex,
        *,
        schedule_lookup: bool,
    ) -> None:
        self.consistency_card.rendered_revision = revision
        self._consistency_termbase_sig = (self._termbase_store.version, self._termbase_store.usable)
        self._consistency_rules_dirty = False
        self._consistency_scan = scan
        self.layers_card.consistency_overview.setText(
            strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_COUNT.format(n=len(scan.issues))
            if scan.issues else strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_NONE)
        self.consistency_card.render_scan(
            scan,
            on_unify=self._open_consistency_preview,
            on_jump=self._jump_to_span,
            feedback_text=self._consistency_feedback,
            enabled=not self._translating(),
            collisions=self.provenance.scan_collisions(
                personal_entries, scan, official, self._controller.edits.meta("direction"), schedule=schedule_lookup,
            ),
            on_retry_collision=self.retry_official_collision_check,
        )
        self._sync_review_changed_button()
        self._sync_active_consistency_preview(official)

    def _refresh_consistency_lqa(
        self,
        *,
        official: clqa.OfficialTermIndex | None = None,
        schedule_lookup: bool = True,
        force: bool = False,
        defer: bool = False,
        check_rules: bool = False,
    ) -> None:
        revision = self._controller.consistency_revision
        termbase_sig = (self._termbase_store.version, self._termbase_store.usable)
        if not force and not self.terms_page.isVisibleTo(self):
            if check_rules:
                self._consistency_rules_dirty = True
            return
        if (not force and not check_rules and not self._consistency_rules_dirty
                and self.consistency_card.rendered_revision == revision
                and self._consistency_termbase_sig == termbase_sig):
            self.consistency_card.issues_host.setEnabled(True)
            return
        self._consistency_rules_dirty = False
        personal_entries = tuple(self._termbase_store.raw_entries) if self._termbase_store.usable else ()
        if official is None:
            official = self._collect_official_terms()
        direction = self._controller.edits.meta("direction")
        if direction not in ("en", "zh"):
            self._cancel_consistency_scan()
            self._apply_consistency_scan(
                clqa.EMPTY_CONSISTENCY_SCAN, revision, personal_entries, official,
                schedule_lookup=schedule_lookup,
            )
            return
        snapshot = self._controller.consistency_snapshot()
        rules = clqa._prepare_rules(direction, personal_entries, official)
        previous = self._consistency_scan
        if (not force and previous.snapshot is not None and previous.snapshot.rules == rules
                and previous.snapshot.document.revision is snapshot.document.revision
                and previous.snapshot.direction == direction):
            self._cancel_consistency_scan()
            reused = previous if previous.snapshot == snapshot else replace(
                previous, snapshot=replace(previous.snapshot, document=snapshot.document, revision=revision),
            )
            self._apply_consistency_scan(
                reused, revision, personal_entries, official,
                schedule_lookup=schedule_lookup,
            )
            return
        scan_key = (revision, rules)
        if (not force
                and self._consistency_scan_task is not None
                and not self._consistency_scan_task.done()
                and self._consistency_scan_revision == scan_key):
            return
        if defer and not force and self._controller.edits.long_now():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                self._cancel_consistency_scan()
                # Fork the immutable native session without calling edits.fork()
                # (which would close an active typing group), offloading both
                # review_links and lqa_scan off the GUI thread.
                live_doc = snapshot.document
                worker_snapshot = replace(snapshot, document=live_doc.fork())
                self.consistency_card.issues_host.setEnabled(False)
                self.layers_card.consistency_overview.setText(strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_CHECKING)
                self._consistency_scan_revision = scan_key

                async def _run_deferred() -> None:
                    try:
                        scan = await asyncio.to_thread(
                            clqa.scan_consistency_lqa,
                            worker_snapshot,
                            personal_terms=personal_entries,
                            official_terms=official,
                            previous=previous,
                        )
                    except asyncio.CancelledError:
                        return
                    except Exception:
                        logging.getLogger(__name__).exception("deferred consistency LQA scan failed")
                        if self._consistency_scan_revision == scan_key:
                            self._consistency_scan_revision = None
                            self._consistency_scan_task = None
                        if (self._closed
                                or self._controller.consistency_revision != revision
                                or not self.terms_page.isVisibleTo(self)):
                            return
                        self._consistency_scan = clqa.EMPTY_CONSISTENCY_SCAN
                        self.consistency_card.clear_scan_results()
                        self.layers_card.consistency_overview.setText(strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_FAILED)
                        return
                    if (self._closed
                            or self._controller.consistency_revision != revision
                            or not self.terms_page.isVisibleTo(self)):
                        return
                    if scan.snapshot is not None:
                        if scan.snapshot.review is not None:
                            live_doc.__dict__.setdefault("review_links", scan.snapshot.review)
                        scan = replace(scan, snapshot=replace(scan.snapshot, document=live_doc))
                    self._apply_consistency_scan(
                        scan, revision, personal_entries, official,
                        schedule_lookup=schedule_lookup,
                    )

                task = loop.create_task(_run_deferred())
                self._consistency_scan_task = task
                return
        self._cancel_consistency_scan()
        scan = clqa.scan_consistency_lqa(
            snapshot, personal_terms=personal_entries, official_terms=official, previous=previous,
        )
        self._apply_consistency_scan(
            scan, revision, personal_entries, official,
            schedule_lookup=schedule_lookup,
        )

    def _jump_to_span(
        self, source_span: clqa.DocSpan | Mapping[str, Any] | None,
        target_span: clqa.DocSpan | Mapping[str, Any] | None,
    ) -> None:
        located = False
        with self.scroll_sync.suspended():
            if target_span is not None:
                located = self.target_edit.select_raw_span(
                    _span_mapping(target_span), pulse=True
                )
                if source_span is not None:
                    located = self.source_edit.select_raw_span(_span_mapping(source_span)) and located
                else:
                    self.source_edit.setExtraSelections([])
            elif source_span is not None:
                located = self.source_edit.select_raw_span(
                    _span_mapping(source_span), pulse=True
                )
                self.target_edit.setExtraSelections([])
        if self._inspector_layout_pending:
            self._recenter_editors_after_layout = True
        self.status_label.setText(strings.MANUSCRIPT_LOCATED if located else strings.MANUSCRIPT_PARTIAL_LOCATION)

    def _jump_to_subtitle_finding(self, finding: sf.SubtitleQaFinding) -> None:
        """The validated subtitle slot is a file position, not a memory pair."""
        slot = finding.slot_start
        if slot is None or slot < 0:
            self.status_label.setText(strings.MANUSCRIPT_PARTIAL_LOCATION)
            return
        doc = self._controller.edits.ownership
        ranges = doc.query("layout")[0]
        if slot >= len(ranges):
            self.status_label.setText(strings.MANUSCRIPT_PARTIAL_LOCATION)
            return
        a, b = ranges[slot]["span"]
        link = translation_of(doc, a, b)
        target = None
        if link:
            x, y = link
            target = {"start": x, "end": y, "text": doc.read_slice("target", x, y)}
        self._jump_to_span({"start": a, "end": b, "text": doc.read_slice("source", a, b)}, target)

    def _effective_subtitle_qa_preset(self) -> str:
        if self._subtitle_qa_preset in (
            "cjk_standard", "latin_standard", "cjk_strict", "latin_strict"
        ):
            return self._subtitle_qa_preset
        return "cjk_standard" if self._controller.edits.meta("direction") == "zh" else "latin_standard"

    def _on_subtitle_qa_preset_changed(self, preset: str) -> None:
        if preset not in ("cjk_standard", "latin_standard", "cjk_strict", "latin_strict"):
            return
        self._open_inspector(self.inspector_scroll)
        self._subtitle_qa_preset = preset
        self._refresh_subtitle_qa()

    def _refresh_subtitle_qa(self) -> None:
        """Run the deterministic subtitle QA for an SRT draft and render the card."""
        envelope = self._structured
        if envelope is None or envelope.kind != "srt":
            return
        if not self.inspector_scroll.isVisibleTo(self):
            return
        preset = self._effective_subtitle_qa_preset()
        key = self._controller.edits.document_revision, preset
        if self._subtitle_qa_key == key:
            return
        self._subtitle_qa_key = key
        try:
            report = sf.run_srt_qa(
                envelope,
                self._payload["target"],
                preset=preset,
                source_text=self._payload["source"],
                alignments=self._controller.edits.ownership.query("slots"),
                report_untranslated=True,
            )
        except sf.StructuredFormatError as exc:
            self.subtitle_qa_card.render_error(
                strings.SUBTITLE_QA_ERROR.format(reason=structured_error_text(exc.code)),
                on_jump=self._jump_to_subtitle_finding,
            )
            return
        self.subtitle_qa_card.render_report(
            report, preset=preset, on_jump=self._jump_to_subtitle_finding
        )

    def _proofsheet_segment_notes(self, envelope: sf.StructuredEnvelope) -> dict[int, str]:
        """Current consistency-LQA and structure-check notes, keyed by slot index."""
        slot_count = envelope.slot_count
        notes: dict[int, list[str]] = {}

        def add(index: int, text: str) -> None:
            if isinstance(index, bool) or not isinstance(index, int):
                return
            if not 0 <= index < slot_count or not text:
                return
            bucket = notes.setdefault(index, [])
            if text not in bucket:
                bucket.append(text)

        self._refresh_consistency_lqa(schedule_lookup=False, force=True)
        for issue in self._consistency_scan.issues:
            if isinstance(issue, clqa.SourceInconsistencyIssue):
                message = strings.PROOFSHEET_NOTE_INCONSISTENCY.format(
                    source=issue.source, n=len(issue.variants)
                )
            else:
                template = (
                    strings.PROOFSHEET_NOTE_GLOSSARY_AVOID
                    if issue.entry_kind == "avoid"
                    else strings.PROOFSHEET_NOTE_GLOSSARY
                )
                message = template.format(source=issue.source, target=issue.expected_target)
            for index in issue.segment_indices:
                add(index, message)

        pairs = self._controller.edits.current_pairs()
        for view in self._controller.reviews.structure_views(pairs):
            if not view.result:
                continue
            messages: list[str] = []
            if view.layout_differs:
                layout = view.result["layout"]
                messages.append(strings.PROOFSHEET_NOTE_LAYOUT.format(
                    sp=layout["source_paragraphs"], tp=layout["target_paragraphs"],
                    sl=layout["source_lines"], tl=layout["target_lines"],
                ))
            labels: list[str] = []
            for finding in view.result["findings"]:
                label = strings.MANUSCRIPT_L1_RULES.get(finding["rule_id"])
                if label and label not in labels:
                    labels.append(label)
            if labels:
                messages.append(strings.PROOFSHEET_NOTE_STRUCTURE.format(rules="、".join(labels)))
            if messages:
                add(view.index, strings.PROOFSHEET_NOTE_JOINER.join(messages))

        return {
            index: strings.PROOFSHEET_NOTE_JOINER.join(parts)
            for index, parts in sorted(notes.items())
        }

    def _collision_gate_state_for_request(
        self,
        request: clqa.ConsistencyPropagationRequest,
        direction: str,
        personal_entries,
        official: clqa.OfficialTermIndex,
    ) -> str:
        if direction not in ("en", "zh"):
            return "checked"
        if clqa.find_official_term_collision(request.source, direction, official) is not None:
            return "checked"
        needs_collision_gate = (
            request.kind == "personal_glossary_drift"
            or any(e["direction"] == direction and clqa._collision_key(e["source"]) == clqa._collision_key(request.source)
                   for e in personal_entries)
        )
        if not needs_collision_gate:
            return "checked"
        state = self.provenance.official_collision_state(request.source, direction)
        if state == "unscheduled":
            self.provenance.check_terms([(request.source, direction)])
            state = self.provenance.official_collision_state(request.source, direction)
        return state

    def _changed_review_targets(self) -> tuple[int, ...]:
        if self._changed_review and self._changed_review[0] is self._controller.edits.ownership.revision:
            return self._changed_review[1]
        return ()

    def _review_changed_covers_whole_document(self) -> bool:
        return sum(pair.status == STATUS_READY for pair in self._controller.edits.current_pairs()) <= 1

    def _sync_review_changed_button(self) -> None:
        if hasattr(self, "consistency_card"):
            targets = self._changed_review_targets()
            self.consistency_card.set_review_changed_action(
                len(targets),
                enabled=self._api_client.is_configured and not self._busy(),
                tooltip="" if self._api_client.is_configured else strings.TOOLTIP_NEEDS_ENDPOINT,
                whole_document=bool(targets) and self._review_changed_covers_whole_document(),
            )

    def _sync_active_consistency_preview(self, official: clqa.OfficialTermIndex) -> None:
        preview = self.consistency_card.active_preview
        if preview is not None and not preview.stale:
            self._open_consistency_preview(
                preview.request, preview.source_label, preview.target_label, refresh=official,
            )

    def _open_consistency_preview(
        self,
        request: clqa.ConsistencyPropagationRequest,
        source_label: str,
        target_label: str,
        *,
        refresh: clqa.OfficialTermIndex | None = None,
    ) -> clqa.ConsistencyPropagationPreview | None:
        if refresh is None and (not self._input_ready() or self._translating()):
            return None
        personal_entries = self._termbase_store.entries if self._termbase_store.usable else ()
        official = self._collect_official_terms() if refresh is None else refresh
        direction = self._controller.edits.meta("direction")
        if direction not in ("en", "zh"):
            return None
        collision_state = self._collision_gate_state_for_request(
            request, direction, personal_entries, official
        )
        reviewed = self._consistency_scan.snapshot
        previous = self.consistency_card.active_preview if refresh is not None else None
        if (previous and reviewed and previous.snapshot == reviewed and previous.snapshot.rules == reviewed.rules
                and previous.collision_state == collision_state
                and previous.official_collision == clqa.find_official_term_collision(request.source, direction, official)):
            preview = previous
        else:
            if reviewed is not None and reviewed == request.expected_snapshot:
                request = replace(request, expected_snapshot=reviewed)
            preview = self._controller.preview_consistency_fix(
                request, source_label=source_label, target_label=target_label,
                personal_terms=personal_entries, official_terms=official, collision_state=collision_state,
            )
        if preview is None:
            return None
        if preview.stale:
            if refresh is not None:
                self.consistency_card.mark_preview_stale()
            else:
                self._consistency_feedback = strings.MANUSCRIPT_CONSISTENCY_STALE
                self._refresh_consistency_lqa(schedule_lookup=False, force=True)
                self.status_label.setText(self._consistency_feedback)
            return None
        notice_override = ""
        if request.kind == "personal_glossary_drift" and request.entry_kind == "avoid":
            notice_override = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_AVOID_BLOCK.format(source=source_label)
        self.consistency_card.render_preview(
            preview,
            enabled=not self._translating(),
            on_apply=self._apply_active_consistency_preview,
            on_recheck=self._recheck_active_consistency_preview,
            on_cancel=self._cancel_active_consistency_preview,
            on_jump=self._jump_to_span,
            on_goto_official=lambda s=preview.source_label: self._goto_official_term_finding(s),
            refresh=refresh is not None,
            notice_override=notice_override,
        )
        if refresh is not None:
            return preview
        self.terms_track_button.setChecked(True)
        self._open_inspector(self.inspector_scroll, self.consistency_card)
        if preview.official_collision is not None:
            self.status_label.setText(strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source=source_label))
        elif preview.truncated:
            self.status_label.setText(strings.MANUSCRIPT_CONSISTENCY_TRUNCATED)
        elif (notice := self._collision_state_notice(preview.collision_state, source_label)) is not None:
            self.status_label.setText(notice)
        return preview

    def _open_termbase_entry_preview(
        self,
        entry: TermbaseEntry,
        *,
        expected_identity: tuple[int, str | None, int, str] | None = None,
    ) -> clqa.ConsistencyPropagationPreview | None:
        if expected_identity is not None and expected_identity != self._current_manuscript_identity():
            return None
        direction = self._controller.edits.meta("direction")
        if entry.get("direction") != direction or direction not in ("en", "zh"):
            feedback = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_DIRECTION_MISMATCH
            self._consistency_feedback = feedback
            self._refresh_consistency_lqa(schedule_lookup=False, force=True)
            self.status_label.setText(feedback)
            return None
        source = str(entry.get("source") or "").strip()
        raw_target = str(entry.get("target") or "").strip()
        kind = entry.get("kind") or "preferred_term"
        expected_target = source if kind == "do_not_translate" else raw_target
        request = clqa.ConsistencyPropagationRequest(
            kind="personal_glossary_drift",
            source=source,
            entry_id=str(entry.get("id") or ""),
            raw_target=raw_target,
            expected_target=expected_target,
            entry_kind=kind,  # type: ignore[arg-type]
            segment_indices=None,
            expected_snapshot=self._controller.consistency_snapshot(),
        )
        return self._open_consistency_preview(request, source, expected_target)

    def _recheck_active_consistency_preview(self) -> None:
        preview = self.consistency_card.active_preview
        if preview is None or not self._input_ready() or self._translating():
            return
        direction = self._controller.edits.meta("direction")
        if direction in ("en", "zh"):
            state = self.provenance.official_collision_state(preview.request.source, direction)
            if state == "failed":
                self.retry_official_collision_check(preview.request.source)
        fresh_request = replace(preview.request, expected_snapshot=self._controller.consistency_snapshot())
        self._open_consistency_preview(fresh_request, preview.source_label, preview.target_label)

    def _cancel_active_consistency_preview(self) -> None:
        self.consistency_card.clear_preview()

    def _goto_official_term_finding(self, source_term: str) -> None:
        self._show_track(TRACK_TERMS)
        target_key = clqa._collision_key(source_term)
        if not target_key or self._report is None:
            return
        matches = [
            row_idx for row_idx, finding in enumerate(self._report.get("findings") or ())
            if isinstance(finding, Mapping) and isinstance(span := finding.get("source_span"), Mapping)
            and clqa._collision_key(str(span.get("text") or "")) == target_key
        ]
        if matches:
            self._reveal_finding(next(filter(self.is_finding_visible, matches), matches[0]))

    def _apply_active_consistency_preview(self, selected_segments: tuple[int, ...]) -> None:
        preview = self.consistency_card.active_preview
        if preview is None or not self._input_ready() or self._translating():
            return
        personal_entries = self._termbase_store.entries if self._termbase_store.usable else ()
        official = self._collect_official_terms()
        direction = self._controller.edits.meta("direction")
        if direction not in ("en", "zh"):
            return
        collision_state = self._collision_gate_state_for_request(
            preview.request, direction, personal_entries, official
        )
        if collision_state != "checked":
            feedback = self._collision_state_notice(collision_state, preview.source_label) or (
                strings.MANUSCRIPT_CONSISTENCY_COLLISION_FAILED.format(source=preview.source_label)
            )
            self._sync_active_consistency_preview(official)
            self.status_label.setText(feedback)
            return

        result, edit_outcome = self._controller.apply_consistency_preview(
            preview,
            selected_segments,
            personal_terms=personal_entries,
            official_terms=official,
            can_display=self.target_edit.can_display,
            structured_envelope=self._structured,
        )
        if result.rejected:
            self.status_label.setText(strings.MANUSCRIPT_EDIT_REJECTED)
            return
        if result.applied == 0:
            if any(s.reason == "stale_selection" for s in result.skipped_segments):
                self.consistency_card.mark_preview_stale()
                self.status_label.setText(strings.MANUSCRIPT_CONSISTENCY_PREVIEW_STALE)
                return
            if result.truncated:
                feedback = strings.MANUSCRIPT_CONSISTENCY_TRUNCATED
            elif any(s.reason == "official_collision" for s in result.skipped_segments):
                feedback = strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source=preview.source_label)
            else:
                feedback = strings.MANUSCRIPT_CONSISTENCY_NONE_APPLIED.format(
                    source=preview.source_label,
                    skipped=result.skipped,
                )
            self._consistency_feedback = feedback
            self._refresh_consistency_lqa(official=official, schedule_lookup=False, force=True)
            self.status_label.setText(feedback)
            return

        unchecked_count = max(0, len(preview.patches) - result.applied)
        skipped_count = len(preview.skipped_segments)
        if unchecked_count > 0 or skipped_count > 0:
            parts = [strings.MANUSCRIPT_CONSISTENCY_PREVIEW_PART_APPLIED.format(n=result.applied)]
            if unchecked_count > 0:
                parts.append(strings.MANUSCRIPT_CONSISTENCY_PREVIEW_PART_UNCHECKED.format(n=unchecked_count))
            if skipped_count > 0:
                parts.append(strings.MANUSCRIPT_CONSISTENCY_PREVIEW_PART_SKIPPED.format(n=skipped_count))
            feedback = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_APPLIED_PARTS.format(
                source=preview.source_label,
                target=preview.target_label,
                parts="，".join(parts),
            )
        else:
            feedback = strings.MANUSCRIPT_CONSISTENCY_APPLIED.format(
                source=preview.source_label,
                target=preview.target_label,
                applied=result.applied,
            )

        self.consistency_card.clear_preview()
        self._finish(edit_outcome, editors=True)
        self._save_recovery_snapshot()
        self._changed_review = (
            self._controller.edits.ownership.revision,
            clqa.map_lqa_segments_to_review_pairs(self._controller.edits.current_pairs(), result.post_target_spans),
        )
        self._consistency_feedback = feedback
        self._refresh_derived()
        self.status_label.setText(feedback)

    def _review_last_applied_consistency_segments(self) -> bool:
        """Explicit on-demand scoped re-review for segments changed by the last batch apply."""
        if not self._input_ready() or self._busy() or not self._api_client.is_configured:
            return False
        targets = self._changed_review_targets()
        if not targets:
            self._sync_review_changed_button()
            return False
        whole_document = self._review_changed_covers_whole_document()
        started = self._controller.reviews.start_scoped_review(targets)
        if not started:
            return False
        self._open_inspector(self.inspector_scroll)
        self._changed_review = None
        self._sync_review_changed_button()
        self.status_label.setText(
            strings.MANUSCRIPT_CONSISTENCY_REVIEW_WHOLE_STARTED
            if whole_document
            else strings.MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED_STARTED.format(n=len(targets))
        )
        return True

    def _refresh_my_terms(self, *, completed=False, derived=False) -> None:
        """The person's own terms found in the source text now on screen."""
        official: clqa.OfficialTermIndex | None = None
        if self.reference_scroll.isVisibleTo(self):
            official = self._collect_official_terms()
            edits = self._controller.edits
            self.my_terms.set_context_and_official_terms(
                edits.ownership, edits.meta("direction"), official,
                text_key=(edits.ownership.journal, edits.source_revision),
            )
            queries = [(hit.entry["source"], hit.entry["direction"]) for hit in self.my_terms.matches.matches]
            if queries:
                self.provenance.check_terms(queries)
            if self._active_termbase_dialog is not None:
                self._active_termbase_dialog.set_official_terms(official)
        elif self._active_termbase_dialog is not None:
            official = self._collect_official_terms()
            self._active_termbase_dialog.set_official_terms(official)
        if completed or not self._derived_timer.isActive():
            self._refresh_consistency_lqa(official=official, check_rules=not derived)

    def show_termbase_dialog(
        self,
        _checked: bool = False,
        *,
        source: str = "",
        target: str = "",
        direction: str | None = None,
        kind: str | None = None,
        note: str = "",
    ) -> None:
        """Manage the termbase; the list of hits follows every change."""
        self._open_inspector(self.reference_scroll)
        official = self._collect_official_terms()
        origin_identity = self._current_manuscript_identity()
        preview_entry: list[TermbaseEntry] = []

        def _capture_preview_entry(entry: TermbaseEntry) -> None:
            if self._current_manuscript_identity() != origin_identity:
                return
            preview_entry.append(entry)

        dialog = TermbaseDialog(
            self._termbase_store,
            self,
            official_terms=official,
            official_query_requester=lambda s, d: self.provenance.check_terms([(s, d)]),
            on_save_and_preview=_capture_preview_entry,
        )
        if source or target or direction is not None or kind is not None or note:
            dialog.prefill(
                source=source,
                target=target,
                direction=direction or self._controller.edits.meta("direction"),
                kind=kind or "preferred_term",
                note=note,
            )
        # A termbase change through this dialog can stale a pending offer
        # (its target entry may have moved); drop the bar before refreshing.
        dialog.changed.connect(self._hide_tm_promote_bar)
        dialog.changed.connect(self._refresh_my_terms)
        self._active_termbase_dialog = dialog
        try:
            dialog.exec()
        finally:
            if self._active_termbase_dialog is dialog:
                self._active_termbase_dialog = None
            dialog.deleteLater()
        self._refresh_my_terms()
        if preview_entry and self._current_manuscript_identity() == origin_identity:
            self._open_termbase_entry_preview(preview_entry[-1], expected_identity=origin_identity)

    def _promote_from_term_finding(self) -> None:
        if not self._input_ready():
            return
        index = self.current_finding_index()
        if not self._current_report_index(index):
            return
        finding = self._report["findings"][index]
        direction = self._controller.edits.meta("direction")
        source_text = (finding.get("source_span") or {}).get("text") or ""
        target_text = self.terms_page.replacement_edit.text().strip()
        if not target_text:
            target_span = finding.get("target_span")
            if isinstance(target_span, dict) and isinstance(target_span.get("text"), str):
                target_text = target_span["text"]
            elif len(finding.get("candidates") or ()) == 1:
                target_text = finding["candidates"][0].get(direction, "")
        self.show_termbase_dialog(
            source=source_text,
            target=target_text,
            direction=direction,
            kind="preferred_term",
        )

    def _promote_from_semantic_issue(self) -> None:
        if not self._input_ready():
            return
        issue = self._current_issue()
        if issue is None:
            return
        direction = self._controller.edits.meta("direction")
        source_text = (
            issue.source_span["text"]
            if issue.source_span and issue.source_span.get("text")
            else (issue.issue.get("source_excerpt") or "")
        )
        decision = sessions.decision_for(issue, self._controller.edits.decision_index())
        option = self._controller.reviews.selected_option(
            issue, self.semantic_page.issue_alternative_button.isChecked()
        )
        if self.semantic_page.adjust_area.isVisible() and self.semantic_page.adjust_edit.toPlainText().strip():
            target_text = self.semantic_page.adjust_edit.toPlainText().strip()
        elif decision is not None and decision.get("applied_text"):
            target_text = decision["applied_text"]
        elif option is not None:
            target_text = option[0]
        elif issue.target_span and issue.target_span.get("text"):
            target_text = issue.target_span["text"]
        else:
            target_text = issue.issue.get("target_excerpt") or ""
        self.show_termbase_dialog(
            source=source_text,
            target=target_text,
            direction=direction,
            kind="preferred_term",
        )

    def _promote_from_editor(self, side: str | None = None) -> None:
        if not self._input_ready():
            return
        source_selected = self.source_edit.selected_raw_text().strip()
        target_selected = self.target_edit.selected_raw_text().strip()
        if not source_selected and not target_selected:
            match = self.find_bar.current_match()
            if match is not None:
                if match.side == "source":
                    source_selected = match.text.strip()
                else:
                    target_selected = match.text.strip()
            elif self.semantic_page.isVisibleTo(self) and self._current_issue() is not None:
                self._promote_from_semantic_issue()
                return
            elif self.terms_page.isVisibleTo(self) and 0 <= self.current_finding_index() < (
                len(self._report["findings"]) if self._report is not None else 0
            ):
                self._promote_from_term_finding()
                return
        self.show_termbase_dialog(
            source=source_selected,
            target=target_selected,
            direction=self._controller.edits.meta("direction"),
            kind="preferred_term",
        )
