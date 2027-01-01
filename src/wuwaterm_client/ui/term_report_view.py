"""Qt rows and selection for one review in reading order or grouped by term."""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker

from .. import segment_records as sr
from .. import strings
from . import review_states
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
        index = self.current_finding_index()
        if index < 0:
            return self._review_position
        return self.terms_page.findings.current_row_id(), self._finding_record(index), index

    @property
    def _report(self) -> dict | None:
        return self._terms.report if self._terms is not None else None

    def _clear_term_rows(self, *, force: bool = False) -> None:
        self._review_position = self._finding_position()
        self._terms = None
        self._term_summary = None
        if not force and not self.terms_page.isVisibleTo(self) and self._payload.get("segments"):
            # Retain the hidden model rows so reopening diffs incrementally
            # via apply_rows() instead of cold-inserting and re-sorting every row.
            self._term_rows_dirty = True
            return
        self._term_rows_dirty = False
        self._render_ambiguous()
        self.terms_page.findings.clear()
        self.terms_page.findings.hide()
        self.terms_page.term_toolbar.hide()

    def _show_term_report(self, report: dict, *, state: str = "current") -> None:
        self._show_review(sr.term_review(self._controller.edits.ownership, self._payload, document=report, state=state), state, quiet=False)
        self._update_controls()

    def _can_restore_segment_terms(self) -> bool:
        return bool(self._payload.get("segments")) and self._review_state in (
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

    def _restore_segment_terms(self, *, details: bool = False) -> bool:
        """A cleared report stays deferred until its header or rows are needed."""
        if self._terms is not None or not self._can_restore_segment_terms():
            return False
        if details or self.terms_page.isVisibleTo(self):
            return self._show_segment_term_report()
        if self._term_summary is not None or not self.inspector_scroll.isVisibleTo(self):
            return False
        return self._show_segment_term_report(summary_only=True)

    def _show_segment_term_report(self, *, summary_only: bool = False) -> bool:
        if not self._payload.get("segments"):
            return False
        edits, reviews = self._controller.edits, self._controller.reviews
        if edits.records(reviews.term_basis) is None:
            return False
        state = "saved" if reviews.term_basis is None else "current"
        if summary_only:
            self._term_summary = sr.segment_term_summary(
                edits.review_payload(), edits.current_pairs(), reviews.term_basis,
                reviews.review_features(), reviews.report_scope_indices,
            )
            if self._term_summary is None:
                return False
            self._set_review_state(state)
            return True
        terms = sr.term_review(
            edits.ownership, edits.review_payload(), edits.current_pairs(), basis=reviews.term_basis,
            features=reviews.review_features(), scope=reviews.report_scope_indices,
        )
        if terms is None:
            return False
        self._show_review(terms, state, quiet=True)
        return True

    def _show_review(self, terms: sr.TermReview, state: str, *, quiet: bool) -> None:
        empty = self._terms is None and not terms.places and not terms.ambiguous
        self._review_position = self._finding_position()
        self._terms = terms
        self._term_summary = terms.summary()
        if self.memory_scroll.isVisibleTo(self) or self.reference_scroll.isVisibleTo(self):
            self._refresh_tm_panel()
        self._set_review_state(state, request_id=terms.report["request_id"])

        if quiet and empty:
            if self.terms_page.findings.source_model.rowCount():
                with QSignalBlocker(self.terms_page.findings):
                    self.terms_page.findings.clear()
                self.terms_page.findings.hide()
                self.terms_page.term_toolbar.hide()
            if self.terms_page.ambiguous_list.source_model.rowCount():
                with QSignalBlocker(self.terms_page.ambiguous_list):
                    self.terms_page.ambiguous_list.clear()
                self._render_ambiguous()
            self._term_rows_dirty = False
            # The edit already cleared both lists. Only the coverage and the
            # empty-state message can change when no findings survived.
            self._render_finding(-1)
        elif not self.terms_page.isVisibleTo(self) and (terms.places or terms.ambiguous):
            if quiet and self._payload.get("segments"):
                # Keep segmented rows intact while hidden; reopening diffs into
                # them incrementally instead of resetting and re-sorting all rows.
                self._term_rows_dirty = True
            else:
                # Fresh document report while hidden: drop previous report's rows
                # and project only the latest report when the inspector opens.
                with QSignalBlocker(self.terms_page.findings), QSignalBlocker(self.terms_page.ambiguous_list):
                    self.terms_page.findings.clear()
                    self.terms_page.ambiguous_list.clear()
                self._term_rows_dirty = True
        else:
            self._show_term_rows(quiet=quiet)

    def _show_term_rows(self, *, quiet: bool) -> None:
        self._term_rows_dirty = False
        previous, ref, row = self._review_position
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
        with QSignalBlocker(self.terms_page.findings):
            self.terms_page.findings.set_filter_key(self.terms_page.term_filter_combo.currentData())
            self.terms_page.findings.apply_rows(rows)

        # A segment refresh must not move the caret or scroll the editors.
        if quiet or self._controller.reviews.term_mode == "segments":
            resolved = self.terms_page.findings.source_model.row_for_id(previous)
            if resolved >= 0:
                row = resolved
            elif quiet and ref is not None:
                owner = self._replacement_owner
                if (owner and owner[0] == previous and self.terms_page.replacement_edit.text() != owner[2]
                        and ref[0] < len(self._payload["segments"])
                        and self._payload["segments"][ref[0]]["status"] == "pending"):
                    # The same word in a different window must not take a typed replacement.
                    with QSignalBlocker(self.terms_page.findings):
                        self.terms_page.findings.setCurrentRow(-1)
                    self._render_finding(-1)
                    self._render_ambiguous()
                    return
                row = next((p["finding_index"] for p in terms.places if p["ref"] == ref), row)
        else:
            row = -1
        self._refresh_term_list(quiet=quiet, preferred_index=row)
        self._render_ambiguous()

    def _group_status_label(self, group: dict) -> str:
        """The group header's status word. A saved result's basis is not the live
        one yet, so a group that waits only for that check names the check
        rather than a state this session cannot vouch for."""
        if group.get("saved_count") and group["status"] == "pending":
            return strings.MANUSCRIPT_TERM_GROUP_STATUS_SAVED
        return strings.MANUSCRIPT_TERM_GROUP_STATUS.get(group["status"], group["status"])

    def _refresh_term_list(self, *, quiet: bool = False, preferred_index: int = -1) -> None:
        listing = self.terms_page.findings
        mode = self._effective_term_view()
        with QSignalBlocker(self.terms_page.term_view_combo), QSignalBlocker(listing):
            self.terms_page.term_view_combo.setCurrentIndex(self.terms_page.term_view_combo.findData(mode))
            listing.set_filter_key(self.terms_page.term_filter_combo.currentData())
            target_col = 0 if mode == "grouped" else -1
            if listing.proxy_model.sortColumn() != target_col:
                listing.proxy_model.sort(target_col)
            if not self.select_finding_index(preferred_index) and listing.count():
                listing.setCurrentRow(0)
            self.terms_page.term_toolbar.setVisible(bool(listing.source_model.rowCount()))
            listing.setVisible(bool(listing.count()))
        selected = self.current_finding_index()
        if quiet or selected < 0:
            self._render_finding(selected)
        else:
            self._select_finding(selected)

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
        header = strings.MANUSCRIPT_TERM_GROUP_HEADER.format(
            surface=group["surface"], count=group["count"], status=self._group_status_label(group),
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
