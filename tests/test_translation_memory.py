"""The local translation memory: ``wuwaterm-tm-v1``.

The store is a real SQLite file, so these tests reopen it, read it with the
``sqlite3`` module directly, and check the guarantees the module states: only
confirmed origins enter, distinct candidates coexist, ranking names the right
kind, a changed number or revision is never certified, and legacy controls are reported without
weakening validation of the rest of the file.

Exercises the pinned native extension and SQLite without Qt or HTTP.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import socket
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from wuwaterm_client import translation_memory as tm

SRC = Path(tm.__file__).parent
STAMP = "2026-11-27T00:00:00Z"
LATER = "2026-11-28T00:00:00Z"
THIRD = "2026-11-29T00:00:00Z"


def _entry(index: int = 0, **over: object) -> dict:
    entry = {
        "direction": "en",
        "source_text": f"source {index}",
        "target_text": f"target {index}",
        "prev_source_hash": None,
        "next_source_hash": None,
        "origin": "human_confirmed",
        "terms_db_revision": None,
        "game_version": None,
        "note": "",
        "use_count": 1,
        "created_at": STAMP,
        "updated_at": STAMP,
    }
    entry.update(over)
    return entry


def _file(entries: list[dict] | None = None, **over: object) -> dict:
    payload = {
        "format": "wuwaterm-tm-v1",
        "schema_version": 1,
        "exported_at": STAMP,
        "entries": entries or [],
    }
    payload.update(over)
    return payload


def _bytes(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


@pytest.fixture
def store(tmp_path):
    return tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)


# -- the file ----------------------------------------------------------------


def test_the_default_path_is_the_roaming_app_data_folder_and_a_sqlite_file(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    path = tm.default_tm_path()
    assert path == tmp_path / "WuwaTerm" / "tm.sqlite3"
    assert path.name == tm.TM_FILE_NAME and path.suffix == ".sqlite3"


def test_entries_persist_across_reopen_and_the_file_is_a_wal_sqlite_database(tmp_path):
    path = tmp_path / "tm.sqlite3"
    store = tm.TranslationMemory(path, clock=lambda: STAMP)
    store.add("攻击力提高 20%，持续 10 秒", "ATK +20% for 10s", "en",
              terms_db_revision="r14", game_version="3.0", note="确认过")
    reopened = tm.TranslationMemory(path, clock=lambda: STAMP)
    assert reopened.usable and len(reopened) == 1
    (match,) = reopened.lookup_segment("攻击力提高 20%，持续 10 秒", "en")
    assert match.entry.target_text == "ATK +20% for 10s"
    assert match.entry.note == "确认过"

    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"tm_schema", "tm_entries"} <= tables
        meta = dict(connection.execute("SELECT key, value FROM tm_schema"))
        assert meta == {"format": "wuwaterm-tm-v1", "schema_version": "1"}
        assert connection.execute("SELECT COUNT(*) FROM tm_entries").fetchone()[0] == 1
    finally:
        connection.close()


def test_only_confirmed_origins_are_stored_at_the_module_and_the_database(store):
    imported = store.add("主C", "main DPS", "en", origin="imported_confirmed")
    assert imported.origin == "imported_confirmed"
    for origin in ("machine_translated", "draft", "model", "", "HUMAN_CONFIRMED"):
        with pytest.raises(tm.TmError) as caught:
            store.add("主C", "another", "en", origin=origin)
        assert caught.value.code == "tm_unconfirmed_origin"
    assert len(store) == 1

    # The schema's own CHECK is the second half of the same rule: a hand-edited
    # row cannot smuggle a machine origin past the module.
    connection = sqlite3.connect(store.path)
    try:
        with pytest.raises(sqlite3.IntegrityError) as refused:
            connection.execute(
                "INSERT INTO tm_entries (direction, source_text, source_norm, source_masked, source_hash,"
                " target_text, origin, note, use_count, created_at, updated_at)"
                " VALUES ('en', 'x', 'x', ?, ?, 'y', 'machine_translated', '', 1, ?, ?)",
                ("x", hashlib.sha256(b"x").hexdigest(), STAMP, STAMP),
            )
        message = str(refused.value).lower()
        assert "check" in message or "origin" in message, message
    finally:
        connection.close()


def test_the_same_source_keeps_distinct_targets_and_distinct_contexts(store):
    store.add("攻击", "ATK", "en")
    store.add("攻击", "Attack", "en")
    store.add("攻击", "ATK", "en", prev_source="前置段落")
    store.add("攻击", "ATK", "zh")
    assert len(store) == 4

    matches = store.lookup_segment("攻击", "en", prev_source="前置段落")
    assert [(m.match_kind, m.entry.target_text) for m in matches] == [
        ("context_exact", "ATK"),
        ("exact", "ATK"),
        ("exact", "Attack"),
    ]
    plain = store.lookup_segment("攻击", "en")
    assert {m.match_kind for m in plain} == {"exact"}
    assert {m.entry.target_text for m in plain} == {"ATK", "Attack"}


def test_repeating_the_same_candidate_counts_a_use_and_updates_provenance(tmp_path):
    moments = [STAMP, LATER, THIRD]
    store = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: moments.pop(0))
    first = store.add("主C", "main DPS", "en")
    assert (first.use_count, first.created_at, first.updated_at) == (1, STAMP, STAMP)
    assert first.terms_db_revision is None
    again = store.add("主C", "main DPS", "en", terms_db_revision="r15", game_version="3.1", note="复核")
    assert len(store) == 1
    assert again.id == first.id
    assert (again.use_count, again.created_at, again.updated_at) == (2, STAMP, LATER)
    assert (again.terms_db_revision, again.game_version, again.note) == ("r15", "3.1", "复核")
    # A pass that does not know the revision or the note keeps what was recorded.
    third = store.add("主C", "main DPS", "en", origin="imported_confirmed")
    assert (third.use_count, third.updated_at) == (3, THIRD)
    assert (third.origin, third.terms_db_revision, third.game_version, third.note) == (
        "human_confirmed", "r15", "3.1", "复核"
    )


def test_a_different_context_is_a_different_candidate_even_with_the_same_target(store):
    first = store.add("开", "open", "en")
    second = store.add("开", "open", "en", next_source="宝箱")
    assert first.id != second.id
    assert second.next_source_hash == hashlib.sha256("宝箱".encode()).hexdigest()
    # A neighbour made only of whitespace is no context at all.
    blank = store.add("开", "open2", "en", prev_source=" \n ")
    assert blank.prev_source_hash is None


def test_update_keeps_identity_and_refuses_a_collision(store):
    first = store.add("A", "一", "en", note="旧")
    second = store.add("A", "二", "en")
    with pytest.raises(tm.TmError) as caught:
        store.update(first.id, "A", "二", "en")
    assert caught.value.code == "tm_duplicate_entry"
    updated = store.update(first.id, "A", "壹", "en", terms_db_revision="r15", note="新")
    assert updated.id == first.id and updated.use_count == first.use_count
    assert updated.target_text == "壹" and updated.note == "新"
    assert store.entry(second.id).target_text == "二"
    with pytest.raises(KeyError):
        store.update(9999, "x", "y", "en")


def test_editing_an_entry_keeps_the_context_it_was_not_asked_to_change(store):
    contextual = store.add("开", "open", "en", prev_source="门", next_source="宝箱")
    store.add("开", "open", "en")  # the context-free twin a dropped context would collide with
    updated = store.update(contextual.id, "开", "open", "en", note="复核")
    assert updated.note == "复核"
    assert updated.prev_source_hash == hashlib.sha256("门".encode()).hexdigest()
    assert updated.next_source_hash == hashlib.sha256("宝箱".encode()).hexdigest()
    # An explicit None is a request to clear that side, not an omission.
    cleared = store.update(updated.id, "开", "open", "en", prev_source=None)
    assert cleared.prev_source_hash is None
    assert cleared.next_source_hash == hashlib.sha256("宝箱".encode()).hexdigest()


def test_removing_and_clearing(store):
    first = store.add("A", "一", "en")
    store.add("B", "二", "en")
    with pytest.raises(KeyError):
        store.remove(9999)
    store.remove(first.id)
    assert len(store) == 1 and store.entry(first.id) is None
    assert store.clear() == 1
    assert len(store) == 0 and store.lookup_segment("A", "en") == []
    with pytest.raises(KeyError):
        store.remove(first.id)


def test_entries_filters_by_text_and_direction_and_caps_the_list(store):
    store.add("Alpha 攻击", "Alpha attack", "en")
    store.add("Beta 防御", "Beta defense", "en")
    store.add("Gamma 治疗", "Gamma heal", "zh")
    assert len(store.entries()) == 3
    assert [e.source_text for e in store.entries(query="alpha")] == ["Alpha 攻击"]
    assert [e.source_text for e in store.entries(query="defense")] == ["Beta 防御"]
    assert {e.direction for e in store.entries(direction="zh")} == {"zh"}
    assert store.entries(query="a", direction="en", limit=1).__len__() == 1
    assert store.entries(query="   ") != []
    with pytest.raises(tm.TmError):
        store.entries(direction="fr")
    with pytest.raises(tm.TmError):
        store.entries(limit=0)


# -- ranking -----------------------------------------------------------------


def test_context_exact_ranks_above_exact(store):
    store.add("挑战成功", "Challenge complete", "en", prev_source="准备", next_source="奖励")
    store.add("挑战成功", "Challenge succeeded", "en")
    matches = store.lookup_segment("挑战成功", "en", prev_source="准备", next_source="奖励")
    assert [m.match_kind for m in matches] == ["context_exact", "exact"]
    assert matches[0].entry.target_text == "Challenge complete"
    # A context that does not match the stored one is not a context match.
    assert [m.match_kind for m in store.lookup_segment("挑战成功", "en", prev_source="其他")] == [
        "exact", "exact"
    ]
    # Both sides must match when recorded with both neighbours: supplying only one side
    # (or moving the entry to an end boundary) degrades to exact, never context_exact.
    assert matches[0].match_kind == "context_exact"
    assert [m.match_kind for m in store.lookup_segment("挑战成功", "en", next_source="奖励")] == [
        "exact", "exact"
    ]
    # An entry genuinely recorded at a start boundary (prev=None) still matches context_exact there.
    store.add("边界句", "Boundary", "en", prev_source=None, next_source="奖励")
    assert store.lookup_segment("边界句", "en", next_source="奖励")[0].match_kind == "context_exact"
    assert store.lookup_segment("边界句", "en", prev_source="新增前段", next_source="奖励")[0].match_kind == "exact"
    # An existing neighbour that could not be hashed (>2000 chars) also degrades to exact.
    assert store.lookup_segment(
        "边界句", "en", prev_source=None, next_source="奖励", prev_unhashable=True,
    )[0].match_kind == "exact"


def test_normalized_exact_matches_only_whitespace_and_line_endings(store):
    exact = store.add("攻击力提高 20% 持续 10 秒", "ATK +20% for 10s", "en")
    normalized = store.add("攻击力提高 20%\r\n持续 10 秒", "ATK +20% for 10s (line)", "en")
    matches = store.lookup_segment("攻击力提高 20% 持续 10 秒", "en")
    assert [(m.match_kind, m.entry.id) for m in matches] == [
        ("exact", exact.id), ("normalized_exact", normalized.id)
    ]
    assert matches[1].numeric_changed is False
    assert store.lookup_segment("攻击力提高 20% 持续 10 秒！", "en") == []


def test_numeric_variants_are_references_never_certified(store):
    entry = store.add("攻击力提高 20%，持续 10 秒", "ATK +20% for 10s", "en",
                      terms_db_revision="r14", game_version="3.0")
    (match,) = store.lookup_segment(
        "攻击力提高 25%，持续 12 秒", "en",
        current_terms_db_revision="r14", current_game_version="3.0",
    )
    assert match.match_kind == "numeric_variant"
    assert match.entry.id == entry.id
    assert match.entry.target_text == "ATK +20% for 10s"
    assert match.numeric_changed is True and match.needs_recheck is True
    assert match.freshness == tm.TM_FRESHNESS_STALE
    assert match.stale_reasons == ("numeric_changed",)
    # Without current provenance, numeric variant still resolves freshness to stale while retaining provenance_unknown.
    (unknown_match,) = store.lookup_segment("攻击力提高 25%，持续 12 秒", "en")
    assert unknown_match.freshness == tm.TM_FRESHNESS_STALE
    assert set(unknown_match.stale_reasons) == {"numeric_changed", "provenance_unknown"}
    assert unknown_match.needs_recheck is True
    # Text that differs outside a number is not a numeric variant.
    assert store.lookup_segment("攻击力提高 25%，持续 12 秒！", "en") == []
    # Full-width digits are not the ASCII numeric tokens this rank compares.
    assert store.lookup_segment("攻击力提高 ２５％，持续 １０ 秒", "en") == []


def test_a_numeric_reference_outranks_a_normalized_match(store):
    # Same source, one candidate differing only in whitespace (rank 4) and one
    # differing only in its numbers (rank 3). Rank 3 is the better reference, so
    # a one-match answer must be it - and the reads behind a pass must be made
    # in that order, or a pass would report rank 4 where a lookup reports rank 3.
    store.add("a  1", "whitespace variant", "en")
    store.add("a 2", "numbers variant", "en")
    assert [m.match_kind for m in store.lookup_segment("a 1", "en", limit=1)] == ["numeric_variant"]
    assert [m.match_kind for m in store.lookup_segment("a 1", "en")] == [
        "numeric_variant", "normalized_exact"]
    assert [c.match.match_kind for c in store.classify_segments_for_tm([{"source": "a 1"}], "en")] == [
        "numeric_variant"]


def test_a_context_candidate_is_not_lost_beyond_the_candidate_row_cap(tmp_path):
    store = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    entries = [
        _entry(
            index,
            source_text="同一句",
            target_text=f"target {index}",
            prev_source_hash=hashlib.sha256(f"ctx-{index}".encode()).hexdigest(),
            terms_db_revision="r14",
            use_count=200 if index < 19 else 100,
        )
        for index in range(20)
    ]
    store.import_tm_json_bytes(_bytes(_file(entries)))
    # The other nineteen candidates are more used, so a cap ordered by use count
    # would drop the context one from the plain source read.
    (match,) = store.lookup_segment(
        "同一句", "en", prev_source="ctx-19", current_terms_db_revision="r14", limit=1,
    )
    assert match.match_kind == "context_exact"
    assert match.freshness == tm.TM_FRESHNESS_VERIFIED
    assert match.entry.use_count == 100
    assert match.entry.prev_source_hash == hashlib.sha256(b"ctx-19").hexdigest()

    segments = [f"ctx-{index}" for index in range(20)] + ["同一句"]
    classified = store.classify_segments_for_tm(segments, "en", current_terms_db_revision="r14")
    assert classified[-1].source == "同一句"
    assert classified[-1].status == "context_exact_fresh"
    assert classified[-1].match is not None
    assert classified[-1].match.entry.use_count == 100


def test_stale_flags_name_the_reason_and_distinguish_three_state_freshness(store):
    store.add("挑战成功", "Challenge complete", "en", terms_db_revision="r14", game_version="3.0")
    (fresh,) = store.lookup_segment("挑战成功", "en", current_terms_db_revision="r14",
                                    current_game_version="3.0")
    assert fresh.freshness == tm.TM_FRESHNESS_VERIFIED
    assert fresh.stale_reasons == () and fresh.needs_recheck is False

    (terms,) = store.lookup_segment("挑战成功", "en", current_terms_db_revision="r15")
    assert terms.freshness == tm.TM_FRESHNESS_STALE
    assert terms.stale_reasons == ("terms_revision_changed", tm.TM_STALE_PROVENANCE_UNKNOWN)
    assert terms.needs_recheck is True

    (game,) = store.lookup_segment("挑战成功", "en", current_game_version="3.1")
    assert game.freshness == tm.TM_FRESHNESS_STALE
    assert game.stale_reasons == ("game_version_changed", tm.TM_STALE_PROVENANCE_UNKNOWN)
    assert game.needs_recheck is True

    # Missing current provenance is provenance_unknown, never verified_fresh.
    (unknown,) = store.lookup_segment("挑战成功", "en")
    assert unknown.freshness == tm.TM_FRESHNESS_UNKNOWN
    assert unknown.stale_reasons == (tm.TM_STALE_PROVENANCE_UNKNOWN,)
    assert unknown.needs_recheck is True

    # One-sided game_version (entry has it, current is None; or entry is None, current has it).
    (missing_current_game,) = store.lookup_segment("挑战成功", "en", current_terms_db_revision="r14")
    assert missing_current_game.freshness == tm.TM_FRESHNESS_UNKNOWN
    assert missing_current_game.stale_reasons == (tm.TM_STALE_PROVENANCE_UNKNOWN,)
    assert missing_current_game.needs_recheck is True

    # Stored entry with no revision cannot be verified fresh even when current revision is known.
    store.add("没有记录", "no record", "en")
    (no_record,) = store.lookup_segment("没有记录", "en", current_terms_db_revision="r14")
    assert no_record.freshness == tm.TM_FRESHNESS_UNKNOWN
    assert no_record.stale_reasons == (tm.TM_STALE_PROVENANCE_UNKNOWN,)
    assert no_record.needs_recheck is True

    store.add("只有词库", "terms only", "en", terms_db_revision="r14")
    (missing_entry_game,) = store.lookup_segment(
        "只有词库", "en", current_terms_db_revision="r14", current_game_version="3.0",
    )
    assert missing_entry_game.freshness == tm.TM_FRESHNESS_UNKNOWN
    assert missing_entry_game.stale_reasons == (tm.TM_STALE_PROVENANCE_UNKNOWN,)
    assert missing_entry_game.needs_recheck is True

    # The existing game version still applies to the same dictionary revision.
    reconfirmed = store.add("挑战成功", "Challenge complete", "en", terms_db_revision="r14", game_version=None)
    assert reconfirmed.game_version == "3.0"


def test_classification_three_state_freshness_and_homograph_context_isolation(store):
    # Homograph Encore! confirmed in story context must not become context_exact_fresh in review context.
    store.add("角色剧情台词", "Story line", "en", next_source="Encore!", terms_db_revision="r14", game_version="3.0")
    store.add("Encore!", "安可！", "en", prev_source="角色剧情台词", next_source="她停了下来。",
              terms_db_revision="r14", game_version="3.0")

    review_pass = store.classify_segments_for_tm(
        ["演出评论开场。", "Encore!", "观众热烈鼓掌。"],
        "en",
        current_terms_db_revision="r14",
        current_game_version="3.0",
    )
    assert review_pass[1].status == tm.TM_STATUS_EXACT_FRESH
    assert review_pass[1].match is not None
    assert review_pass[1].match.match_kind == tm.TM_MATCH_EXACT
    assert review_pass[1].match.freshness == tm.TM_FRESHNESS_VERIFIED

    # Moving Encore! to manuscript end (prev matches, next disappeared -> None) must degrade to exact_fresh.
    end_boundary_pass = store.classify_segments_for_tm(
        ["角色剧情台词", "Encore!"],
        "en",
        current_terms_db_revision="r14",
        current_game_version="3.0",
    )
    assert end_boundary_pass[1].status == tm.TM_STATUS_EXACT_FRESH
    assert end_boundary_pass[1].match is not None
    assert end_boundary_pass[1].match.match_kind == tm.TM_MATCH_EXACT

    # Unhashable neighbour (>2000 chars) also degrades to exact_fresh, never context_exact_fresh.
    store.add("边界句", "Boundary", "en", next_source="后段", terms_db_revision="r14", game_version="3.0")
    unhashable_pass = store.classify_segments_for_tm(
        [{"source": "边界句", "prev_source": None, "next_source": "后段", "prev_unhashable": True}],
        "en",
        current_terms_db_revision="r14",
        current_game_version="3.0",
    )
    assert unhashable_pass[0].status == tm.TM_STATUS_EXACT_FRESH
    assert unhashable_pass[0].match is not None
    assert unhashable_pass[0].match.match_kind == tm.TM_MATCH_EXACT

    # Missing current_terms_db_revision -> provenance_unknown -> reference status, never context_exact_fresh.
    unknown_pass = store.classify_segments_for_tm(
        ["角色剧情台词", "Encore!", "她停了下来。"],
        "en",
        current_terms_db_revision=None,
        current_game_version="3.0",
    )
    assert unknown_pass[1].status == tm.TM_STATUS_STALE_OR_NUMERIC_REFERENCE
    assert unknown_pass[1].match is not None
    assert unknown_pass[1].match.freshness == tm.TM_FRESHNESS_UNKNOWN
    assert unknown_pass[1].match.needs_recheck is True


def test_ordering_compares_parsed_instants_not_the_string_form(tmp_path):
    store = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    entries = [
        _entry(0, source_text="同一句", target_text="later", updated_at="2026-11-27T00:00:00.5Z"),
        _entry(1, source_text="同一句", target_text="earlier", updated_at="2026-11-27T00:00:00Z"),
    ]
    store.import_tm_json_bytes(_bytes(_file(entries)))
    # "…00.5Z" is later than "…00Z", although it sorts first as a string.
    matches = store.lookup_segment("同一句", "en", limit=2)
    assert [m.entry.target_text for m in matches] == ["later", "earlier"]


def test_a_stale_entry_is_ordered_by_kind_then_use_count_then_recency(store):
    older = store.add("同一句", "old", "en")
    newer = store.add("同一句", "new", "en")
    store.add("同一句", "new", "en")  # counts a use of the newer candidate
    matches = store.lookup_segment("同一句", "en")
    assert [m.entry.id for m in matches] == [newer.id, older.id]
    assert store.lookup_segment("同一句", "en", limit=1)[0].entry.id == newer.id
    with pytest.raises(tm.TmError):
        store.lookup_segment("同一句", "en", limit=0)
    with pytest.raises(tm.TmError):
        store.lookup_segment("同一句", "en", limit=tm.MAX_LOOKUP_LIMIT + 1)


# -- incremental re-translation ----------------------------------------------


def test_incremental_classification_reuses_fresh_context_matches(store):
    segments = ["攻击力提高 20%，持续 10 秒", "另一段"]
    store.add(segments[0], "ATK +20% for 10s", "en", next_source=segments[1],
              terms_db_revision="r14", game_version="3.0")
    store.add(segments[1], "another segment", "en", prev_source=segments[0],
              terms_db_revision="r14", game_version="3.0")
    classified = store.classify_segments_for_tm(
        segments, "en", current_terms_db_revision="r14", current_game_version="3.0")
    assert [c.status for c in classified] == ["context_exact_fresh", "context_exact_fresh"]
    assert all(c.index == index and c.source == source
               for index, (c, source) in enumerate(zip(classified, segments)))


def test_incremental_classification_flags_changed_numbers_and_stale_revisions(store):
    segments = ["攻击力提高 20%，持续 10 秒", "另一段"]
    store.add(segments[0], "ATK +20% for 10s", "en", next_source=segments[1],
              terms_db_revision="r14", game_version="3.0")
    store.add(segments[1], "another segment", "en", prev_source=segments[0],
              terms_db_revision="r14", game_version="3.0")
    changed = store.classify_segments_for_tm(
        ["攻击力提高 25%，持续 12 秒", "另一段"], "en",
        current_terms_db_revision="r14", current_game_version="3.0")
    assert [c.status for c in changed] == ["stale_or_numeric_reference", "exact_fresh"]
    assert changed[0].match is not None and changed[0].match.numeric_changed is True
    assert changed[1].match is not None and changed[1].match.match_kind == "exact"

    stale = store.classify_segments_for_tm(
        segments, "en", current_terms_db_revision="r15", current_game_version="3.0")
    assert [c.status for c in stale] == ["stale_or_numeric_reference", "stale_or_numeric_reference"]
    assert stale[0].match is not None
    assert "terms_revision_changed" in stale[0].match.stale_reasons

    unmatched = store.classify_segments_for_tm(["没有见过的段落"], "en")
    assert unmatched[0].status == "unmatched" and unmatched[0].match is None


def test_classification_accepts_explicit_context_and_normalized_references(store):
    store.add("A B", "translated", "en", next_source="C")
    classified = store.classify_segments_for_tm(
        [{"source": "A\nB", "prev_source": None, "next_source": "C"}], "en")
    # A mapping names its own context; the whitespace difference is only a reference.
    assert classified[0].status == "stale_or_numeric_reference"
    assert classified[0].match is not None
    assert classified[0].match.match_kind == "normalized_exact"
    with pytest.raises(tm.TmError):
        store.classify_segments_for_tm([42], "en")
    with pytest.raises(tm.TmError):
        store.classify_segments_for_tm(["   "], "en")
    with pytest.raises(tm.TmError):
        store.classify_segments_for_tm(["ok"], "fr")


# -- input validation --------------------------------------------------------


def test_the_store_validates_every_value_before_writing(store):
    bad_calls = [
        ({"source_text": "", "target_text": "b", "direction": "en"}, "tm_invalid_content"),
        ({"source_text": "   ", "target_text": "b", "direction": "en"}, "tm_invalid_content"),
        ({"source_text": "a", "target_text": "   ", "direction": "en"}, "tm_invalid_content"),
        ({"source_text": "a", "target_text": "b", "direction": "fr"}, "tm_invalid_content"),
        ({"source_text": "a" * (tm.SOURCE_SCALARS[1] + 1), "target_text": "b", "direction": "en"},
         "tm_invalid_content"),
        ({"source_text": "a", "target_text": "b", "direction": "en", "note": "n" * (tm.NOTE_SCALARS[1] + 1)},
         "tm_invalid_content"),
        ({"source_text": "a", "target_text": "b", "direction": "en", "terms_db_revision": ""}, "tm_invalid_content"),
        ({"source_text": "a", "target_text": "b", "direction": "en", "game_version": "g" * 129},
         "tm_invalid_content"),
        ({"source_text": "a", "target_text": "b", "direction": "en", "prev_source": "x" * 2001},
         "tm_invalid_content"),
        ({"source_text": "a\x00b", "target_text": "b", "direction": "en"}, "tm_nul"),
        ({"source_text": "a\ud800b", "target_text": "b", "direction": "en"}, "tm_surrogate"),
        ({"source_text": "a", "target_text": "b", "direction": "en", "origin": "draft"}, "tm_unconfirmed_origin"),
    ]
    for kwargs, code in bad_calls:
        with pytest.raises(tm.TmError) as caught:
            store.add(**kwargs)
        assert caught.value.code == code
    assert len(store) == 0

    with pytest.raises(tm.TmError):
        store.lookup_segment("", "en")
    with pytest.raises(tm.TmError):
        store.lookup_segment("a", "en", current_terms_db_revision="")
    with pytest.raises(tm.TmError):
        store.lookup_segment("a", "en", current_game_version="g\x00")
    with pytest.raises(tm.TmError):
        store.lookup_segment("a", "en", limit=True)


# -- a foreign or newer file -------------------------------------------------


def test_a_file_that_is_not_a_translation_memory_is_refused_and_left_alone(tmp_path):
    path = tmp_path / "foreign.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE other (value TEXT)")
    connection.execute("INSERT INTO other VALUES ('keep me')")
    connection.commit()
    connection.close()
    before = path.read_bytes()

    store = tm.TranslationMemory(path)
    assert not store.usable and isinstance(store.error, tm.TmError)
    assert store.error.code == "tm_schema_mismatch"
    assert len(store) == 0 and store.entries() == [] and store.lookup_segment("a", "en") == []
    with pytest.raises(tm.TmError):
        store.add("a", "b", "en")
    with pytest.raises(tm.TmError):
        store.clear()
    assert path.read_bytes() == before

    connection = sqlite3.connect(path)
    try:
        assert connection.execute("SELECT value FROM other").fetchone()[0] == "keep me"
    finally:
        connection.close()


def test_a_newer_schema_version_is_refused_rather_than_written_into(tmp_path):
    path = tmp_path / "tm.sqlite3"
    store = tm.TranslationMemory(path, clock=lambda: STAMP)
    store.add("a", "b", "en")
    connection = sqlite3.connect(path)
    connection.execute("UPDATE tm_schema SET value = '2' WHERE key = 'schema_version'")
    connection.commit()
    connection.close()
    newer = tm.TranslationMemory(path)
    assert not newer.usable and newer.error is not None
    assert newer.error.code == "tm_schema_mismatch"


# -- portable JSON -----------------------------------------------------------


def test_json_round_trip_is_canonical_and_reimportable(tmp_path):
    source = tm.TranslationMemory(tmp_path / "a.sqlite3", clock=lambda: STAMP)
    source.add("攻击力提高 20%，持续 10 秒", "ATK +20% for 10s", "en",
               next_source="另一段", terms_db_revision="r14", game_version="3.0", note="确认")
    imported = source.add("另一段", "another segment", "en", prev_source="攻击力提高 20%，持续 10 秒")
    assert imported.prev_source_hash == hashlib.sha256("攻击力提高 20%，持续 10 秒".encode()).hexdigest()
    data = source.export_tm_json().data
    parsed = tm.parse_tm_json_bytes(data)
    assert len(parsed) == 2
    assert all(entry.origin == "human_confirmed" for entry in parsed)

    target = tm.TranslationMemory(tmp_path / "b.sqlite3", clock=lambda: STAMP)
    assert target.import_tm_json_bytes(data) == tm.TmTransfer(2)
    assert target.export_tm_json().data == data
    (match,) = target.lookup_segment("攻击力提高 20%，持续 10 秒", "en", next_source="另一段")
    assert match.match_kind == "context_exact" and match.entry.note == "确认"


def test_round_trip_keeps_the_first_context_match_on_a_same_second_tie(store, tmp_path):
    for target in ("Z", "A"):
        store.add("原文", target, "en", prev_source="前文", terms_db_revision="r")

    def preferred(memory):
        hit = memory.lookup_segment("原文", "en", prev_source="前文", current_terms_db_revision="r", limit=1)[0]
        assert hit.match_kind == tm.TM_MATCH_CONTEXT_EXACT and not hit.needs_recheck
        return hit.entry.target_text

    assert preferred(store) == "Z"
    restored = tm.TranslationMemory(tmp_path / "restored.sqlite3")
    restored.import_tm_json_bytes(store.export_tm_json().data)
    assert preferred(restored) == "Z"


def test_legacy_controls_are_reported_without_changing_the_store_or_backup(store, tmp_path):
    good = _entry(source_text="valid\t\r\n", target_text=r"literal \u0001")
    bad_source = _entry(1, source_text="old\x01source")
    bad_target = _entry(2, target_text="old\x02target")
    data = _bytes(_file([good, bad_source, bad_target]))
    _refuses(data, "tm_invalid_content")
    for item in (good, bad_source, bad_target):
        store.add(item["source_text"].replace("\x01", ""), item["target_text"].replace("\x02", ""), "en")
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE tm_entries SET source_text = ? WHERE id = 2", (bad_source["source_text"],))
        db.execute("UPDATE tm_entries SET target_text = ? WHERE id = 3", (bad_target["target_text"],))
    original = store.entries()
    path = tmp_path / "backup.json"
    result = tm.export_tm_file(store, path)
    assert store.entries() == original
    assert tm.parse_tm_json_bytes(path.read_bytes()) == [tm.TmJsonEntry(**good)]
    assert result.count == 1
    assert [(s.number, s.preview) for s in result.skipped] == [(2, "old␁source"), (3, "source 2")]

    restored = tm.TranslationMemory(tmp_path / "restored.sqlite3")
    assert restored.import_tm_json_bytes(data) == result
    assert tm.parse_tm_json_bytes(restored.export_tm_json().data) == [tm.TmJsonEntry(**good)]
    with pytest.raises(tm.TmError, match="tm_invalid_content"):
        restored.add("new", "bad\x02target", "en")


def test_legacy_control_checks_keep_literal_symbols_and_escaped_backslashes_distinct(store):
    texts = ["old␁", "oldĀ", r"old\u0001", "old\x01", "old\b", "old\f", "old\x1f"]
    data = json.dumps(_file([_entry(source_text=text) for text in texts])).encode()
    result = store.import_tm_json_bytes(data)
    assert [item.number for item in result.skipped] == [4, 5, 6, 7]
    assert [e.source_text for e in tm.parse_tm_json_bytes(store.export_tm_json().data)] == texts[:3]


def test_legacy_controls_do_not_hide_other_errors_or_allow_partial_replacement(store, monkeypatch):
    saved = store.add("keep", "kept", "en")
    old = _entry(1, source_text="old\x01")
    mixed = _bytes(_file([_entry(), old]))
    for invalid in (
        mixed[:-1],
        mixed.replace(b'"note":', b'"n\\u006fte": "", "note":'),
        mixed.replace(b'"schema_version": 1', b'"schema_version": 2'),
        mixed.replace(b'"entries":', b'"extra": 1, "entries":'),
        _bytes(_file([_entry(), old, old])),
        _bytes(_file([_entry(), old | {"created_at": "yesterday"}])),
        _bytes(_file([_entry(), old | {"note": "x" * 161}])),
        _bytes(_file([_entry(), old | {"origin": "machine_translated"}])),
        _bytes(_file([_entry(), old | {"target_text": "bad\x00"}])),
        _bytes(_file([_entry(), old | {"target_text": "bad\x7f"}])),
        _bytes(_file([_entry(), old, _entry(2, direction="fr")])),
    ):
        with pytest.raises(tm.TmError):
            store.import_tm_json_bytes(invalid)
    with pytest.raises(tm.TmError):
        store.import_tm_json_bytes(mixed, replace=True)
    monkeypatch.setattr(tm, "MAX_TM_BYTES", len(mixed))
    for oversized in (mixed, mixed + b" "):  # canonical size and raw size
        with pytest.raises(tm.TmError, match="tm_too_large"):
            store.import_tm_json_bytes(oversized)
    assert store.entries() == [saved]


def test_the_exported_keys_and_order_are_the_format(tmp_path):
    store = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    store.add("a", "b", "en")
    payload = json.loads(store.export_tm_json().data)
    assert list(payload) == ["format", "schema_version", "exported_at", "entries"]
    assert list(payload["entries"][0]) == [
        "direction", "source_text", "target_text", "prev_source_hash", "next_source_hash",
        "origin", "terms_db_revision", "game_version", "note", "use_count", "created_at", "updated_at",
    ]
    assert payload["format"] == tm.TM_FORMAT and payload["schema_version"] == 1


def test_writes_preserve_a_complete_portable_memory(store, monkeypatch):
    entry = _entry(terms_db_revision="A", game_version="1", use_count=2_147_483_647)
    store.import_tm_json_bytes(_bytes(_file([entry])))
    stored = store.add("source 0", "target 0", "en", terms_db_revision="B")
    assert (stored.terms_db_revision, stored.game_version, stored.use_count) == ("B", None, 2_147_483_647)
    store.import_tm_json_bytes(_bytes(_file([entry])))
    before = store.export_tm_json().data
    (saved,) = tm.parse_tm_json_bytes(before)
    assert (saved.terms_db_revision, saved.game_version) == ("B", None)

    # An exact fit is writable. Even a one-byte increase must roll back,
    # including compact imports whose canonical indentation takes more room.
    monkeypatch.setattr(tm, "MAX_TM_BYTES", len(before))
    store.add("source 0", "target 0", "en")
    with pytest.raises(tm.TmError, match="tm_too_large"):
        store.add("source 0", "target 0", "en", note="a")
    with pytest.raises(tm.TmError, match="tm_too_large"):
        store.update(stored.id, "source 0", "target 0", "en", terms_db_revision="B", note="中")
    with pytest.raises(tm.TmError, match="tm_too_large"):
        store.add("new", "translation", "en")
    for replace in (False, True):
        with pytest.raises(tm.TmError, match="tm_too_large"):
            store.import_tm_json_bytes(_bytes(_file([_entry(1, note="中" * 8)])), replace=replace)
    assert store.export_tm_json().data == before

    # A legacy oversized database stays readable and can be reduced explicitly.
    monkeypatch.setattr(tm, "MAX_TM_BYTES", len(before) - 1)
    with pytest.raises(tm.TmError, match="tm_too_large"):
        store.export_tm_json()
    assert store.entries() == [stored]
    store.remove(stored.id)
    assert tm.parse_tm_json_bytes(store.export_tm_json().data) == []


def test_a_second_import_merges_without_doubling_or_losing_provenance(tmp_path):
    source = tm.TranslationMemory(tmp_path / "a.sqlite3", clock=lambda: STAMP)
    source.add("主C", "main DPS", "en", terms_db_revision="r14", note="人工")
    data = source.export_tm_json().data

    target = tm.TranslationMemory(tmp_path / "b.sqlite3", clock=lambda: STAMP)
    target.add("主C", "main DPS", "en", origin="imported_confirmed", game_version="3.0")
    target.import_tm_json_bytes(data)
    target.import_tm_json_bytes(data)
    (entry,) = target.entries()
    assert len(target) == 1
    assert entry.origin == "human_confirmed"  # never downgraded
    assert entry.use_count == 1  # merging is not a use
    # The imported revision was never confirmed against the local game.
    assert entry.terms_db_revision == "r14" and entry.game_version is None
    assert entry.note == "人工"

    exported = json.loads(target.export_tm_json().data)
    assert exported["entries"][0]["origin"] == "human_confirmed"
    assert exported["entries"][0]["use_count"] == 1


def test_importing_the_same_file_into_a_replaced_memory_is_stable(tmp_path):
    source = tm.TranslationMemory(tmp_path / "a.sqlite3", clock=lambda: STAMP)
    for index in range(3):
        source.add(f"source {index}", f"target {index}", "en")
    data = source.export_tm_json().data
    target = tm.TranslationMemory(tmp_path / "b.sqlite3", clock=lambda: STAMP)
    assert target.import_tm_json_bytes(data, replace=True) == tm.TmTransfer(3)
    first = target.export_tm_json().data
    target.import_tm_json_bytes(data, replace=True)
    assert target.export_tm_json().data == first


# -- strict JSON refusals ----------------------------------------------------


def _refuses(data: bytes, code: str) -> None:
    assert code in tm.TM_ERROR_CODES
    with pytest.raises(tm.TmError) as caught:
        tm.parse_tm_json_bytes(data)
    assert caught.value.code == code


def test_the_strict_reader_refuses_what_the_format_does_not_allow():
    _refuses(b"", "tm_not_json")
    _refuses(b"{", "tm_not_json")
    _refuses(b"\xff\xfe\x00", "tm_not_json")
    _refuses(b"\xef\xbb\xbf" + _bytes(_file()), "tm_not_json")  # a BOM is not UTF-8 text
    _refuses(_bytes(_file()) + b" trailing", "tm_not_json")
    _refuses(_bytes(_file()) + b"\x00", "tm_nul")
    _refuses(b'{"format": "wuwaterm-tm-v1", "format": "wuwaterm-tm-v1"}', "tm_duplicate_key")
    _refuses(b'{"__proto__": 1, "format": "wuwaterm-tm-v1"}', "tm_forbidden_key")
    _refuses(b'{"constructor": 1}', "tm_forbidden_key")
    _refuses(b'{"format": NaN}', "tm_non_finite")
    _refuses(b'{"format": -Infinity}', "tm_non_finite")
    _refuses(b'{"entries": 1e400}', "tm_non_finite")
    _refuses(_bytes(_file([_entry(source_text="a\u0000b")])), "tm_nul")
    lone = json.dumps(_file([_entry(source_text="a\ud800b")]), ensure_ascii=True).encode("utf-8")
    _refuses(lone, "tm_surrogate")
    _refuses(_bytes(_file([_entry(origin="machine_translated")])), "tm_unconfirmed_origin")
    _refuses(_bytes(_file([_entry(origin="draft")])), "tm_unconfirmed_origin")
    _refuses(_bytes(_file([_entry(extra="unknown")])), "tm_invalid_content")
    missing = _entry()
    del missing["note"]
    _refuses(_bytes(_file([missing])), "tm_invalid_content")
    _refuses(_bytes(_file(schema_version=2)), "tm_invalid_content")
    _refuses(_bytes(_file(schema_version=True)), "tm_invalid_content")
    _refuses(_bytes(_file(format="wuwaterm-tm-v2")), "tm_invalid_content")
    _refuses(_bytes(_file(exported_at="2026-11-27 00:00:00")), "tm_invalid_content")
    not_a_list = _file()
    not_a_list["entries"] = {}
    _refuses(_bytes(not_a_list), "tm_invalid_content")
    _refuses(_bytes(_file([_entry(direction="fr")])), "tm_invalid_content")
    _refuses(_bytes(_file([_entry(source_text="")])), "tm_invalid_content")
    _refuses(_bytes(_file([_entry(target_text="   ")])), "tm_invalid_content")
    _refuses(_bytes(_file([_entry(note="n" * 161)])), "tm_invalid_content")
    _refuses(_bytes(_file([_entry(prev_source_hash="A" * 64)])), "tm_invalid_content")
    _refuses(_bytes(_file([_entry(use_count=-1)])), "tm_invalid_content")
    _refuses(_bytes(_file([_entry(use_count=True)])), "tm_invalid_content")
    _refuses(_bytes(_file([_entry(created_at="yesterday")])), "tm_invalid_content")
    _refuses(_bytes(_file([_entry(), _entry()])), "tm_invalid_content")  # duplicate candidate


def test_the_size_and_entry_limits_are_refused_before_anything_is_read_or_written():
    _refuses(b"x" * (tm.MAX_TM_BYTES + 1), "tm_too_large")
    too_many = _bytes(_file([_entry(index) for index in range(tm.MAX_TM_ENTRIES + 1)]))
    assert len(too_many) < tm.MAX_TM_BYTES
    _refuses(too_many, "tm_too_many_entries")


def test_a_refused_import_changes_nothing(tmp_path):
    store = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    store.add("保留", "kept", "en")
    before = store.export_tm_json().data
    for data, code in (
        (_bytes(_file([_entry(origin="machine_translated")])), "tm_unconfirmed_origin"),
        (b"not json", "tm_not_json"),
        (_bytes(_file([_entry(), _entry()])), "tm_invalid_content"),
    ):
        with pytest.raises(tm.TmError) as caught:
            store.import_tm_json_bytes(data)
        assert caught.value.code == code
        assert store.export_tm_json().data == before


def test_a_file_over_the_limit_from_disk_is_refused_without_being_loaded_whole(tmp_path):
    path = tmp_path / "huge.json"
    path.write_bytes(b"x" * (tm.MAX_TM_BYTES + 1))
    assert len(tm.read_tm_file_bytes(path)) == tm.MAX_TM_BYTES + 1
    store = tm.TranslationMemory(tmp_path / "tm.sqlite3")
    with pytest.raises(tm.TmError) as caught:
        store.import_tm_json_bytes(tm.read_tm_file_bytes(path))
    assert caught.value.code == "tm_too_large"


# -- the boundaries ----------------------------------------------------------


_NETWORK_AND_SECRET_MODULES = frozenset({
    "socket", "ssl", "http", "urllib", "urllib3", "httpx", "requests", "keyring", "PySide6",
})
_FORBIDDEN_LOCAL_MODULES = frozenset({"manuscript", "credentials", "api"})


def _imported_modules(path: Path) -> tuple[set[str], set[str]]:
    """Top-level names imported absolutely, and relatively, in one file.

    The top-level name is what a refusal must compare: ``from urllib.request
    import ...`` imports ``urllib`` and ``from PySide6.QtWidgets import ...``
    imports ``PySide6``. ``node.level`` separates a local import from an
    absolute one with the same spelling.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    absolute: set[str] = set()
    relative: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            absolute.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                module = node.module or (node.names[0].name if node.names else None)
                if module:
                    relative.add(module.split(".")[0])
            elif node.module:
                absolute.add(node.module.split(".")[0])
    return absolute, relative


