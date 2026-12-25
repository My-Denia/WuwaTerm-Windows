"""Manuscript v6 (``wuwaterm-manuscript-v6``): the format envelope, paragraph
protection, lowest-format writing and the safety gates.

Pure Python: imports only ``manuscript``, so it runs without the native kernel,
PySide6 or keyring, and uses only synthetic / public Wuthering Waves game terms.
The Web fixture cases run when ``WUWATERM_WEB_ROOT`` names the pinned
web/ directory; every other test here runs without one.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from wuwaterm_client import manuscript

V6 = manuscript.WORKFILE_FORMAT_V6


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _err(raw: str) -> str:
    with pytest.raises(manuscript.WorkfileError) as exc_info:
        manuscript.parse_workfile(raw)
    return exc_info.value.code


def _envelope(raw: str = "id,zh,en\n1,今汐,Jinhsi\n", *, kind: str = "csv",
              columns: dict | None = None) -> dict:
    return {"kind": kind, "raw": raw,
            "columns": {"source": 1, "target": 2} if columns is None else columns,
            "raw_sha256": _sha(raw), "slot_count": 1, "source_slots_sha256": _sha("今汐")}


def _protection(index: int = 0, text: str = "Jinhsi", *, origin: str = "manual",
                source_hash: str | None = None, direction: str | None = None) -> dict:
    return {"target_index": index, "target_hash": _sha(text), "origin": origin,
            "source_hash": source_hash, "direction": direction}


def _payload(*, envelope: dict | None = None, protection: list | None = None) -> dict:
    payload = manuscript.empty_workfile()
    payload.update(source="今汐", target="Jinhsi", direction="zh")
    if envelope is not None:
        payload["format_envelope"] = envelope
    if protection is not None:
        payload["paragraph_protection"] = protection
    return payload


# ---- the Web fixture index ---------------------------------------------------
# ``contracts/sources.json`` pins these files; the case list is needed at
# collection time, so it is read from the checkout ``WUWATERM_WEB_ROOT`` names.

def _v6_root() -> Path | None:
    root = os.environ.get("WUWATERM_WEB_ROOT")
    if not root:
        return None
    candidate = Path(root) / "contracts" / "manuscript-v6"
    return candidate if (candidate / "cases.json").is_file() else None


def _v6_index() -> dict | None:
    root = _v6_root()
    return None if root is None else json.loads((root / "cases.json").read_text(encoding="utf-8"))


def _v6_cases() -> list[dict]:
    index = _v6_index()
    if index is None:
        return []
    return ([{**case, "group": "valid"} for case in index["valid"]]
            + [{**case, "group": "tampered"} for case in index["tampered"]]
            + [{**case, "group": "invalid"} for case in index["invalid"]])


def pytest_generate_tests(metafunc):
    if "v6_case" in metafunc.fixturenames:
        cases = _v6_cases()
        metafunc.parametrize("v6_case", cases or [None],
                             ids=[case["file"] for case in cases] or ["<unconfigured>"])


def test_web_v6_fixture_is_canonical_bytes_or_exact_error_code(v6_case, contract_source) -> None:
    root = contract_source("web") / "contracts" / "manuscript-v6"
    raw = (root / v6_case["file"]).read_text(encoding="utf-8")
    if v6_case["group"] == "valid":
        document = manuscript.parse_workfile(raw)
        canonical = (root / v6_case["canonical"]).read_text(encoding="utf-8")
        assert manuscript.serialize_workfile(document) == canonical, v6_case.get("note")
    elif v6_case["group"] == "tampered":
        # The container reads it and keeps its bytes; only the runtime may
        # reject the skeleton (test_workspace_v6, which has the kernel).
        content = manuscript.serialize_workfile(manuscript.parse_workfile(raw))
        assert content == raw, v6_case.get("note")
    else:
        assert _err(raw) == v6_case["error"], v6_case.get("note")


def test_web_v6_fixture_index_is_complete(contract_source) -> None:
    """Every fixture file is a listed case: 5 valid, 2 tampered and 7 invalid."""
    root = contract_source("web") / "contracts" / "manuscript-v6"
    index = _v6_index()
    assert index is not None
    listed = {case["file"] for group in ("valid", "tampered", "invalid") for case in index[group]}
    canonicals = {case["canonical"] for case in index["valid"]}
    on_disk = {path.name for path in root.glob("*.json")} - {"cases.json", "schema.json"}
    assert on_disk <= listed | canonicals, sorted(on_disk - listed - canonicals)
    assert listed <= on_disk, sorted(listed - on_disk)
    assert (len(index["valid"]), len(index["tampered"]), len(index["invalid"])) == (5, 2, 7)
    assert tuple(index["kinds"]) == manuscript.FORMAT_ENVELOPE_KINDS
    assert tuple(index["origins"]) == manuscript.PARAGRAPH_PROTECTION_ORIGINS
    assert tuple(index["directions"]) == manuscript.LANGUAGE_DIRECTIONS_V6
    assert index["limits"]["max_workfile_bytes"] == manuscript.MAX_V3_BYTES
    assert index["limits"]["max_format_envelope_raw_bytes"] == manuscript.MAX_ENVELOPE_RAW_BYTES
    assert index["limits"]["max_paragraph_protection"] == manuscript.MAX_PROTECTED_PARAGRAPHS


# ---- lowest format, exact bytes ----------------------------------------------

def test_empty_v6_fields_keep_the_lower_format_and_its_bytes() -> None:
    plain = manuscript.empty_workfile()
    plain.update(source="今汐", target="Jinhsi", direction="zh")
    with_empty_fields = {**plain, "format_envelope": None, "paragraph_protection": []}
    assert manuscript.serialize_workfile(with_empty_fields) == manuscript.serialize_workfile(plain)
    assert "format_envelope" not in manuscript.parse_workfile(manuscript.serialize_workfile(with_empty_fields))


def test_a_protected_paragraph_alone_makes_the_file_v6() -> None:
    content = manuscript.serialize_workfile(_payload(protection=[_protection()]))
    value = json.loads(content)
    assert value["format"] == V6
    assert list(value)[-2:] == ["format_envelope", "paragraph_protection"]
    assert value["format_envelope"] is None
    document = manuscript.parse_workfile(content)
    assert document["paragraph_protection"] == [_protection()]
    assert manuscript.serialize_workfile(document) == content


def test_an_envelope_alone_makes_the_file_v6_and_round_trips_verbatim() -> None:
    envelope = _envelope()
    content = manuscript.serialize_workfile(_payload(envelope=envelope))
    value = json.loads(content)
    assert value["format"] == V6 and value["format_envelope"] == envelope
    assert value["paragraph_protection"] == []
    assert manuscript.serialize_workfile(manuscript.parse_workfile(content)) == content


def test_the_writer_rebuilds_both_fields_from_their_whitelist() -> None:
    envelope = {**_envelope(), "runtime_path": "C:/private/table.csv"}
    entry = {**_protection(), "runtime_note": "not a contract field"}
    content = manuscript.serialize_workfile(_payload(envelope=envelope, protection=[entry]))
    value = json.loads(content)
    assert set(value["format_envelope"]) == {"kind", "raw", "columns", "raw_sha256", "slot_count",
                                             "source_slots_sha256"}
    assert set(value["paragraph_protection"][0]) == {"target_index", "target_hash", "origin",
                                                    "source_hash", "direction"}


def test_an_over_cap_payload_fails_closed_instead_of_dropping_v6_fields(monkeypatch) -> None:
    monkeypatch.setattr(manuscript, "MAX_V3_BYTES", 400)
    payload = _payload(envelope=_envelope(), protection=[_protection()])
    with pytest.raises(manuscript.WorkfileError) as exc_info:
        manuscript.serialize_workfile(payload)
    assert exc_info.value.code == "workfile_too_large"


# ---- the safety gates --------------------------------------------------------

def test_a_repeated_key_is_rejected_before_json_can_hide_it() -> None:
    content = manuscript.serialize_workfile(_payload(envelope=_envelope()))
    duplicated = content[:-1] + ', "format": "wuwaterm-manuscript-v5"}'
    assert _err(duplicated) == "workfile_invalid_content"
    nested = content.replace('"slot_count":1', '"slot_count":1, "slot_count":1', 1)
    assert _err(nested) == "workfile_invalid_content"


def test_an_escaped_v6_label_still_triggers_the_duplicate_check() -> None:
    content = manuscript.serialize_workfile(_payload(envelope=_envelope()))
    escaped = content.replace('"wuwaterm-manuscript-v6"', '"wuwaterm-manuscript-v\\u0036"', 1)
    assert escaped != content
    duplicated_target = escaped.replace('"target":', '"target": "x", "target":', 1)
    assert _err(duplicated_target) == "workfile_invalid_content"
    duplicated_format = escaped[:-1] + ', "format": "wuwaterm-manuscript-v5"}'
    assert _err(duplicated_format) == "workfile_invalid_content"


def test_a_dangerous_key_is_forbidden_before_duplicates() -> None:
    content = manuscript.serialize_workfile(_payload(envelope=_envelope()))
    for key in ("__proto__", "constructor", "prototype"):
        assert _err(content.replace('"kind":', f'"{key}": 1, "kind":', 1)) == "workfile_forbidden_field"
    escaped = content.replace('"kind":', '"\\u005f_proto__": 1, "kind":', 1)
    assert _err(escaped) == "workfile_forbidden_field"


def test_a_v6_file_over_the_depth_limit_is_refused() -> None:
    deep = '{"format": "' + V6 + '", "x": ' + "[" * 18 + "]" * 18 + "}"
    assert _err(deep) == "workfile_too_deep"


@pytest.mark.parametrize("raw", ["a\x00b", "a\x01b", "a\x0bb", "a\x1fb"])
def test_raw_with_a_rejected_control_character_is_invalid(raw: str) -> None:
    payload = _payload(envelope=_envelope(raw=raw, kind="srt", columns=None))
    payload["source"] = "a"
    payload["target"] = "b"
    with pytest.raises(manuscript.WorkfileError) as exc_info:
        manuscript.serialize_workfile(payload)
    assert exc_info.value.code == "workfile_invalid_content"


def test_raw_allows_tab_newline_carriage_return_and_a_leading_bom() -> None:
    raw = "\ufeffid\tzh\r\n1\t今汐\n"
    payload = _payload(envelope=_envelope(raw=raw), protection=[_protection()])
    content = manuscript.serialize_workfile(payload)
    assert manuscript.serialize_workfile(manuscript.parse_workfile(content)) == content


def test_raw_over_one_mib_is_invalid() -> None:
    raw = "a" * (manuscript.MAX_ENVELOPE_RAW_BYTES + 1)
    payload = _payload(envelope=_envelope(raw=raw, kind="srt", columns=None))
    with pytest.raises(manuscript.WorkfileError) as exc_info:
        manuscript.serialize_workfile(payload)
    assert exc_info.value.code == "workfile_invalid_content"


def test_protection_over_512_entries_is_too_many_on_read_and_on_write() -> None:
    entries = [_protection(index) for index in range(manuscript.MAX_PROTECTED_PARAGRAPHS + 1)]
    payload = _payload(protection=entries)
    with pytest.raises(manuscript.WorkfileError) as exc_info:
        manuscript.serialize_workfile(payload)
    assert exc_info.value.code == "workfile_too_many_entries"
    text = json.dumps({"format": V6, "source": "", "target": "", "direction": "en", "alignments": None,
                       "choices": [], "history": [], "segments": [], "segment_choice_history": [],
                       "progress": {"current": None, "completed": []}, "review_features": [],
                       "format_envelope": None, "paragraph_protection": entries})
    assert _err(text) == "workfile_too_many_entries"


def test_the_envelope_columns_are_checked_per_kind() -> None:
    for kind in ("srt", "json"):
        payload = _payload(envelope=_envelope(kind=kind, columns={"source": 0, "target": None}))
        with pytest.raises(manuscript.WorkfileError):
            manuscript.serialize_workfile(payload)
    for columns in ({"source": 1, "target": 1}, {"source": -1, "target": None}, {"source": 1}):
        payload = _payload(envelope=_envelope(columns=columns))
        with pytest.raises(manuscript.WorkfileError):
            manuscript.serialize_workfile(payload)


def test_a_confirmed_entry_needs_its_source_hash_and_direction() -> None:
    for entry in (_protection(origin="confirmed", source_hash=_sha("今汐")),
                  _protection(origin="confirmed", direction="en-zh"),
                  _protection(origin="confirmed", direction="zh-xx")):
        with pytest.raises(manuscript.WorkfileError):
            manuscript.serialize_workfile(_payload(protection=[entry]))


# ---- the runtime: restoring and re-anchoring protection ----------------------

def test_restore_keeps_matching_relocates_unique_and_downgrades_lost() -> None:
    target = "P0\n\nP1\n\nP2"
    entries = [_protection(0, "P0"), _protection(1, "P2"),
               _protection(2, "P1", origin="confirmed", source_hash=_sha("s"), direction="en-zh"),
               _protection(3, "gone"), _protection(9, "P0")]
    entries[3]["origin"], entries[3]["source_hash"], entries[3]["direction"] = "confirmed", _sha("s"), "en-zh"
    restored = manuscript.restore_paragraph_protection(entries, target)
    by_index = {entry["target_index"]: entry for entry in restored}
    assert set(by_index) == {0, 1, 2}
    assert by_index[0]["target_hash"] == _sha("P0") and by_index[0]["origin"] == "manual"
    assert by_index[1]["target_hash"] == _sha("P1") and by_index[1]["origin"] == "confirmed"
    assert by_index[2]["target_hash"] == _sha("P2") and by_index[2]["origin"] == "manual"


def test_restore_drops_an_entry_past_the_end_that_resolves_nowhere() -> None:
    assert manuscript.restore_paragraph_protection([_protection(5, "gone")], "P0") == []


def test_restore_strengthens_a_confirmed_entry_at_the_same_index() -> None:
    target = "P0"
    entries = [_protection(0, "P0"), _protection(0, "P0", origin="confirmed",
                                                  source_hash=_sha("S0"), direction="en-zh")]
    restored = manuscript.restore_paragraph_protection(entries, target)
    assert len(restored) == 1 and restored[0]["origin"] == "confirmed"


def test_save_builds_protection_from_ownership_and_keeps_untouched_confirmed() -> None:
    from wuwaterm_client.document.ownership import Document, edit
    from wuwaterm_client.document.protection import open_protection, paragraph_protection_of

    doc = Document.seed("S0\n\nS1\n\nS2", "Old\n\nP1\n\nMachine", [
        dict(start=0, end=2, left=0, right=3, drafted=True),
        dict(start=4, end=6, left=5, right=7, drafted=True),
        dict(start=8, end=10, left=9, right=16, drafted=True),
    ])
    stored = [_protection(0, "Old", origin="confirmed", source_hash=_sha("S"), direction="en-zh"),
              _protection(1, "P1", origin="confirmed", source_hash=_sha("S1"), direction="en-zh")]
    doc = open_protection(doc, stored)
    doc = edit(doc, "target", 0, 3, "Edited")
    kept = paragraph_protection_of(doc, False)
    assert [entry["target_index"] for entry in kept] == [0, 1]
    assert kept[0] == _protection(0, "Edited")
    assert kept[1] == _protection(1, "P1", origin="confirmed", source_hash=_sha("S1"), direction="en-zh")


def test_paragraph_cores_follow_the_segmentation_whitespace_rules() -> None:
    assert manuscript._paragraph_cores("") == []
    assert manuscript._paragraph_cores(" \n\t ") == []
    assert manuscript._paragraph_cores("  A \n\n B  ") == ["A", "B"]
    assert manuscript._paragraph_cores("A\nB") == ["A\nB"]
    assert manuscript._paragraph_cores("A\u3000\u3000B") == ["A\u3000\u3000B"]


def test_the_language_pair_names_the_target_language() -> None:
    assert manuscript.language_direction_of("en") == "zh-en"
    assert manuscript.language_direction_of("zh") == "en-zh"


# ---- the generated cross-repository contract ---------------------------------

def test_the_generated_python_contract_carries_the_v6_dtos(contract_source) -> None:
    import importlib.util
    import sys
    import typing

    path = contract_source("web") / "contracts" / "generated" / "manuscript_contract.py"
    spec = importlib.util.spec_from_file_location("_wuwaterm_v6_contract_check", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["_wuwaterm_v6_contract_check"] = module
    try:
        spec.loader.exec_module(module)
        assert V6 in module.WORKFILE_FORMAT_VALUES
        assert module.FORMAT_ENVELOPE_KIND_VALUES == manuscript.FORMAT_ENVELOPE_KINDS
        assert module.PARAGRAPH_PROTECTION_ORIGIN_VALUES == manuscript.PARAGRAPH_PROTECTION_ORIGINS
        assert module.LANGUAGE_DIRECTION_V6_VALUES == manuscript.LANGUAGE_DIRECTIONS_V6
        for name in ("ContractFormatEnvelopeV6", "ContractParagraphProtectionEntryV6", "ContractManuscriptV6"):
            typing.get_type_hints(getattr(module, name), include_extras=True)
        annotations = list(module.ContractManuscriptV6.__annotations__)
        assert annotations[-2:] == ["format_envelope", "paragraph_protection"]
        assert len(annotations) == 16
    finally:
        sys.modules.pop("_wuwaterm_v6_contract_check", None)


# ---- the runtime: ownership query and reopening old protected files ----------

def test_reopen_preserves_protection_for_aligned_and_unaligned_old_files() -> None:
    from dataclasses import replace
    from wuwaterm_client.document.ownership import Document, Parts, edit, target_lines
    from wuwaterm_client.document.protection import (
        listed_protection, open_protection, paragraph_protection_of, protected_paragraphs,
    )
    from wuwaterm_client.document.state import decode, encode

    # Aligned 2-vs-2 old v6 file: paragraph 1 protected, paragraph 0 brought (not protected).
    target2 = "P0\n\nP1"
    entry1 = _protection(1, "P1")
    ranges2 = manuscript.protected_paragraph_ranges([entry1], target2)
    doc2 = open_protection(Document.reopen("S0\n\nS1", target2, None, ranges2), [entry1])
    assert protected_paragraphs(doc2, False) == {1}

    # Unaligned fewer-target (3-vs-2) and more-target (1-vs-2) old v6 files must keep protection too.
    doc_fewer = open_protection(Document.reopen("S0\n\nS1\n\nS2", target2, None, ranges2), [entry1])
    assert protected_paragraphs(doc_fewer, False) == {1}
    doc_more = open_protection(Document.reopen("S0", target2, None, ranges2), [entry1])
    assert protected_paragraphs(doc_more, False) == {1}

    # Round-trip through v8 translation_state + paragraph_protection keeps confirmed intact.
    v8_doc = Document.seed("S0\n\nS1", target2, [
        dict(start=0, end=2, left=0, right=2, drafted=True),
        dict(start=4, end=6, left=4, right=6, drafted=True),
    ])
    confirmed1 = _protection(1, "P1", origin="confirmed", source_hash=_sha("S1"), direction="zh-en")
    reloaded = decode(encode(v8_doc, draft=False), v8_doc.source, v8_doc.target)
    assert reloaded is not None
    opened_v8 = open_protection(reloaded[0], [confirmed1])
    assert protected_paragraphs(opened_v8, False) == {1}
    assert paragraph_protection_of(opened_v8, False) == [confirmed1]

    # Splitting \r and \n across adjacent pieces must not shift line indices.
    s_cr, t_cr = "a\r\n\r\nb\r\n\r\nc", "m1\r\n\r\nH2\r\n\r\nm3"
    d_cr = Document.seed(s_cr, t_cr, [
        dict(start=0, end=1, left=0, right=2, drafted=True),
        dict(start=5, end=6, left=6, right=8, human=True),
        dict(start=10, end=11, left=12, right=14, drafted=True),
    ])
    split_pieces, did_split = [], False
    for p in d_cr.tgt:
        idx = p.text.find("\r\n")
        if idx >= 0 and not did_split:
            split_pieces.extend([p._replace(text=p.text[:idx + 1]), p._replace(text=p.text[idx + 1:])])
            did_split = True
        else:
            split_pieces.append(p)
    d_split = replace(d_cr, tgt=Parts.of(split_pieces))
    assert [ln.by for ln in target_lines(d_split)] == ["machine", "hand", "machine"]
    assert protected_paragraphs(d_split, False) == {1}

    # Over 512 edited or hand paragraphs: listed_protection trims to 512 and reopen recovers all of them.
    n = 520
    big_s = "\n\n".join(f"原{i}" for i in range(n))
    big_t = "\n\n".join(f"m{i}" for i in range(n))
    units, a, x = [], 0, 0
    for i in range(n):
        sv, tv = f"原{i}", f"m{i}"
        units.append(dict(start=a, end=a + len(sv), left=x, right=x + len(tv), drafted=True))
        a += len(sv) + 2
        x += len(tv) + 2
    big = Document.seed(big_s, big_t, units)
    for i in range(n - 1, -1, -1):
        at = big.target.rfind(f"m{i}")
        big = edit(big, "target", at, at + len(f"m{i}"), f"E{i}")
    raw_entries = paragraph_protection_of(big, False)
    assert len(raw_entries) == n
    state = encode(big, draft=False)
    trimmed, next_state = listed_protection(raw_entries, state, big.source, big.target)
    assert len(trimmed) == manuscript.MAX_PROTECTED_PARAGRAPHS
    reopened_big = decode(next_state, big.source, big.target)
    assert reopened_big is not None
    assert len(protected_paragraphs(open_protection(reopened_big[0], trimmed, stated=True), False)) == n

    # One machine paragraph followed by >512 pure-hand paragraphs must trim and restore too.
    hand_doc = Document.seed("原0", "m0", [dict(start=0, end=2, left=0, right=2, drafted=True)])
    hand_doc = edit(hand_doc, "source", len(hand_doc.source), len(hand_doc.source),
                    "\n\n" + "\n\n".join(f"原{i}" for i in range(1, n + 1)))
    hand_doc = edit(hand_doc, "target", len(hand_doc.target), len(hand_doc.target),
                    "\n\n" + "\n\n".join(f"H{i}" for i in range(1, n + 1)))
    hand_entries = paragraph_protection_of(hand_doc, False)
    assert len(hand_entries) == n
    h_trimmed, h_next_state = listed_protection(
        hand_entries, encode(hand_doc, draft=False), hand_doc.source, hand_doc.target
    )
    assert len(h_trimmed) == manuscript.MAX_PROTECTED_PARAGRAPHS
    h_reopened = decode(h_next_state, hand_doc.source, hand_doc.target)
    assert h_reopened is not None
    assert protected_paragraphs(open_protection(h_reopened[0], h_trimmed, stated=True), False) == set(range(1, n + 1))

    # Over 512 confirmed untouched-machine paragraphs: omitted entries clear baseline in state
    # so all 520 reopen protected and resave without losing any protection.
    mach_doc = Document.seed(big_s, big_t, units)
    confirmed_entries = [
        _protection(i, f"m{i}", origin="confirmed", source_hash=_sha(f"原{i}"), direction="zh-en")
        for i in range(n)
    ]
    mach_doc = open_protection(mach_doc, confirmed_entries, stated=True)
    m_state = encode(mach_doc, draft=False)
    m_trimmed, m_next_state = listed_protection(
        paragraph_protection_of(mach_doc, False), m_state, mach_doc.source, mach_doc.target
    )
    assert len(m_trimmed) == manuscript.MAX_PROTECTED_PARAGRAPHS
    m_reopened = decode(m_next_state, mach_doc.source, mach_doc.target)
    assert m_reopened is not None
    m_restored = open_protection(m_reopened[0], m_trimmed, stated=True)
    assert len(protected_paragraphs(m_restored, False)) == n


def test_protected_paragraph_indices_resolve_like_restore() -> None:
    target = "P0\n\nP1"
    assert manuscript.protected_paragraph_indices([], target) == set()
    assert manuscript.protected_paragraph_indices([_protection(0, "P0")], target) == {0}
    assert manuscript.protected_paragraph_indices([_protection(0, "P1")], target) == {1}
    assert manuscript.protected_paragraph_indices([_protection(1, "gone")], target) == {1}
