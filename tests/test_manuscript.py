"""Portable manuscript files must be safe to replace and readable by Web."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from wuwaterm_client import manuscript


def assert_upgrade(payload: dict, expected: dict) -> str:
    """Compare each historical field with its published canonical value."""
    from wuwaterm_client.document.state import decode

    content = manuscript.serialize_workfile(payload)
    upgraded = manuscript.parse_workfile(content)
    assert upgraded["format"] == manuscript.WORKFILE_FORMAT_V8
    assert len(upgraded) == 18
    state = upgraded["translation_state"]
    assert state["version"] == 3
    assert decode(state, upgraded["source"], upgraded["target"], upgraded["paragraph_protection"]) is not None
    assert {k: upgraded[k] for k in expected if k != "format"} == {
        k: v for k, v in expected.items() if k != "format"
    }
    assert manuscript.serialize_workfile(upgraded) == content
    return content


def sample() -> dict:
    source, target = "🌊 glass harbor", "抵达玻璃港。"
    start = source.index("glass harbor")
    end = start + len("glass harbor")
    target_start = target.index("玻璃港")
    source_span = {"start": start, "end": end, "text": "glass harbor"}
    target_span = {"start": target_start, "end": target_start + 3, "text": "玻璃港"}
    alignments = [{"source": {"start": 0, "end": len(source), "text": source},
                   "target": {"start": 0, "end": len(target), "text": target}}]
    revision = "a" * 64
    dictionary = {"schema_version": "1", "source_commit": "b" * 40, "term_count": 1, "revision": revision}
    finding = {"id": f"{start}:{end}:glass harbor", "rule_id": "term", "verdict": "needs_review",
               "source_span": source_span, "target_span": target_span, "candidates": [],
               "candidates_truncated": False}
    report = {"request_id": "example", "source_revision": hashlib.sha256(source.encode()).hexdigest(),
              "target_revision": hashlib.sha256(target.encode()).hexdigest(), "rule_version": "review-v2",
              "dictionary": dictionary, "coverage": {"evaluated": 1, "not_evaluated": 0, "rules": ["term"]},
              "findings": [finding], "truncated": False, "matcher_revision": revision}
    choice = {"source": source, "direction": "en", "source_span": source_span,
              "scope": json.dumps(alignments[0], ensure_ascii=False, separators=(",", ":")),
              "choice": "not_a_term", "candidate": None,
              "basis": {"rule_version": "review-v2", "dictionary": dictionary, "matcher_revision": revision}}
    history = {"source": source, "target": target, "direction": "en", "alignments": alignments, "report": report,
               "resolutions": [{"mention_id": finding["id"], "choice": "not_a_term"}]}
    return {"format": manuscript.WORKFILE_FORMAT, "source": source, "target": target, "direction": "en",
            "alignments": alignments, "choices": [choice], "history": [history]}


@pytest.mark.parametrize("explicit_null", [False, True])
def test_empty_document_gets_native_state_once(explicit_null, monkeypatch):
    from wuwaterm_client.document.ownership import Document
    from wuwaterm_client.document.state import decode

    payload = manuscript.empty_workfile()
    if explicit_null:
        payload["translation_state"] = None
    content = manuscript.serialize_workfile(payload)
    value = manuscript.parse_workfile(content)
    assert value["translation_state"]["version"] == 3
    assert decode(value["translation_state"], "", "") is not None
    assert payload.get("translation_state") is None

    def unexpected(*args, **kwargs):
        pytest.fail("serializing a supplied snapshot must not reopen or save a document")

    monkeypatch.setattr(Document, "open", unexpected)
    monkeypatch.setattr(Document, "query", unexpected)
    assert manuscript.serialize_workfile(value) == content


def test_stateless_upgrade_keeps_explicit_pairs_progress_and_detached_protection(contract_source):
    from wuwaterm_client.document.state import decode

    root = contract_source("web") / "contracts"
    paired = manuscript.load_workfile(root / "manuscript-v3" / "valid-v3-explicit-alignments.json")
    upgraded = json.loads(assert_upgrade(paired, paired))
    units = upgraded["translation_state"]["units"]
    assert [u["record"]["origin"] for u in units] == ["imported", "hand", "hand"]
    # Legacy alignment rows include paragraph separators. Units own the text cores.
    for unit, segment in zip(units, paired["segments"], strict=True):
        assert unit["s"] == [segment["source_start"], segment["source_end"]]
        assert unit["t"] == [segment["target_start"], segment["target_end"]]

    protected = manuscript.load_workfile(root / "manuscript-v6" / "valid-v6-protected.json")
    upgraded = json.loads(assert_upgrade(protected, protected))
    doc = decode(upgraded["translation_state"], upgraded["source"], upgraded["target"],
                 upgraded["paragraph_protection"])
    assert doc is not None and doc.protection() == protected["paragraph_protection"]


def test_real_file_roundtrip_preserves_user_data_and_history(tmp_path: Path) -> None:
    original = sample()
    path = tmp_path / "draft.json"
    manuscript.save_workfile(path, original)
    loaded = manuscript.load_workfile(path)
    assert path.read_bytes() == assert_upgrade(loaded, original).encode()
    assert not any("trusted" in snapshot or "active" in snapshot for snapshot in loaded["history"])
    assert [p.name for p in tmp_path.iterdir()] == [path.name]


def test_serializing_runtime_fields_never_exports_trust() -> None:
    original = sample()
    original["trusted"] = True
    original["active"] = True
    exported = json.loads(manuscript.serialize_workfile(original))
    assert len(exported) == 18 and "trusted" not in exported and "active" not in exported
    with pytest.raises(manuscript.WorkfileError) as error:
        manuscript.parse_workfile(json.dumps(original))
    assert error.value.code == "workfile_unsupported_format"


def test_a_long_draft_is_saved_without_applying_review_limit(tmp_path: Path) -> None:
    draft = manuscript.empty_workfile()
    draft["source"] = "🌊" * 3000
    draft["target"] = "字" * 3000
    path = tmp_path / "long.json"
    manuscript.save_workfile(path, draft)
    loaded = manuscript.load_workfile(path)
    assert path.read_bytes() == assert_upgrade(loaded, draft).encode()


def test_failed_replace_preserves_original_and_removes_temporary_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "draft.json"
    path.write_text("original", encoding="utf-8")

    def fail_replace(source: str, destination: Path) -> None:
        raise PermissionError("simulated replace failure")

    monkeypatch.setattr("wuwaterm_client.file_io.os.replace", fail_replace)
    with pytest.raises(PermissionError):
        manuscript.save_workfile(path, sample())
    assert path.read_text(encoding="utf-8") == "original"
    assert [p.name for p in tmp_path.iterdir()] == [path.name]


@pytest.mark.parametrize("mutate", [
    lambda x: x.update(format="wrong"),
    lambda x: x.update(source="\ud800"),
    lambda x: x.update(direction="fr"),
    lambda x: x.update(choices=x["choices"] * 33),
    lambda x: x.update(history=x["history"] * 3),
    lambda x: x.update(alignments=[{"source": {"start": 0, "end": 1, "text": "x"}, "target": None}]),
    lambda x: x["history"][0]["report"]["findings"][0].update(verdict={}),
])
def test_invalid_input_is_rejected_without_replacing_current_draft(mutate) -> None:
    candidate = sample()
    mutate(candidate)
    raw = json.dumps(candidate, ensure_ascii=True)
    with pytest.raises(manuscript.WorkfileError):
        manuscript.parse_workfile(raw)


def test_duplicate_recovered_choices_are_rejected() -> None:
    draft = sample()
    duplicate = json.loads(json.dumps(draft["choices"][0]))
    duplicate["source"] = "new line\n" + draft["source"]
    duplicate["source_span"]["start"] += len("new line\n")
    duplicate["source_span"]["end"] += len("new line\n")
    draft["choices"].append(duplicate)
    with pytest.raises(manuscript.WorkfileError) as error:
        manuscript.parse_workfile(json.dumps(draft))
    assert error.value.code == "workfile_duplicate_choices"


def test_edit_can_make_distinct_historical_choices_collide_and_user_can_resolve() -> None:
    draft = sample()
    old_source = draft["source"]
    other = json.loads(json.dumps(draft["choices"][0]))
    other["source"] = "another block\n" + old_source
    other["source_span"]["start"] += len("another block\n")
    other["source_span"]["end"] += len("another block\n")
    draft["choices"].append(other)
    # Both old source blocks are ambiguous in this valid original file.
    draft["source"] = old_source + "\n" + old_source
    original = manuscript.parse_workfile(manuscript.serialize_workfile(draft))
    assert manuscript.choice_conflict_groups(original) == []

    # Removing one duplicate source block makes both old choices recover to the
    # same current mention even though their original keys are still distinct.
    original["source"] = old_source
    before = json.loads(json.dumps(original))
    assert manuscript.choice_conflict_groups(original) == [[0, 1]]
    assert original == before
    with pytest.raises(manuscript.WorkfileError) as error:
        manuscript.serialize_workfile(original)
    assert error.value.code == "workfile_duplicate_choices"

    removed = original["choices"].pop(1)
    saved = manuscript.parse_workfile(manuscript.serialize_workfile(original))
    assert removed == before["choices"][1]
    assert saved["choices"] == [before["choices"][0]]
    assert saved["history"] == before["history"]
    assert saved["alignments"] == before["alignments"]


def test_conflict_group_indices_and_groups_are_stably_ordered() -> None:
    source = "alpha beta"
    first = {"source": source, "source_span": {"start": 0, "end": 5, "text": "alpha"}}
    second = {"source": source, "source_span": {"start": 6, "end": 10, "text": "beta"}}
    absent = {"source": "gamma", "source_span": {"start": 0, "end": 5, "text": "gamma"}}
    payload = {"source": source, "choices": [first, second, first, absent, second, first]}
    assert manuscript.choice_conflict_groups(payload) == [[0, 2, 5], [1, 4]]


def test_file_and_json_limits_are_checked_before_reading_the_file(tmp_path: Path) -> None:
    path = tmp_path / "large.json"
    path.write_bytes(b" " * (manuscript.MAX_WORKFILE_BYTES + 1))
    with pytest.raises(manuscript.WorkfileError) as error:
        manuscript.load_workfile(path)
    assert error.value.code == "workfile_too_large"
    for raw in ('{"source": NaN}', '{"source": Infinity}', "\ufeff{}"):
        with pytest.raises(manuscript.WorkfileError) as error:
            manuscript.parse_workfile(raw)
        assert error.value.code == "workfile_not_json"


def test_invalid_huge_numbers_do_not_escape_as_python_exceptions() -> None:
    raw = json.dumps(sample()).replace('"term_count": 1', '"term_count": 1e999')
    with pytest.raises(manuscript.WorkfileError) as error:
        manuscript.parse_workfile(raw)
    assert error.value.code == "workfile_invalid_content"


def test_actual_web_and_client_read_each_others_files(contract_source) -> None:
    """Exercise the real Web serializer and parser in both directions."""
    web_root = contract_source("web")
    if not shutil.which("node"):
        if os.environ.get("WUWATERM_CONTRACTS_REQUIRED") == "1":
            pytest.fail("Node is required for the Web manuscript contract")
        pytest.skip("Node is required for the Web manuscript contract")
    program = '''
      import { readFileSync } from 'node:fs';
      import { parseWorkfile, serializeWorkfile } from './lib/manuscript.js';
      const input = JSON.parse(readFileSync(0, 'utf8'));
      const parsed = parseWorkfile(input.pythonFile);
      process.stdout.write(JSON.stringify({parsed, webFile: serializeWorkfile(input.payload),
        webConflictFile: serializeWorkfile(input.conflictingPayload)}));
    '''
    payload = sample()
    conflicting_payload = sample()
    other = json.loads(json.dumps(conflicting_payload["choices"][0]))
    other["source"] = "another block\n" + payload["source"]
    other["source_span"]["start"] += len("another block\n")
    other["source_span"]["end"] += len("another block\n")
    conflicting_payload["choices"].append(other)
    conflicting_payload["source"] = payload["source"] + "\n" + payload["source"]
    content = assert_upgrade(payload, payload)
    result = subprocess.run(["node", "--input-type=module", "-e", program], cwd=web_root,
                            input=json.dumps({"pythonFile": content, "payload": payload,
                                              "conflictingPayload": conflicting_payload}),
                            text=True, encoding="utf-8", capture_output=True, check=True, timeout=30)
    response = json.loads(result.stdout)
    assert response["parsed"] == json.loads(content)
    assert manuscript.parse_workfile(response["webFile"]) == response["parsed"]
    web_draft = manuscript.parse_workfile(response["webConflictFile"])
    assert manuscript.choice_conflict_groups(web_draft) == []
    web_draft["source"] = payload["source"]
    assert manuscript.choice_conflict_groups(web_draft) == [[0, 1]]
    with pytest.raises(manuscript.WorkfileError) as error:
        manuscript.serialize_workfile(web_draft)
    assert error.value.code == "workfile_duplicate_choices"
    web_draft["choices"].pop(1)
    recovered = manuscript.parse_workfile(manuscript.serialize_workfile(web_draft))
    assert recovered["choices"] == [payload["choices"][0]]
    assert recovered["history"] == payload["history"]


def _web_v2_cases(web_root: Path) -> dict:
    return json.loads((web_root / "contracts" / "manuscript-v2" / "cases.json").read_text(encoding="utf-8"))


def test_web_v2_fixtures_are_accepted_and_rejected_with_the_same_codes(contract_source) -> None:
    web_root = contract_source("web")
    cases = _web_v2_cases(web_root)
    folder = web_root / "contracts" / "manuscript-v2"
    for case in cases["valid"]:
        raw = (folder / case["file"]).read_text(encoding="utf-8")
        parsed = manuscript.parse_workfile(raw)
        assert parsed["format"] == manuscript.WORKFILE_FORMAT_V2 == cases["format"]
        assert parsed == json.loads(raw)
        assert_upgrade(parsed, parsed)
    for case in cases["invalid"]:
        with pytest.raises(manuscript.WorkfileError) as error:
            manuscript.parse_workfile((folder / case["file"]).read_text(encoding="utf-8"))
        assert error.value.code == case["error"], case["file"]


def test_actual_web_and_client_read_each_others_v2_files(contract_source) -> None:
    """Both real parsers and serializers, on Web's v2 fixture, in both directions."""
    web_root = contract_source("web")
    if not shutil.which("node"):
        if os.environ.get("WUWATERM_CONTRACTS_REQUIRED") == "1":
            pytest.fail("Node is required for the Web manuscript contract")
        pytest.skip("Node is required for the Web manuscript contract")
    folder = web_root / "contracts" / "manuscript-v2"
    payloads = [manuscript.parse_workfile((folder / case["file"]).read_text(encoding="utf-8"))
                for case in _web_v2_cases(web_root)["valid"]]
    program = """
      import { readFileSync } from 'node:fs';
      import { parseWorkfile, serializeWorkfile } from './lib/manuscript.js';
      const input = JSON.parse(readFileSync(0, 'utf8'));
      process.stdout.write(JSON.stringify(input.map(item => ({
        parsed: parseWorkfile(item.pythonFile), webFile: serializeWorkfile(item.payload) }))));
    """
    inputs = [{"pythonFile": assert_upgrade(p, p), "payload": p} for p in payloads]
    result = subprocess.run(["node", "--input-type=module", "-e", program], cwd=web_root,
                            input=json.dumps(inputs),
                            text=True, encoding="utf-8", capture_output=True, check=True, timeout=30)
    for sent, answer in zip(inputs, json.loads(result.stdout), strict=True):
        assert answer["parsed"] == json.loads(sent["pythonFile"])
        assert manuscript.parse_workfile(answer["webFile"]) == answer["parsed"]
        assert manuscript.serialize_workfile(answer["parsed"]) == sent["pythonFile"]


