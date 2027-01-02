"""Qt rows and selection for one review in reading order or grouped by term."""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker

from .. import segment_records as sr
from .. import strings
from ..document_edits import REASON_FAILED, REASON_FULL, CommandOutcome
from . import review_states
from .icons import icon
from .review_models import ReviewRow

# The term-view status filters: the key a filter stores, in the order the combo
# lists them, and the label it shows for it. ``TERM_FILTER_KEYS`` is derived, so
# a filter is added or renamed in one place and the combo follows.
TERM_FILTER_LABELS: dict[str, str] = {
    "unhandled": strings.MANUSCRIPT_TERM_FILTER_UNHANDLED,
    "all": strings.MANUSCRIPT_TERM_FILTER_ALL,
    "inconsistent": strings.MANUSCRIPT_TERM_FILTER_INCONSISTENT,
    "pending": strings.MANUSCRIPT_TERM_FILTER_PENDING,
    "not_evaluated": strings.MANUSCRIPT_TERM_FILTER_NOT_EVALUATED,
    "confirmed": strings.MANUSCRIPT_TERM_FILTER_CONFIRMED,
}
TERM_FILTER_KEYS = tuple(TERM_FILTER_LABELS)


class TermReportMixin:
    """The terms tab: a report's findings, groups and status filters."""

    _review_position = (None, None, -1)
    _term_rows_dirty = False

    def _reset_term_selection(self):
        self._review_position = (None, None, -1)
        self._replacement_owner = None
        self.terms_page.replacement_edit.clear()

    def _finding_position(self):
        place = self._current_place()
        return (place["row_id"], place["ref"], place["finding_index"]) if place else self._review_position

    @property
    def _report(self) -> dict | None:
        return self._terms.report if self._terms is not None else None

    def _clear_term_rows(self, *, force: bool = False) -> None:
        self._review_position = self._finding_position()
        self._terms = None
        self._term_summary = None
        self._term_rows_dirty = not force and not self.terms_page.isVisibleTo(self) and bool(self._controller.edits.meta("segments"))
        if not self._term_rows_dirty:
            self._clear_term_lists()

    def _clear_term_lists(self) -> None:
        page = self.terms_page
        with QSignalBlocker(page.findings), QSignalBlocker(page.ambiguous_list):
            for listing in (page.findings, page.ambiguous_list):
                if listing.source_model.rowCount():
                    listing.clear()
        page.findings.hide()
        page.term_toolbar.hide()
        page.ambiguous_area.hide()
        page.ambiguous_toggle.hide()

    def _show_term_report(self, report: dict, *, state: str = "current") -> None:
        terms = sr.term_review(self._controller.edits.ownership, self._payload, document=report, state=state)
        self._show_review(terms, state, quiet=False)
        self._update_controls()

    def _can_restore_segment_terms(self) -> bool:
        return bool(self._controller.edits.meta("segments")) and self._review_state in (
            "none", "history", "stale", "saved", "current",
        )

    def _reference_findings(self):
        """Reference and memory need the matched spellings, even with the track closed."""
        if self._terms is not None:
            yield from self._report["findings"]
        elif self._can_restore_segment_terms():
            edits, reviews = self._controller.edits, self._controller.reviews
            payload = edits.review_payload()
            for record, _ in sr.segment_term_records(
                payload, edits.current_pairs(), reviews.term_basis, reviews.review_features(),
            ):
                report = sr.expand_result(record, payload["source"], payload["target"])
                yield from (f for f in report["findings"] if not sr.is_ambiguous_mention(f))

    def _restore_segment_terms(self, *, details: bool = False) -> None:
        """A cleared report stays deferred until its header or rows are needed."""
        if self._terms is None and self._can_restore_segment_terms() and (
                details or self.terms_page.isVisibleTo(self) or
                (self._term_summary is None and self.inspector_scroll.isVisibleTo(self))):
            self._show_segment_term_report(details=details)

    def _show_segment_term_report(self, *, details: bool = False) -> bool:
        edits, reviews = self._controller.edits, self._controller.reviews
        if not edits.meta("segments") or edits.records(reviews.term_basis) is None:
            return False
        state = "saved" if reviews.term_basis is None else "current"
        payload, pairs = edits.review_payload(), edits.current_pairs()
        features, scope = reviews.review_features(), reviews.report_scope_indices
        if not details and not self.terms_page.isVisibleTo(self):
            self._clear_term_rows()
            self._term_summary = sr.segment_term_summary(payload, pairs, reviews.term_basis, features, scope)
            if self._term_summary is not None:
                self._controller.reviews.set_review_state(state)
            return self._term_summary is not None
        terms = sr.term_review(edits.ownership, payload, pairs, basis=reviews.term_basis, features=features, scope=scope)
        if terms is None:
            return False
        self._show_review(terms, state, quiet=True)
        return True

    def _show_review(self, terms: sr.TermReview, state: str, *, quiet: bool) -> None:
        self._review_position = self._finding_position()
        self._terms, self._term_summary = terms, terms.summary()
        if self.memory_scroll.isVisibleTo(self) or self.reference_scroll.isVisibleTo(self):
            self._follow_references()
        self._controller.reviews.set_review_state(state, request_id=terms.report["request_id"])

        self._term_rows_dirty = not self.terms_page.isVisibleTo(self)
        if not self._term_rows_dirty:
            self._show_term_rows(quiet=quiet)
        elif not quiet:  # Only segmented reports can reconcile retained rows.
            self._clear_term_lists()

    def _show_term_rows(self, *, quiet: bool) -> None:
        self._term_rows_dirty = False
        terms = self._terms
        # The source model stays in manuscript order. Qt maps this same
        # selection through both the status filter and the term sort.
        rows = [None] * len(terms.places)
        for rank, group in enumerate(terms.groups):
            keys = frozenset(key for key in TERM_FILTER_KEYS if sr.group_matches_filter(group, key))
            for place in group["occurrences"]:
                fid = place["row_id"]
                saved, stale = place["freshness"] == "saved", place["freshness"] == "stale"
                actual, choice = place["actual_translation"], place["choice"]
                summary = strings.MANUSCRIPT_TERM_SAVED_NOTE if saved else place["verdict_label"]
                if choice is not None:
                    summary += " · " + (strings.MANUSCRIPT_FINDING_CHOSEN if choice["confirmed"]
                                        else strings.MANUSCRIPT_FINDING_RECONFIRM)
                if stale:
                    summary += " · " + strings.MANUSCRIPT_FINDING_RECHECK
                target_label = strings.MANUSCRIPT_TERM_HIT
                if actual is None:
                    target_label = (strings.MANUSCRIPT_TERM_PAIRED if place["passage"]
                                    else strings.MANUSCRIPT_TERM_WINDOW)
                title = " ".join(place["surface"].split())
                if actual:
                    title += " → " + " ".join(actual.split())
                elif place["verdict"] != "not_evaluated":
                    title += " · " + strings.MANUSCRIPT_TERM_TARGET_MISS
                segment = place["segment_number"]
                rows[place["finding_index"]] = ReviewRow(
                    text=f"#{segment}  {title}\n{summary} · {place['source_context']}",
                    tooltip=strings.MANUSCRIPT_TERM_OCCURRENCE_TOOLTIP.format(
                        segment=segment, summary=summary, target_label=target_label,
                        source_context=place["source_context"], target_context=place["target_context"]),
                    state=review_states.for_verdict(place["verdict"], saved=saved, recheck=stale),
                    user_data=fid, group=rank, filter_keys=keys, row_id=fid,
                )
        self._refresh_term_list(quiet=quiet, rows=rows)
        self._render_ambiguous()

    def _restored_finding(self, quiet: bool) -> int | None:
        if not quiet and self._controller.reviews.term_mode != "segments":
            return -1
        previous, ref, row = self._review_position
        resolved = self.terms_page.findings.source_model.row_for_id(previous)
        if resolved >= 0:
            return resolved
        if not quiet or ref is None:
            return row
        owner = self._replacement_owner
        segments = self._controller.edits.meta("segments") or ()
        if (owner and owner[0] == previous and self.terms_page.replacement_edit.text() != owner[2]
                and ref[0] < len(segments) and segments[ref[0]]["status"] == "pending"):
            return None  # Never hand a typed replacement to another occurrence.
        return next((p["finding_index"] for p in self._terms.places if p["ref"] == ref), row)

    def _refresh_term_list(self, *, quiet: bool = False, rows: list[ReviewRow] | None = None) -> None:
        page, listing = self.terms_page, self.terms_page.findings
        mode = self._effective_term_view()
        index = self.current_finding_index()
        with QSignalBlocker(page.term_view_combo), QSignalBlocker(listing):
            page.term_view_combo.setCurrentIndex(page.term_view_combo.findData(mode))
            listing.set_filter_key(page.term_filter_combo.currentData())
            if rows is not None:
                listing.apply_rows(rows)
                index = self._restored_finding(quiet)
            column = 0 if mode == "grouped" else -1
            if listing.proxy_model.sortColumn() != column:
                listing.proxy_model.sort(column)
            if index is None:
                listing.setCurrentRow(-1)
            elif not self.select_finding_index(index) and listing.count():
                listing.setCurrentRow(0)
            page.term_toolbar.setVisible(bool(listing.source_model.rowCount()))
            listing.setVisible(bool(listing.count()))
        self._render_finding(self.current_finding_index(), locate=not quiet)

    def _show_distribution(self, index: int) -> None:
        """Keep the selected term's other renderings visible as the reader scrolls."""
        row = self.terms_page.findings.source_model.row_at(index)
        group = self._terms.groups[row.group] if self._terms and row is not None else None
        if group is None:
            self.terms_page.finding_title.setToolTip("")
            self.terms_page.terms_note.setToolTip("")
            self.terms_page.terms_note.setText(strings.MANUSCRIPT_TERMS_NOTE)
            self.terms_page.terms_note.setVisible(self._report is None)
            return
        unchecked = group["unverified_segments"]
        self.terms_page.terms_note.setVisible(len(group["distribution"]) > 1 or bool(unchecked) or bool(group["saved_count"]))
        status = group["status"]
        label = (strings.MANUSCRIPT_TERM_GROUP_STATUS_SAVED if group["saved_count"] and status == "pending"
                 else strings.MANUSCRIPT_TERM_GROUP_STATUS.get(status, status))
        header = strings.MANUSCRIPT_TERM_GROUP_HEADER.format(
            surface=group["surface"], count=group["count"], status=label,
            distribution=group["distribution_text"],
        )
        if group["saved_count"]:
            header += "\n" + strings.MANUSCRIPT_TERM_SAVED_NOTE
        if unchecked:
            header += "\n" + strings.MANUSCRIPT_TERM_GROUP_UNVERIFIED.format(
                count=len(unchecked), segments="、".join(f"#{n}" for n in unchecked),
            )
        self.terms_page.finding_title.setToolTip(header)
        self.terms_page.terms_note.setToolTip(header)
        self.terms_page.terms_note.setText("\n".join(line[:77] + "…" if len(line) > 78 else line
                                          for line in header.splitlines()[:4]))

    def _flush_terms(self) -> None:
        if not self.terms_page.isVisibleTo(self):
            return
        self._restore_segment_terms()
        if self._term_rows_dirty:
            self._clear_term_rows(force=True) if self._terms is None else self._show_term_rows(quiet=True)
        self._refresh_consistency_lqa(defer=True)

    def current_finding_index(self) -> int:
        return self.terms_page.findings.current_source_row()

    def select_finding_index(self, index: int) -> bool:
        proxy_row = self.terms_page.findings.proxy_row_for_source(index) if index >= 0 else -1
        self.terms_page.findings.setCurrentRow(proxy_row)
        return proxy_row >= 0

    def is_finding_visible(self, index: int) -> bool:
        return self._current_report_index(index) and self.terms_page.findings.proxy_row_for_source(index) >= 0

    def _current_report_index(self, index: int) -> bool:
        return bool(self._terms and not self._term_rows_dirty and 0 <= index < len(self._terms.places))

    def _effective_term_view(self) -> str:
        return self._term_view_override or ("grouped" if self._controller.edits.long_now() else "order")

    def _render_finding(self, index: int, *, locate: bool = False) -> None:
        finding = self._report["findings"][index] if self._current_report_index(index) else None
        self._show_position()
        self._show_distribution(index)
        self._render_inspector_hint()
        reliable = finding is not None and self.target_edit.matches_span(self._terms.places[index]["target_span"])
        self.terms_page.render_finding(
            self._terms, index, self._controller.edits.meta("segments"), self.report_label.text(),
            verified=self._term_basis is not None, reliable=reliable,
        )
        if finding is None:
            self._update_replacement()
            return
        self._update_term_actions()
        self._offer_replacement(finding)
        if not locate:
            return
        with self.scroll_sync.suspended():
            source_ok = self.source_edit.select_raw_span(finding.get("source_span"))
            target_ok = self.target_edit.select_raw_span(finding.get("target_span"))
            passage = self._terms.places[index]["passage"]
            if source_ok and not target_ok and passage:
                self.target_edit.set_raw_cursor_offset(passage[0])
        if self._inspector_layout_pending:
            self._recenter_editors_after_layout = True
        self.status_label.setText(strings.MANUSCRIPT_LOCATED if source_ok and target_ok
                                  else strings.MANUSCRIPT_TERM_PAIRED_NOTE if source_ok and passage
                                  else strings.MANUSCRIPT_PARTIAL_LOCATION)

    def _current_place(self):
        index = self.current_finding_index()
        return self._terms.places[index] if self._current_report_index(index) else None

    def _update_term_actions(self) -> None:
        place = self._current_place() if self._term_basis is not None else None
        current = self._current_ambiguous()
        self.terms_page.set_busy(
            self._translating(), self.composing,
            can_choose=place is not None and place["ref"] is not None,
            can_remove=place is not None and place["choice"] is not None,
            can_resolve=current is not None and self._ambiguous_choosable(current[1]),
        )

    def _apply_parts_edit(self, outcome: CommandOutcome, message: str) -> None:
        if outcome.reason == REASON_FAILED:
            self.status_label.setText(strings.MANUSCRIPT_TERM_CHOICE_FAILED)
        elif self._commit(outcome, editors=False):
            self.status_label.setText(message)
            self._refresh_derived(parts_changed=True)

    def _choose_term(self) -> None:
        place = self._current_place()
        if not self._input_ready() or self._term_basis is None or not place or (ref := place["ref"]) is None:
            return
        candidate_id = self.terms_page.choice_combo.currentData()
        choice = sr.OFFICIAL_PAIR if candidate_id else sr.NOT_A_TERM
        self._apply_parts_edit(self._controller.edits.choose_term(*ref, choice, candidate_id or None),
                               strings.MANUSCRIPT_TERM_CHOICE_RECORDED)

    def _unchoose_term(self) -> None:
        if self._input_ready() and (place := self._current_place()) and place["choice"] and (ref := place["ref"]) is not None:
            self._apply_parts_edit(self._controller.edits.unchoose_term(*ref), strings.MANUSCRIPT_TERM_CHOICE_REMOVED)

    def _ambiguous_choice(self, finding: dict, ref: tuple[int, int, int] | None) -> dict | None:
        if ref is not None:
            segments = self._controller.edits.meta("segments") or ()
            if ref[0] >= len(segments):
                return None
            return next((c for c in segments[ref[0]]["choices"]
                         if (c["source_span"]["start"], c["source_span"]["end"]) == ref[1:]), None)
        return self._controller.edits.document_choice_at(finding)

    def _ambiguous_row_text(self, finding: dict, ref: tuple[int, int, int] | None) -> str:
        span = finding["source_span"]
        text = (strings.MANUSCRIPT_AMBIGUOUS_ITEM.format(text=span["text"], number=ref[0] + 1) if ref is not None
                else strings.MANUSCRIPT_AMBIGUOUS_ITEM_DOCUMENT.format(
                    text=span["text"], start=span["start"] + 1, end=span["end"]))
        if (choice := self._ambiguous_choice(finding, ref)) is not None:
            staged = (strings.MANUSCRIPT_FINDING_CHOSEN if ref is not None and choice["confirmed"]
                      else strings.MANUSCRIPT_FINDING_RECONFIRM if ref is not None
                      else strings.MANUSCRIPT_AMBIGUOUS_STAGED)
            text += f"\n{self.terms_page.describe_choice(choice)} · {staged}"
        return text

    def _render_ambiguous(self) -> None:
        items = self._terms.ambiguous if self._terms is not None else ()
        count, page = len(items), self.terms_page
        expanded = page.ambiguous_toggle.isChecked()
        page.ambiguous_toggle.setText((strings.MANUSCRIPT_AMBIGUOUS_HIDE if expanded
                                       else strings.MANUSCRIPT_AMBIGUOUS_SHOW).format(count=count))
        page.ambiguous_toggle.setIcon(icon("chevron-down" if expanded else "chevron-right"))
        page.ambiguous_toggle.setVisible(bool(count))
        listing = page.ambiguous_list
        row = listing.currentRow()
        if count or listing.count():
            with QSignalBlocker(listing):
                listing.set_rows([ReviewRow(text=self._ambiguous_row_text(finding, ref), state=review_states.UNEVALUATED,
                                            state_label=strings.MANUSCRIPT_VERDICT_NOT_EVALUATED)
                                  for finding, ref in items])
                listing.setCurrentRow(row if 0 <= row < count else (0 if count else -1))
        page.ambiguous_area.setVisible(bool(count) and expanded)
        self._render_ambiguous_actions()

    def _current_ambiguous(self) -> tuple[dict, tuple[int, int, int] | None] | None:
        row = self.terms_page.ambiguous_list.currentRow()
        return self._terms.ambiguous[row] if self._terms and 0 <= row < len(self._terms.ambiguous) else None

    def _ambiguous_choosable(self, ref: tuple[int, int, int] | None) -> bool:
        if self.composing or self._translating():
            return False
        if ref is not None:
            return self._term_basis is not None
        latest = self._controller.edits.latest_trusted()
        return latest is not None and not latest["report"]["truncated"]

    def _render_ambiguous_actions(self) -> None:
        current, page = self._current_ambiguous(), self.terms_page
        page.ambiguous_actions.setVisible(current is not None)
        if current is None:
            page.ambiguous_combo.clear()
            page.ambiguous_state.clear()
            page.ambiguous_state.hide()
            return
        finding, ref = current
        choice = self._ambiguous_choice(finding, ref)
        page.fill_candidates(page.ambiguous_combo, finding["candidates"], choice)
        self._update_term_actions()
        free = self._ambiguous_choosable(ref)
        state = (strings.MANUSCRIPT_TERM_CHOICE_WAIT if not free and (ref is None or self._term_basis is None)
                 else strings.MANUSCRIPT_AMBIGUOUS_NONE if choice is None
                 else strings.MANUSCRIPT_TERM_CHOICE_CHOSEN.format(choice=page.describe_choice(choice)))
        page.ambiguous_state.setText(state)
        page.ambiguous_state.show()

    def _adopt_ambiguous(self) -> None:
        if (current := self._current_ambiguous()) is None:
            return
        wanted = self.terms_page.ambiguous_combo.currentData()
        if (candidate := next((c for c in current[0]["candidates"] if c["candidate_id"] == wanted), None)) is not None:
            self._choose_ambiguous(candidate)

    def _select_ambiguous(self, _row: int) -> None:
        self._render_ambiguous_actions()
        if (current := self._current_ambiguous()) is None:
            return
        with self.scroll_sync.suspended():
            located = self.source_edit.select_raw_span(current[0]["source_span"])
        self.target_edit.setExtraSelections([])
        self.status_label.setText(strings.MANUSCRIPT_LOCATED if located else strings.MANUSCRIPT_PARTIAL_LOCATION)

    def _choose_ambiguous(self, candidate: dict | None) -> None:
        current = self._current_ambiguous()
        if current is None or not self._input_ready() or not self._ambiguous_choosable(current[1]):
            return
        finding, ref = current
        message = (strings.MANUSCRIPT_AMBIGUOUS_ADOPTED.format(zh=candidate["zh"], en=candidate["en"])
                   if candidate is not None else strings.MANUSCRIPT_AMBIGUOUS_IGNORED.format(text=finding["source_span"]["text"]))
        row = self.terms_page.ambiguous_list.currentRow()
        if ref is not None:
            choice = sr.OFFICIAL_PAIR if candidate is not None else sr.NOT_A_TERM
            self._apply_parts_edit(self._controller.edits.choose_term(
                *ref, choice, candidate["candidate_id"] if candidate is not None else None), message)
        else:
            latest = self._controller.edits.latest_trusted()
            outcome = self._controller.edits.choose_document(finding, candidate)
            if outcome.reason == REASON_FULL:
                self.status_label.setText(strings.MANUSCRIPT_TERM_CHOICE_FAILED)
                return
            if not outcome.committed or latest is None:
                return
            self._commit(outcome, editors=False)
            self._show_term_report(latest["report"])
            self.status_label.setText(message)
        if 0 <= row < self.terms_page.ambiguous_list.count():
            self.terms_page.ambiguous_list.setCurrentRow(row)

    def _update_replacement(self) -> None:
        place = self._current_place()
        span = place and place["target_span"]
        value = self.terms_page.replacement_edit.text()
        self.terms_page.replace_button.setEnabled(bool(
            value and span and value != span.get("text") and not self.composing and self.target_edit.matches_span(span)
        ))

    def _preview_term_choice(self, option: int) -> None:
        index = self.current_finding_index()
        if (self.terms_page.replacement_area.isHidden() or self.terms_page.replacement_edit.isModified()
                or not self._current_report_index(index)):
            return
        finding = self._report["findings"][index]
        if not self.target_edit.matches_span(finding.get("target_span")):
            return
        chosen = self.terms_page.choice_combo.itemData(option)
        direction = self._controller.edits.meta("direction")
        offer = next((c[direction] for c in finding["candidates"] if c["candidate_id"] == chosen), "")
        self.terms_page.replacement_edit.setText(offer)

    def _offer_replacement(self, finding: dict) -> None:
        candidates = finding["candidates"]
        offer = candidates[0][self._controller.edits.meta("direction")] if len(candidates) == 1 else ""
        owner = (self.terms_page.findings.current_row_id(), finding["source_span"]["text"], offer)
        if owner != self._replacement_owner:
            self._replacement_owner = owner
            with QSignalBlocker(self.terms_page.replacement_edit):
                self.terms_page.replacement_edit.setText(offer)
        self._update_replacement()

    def _reveal_finding(self, index: int) -> None:
        if not self.is_finding_visible(index):
            self.terms_page.term_filter_combo.setCurrentIndex(max(0, self.terms_page.term_filter_combo.findData("all")))
        if self.current_finding_index() == index or not self.select_finding_index(index):
            self._render_finding(index, locate=True)

    def _replace_one(self) -> None:
        if not self._input_ready() or not (place := self._current_place()):
            return
        span = place["target_span"]
        if not span or not self.target_edit.select_raw_span(span):
            self.status_label.setText(strings.MANUSCRIPT_PARTIAL_LOCATION)
            return
        replacement = self.terms_page.replacement_edit.text()
        if not replacement or replacement == span["text"]:
            return
        raw = self._payload["target"]
        changed = raw[:span["start"]] + replacement + raw[span["end"]:]
        if not self.target_edit.can_display(changed, splice=(span["start"], span["end"], replacement)):
            self.status_label.setText(strings.MANUSCRIPT_EDIT_REJECTED)
            return
        self._replacement_owner = None
        self._apply_edit({"target": changed}, edits=[("target", span["start"], span["end"], len(replacement))])
        self.status_label.setText(strings.MANUSCRIPT_REPLACED)
