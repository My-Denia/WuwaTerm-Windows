"""Tests for local atomic crash-recovery draft persistence."""

from __future__ import annotations

import gc
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QLockFile
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QMessageBox, QPushButton

from wuwaterm_client import gc_pause, manuscript, recovery, strings
from wuwaterm_client.api import ApiClient
from wuwaterm_client.document.ownership import plan
from wuwaterm_client.document.state import decode
from wuwaterm_client.services.workspace_io import has_recovery_content
from wuwaterm_client.ui import manuscript_view
from wuwaterm_client.ui.manuscript_view import ManuscriptView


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
    first, second = recovery.default_recovery_path(), recovery.default_recovery_path()
    assert first.parent == second.parent == tmp_path / "Roaming" / "WuwaTerm" / "recovery"
    assert first != second and first.match("draft-*.json")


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
    assert "workfile_json" not in raw
    assert raw["workfile"]["format"] == manuscript.WORKFILE_FORMAT_V8

    loaded = recovery.load_recovery(path)
    assert loaded.status == "valid"
    assert loaded.source_path == "/tmp/example.json"
    assert loaded.saved_at is not None
    assert loaded.payload == raw["workfile"]
    assert loaded.payload["translation_state"]["version"] == 3
    assert loaded.payload["alignments"] == payload["alignments"]

    recovery.clear_recovery(path)
    recovery.clear_recovery(path)  # idempotent
    assert not path.exists()
    assert recovery.load_recovery(path).status == "missing"


def test_load_recovery_reads_legacy_v1_string_envelope(tmp_path: Path) -> None:
    path = tmp_path / "recovery" / "draft-legacy.json"
    path.parent.mkdir(parents=True)
    payload = _sample_v4_payload()
    workfile_json = manuscript.serialize_workfile(payload)
    legacy_envelope = {
        "format": recovery.RECOVERY_FORMAT_V1,
        "saved_at": "2027-01-01T00:00:00+00:00",
        "source_path": "/tmp/legacy.json",
        "dropped_conflicting_choices": 1,
        "workfile_json": workfile_json,
    }
    path.write_text(json.dumps(legacy_envelope, ensure_ascii=False), encoding="utf-8")

    loaded = recovery.load_recovery(path)
    assert loaded.status == "valid"
    assert loaded.saved_at == "2027-01-01T00:00:00+00:00"
    assert loaded.source_path == "/tmp/legacy.json"
    assert loaded.dropped_conflicting_choices == 1
    assert loaded.payload == json.loads(workfile_json)


def test_save_recovery_with_frozen_snapshot_avoids_reparsing_state(tmp_path: Path, monkeypatch) -> None:
    from wuwaterm_client.document.ownership import Document
    from wuwaterm_client.document.state import FileSnapshot, freeze

    path = tmp_path / "recovery" / "draft-frozen.json"
    payload = _sample_v4_payload()
    doc = Document.open(payload["source"], payload["target"])
    frozen = freeze(doc, draft=True)

    def forbid_fields(_self):
        raise AssertionError("frozen.fields() must not be called on single-pass recovery save")

    monkeypatch.setattr(FileSnapshot, "fields", forbid_fields)
    recovery.save_recovery(path, payload, source_path="/tmp/direct.json", frozen=frozen)

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["format"] == recovery.RECOVERY_FORMAT
    assert "workfile_json" not in raw
    assert raw["workfile"]["translation_state"] == json.loads(frozen.state)
    loaded = recovery.load_recovery(path)
    assert loaded.status == "valid"
    assert loaded.payload == raw["workfile"]


def test_save_recovery_frozen_snapshot_allows_prototype_translation_value(tmp_path: Path) -> None:
    from wuwaterm_client.document.ownership import Document, edit
    from wuwaterm_client.document.state import _FrozenSnapshot, freeze

    path = tmp_path / "recovery" / "draft-prototype-value.json"
    source = "原型。"
    target = "prototype"
    doc = edit(Document.open(source, target), "target", 0, len(target), "prototype")
    frozen = freeze(doc, draft=True)
    assert '"version":3' in frozen.state
    payload = {**manuscript.empty_workfile(), "source": source, "target": target, "direction": "en"}
    recovery.save_recovery(path, payload, frozen=frozen)
    loaded = recovery.load_recovery(path)
    assert loaded.status == "valid"
    assert loaded.payload is not None
    assert loaded.payload["target"] == "prototype"

    # Quoted forbidden-key words appearing as JSON string values must pass without false positive,
    # while an actual forbidden object key in a trusted snapshot is still rejected.
    state_with_values = json.dumps(
        {"version": 3, "draft": "prototype", "note": "constructor", "other": "__proto__"},
        separators=(",", ":"),
    )
    recovery.save_recovery(path, payload, frozen=_FrozenSnapshot(state_with_values, "[]"))
    loaded2 = recovery.load_recovery(path)
    assert loaded2.status == "valid"
    assert loaded2.payload is not None
    assert loaded2.payload["translation_state"]["draft"] == "prototype"

    with pytest.raises(manuscript.WorkfileError) as exc:
        recovery.save_recovery(path, payload, frozen=_FrozenSnapshot('{"version":3,"prototype":1}', "[]"))
    assert exc.value.code == "workfile_forbidden_field"


def test_save_recovery_rejects_malformed_or_forbidden_frozen_snapshot_without_overwriting(tmp_path: Path) -> None:
    from wuwaterm_client.document.state import FileSnapshot

    path = tmp_path / "recovery" / "draft-guarded.json"
    good_payload = _sample_v4_payload()
    recovery.save_recovery(path, good_payload)
    original = path.read_bytes()

    for bad_state, expected_code in (
        ("{not-valid-json}", "workfile_invalid_content"),
        ('{"version":3,"__proto__":1}', "workfile_forbidden_field"),
        ('{"version":3,"\\u005f\\u005fproto\\u005f\\u005f":1}', "workfile_forbidden_field"),
    ):
        with pytest.raises(manuscript.WorkfileError) as exc:
            recovery.save_recovery(path, good_payload, frozen=FileSnapshot(bad_state, "[]"))
        assert exc.value.code == expected_code
        assert path.read_bytes() == original

    # A non-FileSnapshot carrier falls back cleanly to normal .fields() parsing.
    class _CustomFrozen:
        def fields(self) -> dict:
            return {"alignments": None, "paragraph_protection": []}

    recovery.save_recovery(path, good_payload, frozen=_CustomFrozen())
    loaded = recovery.load_recovery(path)
    assert loaded.status == "valid"
    assert loaded.payload["source"] == good_payload["source"]