def test_integral_float_alignment_offsets_are_read_as_int() -> None:
    source, target = "alpha beta", "甲乙 丙丁"
    draft = manuscript.empty_workfile()
    draft.update(source=source, target=target, alignments=[
        {"source": {"start": 0.0, "end": 5.0, "text": "alpha"}, "target": {"start": 0.0, "end": 2.0, "text": "甲乙"}}])
    parsed = manuscript.parse_workfile(json.dumps(draft, ensure_ascii=False))
    span = parsed["alignments"][0]["source"]
    assert (span["start"], span["end"]) == (0, 5) and type(span["start"]) is int and type(span["end"]) is int
    bad = json.loads(json.dumps(draft))
    bad["alignments"][0]["source"]["end"] = 4.5
    with pytest.raises(manuscript.WorkfileError) as error:
        manuscript.parse_workfile(json.dumps(bad))
    assert error.value.code == "workfile_invalid_content"


def _minimal_v3_base() -> dict:
    base = sample()
    source, target = base["source"], base["target"]
    return {
        **base,
        "semantic_decisions": [],
        "semantic_texts": [],
        "semantic_history": [],
        "segments": [{
            "index": 0,
            "segmentation_version": manuscript.SEGMENTATION_VERSION,
            "source_start": 0,
            "source_end": len(source),
            "target_start": 0,
            "target_end": len(target),
            "source_hash": hashlib.sha256(source.encode("utf-8")).hexdigest(),
            "target_hash": hashlib.sha256(target.encode("utf-8")).hexdigest(),
            "status": "pending",
            "direction": None,
            "alignment_input": None,
            "basis": None,
            "result": None,
            "choices": [],
        }],
        "segment_choice_history": [],
        "progress": {"current": 0, "completed": []},
    }


