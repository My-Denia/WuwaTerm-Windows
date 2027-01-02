"""PyO3 boundary and controller tests for thin ``consistency_lqa`` (``consistency-lqa-v1``).

Algorithmic edge cases live in Core's shared golden corpus
(``contracts/consistency-lqa-v1/cases.json``). This file tests the Windows
PyO3 adapter boundary, session official-term collection, and single-step
undoable propagation on ``DocumentRunController``.

Pure Python + native kernel: no Qt, no HTTP.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from segment_fixture import alignment_rows
from wuwaterm_client import consistency_lqa as clqa
from wuwaterm_client import structured_formats as sf
from wuwaterm_client.document_controller import DocumentRunController
from wuwaterm_client.document.ownership import Document, plan as unit_plan
from wuwaterm_client.manuscript import empty_workfile


def _controller(source: str, target: str, direction: str = "en", *, rows=None, protected=()) -> DocumentRunController:
    ctrl = DocumentRunController(SimpleNamespace(), SimpleNamespace(editor_state=lambda: {}))
    payload = empty_workfile()
    payload.update(source=source, target=target, direction=direction)
    doc = Document.reopen(source, target, rows)
    if not rows:
        doc = Document.reopen(doc.source, doc.target, unit_plan(doc).proposed)
    if protected:
        ids = [m["id"] for i, m in enumerate(doc.query("memory")) if i in protected]
        assert len(ids) == len(protected)
        doc = doc.change("approve", ids=ids, direction="zh-en" if direction == "en" else "en-zh")
    ctrl.edits.open_document(payload, doc)
    ctrl.reviews.restore_semantic()
    return ctrl


def test_scan_and_single_step_undoable_propagation_via_pyo3() -> None:
    src = "秧秧：请看这里。\n\n秧秧：快跟我来。\n\n秧秧：等等我。"
    tgt = "Yangyang: Look over here.\n\nYanyang: Follow me.\n\nYanyang: Wait for me."
    scan = clqa.scan_consistency_lqa(_controller(src, tgt).consistency_snapshot())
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
    preview = ctrl.preview_consistency_fix(req)
    assert preview is not None and [item.segment_index for item in preview.patches] == [1, 2]
    res, outcome = ctrl.apply_consistency_preview(preview, (1, 2))
    assert res.applied == 2 and res.skipped == 0 and res.applied_segments == (1, 2)
    assert outcome.committed
    assert ctrl.edits.payload["target"] == "Yangyang: Look over here.\n\nYangyang: Follow me.\n\nYangyang: Wait for me."
    assert ctrl.edits.can_undo()

    undone = ctrl.undo()
    assert undone is not None
    assert ctrl.edits.payload["target"] == tgt
    assert not ctrl.edits.can_undo()


def test_corrections_reuse_the_inspected_links_and_expire_with_rules_or_editor_history(monkeypatch) -> None:
    ctrl = _controller("Skyward: Hello.\n\nSkyward: Bye.", "苍穹：你好。\n\n苍穹：再见。", "zh")
    rule = clqa.PersonalTermRule("a", "Skyward", "天际", "zh", "preferred_term")
    scan = clqa.scan_consistency_lqa(ctrl.consistency_snapshot(), personal_terms=[rule])
    assert scan.snapshot and scan.glossary_drifts
    assert clqa.scan_consistency_lqa(
        ctrl.consistency_snapshot(), personal_terms=[rule], previous=scan,
    ) is scan
    request = clqa.ConsistencyPropagationRequest(
        kind="personal_glossary_drift", source="Skyward", entry_id="a",
        expected_target="天际", entry_kind="preferred_term", expected_snapshot=scan.snapshot,
    )
    preview = ctrl.preview_consistency_fix(request, personal_terms=[rule])
    assert preview and len(preview.patches) == 2 and preview.snapshot.review is scan.snapshot.review
    def unexpected_plan(*args, **kwargs):
        raise AssertionError("Applying a preview must not run another plan")
    monkeypatch.setattr(clqa, "plan_consistency_propagation", unexpected_plan)

    # Identical kernel text, different user decision. A changed displayed patch
    # or a changed official entry also invalidates the entire selection.
    item = preview.patches[0]
    altered = replace(item, replacement="别的")
    for candidate, terms, official in (
        (preview, [replace(rule, id="b")], []),
        (preview, [replace(rule, target="换词")], []),
        (preview, [rule], [clqa.KnownOfficialTerm("穹顶", "Skyward")]),
        (replace(preview, patches=(altered, preview.patches[1])), [rule], []),
    ):
        result, outcome = ctrl.apply_consistency_preview(
            candidate, [0, 1], personal_terms=terms, official_terms=official,
        )
        assert not result.applied and not outcome.committed and not ctrl.edits.can_undo()
    result, _ = ctrl.apply_consistency_preview(preview, [1], personal_terms=[rule])
    assert result.applied_segments == (1,) and ctrl.edits.payload["target"] == "苍穹：你好。\n\n天际：再见。"
    assert ctrl.undo() is not None
    result, _ = ctrl.apply_consistency_preview(preview, [0], personal_terms=[rule])
    assert not result.applied and ctrl.edits.can_redo()


def test_dnt_requires_source_surface_and_official_collision_blocks_drift_and_propagation() -> None:
    # DNT must require the source surface itself, ignoring any old translation/note in target.
    dnt_rule = clqa.PersonalTermRule(
        id="tb-dnt", source="Rose", target="玫瑰", direction="zh", kind="do_not_translate"
    )
    scan = clqa.scan_consistency_lqa(_controller("Rose: Hello.", "玫瑰：你好。", "zh").consistency_snapshot(), personal_terms=[dnt_rule])
    assert len(scan.glossary_drifts) == 1
    assert scan.glossary_drifts[0].expected_target == "Rose"

    # Official collision suppresses drift and blocks propagation with official_collision.
    official = clqa.build_official_term_index([clqa.KnownOfficialTerm(zh="玫瑰", en="Rose")])
    blocked_scan = clqa.scan_consistency_lqa(
        _controller("Rose: Hello.", "玫瑰：你好。", "zh").consistency_snapshot(), personal_terms=[dnt_rule], official_terms=official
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
    preview = ctrl.preview_consistency_fix(req, personal_terms=[dnt_rule], official_terms=official)
    assert preview is not None and preview.official_collision is not None and preview.patches == ()
    res, outcome = ctrl.apply_consistency_preview(
        preview, (0,), personal_terms=[dnt_rule], official_terms=official
    )
    assert res.applied == 0 and not outcome.committed
    assert any(s.reason == "official_collision" for s in res.skipped_segments)
    assert not ctrl.edits.can_undo()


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
    preview_stale = ctrl.preview_consistency_fix(stale_req, personal_terms=[live_rule])
    assert preview_stale is not None and preview_stale.patches == ()
    assert any(s.reason == "stale_selection" for s in preview_stale.skipped_segments)
    res_stale, out_stale = ctrl.apply_consistency_preview(
        preview_stale, (0,), personal_terms=[live_rule]
    )
    assert res_stale.applied == 0 and not out_stale.committed and not ctrl.edits.can_undo()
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
    ctrl = _controller(src, tgt, "zh", protected={0})
    preview_prot = ctrl.preview_consistency_fix(
        live_req, personal_terms=[live_rule]
    )
    assert preview_prot is not None and preview_prot.patches == ()
    assert any(s.reason == "protected" for s in preview_prot.skipped_segments)
    res_prot, out_prot = ctrl.apply_consistency_preview(
        preview_prot, (0,), personal_terms=[live_rule]
    )
    assert res_prot.applied == 0 and not out_prot.committed and not ctrl.edits.can_undo()

    ctrl = _controller(src, tgt, "zh")
    # A rejected preview must not consume the previous native redo branch.
    ctrl.edits.edit_text("target", tgt + "!")
    assert ctrl.undo()
    # Structured envelope guard rejects edits that violate displayability or slot integrity.
    parsed_srt = sf.parse_srt("1\n00:00:01,000 --> 00:00:02,000\nSkyward: Watch out.\n", "line.srt")
    preview_live = ctrl.preview_consistency_fix(live_req, personal_terms=[live_rule])
    assert preview_live is not None and [item.segment_index for item in preview_live.patches] == [0]
    res_rej, out_rej = ctrl.apply_consistency_preview(
        preview_live,
        (0,),
        personal_terms=[live_rule],
        can_display=lambda _text: False,
        structured_envelope=parsed_srt.envelope,
    )
    assert res_rej.rejected and res_rej.applied == 0 and not out_rej.committed and not ctrl.edits.can_undo()

    assert ctrl.redo() and ctrl.edits.ownership.query("text", side="target") == tgt + "!"
    assert ctrl.undo()
    preview_live = ctrl.preview_consistency_fix(live_req, personal_terms=[live_rule])
    # Valid SRT slot passes guard and commits cleanly in one undo step.
    res_ok, out_ok = ctrl.apply_consistency_preview(
        preview_live,
        (0,),
        personal_terms=[live_rule],
        structured_envelope=parsed_srt.envelope,
    )
    assert res_ok.applied == 1 and out_ok.committed and ctrl.edits.payload["target"] == "天际：小心。"


def test_stale_expected_snapshot_is_rejected_without_touching_draft_or_undo() -> None:
    src = "秧秧：请看这里。\n\n秧秧：快跟我来。"
    tgt = "Yangyang: Look.\n\nYanyang: Follow."
    ctrl = _controller(src, tgt, "en")
    old_req = clqa.ConsistencyPropagationRequest(
        kind="source_rendering_inconsistency",
        source="秧秧",
        chosen_target="Yangyang",
        segment_indices=(0, 1),
        expected_snapshot=ctrl.consistency_snapshot(),
    )
    old_preview = ctrl.preview_consistency_fix(old_req)
    assert old_preview is not None and [item.segment_index for item in old_preview.patches] == [1]

    # Simulate an edit adding a new inconsistent segment after the preview rendered.
    new_src = src + "\n\n秧秧：等等我。"
    new_tgt = tgt + "\n\nYanyang: Wait."
    assert ctrl.edits.apply_edit({"source": new_src, "target": new_tgt}).committed

    plan = clqa.plan_consistency_propagation(
        ctrl.consistency_snapshot(), old_req
    )
    assert plan.patches == ()
    assert any(s.reason == "stale_selection" for s in plan.skipped_segments)

    res, outcome = ctrl.apply_consistency_preview(old_preview, (1,))
    assert res.applied == 0 and not outcome.committed
    assert any(s.reason == "stale_selection" for s in res.skipped_segments)
    assert ctrl.edits.payload["target"] == new_tgt
    assert ctrl.edits.step_history(undo=True)
    assert ctrl.edits.payload["target"] == tgt
    assert not ctrl.edits.can_undo()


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
    ctrl = _controller(src, tgt, "en", protected={1})
    req = clqa.ConsistencyPropagationRequest(
        kind="source_rendering_inconsistency",
        source="秧秧",
        chosen_target="Yangyang",
    )
    preview = ctrl.preview_consistency_fix(req)
    assert preview is not None
    assert [item.segment_index for item in preview.patches] == [2]
    assert any(item.segment_index == 1 and item.reason == "protected" for item in preview.skipped_segments)
    res, outcome = ctrl.apply_consistency_preview(preview, (2,))
    assert 1 not in res.applied_segments
    assert res.applied_segments == (2,)
    assert outcome.committed
    assert ctrl.edits.payload["target"] == (
        "Yangyang: Look over here.\n\nYanyang: Follow me.\n\nYangyang: Wait for me."
    )


def test_explicit_cross_paragraph_alignment_maps_protected_target_paragraphs_accurately() -> None:
    """When explicit alignment 0 spans target P0+P1 and P1 is protected, alignment 0 is protected
    while alignment 1 (mapped to unprotected P2) stays applicable."""
    src = "主C：第一段。\n\n主C：第二段。"
    tgt = "Carry: Line zero.\n\nProtected line one.\n\nCarry: Line two."
    p0_end = len("Carry: Line zero.")
    p1_end = tgt.index("\n\nCarry: Line two.")
    p2_start = tgt.index("Carry: Line two.")
    alignments = [
        {
            "source": {"start": 0, "end": len("主C：第一段。"), "text": "主C：第一段。"},
            "target": {"start": 0, "end": p1_end, "text": tgt[0:p1_end]},
        },
        {
            "source": {"start": src.index("主C：第二段。"), "end": len(src), "text": "主C：第二段。"},
            "target": {"start": p2_start, "end": len(tgt), "text": tgt[p2_start:]},
        },
    ]
    assert p0_end < p1_end < p2_start

    rule = clqa.PersonalTermRule(
        id="tb-1", source="主C", target="main DPS", direction="en", kind="preferred_term"
    )
    import hashlib
    ctrl = _controller(src, tgt, rows=alignments)
    ctrl.edits.ownership = ctrl.edits.ownership.restore([{
        "target_index": 1, "target_hash": hashlib.sha256(b"Protected line one.").hexdigest(),
        "source_hash": None, "direction": None, "origin": "manual",
    }])
    links = ctrl.edits.ownership.query("review_links")
    assert [(i, protected) for i, _, _, protected in links] == [(0, True), (1, False)]

    req = clqa.ConsistencyPropagationRequest(
        kind="personal_glossary_drift",
        source="主C",
        entry_id="tb-1",
        raw_target="main DPS",
        expected_target="main DPS",
        entry_kind="preferred_term",
    )
    preview = ctrl.preview_consistency_fix(
        req, personal_terms=[rule]
    )
    assert preview is not None
    assert [item.segment_index for item in preview.patches] == [1]
    assert any(s.segment_index == 0 and s.reason == "protected" for s in preview.skipped_segments)
    assert not any(s.reason == "ignored" for s in preview.skipped_segments)

    # Attempting to expand selection to protected segment 0 is rejected without touching draft.
    res_bad, out_bad = ctrl.apply_consistency_preview(
        preview, (0, 1), personal_terms=[rule]
    )
    assert res_bad.applied == 0 and not out_bad.committed and not ctrl.edits.can_undo()

    # Applying only the checked applicable segment 1 updates P2 and preserves P0+P1.
    res_ok, out_ok = ctrl.apply_consistency_preview(
        preview, (1,), personal_terms=[rule]
    )
    assert res_ok.applied == 1 and res_ok.applied_segments == (1,) and out_ok.committed
    assert "Carry: Line zero.\n\nProtected line one." in ctrl.edits.payload["target"]
    assert "main DPS: Line two." in ctrl.edits.payload["target"]


def _mapped(src, tgt, indices):
    ctrl = _controller(src, tgt)
    spans = [(i, a, b) for i, _, (a, b), _ in ctrl.edits.ownership.query("review_links") if i in indices]
    return clqa.map_lqa_segments_to_review_pairs(ctrl.edits.current_pairs(), spans)


def test_map_lqa_segments_to_review_pairs_and_over_512_segments_apply_and_undo() -> None:
    """Short paragraphs map accurately, >512 segments unify while keeping protected segments intact, and kernel limits still block apply."""
    # 12 short paragraphs fit into 1 segmentation pair in short mode.
    src_12 = "\n\n".join(f"主C：段落 {i}。" for i in range(12))
    tgt_12 = "\n\n".join(f"Carry: Para {i}." for i in range(12))
    mapped = _mapped(src_12, tgt_12, (1, 4, 9)
    )
    assert mapped == (0,)

    # Long paragraphs (>1800 chars total across chunks) map only the touched review pairs.
    filler_s = "这是一段用于测试分段映射的较长正文内容，保证该段落独立成段。" * 40
    filler_t = "This is a long paragraph body used to force separate review segments. " * 25
    long_src = "\n\n".join(f"主C：{i} {filler_s}" for i in range(4))
    long_tgt = "\n\n".join(f"Carry: {i} {filler_t}" for i in range(4))
    long_mapped = _mapped(long_src, long_tgt, (1, 3)
    )
    assert len(long_mapped) == 2
    assert 0 not in long_mapped

    # >512 segments scan, preview, apply past segment 512, skip protected segments, and undo in one step.
    src_515 = "\n\n".join(f"主C：第{i}句。" for i in range(515))
    tgt_515 = "\n\n".join(f"Carry: Line {i}." for i in range(515))
    rule = clqa.PersonalTermRule(
        id="tb-1", source="主C", target="main DPS", direction="en", kind="preferred_term"
    )
    ctrl = _controller(src_515, tgt_515, protected={513})
    scan = clqa.scan_consistency_lqa(ctrl.consistency_snapshot(), personal_terms=[rule])
    assert not scan.truncated and scan.scanned_segments == 515
    assert scan.glossary_drifts and 514 in scan.glossary_drifts[0].segment_indices

    req = clqa.ConsistencyPropagationRequest(
        kind="personal_glossary_drift",
        source="主C",
        entry_id="tb-1",
        raw_target="main DPS",
        expected_target="main DPS",
        entry_kind="preferred_term",
    )
    preview = ctrl.preview_consistency_fix(
        req, personal_terms=[rule]
    )
    assert preview is not None and not preview.truncated and len(preview.patches) == 514
    assert any(s.segment_index == 513 and s.reason == "protected" for s in preview.skipped_segments)
    selected = tuple(item.segment_index for item in preview.patches)
    assert 512 in selected and 514 in selected and 513 not in selected

    res, outcome = ctrl.apply_consistency_preview(
        preview, selected, personal_terms=[rule]
    )
    assert res.applied == 514 and not res.truncated and outcome.committed and ctrl.edits.can_undo()
    lines = ctrl.edits.payload["target"].split("\n\n")
    assert lines[0] == "main DPS: Line 0."
    assert lines[512] == "main DPS: Line 512."
    assert lines[513] == "Carry: Line 513."
    assert lines[514] == "main DPS: Line 514."

    ctrl.undo()
    assert ctrl.edits.payload["target"] == tgt_515 and not ctrl.edits.can_undo()

    # A truncated preview (e.g. from kernel request_limit) still blocks apply cleanly.
    truncated_preview = clqa.ConsistencyPropagationPreview(
        request=preview.request,
        source_label=preview.source_label,
        target_label=preview.target_label,
        snapshot=preview.snapshot,
        patches=preview.patches[:1],
        skipped_segments=(clqa.ConsistencySkippedSegment(0, "request_limit"),),
        truncated=True,
    )
    res_t, out_t = ctrl.apply_consistency_preview(
        truncated_preview, (0,), personal_terms=[rule]
    )
    assert res_t.applied == 0 and res_t.truncated is True and not out_t.committed and not ctrl.edits.can_undo()


def test_explicit_alignment_batch_apply_and_single_undo_restores_text_and_alignments() -> None:
    """Batch applying across explicit alignments shifts subsequent target spans and one undo restores both."""

    src = "主C：第一段。\n\n主C：第二段。"
    tgt = "Carry: First segment.\n\nCarry: Second segment."
    s0_end = len("主C：第一段。")
    s1_start = src.index("主C：第二段。")
    t0_end = len("Carry: First segment.")
    t1_start = tgt.index("Carry: Second segment.")
    original_alignments = [
        {
            "source": {"start": 0, "end": s0_end, "text": src[0:s0_end]},
            "target": {"start": 0, "end": t0_end, "text": tgt[0:t0_end]},
        },
        {
            "source": {"start": s1_start, "end": len(src), "text": src[s1_start:]},
            "target": {"start": t1_start, "end": len(tgt), "text": tgt[t1_start:]},
        },
    ]
    rule = clqa.PersonalTermRule(
        id="tb-align", source="主C", target="main DPS", direction="en", kind="preferred_term"
    )
    ctrl = _controller(src, tgt, rows=original_alignments)
    req = clqa.ConsistencyPropagationRequest(
        kind="personal_glossary_drift",
        source="主C",
        entry_id="tb-align",
        raw_target="main DPS",
        expected_target="main DPS",
        entry_kind="preferred_term",
    )
    preview = ctrl.preview_consistency_fix(req, personal_terms=[rule])
    assert preview is not None and [item.segment_index for item in preview.patches] == [0, 1]

    res, outcome = ctrl.apply_consistency_preview(preview, (0, 1), personal_terms=[rule])
    assert res.applied == 2 and outcome.committed and ctrl.edits.can_undo()
    expected_tgt = "main DPS: First segment.\n\nmain DPS: Second segment."
    assert ctrl.edits.payload["target"] == expected_tgt
    new_align = alignment_rows(ctrl.edits.ownership)
    assert new_align[0]["target"] == {
        "start": 0,
        "end": len("main DPS: First segment."),
        "text": "main DPS: First segment.",
    }
    second_start = expected_tgt.index("main DPS: Second segment.")
    assert new_align[1]["target"] == {
        "start": second_start,
        "end": len(expected_tgt),
        "text": "main DPS: Second segment.",
    }

    # One single undo restores BOTH original target text and original alignment spans.
    undone = ctrl.undo()
    assert undone is not None
    assert ctrl.edits.payload["target"] == tgt
    assert alignment_rows(ctrl.edits.ownership) == original_alignments
    assert not ctrl.edits.can_undo()


def test_map_lqa_segments_to_review_pairs_handles_empty_and_unmatched_inputs() -> None:
    assert _mapped("", "", ()) == ()
    assert _mapped("主C：一。", "Carry: One.", ()) == ()
    assert _mapped("主C：一。", "Carry: One.", (99,)) == ()
    assert clqa.map_lqa_segments_to_review_pairs([], [(0, 0, 5)]) == ()


def _segmented_draft(count: int, last_source: str, last_target: str) -> tuple[str, str]:
    src = "\n\n".join([*(f"段落 {i}：普通文本。" for i in range(count - 1)), last_source])
    tgt = "\n\n".join([*(f"Paragraph {i}: plain text." for i in range(count - 1)), last_target])
    return src, tgt


def _official_collision_request() -> clqa.ConsistencyPropagationRequest:
    return clqa.ConsistencyPropagationRequest(
        kind="personal_glossary_drift",
        source="共鸣者",
        entry_id="tb-1",
        raw_target="Resonater",
        expected_target="Resonater",
        entry_kind="preferred_term",
    )


def test_only_segments_mentioning_the_term_appear_in_official_collision_skips() -> None:
    """A 500-paragraph draft mentions the official term once: no 499 unrelated skips."""
    count = 500
    src, tgt = _segmented_draft(count, "共鸣者：请看这里。", "Resonator: Look here.")
    official = [clqa.KnownOfficialTerm(zh="共鸣者", en="Resonator")]
    rule = clqa.PersonalTermRule(
        id="tb-1", source="共鸣者", target="Resonater", direction="en", kind="preferred_term"
    )
    req = _official_collision_request()

    preview = clqa.build_consistency_preview(
        _controller(src, tgt, protected={0}).consistency_snapshot(), req, personal_terms=[rule], official_terms=official
    )
    assert preview.patches == ()
    assert preview.official_collision is not None
    # Segment 0 is protected but never mentions the term; only the real hit is reported.
    assert [(s.segment_index, s.reason) for s in preview.skipped_segments] == [
        (count - 1, "official_collision")
    ]

    plan = clqa.plan_consistency_propagation(
        _controller(src, tgt, protected={0}).consistency_snapshot(), req, personal_terms=[rule], official_terms=official
    )
    assert plan.patches == ()
    assert [(s.segment_index, s.reason) for s in plan.skipped_segments] == [
        (count - 1, "official_collision")
    ]


def test_official_collision_without_any_occurrence_still_blocks_and_reports_no_skips() -> None:
    """Zero segments mention the official word: the preview still blocks, with no skip noise."""
    src, tgt = _segmented_draft(30, "普通段落。", "A plain paragraph.")
    official = [clqa.KnownOfficialTerm(zh="共鸣者", en="Resonator")]
    rule = clqa.PersonalTermRule(
        id="tb-1", source="共鸣者", target="Resonater", direction="en", kind="preferred_term"
    )
    req = _official_collision_request()

    preview = clqa.build_consistency_preview(
        _controller(src, tgt).consistency_snapshot(), req, personal_terms=[rule], official_terms=official
    )
    assert preview.official_collision is not None
    assert preview.patches == ()
    assert preview.skipped_segments == ()

    plan = clqa.plan_consistency_propagation(
        _controller(src, tgt).consistency_snapshot(), req, personal_terms=[rule], official_terms=official
    )
    assert plan.patches == ()
    assert plan.skipped_segments == ()


def test_ascii_term_boundary_excludes_category_when_planning_cat() -> None:
    src = "We filed a category.\n\nWe fed the cat."
    tgt = "我们归档了一个分类。\n\n我们喂了猫。"
    rule = clqa.PersonalTermRule(
        id="tb-cat", source="cat", target="猫", direction="en", kind="preferred_term"
    )
    req = clqa.ConsistencyPropagationRequest(
        kind="personal_glossary_drift",
        source="cat",
        entry_id="tb-cat",
        raw_target="猫",
        expected_target="猫",
        entry_kind="preferred_term",
    )
    plan = clqa.plan_consistency_propagation(_controller(src, tgt).consistency_snapshot(), req, personal_terms=[rule])
    assert plan.patches == ()
    # "category" is not a mention of "cat", so only the real hit is planned.
    assert [s.segment_index for s in plan.skipped_segments] == [1]


def test_explicit_segment_indices_still_reach_the_kernel_unfiltered() -> None:
    """The caller's explicit scope stays authoritative, even for a segment without the term."""
    src, tgt = _segmented_draft(4, "共鸣者：请看这里。", "Resonator: Look here.")
    official = [clqa.KnownOfficialTerm(zh="共鸣者", en="Resonator")]
    rule = clqa.PersonalTermRule(
        id="tb-1", source="共鸣者", target="Resonater", direction="en", kind="preferred_term"
    )
    req = clqa.ConsistencyPropagationRequest(
        kind="personal_glossary_drift",
        source="共鸣者",
        entry_id="tb-1",
        raw_target="Resonater",
        expected_target="Resonater",
        entry_kind="preferred_term",
        segment_indices=(0, 3),
    )
    plan = clqa.plan_consistency_propagation(
        _controller(src, tgt).consistency_snapshot(), req, personal_terms=[rule], official_terms=official
    )
    assert plan.patches == ()
    assert [(s.segment_index, s.reason) for s in plan.skipped_segments] == [
        (0, "official_collision"),
        (3, "official_collision"),
    ]


