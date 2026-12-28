"""Qt rows and selection for one review in reading order or grouped by term."""
from __future__ import annotations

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

    def _finding_position(self):
        index = self.current_finding_index()
        if index < 0:
            return self._review_position
        return self.findings.current_row_id(), self._finding_record(index), index

    @property
    def _report(self) -> dict | None:
        return self._terms.report if self._terms is not None else None

    def _clear_term_rows(self) -> None:
        self._review_position = self._finding_position()
        self._terms = None
        self._render_ambiguous()
        self.findings.clear()
        self.term_groups.clear()
        self.term_toolbar.hide()
        self.term_groups.hide()

    def _show_term_report(self, report: dict, *, state: str = "current") -> None:
        self._show_review(sr.term_review(self._controller.edits.ownership, self._payload, document=report, state=state), state, quiet=False)

    def _show_segment_term_report(self) -> None:
        if not self._payload.get("segments"):
            return
        edits, reviews = self._controller.edits, self._controller.reviews
        if edits.records(reviews.term_basis) is None:
            return
        terms = sr.term_review(
            edits.ownership, edits.review_payload(), edits.current_pairs(), basis=reviews.term_basis,
            features=reviews.review_features(), views=reviews.record_views, scope=reviews.report_scope_indices,
        )
        if terms is not None:
            self._show_review(terms, "saved" if reviews.term_basis is None else "current", quiet=True)

    def _show_review(self, terms: sr.TermReview, state: str, *, quiet: bool) -> None:
        previous, ref, fallback = self._finding_position()
        row = self.current_finding_index()
        self._terms = terms
        self._refresh_tm_panel()
        self._set_review_state(state, request_id=terms.report["request_id"])

        # Both lists point back to the same place. Apply each model once,
        # preserving persistent indexes for unchanged rows.
        order = [None] * len(terms.places)
        grouped = []
        for group in terms.groups:
            gid = ("group", group["surface"])
            keys = frozenset(key for key in TERM_FILTER_KEYS if sr.group_matches_filter(group, key))
            status = self._group_status_label(group)
            header = strings.MANUSCRIPT_TERM_GROUP_HEADER.format(
                surface=group["surface"], count=group["count"], status=status,
                distribution=group["distribution_text"],
            )
            if group["saved_count"]:
                header += "\n" + strings.MANUSCRIPT_TERM_SAVED_NOTE
            unchecked = group["unverified_segments"]
            if unchecked:
                header += "\n" + strings.MANUSCRIPT_TERM_GROUP_UNVERIFIED.format(
                    count=len(unchecked), segments="、".join(f"#{n}" for n in unchecked),
                )
            grouped.append(ReviewRow(
                text=header, state_label=status,
                state=review_states.for_group(group["status"], saved=bool(group["saved_count"])),
                aux_data=("group_occ", gid, group["occurrences"][0]["row_id"]),
                selectable=False, filter_keys=keys, row_id=("group_header", gid), group_id=gid,
            ))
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
                if actual:
                    summary = actual + " · " + summary
                badge = review_states.for_verdict(place["verdict"], saved=saved, recheck=stale)
                order[place["finding_index"]] = ReviewRow(
                    text=f'{place["surface"]}\n{summary}', state=badge, user_data=fid,
                    filter_keys=keys, row_id=fid, group_id=gid,
                )
                if actual is None and place["verdict"] != "not_evaluated":
                    summary = strings.MANUSCRIPT_TERM_TARGET_MISS + " · " + summary
                target_label = strings.MANUSCRIPT_TERM_HIT
                if actual is None:
                    target_label = (strings.MANUSCRIPT_TERM_PAIRED if place["passage"]
                                    else strings.MANUSCRIPT_TERM_WINDOW)
                context = dict(segment=place["segment_number"], summary=summary, target_label=target_label,
                               source_context=place["source_context"], target_context=place["target_context"])
                grouped.append(ReviewRow(
                    text=strings.MANUSCRIPT_TERM_OCCURRENCE_ROW.format(**context),
                    tooltip=strings.MANUSCRIPT_TERM_OCCURRENCE_TOOLTIP.format(**context),
                    state=badge, user_data=fid, filter_keys=keys, row_id=("group_occ", gid, fid), group_id=gid,
                ))
        for widget, rows in ((self.findings, order), (self.term_groups, grouped)):
            widget.blockSignals(True)
            widget.apply_rows(rows)
            widget.blockSignals(False)

        # A segment refresh must not move the caret or scroll the editors.
        if quiet or self._term_mode == "segments":
            resolved = self.findings.source_model.row_for_id(previous)
            if resolved >= 0:
                row = resolved
            elif quiet and ref is not None:
                row = next((p["finding_index"] for p in terms.places if p["ref"] == ref),
                           row if row >= 0 else fallback)
        else:
            row = -1
        self._refresh_term_lists(quiet=quiet, preferred_index=row)
        if quiet and self.current_finding_index() >= 0:
            self._offer_replacement(self.current_finding_index())
        self._render_ambiguous()


    def _group_status_label(self, group: dict) -> str:
        """The group header's status word. A saved result's basis is not the live
        one yet, so a group that waits only for that check names the check
        rather than a state this session cannot vouch for."""
        if group.get("saved_count") and group["status"] == "pending":
            return strings.MANUSCRIPT_TERM_GROUP_STATUS_SAVED
        return strings.MANUSCRIPT_TERM_GROUP_STATUS.get(group["status"], group["status"])

    def _refresh_term_lists(self, *, quiet: bool = False, preferred_index: int = -1) -> None:
        report = self._report
        total = len(report["findings"]) if report is not None else 0
        mode = self._effective_term_view()
        self._syncing_term_selection = True
        try:
            self.term_view_combo.blockSignals(True)
            self.term_view_combo.setCurrentIndex(max(0, self.term_view_combo.findData(mode)))
            self.term_view_combo.blockSignals(False)
            self.term_filter_combo.blockSignals(True)
            self.term_filter_combo.setCurrentIndex(max(0, self.term_filter_combo.findData(self._term_filter)))
            self.term_filter_combo.blockSignals(False)

            self.term_groups.blockSignals(True)
            self.term_groups.set_filter_key(self._term_filter)
            self.term_groups.blockSignals(False)

            self.findings.blockSignals(True)
            self.findings.set_filter_key(self._term_filter)
            self.findings.blockSignals(False)

            self._update_term_list_visibility()
            if total == 0:
                self._render_finding(-1)
                return

            selected = preferred_index if self.is_finding_visible(preferred_index) else -1
            if selected < 0:
                if mode == "grouped":
                    for proxy_row in range(self.term_groups.count()):
                        f_idx = self._finding_index_for_group_row(self.term_groups.row_at_proxy(proxy_row))
                        if f_idx >= 0 and self.is_finding_visible(f_idx):
                            selected = f_idx
                            break
                elif self.findings.count() > 0:
                    selected = self.findings.source_row_for_proxy(0)

            self.findings.blockSignals(True)
            self.select_finding_index(selected)
            self.findings.blockSignals(False)
            self._sync_group_row_to_finding(selected)
        finally:
            self._syncing_term_selection = False

        if quiet or selected < 0:
            self._render_finding(selected)
            self._update_controls()
        else:
            self._select_finding(selected)