def test_the_import_boundary_helper_sees_top_level_and_relative_imports(tmp_path):
    sample = tmp_path / "sample.py"
    sample.write_text(
        "import os\n"
        "import urllib.request\n"
        "from PySide6.QtWidgets import QWidget\n"
        "from . import manuscript\n"
        "from .credentials import load\n",
        encoding="utf-8",
    )
    absolute, relative = _imported_modules(sample)
    assert "urllib" in absolute and "PySide6" in absolute
    assert relative == {"manuscript", "credentials"}
    # The same intersections the boundary test applies: these would be refused.
    assert absolute & _NETWORK_AND_SECRET_MODULES
    assert relative & _FORBIDDEN_LOCAL_MODULES


def test_the_engine_imports_no_network_credential_manuscript_or_qt_code():
    absolute, relative = _imported_modules(SRC / "translation_memory.py")
    assert not absolute & _NETWORK_AND_SECRET_MODULES, absolute & _NETWORK_AND_SECRET_MODULES
    assert not absolute & _FORBIDDEN_LOCAL_MODULES, absolute & _FORBIDDEN_LOCAL_MODULES
    assert relative == {"config", "file_io"}
    imports, local = _imported_modules(SRC / "file_io.py")
    assert not local and imports <= {"os", "pathlib", "contextlib", "typing"}


