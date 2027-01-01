"""What a review list must do when its underlying state changes.

Two kinds of change matter here and neither is visible to the Qt model on its own:
a row payload that carries a position, and a per-row status that a cache answers
from state the cache has to notice was edited in place.
"""
from __future__ import annotations

import contextlib
from typing import Any

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QSize  # noqa: E402
from PySide6.QtWidgets import QListView  # noqa: E402

from wuwaterm_client import manuscript, segment_records as sr  # noqa: E402
from segment_fixture import pair_segments  # noqa: E402
from wuwaterm_client.ui import review_models, review_states  # noqa: E402
from wuwaterm_client.ui.review_models import (  # noqa: E402
    _SIZE_CACHE_EVICT,
    ReviewRow,
)


def test_delegate_size_cache_evicts_incrementally_at_lightweight_cap(
    qapp,
) -> None:
    """Large review lists use uniformItemSizes(True), so the wrapping delegate
    cache stays lightweight and evicts oldest entries incrementally."""
    view = QListView()
    delegate = review_models.CachedRowDelegate(view)
    view.resize(320, 480)
    view.show()
    qapp.processEvents()
    try:
        cap = review_models._MAX_SIZE_CACHE
        assert cap <= 1024
        model = review_models.ReviewListModel(view)
        model.set_rows([ReviewRow(text=f"row {i}", state=review_states.VERIFIED) for i in range(cap)])
        view.setModel(model)
        metrics = view.fontMetrics()
        font_key = (view.font().family(), float(view.font().pointSizeF()))

        for i in range(cap):
            delegate._measure(view, metrics, font_key, f"row {i}", False)
        assert len(delegate._size_cache) == cap

        # Past the ceiling only the oldest entries go, and the newest survive.
        overflow = cap + _SIZE_CACHE_EVICT
        for i in range(cap, overflow):
            delegate._measure(view, metrics, font_key, f"row {i}", False)
        assert 0 < len(delegate._size_cache) <= cap
        newest_key = (view.viewport().width(), font_key[0], font_key[1], False, f"row {overflow - 1}")
        assert delegate._size_cache.get(newest_key) is not None
        assert isinstance(delegate._size_cache[newest_key], QSize)

        # A cached row is not measured again: the answer is the same object.
        cached = delegate._measure(view, metrics, font_key, f"row {overflow - 1}", False)
        assert cached is delegate._size_cache[newest_key]

        # A width change still invalidates everything: widths decide the height.
        assert len(delegate._size_cache) > 0
        view.resize(360, 480)
        qapp.processEvents()
        delegate._measure(view, metrics, font_key, "row 0", False)
        assert delegate._last_width == view.viewport().width()
    finally:
        view.close()


def test_delegate_size_cache_key_covers_state_icon_and_text(qapp) -> None:
    """A row that gains an icon or changes text must not reuse the old height."""
    view = QListView()
    delegate = review_models.CachedRowDelegate(view)
    view.resize(320, 480)
    view.show()
    qapp.processEvents()
    try:
        metrics = view.fontMetrics()
        font_key = (view.font().family(), float(view.font().pointSizeF()))
        plain = delegate._measure(view, metrics, font_key, "共鸣者\nRover", False)
        with_icon = delegate._measure(view, metrics, font_key, "共鸣者\nRover", True)
        assert plain is not with_icon
        longer = delegate._measure(view, metrics, font_key, "共鸣者\nRover · second line", False)
        assert longer.height() >= plain.height()
        assert delegate._size_cache[
            (view.viewport().width(), font_key[0], font_key[1], False, "共鸣者\nRover")
        ] is plain
    finally:
        view.close()


SEGMENTS = 60


