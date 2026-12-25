"""Shared editor scenarios. Scalar offsets refer to the preceding snapshot."""

import json
from pathlib import Path

import pytest

from wuwaterm_client.document.edit_store import _splices
from wuwaterm_client.document.ownership import (
    Document, edit, land, mark, plan, realign, replace_pair, translation_of, untranslated)

FIXTURE = json.loads((Path(__file__).parents[1] / "contracts/document-ownership.json").read_text("utf-8"))


def consistent(d):
    """The pieces spell the two texts they index."""
    assert "".join(p.text for p in d.src) == d.source
    assert "".join(p.text for p in d.tgt) == d.target


def replaced(d, side, start, end, text):
    """The document after an editor writes ``text`` over ``[start, end)``."""
    before = getattr(d, side)
    splice = dict(start=start, old_end=end, new_end=start + len(text))
    return edit(d, [dict(side=side, start=a, end=b, text=t, rewrite="".join(rewrite))
                    for a, b, t, *rewrite in _splices(side, before, before[:start] + text + before[end:], splice)])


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
        elif op == "replace":
            d = replaced(d, e["side"], e["start"], e["end"], e["text"])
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
    for a, b, span in expected.pop("translation_of", ()):
        found = translation_of(d, a, b)
        assert (None if found is None else list(found)) == span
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


def test_nothing_is_offered_for_a_rewritten_line_whose_translation_was_added_to_by_hand():
    doc = Document.seed("甲。\n乙。", "a.\nb.", [dict(start=0, end=2, left=0, right=2),
                                               dict(start=3, end=5, left=3, right=5)])
    doc = replaced(doc, "target", 5, 5, " mine")
    doc = replaced(doc, "source", 5, 5, "新")
    assert not untranslated(doc) and not plan(doc).pending


def test_changed_tracks_edits_and_spans_across_block_boundaries():
    # Over 256 pieces so paragraphs span several _Run blocks, including boundary-straddling English lines.
    src_lines = [f"Paragraph {i}: Jinhsi presided over the council in Jinzhou." for i in range(60)]
    tgt_lines = [f"第{i}段：今汐在今州城主持议事。" for i in range(60)]
    source, target = "\n\n".join(src_lines), "\n\n".join(tgt_lines)
    units, sp, tp = [], 0, 0
    for s_line, t_line in zip(src_lines, tgt_lines):
        units.append(dict(start=sp, end=sp + len(s_line), left=tp, right=tp + len(t_line), drafted=True))
        sp += len(s_line) + 2
        tp += len(t_line) + 2
    doc = Document.seed(source, target, units)
    assert not untranslated(doc) and not plan(doc).pending

    # Editing one middle paragraph across blocks flags only that paragraph.
    mid = source.index("Paragraph 30:")
    edited = edit(doc, "source", mid, mid + 9, "Section 30")
    assert untranslated(edited)
    planned = plan(edited)
    assert len(planned.pending) == 1 and planned.pending[0].replace is not None
    assert [n.kind for n in planned.notices] == ["changed"]

    # Splitting one owner across an untouched middle block merges the spanned untouched owners into the stretch.
    cut_start = source.index("Paragraph 2:")
    cut_end = cut_start + len("Paragraph 2:")
    split_across = edit(doc, "source", cut_start, cut_end, "")
    tail = len(split_across.source)
    split_across = edit(split_across, "source", tail, tail, "\n\nParagraph 2: changed")
    assert untranslated(split_across)
    assert plan(split_across).notices and any(n.kind in ("changed", "rewrite") for n in plan(split_across).notices)

