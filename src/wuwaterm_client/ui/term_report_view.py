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
        place = self._current_place()
        return (place["row_id"], place["ref"], place["finding_index"]) if place else self._review_position

    @property
    def _report(self) -> dict | None:
        return self._terms.report if self._terms is not None else None

    def _clear_term_rows(self, *, force: bool = False) -> None:
        self._review_position = self._finding_position()
        self._terms = None
        self._term_summary = None
        self._term_rows_dirty = not force and not self.terms_page.isVisibleTo(self) and bool(self._payload.get("segments"))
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

    def _restore_segment_terms(self, *, details: bool = False) -> None:
        """A cleared report stays deferred until its header or rows are needed."""
        if self._terms is None and self._can_restore_segment_terms() and (
                details or self.terms_page.isVisibleTo(self) or
                (self._term_summary is None and self.inspector_scroll.isVisibleTo(self))):
            self._show_segment_term_report(details=details)

    def _show_segment_term_report(self, *, details: bool = False) -> bool:
        edits, reviews = self._controller.edits, self._controller.reviews
        if not self._payload.get("segments") or edits.records(reviews.term_basis) is None:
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
        if (owner and owner[0] == previous and self.terms_page.replacement_edit.text() != owner[2]
                and ref[0] < len(self._payload["segments"]) and self._payload["segments"][ref[0]]["status"] == "pending"):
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