class _ModelSignalSpy:
    """Count Qt model mutation signals on a ModelListView's source model."""

    def __init__(self, widget: Any) -> None:
        self._model = widget.source_model
        self._connections: list[tuple[Any, Any]] = []
        self._counts: dict[str, int] = {}
        self.reset()
        for sig, slot in (
            (self._model.modelReset, self._on_reset),
            (self._model.rowsInserted, self._on_inserted),
            (self._model.rowsRemoved, self._on_removed),
            (self._model.dataChanged, self._on_data_changed),
        ):
            sig.connect(slot)
            self._connections.append((sig, slot))

    def _on_reset(self) -> None:
        self._counts["model_reset_count"] += 1

    def _on_inserted(self, _parent: Any, first: int, last: int) -> None:
        self._counts["rows_inserted_rows"] += max(0, last - first + 1)

    def _on_removed(self, _parent: Any, first: int, last: int) -> None:
        self._counts["rows_removed_rows"] += max(0, last - first + 1)

    def _on_data_changed(self, top_left: Any, bottom_right: Any, *_args: Any) -> None:
        if top_left.isValid() and bottom_right.isValid():
            self._counts["data_changed_rows"] += max(0, bottom_right.row() - top_left.row() + 1)

    def reset(self) -> None:
        self._counts = {
            "model_reset_count": 0,
            "rows_inserted_rows": 0,
            "rows_removed_rows": 0,
            "data_changed_rows": 0,
        }

    def snapshot(self) -> dict[str, Any]:
        c = dict(self._counts)
        total_rows = int(self._model.rowCount())
        touched = (
            total_rows
            if c["model_reset_count"] > 0
            else c["rows_inserted_rows"] + c["rows_removed_rows"] + c["data_changed_rows"]
        )
        return {
            **c,
            "total_rows": total_rows,
            "touched_rows": touched,
            "touched_ratio": round(touched / total_rows, 6) if total_rows > 0 else 0.0,
        }

    def close(self) -> None:
        for sig, slot in self._connections:
            with contextlib.suppress(RuntimeError, TypeError):
                sig.disconnect(slot)
        self._connections.clear()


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
    findings_spy = _ModelSignalSpy(view.terms_page.findings)
    try:
        view._controller.reviews.capabilities = frozenset()
        view._term_basis = basis
        view._replace_document(payload)
        view._controller.edits.records(view._term_basis)
        view._show_track(0)
        index = view.terms_page.term_filter_combo.findData("all")
        if index >= 0:
            view.terms_page.term_filter_combo.setCurrentIndex(index)
        view._show_segment_term_report()
        qapp.processEvents()

        findings_spy.reset()
        view._controller.edits.put_parts(parts)
        view._show_segment_term_report()
        qapp.processEvents()

        findings = findings_spy.snapshot()

        # No whole-table reset, and the changed rows stay a small minority.
        assert findings["model_reset_count"] == 0
        assert findings["touched_ratio"] < 0.10, findings
        # The five segments are really there: three gained a finding, two lost one.
        assert findings["rows_inserted_rows"] == 3
        assert findings["rows_removed_rows"] == 2

        # The same edit coming back is a no-op for the models.
        findings_spy.reset()
        view._controller.edits.put_parts(base_parts)
        view._show_segment_term_report()
        qapp.processEvents()
        restored = findings_spy.snapshot()
        assert restored["model_reset_count"] == 0
        assert restored["touched_ratio"] < 0.10, restored

        # Selecting a finding still resolves to its business finding, by id.
        view.select_finding_index(0)
        qapp.processEvents()
        assert view.current_finding_index() == 0
        assert view.terms_page.findings.source_model.row_at(view.terms_page.findings.current_source_row()) is not None
    finally:
        findings_spy.close()
        view._derived_timer.stop()
        view._caret_timer.stop()
        view._recovery_timer.stop()
        view.confirm_discard = lambda: True
        view.close()
        view.deleteLater()
        qapp.processEvents()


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
        view._derived_timer.stop()
        view._caret_timer.stop()
        view._recovery_timer.stop()
        view.confirm_discard = lambda: True
        view.close()
        view.deleteLater()
        qapp.processEvents()


def test_hidden_term_review_waits_for_the_track_or_navigation(qapp, monkeypatch):
    """On 3,200 units, 30 offscreen refreshes averaged 34.22 ms before and 2.62 ms after.

    Count full projections on a smaller manuscript so the check is independent of CPU speed.
    """
    from wuwaterm_client import strings
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import (
        TRACK_SEGMENTS,
        TRACK_TERMS,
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
        view._show_track(TRACK_SEGMENTS)
        expected = 2 * (len(payload["segments"]) - 1)
        button = view.terms_track_button
        assert button.text() == button.accessibleName() == strings.MANUSCRIPT_TRACK_TERMS.format(count=expected)
        view.target_edit.textCursor().insertText("y")
        view._refresh_derived()
        label = view.report_label.text()
        assert label and not calls
        view._show_track(TRACK_TERMS)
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

        view._show_track(TRACK_SEGMENTS)
        view.target_edit.textCursor().insertText("z")
        view._refresh_derived()
        monkeypatch.setattr(view, "confirm_discard", lambda: True)
        assert view.new_document()
        view._show_track(TRACK_TERMS)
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
    from wuwaterm_client import structure
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import TRACK_TERMS, ManuscriptView

    payload, basis = _build_populated_payload(20)
    view = ManuscriptView(ApiClient(None))
    view.resize(1280, 760)
    view.show()
    qapp.processEvents()
    findings_spy = _ModelSignalSpy(view.terms_page.findings)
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
        view._show_track(TRACK_TERMS)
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

        findings_spy.reset()
        view.set_inspector_visible(False)
        qapp.processEvents()
        # Edit one segment while the inspector is hidden.
        view.target_edit.textCursor().insertText("!")
        view._refresh_derived()
        qapp.processEvents()

        # Model was NOT reset/cleared while hidden.
        assert findings_spy.snapshot()["model_reset_count"] == 0
        assert view.terms_page.findings.source_model.rowCount() == initial_rows

        # Re-expand the inspector.
        tm_calls.clear()
        view.set_inspector_visible(True)
        qapp.processEvents()

        snap = findings_spy.snapshot()
        assert snap["model_reset_count"] == 0
        assert snap["touched_ratio"] < 0.25, snap
        assert plan_calls == [], "render_structure must not call structure.plan()"
        assert sort_calls == [], "already-sorted proxy must not re-run sort(0)"
        assert tm_calls == [], "_show_review must not refresh hidden TM panel"
    finally:
        findings_spy.close()
        view._derived_timer.stop()
        view._caret_timer.stop()
        view._recovery_timer.stop()
        view.confirm_discard = lambda: True
        view.close()
        view.deleteLater()
        qapp.processEvents()


def test_deferred_consistency_lqa_runs_off_thread_and_guards_stale_revisions(
    qapp, tmp_path, monkeypatch,
) -> None:
    """When an asyncio loop is active on a long manuscript, expanding the terms track
    offloads full-document LQA via asyncio.to_thread without closing an active typing
    group, displays a checking status while scanning (never stale results), drops results
    superseded by a newer edit, and handles background scan errors cleanly."""
    import asyncio
    import threading
    from wuwaterm_client import consistency_lqa as clqa, strings, termbase as tb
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
            assert len(view._controller.edits.history.undo) == 1
            view.set_inspector_visible(True)
            if view._consistency_scan_task is not None:
                await view._consistency_scan_task
            view.target_edit.textCursor().insertText("b")
            assert len(view._controller.edits.history.undo) == 1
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
