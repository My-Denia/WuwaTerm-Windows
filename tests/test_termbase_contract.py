"""The shared local-termbase contract (contracts/termbase-v1 in the pinned Web checkout).

Every committed fixture and the four generated size fixtures run through the
Windows reader and writer; the reference matcher is checked against the rules
the contract states; the file the desktop keeps is written atomically; and the
three things a termbase never does (join a manuscript, leave the machine, mix
with the credential) are checked on the code and on a real run.

Pure Python: no Qt, no HTTP.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import socket
from pathlib import Path

import pytest

from wuwaterm_client import termbase as tb
from wuwaterm_client.manuscript import empty_workfile, serialize_workfile

SRC = Path(tb.__file__).parent
STAMP = "2026-11-25T00:00:00Z"


@pytest.fixture
def web(contract_source) -> Path:
    return contract_source("web")


@pytest.fixture
def contract(web) -> Path:
    return web / "contracts" / "termbase-v1"


@pytest.fixture
def cases(contract) -> dict:
    return json.loads((contract / "cases.json").read_text(encoding="utf-8"))


def _entry(entry_id: str, source: str, direction: str, **over) -> dict:
    entry = {"id": entry_id, "source": source, "target": f"t-{entry_id}", "direction": direction,
             "kind": "community_term", "note": "", "updated_at": STAMP}
    entry.update(over)
    return entry


def _file(entries: list[dict]) -> dict:
    return {"format": tb.TERMBASE_FORMAT, "schema_version": 1, "updated_at": STAMP, "entries": entries}


def _generated(spec: dict) -> bytes:
    """Builds a size fixture from its descriptor, as Web's buildGenerated does."""
    count = spec["count"] if spec["kind"] == "entries" else tb.MAX_TERMBASE_ENTRIES
    entries = [
        _entry(f"tb-{i + 1:04d}", f"term {i + 1}", "zh" if i % 2 else "en", target=f"译名{i + 1}", note="n" * 100)
        for i in range(count)
    ]
    text = json.dumps(_file(entries), indent=2, ensure_ascii=False) + "\n"
    data = text.encode("utf-8")
    if spec["kind"] == "entries":
        return data
    assert len(data) <= spec["bytes"]
    return data + b" " * (spec["bytes"] - len(data))


# -- the contract's own description -------------------------------------------


def test_the_contract_names_the_codes_and_limits_this_reader_implements(cases, web) -> None:
    assert cases["format"] == tb.TERMBASE_FORMAT
    assert cases["codes"] == list(tb.TERMBASE_ERROR_CODES)
    assert cases["limits"] == {
        "file_bytes": tb.MAX_TERMBASE_BYTES, "entries": tb.MAX_TERMBASE_ENTRIES,
        "id_scalars": tb.ID_SCALARS[1], "source_scalars": tb.SOURCE_SCALARS[1],
        "target_scalars": tb.TARGET_SCALARS[1], "note_scalars": tb.NOTE_SCALARS[1],
    }
    # The generated Python types are the schema in code; the constants must agree.
    spec = importlib.util.spec_from_file_location("termbase_contract", web / "contracts" / "generated" / "termbase_contract.py")
    generated = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generated)
    assert generated.TERMBASE_FORMAT == tb.TERMBASE_FORMAT
    assert generated.TERMBASE_SCHEMA_VERSION == tb.TERMBASE_SCHEMA_VERSION
    assert generated.TERMBASE_DIRECTION_VALUES == tb.TERMBASE_DIRECTION_VALUES
    assert generated.TERMBASE_KIND_VALUES == tb.TERMBASE_KIND_VALUES
    assert generated.TERMBASE_MAX_ENTRIES == tb.MAX_TERMBASE_ENTRIES
    assert generated.TERMBASE_ID_SCALARS == tb.ID_SCALARS
    assert generated.TERMBASE_SOURCE_SCALARS == tb.SOURCE_SCALARS
    assert generated.TERMBASE_TARGET_SCALARS == tb.TARGET_SCALARS
    assert generated.TERMBASE_NOTE_SCALARS == tb.NOTE_SCALARS
    assert tuple(generated.ContractTermbaseEntryV1.__annotations__) == tb._ENTRY_KEYS
    assert tuple(generated.ContractTermbaseV1.__annotations__) == tb._TOP_KEYS


def test_the_fixture_set_is_the_57_committed_files_plus_4_generated(cases, contract) -> None:
    names = {path.name for path in (contract / "fixtures").iterdir()}
    assert len(names) == 57 == len(cases["valid"]) + len(cases["invalid"])
    assert names == {item["file"] for item in cases["valid"] + cases["invalid"]}
    assert len(cases["generated"]) == 4


# -- every fixture --------------------------------------------------------------


def test_every_valid_fixture_is_read_and_written_back_to_the_contracts_bytes(cases, contract) -> None:
    for item in cases["valid"]:
        data = (contract / "fixtures" / item["file"]).read_bytes()
        parsed = tb.parse_termbase_bytes(data)
        written = tb.serialize_termbase(parsed)
        if item["canonical"]:
            assert written == data, item["file"]
        # Whatever the input spacing, what is written reads back as the same termbase.
        assert tb.parse_termbase_bytes(written) == parsed, item["file"]
        assert written.endswith(b"\n") and not written.endswith(b"\n\n") and b"\r" not in written


