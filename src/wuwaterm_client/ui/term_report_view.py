"""Turning a term report into the workbench's term-track rows.

Split out of ``manuscript_view.py``: everything that reads a report and writes
the two term lists, the group headers and the folded ambiguous names, lives
here. It stays a mixin of :class:`~wuwaterm_client.ui.manuscript_view.ManuscriptView`
rather than a separate collaborator because every row it builds is described by
state the view holds (the report, the pairing, the filter, the caret's row), and
moving the method bodies onto a delegate would only add a forwarding layer that
has to keep the same signatures by hand.

``ManuscriptView`` inherits these methods unchanged, so a call such as
``view._show_term_report(report)`` resolves exactly as before.
"""
from __future__ import annotations

from collections.abc import Hashable, Sequence
from typing import Any

from .. import segment_records as sr
from .. import strings
from ..manuscript import is_ambiguous_mention
from ..services.review_coordinator import build_document_term_groups as _build_doc_term_groups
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

    def _show_term_report(self, report: dict, *, state: str = "current", refs: list | None = None,
                          recheck: list | None = None, saved: list | None = None,
                          ambiguous: list | None = None) -> None:
        """List a report's findings. ``refs``, ``recheck`` and ``saved`` belong to a
        long manuscript's findings: their records, whether each awaits a re-check,
        and whether each comes from a saved result whose basis this session has
        not checked against the live server yet; ``ambiguous`` holds its
        ambiguous one-character names. A document report's ambiguous names are
        taken out here: they are listed apart, folded, and never counted with
        the judged findings (manuscript-v5 SPEC "Reason ambiguous_mention")."""
        if refs is None:
            held = [f for f in report["findings"] if is_ambiguous_mention(f)]
            if held:
                coverage = report.get("coverage") or {}
                report = {**report, "findings": [f for f in report["findings"] if not is_ambiguous_mention(f)]}
                if isinstance(coverage.get("not_evaluated"), int):
                    report["coverage"] = {**coverage, "not_evaluated": max(0, coverage["not_evaluated"] - len(held))}
            self._ambiguous = [(finding, None) for finding in held]
        else:
            self._ambiguous = list(ambiguous or [])
        prev_index = self.current_finding_index()
        prev_row_id = self._finding_row_id_at(prev_index) if prev_index >= 0 else self._quiet_row_id
        prev_ref = self._finding_record(prev_index) if prev_index >= 0 else self._quiet_ref
        fallback_index = prev_index if prev_index >= 0 else self._quiet_fallback_index
        # Rebuilt from the records (after an edit, an action or a segment of a
        # run): the list keeps its place without locating anything, so the
        # caret and the status line stay as they are.
        quiet = refs is not None
        self._report = report
        # A report is where the dictionary revision comes from: the memory's
        # staleness reading follows it, without waiting for the next caret stop.
        self._refresh_tm_panel()
        self._finding_refs = list(refs or [])
        self._finding_recheck = list(recheck or [False] * len(report["findings"]))
        self._finding_saved = list(saved or [False] * len(report["findings"]))
        self._set_review_state(state, request_id=report["request_id"])

        records = (self._records() or []) if refs is not None else None
        finding_row_ids = self._build_finding_row_ids(report["findings"], refs, records)
        self._finding_row_ids = finding_row_ids
        self._finding_index_by_id = {row_id: idx for idx, row_id in enumerate(finding_row_ids)}

        if refs is not None:
            groups = sr.group_term_occurrences(
                records or [], self._current_pairs(),
                self._payload["source"], self._payload["target"], self._payload["direction"],
                alignments=self._payload["alignments"], basis=self._term_basis,
                features=self._controller.review_features(), file_features=self._payload.get("review_features"),
            )
        else:
            groups = self._build_document_term_groups(report)
        self._term_groups_data = groups
        seen_group_ids: dict[tuple[Any, ...], int] = {}
        group_identities: list[tuple[Any, ...]] = []
        group_filter_keys: list[frozenset[str]] = []
        group_id_by_finding: dict[int, Hashable] = {}
        matched_by_index: list[frozenset[str]] = [frozenset() for _ in report["findings"]]
        for grp in groups:
            group_id = self._group_identity(grp, seen_group_ids)
            keys = frozenset(key for key in TERM_FILTER_KEYS if sr.group_matches_filter(grp, key))
            if any(
                0 <= occ["finding_index"] < len(self._finding_saved) and self._finding_saved[occ["finding_index"]]
                for occ in grp["occurrences"]
            ):
                keys = (keys - {"confirmed"}) | frozenset({"all", "unhandled", "pending"})
            group_identities.append(group_id)
            group_filter_keys.append(keys)
            for occ in grp["occurrences"]:
                f_idx = occ["finding_index"]
                if 0 <= f_idx < len(matched_by_index):
                    matched_by_index[f_idx] = keys
                    group_id_by_finding.setdefault(f_idx, group_id)
        if not groups and report["findings"]:
            for idx, f in enumerate(report["findings"]):
                if self._finding_saved[idx]:
                    status = "pending"
                elif f["verdict"] == "not_evaluated":
                    status = "not_evaluated"
                elif f["verdict"] == "verified_constraint" and state == "current":
                    status = "confirmed"
                else:
                    status = "pending"
                matched_by_index[idx] = (
                    frozenset({"all", status})
                    if status == "confirmed"
                    else frozenset({"all", "unhandled", status})
                )
        self._finding_group_status = matched_by_index

        finding_rows: list[ReviewRow] = []
        for index, finding in enumerate(report["findings"]):
            source_span = finding.get("source_span") or {}
            target_span = finding.get("target_span") or {}
            target_text = target_span.get("text")
            verdict = sr.localized_verdict_label(
                finding["verdict"],
                finding.get("reason") if finding["verdict"] == "not_evaluated" else None,
            )
            if self._finding_saved[index]:
                verdict = strings.MANUSCRIPT_TERM_SAVED_NOTE
            second_line = f"{target_text} · {verdict}" if target_text else verdict
            choice = self._choice_at(index)
            if choice is not None:
                second_line += " · " + (strings.MANUSCRIPT_FINDING_CHOSEN if choice["confirmed"]
                                        else strings.MANUSCRIPT_FINDING_RECONFIRM)
            if self._finding_recheck[index]:
                second_line += " · " + strings.MANUSCRIPT_FINDING_RECHECK
            finding_rows.append(
                ReviewRow(
                    text=f'{source_span.get("text", "")}\n{second_line}',
                    state=review_states.for_verdict(
                        finding["verdict"],
                        saved=self._finding_saved[index],
                        recheck=self._finding_recheck[index],
                    ),
                    # The stable id, never the index: the inspector resolves this
                    # row's business finding from it, and an index here would make
                    # every row behind an inserted or removed finding a different
                    # row (one add/remove rewrote 99.98% of the list).
                    user_data=finding_row_ids[index],
                    filter_keys=matched_by_index[index] or frozenset({"all", "pending"}),
                    row_id=finding_row_ids[index],
                    group_id=group_id_by_finding.get(index),
                )
            )
        if report["findings"]:
            group_rows, group_row_id_by_finding = self._build_term_group_rows(
                groups, group_identities, group_filter_keys
            )
        else:
            group_rows, group_row_id_by_finding = [], {}
        self._group_row_id_by_finding = group_row_id_by_finding

        self.findings.blockSignals(True)
        self.findings.set_filter_key(self._term_filter)
        self.findings.apply_rows(finding_rows)
        self.findings.blockSignals(False)

        self.term_groups.blockSignals(True)
        self.term_groups.set_filter_key(self._term_filter)
        self.term_groups.apply_rows(group_rows)
        self.term_groups.blockSignals(False)

        row = prev_index
        if quiet:
            if prev_row_id is not None and prev_row_id in self._finding_index_by_id:
                row = self._finding_index_by_id[prev_row_id]
            elif prev_ref is not None and refs and prev_ref in refs:
                row = refs.index(prev_ref)
            elif row < 0:
                row = fallback_index
        elif self._term_mode == "segments":
            if prev_row_id is not None and prev_row_id in self._finding_index_by_id:
                row = self._finding_index_by_id[prev_row_id]

        preferred = row if 0 <= row < len(report["findings"]) and (quiet or self._term_mode == "segments") else -1
        self._refresh_term_lists(quiet=quiet, preferred_index=preferred)
        if quiet and self.findings.current_row_id() != prev_row_id:
            self._offer_replacement(self.current_finding_index())
        self._render_ambiguous()

    def _build_document_term_groups(self, report: dict) -> list[dict]:
        """Group findings of a short/document-mode report with the same rules."""
        return _build_doc_term_groups(self._payload, report, review_state=self._review_state)

    def _group_status_label(self, group: dict) -> str:
        """The group header's status word. A saved result's basis is not the live
        one yet, so a group that waits only for that check names the check
        rather than a state this session cannot vouch for."""
        if group.get("saved_count") and group["status"] == "pending":
            return strings.MANUSCRIPT_TERM_GROUP_STATUS_SAVED
        return strings.MANUSCRIPT_TERM_GROUP_STATUS.get(group["status"], group["status"])

    def _build_term_group_rows(
        self,
        groups: Sequence[dict],
        group_identities: Sequence[tuple[Any, ...]],
        group_filter_keys: Sequence[frozenset[str]],
    ) -> tuple[list[ReviewRow], dict[Hashable, Hashable]]:
        """Build all term-group header and occurrence rows with complete ``filter_keys``."""
        group_rows: list[ReviewRow] = []
        group_row_id_by_finding: dict[Hashable, Hashable] = {}
        seen_occ_ids: dict[tuple[Hashable, Hashable], int] = {}
        for group, group_id, filter_keys in zip(groups, group_identities, group_filter_keys):
            header_text = strings.MANUSCRIPT_TERM_GROUP_HEADER.format(
                surface=group["surface"],
                count=group["count"],
                status=self._group_status_label(group),
                distribution=group["distribution_text"],
            )
            if group.get("saved_count"):
                header_text += "\n" + strings.MANUSCRIPT_TERM_SAVED_NOTE
            if group["unverified_segments"]:
                header_text += "\n" + strings.MANUSCRIPT_TERM_GROUP_UNVERIFIED.format(
                    count=len(group["unverified_segments"]),
                    segments="、".join(f"#{n}" for n in group["unverified_segments"]),
                )
            occ_rows: list[ReviewRow] = []
            for occ in group["occurrences"]:
                f_idx = occ["finding_index"]
                f_id = self._finding_row_id_at(f_idx)
                occ_row_id = self._group_occ_identity(
                    group_id,
                    f_id if f_id is not None else ("finding_index", f_idx),
                    seen_occ_ids,
                )
                summary_parts = []
                if occ["actual_translation"] is not None:
                    summary_parts.append(occ["actual_translation"])
                elif occ["verdict"] != "not_evaluated":
                    summary_parts.append(strings.MANUSCRIPT_TERM_TARGET_MISS)
                summary_parts.append(
                    strings.MANUSCRIPT_TERM_SAVED_NOTE if occ["freshness"] == "saved"
                    else occ["verdict_label"]
                )
                if occ["choice"] is not None:
                    summary_parts.append(
                        strings.MANUSCRIPT_FINDING_CHOSEN
                        if occ["choice"]["confirmed"]
                        else strings.MANUSCRIPT_FINDING_RECONFIRM
                    )
                if occ["freshness"] == "stale":
                    summary_parts.append(strings.MANUSCRIPT_FINDING_RECHECK)
                summary_str = " · ".join(summary_parts)
                row_text = strings.MANUSCRIPT_TERM_OCCURRENCE_ROW.format(
                    segment=occ["segment_number"],
                    summary=summary_str,
                    source_context=occ["source_context"],
                    target_context=occ["target_context"],
                )
                tooltip = strings.MANUSCRIPT_TERM_OCCURRENCE_TOOLTIP.format(
                    segment=occ["segment_number"],
                    summary=summary_str,
                    source_context=occ["source_context"],
                    target_context=occ["target_context"],
                )
                if f_id is not None:
                    group_row_id_by_finding.setdefault(f_id, occ_row_id)
                occ_rows.append(
                    ReviewRow(
                        text=row_text,
                        state=review_states.for_verdict(
                            occ["verdict"],
                            saved=occ["freshness"] == "saved",
                            recheck=occ["freshness"] == "stale",
                        ),
                        tooltip=tooltip,
                        # The occurrence's place by identity, never its index: the
                        # group lists are rebuilt on every segment update, and an
                        # index would make every occurrence behind an inserted or
                        # removed finding differ from the row it replaced.
                        user_data=f_id if f_id is not None else ("finding_index", f_idx),
                        filter_keys=filter_keys,
                        row_id=occ_row_id,
                        group_id=group_id,
                    )
                )
            first_occ_row_id = occ_rows[0].row_id if occ_rows else None
            group_rows.append(
                ReviewRow(
                    text=header_text,
                    state_label=self._group_status_label(group),
                    state=review_states.for_group(
                        group["status"], saved=bool(group.get("saved_count"))
                    ),
                    user_data=None,
                    aux_data=first_occ_row_id,
                    selectable=False,
                    filter_keys=filter_keys,
                    row_id=("group_header", group_id),
                    group_id=group_id,
                )
            )
            group_rows.extend(occ_rows)
        return group_rows, group_row_id_by_finding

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
                    selected = self._finding_index_for_proxy_row(0)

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
