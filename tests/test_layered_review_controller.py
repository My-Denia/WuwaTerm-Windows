"""Layered review and review features in the workbench's runs, without a widget.

Pure Python (no PySide6, no HTTP), like ``test_document_controller``, whose
stand-ins it reuses: ``FakeClient`` answers as Core would, ``StubHost`` records
what a run asked the view to do. Covered here: the Layer 1 structure check (it
asks for capabilities only when pressed, honours their absence, and never
reaches the manuscript, the undo history or a written file), the session's
review features on document and segment checks, and the document choices an
ambiguous one-character name takes, sent as resolutions with the next check.
"""
from __future__ import annotations

import asyncio
import copy
import json

import pytest
from test_document_controller import BASIS, CANDIDATE, TERM, FakeClient, StubHost, make, manuscript, settle, until

from wuwaterm_client import document_controller as dc, structure
from wuwaterm_client import segment_records as sr
from wuwaterm_client import strings
from wuwaterm_client.document.state import file_fields
from wuwaterm_client.errors import ERROR_INVALID_REQUEST, ClientError
from wuwaterm_client.segmentation import GAP_SEGMENTATION_VERSION
from wuwaterm_client.manuscript import (
    REVIEW_FEATURE_AMBIGUOUS_MENTION as AMB, WORKFILE_FORMAT_V8, empty_workfile, parse_workfile, serialize_workfile,
)

STRUCTURE = "structure-check-v1"
SHORT_SOURCE = "椿和今汐在城楼上。椿看着远方。"
SHORT_TARGET = "Camellya and Jinhsi stood on the tower. Camellya looked afar."


def short_payload() -> dict:
    payload = empty_workfile()
    payload.update(source=SHORT_SOURCE, target=SHORT_TARGET)
    return payload


def ambiguous_report(call: dict) -> dict:
    """Core's review-v2 answer for a request that asked for ambiguous-mention-v1:
    the second 椿 is an unsettled one-character name until a resolution names it."""
    source, target = call["source"], call["target"]
    at = source.index(TERM, 1)
    resolved = any(r["mention_id"] == f"{at}:{at + 1}:{TERM}" for r in call["resolutions"] or ())
    finding = {"id": f"{at}:{at + 1}:{TERM}", "rule_id": "review.term_pair",
               "verdict": "verified_constraint" if resolved else "not_evaluated",
               "source_span": {"start": at, "end": at + 1, "text": TERM},
               "target_span": None, "candidates": [{**CANDIDATE, "sources": []}], "candidates_truncated": False}
    if not resolved:
        finding["reason"] = "ambiguous_mention"
    return {"request_id": "term", "source_revision": sr.content_hash(source),
            "target_revision": sr.content_hash(target), "rule_version": "review-v2",
            "matcher_revision": BASIS["matcher_revision"], "dictionary": dict(BASIS["dictionary"]),
            "coverage": {"evaluated": 1 if resolved else 0, "not_evaluated": 0 if resolved else 1,
                         "rules": list(sr.COVERAGE_RULES)},
            "findings": [finding], "truncated": False}


# -- Layer 1 -------------------------------------------------------------------

def test_the_structure_check_runs_locally_with_zero_http_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        # Even offline (unconfigured client) or against a server without structure-check-v1,
        # Layer 1 runs locally through _wuwaterm_text_kernel with zero HTTP requests.
        offline_client = FakeClient(capabilities=())
        offline_client.configured = False
        payload = empty_workfile()
        payload.update(source="价格是 100 元。", target="The price is 10 yuan.")
        controller, _, _ = make(offline_client, payload)
        assert not controller.reviews.structure_known_unavailable()
        assert controller.reviews.start_structure_check()
        await settle(controller)
        assert offline_client.capability_calls == 0
        assert controller.reviews.structure.phase == "done"
        views = controller.reviews.structure_views()
        assert [v.flagged for v in views] == [True]
        assert [f["rule_id"] for f in views[0].result["findings"]] == ["number_missing", "number_unexpected"]
        assert views[0].result["layout"] == {
            "source_paragraphs": 1, "target_paragraphs": 1, "source_lines": 1, "target_lines": 1,
        }

        client = FakeClient(capabilities=())
        controller2, client2, _ = make(client, payload)
        assert not controller2.reviews.structure_known_unavailable()
        assert controller2.reviews.start_structure_check()
        await settle(controller2)
        assert client2.capability_calls == 0
        assert controller2.reviews.structure.phase == "done"

    asyncio.run(scenario())