def test_every_invalid_fixture_is_refused_whole_with_the_contracts_code(cases, contract) -> None:
    for item in cases["invalid"]:
        data = (contract / "fixtures" / item["file"]).read_bytes()
        with pytest.raises(tb.TermbaseError) as refused:
            tb.parse_termbase_bytes(data)
        assert refused.value.code == item["code"], f"{item['file']}: {refused.value}"


def test_the_generated_size_fixtures_sit_exactly_on_the_limits(cases) -> None:
    by_file = {item["file"]: item for item in cases["generated"]}
    full = tb.parse_termbase_bytes(_generated(by_file["valid-2000-entries.json"]))
    assert len(full["entries"]) == 2000
    assert tb.serialize_termbase(full) == _generated(by_file["valid-2000-entries.json"])
    exact = _generated(by_file["valid-exactly-1-mib.json"])
    assert len(exact) == 1_048_576
    assert len(tb.parse_termbase_bytes(exact)["entries"]) == 2000
    for name, code in (("invalid-2001-entries.json", "termbase_too_many_entries"),
                       ("invalid-1-mib-plus-1.json", "termbase_too_large")):
        data = _generated(by_file[name])
        with pytest.raises(tb.TermbaseError) as refused:
            tb.parse_termbase_bytes(data)
        assert refused.value.code == code == by_file[name]["code"]
    assert len(_generated(by_file["invalid-1-mib-plus-1.json"])) == 1_048_577


def test_a_reader_error_names_a_location_and_never_echoes_file_content(contract) -> None:
    secret = "SECRET-NOTE-TEXT"
    text = (contract / "fixtures" / "valid-one-entry.json").read_text(encoding="utf-8")
    text = text.replace("Community team role shorthand in guides.", secret).replace('"direction": "en"', '"direction": "xx"')
    with pytest.raises(tb.TermbaseError) as refused:
        tb.parse_termbase_bytes(text.encode("utf-8"))
    assert refused.value.code == "termbase_invalid_content"
    assert refused.value.detail.startswith("entries[0].direction")
    assert secret not in str(refused.value)


def test_where_a_file_breaks_several_rules_the_first_met_while_reading_wins() -> None:
    # A duplicate key before a forbidden key, and the reverse: file order decides.
    dup_first = b'{"format":"x","format":"y","__proto__":1}'
    proto_first = b'{"__proto__":1,"format":"x","format":"y"}'
    assert _code(dup_first) == "termbase_duplicate_key"
    assert _code(proto_first) == "termbase_forbidden_key"
    # Mixed parse-order errors across values, nested objects, and arrays.
    assert _code(b'{"a":1,"a":NaN}') == "termbase_duplicate_key"
    assert _code(b'{"a":1,"a":{"__proto__":0}}') == "termbase_duplicate_key"
    assert _code(b'["\\ud800","\\u0000"]') == "termbase_surrogate"
    assert _code(b'["\\u0000","\\ud800"]') == "termbase_nul"
    # Size comes before everything, a raw NUL before the reader.
    assert _code(b" " * (tb.MAX_TERMBASE_BYTES + 1)) == "termbase_too_large"
    assert _code(b'{"a":\x00 NaN}') == "termbase_nul"


def _code(data: bytes) -> str:
    with pytest.raises(tb.TermbaseError) as refused:
        tb.parse_termbase_bytes(data)
    return refused.value.code


def test_timestamps_are_rfc_3339_utc_with_real_calendar_days() -> None:
    for ok in ("2026-11-25T00:00:00Z", "2024-02-29T23:59:59Z", "2026-11-25T08:30:15.123456789Z"):
        assert tb.is_termbase_timestamp(ok), ok
    for no in ("2026-02-29T00:00:00Z", "2026-04-31T00:00:00Z", "2026-11-25T24:00:00Z", "2026-11-25T00:00:60Z",
               "2026-11-25T00:00:00+00:00", "2026-11-25 00:00:00Z", "2026-11-25T00:00:00.Z", "", 5, None,
               "２０２６-11-25T00:00:00Z"):
        assert not tb.is_termbase_timestamp(no), repr(no)
    assert tb.is_termbase_timestamp(tb.termbase_now()) and "." not in tb.termbase_now()


def test_validation_returns_a_copy_and_next_entry_id_skips_taken_ids(contract) -> None:
    source = tb.parse_termbase_bytes((contract / "fixtures" / "valid-all-kinds.json").read_bytes())
    copy = tb.validate_termbase(source)
    assert copy == source and copy["entries"][0] is not source["entries"][0]
    assert tb.next_entry_id([]) == "tb-001"
    assert tb.next_entry_id([{"id": "tb-002"}, {"id": "tb-001"}]) == "tb-003"
    assert tb.next_entry_id([{"id": "tb-002"}]) == "tb-003"


# -- the reference matcher --------------------------------------------------------


def _ids(entries, text, direction):
    return [m.entry["id"] for m in tb.match_termbase(entries, text, direction).matches]


