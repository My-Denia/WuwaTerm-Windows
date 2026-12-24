"""Shared editor scenarios. Scalar offsets refer to the preceding snapshot."""

import json
from pathlib import Path

import pytest

from wuwaterm_client.document.ownership import Document, edit, land, mark, plan

FIXTURE = json.loads((Path(__file__).parents[1] / "contracts/document-ownership.json").read_text("utf-8"))


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda case: case["name"])
def test_editor_plan(case):
    d = (
        Document.reopen(case["source"], case["target"])
        if case.get("reopen")
        else Document.seed(case["source"], case["target"], case["units"])
    )
    undo = []
    redo = []
    req = 0
    for e in case["edits"]:
        op = e.get("op")
        if op == "undo":
            redo.append(d)
            d = undo.pop()
            continue
        if op == "redo":
            undo.append(d)
            d = redo.pop()
            continue
        undo.append(d)
        redo.clear()
        if op == "mark":
            req += 1
            sent = d.source
            d = mark(plan(d), req)
        elif op == "land":
            d = land(d, req, sent, e["start"], e["end"], e["text"])
        elif op == "plan":
            d = plan(d).document
        elif op == "edit":
            d = edit(d, e["changes"])
        else:
            d = edit(d, **e)
        assert d is not None
    p = plan(d)
    assert (
        dict(
            source=d.source,
            target=d.target,
            pending=[x._asdict() for x in p.pending],
            notices=[n._asdict() for n in p.notices],
            done=p.done,
        )
        == case["expected"]
    )


def test_land_rechecks_text_and_destination_after_composition():
    doc = Document.seed("A\nB", "a", [dict(start=0, end=1, left=0, right=1)])
    sent = mark(plan(doc), 1)
    shifted = edit(sent, "source", 0, 0, "old ")
    assert land(shifted, 1, doc.source, 2, 3, "b").target == "a\nb"
    assert land(edit(sent, "target", 1, 1, "\nmanual"), 1, doc.source, 2, 3, "b") is None
    assert land(edit(sent, "source", 2, 3, "B"), 1, doc.source, 2, 3, "b") is None
    assert land(doc, 1, doc.source, 2, 3, "b") is None  # undo


def test_continuation_preserves_checked_ranges_and_references():
    doc = Document.seed("A\n\nBC")
    sent = mark(plan(doc), 1)
    refs = [{"kind": "locked_term", "source": "A", "target": "a"}]
    first = land(sent, 1, doc.source, 0, 3, "a", refs)
    assert plan(first).done == [dict(start=0, end=3, origin="machine", target="a", refs=refs)]
    resumed = mark(plan(first), 2)
    continuous = land(first, 1, doc.source, 3, 5, "bc")
    restarted = land(resumed, 2, doc.source, 3, 5, "bc")
    assert continuous.target == restarted.target == "a\n\nbc"
    assert plan(continuous).done == plan(restarted).done