def test_local_native_structure_check_error_transitions_to_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_segments):
        raise RuntimeError("kernel failure")

    monkeypatch.setattr(structure.segmentation._native_kernel, "check_segments_batch", boom)

    async def scenario() -> None:
        client = FakeClient(capabilities=())
        client.configured = False
        controller, _, host = make(client, short_payload())
        assert controller.reviews.start_structure_check()
        await settle(controller)
        assert controller.reviews.structure.phase == "failed"
        assert controller.reviews.structure.error == ("kernel failure", None)
        assert controller.reviews.structure_task is None
        assert host.statuses[-1] == strings.MANUSCRIPT_L1_FAILED.format(reason="kernel failure")

    asyncio.run(scenario())


def test_structure_results_follow_the_text_and_never_reach_the_manuscript() -> None:
    async def scenario() -> None:
        client = FakeClient(capabilities=(STRUCTURE,))
        payload = {**empty_workfile(), **manuscript()}
        payload["target"] = "\n\n".join(f"Paragraph {chr(65 + i)} ".ljust(400, "x") for i in range(3))
        controller, client, host = make(client, payload)

        def file_bytes():
            fields = file_fields(controller.edits.ownership, draft=False)
            return serialize_workfile({**controller.edits.payload, **fields})

        before_bytes = file_bytes()
        before_payload = copy.deepcopy(controller.edits.payload)
        revision = controller.edits.document_revision
        assert controller.reviews.start_structure_check()
        await settle(controller)
        assert controller.reviews.structure.phase == "done"
        assert client.capability_calls == 0
        views = controller.reviews.structure_views()
        assert [v.flagged for v in views] == [True, True, True]
        # Nothing of it is in the manuscript, the undo history or the written bytes.
        assert controller.edits.payload == before_payload
        assert file_bytes() == before_bytes
        assert not controller.edits.can_undo() and controller.edits.document_revision == revision
        # Editing the second paragraph drops its result at once; the others stay.
        source = controller.edits.payload["source"]
        at = source.index("段001") + 4
        controller.edits.edit_text("source", source[:at] + "改" + source[at:], edit=(at, at, 1))
        assert [v.result is not None for v in controller.reviews.structure_views()] == [True, False, True]
        # Undo restores the text, and with it the result that was made for it.
        controller.undo()
        assert [v.result is not None for v in controller.reviews.structure_views()] == [True, True, True]
        assert "render_structure" in host.calls
    asyncio.run(scenario())


def test_a_new_document_drops_the_structure_results() -> None:
    async def scenario() -> None:
        client = FakeClient(capabilities=(STRUCTURE,))
        controller, client, _host = make(client, {**empty_workfile(), **manuscript()})
        controller.reviews.start_structure_check()
        await settle(controller)
        assert controller.reviews.structure.results
        controller.reviews.reset_session()
        assert controller.reviews.structure.results == {} and controller.reviews.structure.phase == "idle"
    asyncio.run(scenario())


# -- review features and ambiguous one-character names ----------------------------

