"""Manuscript v7 (``wuwaterm-manuscript-v7``): entity profiles, the frozen name
key, lowest-format writing and the safety gates.

Pure Python: imports only ``manuscript``, so it runs without the native kernel,
PySide6 or keyring, and uses only synthetic / public Wuthering Waves game terms.
The Web fixture cases run when ``WUWATERM_WEB_ROOT`` names the pinned
web/ directory; every other test here runs without one.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from wuwaterm_client import manuscript

V8 = manuscript.WORKFILE_FORMAT_V8
V7 = manuscript.WORKFILE_FORMAT_V7
V6 = manuscript.WORKFILE_FORMAT_V6


def _err(raw: str) -> str:
    with pytest.raises(manuscript.WorkfileError) as exc_info:
        manuscript.parse_workfile(raw)
    return exc_info.value.code


def _profile(name: str = "今汐", rendering: str = "Jinhsi", pronoun: str = "she",
             address: str = "") -> dict:
    return {"name": name, "rendering": rendering, "pronoun": pronoun, "address": address}


def _payload(profiles=None, *, envelope: dict | None = None, protection: list | None = None) -> dict:
    payload = manuscript.empty_workfile()
    payload.update(source="今汐", target="Jinhsi", direction="zh")
    if profiles is not None:
        payload["entity_profiles"] = profiles
    if envelope is not None:
        payload["format_envelope"] = envelope
    if protection is not None:
        payload["paragraph_protection"] = protection
    return payload


def _bare_v7(**fields) -> str:
    """A v7 text built by hand, for the cases a writer refuses to produce."""
    value = {"format": V7, "source": "", "target": "", "direction": "en", "alignments": None,
             "choices": [], "history": [], "semantic_decisions": [], "semantic_texts": [],
             "semantic_history": [], "segments": [], "segment_choice_history": [],
             "progress": {"current": None, "completed": []}, "review_features": [],
             "format_envelope": None, "paragraph_protection": [],
             "entity_profiles": [_profile()]}
    value.update(fields)
    # ASCII escapes keep a lone surrogate representable in the text: the file
    # itself must stay valid UTF-8, so only the JSON escape can carry it.
    return json.dumps(value, ensure_ascii=True)


# ---- the Web fixture index ---------------------------------------------------
# ``contracts/sources.json`` pins these files; the case list is needed at
# collection time, so it is read from the checkout ``WUWATERM_WEB_ROOT`` names.

def _v7_root() -> Path | None:
    root = os.environ.get("WUWATERM_WEB_ROOT")
    if not root:
        return None
    candidate = Path(root) / "contracts" / "manuscript-v7"
    return candidate if (candidate / "cases.json").is_file() else None


def _v7_index() -> dict | None:
    root = _v7_root()
    return None if root is None else json.loads((root / "cases.json").read_text(encoding="utf-8"))


def _v7_cases() -> list[dict]:
    index = _v7_index()
    if index is None:
        return []
    return ([{**case, "group": "valid"} for case in index["valid"]]
            + [{**case, "group": "invalid"} for case in index["invalid"]])


def _v7_case_id(case: dict) -> str:
    return case["file"] + ("@padded" if case.get("pad_to_bytes") else "")


def pytest_generate_tests(metafunc):
    if "v7_case" in metafunc.fixturenames:
        cases = _v7_cases()
        metafunc.parametrize("v7_case", cases or [None], ids=[_v7_case_id(c) for c in cases] or ["<unconfigured>"])


def _padded(raw: str, size: int) -> str:
    """Pad to exactly ``size`` UTF-8 bytes: spaces are one byte, the text is not ASCII."""
    return raw + " " * (size - len(raw.encode("utf-8")))


def test_web_v7_fixture_is_canonical_bytes_or_exact_error_code(v7_case, contract_source) -> None:
    root = contract_source("web") / "contracts" / "manuscript-v7"
    raw = (root / v7_case["file"]).read_text(encoding="utf-8")
    if v7_case.get("pad_to_bytes"):
        raw = _padded(raw, v7_case["pad_to_bytes"])
    if v7_case["group"] == "valid":
        document = manuscript.parse_workfile(raw)
        canonical = (root / v7_case["canonical"]).read_text(encoding="utf-8")
        assert manuscript.serialize_workfile(document) == canonical, v7_case.get("note")
    else:
        assert _err(raw) == v7_case["error"], v7_case.get("note")


def test_web_v7_fixture_index_is_complete(contract_source) -> None:
    """Every fixture file is a listed case: 6 valid and 19 invalid entries."""
    root = contract_source("web") / "contracts" / "manuscript-v7"
    index = _v7_index()
    assert index is not None
    assert index["format"] == V7
    listed = {case["file"] for group in ("valid", "invalid") for case in index[group]}
    canonicals = {case["canonical"] for case in index["valid"]}
    on_disk = {path.name for path in root.glob("*.json")} - {"cases.json", "schema.json"}
    assert on_disk <= listed | canonicals, sorted(on_disk - listed - canonicals)
    assert listed <= on_disk, sorted(listed - on_disk)
    assert (len(index["valid"]), len(index["invalid"])) == (6, 19)
    assert tuple(index["pronouns"]) == manuscript.ENTITY_PROFILE_PRONOUNS
    limits = index["limits"]
    assert limits["max_workfile_bytes"] == manuscript.MAX_V3_BYTES
    assert limits["max_entity_profiles"] == manuscript.MAX_ENTITY_PROFILES
    assert limits["max_entity_profile_scalars"] == manuscript.MAX_ENTITY_PROFILE_SCALARS
    assert limits["max_name_scalars"] == manuscript.MAX_PROFILE_NAME_SCALARS
    assert limits["max_rendering_scalars"] == manuscript.MAX_PROFILE_RENDERING_SCALARS
    assert limits["max_address_scalars"] == manuscript.MAX_PROFILE_ADDRESS_SCALARS


def test_web_name_key_vectors(contract_source) -> None:
    index = _v7_index()
    assert index is not None
    for vector in index["name_key_vectors"]:
        assert manuscript.entity_profile_name_key(vector["name"]) == vector["key"], vector["name"]


# ---- the name key: frozen, runtime-independent ------------------------------

def test_the_name_key_trims_folds_blanks_and_lowercases_ascii_only() -> None:
    assert manuscript.entity_profile_name_key("Alice") == "alice"
    assert manuscript.entity_profile_name_key(" alice  smith ") == "alice smith"
    assert manuscript.entity_profile_name_key("ALICE\u3000SMITH") == "alice smith"
    assert manuscript.entity_profile_name_key(" \t\xa0今汐\u202f ") == "今汐"
    # Deliberately not casefold(): the two runtimes disagree on these pairs.
    assert manuscript.entity_profile_name_key("Straße") == "straße"
    assert manuscript.entity_profile_name_key("STRASSE") == "strasse"
    assert manuscript.entity_profile_name_key("Ａlice") == "Ａlice"
    assert manuscript.entity_profile_name_key("Σ") == "Σ"
    assert manuscript.entity_profile_name_key("声骸") == "声骸"


def test_strasse_and_strasse_are_two_storable_names() -> None:
    payload = _payload([_profile(name="Straße"), _profile(name="STRASSE")])
    content = manuscript.serialize_workfile(payload)
    assert manuscript.parse_workfile(content)["entity_profiles"] == [
        _profile(name="Straße"), _profile(name="STRASSE")]


# ---- lowest format, exact bytes ---------------------------------------------

def test_no_profiles_keeps_the_lower_format_and_its_bytes() -> None:
    plain = manuscript.empty_workfile()
    plain.update(source="今汐", target="Jinhsi", direction="zh")
    with_empty = {**plain, "entity_profiles": []}
    assert manuscript.serialize_workfile(with_empty) == manuscript.serialize_workfile(plain)
    assert "entity_profiles" not in manuscript.parse_workfile(manuscript.serialize_workfile(with_empty))


def test_no_profiles_keeps_a_v6_envelope_and_protection_byte_for_byte() -> None:
    envelope = {"kind": "csv", "raw": "id,zh,en\n1,今汐,Jinhsi\n", "columns": {"source": 1, "target": 2},
                "raw_sha256": "a" * 64, "slot_count": 1, "source_slots_sha256": "b" * 64}
    protection = [{"target_index": 0, "target_hash": "c" * 64, "origin": "manual",
                   "source_hash": None, "direction": None}]
    without = _payload(envelope=envelope, protection=protection)
    with_empty = {**without, "entity_profiles": []}
    content = manuscript.serialize_workfile(without)
    assert json.loads(content)["format"] == V6
    assert manuscript.serialize_workfile(with_empty) == content


def test_one_profile_makes_a_17_key_v7_file_that_round_trips() -> None:
    content = manuscript.serialize_workfile(_payload([_profile()]))
    value = json.loads(content)
    assert value["format"] == V7
    assert list(value) == ["format", "source", "target", "direction", "alignments", "choices", "history",
                           "semantic_decisions", "semantic_texts", "semantic_history", "segments",
                           "segment_choice_history", "progress", "review_features", "format_envelope",
                           "paragraph_protection", "entity_profiles"]
    assert value["format_envelope"] is None and value["paragraph_protection"] == []
    assert manuscript.serialize_workfile(manuscript.parse_workfile(content)) == content


def test_a_profile_with_a_v6_envelope_and_protection_keeps_them() -> None:
    envelope = {"kind": "srt", "raw": "1\n00:00:01,000 --> 00:00:02,000\n今汐\n", "columns": None,
                "raw_sha256": "a" * 64, "slot_count": 1, "source_slots_sha256": "b" * 64}
    protection = [{"target_index": 0, "target_hash": "c" * 64, "origin": "confirmed",
                   "source_hash": "d" * 64, "direction": "en-zh"}]
    content = manuscript.serialize_workfile(_payload([_profile()], envelope=envelope, protection=protection))
    value = manuscript.parse_workfile(content)
    assert value["format_envelope"] == envelope
    assert value["paragraph_protection"] == protection
    assert value["entity_profiles"] == [_profile()]


def test_the_writer_rebuilds_profiles_from_their_whitelist() -> None:
    entry = {**_profile(), "runtime_note": "not a contract field"}
    content = manuscript.serialize_workfile(_payload([entry]))
    assert set(json.loads(content)["entity_profiles"][0]) == {"name", "rendering", "pronoun", "address"}


@pytest.mark.parametrize("profiles", ["今汐", {"name": "今汐"}, 3, True, None])
def test_a_non_array_entity_profiles_is_refused_never_dropped(profiles) -> None:
    # An explicit value, None included: only an absent key or [] takes the lower path.
    payload = _payload()
    payload["entity_profiles"] = profiles
    with pytest.raises(manuscript.WorkfileError) as exc_info:
        manuscript.serialize_workfile(payload)
    assert exc_info.value.code == "workfile_invalid_content"


def test_an_over_cap_payload_fails_closed_instead_of_dropping_profiles(monkeypatch) -> None:
    monkeypatch.setattr(manuscript, "MAX_V3_BYTES", 400)
    with pytest.raises(manuscript.WorkfileError) as exc_info:
        manuscript.serialize_workfile(_payload([_profile()]))
    assert exc_info.value.code == "workfile_too_large"


# ---- validation: the SPEC's caps and rules ---------------------------------

@pytest.mark.parametrize("profile", [
    _profile(name=""),                                    # empty name
    _profile(name="   "),                                 # blank name
    _profile(name=" 今汐"),                                # untrimmed name
    _profile(rendering="Jinhsi "),                         # untrimmed rendering
    _profile(address="\u3000先生"),                         # untrimmed address (ideographic space)
    _profile(pronoun="She"),                              # pronoun outside the set
    _profile(name="a" * 61),                               # name cap
    _profile(rendering="a" * 61),                          # rendering cap
    _profile(address="a" * 25),                            # address cap
    _profile(name="a\x00b"),                               # NUL
    _profile(name="a\ud800b"),                             # lone surrogate
])
def test_a_malformed_profile_is_invalid_content(profile) -> None:
    assert _err(_bare_v7(entity_profiles=[profile])) == "workfile_invalid_content"
    with pytest.raises(manuscript.WorkfileError) as exc_info:
        manuscript.serialize_workfile(_payload([profile]))
    assert exc_info.value.code == "workfile_invalid_content"


def test_a_missing_extra_or_mistyped_profile_key_is_invalid() -> None:
    for entry in ({"name": "今汐", "rendering": "", "pronoun": ""},
                  {**_profile(), "extra": ""},
                  _profile(pronoun=None)):
        assert _err(_bare_v7(entity_profiles=[entry])) == "workfile_invalid_content"


def test_seven_profiles_are_too_many_on_read_and_on_write() -> None:
    profiles = [_profile(name=f"人物{i}") for i in range(manuscript.MAX_ENTITY_PROFILES + 1)]
    assert _err(_bare_v7(entity_profiles=profiles)) == "workfile_too_many_entries"
    with pytest.raises(manuscript.WorkfileError) as exc_info:
        manuscript.serialize_workfile(_payload(profiles))
    assert exc_info.value.code == "workfile_too_many_entries"


def test_a_duplicate_name_key_is_invalid() -> None:
    for second in ("今汐", " 今汐 ", "今汐\u3000"):
        assert _err(_bare_v7(entity_profiles=[_profile(), _profile(name=second)])) == "workfile_invalid_content"
    with pytest.raises(manuscript.WorkfileError) as exc_info:
        manuscript.serialize_workfile(_payload([_profile(name="Alice"), _profile(name="ALICE")]))
    assert exc_info.value.code == "workfile_invalid_content"


def test_the_180_scalar_budget_counts_all_four_fields_of_all_profiles() -> None:
    profiles = [_profile(name="A" * 60, rendering="B" * 60, pronoun="", address="C" * 24),
                _profile(name="D" * 36, rendering="", pronoun="", address="")]
    assert manuscript.entity_profile_scalars(profiles) == 180
    manuscript.parse_workfile(_bare_v7(entity_profiles=profiles))
    over = [_profile(name="A" * 60, rendering="B" * 60, pronoun="", address="C" * 24),
            _profile(name="D" * 37, rendering="", pronoun="", address="")]
    assert _err(_bare_v7(entity_profiles=over)) == "workfile_invalid_content"
    with pytest.raises(manuscript.WorkfileError) as exc_info:
        manuscript.serialize_workfile(_payload(over))
    assert exc_info.value.code == "workfile_invalid_content"


def test_an_astral_character_counts_once() -> None:
    profile = _profile(name="😀" * 60, rendering="", pronoun="", address="")
    assert manuscript.entity_profile_scalars([profile]) == 60
    manuscript.parse_workfile(_bare_v7(entity_profiles=[profile]))


def test_a_v6_file_carrying_entity_profiles_is_unsupported() -> None:
    value = json.loads(_bare_v7())
    value["format"] = V6
    assert _err(json.dumps(value, ensure_ascii=False)) == "workfile_unsupported_format"


# ---- the safety gates --------------------------------------------------------

def test_an_escaped_v7_label_still_triggers_the_duplicate_check() -> None:
    content = manuscript.serialize_workfile(_payload([_profile()]))
    escaped = content.replace('"wuwaterm-manuscript-v7"', '"wuwaterm-manuscript-v\\u0037"', 1)
    assert escaped != content
    duplicated_target = escaped.replace('"target":', '"target": "x", "target":', 1)
    assert _err(duplicated_target) == "workfile_invalid_content"
    duplicated_format = escaped[:-1] + ', "format": "wuwaterm-manuscript-v5"}'
    assert _err(duplicated_format) == "workfile_invalid_content"


def test_a_lower_format_still_collapses_a_duplicate_key() -> None:
    plain = manuscript.serialize_workfile(_payload())
    duplicated = plain[:-1] + ', "source": "again"}'
    assert manuscript.parse_workfile(duplicated)["source"] == "again"


# ---- zero regression: every v1-v6 canonical fixture keeps its bytes --------

def test_every_v1_to_v6_canonical_fixture_round_trips_byte_for_byte(contract_source) -> None:
    web = contract_source("web")
    checked = 0
    for version in ("v3", "v4", "v5", "v6"):
        root = web / "contracts" / f"manuscript-{version}"
        index = json.loads((root / "cases.json").read_text(encoding="utf-8"))
        for case in index["valid"]:
            raw = (root / case["file"]).read_text(encoding="utf-8")
            canonical = (root / case["canonical"]).read_text(encoding="utf-8")
            assert manuscript.serialize_workfile(manuscript.parse_workfile(raw)) == canonical, case["file"]
            checked += 1
    assert checked >= 40


# ---- the generated cross-repository contract --------------------------------

def test_the_generated_python_contract_carries_the_v7_dtos(contract_source) -> None:
    import importlib.util
    import sys
    import typing

    path = contract_source("web") / "contracts" / "generated" / "manuscript_contract.py"
    spec = importlib.util.spec_from_file_location("_wuwaterm_v7_contract_check", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["_wuwaterm_v7_contract_check"] = module
    try:
        spec.loader.exec_module(module)
        assert V7 in module.WORKFILE_FORMAT_VALUES
        assert module.WORKFILE_FORMAT_VALUES[-1] == V8
        assert module.ENTITY_PROFILE_PRONOUN_VALUES == manuscript.ENTITY_PROFILE_PRONOUNS
        for name in ("ContractEntityProfileV7", "ContractManuscriptV7", "ContractManuscriptV8"):
            typing.get_type_hints(getattr(module, name), include_extras=True)
        annotations = list(module.ContractManuscriptV7.__annotations__)
        assert annotations[-1] == "entity_profiles"
        assert len(annotations) == 17
        v8_annotations = list(module.ContractManuscriptV8.__annotations__)
        assert v8_annotations[-1] == "translation_state"
        assert len(v8_annotations) == 18
    finally:
        sys.modules.pop("_wuwaterm_v7_contract_check", None)


# ---- Manuscript v8 (``wuwaterm-manuscript-v8``): Web fixtures & interchange --

def _require_node() -> None:
    if not shutil.which("node"):
        if os.environ.get("WUWATERM_CONTRACTS_REQUIRED") == "1":
            pytest.fail("Node is required for the Web manuscript contract")
        pytest.skip("Node is required for the Web manuscript contract")


def test_web_v8_fixtures_match_web_on_both_sides(contract_source) -> None:
    """Every valid/invalid Web v8 fixture round-trips to identical canonical bytes
    or returns the exact same error code on both Windows and Web."""
    web = contract_source("web")
    _require_node()
    root = web / "contracts" / "manuscript-v8"
    index = json.loads((root / "cases.json").read_text(encoding="utf-8"))
    assert index["format"] == V8

    valid_inputs = []
    for case in index["valid"]:
        raw = (root / case["file"]).read_text(encoding="utf-8")
        if case.get("pad_to_bytes"):
            raw = _padded(raw, case["pad_to_bytes"])
        canonical = (root / case["canonical"]).read_text(encoding="utf-8")
        parsed = manuscript.parse_workfile(raw)
        assert parsed["format"] == V8, case["file"]
        assert manuscript.serialize_workfile(parsed) == canonical, case["file"]
        valid_inputs.append({"file": case["file"], "raw": raw, "canonical": canonical, "parsed": parsed})

    invalid_inputs = []
    for case in index["invalid"]:
        raw = (root / case["file"]).read_text(encoding="utf-8")
        if case.get("pad_to_bytes"):
            raw = _padded(raw, case["pad_to_bytes"])
        assert _err(raw) == case["error"], case["file"]
        invalid_inputs.append({"file": case["file"], "raw": raw, "error": case["error"]})

    program = """
      import { readFileSync } from 'node:fs';
      import { parseWorkfile, serializeWorkfile } from './lib/manuscript.js';
      const { valid, invalid } = JSON.parse(readFileSync(0, 'utf8'));
      const validOut = valid.map(c => {
        const parsed = parseWorkfile(c.raw);
        return { file: c.file, parsed, canonical: serializeWorkfile(parsed) };
      });
      const invalidOut = invalid.map(c => {
        let code = null;
        try { parseWorkfile(c.raw); } catch (err) { code = err.code ?? null; }
        return { file: c.file, code };
      });
      process.stdout.write(JSON.stringify({ validOut, invalidOut }));
    """
    result = subprocess.run(
        ["node", "--no-warnings", "--input-type=module", "-e", program],
        cwd=web,
        input=json.dumps({
            "valid": [{"file": c["file"], "raw": c["raw"]} for c in valid_inputs],
            "invalid": [{"file": c["file"], "raw": c["raw"]} for c in invalid_inputs],
        }, ensure_ascii=False),
        text=True, encoding="utf-8", capture_output=True, check=True, timeout=60,
    )
    out = json.loads(result.stdout)
    for win, theirs in zip(valid_inputs, out["validOut"], strict=True):
        assert theirs["parsed"] == win["parsed"], win["file"]
        assert theirs["canonical"] == win["canonical"], win["file"]
    for win, theirs in zip(invalid_inputs, out["invalidOut"], strict=True):
        assert theirs["code"] == win["error"], win["file"]


def test_v8_unanswered_missing_question_interchanges_with_web(contract_source) -> None:
    """A v8 manuscript saved with an unanswered missing-paragraph question does
    not auto-pair on either side and asks about the exact same missing stretch."""
    from wuwaterm_client.document.ownership import Document, edit, numbered, plan
    from wuwaterm_client.document.state import decode, encode

    web = contract_source("web")
    _require_node()

    source = "甲。\n\n乙。\n\n丙。\n\n丁。"
    target = "a.\n\nb."
    expected_question = {
        "paragraphs": [[0, 2], [4, 6], [8, 10], [12, 14]],
        "translated": 2,
        "unit": "paragraph",
        "numbers": [1, 2, 3, 4],
    }

    doc = edit(Document.seed(source, ""), "target", 0, 0, target)
    win_before = plan(doc)
    assert win_before.done == [] and win_before.pending == []
    assert len(win_before.short) == 1
    q = win_before.short[0]
    unit, numbers = numbered(source, q)
    assert {
        "paragraphs": [list(span) for span in q.paragraphs],
        "translated": q.translated,
        "unit": unit,
        "numbers": list(numbers),
    } == expected_question

    payload = manuscript.empty_workfile()
    payload.update(
        format=V8,
        source=source,
        target=target,
        direction="en",
        translation_state=encode(doc, False, draft=False),
    )
    win_file = manuscript.serialize_workfile(payload)

    program = """
      import { readFileSync } from 'node:fs';
      import { parseWorkfile, serializeWorkfile } from './lib/manuscript.js';
      import { numbered, plan } from './lib/ownership.ts';
      import { decodeState, encodeState } from './lib/ownership-state.ts';
      const { winFile } = JSON.parse(readFileSync(0, 'utf8'));
      const parsed = parseWorkfile(winFile);
      const found = decodeState(parsed.translation_state, parsed.source, parsed.target);
      if (!found) throw new Error('Web failed to decode translation_state');
      const planned = plan(found.document);
      const short = planned.short.map(item => ({
        paragraphs: item.paragraphs.map(([a, b]) => [a, b]),
        translated: item.translated,
        ...numbered(parsed.source, item),
      }));
      const webFile = serializeWorkfile({
        ...parsed,
        translation_state: encodeState(found.document, found.inferred, false),
      });
      process.stdout.write(JSON.stringify({
        format: parsed.format,
        inferred: found.inferred,
        done: planned.done,
        pending: planned.pending,
        short,
        webFile,
      }));
    """
    result = subprocess.run(
        ["node", "--no-warnings", "--experimental-strip-types", "--input-type=module", "-e", program],
        cwd=web,
        input=json.dumps({"winFile": win_file}, ensure_ascii=False),
        text=True, encoding="utf-8", capture_output=True, check=True, timeout=60,
    )
    web_out = json.loads(result.stdout)
    assert web_out["format"] == V8
    assert web_out["inferred"] is False
    assert web_out["done"] == [] and web_out["pending"] == []
    assert web_out["short"] == [expected_question]
    assert web_out["webFile"] == win_file

    # Round-trip back from Web's v8 file into Windows.
    reopened = manuscript.parse_workfile(web_out["webFile"])
    assert reopened["format"] == V8
    decoded = decode(reopened["translation_state"], reopened["source"], reopened["target"])
    assert decoded is not None
    back_doc, back_inferred = decoded
    assert back_inferred is False
    win_after = plan(back_doc)
    assert win_after.done == [] and win_after.pending == []
    assert len(win_after.short) == 1
    q2 = win_after.short[0]
    unit2, numbers2 = numbered(reopened["source"], q2)
    assert {
        "paragraphs": [list(span) for span in q2.paragraphs],
        "translated": q2.translated,
        "unit": unit2,
        "numbers": list(numbers2),
    } == expected_question