def test_matching_is_literal_per_direction_ordered_by_first_position_with_scalar_offsets() -> None:
    entries = [_entry("a", "主C", "en"), _entry("b", "今汐", "en"), _entry("c", "今汐", "zh"), _entry("d", "不存在", "en")]
    text = "今汐是主C，今汐强。"
    result = tb.match_termbase(entries, text, "en")
    assert not result.truncated
    assert [m.entry["id"] for m in result.matches] == ["b", "a"]
    assert result.matches[0].spans == (tb.TermbaseSpan(0, 2), tb.TermbaseSpan(6, 8))
    assert result.matches[0].count == 2
    assert result.matches[1].spans == (tb.TermbaseSpan(3, 5),)
    assert _ids(entries, "今汐", "zh") == ["c"]
    assert tb.match_termbase([], text, "en") == tb.TermbaseMatches((), False)
    assert tb.match_termbase(entries, "", "en") == tb.TermbaseMatches((), False)


def test_latin_surfaces_are_case_insensitive_whole_words_and_cjk_or_symbol_edges_are_substrings() -> None:
    entries = [_entry("dps", "DPS", "en"), _entry("sub", "sub carry", "zh"), _entry("cpp", "C++", "zh"),
               _entry("dot", "a.b", "zh")]
    assert _ids(entries, "这个dps很强", "en") == ["dps"]
    assert _ids(entries, "MyDPS and DPSX", "en") == []
    assert _ids(entries, "A Sub Carry, ok", "zh") == ["sub"]
    assert _ids(entries, "subcarry", "zh") == []
    assert tb.match_termbase(entries, "I like C++ a lot, and C++.", "zh").matches[0].count == 2
    # Regex metacharacters in a surface are literal.
    assert _ids(entries, "xa.b and aXb", "zh") == []
    assert _ids(entries, "a.b and aXb", "zh") == ["dot"]
    # A rejected occurrence does not hide a real one that overlaps it.
    assert tb.match_termbase([_entry("x", "aa", "zh")], "aaa aa", "zh").matches[0].spans == (tb.TermbaseSpan(4, 6),)


def test_matching_counts_astral_characters_as_one_scalar_and_caps_the_work_on_a_long_text() -> None:
    astral = tb.match_termbase([_entry("x", "\U00020BB7字", "en")], "\U00020BB7\U00020BB7字", "en")
    assert astral.matches[0].spans == (tb.TermbaseSpan(1, 3),)
    many = tb.match_termbase([_entry("x", "ab", "zh")], "ab " * 500, "zh")
    assert many.matches[0].count == 500 and len(many.matches[0].spans) == tb.MATCH_SPANS_PER_ENTRY
    long = tb.match_termbase([_entry("x", "尾", "en")], "甲" * tb.MATCH_TEXT_LIMIT + "尾", "en")
    assert long.truncated and long.matches == ()
    cut = tb.match_termbase([_entry("x", "ab", "zh")], "x" * (tb.MATCH_TEXT_LIMIT - 1) + "\U00020BB7ab", "zh")
    assert cut.truncated


def test_matching_never_changes_its_inputs() -> None:
    entries = [_entry("a", "今汐", "en")]
    before = json.dumps(entries)
    tb.match_termbase(entries, "今汐", "en")
    assert json.dumps(entries) == before


def test_a_full_termbase_matches_a_long_text_without_a_noticeable_wait() -> None:
    import time

    entries = [_entry(f"tb-{i:04d}", f"term {i}", "zh") for i in range(2000)]
    text = ("The Rover meets Jinhsi. " * 5000)[:100_000] + " term 1999"
    start = time.perf_counter()
    result = tb.match_termbase(entries, text, "zh")
    assert time.perf_counter() - start < 2.0
    assert result.matches == () and result.truncated


def test_matching_preserves_duplicate_surfaces_tie_order_and_case_expansion_fallback(tmp_path) -> None:
    entries = [
        _entry("tb-001", "主C", "en", target="main DPS"),
        _entry("tb-002", "主", "en", target="main"),
        _entry("tb-003", "主c", "en", target="carry"),
    ]
    res = tb.match_termbase(entries, "主C", "en")
    assert [m.entry["id"] for m in res.matches] == ["tb-001", "tb-002", "tb-003"]
    assert res.matches[0].spans == (tb.TermbaseSpan(0, 2),)
    assert res.matches[1].spans == (tb.TermbaseSpan(0, 1),)
    assert res.matches[2].spans == (tb.TermbaseSpan(0, 2),)

    # Unicode case expansion (U+0130 -> 2 scalars on .lower()) falls back cleanly.
    turkish = [_entry("tb-tr", "\u0130stanbul", "zh"), _entry("tb-ok", "echo", "zh")]
    expanded = tb.match_termbase(turkish, "\u0130stanbul Echo", "zh")
    assert [m.entry["id"] for m in expanded.matches] == ["tb-tr", "tb-ok"]
    assert expanded.matches[0].spans == (tb.TermbaseSpan(0, 8),)
    assert expanded.matches[1].spans == (tb.TermbaseSpan(9, 13),)

    store = tb.TermbaseStore(tmp_path / "ver.json", clock=_clock())
    v0 = store.version
    store.add(source="今汐", target="Jinhsi", direction="en", kind="preferred_term")
    v1 = store.version
    store.update("tb-001", source="今汐", target="Jinhsi", direction="en", kind="do_not_translate")
    v2 = store.version
    store.remove("tb-001")
    v3 = store.version
    assert v0 < v1 < v2 < v3


