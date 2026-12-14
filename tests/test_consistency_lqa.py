"""Unit and Qt UI tests for 0-LLM cross-segment consistency LQA, single-step
undoable propagation, and official-term collision hints.
"""
from __future__ import annotations

import ast
import time
from pathlib import Path

import pytest

from wuwaterm_client import consistency_lqa as clqa
from wuwaterm_client import document_controller as dc
from wuwaterm_client import segment_records as sr
from wuwaterm_client import structured_formats as sf
from wuwaterm_client.manuscript import empty_workfile

SRC = Path(clqa.__file__).parent


class _Host:
    def editor_state(self) -> dict:
        return {}

    def __getattr__(self, _name: str):
        return lambda *args, **kwargs: None


def _loaded_controller(
    source: str,
    target: str,
    direction: str = "en",
    *,
    alignments: list[dict] | None = None,
    segments: list[dict] | None = None,
    completed: list[int] | None = None,
) -> dc.DocumentRunController:
    controller = dc.DocumentRunController(object(), _Host())
    payload = empty_workfile()
    payload.update(source=source, target=target, direction=direction, alignments=alignments)
    if segments is not None:
        payload["segments"] = segments
        payload["progress"] = {"current": None, "completed": list(completed or ())}
    controller.payload = payload
    return controller


def _entry(entry_id: str, source: str, target: str, direction: str = "en", kind: str = "community_term") -> dict:
    return {
        "id": entry_id,
        "source": source,
        "target": target,
        "direction": direction,
        "kind": kind,
        "note": "",
        "updated_at": "2026-12-14T00:00:00Z",
    }


def test_consistency_lqa_has_zero_qt_http_or_termbase_dependencies() -> None:
    path = SRC / "consistency_lqa.py"
    text = path.read_text(encoding="utf-8")
    assert "termbase" not in text.lower()
    tree = ast.parse(text)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not (imported & {"PySide6", "PyQt6", "httpx", "requests", "urllib", "socket", "asyncio"})


def test_detects_three_conflict_kinds_without_bare_word_noise() -> None:
    source = "\n\n".join([
        "## 乘霄山",
        "秧秧：我们先去调查《无冠者》。",
        "秧秧：据说《无冠者》出现在峡谷深处。",
        "## 乘霄山",
        "请确认下一步操作。",
        "请确认下一步操作。",
        "这是一句没有任何专有名词的普通描述。",
        "另一句包含普通词的描述。",
    ])
    target = "\n\n".join([
        "## Mt. Firmament",
        'Yangyang: Let us investigate "Crownless" first.',
        'Yanyang: Rumor says "The Uncrowned" appeared deep in the canyon.',
        "## Mount Firmament",
        "Please confirm the next step.",
        "Verify your next action.",
        "This is an ordinary sentence with no proper nouns.",
        "Another sentence with ordinary words.",
    ])

    scan = clqa.scan_consistency_lqa(source, target, "en")
    assert scan.scanned_segments == 8
    assert len(scan.repeat_inconsistencies) == 1
    assert scan.repeat_inconsistencies[0].source == "请确认下一步操作。"
    assert {v.display for v in scan.repeat_inconsistencies[0].variants} == {
        "Please confirm the next step.",
        "Verify your next action.",
    }

    by_source = {item.source: item for item in scan.inconsistencies}
    assert set(by_source) == {"秧秧", "无冠者", "乘霄山"}
    assert by_source["秧秧"].segment_indices == (1, 2)
    assert by_source["无冠者"].segment_indices == (1, 2)
    assert by_source["乘霄山"].segment_indices == (0, 3)