def test_a_document_check_asks_for_the_feature_and_sends_this_sessions_choice() -> None:
    async def scenario() -> None:
        client = FakeClient(capabilities=(AMB,))
        client.term = ambiguous_report
        controller, client, _host = make(client, short_payload())
        edits = controller.edits
        edits.record_alignment(edits.ownership, "align", (0, len(SHORT_SOURCE)), (0, len(SHORT_TARGET)))
        controller.reviews.start_review()
        await settle(controller)
        first = client.review_calls[0]
        assert first["alignments"][0]["source"]["text"] == SHORT_SOURCE
        assert first["features"] == (AMB,) and first["resolutions"] is None
        finding = controller.edits.payload["history"][-1]["report"]["findings"][0]
        assert finding["reason"] == "ambiguous_mention"
        # The file records the feature its results were made with.
        assert json.loads(serialize_workfile(controller.edits.payload))["review_features"] == [AMB]

        outcome = controller.edits.choose_document(finding, CANDIDATE)
        assert outcome.committed
        choice = controller.edits.payload["choices"][0]
        assert choice["choice"] == sr.OFFICIAL_PAIR and choice["candidate"] == CANDIDATE
        assert controller.edits.is_session_choice(choice)
        assert controller.edits.document_choice_at(finding) == choice

        controller.reviews.start_review()
        await settle(controller)
        second = client.review_calls[1]
        report = controller.edits.payload["history"][-2]["report"]
        assert second["resolutions"] == [{"mention_id": finding["id"], "choice": "official_pair",
                                          "candidate_id": CANDIDATE["candidate_id"]}]
        assert second["resolution_context"] == {
            "source_revision": report["source_revision"], "rule_version": "review-v2",
            "dictionary_revision": BASIS["dictionary"]["revision"], "matcher_revision": BASIS["matcher_revision"]}
        latest = controller.edits.payload["history"][-1]
        assert latest["resolutions"] == second["resolutions"]
        assert latest["report"]["findings"][0]["verdict"] == "verified_constraint"
        # Undo and redo keep it this session's own choice.
        controller.undo()
        assert controller.edits.payload["choices"] == []
        controller.redo()
        assert controller.edits.is_session_choice(controller.edits.payload["choices"][0])
        edits.record_alignment(edits.ownership, action="release", source=(0, len(SHORT_SOURCE)))
        assert edits.document_resolutions() == ([], None)
    asyncio.run(scenario())


def test_a_short_manuscript_with_32_choices_still_takes_an_ambiguous_choice() -> None:
    """v4/v5 files and Core's ``resolutions`` hold 128: a short manuscript from
    Web with 32 choices already is not full."""
    from wuwaterm_client import markdown_report as mdr

    async def scenario() -> None:
        client = FakeClient(capabilities=(AMB,))
        client.term = ambiguous_report
        payload = short_payload()
        payload["source"] = SHORT_SOURCE + "字" * 40
        controller, client, _host = make(client, payload)
        controller.reviews.start_review()
        await settle(controller)
        report = controller.edits.payload["history"][-1]["report"]
        source = controller.edits.payload["source"]
        first = source.index("字")
        controller.edits.payload["choices"] = [{
            "source": source, "direction": "en",
            "source_span": {"start": first + i, "end": first + i + 1, "text": "字"},
            "scope": "positional", "choice": "not_a_term", "candidate": None, "basis": mdr.basis_of(report),
        } for i in range(32)]
        finding = report["findings"][0]
        outcome = controller.edits.choose_document(finding, CANDIDATE)
        assert outcome.committed and len(controller.edits.payload["choices"]) == 33
        assert controller.edits.choose_document(finding, None).committed  # replaces it, still 33
        assert len(controller.edits.payload["choices"]) == 33
        written = json.loads(serialize_workfile(controller.edits.payload))
        assert written["format"] == WORKFILE_FORMAT_V8 and len(written["choices"]) == 33
        controller.reviews.start_review()
        await settle(controller)
        assert client.review_calls[-1]["resolutions"] == [{"mention_id": finding["id"], "choice": "not_a_term"}]
    asyncio.run(scenario())


def test_a_refused_resolution_is_checked_once_more_without_it() -> None:
    async def scenario() -> None:
        client = FakeClient(capabilities=(AMB,))
        client.term = ambiguous_report
        controller, client, _host = make(client, short_payload())
        controller.reviews.start_review()
        await settle(controller)
        finding = controller.edits.payload["history"][-1]["report"]["findings"][0]
        controller.edits.choose_document(finding, None)
        assert controller.edits.payload["choices"][0]["choice"] == sr.NOT_A_TERM
        client.fail["review_pair"] = [ClientError(ERROR_INVALID_REQUEST, status_code=400)]
        controller.reviews.start_review()
        await settle(controller)
        sent = [call["resolutions"] for call in client.review_calls]
        assert sent == [None, [{"mention_id": finding["id"], "choice": "not_a_term"}], None]
        assert controller.reviews.review_state == "current"
        assert controller.edits.payload["history"][-1]["resolutions"] == []
        # The choice stays and waits for a report that names its place.
        assert controller.edits.payload["choices"]
    asyncio.run(scenario())