def test_storing_matching_and_moving_a_memory_open_no_connection(tmp_path, monkeypatch):
    def refuse(*_args, **_kwargs):
        pytest.fail("the translation memory tried to reach the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    store = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    store.add("主C", "main DPS", "en")
    store.lookup_segment("主C", "en")
    store.classify_segments_for_tm(["主C"], "en")
    out = tmp_path / "out.json"
    tm.export_tm_file(store, out)
    other = tm.TranslationMemory(tmp_path / "other.sqlite3")
    other.import_tm_json_bytes(tm.read_tm_file_bytes(out))
    assert len(other) == 1


def test_a_numbered_template_cannot_make_rank_three_unbounded(tmp_path):
    store = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    entries = [
        _entry(
            index,
            source_text=f"攻击力提高 {index}，持续 10 秒",
            target_text=f"ATK +{index} for 10s",
            use_count=index + 1,
        )
        for index in range(300)
    ]
    store.import_tm_json_bytes(_bytes(_file(entries)))
    matches = store.lookup_segment("攻击力提高 999，持续 10 秒", "en", limit=5)
    assert [m.match_kind for m in matches] == ["numeric_variant"] * 5
    # The cap keeps the most-used candidates, not the first row SQLite meets.
    assert [m.entry.use_count for m in matches] == sorted(
        (m.entry.use_count for m in matches), reverse=True)
    assert "攻击力提高 299，持续 10 秒" == matches[0].entry.source_text


def test_first_write_is_atomic_and_recovers_only_empty_legacy_tables(store, monkeypatch):
    # Fail after DDL and metadata, before the first entry can commit.
    with monkeypatch.context() as patch:
        patch.setattr(tm, "MAX_TM_ENTRIES", 0)
        with pytest.raises(tm.TmError, match="tm_too_many_entries"):
            store.add("a", "b", "en")
    connection = sqlite3.connect(store.path)
    try:
        assert not connection.execute("SELECT name FROM sqlite_master").fetchall()
        connection.execute(tm._SCHEMA_TABLE)
        connection.execute(tm._ENTRIES_TABLE)
        connection.execute(tm._CANDIDATE_INDEX)
        connection.execute(tm._NORM_INDEX)
        connection.execute(tm._MASK_INDEX)
        recovered = tm.TranslationMemory(store.path)
        assert recovered.usable
        recovered.add("a", "b", "en")
        connection.execute("DELETE FROM tm_schema")
        connection.commit()
        assert not tm.TranslationMemory(store.path).usable
        assert connection.execute("SELECT target_text FROM tm_entries").fetchall() == [("b",)]
    finally:
        connection.close()


def test_capacity_read_already_holds_the_writer_lock(store, monkeypatch):
    store.add("a", "b", "en")
    other = sqlite3.connect(store.path, timeout=0)
    connect = store._connect
    locked = []

    def observe(sql):
        if sql.startswith("SELECT COUNT(*) FROM tm_entries"):
            try:
                other.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                locked.append(exc.sqlite_errorcode)
            else:
                other.rollback()

    def traced():
        connection = connect()
        connection.set_trace_callback(observe)
        return connection

    try:
        monkeypatch.setattr(store, "_connect", traced)
        store.add("c", "d", "en")
        assert locked == [sqlite3.SQLITE_BUSY]
    finally:
        other.close()


def test_an_empty_file_is_initialised_rather_than_failing_every_query(tmp_path):
    path = tmp_path / "tm.sqlite3"
    path.touch()
    store = tm.TranslationMemory(path, clock=lambda: STAMP)
    assert store.usable and len(store) == 0 and store.entries() == []
    store.add("a", "b", "en")
    assert len(store) == 1


# -- one pass, one connection -------------------------------------------------


def test_a_manuscript_pass_opens_one_connection_and_classifies_every_segment(tmp_path):
    store = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    entries = [
        _entry(index, source_text=f"词条 {index}", target_text=f"term {index}")
        for index in range(300)
    ]
    store.import_tm_json_bytes(_bytes(_file(entries)))
    # Nine hundred segments over three hundred keys: repeats far outnumber new
    # text, so a pass reads each key once instead of once per segment.
    segments: list[str] = []
    for index in range(900):
        segments.append(f"词条 {index % 300}" if index % 3 else f"新词条 {index}")
    opened = 0
    connect = store._connect

    def counting_connect():
        nonlocal opened
        opened += 1
        return connect()

    store._connect = counting_connect
    classified = store.classify_segments_for_tm(segments, "en")
    store._connect = connect
    # One connection answers the whole pass, not one per segment.
    assert opened == 1, opened
    assert [c.index for c in classified] == list(range(len(segments)))
    assert [c.source for c in classified] == segments
    assert [bool(c.match) for c in classified] == [bool(index % 3) for index in range(900)]
    # Each segment still names its own source, not the one a read cached for a
    # different segment of the same pass.
    assert all(c.match.entry.source_text == "词条 " + c.source[3:] for c in classified if c.match)


def test_a_pass_answers_a_repeated_segment_the_same_way_every_time(tmp_path):
    store = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    entries = [
        _entry(index, source_text="同一句", target_text=f"target {index}",
               prev_source_hash=hashlib.sha256(f"around {index % 4}".encode()).hexdigest(),
               terms_db_revision="r14" if index % 2 else "r13",
               use_count=index % 5 + 1,
               updated_at=THIRD if index % 7 == 0 else STAMP)
        for index in range(24)
    ]
    entries.append(_entry(99, source_text="另一句", target_text="another"))
    store.import_tm_json_bytes(_bytes(_file(entries)))
    # Mappings state their whole context, so a segment cannot borrow one from
    # where it happens to sit in the list: the same segment must get the same
    # answer wherever it repeats.
    pattern: list[dict] = [
        {"source": "同一句", "prev_source": "around 1"},
        {"source": "同一句", "prev_source": "around 2", "next_source": "另一句"},
        {"source": "同一句", "prev_unhashable": True, "next_source": "另一句"},
        {"source": "同一句", "prev_source": None, "next_source": None},
        {"source": "没有的句子"},
        {"source": "另一句"},
    ]
    repeats = 90  # 540 segments, enough that every key is asked for many times
    classified = store.classify_segments_for_tm(
        pattern * repeats, "en", current_terms_db_revision="r14")
    assert len(classified) == len(pattern) * repeats
    first = classified[:len(pattern)]
    for repeat in range(repeats):
        window = classified[repeat * len(pattern):(repeat + 1) * len(pattern)]
        assert window == [
            tm.TmSegmentClassification(index=repeat * len(pattern) + offset, source=item.source,
                                       status=item.status, match=item.match)
            for offset, item in enumerate(first)
        ]


# -- few-shot references for user-memory-context-v1 --------------------------


def test_few_shot_references_prefer_exact_then_masked_then_similar(store):
    store.add("打开宝箱获得奖励", "Open the chest to claim the reward", "en")
    store.add("请打开宝箱获得奖励", "Please open the chest to claim the reward", "en")
    store.add("打开宝箱获得奖励啦朋友们", "Open the chest and claim the reward, friends!", "en")
    store.add("击败敌人获得经验值", "Defeat enemies to gain EXP", "en")
    refs = store.few_shot_batch(["打开宝箱获得奖励"], "en", None, None)[0]
    # Exact first, then genuinely-similar candidates (Jaccard >= 0.35) ordered
    # by descending similarity — the two similars score differently (a short
    # shared prefix vs a much longer shared stem) so the order is observable;
    # the unrelated confirmed pair never appears.
    assert [ref["source"] for ref in refs] == [
        "打开宝箱获得奖励",
        "请打开宝箱获得奖励",
        "打开宝箱获得奖励啦朋友们",
    ]
    assert [ref["match_kind"] for ref in refs] == ["normalized", "similar", "similar"]


def test_few_shot_references_mask_numbers_and_skip_known_stale(store):
    store.add("获得100经验值", "Gain 100 EXP", "en", terms_db_revision="r-old")
    store.add("获得200经验值", "Gain 200 EXP", "en", terms_db_revision="r-new")
    refs = store.few_shot_batch(["获得300经验值"], "en", "r-new", None)[0]
    assert refs == [
        {"source": "获得200经验值", "target": "Gain 200 EXP", "match_kind": "masked"}
    ]


def test_few_shot_references_respect_direction_and_wire_caps(store):
    store.add("同一句", "Same sentence", "en")
    store.add("同一句", "同一句的中文目标", "zh")
    long_target = "目" * 500
    store.add("同一句啊", long_target, "en")
    refs = store.few_shot_batch(["同一句"], "en", None, None)[0]
    assert refs == [
        {"source": "同一句", "target": "Same sentence", "match_kind": "normalized"}
    ]
    assert store.few_shot_batch(["完全无关的内容啊"], "en", None, None)[0] == []


def test_few_shot_reads_own_and_other_connection_writes(tmp_path):
    path = tmp_path / "tm.sqlite3"
    store = tm.TranslationMemory(path, clock=lambda: STAMP)
    store.add("打开宝箱获得奖励", "Open the chest to claim the reward", "en")
    assert store.few_shot_batch(["打开宝箱获得奖励"], "en", None, None)[0]

    other = tm.TranslationMemory(path, clock=lambda: STAMP)
    with store._read_connection() as held:
        assert held is not None  # second reader stays open across the writes
        other.add("新的已确认句", "A brand-new confirmed line", "en")
        refs = store.few_shot_batch(["新的已确认句"], "en", None, None)[0]
        assert refs == [{"source": "新的已确认句", "target": "A brand-new confirmed line", "match_kind": "normalized"}]
        other.clear()
        assert store.few_shot_batch(["打开宝箱获得奖励"], "en", None, None)[0] == []

    store.add("又一句确认译文", "Another confirmed line", "en")
    refs = store.few_shot_batch(["又一句确认译文"], "en", None, None)[0]
    assert refs and refs[0]["target"] == "Another confirmed line"


def test_legacy_multi_paragraph_entries_match_per_paragraph_without_mutating_db(store):
    """Legacy multi-paragraph / multi-line TM rows remain queryable per paragraph
    (including cross-chunk boundary context) without splitting or inflating SQLite rows."""
    chunk1_s = "第一段。\n\n第二段。"
    chunk1_t = "Para 1.\n\nPara 2."
    chunk2_s = "第三段。\n\n第四段。"
    chunk2_t = "Para 3.\n\nPara 4."
    store.add(chunk1_s, chunk1_t, "en", prev_source=None, next_source=chunk2_s,
              origin="human_confirmed", terms_db_revision="r14")
    store.add(chunk2_s, chunk2_t, "en", prev_source=chunk1_s, next_source=None,
              origin="human_confirmed", terms_db_revision="r14")
    store.add("甲行\n乙行", "Line A\nLine B", "en",
              origin="human_confirmed", terms_db_revision="r14")
    assert len(store) == 3

    # Individual paragraphs match with exact context across the legacy chunk boundary.
    classified = store.classify_segments_for_tm(
        ["第一段。", "第二段。", "第三段。", "第四段。"],
        "en",
        current_terms_db_revision="r14",
    )
    assert [c.status for c in classified] == [tm.TM_STATUS_CONTEXT_EXACT_FRESH] * 4
    assert [c.match.entry.target_text for c in classified] == [
        "Para 1.", "Para 2.", "Para 3.", "Para 4.",
    ]

    # Single-newline legacy entries also split cleanly by line.
    line_hits = store.lookup_segment("乙行", "en", prev_source="甲行", next_source=None)
    assert line_hits and line_hits[0].entry.target_text == "Line B"

    # SQLite row count was never mutated; a real single-paragraph row ranks first on ties.
    assert len(store) == 3
    store.add("第二段。", "Para 2 fresh.", "en", prev_source="第一段。", next_source="第三段。",
              origin="human_confirmed", terms_db_revision="r14")
    hits = store.lookup_segment("第二段。", "en", prev_source="第一段。", next_source="第三段。")
    assert hits[0].entry.target_text == "Para 2 fresh."
    assert len(store) == 4


def test_confirm_never_combines_a_new_game_with_an_old_revision(store):
    store.add("甲", "A", "en", terms_db_revision="r1", game_version="1")
    kept = store.add("甲", "A", "en", game_version=None)
    assert (kept.terms_db_revision, kept.game_version) == ("r1", "1")
    changed = store.add("甲", "A", "en", game_version="2")
    assert (changed.terms_db_revision, changed.game_version) == (None, "2")
    (hit,) = store.lookup_segment("甲", "en", current_terms_db_revision="r1", current_game_version="2")
    assert hit.freshness == tm.TM_FRESHNESS_UNKNOWN


def test_native_batch_boundary_keeps_neighbours_and_positions(store):
    store.add("甲", "A", "en", prev_source="乙", terms_db_revision="r")
    texts = ["乙"] * 10_000 + ["甲"]
    classified = store.classify_segments_for_tm(texts, "en", current_terms_db_revision="r")
    assert len(classified) == len(texts)
    assert classified[-2].match is None
    assert classified[-1].status == tm.TM_STATUS_CONTEXT_EXACT_FRESH
    examples = store.few_shot_batch(texts, "en", "r", None)
    assert len(examples) == len(texts)
    assert examples[-2:] == [[], [{"source": "甲", "target": "A", "match_kind": "normalized"}]]


def test_legacy_virtual_rows_can_exceed_the_file_limit(store):
    # Each old record fits in 2,000 scalars, but their derived lines exceed
    # the kernel's 10,000-entry request cap. The exact hit is in the last batch.
    entries = [
        _entry(i, source_text="\n".join(str(n) for n in range(i, i + 250)),
               target_text="\n".join(["number"] * 250))
        for i in range(0, 10_250, 250)
    ]
    store.import_tm_json_bytes(_bytes(_file(entries)))
    hits = store.lookup_segment("0", "en", limit=1)
    assert [hit.entry.source_text for hit in hits] == ["0"]
    assert len(store) == len(entries)


def test_missing_tm_dispatch_rejects_the_native_build(monkeypatch):
    from wuwaterm_client import segmentation

    monkeypatch.delattr(tm._kernel, "tm_dispatch")
    with pytest.raises(RuntimeError, match="tm_dispatch"):
        segmentation.verify_native_kernel()


def test_unusable_neighbour_does_not_drop_other_matches_or_certify_a_boundary(store):
    store.add("乙", "B", "en", next_source="丙", terms_db_revision="r")
    results = tm.classify_manuscript(store, ["\x01", "乙", "丙"], "en", "r", None)
    assert results[0] is None
    assert results[1].status == tm.TM_STATUS_EXACT_FRESH
    assert results[2].status == tm.TM_STATUS_UNMATCHED


@contextmanager
def _trace_sql(fragment):
    statements = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(lambda sql: statements.append(sql) if fragment in sql else None)
        return db

    with patch.object(sqlite3, "connect", traced):
        yield statements


def test_single_line_writes_preserve_empty_legacy_cache_and_push_down_limit(store):
    """Single-line writes keep an empty legacy cache valid, the partial index serves
    multiline lookups without a table scan, and entries(limit=N) pushes LIMIT to SQLite."""
    for i in range(10):
        store.add(f"原文{i}", f"Target {i}", "en", origin="human_confirmed")

    # Warm lookup: empty legacy cache is populated.
    count_out: list[int] = []
    hits = store.lookup_segment("原文0", "en", count_out=count_out)
    assert count_out == [10] and hits and hits[0].entry.target_text == "Target 0"
    assert store._legacy_split_cache is not None and store._legacy_split_cache[1] == []

    # Verify the partial index exists and SQLite uses it for the legacy query.
    with store._read_connection() as conn:
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM tm_entries WHERE direction = ?"
            " AND instr(source_text, char(10)) > 0 AND instr(target_text, char(10)) > 0"
            " ORDER BY use_count DESC, updated_at DESC, id DESC",
            ("en",),
        ).fetchall()
    assert any("tm_entries_multiline" in str(row[-1]) for row in plan), plan

    # Single-line add/update/remove preserve the empty legacy cache without rescanning.
    added = store.add("原文10", "Target 10", "en", origin="human_confirmed")
    assert store._legacy_split_cache is not None and store._legacy_split_cache[1] == []
    store.update(added.id, "原文10", "Target 10 edited", "en", origin="human_confirmed")
    assert store._legacy_split_cache is not None and store._legacy_split_cache[1] == []
    store.remove(added.id)
    assert store._legacy_split_cache is not None and store._legacy_split_cache[1] == []

    # Multiline add invalidates the empty legacy cache and is found immediately.
    store.add("甲段\n乙段", "Para A\nPara B", "en", origin="human_confirmed")
    assert store._legacy_split_cache is None
    virtual_hits = store.lookup_segment("乙段", "en", prev_source="甲段")
    assert virtual_hits and virtual_hits[0].entry.target_text == "Para B"

    # entries(limit=3) without query pushes LIMIT down to SQLite.
    with _trace_sql("FROM tm_entries") as seen_sql:
        assert len(store.entries(limit=3)) == 3
    assert any(sql.endswith("LIMIT 3") for sql in seen_sql)


