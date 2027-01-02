"""Shared editor scenarios. Scalar offsets refer to the preceding snapshot."""

import json
from pathlib import Path

import pytest

from wuwaterm_client import manuscript, segment_records as sr, semantic_session
from wuwaterm_client.document.edit_store import DocumentEditStore, _splices
from wuwaterm_client.document.ownership import (
    Document, edit, land_over, mark, plan, realign,
    translation_of)
from wuwaterm_client.document.state import decode, encode
from wuwaterm_client.document_edits import REASON_NOT_APPLICABLE

FIXTURE = json.loads((Path(__file__).parents[1] / "contracts/document-ownership.json").read_text("utf-8"))


def consistent(d):
    """The pieces spell the two texts they index."""
    assert d.query("text", side="source") == d.source
    assert d.query("text", side="target") == d.target


def replaced(d, side, start, end, text, *, hand=False):
    """The document after an editor writes ``text`` over ``[start, end)``."""
    return edit(d, [dict(side=side, start=start, end=end, text=text, hand=hand)])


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
            d.session.undo_to(d.step_id)
            continue
        if op == "redo":
            undo.append(d)
            d = redo.pop()
            while d.session.step_id != d.step_id:
                d.session.redo()
            continue
        undo.append(d)
        redo.clear()
        if op == "mark":
            req += 1
            sent = d.source
            d = mark(d, req)
        elif op == "land":
            result = land_over(d, req, sent, e["start"], e["end"], e["text"])
            assert (result is None) == e.get("expect_none", False)
            if result is None:
                continue
            d = result.document
        elif op == "confirm_order":
            assert plan(d).proposed
            d = realign(d, plan(d).proposed, action="confirm")
        elif op == "plan":
            plan(d)
        elif op == "confirm":
            unit = d.query("memory")[e["index"]]
            assert unit["trusted"] and unit["target"] == [e["start"], e["end"]]
            assert d.source[slice(*unit["source"])] == e["source"]
            d = d.change("approve", ids=[unit["id"]], direction=e["direction"])
        elif op == "save":
            d = decode(encode(d, draft=False), d.source, d.target, d.protection(listed=True))
        elif op == "legacy":
            d = Document.reopen(d.source, d.target).restore(d.protection(listed=True))
        elif op == "edit":
            d = edit(d, e["changes"])
        elif op == "replace":
            d = replaced(d, e["side"], e["start"], e["end"], e["text"], hand=bool(e.get("hand")))
        elif op == "replace_pair":
            a, b, dest = e["a"], e["b"], (e["x"], e["y"])
            if e.get("refused"):
                with pytest.raises(ValueError, match="invalid manuscript"):
                    mark(d, 1, [(a, b)], over=dest)
                continue
            sent = mark(d, 1, [(a, b)], over=dest)
            d = land_over(sent, 1, d.source, a, b, e["text"], human=e.get("human", False)).document
        elif op == "realign":
            d = realign(d, e["alignments"], action=e.get("action", "align"))
        else:
            d = edit(d, [e])
        assert d is not None
        consistent(d)
    return d


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda case: case["name"])
def test_editor_plan(case):
    d = played(case)
    p = plan(d)
    consistent(d)
    assert d.resumable == bool(p.pending)
    assert d.needs_pairing == bool(d.target and p.unresolved and not p.pending)
    expected = dict(case["expected"])
    for a, b, span in expected.pop("translation_of", ()):
        found = translation_of(d, a, b)
        assert (None if found is None else list(found)) == span
    assert p.unresolved == expected.pop("unresolved", [])
    assert p.proposed == expected.pop("proposed", [])
    assert p.omitted == expected.pop("omitted", [])
    for draft in (False, True):
        stored = encode(d, draft=draft)
        back = decode(stored, d.source, d.target)
        assert back and plan(back) == p
        assert encode(back, draft=draft) == stored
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
    sent = mark(doc, 1)
    shifted = edit(sent, "source", 0, 0, "old ")
    assert land_over(shifted, 1, doc.source, 2, 3, "b").document.target == "a\nb"
    sent.session.undo_to(sent.step_id)
    assert land_over(edit(sent, "target", 1, 1, "\nmanual"), 1, doc.source, 2, 3, "b") is None
    sent.session.undo_to(sent.step_id)
    assert land_over(edit(sent, "source", 2, 3, "B"), 1, doc.source, 2, 3, "b") is None
    assert land_over(doc, 1, doc.source, 2, 3, "b") is None  # undo


