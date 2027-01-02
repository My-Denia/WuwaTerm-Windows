"""Long-manuscript segment records at runtime (public Web contracts/manuscript-v3/SPEC.md).

Pure: needs only pytest, plus the pinned Web checkout for the fixture checks.
The behaviour tests use synthetic text and a stand-in for Core's review-v2
responses; nothing is sent anywhere.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from segment_fixture import pair_segments
from wuwaterm_client import manuscript
from wuwaterm_client import segment_records as sr
from wuwaterm_client import semantic_session as sessions
from wuwaterm_client.document.edit_store import DocumentEditStore
from wuwaterm_client.document.ownership import Document

NOT_CURRENT_INPUTS = ("valid-v3-hash-not-current.json", "valid-v3-inputs-not-current.json",
                      "valid-v3-2000-core-8-offered.json")
NOT_SEGMENTATION = ("valid-v3-512-segments.json", "valid-v3-2000-core-8-offered.json")
EMPTY_LIST_DIGEST = "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"


def _edited(payload, side, changes):
    store = DocumentEditStore(sessions.Session(), editor_state_provider=dict, on_direction_changed=lambda: False)
    store.open_document(payload)
    text = payload[side]
    for a, b, inserted in reversed(changes):
        text = text[:a] + inserted + text[b:]
    if len(changes) == 1:
        store.edit_text(side, text, edit=(a, b, len(inserted)))
    else:
        store.apply_edit({side: text}, edits=[(side, a, b, len(t)) for a, b, t in reversed(changes)])
    return {**store.payload, "segments": list(store.payload["segments"])}


def _fixtures(contract_source) -> dict[str, dict]:
    """Every unpadded valid v3 fixture with records, read by the client's parser."""
    folder = contract_source("web") / "contracts" / "manuscript-v3"
    out = {}
    for case in json.loads((folder / "cases.json").read_text(encoding="utf-8"))["valid"]:
        if "pad_to_bytes" in case or case["file"] in out:
            continue
        value = manuscript.parse_workfile((folder / case["file"]).read_text(encoding="utf-8"))
        if value["format"] == manuscript.WORKFILE_FORMAT_V3 and value["segments"]:
            out[case["file"]] = value
    return out


def _cores(record: dict) -> tuple:
    return (record["source_start"], record["source_end"]), (record["target_start"], record["target_end"])


def _input(value: dict, record: dict) -> str:
    return sr.plan_request(value, record["index"], None).alignment_input


def test_fixture_hashes_ranges_and_request_inputs(contract_source) -> None:
    """Reference test g: the stored hashes, ranges and inputs agree with this client's rules."""
    fixtures = _fixtures(contract_source)
    for name, value in fixtures.items():
        for record in value["segments"]:
            (a, b), (c, d) = _cores(record)
            now = sr.content_hash(value["source"][a:b]), sr.content_hash(value["target"][c:d])
            if (name, record["index"]) == ("valid-v3-hash-not-current.json", 1):
                assert record["source_hash"] != now[0] and record["target_hash"] == now[1]
            else:
                assert (record["source_hash"], record["target_hash"]) == now, (name, record["index"])
        if name not in NOT_SEGMENTATION:
            pairs = pair_segments(value["source"], value["target"], 1800, value["alignments"])
            assert [(p.status, (p.source.core_start, p.source.core_end), (p.target.core_start, p.target.core_end))
                    for p in pairs] == [("ready", *_cores(r)) for r in value["segments"]], name
        if name not in NOT_CURRENT_INPUTS:
            for record in value["segments"]:
                if record["status"] != "pending":
                    assert (record["direction"], record["alignment_input"]) == (value["direction"], _input(value, record))
    explicit = [r["alignment_input"] for r in fixtures["valid-v3-explicit-alignments.json"]["segments"]
                if r["status"] != "pending"]
    assert explicit and all(i != manuscript.ALIGNMENT_AUTOMATIC for i in explicit)
    inputs = fixtures["valid-v3-inputs-not-current.json"]
    one, two = inputs["segments"][1], inputs["segments"][2]
    assert one["direction"] != inputs["direction"] and one["alignment_input"] == _input(inputs, one)
    assert two["direction"] == inputs["direction"] and two["alignment_input"] != _input(inputs, two)
    spec = (contract_source("web") / "contracts" / "manuscript-v3" / "SPEC.md").read_text(encoding="utf-8")
    assert EMPTY_LIST_DIGEST in spec


def test_fixture_reuse_candidates_and_reopening(contract_source) -> None:
    """Only the not-current fixture records fail the content and input check, and
    normalizing a file changes only what is not current."""
    not_candidates = {("valid-v3-inputs-not-current.json", 1), ("valid-v3-inputs-not-current.json", 2),
                      ("valid-v3-hash-not-current.json", 1)}
    seen = set()
    for name, value in _fixtures(contract_source).items():
        for record in value["segments"]:
            if record["status"] == "pending":
                continue
            # A stale record is never a candidate; with its status set aside, the
            # hashes, direction and alignment input alone decide.
            candidate = sr.record_view({**record, "status": "done"}, value, None).state == "saved"
            assert candidate == ((name, record["index"]) not in not_candidates), (name, record["index"])
            assert (sr.record_view(record, value, None).state == "saved") == (candidate and record["status"] == "done")
            seen.add((name, record["index"]))
        if name in NOT_SEGMENTATION:
            continue
        parts = sr.rebuild(value, pair_segments(value["source"], value["target"], 1800, value["alignments"]))
        statuses = [r["status"] for r in parts.segments]
        if name == "valid-v3-inputs-not-current.json":
            assert statuses == ["pending", "pending", "stale"] and parts.progress["completed"] == [2]
        elif name == "valid-v3-hash-not-current.json":
            assert statuses == ["pending", "pending", "stale"]
        else:
            assert parts == sr.parts_of(value), name
    assert not_candidates <= seen


def test_shared_workbench_cases_drive_the_domain_state_and_plan(contract_source) -> None:
    folder = contract_source("web") / "contracts" / "workbench-state"
    suite = json.loads((folder / "cases.json").read_text(encoding="utf-8"))
    assert suite["schema"] == "wuwaterm-workbench-state-cases-v1"
    assert len(suite["cases"]) == 6
    original = manuscript.parse_workfile((folder / suite["manuscript"]).read_text(encoding="utf-8"))
    matching = original["segments"][suite["basis_record"]]["basis"]

    for case in suite["cases"]:
        payload = original
        edit = case.get("edit")
        if edit:
            payload = dict(original)
            if "side" in edit:
                side = edit["side"]
                before = original[side]
                assert edit["find"] in before, case["id"]
                start = before.index(edit["find"])
                payload = _edited(original, side, [(start, start + len(edit["find"]), edit["replace"])])
            else:
                payload.update(edit)
            pairs = pair_segments(payload["source"], payload["target"], 1800, payload["alignments"] or None)
            payload = sr.with_parts(payload, sr.rebuild(payload, pairs))
        pairs = pair_segments(payload["source"], payload["target"], 1800, payload["alignments"] or None)
        basis = (None if case["basis"] == "unknown" else matching if case["basis"] == "matching"
                 else {**matching, "matcher_revision": "a" * 64})
        derived = [sr.record_view(record, payload, basis) for record in payload["segments"]]
        plan = sr.term_plan(payload, pairs, basis)
        assert [view.state for view in derived] == case["states"], case["id"]
        assert list(plan.due) == case["due"], case["id"]
        assert plan.probe == case["probe"], case["id"]
        assert payload["progress"]["completed"] == case["completed"], case["id"]


def test_alignment_input_rule_example() -> None:
    """Only the confirmed spans projected by the kernel reach the request."""
    items = sr.request_rows([[0, 2, 0, 2]], "cd🙂ef", "DE🙂FG")
    minified = '[{"source":{"start":0,"end":2,"text":"cd"},"target":{"start":0,"end":2,"text":"DE"}}]'
    assert sr.alignment_input(items) == hashlib.sha256(minified.encode()).hexdigest()
    assert sr.alignment_input([]) == EMPTY_LIST_DIGEST
    assert sr.alignment_input(None) == "automatic"


# ---- behaviour, with a stand-in for Core ----

def _candidate(zh: str, en: str, category: str = "character") -> dict:
    return {"candidate_id": hashlib.sha256(f"{zh}|{en}|{category}".encode()).hexdigest(),
            "zh": zh, "en": en, "category": category}


