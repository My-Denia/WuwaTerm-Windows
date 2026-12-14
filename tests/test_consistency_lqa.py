"""PyO3 boundary and controller tests for thin ``consistency_lqa`` (``consistency-lqa-v1``).

Algorithmic edge cases live in Core's shared golden corpus
(``contracts/consistency-lqa-v1/cases.json``). This file tests the Windows
PyO3 adapter boundary, session official-term collection, and single-step
undoable propagation on ``DocumentRunController``.

Pure Python + native kernel: no Qt, no HTTP.
"""

from __future__ import annotations

from types import SimpleNamespace

from wuwaterm_client import consistency_lqa as clqa
from wuwaterm_client import structured_formats as sf
from wuwaterm_client.document_controller import DocumentRunController
from wuwaterm_client.manuscript import empty_workfile


def _controller(source: str, target: str, direction: str = "en") -> DocumentRunController:
    ctrl = DocumentRunController(SimpleNamespace(), SimpleNamespace(editor_state=lambda: {}))
    payload = empty_workfile()
    payload.update(source=source, target=target, direction=direction)
    ctrl.payload = payload
    ctrl.reset_known_texts(payload)
    return ctrl


def test_scan_and_single_step_undoable_propagation_via_pyo3() -> None:
    src = "秧秧：请看这里。\n\n秧秧：快跟我来。\n\n秧秧：等等我。"
    tgt = "Yangyang: Look over here.\n\nYanyang: Follow me.\n\nYanyang: Wait for me."
    scan = clqa.scan_consistency_lqa(src, tgt, "en")
    assert not scan.truncated
    assert len(scan.inconsistencies) == 1
    issue = scan.inconsistencies[0]
    assert issue.source == "秧秧"
    assert {v.display for v in issue.variants} == {"Yangyang", "Yanyang"}

    ctrl = _controller(src, tgt, "en")
    req = clqa.ConsistencyPropagationRequest(
        kind="source_rendering_inconsistency",
        source="秧秧",
        chosen_target="Yangyang",
    )
    res, outcome = ctrl.propagate_consistency_fix(req)
    assert res.applied == 2 and res.skipped == 0 and res.applied_segments == (1, 2)
    assert outcome.committed
    assert ctrl.edits.payload["target"] == "Yangyang: Look over here.\n\nYangyang: Follow me.\n\nYangyang: Wait for me."
    assert ctrl.can_undo()

    undone = ctrl.undo()
    assert undone is not None
    assert ctrl.edits.payload["target"] == tgt
    assert not ctrl.can_undo()


def test_dnt_requires_source_surface_and_official_collision_blocks_drift_and_propagation() -> None:
    # DNT must require the source surface itself, ignoring any old translation/note in target.
    dnt_rule = clqa.PersonalTermRule(
        id="tb-dnt", source="Rose", target="玫瑰", direction="zh", kind="do_not_translate"
    )
    scan = clqa.scan_consistency_lqa("Rose: Hello.", "玫瑰：你好。", "zh", personal_terms=[dnt_rule])
    assert len(scan.glossary_drifts) == 1
    assert scan.glossary_drifts[0].expected_target == "Rose"

    # Official collision suppresses drift and blocks propagation with official_collision.
    official = clqa.build_official_term_index([clqa.KnownOfficialTerm(zh="玫瑰", en="Rose")])
    blocked_scan = clqa.scan_consistency_lqa(
        "Rose: Hello.", "玫瑰：你好。", "zh", personal_terms=[dnt_rule], official_terms=official
    )
    assert blocked_scan.glossary_drifts == ()
    assert blocked_scan.collisions == (0,)

    ctrl = _controller("Rose: Hello.", "玫瑰：你好。", "zh")
    req = clqa.ConsistencyPropagationRequest(
        kind="personal_glossary_drift",
        source="Rose",
        entry_id="tb-dnt",
        raw_target="玫瑰",
        expected_target="Rose",
        entry_kind="do_not_translate",
    )
    res, outcome = ctrl.propagate_consistency_fix(req, personal_terms=[dnt_rule], official_terms=official)
    assert res.applied == 0 and not outcome.committed
    assert any(s.reason == "official_collision" for s in res.skipped_segments)
    assert not ctrl.can_undo()


