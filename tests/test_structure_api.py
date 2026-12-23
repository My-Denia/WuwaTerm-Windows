"""``POST /v1/structure-checks`` and the review features of ``/v1/reviews``,
through the real client and its protected HTTP transport."""

from __future__ import annotations

import asyncio
import hashlib
import json

import httpx
import pytest

from wuwaterm_client import segmentation, structure
from wuwaterm_client.api import ApiClient, review_feature_header
from wuwaterm_client.errors import ERROR_UNKNOWN, ClientError

SOURCE = "价格是 100 元。"
TARGET = "The price is 10 yuan."


def make_client(handler, base_url: str | None = "https://test") -> ApiClient:
    return ApiClient(base_url, token_provider=lambda: "example-token",
                     _test_transport=httpx.MockTransport(handler))


def body() -> dict:
    return {"check_version": "structure-check-v1",
            "segments": [{"segment_id": "s0", "source": SOURCE, "target": TARGET},
                         {"segment_id": "s1", "source": "一", "target": ""}]}


def answer() -> dict:
    return {"request_id": "req-l1", "check_version": "structure-check-v1",
            "checks": ["empty_target", "numbers", "placeholders", "paragraphs"],
            "segments": [
                {"index": 0, "segment_id": "s0", "omitted_findings": 0,
                 "findings": [
                     {"rule_id": "number_missing", "source_span": {"start": 4, "end": 7, "text": "100"},
                      "target_span": None},
                     {"rule_id": "number_unexpected", "source_span": None,
                      "target_span": {"start": 13, "end": 15, "text": "10"}}],
                 "layout": {"source_paragraphs": 1, "target_paragraphs": 1, "source_lines": 1, "target_lines": 1}},
                {"index": 1, "segment_id": "s1", "omitted_findings": 0,
                 "findings": [{"rule_id": "empty_target", "source_span": None, "target_span": None}],
                 "layout": {"source_paragraphs": 1, "target_paragraphs": 0, "source_lines": 1, "target_lines": 0}},
            ]}


def run(client: ApiClient, coroutine):
    async def scenario():
        try:
            return await coroutine
        finally:
            await client.aclose()
    return asyncio.run(scenario())


def test_native_structure_check_matches_contract_and_rejects_missing_kernel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    structure.verify_native_structure_check()
    request = body()
    expected = answer()

    class StubKernel:
        def check_segments_batch(self, pairs):
            assert pairs == [(SOURCE, TARGET), ("一", "")]
            return [
                (
                    [
                        ("number_missing", (4, 7, "100"), None),
                        ("number_unexpected", None, (13, 15, "10")),
                    ],
                    (1, 1, 1, 1),
                ),
                (
                    [("empty_target", None, None)],
                    (1, 0, 1, 0),
                ),
            ]

    monkeypatch.setattr(segmentation, "_native_kernel", StubKernel())
    assert structure.native_check_available() is True
    result = structure.check_batch_native(request)
    assert result is not None
    assert structure.valid_response(result, request)
    assert result == {**expected, "request_id": result["request_id"]}

    # Over-limit findings are truncated to MAX_FINDINGS and counted in omitted_findings.
    class ManyFindingsKernel:
        def check_segments_batch(self, pairs):
            assert pairs == [(SOURCE, TARGET)]
            return [
                (
                    [("number_missing", (4, 7, "100"), None) for _ in range(structure.MAX_FINDINGS + 3)],
                    (1, 1, 1, 1),
                )
            ]

    single = {"check_version": "structure-check-v1", "segments": [request["segments"][0]]}
    monkeypatch.setattr(segmentation, "_native_kernel", ManyFindingsKernel())
    truncated = structure.check_batch_native(single)
    assert truncated is not None
    assert structure.valid_response(truncated, single)
    assert len(truncated["segments"][0]["findings"]) == structure.MAX_FINDINGS
    assert truncated["segments"][0]["omitted_findings"] == 3

    monkeypatch.setattr(segmentation, "_native_kernel", object())
    with pytest.raises(RuntimeError):
        structure.check_batch_native(request)


# -- review features on /v1/reviews --------------------------------------------

REVIEW_SOURCE = "椿和今汐在城楼上。椿看着远方。"
REVIEW_TARGET = "Camellya and Jinhsi stood on the tower."


def ambiguous_report() -> dict:
    at = REVIEW_SOURCE.index("椿", 1)
    return {"request_id": "r", "source_revision": hashlib.sha256(REVIEW_SOURCE.encode()).hexdigest(),
            "target_revision": hashlib.sha256(REVIEW_TARGET.encode()).hexdigest(), "rule_version": "review-v2",
            "matcher_revision": "a" * 64,
            "dictionary": {"schema_version": "t", "source_commit": "t", "term_count": 1, "revision": "b" * 64},
            "coverage": {"evaluated": 0, "not_evaluated": 1, "rules": ["review.term_pair"]},
            "findings": [{"id": f"{at}:{at + 1}:椿", "rule_id": "review.term_pair", "verdict": "not_evaluated",
                          "source_span": {"start": at, "end": at + 1, "text": "椿"}, "target_span": None,
                          "candidates": [{"candidate_id": "c" * 64, "zh": "椿", "en": "Camellya",
                                          "category": "resonator", "sources": []}],
                          "candidates_truncated": False, "reason": "ambiguous_mention"}],
            "truncated": False}


def test_the_feature_header_carries_ambiguous_mention_only_with_reason_v1() -> None:
    assert review_feature_header(()) == "dense-128,reason-v1"
    assert review_feature_header(("ambiguous-mention-v1",)) == "dense-128,reason-v1,ambiguous-mention-v1"
    assert review_feature_header(("ambiguous-mention-v1", "something-else")) == \
        "dense-128,reason-v1,ambiguous-mention-v1"


def test_an_ambiguous_mention_is_accepted_only_when_the_request_asked_for_it() -> None:
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=ambiguous_report())

    client = make_client(handler)
    report = run(client, client.review_pair(REVIEW_SOURCE, REVIEW_TARGET, "en", features=("ambiguous-mention-v1",)))
    assert report["findings"][0]["reason"] == "ambiguous_mention"
    assert seen[0].headers["x-wuwaterm-review-features"] == "dense-128,reason-v1,ambiguous-mention-v1"
    # Without the feature the same answer is not this service's answer to this request.
    client = make_client(handler)
    with pytest.raises(ClientError) as raised:
        run(client, client.review_pair(REVIEW_SOURCE, REVIEW_TARGET, "en"))
    assert raised.value.code == ERROR_UNKNOWN
    assert seen[1].headers["x-wuwaterm-review-features"] == "dense-128,reason-v1"
    assert json.loads(seen[1].content) == {"source": REVIEW_SOURCE, "target": REVIEW_TARGET, "direction": "en",
                                           "review_version": "review-v2"}