TERMS = {"甲术": [_candidate("甲术", "Alpha")], "乙术": [_candidate("乙术", "Beta"), _candidate("乙术", "Bet", "item")],
         "丙术": [_candidate("丙术", "Gamma")], "丁术": [_candidate("丁术", "Delta")]}
B1 = {"rule_version": "review-v2", "dictionary": {"schema_version": "test-schema", "source_commit": "test-commit",
                                                  "term_count": 4, "revision": "1" * 64}, "matcher_revision": "2" * 64}
B2 = {**B1, "matcher_revision": "3" * 64}
B3 = {**B1, "dictionary": {**B1["dictionary"], "revision": "4" * 64}}


def core_report(request: sr.Request, server: dict, terms: dict = TERMS, truncated: tuple = (), *,
                verdict: str = "needs_review", reason: str | None = None) -> dict:
    """What Core answers for the request under the server's basis: one finding per occurrence.

    ``verdict`` is what the stand-in says about them; a first candidate's English
    rendering that the target core really holds becomes the finding's target span."""
    found = sorted((start, surface) for surface in terms
                   for start in range(len(request.source)) if request.source.startswith(surface, start))
    findings = []
    for source_start, term in found:
        at = request.target.find(terms[term][0]["en"])
        finding = {"id": f"{source_start}:{source_start + len(term)}:{term}", "verdict": verdict,
                   "rule_id": "review.term_pair",
                   "source_span": {"start": source_start, "end": source_start + len(term), "text": term},
                   "target_span": None if at < 0 else {
                       "start": at, "end": at + len(terms[term][0]["en"]), "text": terms[term][0]["en"]},
                   "candidates": [{"zh": c["zh"], "en": c["en"], "category": c["category"], "sources": [],
                                   "candidate_id": c["candidate_id"]} for c in terms[term]],
                   "candidates_truncated": term in truncated}
        if reason is not None:
            finding["reason"] = reason
        findings.append(finding)
    not_evaluated = sum(1 for f in findings if f["verdict"] == "not_evaluated")
    return {"request_id": "synthetic", "source_revision": sr.content_hash(request.source),
            "target_revision": sr.content_hash(request.target), "rule_version": "review-v2",
            "matcher_revision": server["matcher_revision"], "dictionary": dict(server["dictionary"]),
            "coverage": {"evaluated": len(findings) - not_evaluated, "not_evaluated": not_evaluated,
                         "rules": list(sr.COVERAGE_RULES)},
            "findings": findings, "truncated": False}


def manuscript_of(sizes: list[int], words: dict[int, str]) -> dict:
    """Paragraphs of the given source sizes; ``words`` puts terms at the start of a paragraph."""
    def paragraph(i: int, size: int) -> str:
        head = f"段{i:03d}{words.get(i, '')}"
        return head + "文" * (size - len(head))
    return {"source": "\n\n".join(paragraph(i, n) for i, n in enumerate(sizes)),
            "target": "\n\n".join(f"Paragraph {i:03d} ".ljust(400, "x") for i in range(len(sizes))),
            "direction": "en", "alignments": None, "choices": [], "history": []}


def test_direct_read_of_last_window_on_the_first_page():
    payload = manuscript_of([1000] * 40, {})
    windows = sr.Windows(Document.reopen(payload["source"], payload["target"]))
    assert len(windows) == 40
    assert windows[31] == pairs_of(payload)[31]


def pairs_of(payload: dict) -> list:
    return pair_segments(payload["source"], payload["target"], 1800, payload["alignments"] or None)


def check(payload: dict, index: int, basis: dict | None, server: dict, **report) -> tuple[dict, dict, sr.Applied]:
    """One segment check as the view runs it: the planned request, then one more when ``again``."""
    request = sr.plan_request(payload, index, basis)
    for _ in range(3):
        applied = sr.apply_response(payload, request, core_report(request, server, **report), basis)
        payload, basis = sr.with_parts(payload, applied.parts), applied.basis
        if not applied.again:
            break
        request = sr.plan_request(payload, index, basis)
    return payload, basis, applied


def review_all(payload: dict, server: dict, basis: dict | None = None, **report) -> tuple[dict, dict]:
    payload = sr.with_parts(payload, sr.rebuild(payload, pairs_of(payload), basis))
    attempted: set[int] = set()
    while order := sr.term_plan(payload, pairs_of(payload), basis, attempted).order:
        index = order[0]
        payload, basis, _ = check(payload, index, basis, server, **report)
        attempted.add(index)
    return payload, basis


def choose_all(payload: dict, index: int, choices: list[tuple]) -> dict:
    for start, choice, candidate_id in choices:
        payload = sr.with_parts(payload, sr.choose(payload, index, start, start + 2, choice, candidate_id))
    return payload


def statuses(payload: dict) -> list[str]:
    return [r["status"] for r in sr.parts_of(payload).segments]


def test_combined_plan_probes_before_semantics_and_skips_attempted_pairs() -> None:
    payload, basis = review_all(manuscript_of([500] * 12, {}), B1)
    payload = sr.with_parts(payload, sr.set_current(sr.parts_of(payload), 2))
    pairs = pairs_of(payload)
    session = sessions.Session()

    # All term results are saved on reopen; position 2 is the one probe,
    # even though semantic work also starts at position 0.
    probe = sr.next_review(payload, pairs, None, session, semantic=True, terms=True)
    assert probe == sr.NextReview(2, term=True, semantic=True)
    # Once the probe matches, the same saved results are current and the
    # earliest semantic request does not repeat the term request.
    first = sr.next_review(payload, pairs, basis, session, semantic=True, terms=True)
    assert first == sr.NextReview(0, term=False, semantic=True)
    attempted = {0}
    second = sr.next_review(payload, pairs, basis, session, semantic=True,
                            terms=True, skip=attempted)
    assert second == sr.NextReview(1, term=False, semantic=True)
    attempted.update(range(len(pairs)))
    assert sr.next_review(payload, pairs, basis, session, semantic=True,
                          terms=True, skip=attempted) is None


def test_reopening_costs_one_probe_and_a_matcher_change_makes_done_records_stale() -> None:
    payload, basis = review_all(manuscript_of([500] * 12, {1: "甲术"}), B1)
    assert basis == B1 and statuses(payload) == ["done"] * 4
    parts = sr.set_current(sr.parts_of(payload), 2)
    payload = sr.with_parts(payload, sr.set_finished(sr.set_finished(parts, 0, True), 1, True))
    reopened = manuscript.parse_workfile(manuscript.serialize_workfile(payload))
    pairs = pairs_of(reopened)
    assert sr.rebuild(reopened, pairs) == sr.parts_of(reopened)
    # No basis yet: nothing needs a check, so the probe goes to progress.current.
    probe = sr.plan_request(reopened, sr.term_plan(reopened, pairs, None).probe, None)
    assert probe.index == 2 and probe.resolutions == [] and probe.resolution_context is None
    applied = sr.apply_response(reopened, probe, core_report(probe, B1), None)
    assert (applied.outcome, applied.basis, applied.parts) == ("current", B1, sr.parts_of(reopened))
    assert not sr.term_plan(reopened, pairs, B1).order
    # Only the matcher revision changes: that basis becomes current, the other done records turn stale.
    request = sr.plan_request(reopened, 3, B1)
    applied = sr.apply_response(reopened, request, core_report(request, B2), B1)
    after = sr.with_parts(reopened, applied.parts)
    assert applied.basis == B2 and statuses(after) == ["stale", "stale", "stale", "done"]
    assert [sr.record_view(r, after, B2).needs_check for r in applied.parts.segments] == [True, True, True, False]
    assert applied.parts.progress == {"current": 2, "completed": [0, 1]}
    assert sr.term_plan(after, pairs, B2).order[0] == 0
    assert sr.term_plan(after, pairs, None).probe == 2   # a probe prefers progress.current when it needs a check
    # A reused record renders as the report it was compacted from, without request id and sources.
    rebuilt = sr.expand_result(applied.parts.segments[3], after["source"], after["target"])
    assert rebuilt == {**core_report(request, B2), "request_id": None}


