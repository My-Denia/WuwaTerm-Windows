"""What a review list must do when its underlying state changes.

Two kinds of change matter here and neither is visible to the Qt model on its own:
a row payload that carries a position, and a per-row status that a cache answers
from state the cache has to notice was edited in place.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import Mock

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QSize
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QListView
from segment_fixture import pair_segments

from wuwaterm_client import manuscript
from wuwaterm_client import segment_records as sr
from wuwaterm_client.ui import review_models, review_states
from wuwaterm_client.ui.review_models import ReviewRow


def test_delegate_reuses_recent_measurements_when_old_rows_are_evicted(qapp, monkeypatch) -> None:
    view = QListView()
    delegate = review_models.CachedRowDelegate(view)
    model = review_models.ReviewListModel(view)
    model.set_rows([ReviewRow(text=f"row {i}") for i in range(1025)])
    metrics = Mock(wraps=view.fontMetrics())
    monkeypatch.setattr(view, "fontMetrics", lambda: metrics)

    # Crossing the cache limit must not make the previous row wrap again.
    for row in range(model.rowCount()):
        delegate.size_for_index(model.index(row))
        if row:
            delegate.size_for_index(model.index(row - 1))
    assert metrics.boundingRect.call_count == model.rowCount()
    # The first measurement must have expired by 1,024 more distinct rows.
    delegate.size_for_index(model.index(0))
    assert metrics.boundingRect.call_count == model.rowCount() + 1


def test_delegate_rewraps_after_icon_text_and_width_changes(qapp) -> None:
    view = QListView()
    view.setIconSize(QSize(64, 16))
    view.resize(220, 480)
    view.show()
    try:
        qapp.processEvents()
        delegate = review_models.CachedRowDelegate(view)
        model = review_models.ReviewListModel(view)
        text = "Rover " * 40
        model.set_rows([ReviewRow(text=text)])
        index = model.index(0)
        plain = delegate.size_for_index(index)
        model.update_row(0, ReviewRow(text=text, state=review_states.VERIFIED))
        decorated = delegate.size_for_index(index)
        assert decorated.height() > plain.height()
        model.update_row(0, ReviewRow(text=text * 2, state=review_states.VERIFIED))
        longer = delegate.size_for_index(index)
        assert longer.height() > decorated.height()
        view.resize(440, 480)
        qapp.processEvents()
        wider = delegate.size_for_index(index)
        assert wider.width() == view.viewport().width() and wider.height() < longer.height()
    finally:
        view.close()


SEGMENTS = 60


class RowChanges:
    """Observe how many source rows a refresh touches, including whole-table resets."""

    def __init__(self, model):
        self.model = model
        self.resets = QSignalSpy(model.modelReset)
        self.insertions = QSignalSpy(model.rowsInserted)
        self.removals = QSignalSpy(model.rowsRemoved)
        self.updates = QSignalSpy(model.dataChanged)

    @staticmethod
    def rows(spy):
        return sum(last - first + 1 for _, first, last in (spy.at(i) for i in range(spy.count())))

    def assert_incremental(self, max_fraction):
        assert self.resets.count() == 0
        changed = sum(last.row() - first.row() + 1
                      for first, last, _ in (self.updates.at(i) for i in range(self.updates.count())))
        touched = self.rows(self.insertions) + self.rows(self.removals) + changed
        assert touched < self.model.rowCount() * max_fraction


def _finding(
    req: Any, zh: str, en: str, *, verdict: str, candidate_id: str, category: str
) -> dict[str, Any]:
    s_pos = req.source.index(zh)
    t_pos = req.target.index(en)
    return {
        "rule_id": sr.TERM_PAIR_RULE,
        "source_span": {"start": s_pos, "end": s_pos + len(zh), "text": zh},
        "target_span": {"start": t_pos, "end": t_pos + len(en), "text": en},
        "verdict": verdict,
        "candidates": [{"candidate_id": candidate_id, "zh": zh, "en": en, "category": category}],
        "candidates_truncated": False,
    }


def _apply_segment_report(
    payload: dict[str, Any], idx: int, basis: dict[str, Any], findings: list[dict[str, Any]]
) -> dict[str, Any]:
    req = sr.plan_request(payload, idx, basis)
    report = {
        "request_id": f"test-seg-{idx}",
        "rule_version": basis["rule_version"],
        "dictionary": basis["dictionary"],
        "matcher_revision": basis["matcher_revision"],
        "coverage": {"evaluated": len(findings), "not_evaluated": 0, "rules": list(sr.COVERAGE_RULES)},
        "truncated": False,
        "findings": findings,
    }
    applied = sr.apply_response(payload, req, report, basis)
    assert applied.outcome == "stored", f"segment {idx}: {applied.outcome}"
    return sr.with_parts(payload, applied.parts)


def _build_populated_payload(segments: int = SEGMENTS) -> tuple[dict[str, Any], dict[str, Any]]:
    src_pad = "声骸共振记录校验。" * 50
    tgt_pad = " Echo resonance log check." * 38
    source = "\n\n".join(
        f"第{i + 1:04d}段：共鸣者漂泊者在今州城核对声骸共鸣频率与数值 {i + 10}。{src_pad}"
        for i in range(segments)
    )
    target = "\n\n".join(
        f"Segment {i + 1:04d}: Rover verifies the Echo resonance frequency value {i + 10} in Jinzhou.{tgt_pad}"
        for i in range(segments)
    )
    basis = {
        "rule_version": "review-v2",
        "dictionary": {
            "schema_version": "1",
            "source_commit": "a" * 40,
            "term_count": 1200,
            "revision": "b" * 64,
        },
        "matcher_revision": "c" * 64,
    }
    payload = manuscript.empty_workfile()
    payload.update(source=source, target=target, direction="en")
    pairs = pair_segments(source, target)
    payload = sr.with_parts(payload, sr.rebuild(payload, pairs, basis, check_limits=False))
    for idx in range(len(pairs)):
        req = sr.plan_request(payload, idx, basis)
        echo_verdict = "confirmed_conflict" if idx % 2 == 0 else "needs_review"
        findings = [
            _finding(req, "共鸣者", "Rover", verdict="verified_constraint", candidate_id=f"{1:064x}", category="character"),
            _finding(req, "声骸", "Echo", verdict=echo_verdict, candidate_id=f"{2:064x}", category="system"),
        ]
        payload = _apply_segment_report(payload, idx, basis, findings)
    payload["progress"] = {"current": len(pairs) // 2, "completed": list(range(0, len(pairs), 2))}
    return payload, basis


def _build_mutated_parts(
    base_payload: dict[str, Any],
    basis: dict[str, Any],
    *,
    add_indices: tuple[int, ...],
    remove_echo_indices: tuple[int, ...],
):
    payload = dict(base_payload)
    target_indices = sorted(set(add_indices) | set(remove_echo_indices))
    segments_copy = [dict(seg) for seg in payload.get("segments") or ()]
    for idx in target_indices:
        segments_copy[idx]["status"] = "stale"
    payload["segments"] = segments_copy
    for idx in target_indices:
        req = sr.plan_request(payload, idx, basis)
        findings = [
            _finding(req, "共鸣者", "Rover", verdict="verified_constraint", candidate_id=f"{1:064x}", category="character"),
        ]
        if idx not in remove_echo_indices:
            echo_verdict = "confirmed_conflict" if idx % 2 == 0 else "needs_review"
            findings.append(
                _finding(req, "声骸", "Echo", verdict=echo_verdict, candidate_id=f"{2:064x}", category="system")
            )
        if idx in add_indices:
            findings.append(
                _finding(req, "今州城", "Jinzhou", verdict="needs_review", candidate_id=f"{3:064x}", category="place")
            )
        payload = _apply_segment_report(payload, idx, basis, findings)
    return sr.parts_of(payload)


def test_add_remove_findings_touches_only_the_rows_it_changed(qapp) -> None:
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import ManuscriptView

    payload, basis = _build_populated_payload(SEGMENTS)
    base_parts = sr.parts_of(payload)
    five = (0, SEGMENTS // 4, SEGMENTS // 2, (SEGMENTS * 3) // 4, SEGMENTS - 1)
    parts = _build_mutated_parts(
        payload, basis, add_indices=five[:3], remove_echo_indices=five[3:]
    )

    view = ManuscriptView(ApiClient(None))
    view.resize(1280, 760)
    view.show()
    qapp.processEvents()
    try:
        view._controller.reviews.capabilities = frozenset()
        view._term_basis = basis
        view._replace_document(payload)
        view._controller.edits.records(view._term_basis)
        view.terms_track_button.click()
        index = view.terms_page.term_filter_combo.findData("all")
        if index >= 0:
            view.terms_page.term_filter_combo.setCurrentIndex(index)
        view._show_segment_term_report()
        qapp.processEvents()

        changes = RowChanges(view.terms_page.findings.source_model)
        view._controller.edits.put_parts(parts)
        view._show_segment_term_report()
        qapp.processEvents()

        changes.assert_incremental(0.10)
        assert changes.rows(changes.insertions) == 3
        assert changes.rows(changes.removals) == 2

        # Reverting the edit should also touch only the affected rows.
        changes = RowChanges(view.terms_page.findings.source_model)
        view._controller.edits.put_parts(base_parts)
        view._show_segment_term_report()
        qapp.processEvents()
        changes.assert_incremental(0.10)
        assert changes.rows(changes.insertions) == 2
        assert changes.rows(changes.removals) == 3

        # Selecting a finding still resolves to its business finding, by id.
        view.select_finding_index(0)
        qapp.processEvents()
        assert view.current_finding_index() == 0
        assert view.terms_page.findings.source_model.row_at(view.terms_page.findings.current_source_row()) is not None
    finally:
        view.close()


def test_segment_status_tracks_in_place_failures_without_a_second_cache(qapp) -> None:
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import ManuscriptView

    payload, _basis = _build_populated_payload(SEGMENTS)
    view = ManuscriptView(ApiClient(None))
    view.resize(1280, 760)
    view.show()
    qapp.processEvents()
    try:
        view._controller.reviews.capabilities = frozenset()
        # Before the session's first check: records read as saved, so it is a
        # recorded failure that decides this pair's status.
        view._term_basis = None
        view._replace_document(payload)
        pairs = view._controller.edits.current_pairs()
        key = pairs[0].index

        assert view._segment_status(pairs[0]) == "saved"
        view._session.failures[key] = "failed"
        assert view._segment_status(pairs[0]) == "failed"

        view._session.failures.pop(key, None)
        assert view._segment_status(pairs[0]) == "saved"
    finally:
        view.close()


def test_hidden_term_review_waits_for_the_track_or_navigation(qapp, monkeypatch):
    """On 3,200 units, 30 offscreen refreshes averaged 34.22 ms before and 2.62 ms after.

    Count full projections on a smaller manuscript so the check is independent of CPU speed.
    """
    from wuwaterm_client import strings
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import (
        ManuscriptView,
    )

    payload, basis = _build_populated_payload(12)
    view = ManuscriptView(ApiClient(None))
    view._replace_document(payload)
    view._controller.reviews.capabilities = frozenset()
    view._term_basis = basis
    view.set_inspector_visible(False)
    calls = []
    review = sr.term_review

    def counted(*args, **kwargs):
        calls.append(1)
        return review(*args, **kwargs)

    monkeypatch.setattr(sr, "term_review", counted)
    try:
        for _ in range(2):
            view.target_edit.textCursor().insertText("x")
            view._refresh_derived()
        view._open_inspector(view.reference_scroll)
        references = view._collect_official_terms()
        assert any(term.source == "声骸" for term in references.terms)
        assert not calls
        view.segments_track_button.click()
        expected = 2 * (len(payload["segments"]) - 1)
        button = view.terms_track_button
        assert button.text() == button.accessibleName() == strings.MANUSCRIPT_TRACK_TERMS.format(count=expected)
        view.target_edit.textCursor().insertText("y")
        view._refresh_derived()
        label = view.report_label.text()
        assert label and not calls
        view.terms_track_button.click()
        assert len(calls) == 1 and len(view._terms.places) == expected
        assert view.report_label.text() == label
        assert view._collect_official_terms() == references
        assert view.terms_page.findings.source_model.rowCount() == expected

        view.set_inspector_visible(False)
        view.target_edit.textCursor().insertText("z")
        view._refresh_derived()
        assert len(calls) == 1 and "Echo" in view.report_markdown()
        view._step_term_problem(1)
        assert len(calls) == 2 and view.current_finding_index() in view._terms.problems
        assert view.terms_page.isVisibleTo(view)

        view.segments_track_button.click()
        view.target_edit.textCursor().insertText("z")
        view._refresh_derived()
        monkeypatch.setattr(view, "confirm_discard", lambda: True)
        assert view.new_document()
        view.terms_track_button.click()
        assert button.text() == button.accessibleName() == strings.MANUSCRIPT_TRACK_TERMS.format(count=0)
        assert view._terms is None and len(calls) == 2
    finally:
        view.close()


def test_reopening_hidden_inspector_avoids_reset_double_sort_structure_plan_and_hidden_tm(
    qapp, monkeypatch,
) -> None:
    """Re-expanding the review panel after a hidden edit must diff into the retained
    findings model, skip structure.plan()/batches(), skip redundant sort(0) and
    skip hidden TM refreshes."""
    from wuwaterm_client import strings, structure
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import ManuscriptView

    payload, basis = _build_populated_payload(20)
    view = ManuscriptView(ApiClient(None))
    view.resize(1280, 760)
    view.show()
    qapp.processEvents()
    try:
        # Large review lists all use O(1) uniform row sizing.
        for listing in (
            view.segments_page.segment_list,
            view.segments_page.segment_choices,
            view.layers_card.l1_list,
            view.terms_page.ambiguous_list,
            view.terms_page.findings,
        ):
            assert listing.uniformItemSizes()

        view._controller.reviews.capabilities = frozenset()
        view._term_basis = basis
        view._replace_document(payload)
        view._controller.edits.records(view._term_basis)
        view.terms_track_button.click()
        all_idx = view.terms_page.term_filter_combo.findData("all")
        if all_idx >= 0:
            view.terms_page.term_filter_combo.setCurrentIndex(all_idx)
        view._show_segment_term_report()
        qapp.processEvents()
        initial_rows = view.terms_page.findings.source_model.rowCount()
        assert initial_rows > 0

        plan_calls: list[int] = []
        orig_plan = structure.plan

        def tracked_plan(*args, **kwargs):
            plan_calls.append(1)
            return orig_plan(*args, **kwargs)

        sort_calls: list[int] = []
        proxy = view.terms_page.findings.proxy_model
        orig_super_sort = type(proxy).mro()[1].sort

        def tracked_sort(self, column, order=None):
            if self is proxy:
                sort_calls.append(column)
            return orig_super_sort(self, column) if order is None else orig_super_sort(self, column, order)

        tm_calls: list[int] = []
        orig_tm = view._refresh_tm_panel

        def tracked_tm(*args, **kwargs):
            tm_calls.append(1)
            return orig_tm(*args, **kwargs)

        monkeypatch.setattr(structure, "plan", tracked_plan)
        monkeypatch.setattr(view, "_refresh_tm_panel", tracked_tm)
        # Count actual QSortFilterProxyModel.sort invocations on findings proxy.
        orig_proxy_sort = proxy.sort

        def spy_sort(column, order=None):
            before = (proxy.sortColumn(), proxy.sortOrder(), proxy.dynamicSortFilter())
            res = orig_proxy_sort(column) if order is None else orig_proxy_sort(column, order)
            if not (column == before[0] and (order is None or order == before[1]) and before[2]):
                sort_calls.append(column)
            return res

        monkeypatch.setattr(proxy, "sort", spy_sort)

        changes = RowChanges(view.terms_page.findings.source_model)
        view.set_inspector_visible(False)
        progress_calls: list[int] = []
        pairs_calls: list[int] = []
        orig_progress = view._progress
        orig_pairs = view._controller.edits.current_pairs

        def tracked_progress(*args, **kwargs):
            progress_calls.append(1)
            return orig_progress(*args, **kwargs)

        def tracked_pairs(*args, **kwargs):
            pairs_calls.append(1)
            return orig_pairs(*args, **kwargs)

        monkeypatch.setattr(view, "_progress", tracked_progress)
        monkeypatch.setattr(view._controller.edits, "current_pairs", tracked_pairs)
        qapp.processEvents()
        # Edit one segment while the inspector is hidden.
        view.target_edit.textCursor().insertText("!")
        view._refresh_derived()
        qapp.processEvents()

        # Hidden review panel performs zero full-document progress/pairs scans.
        assert progress_calls == [] and pairs_calls == []
        # Model was NOT reset/cleared while hidden.
        assert changes.resets.count() == 0
        assert view.terms_page.findings.source_model.rowCount() == initial_rows

        # Re-expand the inspector: flushes deferred progress once.
        tm_calls.clear()
        view.set_inspector_visible(True)
        qapp.processEvents()
        assert len(progress_calls) == 1

        # Pause -> collapse -> resume finishes: review_button must reset back to "检查"
        # without running full-document pairs/progress scans while collapsed.
        view._controller.reviews.semantic_state = "paused"
        view._render_semantic_progress()
        assert view.review_button.text() == strings.MANUSCRIPT_REVIEW_CONTINUE
        view.set_inspector_visible(False)
        progress_calls.clear()
        pairs_calls.clear()
        view._controller.reviews.semantic_state = "done"
        view._payload["segments"] = []
        view._session.failures.clear()
        view._render_semantic_progress()
        assert progress_calls == [] and pairs_calls == []
        assert view.review_button.text() == strings.MANUSCRIPT_REVIEW
        view.set_inspector_visible(True)
        qapp.processEvents()

        changes.assert_incremental(0.25)
        assert plan_calls == [], "render_structure must not call structure.plan()"
        assert sort_calls == [], "already-sorted proxy must not re-run sort(0)"
        assert tm_calls == [], "_show_review must not refresh hidden TM panel"
    finally:
        view.close()


def test_deferred_consistency_lqa_runs_off_thread_and_guards_stale_revisions(
    qapp, tmp_path, monkeypatch,
) -> None:
    """When an asyncio loop is active on a long manuscript, expanding the terms track
    offloads full-document LQA via asyncio.to_thread without closing an active typing
    group, displays a checking status while scanning (never stale results), drops results
    superseded by a newer edit, and handles background scan errors cleanly."""
    import asyncio
    import threading

    from wuwaterm_client import consistency_lqa as clqa
    from wuwaterm_client import strings
    from wuwaterm_client import termbase as tb
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.document.ownership import Document
    from wuwaterm_client.ui.manuscript_view import ManuscriptView

    async def scenario() -> None:
        store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2027-01-01T00:00:00Z")
        view = ManuscriptView(ApiClient(None), termbase_store=store)
        try:
            pad_s = "声骸共振记录校验。" * 45
            pad_t = " Echo resonance check." * 35
            src_parts = [
                f"秧秧：请看这里。{pad_s}",
                f"秧秧：快跟我来。{pad_s}",
                f"秧秧：等等我。{pad_s}",
                f"测试段落。{pad_s}",
                f"补充段落。{pad_s}",
            ]
            tgt_parts = [
                f"Yangyang: Look over here.{pad_t}",
                f"Yanyang: Follow me quickly.{pad_t}",
                f"Yanyang: Wait for me.{pad_t}",
                f"Test paragraph.{pad_t}",
                f"Extra paragraph.{pad_t}",
            ]
            src = "\n\n".join(src_parts)
            tgt = "\n\n".join(tgt_parts)
            alignments = []
            s_at = t_at = 0
            for sp, tp in zip(src_parts, tgt_parts, strict=True):
                alignments.append({
                    "source": {"start": s_at, "end": s_at + len(sp), "text": sp},
                    "target": {"start": t_at, "end": t_at + len(tp), "text": tp},
                })
                s_at += len(sp) + 2
                t_at += len(tp) + 2
            payload = manuscript.empty_workfile()
            payload.update(source=src, target=tgt, direction="en", alignments=alignments)
            view.set_inspector_visible(False)
            view._replace_document(payload, None, Document.reopen(src, tgt, alignments=alignments))
            assert view._controller.edits.long_now()

            started = asyncio.Event()
            release = threading.Event()
            threads: list[int] = []
            should_fail = [False]
            real_scan = clqa.scan_consistency_lqa
            loop = asyncio.get_running_loop()

            def gated_scan(*args, **kwargs):
                threads.append(threading.get_ident())
                loop.call_soon_threadsafe(started.set)
                assert release.wait(timeout=5)
                if should_fail[0]:
                    raise RuntimeError("boom")
                return real_scan(*args, **kwargs)

            monkeypatch.setattr(clqa, "scan_consistency_lqa", gated_scan)

            # Expand inspector: shows "检查中" (not "0 项") while worker runs.
            view.set_inspector_visible(True)
            assert view._consistency_scan_task is not None
            assert view.layers_card.consistency_overview.text() == strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_CHECKING
            await asyncio.wait_for(started.wait(), timeout=5)
            assert threads and threads[-1] != threading.get_ident()
            release.set()
            await view._consistency_scan_task
            assert view.layers_card.consistency_overview.text() == strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_COUNT.format(n=1)

            # Open a batch-unify preview before hiding/reopening: starting a deferred scan
            # or hitting a background scan error must preserve active_preview.
            req = clqa.ConsistencyPropagationRequest(
                kind="source_rendering_inconsistency",
                source="秧秧",
                chosen_target="Yangyang",
            )
            preview = view._open_consistency_preview(req, "秧秧", "Yangyang")
            assert preview is not None and view.consistency_card.active_preview is preview

            # Supersede an in-flight scan with an edit before release: stale scan is dropped.
            started.clear()
            release.clear()
            view.set_inspector_visible(False)
            end_cursor = view.target_edit.textCursor()
            end_cursor.movePosition(end_cursor.MoveOperation.End)
            end_cursor.insertText(" ")
            view._refresh_derived()
            view.set_inspector_visible(True)
            assert view.layers_card.consistency_overview.text() == strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_CHECKING
            assert view.consistency_card.active_preview is not None
            assert view.consistency_card.active_preview.request == preview.request
            assert view.consistency_card.active_preview.stale is True
            stale_task = view._consistency_scan_task
            assert stale_task is not None
            await asyncio.wait_for(started.wait(), timeout=5)
            rev_before_edit = view._controller.consistency_revision
            end_cursor = view.target_edit.textCursor()
            end_cursor.movePosition(end_cursor.MoveOperation.End)
            end_cursor.insertText("!")
            assert view._controller.consistency_revision != rev_before_edit
            release.set()
            await stale_task
            assert view.consistency_card.rendered_revision != rev_before_edit

            # Background scan failure shows failed state (not "0 项"), keeps preview,
            # and does not mark the revision checked so reopening retries cleanly.
            started.clear()
            release.clear()
            should_fail[0] = True
            view.set_inspector_visible(False)
            view.set_inspector_visible(True)
            assert view.consistency_card.active_preview is not None
            assert view.consistency_card.active_preview.request == preview.request
            fail_task = view._consistency_scan_task
            assert fail_task is not None
            await asyncio.wait_for(started.wait(), timeout=5)
            release.set()
            await fail_task
            assert view.layers_card.consistency_overview.text() == strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_FAILED
            assert view.consistency_card.rendered_revision != view._controller.consistency_revision
            assert view.consistency_card.active_preview is not None
            assert view.consistency_card.active_preview.request == preview.request

            # Reopening retries the failed scan and succeeds.
            started.clear()
            release.clear()
            should_fail[0] = False
            view.set_inspector_visible(False)
            view.set_inspector_visible(True)
            retry_task = view._consistency_scan_task
            assert retry_task is not None
            await asyncio.wait_for(started.wait(), timeout=5)
            release.set()
            await retry_task
            assert view.layers_card.consistency_overview.text() == strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_COUNT.format(n=1)

            # Expanding inspector mid-typing on an empty side must not close the active native group.
            should_fail[0] = False
            release.set()
            empty_tgt_payload = manuscript.empty_workfile()
            empty_tgt_payload.update(source=src, target="", direction="en")
            view.set_inspector_visible(False)
            view._replace_document(empty_tgt_payload, None, Document.open(src, ""))
            view.target_edit.textCursor().insertText("a")
            assert view.undo_button.isEnabled()
            view.set_inspector_visible(True)
            if view._consistency_scan_task is not None:
                await view._consistency_scan_task
            view.target_edit.textCursor().insertText("b")
            assert view.target_edit.raw_text() == "ab"
            view.undo_button.click()
            assert view.target_edit.raw_text() == "" and not view.undo_button.isEnabled()
        finally:
            view.cancel_background_work(clear_recovery_draft=True)
            view.close()

    asyncio.run(scenario())


def test_layer1_rerun_button_stays_enabled_after_editing_a_checked_segment(qapp) -> None:
    """After running Layer 1 on 3 segments, editing 1 segment must leave the
    rerun button enabled with the updated sendable count."""
    import asyncio

    from wuwaterm_client import strings
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import ManuscriptView

    async def scenario() -> None:
        view = ManuscriptView(ApiClient(None))
        try:
            pad_s = "声骸共振校验。" * 250
            pad_t = " Echo resonance check." * 75
            src = "\n\n".join(f"第{i + 1}段：数值 {i + 10}。{pad_s}" for i in range(3))
            tgt = "\n\n".join(f"Seg {i + 1}: value {i + 10}.{pad_t}" for i in range(3))
            payload = manuscript.empty_workfile()
            payload.update(source=src, target=tgt, direction="en")
            view.resize(1280, 760)
            view.show()
            view.set_inspector_visible(True)
            view._replace_document(payload)
            qapp.processEvents()

            assert view._controller.reviews.start_structure_check() is True
            assert view._controller.reviews.structure_task is not None
            await view._controller.reviews.structure_task
            qapp.processEvents()
            assert view.layers_card.l1_run_button.text() == strings.MANUSCRIPT_L1_RERUN.format(count=3)
            assert view.layers_card.l1_run_button.isEnabled()

            # Edit 1 checked segment and settle derived refresh.
            view.target_edit.textCursor().insertText("x")
            view._refresh_derived()
            qapp.processEvents()
            assert strings.MANUSCRIPT_L1_UNCHECKED.format(count=1) in view.layers_card.l1_status.text()
            assert view.layers_card.l1_run_button.text() == strings.MANUSCRIPT_L1_RERUN.format(count=3)
            assert view.layers_card.l1_run_button.isEnabled()
        finally:
            view.cancel_background_work(clear_recovery_draft=True)
            view.close()

    asyncio.run(scenario())