def test_zero_false_positives_and_preserves_roman_and_enclosed_numerals() -> None:
    consistent_src = "\n\n".join([
        "## 乘霄山",
        "秧秧：查看《黑海岸》的档案。",
        "## 乘霄山",
        "秧秧：离开《黑海岸》前再确认一次。",
    ])
    consistent_tgt = "\n\n".join([
        "## Mt. Firmament",
        'Yangyang: Check the archives of "Black Shores".',
        "## Mt Firmament",
        'yangyang: Double-check before leaving "Black-Shores".',
    ])
    assert clqa.scan_consistency_lqa(consistent_src, consistent_tgt, "en").issues == ()

    assert clqa.normalize_target_key("Guard Ⅰ") != clqa.normalize_target_key("Guard Ⅱ")
    assert clqa.normalize_target_key("Stage ①") != clqa.normalize_target_key("Stage ②")
    assert clqa.normalize_target_key("Stage ❶") != clqa.normalize_target_key("Stage ❷")

    num_scan = clqa.scan_consistency_lqa(
        "《守卫》已就位。\n\n《守卫》开始巡逻。",
        '"Guard Ⅰ" is in position.\n\n"Guard Ⅱ" begins patrolling.',
        "en",
    )
    assert len(num_scan.inconsistencies) == 1
    assert sorted(v.display for v in num_scan.inconsistencies[0].variants) == ["Guard Ⅰ", "Guard Ⅱ"]


def test_personal_glossary_drift_word_boundaries_dnt_and_official_exclusion() -> None:
    en_to_zh_src = "\n\n".join([
        "Let us start the party at dawn.",
        "The concept art looks sharp.",
        "Rover keeps WuWa logs locally.",
        "Rover translates Astrite rewards.",
    ])
    en_to_zh_tgt = "\n\n".join([
        "我们在黎明开始派对。",
        "概念图看起来很清晰。",
        "Rover 在本地保存 WuWa 日志。",
        "漂泊者翻译了星声奖励。",
    ])
    official = clqa.build_official_term_index([clqa.KnownOfficialTerm(zh="星声", en="Astrite")])
    rules = [
        _entry("tb-art", "art", "美术设定", direction="zh", kind="preferred_term"),
        _entry("tb-dnt-kept", "WuWa", "保留不译", direction="zh", kind="do_not_translate"),
        _entry("tb-dnt-lost", "Rover", "Rover", direction="zh", kind="do_not_translate"),
        _entry("tb-official", "Astrite", "星之声", direction="zh", kind="preferred_term"),
    ]
    scan_zh = clqa.scan_consistency_lqa(en_to_zh_src, en_to_zh_tgt, "zh", personal_terms=rules, official_terms=official)
    assert [(d.entry_id, d.expected_target, d.segment_indices) for d in scan_zh.glossary_drifts] == [
        ("tb-art", "美术设定", (1,)),
        ("tb-dnt-lost", "Rover", (3,)),
    ]