def test_matching_matches_python_re_ignorecase_for_special_unicode_folds() -> None:
    import re

    pairs = (
        ("i", "\u0131"),       # Latin i / Turkish dotless ı
        ("i", "\u0130"),       # Latin i / Turkish dotted İ
        ("\u03c3", "\u03c2"),  # Greek sigma σ / final sigma ς
        ("k", "\u212a"),       # Latin k / Kelvin sign K
        ("s", "\u017f"),       # Latin s / long s ſ
    )
    for left, right in pairs:
        for surface, text in ((left, right), (right, left)):
            expected = bool(re.search(re.escape(surface), text, re.IGNORECASE))
            actual = bool(tb.match_termbase([_entry("tb-u", surface, "zh")], text, "zh").matches)
            assert actual is expected, f"{surface!r} vs {text!r}"


def test_matching_overlapping_patterns_bounds_peak_memory() -> None:
    import tracemalloc

    entries = [_entry(f"tb-{i:03d}", "山" * i, "en") for i in range(1, 121)]
    text = "山" * 20_000
    tracemalloc.start()
    try:
        res = tb.match_termbase(entries, text, "en")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(res.matches) == 120
    by_id = {m.entry["id"]: m for m in res.matches}
    assert by_id["tb-001"].count == 20_000 and len(by_id["tb-001"].spans) == tb.MATCH_SPANS_PER_ENTRY
    assert by_id["tb-120"].count == 20_000 // 120 and by_id["tb-120"].spans[0] == tb.TermbaseSpan(0, 120)
    # Chunked scanning keeps peak memory bounded to a single chunk window (far below full-text materialization).
    assert peak < 80 * 1024 * 1024


# -- the file the desktop keeps -----------------------------------------------------


def _clock():
    return lambda: STAMP


def test_the_store_saves_every_change_to_one_canonical_file(tmp_path) -> None:
    path = tmp_path / "WuwaTerm" / "termbase.json"
    store = tb.TermbaseStore(path, clock=_clock())
    assert store.usable and len(store) == 0 and not path.exists()
    added = store.add(source="主C", target="main DPS", direction="en", kind="community_term", note="role")
    assert added["id"] == "tb-001" and added["updated_at"] == STAMP
    store.add(source="burst", target="爆发", direction="zh", kind="preferred_term")
    store.update("tb-001", source="主C", target="primary DPS", direction="en", kind="preferred_term", note="")
    store.remove("tb-002")
    data = path.read_bytes()
    assert data == tb.serialize_termbase(store.termbase)
    reopened = tb.TermbaseStore(path, clock=_clock())
    assert reopened.entries == store.entries == [
        {"id": "tb-001", "source": "主C", "target": "primary DPS", "direction": "en", "kind": "preferred_term",
         "note": "", "updated_at": STAMP}]
    with pytest.raises(KeyError):
        store.remove("tb-404")
    assert sorted(p.name for p in path.parent.iterdir()) == ["termbase.json"]


def test_the_default_path_is_the_roaming_app_data_folder_beside_the_config_and_apart_from_the_credential(tmp_path) -> None:
    pytest.importorskip("httpx")
    from wuwaterm_client import config

    path = tb.termbase_path()
    assert path == config.app_data_dir() / "termbase.json"
    assert path.parent == config.config_path().parent and path != config.config_path()
    assert str(path).startswith(str(tmp_path))  # conftest points APPDATA at a temporary folder
    store = tb.TermbaseStore()
    store.add(source="a", target="b", direction="en", kind="community_term")
    assert path.is_file() and not config.config_path().exists()  # nothing of the termbase went into the settings file


def test_the_write_goes_through_a_same_directory_temporary_file_fsync_then_replace(tmp_path, monkeypatch) -> None:
    calls: list[tuple[str, str]] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        calls.append(("fsync", ""))
        return real_fsync(fd)

    def replace(src, dst):
        calls.append(("replace", os.path.dirname(os.fspath(src))))
        assert os.path.getsize(src) > 0  # the bytes were already in the temporary file
        return real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    path = tmp_path / "termbase.json"
    tb.TermbaseStore(path, clock=_clock()).add(source="a", target="b", direction="en", kind="community_term")
    assert [name for name, _ in calls] == ["fsync", "replace"]
    assert calls[1][1] == str(tmp_path)