def test_the_report_tells_this_sessions_choice_from_a_files() -> None:
    """``markdown_report.reconcile_choices``: a choice made in this session goes
    out with the next check; one read from a file stays on file."""
    from wuwaterm_client import markdown_report as mdr

    async def scenario() -> None:
        client = FakeClient(capabilities=(AMB,))
        client.term = ambiguous_report
        controller, client, _host = make(client, short_payload())
        controller.reviews.start_review()
        await settle(controller)
        finding = controller.edits.payload["history"][-1]["report"]["findings"][0]
        controller.edits.choose_document(finding, CANDIDATE)
        latest = {**controller.edits.payload["history"][-1], "trusted": True}
        choices = controller.edits.payload["choices"]
        mine = mdr.reconcile_choices(choices, controller.edits.payload, latest, own=controller.edits.is_session_choice)
        assert [(r["status"], r["code"]) for r in mine] == [("applicable", "position_basis_match")]
        as_file = mdr.reconcile_choices(choices, controller.edits.payload, latest)
        assert [(r["status"], r["code"]) for r in as_file] == [("pending", "desktop_not_submitted")]
    asyncio.run(scenario())


def test_a_choice_read_from_a_file_is_never_sent() -> None:
    async def scenario() -> None:
        client = FakeClient(capabilities=(AMB,))
        client.term = ambiguous_report
        controller, client, _host = make(client, short_payload())
        controller.reviews.start_review()
        await settle(controller)
        finding = controller.edits.payload["history"][-1]["report"]["findings"][0]
        controller.edits.choose_document(finding, CANDIDATE)
        # Save and open again: the choice is the file's now, not this session's.
        reopened = parse_workfile(serialize_workfile(controller.edits.payload))
        controller2, client2, _ = make(FakeClient(capabilities=(AMB,)), reopened)
        client2.term = ambiguous_report
        controller2.reviews.start_review()
        await settle(controller2)
        assert client2.review_calls[0]["resolutions"] is None
        assert reopened["review_features"] == [AMB]
    asyncio.run(scenario())


def test_without_the_capability_no_feature_is_asked_for() -> None:
    async def scenario() -> None:
        controller, client, _host = make(FakeClient(capabilities=()), short_payload())
        controller.reviews.start_review()
        await settle(controller)
        assert client.review_calls[0]["features"] == ()
        assert controller.reviews.review_features() == ()
    asyncio.run(scenario())


def test_segment_checks_ask_for_the_feature_and_store_it_with_the_result() -> None:
    async def scenario() -> None:
        client = FakeClient(capabilities=(AMB,))
        controller, client, _host = make(client, {**empty_workfile(), **manuscript(words={1: TERM})})
        controller.reviews.start_review()
        await settle(controller)
        assert client.review_calls and all(call["features"] == (AMB,) for call in client.review_calls)
        records = controller.edits.records(controller.reviews.term_basis)
        assert [r["status"] for r in records] == ["done", "done", "done"]
        assert all(r["features"] == (AMB,) for r in records)
        written = json.loads(serialize_workfile(controller.edits.payload))
        assert written["format"] == WORKFILE_FORMAT_V8 and written["review_features"] == [AMB]
        assert all("features" not in r for r in written["segments"])
        # The same results under a session without the feature are checked again.
        views = sr.RecordViews()
        assert all(views.get(r, controller.edits.payload, controller.reviews.term_basis, ()).state == "stale" for r in records)
    asyncio.run(scenario())


