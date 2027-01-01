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
    assert fixture["undo"] == {"limit": 50, "coalesce_ms": de.TYPING_COALESCE_MS}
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
            for action in ("undo", "redo"):
                if (depth := expect.get(action + "_depth")) is None:
                    continue
                store = controller.edits
                assert getattr(store, "can_" + action)() == bool(depth), label
                # Count actual journal entries without moving the live cursor.
                session = store.ownership.native.fork()
                for _ in range(depth):
                    getattr(session, action)()
                with pytest.raises(ValueError, match="nothing to " + action):
                    getattr(session, action)()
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
    undone = controller.undo()
    assert undone and not store.dirty
    assert {"source", "target"}.isdisjoint(undone.entry.value)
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
    assert controller.undo() and not controller.edits.can_undo()
    assert controller.edits.ownership is initial


@pytest.mark.parametrize("initial", ["X", ""])
def test_52_keystrokes_share_one_undo_group(initial, monkeypatch):
    controller, clock = _loaded(dict(source="A", target=initial, direction="en", alignments=None))
    store = controller.edits
    group_calls: list[int] = []
    orig_begin = type(store.ownership.session).begin_group

    def spy_begin(self):
        group_calls.append(1)
        return orig_begin(self)

    monkeypatch.setattr(type(store.ownership.session), "begin_group", spy_begin)
    for i in range(52):
        clock.at(10 * i)
        store.edit_text("target", initial + "月" * (i + 1), edit=(len(initial) + i, len(initial) + i, 1))
    assert store.ownership.native.step_id == 1
    assert group_calls == [], "typing must use native coalesce even on an empty side"
    undone = controller.undo()
    assert store.ownership.native.step_id == 0 and store.payload["target"] == initial
    assert undone.edit.splices == (("target", len(initial), len(initial) + 52, ""),)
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


def test_step_history_skips_review_keys_and_preserves_review_delta_without_new_results(monkeypatch):
    """50-step undo/redo on a manuscript with existing done segment records must not
    scan review_keys(), must propagate ReviewDelta incrementally, and must keep
    saved _Records identity so dirty returns False in O(1)."""
    from wuwaterm_client import segment_records as sr

    source = "\n\n".join(f"第{i}段：共鸣者漂泊者。" + "内容。" * 80 for i in range(12))
    target = "\n\n".join(f"Seg {i}: Rover check." + " text." * 60 for i in range(12))
    basis = {
        "rule_version": "review-v2",
        "dictionary": {"schema_version": "1", "source_commit": "a" * 40, "term_count": 10, "revision": "b" * 64},
        "matcher_revision": "c" * 64,
    }
    controller, clock = _loaded(dict(source=source, target=target, direction="en", alignments=None))
    store = controller.edits
    pairs = store.current_pairs()
    store.records(basis)
    req = sr.plan_request(store.review_payload(), 0, basis)
    report = {
        "request_id": "r0", "rule_version": "review-v2", "dictionary": basis["dictionary"],
        "matcher_revision": basis["matcher_revision"],
        "coverage": {"evaluated": 0, "not_evaluated": 0, "rules": list(sr.COVERAGE_RULES)},
        "truncated": False, "findings": [],
    }
    applied = sr.apply_response(store.review_payload(), req, report, basis)
    store.put_parts(applied.parts)
    store.mark_saved()
    saved_segments = store.payload["segments"]

    review_key_calls: list[int] = []
    orig_review_keys = type(store.ownership.session).review_keys

    def spy_review_keys(self):
        review_key_calls.append(1)
        return orig_review_keys(self)

    monkeypatch.setattr(type(store.ownership.session), "review_keys", spy_review_keys)

    deltas: list[dict | None] = []
    store.on_changed = deltas.append

    # Make 10 distinct typing bursts separated past the coalesce window.
    cur = target
    for i in range(10):
        clock.at(2000 * (i + 1))
        pos = len(cur)
        cur = cur + "x"
        store.edit_text("target", cur, edit=(pos, pos, 1))
        clock.at(2000 * (i + 1) + 50)
        pos = len(cur)
        cur = cur + "y"
        store.edit_text("target", cur, edit=(pos, pos, 1))

    assert store.ownership.native.step_id == 10
    deltas.clear()
    for _ in range(10):
        assert controller.undo() is not None
    assert review_key_calls == [], "pure edit undo must not call review_keys()"
    assert all(d is not None and not d["window_structural_change"] for d in deltas)
    assert not store.dirty
    assert store.payload["segments"] is saved_segments

    deltas.clear()
    for _ in range(10):
        assert controller.redo() is not None
    assert review_key_calls == [], "pure edit redo must not call review_keys()"
    assert all(d is not None and not d["window_structural_change"] for d in deltas)
    assert store.payload["target"] == cur