def _minimal_v6_base() -> dict:
    raw = "1\n00:00:00,000 --> 00:00:01,000\nhello\n"
    raw_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    slot_sha = hashlib.sha256(b"hello").hexdigest()
    return {
        **_minimal_v3_base(),
        "review_features": [],
        "format_envelope": {
            "kind": "srt",
            "raw": raw,
            "columns": None,
            "raw_sha256": raw_sha,
            "slot_count": 1,
            "source_slots_sha256": slot_sha,
        },
        "paragraph_protection": [],
    }


def test_save_and_serialize_skip_json_loads_for_valid_v1_to_v8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    v1 = sample()
    v2 = {
        **v1,
        "semantic_decisions": [],
        "semantic_texts": [],
        "semantic_history": [{
            "source": v1["source"],
            "target": v1["target"],
            "direction": v1["direction"],
            "segments": [],
        }],
    }
    v3 = _minimal_v3_base()
    v4 = json.loads(json.dumps(v3))
    v4["history"][0]["report"]["findings"][0]["verdict"] = "not_evaluated"
    v4["history"][0]["report"]["findings"][0]["reason"] = "ordinary_word"
    v5 = json.loads(json.dumps(v4))
    v5["review_features"] = [manuscript.REVIEW_FEATURE_AMBIGUOUS_MENTION]
    v5["history"][0]["report"]["findings"][0]["reason"] = manuscript.REASON_AMBIGUOUS_MENTION
    v6 = _minimal_v6_base()
    v7 = {
        **v6,
        "entity_profiles": [{"name": "今汐", "rendering": "Jinhsi", "pronoun": "she", "address": ""}],
    }
    v8 = {
        **v7,
        "translation_state": {"version": 1, "runs": [{"s": 0, "e": 5, "src": "model"}]},
    }
    cases = [v1, v2, v3, v4, v5, v6, v7, v8]

    def forbid_loads(*_args, **_kwargs):
        raise AssertionError("save/serialize must not re-parse valid workfiles with json.loads")

    # Only the native bridge may decode the replies to open/save.
    monkeypatch.setattr(manuscript, "json", SimpleNamespace(dumps=json.dumps, loads=forbid_loads))
    for label, payload in enumerate(cases, 1):
        path = tmp_path / f"{label}.json"
        written = manuscript.save_workfile(path, payload)
        content = manuscript.serialize_workfile(written)
        assert written["format"] == manuscript.WORKFILE_FORMAT_V8, label
        assert path.read_text(encoding="utf-8") == content, label
        assert json.loads(content)["format"] == manuscript.WORKFILE_FORMAT_V8, label

    monkeypatch.setattr(manuscript, "json", json)
    for label, payload in enumerate(cases, 1):
        content = (tmp_path / f"{label}.json").read_text(encoding="utf-8")
        loaded = manuscript.load_workfile(tmp_path / f"{label}.json")
        assert manuscript.serialize_workfile(loaded) == content, label
        # Check serialized content matches what the reader accepts byte-for-byte.
        assert manuscript.parse_workfile(content) == loaded, label