def test_realignment_keeps_matching_choices_confirms_them_and_never_drops_one() -> None:
    payload, basis = review_all(manuscript_of([500] * 12, {0: "甲术乙术丙术丁术"}), B1)
    payload = choose_all(payload, 0, [(4, sr.OFFICIAL_PAIR, TERMS["甲术"][0]["candidate_id"]), (6, sr.NOT_A_TERM, None),
                                      (8, sr.OFFICIAL_PAIR, TERMS["丙术"][0]["candidate_id"]),
                                      (10, sr.OFFICIAL_PAIR, TERMS["丁术"][0]["candidate_id"])])
    assert statuses(payload)[0] == "stale"
    payload, basis, applied = check(payload, 0, basis, B1)
    assert applied.outcome == "stored" and statuses(payload)[0] == "done"
    # Core's dictionary moved on: 丙术 has another rendering, 丁术 is no longer a term, and
    # 乙术 is now reported with candidates_truncated. Core rejects the stale context.
    terms = {"甲术": TERMS["甲术"], "乙术": TERMS["乙术"], "丙术": [_candidate("丙术", "Gamma Prime")]}
    assert len(sr.plan_request(payload, 0, basis).resolutions) == 4
    fallback = sr.plan_request(payload, 0, basis, allow_resolutions=False)
    assert fallback.resolutions == [] and fallback.resolution_context is None and fallback.realign
    applied = sr.apply_response(payload, fallback, core_report(fallback, B3, terms, ("乙术",)), basis)
    record = applied.parts.segments[0]
    assert [(c["source_span"]["text"], c["confirmed"]) for c in record["choices"]] == [
        ("甲术", True), ("乙术", True), ("丙术", False), ("丁术", False)]
    assert record["status"] == "stale" and applied.again and applied.basis == B3
    payload = sr.with_parts(payload, applied.parts)
    again = sr.plan_request(payload, 0, B3)
    assert again.resolutions == [
        {"mention_id": "4:6:甲术", "choice": "official_pair", "candidate_id": TERMS["甲术"][0]["candidate_id"]},
        {"mention_id": "6:8:乙术", "choice": "not_a_term"}]
    assert again.resolution_context == {"source_revision": sr.content_hash(again.source), "rule_version": "review-v2",
                                        "dictionary_revision": "4" * 64, "matcher_revision": "2" * 64}
    final = sr.apply_response(payload, again, core_report(again, B3, terms, ("乙术",)), B3)
    assert final.parts.segments[0]["status"] == "done" and not final.again
    assert len(final.parts.segments[0]["choices"]) == 4
    # Removing an unconfirmed choice leaves the result exact; removing a confirmed one does not.
    payload = sr.with_parts(payload, final.parts)
    assert sr.unchoose(payload, 0, 8, 10).segments[0]["status"] == "done"
    assert sr.unchoose(payload, 0, 4, 6).segments[0]["status"] == "stale"


def _fixture_after_target_edit(contract_source, at_core_end: bool) -> tuple[dict, dict, dict]:
    """valid-v3-all-parts.json read by the real parser, with record 1's choice for
    示例名 unconfirmed (its finding and candidate still exist; 示例物 stays
    confirmed, 示例城 has no finding), then one scalar typed in record 1's
    target and the parts normalized as the view does.
    Returns the payload, the session basis (record 1's) and a Core stand-in's
    term table taken from the fixture's own result."""
    folder = contract_source("web") / "contracts" / "manuscript-v3"
    raw = json.loads((folder / "valid-v3-all-parts.json").read_text(encoding="utf-8"))
    choice = raw["segments"][1]["choices"][0]
    assert choice["source_span"]["text"] == "示例名" and choice["confirmed"]
    choice["confirmed"] = False
    payload = manuscript.parse_workfile(json.dumps(raw, ensure_ascii=False))
    record = payload["segments"][1]
    basis = record["basis"]
    assert statuses(payload) == ["pending", "done", "stale"]
    assert [c["confirmed"] for c in record["choices"]] == [False, True, False]
    core = payload["source"][record["source_start"]:record["source_end"]]
    terms = {core[f["source"][0]:f["source"][1]]: f["candidates"] for f in record["result"]["findings"]}
    assert sorted(terms) == ["示例名", "示例物"]
    # Typing at the boundary must also invalidate a growing target core.
    at = record["target_end"] if at_core_end else record["target_start"] + 40
    edited = _edited(payload, "target", [(at, at, "加")])
    assert statuses(edited) == ["pending", "pending", "stale"]
    # SPEC step 6: the choices keep their confirmed values until the re-check ...
    assert [c["confirmed"] for c in edited["segments"][1]["choices"]] == [False, True, False]
    # ... and the file written meanwhile holds a pending record with its choices unconfirmed.
    meanwhile = manuscript.parse_workfile(manuscript.serialize_workfile(edited))
    assert meanwhile["segments"][1]["status"] == "pending"
    assert [c["confirmed"] for c in meanwhile["segments"][1]["choices"]] == [False, False, False]
    assert "prior" not in manuscript.serialize_workfile(edited)
    return edited, basis, terms


def _recheck_record_1(payload: dict, basis: dict, terms: dict) -> tuple[dict, dict, list]:
    """Record 1's check as the view runs it: the planned request, then one more while ``again``."""
    sent = []
    request = sr.plan_request(payload, 1, basis)
    for _ in range(3):
        sent.append(request)
        applied = sr.apply_response(payload, request, core_report(request, basis, terms, ("示例物",)), basis)
        assert applied.outcome == "stored"
        payload, basis = sr.with_parts(payload, applied.parts), applied.basis
        if not applied.again:
            break
        request = sr.plan_request(payload, 1, basis)
    return payload, basis, sent


@pytest.mark.parametrize("at_core_end", [False, True], ids=["typed-inside-the-core", "typed-at-the-core-end"])
def test_a_target_edit_re_check_never_confirms_a_choice_that_was_unconfirmed(contract_source, at_core_end) -> None:
    """SPEC step 6, the target-only paragraph: the re-check realigns, but a choice
    that was unconfirmed before the edit stays unconfirmed even though its
    finding and candidate still exist; one that was confirmed and still
    matches is confirmed again."""
    payload, basis, terms = _fixture_after_target_edit(contract_source, at_core_end)
    payload, basis, sent = _recheck_record_1(payload, basis, terms)
    assert statuses(payload) == ["pending", "done", "stale"]
    written = manuscript.parse_workfile(manuscript.serialize_workfile(payload))
    record = written["segments"][1]
    assert record["status"] == "done"
    assert [(c["source_span"]["text"], c["confirmed"]) for c in record["choices"]] == [
        ("示例名", False), ("示例物", True), ("示例城", False)]
    # This client first realigns without resolutions, then sends what was confirmed before the edit.
    assert [r.resolutions for r in sent] == [[], [{"mention_id": "6:9:示例物", "choice": "not_a_term"}]]


def test_a_new_direction_ends_what_a_target_edit_kept_even_when_it_is_switched_back(contract_source) -> None:
    """A direction change leaves every choice unconfirmed (Web drops what it remembers),
    so after switching back the re-check realigns by step 7: every matching choice is confirmed."""
    payload, basis, terms = _fixture_after_target_edit(contract_source, False)
    for direction in ("zh", "en"):
        payload = {**payload, "direction": direction}
        payload = sr.with_parts(payload, sr.rebuild(payload, pairs_of(payload), basis))
        assert [c["confirmed"] for c in payload["segments"][1]["choices"]] == [False, False, False]
        assert "prior" not in payload["segments"][1]
    payload, _, sent = _recheck_record_1(payload, basis, terms)
    written = manuscript.parse_workfile(manuscript.serialize_workfile(payload))
    assert [(c["source_span"]["text"], c["confirmed"]) for c in written["segments"][1]["choices"]] == [
        ("示例名", True), ("示例物", True), ("示例城", False)]


def test_a_batch_keeps_the_middle_finished_and_uses_original_coordinates_for_history() -> None:
    payload, basis = review_all(manuscript_of([500] * 12, {4: "甲术丙术"}), B1)
    payload = choose_all(payload, 1, [(506, sr.OFFICIAL_PAIR, TERMS["甲术"][0]["candidate_id"]),
                                      (508, sr.OFFICIAL_PAIR, TERMS["丙术"][0]["candidate_id"])])
    payload, basis, _ = check(payload, 1, basis, B1)
    parts = sr.set_finished(sr.set_finished(sr.parts_of(payload), 1, True), 2, True)
    before = payload["source"]
    a, b = _cores(parts.segments[1])[0]
    # The later insertion changes the record length before a right-to-left
    # editor reaches either term. Neither choice belongs to that intermediate.
    last = parts.segments[3]["source_start"] + 10
    edits = [(a + 506, a + 507, 0), (a + 508, a + 509, 2), (a + 600, a + 600, 3),
             (last, last, 1)]
    changed = sr.parts_of(_edited(sr.with_parts(payload, parts), "source", [(a, b, "增" * n) for a, b, n in edits]))
    assert changed.progress["completed"] == [2]
    assert changed.segments[2]["result"] is parts.segments[2]["result"]
    assert changed.segments[2]["source_start"] == parts.segments[2]["source_start"] + 3
    assert changed.segments[1]["choices"] == []
    assert [(h["source_hash"], h["source_span"]["text"]) for h in changed.history] == [
        (sr.content_hash(before[a:b]), t) for t in ("甲术", "丙术")
    ]


