"""Shared editor scenarios. Scalar offsets refer to the preceding snapshot."""

import json
from pathlib import Path

import pytest

from wuwaterm_client import manuscript, semantic_session
from wuwaterm_client.document.edit_store import DocumentEditStore, _splices
from wuwaterm_client.document.ownership import (
    Document, edit, land_over, mark, plan, realign,
    translation_of)
from wuwaterm_client.document.state import decode, encode

FIXTURE = json.loads((Path(__file__).parents[1] / "contracts/document-ownership.json").read_text("utf-8"))


def consistent(d):
    """The pieces spell the two texts they index."""
    assert d.query("text", side="source") == d.source
    assert d.query("text", side="target") == d.target


def replaced(d, side, start, end, text, *, hand=False):
    """The document after an editor writes ``text`` over ``[start, end)``."""
    return edit(d, [dict(side=side, start=start, end=end, text=text, hand=hand)])


def played(case):
    """The document after the scenario's edits."""
    d = (
        Document.reopen(case["source"], case["target"], case.get("alignments"), case.get("confirmed", ()))
        if case.get("reopen")
        # A seeded unit of the contract was written by a model.
        else Document.seed(case["source"], case["target"], [dict(drafted=True) | unit for unit in case["units"]])
    )
    undo = []
    redo = []
    req = 0
    for e in case["edits"]:
        op = e.get("op")
        if op == "undo":
            redo.append(d)
            d = undo.pop()
            d.session.undo_to(d.step_id)
            continue
        if op == "redo":
            undo.append(d)
            d = redo.pop()
            while d.session.step_id != d.step_id:
                d.session.redo()
            continue
        undo.append(d)
        redo.clear()
        if op == "mark":
            req += 1
            sent = d.source
            d = mark(d, req)
        elif op == "land":
            result = land_over(d, req, sent, e["start"], e["end"], e["text"])
            assert (result is None) == e.get("expect_none", False)
            if result is None:
                continue
            d = result.document
        elif op == "confirm_order":
            assert plan(d).proposed
            d = realign(d, plan(d).proposed, action="confirm")
        elif op == "plan":
            plan(d)
        elif op == "confirm":
            unit = d.query("memory")[e["index"]]
            assert unit["trusted"] and unit["target"] == [e["start"], e["end"]]
            assert d.source[slice(*unit["source"])] == e["source"]
            d = d.change("approve", ids=[unit["id"]], direction=e["direction"])
        elif op == "save":
            d = decode(encode(d, draft=False), d.source, d.target, d.protection(listed=True))
        elif op == "legacy":
            d = Document.reopen(d.source, d.target).restore(d.protection(listed=True))
        elif op == "edit":
            d = edit(d, e["changes"])
        elif op == "replace":
            d = replaced(d, e["side"], e["start"], e["end"], e["text"], hand=bool(e.get("hand")))
        elif op == "replace_pair":
            a, b, dest = e["a"], e["b"], (e["x"], e["y"])
            if e.get("refused"):
                with pytest.raises(ValueError, match="invalid manuscript"):
                    mark(d, 1, [(a, b)], over=dest)
                continue
            sent = mark(d, 1, [(a, b)], over=dest)
            d = land_over(sent, 1, d.source, a, b, e["text"], human=e.get("human", False)).document
        elif op == "realign":
            d = realign(d, e["alignments"], action=e.get("action", "align"))
        else:
            d = edit(d, [e])
        assert d is not None
        consistent(d)
    return d


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda case: case["name"])
def test_editor_plan(case):
    d = played(case)
    p = plan(d)
    consistent(d)
    assert d.resumable == bool(p.pending)
    assert d.needs_pairing == bool(d.target and p.unresolved and not p.pending)
    expected = dict(case["expected"])
    for a, b, span in expected.pop("translation_of", ()):
        found = translation_of(d, a, b)
        assert (None if found is None else list(found)) == span
    assert p.unresolved == expected.pop("unresolved", [])
    assert p.proposed == expected.pop("proposed", [])
    assert p.omitted == expected.pop("omitted", [])
    for draft in (False, True):
        stored = encode(d, draft=draft)
        back = decode(stored, d.source, d.target)
        assert back and plan(back) == p
        assert encode(back, draft=draft) == stored
    assert all(q.end <= row["start"] or q.start >= row["end"] for q in p.pending for row in p.done)
    assert (
        dict(
            source=d.source,
            target=d.target,
            pending=[dict(start=x.start, end=x.end, at=x.at, **({"replace": list(x.replace)} if x.replace else {}))
                     for x in p.pending],
            notices=[n._asdict() for n in p.notices],
            done=p.done,
        )
        == expected
    )


