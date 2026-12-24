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


@pytest.mark.parametrize("case", CONTRACT["cases"], ids=lambda case: case["name"])
def test_state_is_written_and_read_back(case):
    d = played(SCENARIOS[case["name"]])
    inferred = case.get("inferred", False)
    for removed, expected in ((True, case["state"]), (False, case.get("file", case["state"]))):
        assert dumps(encode(d, inferred, removed=removed)) == expected
        back, flag = decode(json.loads(expected), d.source, d.target)
        consistent(back)
        assert flag == inferred
        assert dumps(encode(back, flag, removed=removed)) == expected
        was, now = plan(d), plan(back)
        assert (now.pending, now.done, now.notices) == (was.pending, was.done, was.notices)


@pytest.mark.parametrize("case", CONTRACT["rejected"], ids=lambda case: case["name"])
def test_state_that_does_not_fit_is_not_read(case):
    d = played(SCENARIOS[case["of"]])
    assert decode(json.loads(case["state"]), d.source, d.target) is None