def test_an_edit_inside_one_segment_makes_only_that_record_pending() -> None:
    payload, basis = review_all(manuscript_of([500] * 12, {4: "甲术丙术"}), B1)
    # Paragraph 4 is the second of segment 1, so its terms start at 502 + 4 in the core.
    payload = choose_all(payload, 1, [(506, sr.OFFICIAL_PAIR, TERMS["甲术"][0]["candidate_id"]),
                                      (508, sr.OFFICIAL_PAIR, TERMS["丙术"][0]["candidate_id"])])
    payload, basis, _ = check(payload, 1, basis, B1)
    payload = sr.with_parts(payload, sr.set_finished(sr.set_finished(sr.parts_of(payload), 0, True), 1, True))
    old = sr.parts_of(payload)
    before = payload["source"]
    end = old.segments[0]["source_end"]
    typed = _edited(payload, "source", [(end, end, "加")])
    assert sr.term_plan(typed, pairs_of(typed), basis).order[0] == 0
    at = old.segments[1]["source_start"] + 507   # inside the chosen 甲术
    edited = _edited(payload, "source", [(at, at + 1, "")])
    parts = sr.parts_of(edited)
    assert statuses(edited) == ["done", "pending", "done", "done"] and parts.segments[0] is old.segments[0]
    assert parts.segments[2]["source_start"] == old.segments[2]["source_start"] - 1
    assert parts.segments[2]["result"] is old.segments[2]["result"]
    gamma = old.segments[1]["choices"][1]
    assert parts.segments[1]["choices"] == [
        {**gamma, "source_span": {"start": 507, "end": 509, "text": "丙术"}, "confirmed": False}]
    (a, b), _ = _cores(old.segments[1])
    assert parts.history == [{"source_hash": sr.content_hash(before[a:b]), "source_span": {"start": 506, "end": 508,
                              "text": "甲术"}, "choice": "official_pair", "candidate": TERMS["甲术"][0], "offered": []}]
    assert parts.progress["completed"] == [0]
    normalized = sr.rebuild(edited, pairs_of(edited), basis)
    assert statuses(sr.with_parts(edited, normalized)) == ["done", "pending", "done", "done"]
    assert normalized.segments[1]["choices"] == parts.segments[1]["choices"]
    assert normalized.segments[2] is parts.segments[2]
    assert sr.rebuild(sr.with_parts(edited, normalized), pairs_of(edited), basis) == normalized
    # The re-check realigns the kept choice against its findings and confirms it in a second request.
    checked, _, applied = check(sr.with_parts(edited, normalized), 1, basis, B1)
    assert applied.outcome == "stored" and statuses(checked)[1] == "done"
    assert [c["confirmed"] for c in sr.parts_of(checked).segments[1]["choices"]] == [True]
    # Typing the scalar back makes the core read as before, so the history entry can come back.
    retyped = _edited(edited, "source", [(at, at, before[at])])
    retyped = sr.with_parts(retyped, sr.rebuild(retyped, pairs_of(retyped), basis))
    assert sr.restorable(retyped) == [(0, 1)]
    restored = sr.restore(retyped, 0, 1)
    assert restored.history == [] and [(c["source_span"]["start"], c["confirmed"])
                                       for c in restored.segments[1]["choices"]] == [(508, False), (506, False)]


def test_normalize_maps_records_across_a_boundary_shift_and_is_idempotent() -> None:
    # Segments: paragraphs 0-2, paragraph 3 alone (1,700 scalars), paragraphs 4-6.
    payload, basis = review_all(manuscript_of([500, 500, 500, 1700, 500, 500, 500], {2: "甲术", 3: "丙术"}), B1)
    payload = choose_all(payload, 0, [(1008, sr.OFFICIAL_PAIR, TERMS["甲术"][0]["candidate_id"])])
    payload = choose_all(payload, 1, [(4, sr.OFFICIAL_PAIR, TERMS["丙术"][0]["candidate_id"])])
    for index in (0, 1):
        payload, basis, _ = check(payload, index, basis, B1)
    payload = sr.with_parts(payload, sr.set_finished(sr.set_finished(sr.parts_of(payload), 0, True), 1, True))
    # 400 scalars into paragraph 0 push paragraph 2 into a segment of its own.
    parts = sr.parts_of(payload)
    edited = _edited(payload, "source", [(100, 100, "增" * 400)])
    pairs = pairs_of(edited)
    assert len(pairs) == 4
    normalized = sr.rebuild(edited, pairs, basis)
    after = sr.with_parts(edited, normalized)
    assert statuses(after) == ["pending", "pending", "done", "done"]
    for i in (1, 2):
        row = parts.segments[i]
        assert normalized.segments[i+1] == {**row, "index": i+1, "source_start": row["source_start"]+400,
                                            "source_end": row["source_end"]+400}
    alpha = {**parts.segments[0]["choices"][0], "confirmed": False}
    assert normalized.segments[1]["choices"] == [{**alpha, "source_span": {"start": 4, "end": 6, "text": "甲术"}}]
    assert normalized.segments[0]["choices"] == [] and normalized.history == []
    assert normalized.progress == {"current": None, "completed": [2]}
    assert sr.rebuild(after, pairs, basis) == normalized


def _duplicate_pairs() -> tuple[dict, dict]:
    """Two paragraphs that read the same on both sides, each with its own choice.

    Equal hashes on every record mean nothing in the file can tell the records
    apart by content: only where their spans sit can.
    """
    paragraph = "甲术" + "文" * 1196
    target = "Alpha " + "x" * 394
    payload = {"source": "\n\n".join([paragraph] * 2), "target": "\n\n".join([target] * 2),
               "direction": "en", "alignments": None, "choices": [], "history": []}
    payload, basis = review_all(payload, B1)
    payload = choose_all(payload, 0, [(0, sr.OFFICIAL_PAIR, TERMS["甲术"][0]["candidate_id"])])
    payload = choose_all(payload, 1, [(0, sr.NOT_A_TERM, None)])
    for index in (0, 1):
        payload, basis, _ = check(payload, index, basis, B1)
    assert statuses(payload) == ["done", "done"]
    records = sr.parts_of(payload).segments
    assert (records[0]["source_hash"], records[0]["target_hash"]) == (records[1]["source_hash"],
                                                                     records[1]["target_hash"])
    assert [[c["choice"] for c in r["choices"]] for r in records] == [[sr.OFFICIAL_PAIR], [sr.NOT_A_TERM]]
    return payload, basis


def _shifted(payload: dict) -> dict:
    """Apply the actual input transaction. The second source occurrence
    moves with the insertion even though it cannot be identified by text."""
    return _edited(payload, "source", [(1190, 1190, "新增")])


def test_reopen_does_not_move_a_changed_paragraphs_approval_to_an_appended_copy(contract_source) -> None:
    cases = json.loads((contract_source("web") / "contracts/workbench-state"
                        / "duplicate-attribution.json").read_text(encoding="utf-8"))
    value = next(c["workfile"] for c in cases["cases"] if c["id"] == "insert-duplicate-before")
    for side in ("source", "target"):
        heading, first, second = value[side].split("\n\n")
        value[side] = "\n\n".join([heading, first[:-1] + "Z", second, first])
    payload = manuscript.parse_workfile(json.dumps(value))
    parts = sr.rebuild(payload, pairs_of(payload), cases["basis"])
    assert [[(c["choice"], c["confirmed"]) for c in r["choices"]] for r in parts.segments] == [
        [], [(sr.OFFICIAL_PAIR, False)], [(sr.NOT_A_TERM, True)], []]
    assert parts.progress["completed"] == [0, 2]
    saved = manuscript.serialize_workfile(sr.with_parts(payload, parts))
    restored = manuscript.parse_workfile(saved)
    assert sr.rebuild(restored, pairs_of(restored), cases["basis"]) == parts