# -- SQLite FTS5 trigram index & guardrails -----------------------------------


def test_legacy_db_without_fts5_migrates_in_one_transaction_and_reopens_idempotently(tmp_path, monkeypatch):
    """Opening a pre-FTS5 v1 database creates tm_fts/tm_fts_v/triggers, rebuilds
    in one transaction, switches to WAL, and reopens with zero extra writes."""
    path = tmp_path / "legacy_tm.sqlite3"
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute(tm._SCHEMA_TABLE)
        conn.execute(tm._ENTRIES_TABLE)
        conn.executemany(
            "INSERT INTO tm_schema (key, value) VALUES (?, ?)",
            [("format", tm.TM_FORMAT), ("schema_version", str(tm.TM_SCHEMA_VERSION))],
        )
        conn.execute(tm._CANDIDATE_INDEX)
        conn.execute(tm._NORM_INDEX)
        conn.execute(tm._MASK_INDEX)
        seed_rows = [
            ("打开宝箱获得奖励", "Open the chest to claim the reward", "en"),
            ("Café Résumé：黑海岸加密档案", "Café Résumé: Black Shores archive", "en"),
            ("今汐与守岸人", "Jinhsi and Shorekeeper", "en"),
        ]
        for idx, (src, tgt, direction) in enumerate(seed_rows):
            row = _entry(idx, source_text=src, target_text=tgt, direction=direction, terms_db_revision="r14")
            conn.execute(tm._INSERT, row | tm._keys(src))
        conn.commit()
    finally:
        conn.close()

    # Opening migrates automatically without altering tm_schema or tm_entries columns.
    store = tm.TranslationMemory(path, clock=lambda: STAMP)
    assert store.usable and len(store) == 3
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert dict(db.execute("SELECT key, value FROM tm_schema")) == {
            "format": "wuwaterm-tm-v1",
            "schema_version": "1",
        }
        cols = [row[1] for row in db.execute("PRAGMA table_info(tm_entries)")]
        assert cols == [
            "id", "direction", "source_text", "source_norm", "source_masked", "source_hash",
            "target_text", "prev_source_hash", "next_source_hash", "origin",
            "terms_db_revision", "game_version", "note", "use_count", "created_at", "updated_at",
        ]
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        triggers = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
        assert {"tm_fts", "tm_fts_v"} <= tables
        assert {"tm_entries_ai", "tm_entries_ad", "tm_entries_au"} <= triggers
        db.execute("INSERT INTO tm_fts(tm_fts, rank) VALUES('integrity-check', 1)")

    assert [e.source_text for e in store.entries(query="CAFÉ RÉSUMÉ")] == ["Café Résumé：黑海岸加密档案"]
    assert [e.source_text for e in store.entries(query="今汐")] == ["今汐与守岸人"]
    refs = store.few_shot_batch(["请打开宝箱获得奖励"], "en", "r14", None)[0]
    assert refs and refs[0]["source"] == "打开宝箱获得奖励"

    # Reopening a migrated DB is idempotent: no write transaction or rebuild runs.
    writes = 0
    orig_tx = tm.TranslationMemory._write_transaction

    def spy_tx(self, *args, **kwargs):
        nonlocal writes
        writes += 1
        return orig_tx(self, *args, **kwargs)

    monkeypatch.setattr(tm.TranslationMemory, "_write_transaction", spy_tx)
    reopened = tm.TranslationMemory(path, clock=lambda: STAMP)
    assert reopened.usable and writes == 0

    # If a trigger is dropped and data drifts, rank=1 integrity-check catches the
    # external-content mismatch, and reopening repairs the trigger + rebuilds.
    monkeypatch.setattr(tm.TranslationMemory, "_write_transaction", orig_tx)
    with sqlite3.connect(path) as db:
        db.execute("DROP TRIGGER tm_entries_au")
        db.execute("UPDATE tm_entries SET source_text = '修复后的文本段落' WHERE id = 1")
        db.commit()
        with pytest.raises(sqlite3.DatabaseError):
            db.execute("INSERT INTO tm_fts(tm_fts, rank) VALUES('integrity-check', 1)")
    repaired = tm.TranslationMemory(path, clock=lambda: STAMP)
    assert repaired.usable
    assert [e.source_text for e in repaired.entries(query="修复后的文本")] == ["修复后的文本段落"]
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO tm_fts(tm_fts, rank) VALUES('integrity-check', 1)")