def test_command_between_typing_never_coalesces_across_checkpoints():
    """X -> Xa -> set_direction -> Xab must create 3 clean undo steps with valid revisions."""
    controller, clock = _loaded(dict(source="A", target="X", direction="en", alignments=None))
    store = controller.edits
    clock.at(0)
    store.edit_text("target", "Xa", edit=(1, 1, 1))
    assert store.set_direction("zh").committed
    clock.at(100)
    store.edit_text("target", "Xab", edit=(2, 2, 1))
    assert store.ownership.native.step_id == 3

    assert controller.undo() is not None
    assert (store.payload["target"], store.payload["direction"]) == ("Xa", "zh")
    assert store.ownership.native.step_id == store.ownership.step_id

    assert controller.undo() is not None
    assert (store.payload["target"], store.payload["direction"]) == ("Xa", "en")
    assert store.ownership.native.step_id == store.ownership.step_id

    assert controller.undo() is not None
    assert (store.payload["target"], store.payload["direction"]) == ("X", "en")
    assert store.ownership.native.step_id == store.ownership.step_id


@pytest.mark.parametrize("backspace", [True, False])
def test_55_consecutive_deletes_and_mixed_typing_each_take_one_undo_step(backspace, monkeypatch):
    """55 backward or forward deletes on 60-char text and insert->backspace->insert bursts must each occupy
    one undo step and one native journal slot without overflowing the 50-step stack."""
    initial = "甲乙丙🌙" * 15
    controller, clock = _loaded(dict(source="S", target=initial, direction="en", alignments=None))
    store = controller.edits
    monkeypatch.setattr(type(store.ownership.session), "begin_group",
                        lambda _: pytest.fail("deletion must use native keystroke coalescing"))
    cur = initial
    for i in range(55):
        clock.at(10 * i)
        at = len(cur) - 1 if backspace else 0
        cur = cur[:at] + cur[at + 1:]
        store.edit_text("target", cur, edit=(at, at + 1, 0))
    assert len(cur) == 5
    assert store.ownership.native.step_id == 1
    assert controller.undo() is not None
    assert store.payload["target"] == initial
    assert controller.redo() is not None
    assert store.payload["target"] == cur

    # Mixed insert -> backspace -> insert within coalesce window is one undo step.
    clock.at(5000)
    base = store.payload["target"]
    store.edit_text("target", base + "a", edit=(len(base), len(base), 1))
    clock.at(5050)
    store.edit_text("target", base + "ab", edit=(len(base) + 1, len(base) + 1, 1))
    clock.at(5100)
    store.edit_text("target", base + "a", edit=(len(base) + 1, len(base) + 2, 0))
    clock.at(5150)
    store.edit_text("target", base + "ac", edit=(len(base) + 1, len(base) + 1, 1))
    assert store.ownership.native.step_id == 2
    assert controller.undo() is not None
    assert store.payload["target"] == base
    assert controller.redo() is not None
    assert store.payload["target"] == base + "ac"


def test_same_version_leading_space_undo_redo_migrates_done_without_full_review_keys(monkeypatch):
    """Inserting a leading space on a done segment -> undo -> redo keeps the done
    status via targeted local migration without calling full review_keys()."""
    from wuwaterm_client import segment_records as sr

    source = "\n\n".join(f"第{i}段：共鸣者。" + "内容。" * 80 for i in range(10))
    target = "\n\n".join(f"Seg {i}: Rover." + " text." * 60 for i in range(10))
    basis = {
        "rule_version": "review-v2",
        "dictionary": {"schema_version": "1", "source_commit": "a" * 40, "term_count": 10, "revision": "b" * 64},
        "matcher_revision": "c" * 64,
    }
    controller, clock = _loaded(dict(source=source, target=target, direction="en", alignments=None))
    store = controller.edits
    store.current_pairs()
    store.records(basis)
    req = sr.plan_request(store.review_payload(), 0, basis)
    report = {
        "request_id": "r0", "rule_version": "review-v2", "dictionary": basis["dictionary"],
        "matcher_revision": basis["matcher_revision"],
        "coverage": {"evaluated": 0, "not_evaluated": 0, "rules": list(sr.COVERAGE_RULES)},
        "truncated": False, "findings": [],
    }
    store.put_parts(sr.apply_response(store.review_payload(), req, report, basis).parts)
    assert store.payload["segments"][0]["status"] == "done"

    review_key_calls: list[int] = []
    orig_review_keys = type(store.ownership.session).review_keys

    def spy_review_keys(self):
        review_key_calls.append(1)
        return orig_review_keys(self)

    monkeypatch.setattr(type(store.ownership.session), "review_keys", spy_review_keys)

    clock.at(1000)
    store.edit_text("target", " " + target, edit=(0, 0, 1))
    assert controller.undo() is not None
    assert store.payload["segments"][0]["status"] == "done"
    assert controller.redo() is not None
    assert store.payload["target"] == " " + target
    assert store.payload["segments"][0]["status"] == "done"
    assert review_key_calls == [], "targeted migration must not scan full review_keys()"