def test_continuation_preserves_checked_ranges_and_references():
    doc = Document.seed("A\n\nBC")
    sent = mark(doc, 1)
    refs = [{"kind": "locked_term", "source": "A", "target": "a"}]
    first = land_over(sent, 1, doc.source, 0, 3, "a", refs).document
    assert plan(first).done == [dict(start=0, end=3, origin="machine", target="a", refs=refs)]
    resumed = mark(first.fork(), 2)
    continuous = land_over(first, 1, doc.source, 3, 5, "bc").document
    restarted = land_over(resumed, 2, doc.source, 3, 5, "bc").document
    assert continuous.target == restarted.target == "a\n\nbc"
    assert plan(continuous).done == plan(restarted).done


def test_nothing_is_offered_for_a_rewritten_line_whose_translation_was_added_to_by_hand():
    doc = Document.seed("甲。\n乙。", "a.\nb.", [dict(start=0, end=2, left=0, right=2),
                                               dict(start=3, end=5, left=3, right=5)])
    doc = replaced(doc, "target", 5, 5, " mine")
    doc = replaced(doc, "source", 5, 5, "新")
    assert not doc.resumable and not plan(doc).pending


@pytest.mark.parametrize("case", FIXTURE["decisions"], ids=lambda case: case["name"])
def test_unit_decisions(case):
    d = played(case)
    assert d.target == case["target_after"]
    assert [[u["origin"], u["target"], u["confirmed"]] for u in d.query("memory")] == case["units_after"]
    assert [[e["target_index"], e["origin"]] for e in d.protection()] == case["compatibility"]


def test_identical_replies_report_their_own_insertion_point():
    source = "甲乙"
    doc = mark(Document.seed(source), 1)
    for index in range(2):
        result = land_over(doc, 1, source, index, index + 1, "🐋")
        assert result and result.at == index and result.source == (index, index + 1)
        doc = result.document
    assert doc.target == "🐋🐋"


@pytest.mark.parametrize("side", ["source", "target"])
def test_bulk_replace_uses_already_edited_suffix_and_rejects_stale_ranges(side):
    before = "旧\r\n重复\r\n旧😀旧"
    after = "改\r\n重复\r\n新😀末尾"
    edits = [(side, 9, 10, 2), (side, 0, 8, 8)]
    rows = _splices(side, before, after, edits)
    assert len(rows) == 2
    current = before
    for start, end, text, *_ in rows:
        current = current[:start] + text + current[end:]
    assert current == after
    # A changed gap invalidates the entire list, even after a valid last edit.
    stale = after.replace("😀", "!")
    assert _splices(side, before, stale, edits) == _splices(side, before, stale, None)


def test_two_memory_writes_in_reverse_order_leave_the_middle_review_live_across_undo() -> None:
    source, target = "甲\n乙\n甲", "A\nKeep\nA"
    doc = Document.reopen(source, target, [
        {"source": {"start": s, "end": s + 1}, "target": {"start": a, "end": b}}
        for s, a, b in [(0, 7, 8), (2, 2, 6), (4, 0, 1)]
    ])
    session = semantic_session.Session()
    store = DocumentEditStore(session, editor_state_provider=dict, on_direction_changed=lambda: False)
    store.open_document(dict(manuscript.empty_workfile(), source=source, target=target, direction="en"), doc)
    session.results.append(semantic_session.SegmentResult("乙", "Keep", (2, 3), (2, 6), None))
    identities = [u["id"] for u in doc.query("memory")]
    new, edits = doc.reuse([([0, 1], [7, 8], "last"), ([4, 5], [0, 1], "🌙first")])
    assert store.apply_edit(dict(store.draft_snapshot(), target=new.target), edits=edits, landing=new).committed
    for undo, expected in [(None, "🌙first\nKeep\nlast"), (True, target), (False, new.target)]:
        if undo is not None:
            assert store.step_history(undo=undo)
        assert store.payload["target"] == store.ownership.target == expected
        assert session.results[0].current(source, expected)
        assert [u["id"] for u in store.memory_units()] == identities


def _make_store(source: str = "", target: str = "", direction: str = "en", doc: Document | None = None):
    session = semantic_session.Session()
    store = DocumentEditStore(session, editor_state_provider=dict, on_direction_changed=lambda: False)
    store.open_document(dict(manuscript.empty_workfile(), source=source, target=target, direction=direction), doc)
    return store, session


