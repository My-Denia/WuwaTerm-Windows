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
from test_document_controller import BASIS, CANDIDATE, TERM, FakeClient, StubHost, make, manuscript, settle

from wuwaterm_client import document_controller as dc
from wuwaterm_client import segment_records as sr
from wuwaterm_client import strings
from wuwaterm_client.errors import ERROR_INVALID_REQUEST, ClientError
from wuwaterm_client.segmentation import GAP_SEGMENTATION_VERSION
from wuwaterm_client.manuscript import (
    REVIEW_FEATURE_AMBIGUOUS_MENTION as AMB, WORKFILE_FORMAT_V5, empty_workfile, parse_workfile, serialize_workfile,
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


def structure_answer(findings_for):
    def answer(body: dict) -> dict:
        return {"request_id": "l1", "check_version": STRUCTURE,
                "checks": ["empty_target", "numbers", "placeholders", "paragraphs"],
                "segments": [{"index": i, "segment_id": seg["segment_id"], "findings": findings_for(seg),
                              "omitted_findings": 0,
                              "layout": {"source_paragraphs": 1, "target_paragraphs": 1, "source_lines": 1,
                                         "target_lines": 1}}
                             for i, seg in enumerate(body["segments"])]}
    return answer


def missing_number(seg: dict) -> list[dict]:
    """A number_missing finding on every segment whose source holds 段0."""
    at = seg["source"].find("段0")
    if at < 0:
        return []
    return [{"rule_id": "number_missing", "source_span": {"start": at + 1, "end": at + 2, "text": "0"},
             "target_span": None}]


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
        assert not controller.structure_known_unavailable()
        assert controller.start_structure_check()
        await settle(controller)
        assert offline_client.capability_calls == 0 and offline_client.structure_calls == []
        assert controller.structure.phase == "done"
        views = controller.structure_views()
        assert [v.flagged for v in views] == [True]
        assert [f["rule_id"] for f in views[0].result["findings"]] == ["number_missing", "number_unexpected"]
        assert views[0].result["layout"] == {
            "source_paragraphs": 1, "target_paragraphs": 1, "source_lines": 1, "target_lines": 1,
        }

        client = FakeClient(capabilities=())
        controller2, client2, _ = make(client, payload)
        assert not controller2.structure_known_unavailable()
        assert controller2.start_structure_check()
        await settle(controller2)
        assert client2.capability_calls == 0 and client2.structure_calls == []
        assert controller2.structure.phase == "done"

    asyncio.run(scenario())


def test_local_native_structure_check_error_transitions_to_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_segments):
        raise RuntimeError("kernel failure")

    monkeypatch.setattr(dc.structure.segmentation._native_kernel, "check_segments_batch", boom)

    async def scenario() -> None:
        client = FakeClient(capabilities=())
        client.configured = False
        controller, _, host = make(client, short_payload())
        assert controller.start_structure_check()
        await settle(controller)
        assert controller.structure.phase == "failed"
        assert controller.structure.error == ("kernel failure", None)
        assert controller.structure_task is None
        assert host.statuses[-1] == strings.MANUSCRIPT_L1_FAILED.format(reason="kernel failure")

    asyncio.run(scenario())


def test_the_structure_check_falls_back_to_http_when_native_kernel_lacks_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(dc.structure.segmentation._native_kernel, "check_segments_batch", raising=False)

    async def scenario() -> None:
        client = FakeClient(capabilities=())
        controller, client, host = make(client, short_payload())
        assert controller.capabilities is None and client.capability_calls == 0
        assert controller.start_structure_check()
        await settle(controller)
        # The server does not list the capability: nothing is sent, and it says so.
        assert client.capability_calls == 1 and client.structure_calls == []
        assert controller.structure.phase == "failed"
        assert controller.structure.error == (strings.MANUSCRIPT_L1_UNAVAILABLE, None)
        assert controller.structure_known_unavailable()
        assert not controller.start_structure_check()
    asyncio.run(scenario())


