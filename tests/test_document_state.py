"""The translation state both clients write, against their shared examples."""

import json
from pathlib import Path

import pytest

from test_document_ownership import FIXTURE as OWNERSHIP
from test_document_ownership import consistent, played
from wuwaterm_client.document.ownership import plan
from wuwaterm_client.document.state import decode, encode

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
            assert_no_deleted_text(json.loads(expected), d)


@pytest.mark.parametrize("case", CONTRACT["rejected"], ids=lambda case: case["name"])
def test_state_that_does_not_fit_is_not_read(case):
    d = played(SCENARIOS[case["of"]])
    assert decode(json.loads(case["state"]), d.source, d.target) is None