def _trusted_term_report(source: str = "漂泊者。", target: str = "Rover.") -> tuple[dict, dict, dict]:
    cand = {"candidate_id": "c1", "zh": "漂泊者", "en": "Rover", "category": "character"}
    finding = {
        "rule": "term_consistency",
        "verdict": "needs_review",
        "source_span": {"start": 0, "end": 3, "text": "漂泊者"},
        "target_span": {"start": 0, "end": 5, "text": "Rover"},
        "candidates": [cand],
        "candidates_truncated": False,
    }
    report = {
        "request_id": "req-1",
        "rule_version": sr.RULE_VERSION,
        "matcher_revision": "m1",
        "dictionary": {"schema_version": 1, "source_commit": "abc", "term_count": 10, "revision": "rev-1"},
        "truncated": False,
        "coverage": {"evaluated": 1, "not_evaluated": 0, "rules": ["term_consistency"]},
        "findings": [finding],
    }
    snapshot = {"source": source, "target": target, "direction": "en", "report": report}
    return snapshot, finding, cand


def test_memory_units_refreshes_after_target_edit_following_warmup() -> None:
    doc = Document.seed("甲", "Old", [dict(start=0, end=1, left=0, right=3, drafted=True)])
    store, _ = _make_store("甲", "Old", "en", doc)
    warmed = store.memory_units()
    assert warmed[0]["target"] == [0, 3] and warmed[0]["origin"] == "machine"
    store.edit_text("target", "Updated", edit=(0, 3, 7))
    refreshed = store.memory_units()
    assert refreshed[0]["target"] == [0, 7] and refreshed[0]["origin"] == "hand"
    pair, _, _ = store.active_memory_context("target", 0)
    assert store.confirm(pair, "en") is True
    assert store.memory_units()[0]["confirmed"] == "zh-en"


@pytest.mark.parametrize("padding", [0, 1700])
def test_inflight_screening_survives_two_structural_edits_and_rebuilds_review_cache(padding) -> None:
    long_src = "\n\n".join(f"第{i}段测试内容。" + "文" * 120 for i in range(15))
    long_tgt = "\n\n".join(f"Paragraph {i} content." + "w" * 120 for i in range(15))
    doc = Document.reopen(long_src, long_tgt).change("confirm_order")
    store, session = _make_store(long_src, long_tgt, "en", doc)
    assert len(store.records(None)) == 2
    store.current_pairs().keys()
    assert store.cached_pairs() is not None
    session.targets[1] = ("sig-1", 0, 10)

    # Independent edits have no file slot. Even a short unpaired lead
    # occupies its own window ahead of both existing windows.
    source = "新增首段。" + "文" * padding + "\n\n"
    target = "New lead." + "w" * padding + "\n\n"
    store.edit_text("source", source + long_src, edit=(0, 0, len(source)))
    assert store.cached_pairs() is None
    store.edit_text("target", target + long_tgt, edit=(0, 0, len(target)))
    assert store.cached_pairs() is None
    assert len(store.current_pairs()) == 3
    assert session.targets == {2: ("sig-1", 0, 10)}


def test_unlocated_edit_distinguishes_delta_one_from_delta_two_on_duplicate_sentences() -> None:
    doc1 = Document.seed("甲甲乙", "a1a2b", [
        dict(start=0, end=1, left=0, right=2, drafted=True),
        dict(start=1, end=2, left=2, right=4, drafted=True),
        dict(start=2, end=3, left=4, right=5, drafted=True),
    ])
    store1, _ = _make_store("甲甲乙", "a1a2b", "en", doc1)
    store1.edit_text("source", "甲乙", edit=None)
    p1 = plan(store1.ownership)
    assert [r["target"] for r in p1.done] == ["a1", "b"] and not p1.unresolved
    assert store1.active_memory_context("source", 0)[0].status == "ready"

    doc2 = Document.reopen("A\nA\nB", "a1\na2\nb").change("confirm_order")
    store2, _ = _make_store("A\nA\nB", "a1\na2\nb", "en", doc2)
    store2.edit_text("source", "A\nB", edit=None)
    p2 = plan(store2.ownership)
    assert [r["target"] for r in p2.done] == ["b"] and len(p2.unresolved) == 1


