"""The translation state both clients write, against their shared examples."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from test_document_ownership import FIXTURE as OWNERSHIP
from test_document_ownership import consistent, played
from wuwaterm_client.document.ownership import Document, edit, plan
from wuwaterm_client.document.state import VERSION, decode, encode

CONTRACT = json.loads(
    (Path(__file__).parents[1] / "contracts/translation-state.json").read_text(encoding="utf-8")
)
SCENARIOS = {case["name"]: case for case in OWNERSHIP["cases"]}
SCENARIOS |= {case["name"]: case for case in CONTRACT["cases"] if "source" in case}


def dumps(state):
    return json.dumps(state, ensure_ascii=False, separators=(",", ":"))


def assert_no_deleted_text(state, document):
    """A file holds no source or translation text that the document does not say."""
    assert state["removed_source"] == state["removed_target"] == []
    for side, body in enumerate((document.source, document.target)):
        texts = [unit[side] for unit in state["units"]]
        texts += [owner[side + 1] for owner in state["owners"] if type(owner) is list]
        said = "".join(body.split())
        # Lines that only moved are still said, so a text is checked line by line.
        assert all("".join(line.split()) in said for value in texts if type(value) is str for line in value.splitlines())


@pytest.mark.parametrize("case", CONTRACT["cases"], ids=lambda case: case["name"])
def test_state_is_written_and_read_back(case):
    d = played(SCENARIOS[case["name"]])
    inferred = case.get("inferred", False)
    if "legacy" in case:
        old = decode(json.loads(case["legacy"]), d.source, d.target)
        assert dumps(encode(old)) == case["state"]
    for draft, expected in ((True, case["state"]), (False, case.get("file", case["state"]))):
        assert dumps(encode(replace(d, inferred=inferred), draft=draft)) == expected
        back = decode(json.loads(expected), d.source, d.target)
        consistent(back)
        assert back.inferred == inferred
        assert dumps(encode(back, draft=draft)) == expected
        was, now = plan(d), plan(back)
        assert (now.pending, now.done, now.notices) == (was.pending, was.done, was.notices)
        if not draft:
            autosaved = encode(back)
            assert dumps(autosaved) == case.get("reopened", expected)
            again = decode(autosaved, d.source, d.target)
            assert dumps(encode(again, draft=False)) == expected
            assert_no_deleted_text(json.loads(expected), d)


@pytest.mark.parametrize("case", CONTRACT["rejected"], ids=lambda case: case["name"])
def test_state_that_does_not_fit_is_not_read(case):
    d = played(SCENARIOS[case["of"]])
    assert decode(json.loads(case["state"]), d.source, d.target) is None


def test_v1_state_clears_owner_baselines_and_never_auto_replaces():
    """Version 1 wrote owner baselines for unknown-origin pairs; reading v1 keeps
    progress and unit baselines, clears owner baselines, and never auto-replaces."""
    source, target = "甲。\n\n乙。", "a.\n\nb."
    v2 = encode(Document.seed(source, target, [
        dict(start=0, end=2, left=0, right=2, drafted=True),
        dict(start=4, end=6, left=4, right=6, drafted=True),
    ]), draft=False)
    assert v2["version"] == VERSION == 2
    v1 = {**v2, "version": 1}
    back = decode(v1, source, target)
    assert not back.inferred
    consistent(back)
    assert all(owner.baseline is None for part in back.src for owner in part.owners)
    assert all(owner.unit.baseline is not None for part in back.src for owner in part.owners)
    # Editing source raises rewrite (not changed) and schedules no replaceable slot.
    edited = edit(back, "source", 1, 1, "新")
    found = plan(edited)
    assert found.pending == []
    assert [n.kind for n in found.notices] == ["rewrite"]
    # Saving upgrades to version 2 with null owner baselines, so reopening stays safe.
    upgraded = encode(back, draft=False)
    assert upgraded["version"] == 2
    again = decode(upgraded, source, target)
    assert all(owner.baseline is None for part in again.src for owner in part.owners)
    assert plan(edit(again, "source", 1, 1, "新")).pending == []