def test_concordance_fts5_cross_join_unicode_short_queries_and_false_positive_filtering(store):
    store.add("今汐在黑海岸整理档案", "Jinhsi organizes archives at Black Shores", "en")
    store.add("声骸强化成功", "Echo tuning succeeded", "en")
    store.add("Café Résumé：黑海岸加密报告", "Café Résumé: Black Shores report", "en")
    store.add("Über-Resonance 能量协议", "Über-Resonance energy protocol", "en")
    store.add("abc---def", "non-adjacent trigrams", "en")
    store.add("abc", "def", "en")
    store.add("abcdef", "true contiguous match", "en")
    store.add("Éclair", "pastry", "en")
    store.add('foo:bar*baz "quoted" NOT OR AND', "special syntax target", "en")

    # < 3 char Chinese, ASCII, and cased non-ASCII short queries.
    assert [e.source_text for e in store.entries(query="今汐")] == ["今汐在黑海岸整理档案"]
    assert [e.source_text for e in store.entries(query="声骸")] == ["声骸强化成功"]
    assert [e.source_text for e in store.entries(query="汐")] == ["今汐在黑海岸整理档案"]
    assert [e.source_text for e in store.entries(query="éc")] == ["Éclair"]

    # 3+ char Unicode case-insensitive queries (both source and target).
    assert [e.source_text for e in store.entries(query="CAFÉ RÉSUMÉ")] == ["Café Résumé：黑海岸加密报告"]
    assert [e.source_text for e in store.entries(query="über-resonance")] == ["Über-Resonance 能量协议"]
    assert [e.source_text for e in store.entries(query="JINHSI")] == ["今汐在黑海岸整理档案"]

    # Capture the actual production SQL executed by entries(query=...) and assert
    # its EXPLAIN QUERY PLAN drives from tm_fts (CROSS JOIN guardrail 2) — BOTH
    # for CJK ("黑海岸") AND for plain English ("Black Shores") even while the
    # store contains a few special-casefold rows like "Café Résumé".
    with _trace_sql("tm_fts MATCH") as traced_fts_sql:
        hits = store.entries(query="黑海岸", direction="en")
        en_hits = store.entries(query="Black Shores", direction="en")
    assert {e.source_text for e in hits} == {
        "今汐在黑海岸整理档案",
        "Café Résumé：黑海岸加密报告",
    }
    assert {e.source_text for e in en_hits} == {
        "今汐在黑海岸整理档案",
        "Café Résumé：黑海岸加密报告",
    }
    assert len(traced_fts_sql) >= 2, f"expected both CJK and plain-ASCII queries to use tm_fts: {traced_fts_sql}"
    with store._read_connection() as conn:
        for captured_sql in traced_fts_sql:
            plan = conn.execute("EXPLAIN QUERY PLAN " + captured_sql).fetchall()
            scans = [row[-1] for row in plan if row[-1].startswith(("SCAN ", "SEARCH "))]
            assert "VIRTUAL TABLE" in scans[0] and "INTEGER PRIMARY KEY" in scans[1], plan

    # detail='column' false-positive filtering: neither non-adjacent trigrams in one
    # column nor trigrams split across source/target may match "abcdef".
    assert [e.source_text for e in store.entries(query="abcdef")] == ["abcdef"]

    # FTS5 operator characters and quotes are safely escaped.
    for query in ("foo:bar*baz", '"quoted"', "NOT OR AND"):
        assert [e.target_text for e in store.entries(query=query)] == ["special syntax target"]


def _manager_ids(store, query, direction=None):
    with closing(tm.ManagerRows(store)) as rows:
        head = []
        count, total, _ = rows.load(query, direction, None, lambda: False, head.extend)
        assert total == len(store)
        ids = [r["id"] for start in range(0, count, rows.PAGE) for r in rows.page(start)]
        assert len(ids) == count and ids[:len(head)] == [r["id"] for r in head]
        return ids


def test_manager_preview_matches_trimmed_query_and_releases_failed_snapshot(store):
    first = store.add("k one", "甲", "en")
    second = store.add("K2", "乙", "en")
    for query in ("k ", " "):
        assert _manager_ids(store, query) == [second.id, first.id]

    def fail_preview(page):
        raise ValueError("preview failed")

    rows = tm.ManagerRows(store)
    with pytest.raises(ValueError, match="preview failed"):
        rows.load("", None, None, lambda: False, fail_preview)
    assert rows.db is None
    assert rows.page(0) == [] and rows.detail(0) is None


def test_concordance_keeps_uncased_typography_out_of_unicode_fallback(store):
    text = "“共鸣解放：”……——‘’·×÷～かなカナ\n下一行"
    entry = store.add(text, "“Black Shores” — it’s open…", "en")
    # An older partial predicate cannot serve the new INDEXED BY query.
    with sqlite3.connect(store.path) as db:
        db.execute("DROP INDEX tm_entries_unicode")
        db.execute("CREATE INDEX tm_entries_unicode ON tm_entries(id) WHERE source_text GLOB '*[^ -~]*'")
    store = tm.TranslationMemory(store.path)
    with sqlite3.connect(store.path) as db:
        definition = db.execute("SELECT sql FROM sqlite_master WHERE name='tm_entries_unicode'").fetchone()[0]
        predicate = definition.split(" WHERE ", 1)[1]
        assert not db.execute(f"SELECT id FROM tm_entries INDEXED BY tm_entries_unicode WHERE {predicate}").fetchall()
    with _trace_sql("FROM tm_fts f") as statements:
        for query in ("共鸣解放：", "”……——", "かなカナ\n下"):
            assert _manager_ids(store, query) == [entry.id]
    assert len(statements) == 3
    assert all("tm_fts MATCH" in sql and "instr(" in sql and "UNION" not in sql for sql in statements)


def test_concordance_non_ascii_folding_still_finds_exceptional_rows(store):
    for source, query in (("µ", "μ"), ("Café", "CAFÉ"), ("İstanbul", "i\u0307stanbul"), ("ſong", "SONG")):
        entry = store.add(source, "译文", "en")
        assert _manager_ids(store, query) == [entry.id]


def test_concordance_special_unicode_casefold_expansions_and_limit_ordering(tmp_path):
    """Unicode full casefold expansions (ß->ss, ﬁ->fi, K->k) and non-ASCII cased
    scripts (e.g. Georgian Ა/ა) must match in both long and short queries, and
    LIMIT 1 must return the newest matching row."""
    moments = [STAMP, STAMP, STAMP, STAMP, STAMP, LATER, THIRD]
    store = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: moments.pop(0))
    strasse = store.add("Straße", "street", "en")
    upper_strasse = store.add("STRASSE", "upper ascii strasse", "en")
    store.add("ﬁle", "ligature", "en")
    store.add("Kelvin", "unit", "en")
    store.add("Აbc", "georgian capital", "en")
    older_ss = store.add("pass", "older ascii ss", "en")
    newer_ss = store.add("weiß", "newer eszett", "en")

    assert {e.source_text for e in store.entries(query="STRASSE")} == {"Straße", "STRASSE"}
    assert {e.source_text for e in store.entries(query="Straße")} == {"Straße", "STRASSE"}
    assert [e.source_text for e in store.entries(query="fi")] == ["ﬁle"]
    assert [e.source_text for e in store.entries(query="k")] == ["Kelvin"]
    assert [e.source_text for e in store.entries(query="აbc")] == ["Აbc"]
    assert [e.source_text for e in store.entries(query="Აbc")] == ["Აbc"]
    assert {e.id for e in store.entries(query="ss")} == {
        strasse.id,
        upper_strasse.id,
        older_ss.id,
        newer_ss.id,
    }
    # LIMIT 1 must be applied after casefold filtering, never returning the older ASCII row.
    assert [e.id for e in store.entries(query="ss", limit=1)] == [newer_ss.id]

    # A separate writer needs no application functions to maintain either index.
    with sqlite3.connect(store.path) as writer:
        writer.execute("UPDATE tm_entries SET target_text = 'ﬁnal' WHERE id = ?", (older_ss.id,))
        writer.commit()
        assert [e.id for e in store.entries(query="FINAL")] == [older_ss.id]
        writer.execute("UPDATE tm_entries SET target_text = 'done' WHERE id = ?", (older_ss.id,))
        writer.commit()
        assert store.entries(query="FINAL") == []