def test_restore_progress_discards_cursor_only_placeholders_but_preserves_completed_segments() -> None:
    long_src = "\n\n".join(f"第{i}段。" + "甲" * 1000 for i in range(2))
    long_tgt = "\n\n".join(f"Seg {i}." + "a" * 1000 for i in range(2))
    base = {**manuscript.empty_workfile(), "source": long_src, "target": long_tgt, "direction": "en"}

    store_cursor, _ = _make_store(long_src, long_tgt, "en")
    parts = sr.rebuild(store_cursor.payload, store_cursor.current_pairs(), check_limits=False)
    cursor_only = sr.with_parts(base, sr.set_current(parts, 1))
    store_cursor.open_document(cursor_only)
    assert store_cursor.restore_progress(None) == 1
    assert store_cursor.payload["segments"] == []

    done_segs = list(parts.segments)
    done_segs[0] = {
        **done_segs[0],
        "status": "done",
        "direction": "en",
        "alignment_input": "automatic",
        "basis": {"rule_version": sr.RULE_VERSION, "matcher_revision": "2" * 64,
                  "dictionary": {"schema_version": "test-schema", "source_commit": "test-commit",
                                 "term_count": 1, "revision": "1" * 64}},
        "result": {"truncated": False, "evaluated": 0, "not_evaluated": 0, "findings": []},
    }
    completed_parts = sr.Parts(done_segs, [], {"current": 1, "completed": [0]})
    raw = manuscript.serialize_workfile(sr.with_parts(base, completed_parts))
    store_done, _ = _make_store()
    store_done.open_document(manuscript.parse_workfile(raw))
    assert store_done.restore_progress(None) == 1
    assert len(store_done.payload["segments"]) == 2
    assert store_done.payload["progress"] == {"current": 1, "completed": [0]}
    resaved = manuscript.parse_workfile(manuscript.serialize_workfile(store_done.payload))
    assert resaved["progress"] == {"current": 1, "completed": [0]}


def test_apply_edit_group_boundary_joins_same_session_and_splits_cross_session_undo() -> None:
    store, _ = _make_store("甲\n乙", "", "en")
    owner = object()
    with store.group(store.ownership, owner, joining=True) as joined1:
        d1 = edit(store.ownership, "target", 0, 0, "A")
        store.apply_edit({"target": d1.target}, landing=d1)
        with store.group(store.ownership, owner, joining=True) as joined2:
            d2 = edit(store.ownership, "target", 1, 1, "\nB")
            store.apply_edit({"target": d2.target}, landing=d2)
    assert not joined1 and joined2
    assert store.payload["target"] == "A\nB"
    assert store.step_history(undo=True) is not None
    assert store.payload["target"] == ""

    store2, _ = _make_store("甲", "", "en")
    with store2.group(store2.ownership, owner, joining=True):
        same = edit(store2.ownership, "target", 0, 0, "A")
        store2.apply_edit({"target": same.target}, landing=same)
        other = Document.reopen("甲", "OTHER")
        store2.apply_edit({"target": other.target}, landing=other)
        with store2.group(store2.ownership, owner, joining=True) as joined_other:
            pass
    assert not joined_other
    assert store2.step_history(undo=True) is not None
    assert store2.payload["target"] == "A"


def test_equal_text_paste_at_nonzero_offset_commits_and_rejects_inflight_request() -> None:
    doc = Document.seed("甲\n乙", "A\nB", [
        dict(start=0, end=1, left=0, right=1, drafted=True),
        dict(start=2, end=3, left=2, right=3, drafted=True),
    ])
    store, _ = _make_store("甲\n乙", "A\nB", "en", doc)
    store.ownership = mark(store.ownership, 1, [(2, 3)], over=(2, 3))
    outcome = store.edit_text("target", "A\nB", edit=(2, 3, 1), pasted=True)
    assert outcome.committed is True
    assert land_over(store.ownership, 1, store.ownership.source, 2, 3, "NEW") is None


