"""The two editor clients replay the same input, identity and history contract."""
from __future__ import annotations

import copy
import json
import weakref

import pytest

from wuwaterm_client import document_controller as dc
from wuwaterm_client import document_edits as de
from wuwaterm_client.document.ownership import land_over, mark
from wuwaterm_client.manuscript import empty_workfile


@pytest.fixture
def fixture(contract_source) -> dict:
    path = contract_source("web") / "contracts" / "workbench-state" / "edit-transactions.json"
    return json.loads(path.read_text(encoding="utf-8"))


class _Host:
    """The view's side of the protocol: only the editor state is asked for."""

    def editor_state(self) -> dict:
        return {}

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class _Clock:
    def __init__(self) -> None:
        self.now = 1_700_000_000_000.0

    def at(self, ms: float) -> None:
        self.now = 1_700_000_000_000.0 + ms

    def __call__(self) -> float:
        return self.now


def _loaded(draft: dict) -> tuple[dc.DocumentRunController, _Clock]:
    clock = _Clock()
    controller = dc.DocumentRunController(object(), _Host(), clock=clock)
    payload = empty_workfile()
    payload.update(source=draft["source"], target=draft["target"], direction=draft["direction"],
                   alignments=copy.deepcopy(draft["alignments"]))
    controller.edits.open_document(payload)
    return controller, clock


def test_editor_transactions_keep_only_proven_relationships(fixture):
    assert fixture["schema"] == "wuwaterm-edit-transaction-cases-v2"
    assert fixture["undo"] == {"limit": de.HISTORY_LIMIT, "coalesce_ms": de.TYPING_COALESCE_MS}
    for case in fixture["cases"]:
        draft, tx, expected = case["draft"], case["transaction"], case["expect"]
        controller, _ = _loaded(draft)
        store = controller.edits
        original = store.ownership
        ids = {r["source"][0]: r["id"] for r in original.query("memory")}
        if tx["kind"] == "direction":
            store.set_direction(tx["direction"])
        elif tx["kind"] == "fill":
            span = tx["pair_source"]
            posted = mark(original, 1)
            answer = land_over(posted, 1, draft["source"], span["start"], span["end"], tx["insert"])
            assert answer is not None, case["id"]
            store.apply_edit(dict(store.draft_snapshot(), target=answer.document.target), landing=answer.document)
        elif tx["kind"] == "splice":
            side, x, y, text = tx["side"], tx["start"], tx["end"], tx["replacement"]
            store.edit_text(side, draft[side][:x] + text + draft[side][y:], edit=(x, y, len(text)))
        else:
            store.edit_text(tx["side"], tx["text"])
        for k in ("source", "target", "direction"):
            assert store.payload[k] == expected[k], case["id"]
        after = store.ownership
        live = {r["id"]: r for r in after.query("memory") if r["trusted"]}
        assert len(live) == expected["trusted"], case["id"]
        for i in expected["kept"]:
            row = draft["alignments"][i]
            match = live[ids[row["source"]["start"]]]
            assert after.source[slice(*match["source"])] == row["source"]["text"], case["id"]
            assert after.target[slice(*match["target"])] == row["target"]["text"], case["id"]
        controller.undo()
        assert store.ownership is original, case["id"]
        controller.redo()
        assert store.ownership is after, case["id"]


def test_every_trace_steps_undo_redo_typing_and_composition_through_the_controller(fixture) -> None:
    for trace in fixture["traces"]:
        controller, clock = _loaded(trace["initial"])
        for index, step in enumerate(trace["steps"]):
            label = f"{trace['id']} step {index} ({step['op']})"
            if step["op"] == "edit":
                clock.at(step["at_ms"])
                controller.edits.edit_text(step["side"], step["text"], composing=step.get("composing", False))
            elif step["op"] == "undo":
                controller.undo()
            elif step["op"] == "redo":
                controller.redo()
            else:
                assert step["op"] == "check", label
            expect = step.get("expect")
            if not expect:
                continue
            payload = controller.edits.payload
            if "undo_depth" in expect:
                assert len(controller.edits.history.undo) == expect["undo_depth"], f"{label}: undo depth"
            if "redo_depth" in expect:
                assert len(controller.edits.history.redo) == expect["redo_depth"], f"{label}: redo depth"
            for key in ("source", "target"):
                if key in expect:
                    assert payload[key] == expect[key], f"{label}: {key}"