def test_identical_paragraphs_keep_their_own_choices_when_the_pairing_shifts() -> None:
    payload, basis = _duplicate_pairs()
    parts = sr.parts_of(payload)
    edited = _shifted(payload)
    normalized = sr.rebuild(edited, pairs_of(edited), basis, reopening=False)
    first, second = normalized.segments
    # The paragraph whose text changed is the one that loses its result, and it
    # keeps its own choice, unconfirmed, where it now sits.
    assert (first["status"], first["result"]) == ("pending", None)
    assert [(c["choice"], c["confirmed"]) for c in first["choices"]] == [(sr.OFFICIAL_PAIR, False)]
    # The untouched paragraph takes back exactly its own record: same result,
    # same confirmed choice. Taking the other one - the record that comes first
    # in the file - would show "not_a_term" here and "official_pair" there.
    assert second["status"] == "done" and second["result"] == parts.segments[1]["result"]
    assert second["choices"] == parts.segments[1]["choices"]
    assert [(c["choice"], c["confirmed"]) for c in second["choices"]] == [(sr.NOT_A_TERM, True)]
    assert normalized.history == []
    assert sr.rebuild(sr.with_parts(edited, normalized), pairs_of(edited), basis) == normalized


def test_a_new_direction_on_identical_paragraphs_keeps_each_choice_on_its_own_text() -> None:
    payload, basis = _duplicate_pairs()
    edited = {**_shifted(payload), "direction": "zh"}
    normalized = sr.rebuild(edited, pairs_of(edited), basis, reopening=False)
    # A new direction ends every result; it does not move a choice to the other
    # paragraph that happens to read the same.
    assert [r["status"] for r in normalized.segments] == ["pending", "pending"]
    assert [[(c["choice"], c["confirmed"]) for c in r["choices"]] for r in normalized.segments] == [
        [(sr.OFFICIAL_PAIR, False)], [(sr.NOT_A_TERM, False)]]
    assert normalized.history == []


def _short_after_edit() -> tuple[dict, sr.Parts]:
    """A two-segment manuscript with a choice in each, then cut below 2,000 scalars per side."""
    payload, basis = review_all(manuscript_of([700, 700, 700], {0: "甲术", 2: "丙术"}), B1)
    payload = choose_all(payload, 0, [(4, sr.OFFICIAL_PAIR, TERMS["甲术"][0]["candidate_id"])])
    payload = choose_all(payload, 1, [(4, sr.OFFICIAL_PAIR, TERMS["丙术"][0]["candidate_id"])])
    before = payload["source"]
    edited = {**payload, "source": before[:1000] + before[1200:]}
    parts = sr.rebuild(edited, pairs_of(edited), basis, reopening=False, batches={"source": [(1000, 1200, 0)]})
    return sr.with_parts(edited, parts), parts


def test_leaving_long_mode_moves_every_choice_to_history() -> None:
    edited, parts = _short_after_edit()
    # The document supplies no review windows on returning to a single request.
    normalized = sr.rebuild(edited, [])
    hashes = [sr.content_hash(edited["source"][r["source_start"]:r["source_end"]]) for r in parts.segments]
    assert normalized.segments == [] and normalized.progress == {"current": None, "completed": []}
    assert [(e["source_hash"], e["source_span"]["text"]) for e in normalized.history] == [
        (hashes[0], "甲术"), (hashes[1], "丙术")]
    saved = sr.with_parts(edited, normalized)
    assert json.loads(manuscript.serialize_workfile(saved))["format"] == manuscript.WORKFILE_FORMAT_V8
    assert sr.with_parts(saved, sr.Parts([], [], {"current": None, "completed": []}))["segments"] == []


def test_more_than_512_history_entries_fail_with_the_code() -> None:
    edited, _ = _short_after_edit()
    entry = {"source_hash": "0" * 64, "source_span": {"start": 0, "end": 2, "text": "甲术"}, "choice": "not_a_term",
             "candidate": None, "offered": []}
    full = {**edited, "segment_choice_history": [entry] * 511}
    with pytest.raises(manuscript.WorkfileError) as error:
        sr.rebuild(full, [])
    assert error.value.code == "workfile_too_many_entries"
    assert len(sr.rebuild(full, [], check_limits=False).history) == 513


# ---- saved results: a reopened manuscript before its live basis check ----
# P2 #2: a saved result was computed under a basis this session has not checked
# against the live server. It is listed as usual, but it is never settled: its
# places count as pending work and its group is never 已核 (``confirmed``).

def _reviewed_term(surface: str = "椿", en: str = "Camellya", *,
                   verdict: str = "verified_constraint", reason: str | None = None) -> tuple[dict, dict]:
    """A long manuscript holding exactly one ``surface`` term, reviewed under B1 by a
    stand-in Core that reports ``verdict`` for it."""
    payload = {
        "source": f"庭院深处，{surface}静静注视着枝头。" + "今汐在城楼远望。" * 300,
        "target": f"Deep in the courtyard, {en} quietly watched the branch. " + "Jinhsi looked afar. " * 300,
        "direction": "en", "alignments": None, "choices": [], "history": [],
    }
    terms = {surface: [_candidate(surface, en)]}
    return review_all(payload, B1, terms=terms, verdict=verdict, reason=reason)


def _term_groups(payload: dict, basis: dict | None) -> list[dict]:
    return sr.term_review(sr.Document.open(payload["source"], payload["target"]), payload,
                          pairs_of(payload), basis=basis).groups


def test_a_saved_result_is_pending_until_the_live_basis_is_checked() -> None:
    """P2 #2: 椿 -> Camellya reads the same in all three states — but only the checked
    basis may call it settled. Saved: 待处理 with one pending place, never 已核."""
    payload, basis = _reviewed_term()
    assert basis == B1 and statuses(payload) == ["done"] * len(pairs_of(payload))

    (current,) = _term_groups(payload, B1)
    assert (current["status"], current["pending_count"]) == ("confirmed", 0)
    assert current["saved_count"] == 0
    assert sr.group_matches_filter(current, "confirmed") and not sr.group_matches_filter(current, "pending")
    assert [(o["freshness"], o["attention"]) for o in current["occurrences"]] == [("current", "ok")]

    (saved,) = _term_groups(payload, None)
    assert (saved["status"], saved["pending_count"]) == ("pending", 1)
    assert sr.group_matches_filter(saved, "pending") and not sr.group_matches_filter(saved, "confirmed")
    assert [(o["freshness"], o["attention"]) for o in saved["occurrences"]] == [("saved", "pending")]
    assert saved["saved_count"] == 1
    assert saved["confirmed_count"] == 0
    # Still displayed: the group, its count, its distribution and the place itself.
    assert (saved["surface"], saved["count"], [o["segment_number"] for o in saved["occurrences"]]) == ("椿", 1, [1])
    assert saved["distribution_text"] == current["distribution_text"] == "Camellya ×1"
    assert [(o["surface"], o["actual_translation"]) for o in saved["occurrences"]] == [("椿", "Camellya")]

    (stale,) = _term_groups(payload, B2)
    assert (stale["status"], stale["pending_count"]) == ("pending", 1)
    assert stale["saved_count"] == 0
    assert sr.group_matches_filter(stale, "pending") and not sr.group_matches_filter(stale, "confirmed")
    assert [(o["freshness"], o["attention"]) for o in stale["occurrences"]] == [("stale", "pending")]


def test_a_saved_group_is_never_confirmed_even_with_a_confirmed_choice() -> None:
    """A choice confirmed under a saved result does not settle the place: the choice
    is recorded, but the basis it was confirmed against is not the live one."""
    payload, basis = _reviewed_term()
    terms = {"椿": [_candidate("椿", "Camellya")]}
    start = sr.parts_of(payload).segments[0]["result"]["findings"][0]["source"][0]
    payload = sr.with_parts(payload, sr.choose(payload, 0, start, start + 1, sr.NOT_A_TERM, None))
    payload, basis, applied = check(payload, 0, basis, B1, terms=terms, verdict="verified_constraint")
    assert applied.outcome == "stored" and statuses(payload)[0] == "done"
    assert [(c["choice"], c["confirmed"]) for c in sr.parts_of(payload).segments[0]["choices"]] == [
        (sr.NOT_A_TERM, True)]

    (current,) = _term_groups(payload, B1)
    assert (current["status"], current["pending_count"]) == ("confirmed", 0)
    assert [o["attention"] for o in current["occurrences"]] == ["settled"]

    (saved,) = _term_groups(payload, None)
    # The saved place keeps its confirmed choice and still waits for the check.
    assert saved["occurrences"][0]["choice"]["confirmed"] is True
    assert (saved["status"], saved["pending_count"]) == ("pending", 1)
    assert saved["saved_count"] == 1
    assert [o["attention"] for o in saved["occurrences"]] == ["pending"]
    assert sr.group_matches_filter(saved, "pending") and not sr.group_matches_filter(saved, "confirmed")