def test_a_failed_write_leaves_the_previous_file_and_no_temporary_file_behind(tmp_path, monkeypatch) -> None:
    path = tmp_path / "termbase.json"
    store = tb.TermbaseStore(path, clock=_clock())
    store.add(source="a", target="b", direction="en", kind="community_term")
    before = path.read_bytes()

    def broken_replace(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(OSError):
        store.add(source="c", target="d", direction="en", kind="community_term")
    assert path.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["termbase.json"]
    # The in-memory termbase did not move either.
    assert [e["source"] for e in store.entries] == ["a"]

    monkeypatch.undo()

    def broken_fsync(fd):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(os, "fsync", broken_fsync)
    with pytest.raises(OSError):
        store.remove("tb-001")
    assert path.read_bytes() == before and [p.name for p in tmp_path.iterdir()] == ["termbase.json"]


def test_a_refused_file_is_kept_as_it_is_until_the_person_replaces_or_resets_it(tmp_path) -> None:
    path = tmp_path / "termbase.json"
    path.write_bytes(b'{"format": "wuwaterm-termbase-v1", "schema_version": 1, "entries": []}')
    original = path.read_bytes()
    store = tb.TermbaseStore(path, clock=_clock())
    assert not store.usable and isinstance(store.error, tb.TermbaseError) and store.entries == []
    with pytest.raises(tb.TermbaseUnavailable):
        store.add(source="a", target="b", direction="en", kind="community_term")
    with pytest.raises(tb.TermbaseUnavailable):
        store.remove("tb-001")
    assert path.read_bytes() == original
    store.replace(tb.validate_termbase(_file([_entry("tb-001", "x", "en")])))
    assert store.usable and tb.TermbaseStore(path).entries[0]["source"] == "x"
    path.write_bytes(b"not json")
    broken = tb.TermbaseStore(path)
    assert not broken.usable
    broken.reset()
    assert broken.usable and tb.TermbaseStore(path).entries == []


def test_a_termbase_over_the_limits_is_refused_before_anything_is_written(tmp_path) -> None:
    path = tmp_path / "termbase.json"
    store = tb.TermbaseStore(path, clock=_clock())
    store.replace(tb.validate_termbase(_file([_entry(f"tb-{i:04d}", f"s{i}", "en") for i in range(2000)])))
    before = path.read_bytes()
    with pytest.raises(tb.TermbaseError) as refused:
        store.add(source="one more", target="t", direction="en", kind="community_term")
    assert refused.value.code == "termbase_too_many_entries"
    with pytest.raises(tb.TermbaseError) as too_long:
        store.update("tb-0001", source="x" * 121, target="t", direction="en", kind="community_term")
    assert too_long.value.code == "termbase_invalid_content"
    assert path.read_bytes() == before


def test_import_and_export_move_whole_canonical_files_only(tmp_path, cases, contract) -> None:
    good = tmp_path / "in.json"
    good.write_bytes((contract / "fixtures" / "valid-compact-spacing.json").read_bytes())
    imported = tb.import_termbase_file(good)
    out = tmp_path / "out.json"
    tb.export_termbase_file(imported, out)
    assert out.read_bytes() == tb.serialize_termbase(imported)
    bad = tmp_path / "bad.json"
    bad.write_bytes((contract / "fixtures" / "invalid-duplicate-id.json").read_bytes())
    with pytest.raises(tb.TermbaseError):
        tb.import_termbase_file(bad)
    big = tmp_path / "big.json"
    big.write_bytes(b" " * (tb.MAX_TERMBASE_BYTES + 5000))
    with pytest.raises(tb.TermbaseError) as refused:
        tb.import_termbase_file(big)
    assert refused.value.code == "termbase_too_large"
    with pytest.raises(FileNotFoundError):
        tb.import_termbase_file(tmp_path / "missing.json")


# -- one-click promotion from a confirmed segment edit -------------------------


def test_tm_promotion_extracts_single_lexical_edits_in_both_directions() -> None:
    quoted = tb.extract_term_promotion_candidate(
        source_text="我们决定先前往《黑海岸》集合。",
        before_target='We decided to gather at "Dark Coast" first.',
        after_target='We decided to gather at "Black Shores" first.',
        direction="en",
    )
    assert quoted is not None
    assert (quoted.source, quoted.target, quoted.kind, quoted.action) == (
        "黑海岸", "Black Shores", "preferred_term", "add",
    )
    assert quoted.existing_entry_id is None and quoted.before_fragment == "Dark Coast"

    from_reference = tb.extract_term_promotion_candidate(
        source_text="今汐作为主C，在队伍中承担核心输出。",
        before_target="Jinhsi, as the main carry, handles core damage in the team.",
        after_target="Jinhsi, as the main DPS, handles core damage in the team.",
        direction="en",
        term_references=[("主C", "main carry")],
    )
    assert from_reference is not None
    assert (from_reference.source, from_reference.target) == ("主C", "main DPS")

    short_term = tb.extract_term_promotion_candidate(
        source_text="共鸣回路",
        before_target="Resonance Circuit",
        after_target="Forte Circuit",
        direction="en",
    )
    assert short_term is not None
    assert (short_term.source, short_term.target) == ("共鸣回路", "Forte Circuit")

    speaker = tb.extract_term_promotion_candidate(
        source_text="心：我们已经准备好了。",
        before_target="Heart: We are ready.",
        after_target="Hsin: We are ready.",
        direction="en",
    )
    assert speaker is not None
    assert (speaker.source, speaker.target) == ("心", "Hsin")

    keep_as_written = tb.extract_term_promotion_candidate(
        source_text="Jinhsi enters Forte state during combat.",
        before_target="今汐在战斗中进入强音状态。",
        after_target="今汐在战斗中进入Forte状态。",
        direction="zh",
    )
    assert keep_as_written is not None
    assert (keep_as_written.source, keep_as_written.target, keep_as_written.kind) == (
        "Forte", "Forte", "do_not_translate",
    )


def test_tm_promotion_rejects_rewrites_scattered_edits_and_noise_only_changes() -> None:
    def extract(source: str, before: str, after: str, direction: str = "en"):
        return tb.extract_term_promotion_candidate(
            source_text=source, before_target=before, after_target=after, direction=direction,
        )

    # Whole-sentence and short-clause rewrites offer nothing.
    assert extract(
        "今汐在空中释放技能，对前方造成高额伤害。",
        "Jinhsi casts her skill in mid-air, dealing high damage ahead.",
        "While airborne, Jinhsi unleashes a burst that heavily strikes enemies in front of her.",
    ) is None
    assert extract("我想回家", "I want to go home", "Take me back") is None
    # Two non-contiguous edits in one segment offer nothing.
    assert extract(
        "我们去《黑海岸》寻找线索。",
        'We travel to "Dark Coast" to search for old clues.',
        'They sail to "Black Shores" to search for new clues.',
    ) is None
    # Punctuation-only, whitespace-only and blank edits offer nothing.
    assert extract("共鸣技能", "Resonance Skill", "Resonance Skill.") is None
    assert extract("共鸣技能", "Resonance Skill", "Resonance  Skill") is None
    assert extract("共鸣技能", "Resonance Skill", "   ") is None
    assert extract("共鸣技能", "Resonance Skill", "Resonance Skill") is None
    # An oversized replacement phrase offers nothing.
    oversized = " ".join(["Black Shores Extended"] * 4)
    assert extract(
        "我们决定先前往《黑海岸》集合。",
        'We decided to gather at "Dark Coast" first.',
        f'We decided to gather at "{oversized}" first.',
    ) is None


def test_tm_promotion_duplicate_offers_nothing_and_same_source_target_offers_an_update() -> None:
    existing_main = _entry("tb-001", "主C", "en", target="Main Carry", kind="preferred_term", note="primary role")
    existing_alt = _entry("tb-002", "主C", "en", target="Main Attacker", note="alt phrasing")

    duplicate = tb.extract_term_promotion_candidate(
        source_text="我们决定先前往《黑海岸》集合。",
        before_target='We decided to gather at "Dark Coast" first.',
        after_target='We decided to gather at "Black Shores" first.',
        direction="en",
        existing_entries=[_entry("tb-009", "黑海岸", "en", target="Black Shores")],
    )
    assert duplicate is None

    update = tb.extract_term_promotion_candidate(
        source_text="今汐作为主C出场。",
        before_target="Jinhsi enters as Main Carry.",
        after_target="Jinhsi enters as Main DPS.",
        direction="en",
        existing_entries=[existing_main, existing_alt],
    )
    assert update is not None
    assert update.action == "update"
    assert update.existing_entry_id == "tb-001"
    assert update.existing_target == "Main Carry"
    assert (update.source, update.target, update.kind) == ("主C", "Main DPS", "preferred_term")


def test_promote_updates_one_same_source_entry_in_place_and_leaves_the_others_untouched(tmp_path) -> None:
    path = tmp_path / "termbase.json"
    store = tb.TermbaseStore(path, clock=_clock())
    store.add(source="主C", target="Main Carry", direction="en", kind="preferred_term", note="primary role")
    store.add(source="主C", target="Main Attacker", direction="en", kind="community_term", note="alt phrasing")
    before = store.entries

    entry, updated = store.promote(
        source="主C", target="Main DPS", direction="en", kind="preferred_term", existing_entry_id="tb-001",
    )
    assert updated is True and entry["id"] == "tb-001"
    entries = store.entries
    assert [item["id"] for item in entries] == ["tb-001", "tb-002"]
    assert entries[0]["target"] == "Main DPS" and entries[0]["note"] == "primary role"
    assert entries[1] == before[1]
    assert tb.TermbaseStore(path, clock=_clock()).entries == entries

    # Promoting the identical pair again writes nothing and adds no copy.
    again, updated_again = store.promote(
        source="主C", target="Main DPS", direction="en", kind="preferred_term", existing_entry_id="tb-001",
    )
    assert updated_again is False and again["id"] == "tb-001" and store.entries == entries

    # A new pair appends a fresh entry; a vanished update target also appends.
    added, was_updated = store.promote(source="黑海岸", target="Black Shores", direction="en")
    assert was_updated is False and added["id"] == "tb-003"
    fallback, fallback_updated = store.promote(
        source="主C", target="Main Burst", direction="en", existing_entry_id="tb-404",
    )
    assert fallback_updated is False and fallback["source"] == "主C"


def test_tm_promotion_updates_the_entry_whose_rendering_was_edited_not_the_first_same_source(tmp_path) -> None:
    entries = [
        _entry("tb-001", "主C", "en", target="Main Carry", kind="preferred_term", note="p1"),
        _entry("tb-002", "主C", "en", target="Main Attacker", note="p2"),
    ]
    candidate = tb.extract_term_promotion_candidate(
        source_text="今汐作为主C出场。",
        before_target="Jinhsi enters as Main Attacker.",
        after_target="Jinhsi enters as Main DPS.",
        direction="en",
        existing_entries=entries,
    )
    assert candidate is not None
    assert candidate.existing_entry_id == "tb-002"
    assert candidate.existing_target == "Main Attacker"
    # The edited entry's kind survives: community_term is not upgraded.
    assert candidate.kind == "community_term"

    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=_clock())
    store.add(source="主C", target="Main Carry", direction="en", kind="preferred_term", note="p1")
    store.add(source="主C", target="Main Attacker", direction="en", kind="community_term", note="p2")
    before = store.entries
    entry, updated = store.promote(
        source=candidate.source,
        target=candidate.target,
        direction=candidate.direction,
        kind="preferred_term",
        existing_entry_id=candidate.existing_entry_id,
        expected_target=candidate.existing_target,
    )
    assert updated is True and entry["id"] == "tb-002"
    assert entry["target"] == "Main DPS" and entry["kind"] == "community_term" and entry["note"] == "p2"
    assert store.entries[0] == before[0]
    assert [item["id"] for item in store.entries] == ["tb-001", "tb-002"]


