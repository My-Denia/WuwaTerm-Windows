"""The translation state both clients write, against their shared examples."""

import json
from pathlib import Path

import pytest

from test_document_ownership import FIXTURE as OWNERSHIP
from test_document_ownership import consistent, played
from wuwaterm_client.document.ownership import Document, edit, plan
from wuwaterm_client.document.state import decode, encode, needs_state

CONTRACT = json.loads(
    (Path(__file__).parents[1] / "contracts/translation-state.json").read_text(encoding="utf-8")
)
SCENARIOS = {case["name"]: case for case in OWNERSHIP["cases"]}
SCENARIOS |= {case["name"]: case for case in CONTRACT["cases"] if "source" in case}


def dumps(state):
    return json.dumps(state, ensure_ascii=False, separators=(",", ":"))


def assert_no_deleted_text(state):
    """A file holds no source or translation text except where it stands."""
    assert state["removed_source"] == state["removed_target"] == []
    texts = [value for unit in state["units"] for value in unit[:2]]
    texts += [value for owner in state["owners"] if type(owner) is list for value in owner[1:3]]
    assert not [value for value in texts if type(value) is str]


@pytest.mark.parametrize("case", CONTRACT["cases"], ids=lambda case: case["name"])
def test_state_is_written_and_read_back(case):
    d = played(SCENARIOS[case["name"]])
    inferred = case.get("inferred", False)
    for draft, expected in ((True, case["state"]), (False, case.get("file", case["state"]))):
        assert dumps(encode(d, inferred, draft=draft)) == expected
        back, flag = decode(json.loads(expected), d.source, d.target)
        consistent(back)
        assert flag == inferred
        assert dumps(encode(back, flag, draft=draft)) == expected
        was, now = plan(d), plan(back)
        assert (now.pending, now.done, now.notices) == (was.pending, was.done, was.notices)
        if not draft:
            autosaved = encode(back, flag)
            assert dumps(autosaved) == case.get("reopened", expected)
            again = decode(autosaved, d.source, d.target)[0]
            assert dumps(encode(again, flag, draft=False)) == expected
            assert_no_deleted_text(json.loads(expected))


@pytest.mark.parametrize("case", CONTRACT["rejected"], ids=lambda case: case["name"])
def test_state_that_does_not_fit_is_not_read(case):
    d = played(SCENARIOS[case["of"]])
    assert decode(json.loads(case["state"]), d.source, d.target) is None


def test_only_a_settled_translation_that_reopens_from_its_texts_does_without_state():
    done = Document.reopen("甲句。\n\n乙句。", "A.\n\nB.")
    assert not needs_state(done)
    assert not needs_state(Document.reopen("", ""))
    # Alignments are read instead of the paragraphs.
    assert needs_state(done, [{"source": {"start": 0, "end": 3}, "target": None}])
    for case, document in {
        "nothing translated": Document.reopen("甲句。", ""),
        "a paragraph waiting": edit(done, "target", 4, 6, ""),
        "a source rewritten": edit(done, "source", 0, 3, "改句。"),
        "which pairs which is unknown": Document.reopen("甲句。", "A.\n\nB."),
        "pairs the paragraphs would not find": Document.seed(
            "甲句。\n\n乙句。", "A. B.", [dict(start=0, end=3, left=0, right=2), dict(start=5, end=8, left=3, right=5)]),
    }.items():
        assert needs_state(document), case