def test_a_saved_conflict_is_still_a_decision_to_make() -> None:
    """A recorded conflict is not a settled place either, but it is not work for the
    basis check alone: the group stays 不一致 so the decision is not hidden."""
    payload, _ = _reviewed_term(verdict="confirmed_conflict")
    (current,) = _term_groups(payload, B1)
    assert current["status"] == "inconsistent" and current["pending_count"] == 1
    (saved,) = _term_groups(payload, None)
    assert [o["attention"] for o in saved["occurrences"]] == ["conflict"]
    assert saved["status"] == "inconsistent"
    assert saved["saved_count"] == 1
    assert sr.group_matches_filter(saved, "pending") and not sr.group_matches_filter(saved, "confirmed")


def test_a_saved_place_the_live_check_never_evaluated_still_waits_for_the_check() -> None:
    """A saved result whose place was not evaluated (普通词义) is not 未评估 work either:
    nothing in a saved result is verified, so the check comes first."""
    payload, _ = _reviewed_term(verdict="not_evaluated", reason="ordinary_word")
    (current,) = _term_groups(payload, B1)
    assert (current["status"], current["not_evaluated_count"]) == ("not_evaluated", 1)
    assert sr.group_matches_filter(current, "not_evaluated")
    (saved,) = _term_groups(payload, None)
    assert (saved["status"], saved["pending_count"]) == ("pending", 1)
    assert saved["saved_count"] == 1
    assert saved["not_evaluated_count"] == 0 and saved["occurrences"][0]["verdict"] == "not_evaluated"
    assert saved["occurrences"][0]["verdict_label"] == "未评估（普通词义）"
    assert sr.group_matches_filter(saved, "pending") and not sr.group_matches_filter(saved, "confirmed")


def test_showing_a_saved_result_changes_nothing_in_the_file() -> None:
    """The saved state is runtime only: grouping reads the records and leaves the v3
    payload as it was, so reopening a manuscript never clears or rewrites a report."""
    payload, _ = _reviewed_term()
    before = manuscript.serialize_workfile(payload)
    payload["translation_state"] = json.loads(before)["translation_state"]
    for basis in (None, B1, B2):
        groups = _term_groups(payload, basis)
        assert [g["count"] for g in groups] == [len(g["occurrences"]) for g in groups] == [1]
    assert manuscript.serialize_workfile(payload) == before
    assert json.loads(before)["format"] == manuscript.WORKFILE_FORMAT_V8
    assert statuses(payload) == ["done"] * len(pairs_of(payload))
    assert sr.parts_of(payload).segments[0]["result"] is not None


def test_shared_duplicate_attribution_cases_match_web_contract(contract_source) -> None:
    """Every duplicate-attribution contract case matches Web and round-trips idempotently."""
    suite = json.loads((contract_source("web") / "contracts" / "workbench-state"
                        / "duplicate-attribution.json").read_text(encoding="utf-8"))
    assert suite["schema"] == "wuwaterm-duplicate-attribution-cases-v1"
    basis = suite["basis"]
    for case in suite["cases"]:
        case_id = case["id"]
        payload = manuscript.parse_workfile(json.dumps(case["workfile"]))
        batches = {}
        for edit in case["edits"]:
            if "side" in edit:
                side = edit["side"]
                before = payload[side]
                start, old_end, inserted = edit["start"], edit["old_end"], edit["insert"]
                batches[side] = [(start, old_end, len(inserted))]
                payload[side] = before[:start] + inserted + before[old_end:]
            else:
                payload.update(edit)
        normalized = sr.rebuild(payload, pairs_of(payload), basis, reopening=not batches, batches=batches)
        saved = manuscript.serialize_workfile(sr.with_parts(payload, normalized))
        written = json.loads(saved)
        expected = case["expected"]
        assert [r["status"] for r in written["segments"]] == expected["statuses"], case_id
        assert [[[c["choice"], c["confirmed"]] for c in r["choices"]] for r in written["segments"]] == expected[
            "choices"], case_id
        assert written["progress"]["completed"] == expected["completed"], case_id
        assert [[h["choice"], h["source_span"]["text"]] for h in written["segment_choice_history"]] == expected[
            "history_choices"], case_id
        reopened = manuscript.parse_workfile(saved)
        again = sr.rebuild(reopened, pair_segments(
            reopened["source"], reopened["target"], alignments=reopened["alignments"]), basis)
        assert manuscript.serialize_workfile(sr.with_parts(reopened, again)) == saved, case_id