def test_choose_document_returns_not_applicable_after_report_invalidated_or_service_reset() -> None:
    store, _ = _make_store("漂泊者。", "Rover.", "en")
    snapshot, finding, cand = _trusted_term_report()
    store.trusted_snapshots.append(snapshot)
    store.payload["history"].append(snapshot)
    assert store.latest_trusted() == snapshot

    # Service switch (#385) rejects confirmation using the prior service's report.
    store.reset_session_tracking()
    assert store.latest_trusted() is None
    res_service = store.choose_document(finding, cand)
    assert res_service is not None and not res_service.committed and res_service.reason == REASON_NOT_APPLICABLE
    assert store.payload["choices"] == []

    # Fresh report invalidated by source edit (#382) returns CommandOutcome(not_applicable), not None.
    store.trusted_snapshots.append(snapshot)
    assert store.latest_trusted() == snapshot
    store.edit_text("source", "漂泊者！", edit=(3, 4, 1))
    res_stale = store.choose_document(finding, cand)
    assert res_stale is not None and not res_stale.committed and res_stale.reason == REASON_NOT_APPLICABLE
    assert store.payload["choices"] == []


def test_open_document_clears_pending_screening_so_new_doc_targets_are_not_remapped() -> None:
    long_src = "\n\n".join(f"第{i}段。" + "文" * 120 for i in range(15))
    long_tgt = "\n\n".join(f"Para {i}." + "w" * 120 for i in range(15))
    doc1 = Document.reopen(long_src, long_tgt).change("confirm_order")
    store, session = _make_store(long_src, long_tgt, "en", doc1)
    store.current_pairs().keys()
    session.targets[0] = ("old-sig", 0, 5)
    store.edit_text("source", "头。\n\n" + long_src, edit=(0, 0, 4))

    doc2_src = "\n\n".join(f"新稿{i}。" + "新" * 120 for i in range(15))
    doc2_tgt = "\n\n".join(f"Fresh {i}." + "f" * 120 for i in range(15))
    store.open_document(dict(manuscript.empty_workfile(), source=doc2_src, target=doc2_tgt, direction="en"))
    session.targets = {0: ("new-sig", 0, 5)}
    store.current_pairs()
    assert session.targets == {0: ("new-sig", 0, 5)}


def test_cross_session_whole_document_replacement_roundtrips_identity_and_content_across_undo_redo() -> None:
    doc1 = Document.reopen("旧源。", "Old target.").change("confirm_order")
    store, _ = _make_store("旧源。", "Old target.", "en", doc1)
    id1 = store.ownership.info["id"]

    doc2 = Document.reopen("新源。", "New target.").change("confirm_order")
    id2 = doc2.info["id"]
    assert doc2.journal is not store.ownership.journal and id1 != id2
    assert store.apply_edit({"source": "新源。", "target": "New target."}, landing=doc2).committed

    assert store.step_history(undo=True) is not None
    assert store.ownership.info["id"] == id1
    assert (store.payload["source"], store.payload["target"]) == ("旧源。", "Old target.")

    assert store.step_history(undo=False) is not None
    assert store.ownership.info["id"] == id2
    assert (store.payload["source"], store.payload["target"]) == ("新源。", "New target.")
    saved = manuscript.parse_workfile(manuscript.serialize_workfile(store.payload))
    assert (saved["source"], saved["target"]) == ("新源。", "New target.")


def test_replacement_between_native_edits_preserves_protection_and_truncates_redo():
    original = Document.reopen("旧。", "Old.").change("confirm_order")
    store, _ = _make_store("旧。", "Old.", "en", original)
    assert store.protect(store.memory_units()[0]["id"], "en")
    protected = encode(store.ownership)
    replacement = Document.reopen("新。", "New.")
    assert store.apply_edit({"source": "新。", "target": "New."}, landing=replacement).committed
    store.edit_text("target", "New.!")
    for expected in ("New.", "Old.", "Old."):
        assert store.step_history(undo=True) and store.ownership.target == expected
    assert not store.can_undo() and not store.memory_units()[0]["confirmed"]
    assert store.step_history(undo=False) and encode(store.ownership) == protected
    assert store.memory_units()[0]["confirmed"] == "zh-en"
    assert store.step_history(undo=False) and store.ownership is replacement
    assert store.step_history(undo=False) and store.ownership.target == "New.!"
    assert not store.can_redo()
    assert store.step_history(undo=True) and store.step_history(undo=True)
    store.edit_text("target", "Old.!")
    assert not store.can_redo() and len(store._checkpoints) == 2
    assert store.step_history(undo=True) and encode(store.ownership) == protected