def test_clean_control_text_strips_nul_and_lone_surrogates_in_fast_lqa_scan() -> None:
    assert clqa.clean_control_text("plain文本😀") == "plain文本😀"
    assert clqa.clean_control_text("a\u0000b\ud800c\udfffd") == "abcd"
    rule = clqa.PersonalTermRule(
        id="tb-ctrl", source="主C", target="main DPS", direction="en", kind="preferred_term"
    )
    scan = clqa.scan_consistency_lqa(
        _controller("主\u0000C：第一段。\n\n普通\u0000段落。",
        "Carry: First segment.\n\nPlain paragraph.",
        "en").consistency_snapshot(),
        personal_terms=[rule],
    )
    assert scan.scanned_segments == 2
    assert len(scan.glossary_drifts) == 1
    assert scan.glossary_drifts[0].segments[0].segment_index == 0


def test_delayed_consistency_scan_cannot_read_a_later_coalesced_edit():
    ctrl = _controller("甲", "A")
    ctrl.edits.edit_text("target", "AB", edit=(1, 1, 1))
    old = ctrl.consistency_snapshot()
    ctrl.edits.edit_text("target", "ABC", edit=(2, 2, 1))
    scan = clqa.scan_consistency_lqa(old)
    assert scan.truncated and not scan.issues