def test_structure_results_follow_the_text_and_never_reach_the_manuscript() -> None:
    async def scenario() -> None:
        client = FakeClient(capabilities=(STRUCTURE,))
        payload = {**empty_workfile(), **manuscript()}
        payload["target"] = "\n\n".join(f"Paragraph {chr(65 + i)} ".ljust(400, "x") for i in range(3))
        controller, client, host = make(client, payload)
        before_bytes = serialize_workfile(controller.payload)
        before_payload = copy.deepcopy(controller.payload)
        revision = controller.document_revision
        assert controller.start_structure_check()
        await settle(controller)
        assert controller.structure.phase == "done"
        assert client.capability_calls == 0 and client.structure_calls == []
        views = controller.structure_views()
        assert [v.flagged for v in views] == [True, True, True]
        # Nothing of it is in the manuscript, the undo history or the written bytes.
        assert controller.payload == before_payload
        assert serialize_workfile(controller.payload) == before_bytes
        assert not controller.can_undo() and controller.document_revision == revision
        # Editing the second paragraph drops its result at once; the others stay.
        source = controller.payload["source"]
        at = source.index("段001") + 4
        controller.edit_text("source", source[:at] + "改" + source[at:], edit=(at, at, 1))
        assert [v.result is not None for v in controller.structure_views()] == [True, False, True]
        # Undo restores the text, and with it the result that was made for it.
        controller.undo()
        assert [v.result is not None for v in controller.structure_views()] == [True, True, True]
        assert "render_structure" in host.calls
    asyncio.run(scenario())


def test_a_new_document_drops_the_structure_results() -> None:
    async def scenario() -> None:
        client = FakeClient(capabilities=(STRUCTURE,))
        client.structure = structure_answer(missing_number)
        controller, client, _host = make(client, {**empty_workfile(), **manuscript()})
        controller.start_structure_check()
        await settle(controller)
        assert controller.structure.results
        controller.reset_term_session()
        assert controller.structure.results == {} and controller.structure.phase == "idle"
    asyncio.run(scenario())


def test_a_failed_batch_reports_the_service_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(dc.structure.segmentation._native_kernel, "check_segments_batch", raising=False)

    async def scenario() -> None:
        client = FakeClient(capabilities=(STRUCTURE,))
        client.fail["structure_check"] = [ClientError("rate_limited", request_id="rid", status_code=429)]
        controller, client, _host = make(client, {**empty_workfile(), **manuscript()})
        controller.start_structure_check()
        await settle(controller)
        assert controller.structure.phase == "failed"
        assert controller.structure.error[1] == "rid"
        assert controller.structure.results == {}
    asyncio.run(scenario())


# -- review features and ambiguous one-character names ----------------------------

def test_a_document_check_asks_for_the_feature_and_sends_this_sessions_choice() -> None:
    async def scenario() -> None:
        client = FakeClient(capabilities=(AMB,))
        client.term = ambiguous_report
        controller, client, _host = make(client, short_payload())
        controller.start_review()
        await settle(controller)
        first = client.review_calls[0]
        assert first["features"] == (AMB,) and first["resolutions"] is None
        finding = controller.payload["history"][-1]["report"]["findings"][0]
        assert finding["reason"] == "ambiguous_mention"
        # The file records the feature its results were made with.
        assert json.loads(serialize_workfile(controller.payload))["format"] == WORKFILE_FORMAT_V5

        outcome = controller.choose_document(finding, CANDIDATE)
        assert outcome.committed
        choice = controller.payload["choices"][0]
        assert choice["choice"] == sr.OFFICIAL_PAIR and choice["candidate"] == CANDIDATE
        assert controller.is_session_choice(choice)
        assert controller.document_choice_at(finding) == choice

        controller.start_review()
        await settle(controller)
        second = client.review_calls[1]
        report = controller.payload["history"][-2]["report"]
        assert second["resolutions"] == [{"mention_id": finding["id"], "choice": "official_pair",
                                          "candidate_id": CANDIDATE["candidate_id"]}]
        assert second["resolution_context"] == {
            "source_revision": report["source_revision"], "rule_version": "review-v2",
            "dictionary_revision": BASIS["dictionary"]["revision"], "matcher_revision": BASIS["matcher_revision"]}
        latest = controller.payload["history"][-1]
        assert latest["resolutions"] == second["resolutions"]
        assert latest["report"]["findings"][0]["verdict"] == "verified_constraint"
        # Undo and redo keep it this session's own choice.
        controller.undo()
        assert controller.payload["choices"] == []
        controller.redo()
        assert controller.is_session_choice(controller.payload["choices"][0])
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
        controller.start_review()
        await settle(controller)
        report = controller.payload["history"][-1]["report"]
        source = controller.payload["source"]
        first = source.index("字")
        controller.payload["choices"] = [{
            "source": source, "direction": "en",
            "source_span": {"start": first + i, "end": first + i + 1, "text": "字"},
            "scope": "positional", "choice": "not_a_term", "candidate": None, "basis": mdr.basis_of(report),
        } for i in range(32)]
        finding = report["findings"][0]
        outcome = controller.choose_document(finding, CANDIDATE)
        assert outcome.committed and len(controller.payload["choices"]) == 33
        assert controller.choose_document(finding, None).committed  # replaces it, still 33
        assert len(controller.payload["choices"]) == 33
        written = json.loads(serialize_workfile(controller.payload))
        assert written["format"] == WORKFILE_FORMAT_V5 and len(written["choices"]) == 33
        controller.start_review()
        await settle(controller)
        assert client.review_calls[-1]["resolutions"] == [{"mention_id": finding["id"], "choice": "not_a_term"}]
    asyncio.run(scenario())