def test_open_document_reports_unreadable_translation_state_without_losing_text() -> None:
    store, _ = _make_store("", "", "en")

    # Opening a document without translation_state succeeds without reporting unreadable links.
    plain = {**manuscript.empty_workfile(), "source": "甲。", "target": "A.", "direction": "en"}
    assert store.open_document(plain) is False
    assert (store.payload["source"], store.payload["target"]) == ("甲。", "A.")

    # Valid translation_state matching the text restores cleanly and returns False.
    doc = Document.reopen("甲。", "A.").change("confirm_order")
    with_valid = {**plain, "translation_state": encode(doc, draft=False)}
    assert store.open_document(with_valid) is False
    assert (store.payload["source"], store.payload["target"]) == ("甲。", "A.")

    # Null or malformed translation_state reports True while preserving both texts.
    for bad_state in (None, {"version": 999}, "corrupt"):
        broken = {**plain, "translation_state": bad_state}
        assert store.open_document(broken) is True
        assert (store.payload["source"], store.payload["target"]) == ("甲。", "A.")
        assert (store.ownership.source, store.ownership.target) == ("甲。", "A.")

    # Valid state encoded for different text cannot apply and reports True without losing text.
    mismatched = {**plain, "source": "乙。", "translation_state": encode(doc, draft=False)}
    assert store.open_document(mismatched) is True
    assert (store.payload["source"], store.payload["target"]) == ("乙。", "A.")
    assert (store.ownership.source, store.ownership.target) == ("乙。", "A.")


def test_edit_utf16_direct_path_coordinates_and_lazy_materialization() -> None:
    from wuwaterm_client import document_edits

    assert not hasattr(document_edits, "narrow_splice")
    doc = Document.open("甲😀\n乙", "A😀\nB")
    assert doc.text_len("target") == 4
    assert doc.text_len_utf16("target") == 5
    assert doc.scalar_to_utf16("target", 2) == 3
    assert doc.utf16_to_scalar("target", 3) == 2
    with pytest.raises(ValueError, match="surrogate"):
        doc.utf16_to_scalar("target", 2)

    digest_before = doc.native.state_digest()
    edited = doc.edit_utf16("target", 3, 3, "🐋")
    assert edited._target is None and edited._source == "甲😀\n乙"
    assert edited.text_len("target") == 5
    assert edited.text_len_utf16("target") == 7
    assert edited.read_slice("target", 1, 3) == "😀🐋"
    assert edited.native.state_digest() != digest_before
    assert edited.target == "A😀🐋\nB"

    store, _ = _make_store("甲😀\n乙", "A😀\nB", "en")
    out = store.edit_utf16("target", 3, 3, "X")
    assert out.committed and store.ownership._target is None
    undone = store.step_history(undo=True)
    assert undone is not None
    assert undone.edit.utf16_splices == ({"side": "target", "from_u16": 3, "to_u16": 4, "text": ""},)
    assert store.payload["target"] == "A😀\nB"
    redone = store.step_history(undo=False)
    assert redone is not None
    assert redone.edit.utf16_splices == ({"side": "target", "from_u16": 3, "to_u16": 3, "text": "X"},)
    assert store.payload["target"] == "A😀X\nB"

    # A reported edit range that omits out-of-range changes must fall back to full diff so Python and Rust stay synced.
    store2, _ = _make_store("甲", "abc", "en")
    assert store2.edit_text("target", "xby", edit=(2, 3, 1)).committed
    assert store2.payload["target"] == store2.ownership.target == store2.ownership.native.read_text("target") == "xby"


    # PyO3 0.4.34 direct UTF-16 paste flag and UTF-16 batch edit.
    pasted_doc = Document.open("甲\n乙", "A\nB")
    pasted_doc = pasted_doc.edit_utf16("target", 2, 3, "B", pasted=True)
    assert pasted_doc._target is None and pasted_doc.target == "A\nB"
    batch_doc = Document.open("甲😀\n乙", "A😀\nB")
    batch_doc = batch_doc.edit_batch_utf16([("target", 3, 3, "!"), ("source", 0, 1, "丙")])
    assert batch_doc._source is None and batch_doc._target is None
    assert (batch_doc.source, batch_doc.target) == ("丙😀\n乙", "A😀!\nB")