def test_the_pairing_label_reaches_the_records() -> None:
    """MY-496 in the controller: a manuscript whose alignments leave its middle
    paragraph uncovered is paired with a gap, and its records say so."""
    payload = {**empty_workfile(), **manuscript()}
    source, target = payload["source"], payload["target"]
    paragraphs = source.split("\n\n")
    targets = target.split("\n\n")

    def span(text: str, part: str) -> dict:
        start = text.index(part)
        return {"start": start, "end": start + len(part), "text": part}
    payload["alignments"] = [{"source": span(source, paragraphs[i]), "target": span(target, targets[i])}
                             for i in (0, 2)]
    controller, _client, _host = make(FakeClient(), payload)
    records = controller.edits.records(controller.reviews.term_basis)
    assert controller.edits.pairs_version == GAP_SEGMENTATION_VERSION
    assert [p.status for p in controller.edits.current_pairs()] == ["ready", "needs_manual_split", "ready"]
    assert {r["segmentation_version"] for r in records} == {"segmentation-v1-gaps"}
    assert json.loads(serialize_workfile(controller.edits.payload))["format"] == WORKFILE_FORMAT_V8


def test_the_host_protocol_names_the_layer_one_render() -> None:
    assert isinstance(StubHost(), dc.WorkbenchHost)
    assert callable(dc.WorkbenchHost.render_structure)


# -- ADR 0024 targeted review & repair preview --------------------------------


def test_targeted_review_prioritizes_flagged_segments_and_skips_clean_ones() -> None:
    """With ``targeted-review-v1``, clean segments never trigger LLM semantic review
    and flagged segments run in server priority order; without it, legacy order holds."""
    from wuwaterm_client import targeted_review as tr

    async def scenario() -> None:
        payload = {**empty_workfile(), **manuscript()}
        client = FakeClient(capabilities=("semantic-review-v1", tr.CAPABILITY_TARGETED_REVIEW))
        # Segment 2 has priority 1 (structure), segment 0 has priority 3 (negation); segment 1 is clean.
        client.targets = lambda call: tr.TargetedReviewResult(
            request_id="req-t",
            targets_version=tr.TARGETS_VERSION,
            reasons=tr.TARGET_REASONS,
            segments_checked=len(call["segments"]),
            targets=(
                tr.TargetedReviewTarget(index=2, segment_id="s2", priority=1, reasons=("structure",)),
                tr.TargetedReviewTarget(index=0, segment_id="s0", priority=3, reasons=("negation_polarity",)),
            ),
        )
        controller, client, _host = make(client, payload)
        controller.reviews.start_review()
        await settle(controller)
        assert len(client.target_calls) == 1
        # Only flagged segments hit semantic_review, in priority order (s2 before s0); clean s1 skipped.
        semantic_order = [call["source"][:4] for call in client.semantic_calls]
        assert semantic_order == ["段002", "段000"]
        pairs = controller.edits.current_pairs()
        assert controller.session.targets[2].priority == 1
        assert controller.session.targets[0].priority == 3
        assert controller.session.screened_clean(pairs[1]) is True
        assert controller.reviews.segment_statuses(pairs) == ["reviewed", "screened", "reviewed"]
        assert controller.reviews.check_screened()
        assert not controller.reviews.check_screened()
        await settle(controller)
        assert [call["source"][:4] for call in client.semantic_calls] == ["段002", "段000", "段001"]
        assert controller.reviews.segment_statuses(pairs) == ["reviewed"] * 3
        assert not controller.reviews.check_screened()
        assert len(client.target_calls) == 1

        # Without targeted-review-v1: /v1/reviews/targets is never called and all 3 segments run in order.
        legacy_client = FakeClient(capabilities=("semantic-review-v1",))
        legacy_controller, legacy_client, _ = make(legacy_client, {**empty_workfile(), **manuscript()})
        legacy_controller.reviews.start_review()
        await settle(legacy_controller)
        assert legacy_client.target_calls == []
        assert [call["source"][:4] for call in legacy_client.semantic_calls] == ["段000", "段001", "段002"]
    asyncio.run(scenario())