def test_load_recovery_v2_applies_v1_v2_cap_to_workfile_not_envelope_header(tmp_path: Path) -> None:
    path = tmp_path / "recovery" / "draft-v1-cap.json"
    path.parent.mkdir(parents=True)
    # Build a valid v1 workfile just under 1 MiB so envelope header pushes file size > 1 MiB.
    shell = manuscript.empty_workfile()
    overhead = len(json.dumps(shell, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    source = "a" * (manuscript.MAX_WORKFILE_BYTES - overhead - 10)
    v1_workfile = {**shell, "source": source}
    envelope = {
        "format": recovery.RECOVERY_FORMAT,
        "saved_at": "2027-01-01T00:00:00+00:00",
        "source_path": "/tmp/near-1mib.json",
        "dropped_conflicting_choices": 0,
        "workfile": v1_workfile,
    }
    raw = (json.dumps(envelope, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    assert len(raw) > manuscript.MAX_WORKFILE_BYTES
    path.write_bytes(raw)

    loaded = recovery.load_recovery(path)
    assert loaded.status == "valid"
    assert loaded.payload == v1_workfile

    # A v1 workfile that genuinely exceeds 1 MiB is still rejected.
    oversized = {**envelope, "workfile": {**shell, "source": "a" * (manuscript.MAX_WORKFILE_BYTES + 1)}}
    path.write_text(json.dumps(oversized, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    assert recovery.load_recovery(path).status == "corrupt"


def test_load_recovery_v2_scopes_duplicate_keys_to_workfile_subtree(tmp_path: Path) -> None:
    path = tmp_path / "recovery" / "draft-dups.json"
    path.parent.mkdir(parents=True)
    payload = _sample_v4_payload()
    workfile_json = manuscript.serialize_workfile(payload)

    # Duplicate key in outer envelope header must NOT falsely reject a valid v8 workfile.
    outer_dup = (
        f'{{"format":"{recovery.RECOVERY_FORMAT}","saved_at":"2027-01-01T00:00:00+00:00",'
        f'"saved_at":"2027-01-02T00:00:00+00:00","source_path":null,'
        f'"dropped_conflicting_choices":0,"workfile":{workfile_json}}}\n'
    )
    path.write_text(outer_dup, encoding="utf-8")
    loaded = recovery.load_recovery(path)
    assert loaded.status == "valid"
    assert loaded.payload == json.loads(workfile_json)

    # Duplicate key inside a v8 workfile (even if a second format pair downgrades to v1) is rejected.
    v1_tail = json.dumps(manuscript.empty_workfile(), ensure_ascii=False, separators=(",", ":"))[1:]
    downgraded = f'{{"format":"{manuscript.WORKFILE_FORMAT_V8}",{v1_tail}'
    inner_dup = (
        f'{{"format":"{recovery.RECOVERY_FORMAT}","saved_at":"2027-01-01T00:00:00+00:00",'
        f'"source_path":null,"dropped_conflicting_choices":0,"workfile":{downgraded}}}\n'
    )
    path.write_text(inner_dup, encoding="utf-8")
    assert recovery.load_recovery(path).status == "corrupt"


@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize("insertions", [("b",), ("d",), ("b", "d")])
def test_recovery_after_editing_at_empty_windows(tmp_path, side, insertions):
    from test_document_controller import edited_empty_windows

    payload = edited_empty_windows(side, insertions).reviews.file_payload()
    saved = manuscript.parse_workfile(manuscript.serialize_workfile(payload))
    path = tmp_path / "draft.json"
    recovery.save_recovery(path, payload)
    assert recovery.load_recovery(path).payload == saved


def test_load_recovery_handles_corrupt_and_truncated_files(tmp_path: Path) -> None:
    path = tmp_path / "recovery" / "draft.json"
    path.parent.mkdir(parents=True)

    for bad in (
        "{not valid json",
        json.dumps({"format": "wrong-format", "workfile_json": "{}"}),
        json.dumps({"format": recovery.RECOVERY_FORMAT_V1, "workfile_json": "{bad-workfile"}),
        json.dumps({"format": recovery.RECOVERY_FORMAT, "workfile": "not-a-dict"}),
        json.dumps({"format": recovery.RECOVERY_FORMAT, "workfile": {"format": "bad"}}),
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


def _view(path: Path) -> ManuscriptView:
    return ManuscriptView(ApiClient(None), recovery_path=path)


def _on_disk(folder: Path) -> list[str]:
    return sorted(recovery.load_recovery(path).payload["source"] for path in folder.glob("draft*.json"))


def test_closing_an_idle_second_window_keeps_the_first_windows_draft(tmp_path, monkeypatch, qapp) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    first, second = (_view(recovery.default_recovery_path()) for _ in range(2))
    first.source_edit.textCursor().insertText("第一个窗口打的字。")
    first._save_recovery_snapshot()
    first._drafts.wait()

    second.cancel_background_work(clear_recovery_draft=True)

    assert _on_disk(tmp_path / "WuwaTerm" / "recovery") == ["第一个窗口打的字。"]
    first.cancel_background_work(clear_recovery_draft=True)


_OTHER_WINDOW = """
import os
import sys
from pathlib import Path
from wuwaterm_client import manuscript, recovery
draft = Path(sys.argv[1])
lock = recovery.claim_draft(draft)
recovery.save_recovery(draft, manuscript.empty_workfile() | {"source": "another window", "direction": "en"})
print("ready", flush=True)
sys.stdin.read()
os._exit(0)  # gone as a killed window is: nothing unlocks
"""


def test_a_draft_is_offered_only_once_its_window_is_gone(tmp_path) -> None:
    folder = tmp_path / "recovery"
    theirs, own = folder / "draft-theirs.json", folder / "draft-own.json"
    src = str(Path(__file__).resolve().parents[1] / "src")
    window = subprocess.Popen([sys.executable, "-c", _OTHER_WINDOW, str(theirs)],
                              env={**os.environ, "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert window.stdout.readline() == "ready\n"
        assert recovery.offer_draft(own, bool) is None and theirs.exists()
    finally:
        window.communicate(timeout=30)
    assert theirs.with_name("draft-theirs.json.lock").exists()

    offer = recovery.offer_draft(own, bool)
    assert offer.path == theirs and offer.state.payload["source"] == "another window"
    offer.release()


def _left_behind(path: Path, source: str, written: int) -> None:
    recovery.save_recovery(path, manuscript.empty_workfile() | {"source": source, "direction": "en"})
    os.utime(path, (written, written))


def _press(view: ManuscriptView, label: str) -> None:
    next(button for button in view.recovery_banner.findChildren(QPushButton) if button.text() == label).click()


def test_every_draft_left_behind_can_be_had_back(tmp_path, monkeypatch, qapp) -> None:
    folder = tmp_path / "recovery"
    old, gone = "旧版本留下的。", "后来那个窗口打的。"
    _left_behind(folder / "draft.json", old, 1_000_000)  # the one draft of 0.26.0
    _left_behind(folder / "draft-gone.json", gone, 2_000_000)
    view = _view(folder / "draft-own.json")
    monkeypatch.setattr(view, "confirm_discard", lambda: True)
    assert gone in view.recovery_banner.message_text and "另有 1 份" in view.recovery_banner.message_text
    _press(view, strings.RECOVERY_NEXT_BUTTON)
    assert old in view.recovery_banner.message_text

    # This window's own work, and leaving it for a new document, touch neither.
    view.source_edit.textCursor().insertText("自己打的。")
    view._save_recovery_snapshot()
    view._drafts.wait()
    assert view.new_document() and view.recovery_banner.is_showing()
    assert _on_disk(folder) == sorted([old, gone])

    # A window opened meanwhile is offered the one this window is not showing.
    second = _view(folder / "draft-second.json")
    assert second.recovery_banner.is_showing() and recovery.claim_draft(folder / "draft-gone.json") is None
    assert "另有" not in second.recovery_banner.message_text
    second.cancel_background_work(clear_recovery_draft=True)

    # Restoring copies the old single draft to this window's and removes it, then the other is offered.
    _press(view, strings.RECOVERY_RESTORE_BUTTON)
    view._drafts.wait()
    assert view.source_edit.raw_text() == old and not (folder / "draft.json").exists()
    assert _on_disk(folder) == sorted([old, gone]) and gone not in view.source_edit.raw_text()
    assert "这是另一份" in view.recovery_banner.message_text and gone in view.recovery_banner.message_text

    # Replacing what was just restored asks first.
    monkeypatch.setattr(view, "confirm_discard", lambda: False)
    _press(view, strings.RECOVERY_RESTORE_BUTTON)
    assert view.source_edit.raw_text() == old and _on_disk(folder) == sorted([old, gone])

    _press(view, strings.RECOVERY_DISCARD_BUTTON)
    assert not view.recovery_banner.is_showing() and _on_disk(folder) == [old]
    view.cancel_background_work(clear_recovery_draft=True)
    assert list(folder.iterdir()) == []


def test_restoring_over_an_open_file_leaves_that_file_alone(tmp_path, monkeypatch, qapp) -> None:
    folder, opened = tmp_path / "recovery", tmp_path / "opened.json"
    _left_behind(folder / "draft-gone.json", "草稿。", 1_000_000)
    manuscript.save_workfile(opened, manuscript.empty_workfile() | {"source": "打开的文件。", "direction": "en"})
    before = opened.read_bytes()
    view = _view(folder / "draft-own.json")
    assert view.open_path(opened)
    view.source_edit.textCursor().insertText("改过。")
    asked: list[int] = []
    monkeypatch.setattr(view, "confirm_discard", lambda: asked.append(1) or True)

    _press(view, strings.RECOVERY_RESTORE_BUTTON)

    assert asked and view.source_edit.raw_text() == "草稿。" and view.document_path is None
    assert opened.read_bytes() == before
    view.cancel_background_work(clear_recovery_draft=True)


def test_only_drafts_are_left_of_killed_windows(tmp_path) -> None:
    folder = tmp_path / "recovery"
    live = recovery.claim_draft(folder / "draft-live.json")  # makes draft-live.json.lock
    for name in (".draft-live.json.tmp-2", "draft-gone.json.lock", ".draft-gone.json.tmp-1", ".draft.json.tmp-3"):
        (folder / name).write_text("", encoding="utf-8")

    assert recovery.offer_draft(folder / "draft-own.json", bool) is None

    assert sorted(path.name for path in folder.iterdir()) == [".draft-live.json.tmp-2", "draft-live.json.lock"]
    live.unlock()


def test_only_a_draft_with_nothing_in_it_is_removed(tmp_path) -> None:
    folder = tmp_path / "recovery"
    _left_behind(folder / "draft-real.json", "有字。", 3_000_000)
    _left_behind(folder / "draft-empty.json", "", 2_000_000)
    recovery.save_recovery(folder / "draft-profiles.json",  # no text, but something the person set
                           manuscript.empty_workfile() | {"entity_profiles": [
                               {"name": "今汐", "rendering": "Jinhsi", "pronoun": "she", "address": ""}]})
    os.utime(folder / "draft-profiles.json", (1_000_000, 1_000_000))
    _left_behind(folder / "draft-long.json", "长" * 5000, 500_000)  # counted by its size

    offer = recovery.offer_draft(folder / "draft-own.json", has_recovery_content)

    assert offer.path == folder / "draft-real.json" and offer.others == 2
    kept = ["draft-long.json", "draft-profiles.json", "draft-real.json"]
    assert sorted(path.name for path in folder.glob("*.json")) == kept
    offer.release()


def _drain_result(view):
    for _ in range(300):
        if view._draft_job is None:
            return
        QTest.qWait(10)
    pytest.fail("draft completion was not delivered")


def test_reading_does_not_postpone_or_repeat_a_pending_write(tmp_path, qapp) -> None:
    path = tmp_path / "draft-own.json"
    view = _view(path)
    try:
        timer = view._recovery_timer
        timer.setInterval(60_000)
        view.source_edit.textCursor().insertText("第一行。")
        clock = timer.timerId()
        assert timer.isActive()
        view._update_controls()
        view.source_edit.textCursor().insertText("继续输入。")
        assert timer.timerId() == clock
        timer.timeout.emit()
        assert view._drafts.wait()
        _drain_result(view)
        view._update_controls()
        assert not timer.isActive()
        assert recovery.load_recovery(path).payload["source"] == "第一行。继续输入。"
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_no_draft_is_written_without_its_lock(tmp_path, monkeypatch, qapp) -> None:
    folder = tmp_path / "recovery"
    held, claim = [False], manuscript_view.claim_draft
    monkeypatch.setattr(manuscript_view, "claim_draft", lambda path, **kw: claim(path, **kw) if held[0] else None)
    view = _view(folder / "draft-own.json")
    view.source_edit.textCursor().insertText("打的字。")

    def tries(count: int) -> None:
        for _ in range(count):
            assert view._recovery_timer.isActive()  # it tries again with no further edit
            view._recovery_timer.timeout.emit()
        view._drafts.wait()
        _drain_result(view)

    tries(2)
    assert not _on_disk(folder) and view.status_label.text() != strings.RECOVERY_SAVE_FAILED
    tries(1)
    assert view.status_label.text() == strings.RECOVERY_SAVE_FAILED
    view.status_label.setText("别的提示")
    tries(1)
    assert view.status_label.text() == "别的提示"  # told once

    view.status_label.setText(strings.RECOVERY_SAVE_FAILED)
    held[0] = True
    assert not view._recovery_timer.isActive()
    view.source_edit.insertPlainText("续")
    assert view._recovery_timer.interval() > 50000
    tries(1)
    assert _on_disk(folder) == ["打的字。续"] and view.status_label.text() == ""
    view.cancel_background_work(clear_recovery_draft=True)


def test_a_restored_draft_stays_in_its_file_and_becomes_the_windows(tmp_path, monkeypatch, qapp) -> None:
    folder = tmp_path / "recovery"
    gone = folder / "draft-gone.json"
    _left_behind(gone, "别的窗口打的。", 1_000_000)
    view = _view(folder / "draft-own.json")
    view.source_edit.textCursor().insertText("自己打的。")
    view._save_recovery_snapshot()
    view._drafts.wait()
    monkeypatch.setattr(view, "confirm_discard", lambda: True)  # give up what was typed

    _press(view, strings.RECOVERY_RESTORE_BUTTON)
    view._drafts.wait()

    assert view._recovery_path == gone and _on_disk(folder) == ["别的窗口打的。"]
    assert not view.recovery_banner.is_showing() and recovery.claim_draft(gone) is None
    view.cancel_background_work(clear_recovery_draft=True)
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize("fails", ["writing the copy", "removing the old file"])
def test_the_old_single_draft_goes_only_once_its_copy_is_on_disk(tmp_path, monkeypatch, qapp, fails) -> None:
    folder = tmp_path / "recovery"
    legacy, own = folder / "draft.json", folder / "draft-own.json"
    _left_behind(legacy, "旧版本留下的。", 1_000_000)
    view = _view(own)
    if fails == "writing the copy":
        def refuse(*args, **kwargs):
            raise PermissionError("in use")

        monkeypatch.setattr(manuscript_view, "save_recovery", refuse)
    else:
        unlink = Path.unlink

        def held(path, missing_ok=False):
            if path == legacy:
                raise PermissionError("in use")
            unlink(path, missing_ok)

        monkeypatch.setattr(Path, "unlink", held)

    _press(view, strings.RECOVERY_RESTORE_BUTTON)
    view._drafts.wait()

    assert view.source_edit.raw_text() == "旧版本留下的。" and legacy.exists()
    assert own.exists() == (fails == "removing the old file")
    assert not view.recovery_banner.is_showing()  # not offered to the window that has it
    second = _view(folder / "draft-second.json")
    assert not second.recovery_banner.is_showing()  # nor again in this run
    second.cancel_background_work()
    view.cancel_background_work()


def test_a_draft_that_cannot_be_removed_is_not_offered_again(tmp_path, monkeypatch, qapp) -> None:
    folder = tmp_path / "recovery"
    stuck = folder / "draft-stuck.json"
    _left_behind(stuck, "删不掉的。", 1_000_000)
    view = _view(folder / "draft-own.json")
    unlink = Path.unlink

    def held(path, missing_ok=False):
        if path == stuck:
            raise PermissionError("in use")
        unlink(path, missing_ok)

    monkeypatch.setattr(Path, "unlink", held)
    _press(view, strings.RECOVERY_DISCARD_BUTTON)

    assert stuck.exists() and not view.recovery_banner.is_showing()
    view.cancel_background_work()


def test_collection_stays_off_until_the_last_holder_leaves() -> None:
    first, second = gc_pause.paused(), gc_pause.paused()
    assert gc.isenabled()
    first.__enter__()
    second.__enter__()
    first.__exit__(None, None, None)  # two threads need not leave in the order they came
    assert not gc.isenabled()
    second.__exit__(None, None, None)
    assert gc.isenabled()


def test_chunked_recovery_write_matches_plain_json_byte_for_byte(tmp_path: Path) -> None:
    """Chunked C-speed envelope encoding must match a single json.dumps across chunk boundaries."""
    path = tmp_path / "recovery" / "draft-chunked.json"
    # Exercise chunk boundaries inside the escaped workfile string.
    line_s = '第"段"：包含\\反斜杠与😀表情。'
    line_t = 'Para "x": backslash \\ and emoji 😀.'
    count = 1200
    payload = manuscript.empty_workfile()
    payload.update(
        source="\n\n".join(f"{line_s}{i}" for i in range(count)),
        target="\n\n".join(f"{line_t}{i}" for i in range(count)),
        direction="en",
    )
    # One machine translation spans all paragraphs. Rebuilding from the two
    # texts alone would lose this link. Legacy runs count Unicode scalars.
    source_len, target_len = len(payload["source"]), len(payload["target"])
    legacy = {
        "version": 2,
        "flags": 0,
        "source": [source_len, 1],
        "target": [target_len, 1],
        "attrs": [[0], [1, 0]],
        "owners": [0],
        "units": [[[0, source_len], [0, target_len], [0, target_len], 0, 1, 1, []]],
        "removed_source": [],
        "removed_target": [],
    }
    recovery.save_recovery(path, payload | {"translation_state": legacy})
    raw = path.read_bytes()
    parsed = json.loads(raw.decode("utf-8"))
    assert parsed["format"] == recovery.RECOVERY_FORMAT and "workfile_json" not in parsed
    assert len(raw) > recovery._STRING_CHUNK
    expected = (json.dumps(parsed, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    assert raw == expected
    loaded = recovery.load_recovery(path)
    assert loaded.status == "valid"
    assert loaded.payload["source"] == payload["source"]
    assert loaded.payload["target"] == payload["target"]
    assert "translation_state" not in parsed
    state = loaded.payload["translation_state"]
    assert state["version"] == 3
    restored = decode(state, loaded.payload["source"], loaded.payload["target"])
    assert restored is not None
    result = plan(restored)
    assert not result.pending and not result.unresolved
    (unit,) = result.done
    assert (unit["start"], unit["end"], unit["origin"]) == (0, source_len, "machine")
    assert unit["target"] == payload["target"]


def test_oversize_snapshot_keeps_last_readable_draft_until_an_edit_fits(tmp_path, monkeypatch, qapp):
    path = tmp_path / "draft-own.json"
    view = _view(path)
    try:
        view.source_edit.textCursor().insertText("今汐")
        assert view._save_recovery_snapshot() and view._drafts.wait()
        _drain_result(view)
        original = path.read_bytes()
        monkeypatch.setattr(recovery, "_MAX_ENVELOPE_BYTES", len(original))
        view.source_edit.textCursor().insertText("\n\n漂泊者")
        assert view._save_recovery_snapshot()
        assert not view._drafts.wait()
        _drain_result(view)
        assert path.read_bytes() == original
        assert not list(path.parent.glob("*.tmp-*"))
        assert recovery.load_recovery(path).payload["source"] == "今汐"
        assert view.source_edit.raw_text() == "今汐\n\n漂泊者"
        assert view.status_label.text() == strings.RECOVERY_TOO_LARGE
        assert not view._recovery_timer.isActive()
        view.source_edit.selectAll()
        view.source_edit.insertPlainText("角")
        assert view._recovery_timer.isActive()
        view._recovery_timer.timeout.emit()
        assert view._drafts.wait()
        _drain_result(view)
        assert recovery.load_recovery(path).payload["source"] == "角"
        assert view.status_label.text() != strings.RECOVERY_TOO_LARGE
    finally:
        view.cancel_background_work(clear_recovery_draft=True)


def test_io_failure_retries_three_times_then_waits_for_activation(tmp_path, monkeypatch, qapp):
    path = tmp_path / "draft-own.json"
    view = _view(path)
    save = manuscript_view.save_recovery

    def fail(*args, **kwargs):
        raise OSError("busy")

    try:
        view.source_edit.textCursor().insertText("未保存")
        monkeypatch.setattr(manuscript_view, "save_recovery", fail)
        for delay in (1500, 3000, 15000, 60000):
            assert view._recovery_timer.isActive() and view._recovery_timer.interval() == delay
            view._recovery_timer.timeout.emit()
            assert not view._drafts.wait()
            _drain_result(view)
        assert not view._recovery_timer.isActive()
        assert view.status_label.text() == strings.RECOVERY_SAVE_FAILED
        monkeypatch.setattr(manuscript_view, "save_recovery", save)
        view.retry_unprotected_draft()
        assert view._draft_job is None
        monkeypatch.setattr(manuscript_view, "monotonic", lambda: view._draft_resume_at + 1)
        view.retry_unprotected_draft()
        assert view._drafts.wait()
        _drain_result(view)
        assert not view._recovery_timer.isActive()
        assert view.status_label.text() != strings.RECOVERY_SAVE_FAILED
        assert recovery.load_recovery(path).payload["source"] == "未保存"

        # Discard before the queued failure reaches the UI. It must not restart the timer.
        monkeypatch.setattr(manuscript_view, "save_recovery", fail)
        assert view._save_recovery_snapshot()
        assert not view._drafts.wait()
        view._clear_recovery_draft()
        qapp.processEvents()
        assert not view._recovery_timer.isActive() and not path.exists()
    finally:
        view.cancel_background_work(clear_recovery_draft=True)


def test_a_refused_draft_write_is_told_at_once_and_written_once_allowed(tmp_path, monkeypatch, qapp) -> None:
    folder = tmp_path / "recovery"
    path = folder / "draft-own.json"
    view = _view(path)
    open_file = os.open
    refused = [True]

    def guarded(name, flags, *args, **kwargs):
        if refused[0] and flags & os.O_CREAT and Path(name).parent == folder and ".tmp-" in str(name):
            error = PermissionError(13, "denied", str(name))
            error.winerror = 5
            raise error
        return open_file(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", guarded)
    try:
        view.source_edit.textCursor().insertText("未保存")
        assert view._save_recovery_snapshot() and not view._drafts.wait()
        _drain_result(view)
        assert view.status_label.text() == strings.RECOVERY_SAVE_FAILED
        assert not view._recovery_timer.isActive() and not path.exists()
        assert view.draft_warning.is_showing()
        refused[0] = False
        view.draft_warning.findChildren(QPushButton)[0].click()
        assert view._drafts.wait()
        _drain_result(view)
        assert view.status_label.text() != strings.RECOVERY_SAVE_FAILED
        assert recovery.load_recovery(path).payload["source"] == "未保存"

        # A manual save elsewhere goes through while the draft is still refused.
        refused[0] = True
        view.source_edit.textCursor().insertText("的新内容")
        assert view._save_recovery_snapshot()
        saved_out = tmp_path / "saved.wuwaterm"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(saved_out), ""))
        assert view.save_document(save_as=True) and saved_out.exists() and not path.exists()
    finally:
        view.cancel_background_work(clear_recovery_draft=True)


def _next_run(monkeypatch, folder: Path) -> ManuscriptView:
    """A window of a later run: nothing remembered in memory is left."""
    monkeypatch.setattr(recovery, "_DONE_WITH", {})
    monkeypatch.setattr(recovery, "_SEEN", {})
    return _view(folder / f"draft-{os.urandom(4).hex()}.json")


def _killed(view: ManuscriptView) -> None:
    """Gone without clearing its draft."""
    view._recovery_timer.stop()
    view._draft_lock.unlock()
    view._draft_lock = None


@pytest.mark.parametrize("readable", [True, False], ids=["kept readable", "no longer readable"])
def test_a_draft_a_save_could_not_remove_is_not_offered_by_a_later_run(
    tmp_path, monkeypatch, qapp, readable
) -> None:
    folder, saved = tmp_path / "recovery", tmp_path / "saved.wuwaterm"
    path = folder / "draft-own.json"
    view = _view(path)
    view.source_edit.textCursor().insertText("旧内容。")
    assert view._save_recovery_snapshot() and view._drafts.wait()
    unlink = Path.unlink

    def refused(target, missing_ok=False):
        if target == path:
            raise PermissionError(13, "denied", str(target))
        unlink(target, missing_ok)

    monkeypatch.setattr(Path, "unlink", refused)
    opened = Path.open
    if not readable:
        def unread(target, mode="r", *args, **kwargs):
            if target == path and "r" in mode:
                raise PermissionError(13, "denied", str(target))
            return opened(target, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", unread)
    view.source_edit.textCursor().insertText("新内容。")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(saved), ""))
    assert view.save_document(save_as=True) and path.exists()
    monkeypatch.setattr(Path, "open", opened)

    later = _next_run(monkeypatch, folder)  # still not removable
    assert not later.recovery_banner.is_showing() and path.exists()

    monkeypatch.setattr(Path, "unlink", unlink)
    later = _next_run(monkeypatch, folder)
    assert not later.recovery_banner.is_showing() and not path.exists()
    assert not list((tmp_path / "recovery-done").iterdir())
    assert manuscript.load_workfile(saved)["source"] == "旧内容。新内容。"


def test_work_written_to_that_file_afterwards_is_offered(tmp_path, monkeypatch, qapp) -> None:
    folder, saved = tmp_path / "recovery", tmp_path / "saved.wuwaterm"
    path = folder / "draft-own.json"
    view = _view(path)
    view.source_edit.textCursor().insertText("旧内容。")
    assert view._save_recovery_snapshot() and view._drafts.wait()
    unlink = Path.unlink

    def refused(target, missing_ok=False):
        if target == path:
            raise PermissionError(13, "denied", str(target))
        unlink(target, missing_ok)

    monkeypatch.setattr(Path, "unlink", refused)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(saved), ""))
    assert view.save_document(save_as=True)
    monkeypatch.setattr(Path, "unlink", unlink)
    view.source_edit.textCursor().insertText("还没保存。")
    assert view._save_recovery_snapshot() and view._drafts.wait()
    _killed(view)

    later = _next_run(monkeypatch, folder)
    assert later.recovery_banner.is_showing()
    _press(later, strings.RECOVERY_RESTORE_BUTTON)
    assert later.source_edit.raw_text() == "旧内容。还没保存。"
    later.cancel_background_work(clear_recovery_draft=True)


def test_stale_window_can_save_its_own_copy_without_losing_either_edit(tmp_path, monkeypatch, qapp):
    path, copy = tmp_path / "shared.wuwaterm", tmp_path / "copy.wuwaterm"
    manuscript.save_workfile(path, manuscript.empty_workfile() | {"source": "甲。\n\n乙。", "direction": "en"})
    first, second = _view(tmp_path / "draft-a.json"), _view(tmp_path / "draft-b.json")
    assert first.open_path(path) and second.open_path(path)
    first.source_edit.textCursor().insertText("一")
    assert first.save_document()
    cursor = second.source_edit.textCursor()
    cursor.movePosition(cursor.MoveOperation.End)
    cursor.insertText("二")
    assert second._save_recovery_snapshot() and second._drafts.wait()
    monkeypatch.setattr(QMessageBox, "exec", lambda _: QMessageBox.StandardButton.Cancel)
    assert not second.save_document()
    assert second.document_dirty and second.document_path == path
    assert recovery.load_recovery(second._recovery_path).payload["source"] == "甲。\n\n乙。二"
    monkeypatch.setattr(QMessageBox, "exec", lambda _: QMessageBox.StandardButton.Save)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(copy), ""))
    assert second.save_document()
    assert second.document_path == copy and not second.document_dirty
    assert manuscript.load_workfile(copy)["source"] == "甲。\n\n乙。二"
    assert manuscript.load_workfile(path)["source"] == "一甲。\n\n乙。"


def test_save_checks_the_last_written_bytes_and_detects_deletion(tmp_path, monkeypatch, qapp):
    path = tmp_path / "shared.wuwaterm"
    view = _view(tmp_path / "draft-own.json")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(path), ""))
    monkeypatch.setattr(QMessageBox, "exec", lambda _: QMessageBox.StandardButton.Cancel)
    view.source_edit.insertPlainText("甲")
    assert view.save_document()
    view.source_edit.insertPlainText("乙")
    assert view.save_document()
    saved = path.read_bytes()
    external = saved.replace("甲乙".encode(), "丙丁".encode())
    assert len(external) == len(saved) and external != saved
    path.write_bytes(external)
    view.source_edit.insertPlainText("戊")
    assert not view.save_document()
    assert path.read_bytes() == external and view.document_dirty
    path.unlink()
    assert not view.save_document()
    assert not path.exists() and view.document_dirty
    path.write_bytes(saved)
    assert view.save_document()
    assert manuscript.load_workfile(path)["source"] == "甲乙戊"


def test_save_checks_under_lock_after_flushing_the_replacement(tmp_path, monkeypatch, qapp):
    path = tmp_path / "shared.wuwaterm"
    manuscript.save_workfile(path, manuscript.empty_workfile() | {"source": "原稿", "direction": "en"})
    view = ManuscriptView(ApiClient(None))
    assert view.open_path(path)
    view.source_edit.insertPlainText("修改")
    lock = QLockFile(str(path) + ".lock")
    assert lock.tryLock(0)
    try:
        assert not view.save_document()
        assert view.document_dirty and manuscript.load_workfile(path)["source"] == "原稿"
    finally:
        lock.unlock()

    # A sync tool can publish a new version while the temporary file is flushing.
    fsync = os.fsync

    def sync_and_edit(fd):
        fsync(fd)
        path.write_bytes(b"external")

    monkeypatch.setattr(os, "fsync", sync_and_edit)
    monkeypatch.setattr(QMessageBox, "exec", lambda _: QMessageBox.StandardButton.Cancel)
    assert not view.save_document()
    assert view.document_dirty and path.read_bytes() == b"external"
    assert not list(tmp_path.glob(f".{path.name}.tmp-*"))
    assert not Path(lock.fileName()).exists()


def test_a_killed_windows_draft_is_offered_though_its_manuscript_has_changed_since(
    tmp_path, monkeypatch, qapp
) -> None:
    folder, saved = tmp_path / "recovery", tmp_path / "saved.wuwaterm"
    manuscript.save_workfile(saved, manuscript.empty_workfile() | {"source": "已保存。", "direction": "en"})
    view = _view(folder / "draft-own.json")
    assert view.open_path(saved)
    view.source_edit.textCursor().insertText("没保存。")
    assert view._save_recovery_snapshot() and view._drafts.wait()
    _killed(view)
    # Another window or a sync tool saves over the manuscript: the typing is only in the draft.
    manuscript.save_workfile(saved, manuscript.empty_workfile() | {"source": "别处改的。", "direction": "en"})

    later = _next_run(monkeypatch, folder)
    assert later.recovery_banner.is_showing()
    _press(later, strings.RECOVERY_RESTORE_BUTTON)
    assert "没保存。" in later.source_edit.raw_text()
    assert later._drafts.wait()
    monkeypatch.setattr(QMessageBox, "exec", lambda _: QMessageBox.StandardButton.Cancel)
    assert not later.save_document()
    assert later.document_dirty and later.document_path == saved
    assert manuscript.load_workfile(saved)["source"] == "别处改的。"
    assert recovery.load_recovery(later._recovery_path).payload["source"] == later.source_edit.raw_text()
    later.cancel_background_work(clear_recovery_draft=True)


def _join_unlocks() -> None:
    for thread in threading.enumerate():
        if thread.name == "recovery-unlock":
            thread.join(30)
            assert not thread.is_alive()


def test_a_lock_that_is_slow_to_go_does_not_hold_up_the_caller() -> None:
    leave, gone = threading.Event(), threading.Event()

    class Slow:
        def unlock(self) -> None:
            leave.wait(10)
            gone.set()

    started = time.monotonic()
    recovery.release_lock(Slow())
    assert time.monotonic() - started < 5 and not gone.is_set()
    leave.set()
    _join_unlocks()
    assert gone.is_set()


@pytest.mark.skipif(os.name != "nt", reason="an open file refuses deletion on Windows")
def test_saving_does_not_wait_for_a_lock_file_that_cannot_be_deleted(tmp_path, monkeypatch, qapp) -> None:
    folder, saved = tmp_path / "recovery", tmp_path / "saved.wuwaterm"
    path = folder / "draft-own.json"
    lock_file = path.with_name(f"{path.name}.lock")
    view = _view(path)
    view.source_edit.textCursor().insertText("旧内容。")
    assert view._save_recovery_snapshot() and view._drafts.wait()
    view.source_edit.textCursor().insertText("新内容。")
    view._path = saved
    # Windows deletes no file that is held open like this, whatever the account may do.
    with path.open("rb"), lock_file.open("rb"):
        assert view.save_document()
        # Qt keeps trying for seconds to delete the lock file: the save did not wait for that.
        assert any(thread.name == "recovery-unlock" for thread in threading.enumerate())
        assert path.exists() and lock_file.exists()

    # The lock can be taken again while the old one is still being let go, and keeps.
    lock = recovery.claim_draft(path)
    assert lock is not None
    _join_unlocks()
    assert lock_file.exists() and recovery.claim_draft(path) is None
    recovery.release_lock(lock)

    later = _next_run(monkeypatch, folder)
    assert not later.recovery_banner.is_showing() and not path.exists()


def test_claim_draft_waits_for_slow_release_and_never_loses_new_lock(tmp_path, monkeypatch) -> None:
    """Deterministic cross-platform reproduction of the 0.1s release_lock race:
    re-claiming the same draft while the prior unlock() is still running must
    wait for the prior unlock() to finish, succeed instead of returning None,
    and never allow the old unlock() to delete the newly acquired lock file."""
    path = tmp_path / "recovery" / "draft-race.json"
    lock_file = path.with_name(f"{path.name}.lock")
    real_lock_of = recovery._lock_of
    unlock_entered, unlock_gate = threading.Event(), threading.Event()
    events: list[str] = []
    created = 0

    class _TrackedLock:
        def __init__(self, inner, *, slow_unlock: bool) -> None:
            self._inner = inner
            self._slow_unlock = slow_unlock
            self.LockError = inner.LockError

        def tryLock(self, timeout: int = 0) -> bool:
            events.append("trylock_enter")
            ok = self._inner.tryLock(timeout)
            if ok:
                events.append("trylock_ok")
            return ok

        def unlock(self) -> None:
            events.append("unlock_enter")
            if self._slow_unlock:
                unlock_entered.set()
                assert unlock_gate.wait(5)
            self._inner.unlock()
            events.append("unlock_exit")

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    def wrapped_lock_of(target: Path):
        nonlocal created
        inner = real_lock_of(target)
        if target == path:
            created += 1
            return _TrackedLock(inner, slow_unlock=(created == 1))
        return inner

    monkeypatch.setattr(recovery, "_lock_of", wrapped_lock_of)
    try:
        lock1 = recovery.claim_draft(path)
        assert lock1 is not None and lock_file.exists()

        # release_lock() returns promptly while unlock() is still blocked.
        started = time.monotonic()
        recovery.release_lock(lock1)
        assert time.monotonic() - started < 2.0
        assert unlock_entered.wait(2.0)
        assert any(t.name == "recovery-unlock" and t.is_alive() for t in threading.enumerate())
        assert recovery._held(path) is False

        # Concurrent same-process claim_draft(path) waits for lock1.unlock() instead of failing.
        claimed: list = []
        claim_done = threading.Event()

        def reclaim() -> None:
            claimed.append(recovery.claim_draft(path))
            claim_done.set()

        claimer = threading.Thread(target=reclaim)
        claimer.start()
        time.sleep(0.05)
        assert not claim_done.is_set()

        # Let the slow unlock complete; claimer must now acquire a fresh lock cleanly.
        unlock_gate.set()
        assert claim_done.wait(5.0)
        claimer.join(5.0)
        _join_unlocks()

        lock2 = claimed[0]
        assert lock2 is not None
        assert lock_file.exists()
        assert recovery.claim_draft(path) is None
        # Strict lifecycle serialization: lock1's unlock finished BEFORE lock2's tryLock ran.
        assert events.index("unlock_exit") < events.index("trylock_enter", 1)

        # A stale duplicate release of lock1 must never disturb lock2's hold.
        recovery.release_lock(lock1)
        assert lock_file.exists() and recovery.claim_draft(path) is None

        recovery.release_lock(lock2)
        _join_unlocks()
        assert not lock_file.exists()
        assert recovery._lock_key(lock_file) not in recovery._LOCK_SLOTS
    finally:
        unlock_gate.set()
        _join_unlocks()


def test_claim_draft_recovers_orphaned_self_pid_lock_without_breaking_raw_qlockfile(tmp_path, monkeypatch) -> None:
    """When Windows blocks DeleteFileW past Qt's ~8s unlock retry window, unlock()
    exits leaving our own live PID in the .lock file. Same-process claim_draft()
    must recover that orphaned file once deletable, while an unrelated raw
    QLockFile held in the same process must still deny claim_draft()."""
    path = tmp_path / "recovery" / "draft-orphan.json"
    lock_file = path.with_name(f"{path.name}.lock")
    real_lock_of = recovery._lock_of
    created = 0

    class _OrphaningLock:
        def __init__(self, inner) -> None:
            self._inner = inner
            self.LockError = inner.LockError

        def unlock(self) -> None:
            # Snapshot exact lock file bytes, unlock inner, then restore the file
            # to simulate Qt's ~8s DeleteFileW retry giving up with our PID still on disk.
            saved = lock_file.read_bytes()
            self._inner.unlock()
            lock_file.write_bytes(saved)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    def wrapped_lock_of(target: Path):
        nonlocal created
        inner = real_lock_of(target)
        if target == path:
            created += 1
            if created == 1:
                return _OrphaningLock(inner)
        return inner

    monkeypatch.setattr(recovery, "_lock_of", wrapped_lock_of)
    lock1 = recovery.claim_draft(path)
    assert lock1 is not None
    recovery.release_lock(lock1)
    _join_unlocks()
    assert lock_file.exists()
    assert recovery._held(path) is False

    # Same-process claim_draft() recovers the orphaned self-PID lock file cleanly.
    lock2 = recovery.claim_draft(path)
    assert lock2 is not None and lock_file.exists()
    assert recovery._held(path) is True
    recovery.release_lock(lock2)
    _join_unlocks()
    assert not lock_file.exists()

    # By contrast, a raw external QLockFile held directly in this process (not released
    # by release_lock) must still block claim_draft().
    raw = QLockFile(str(lock_file))
    raw.setStaleLockTime(0)
    assert raw.tryLock(0)
    try:
        assert recovery.claim_draft(path) is None
    finally:
        raw.unlock()


def test_slow_release_on_one_draft_does_not_block_other_drafts(tmp_path, monkeypatch) -> None:
    """Per-path lock lifecycle serialization must never block independent drafts."""
    folder = tmp_path / "recovery"
    path_a, path_b = folder / "draft-a.json", folder / "draft-b.json"
    real_lock_of = recovery._lock_of
    entered_a, gate_a = threading.Event(), threading.Event()

    class _SlowA:
        def __init__(self, inner) -> None:
            self._inner = inner
            self.LockError = inner.LockError

        def unlock(self) -> None:
            entered_a.set()
            assert gate_a.wait(5)
            self._inner.unlock()

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    monkeypatch.setattr(recovery, "_lock_of", lambda p: _SlowA(real_lock_of(p)) if p == path_a else real_lock_of(p))
    try:
        lock_a = recovery.claim_draft(path_a)
        assert lock_a is not None
        recovery.release_lock(lock_a)
        assert entered_a.wait(2.0)

        started = time.monotonic()
        lock_b = recovery.claim_draft(path_b)
        assert lock_b is not None
        assert recovery._held(path_b) is True
        recovery.release_lock(lock_b)
        assert time.monotonic() - started < 1.0
        assert not path_b.with_name(f"{path_b.name}.lock").exists()
    finally:
        gate_a.set()
        _join_unlocks()
        assert not path_a.with_name(f"{path_a.name}.lock").exists()


def test_stale_duplicate_release_never_pollutes_orphaned_info_or_steals_live_qlockfile(tmp_path) -> None:
    """Calling release_lock() again with an already-released lock after an
    unrelated raw QLockFile acquires the same path must not pollute orphaned_info
    or let a later claim_draft() delete the live lock file."""
    path = tmp_path / "recovery" / "draft-dup-release.json"
    lock_file = path.with_name(f"{path.name}.lock")
    l1 = recovery.claim_draft(path)
    assert l1 is not None
    assert recovery.release_lock(l1) is True
    _join_unlocks()
    assert not lock_file.exists()

    raw = QLockFile(str(lock_file))
    raw.setStaleLockTime(0)
    assert raw.tryLock(0)
    try:
        assert recovery.release_lock(l1) is True
        _join_unlocks()
        assert raw.isLocked() is True
        assert lock_file.exists()
        assert recovery._lock_key(lock_file) not in recovery._LOCK_SLOTS
        assert recovery.claim_draft(path) is None
        assert raw.isLocked() is True and lock_file.exists()
    finally:
        raw.unlock()


def test_draft_writer_retire_rotates_path_on_slow_unlock_so_next_save_never_blocks(
    tmp_path, monkeypatch, qapp
) -> None:
    """When release_lock() is still running in the background after retire(),
    DraftWriter.retire() must rotate to a fresh draft path so subsequent edits
    never block the UI thread waiting on the old lock file."""
    folder = tmp_path / "recovery"
    path = folder / "draft-slow-retire.json"
    real_lock_of = recovery._lock_of
    entered, gate = threading.Event(), threading.Event()

    class _SlowRetireLock:
        def __init__(self, inner) -> None:
            self._inner = inner
            self.LockError = inner.LockError

        def unlock(self) -> None:
            entered.set()
            assert gate.wait(5)
            self._inner.unlock()

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    monkeypatch.setattr(recovery, "_lock_of", lambda p: _SlowRetireLock(real_lock_of(p)) if p == path else real_lock_of(p))
    view = _view(path)
    try:
        view.source_edit.insertPlainText("已保存内容")
        assert view._save_recovery_snapshot() and view._drafts.wait()
        _drain_result(view)

        started = time.monotonic()
        view._clear_recovery_draft()
        assert time.monotonic() - started < 1.0
        assert entered.wait(2.0)
        assert view._recovery_path != path

        # Subsequent edit & draft snapshot immediately claims the rotated path without waiting for `path`.
        save_started = time.monotonic()
        view.source_edit.insertPlainText("继续编辑")
        assert view._save_recovery_snapshot()
        assert time.monotonic() - save_started < 1.0
        assert view._drafts.wait()
        _drain_result(view)
        assert recovery.load_recovery(view._recovery_path).payload["source"] == "已保存内容继续编辑"
    finally:
        gate.set()
        _join_unlocks()
        view.cancel_background_work(clear_recovery_draft=True)
        assert not path.with_name(f"{path.name}.lock").exists()


def test_orphaned_info_survives_transient_unreadable_lock_and_permission_error(tmp_path, monkeypatch) -> None:
    """Transient PermissionError or unreadable lock file during claim_draft()
    must preserve orphaned_info until the lock is actually acquired, deleted, or
    observed to belong to another holder."""
    path = tmp_path / "recovery" / "draft-orphan-retry.json"
    lock_file = path.with_name(f"{path.name}.lock")
    real_lock_of = recovery._lock_of
    phase = ["orphan"]

    class _OrphaningLock:
        def __init__(self, inner) -> None:
            self._inner = inner
            self.LockError = inner.LockError

        def unlock(self) -> None:
            saved = lock_file.read_bytes()
            self._inner.unlock()
            lock_file.write_bytes(saved)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    class _PermDeniedLock:
        LockError = QLockFile.LockError

        def tryLock(self, _timeout: int = 0) -> bool:
            return False

        def error(self):
            return QLockFile.LockError.PermissionError

        def removeStaleLockFile(self) -> bool:
            return False

    class _UnreadableInfoLock:
        def __init__(self, inner) -> None:
            self._inner = inner
            self.LockError = inner.LockError

        def tryLock(self, _timeout: int = 0) -> bool:
            return False

        def removeStaleLockFile(self) -> bool:
            return False

        def getLockInfo(self):
            return (0, "", "")

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    def wrapped_lock_of(target: Path):
        inner = real_lock_of(target)
        if target != path:
            return inner
        mode = phase[0]
        if mode == "orphan":
            return _OrphaningLock(inner)
        if mode == "perm":
            return _PermDeniedLock()
        if mode == "unreadable":
            return _UnreadableInfoLock(inner)
        return inner

    monkeypatch.setattr(recovery, "_lock_of", wrapped_lock_of)
    l1 = recovery.claim_draft(path)
    assert l1 is not None
    recovery.release_lock(l1)
    _join_unlocks()
    assert lock_file.exists()

    # 1. Transient PermissionError on writing=True must preserve orphaned_info.
    phase[0] = "perm"
    with pytest.raises(PermissionError):
        recovery.claim_draft(path, writing=True)

    # 2. Transient unreadable lock info (getLockInfo -> None) must preserve orphaned_info.
    phase[0] = "unreadable"
    assert recovery.claim_draft(path) is None

    # 3. Once readable again, claim_draft() still recovers the orphaned self-PID lock.
    phase[0] = "normal"
    l2 = recovery.claim_draft(path)
    assert l2 is not None and lock_file.exists()
    recovery.release_lock(l2)
    _join_unlocks()
    assert not lock_file.exists()


def test_concurrent_release_cannot_join_unstarted_thread(tmp_path, monkeypatch) -> None:
    path = tmp_path / "recovery" / "draft-duplicate-release.json"
    lock = recovery.claim_draft(path)
    assert lock is not None
    real_start = threading.Thread.start
    enter, proceed, second_enter = threading.Event(), threading.Event(), threading.Event()
    errors = []

    def delay_start(thread):
        if thread.name == "recovery-unlock":
            enter.set()
            assert proceed.wait(5)
        return real_start(thread)

    def release(entered=None):
        if entered:
            entered.set()
        try:
            recovery.release_lock(lock)
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(threading.Thread, "start", delay_start)
    first = threading.Thread(target=release)
    second = threading.Thread(target=release, args=(second_enter,))
    first.start()
    try:
        assert enter.wait(5)
        second.start()
        assert second_enter.wait(5)
        # Previously the duplicate joined the published but unstarted worker.
        second.join(0.2)
    finally:
        proceed.set()
        first.join(5)
        if second.ident is not None:
            second.join(5)
        _join_unlocks()
    assert not first.is_alive() and not second.is_alive()
    assert not errors
    assert not path.with_name(f"{path.name}.lock").exists()


def test_release_lock_thread_start_failure_rolls_back_slot_without_deadlock(tmp_path, monkeypatch) -> None:
    """If Thread.start() fails inside release_lock(), the path slot must roll
    back to the existing held owner and wake waiters instead of deadlocking."""
    path = tmp_path / "recovery" / "draft-start-fail.json"
    lock_file = path.with_name(f"{path.name}.lock")
    l1 = recovery.claim_draft(path)
    assert l1 is not None

    real_start = threading.Thread.start
    failed_once = [False]

    def fail_once(self):
        if self.name == "recovery-unlock" and not failed_once[0]:
            failed_once[0] = True
            raise RuntimeError("cannot start thread")
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", fail_once)
    with pytest.raises(RuntimeError, match="cannot start thread"):
        recovery.release_lock(l1)

    # The failed start did not unlock the file or abandon the original owner.
    assert lock_file.exists() and recovery.claim_draft(path) is None
    assert recovery.release_lock(l1) is True
    _join_unlocks()
    assert not lock_file.exists()
    l2 = recovery.claim_draft(path)
    assert l2 is not None
    recovery.release_lock(l2)
    _join_unlocks()
    assert not lock_file.exists()


def _left_and_dealt_with(monkeypatch, *paths: Path) -> None:
    """Drafts whose removal was refused after they were dealt with."""
    unlink = Path.unlink
    with monkeypatch.context() as patch:
        def refused(target, missing_ok=False):
            if target in paths:
                raise PermissionError(13, "denied", str(target))
            unlink(target, missing_ok)

        patch.setattr(Path, "unlink", refused)
        for path in paths:
            recovery.remove_draft(path)


def _offered(monkeypatch, folder: Path) -> str | None:
    """The text a later run offers first, if any."""
    monkeypatch.setattr(recovery, "_DONE_WITH", {})
    monkeypatch.setattr(recovery, "_SEEN", {})
    offer = recovery.offer_draft(folder / "draft-own.json", has_recovery_content)
    if offer is None:
        return None
    offer.release()
    return offer.state.payload["source"]


def test_another_draft_of_the_same_size_and_time_is_still_offered(tmp_path, monkeypatch) -> None:
    folder = tmp_path / "recovery"
    path = folder / "draft-gone.json"
    _left_behind(path, "旧内容。", 1_000_000)
    _left_and_dealt_with(monkeypatch, path)
    before = path.stat()
    recovery.save_recovery(path, manuscript.empty_workfile() | {"source": "新内容。", "direction": "en"})
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)

    assert _offered(monkeypatch, folder) == "新内容。" and path.exists()


def test_two_windows_marking_their_drafts_at_once_keep_both_marks(tmp_path, monkeypatch) -> None:
    folder = tmp_path / "recovery"
    first, second = folder / "draft-first.json", folder / "draft-second.json"
    _left_behind(first, "第一份。", 1_000_000)
    _left_behind(second, "第二份。", 2_000_000)
    write, meet = recovery.atomic_write_bytes, threading.Barrier(2, timeout=10)

    def together(destination, content):
        meet.wait()  # both have read whatever they read before either writes
        write(destination, content)

    unlink = Path.unlink

    def refused(target, missing_ok=False):
        if target in (first, second):
            raise PermissionError(13, "denied", str(target))
        unlink(target, missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", refused)
        with monkeypatch.context() as writing:
            writing.setattr(recovery, "atomic_write_bytes", together)
            windows = [threading.Thread(target=recovery.remove_draft, args=(path,)) for path in (first, second)]
            for window in windows:
                window.start()
            for window in windows:
                window.join(30)
        assert not meet.broken
        assert _offered(monkeypatch, folder) is None and first.exists() and second.exists()

    assert _offered(monkeypatch, folder) is None and not list(folder.glob("*.json"))


@pytest.mark.parametrize("mark", [
    b"", b"not a digest", b"0" * 64, b"0" * 4_000_000, b"[" * 200_000, b"\xff\xfe\x00", None,
], ids=["empty", "text", "another digest", "oversized", "deeply nested", "binary", "a directory"])
def test_a_mark_that_cannot_be_trusted_keeps_the_draft(tmp_path, monkeypatch, mark) -> None:
    folder = tmp_path / "recovery"
    path = folder / "draft-gone.json"
    _left_behind(path, "还在。", 1_000_000)
    written = tmp_path / "recovery-done" / "draft-gone.json.done"
    if mark is None:
        written.mkdir(parents=True)
    else:
        written.parent.mkdir()
        written.write_bytes(mark)

    assert _offered(monkeypatch, folder) == "还在。" and path.exists()


def test_valid_digest_with_a_trailing_byte_still_offers_the_original_draft(tmp_path, monkeypatch):
    folder = tmp_path / "recovery"
    path = folder / "draft-gone.json"
    _left_behind(path, "还在。", 1_000_000)
    original = path.read_bytes()
    mark = tmp_path / "recovery-done" / "draft-gone.json.done"
    mark.parent.mkdir()
    mark.write_bytes(hashlib.sha256(original).hexdigest().encode("ascii") + b"x")

    assert _offered(monkeypatch, folder) == "还在。"
    assert path.read_bytes() == original


def test_a_mark_goes_with_its_draft(tmp_path, monkeypatch) -> None:
    folder, marks = tmp_path / "recovery", tmp_path / "recovery-done"
    removed, gone = folder / "draft-removed.json", folder / "draft-gone.json"
    _left_behind(removed, "这次删掉。", 1_000_000)
    _left_behind(gone, "别人删掉。", 2_000_000)
    _left_and_dealt_with(monkeypatch, removed, gone)
    assert sorted(mark.name for mark in marks.iterdir()) == ["draft-gone.json.done", "draft-removed.json.done"]

    recovery.remove_draft(removed)
    assert [mark.name for mark in marks.iterdir()] == ["draft-gone.json.done"]
    gone.unlink()
    assert _offered(monkeypatch, folder) is None and not list(marks.iterdir())


def test_busy_writer_freezes_native_state_and_coalesces_edits(tmp_path, monkeypatch, qapp):
    path = tmp_path / "draft.json"
    view = _view(path)
    release, entered = threading.Event(), threading.Event()
    calls, written = [], []
    fields, save = manuscript_view.freeze, manuscript_view.save_recovery

    def capture(doc, **kw):
        assert threading.current_thread() is threading.main_thread()
        calls.append(doc.source)
        return fields(doc, **kw)

    def slow(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        save(*args, **kwargs)
        payload = recovery.load_recovery(path).payload
        written.append(payload["source"])
        assert decode(payload["translation_state"], payload["source"], payload["target"])

    monkeypatch.setattr(manuscript_view, "freeze", capture)
    monkeypatch.setattr(manuscript_view, "save_recovery", slow)
    try:
        view.source_edit.insertPlainText("A")
        assert view._save_recovery_snapshot() and entered.wait(2)
        for char in "BCD":
            view.source_edit.insertPlainText(char)
            assert not view._save_recovery_snapshot()
        assert calls == ["A"] and not view._recovery_timer.isActive()
        release.set()
        _drain_result(view)
        assert written == calls == ["A", "ABCD"]
        assert view.draft_warning is None or not view.draft_warning.is_showing()
    finally:
        release.set()
        view.cancel_background_work(clear_recovery_draft=True)


def test_slow_retired_draft_keeps_lock_until_cleanup(tmp_path, monkeypatch, qapp, caplog):
    path = tmp_path / "draft-own.json"
    view = _view(path)
    release, entered = threading.Event(), threading.Event()
    save = manuscript_view.save_recovery

    def slow(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        save(*args, **kwargs)

    monkeypatch.setattr(manuscript_view, "save_recovery", slow)
    monkeypatch.setattr(recovery, "_DRAIN_SECONDS", 0.01)
    try:
        view.source_edit.insertPlainText("A")
        assert view._save_recovery_snapshot() and entered.wait(2)
        view._clear_recovery_draft()
        assert "deferring" in caplog.text and recovery.claim_draft(path) is None
        assert view._recovery_path != path
        view.source_edit.insertPlainText("B")
        assert view._save_recovery_snapshot()
        release.set()
        assert view._drafts.wait()
        _drain_result(view)
        assert not path.exists() and not path.with_suffix(".json.lock").exists()
        assert recovery.load_recovery(view._recovery_path).payload["source"] == "AB"
    finally:
        release.set()
        view.cancel_background_work(clear_recovery_draft=True)


def test_nonserializable_revision_stops_without_overwriting_or_clearing_new_failure(tmp_path, monkeypatch, qapp):
    path = tmp_path / "draft-own.json"
    view = _view(path)
    try:
        view.source_edit.insertPlainText("old")
        assert view._save_recovery_snapshot() and view._drafts.wait()
        previous = view._draft_job
        _drain_result(view)
        original = path.read_bytes()

        def invalid(*_args, **_kwargs):
            raise manuscript.WorkfileError("workfile_invalid_content", "invalid")

        monkeypatch.setattr(manuscript_view, "save_recovery", invalid)
        view.source_edit.insertPlainText("new")
        view._recovery_timer.timeout.emit()
        _drain_result(view)
        view._draft_result(previous)
        assert view.draft_warning.is_showing() and not view._recovery_timer.isActive()
        assert path.read_bytes() == original
    finally:
        view.cancel_background_work(clear_recovery_draft=True)


@pytest.mark.parametrize("winerror", [
    5, 32, 33,
    pytest.param(None, marks=pytest.mark.skipif(os.name != "nt", reason="Windows file sharing"), id="open-handle"),
])
def test_locked_draft_retries_only_the_bounded_schedule(tmp_path, monkeypatch, qapp, winerror):
    path = tmp_path / "draft-own.json"
    view = _view(path)
    replace = os.replace
    attempts = 0

    def locked(src, dst):
        nonlocal attempts
        if dst == path:
            attempts += 1
            if winerror is None and attempts == 1:
                with path.open("rb"):
                    return replace(src, dst)
            if winerror == 33 or attempts == 1:
                error = PermissionError(13, "in use")
                error.winerror = winerror
                raise error
        return replace(src, dst)

    try:
        view.source_edit.insertPlainText("旧")
        assert view._save_recovery_snapshot() and view._drafts.wait()
        _drain_result(view)
        previous = path.read_bytes()
        monkeypatch.setattr(os, "replace", locked)
        view.source_edit.insertPlainText("稿")
        for delay in (1500, 3000, 15000, 60000):
            assert view._recovery_timer.isActive() and view._recovery_timer.interval() == delay
            view._recovery_timer.timeout.emit()
            written = view._drafts.wait()
            _drain_result(view)
            assert not list(tmp_path.glob("*.tmp-*"))
            if written:
                break
            assert path.read_bytes() == previous
        assert not view._recovery_timer.isActive()
        if winerror == 33:
            assert attempts == 4 and view.draft_warning.is_showing()
            assert path.read_bytes() == previous
        else:
            assert attempts == 2 and recovery.load_recovery(path).payload["source"] == "旧稿"
            assert view._draft_misses == 0
    finally:
        view.cancel_background_work(clear_recovery_draft=True)


def test_denied_lock_creation_stops_before_submitting_a_draft(tmp_path, monkeypatch, qapp):
    from PySide6.QtCore import QLockFile

    path = tmp_path / "draft-own.json"
    holder = QLockFile(str(path.with_name(f"{path.name}.lock")))
    holder.setStaleLockTime(0)
    assert holder.tryLock(0)
    try:
        # A live lock held by another window returns None instead of raising PermissionError (#313).
        assert recovery.claim_draft(path, writing=True) is None
    finally:
        holder.unlock()

    class _PermissionDeniedLock:
        LockError = QLockFile.LockError

        def tryLock(self, _timeout: int = 0) -> bool:
            return False

        def error(self):
            return QLockFile.LockError.PermissionError

        def removeStaleLockFile(self) -> bool:
            return False

    monkeypatch.setattr(recovery, "_lock_of", lambda _p: _PermissionDeniedLock())
    with pytest.raises(PermissionError):
        recovery.claim_draft(path, writing=True)

    view = _view(path)
    try:
        view.source_edit.insertPlainText("未保存")
        view._recovery_timer.timeout.emit()
        assert view._draft_job is None and view.draft_warning.is_showing()
        assert not view._recovery_timer.isActive() and view._draft_misses == 1
    finally:
        view.cancel_background_work(clear_recovery_draft=True)


def test_claim_draft_mkdir_denial_skips_reads_and_raises_on_writes(tmp_path, monkeypatch) -> None:
    blocked = tmp_path / "no-write" / "draft-own.json"
    orig_mkdir = Path.mkdir

    def deny_mkdir(self, *args, **kwargs):
        if self == blocked.parent:
            raise PermissionError(13, "denied", str(self))
        return orig_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", deny_mkdir)
    assert recovery.claim_draft(blocked, writing=False) is None
    with pytest.raises(PermissionError):
        recovery.claim_draft(blocked, writing=True)


def test_draft_writer_distinguishes_too_large_from_other_workfile_errors(tmp_path) -> None:
    writer = recovery.DraftWriter()
    path = tmp_path / "draft-own.json"

    def too_large() -> None:
        raise manuscript.WorkfileError("workfile_too_large", "too large")

    invalid_payload = manuscript.empty_workfile() | {"source": "甲", "direction": "invalid-dir"}
    assert writer.submit(too_large).result(timeout=5) is None
    assert writer.submit(lambda: recovery.save_recovery(path, invalid_payload)).result(timeout=5) == recovery.REFUSED


def test_load_seen_digest_prevents_reoffer_when_unlink_and_reread_both_fail(tmp_path, monkeypatch) -> None:
    folder = tmp_path / "recovery"
    path = folder / "draft-preexisting.json"
    _left_behind(path, "已有草稿。", 1_000_000)
    monkeypatch.setattr(recovery, "_SEEN", {})
    monkeypatch.setattr(recovery, "_DONE_WITH", {})

    offer = recovery.offer_draft(folder / "draft-own.json", has_recovery_content)
    assert offer is not None and offer.path == path

    orig_unlink, orig_open = Path.unlink, Path.open

    def deny_unlink(self, missing_ok=False):
        if self == path:
            raise PermissionError(13, "denied", str(self))
        return orig_unlink(self, missing_ok=missing_ok)

    def deny_open(self, *args, **kwargs):
        if self == path:
            raise PermissionError(13, "denied", str(self))
        return orig_open(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", deny_unlink)
        patch.setattr(Path, "open", deny_open)
        offer.discard()

    assert path.exists()
    assert _offered(monkeypatch, folder) is None


_LAZY_WRITER_PROBE = """
import threading
from pathlib import Path

from wuwaterm_client import recovery

expected_file = Path(__import__("sys").argv[1]).resolve()
assert Path(recovery.__file__).resolve() == expected_file

def recovery_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if "recovery" in t.name.lower()]

# Importing recovery and constructing a DraftWriter must not create an executor or thread.
assert recovery._WRITER is None
assert recovery_threads() == []

writer = recovery.DraftWriter()
assert recovery._WRITER is None
assert recovery_threads() == []

# Shutting down an unused writer is a no-op with zero thread overhead.
recovery.shutdown_writer()
assert recovery._WRITER is None
assert recovery_threads() == []

# Concurrent first writes initialize a single shared worker thread safely.
barrier = threading.Barrier(2)
ran: list[int] = []
futures = [None, None]

def submit_from_thread(slot: int) -> None:
    local_writer = recovery.DraftWriter()
    barrier.wait(5)
    futures[slot] = local_writer.submit(lambda: ran.append(slot))

callers = [threading.Thread(target=submit_from_thread, args=(i,)) for i in range(2)]
for caller in callers:
    caller.start()
for caller in callers:
    caller.join(5)

assert all(f is not None and f.result(timeout=5) is True for f in futures)
assert sorted(ran) == [0, 1]
assert recovery._WRITER is not None
assert len(recovery_threads()) == 1
assert recovery_threads()[0].startswith("recovery-draft")

# Explicit shutdown releases the executor and terminates the worker thread.
recovery.shutdown_writer()
assert recovery._WRITER is None
assert recovery_threads() == []

# A subsequent write lazily starts a new executor and exits cleanly via atexit.
assert writer.submit(lambda: ran.append(2)).result(timeout=5) is True
assert ran[-1] == 2
assert recovery._WRITER is not None
assert len(recovery_threads()) == 1
"""


def test_import_does_not_start_recovery_writer_until_first_write_and_shutdown_cleans_up() -> None:
    src = str(Path(__file__).resolve().parents[1] / "src")
    recovery_file = str(Path(recovery.__file__).resolve())
    result = subprocess.run(
        [sys.executable, "-c", _LAZY_WRITER_PROBE, recovery_file],
        check=False,
        env={**os.environ, "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