def test_saved_baseline_uses_native_state_rev_without_text_copy_and_detect_direction_is_bounded() -> None:
    from wuwaterm_client.manuscript import detect_direction

    store, _ = _make_store("今汐\n\n忌炎", "Jinhsi\n\nJiyan", "en")
    store.mark_saved()
    assert not hasattr(store, "saved_payload")
    assert store.saved_baseline is not None
    saved_state_rev, saved_meta = store.saved_baseline
    assert saved_state_rev == store.ownership.state_rev
    assert not store.ownership.is_dirty()
    assert "source" not in saved_meta and "target" not in saved_meta

    store.release_cached_text()
    assert store.ownership._source is None and store.ownership._target is None
    assert not store.dirty
    assert store.ownership._source is None and store.ownership._target is None

    assert store.edit_utf16("target", 6, 6, "!").committed
    assert store.dirty and store.ownership.is_dirty() and store.ownership._target is None
    assert store.step_history(undo=True) is not None
    assert not store.dirty and not store.ownership.is_dirty() and store.ownership._target is None

    # Bounded direction detection handles leading English/digits/blanks before a Chinese body without read_text.
    long_zh = ("   \n\n12345 Header Title ID-001\n\n" * 120) + ("今汐在今州城主持议事。\n\n" * 1200)
    doc = Document.open(long_zh, "")
    object.__setattr__(doc, "_source", None)

    class _NoReadText:
        def __init__(self, inner):
            self._inner = inner
            self.slices = 0

        def text_len(self, side: str) -> int:
            return self._inner.text_len(side)

        def read_slice(self, side: str, start: int = 0, end: int | None = None) -> str:
            self.slices += 1
            return self._inner.read_slice(side, start, end)

        @property
        def source(self) -> str:
            raise AssertionError("detect_direction must not materialize full source text")

    probe = _NoReadText(doc)
    assert detect_direction(probe) == "en"
    assert 1 <= probe.slices <= 9

    long_en = ("今汐\n\n" * 10) + ("The Magistrate of Jinzhou inspects the frontier.\n\n" * 800)
    assert detect_direction(_NoReadText(Document.open(long_en, ""))) == "zh"