def test_tm_promotion_case_insensitive_source_duplicate_returns_none() -> None:
    existing = [_entry("tb-001", "Forte", "zh", target="共鸣回路")]
    assert tb.find_matching_termbase_entry(
        existing, source="forte", target="共鸣回路", direction="zh") is not None
    assert tb.extract_term_promotion_candidate(
        source_text="Jinhsi enters forte state during combat.",
        before_target="今汐在战斗中进入强音状态。",
        after_target="今汐在战斗中进入共鸣回路状态。",
        direction="zh",
        existing_entries=existing,
        term_references=[("forte", "强音")],
    ) is None


def test_tm_promotion_aligned_duplicate_stops_without_falling_through_to_heuristics() -> None:
    kwargs = dict(
        source_text="我们先前往《黑海岸》。",
        before_target='Visit "Dark Coast".',
        after_target='Visit "Black Shores".',
        direction="en",
    )
    # Without the duplicate in the termbase the quoted edit is offered…
    offered = tb.extract_term_promotion_candidate(**kwargs)
    assert offered is not None and (offered.source, offered.target) == ("黑海岸", "Black Shores")
    # …but with it present the aligned duplicate ends the search: no
    # short-segment fallback may invent a whole-sentence term instead.
    assert tb.extract_term_promotion_candidate(
        existing_entries=[_entry("tb-001", "黑海岸", "en", target="Black Shores")], **kwargs,
    ) is None