def test_few_shot_isolation_source_column_df_bigrams_and_special_casefold(store):
    # 1. Single-query vs batched call isolation + 2-char bigram recall ("好好" vs "好好好").
    store.add("好好", "Good good", "en", terms_db_revision="r1")
    single = store.few_shot_batch(["好好好"], "en", "r1", None)
    batched_res = store.few_shot_batch(["好好", "好好好"], "en", "r1", None)
    assert single[0] == [{"source": "好好", "target": "Good good", "match_kind": "similar"}]
    assert batched_res[1] == single[0]

    # 2. target_text-only rare trigrams (never appearing in source_text) must be
    # excluded by fts5vocab(tm_fts, col) WHERE col = 'source_text' so they never
    # enter the FTS5 MATCH expression (reverting to row-mode vocab fails immediately).
    store.clear()
    base_blocks = [
        "星声共鸣协议甲乙丙丁",
        "黑海岸终端核验频谱一",
        "今州城哨塔巡逻记录二",
        "残象潮汐监测报告三四",
        "鸣式能量衰减曲线五六",
        "声骸调谐稳定参数七八",
        "共鸣解放倍率统计九零",
        "变奏延奏循环测试甲乙",
    ]
    base_text = "".join(base_blocks)
    for suffix in ("。", "！", "？"):
        store.add(base_text + suffix, f"Matched target {suffix}", "en", terms_db_revision="r1")
    edits = ("倀倁", "倂倃", "倄倅", "倆倇", "倈倉", "倊個", "倌倍", "倎倏")
    query_blocks = [blk[:4] + ed + blk[6:] for blk, ed in zip(base_blocks, edits, strict=True)]
    query_text = "".join(query_blocks)
    source_trigrams = set(tm._trigrams_unique(base_text + "。！?"))
    target_only_trigrams = [t for t in tm._trigrams_unique(query_text) if t not in source_trigrams]
    assert len(target_only_trigrams) >= 32
    for idx, tok in enumerate(target_only_trigrams):
        store.add(f"无关干扰原句编号{idx:03d}", f"target-only {tok} noise", "en", terms_db_revision="r1")

    with _trace_sql("tm_fts MATCH") as traced_fts_sql:
        refs = store.few_shot_batch([query_text], "en", "r1", None)[0]
    assert len(traced_fts_sql) == 1, f"expected single FTS5 pass, got {len(traced_fts_sql)}"
    assert not any(tok in traced_fts_sql[0] for tok in target_only_trigrams), traced_fts_sql[0]
    assert len(refs) == 3
    assert {ref["source"] for ref in refs} == {base_text + "。", base_text + "！", base_text + "？"}

    # 3. Special Unicode casefold & non-ASCII scripts in few_shot: ß <-> SS,
    # Straße <-> STRASSE, and Georgian Აbc <-> აbc.
    store.clear()
    store.add("SS", "upper ss", "en", terms_db_revision="r1")
    refs_eszett = store.few_shot_batch(["ß"], "en", "r1", None)[0]
    assert refs_eszett and refs_eszett[0]["source"] == "SS"

    store.clear()
    store.add("ß", "eszett entry", "en", terms_db_revision="r1")
    refs_ss = store.few_shot_batch(["SS"], "en", "r1", None)[0]
    assert refs_ss and refs_ss[0]["source"] == "ß"

    store.add("Straße", "german street", "en", terms_db_revision="r1")
    refs_strasse = store.few_shot_batch(["STRASSE"], "en", "r1", None)[0]
    assert refs_strasse and refs_strasse[0]["source"] == "Straße"

    store.add("Აbc", "georgian capital", "en", terms_db_revision="r1")
    refs_geo = store.few_shot_batch(["აbc"], "en", "r1", None)[0]
    assert refs_geo and refs_geo[0]["source"] == "Აbc"


def test_few_shot_stratified_trigrams_prevent_rare_clause_starvation(tmp_path):
    """A rare tail clause (doc=1) or a stale r0 exact entry must not consume the
    trigram budget and starve valid r1 references in a long query."""
    query = "请立即开启黑海岸地下终端并核验频谱之后请迅速返回今州城"
    for tail_revision in ("r0", "r1"):
        store = tm.TranslationMemory(tmp_path / f"tm_{tail_revision}.sqlite3", clock=lambda: STAMP)
        store.add("请立即开启黑海岸地下终端并核验频谱。", "Open terminal A.", "en", terms_db_revision="r1")
        store.add("请立即开启黑海岸地下终端并核验频谱！", "Open terminal B.", "en", terms_db_revision="r1")
        store.add("之后请迅速返回今州城", "Then return to Jinzhou quickly.", "en", terms_db_revision=tail_revision)
        refs = store.few_shot_batch([query], "en", "r1", None)[0]
        assert [ref["source"] for ref in refs] == [
            "请立即开启黑海岸地下终端并核验频谱。",
            "请立即开启黑海岸地下终端并核验频谱！",
        ]

    # A stale r0 exact row whose source_text equals a long query with 32+ unique
    # trigrams must not crowd out valid r1 references.
    base_blocks = [
        "星声共鸣协议甲乙丙丁",
        "黑海岸终端核验频谱一",
        "今州城哨塔巡逻记录二",
        "残象潮汐监测报告三四",
        "鸣式能量衰减曲线五六",
        "声骸调谐稳定参数七八",
        "共鸣解放倍率统计九零",
        "变奏延奏循环测试甲乙",
    ]
    base_text = "".join(base_blocks)
    edits = ("倀倁", "倂倃", "倄倅", "倆倇", "倈倉", "倊個", "倌倍", "倎倏")
    long_query = "".join(blk[:4] + ed + blk[6:] for blk, ed in zip(base_blocks, edits, strict=True))
    stale_store = tm.TranslationMemory(tmp_path / "tm_stale_exact.sqlite3", clock=lambda: STAMP)
    stale_store.add(base_text + "。", "Fresh ref A", "en", terms_db_revision="r1", game_version="4.0")
    stale_store.add(base_text + "！", "Fresh ref B", "en", terms_db_revision="r1", game_version="4.0")
    stale_store.add(long_query, "Stale exact r0", "en", terms_db_revision="r0", game_version="3.0")
    refs = stale_store.few_shot_batch([long_query], "en", "r1", "4.0")[0]
    assert {ref["source"] for ref in refs} == {base_text + "。", base_text + "！"}

    # Adding a short fresh entry that matches FTS5 trigrams but falls below Rust's
    # 0.35 Jaccard threshold — PLUS 2,000 unrelated use_count=2 distractors —
    # must still recall both r1 references via FTS5 remaining-trigram batches.
    stale_store.add(long_query[:8], "Short ref", "en", terms_db_revision="r1", game_version="4.0")
    with stale_store._write_transaction() as conn:
        conn.execute("DROP TRIGGER tm_entries_ai")
        for idx in range(2_000):
            src = f"无关高频干扰条目编号{idx:04d}，用于测试回退不被挤出。"
            conn.execute(
                tm._INSERT,
                {
                    "direction": "en",
                    "source_text": src,
                    "target_text": f"Unrelated distractor {idx}",
                    "prev_source_hash": None,
                    "next_source_hash": None,
                    "origin": "human_confirmed",
                    "terms_db_revision": "r1",
                    "game_version": "4.0",
                    "note": "",
                    "use_count": 2,
                    "created_at": STAMP,
                    "updated_at": STAMP,
                    "source_hash": f"d{idx:063x}",
                    "source_norm": src,
                    "source_masked": "无关高频干扰条目编号\0，用于测试回退不被挤出。",
                },
            )
        conn.execute(tm._FTS_TRIGGER_AI)
        conn.execute("INSERT INTO tm_fts(tm_fts) VALUES('rebuild')")
    refs_with_short_and_2k = stale_store.few_shot_batch([long_query], "en", "r1", "4.0")[0]
    assert {ref["source"] for ref in refs_with_short_and_2k} == {base_text + "。", base_text + "！"}

    # Even when pass 1 hits a valid but lower-similarity fresh short entry
    # (query[:32], Jaccard ~0.394) alongside a stale r0 exact entry, one extra
    # higher-df stratified pass still recovers both higher-scoring long entries
    # (~0.584) ahead of the short hit for both limit=3 and limit=1.
    one_char_edits = ("倀", "倂", "倄", "倆", "倈", "倊", "倌", "倎")
    one_char_query = "".join(blk[:4] + ed + blk[5:] for blk, ed in zip(base_blocks, one_char_edits, strict=True))
    short_prefix = one_char_query[:32]
    low_score_store = tm.TranslationMemory(tmp_path / "tm_low_score_short.sqlite3", clock=lambda: STAMP)
    low_score_store.add(base_text + "。", "Long A", "en", terms_db_revision="r1", game_version="4.0")
    low_score_store.add(base_text + "！", "Long B", "en", terms_db_revision="r1", game_version="4.0")
    low_score_store.add(short_prefix, "Short prefix ref", "en", terms_db_revision="r1", game_version="4.0")
    low_score_store.add(one_char_query, "Stale exact r0", "en", terms_db_revision="r0", game_version="3.0")

    refs_limit3 = low_score_store.few_shot_batch([one_char_query], "en", "r1", "4.0", limit=3)[0]
    assert [ref["source"] for ref in refs_limit3] == [
        base_text + "。",
        base_text + "！",
        short_prefix,
    ]
    refs_limit1 = low_score_store.few_shot_batch([one_char_query], "en", "r1", "4.0", limit=1)[0]
    assert [ref["source"] for ref in refs_limit1] == [base_text + "。"]


def test_few_shot_chunked_dispatch_preserves_stronger_provenance_across_10k_boundary():
    """Chunking past MAX_TM_ENTRIES (10,000 -> 10,001) must keep a verified,
    higher-use row from a later chunk and never drop a short budget-fitting entry
    behind longer entries in an earlier chunk."""
    query = {
        "source": "好",
        "direction": "en",
        "current_terms_db_revision": "r1",
        "current_game_version": "4.0",
        "limit": 3,
    }
    row_a_unknown = _entry(
        0,
        source_text="好",
        target_text="A",
        prev_source_hash=hashlib.sha256(b"ctx-unknown").hexdigest(),
        terms_db_revision=None,
        game_version=None,
        use_count=1,
    )
    row_b_verified = _entry(
        1,
        source_text="好",
        target_text="B",
        terms_db_revision="r1",
        game_version="4.0",
        use_count=2,
    )
    row_x3 = _entry(
        2,
        source_text="好",
        target_text="x3",
        terms_db_revision="r1",
        game_version="4.0",
        use_count=1,
    )
    row_a_verified = _entry(
        3,
        source_text="好",
        target_text="A",
        prev_source_hash=hashlib.sha256(b"ctx-verified").hexdigest(),
        terms_db_revision="r1",
        game_version="4.0",
        use_count=10,
    )
    # Build 9,996 filler rows so total is 10,000 (single dispatch) vs 10,001 (2 chunks,
    # with row_a_verified pushed into chunk 2 while row_a_unknown sits in chunk 1).
    fillers = [
        _entry(i, source_text=f"填充无关句{i}", target_text=f"filler {i}", terms_db_revision="r1", game_version="4.0")
        for i in range(9_996)
    ]
    entries_10k = [row_a_unknown, row_b_verified, row_x3, *fillers, row_a_verified]
    assert len(entries_10k) == tm.MAX_TM_ENTRIES
    extra = _entry(9_999, source_text="填充无关句extra", target_text="filler extra", terms_db_revision="r1", game_version="4.0")
    entries_10k_plus_1 = [row_a_unknown, row_b_verified, row_x3, *fillers, extra, row_a_verified]
    assert len(entries_10k_plus_1) == tm.MAX_TM_ENTRIES + 1

    res_10k = tm.TranslationMemory._dispatch_few_shot_single(entries_10k, query)
    res_10k_plus_1 = tm.TranslationMemory._dispatch_few_shot_single(entries_10k_plus_1, query)
    assert [hit["target"] for hit in res_10k] == ["A", "B", "x3"]
    assert res_10k_plus_1 == res_10k

    # 1,200-scalar budget preservation across 10,000 -> 10,001:
    # 300-char source with A(400 chars, use=10) at the end, B(300, use=9),
    # C(300, use=8), D(1, use=7) at the start. Global budget selects A(700) + D(301);
    # pre-pruning chunk 1 with the 1,200-scalar budget would wrongly drop D behind B+C.
    src_300 = "甲" * 300
    budget_query = {
        "source": src_300,
        "direction": "en",
        "current_terms_db_revision": "r1",
        "current_game_version": "4.0",
        "limit": 3,
    }
    row_b_300 = _entry(10, source_text=src_300, target_text="B" * 300, terms_db_revision="r1", game_version="4.0", use_count=9)
    row_c_300 = _entry(11, source_text=src_300, target_text="C" * 300, terms_db_revision="r1", game_version="4.0", use_count=8)
    row_d_1 = _entry(12, source_text=src_300, target_text="D", terms_db_revision="r1", game_version="4.0", use_count=7)
    row_a_400 = _entry(13, source_text=src_300, target_text="A" * 400, terms_db_revision="r1", game_version="4.0", use_count=10)
    four_only = [row_b_300, row_c_300, row_d_1, row_a_400]
    budget_10k = [row_b_300, row_c_300, row_d_1, *fillers, row_a_400]
    budget_10k_plus_1 = [row_b_300, row_c_300, row_d_1, *fillers, extra, row_a_400]
    expected_budget = tm.TranslationMemory._dispatch_few_shot_single(four_only, budget_query)
    assert [hit["target"] for hit in expected_budget] == ["A" * 400, "D"]
    assert tm.TranslationMemory._dispatch_few_shot_single(budget_10k, budget_query) == expected_budget
    assert tm.TranslationMemory._dispatch_few_shot_single(budget_10k_plus_1, budget_query) == expected_budget

    # Adversarial middle-rank + middle-cost budget test:
    # A(400, use=10) + 4,999 x 300-char(use=9) + D(180, use=7) + 5,000 x short(use=1) = 10,001.
    # D is neither in the top-5,000 by priority nor in the shortest-5,000 by cost, yet
    # exact 3-round Rust max_total_scalars greedy selection returns [A, D] for both 10,000 and 10,001.
    mid_b = [
        _entry(i, source_text=src_300, target_text=f"B{i:04d}" + "b" * 295, terms_db_revision="r1", game_version="4.0", use_count=9)
        for i in range(4_999)
    ]
    row_d_180 = _entry(20_000, source_text=src_300, target_text="D" * 180, terms_db_revision="r1", game_version="4.0", use_count=7)
    shorts = [
        _entry(30_000 + i, source_text=src_300, target_text=f"s{i}", terms_db_revision="r1", game_version="4.0", use_count=1)
        for i in range(5_000)
    ]
    adv_10k = [*mid_b, row_d_180, *shorts[:-1], row_a_400]
    adv_10k_plus_1 = [*mid_b, row_d_180, *shorts, row_a_400]
    assert len(adv_10k) == tm.MAX_TM_ENTRIES and len(adv_10k_plus_1) == tm.MAX_TM_ENTRIES + 1
    adv_res_10k = tm.TranslationMemory._dispatch_few_shot_single(adv_10k, budget_query)
    adv_res_10k_plus_1 = tm.TranslationMemory._dispatch_few_shot_single(adv_10k_plus_1, budget_query)
    assert [hit["target"] for hit in adv_res_10k] == ["A" * 400, "D" * 180]
    assert adv_res_10k_plus_1 == adv_res_10k


def test_few_shot_exact_matches_never_truncate_verified_entry_behind_ten_unknowns(tmp_path):
    """Exact source_norm matches must not be truncated by a SQL LIMIT before Rust
    ranks verified_fresh ahead of provenance_unknown."""
    store = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    store.add("好", "Verified target", "en", terms_db_revision="r1", game_version="4.0")
    for idx in range(12):
        for _ in range(3):  # higher use_count than the verified row
            store.add("好", f"Unknown target {idx}", "en")
    refs = store.few_shot_batch(["好"], "en", "r1", "4.0")[0]
    assert refs and refs[0] == {
        "source": "好",
        "target": "Verified target",
        "match_kind": "normalized",
    }