def test_land_rechecks_text_and_destination_after_composition():
    doc = Document.seed("A\nB", "a", [dict(start=0, end=1, left=0, right=1)])
    sent = mark(doc, 1)
    shifted = edit(sent, "source", 0, 0, "old ")
    assert land_over(shifted, 1, doc.source, 2, 3, "b").document.target == "a\nb"
    sent.session.undo_to(sent.step_id)
    assert land_over(edit(sent, "target", 1, 1, "\nmanual"), 1, doc.source, 2, 3, "b") is None
    sent.session.undo_to(sent.step_id)
    assert land_over(edit(sent, "source", 2, 3, "B"), 1, doc.source, 2, 3, "b") is None
    assert land_over(doc, 1, doc.source, 2, 3, "b") is None  # undo


def test_continuation_preserves_checked_ranges_and_references():
    doc = Document.seed("A\n\nBC")
    sent = mark(doc, 1)
    refs = [{"kind": "locked_term", "source": "A", "target": "a"}]
    first = land_over(sent, 1, doc.source, 0, 3, "a", refs).document
    assert plan(first).done == [dict(start=0, end=3, origin="machine", target="a", refs=refs)]
    resumed = mark(first.fork(), 2)
    continuous = land_over(first, 1, doc.source, 3, 5, "bc").document
    restarted = land_over(resumed, 2, doc.source, 3, 5, "bc").document
    assert continuous.target == restarted.target == "a\n\nbc"
    assert plan(continuous).done == plan(restarted).done


def test_nothing_is_offered_for_a_rewritten_line_whose_translation_was_added_to_by_hand():
    doc = Document.seed("甲。\n乙。", "a.\nb.", [dict(start=0, end=2, left=0, right=2),
                                               dict(start=3, end=5, left=3, right=5)])
    doc = replaced(doc, "target", 5, 5, " mine")
    doc = replaced(doc, "source", 5, 5, "新")
    assert not doc.resumable and not plan(doc).pending


@pytest.mark.parametrize("case", FIXTURE["decisions"], ids=lambda case: case["name"])
def test_unit_decisions(case):
    d = played(case)
    assert d.target == case["target_after"]
    assert [[u["origin"], u["target"], u["confirmed"]] for u in d.query("memory")] == case["units_after"]
    assert [[e["target_index"], e["origin"]] for e in d.protection()] == case["compatibility"]


def test_identical_replies_report_their_own_insertion_point():
    source = "甲乙"
    doc = mark(Document.seed(source), 1)
    for index in range(2):
        result = land_over(doc, 1, source, index, index + 1, "🐋")
        assert result and result.at == index and result.source == (index, index + 1)
        doc = result.document
    assert doc.target == "🐋🐋"


@pytest.mark.parametrize("side", ["source", "target"])
def test_bulk_replace_uses_already_edited_suffix_and_rejects_stale_ranges(side):
    before = "旧\r\n重复\r\n旧😀旧"
    after = "改\r\n重复\r\n新😀末尾"
    edits = [(side, 9, 10, 2), (side, 0, 8, 8)]
    rows = _splices(side, before, after, edits)
    assert len(rows) == 2
    current = before
    for start, end, text, *_ in rows:
        current = current[:start] + text + current[end:]
    assert current == after
    # A changed gap invalidates the entire list, even after a valid last edit.
    stale = after.replace("😀", "!")
    assert _splices(side, before, stale, edits) == _splices(side, before, stale, None)


def test_two_memory_writes_in_reverse_order_leave_the_middle_review_live_across_undo() -> None:
    source, target = "甲\n乙\n甲", "A\nKeep\nA"
    doc = Document.reopen(source, target, [
        {"source": {"start": s, "end": s + 1}, "target": {"start": a, "end": b}}
        for s, a, b in [(0, 7, 8), (2, 2, 6), (4, 0, 1)]
    ])
    session = semantic_session.Session()
    store = DocumentEditStore(session, editor_state_provider=dict, on_direction_changed=lambda: False)
    store.open_document(dict(manuscript.empty_workfile(), source=source, target=target, direction="en"), doc)
    session.results.append(semantic_session.SegmentResult("乙", "Keep", (2, 3), (2, 6), None))
    identities = [u["id"] for u in doc.query("memory")]
    new, edits = doc.reuse([([0, 1], [7, 8], "last"), ([4, 5], [0, 1], "🌙first")])
    assert store.apply_edit(dict(store.draft_snapshot(), target=new.target), edits=edits, landing=new).committed
    for undo, expected in [(None, "🌙first\nKeep\nlast"), (True, target), (False, new.target)]:
        if undo is not None:
            assert store.step_history(undo=undo)
        assert store.payload["target"] == store.ownership.target == expected
        assert session.results[0].current(source, expected)
        assert [u["id"] for u in store.memory_units()] == identities