def test_reviewed_snapshot_reuses_links_and_scan_reuses_result_across_non_text_revision(monkeypatch) -> None:
    ctrl = _controller("秧秧：请看这里。\n\n秧秧：快跟我来。", "Yangyang: Look.\n\nYanyang: Follow.", "en")
    rule1 = clqa.PersonalTermRule("a", "秧秧", "Yangyang", "en", "preferred_term")
    rule2 = clqa.PersonalTermRule("b", "秧秧", "Yanyang", "en", "preferred_term")
    scan1 = clqa.scan_consistency_lqa(ctrl.consistency_snapshot(), personal_terms=[rule1])
    assert scan1.snapshot is not None and scan1.snapshot.review is not None

    # Re-evaluating rules on an already-reviewed snapshot must not re-query review_links.
    monkeypatch.setattr(Document, "query", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected review_links query")))
    rules2 = clqa._prepare_rules("en", [rule2], None)
    reviewed2 = scan1.snapshot.reviewed(rules2)
    assert reviewed2.review is scan1.snapshot.review and reviewed2.positions is scan1.snapshot.positions

    # A non-text document_revision bump with identical document.revision reuses scan1 without re-calling kernel.
    ctrl.edits.changed()
    assert ctrl.consistency_revision != scan1.snapshot.revision
    monkeypatch.setattr(clqa, "require_native_module", lambda: (_ for _ in ()).throw(AssertionError("unexpected kernel scan")))
    scan_reused = clqa.scan_consistency_lqa(ctrl.consistency_snapshot(), personal_terms=[rule1], previous=scan1)
    assert scan_reused.issues == scan1.issues
    assert scan_reused.snapshot is not None and scan_reused.snapshot.revision == ctrl.consistency_revision


def test_incremental_structure_counts_match_full_recount_across_edits() -> None:
    from wuwaterm_client import structure

    pad_s = "声骸共振校验。" * 250  # 1750 chars -> distinct review windows
    pad_t = " Echo check." * 120
    src = "\n\n".join(f"第{i}段：{pad_s}" for i in range(4))
    tgt = "\n\n".join(f"Seg {i}:{pad_t}" for i in range(4))
    ctrl = _controller(src, tgt, "en")
    ctrl.edits.on_changed = ctrl.reviews.document_changed

    assert ctrl.reviews.structure_counts() == (4, 0)
    # Non-structural edit pushing window 3 over the review limit changes its checkable status incrementally.
    extra = "x" * 700
    ctrl.edits.edit_text("target", tgt + extra, edit=(len(tgt), len(tgt), len(extra)))
    expected_after_edit = structure.count_checkable(ctrl.edits.current_pairs(), ctrl.edits.payload["source"])
    assert ctrl.reviews.structure_counts() == expected_after_edit == (3, 0)
    # Undo restores the count incrementally as well.
    assert ctrl.undo() is not None
    assert ctrl.reviews.structure_counts() == structure.count_checkable(ctrl.edits.current_pairs(), ctrl.edits.payload["source"]) == (4, 0)
    # Structural edit adding a new paragraph resets flags and recounts accurately.
    new_src = src + "\n\n新段落：测试。"
    new_tgt = tgt + "\n\nNew seg: test."
    ctrl.edits.apply_edit({"source": new_src, "target": new_tgt})
    assert ctrl.reviews.structure_counts() == structure.count_checkable(ctrl.edits.current_pairs(), ctrl.edits.payload["source"])
