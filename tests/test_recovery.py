"""Tests for local atomic crash-recovery draft persistence."""

from __future__ import annotations

import gc
import json
import threading
from pathlib import Path

import pytest

from wuwaterm_client import gc_pause, manuscript, recovery


def _sample_v4_payload() -> dict:
    payload = manuscript.empty_workfile()
    source = "甲。\n\n乙。"
    target = "Alpha.\n\nBeta."
    payload.update(
        source=source,
        target=target,
        direction="en",
        alignments=[
            {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 6, "text": "Alpha."}},
            {"source": {"start": 4, "end": 6, "text": "乙。"}, "target": None},
        ],
    )
    return payload


def test_default_recovery_path_uses_appdata(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    assert recovery.default_recovery_path() == tmp_path / "Roaming" / "WuwaTerm" / "recovery" / "draft.json"


def test_save_load_and_clear_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "recovery" / "draft.json"
    assert recovery.load_recovery(path).status == "missing"

    payload = _sample_v4_payload()
    recovery.save_recovery(path, payload, source_path="/tmp/example.json")
    assert path.is_file()
    assert not list(path.parent.glob("*.tmp-*"))

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["format"] == recovery.RECOVERY_FORMAT
    assert raw["source_path"] == "/tmp/example.json"
    assert "wuwaterm-manuscript-v5" not in raw["workfile_json"]

    loaded = recovery.load_recovery(path)
    assert loaded.status == "valid"
    assert loaded.source_path == "/tmp/example.json"
    assert loaded.saved_at is not None
    assert loaded.payload == manuscript.parse_workfile(manuscript.serialize_workfile(payload))

    recovery.clear_recovery(path)
    recovery.clear_recovery(path)  # idempotent
    assert not path.exists()
    assert recovery.load_recovery(path).status == "missing"


def test_load_recovery_handles_corrupt_and_truncated_files(tmp_path: Path) -> None:
    path = tmp_path / "recovery" / "draft.json"
    path.parent.mkdir(parents=True)

    for bad in (
        "{not valid json",
        json.dumps({"format": "wrong-format", "workfile_json": "{}"}),
        json.dumps({"format": recovery.RECOVERY_FORMAT, "workfile_json": "{bad-workfile"}),
        b"\xff\xfe\xfd",
    ):
        if isinstance(bad, bytes):
            path.write_bytes(bad)
        else:
            path.write_text(bad, encoding="utf-8")
        state = recovery.load_recovery(path)
        assert state.status == "corrupt"
        assert state.payload is None


def test_large_v3_v4_recovery_round_trip_beyond_v1_v2_cap(tmp_path: Path) -> None:
    path = tmp_path / "recovery" / "draft.json"
    payload = _sample_v4_payload()
    large_source = "甲" * 1_200_000
    large_target = "A" * 1_200_000
    payload.update(source=large_source, target=large_target, alignments=None)
    recovery.save_recovery(path, payload)
    assert path.stat().st_size > manuscript.MAX_WORKFILE_BYTES * 2 + 65536
    loaded = recovery.load_recovery(path)
    assert loaded.status == "valid"
    assert loaded.payload is not None
    assert loaded.payload["source"] == large_source
    assert loaded.payload["target"] == large_target


def test_save_recovery_preserves_prose_when_choices_conflict(tmp_path: Path) -> None:
    path = tmp_path / "recovery" / "draft.json"
    basis = {
        "rule_version": "review-v2",
        "dictionary": {"schema_version": "1", "source_commit": "b" * 40, "term_count": 1, "revision": "a" * 64},
        "matcher_revision": "a" * 64,
    }
    first = {
        "source": "term",
        "direction": "zh",
        "source_span": {"start": 0, "end": 4, "text": "term"},
        "scope": "positional",
        "choice": "not_a_term",
        "candidate": None,
        "basis": basis,
    }
    second = {
        "source": "another block\nterm",
        "direction": "zh",
        "source_span": {"start": 14, "end": 18, "text": "term"},
        "scope": "positional",
        "choice": "not_a_term",
        "candidate": None,
        "basis": basis,
    }
    payload = manuscript.empty_workfile()
    payload.update({
        "source": "term",
        "target": "当前译文",
        "direction": "zh",
        "choices": [first, second],
    })
    with pytest.raises(manuscript.WorkfileError) as exc:
        manuscript.serialize_workfile(payload)
    assert exc.value.code == "workfile_duplicate_choices"

    recovery.save_recovery(path, payload, source_path="/tmp/work.json")
    loaded = recovery.load_recovery(path)
    assert loaded.status == "valid"
    assert loaded.dropped_conflicting_choices == 2
    assert loaded.payload is not None
    assert loaded.payload["source"] == "term"
    assert loaded.payload["target"] == "当前译文"
    assert loaded.payload["choices"] == []


def test_drafts_of_two_writers_are_written_one_at_a_time() -> None:
    entered, release, order = threading.Event(), threading.Event(), []

    def first() -> None:
        entered.set()
        release.wait(5)
        order.append("first")

    writers = recovery.DraftWriter(), recovery.DraftWriter()
    writers[0].submit(first)
    assert entered.wait(5)
    writers[1].submit(lambda: order.append("second"))
    threading.Timer(0.2, release.set).start()
    for writer in writers:
        writer.wait()
    assert order == ["first", "second"] and gc.isenabled()


def test_collection_stays_off_until_the_last_holder_leaves() -> None:
    first, second = gc_pause.paused(), gc_pause.paused()
    assert gc.isenabled()
    first.__enter__()
    second.__enter__()
    first.__exit__(None, None, None)  # two threads need not leave in the order they came
    assert not gc.isenabled()
    second.__exit__(None, None, None)
    assert gc.isenabled()
