"""Pure-Python tests for in-editor search and scoped replace (no Qt)."""
from __future__ import annotations

import pytest
from segment_fixture import alignment_rows

from wuwaterm_client.document_controller import DocumentRunController
from wuwaterm_client.manuscript import empty_workfile
from wuwaterm_client.search_replace import (
    SearchMatch,
    find_matches,
    next_match_index,
    replace_matches,
)


class _DummyApi:
    is_configured = False


class _DummyHost:
    def editor_state(self) -> dict:
        return {"cursor": 0}

    def __getattr__(self, _name: str):
        return lambda *args, **kwargs: None


def test_find_matches_case_sensitivity_and_both_sides() -> None:
    text = "Echo echoes ECHO in the valley."
    insensitive = find_matches(text, "echo", side="target", case_sensitive=False)
    assert [(m.start, m.end, m.text) for m in insensitive] == [
        (0, 4, "Echo"),
        (5, 9, "echo"),
        (12, 16, "ECHO"),
    ]
    assert all(m.side == "target" for m in insensitive)

    sensitive = find_matches(text, "echo", side="source", case_sensitive=True)
    assert [(m.start, m.end, m.text) for m in sensitive] == [(5, 9, "echo")]
    assert sensitive[0].side == "source"

    assert find_matches(text, "", side="target") == []
    assert find_matches("", "echo", side="target") == []


def test_find_matches_literal_regex_metacharacters() -> None:
    text = "Check [HP] + (100%) and [hp]."
    matches = find_matches(text, "[hp]", side="target", case_sensitive=False)
    assert [(m.start, m.end, m.text) for m in matches] == [
        (6, 10, "[HP]"),
        (24, 28, "[hp]"),
    ]


def test_astral_unicode_scalar_offsets_and_replace() -> None:
    text = "😀 Camelia and 🚀 Camelia end"
    matches = find_matches(text, "Camelia", side="target")
    assert [(m.start, m.end, m.text) for m in matches] == [
        (2, 9, "Camelia"),
        (16, 23, "Camelia"),
    ]
    result = replace_matches(text, matches[1:], "Camellya")
    assert result is not None
    assert result.text == "😀 Camelia and 🚀 Camellya end"
    assert result.edits == [("target", 16, 23, len("Camellya"))]
    assert result.new_cursor_offset == 16 + len("Camellya")


def test_next_and_prev_navigation_wraps_and_respects_cursor() -> None:
    text = "one two one three one"
    matches = find_matches(text, "one", side="target")
    assert [m.start for m in matches] == [0, 8, 18]

    assert next_match_index(matches, cursor_offset=5, forward=True) == 1
    assert next_match_index(matches, cursor_offset=19, forward=True) == 0
    assert next_match_index(matches, cursor_offset=10, forward=False) == 1
    assert next_match_index(matches, cursor_offset=0, forward=False) == 2


def test_explicit_selection_breaks_an_overlap_and_unchanged_matches_are_not_edits() -> None:
    matches = find_matches("aaaa aa AA", "aa", selected_start=1)
    assert [match.start for match in matches] == [1, 5, 8]
    result = replace_matches("aaaa aa AA", matches, "aa")
    assert result and result.edits == [("target", 8, 10, 2)]
    assert replace_matches(result.text, find_matches(result.text, "aa"), "aa") is None


def test_scoped_segment_search_and_replace_never_touches_other_segments() -> None:
    seg0 = "Camelia waited."
    seg1 = "Camelia smiled and Camelia waved."
    seg2 = "Camelia slept."
    text = f"{seg0}\n\n{seg1}\n\n{seg2}"
    ranges = [
        (0, len(seg0)),
        (len(seg0) + 2, len(seg0) + 2 + len(seg1)),
        (len(seg0) + 2 + len(seg1) + 2, len(text)),
    ]

    matches = find_matches(text, "camelia", scope=ranges[1])
    assert len(matches) == 2
    scoped = replace_matches(text, matches, "Camellya")
    assert scoped is not None and len(scoped.edits) == 2
    assert scoped.text == f"{seg0}\n\nCamellya smiled and Camellya waved.\n\n{seg2}"
    # Only segment 1 changed; segment 0 and segment 2 homographs remain untouched.
    assert scoped.text.startswith(seg0)
    assert scoped.text.endswith(seg2)
    assert all(side == "target" and ranges[1][0] <= start < end <= ranges[1][1]
               for side, start, end, _ in scoped.edits)


def test_single_replace_and_scoped_replace_preserve_edit_history_and_alignments() -> None:
    source = "椿在城楼。\n\n椿穿过回廊。椿停下。"
    target = "Camelia at tower.\n\nCamelia walked. Camelia stopped."
    seg0_t_end = target.index("\n\n")
    seg1_t_start = seg0_t_end + 2
    alignments = [
        {
            "source": {"start": 0, "end": 5, "text": "椿在城楼。"},
            "target": {"start": 0, "end": seg0_t_end, "text": target[:seg0_t_end]},
        },
        {
            "source": {"start": 7, "end": len(source), "text": "椿穿过回廊。椿停下。"},
            "target": {"start": seg1_t_start, "end": len(target), "text": target[seg1_t_start:]},
        },
    ]

    doc = empty_workfile()
    doc.update(source=source, target=target, direction="en", alignments=alignments)
    controller = DocumentRunController(_DummyApi(), _DummyHost())
    controller.edits.open_document(doc)
    ids = [u["id"] for u in controller.edits.ownership.query("memory")]

    matches = find_matches(target, "Camelia")
    assert len(matches) == 3

    res1 = replace_matches(target, matches[:1], "Camellya")
    assert res1
    outcome1 = controller.edits.apply_edit({"target": res1.text}, edits=res1.edits)
    assert outcome1.committed
    assert [u["id"] for u in controller.edits.ownership.query("memory") if u["trusted"]] == ids
    assert controller.edits.payload["target"].startswith("Camellya at tower.")
    # Other occurrences untouched
    assert controller.edits.payload["target"].count("Camelia") == 2

    # Scoped segment replace on segment 1 only
    seg1_range = tuple(controller.edits.ownership.query("memory")[1]["target"])
    current = controller.edits.payload["target"]
    res2 = replace_matches(current, find_matches(current, "Camelia", scope=seg1_range), "Camellya")
    assert res2 and len(res2.edits) == 2
    outcome2 = controller.edits.apply_edit({"target": res2.text}, edits=res2.edits)
    assert outcome2.committed
    assert [u["id"] for u in controller.edits.ownership.query("memory") if u["trusted"]] == ids
    assert controller.edits.payload["target"] == "Camellya at tower.\n\nCamellya walked. Camellya stopped."

    # Undo reverses scoped replace in one step, then single replace in one step.
    assert controller.undo() is not None
    assert controller.edits.payload["target"].count("Camelia") == 2
    assert controller.undo() is not None
    assert controller.edits.payload["target"] == target
    assert alignment_rows(controller.edits.ownership) == alignments

    # Redo reapplies cleanly.
    assert controller.redo() is not None
    assert controller.edits.payload["target"].startswith("Camellya at tower.")


def test_replace_match_rejects_stale_span() -> None:
    stale = SearchMatch(side="target", start=0, end=3, text="xyz")
    with pytest.raises(ValueError, match="stale"):
        replace_matches("abc", [stale], "def")