def test_shared_operation_traces_match_web_contract(contract_source) -> None:
    """Every multi-step operation trace in Web's suite settles identically with expected checkpoints."""
    suite = json.loads((contract_source("web") / "contracts" / "workbench-state"
                        / "operation-traces.json").read_text(encoding="utf-8"))
    assert suite["schema"] == "wuwaterm-operation-traces-v1"
    assert len(suite["traces"]) == 3
    bases = suite["bases"]
    candidates = suite["candidates"]

    def build_report(step: dict, rec: dict, payload_now: dict) -> dict:
        s_core = payload_now["source"][rec["source_start"]:rec["source_end"]]
        t_core = payload_now["target"][rec["target_start"]:rec["target_end"]]
        findings = []
        for f in step["findings"]:
            s_start = s_core.index(f["find"])
            t_start = t_core.index(f["target_find"]) if f.get("target_find") else None
            findings.append({
                "verdict": f["verdict"],
                "source": [s_start, s_start + len(f["find"])],
                "target": None if t_start is None else [t_start, t_start + len(f["target_find"])],
                "candidates": [candidates[cid] for cid in f["candidates"]],
                "candidates_truncated": bool(f.get("candidates_truncated", False)),
            })
        evaluated = sum(1 for item in findings if item["verdict"] != "not_evaluated")
        expanded = sr.expand_result(
            {**rec, "basis": bases[step["basis"]],
             "result": {"truncated": False, "evaluated": evaluated,
                        "not_evaluated": len(findings) - evaluated, "findings": findings}},
            payload_now["source"], payload_now["target"],
        )
        return {**expanded, "request_id": "trace-windows"}

    def normalize_payload(payload_now: dict, basis_now: dict | None) -> dict:
        pairs = pair_segments(payload_now["source"], payload_now["target"], alignments=payload_now["alignments"])
        return sr.with_parts(payload_now, sr.rebuild(payload_now, pairs, basis_now))

    def delete_paragraph_splice(text: str, index: int) -> tuple[str, int, int]:
        blocks = text.split("\n\n")
        lengths = [len(block) for block in blocks]
        start = sum(lengths[i] + 2 for i in range(index))
        if len(blocks) == 1:
            start, old_end = 0, len(text)
        elif index < len(blocks) - 1:
            old_end = start + lengths[index] + 2
        else:
            start -= 2
            old_end = len(text)
        del blocks[index]
        return "\n\n".join(blocks), start, old_end

    def minimal_splice(before: str, after: str) -> tuple[int, int, int]:
        pref = 0
        limit = min(len(before), len(after))
        while pref < limit and before[pref] == after[pref]:
            pref += 1
        suff = 0
        while suff < limit - pref and before[len(before) - 1 - suff] == after[len(after) - 1 - suff]:
            suff += 1
        return pref, len(before) - suff, len(after) - suff - pref

    for trace in suite["traces"]:
        trace_id = trace["id"]
        initial = trace["initial"]
        payload = {
            "source": "\n\n".join(p["source_prefix"] + p["source_fill_char"] * p["source_fill_count"]
                                  for p in initial["paragraphs"]),
            "target": "\n\n".join(p["target"] for p in initial["paragraphs"]),
            "direction": initial["direction"],
            "alignments": initial["alignments"],
            "choices": [], "history": [],
            "semantic_decisions": [], "semantic_texts": [], "semantic_history": [],
        }
        payload = normalize_payload(payload, None)
        basis = None
        captured: dict[str, tuple[object, dict]] = {}

        for step_idx, step in enumerate(trace["steps"]):
            op = step["op"]
            if op == "check":
                for _ in range(2):
                    req = sr.plan_request(payload, step["segment"], basis)
                    rec = sr.parts_of(payload).segments[step["segment"]]
                    applied = sr.apply_response(payload, req, build_report(step, rec, payload), basis)
                    assert applied.outcome == "stored", (trace_id, step_idx)
                    payload, basis = sr.with_parts(payload, applied.parts), applied.basis
                    if not applied.again:
                        break
                else:
                    raise AssertionError(f"{trace_id} step {step_idx}: check did not settle")
            elif op == "capture_request":
                req = sr.plan_request(payload, step["segment"], basis)
                rec = sr.parts_of(payload).segments[step["segment"]]
                captured[step["ref"]] = (req, build_report(step, rec, payload))
            elif op == "deliver_captured":
                req, rep = captured[step["ref"]]
                applied = sr.apply_response(payload, req, rep, basis)
                if step.get("expect_rejected"):
                    assert applied.outcome == "discarded", (trace_id, step_idx)
                else:
                    assert applied.outcome == "stored", (trace_id, step_idx)
                    payload, basis = sr.with_parts(payload, applied.parts), applied.basis
            elif op == "choose":
                rec = sr.parts_of(payload).segments[step["segment"]]
                s_core = payload["source"][rec["source_start"]:rec["source_end"]]
                start = s_core.index(step["find"])
                cand_id = candidates[step["candidate"]]["candidate_id"] if step["choice"] == "official_pair" else None
                payload = sr.with_parts(payload, sr.choose(
                    payload, step["segment"], start, start + len(step["find"]), step["choice"], cand_id,
                ))
            elif op == "delete_paragraph":
                s_before, t_before = payload["source"], payload["target"]
                s_after, s_start, s_end = delete_paragraph_splice(s_before, step["paragraph"])
                t_after, t_start, t_end = delete_paragraph_splice(t_before, step["paragraph"])
                payload = {**payload, "source": s_after, "target": t_after}
                parts = sr.rebuild(payload, pairs_of(payload), basis, reopening=False,
                                   batches={"source": [(s_start, s_end, 0)], "target": [(t_start, t_end, 0)]})
                payload = sr.with_parts(payload, parts)
            elif op == "replace_text":
                side = step["side"]
                before = payload[side]
                after = before.replace(step["find"], step["replace"], 1)
                start, old_end, new_len = minimal_splice(before, after)
                payload = _edited(payload, side, [(start, old_end, after[start:start + new_len])])
            elif op == "set_direction":
                payload = normalize_payload({**payload, "direction": step["direction"]}, basis)
            elif op == "set_progress":
                parts = sr.parts_of(payload)
                if "current" in step:
                    parts = sr.set_current(parts, step["current"])
                if "finished" in step:
                    for i in range(len(parts.segments)):
                        parts = sr.set_finished(parts, i, i in step["finished"])
                payload = sr.with_parts(payload, parts)
            elif op == "save_and_reopen":
                raw = manuscript.serialize_workfile(payload)
                payload = manuscript.parse_workfile(raw)
                basis = None
            elif op == "restore_history":
                payload = sr.with_parts(payload, sr.restore(payload, step["position"], step["segment"]))
            elif op == "assert":
                parts = sr.parts_of(payload)
                pairs = pair_segments(payload["source"], payload["target"], alignments=payload["alignments"])
                states = [sr.record_view(r, payload, basis).state for r in parts.segments]
                choices = [[[c["choice"], c["source_span"]["start"], c["confirmed"]] for c in r["choices"]]
                           for r in parts.segments]
                plan = sr.term_plan(payload, pairs, basis)
                restorable_map: list[int | None] = [None] * len(parts.history)
                for pos, seg_idx in sr.restorable(payload):
                    if restorable_map[pos] is None:
                        restorable_map[pos] = seg_idx
                if "states" in step:
                    assert states == step["states"], (trace_id, step_idx)
                if "choices" in step:
                    assert choices == step["choices"], (trace_id, step_idx)
                if "history_count" in step:
                    assert len(parts.history) == step["history_count"], (trace_id, step_idx)
                if "progress" in step:
                    assert parts.progress == step["progress"], (trace_id, step_idx)
                if "probe" in step:
                    assert plan.probe == step["probe"], (trace_id, step_idx)
                if "restorable" in step:
                    assert restorable_map == step["restorable"], (trace_id, step_idx)
                if "recheck_plan" in step:
                    for seg_k, expected_kind in step["recheck_plan"].items():
                        idx_k = int(seg_k)
                        rec_k = parts.segments[idx_k]
                        if rec_k["status"] == "pending":
                            prior = rec_k.get(sr.PRIOR)
                            s_core_k = payload["source"][rec_k["source_start"]:rec_k["source_end"]]
                            has_prior = (
                                prior is not None and basis is not None
                                and prior.source_hash == sr.content_hash(s_core_k)
                                and prior.direction == payload["direction"]
                                and sr.same_basis(prior.basis, basis)
                            )
                            got_kind = "with_resolutions" if has_prior else "without_resolutions"
                        else:
                            req_plan = sr.plan_request(payload, idx_k, basis)
                            got_kind = "without_resolutions" if req_plan.realign else "with_resolutions"
                        assert got_kind == expected_kind, (trace_id, step_idx, seg_k)
                serialized = manuscript.serialize_workfile(payload)
                assert manuscript.serialize_workfile(manuscript.parse_workfile(serialized)) == serialized, (trace_id, step_idx)
            else:
                raise AssertionError(f"Unknown trace step op {op}")


def test_parts_for_file_keeps_at_most_512_stateful_records_and_roundtrips() -> None:
    """v3 SPEC Writing/Records (>512 segments): write only stateful records up to
    512 in priority order (current > choices > finished > other results), move
    omitted choices to history, and remap progress back identically on reopen."""
    src = "\n\n".join(f"示例地{i}" + "甲" * 1000 for i in range(520))
    tgt = "\n\n".join(f"Sample Place {i}" + "a" * 1000 for i in range(520))
    base = {**manuscript.empty_workfile(), "source": src, "target": tgt, "direction": "en"}
    pairs = pairs_of(base)
    assert len(pairs) == 520

    parts = sr.rebuild(base, pairs, check_limits=False)
    empty_file, left_out = sr.parts_for_file(parts)
    assert empty_file.segments == [] and not left_out

    # One checked + chosen + finished record at 517, current cursor at 3.
    at = 517
    p_at = pairs[at]
    s_core = src[p_at.source.core_start:p_at.source.core_end]
    cand = _candidate("示例地", "Sample Place")
    checked = {
        **parts.segments[at],
        "status": "done", "direction": "en",
        "alignment_input": "automatic",
        "basis": B1,
        "result": {"truncated": False, "evaluated": 1, "not_evaluated": 0, "findings": [{
            "verdict": "verified_constraint", "source": [0, 3], "target": [0, 12],
            "candidates": [cand], "candidates_truncated": False,
        }]},
        "choices": [{
            "source_span": {"start": 0, "end": 3, "text": s_core[:3]},
            "choice": "official_pair", "candidate": cand, "offered": [], "confirmed": True,
        }],
    }
    segs = list(parts.segments)
    segs[at] = checked
    marked = sr.Parts(segs, [], {"current": 3, "completed": [at]})
    sparse, left_out = sr.parts_for_file(marked)
    assert not left_out
    assert [(r["index"], r["status"], len(r["choices"])) for r in sparse.segments] == [(0, "pending", 0), (1, "done", 1)]
    assert sparse.progress == {"current": 0, "completed": [1]}
    raw = manuscript.serialize_workfile(sr.with_parts(base, sparse))
    saved = manuscript.parse_workfile(raw)
    reopened = sr.rebuild(saved, pairs, check_limits=False)
    assert reopened.progress == {"current": 3, "completed": [at]}
    assert reopened.segments[at]["status"] == "done" and len(reopened.segments[at]["choices"]) == 1
    assert manuscript.serialize_workfile(sr.with_parts(saved, sr.parts_for_file(reopened)[0])) == raw

    # Over 512 checked results: current (519) > choices (518) > finished (517) > others.
    all_done = [
        {**r, "status": "done", "direction": "en",
         "alignment_input": "automatic",
         "basis": B1, "result": {"truncated": False, "evaluated": 0, "not_evaluated": 0, "findings": []}}
        for r in parts.segments
    ]
    all_done[518] = {**all_done[518], "choices": [{
        "source_span": {"start": 0, "end": 3, "text": "示例地"},
        "choice": "not_a_term", "candidate": None, "offered": [], "confirmed": False,
    }]}
    over, left_out = sr.parts_for_file(sr.Parts(all_done, [], {"current": 519, "completed": [517]}))
    assert left_out and len(over.segments) == 512
    assert over.progress == {"current": 511, "completed": [509]}
    assert over.segments[510]["choices"] == all_done[518]["choices"]
    # When >512 records carry choices, dropped records' choices move to history.
    all_chosen = [{**r, "choices": all_done[518]["choices"]} for r in all_done]
    store = DocumentEditStore(sessions.Session(), editor_state_provider=dict, on_direction_changed=lambda: False)
    store.open_document(base)
    store.current_pairs()
    store.put_parts(sr.Parts(all_chosen, [], {"current": 519, "completed": []}))
    store.edit_text("target", "X" + tgt, edit=(0, 0, 1))
    assert not store.ownership.step["review"]["window_structural_change"]
    trimmed, left_out = sr.parts_for_file(sr.parts_of(store.payload))
    assert left_out and len(trimmed.segments) == 512 and trimmed.progress["current"] == 511
    assert [e["source_hash"] for e in trimmed.history] == [r["source_hash"] for r in all_chosen[511:519]]