@pytest.mark.parametrize(("label", "make_payload", "expected_code"), [
    ("lone_surrogate", lambda: {**sample(), "source": "\ud800"}, "workfile_invalid_content"),
    ("bad_direction", lambda: {**sample(), "direction": "fr"}, "workfile_invalid_content"),
    (
        "v6_envelope_control_char",
        lambda: {
            **_minimal_v6_base(),
            "format_envelope": {**_minimal_v6_base()["format_envelope"], "raw": "ok\x07bad"},
        },
        "workfile_invalid_content",
    ),
    (
        "v6_envelope_nul_char",
        lambda: {
            **_minimal_v6_base(),
            "format_envelope": {**_minimal_v6_base()["format_envelope"], "raw": "ok\x00bad"},
        },
        "workfile_invalid_content",
    ),
    (
        "v8_forbidden_proto",
        lambda: {**_minimal_v6_base(), "translation_state": {"nested": {"__proto__": 1}}},
        "workfile_forbidden_field",
    ),
    (
        "v8_forbidden_constructor",
        lambda: {**_minimal_v6_base(), "translation_state": [{"constructor": 1}]},
        "workfile_forbidden_field",
    ),
    (
        "v8_duplicate_int_str_key",
        lambda: {**_minimal_v6_base(), "translation_state": {1: "a", "1": "b"}},
        "workfile_invalid_content",
    ),
    (
        "v8_duplicate_bool_str_key",
        lambda: {**_minimal_v6_base(), "translation_state": {True: "a", "true": "b"}},
        "workfile_invalid_content",
    ),
    (
        "v8_duplicate_null_str_key",
        lambda: {**_minimal_v6_base(), "translation_state": {None: "a", "null": "b"}},
        "workfile_invalid_content",
    ),
    (
        "v8_nan_value",
        lambda: {**_minimal_v6_base(), "translation_state": {"score": float("nan")}},
        "workfile_invalid_content",
    ),
    (
        "v6_duplicate_nested_key",
        lambda: {
            **_minimal_v6_base(),
            "history": [{
                **_minimal_v6_base()["history"][0],
                "report": {
                    **_minimal_v6_base()["history"][0]["report"],
                    "extra": {1: "a", "1": "b"},
                },
            }],
        },
        "workfile_invalid_content",
    ),
])
def test_save_rejects_invalid_workfiles_with_expected_codes(
    tmp_path: Path, label: str, make_payload, expected_code: str,
) -> None:
    path = tmp_path / f"{label}.json"
    with pytest.raises(manuscript.WorkfileError) as error:
        manuscript.save_workfile(path, make_payload())
    assert error.value.code == expected_code
    assert not path.exists()