def test_tm_promotion_rejects_predicative_and_multi_edit_short_segments() -> None:
    assert tb.extract_term_promotion_candidate(
        source_text="Open the gate", before_target="打开大门", after_target="关闭大门", direction="zh",
    ) is None
    assert tb.extract_term_promotion_candidate(
        source_text="攻击红色目标",
        before_target="Attack the red target",
        after_target="Defend the blue target",
        direction="en",
    ) is None


def test_tm_promotion_verbatim_surface_cutting_a_han_word_offers_nothing() -> None:
    assert tb.extract_term_promotion_candidate(
        source_text="信号来自黑海岸的基地。",
        before_target="信号来自黑海岸的基地。",
        after_target="信号来自黑海滨的基地。",
        direction="zh",
    ) is None


def test_promote_never_overwrites_an_entry_rewritten_since_the_offer(tmp_path) -> None:
    path = tmp_path / "termbase.json"
    store = tb.TermbaseStore(path, clock=_clock())
    store.add(source="主C", target="Main Carry", direction="en", kind="preferred_term", note="primary role")
    # The entry the offer pointed at has since been rewritten into another term.
    store.update("tb-001", source="今州", target="Jinzhou", direction="en", kind="community_term", note="changed")

    entry, updated = store.promote(
        source="主C", target="Main DPS", direction="en", kind="preferred_term",
        existing_entry_id="tb-001", expected_target="Main Carry",
    )
    assert updated is False
    entries = store.entries
    assert entries[0]["id"] == "tb-001" and entries[0]["source"] == "今州" and entries[0]["target"] == "Jinzhou"
    assert (entries[1]["source"], entries[1]["target"]) == ("主C", "Main DPS")

    # Same source but the expected old rendering no longer matches: still no
    # overwrite -- the candidate is added beside the rewritten entry.
    store.update("tb-002", source="主C", target="Main Attacker", direction="en", kind="community_term", note="alt")
    entry, updated = store.promote(
        source="主C", target="Main Burst", direction="en",
        existing_entry_id="tb-002", expected_target="Main DPS",
    )
    assert updated is False
    assert store.entries[1]["target"] == "Main Attacker"
    assert (store.entries[2]["source"], store.entries[2]["target"]) == ("主C", "Main Burst")


def test_tm_promotion_existing_entry_alignment_must_be_unique() -> None:
    kwargs = dict(
        source_text="今汐作为主C出场。",
        before_target="Jinhsi enters as Main Attacker.",
        after_target="Jinhsi enters as Main DPS.",
        direction="en",
    )

    # Two same-source renderings both enclose the edit ("Attacker" is the
    # tail of "Main Attacker"): never guess the first in list order.
    both_enclose = [
        _entry("tb-001", "主C", "en", target="Attacker", note="short form"),
        _entry("tb-002", "主C", "en", target="Main Attacker", note="full form"),
    ]
    assert tb.extract_term_promotion_candidate(existing_entries=both_enclose, **kwargs) is None

    # The same rendering twice with different notes is still ambiguous.
    same_rendering_twice = [
        _entry("tb-001", "主C", "en", target="Main Attacker", note="p1"),
        _entry("tb-002", "主C", "en", target="Main Attacker", note="p2"),
    ]
    assert tb.extract_term_promotion_candidate(existing_entries=same_rendering_twice, **kwargs) is None

    # One enclosing entry is unambiguous and updates that entry.
    only_full = tb.extract_term_promotion_candidate(existing_entries=[both_enclose[1]], **kwargs)
    assert only_full is not None
    assert only_full.existing_entry_id == "tb-002" and only_full.target == "Main DPS"