def test_duplicate_choices_are_detected_in_shifted_records():
    payload, _ = _duplicate_pairs()
    payload["segments"][1]["choices"].insert(0, payload["segments"][0]["choices"][0])
    store = DocumentEditStore(sessions.Session(), editor_state_provider=dict, on_direction_changed=lambda: False)
    store.open_document(payload)
    store.edit_text("target", "X" + payload["target"], edit=(0, 0, 1))
    cleaned, dropped = manuscript.sanitize_duplicate_choices(store.payload)
    assert dropped == 1
    assert cleaned["segments"][1]["choices"] == payload["segments"][1]["choices"][1:]
    assert len(store.payload["segments"][1]["choices"]) == 2


def test_choice_in_unread_window_moves_once_after_an_edit_in_an_earlier_window():
    payload, basis = _duplicate_pairs()
    store = DocumentEditStore(sessions.Session(), editor_state_provider=dict, on_direction_changed=lambda: False)
    store.open_document(payload)
    source = store.payload["source"]
    store.edit_text("source", "加" + source, edit=(0, 0, 1))
    at = source.rindex("甲术") + 1
    text = store.payload["source"]
    store.edit_text("source", text[:at] + "新" + text[at:], edit=(at, at, 1))
    row = store.records(basis)[1]
    assert row["source_start"] == at
    assert row["choices"][0]["source_span"] == {"start": 1, "end": 3, "text": "甲术"}
    assert not store.payload["segment_choice_history"]


def test_request_links_scopes_legacy_alignments_for_source_prefix_record() -> None:
    source, target = "甲。\n\n乙。", "A."
    listed = [
        {"source": {"start": 0, "end": 2, "text": "甲。"}, "target": {"start": 0, "end": 2, "text": "A."}},
        {"source": {"start": 4, "end": 6, "text": "乙。"}, "target": {"start": 0, "end": 2, "text": "A."}},
    ]
    payload = {**manuscript.empty_workfile(), "source": source, "target": target, "direction": "en", "alignments": listed}
    prefix_record = {"index": 0, "source_start": 0, "source_end": 2, "target_start": 0, "target_end": len(target)}
    whole_record = {"index": 0, "source_start": 0, "source_end": len(source), "target_start": 0, "target_end": len(target)}
    assert sr.request_links(payload, whole_record) == listed
    scoped = sr.request_links(payload, prefix_record)
    assert scoped != listed and len(scoped) == 0


def test_term_review_english_grouping_changes_with_direction() -> None:
    source, target = "Echoes\nEcho", "声骸\n声骸"
    doc = Document.reopen(source, target).change("confirm_order")
    report = {
        "request_id": "r1", "truncated": False,
        "coverage": {"evaluated": 2, "not_evaluated": 0, "rules": ["term_consistency"]},
        "findings": [
            {"rule": "term_consistency", "verdict": "verified_constraint",
             "source_span": {"start": 0, "end": 6, "text": "Echoes"},
             "target_span": {"start": 0, "end": 2, "text": "声骸"},
             "candidates": [{"candidate_id": "echo", "zh": "声骸", "en": "Echo", "category": "term"}],
             "candidates_truncated": False},
            {"rule": "term_consistency", "verdict": "needs_review",
             "source_span": {"start": 7, "end": 11, "text": "Echo"},
             "target_span": None,
             "candidates": [{"candidate_id": "echo", "zh": "声骸", "en": "Echo", "category": "term"}],
             "candidates_truncated": False},
        ],
    }
    zh_review = sr.term_review(doc, {**manuscript.empty_workfile(), "source": source, "target": target, "direction": "zh"}, document=report)
    en_review = sr.term_review(doc, {**manuscript.empty_workfile(), "source": source, "target": target, "direction": "en"}, document=report)
    assert len(zh_review.groups) == 1 and zh_review.groups[0]["count"] == 2
    assert len(en_review.groups) == 2


@pytest.mark.parametrize("index", [0, 1])
def test_rebuild_relocates_shifted_choice_in_source_coordinates(index: int) -> None:
    raw = manuscript_of([1100, 1100], {index: "甲术"})
    # The second paragraph starts at 1102 in the source but 1402 in the translation.
    raw["target"] = "x" * 1400 + "\n\n" + "y" * 1400
    payload, basis = review_all(raw, B1)
    payload = choose_all(payload, index, [(4, sr.NOT_A_TERM, None)])
    source = payload["source"]
    at = source.index("甲术") - 2
    updated = {**payload, "source": source[:at] + "增" + source[at:]}
    rebuilt = sr.rebuild(updated, pairs_of(updated), basis, reopening=False, batches={"source": [(at, at, 1)]})

    assert rebuilt.history == []
    choice, = rebuilt.segments[index]["choices"]
    assert choice["choice"] == sr.NOT_A_TERM
    assert choice["source_span"] == {"start": 5, "end": 7, "text": "甲术"}
    assert choice["confirmed"] is False


def test_context_snippet_preserves_start_boundary_and_extends_window() -> None:
    text = "漂泊者走在今州城的长街上，前方远处的灯火正缓缓亮起来。" + "甲" * 30
    at_start = sr._context_snippet(text, (0, 3))
    assert at_start.startswith("漂泊者")
    assert not at_start.startswith("…")
    assert at_start.endswith("…")
    assert len(at_start) == sr._CONTEXT_WINDOW + 1

    near_start = sr._context_snippet(text, (2, 5))
    assert near_start.startswith("漂泊者")
    assert not near_start.startswith("…")

    at_end = sr._context_snippet(text, (len(text) - 2, len(text)))
    assert at_end.startswith("…")
    assert not at_end.endswith("…")
    assert len(at_end) == sr._CONTEXT_WINDOW + 1

    # Also verify through term_review when the matched term sits at offset 0.
    doc = Document.reopen(text, "Rover walks along Jinzhou street.")
    report = {
        "request_id": "r-start", "truncated": False,
        "coverage": {"evaluated": 1, "not_evaluated": 0, "rules": ["term_consistency"]},
        "findings": [{
            "rule": "term_consistency", "verdict": "verified_constraint",
            "source_span": {"start": 0, "end": 3, "text": "漂泊者"},
            "target_span": {"start": 0, "end": 5, "text": "Rover"},
            "candidates": [_candidate("漂泊者", "Rover")],
            "candidates_truncated": False,
        }],
    }
    review = sr.term_review(doc, {**manuscript.empty_workfile(), "source": text, "target": doc.target, "direction": "en"},
                            document=report)
    assert review.places[0]["source_context"].startswith("漂泊者")
    assert not review.places[0]["source_context"].startswith("…")


def test_target_miss_excerpt_truncates_only_beyond_limit() -> None:
    def miss_context(target: str) -> str:
        source = "漂泊者"
        doc = Document.reopen(source, target)
        report = {
            "request_id": "r-miss", "truncated": False,
            "coverage": {"evaluated": 1, "not_evaluated": 0, "rules": ["term_consistency"]},
            "findings": [{
                "rule": "term_consistency", "verdict": "confirmed_conflict",
                "source_span": {"start": 0, "end": 3, "text": "漂泊者"},
                "target_span": None,
                "candidates": [_candidate("漂泊者", "Rover")],
                "candidates_truncated": False,
            }],
        }
        review = sr.term_review(doc, {**manuscript.empty_workfile(), "source": source, "target": target, "direction": "en"},
                                document=report)
        return review.places[0]["target_context"]

    exact_limit = "a" * (sr._TARGET_EXCERPT_LIMIT - 1) + "Z"
    assert miss_context(exact_limit) == exact_limit

    over_limit = "Line1\n" + "b" * (sr._TARGET_EXCERPT_LIMIT - 6) + "EXTRA"
    ctx = miss_context(over_limit)
    assert ctx == "Line1 " + "b" * (sr._TARGET_EXCERPT_LIMIT - 6) + "…"
    assert len(ctx) == sr._TARGET_EXCERPT_LIMIT + 1