def test_legacy_db_under_write_lock_or_readonly_stays_readable_and_migrates_when_unlocked(tmp_path):
    """A valid pre-FTS5 v1 DB that cannot acquire a write lock (or is read-only)
    stays usable via read-only fallback and migrates once writable."""
    def make_legacy_db(db_path: Path) -> None:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.execute(tm._SCHEMA_TABLE)
            conn.execute(tm._ENTRIES_TABLE)
            conn.executemany(
                "INSERT INTO tm_schema (key, value) VALUES (?, ?)",
                [("format", tm.TM_FORMAT), ("schema_version", str(tm.TM_SCHEMA_VERSION))],
            )
            conn.execute(tm._CANDIDATE_INDEX)
            conn.execute(tm._NORM_INDEX)
            conn.execute(tm._MASK_INDEX)
            row = _entry(
                0,
                source_text="打开宝箱获得奖励",
                target_text="Open the chest to claim the reward",
                terms_db_revision="r14",
            )
            conn.execute(tm._INSERT, row | tm._keys("打开宝箱获得奖励"))
            conn.commit()
        finally:
            conn.close()

    # (a) Concurrent write lock during open: remains usable, then migrates after unlock.
    locked_path = tmp_path / "locked_legacy.sqlite3"
    make_legacy_db(locked_path)
    blocker = sqlite3.connect(locked_path)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        store = tm.TranslationMemory(locked_path, clock=lambda: STAMP)
        assert store.usable and store.error is None
        assert len(store) == 1
        assert _manager_ids(store, "宝箱") == [1]
        assert [e.source_text for e in store.entries(query="宝箱")] == ["打开宝箱获得奖励"]
        refs = store.few_shot_batch(["请打开宝箱获得奖励"], "en", "r14", None)[0]
        assert refs and refs[0]["source"] == "打开宝箱获得奖励"
        blocker.rollback()
    finally:
        blocker.close()

    # Once unlocked, the next read opportunistically completes FTS5 migration + rebuild.
    assert [e.source_text for e in store.entries(query="宝箱")] == ["打开宝箱获得奖励"]
    with sqlite3.connect(locked_path) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"tm_fts", "tm_fts_v"} <= tables
        db.execute("INSERT INTO tm_fts(tm_fts, rank) VALUES('integrity-check', 1)")

    # (b) Read-only file: stays readable, then migrates once write permission returns.
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        ro_path = tmp_path / "readonly_legacy.sqlite3"
        make_legacy_db(ro_path)
        ro_path.chmod(0o444)
        try:
            ro_store = tm.TranslationMemory(ro_path, clock=lambda: STAMP)
            assert ro_store.usable and ro_store.error is None
            assert _manager_ids(ro_store, "CHEST") == [1]
            assert [e.source_text for e in ro_store.entries(query="宝箱")] == ["打开宝箱获得奖励"]
            refs = ro_store.few_shot_batch(["请打开宝箱获得奖励"], "en", "r14", None)[0]
            assert refs and refs[0]["source"] == "打开宝箱获得奖励"
        finally:
            ro_path.chmod(0o644)
        assert [e.source_text for e in ro_store.entries(query="宝箱")] == ["打开宝箱获得奖励"]
        with sqlite3.connect(ro_path) as db:
            db.execute("INSERT INTO tm_fts(tm_fts, rank) VALUES('integrity-check', 1)")


def test_fts5_triggers_sync_mutations_and_skip_use_count_updates(tmp_path):
    moments = [STAMP, LATER, THIRD, THIRD]
    store = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: moments.pop(0))
    added = store.add("初始文本段落", "Initial paragraph", "en", terms_db_revision="r1")
    assert [e.id for e in store.entries(query="初始文本")] == [added.id]

    # Repeat confirmation increments use_count without touching source/target in SQL or FTS5.
    with _trace_sql("UPDATE tm_entries") as traced_updates:
        repeated = store.add("初始文本段落", "Initial paragraph", "en", terms_db_revision="r1")
    assert repeated.use_count == 2
    assert traced_updates and "source_text" not in traced_updates[-1] and "target_text" not in traced_updates[-1]

    # Raw SQL updating only use_count must not fire tm_entries_au (total_changes == 1).
    with sqlite3.connect(store.path) as db:
        before_changes = db.total_changes
        db.execute("UPDATE tm_entries SET use_count = use_count + 1 WHERE id = ?", (added.id,))
        db.commit()
        assert db.total_changes - before_changes == 1
        db.execute("INSERT INTO tm_fts(tm_fts, rank) VALUES('integrity-check', 1)")

    # Text update synchronizes FTS5 immediately: old text gone, new text searchable.
    store.update(added.id, "更新后的段落", "Updated paragraph", "en", terms_db_revision="r1")
    assert store.entries(query="初始文本") == []
    assert [e.id for e in store.entries(query="更新后的")] == [added.id]
    refs = store.few_shot_batch(["请看更新后的段落"], "en", "r1", None)[0]
    assert refs and refs[0]["target"] == "Updated paragraph"

    # Delete removes FTS5 postings cleanly and passes integrity-check.
    store.remove(added.id)
    assert store.entries(query="更新后的") == []
    assert store.few_shot_batch(["更新后的段落"], "en", "r1", None)[0] == []
    with sqlite3.connect(store.path) as db:
        db.execute("INSERT INTO tm_fts(tm_fts, rank) VALUES('integrity-check', 1)")