def test_save_rejects_over_limit_workfile_without_json_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbid_loads(*_args, **_kwargs):
        raise AssertionError("over-limit save must not call json.loads")

    monkeypatch.setattr(manuscript.json, "loads", forbid_loads)
    monkeypatch.setattr(manuscript, "MAX_V3_BYTES", 256)
    path = tmp_path / "too_large.json"
    with pytest.raises(manuscript.WorkfileError) as error:
        manuscript.save_workfile(path, {**_minimal_v3_base(), "source": "a" * 512, "target": "b" * 512})
    assert error.value.code == "workfile_too_large"
    assert not path.exists()


def test_save_preserves_json_roundtrip_parity_for_tuple_container() -> None:
    payload = _minimal_v3_base()
    payload["history"][0]["report"]["coverage"]["rules"] = ("term",)
    content = manuscript.serialize_workfile(payload)
    assert manuscript.parse_workfile(content)["history"][0]["report"]["coverage"]["rules"] == ["term"]


def test_save_normalizes_integral_float_offsets_and_matches_reload(tmp_path: Path) -> None:
    payload = _minimal_v3_base()
    payload["segments"][0]["source_start"] = 0.0
    payload["segments"][0]["target_end"] = float(len(payload["target"]))
    payload["progress"]["current"] = 0.0
    payload["history"][0]["report"]["dictionary"]["term_count"] = 1.0
    path = tmp_path / "float_offsets.json"
    written = manuscript.save_workfile(path, payload)
    loaded = manuscript.load_workfile(path)
    assert written == loaded
    assert type(written["segments"][0]["source_start"]) is int
    assert type(written["segments"][0]["target_end"]) is int
    assert type(written["progress"]["current"]) is int
    assert type(written["history"][0]["report"]["dictionary"]["term_count"]) is int