def test_stale_rule_protected_segment_and_structured_guard_never_push_undo() -> None:
    src = "Skyward: Watch out."
    tgt = "苍穹：小心。"
    live_rule = clqa.PersonalTermRule(
        id="tb-1", source="Skyward", target="天际", direction="zh", kind="preferred_term"
    )
    stale_req = clqa.ConsistencyPropagationRequest(
        kind="personal_glossary_drift",
        source="Skyward",
        entry_id="tb-1",
        raw_target="旧译",
        expected_target="旧译",
        entry_kind="preferred_term",
    )
    ctrl = _controller(src, tgt, "zh")
    res_stale, out_stale = ctrl.propagate_consistency_fix(stale_req, personal_terms=[live_rule])
    assert res_stale.applied == 0 and not out_stale.committed and not ctrl.can_undo()
    assert any(s.reason == "stale_selection" for s in res_stale.skipped_segments)

    # Protected segment is skipped without modifying draft or undo stack.
    live_req = clqa.ConsistencyPropagationRequest(
        kind="personal_glossary_drift",
        source="Skyward",
        entry_id="tb-1",
        raw_target="天际",
        expected_target="天际",
        entry_kind="preferred_term",
    )
    res_prot, out_prot = ctrl.propagate_consistency_fix(
        live_req, personal_terms=[live_rule], protected_segments=(0,)
    )
    assert res_prot.applied == 0 and not out_prot.committed and not ctrl.can_undo()
    assert any(s.reason == "protected" for s in res_prot.skipped_segments)

    # Structured envelope guard rejects edits that violate displayability or slot integrity.
    parsed_srt = sf.parse_srt("1\n00:00:01,000 --> 00:00:02,000\nSkyward: Watch out.\n", "line.srt")
    res_rej, out_rej = ctrl.propagate_consistency_fix(
        live_req,
        personal_terms=[live_rule],
        can_display=lambda _text: False,
        structured_envelope=parsed_srt.envelope,
    )
    assert res_rej.rejected and res_rej.applied == 0 and not out_rej.committed and not ctrl.can_undo()

    # Valid SRT slot passes guard and commits cleanly in one undo step.
    res_ok, out_ok = ctrl.propagate_consistency_fix(
        live_req,
        personal_terms=[live_rule],
        structured_envelope=parsed_srt.envelope,
    )
    assert res_ok.applied == 1 and out_ok.committed and ctrl.edits.payload["target"] == "天际：小心。"


def test_stale_expected_snapshot_is_rejected_without_touching_draft_or_undo() -> None:
    src = "秧秧：请看这里。\n\n秧秧：快跟我来。"
    tgt = "Yangyang: Look.\n\nYanyang: Follow."
    ctrl = _controller(src, tgt, "en")
    old_snap = clqa.make_draft_snapshot(
        src, tgt, "en", None, document_revision=ctrl.document_revision
    )

    # Simulate an edit adding a new inconsistent segment after the card rendered.
    new_src = src + "\n\n秧秧：等等我。"
    new_tgt = tgt + "\n\nYanyang: Wait."
    edited = dict(ctrl.payload, source=new_src, target=new_tgt)
    ctrl.payload = edited
    ctrl.document_revision += 1

    stale_req = clqa.ConsistencyPropagationRequest(
        kind="source_rendering_inconsistency",
        source="秧秧",
        chosen_target="Yangyang",
        segment_indices=(0, 1),
        expected_snapshot=old_snap,
    )
    plan = clqa.plan_consistency_propagation(
        new_src, new_tgt, "en", stale_req, document_revision=ctrl.document_revision
    )
    assert plan.patches == ()
    assert any(s.reason == "stale_selection" for s in plan.skipped_segments)

    res, outcome = ctrl.propagate_consistency_fix(stale_req)
    assert res.applied == 0 and not outcome.committed
    assert ctrl.payload["target"] == new_tgt
    assert not ctrl.can_undo()


def test_collect_session_official_terms_merges_reports_lookup_and_whitespace_folds() -> None:
    index = clqa.collect_session_official_terms(
        reports=[{
            "direction": "zh",
            "report": {"findings": [{"candidates": [{"zh": "共鸣回路", "en": "Forte Circuit"}]}]},
        }],
        extra_terms=[{"zh": "星声", "en": "Astrite"}],
    )
    hit = clqa.find_official_term_collision("Forte  Circuit", "zh", index)
    assert hit is not None and clqa.official_target_for_direction(hit, "zh") == "共鸣回路"
    assert clqa.find_official_term_collision("ForteCircuit", "zh", index) is hit
    assert clqa.find_official_term_collision("星声", "en", index) is not None


def test_protected_segments_are_skipped_by_propagation() -> None:
    """A v6-protected paragraph is never overwritten by a one-click unification."""
    src = "秧秧：请看这里。\n\n秧秧：快跟我来。\n\n秧秧：等等我。"
    tgt = "Yangyang: Look over here.\n\nYanyang: Follow me.\n\nYanyang: Wait for me."
    ctrl = _controller(src, tgt, "en")
    req = clqa.ConsistencyPropagationRequest(
        kind="source_rendering_inconsistency",
        source="秧秧",
        chosen_target="Yangyang",
    )
    res, outcome = ctrl.propagate_consistency_fix(req, protected_segments={1})
    assert 1 not in res.applied_segments
    assert any(item.segment_index == 1 for item in res.skipped_segments)
    assert res.applied_segments == (2,)
    assert outcome.committed
    assert ctrl.edits.payload["target"] == (
        "Yangyang: Look over here.\n\nYanyang: Follow me.\n\nYangyang: Wait for me."
    )