def test_safe_propagation_skips_overlap_and_undoes_in_single_step_and_marks_dirty() -> None:
    source = "\n\n".join([
        "Yangyang: Hello.",
        "Yangyang: Hurry.",
        "Yangyang: Goodbye.",
    ])
    target = "\n\n".join([
        "秧秧：你好。",
        "秧秧：快点，秧秧。",
        "秧秧：再见。",
    ])
    src_s = 0
    tgt_s = 0
    exact_segs = []
    for i, (s_part, t_part) in enumerate(zip(source.split("\n\n"), target.split("\n\n"), strict=True)):
        exact_segs.append({
            "index": i,
            "source_start": src_s,
            "source_end": src_s + len(s_part),
            "target_start": tgt_s,
            "target_end": tgt_s + len(t_part),
            "source_hash": sr.content_hash(s_part),
            "target_hash": sr.content_hash(t_part),
            "status": "done",
            "direction": "zh",
            "alignment_input": None,
            "basis": None,
            "result": None,
            "choices": [],
        })
        src_s += len(s_part) + 2
        tgt_s += len(t_part) + 2
    controller = _loaded_controller(source, target, "zh", segments=exact_segs, completed=[0, 1, 2])

    rules = [_entry("tb-yy", "Yangyang", "杨杨", direction="zh", kind="preferred_term")]
    history_before = len(controller.history.undo)

    # Segment 0 (`秧秧：你好。`) and segment 2 (`秧秧：再见。`) update to `杨杨`;
    # Segment 1 (`秧秧：快点，秧秧。`) has multiple `秧秧` matches and is safely skipped as `ambiguous`.
    res, edit_outcome = controller.propagate_consistency_fix(
        clqa.ConsistencyPropagationRequest(
            kind="personal_glossary_drift",
            source="Yangyang",
            entry_id="tb-yy",
            raw_target="杨杨",
            expected_target="杨杨",
            entry_kind="preferred_term",
        ),
        personal_terms=rules,
    )
    assert edit_outcome.committed is True
    assert res.applied == 2
    assert res.skipped == 1
    assert res.applied_segments == (0, 2)
    assert res.skipped_segments == (clqa.ConsistencySkippedSegment(1, "ambiguous"),)
    assert controller.payload["target"] == "\n\n".join(["杨杨：你好。", "秧秧：快点，秧秧。", "杨杨：再见。"])
    assert len(controller.history.undo) == history_before + 1
    # Touched segments 0 and 2 marked pending and removed from completed; untouched segment 1 remains done
    assert controller.payload["segments"][0]["status"] == "pending"
    assert controller.payload["segments"][1]["status"] == "done"
    assert controller.payload["segments"][2]["status"] == "pending"
    assert controller.payload["progress"]["completed"] == [1]

    # Nested replacement guard: "Field" inside "Tacet Field" is never replaced to "Tacet Tacet Field"
    nest_plan = clqa.plan_consistency_propagation(
        "《无音区》位于山谷中。\n\n《无音区》再次出现。",
        '"Tacet Field" lies in the valley.\n\n"Field" appears inside Tacet Field.',
        "en",
        clqa.ConsistencyPropagationRequest(
            kind="source_rendering_inconsistency",
            source="无音区",
            chosen_target="Tacet Field",
        ),
    )
    assert len(nest_plan.patches) == 1
    assert nest_plan.patches[0].doc_span.start == '"Tacet Field" lies in the valley.\n\n"Field" appears inside Tacet Field.'.index('"Field"') + 1

    # Single undo restores target, segment status, and progress.completed
    controller.undo()
    assert controller.payload["target"] == target
    assert controller.payload["segments"][0]["status"] == "done"
    assert controller.payload["segments"][2]["status"] == "done"
    assert sorted(controller.payload["progress"]["completed"]) == [0, 1, 2]


def test_multi_segment_propagation_undoes_in_one_step_and_can_display_guards_bad_text() -> None:
    source = "\n\n".join([
        "秧秧：请看这里。",
        "秧秧：快跟我来。",
        "秧秧：等等我。",
    ])
    target = "\n\n".join([
        "Yangyang: Look over here.",
        "Yanyang: Follow me quickly.",
        "Yanyang: Wait for me.",
    ])
    controller = _loaded_controller(source, target, "en")

    # can_display rejection leaves draft and undo history untouched
    rej, rej_edit = controller.propagate_consistency_fix(
        clqa.ConsistencyPropagationRequest(
            kind="source_rendering_inconsistency",
            source="秧秧",
            chosen_target="Yangyang",
        ),
        can_display=lambda _txt: False,
    )
    assert rej.rejected is True
    assert rej.applied == 0
    assert rej_edit.committed is False
    assert controller.payload["target"] == target
    assert len(controller.history.undo) == 0

    res, edit_outcome = controller.propagate_consistency_fix(
        clqa.ConsistencyPropagationRequest(
            kind="source_rendering_inconsistency",
            source="秧秧",
            chosen_target="Yangyang",
        ),
    )
    assert edit_outcome.committed is True
    assert res.applied == 2
    assert res.applied_segments == (1, 2)
    assert len(controller.history.undo) == 1
    assert controller.payload["target"] == "\n\n".join([
        "Yangyang: Look over here.",
        "Yangyang: Follow me quickly.",
        "Yangyang: Wait for me.",
    ])

    controller.undo()
    assert controller.payload["target"] == target
    assert len(controller.history.undo) == 0

    controller.redo()
    assert controller.payload["target"] == "\n\n".join([
        "Yangyang: Look over here.",
        "Yangyang: Follow me quickly.",
        "Yangyang: Wait for me.",
    ])