def test_tm_promotion_quoted_edit_with_two_separated_changes_offers_nothing() -> None:
    assert tb.extract_term_promotion_candidate(
        source_text="《红色大门》",
        before_target="“Red Iron Gate”",
        after_target="“Blue Iron Door”",
        direction="en",
    ) is None
    # A single contiguous quoted replacement still offers its term.
    offered = tb.extract_term_promotion_candidate(
        source_text="我们决定先前往《黑海岸》集合。",
        before_target='We decided to gather at "Dark Coast" first.',
        after_target='We decided to gather at "Black Shores" first.',
        direction="en",
    )
    assert offered is not None and (offered.source, offered.target) == ("黑海岸", "Black Shores")


# -- what a termbase never does ---------------------------------------------------------

_NETWORK_AND_SECRET_MODULES = {
    "httpx", "requests", "urllib", "urllib3", "http", "socket", "ssl", "asyncio", "aiohttp", "subprocess",
    "keyring", "webbrowser", "smtplib", "ftplib", "xmlrpc",
}
_FORBIDDEN_LOCAL_MODULES = {"api", "credentials", "manuscript", "document_controller", "semantic", "semantic_session",
                            "segment_records", "markdown_report", "recovery", "errors"}


def _imported_modules(path: Path) -> set[str]:
    """Top-level modules a file imports; a package-relative import keeps a leading dot."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                names.update("." + (node.module or alias.name).split(".")[0] for alias in node.names)
            else:
                names.add((node.module or "").split(".")[0])
    return names


def test_the_termbase_module_imports_no_network_credential_or_manuscript_code() -> None:
    imported = _imported_modules(SRC / "termbase.py")
    assert not imported & _NETWORK_AND_SECRET_MODULES, imported & _NETWORK_AND_SECRET_MODULES
    local = {name.lstrip(".") for name in imported if name.startswith(".")}
    assert not local & _FORBIDDEN_LOCAL_MODULES, local
    assert local <= {"config", "file_io"}
    assert _imported_modules(SRC / "file_io.py") <= {"os", "pathlib", "contextlib", "typing"}


def test_only_the_termbase_screens_import_the_termbase() -> None:
    # The two read-only consumers of user-memory-context-v1: the host adapter
    # hands the runner the entries, the runner matches them only behind the
    # user's explicit opt-in. api.py/manuscript.py/review stay excluded — the
    # termbase must never ride a request on its own.
    allowed = {
        "termbase.py",
        "ui/termbase_dialog.py",
        "ui/manuscript_view.py",
        "ui/manuscript_consistency.py",
        "ui/manuscript_memory.py",
        "ui/inspector_panel.py",
        "ui/context_popover.py",
        "ui/main_window.py",
        "ui/workbench_host_adapter.py",
        "services/translation_runner.py",
    }
    for path in SRC.rglob("*.py"):
        relative = path.relative_to(SRC).as_posix()
        text = path.read_text(encoding="utf-8")
        mentions = "termbase" in text.lower()
        if relative not in allowed:
            assert not mentions or relative == "strings.py", f"{relative} mentions the termbase"


def test_a_termbase_never_enters_a_manuscript_file(tmp_path) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=_clock())
    store.add(source="主C", target="SECRET-RENDERING", direction="en", kind="preferred_term", note="SECRET-NOTE")
    payload = empty_workfile()
    payload.update(source="今汐是主C", target="Jinhsi is the main DPS", direction="en")
    written = serialize_workfile(payload)
    assert "SECRET-RENDERING" not in written and "SECRET-NOTE" not in written and "termbase" not in written.lower()
    assert tb.match_termbase(store.entries, payload["source"], "en").matches  # the hit exists, the file still holds none
    assert "termbase" not in " ".join(empty_workfile()).lower()
    assert not list(tmp_path.glob("*.wuwaterm")) and store.path.suffix == ".json"


def test_reading_matching_and_writing_a_termbase_open_no_connection(tmp_path, monkeypatch) -> None:
    def refuse(*_args, **_kwargs):
        pytest.fail("the termbase tried to reach the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    path = tmp_path / "termbase.json"
    store = tb.TermbaseStore(path, clock=_clock())
    store.add(source="主C", target="main DPS", direction="en", kind="community_term")
    tb.match_termbase(store.entries, "主C", "en")
    out = tmp_path / "out.json"
    tb.export_termbase_file(store.termbase, out)
    store.replace(tb.import_termbase_file(out))
    assert len(store) == 1


def test_the_file_holds_no_credential_and_the_store_has_no_place_to_put_one(tmp_path) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=_clock())
    store.add(source="a", target="b", direction="en", kind="community_term")
    keys = set(json.loads(store.path.read_text("utf-8")))
    assert keys == set(tb._TOP_KEYS)
    assert not {"token", "password", "secret", "api_key", "base_url"} & keys
    assert not hasattr(store, "token") and not hasattr(tb, "load_token")
