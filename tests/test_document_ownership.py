"""Shared editor scenarios. Scalar offsets refer to the preceding snapshot."""

import json
from pathlib import Path

import pytest

from wuwaterm_client.document.ownership import (
    Document, edit, export_alignments, inferable, land, mark, plan, realign, replace_pair, translation_of)

FIXTURE = json.loads((Path(__file__).parents[1] / "contracts/document-ownership.json").read_text("utf-8"))


def consistent(d):
    """The pieces spell the two texts they index."""
    assert "".join(p.text for p in d.src) == d.source
    assert "".join(p.text for p in d.tgt) == d.target


def played(case):
    """The document after the scenario's edits."""
    d = (
        Document.reopen(case["source"], case["target"], case.get("alignments"), case.get("confirmed", ()))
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
            result = land(d, req, sent, e["start"], e["end"], e["text"])
            assert (result is None) == e.get("expect_none", False)
            if result is None:
                break
            d = result
        elif op == "plan":
            d = plan(d).document
        elif op == "edit":
            d = edit(d, e["changes"])
        elif op == "replace_pair":
            d = replace_pair(d, e["a"], e["b"], e["x"], e["y"], e["text"])
        elif op == "realign":
            d = realign(d, e["alignments"])
        else:
            d = edit(d, **e)
        assert d is not None
        consistent(d)
    return d


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda case: case["name"])
def test_editor_plan(case):
    d = played(case)
    p = plan(d)
    consistent(p.document)
    expected = dict(case["expected"])
    if "alignments" in expected:
        assert export_alignments(d) == expected.pop("alignments")
    if "inferable" in expected:
        assert inferable(d) == expected.pop("inferable")
    for a, b, span in expected.pop("translation_of", ()):
        found = translation_of(d, a, b)
        assert (None if found is None else list(found)) == span
    assert all(q.end <= row["start"] or q.start >= row["end"] for q in p.pending for row in p.done)
    assert (
        dict(
            source=d.source,
            target=d.target,
            pending=[dict(start=x.start, end=x.end, at=x.at) for x in p.pending],
            notices=[n._asdict() for n in p.notices],
            done=p.done,
        )
        == expected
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

def test_alignment_export_retains_both_sides_and_claims_no_confirmation_on_reopen():
    d = Document.seed("甲\n乙\n丙", "a\nc", [
        dict(start=0, end=1, left=0, right=1), dict(start=4, end=5, left=2, right=3)])
    spans = export_alignments(d)
    assert [row["source"]["text"] for row in spans] == ["甲", "乙", "丙"]
    assert spans[1]["target"] is None and spans[2]["target"]["start"] == 2
    result = plan(Document.reopen(d.source, d.target, spans))
    assert result.pending == plan(d).pending
    assert [row["origin"] for row in result.done] == ["machine", "machine"]