def test_a_refused_resolution_is_checked_once_more_without_it() -> None:
    async def scenario() -> None:
        client = FakeClient(capabilities=(AMB,))
        client.term = ambiguous_report
        controller, client, _host = make(client, short_payload())
        controller.start_review()
        await settle(controller)
        finding = controller.payload["history"][-1]["report"]["findings"][0]
        controller.choose_document(finding, None)
        assert controller.payload["choices"][0]["choice"] == sr.NOT_A_TERM
        client.fail["review_pair"] = [ClientError(ERROR_INVALID_REQUEST, status_code=400)]
        controller.start_review()
        await settle(controller)
        sent = [call["resolutions"] for call in client.review_calls]
        assert sent == [None, [{"mention_id": finding["id"], "choice": "not_a_term"}], None]
        assert controller.review_state == "current"
        assert controller.payload["history"][-1]["resolutions"] == []
        # The choice stays and waits for a report that names its place.
        assert controller.payload["choices"]
    asyncio.run(scenario())


def test_the_report_tells_this_sessions_choice_from_a_files() -> None:
    """``markdown_report.reconcile_choices``: a choice made in this session goes
    out with the next check; one read from a file stays on file."""
    from wuwaterm_client import markdown_report as mdr

    async def scenario() -> None:
        client = FakeClient(capabilities=(AMB,))
        client.term = ambiguous_report
        controller, client, _host = make(client, short_payload())
        controller.start_review()
        await settle(controller)
        finding = controller.payload["history"][-1]["report"]["findings"][0]
        controller.choose_document(finding, CANDIDATE)
        latest = {**controller.payload["history"][-1], "trusted": True}
        choices = controller.payload["choices"]
        mine = mdr.reconcile_choices(choices, controller.payload, latest, own=controller.is_session_choice)
        assert [(r["status"], r["code"]) for r in mine] == [("applicable", "position_basis_match")]
        as_file = mdr.reconcile_choices(choices, controller.payload, latest)
        assert [(r["status"], r["code"]) for r in as_file] == [("pending", "desktop_not_submitted")]
    asyncio.run(scenario())


def test_a_choice_read_from_a_file_is_never_sent() -> None:
    async def scenario() -> None:
        client = FakeClient(capabilities=(AMB,))
        client.term = ambiguous_report
        controller, client, _host = make(client, short_payload())
        controller.start_review()
        await settle(controller)
        finding = controller.payload["history"][-1]["report"]["findings"][0]
        controller.choose_document(finding, CANDIDATE)
        # Save and open again: the choice is the file's now, not this session's.
        reopened = parse_workfile(serialize_workfile(controller.payload))
        controller2, client2, _ = make(FakeClient(capabilities=(AMB,)), reopened)
        client2.term = ambiguous_report
        controller2.start_review()
        await settle(controller2)
        assert client2.review_calls[0]["resolutions"] is None
        assert reopened["review_features"] == [AMB]
    asyncio.run(scenario())


def test_without_the_capability_no_feature_is_asked_for() -> None:
    async def scenario() -> None:
        controller, client, _host = make(FakeClient(capabilities=()), short_payload())
        controller.start_review()
        await settle(controller)
        assert client.review_calls[0]["features"] == ()
        assert controller.review_features() == ()
    asyncio.run(scenario())