def test_undo_releases_flat_text_and_restores_the_same_native_request() -> None:
    controller, _ = _loaded(dict(source="甲🌙\r\n甲", target="", direction="en", alignments=None))
    store = controller.edits
    store.mark_saved()
    store.ownership = mark(store.ownership, 7)
    prior = weakref.ref(store.ownership)
    snapshot, revision = store.ownership.session, store.ownership.revision
    source = store.payload["source"]
    assert store.edit_text("target", "A\nA").committed
    assert prior() is None
    assert {"source", "target"}.isdisjoint(store.history.undo[-1].value)
    assert controller.undo() and not store.dirty
    assert store.ownership.revision is revision
    assert store.ownership.source is source and store.ownership.target == store.payload["target"] == ""
    assert store.ownership.request == 7 and store.ownership.session is snapshot
    assert land_over(store.ownership, 6, source, 0, len(source), "late") is None
    assert controller.redo() and store.dirty
    assert store.ownership.source is source and store.ownership.target == store.payload["target"] == "A\nA"


def test_a_composition_judges_alignments_against_the_text_before_it() -> None:
    draft = {
        "source": "Alpha Beta", "target": "甲 乙", "direction": "en",
        "alignments": [
            {"source": {"start": 0, "end": 5, "text": "Alpha"}, "target": {"start": 0, "end": 1, "text": "甲"}},
            {"source": {"start": 6, "end": 10, "text": "Beta"}, "target": {"start": 2, "end": 3, "text": "乙"}},
        ],
    }
    controller, _clock = _loaded(draft)
    # An intermediate state crosses a boundary on its own...
    initial = controller.edits.ownership
    controller.edits.edit_text("source", "AlphaXeta", composing=True)
    controller.edits.edit_text("source", "AlpXha Beta", composing=True)
    controller.edits.edit_text("source", "AlpXha Beta")
    a, b = controller.edits.ownership.query("memory")
    assert not a["trusted"] and a["source"] == [0, 6]
    assert b["trusted"] and b["source"] == [7, 11] and b["target"] == [2, 3]
    assert len(controller.edits.history.undo) == 1
    controller.undo()
    assert controller.edits.ownership is initial


@pytest.mark.parametrize("initial", ["X", ""])
def test_52_keystrokes_share_one_undo_group(initial):
    controller, clock = _loaded(dict(source="A", target=initial, direction="en", alignments=None))
    store = controller.edits
    for i in range(52):
        clock.at(10 * i)
        store.edit_text("target", initial + "月" * (i + 1), edit=(len(initial) + i, len(initial) + i, 1))
    assert len(store.history.undo) == 1
    # Creating the first target is a structural native step. Further typing coalesces.
    assert store.ownership.native.step_id == (1 if initial else 2)
    undone = controller.undo()
    assert store.ownership.native.step_id == 0 and store.payload["target"] == initial
    if initial:
        assert undone.edit.splices == (("target", 1, 53, ""),)
    controller.redo()
    assert store.payload["target"] == initial + "月" * 52


def test_repairing_same_words_invalidates_the_old_occurrence_without_warming_the_list():
    from wuwaterm_client.semantic_session import SegmentResult
    controller, _ = _loaded(dict(source="甲\n乙", target="A\nB", direction="en", alignments=None))
    store = controller.edits
    result = SegmentResult("甲\n乙", "A\nB", (0, 3), (0, 3), None)
    controller.session.add(result)
    assert store.cached_pairs() is None
    assert store.record_alignment(store.ownership, "align", (0, 1), (0, 1)).committed
    assert result.invalid
    controller.undo()
    assert not result.invalid