def test_50k_char_consistency_scan_completes_without_degradation() -> None:
    para_src = "秧秧：我们在《黑海岸》巡逻，记录第12号观测点的异常数据。" * 2
    para_tgt = 'Yangyang: We patrolled "Black Shores" and logged anomaly data at point 12.' * 2
    # ~500 paragraphs -> >50k chars combined
    src_paras = [para_src for _ in range(450)]
    tgt_paras = [para_tgt for _ in range(450)]
    tgt_paras[10] = 'Yanyang: We patrolled "Dark Coast" and logged anomaly data at point 12.'
    source = "\n\n".join(src_paras)
    target = "\n\n".join(tgt_paras)
    assert len(source) + len(target) >= 50_000

    rules = [_entry(f"tb-{i:03d}", f"虚构术语{i}", f"Fictional Term {i}", direction="en") for i in range(100)]
    start = time.perf_counter()
    scan = clqa.scan_consistency_lqa(source, target, "en", personal_terms=rules)
    elapsed = time.perf_counter() - start
    assert elapsed < 1.5, f"50k scan took too long: {elapsed:.3f}s"
    assert scan.scanned_segments == 450
    by_src = {item.source: item for item in scan.inconsistencies}
    assert "秧秧" in by_src and "黑海岸" in by_src


def test_session_official_terms_excludes_personal_memory_and_detects_collisions() -> None:
    index = clqa.collect_session_official_terms(
        reports=[
            {
                "direction": "en",
                "report": {
                    "findings": [
                        {
                            "source_span": {"start": 0, "end": 2, "text": "星声"},
                            "candidates": [{"zh": "星声", "en": "Astrite"}],
                        }
                    ]
                },
            }
        ],
        document_prompt_ref={
            "references": {
                "items": [
                    {"kind": "locked_term", "source": "共鸣者", "zh": "共鸣者", "en": "Resonator"},
                    {"kind": "user_glossary", "source": "大保底", "zh": "大保底", "en": "Hard Pity"},
                ]
            }
        },
        lookup_matches=[{"zh": "今汐", "en": "Jinhsi"}],
    )

    hit = clqa.find_official_term_collision(" 星声 ", "en", index)
    assert hit is not None and clqa.official_target_for_direction(hit, "en") == "Astrite"
    hit_rev = clqa.find_official_term_collision("astrite", "zh", index)
    assert hit_rev is not None and clqa.official_target_for_direction(hit_rev, "zh") == "星声"
    assert clqa.find_official_term_collision("Jinhsi", "zh", index) is not None
    assert clqa.find_official_term_collision("大保底", "en", index) is None


def test_personal_glossary_propagation_skips_unanchored_segments_safely() -> None:
    source = "Rose: Hello.\n\nRose picked a flower."
    target = "玫瑰：你好。\n\n罗丝摘了一朵玫瑰。"
    rules = [_entry("tb-rose", "Rose", "罗莎", direction="zh", kind="preferred_term")]

    scan = clqa.scan_consistency_lqa(source, target, "zh", personal_terms=rules)
    assert [(d.entry_id, d.segment_indices) for d in scan.glossary_drifts] == [("tb-rose", (0, 1))]

    plan = clqa.plan_consistency_propagation(
        source,
        target,
        "zh",
        clqa.ConsistencyPropagationRequest(
            kind="personal_glossary_drift",
            source="Rose",
            entry_id="tb-rose",
            raw_target="罗莎",
            expected_target="罗莎",
            entry_kind="preferred_term",
        ),
        personal_terms=rules,
    )
    assert len(plan.patches) == 1
    assert plan.applied_segments == (0,)
    assert plan.skipped_segments == (clqa.ConsistencySkippedSegment(1, "not_found"),)

    applied = clqa.apply_consistency_patches_to_draft(source, target, None, plan.patches)
    assert applied.target == "罗莎：你好。\n\n罗丝摘了一朵玫瑰。"


def test_dnt_rule_reports_drift_even_when_old_raw_target_appears() -> None:
    source = "Rose: Hello."
    target = "玫瑰：你好。"
    rules = [_entry("tb-rose-dnt", "Rose", "玫瑰", direction="zh", kind="do_not_translate")]

    scan = clqa.scan_consistency_lqa(source, target, "zh", personal_terms=rules)
    assert [(d.entry_id, d.expected_target, d.segment_indices) for d in scan.glossary_drifts] == [
        ("tb-rose-dnt", "Rose", (0,))
    ]