def test_segment_checks_ask_for_the_feature_and_store_it_with_the_result() -> None:
    async def scenario() -> None:
        client = FakeClient(capabilities=(AMB,))
        controller, client, _host = make(client, {**empty_workfile(), **manuscript(words={1: TERM})})
        controller.start_review()
        await settle(controller)
        assert client.review_calls and all(call["features"] == (AMB,) for call in client.review_calls)
        records = controller.records()
        assert [r["status"] for r in records] == ["done", "done", "done"]
        assert all(r["features"] == (AMB,) for r in records)
        written = json.loads(serialize_workfile(controller.payload))
        assert written["format"] == WORKFILE_FORMAT_V5 and written["review_features"] == [AMB]
        assert all("features" not in r for r in written["segments"])
        # The same results under a session without the feature are checked again.
        views = sr.RecordViews()
        assert all(views.get(r, controller.payload, controller.term_basis, ()).state == "stale" for r in records)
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
    records = controller.records()
    assert controller.pairs_version == GAP_SEGMENTATION_VERSION
    assert [p.status for p in controller.current_pairs()] == ["ready", "needs_manual_split", "ready"]
    assert {r["segmentation_version"] for r in records} == {"segmentation-v1-gaps"}
    assert json.loads(serialize_workfile(controller.payload))["format"] == WORKFILE_FORMAT_V5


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
        controller.start_review()
        await settle(controller)
        assert len(client.target_calls) == 1
        # Only flagged segments hit semantic_review, in priority order (s2 before s0); clean s1 skipped.
        semantic_order = [call["source"][:4] for call in client.semantic_calls]
        assert semantic_order == ["段002", "段000"]
        pairs = controller.current_pairs()
        assert controller.target_info_for(pairs[2]).priority == 1
        assert controller.target_info_for(pairs[0]).priority == 3
        assert controller.segment_target_skipped(pairs[1]) is True
        assert controller.segment_review_status(pairs[1], "current", None) == "reviewed"

        # Without targeted-review-v1: /v1/reviews/targets is never called and all 3 segments run in order.
        legacy_client = FakeClient(capabilities=("semantic-review-v1",))
        legacy_controller, legacy_client, _ = make(legacy_client, {**empty_workfile(), **manuscript()})
        legacy_controller.start_review()
        await settle(legacy_controller)
        assert legacy_client.target_calls == []
        assert [call["source"][:4] for call in legacy_client.semantic_calls] == ["段000", "段001", "段002"]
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
        controller.start_review()
        await settle(controller)
        live_issue = controller._session.issues()[0]

        # Unsafe primary suggestion: preview returns safe_to_apply=False, text untouched, accept blocked.
        unsafe = await controller.preview_issue_repair(live_issue, alternative=False)
        assert unsafe is not None and unsafe.safe_to_apply is False
        assert unsafe.new_layer1_issues == ("number_missing",)
        assert controller.payload["target"] == target
        assert controller.can_accept(live_issue, alternative=False) is False
        blocked = controller.accept_issue(live_issue, can_display=lambda _t: True, alternative=False)
        assert not blocked.committed and blocked.reason == REASON_UNSAFE_REPAIR
        assert controller.payload["target"] == target

        # Safe alternative: preview returns safe_to_apply=True, still does NOT auto-apply until user confirms.
        safe = await controller.preview_issue_repair(live_issue, alternative=True)
        assert safe is not None and safe.safe_to_apply is True
        assert controller.payload["target"] == target
        assert controller.can_accept(live_issue, alternative=True) is True
        applied = controller.accept_issue(live_issue, can_display=lambda _t: True, alternative=True)
        assert applied.committed
        assert controller.payload["target"] == "The price is 100 yuan."

        # Legacy server without targeted-repair-v1: zero preview calls and accept still works.
        legacy_payload = empty_workfile()
        legacy_payload.update(source=source, target=target)
        legacy_client = FakeClient(capabilities=("semantic-review-v1",))
        legacy_client.semantic = issue_report
        legacy_controller, legacy_client, _ = make(legacy_client, legacy_payload)
        legacy_controller.start_review()
        await settle(legacy_controller)
        legacy_issue = legacy_controller._session.issues()[0]
        assert await legacy_controller.preview_issue_repair(legacy_issue) is None
        assert legacy_client.repair_preview_calls == []
        assert legacy_controller.accept_issue(legacy_issue, can_display=lambda _t: True, alternative=True).committed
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
        controller.start_review()
        await settle(controller)
        assert controller._session.results == []
        assert len(client.target_calls) == 1 and client.target_calls[0]["direction"] == "en"
        assert controller.reviews.targeted_checked_keys
        pairs = controller.current_pairs()
        assert all(controller.segment_review_status(p, "current", None) == "reviewed" for p in pairs)

        controller.set_direction("zh")
        assert controller.reviews.targeted_checked_keys == set()
        assert controller.reviews.target_selection == {}
        controller.start_review()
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
        p_ctrl.start_review()
        await settle(p_ctrl)
        live_issue = p_ctrl._session.issues()[0]
        status_before = len(p_host.statuses)
        pending_task = asyncio.create_task(p_ctrl.preview_issue_repair(live_issue))
        await asyncio.sleep(0)
        p_ctrl.cancel_repair_preview()
        gate.set()
        late = await pending_task
        assert late is None
        assert p_ctrl.repair_preview_for(live_issue) is None
        assert len(p_host.statuses) == status_before
    asyncio.run(scenario())
