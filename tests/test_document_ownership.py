"""Shared editor scenarios. Scalar offsets refer to the preceding snapshot."""

import json
from pathlib import Path

import pytest

from wuwaterm_client.document.edit_store import _splices
from wuwaterm_client.document.ownership import (
    KEEP, Document, _whole, edit, land, mark, numbered, plan, realign, replace_pair,
    stand, target_lines, translation_of, untranslated)
from wuwaterm_client.document.protection import (
    holding, open_protection, paragraph_protection_of, protected_lines, same_protection, standing)
from wuwaterm_client.document.state import decode, encode
from wuwaterm_client.manuscript import _paragraphs, language_direction_of, paragraph_hash

FIXTURE = json.loads((Path(__file__).parents[1] / "contracts/document-ownership.json").read_text("utf-8"))


def consistent(d):
    """The pieces spell the two texts they index."""
    assert "".join(p.text for p in d.src) == d.source
    assert "".join(p.text for p in d.tgt) == d.target


def replaced(d, side, start, end, text, *, hand=False):
    """The document after an editor writes ``text`` over ``[start, end)``."""
    before = getattr(d, side)
    splice = dict(start=start, old_end=end, new_end=start + len(text))
    whole = _whole(before, start, end)
    return edit(d, [dict(side=side, start=a, end=b, text=t, rewrite="".join(rewrite), hand=hand, whole=whole)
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
            missing = e.get("missing")
            d = plan(d, missing=missing and (missing["start"], missing["count"])).document
        elif op == "save":
            d = decode(encode(d, True, draft=False), d.source, d.target)[0]
        elif op == "edit":
            d = edit(d, e["changes"])
        elif op == "replace":
            d = replaced(d, e["side"], e["start"], e["end"], e["text"], hand=bool(e.get("hand")))
        elif op == "replace_pair":
            d = replace_pair(d, e["a"], e["b"], e["x"], e["y"], e["text"])
        elif op == "realign":
            d = realign(d, e["alignments"])
        else:
            d = edit(d, [e])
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
    short = [dict(paragraphs=[list(span) for span in q.paragraphs], translated=q.translated,
                  **dict(zip(("unit", "numbers"), numbered(d.source, q)))) for q in p.short]
    assert short == expected.pop("short", [])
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


def _confirm_for_test(doc: Document, step: dict, direction: str) -> Document:
    doc = standing(doc, False)
    lines = target_lines(doc)
    paras = holding(_paragraphs(doc.target), lines)
    confirmed = holding([step], lines)
    lang_dir = language_direction_of(direction)
    return stand(
        doc,
        lambda _line, idx: (
            {
                "target_index": paras[idx]["index"],
                "target_hash": paragraph_hash(paras[idx]["text"]),
                "origin": "confirmed",
                "source_hash": paragraph_hash(step["source"]),
                "direction": lang_dir,
            }
            if confirmed[idx] is not None and paras[idx] is not None
            else KEEP
        ),
    )


@pytest.mark.parametrize("case", FIXTURE["lines"]["cases"], ids=lambda case: case["name"])
def test_target_lines_contract(case):
    units = [dict(drafted=True) | unit for unit in case.get("units") or ()]
    doc = (
        Document.seed(case["source"], case["target"], units)
        if units
        else Document.reopen(case["source"], case["target"])
    )
    direction = "en"
    undo: list[tuple[Document, str]] = []
    sent = ""
    for step in case["edits"]:
        op = step.get("op")
        if op == "undo":
            doc, direction = undo.pop()
        elif op == "machine":
            undo.append((doc, direction))
            sent = doc.source
            doc = mark(plan(standing(doc, False)), sent)
        elif op == "land":
            undo.append((doc, direction))
            doc = land(doc, sent, sent, step["start"], step["end"], step["text"])
            assert doc is not None
        elif op == "retranslate":
            undo.append((doc, direction))
            doc = replace_pair(
                standing(doc, False), step["a"], step["b"], step["x"], step["y"],
                step["text"], human=bool(step.get("human")),
            )
        elif op == "realign":
            undo.append((doc, direction))
            doc = realign(doc, step["alignments"])
        elif op == "confirm":
            undo.append((doc, direction))
            doc = _confirm_for_test(doc, step, direction)
        elif op == "turn":
            undo.append((doc, direction))
            direction = "zh" if direction == "en" else "en"
        elif op == "open":
            entries = paragraph_protection_of(doc, False)
            if step.get("without_state"):
                doc = Document.reopen(doc.source, doc.target)
            else:
                reloaded = decode(encode(doc, True, draft=False), doc.source, doc.target)
                assert reloaded is not None
                doc = reloaded[0]
            doc = open_protection(doc, entries, stated=not step.get("without_state"))
        else:
            undo.append((doc, direction))
            prev = doc
            changes = step.get("changes") or [step]
            for side in ("source", "target"):
                sc = sorted((c for c in changes if c["side"] == side), key=lambda c: c["start"], reverse=True)
                for c in sc:
                    doc = replaced(doc, side, c["start"], c["end"], c["text"], hand=bool(c.get("hand")))
            if op == "unify":
                doc = same_protection(prev, doc, False)
        consistent(doc)
    held = {
        ln: (ln.stood.kept["origin"] if ln.stood and isinstance(ln.stood.kept, dict) else "manual")
        for ln in protected_lines(doc, False)
    }
    got = [[doc.target[ln.start:ln.end], ln.by, held.get(ln)] for ln in target_lines(doc)]
    assert got == case["expected"]


def test_batch_splice_matches_sequential_splice(monkeypatch) -> None:
    from wuwaterm_client.document import ownership as ow

    src = "\n\n".join(f"秧秧：第{i}段。" for i in range(12))
    tgt = "\n\n".join(f"Yanyang: Line {i} text." for i in range(12))
    doc = Document.reopen(src, tgt, confirmed=[(0, 22)])
    # Mix a hand edit, a stood line, and a moved paragraph before batch patching.
    doc = edit(doc, "target", 40, 44, "Edit", hand=True)
    doc = stand(doc, kept=lambda _line, idx: "approved" if idx % 3 == 0 else None)

    lines = doc.target.splitlines(keepends=True)
    splices: list[dict] = []
    pos = 0
    for idx, raw in enumerate(lines):
        body = raw.rstrip("\r\n")
        if body.strip() and idx % 2 == 0:
            # Split inside the first word ("Yanyang" -> "Yangyang") and replace a full line.
            if idx == 4:
                splices.append({"side": "target", "start": pos, "end": pos + len(body), "text": "Yangyang: Replaced."})
            else:
                splices.append({"side": "target", "start": pos, "end": pos + 7, "text": "Yangyang"})
        pos += len(raw)
    splices.reverse()
    assert len(splices) >= 4

    batched = edit(doc, splices)
    monkeypatch.setattr(ow, "_batch_splice", lambda *_args, **_kwargs: None)
    sequential = edit(doc, splices)
    assert batched == sequential
    assert protected_lines(batched, True) == protected_lines(sequential, True)
    consistent(batched)