def test_large_memory_over_10k_serves_concordance_and_few_shot_without_refusal(tmp_path):
    """Stores with >10,000 rows serve Concordance and few-shot retrieval via FTS5
    without hitting tm_too_many_entries, while keeping strict auto-reuse safety."""
    path = tmp_path / "tm_12k.sqlite3"
    store = tm.TranslationMemory(path, clock=lambda: STAMP)
    # Seed 12,000 rows directly in one transaction to simulate a large local store.
    total_rows = 12_000
    row_10000_src = ""
    with store._write_transaction() as conn:
        # Disable triggers during bulk synthetic seeding, then rebuild once.
        conn.execute("DROP TRIGGER tm_entries_ai")
        names = ("今汐", "长离", "散华", "漂泊者", "忌炎", "维里奈", "白芷", "安可", "椿", "菲比")
        skills = ("共鸣解放", "共鸣技能", "重击", "普攻", "延奏技能", "变奏技能")
        elems = ("衍射", "热熔", "气动", "冷凝", "导电", "湮灭")
        base_rows = [
            ("今汐", "Jinhsi", "r-new", "4.0"),
            ("好好好", "Very good", "r-new", "4.0"),
            ("Café Résumé：黑海岸加密档案。", "Café Résumé: Black Shores encrypted archive.", "r-new", "4.0"),
            ("请立即开启黑海岸地下终端并核验频谱。", "Immediately open the Black Shores underground terminal and verify frequencies.", "r-new", "4.0"),
            ("切勿开启黑海岸地下终端，请等待指令。", "Do not open the Black Shores underground terminal; await orders.", "r-new", "4.0"),
            ("获得100点共鸣能量", "Gain 100 Resonance Energy", "r-old", "3.0"),
            ("获得200点共鸣能量", "Gain 200 Resonance Energy", "r-new", "4.0"),
        ]
        for idx, (src, tgt, rev, game) in enumerate(base_rows):
            row = _entry(idx, source_text=src, target_text=tgt, terms_db_revision=rev, game_version=game)
            conn.execute(tm._INSERT, row | tm._keys(src))
        # Fast deterministic synthetic rows for the remaining entries (no per-row FFI needed).
        for idx in range(len(base_rows), total_rows):
            n = names[idx % len(names)]
            sk = skills[(idx // 10) % len(skills)]
            el = elems[(idx // 60) % len(elems)]
            pct = 1 + (idx % 99)
            sec = 1 + (idx // 99) % 120
            src = f"{n}施放{sk}后，{el}伤害提升{pct}%，持续{sec}秒（编号{idx}）。"
            tgt = f"After {n} casts {sk}, {el} DMG +{pct}% for {sec}s (#{idx})."
            if idx == 10_000:
                row_10000_src = src
            conn.execute(
                tm._INSERT,
                {
                    "direction": "en",
                    "source_text": src,
                    "target_text": tgt,
                    "prev_source_hash": None,
                    "next_source_hash": None,
                    "origin": "human_confirmed",
                    "terms_db_revision": "r-new",
                    "game_version": "4.0",
                    "note": "",
                    "use_count": 1 + (idx % 5),
                    "created_at": STAMP,
                    "updated_at": STAMP,
                    "source_hash": f"{idx:064x}",
                    "source_norm": src,
                    "source_masked": f"{n}施放{sk}后，{el}伤害提升\0%，持续\0秒（编号\0）。",
                },
            )
        conn.execute(tm._FTS_TRIGGER_AI)
        conn.execute("INSERT INTO tm_fts(tm_fts) VALUES('rebuild')")

    assert len(store) == total_rows and row_10000_src

    # 1. Concordance search (>10k): 3+ char, Unicode folding, and 2-char CJK short query.
    assert [e.source_text for e in store.entries(query="CAFÉ RÉSUMÉ", direction="en", limit=10)] == [
        "Café Résumé：黑海岸加密档案。"
    ]
    assert len(store.entries(query="共鸣解放", direction="en", limit=20)) == 20
    assert len(store.entries(query="今汐", direction="en", limit=20)) == 20

    # 2. few_shot_batch (>10k): never raises tm_too_many_entries.
    # Capture actual production FTS5 SQL to verify EXPLAIN QUERY PLAN uses tm_fts first.
    batch_queries = [
        "请立即开启黑海岸地下终端并核验频谱！",
        "获得350点共鸣能量",
        "好好",
        row_10000_src.replace("。", "！"),
        "完全不存在于翻译记忆中的随机无关句XYZ987。",
    ]
    with _trace_sql("bm25(tm_fts)") as traced_few_shot_sql:
        batch = store.few_shot_batch(batch_queries, "en", "r-new", "4.0")
    assert len(batch) == len(batch_queries)
    # Near-paraphrase recalls the right terminal sentence as Top-1.
    assert batch[0] and batch[0][0]["source"] == "请立即开启黑海岸地下终端并核验频谱。"
    # Masked numeric match skips known-stale r-old and returns fresh r-new.
    assert batch[1] == [
        {"source": "获得200点共鸣能量", "target": "Gain 200 Resonance Energy", "match_kind": "masked"}
    ]
    # Short 2-char query falls back cleanly and recalls "好好好".
    assert batch[2] and batch[2][0]["source"] == "好好好"
    # 4th long query (synthetic row #10000 with modified punctuation) recalls row #10000 as Top-1.
    assert batch[3] and batch[3][0]["source"] == row_10000_src
    # Unrelated sentence returns empty.
    assert batch[4] == []

    # 3. Auto-reuse safety gate remains strict: a similar sentence never auto-reuses.
    classified = store.classify_segments_for_tm(
        ["请立即开启黑海岸地下终端并核验频谱！"],
        "en",
        current_terms_db_revision="r-new",
        current_game_version="4.0",
    )
    assert classified[0].status == tm.TM_STATUS_UNMATCHED and classified[0].match is None

    # 4. Verify actual production FTS5 few-shot SQL plan drives from tm_fts and integrity holds.
    assert traced_few_shot_sql, "expected few_shot_batch() to query tm_fts with bm25(tm_fts)"
    with store._read_connection() as conn:
        plan = conn.execute("EXPLAIN QUERY PLAN " + traced_few_shot_sql[0]).fetchall()
        assert plan and "VIRTUAL TABLE" in str(plan[0][-1]), plan
        conn.execute("INSERT INTO tm_fts(tm_fts, rank) VALUES('integrity-check', 1)")


# -- Three-path query engine, tail2, unicode fold & keyset/landmark paging ----


def test_two_char_queries_cover_middle_exact_and_trailing_matches_without_table_scan(store):
    """Selective 2-char Chinese and ASCII queries combine FTS5 prefix trigrams
    with tail2 suffix indexes so trailing 2-char hits are never missed."""
    head_zh = store.add("今汐在黑海岸巡查", "Patrol at Black Shores", "en")
    mid_zh = store.add("请把档案交给今汐处理", "Deliver archive to Jinhsi", "en")
    exact_zh = store.add("今汐", "Jinhsi", "en")
    tail_src_zh = store.add("黑海岸的守护者今汐", "Guardian of Black Shores", "en")
    tail_tgt_zh = store.add("Guardian Jinhsi", "黑海岸的守护者今汐", "zh")
    tail_src_en = store.add("Archive of AB", "档案甲乙", "en")
    tail_tgt_en = store.add("档案丙丁", "End with aB", "en")
    mid_en = store.add("prefix AB suffix", "中段", "en")
    store.add("完全无关的条目", "Unrelated row", "en")
    # High-codepoint boundary: U+D7FF (before surrogate gap) and U+10FFFF.
    assert tm._next_prefix_bound("a\ud7ff") == "a\ue000"
    assert tm._next_prefix_bound("a\U0010ffff") == "b"
    assert tm._next_prefix_bound("\U0010ffff\U0010ffff") is None
    hi_cp = store.add("边界\U0010ffff尾巴", "max scalar boundary", "en")

    zh_expected = [tail_tgt_zh.id, tail_src_zh.id, exact_zh.id, mid_zh.id, head_zh.id]
    with _trace_sql("tm_entries_src_tail2") as tail_sql:
        assert [e.id for e in store.entries(query="今汐")] == zh_expected
        assert _manager_ids(store, "今汐") == zh_expected
    assert tail_sql, "expected selective 2-char query to probe tm_entries_src_tail2"

    assert [e.id for e in store.entries(query="今汐", direction="zh")] == [tail_tgt_zh.id]
    assert _manager_ids(store, "今汐", direction="zh") == [tail_tgt_zh.id]

    en_expected = [mid_en.id, tail_tgt_en.id, tail_src_en.id]
    assert [e.id for e in store.entries(query="ab")] == en_expected
    assert _manager_ids(store, "AB") == en_expected
    assert [e.id for e in store.entries(query="界\U0010ffff")] == [hi_cp.id]
    assert _manager_ids(store, "界\U0010ffff") == [hi_cp.id]


def test_sparse_unicode_fold_table_skips_udf_and_external_writers_invalidate_triggers(store):
    """Normal CJK/ASCII stores keep tm_unicode_fold empty (0 rows) and skip
    Python UDFs; exceptional Unicode rows use tm_unicode_fold, and external
    native sqlite3 edits fire invalidation triggers without needing Python UDFs."""
    basic = store.add("黑海岸档案", "Black Shores archive", "en")
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM tm_unicode_fold").fetchone()[0] == 0

    strasse = store.add("Straße", "street", "en")
    ligature = store.add("ﬁle", "document", "en")
    kelvin = store.add("Kelvin", "temperature unit", "en")
    cafe = store.add("Café", "coffee house", "en")
    micro = store.add("µm", "micrometer", "en")

    with sqlite3.connect(store.path) as db:
        uf_ids = {r[0] for r in db.execute("SELECT id FROM tm_unicode_fold")}
    assert uf_ids == {strasse.id, ligature.id, kelvin.id, cafe.id, micro.id}

    # Spy on contains_folded: must never fire when tm_unicode_fold covers every special row.
    udf_calls = 0
    orig_connect = store._connect

    def spy_connect():
        conn = orig_connect()

        def tracked_udf(s, t, q):
            nonlocal udf_calls
            udf_calls += 1
            return q in s.casefold() or q in t.casefold()

        conn.create_function("contains_folded", 3, tracked_udf)
        return conn

    store._connect = spy_connect
    try:
        for query, expected in (
            ("STRASSE", [strasse.id]),
            ("fi", [ligature.id]),
            ("k", [kelvin.id, basic.id]),
            ("CAFÉ", [cafe.id]),
            ("μ", [micro.id]),
            ("黑海岸", [basic.id]),
        ):
            assert [e.id for e in store.entries(query=query)] == expected
            assert _manager_ids(store, query) == expected
        assert udf_calls == 0, f"expected zero Python UDF calls, saw {udf_calls}"

        # External native sqlite3 writer (no Python UDF registered!) modifies rows.
        with sqlite3.connect(store.path) as ext:
            ext.execute("UPDATE tm_entries SET source_text = 'done' WHERE id = ?", (strasse.id,))
            ext.execute("UPDATE tm_entries SET target_text = 'ﬁnal report' WHERE id = ?", (basic.id,))
            ext.execute("DELETE FROM tm_entries WHERE id = ?", (cafe.id,))
            ext.execute(
                tm._INSERT,
                _entry(source_text="Über", target_text="above") | tm._keys("Über"),
            )
            ext.commit()
            remaining_uf = {r[0] for r in ext.execute("SELECT id FROM tm_unicode_fold")}
        assert strasse.id not in remaining_uf and cafe.id not in remaining_uf
        assert basic.id not in remaining_uf  # external update leaves uf.id IS NULL -> fallback

        assert store.entries(query="STRASSE") == []
        assert store.entries(query="CAFÉ") == []
        assert [e.id for e in store.entries(query="FINAL")] == [basic.id]
        assert _manager_ids(store, "FINAL") == [basic.id]
        assert [e.source_text for e in store.entries(query="über")] == ["Über"]
        assert _manager_ids(store, "über") == [store.entries(query="über")[0].id]
        assert udf_calls > 0  # fallback kicked in strictly for externally edited rows
    finally:
        store._connect = orig_connect


@pytest.mark.parametrize("timestamp_mode", ["monotonic", "tied", "shuffled"])
def test_three_path_engine_matches_reference_parity_and_random_jumps(tmp_path, timestamp_mode):
    """Across empty, direction, 3+ char, selective 2-char, high-freq 1-char/2-char,
    and wildcard queries, both entries() and incremental ManagerRows match the
    exact Python reference order and support landmark/fallback random jumps with
    zero TEMP TABLE hits."""
    import random

    store = tm.TranslationMemory(tmp_path / f"tm_{timestamp_mode}.sqlite3", clock=lambda: STAMP)
    rng = random.Random(7)
    n_rows = 2_400
    if timestamp_mode == "monotonic":
        stamps = [f"2026-01-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z" for i in range(n_rows)]
    elif timestamp_mode == "tied":
        stamps = [STAMP] * n_rows
    else:
        stamps = [f"2026-01-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z" for i in range(n_rows)]
        rng.shuffle(stamps)

    records: list[tuple[int, str, str, str, str]] = []
    with store._write_transaction() as conn:
        conn.execute("DROP TRIGGER tm_entries_ai")
        for i in range(n_rows):
            direction = "zh" if i % 4 == 0 else "en"
            if i == 10:
                src, tgt = "Straße 100%_raw", "street literal"
            elif i == 25:
                src, tgt = "Kelvin scale", "开尔文"
            elif i == 50:
                src, tgt = "只在末尾出现稀字", "tail2 rare"
            elif i == 120:
                src, tgt = "稀字在开头出现", "head2 rare"
            elif i == 200:
                src, tgt = "ﬁle_name%ok", "ligature wildcard"
            else:
                tag = "skill" if i % 3 == 0 else "cast"
                src = f"第{i:04d}条共鸣测试文本"
                tgt = f"Resonance {tag} entry #{i:04d}"
            cur = conn.execute(
                tm._INSERT,
                {
                    "direction": direction,
                    "source_text": src,
                    "target_text": tgt,
                    "prev_source_hash": None,
                    "next_source_hash": None,
                    "origin": "human_confirmed",
                    "terms_db_revision": None,
                    "game_version": None,
                    "note": "",
                    "use_count": 1,
                    "created_at": stamps[i],
                    "updated_at": stamps[i],
                    "source_hash": f"{i:064x}",
                    "source_norm": src,
                    "source_masked": src,
                },
            )
            rid = int(cur.lastrowid)
            if tm._NON_BASIC_RE.search(src) or tm._NON_BASIC_RE.search(tgt):
                conn.execute(
                    "INSERT OR REPLACE INTO tm_unicode_fold (id, source_fold, target_fold) VALUES (?, ?, ?)",
                    (rid, src.casefold(), tgt.casefold()),
                )
            records.append((rid, direction, src, tgt, stamps[i]))
        conn.execute(tm._FTS_TRIGGER_AI)
        conn.execute("INSERT INTO tm_fts(tm_fts) VALUES('rebuild')")

    def ref_ids(query: str, direction: str | None) -> list[int]:
        q = query.strip().casefold()
        hits = [
            (u, rid)
            for rid, d, s, t, u in records
            if (direction is None or d == direction)
            and (not q or q in s.casefold() or q in t.casefold())
        ]
        hits.sort(reverse=True)
        return [rid for _, rid in hits]

    cases = [
        ("", None),
        ("", "zh"),
        ("稀字", None),          # Path 2C selective 2-char (head + tail2)
        ("k", None),             # Path 3 high-freq 1-char + Kelvin unicode merge
        ("k", "en"),             # Path 3 direction-filtered 1-char
        ("共鸣", None),          # Path 3 high-freq 2-char (>2048 docs)
        ("共鸣测试", "zh"),      # Path 2B 3+ char FTS5
        ("100%_raw", None),      # LIKE wildcard ESCAPE correctness
        ("ﬁle_name%ok", None),   # Non-basic + LIKE wildcard
        ("STRASSE", None),       # Path 2B min_df=0 + unicode fold
        ("不存在的词条", None),   # Path 2B min_df=0 short-circuit
    ]

    with _trace_sql("TEMP TABLE") as temp_sql:
        for query, direction in cases:
            expected = ref_ids(query, direction)
            assert [e.id for e in store.entries(query=query, direction=direction)] == expected
            if expected:
                assert [e.id for e in store.entries(query=query, direction=direction, limit=5)] == expected[:5]

            # Incremental ManagerRows (exact UI execution path: Batch 1 + step_scan + landmarks)
            with closing(tm.ManagerRows(store)) as rows:
                rows.incremental = True
                count, total, _ = rows.load(query, direction, None, lambda: False, None)
                assert total == n_rows
                page0 = rows.page(0)
                assert [r["id"] for r in page0] == expected[: rows.PAGE]
                while not rows.stream_done:
                    rows.step_scan(lambda: False)
                assert rows.count == len(expected)
                if not query:
                    # Test random jump BEFORE landmarks finish (immediate OFFSET fallback)
                    for jump in (0, 96, 1056, 2112):
                        if jump < len(expected):
                            assert [r["id"] for r in rows.page(jump)] == expected[jump : jump + rows.PAGE]
                    # Build sparse landmarks incrementally and re-verify random jumps + detail()
                    while rows.needs_landmarks:
                        rows.step_landmarks(lambda: False)
                    assert rows._cache.landmarks_complete[direction] is True
                    for jump in (0, 96, 1024, 1536, 2048, 2304):
                        if jump < len(expected):
                            assert [r["id"] for r in rows.page(jump)] == expected[jump : jump + rows.PAGE]
                            detail = rows.detail(jump)
                            assert detail is not None and detail.id == expected[jump]
                else:
                    collected = [
                        r["id"]
                        for start in range(0, rows.count, rows.PAGE)
                        for r in rows.page(start)
                    ]
                    assert collected == expected
    assert temp_sql == [], f"TEMP TABLE must be retired, saw: {temp_sql}"


def test_explain_query_plan_guardrails_no_temp_btree_or_full_table_scan_regressions(store):
    """Verify EXPLAIN QUERY PLAN invariants for Path 1 keyset/landmarks, Path 2
    tail2/FTS5/unicode-fold, Path 3 streaming, and ascending PK page hydration."""
    store.add("今汐在黑海岸", "Jinhsi at Black Shores", "en")
    store.add("Straße", "street", "en")
    with store._read_connection() as conn:
        def plan_lines(sql: str, params: tuple = ()) -> list[str]:
            return [str(r[-1]) for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]

        # Path 1: covering index keyset & landmark seeks — no TEMP B-TREE.
        for sql, params in (
            ("SELECT id, updated_at FROM tm_entries WHERE updated_at = ? AND id < ? ORDER BY updated_at DESC, id DESC LIMIT 96", (STAMP, 100)),
            ("SELECT id, updated_at FROM tm_entries WHERE updated_at < ? ORDER BY updated_at DESC, id DESC LIMIT 96", (STAMP,)),
            ("SELECT id, updated_at FROM tm_entries WHERE direction = ? AND updated_at = ? AND id <= ? ORDER BY updated_at DESC, id DESC LIMIT 96 OFFSET 10", ("en", STAMP, 100)),
        ):
            lines = plan_lines(sql, params)
            joined = " | ".join(lines)
            assert "USE TEMP B-TREE" not in joined, lines
            assert "USING COVERING INDEX tm_entries_" in joined, lines

        # Path 2: 2-char suffix expression indexes.
        for col, idx in (("source_text", "tm_entries_src_tail2"), ("target_text", "tm_entries_tgt_tail2")):
            lines = plan_lines(
                f"SELECT e.updated_at, e.id FROM tm_entries e INDEXED BY {idx}"
                f" WHERE lower(substr(e.{col}, -2)) = ? AND e.direction = ?",
                ("今汐", "en"),
            )
            assert any(f"USING INDEX {idx}" in line for line in lines), lines

        # Path 2: sparse unicode fold LEFT JOIN via tm_entries_unicode + PK.
        uf_lines = plan_lines(
            f"SELECT e.updated_at, e.id FROM tm_entries e INDEXED BY tm_entries_unicode"
            f" LEFT JOIN tm_unicode_fold uf ON uf.id = e.id"
            f" WHERE {tm._EXTRA_ROWS} AND {tm._UNICODE_FOLD_PRED}",
            {"q": "ss"},
        )
        assert any("tm_entries_unicode" in line for line in uf_lines), uf_lines
        assert any("INTEGER PRIMARY KEY" in line for line in uf_lines), uf_lines

        # Path 3: index-ordered streaming batch 1 — no TEMP B-TREE.
        stream_lines = plan_lines(
            "SELECT e.id, e.updated_at FROM tm_entries e INDEXED BY tm_entries_updated"
            " WHERE (e.source_text LIKE ? OR e.target_text LIKE ?)"
            " ORDER BY e.updated_at DESC, e.id DESC LIMIT 96",
            ("%k%", "%k%"),
        )
        assert "USE TEMP B-TREE" not in " | ".join(stream_lines), stream_lines
        assert any("tm_entries_updated" in line for line in stream_lines), stream_lines

        # Ascending PK hydration for page_ids.
        pk_lines = plan_lines(
            f"SELECT {tm.ManagerRows._DISPLAY} FROM tm_entries e WHERE e.id IN (?, ?)",
            (1, 2),
        )
        assert any("INTEGER PRIMARY KEY" in line for line in pk_lines), pk_lines


def test_manager_landmarks_hold_snapshot_during_tied_insert(store, monkeypatch):
    store.import_tm_json_bytes(_bytes(_file([_entry(i) for i in range(12)])))
    with closing(tm.ManagerRows(store)) as rows:
        rows.incremental = True
        rows._LANDMARK_STRIDE = 4
        rows.load("", None, None, lambda: False, None)
        advance = tm._advance_index_cursor

        def insert_after_first_key(*args):
            monkeypatch.setattr(tm, "_advance_index_cursor", advance)
            store.add("new", "new", "en")
            store.remove(11)
            return advance(*args)

        monkeypatch.setattr(tm, "_advance_index_cursor", insert_after_first_key)
        assert rows.step_landmarks(lambda: False)
        assert rows._cache.landmarks[None] == [(STAMP, i) for i in (12, 8, 4)]
        assert not rows.db.in_transaction


def test_manager_page_snapshot_and_cursor_invalidation(store, monkeypatch):
    store.import_tm_json_bytes(_bytes(_file([_entry(i) for i in range(16)])))
    with closing(tm.ManagerRows(store)) as rows:
        rows.PAGE = 4
        rows.load("", None, None, lambda: False, None)
        fetch = rows._fetch_display_rows

        def replace_before_display(db, ids):
            monkeypatch.setattr(rows, "_fetch_display_rows", fetch)
            store.remove(12)
            store.add("new", "new", "en")
            return fetch(db, ids)

        monkeypatch.setattr(rows, "_fetch_display_rows", replace_before_display)
        assert [r["id"] if r else None for r in rows.page(4)] == [12, 11, 10, 9]
        assert not rows.db.in_transaction
        store.remove(1)
        store.add("newer", "newer", "en")
        # Another consumer can observe the commit before page() does.
        rows._cache.sync(rows.db)
        assert [r["id"] for r in rows.page(8)] == [9, 8, 7, 6]
        assert not rows.db.in_transaction


def test_manager_rowid_scan_stops_at_first_live_id(store):
    store.add("old", "old", "en")
    with store._write_transaction() as db:
        db.execute("DELETE FROM tm_entries")
        db.execute("UPDATE sqlite_sequence SET seq = 1000000 WHERE name = 'tm_entries'")
    entries = [_entry(i, updated_at=f"2026-11-27T00:00:{20-i:02d}Z") for i in range(16)]
    store.import_tm_json_bytes(_bytes(_file(entries)))
    with closing(tm.ManagerRows(store)) as rows:
        rows.PAGE = 8
        rows.incremental = True
        rows.load("s", None, None, lambda: False, None)
        assert rows._stream_strategy == "rowid"
        assert rows.step_scan(lambda: False)
        assert rows.count == 16
        assert not rows.db.in_transaction


def test_manager_reloads_first_page_after_id_cache_eviction_and_insert(store):
    store.import_tm_json_bytes(_bytes(_file([_entry(i) for i in range(6240)])))
    with closing(tm.ManagerRows(store)) as rows:
        rows.load("", None, None, lambda: False, None)
        assert rows.page(0)[0]["id"] == 6240
        for start in range(96, 6240, 96):
            assert rows.page(start)[0]["id"] == 6240 - start
        assert 0 not in rows._page_ids_cache
        newest = store.add("latest", "latest", "en")
        assert newest.id == 6241
        displayed = rows.page(0)[0]
        assert displayed["id"] == newest.id
        assert rows.detail(0).id == displayed["id"]
        assert not rows.db.in_transaction
