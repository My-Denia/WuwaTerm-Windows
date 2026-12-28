"""The translation state both clients write, against their shared examples."""

import json
from pathlib import Path

import pytest

from test_document_ownership import FIXTURE as OWNERSHIP
from test_document_ownership import consistent, played
from wuwaterm_client.document.ownership import edit, plan
from wuwaterm_client.document.state import VERSION, decode, encode

CONTRACT = json.loads(
    (Path(__file__).parents[1] / "contracts/translation-state.json").read_text(encoding="utf-8")
)
SCENARIOS = {case["name"]: case for case in OWNERSHIP["cases"]}
SCENARIOS |= {case["name"]: case for case in CONTRACT["cases"] if "source" in case}


@pytest.mark.parametrize("case", CONTRACT["cases"], ids=lambda case: case["name"])
def test_frozen_state_migrates_once(case):
    d = played(SCENARIOS[case["name"]])
    for field in ("legacy", "state", "file", "reopened"):
        if field not in case:
            continue
        old = decode(json.loads(case[field]), d.source, d.target)
        consistent(old)
        state = encode(old, draft=field == "state")
        assert state["version"] == VERSION
        back = decode(state, d.source, d.target)
        assert encode(back, draft=field == "state") == state
        assert plan(back)[1:] == plan(old)[1:]
        assert len({u["record"]["id"] for u in state["units"]}) == len(state["units"])
        for unit in encode(old, draft=False)["units"]:
            record = unit["record"]
            if "before" in record:
                assert record["before"] == ""
                assert "refs" not in record


@pytest.mark.parametrize("case", CONTRACT["rejected"], ids=lambda case: case["name"])
def test_state_that_does_not_fit_is_not_read(case):
    d = played(SCENARIOS[case["of"]])
    assert decode(json.loads(case["state"]), d.source, d.target) is None


def test_v1_owner_never_authorizes_automatic_replacement():
    source, target = "甲。\n\n乙。", "a.\n\nb."
    v1 = dict(version=1, flags=0, source=[4, 1, 2, 2], target=[4, 1, 2, 2],
              attrs=[[0], [1, 0], [1, 1]], owners=[0, 1],
              units=[[[a, 2], [a, 2], [a, 2], 0, 1, 1, []] for a in (0, 4)],
              removed_source=[], removed_target=[])
    back = decode(v1, source, target)
    consistent(back)
    upgraded = encode(back, draft=False)
    assert upgraded["version"] == 3
    assert len(plan(back).done) == 2
    for doc in (back, decode(upgraded, source, target)):
        found = plan(edit(doc, "source", 1, 1, "新"))
        assert found.pending == []
        assert [n.kind for n in found.notices] == ["rewrite"]