def test_scoped_screening_and_clean_status_do_not_move_to_a_new_copy() -> None:
    async def scenario():
        client = FakeClient(capabilities=("semantic-review-v1", "targeted-review-v1"))
        gate = asyncio.Event()
        client.hold["review_targets"] = (1, gate)
        payload = {**empty_workfile(), **manuscript((1060, 1060, 1060))}
        controller, _, _ = make(client, payload)
        edits = controller.edits
        assert controller.reviews.start_scoped_review({0, 2})
        await until(lambda: client.target_calls)

        def duplicate_first():
            for side in ("source", "target"):
                text = edits.payload[side]
                prefix = text.split("\n\n", 1)[0] + "\n\n"
                edits.edit_text(side, prefix + text, edit=(0, 0, len(prefix)))

        duplicate_first()
        gate.set()
        await settle(controller)
        assert len(client.review_calls) == 2
        assert not client.semantic_calls
        assert controller.session.targets == {1: None, 3: None}
        duplicate_first()
        pairs = edits.current_pairs()
        assert [p.index for p in pairs if controller.session.screened_clean(p)] == [2, 4]
        assert controller.reviews.start_scoped_review({0})
        await settle(controller)
        assert len(client.target_calls) == 2
        assert len(client.target_calls[-1]["segments"]) == 1
        assert controller.session.targets == {0: None, 2: None, 4: None}

    asyncio.run(scenario())


def test_repair_preview_gates_unsafe_apply_and_requires_explicit_human_confirmation() -> None:
    """``targeted-repair-v1`` previews never mutate target text on their own;
    ``safe_to_apply=False`` blocks apply until a safe edit is confirmed, and legacy
    servers without the capability downgrade cleanly with zero preview requests."""
    import hashlib
    from wuwaterm_client import semantic, targeted_review as tr
    from wuwaterm_client.document_edits import REASON_UNSAFE_REPAIR

    source = "价格是 100 元。"
    target = "The price is 10 yuan."
    span_start = target.index("10")
    span = {"start": span_start, "end": span_start + 2, "text": "10"}

    def issue_report(call: dict) -> dict:
        return {
            "request_id": "sem-1",
            "review_version": semantic.REVIEW_VERSION,
            "source_revision": semantic.text_revision(call["source"]),
            "target_revision": semantic.text_revision(call["target"]),
            "term_basis": {"dictionary_revision": "1" * 64, "matcher_revision": "2" * 64},
            "status": "complete",
            "status_reason": None,
            "dropped_unanchored": 0,
            "checked": list(semantic.CATEGORIES),
            "issues": [
                {
                    "id": "a" * 32,
                    "fingerprint": "b" * 32,
                    "category": "quantity_change",
                    "origin": "model",
                    "confidence": "high",
                    "source_span": {"start": 4, "end": 7, "text": "100"},
                    "target_span": dict(span),
                    "source_excerpt": "100",
                    "target_excerpt": "10",
                    "rationale": "数字不一致。",
                    "suggestion": {
                        "target_span": dict(span),
                        "replacement": "ten",
                        "term_effect": "none",
                    },
                    "suggestion_withheld": None,
                    "alternatives": [{"replacement": "100", "term_effect": "none"}],
                }
            ],
            "truncated": False,
            "truncated_reason": None,
            "omitted_issues": 0,
        }

    def preview_answer(call: dict) -> tr.TargetedRepairPreviewResult:
        edit = call["edit"]
        repaired = call["target"][: edit.target_span.start] + edit.replacement + call["target"][edit.target_span.end :]
        safe = edit.replacement == "100"
        return tr.TargetedRepairPreviewResult(
            request_id="prev-1",
            repair_version=tr.REPAIR_VERSION,
            segment_id=call["segment_id"],
            repaired_target=repaired,
            target_revision_before=hashlib.sha256(call["target"].encode("utf-8")).hexdigest(),
            target_revision_after=hashlib.sha256(repaired.encode("utf-8")).hexdigest(),
            term_effect="none" if safe else "alters_official_match",
            structure_delta=tr.TargetedRepairStructureDelta(
                resolved_rules=("number_missing", "number_unexpected") if safe else (),
                introduced_rules=() if safe else ("number_missing",),
            ),
            attribution_cleared=False,
            safe_to_apply=safe,
        )

    async def scenario() -> None:
        payload = empty_workfile()
        payload.update(source=source, target=target)
        client = FakeClient(capabilities=("semantic-review-v1", tr.CAPABILITY_TARGETED_REPAIR))
        client.semantic = issue_report
        client.repair_preview = preview_answer
        controller, client, _host = make(client, payload)
        controller.reviews.start_review()
        await settle(controller)
        live_issue = controller.session.issues()[0]

        # Unsafe primary suggestion: preview returns safe_to_apply=False, text untouched, accept blocked.
        unsafe = await controller.reviews.start_repair_preview(live_issue, alternative=False)
        assert unsafe is not None and unsafe.safe_to_apply is False
        assert unsafe.new_layer1_issues == ("number_missing",)
        assert controller.edits.payload["target"] == target
        assert controller.reviews.can_accept(live_issue, alternative=False) is False
        blocked = controller.reviews.accept_issue(live_issue, can_display=lambda _t: True, alternative=False)
        assert not blocked.committed and blocked.reason == REASON_UNSAFE_REPAIR
        assert controller.edits.payload["target"] == target

        # Safe alternative: preview returns safe_to_apply=True, still does NOT auto-apply until user confirms.
        safe = await controller.reviews.start_repair_preview(live_issue, alternative=True)
        assert safe is not None and safe.safe_to_apply is True
        assert controller.edits.payload["target"] == target
        assert controller.reviews.can_accept(live_issue, alternative=True) is True
        assert not controller.reviews.can_accept(live_issue)
        assert not controller.reviews.accept_issue(live_issue, adjusted="ten", can_display=bool).committed
        assert controller.reviews.start_repair_preview(live_issue, alternative=True) is None
        assert len(client.repair_preview_calls) == 2
        applied = controller.reviews.accept_issue(live_issue, can_display=lambda _t: True, alternative=True)
        assert applied.committed
        assert controller.edits.payload["target"] == "The price is 100 yuan."

        # Legacy server without targeted-repair-v1: zero preview calls and accept still works.
        legacy_payload = empty_workfile()
        legacy_payload.update(source=source, target=target)
        legacy_client = FakeClient(capabilities=("semantic-review-v1",))
        legacy_client.semantic = issue_report
        legacy_controller, legacy_client, _ = make(legacy_client, legacy_payload)
        legacy_controller.reviews.start_review()
        await settle(legacy_controller)
        legacy_issue = legacy_controller.session.issues()[0]
        assert legacy_controller.reviews.start_repair_preview(legacy_issue) is None
        assert legacy_client.repair_preview_calls == []
        assert legacy_controller.reviews.accept_issue(legacy_issue, can_display=lambda _t: True, alternative=True).committed
    asyncio.run(scenario())