def test_save_returns_isolated_snapshot_and_json_normalized_v8(tmp_path: Path) -> None:
    payload = {
        **_minimal_v6_base(),
        "translation_state": {"runs": [{"s": 0, "e": 5, "src": "model"}]},
    }
    original = json.loads(json.dumps(payload))
    path = tmp_path / "isolated_v8.json"
    written = manuscript.save_workfile(path, payload)
    assert written == manuscript.load_workfile(path)

    written["history"][0]["report"]["coverage"]["rules"].append("mutated")
    written["alignments"][0]["source"]["text"] = "mutated"
    written["choices"][0]["source_span"]["text"] = "mutated"
    written["segments"][0]["choices"].append({"mutated": True})
    written["translation_state"]["runs"][0]["src"] = "mutated"
    assert payload == original

    non_native = {
        **_minimal_v6_base(),
        "translation_state": {1: ("x",)},
    }
    non_native_path = tmp_path / "normalized_v8.json"
    normalized = manuscript.save_workfile(non_native_path, non_native)
    reloaded = manuscript.load_workfile(non_native_path)
    assert normalized["translation_state"] == {"1": ["x"]}
    assert type(normalized["translation_state"]["1"]) is list
    assert normalized == reloaded
    assert non_native["translation_state"] == {1: ("x",)}