def test_official_collision_normalizes_nfkc_and_folded_whitespace() -> None:
    index = clqa.build_official_term_index([clqa.KnownOfficialTerm(zh="共鸣回路", en="Forte Circuit")])
    for probe in ("  Ｆｏｒｔｅ   Ｃｉｒｃｕｉｔ ", "ForteCircuit", "forte  circuit"):
        hit = clqa.find_official_term_collision(probe, "zh", index)
        assert hit is not None
        assert clqa.official_target_for_direction(hit, "zh") == "共鸣回路"


def test_structured_envelope_guards_slot_count_and_srt_blank_lines() -> None:
    srt_parsed = sf.parse_srt("1\n00:00:01,000 --> 00:00:02,000\n秧秧：你好。\n\n2\n00:00:03,000 --> 00:00:04,000\n秧秧：再见。\n", "demo.srt")
    csv_parsed = sf.parse_csv("source\n秧秧：你好。\n秧秧：再见。\n", "demo.csv")
    json_parsed = sf.parse_structured_json('{"a": "秧秧：你好。", "b": "秧秧：再见。"}', "demo.json")

    bad_target = "Line1\n\nLine2"
    tgt = "Yanyang: Hello.\n\nYangyang: Goodbye."
    bad_rules = [_entry("tb-bad-nl", "秧秧", bad_target, direction="en", kind="preferred_term")]
    req = clqa.ConsistencyPropagationRequest(
        kind="personal_glossary_drift",
        source="秧秧",
        entry_id="tb-bad-nl",
        raw_target=bad_target,
        expected_target=bad_target,
        entry_kind="preferred_term",
    )

    for parsed in (srt_parsed, csv_parsed, json_parsed):
        controller = _loaded_controller(parsed.source, tgt, "en")
        res, edit_outcome = controller.propagate_consistency_fix(
            req,
            personal_terms=bad_rules,
            structured_envelope=parsed.envelope,
        )
        assert res.rejected is True
        assert edit_outcome.committed is False
        assert controller.payload["target"] == tgt
        assert len(controller.history.undo) == 0

    # Explicit alignments keep segment count at 2, yet a blank line inside an SRT cue must still be rejected.
    src_a, src_b = "秧秧：你好。", "秧秧：再见。"
    tgt_a, tgt_b = "Yanyang: Hello.", "Yangyang: Goodbye."
    alignments = [
        {"source": {"start": 0, "end": len(src_a), "text": src_a}, "target": {"start": 0, "end": len(tgt_a), "text": tgt_a}},
        {"source": {"start": len(src_a) + 2, "end": len(src_a) + 2 + len(src_b), "text": src_b}, "target": {"start": len(tgt_a) + 2, "end": len(tgt_a) + 2 + len(tgt_b), "text": tgt_b}},
    ]
    aligned_ctrl = _loaded_controller(srt_parsed.source, tgt, "en", alignments=alignments)
    rej_aligned, edit_aligned = aligned_ctrl.propagate_consistency_fix(
        req,
        personal_terms=bad_rules,
        structured_envelope=srt_parsed.envelope,
    )
    assert rej_aligned.rejected is True
    assert edit_aligned.committed is False

    # Single-newline replacement in SRT does not break subtitle cue blocks and commits cleanly.
    ok_rules = [_entry("tb-ok-nl", "秧秧", "Line1\nLine2", direction="en", kind="preferred_term")]
    ok_res, ok_edit = aligned_ctrl.propagate_consistency_fix(
        clqa.ConsistencyPropagationRequest(
            kind="personal_glossary_drift",
            source="秧秧",
            entry_id="tb-ok-nl",
            raw_target="Line1\nLine2",
            expected_target="Line1\nLine2",
            entry_kind="preferred_term",
        ),
        personal_terms=ok_rules,
        structured_envelope=srt_parsed.envelope,
    )
    assert ok_res.rejected is False
    assert ok_edit.committed is True
    assert ok_res.applied == 2