def test_direction_change_clears_clean_targeted_cache_and_stale_preview_is_discarded() -> None:
    """Switching direction clears clean-skipped targeted state even when semantic results
    are empty, and a cancelled repair preview's late reply never writes back."""
    import hashlib
    from wuwaterm_client import semantic, targeted_review as tr

    async def scenario() -> None:
        # 1. All segments clean-skipped -> _session.results is empty -> switch direction must clear cache.
        client = FakeClient(capabilities=("semantic-review-v1", tr.CAPABILITY_TARGETED_REVIEW))
        controller, client, _host = make(client, {**empty_workfile(), **manuscript()})
        controller.reviews.start_review()
        await settle(controller)
        assert controller.session.results == []
        assert len(client.target_calls) == 1 and client.target_calls[0]["direction"] == "en"
        assert controller.session.targets
        pairs = controller.edits.current_pairs()
        assert controller.reviews.segment_statuses(pairs) == ["screened"] * len(pairs)

        controller.edits.set_direction("zh")
        assert controller.session.targets == {}
        controller.reviews.start_review()
        await settle(controller)
        assert len(client.target_calls) == 2 and client.target_calls[1]["direction"] == "zh"

        # 2. Stale in-flight repair preview discarded after cancel_repair_preview().
        source, target = "价格是 100 元。", "The price is 10 yuan."
        span_start = target.index("10")
        span = {"start": span_start, "end": span_start + 2, "text": "10"}
        gate = asyncio.Event()
        p_client = FakeClient(capabilities=("semantic-review-v1", tr.CAPABILITY_TARGETED_REPAIR))
        p_client.semantic = lambda call: {
            "request_id": "sem-stale",
            "review_version": semantic.REVIEW_VERSION,
            "source_revision": semantic.text_revision(call["source"]),
            "target_revision": semantic.text_revision(call["target"]),
            "term_basis": {"dictionary_revision": "1" * 64, "matcher_revision": "2" * 64},
            "status": "complete",
            "status_reason": None,
            "dropped_unanchored": 0,
            "checked": list(semantic.CATEGORIES),
            "issues": [{
                "id": "a" * 32,
                "fingerprint": "b" * 32,
                "category": "quantity_change",
                "origin": "model",
                "confidence": "high",
                "source_span": {"start": 4, "end": 7, "text": "100"},
                "target_span": dict(span),
                "source_excerpt": "100",
                "target_excerpt": "10",
                "rationale": "数字不一致。",
                "suggestion": {"target_span": dict(span), "replacement": "100", "term_effect": "none"},
                "suggestion_withheld": None,
                "alternatives": [],
            }],
            "truncated": False,
            "truncated_reason": None,
            "omitted_issues": 0,
        }
        p_client.repair_preview = lambda call: tr.TargetedRepairPreviewResult(
            request_id="prev-late",
            repair_version=tr.REPAIR_VERSION,
            segment_id=call["segment_id"],
            repaired_target="The price is 100 yuan.",
            target_revision_before=hashlib.sha256(call["target"].encode("utf-8")).hexdigest(),
            target_revision_after=hashlib.sha256(b"The price is 100 yuan.").hexdigest(),
            term_effect="none",
            structure_delta=tr.TargetedRepairStructureDelta(resolved_rules=(), introduced_rules=()),
            attribution_cleared=False,
            safe_to_apply=True,
        )
        p_client.hold["review_repair_preview"] = (1, gate)
        payload = empty_workfile()
        payload.update(source=source, target=target)
        p_ctrl, p_client, p_host = make(p_client, payload)
        p_ctrl.reviews.start_review()
        await settle(p_ctrl)
        live_issue = p_ctrl.session.issues()[0]
        status_before = len(p_host.statuses)
        review = p_ctrl.reviews
        pending_task = review.start_repair_preview(live_issue)
        await asyncio.sleep(0)
        assert review.start_repair_preview(live_issue) is None
        assert not review.can_accept(live_issue)
        assert not review.accept_issue(live_issue, can_display=bool).committed
        review.cancel_repair_preview()
        await asyncio.gather(pending_task, return_exceptions=True)
        assert pending_task.cancelled()

        # The delayed answer for the removed link must not reappear as a safe edit.
        pending_task = review.start_repair_preview(live_issue)
        await asyncio.sleep(0)
        assert p_ctrl.edits.record_alignment(p_ctrl.edits.ownership, "release", (0, len(source)))
        gate.set()
        assert await pending_task is None
        assert review.start_repair_preview(live_issue) is None
        assert len(p_client.repair_preview_calls) == 2
        assert p_ctrl.reviews.repair_preview_for(live_issue) is None
        assert p_host.statuses[status_before:] == [strings.MANUSCRIPT_RECONFIRM_NEEDED]
    asyncio.run(scenario())


def test_rejected_links_do_not_fall_back_to_ready_pairs() -> None:
    payload = {**empty_workfile(), "source": "A\n\nB", "target": "甲\n\n乙", "alignments": [
        {"source": dict(start=0, end=1, text="B"), "target": dict(start=0, end=1, text="甲")},
    ]}
    controller, _, _ = make(FakeClient(), payload)
    assert [p.status for p in controller.edits.current_pairs()] == ["needs_manual_split"]
    controller.edits.open_document({**payload, "alignments": None})
    assert controller.edits.cached_pairs() is None
    pairs = controller.edits.current_pairs()
    assert controller.edits.cached_pairs() is pairs and all(p.status == "ready" for p in pairs)