def test_mixed_insert_then_backspace_preserves_exact_unit_ownership_and_unconfirm():
    """On adjacent duplicate targets AA|AA with unit 0 confirmed, typing A then B inside
    unit 0 and backspacing B must yield AAA|AA with unit 0 unconfirmed (never AA|AAA)."""
    draft = {
        "source": "甲 乙",
        "target": "AAAA",
        "direction": "en",
        "alignments": [
            {"source": {"start": 0, "end": 1, "text": "甲"}, "target": {"start": 0, "end": 2, "text": "AA"}},
            {"source": {"start": 2, "end": 3, "text": "乙"}, "target": {"start": 2, "end": 4, "text": "AA"}},
        ],
    }
    controller, clock = _loaded(draft)
    store = controller.edits
    unit0_id = store.ownership.query("memory")[0]["id"]
    assert store.protect(unit0_id, "en")
    assert store.ownership.query("memory")[0]["confirmed"] is not None

    # Type 'A' then 'B' inside unit 0 (offset 1 -> 2), then backspace 'B'.
    # compute_minimal_splice("AAAA", "AAAAA") would falsely guess offset 4 (unit 1).
    clock.at(100)
    store.edit_text("target", "AAAAA", edit=(1, 1, 1))
    clock.at(150)
    store.edit_text("target", "AABAAA", edit=(2, 2, 1))
    clock.at(200)
    store.edit_text("target", "AAAAA", edit=(2, 3, 0))

    rows = store.ownership.query("memory")
    assert store.payload["target"] == "AAAAA"
    assert rows[0]["target"] == [0, 3] and rows[0]["confirmed"] is None
    assert rows[1]["target"] == [3, 5]
    # All three keystrokes share one undo step (plus the initial protect step).
    assert store.ownership.native.step_id == 2
    assert controller.undo() is not None
    restored = store.ownership.query("memory")
    assert store.payload["target"] == "AAAA"
    assert restored[0]["target"] == [0, 2] and restored[0]["confirmed"] is not None


@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize(
    ("delete_edit", "expected"),
    [
        ((1, 2, 0), "ac"),  # Backspace deletes replaced 'X'
        ((2, 3, 0), "aX"),  # Delete removes following 'c'
    ],
)
def test_single_char_selection_replace_then_delete_keeps_native_in_sync(
    side: str, delete_edit: tuple[int, int, int], expected: str,
):
    """Replacing a selected character with one char then immediately pressing
    Backspace or Delete must keep editor text, native lengths, undo/redo, and
    save-state encode/decode round-trip in exact sync on both sides."""
    from wuwaterm_client.document import state as doc_state

    draft = {
        "source": "abc",
        "target": "abc",
        "direction": "en",
        "alignments": [
            {"source": {"start": 0, "end": 3, "text": "abc"}, "target": {"start": 0, "end": 3, "text": "abc"}},
        ],
    }
    controller, clock = _loaded(draft)
    store = controller.edits

    # Replace selected 'b' with 'X', then immediately Backspace or Delete.
    clock.at(100)
    store.edit_text(side, "aXc", edit=(1, 2, 1))
    clock.at(150)
    store.edit_text(side, expected, edit=delete_edit)

    assert store.payload[side] == expected
    assert getattr(store.ownership, side) == expected
    assert store.ownership.query("memory")[0][side] == [0, len(expected)]
    saved = doc_state.encode(store.ownership)
    decoded = doc_state.decode(saved, store.payload["source"], store.payload["target"])
    assert decoded is not None
    assert getattr(decoded, side) == expected

    # One undo restores original 'abc'; redo restores expected; save-state stays valid.
    assert store.ownership.native.step_id == 1
    assert controller.undo() is not None
    assert store.payload[side] == "abc"
    assert getattr(store.ownership, side) == "abc"
    assert store.ownership.query("memory")[0][side] == [0, 3]
    assert doc_state.decode(
        doc_state.encode(store.ownership), store.payload["source"], store.payload["target"]
    ) is not None

    assert controller.redo() is not None
    assert store.payload[side] == expected
    assert getattr(store.ownership, side) == expected
    assert store.ownership.query("memory")[0][side] == [0, len(expected)]
    redone_saved = doc_state.encode(store.ownership)
    assert doc_state.decode(
        redone_saved, store.payload["source"], store.payload["target"]
    ) is not None


def test_decision_receipts_release_evicted_and_branched_checkpoints():
    controller, _ = _loaded(dict(source="甲", target="A", direction="en", alignments=None))
    store = controller.edits
    for i in range(52):
        assert store.set_direction("en" if i % 2 else "zh").committed
    assert store.ownership.step["evicted_tx_ids"] == [2]
    journal = store.ownership.journal
    assert set(store._checkpoints) == {(journal, n) for n in range(3, 53)}
    for _ in range(3):
        assert controller.undo()
    store.edit_text("target", "AB")
    assert store.ownership.step["truncated_tx_ids"] == [50, 51, 52]
    assert set(store._checkpoints) == {(journal, n) for n in (*range(3, 50), 53)}
    assert not store.can_redo()
    for _ in range(48):
        assert controller.undo()
    assert not store.can_undo() and store.payload["direction"] == "en"
    assert store.payload["target"] == "A"