def test_dirty_native_state_rev_never_calls_state_digest(monkeypatch) -> None:
    store, _ = _make_store("今汐\n\n忌炎", "Jinhsi\n\nJiyan", "en")
    clock = [0.0]
    store.clock = lambda: clock[0]
    store.mark_saved()
    store.release_cached_text()

    digest_calls = 0
    original_digest = Document.state_digest

    def counted_digest(self: Document) -> str:
        nonlocal digest_calls
        digest_calls += 1
        return original_digest(self)

    monkeypatch.setattr(Document, "state_digest", counted_digest)

    # 20 continuous keystrokes + undo back to saved step never invoke state_digest.
    base_len = store.ownership.text_len_utf16("target")
    for i in range(20):
        clock[0] += 50.0
        assert store.edit_utf16("target", base_len + i, base_len + i, "x").committed
        assert store.dirty
    assert digest_calls == 0

    assert store.step_history(undo=True) is not None
    assert not store.dirty
    assert digest_calls == 0

    # Non-text metadata change is O(1) dirty without hashing; undo restores clean without hashing.
    assert store.set_direction("zh").committed
    assert store.dirty
    assert store.step_history(undo=True) is not None
    assert not store.dirty
    assert digest_calls == 0

    # Equal-length replacement ('J' -> 'K') is O(1) dirty without state_digest; undo/redo tracks state_rev.
    clock[0] += 5000.0
    assert store.edit_utf16("target", 0, 1, "K").committed
    assert store.dirty
    assert store.step_history(undo=True) is not None
    assert not store.dirty
    assert store.step_history(undo=False) is not None
    assert store.dirty
    assert store.step_history(undo=True) is not None
    assert not store.dirty
    assert digest_calls == 0

    # Typing 'a' then manual Backspace (non-Undo) advances state_rev -> dirty until Undo returns to saved rev.
    clock[0] += 5000.0
    assert store.edit_utf16("target", base_len, base_len, "a").committed
    assert store.dirty
    clock[0] += 5000.0
    assert store.edit_utf16("target", base_len, base_len + 1, "").committed
    assert store.dirty
    assert store.step_history(undo=True) is not None and store.dirty
    assert store.step_history(undo=True) is not None and not store.dirty
    assert digest_calls == 0

    # IME composition cancel restores clean; commit marks dirty; undo restores clean.
    assert store.edit_text("target", "Jinhsi\n\nJiyann", edit=(base_len, base_len, 1), composing=True).committed
    assert store.dirty
    assert store.edit_text("target", "Jinhsi\n\nJiyan", edit=(base_len, base_len + 1, 0), composing=False).committed
    assert not store.dirty
    assert store.edit_text("target", "Jinhsi\n\nJiyanni", edit=(base_len, base_len, 2), composing=True).committed
    assert store.edit_text("target", "Jinhsi\n\nJiyan你", edit=(base_len, base_len + 2, 1), composing=False).committed
    assert store.dirty
    assert store.step_history(undo=True) is not None and not store.dirty
    assert digest_calls == 0

    # mark_saved breaks typing coalescing so a post-save edit starts a new step and undo lands back on saved.
    clock[0] += 5000.0
    assert store.edit_utf16("target", base_len, base_len, "a").committed
    store.mark_saved()
    saved_step_id = store.ownership.step_id
    clock[0] += 50.0
    assert store.edit_utf16("target", base_len + 1, base_len + 1, "b").committed
    assert store.ownership.step_id != saved_step_id
    assert store.dirty
    assert store.step_history(undo=True) is not None
    assert not store.dirty and store.ownership.target == "Jinhsi\n\nJiyana"
    assert digest_calls == 0

    # clear_saved clears Rust saved_state_rev and marks dirty in O(1).
    store.clear_saved()
    assert store.dirty and store.ownership.is_dirty()
    assert digest_calls == 0

    # Forked speculative edit (e.g. TM reuse) inherits journal + saved_state_rev so Undo restores clean.
    aligned = Document.reopen("今汐\n\n忌炎", "Jinhsi\n\nJiyan").change("confirm_order")
    store_fork, _ = _make_store("今汐\n\n忌炎", "Jinhsi\n\nJiyan", "en", aligned)
    store_fork.mark_saved()
    forked, reuse_edits = store_fork.fork().reuse([([0, 2], [0, 6], "Rover")])
    assert store_fork.apply_edit({"target": forked.target}, edits=reuse_edits, landing=forked).committed
    assert store_fork.dirty
    assert store_fork.step_history(undo=True) is not None
    assert not store_fork.dirty
    assert digest_calls == 0

    # Replacing with a fresh Document at step_id == 0 (equal or different length) reports dirty in O(1).
    store2, _ = _make_store("今汐\n\n忌炎", "Jinhsi\n\nJiyan", "en")
    store2.mark_saved()
    store2.ownership = Document.open("今汐\n\n忌炎", "Kinhsi\n\nJiyan")
    assert store2.ownership.step_id == 0 and store2.dirty
    store2.ownership = Document.open("今汐\n\n忌炎", "different length text")
    assert store2.ownership.step_id == 0 and store2.dirty
    assert digest_calls == 0


def test_load_workfile_with_digest_avoids_44mib_preallocation(tmp_path: Path) -> None:
    import hashlib
    import tracemalloc

    src = "\n\n".join(f"第{i}段：" + "今汐在今州城主持议事，商讨防线部署与共鸣者调派。" * 16 for i in range(500))
    tgt = "\n\n".join(f"Paragraph {i}: " + "Jinhsi presides over Jinzhou, coordinating frontier defense. " * 12 for i in range(500))
    payload = {**manuscript.empty_workfile(), "source": src, "target": tgt, "direction": "en"}
    path = tmp_path / "one_mib.wuwaterm.json"
    manuscript.save_workfile(path, payload)
    raw_bytes = path.read_bytes()
    assert 900_000 <= len(raw_bytes) <= 1_200_000

    tracemalloc.start()
    try:
        loaded, digest = manuscript.load_workfile_with_digest(path)
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert digest == hashlib.sha256(raw_bytes).digest()
    assert loaded["source"] == src and loaded["target"] == tgt
    assert peak < 4 * 1024 * 1024, f"peak allocation too high: {peak / (1024 * 1024):.2f} MiB"

    # Regular file larger than MAX_V3_BYTES is rejected immediately at fstat without reading 44 MiB.
    oversized = tmp_path / "too_big.wuwaterm.json"
    with oversized.open("wb") as handle:
        handle.truncate(manuscript.MAX_V3_BYTES + 1)
    tracemalloc.start()
    try:
        with pytest.raises(manuscript.WorkfileError) as exc_info:
            manuscript.load_workfile_with_digest(oversized)
        _cur2, peak2 = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert exc_info.value.code == "workfile_too_large"
    assert peak2 < 1024 * 1024
