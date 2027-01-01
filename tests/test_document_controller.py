"""The workbench's runs and document commands, exercised without a widget.

Pure Python, like the modules it tests (``document_controller``,
``document_edits``): no PySide6 and no HTTP. ``FakeClient`` stands in for
``ApiClient``, and its term and semantic answers are the shapes
``segment_records`` and ``semantic_session`` accept, so the reuse rules, the
retry/realign steps, the commits and the editing commands are the shipped
code. ``StubHost`` is the view's side of the protocol: it records what a run or
a command asked it to show, and applies the one write a run cannot do itself
(the target text).
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import importlib
import os
from pathlib import Path
import subprocess
import sys
import typing
from types import SimpleNamespace

import pytest

from wuwaterm_client import document_controller as dc, structure
from wuwaterm_client.services import translation_runner
from wuwaterm_client import document_edits as de
from wuwaterm_client import segment_records as sr
from wuwaterm_client import semantic, strings
from wuwaterm_client import semantic_session as sessions
from wuwaterm_client import targeted_review as tr
from wuwaterm_client import translation_memory as tm
from wuwaterm_client.manuscript import ReviewReport, empty_workfile
from wuwaterm_client.segmentation import SEGMENT_LIMIT
from segment_fixture import alignment_rows, segment_text
from wuwaterm_client.errors import ERROR_CANCELLED, ClientError

TERM = "椿"
CANDIDATE = {"candidate_id": hashlib.sha256(b"candidate").hexdigest(), "zh": TERM, "en": "Camellya",
             "category": "resonator"}
BASIS = {"rule_version": "review-v2",
         "dictionary": {"schema_version": "test-schema", "source_commit": "test-commit",
                        "term_count": 1, "revision": "1" * 64},
         "matcher_revision": "2" * 64}
OTHER_BASIS = {**BASIS, "matcher_revision": "3" * 64}


# -- what Core would answer --------------------------------------------------

def term_report(source: str, target: str, *, basis: dict = BASIS, findings: bool = True,
                verdict: str = "needs_review") -> dict:
    """A review-v2 response for exactly these cores, in the shape both the
    document review's workfile check and ``segment_records.compact_result``
    accept."""
    items = []
    start = source.find(TERM) if findings else -1
    if start >= 0:
        at = target.find(CANDIDATE["en"])
        items.append({"id": hashlib.sha256(f"{start}".encode()).hexdigest()[:32],
                      "verdict": verdict, "rule_id": "review.term_pair",
                      "source_span": {"start": start, "end": start + len(TERM), "text": TERM},
                      "target_span": None if at < 0 else {
                          "start": at, "end": at + len(CANDIDATE["en"]), "text": CANDIDATE["en"]},
                      "candidates": [{"zh": CANDIDATE["zh"], "en": CANDIDATE["en"],
                                      "category": CANDIDATE["category"], "sources": [],
                                      "candidate_id": CANDIDATE["candidate_id"]}],
                      "candidates_truncated": False})
    return {"request_id": "term", "source_revision": sr.content_hash(source),
            "target_revision": sr.content_hash(target), "rule_version": "review-v2",
            "matcher_revision": basis["matcher_revision"], "dictionary": dict(basis["dictionary"]),
            "coverage": {"evaluated": len(items),
                         "not_evaluated": sum(1 for item in items if item["verdict"] == "not_evaluated"),
                         "rules": list(sr.COVERAGE_RULES)},
            "findings": items, "truncated": False}


def semantic_report(source: str, target: str) -> dict:
    """A complete semantic-review-v1 answer about exactly these cores."""
    return {"request_id": "semantic", "review_version": semantic.REVIEW_VERSION,
            "source_revision": semantic.text_revision(source),
            "target_revision": semantic.text_revision(target),
            "term_basis": {"dictionary_revision": "1" * 64, "matcher_revision": "2" * 64},
            "status": "complete", "status_reason": None, "dropped_unanchored": 0,
            "checked": list(semantic.CATEGORIES), "issues": [], "truncated": False,
            "truncated_reason": None, "omitted_issues": 0}


class TranslationResult:
    """What ``ApiClient.translate`` returns, as far as a run reads it."""

    def __init__(self, text: str, direction: str = "en") -> None:
        self.text, self.direction = text, direction


def manuscript(sizes=(900, 900, 900), words: dict | None = None) -> dict:
    """A long manuscript (either side over 2,000 scalars): one ready pair per
    paragraph, the same fixture shape ``segment_records`` tests use."""
    words = words or {}
    def paragraph(index: int, size: int) -> str:
        head = f"段{index:03d}{words.get(index, '')}"
        return head + "文" * (size - len(head))
    return {"source": "\n\n".join(paragraph(i, n) for i, n in enumerate(sizes)),
            "target": "\n\n".join(f"Paragraph {i:03d} ".ljust(400, "x") for i in range(len(sizes))),
            "direction": "en", "alignments": None, "choices": [], "history": []}


SOURCE = "\n\n".join(f"{name}段。" * 400 for name in "甲乙丙丁")
PIECES = segment_text(SOURCE, SEGMENT_LIMIT)
CORES = [SOURCE[piece.core_start:piece.core_end] for piece in PIECES]


def written(count: int) -> str:
    """What a translation run writes for its first ``count`` pieces."""
    return "".join(SOURCE[p.start:p.core_start] + f"[{SOURCE[p.core_start:p.core_end]}]" + SOURCE[p.core_end:p.end]
                   for p in PIECES[:count])


# -- the two stand-ins -------------------------------------------------------

class FakeClient:
    """The four async calls a run makes, answering from a script.

    ``fail`` queues answers per method: an exception raises, ``None`` succeeds.
    ``hold`` maps a method to ``(call number, event)`` and holds that call and
    every later one until the test releases it, which is how a cancellation or a
    superseded generation is made deterministic.
    """

    def __init__(self, *, capabilities=("semantic-review-v1",)) -> None:
        self.capabilities = frozenset(capabilities)
        self.configured = True
        self.dictionary = None
        self.term = lambda call: term_report(call["source"], call["target"])
        self.semantic = lambda call: semantic_report(call["source"], call["target"])
        self.translation = lambda call: TranslationResult(f"[{call['text']}]")
        self.fail: dict[str, list] = {}
        self.hold: dict[str, tuple[int, asyncio.Event]] = {}
        self.counts: dict[str, int] = {}
        self.review_calls: list[dict] = []
        self.semantic_calls: list[dict] = []
        self.translation_calls: list[dict] = []
        self.target_calls: list[dict] = []
        self.repair_preview_calls: list[dict] = []
        self.targets = lambda call: tr.TargetedReviewResult(
            request_id="targets-1",
            targets_version=tr.TARGETS_VERSION,
            reasons=tr.TARGET_REASONS,
            segments_checked=len(call["segments"]),
            targets=(),
        )
        self.repair_preview = lambda call: None
        self.capability_calls = 0
        self.dictionary_calls = 0

    async def _before(self, name: str) -> None:
        self.counts[name] = self.counts.get(name, 0) + 1
        hold = self.hold.get(name)
        if hold is not None and self.counts[name] >= hold[0]:
            await hold[1].wait()
        queue = self.fail.get(name)
        if queue:
            failure = queue.pop(0)
            if failure is not None:
                raise failure

    async def get_capabilities(self):
        self.capability_calls += 1
        await self._before("get_capabilities")
        return self.capabilities

    async def get_dictionary(self):
        self.dictionary_calls += 1
        await self._before("get_dictionary")
        return self.dictionary

    async def review_pair(self, source, target, direction, *, alignments=None, resolutions=None,
                          resolution_context=None, features=()) -> dict:
        call = {"source": source, "target": target, "direction": direction, "alignments": alignments,
                "resolutions": resolutions, "resolution_context": resolution_context, "features": tuple(features)}
        self.review_calls.append(call)
        await self._before("review_pair")
        return self.term(call)

    async def semantic_review(self, source, target, direction, *, before=None, precedents=None) -> dict:
        call = {"source": source, "target": target, "direction": direction, "before": before,
                "precedents": precedents}
        self.semantic_calls.append(call)
        await self._before("semantic_review")
        return self.semantic(call)

    async def review_targets(self, direction, segments, *, capabilities=None):
        if capabilities is not None and tr.CAPABILITY_TARGETED_REVIEW not in capabilities:
            return None
        call = {"direction": direction, "segments": list(segments), "capabilities": capabilities}
        self.target_calls.append(call)
        await self._before("review_targets")
        return self.targets(call)

    async def review_repair_preview(self, source, target, direction, edit, *, segment_id=None, capabilities=None):
        if capabilities is not None and tr.CAPABILITY_TARGETED_REPAIR not in capabilities:
            return None
        call = {
            "source": source, "target": target, "direction": direction,
            "edit": edit, "segment_id": segment_id, "capabilities": capabilities,
        }
        self.repair_preview_calls.append(call)
        await self._before("review_repair_preview")
        return self.repair_preview(call)

    async def translate_document(self, prepare, receive, *, capabilities_changed, preference=None):
        capabilities_changed(await self.get_capabilities())
        body = await prepare()
        source = body["source"]
        done = {d["start"] for d in body["done"]}
        units = []
        for span in body["scope"]:
            a, b = span["start"], span["end"]
            for piece in segment_text(source[a:b]):
                if a + piece.start not in done:
                    units.append(dict(start=a+piece.start, end=a+piece.end,
                                      core_start=a+piece.core_start, core_end=a+piece.core_end))
        await receive("start", dict(request_id="r", remaining=len(units)))
        for unit in units:
            await receive("unit", unit)
            call = {"text": source[unit["core_start"]:unit["core_end"]], "to": body["to"], "body": body}
            self.translation_calls.append(call)
            await self._before("translate")
            await receive("segment", dict(unit, text=self.translation(call).text, kind="llm"))
        await receive("complete", dict(usage={"model_calls": len(units)}))


class StubHost:
    """``WorkbenchHost`` as a record of what a run asked the view to do."""

    def __init__(self) -> None:
        self.controller: dc.DocumentRunController | None = None
        self.calls: list[str] = []
        self.statuses: list[str] = []
        self.reports: list[dict] = []
        self.review_states: list[tuple[str, str, str | None]] = []
        self.writes: list[tuple[str, tuple]] = []
        self.completed: list[int] = []
        self.unstorable: list[str] = []
        self.precedents = True
        self.segment = None
        self.refuse_write = False
        # What the editor would say its view state is; opaque to the controller.
        self.view = {"side": "target", "source": {}, "target": {}}
        self.editor_states = 0

    def _record(self, name: str) -> None:
        self.calls.append(name)

    def refresh_semantic(self, *, update_controls: bool = False) -> None:
        self._record("refresh_semantic")
        if update_controls:
            self.update_controls()

    def render_structure(self) -> None:
        self._record("render_structure")

    def refresh_segments(self) -> None:
        self._record("refresh_segments")

    def refresh_segments_if_shown(self, changed_index: int | None = None) -> None:
        self._record("refresh_segments_if_shown")

    def update_controls(self) -> None:
        self._record("update_controls")

    def render_semantic_progress(self) -> None:
        self._record("render_semantic_progress")

    def show_segment_term_report(self) -> None:
        self._record("show_segment_term_report")

    def show_term_report(self, report: dict) -> None:
        self.reports.append(report)

    def editor_state(self) -> dict:
        self.editor_states += 1
        return dict(self.view)

    def render_review_state(self) -> None:
        self.review_states.append((self.controller.reviews.review_state, self.controller.reviews.review_detail,
                                   self.controller.reviews.request_id))

    def clear_report(self) -> None:
        self._record("clear_report")

    def report_status(self, text: str) -> None:
        self.statuses.append(text)

    def current_status(self) -> str:
        return self.statuses[-1] if self.statuses else ""

    def report_unstorable_report(self, code: str) -> None:
        self.unstorable.append(code)

    def report_translation_complete(self, mismatched: int, note: str = "") -> None:
        self.completed.append(mismatched)

    def precedents_selected(self) -> bool:
        return self.precedents

    def selected_segment(self):
        return self.segment

    def can_display_target(self, text):
        return not self.refuse_write

    def apply_target_edits(self, document, edits) -> bool:
        if self.refuse_write:
            return False
        changed = document.target
        self.writes.extend((changed, edit) for edit in edits)
        value = self.controller.edits.draft_snapshot()
        value["target"] = changed
        self.controller.edits.apply_edit(value, edits=edits, landing=document)
        return True


def make(client: FakeClient | None = None, payload: dict | None = None) -> tuple[dc.DocumentRunController, FakeClient,
                                                                              StubHost]:
    client = client or FakeClient()
    host = StubHost()
    controller = dc.DocumentRunController(client, host)
    host.controller = controller
    if payload is not None:
        controller.edits.open_document(payload)
    return controller, client, host


async def settle(controller: dc.DocumentRunController, *, limit: int = 2000) -> None:
    """Wait until no run is in flight and its completion callbacks have run."""
    for _ in range(limit):
        running = [task for task in (controller.reviews.task, controller.reviews.semantic_task, controller.translator.translate_task,
                                     controller.reviews.structure_task)
                   if task is not None and not task.done()]
        if running:
            await asyncio.wait(running, timeout=0.05)
            continue
        await asyncio.sleep(0)
        if all(task is None for task in (controller.reviews.task, controller.reviews.semantic_task, controller.translator.translate_task,
                                         controller.reviews.structure_task)):
            return
    raise AssertionError("the controller did not settle")


async def until(predicate, *, limit: int = 2000) -> None:
    for _ in range(limit):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("the expected state never arrived")


def document_draft(source: str = f"Jinhsi {TERM}", target: str = "今汐") -> dict:
    value = empty_workfile()
    value.update(source=source, target=target, direction="en")
    return value


def translation_draft(target: str = "") -> dict:
    value = empty_workfile()
    value.update(source=SOURCE, target=target, direction="en")
    return value


# -- the module is the desktop-free half -------------------------------------

def test_the_controller_module_takes_no_desktop_dependency() -> None:
    module = importlib.import_module("wuwaterm_client.document_controller")
    source = Path(module.__file__).read_text(encoding="utf-8")
    for forbidden in ("PySide6", "QtCore", "QtWidgets", "import httpx", "from .api import", "keyring"):
        assert forbidden not in source, f"{forbidden} leaked into the controller"


def test_importing_the_controller_loads_no_desktop_or_http_module() -> None:
    """The pure CI job has neither installed; this also holds where they are."""
    program = (
        "import sys\n"
        "import wuwaterm_client.document_controller\n"
        "loaded = {name.split('.')[0] for name in sys.modules}\n"
        "raise SystemExit(1 if loaded & {'PySide6', 'httpx', 'keyring'} else 0)\n"
    )
    src = str(Path(__file__).resolve().parents[1] / "src")
    completed = subprocess.run([sys.executable, "-c", program],
                               env={**os.environ, "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")},
                               capture_output=True, text=True, timeout=60)
    assert completed.returncode == 0, completed.stderr


# -- the document review -----------------------------------------------------

def test_a_document_review_commits_its_report_snapshot_and_phase() -> None:
    async def scenario() -> None:
        client = FakeClient(capabilities=())
        controller, client, host = make(client, document_draft(source="Jinhsi"))
        initial = controller.edits.document_revision

        controller.reviews.start_review()
        assert controller.reviews.review_state == "reviewing" and controller.reviews.task is not None
        await settle(controller)

        assert controller.reviews.review_state == "current" and controller.reviews.request_id == "term"
        assert controller.reviews.term_mode == "document"
        # The report, its snapshot and the document revision are committed once.
        assert len(controller.edits.payload["history"]) == 1
        assert controller.edits.payload["history"][0]["report"] == host.reports[-1]
        assert controller.edits.trusted_snapshots == [controller.edits.payload["history"][0]]
        assert controller.edits.document_revision == initial + 1
        # A short manuscript with no semantic capability runs no segmented review.
        assert controller.reviews.semantic_task is None and client.semantic_calls == []
        assert client.review_calls[0]["source"] == "Jinhsi"
    asyncio.run(scenario())


def test_an_answer_from_a_superseded_generation_is_ignored() -> None:
    async def scenario() -> None:
        controller, client, host = make(FakeClient(capabilities=()), document_draft())
        initial = controller.edits.document_revision
        controller.reviews.generation = 7  # a newer run owns the document now

        await controller.reviews.run_review(6, "Jinhsi", "今汐", "en", None)

        assert controller.reviews.review_state == "none", "the stale run must not report a phase"
        assert controller.edits.payload["history"] == [] and controller.edits.document_revision == initial
        assert host.reports == [] and controller.edits.trusted_snapshots == []
    asyncio.run(scenario())


def test_cancelling_a_document_review_keeps_the_draft_and_says_cancelled() -> None:
    async def scenario() -> None:
        client = FakeClient(capabilities=())
        gate = asyncio.Event()
        client.hold["review_pair"] = (1, gate)
        controller, client, host = make(client, document_draft())
        initial = controller.edits.document_revision
        before = dict(controller.edits.payload)

        controller.reviews.start_review()
        await until(lambda: client.review_calls)
        controller.cancel_review()
        gate.set()
        await settle(controller)

        assert controller.reviews.review_state == "cancelled"
        assert controller.edits.payload == before and controller.edits.document_revision == initial
        assert host.reports == []
        # A cancelled review is still a review that was asked for once.
        assert len(client.review_calls) == 1
    asyncio.run(scenario())


# -- the segmented term and semantic run -------------------------------------

async def long_run(client: FakeClient, payload: dict) -> tuple[dc.DocumentRunController, FakeClient, StubHost]:
    controller, client, host = make(client, payload)
    controller.reviews.start_review()
    await settle(controller)
    return controller, client, host


@pytest.mark.parametrize("side", ["source", "target"])
def test_manual_split_uses_native_hashes_for_oversized_cores(side: str) -> None:
    payload = dict(empty_workfile(), source="甲" * SEGMENT_LIMIT, target="a" * SEGMENT_LIMIT)
    payload[side] += "x" * 300
    controller, _, _ = make(payload=payload)
    edits = controller.edits
    assert [p.status for p in edits.current_pairs()] == ["needs_manual_split"]
    record, = edits.records(None)
    assert record["source_hash"] == sr.content_hash(payload["source"])
    assert record["target_hash"] == sr.content_hash(payload["target"])


def test_a_long_manuscript_probes_the_basis_then_reviews_every_segment() -> None:
    async def scenario() -> None:
        controller, client, host = await long_run(FakeClient(), manuscript(words={0: TERM}))

        assert controller.reviews.term_mode == "segments" and controller.reviews.semantic_state == "done"
        assert controller.reviews.term_basis == BASIS
        statuses = [record["status"] for record in controller.edits.payload["segments"]]
        assert statuses == ["done", "done", "done"]
        # One term check per segment, all after the first response supplied the basis.
        assert len(client.review_calls) == 3
        assert all(call["resolutions"] is None for call in client.review_calls)
        assert [call["source"] for call in client.semantic_calls] == [
            controller.edits.payload["source"][a:b] for a, b in
            [(record["source_start"], record["source_end"]) for record in controller.edits.payload["segments"]]]
        # One snapshot of this run, holding all three segments.
        snapshot, = controller.reviews.file_payload()["semantic_history"]
        assert len(snapshot["segments"]) == 3
        assert controller.session.failures == {}
        assert host.reports == []
    asyncio.run(scenario())


def test_inserting_a_copy_during_review_saves_the_current_segment_numbers(monkeypatch):
    from wuwaterm_client import manuscript as files

    async def scenario():
        client = FakeClient()
        gate = asyncio.Event()
        client.hold["semantic_review"] = (2, gate)
        controller, _, _ = make(client, {**empty_workfile(), **manuscript((1060, 1060, 1060))})
        edits = controller.edits
        # A partial run is already saveable. No speculative round-trips
        # through the writer for each result or on final completion.
        with monkeypatch.context() as guard:
            guard.setattr(files, "_encode_v8_workfile", lambda *_, **__: pytest.fail("unexpected file write"))
            controller.reviews.start_review()
            await until(lambda: len(client.semantic_calls) == 2)
            first = controller.reviews.file_payload()["semantic_history"][-1]
            assert [s["segment_index"] for s in first["segments"]] == [0]
            for side in ("source", "target"):
                text = edits.payload[side]
                prefix = text.split("\n\n", 1)[0] + "\n\n"
                edits.edit_text(side, prefix + text, edit=(0, 0, len(prefix)))
            gate.set()
            await settle(controller)
        assert len(client.semantic_calls) == 3
        assert [s["segment_index"] for s in first["segments"]] == [0]
        saved = files.parse_workfile(files.serialize_workfile(controller.reviews.file_payload()))
        history, = saved["semantic_history"]
        assert [s["segment_index"] for s in history["segments"]] == [1, 2, 3]
        for item in history["segments"]:
            pair = edits.current_pairs()[item["segment_index"]]
            assert (item["source_start"], item["target_start"]) == (pair.source.core_start, pair.target.core_start)

        # The same edits after the final reply must not need another model
        # response to move the saved checks. Re-pasting an erased occurrence
        # leaves the two untouched checks in place.
        def numbers():
            payload = controller.reviews.file_payload()
            checked = files.parse_workfile(files.serialize_workfile(payload))["semantic_history"][-1]
            return [s["segment_index"] for s in checked["segments"]]

        for side in ("source", "target"):
            text = edits.payload[side]
            prefix = text.split("\n\n", 1)[0] + "\n\n"
            edits.edit_text(side, prefix + text, edit=(0, 0, len(prefix)))
        assert numbers() == [2, 3, 4]
        text = edits.payload["target"]
        a, b = 2 * len(prefix), 3 * len(prefix)
        edits.edit_text("target", text[:a] + text[b:], edit=(a, b, 0))
        edits.edit_text("target", text, edit=(a, a, b - a))
        assert numbers() == [3, 4]
        assert len(client.semantic_calls) == 3

    asyncio.run(scenario())


def test_a_reopened_manuscript_probes_the_live_basis_once_and_sends_no_term_rechecks() -> None:
    async def scenario() -> None:
        first, _client, _host = await long_run(FakeClient(), manuscript(words={0: TERM}))
        saved = first.edits.payload

        # Reopened: the records are saved, but this session has no basis yet.
        controller, client, host = await long_run(FakeClient(), saved)

        assert controller.reviews.term_basis == BASIS
        # Exactly one term request: the probe for the first segment. Nothing
        # saved is current before that answer.
        assert len(client.review_calls) == 1
        assert client.review_calls[0]["resolutions"] is None
        # The other segments needed no term check at all, only their semantics.
        assert len(client.semantic_calls) == 3
        assert [record["status"] for record in controller.edits.payload["segments"]] == ["done", "done", "done"]
    asyncio.run(scenario())


def test_a_rejected_request_with_resolutions_falls_back_once_without_them() -> None:
    async def scenario() -> None:
        payload = manuscript(words={0: TERM})
        first = (await long_run(FakeClient(), payload))[0]
        # The owner confirms the only candidate, so the next check carries a resolution.
        record = first.edits.payload["segments"][0]
        finding = record["result"]["findings"][0]
        start, end = finding["source"]
        first.edits.put_parts(sr.choose(first.edits.payload, 0, start, end, sr.OFFICIAL_PAIR,
                                  CANDIDATE["candidate_id"]))
        assert first.edits.payload["segments"][0]["status"] == "stale"
        saved = first.edits.payload

        client = FakeClient()
        # Core refuses the resolutions once; the fallback (no resolutions) succeeds.
        refusals = [ClientError("invalid_request")]
        client.fail["review_pair"] = refusals
        controller, client, host = make(client, saved)
        controller.reviews.term_basis = BASIS
        controller.reviews.start_review()
        await settle(controller)

        assert len(client.review_calls) == 3, client.review_calls
        assert client.review_calls[0]["resolutions"]
        assert client.review_calls[1]["resolutions"] is None, "the fallback carries no resolutions"
        assert client.review_calls[2]["resolutions"], "the kept choice goes out once more"
        assert controller.edits.payload["segments"][0]["status"] == "done"
    asyncio.run(scenario())


def test_a_fatal_code_stops_the_run_where_it_happened() -> None:
    async def scenario() -> None:
        client = FakeClient()
        client.fail["review_pair"] = [ClientError("forbidden")]
        controller, client, _host = await long_run(client, manuscript(words={0: TERM}))

        assert controller.reviews.semantic_state == "error"
        assert controller.reviews.semantic_detail == ClientError("forbidden").message
        assert len(client.review_calls) == 1, "nothing else may be asked after a fatal code"
        assert all(record["status"] == "pending" for record in controller.edits.payload["segments"] if record["result"] is None)
    asyncio.run(scenario())


def test_the_same_failure_twice_is_the_service_so_the_run_stops() -> None:
    async def scenario() -> None:
        client = FakeClient()
        client.fail["review_pair"] = [ClientError("internal"), ClientError("internal")]
        controller, client, _host = await long_run(client, manuscript(words={0: TERM}))

        assert controller.reviews.semantic_state == "error"
        assert len(client.review_calls) == 2, "the streak stops at two, not three"
        failures = list(controller.session.failures.values())
        assert failures == ["failed", "failed"]
    asyncio.run(scenario())


@pytest.mark.parametrize("code", ["rate_limited", "llm_budget_exhausted"])
def test_a_quota_answer_pauses_the_run_and_keeps_what_it_has(code: str) -> None:
    async def scenario() -> None:
        client = FakeClient()
        client.fail["review_pair"] = [None, ClientError(code)]
        controller, client, _host = await long_run(client, manuscript(words={0: TERM}))

        assert controller.reviews.semantic_state == "quota"
        records = controller.edits.payload["segments"]
        assert records[0]["status"] == "done", "the segment that finished is still finished"
        assert records[0]["result"] is not None
        assert len(client.semantic_calls) == 1, "one segment was fully reviewed"
    asyncio.run(scenario())


def test_cancelling_mid_segment_keeps_the_stored_results_and_stops_the_loop() -> None:
    async def scenario() -> None:
        client = FakeClient()
        gate = asyncio.Event()
        client.hold["semantic_review"] = (1, gate)
        controller, client, host = make(client, manuscript(words={0: TERM}))
        controller.reviews.start_review()
        await until(lambda: client.semantic_calls)

        controller.cancel_review()
        assert controller.reviews.semantic_state == "paused"
        gate.set()
        await settle(controller)

        # The first segment's term result is committed; its semantic answer never is.
        assert controller.edits.payload["segments"][0]["status"] == "done"
        assert controller.edits.payload["segments"][1]["result"] is None
        assert len(client.semantic_calls) == 1
        assert controller.edits.payload["semantic_history"] == []
        assert "refresh_semantic" in host.calls and "update_controls" in host.calls
    asyncio.run(scenario())


# -- one translation run -----------------------------------------------------

@pytest.mark.parametrize("echo", [False, True])
def test_a_whole_manuscript_run_writes_every_piece_as_one_edit(echo: bool) -> None:
    async def scenario() -> None:
        controller, client, host = make(FakeClient(), translation_draft())

        # The default test double only adds brackets. Punctuation alone
        # should leave a long returned passage available for review.
        if not echo:
            client.translation = lambda call: TranslationResult(f"[{call['text'].replace('段', 'P')}]")
        controller.translator.start_translation()
        assert controller.translator.translate_state == "waiting"
        await settle(controller)

        assert [call["text"] for call in client.translation_calls] == CORES
        expected = written(4) if echo else written(4).replace("段", "P")
        assert controller.edits.payload["target"] == expected
        assert len(host.writes) == 4
        assert len(controller.edits.history.undo) == 1
        assert controller.translator.translate_state == "idle" and controller.translator.translate_run is None
        assert bool(controller.edits.ownership.info.get("unchanged")) == echo
        assert host.completed == ([] if echo else [0])
    asyncio.run(scenario())


def test_pausing_keeps_the_finished_pieces_and_the_next_press_resumes_there() -> None:
    async def scenario() -> None:
        client = FakeClient()
        gate = asyncio.Event()
        client.hold["translate"] = (2, gate)
        controller, client, host = make(client, translation_draft())

        controller.translator.start_translation()
        await until(lambda: len(client.translation_calls) == 2)  # the second piece is held
        controller.cancel_review()  # the cancel button while a translation runs

        # What finished is written at once, as one edit.
        assert controller.edits.payload["target"] == written(1)
        assert controller.translator.translate_state == "paused"
        run = controller.translator.resumable()
        assert run is not None and run.done == 1

        gate.set()
        controller.translator.start_translation()
        await settle(controller)

        # The resumed run asks for the held piece again and finishes the rest.
        assert [call["text"] for call in client.translation_calls] == CORES[:2] + CORES[1:]
        assert controller.edits.payload["target"] == written(4)
        assert len(host.writes) == 4
    asyncio.run(scenario())


def test_a_hard_stop_rejects_the_answer_of_the_abandoned_run() -> None:
    async def scenario() -> None:
        client = FakeClient()
        gate = asyncio.Event()
        client.hold["translate"] = (1, gate)
        controller, client, host = make(client, translation_draft())

        controller.translator.start_translation()
        await until(lambda: client.translation_calls)
        controller.translator.stop_translation()
        gate.set()
        await settle(controller)

        assert controller.edits.payload["target"] == "", "nothing the stopped run asked for is written"
        assert controller.translator.translate_state == "idle" and controller.translator.translate_run is None
        assert host.writes == []
    asyncio.run(scenario())


def test_an_editor_that_cannot_show_the_result_writes_nothing() -> None:
    async def scenario() -> None:
        controller, client, host = make(FakeClient(), translation_draft())
        host.refuse_write = True

        controller.translator.start_translation()
        await settle(controller)

        assert controller.edits.payload["target"] == ""
        assert controller.translator.translate_state == "idle"
        assert host.statuses[-1] == strings.MANUSCRIPT_EDIT_REJECTED
    asyncio.run(scenario())


def test_a_translation_refreshes_the_segment_rows_it_makes_stale() -> None:
    """The rows carry the run's own pairing verdict, so the list is rebuilt when
    a run starts and when it stops - including a stop that writes nothing, which
    is the case nothing else would rebuild."""
    async def scenario() -> None:
        controller, client, host = make(FakeClient(), translation_draft())
        host.calls.clear()
        controller.translator.start_translation()
        assert "refresh_segments_if_shown" in host.calls
        await settle(controller)
        assert host.calls.count("refresh_segments_if_shown") >= 2

        gate = asyncio.Event()
        client.hold["translate"] = (1, gate)
        controller, client, host = make(client, translation_draft())
        controller.translator.start_translation()
        await until(lambda: client.translation_calls)
        host.calls.clear()
        controller.cancel_review()
        assert controller.edits.payload["target"] == "", "nothing finished, so nothing was written"
        assert "refresh_segments_if_shown" in host.calls
        gate.set()
        await settle(controller)
    asyncio.run(scenario())


# -- the typed client boundary ----------------------------------------------

def test_the_client_protocol_names_exactly_the_calls_the_runs_make() -> None:
    """A run asks for these six things and nothing else, so the protocol must
    not grow into a second client: a wider one would not be ``ApiClient``.

    ``get_dictionary`` is ``GET /v1/dictionary`` (``dictionary-identity-v1``),
    which the reuse decision needs before any review has run in this session.
    """
    declared = {name for name in dir(dc.WorkbenchApiClient) if not name.startswith("_")}
    assert declared == {
        "get_capabilities",
        "get_dictionary",
        "review_pair",
        "review_repair_preview",
        "review_targets",
        "semantic_review",
        "translate_document",
    }


def test_the_workbench_accepts_a_client_and_a_host_that_conform() -> None:
    """Structural, as the protocol is: the stand-ins here are what the runs use."""
    assert isinstance(FakeClient(), dc.WorkbenchApiClient)
    assert isinstance(StubHost(), dc.WorkbenchHost)
    assert not isinstance(object(), dc.WorkbenchApiClient)


def test_the_controller_takes_the_typed_client_not_any() -> None:
    hints = typing.get_type_hints(dc.DocumentRunController.__init__)
    assert hints["api_client"] is dc.WorkbenchApiClient
    assert hints["host"] is dc.WorkbenchHost


def test_the_client_calls_name_the_wire_shapes_they_answer_with() -> None:
    """The types are documentation of the boundary; the checks stay runtime."""
    hints = typing.get_type_hints(dc.WorkbenchApiClient.review_pair)
    assert hints["return"] is ReviewReport
    assert typing.get_type_hints(dc.WorkbenchApiClient.semantic_review)["return"] is semantic.SemanticReviewReport
    assert typing.get_type_hints(dc.WorkbenchApiClient.review_targets)["return"] == tr.TargetedReviewResult | None
    assert typing.get_type_hints(dc.WorkbenchApiClient.review_repair_preview)["return"] == tr.TargetedRepairPreviewResult | None
    assert typing.get_type_hints(dc.WorkbenchApiClient.translate_document)["return"] is type(None)
    assert typing.get_type_hints(dc.WorkbenchApiClient.get_dictionary)["return"] == dc.DictionaryIdentity | None
    # The same shapes annotate the commits, so the boundary is typed end to end.
    assert typing.get_type_hints(dc.ReviewCoordinator.store_semantic)["report"] is semantic.SemanticReviewReport
    assert typing.get_type_hints(dc.WorkbenchHost.show_term_report)["report"] is ReviewReport


def test_the_output_types_do_not_replace_runtime_validation() -> None:
    """An annotation accepts anything; the validators still refuse a body that
    is not this service's answer for the exact text that was sent."""
    from wuwaterm_client.manuscript import valid_report
    source, target = "Jinhsi 椿", "今汐"
    start = source.index(TERM)
    good = {"request_id": "req", "source_revision": sr.content_hash(source),
            "target_revision": sr.content_hash(target), "rule_version": "review-v2",
            "matcher_revision": "2" * 64,
            "dictionary": {"schema_version": "s", "source_commit": "c", "term_count": 0, "revision": "1" * 64},
            "coverage": {"evaluated": 0, "not_evaluated": 0, "rules": []},
            "findings": [{"id": f"{start}:{start + len(TERM)}:{TERM}", "rule_id": "review.term_pair",
                          "verdict": "needs_review",
                          "source_span": {"start": start, "end": start + len(TERM), "text": TERM},
                          "target_span": None, "candidates_truncated": False,
                          "candidates": [{**CANDIDATE, "sources": []}]}],
            "truncated": False}
    assert valid_report(good, source, target, v4=True)
    # Same type, wrong facts: the whole point of the runtime check.
    wrong_span = {**good, "findings": [{**good["findings"][0],
                                       "target_span": {"start": 0, "end": 1, "text": "x"}}]}
    assert not valid_report(wrong_span, source, target, v4=True)
    assert not valid_report({key: value for key, value in good.items() if key != "request_id"},
                            source, target, v4=True)
    answer = semantic_report(source, target)
    assert semantic.valid_semantic_report(answer, source, target)
    assert not semantic.valid_semantic_report(answer, source + "x", target)


# -- the command module is the desktop-free half ---------------------------

def test_the_command_module_takes_no_desktop_dependency() -> None:
    module = importlib.import_module("wuwaterm_client.document_edits")
    source = Path(module.__file__).read_text(encoding="utf-8")
    for forbidden in ("PySide6", "QtCore", "QtWidgets", "import httpx", "from .api import", "keyring"):
        assert forbidden not in source, f"{forbidden} leaked into the command module"


def test_importing_the_commands_loads_no_desktop_or_http_module() -> None:
    program = (
        "import sys\n"
        "import wuwaterm_client.document_edits\n"
        "loaded = {name.split('.')[0] for name in sys.modules}\n"
        "raise SystemExit(1 if loaded & {'PySide6', 'httpx', 'keyring'} else 0)\n"
    )
    src = str(Path(__file__).resolve().parents[1] / "src")
    completed = subprocess.run([sys.executable, "-c", program],
                               env={**os.environ, "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")},
                               capture_output=True, text=True, timeout=60)
    assert completed.returncode == 0, completed.stderr


# -- document edits and the undo history -----------------------------------

def test_an_edit_commits_as_one_step_and_undo_and_redo_restore_it_with_the_view() -> None:
    controller, client, host = make(FakeClient(capabilities=()), document_draft())
    initial = controller.edits.document_revision
    host.view = {"side": "target", "source": {"row": 1}, "target": {"row": 2}}

    outcome = controller.edits.apply_edit({"target": "今汐 "}, edits=[("target", 2, 2, 1)])

    assert outcome.committed and outcome.review_inputs_changed
    assert controller.edits.payload["target"] == "今汐 "
    assert controller.edits.can_undo() and not controller.edits.can_redo()
    assert controller.edits.document_revision == initial + 1
    assert controller.edits.history.undo[-1].view == host.view, "the step keeps the host's own view state"

    host.view = {"side": "source", "source": {"row": 9}, "target": {"row": 9}}
    undone = controller.undo()
    assert controller.edits.document_revision == initial + 2

    assert undone.entry.view == {"side": "target", "source": {"row": 1}, "target": {"row": 2}}
    assert controller.edits.payload["target"] == "今汐"
    assert controller.edits.can_undo() is False and controller.edits.can_redo()
    # Redo records where the owner is now, not where the undone step was.
    redone = controller.redo()
    assert controller.edits.document_revision == initial + 3
    assert redone is not None and controller.edits.payload["target"] == "今汐 "
    assert controller.edits.history.undo[-1].view == {"side": "source", "source": {"row": 9}, "target": {"row": 9}}


def test_an_unchanged_draft_is_not_a_step() -> None:
    controller, _client, _host = make(FakeClient(capabilities=()), document_draft())
    initial = controller.edits.document_revision

    outcome = controller.edits.apply_edit(controller.edits.draft_snapshot())

    assert not outcome.committed and not controller.edits.can_undo()
    assert controller.edits.document_revision == initial


def test_a_direction_change_drops_the_other_directions_results() -> None:
    async def scenario() -> None:
        controller, _client, _host = await decision_scene()
        assert controller.session.results
        value = controller.edits.draft_snapshot()
        value["direction"] = "zh"

        outcome = controller.edits.apply_edit(value)

        assert outcome.committed and outcome.semantic_cleared
        assert controller.session.results == [], "results belong to one direction"
    asyncio.run(scenario())


def test_a_new_document_clears_the_history() -> None:
    controller, _client, _host = make(FakeClient(capabilities=()), document_draft())
    value = controller.edits.draft_snapshot()
    value["target"] = "别的"
    controller.edits.apply_edit(value)
    assert controller.edits.can_undo()

    controller.edits.clear_history()

    assert not controller.edits.can_undo() and not controller.edits.can_redo()


# -- term choices -----------------------------------------------------------

async def term_scene() -> tuple[dc.DocumentRunController, FakeClient, StubHost]:
    """A long manuscript whose first segment has one term finding, reviewed."""
    return await long_run(FakeClient(), manuscript(words={0: TERM}))


def first_finding(controller: dc.DocumentRunController) -> tuple[int, int, int]:
    record = controller.edits.payload["segments"][0]
    finding = record["result"]["findings"][0]
    return (0, *finding["source"])


def choices(controller: dc.DocumentRunController) -> list:
    return controller.edits.payload["segments"][0]["choices"]


def test_choosing_an_official_term_is_a_command_with_an_undo_step() -> None:
    async def scenario() -> None:
        controller, _client, _host = await term_scene()
        index, start, end = first_finding(controller)

        outcome = controller.edits.choose_term(index, start, end, sr.OFFICIAL_PAIR, CANDIDATE["candidate_id"])

        assert outcome.committed and outcome.changed
        choice = choices(controller)[0]
        assert (choice["choice"], choice["confirmed"]) == (sr.OFFICIAL_PAIR, True)
        assert choice["candidate"]["candidate_id"] == CANDIDATE["candidate_id"]
        assert controller.edits.payload["segments"][0]["status"] == "stale", "a changed confirmed choice is stale"

        controller.undo()
        assert choices(controller) == [] and controller.edits.payload["segments"][0]["status"] == "done"
        controller.redo()
        assert len(choices(controller)) == 1
    asyncio.run(scenario())


def test_profile_edits_preserve_the_checked_segment_and_its_term_choice() -> None:
    async def scenario() -> None:
        controller, _client, _host = await term_scene()
        edits = controller.edits
        index, start, end = first_finding(controller)
        assert edits.choose_term(index, start, end, sr.NOT_A_TERM).committed
        checked = edits.payload["segments"]
        profile = {"name": "今汐", "rendering": "Jinhsi", "pronoun": "she", "address": ""}
        assert edits.apply_edit({"entity_profiles": [profile]}).committed
        profile["rendering"] = "later edit in the dialog"
        assert edits.payload["segments"] is checked
        assert edits.payload["entity_profiles"][0]["rendering"] == "Jinhsi"
        controller.undo()
        assert edits.payload["entity_profiles"] == []
        assert choices(controller)[0]["choice"] == sr.NOT_A_TERM
        controller.redo()
        assert choices(controller)[0]["choice"] == sr.NOT_A_TERM
        assert edits.payload["entity_profiles"][0]["rendering"] == "Jinhsi"
    asyncio.run(scenario())


def test_choosing_not_a_term_and_taking_the_choice_back_again() -> None:
    async def scenario() -> None:
        controller, _client, _host = await term_scene()
        index, start, end = first_finding(controller)

        controller.edits.choose_term(index, start, end, sr.NOT_A_TERM)
        assert choices(controller)[0]["choice"] == sr.NOT_A_TERM

        outcome = controller.edits.unchoose_term(index, start, end)

        assert outcome.committed
        assert choices(controller) == []
    asyncio.run(scenario())


def test_a_choice_the_records_refuse_commits_nothing() -> None:
    async def scenario() -> None:
        controller, _client, _host = await term_scene()
        index, start, end = first_finding(controller)

        # A candidate that is not this finding's: segment_records refuses it.
        outcome = controller.edits.choose_term(index, start, end, sr.OFFICIAL_PAIR, "0" * 64)

        assert not outcome.committed and outcome.reason == de.REASON_FAILED
        assert choices(controller) == [] and not controller.edits.can_undo()
    asyncio.run(scenario())


def test_a_finished_mark_is_one_step_and_a_second_press_changes_nothing() -> None:
    async def scenario() -> None:
        controller, _client, _host = await term_scene()

        outcome = controller.edits.set_finished(0, True)
        assert outcome.committed and outcome.changed
        assert controller.edits.payload["progress"]["completed"] == [0]

        again = controller.edits.set_finished(0, True)
        assert again.committed and not again.changed, "the records already held that state"

        controller.undo()
        assert controller.edits.payload["progress"]["completed"] == []
    asyncio.run(scenario())


# -- semantic decisions -----------------------------------------------------

GREETS = "拜会"
DECISION_SOURCE = "Jinhsi meets Camellya"
DECISION_TARGET = "今汐 遇见 椿"


def decision_report(source: str, target: str) -> dict:
    """A complete semantic answer with one meaning_shift issue with a suggestion,
    in the shape ``semantic.valid_semantic_report`` accepts for these sides."""
    start = target.index("遇见")
    end = start + len("遇见")
    source_start = source.index("meets")
    return {**semantic_report(source, target), "issues": [{
        "id": hashlib.sha256(b"issue").hexdigest()[:32],
        "fingerprint": hashlib.sha256(b"fingerprint").hexdigest()[:32],
        "category": "meaning_shift", "origin": "model", "confidence": "high",
        "source_span": {"start": source_start, "end": source_start + len("meets"), "text": "meets"},
        "target_span": {"start": start, "end": end, "text": target[start:end]},
        "source_excerpt": "meets", "target_excerpt": target[start:end],
        "rationale": "遇见 is a meeting; the source says a greeting.",
        "suggestion": {"target_span": {"start": start, "end": end, "text": target[start:end]},
                       "replacement": GREETS, "term_effect": "none"},
        "suggestion_withheld": None, "alternatives": [],
    }]}


async def decision_scene() -> tuple[dc.DocumentRunController, FakeClient, StubHost]:
    client = FakeClient()
    client.semantic = lambda call: decision_report(call["source"], call["target"])
    controller, client, host = make(client, document_draft(source=DECISION_SOURCE, target=DECISION_TARGET))
    controller.reviews.start_review()
    await settle(controller)
    return controller, client, host


def only_issue(controller: dc.DocumentRunController) -> sessions.LiveIssue:
    issues = controller.session.issues()
    assert len(issues) == 1
    return issues[0]


def test_accepting_an_issue_is_a_domain_command_with_an_undo_step() -> None:
    async def scenario() -> None:
        controller, _client, _host = await decision_scene()
        issue = only_issue(controller)
        accepted = DECISION_TARGET.replace("遇见", GREETS)
        assert controller.reviews.issue_state(issue) == "pending"
        assert controller.reviews.can_accept(issue) and controller.reviews.can_adjust(issue) and controller.reviews.can_ignore(issue)

        outcome = controller.reviews.accept_issue(issue, can_display=lambda text: True)

        assert outcome.committed and outcome.changed
        assert controller.edits.payload["target"] == accepted
        assert [d["decision"] for d in controller.edits.payload["semantic_decisions"]] == ["accepted"]
        decision = controller.edits.payload["semantic_decisions"][0]
        assert decision["applied_text"] == GREETS
        assert decision["target_revision"] == semantic.text_revision(DECISION_TARGET)
        assert controller.reviews.issue_state(issue) == "accepted"
        assert not controller.reviews.can_accept(issue) and not controller.reviews.can_ignore(issue)

        controller.undo()
        assert controller.edits.payload["target"] == DECISION_TARGET
        assert controller.edits.decisions() == []
        assert controller.reviews.file_payload()["semantic_decisions"] == []
        controller.redo()
        assert controller.edits.payload["target"] == accepted
    asyncio.run(scenario())


def test_ignoring_an_issue_records_the_decision_without_touching_the_text() -> None:
    async def scenario() -> None:
        controller, _client, _host = await decision_scene()
        issue = only_issue(controller)

        outcome = controller.reviews.ignore_issue(issue)

        assert outcome.committed
        assert controller.edits.payload["target"] == DECISION_TARGET
        assert [d["decision"] for d in controller.edits.payload["semantic_decisions"]] == ["ignored"]
        assert controller.reviews.issue_state(issue) == "ignored"
        assert not controller.reviews.can_ignore(issue), "a decision already made is not decided again"
        assert not controller.reviews.ignore_issue(issue).committed
        assert not controller.reviews.accept_issue(issue, can_display=bool).committed
        assert controller.edits.payload["target"] == DECISION_TARGET
        assert not controller.reviews.can_accept(issue)
    asyncio.run(scenario())


def test_repairing_the_same_text_revokes_only_the_obsolete_check_and_undo_restores_it() -> None:
    async def scenario() -> None:
        controller, client, _ = await decision_scene()
        edits, review = controller.edits, controller.reviews
        issue = only_issue(controller)
        assert edits.record_alignment(edits.ownership, "confirm")
        assert not review.can_accept(issue)
        controller.undo()
        assert review.can_accept(issue)
        for action in ("release", "omit", "pending", "align"):
            assert edits.record_alignment(edits.ownership, action, (7, 12), (0, 2))
            assert review.issue_state(issue) == "stale"
            assert not review.can_accept(issue) and not review.can_adjust(issue)
            assert not review.accept_issue(issue, can_display=bool).committed
            assert not review.accept_issue(issue, adjusted="改", can_display=bool).committed
            assert edits.payload["target"] == DECISION_TARGET and not edits.decisions()
            controller.undo()
            assert review.can_accept(issue)
        assert review.accept_issue(issue, can_display=bool).committed
        assert edits.payload["target"] == DECISION_TARGET.replace("遇见", GREETS)

    asyncio.run(scenario())


def test_adjusting_an_issue_applies_the_owners_own_replacement() -> None:
    async def scenario() -> None:
        controller, _client, _host = await decision_scene()
        issue = only_issue(controller)

        outcome = controller.reviews.accept_issue(issue, adjusted="碰见", can_display=lambda text: True)

        assert outcome.committed
        assert controller.edits.payload["target"] == DECISION_TARGET.replace("遇见", "碰见")
        assert controller.edits.payload["semantic_decisions"][0]["decision"] == "adjusted"
        assert controller.edits.payload["semantic_decisions"][0]["applied_text"] == "碰见"
    asyncio.run(scenario())


def test_a_decision_the_editor_cannot_display_commits_nothing() -> None:
    async def scenario() -> None:
        controller, _client, _host = await decision_scene()
        issue = only_issue(controller)

        outcome = controller.reviews.accept_issue(issue, can_display=lambda text: False)

        assert not outcome.committed and outcome.reason == de.REASON_REJECTED
        assert controller.edits.payload["target"] == DECISION_TARGET
        assert not controller.edits.can_undo()
    asyncio.run(scenario())


def test_a_decision_whose_span_moved_is_refused_as_stale() -> None:
    async def scenario() -> None:
        controller, _client, _host = await decision_scene()
        issue = only_issue(controller)
        # An edit inside the reported text: the suggestion no longer describes it.
        controller.edits.apply_edit({"target": DECISION_TARGET.replace("遇见", "碰见")})

        assert controller.reviews.issue_state(issue) == "stale"
        assert not controller.reviews.can_accept(issue)
        outcome = controller.reviews.accept_issue(issue, can_display=lambda text: True)

        assert not outcome.committed and outcome.reason == de.REASON_STALE
        assert controller.edits.payload["target"] == DECISION_TARGET.replace("遇见", "碰见")
    asyncio.run(scenario())


def test_localized_decision_splice_preserves_and_shifts_explicit_alignments() -> None:
    async def scenario() -> None:
        p1_s = "First para." + " " + "x" * 980
        p1_t = "Alpha one." + " " + "y" * 980
        s2 = DECISION_SOURCE + " " + "m" * 980
        t2 = DECISION_TARGET + " " + "n" * 980
        source = f"{p1_s}\n\n{s2}"
        target = f"{p1_t}\n\n{t2}"
        p2_s_start = len(p1_s) + 2
        p2_t_start = len(p1_t) + 2
        alignments = [
            {"source": {"start": 0, "end": len(p1_s), "text": p1_s}, "target": {"start": 0, "end": len(p1_t), "text": p1_t}},
            {"source": {"start": p2_s_start, "end": len(source), "text": s2}, "target": {"start": p2_t_start, "end": len(target), "text": t2}},
        ]
        client = FakeClient()
        client.semantic = lambda call: (
            decision_report(call["source"], call["target"])
            if "遇见" in call["target"]
            else semantic_report(call["source"], call["target"])
        )
        controller, _client, _host = make(client, copy_payload_for_alignment_test(source, target, alignments))
        controller.reviews.start_review()
        await settle(controller)
        issue = only_issue(controller)
        outcome = controller.reviews.accept_issue(issue, can_display=lambda text: True)
        assert outcome.committed and outcome.changed
        expected_t2 = t2.replace("遇见", GREETS)
        assert controller.edits.payload["target"] == f"{p1_t}\n\n{expected_t2}"
        assert alignment_rows(controller.edits.ownership)[0]["target"] == {"start": 0, "end": len(p1_t), "text": p1_t}
        assert alignment_rows(controller.edits.ownership)[1]["target"] == {
            "start": p2_t_start,
            "end": p2_t_start + len(expected_t2),
            "text": expected_t2,
        }
        controller.undo()
        assert controller.edits.payload["target"] == target
        assert alignment_rows(controller.edits.ownership)[1]["target"]["text"] == t2

    asyncio.run(scenario())


def copy_payload_for_alignment_test(source: str, target: str, alignments: list[dict] | None) -> dict:
    from wuwaterm_client.manuscript import empty_workfile
    p = empty_workfile()
    p.update(source=source, target=target, direction="en", alignments=alignments)
    return p


def test_batch_resume_reopened_untranslated_partial_prefix_and_retranslate_undo() -> None:
    async def scenario() -> None:
        # 1. Reopened manuscript with 2 explicit untranslated regions: batch translates both sequentially with alignments preserved.
        # Keep each paragraph > 950 scalars so ready pairs stay distinct under segmentation's 1800-scalar merge cap.
        p1 = "甲一。" + "文" * 980
        p2 = "甲二。" + "文" * 980
        p3 = "甲三。" + "文" * 980
        sep = "\n\n"
        source = f"{p1}{sep}{p2}{sep}{p3}"
        target = "A1." + "x" * 980
        s1_end = len(p1)
        s2_start = s1_end + len(sep)
        s2_end = s2_start + len(p2)
        s3_start = s2_end + len(sep)
        s3_end = s3_start + len(p3)
        alignments = [
            {"source": {"start": 0, "end": s1_end, "text": p1}, "target": {"start": 0, "end": len(target), "text": target}},
            {"source": {"start": s2_start, "end": s2_end, "text": p2}, "target": None},
            {"source": {"start": s3_start, "end": s3_end, "text": p3}, "target": None},
        ]
        p = copy_payload_for_alignment_test(source, target, alignments)
        controller, client, host = make(FakeClient(), p)
        assert controller.translator.has_resumable_remainder() is True
        controller.translator.start_translation()
        await settle(controller)
        assert [c["text"] for c in client.translation_calls] == [p2, p3]
        t2 = f"[{p2}]"
        t3 = f"[{p3}]"
        assert controller.edits.payload["target"] == f"{target}\n\n{t2}\n\n{t3}"
        t2_start = len(target) + 2
        t2_end = t2_start + len(t2)
        t3_start = t2_end + 2
        t3_end = t3_start + len(t3)
        assert alignment_rows(controller.edits.ownership) == [
            {"source": {"start": 0, "end": s1_end, "text": p1}, "target": {"start": 0, "end": len(target), "text": target}},
            {"source": {"start": s2_start, "end": s2_end, "text": p2}, "target": {"start": t2_start, "end": t2_end, "text": t2}},
            {"source": {"start": s3_start, "end": s3_end, "text": p3}, "target": {"start": t3_start, "end": t3_end, "text": t3}},
        ]

        # 2. Multi-segment unaligned partial-prefix manuscript sends nothing until the last paragraphs are said to be the
        # missing ones, then translates them with exact separator & before context (including replacing trailing whitespace
        # cleanly), however short the document.
        short_existing = copy_payload_for_alignment_test("  First paragraph.\n\nSecond paragraph.\n", "已有译文", None)
        c_short, cl_short, _ = make(FakeClient(), short_existing)
        assert not c_short.translator.has_resumable_remainder()
        c_short.translator.start_translation()
        await settle(c_short)
        assert not cl_short.translation_calls
        c_short.edits.record_alignment(c_short.edits.ownership, "align", (2, 18), (0, 4))
        c_short.translator.start_translation()
        await settle(c_short)
        assert [c["text"] for c in cl_short.translation_calls] == ["Second paragraph."]
        assert c_short.edits.payload["target"] == "已有译文\n\n[Second paragraph.]\n"

        partial_src = f"{p1}\n\n{p2}\n\n{p3}"
        partial = copy_payload_for_alignment_test(partial_src, "Prefix one.\n", None)
        c2, cl2, _h2 = make(FakeClient(capabilities=(dc.semantic.CAPABILITY_TRANSLATION_CONTEXT,)), partial)
        assert not c2.translator.has_resumable_remainder()
        c2.edits.record_alignment(c2.edits.ownership, "align", (0, len(p1)), (0, len("Prefix one.")))
        c2.translator.start_translation()
        await settle(c2)
        assert [c["text"] for c in cl2.translation_calls] == [p2, p3]
        assert c2.edits.payload["target"] == f"Prefix one.\n\n[{p2}]\n\n[{p3}]"

        # Non-adjacent untranslated regions use the immediate preceding ready pair as before context, not an earlier batch output.
        p4 = "甲四。" + "文" * 980
        non_adj_src = f"{p1}\n\n{p2}\n\n{p3}\n\n{p4}"
        t1_init = "A1." + "x" * 980
        t3_init = "A3." + "z" * 980
        p2_s = len(p1) + 2
        p3_s = p2_s + len(p2) + 2
        p4_s = p3_s + len(p3) + 2
        non_adj_target = f"{t1_init}\n\n{t3_init}"
        non_adj_align = [
            {"source": {"start": 0, "end": len(p1), "text": p1}, "target": {"start": 0, "end": len(t1_init), "text": t1_init}},
            {"source": {"start": p2_s, "end": p2_s + len(p2), "text": p2}, "target": None},
            {"source": {"start": p3_s, "end": p3_s + len(p3), "text": p3}, "target": {"start": len(t1_init) + 2, "end": len(non_adj_target), "text": t3_init}},
            {"source": {"start": p4_s, "end": len(non_adj_src), "text": p4}, "target": None},
        ]
        c_na, cl_na, _ = make(
            FakeClient(capabilities=(dc.semantic.CAPABILITY_TRANSLATION_CONTEXT,)),
            copy_payload_for_alignment_test(non_adj_src, non_adj_target, non_adj_align),
        )
        c_na.translator.start_translation()
        await settle(c_na)

        # Blank-target full write drops stale target:None regions instead of leaving them unfilled.
        stale_blank = copy_payload_for_alignment_test(
            f"{p1}\n\n{p2}", "",
            [
                {"source": {"start": 0, "end": len(p1), "text": p1}, "target": None},
                {"source": {"start": len(p1) + 2, "end": len(p1) + 2 + len(p2), "text": p2}, "target": None},
            ],
        )
        c_sb, _cl_sb, _ = make(FakeClient(), stale_blank)
        c_sb.translator.start_translation()
        await settle(c_sb)
        assert all(row["target"] for row in alignment_rows(c_sb.edits.ownership))

        # 3. Single-segment retranslate of a ready pair updates target & preserves shifted alignments.
        pairs = controller.edits.current_pairs()
        assert len(pairs) == 3
        prior_calls = len(client.translation_calls)
        controller.translator.translate_range(pairs[0].source.core_start, pairs[0].source.core_end)
        assert len(client.translation_calls) == prior_calls
        controller.host.confirm_retranslate_protected = lambda _count: True
        controller.translator.translate_range(pairs[0].source.core_start, pairs[0].source.core_end)
        await settle(controller)
        assert len(client.translation_calls) == prior_calls + 1
        t1 = f"[{p1}]"
        assert controller.edits.payload["target"] == f"{t1}\n\n{t2}\n\n{t3}"
        assert alignment_rows(controller.edits.ownership)[0]["target"]["text"] == t1
        assert alignment_rows(controller.edits.ownership)[1]["target"]["text"] == t2
        assert alignment_rows(controller.edits.ownership)[2]["target"]["text"] == t3
    asyncio.run(scenario())


def test_incremental_translation_skips_trusted_context_matches_and_runs_layer1(tmp_path) -> None:
    from wuwaterm_client import translation_memory as tm

    async def scenario() -> None:
        memory = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: "2026-11-27T00:00:00Z")
        rev = BASIS["dictionary"]["revision"]
        # Keep each paragraph > 950 scalars so ready pairs stay distinct under segmentation's 1800-scalar merge cap.
        original_sources = [f"第{i}段原文内容。" + "文" * 960 for i in range(6)]
        original_targets = [f"Segment {i} target." + "x" * 960 for i in range(6)]
        for i in range(6):
            memory.add(
                original_sources[i],
                original_targets[i],
                "en",
                prev_source=original_sources[i - 1] if i > 0 else None,
                next_source=original_sources[i + 1] if i + 1 < 6 else None,
                origin=tm.TM_ORIGIN_HUMAN,
                terms_db_revision=rev,
            )

        # Case 1: Edit segment 2 -> affects segment 2 (unmatched) and its neighbours 1 & 3 (exact_fresh, not context_exact).
        # Untouched segments 0, 4, 5 remain context_exact_fresh and must incur 0 model calls.
        edited_sources = list(original_sources)
        edited_sources[2] = "第2段已修改的新内容。" + "文" * 960
        client = FakeClient(capabilities=(
            dc.semantic.CAPABILITY_TRANSLATION_CONTEXT,
            structure.CAPABILITY_STRUCTURE_CHECK,
        ))
        host = StubHost()
        draft = empty_workfile()
        draft.update(source="\n\n".join(edited_sources), target="", direction="en")
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(draft)
        controller.reviews.term_basis = dict(BASIS)
        controller.provenance.record_live_review_dictionary(BASIS["dictionary"])

        controller.translator.start_translation()
        await settle(controller)

        # Only segments 1, 2, 3 were sent to the model; 0, 4, 5 had zero model calls.
        assert [c["text"] for c in client.translation_calls] == [
            edited_sources[1], edited_sources[2], edited_sources[3],
        ]
        assert controller.edits.payload["target"] == "\n\n".join([
            original_targets[0],
            f"[{edited_sources[1]}]",
            f"[{edited_sources[2]}]",
            f"[{edited_sources[3]}]",
            original_targets[4],
            original_targets[5],
        ])
        assert controller.edits.payload["alignments"] is None
        rows = controller.edits.ownership.query("memory")
        assert [r["origin"] for r in rows] == ["memory", "machine", "machine", "machine", "memory", "memory"]
        assert [controller.edits.ownership.target[slice(*r["target"])] for r in rows] == [
            original_targets[0],
            f"[{edited_sources[1]}]",
            f"[{edited_sources[2]}]",
            f"[{edited_sources[3]}]",
            original_targets[4],
            original_targets[5],
        ]
        # Layer 1 structure check ran locally (0 HTTP calls) after incremental translation.
        assert controller.reviews.structure.phase == "done"

        summary = controller.translator.last_tm_translation_summary
        assert summary is not None
        assert summary["reused_segments"] == 3
        assert summary["translated_segments"] == 3
        assert summary["total_segments"] == 6
        assert summary["model_calls"] == 3
        assert summary["terms_db_revision"] == rev
        assert summary["l1_triggered"] is True
        # Completion summary precedes final L1 status and never leaks source or target text.
        summary_status = next(s for s in host.statuses if "3/6" in s)
        assert "3/6" in summary_status and "模型调用 3 次" in summary_status
        assert host.statuses[-1] == strings.MANUSCRIPT_L1_CLEAN.format(checked=6)
        for status_entry in host.statuses:
            for secret in (*edited_sources, *original_targets):
                assert secret not in status_entry

        # Case 2: All 6 segments unchanged -> 0 model calls, 100% reused, Layer 1 triggered.
        client2 = FakeClient(capabilities=(structure.CAPABILITY_STRUCTURE_CHECK,))
        host2 = StubHost()
        draft2 = empty_workfile()
        draft2.update(source="\n\n".join(original_sources), target="", direction="en")
        c2 = dc.DocumentRunController(client2, host2, translation_memory=memory)
        host2.controller = c2
        c2.edits.open_document(draft2)
        c2.reviews.term_basis = dict(BASIS)
        c2.provenance.record_live_review_dictionary(BASIS["dictionary"])

        c2.translator.start_translation()
        await settle(c2)

        assert client2.translation_calls == []
        assert c2.edits.payload["target"] == "\n\n".join(original_targets)
        assert c2.reviews.structure.phase == "done"
        assert c2.translator.last_tm_translation_summary["reused_segments"] == 6
        assert c2.translator.last_tm_translation_summary["model_calls"] == 0
        assert any("记忆复用 6/6 段" in s and "模型调用 0 次" in s for s in host2.statuses)
        assert host2.statuses[-1] == strings.MANUSCRIPT_L1_CLEAN.format(checked=6)

        # Case 3: Missing verified terms_db_revision (term_basis=None) -> falls back to original full model path.
        client3 = FakeClient(capabilities=(structure.CAPABILITY_STRUCTURE_CHECK,))
        host3 = StubHost()
        draft3 = empty_workfile()
        draft3.update(source="\n\n".join(original_sources[:2]), target="", direction="en")
        c3 = dc.DocumentRunController(client3, host3, translation_memory=memory)
        host3.controller = c3
        c3.edits.open_document(draft3)
        c3.translator.start_translation()
        await settle(c3)
        assert [c["text"] for c in client3.translation_calls] == original_sources[:2]
        assert c3.translator.last_tm_translation_summary is None

        # Case 4: Homograph Encore! moved to manuscript end (next disappeared -> None) or in new context
        # is never skipped when resuming untranslated segments in an aligned draft.
        story_prev, encore, story_next = "角色剧情台词。", "Encore!", "她露出了微笑。"
        memory.add(encore, "安可！", "en", prev_source=story_prev, next_source=story_next,
                   origin=tm.TM_ORIGIN_HUMAN, terms_db_revision=rev)
        review_intro = "演出评论开场。" + "评" * 960
        review_outro = "观众鼓掌喝彩。" + "赞" * 960
        memory.add(review_outro, "Audience applauds.", "en", prev_source=encore,
                   origin=tm.TM_ORIGIN_HUMAN, terms_db_revision=rev)
        homograph_src = f"{review_intro}\n\n{encore}\n\n{review_outro}"
        intro_target = "Performance review intro." + "x" * 960
        c4_align = [
            {"source": {"start": 0, "end": len(review_intro), "text": review_intro},
             "target": {"start": 0, "end": len(intro_target), "text": intro_target}},
            {"source": {"start": len(review_intro) + 2, "end": len(review_intro) + 2 + len(encore), "text": encore},
             "target": None},
            {"source": {"start": len(homograph_src) - len(review_outro), "end": len(homograph_src), "text": review_outro},
             "target": None},
        ]
        client4 = FakeClient(capabilities=(structure.CAPABILITY_STRUCTURE_CHECK,))
        host4 = StubHost()
        draft4 = empty_workfile()
        draft4.update(source=homograph_src, target=intro_target, direction="en", alignments=c4_align)
        c4 = dc.DocumentRunController(client4, host4, translation_memory=memory)
        host4.controller = c4
        c4.edits.open_document(draft4)
        c4.reviews.term_basis = dict(BASIS)
        c4.provenance.record_live_review_dictionary(BASIS["dictionary"])

        c4.translator.start_translation()
        await settle(c4)
        # review_outro matches context_exact_fresh (skipped, 0 model calls); Encore! is exact_fresh -> sent to model!
        assert [c["text"] for c in client4.translation_calls] == [encore]
        assert c4.translator.last_tm_translation_summary["reused_segments"] == 1
        assert c4.translator.last_tm_translation_summary["translated_segments"] == 1
        assert "Audience applauds." in c4.edits.payload["target"]
        assert f"[{encore}]" in c4.edits.payload["target"]

        # Encore! moved to the end after story_prev (next_source=None) also degrades to exact -> sent to model!
        story_prev_long = story_prev + "剧" * 960
        story_target = "Story intro." + "y" * 960
        end_src = f"{story_prev_long}\n\n{encore}"
        memory.add(encore, "安可！", "en", prev_source=story_prev_long, next_source=story_next,
                   origin=tm.TM_ORIGIN_HUMAN, terms_db_revision=rev)
        c4b_align = [
            {"source": {"start": 0, "end": len(story_prev_long), "text": story_prev_long},
             "target": {"start": 0, "end": len(story_target), "text": story_target}},
            {"source": {"start": len(story_prev_long) + 2, "end": len(end_src), "text": encore}, "target": None},
        ]
        client4b = FakeClient(capabilities=(structure.CAPABILITY_STRUCTURE_CHECK,))
        host4b = StubHost()
        draft4b = empty_workfile()
        draft4b.update(source=end_src, target=story_target, direction="en", alignments=c4b_align)
        c4b = dc.DocumentRunController(client4b, host4b, translation_memory=memory)
        host4b.controller = c4b
        c4b.edits.open_document(draft4b)
        c4b.reviews.term_basis = dict(BASIS)
        c4b.provenance.record_live_review_dictionary(BASIS["dictionary"])
        c4b.translator.start_translation()
        await settle(c4b)
        assert [c["text"] for c in client4b.translation_calls] == [encore]
    asyncio.run(scenario())


def test_incremental_prefill_preserves_middle_segment_review_and_reports_honest_requests(tmp_path) -> None:
    from wuwaterm_client import translation_memory as tm

    async def scenario() -> None:
        memory = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: "2026-11-27T00:00:00Z")
        rev = BASIS["dictionary"]["revision"]

        # 1. Alternating 5-segment manuscript (0, 2, 4 ready with semantic SegmentResult; 1, 3 untranslated).
        # Reverse-order per-segment edits must keep segment 2's SegmentResult valid and aligned.
        sources = [f"段落{i}。" + "文" * 960 for i in range(5)]
        t0 = "Target 0." + "a" * 960
        t2 = "Target 2." + "b" * 960
        t4 = "Target 4." + "c" * 960
        memory.add(sources[1], "TM Target 1.", "en", prev_source=sources[0], next_source=sources[2],
                   origin=tm.TM_ORIGIN_HUMAN, terms_db_revision=rev)
        memory.add(sources[3], "TM Target 3.", "en", prev_source=sources[2], next_source=sources[4],
                   origin=tm.TM_ORIGIN_HUMAN, terms_db_revision=rev)
        full_src = "\n\n".join(sources)
        raw_tgt = f"{t0}\n\n{t2}\n\n{t4}"
        aligns = []
        s_off = 0
        t_map = {0: t0, 2: t2, 4: t4}
        t_off = 0
        for idx, src in enumerate(sources):
            s_span = {"start": s_off, "end": s_off + len(src), "text": src}
            s_off += len(src) + 2
            if idx in t_map:
                t_val = t_map[idx]
                t_span = {"start": t_off, "end": t_off + len(t_val), "text": t_val}
                t_off += len(t_val) + 2
            else:
                t_span = None
            aligns.append({"source": s_span, "target": t_span})

        client = FakeClient(capabilities=(structure.CAPABILITY_STRUCTURE_CHECK,))
        host = StubHost()
        draft = empty_workfile()
        draft.update(source=full_src, target=raw_tgt, direction="en", alignments=aligns)
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(draft)
        controller.reviews.term_basis = dict(BASIS)
        controller.provenance.record_live_review_dictionary(BASIS["dictionary"])

        pairs_before = controller.edits.current_pairs()
        results = []
        for idx, txt in ((0, t0), (2, t2), (4, t4)):
            p = pairs_before[idx]
            res = sessions.SegmentResult(
                sent_source=sources[idx],
                sent_target=txt,
                source_core=(p.source.core_start, p.source.core_end),
                target_core=(p.target.core_start, p.target.core_end),
                report=None,
            )
            controller.session.add(res)
            results.append((res, txt))

        controller.translator.start_translation()
        await settle(controller)

        assert client.translation_calls == []
        assert controller.edits.payload["target"] == f"{t0}\n\nTM Target 1.\n\n{t2}\n\nTM Target 3.\n\n{t4}"
        for res, expected_txt in results:
            assert res.invalid is False
            cs, ce = res.target_core
            assert controller.edits.payload["target"][cs:ce] == expected_txt

        # 2. 3 short segments fitting into 1 packed request (baseline=1), middle hits TM -> actual=2 requests.
        # The service reports actual calls, including repairs.
        short_sources = ["短句甲。", "短句乙。", "短句丙。"]
        memory.add(short_sources[1], "Short B.", "en", prev_source=short_sources[0], next_source=short_sources[2],
                   origin=tm.TM_ORIGIN_HUMAN, terms_db_revision=rev)
        client2 = FakeClient(capabilities=(structure.CAPABILITY_STRUCTURE_CHECK,))
        host2 = StubHost()
        draft2 = empty_workfile()
        draft2.update(source="\n\n".join(short_sources), target="", direction="en")
        c2 = dc.DocumentRunController(client2, host2, translation_memory=memory)
        host2.controller = c2
        c2.edits.open_document(draft2)
        c2.reviews.term_basis = dict(BASIS)
        c2.provenance.record_live_review_dictionary(BASIS["dictionary"])
        c2.translator.start_translation()
        await settle(c2)

        assert [c["text"] for c in client2.translation_calls] == [short_sources[0], short_sources[2]]
        s2 = c2.translator.last_tm_translation_summary
        assert s2["model_calls"] == 2
        no_saving_status = next(st for st in host2.statuses if "模型调用 2 次" in st)
        assert "节省" not in no_saving_status

        # 3. Latest trusted report overrides stale term_basis, and needs_manual_split reminder is preserved.
        new_rev = "9" * 64
        new_report = term_report("甲。", "A.", basis={**BASIS, "dictionary": {**BASIS["dictionary"], "revision": new_rev}})
        oversized = "超长" + "文" * 1850
        p_mid = "可复用短段。"
        p_tail = "末段。"
        memory.add(p_mid, "Reusable middle.", "en", prev_source=oversized, next_source=p_tail,
                   origin=tm.TM_ORIGIN_HUMAN, terms_db_revision=new_rev)
        memory.add(p_tail, "Tail.", "en", prev_source=p_mid, origin=tm.TM_ORIGIN_HUMAN, terms_db_revision=new_rev)
        mixed_src = f"{oversized}\n\n{p_mid}\n\n{p_tail}"
        mixed_tgt = "Long existing."
        mixed_aligns = [
            {"source": {"start": 0, "end": len(oversized), "text": oversized},
             "target": {"start": 0, "end": len(mixed_tgt), "text": mixed_tgt}},
            {"source": {"start": len(oversized) + 2, "end": len(oversized) + 2 + len(p_mid), "text": p_mid},
             "target": None},
            {"source": {"start": len(mixed_src) - len(p_tail), "end": len(mixed_src), "text": p_tail},
             "target": None},
        ]
        client3 = FakeClient(capabilities=())  # offline/no L1 so summary stays as last status
        host3 = StubHost()
        draft3 = empty_workfile()
        draft3.update(source=mixed_src, target=mixed_tgt, direction="en", alignments=mixed_aligns)
        draft3["history"] = [{"source": mixed_src, "target": mixed_tgt, "direction": "en", "report": new_report}]
        c3 = dc.DocumentRunController(client3, host3, translation_memory=memory)
        host3.controller = c3
        c3.edits.open_document(draft3)
        c3.edits.trusted_snapshots.append(copy.deepcopy(draft3["history"][0]))
        c3.reviews.term_basis = dict(BASIS)  # older basis must NOT shadow new_report
        c3.provenance.record_live_review_dictionary(new_report["dictionary"])
        c3.translator.start_translation()
        await settle(c3)

        assert client3.translation_calls == []
        assert c3.translator.last_tm_translation_summary["terms_db_revision"] == new_rev
        assert c3.translator.last_tm_translation_summary["mismatched_segments"] == 1
        assert strings.MANUSCRIPT_TRANSLATE_TM_MISMATCH_NOTE.format(count=1) in host3.statuses[-1]
    asyncio.run(scenario())


def test_tm_summary_counts_actual_calls_with_blank_target_and_explicit_null_alignments(tmp_path) -> None:
    async def scenario() -> None:
        memory = tm.TranslationMemory(tmp_path / "tm.sqlite3")
        s1, s2, s3 = "First line.", "Second line.", "Third line."
        src = f"{s1}\n\n{s2}\n\n{s3}"
        aligns = [
            {"source": {"start": 0, "end": len(s1), "text": s1}, "target": None},
            {"source": {"start": len(s1) + 2, "end": len(s1) + 2 + len(s2), "text": s2}, "target": None},
            {"source": {"start": len(src) - len(s3), "end": len(src), "text": s3}, "target": None},
        ]
        rev = BASIS["dictionary"]["revision"]
        memory.add(s2, "中段译文。", "en", prev_source=s1, next_source=s3,
                   origin=tm.TM_ORIGIN_HUMAN, terms_db_revision=rev)

        client = FakeClient(capabilities=())
        host = StubHost()
        draft = empty_workfile()
        draft.update(source=src, target="", direction="en", alignments=aligns)
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(draft)
        controller.reviews.term_basis = dict(BASIS)
        controller.provenance.record_live_review_dictionary(BASIS["dictionary"])

        controller.translator.start_translation()
        await settle(controller)

        summary = controller.translator.last_tm_translation_summary
        assert summary is not None
        assert summary["reused_segments"] == 1
        assert summary["translated_segments"] == 2
        assert summary["model_calls"] == 2
        assert len(client.translation_calls) == 2
        assert "节省" not in host.statuses[-1]

    asyncio.run(scenario())


def test_headless_controller_tm_provenance_tracks_latest_live_review_across_modes(tmp_path) -> None:
    """Headless DocumentRunController must return the most recent live review
    dictionary (whether document-mode or segment-mode) and clear on reset."""
    rev_a = "a" * 64
    rev_b = "b" * 64
    seg0_src = "乙。" + "文" * 1050
    seg1_src = "丙。" + "文" * 1050
    seg0_tgt = "B." + "x" * 1050
    seg1_tgt = "C." + "y" * 1050
    report_a = term_report("甲。", "A.", basis={**BASIS, "dictionary": {**BASIS["dictionary"], "revision": rev_a}})
    report_b = term_report(
        seg0_src, seg0_tgt,
        basis={**BASIS, "dictionary": {**BASIS["dictionary"], "revision": rev_b}},
    )

    async def scenario() -> None:
        client = FakeClient(capabilities=())
        host = StubHost()
        draft = empty_workfile()
        draft.update(source="甲。", target="A.", direction="en")
        controller = dc.DocumentRunController(client, host)
        host.controller = controller
        controller.edits.open_document(draft)

        # 1. Document-mode review produces rev_a.
        client.term = lambda _call: copy.deepcopy(report_a)
        controller.reviews.generation += 1
        assert await controller.reviews.run_document_review(controller.reviews.generation, "甲。", "A.", "en", None) is True
        assert controller.provenance.tm_provenance() == (rev_a, None)

        # 2. Segment-mode review later produces rev_b -> must override rev_a!
        long_src = f"{seg0_src}\n\n{seg1_src}"
        long_tgt = f"{seg0_tgt}\n\n{seg1_tgt}"
        long_draft = empty_workfile()
        long_draft.update(source=long_src, target=long_tgt, direction="en")
        controller.edits.open_document(long_draft)
        controller.edits.records(controller.reviews.term_basis)
        client.term = lambda _call: copy.deepcopy(report_b)
        controller.reviews.semantic_generation += 1
        assert await controller.reviews.check_term(
            0, controller.reviews.semantic_generation, controller.edits.dispatch_keys()) is None
        assert controller.provenance.tm_provenance() == (rev_b, None)

        # 3. Document-mode review again with rev_a overrides rev_b.
        controller.edits.open_document(copy.deepcopy(draft))
        client.term = lambda _call: copy.deepcopy(report_a)
        controller.reviews.generation += 1
        assert await controller.reviews.run_document_review(controller.reviews.generation, "甲。", "A.", "en", None) is True
        assert controller.provenance.tm_provenance() == (rev_a, None)

        # 4. Credential change / term session reset clears live provenance immediately,
        # without falling back to historical term_basis or trusted_snapshots.
        assert controller.edits.latest_trusted() is not None
        controller.invalidate_provenance_for_credential_change()
        assert controller.provenance.live_review_dictionary is None
        assert controller.provenance.tm_provenance() == (None, None)
        controller.reviews.reset_session()
        assert controller.provenance.tm_provenance() == (None, None)

    asyncio.run(scenario())


# -- the served dictionary's identity (`dictionary-identity-v1`, ADR 0023) ----

def seeded_memory(tmp_path, revision: str, count: int = 2, game_version: str | None = None):
    """A memory whose entries were confirmed under ``revision``.

    Each paragraph is longer than the 1800-scalar merge cap so the pairing keeps
    the segments the caller wrote, and the neighbours are recorded exactly as
    the document has them - which is what makes the entries context-exact.
    """
    from wuwaterm_client import translation_memory as tm

    memory = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: "2026-11-27T00:00:00Z")
    sources = [f"第{i}段原文内容。" + "文" * 960 for i in range(count)]
    targets = [f"Segment {i} target." + "x" * 960 for i in range(count)]
    for i in range(count):
        memory.add(
            sources[i],
            targets[i],
            "en",
            prev_source=sources[i - 1] if i > 0 else None,
            next_source=sources[i + 1] if i + 1 < count else None,
            origin=tm.TM_ORIGIN_HUMAN,
            terms_db_revision=revision,
            game_version=game_version,
        )
    return memory, sources, targets


def blank_draft(sources: list[str]) -> dict:
    draft = empty_workfile()
    draft.update(source="\n\n".join(sources), target="", direction="en")
    return draft


def fake_identity(revision: str, game_version: str | None = "3.7.0"):
    return SimpleNamespace(revision=revision, source_game_version=game_version)


def test_a_translation_reuses_confirmed_segments_from_the_served_dictionary_identity(tmp_path) -> None:
    """The point of `GET /v1/dictionary`: a fresh session can skip what it
    already confirmed without running a term review first. Before the identity
    endpoint the revision only existed after a `POST /v1/reviews`, so a reopened
    document paid for every segment again."""
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, sources, targets = seeded_memory(tmp_path, rev, game_version="3.7.0")
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(blank_draft(sources))

        controller.translator.start_translation()
        await settle(controller)

        assert client.dictionary_calls == 1, "the identity was not asked for"
        assert client.review_calls == [], "a review was spent to learn the revision"
        assert client.translation_calls == [], "fresh confirmed segments were translated again"
        assert controller.edits.payload["target"] == "\n\n".join(targets)
        assert controller.provenance.tm_provenance() == (rev, "3.7.0")
        assert controller.provenance.service_dictionary is client.dictionary
        assert controller.translator.last_tm_translation_summary["reused_segments"] == len(sources)

    asyncio.run(scenario())


def test_every_reusable_press_asks_and_a_changed_revision_stops_the_reuse(tmp_path) -> None:
    """One probe per press, because the dictionary can change under the session.

    A cached revision would make the second press reuse entries confirmed under
    a dictionary the service has replaced - with the same game version and the
    same `(schema_version, source_commit, term_count)` tuple, so nothing else
    would show it.
    """
    before = hashlib.sha256(b"served before the edit").hexdigest()
    after = hashlib.sha256(b"served after the edit").hexdigest()

    async def scenario() -> None:
        memory, sources, targets = seeded_memory(tmp_path, before, game_version="3.7.0")
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(before)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller

        controller.edits.open_document(blank_draft(sources))
        controller.translator.start_translation()
        await settle(controller)
        assert client.dictionary_calls == 1
        assert client.translation_calls == [], "the fresh entries were not reused"
        assert controller.edits.payload["target"] == "\n\n".join(targets)
        first_summary = controller.translator.last_tm_translation_summary
        assert first_summary["reused_segments"] == len(sources)

        # The service now serves another dictionary - same tuple, same version.
        client.dictionary = fake_identity(after)
        controller.edits.open_document(blank_draft(sources))
        controller.translator.start_translation()
        await settle(controller)

        assert client.dictionary_calls == 2, "the second press reused the cached revision"
        assert [call["text"] for call in client.translation_calls] == sources
        assert controller.translator.last_tm_translation_summary is first_summary, (
            "the second run reported a reuse summary although it reused nothing"
        )

    asyncio.run(scenario())


def test_an_identity_that_cannot_be_read_skips_nothing_and_does_not_fail_the_run(tmp_path) -> None:
    """Fail-closed. A failed probe leaves the revision unknown, and unknown
    provenance is never auto-applied: the run spends the model calls it would
    have spent before the endpoint existed, rather than trusting entries it
    cannot verify."""
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, sources, targets = seeded_memory(tmp_path, rev)
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev)
        client.fail["get_dictionary"] = [ClientError("offline")]
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(blank_draft(sources))

        controller.translator.start_translation()
        await settle(controller)

        assert client.dictionary_calls == 1
        assert [call["text"] for call in client.translation_calls] == sources
        assert controller.edits.payload["target"] == "\n\n".join(f"[{source}]" for source in sources)
        assert controller.provenance.tm_provenance() == (None, None)
        assert controller.provenance.service_dictionary is None, "a failed probe recorded an identity"
        assert not any(target in controller.edits.payload["target"] for target in targets)
        assert controller.translator.last_tm_translation_summary is None

    asyncio.run(scenario())


def test_a_server_without_the_capability_is_never_asked_for_a_dictionary(tmp_path) -> None:
    """An older Core: the capability is not listed, so the request is not sent
    at all. Otherwise every translation on that server would pay for a 404."""
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, sources, _targets = seeded_memory(tmp_path, rev)
        client = FakeClient(capabilities=())
        client.dictionary = fake_identity(rev)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(blank_draft(sources))

        controller.translator.start_translation()
        await settle(controller)

        assert client.dictionary_calls == 0
        assert [call["text"] for call in client.translation_calls] == sources

    asyncio.run(scenario())


def test_an_unconfigured_client_spends_no_probe_at_all() -> None:
    """The zero-request invariant (issues #68 / #80) holds on this path too: a
    client with no address asks for neither capabilities nor a dictionary, and
    does not pretend the revision is known."""
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.configured = False
        client.dictionary = fake_identity(rev)
        controller = dc.DocumentRunController(client, StubHost())

        assert await controller.refresh_live_dictionary_identity() is None

        assert client.capability_calls == 0 and client.dictionary_calls == 0
        assert controller.provenance.tm_provenance() == (None, None)

    asyncio.run(scenario())


def test_stopping_during_the_identity_request_does_not_start_the_run(tmp_path) -> None:
    """The probe is a request like any other: Cancel during it owns the
    decision, and the run it was preparing must not appear afterwards."""
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, sources, _targets = seeded_memory(tmp_path, rev)
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev)
        gate = asyncio.Event()
        client.hold["get_dictionary"] = (1, gate)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(blank_draft(sources))

        controller.translator.start_translation()
        await until(lambda: client.dictionary_calls == 1)
        controller.translator.stop_translation()
        gate.set()
        await settle(controller)

        assert controller.translator.translate_task is None
        assert client.translation_calls == []
        assert controller.provenance.service_dictionary is None

    asyncio.run(scenario())


def test_a_changed_identity_revision_sends_every_segment_to_the_model(tmp_path) -> None:
    """The tuple cannot see this: the dictionary the entries were confirmed
    under and the one being served now have the same schema version, source
    commit and term count, and still differ in content. Only the revision
    tells them apart, and that difference is what makes the entries stale."""
    confirmed_under = hashlib.sha256(b"dictionary before the edit").hexdigest()
    served_now = hashlib.sha256(b"dictionary after the edit").hexdigest()

    async def scenario() -> None:
        memory, sources, _targets = seeded_memory(tmp_path, confirmed_under)
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(served_now)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(blank_draft(sources))

        controller.translator.start_translation()
        await settle(controller)

        assert [call["text"] for call in client.translation_calls] == sources
        assert controller.translator.last_tm_translation_summary is None
        assert controller.provenance.tm_provenance() == (served_now, "3.7.0")

    asyncio.run(scenario())


def test_a_credential_change_forgets_the_dictionary_identity(tmp_path) -> None:
    """Provenance belongs to the service and the credential that answered; a
    new token has verified nothing."""
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev)
        host = StubHost()
        controller = dc.DocumentRunController(client, host)
        host.controller = controller

        await controller.refresh_live_dictionary_identity()
        assert controller.provenance.tm_provenance() == (rev, "3.7.0")

        controller.invalidate_provenance_for_credential_change()
        assert controller.provenance.service_dictionary is None
        assert controller.provenance.tm_provenance() == (None, None)

    asyncio.run(scenario())


def test_a_second_press_while_the_identity_is_in_flight_does_not_start_a_second_run(tmp_path) -> None:
    """Two presses are one run. Without the guard both probes finish and each
    re-enters `start_translation`, and the second press's ``stop_translation``
    cancels the run the first one had just started."""
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, sources, _targets = seeded_memory(tmp_path, rev, game_version="3.7.0")
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev)
        gate = asyncio.Event()
        client.hold["get_dictionary"] = (1, gate)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(blank_draft(sources))

        controller.translator.start_translation()
        await until(lambda: client.dictionary_calls == 1)
        first = controller.translator.translate_task
        controller.translator.start_translation()
        assert controller.translator.translate_task is first, "a second probe was started"

        gate.set()
        await settle(controller)

        assert client.dictionary_calls == 1
        assert [call["text"] for call in client.translation_calls] == [], "the run was not the reusing one"
        assert controller.translator.last_tm_translation_summary["reused_segments"] == len(sources)

    asyncio.run(scenario())


def test_a_client_stand_in_written_before_the_endpoint_still_translates(tmp_path) -> None:
    """A stand-in that predates `get_dictionary` must not turn a translation
    into an AttributeError: the probe is optional, and its absence is the same
    answer as a server without the capability."""
    rev = hashlib.sha256(b"served").hexdigest()

    class LegacyClient(FakeClient):
        get_dictionary = None  # type: ignore[assignment] - the old surface

    async def scenario() -> None:
        memory, sources, _targets = seeded_memory(tmp_path, rev, game_version="3.7.0")
        client = LegacyClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(blank_draft(sources))

        controller.translator.start_translation()
        await settle(controller)

        assert client.dictionary_calls == 0
        assert [call["text"] for call in client.translation_calls] == sources
        assert controller.provenance.tm_provenance() == (None, None)

    asyncio.run(scenario())


def test_the_identity_wait_is_rendered_and_cancellable(tmp_path) -> None:
    """The press is not silent while the dictionary is asked for.

    The probe is a network round trip: the controls have to say the workbench is
    busy (which is what shows Cancel) and the status line has to say why, or a
    slow service looks like a press that did nothing.
    """
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, sources, _targets = seeded_memory(tmp_path, rev, game_version="3.7.0")
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev)
        gate = asyncio.Event()
        client.hold["get_dictionary"] = (1, gate)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(blank_draft(sources))

        controller.translator.start_translation()
        await until(lambda: client.dictionary_calls == 1)

        assert controller.translator.translate_state == translation_runner.TRANSLATION_PROBING
        assert controller.translator.translating() is True, "Cancel would stay hidden"
        assert "update_controls" in host.calls, "the controls were never re-rendered"
        assert host.current_status() == strings.MANUSCRIPT_TRANSLATE_PROVENANCE

        gate.set()
        await settle(controller)

        assert controller.translator.translate_state == translation_runner.TRANSLATION_IDLE
        assert [call["text"] for call in client.translation_calls] == []

    asyncio.run(scenario())


def test_cancelling_while_the_identity_is_pending_ends_the_press_quietly(tmp_path) -> None:
    """The Cancel button reaches `cancel_review`, not `stop_translation`.

    Before, a probe with no run made that path call `translation_stopped(None)`,
    which read `run.source` and raised. Nothing ran, so there is no cursor, no
    write and no crash - and the run must not start once the answer arrives.
    """
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, sources, _targets = seeded_memory(tmp_path, rev, game_version="3.7.0")
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev)
        gate = asyncio.Event()
        client.hold["get_dictionary"] = (1, gate)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(blank_draft(sources))

        controller.translator.start_translation()
        await until(lambda: client.dictionary_calls == 1)

        controller.cancel_review()

        assert controller.translator.translate_task is None
        assert controller.translator.translate_state == translation_runner.TRANSLATION_IDLE
        assert "update_controls" in host.calls
        assert host.current_status() == strings.MANUSCRIPT_TRANSLATE_PROVENANCE_CANCELLED

        gate.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert client.translation_calls == [], "the cancelled press started a run"
        assert controller.edits.payload["target"] == ""

    asyncio.run(scenario())


def test_a_credential_change_drops_a_pending_identity_request(tmp_path) -> None:
    """The answer was requested with the previous credential.

    If it is allowed to land it restores the provenance this reset just cleared
    and starts the run under the new credential - the stale-provenance write
    MY-491 #64 removed, arriving through the endpoint that replaced it.
    """
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, sources, _targets = seeded_memory(tmp_path, rev, game_version="3.7.0")
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev)
        gate = asyncio.Event()
        client.hold["get_dictionary"] = (1, gate)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(blank_draft(sources))

        controller.translator.start_translation()
        await until(lambda: client.dictionary_calls == 1)
        generation = controller.translator.translate_generation

        controller.invalidate_provenance_for_credential_change()

        assert controller.translator.translate_generation > generation, "the pending answer was not invalidated"
        assert controller.translator.provenance_task is None
        assert controller.translator.translate_task is None
        assert controller.translator.translate_state == translation_runner.TRANSLATION_IDLE

        gate.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert controller.provenance.service_dictionary is None
        assert controller.provenance.tm_provenance() == (None, None)
        assert client.translation_calls == []

    asyncio.run(scenario())


def test_an_edit_during_the_identity_wait_ends_the_press_instead_of_adopting_it(tmp_path) -> None:
    """A run is bound to the text it started from.

    The probe puts a network round trip between the press and the run, and the
    editors stay usable during it. An edit - or a direction change - made in that
    window belongs to the owner's next press, not to the one already waiting, so
    the waiting press ends the way a changed run ends: nothing written, and a
    line saying so.
    """
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, sources, _targets = seeded_memory(tmp_path, rev, game_version="3.7.0")
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev)
        gate = asyncio.Event()
        client.hold["get_dictionary"] = (1, gate)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(blank_draft(sources))

        controller.translator.start_translation()
        await until(lambda: client.dictionary_calls == 1)

        value = controller.edits.draft_snapshot()
        value["source"] = "\n\n".join(sources) + "\n\n新增的一段。" + "文" * 960
        controller.edits.apply_edit(value)
        gate.set()
        await settle(controller)

        assert client.translation_calls == [], "the edited text was translated without a press"
        assert controller.edits.payload["target"] == ""
        assert controller.translator.translate_state == translation_runner.TRANSLATION_IDLE
        assert host.current_status() == strings.MANUSCRIPT_TRANSLATE_CHANGED

    asyncio.run(scenario())


def test_a_failed_identity_request_never_falls_back_to_the_review_basis(tmp_path) -> None:
    """A 503 is not an old server.

    The session may hold a review dictionary from earlier - the same statement
    the fallback is allowed to use when the endpoint is *absent*. When the
    request fails, that value is the one that might describe a dictionary the
    service replaced, so it is cleared with the identity and the run reuses
    nothing.
    """
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, sources, _targets = seeded_memory(tmp_path, rev, game_version="3.7.0")
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.fail["get_dictionary"] = [ClientError("llm_unavailable", status_code=503)]
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.provenance.record_live_review_dictionary({"schema_version": "test-schema", "source_commit": "test-commit",
                                                  "term_count": 1, "revision": rev})
        assert controller.provenance.tm_provenance() == (rev, None)
        controller.edits.open_document(blank_draft(sources))

        controller.translator.start_translation()
        await settle(controller)

        assert [call["text"] for call in client.translation_calls] == sources, "the review basis was reused"
        assert controller.provenance.tm_provenance() == (None, None)

    asyncio.run(scenario())


def test_an_alignment_change_during_the_identity_wait_ends_the_press(tmp_path) -> None:
    """Re-pairing the document changes what the reuse decision is made on.

    An alignment edit does not change the two texts, so a basis of text alone
    would let this press reuse across a pairing the owner replaced while the
    request was out.
    """
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, sources, _targets = seeded_memory(tmp_path, rev, game_version="3.7.0")
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev)
        gate = asyncio.Event()
        client.hold["get_dictionary"] = (1, gate)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        draft = blank_draft(sources)
        draft["alignments"] = [
            {"source": {"start": 0, "end": 10, "text": "第一段"}, "target": None},
        ]
        controller.edits.open_document(draft)
        before = controller.edits.draft_snapshot()

        controller.translator.start_translation()
        await until(lambda: client.dictionary_calls == 1)

        assert controller.edits.record_alignment(controller.edits.ownership, "pending", (0, 10))
        gate.set()
        await settle(controller)

        assert client.translation_calls == [], "the press adopted a re-paired document"
        assert controller.edits.payload["target"] == before["target"]
        assert host.current_status() == strings.MANUSCRIPT_TRANSLATE_CHANGED

    asyncio.run(scenario())


def test_a_404_after_a_cached_identity_forgets_it(tmp_path) -> None:
    """An identity the server no longer confirms is not an identity.

    A same-origin fallback can stand in front of a Core that has no
    `/v1/dictionary`: a session that read one earlier and gets a 404 now must
    stop reusing the revision it cached.
    """
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, sources, targets = seeded_memory(tmp_path, rev)
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev, None)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller

        controller.edits.open_document(blank_draft(sources))
        controller.translator.start_translation()
        await settle(controller)
        assert controller.provenance.tm_provenance() == (rev, None)
        assert controller.edits.payload["target"] == "\n\n".join(targets)
        assert controller.provenance.service_dictionary is client.dictionary

        # The endpoint is gone now (a fallback in front of an older Core).
        client.dictionary = None
        controller.edits.open_document(blank_draft(sources))
        controller.translator.start_translation()
        await settle(controller)

        assert controller.provenance.service_dictionary is None, "a cached identity survived a 404"
        assert controller.provenance.tm_provenance() == (None, None)
        assert [call["text"] for call in client.translation_calls] == sources, (
            "the cached identity was still reused after the server stopped confirming it"
        )

    asyncio.run(scenario())


def test_a_404_keeps_the_review_basis_as_the_fallback(tmp_path) -> None:
    """Only the identity goes: the review basis is the fallback ADR 0023 keeps."""
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, sources, targets = seeded_memory(tmp_path, rev)
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = None  # the server has no /v1/dictionary
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.provenance.record_live_review_dictionary({"schema_version": "test-schema", "source_commit": "test-commit",
                                                  "term_count": 1, "revision": rev})
        controller.edits.open_document(blank_draft(sources))

        controller.translator.start_translation()
        await settle(controller)

        assert controller.provenance.tm_provenance() == (rev, None)
        assert client.translation_calls == [], "the review basis was not used as the fallback"
        assert controller.edits.payload["target"] == "\n\n".join(targets)

    asyncio.run(scenario())


def test_replaced_service_cannot_finish_a_probe_or_reset_the_memory_panel() -> None:
    async def scenario():
        old = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        gate = asyncio.Event()
        old.hold["get_capabilities"] = (1, gate)
        controller, _, _ = make(old)
        task = asyncio.create_task(controller.refresh_live_dictionary_identity())
        await until(lambda: old.capability_calls == 1)
        controller.api_client = FakeClient(capabilities=())
        p = controller.provenance
        refreshed = []
        p.set_callbacks(on_changed=lambda: refreshed.append(p.tm_provenance()))
        for _ in range(3):
            p.record_live_review_dictionary(dict(BASIS["dictionary"]))
        gate.set()
        await task
        assert old.dictionary_calls == controller.api_client.dictionary_calls == 0
        assert controller.reviews.capabilities is None
        assert refreshed == [(BASIS["dictionary"]["revision"], None)]

    asyncio.run(scenario())


def test_a_slow_probe_does_not_overwrite_a_newer_identity(tmp_path) -> None:
    """The press and the window both write the statement; the newer answer wins.

    The window's background refresh can answer while this press is still waiting.
    That answer is newer than the one the press is holding, so the press must not
    put its own - now superseded - revision back when it lands.
    """
    rev_a = hashlib.sha256(b"a").hexdigest()
    rev_b = hashlib.sha256(b"b").hexdigest()

    async def scenario() -> None:
        memory, sources, _targets = seeded_memory(tmp_path, rev_a, game_version="3.7.0")
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev_a)
        gate = asyncio.Event()
        client.hold["get_dictionary"] = (1, gate)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.edits.open_document(blank_draft(sources))

        controller.translator.start_translation()
        await until(lambda: client.dictionary_calls == 1)

        # What the window's background refresh does when its answer arrives first.
        newer = fake_identity(rev_b)
        controller.provenance.apply_identity(newer)

        gate.set()
        await settle(controller)

        assert controller.provenance.service_dictionary is newer, "the older answer overwrote the newer one"
        assert controller.provenance.terms_db_revision() == rev_b
        assert [call["text"] for call in client.translation_calls] == sources, "entries of the old revision were reused"

    asyncio.run(scenario())


def test_a_cancelled_probe_is_not_a_service_failure(tmp_path) -> None:
    """Cancel is not a 503.

    A cancel says "the owner stopped waiting"; it disproves nothing that was
    already verified, so the identity this session read stays.
    """
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev)
        host = StubHost()
        controller = dc.DocumentRunController(client, host)
        host.controller = controller

        await controller.refresh_live_dictionary_identity()
        assert controller.provenance.tm_provenance() == (rev, "3.7.0")

        client.fail["get_dictionary"] = [ClientError(ERROR_CANCELLED)]
        assert await controller.refresh_live_dictionary_identity() is None

        assert controller.provenance.tm_provenance() == (rev, "3.7.0"), "a cancel cleared verified provenance"

    asyncio.run(scenario())


def test_a_capability_downgrade_forgets_the_identity_it_confirmed(tmp_path) -> None:
    """A service can be rolled back in place.

    The identity was read when the endpoint was advertised; once it is not, the
    server cannot confirm it any more, so it goes - and the revision it stated is
    not reused.
    """
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, sources, _targets = seeded_memory(tmp_path, rev, game_version="3.7.0")
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller

        controller.edits.open_document(blank_draft(sources))
        controller.translator.start_translation()
        await settle(controller)
        assert client.translation_calls == [], "the first press did not reuse"

        client.capabilities = frozenset()
        controller.edits.open_document(blank_draft(sources))
        controller.translator.start_translation()
        await settle(controller)

        assert controller.provenance.service_dictionary is None, "the downgraded server kept the identity"
        assert controller.provenance.tm_provenance() == (None, None)
        assert [call["text"] for call in client.translation_calls] == sources, (
            "the revision the server stopped confirming was reused"
        )

    asyncio.run(scenario())


def test_a_capability_upgrade_stops_using_the_older_review_revision(tmp_path) -> None:
    """A service can also be upgraded in place.

    While it lists no ``dictionary-identity-v1`` the review basis is the fallback
    and legitimately drives reuse. The moment the endpoint appears, that basis is
    no longer the authority and must not keep deciding the reuse.
    """
    rev_a = hashlib.sha256(b"review basis").hexdigest()
    rev_b = hashlib.sha256(b"served now").hexdigest()

    async def scenario() -> None:
        memory, sources, _targets = seeded_memory(tmp_path, rev_a)
        client = FakeClient(capabilities=())
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller
        controller.provenance.record_live_review_dictionary({"schema_version": "test-schema", "source_commit": "test-commit",
                                                  "term_count": 1, "revision": rev_a})
        controller.edits.open_document(blank_draft(sources))
        controller.translator.start_translation()
        await settle(controller)
        assert client.translation_calls == [], "the review fallback did not reuse"
        assert client.dictionary_calls == 0

        # The same service now advertises the endpoint, and serves another dictionary.
        client.capabilities = frozenset((dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev_b, None)
        controller.edits.open_document(blank_draft(sources))
        controller.translator.start_translation()
        await settle(controller)

        assert client.dictionary_calls == 1, "the upgraded server was still judged by a cached capability list"
        assert controller.provenance.tm_provenance() == (rev_b, None)
        assert [call["text"] for call in client.translation_calls] == sources, (
            "the older review revision still decided the reuse"
        )

    asyncio.run(scenario())


def test_a_paused_run_that_no_longer_fits_asks_for_the_identity(tmp_path) -> None:
    """A resume that cannot resume is a fresh press.

    `resumable()` says the document is unchanged; re-pairing changes what the
    press would do without changing a character. When the paused segment is no
    longer there, the press is a new run - and a new run asks which dictionary is
    served before it reuses.
    """
    rev = hashlib.sha256(b"served").hexdigest()

    async def scenario() -> None:
        memory, _sources, _targets = seeded_memory(tmp_path, rev, game_version="3.7.0")
        client = FakeClient(capabilities=(dc.semantic.CAPABILITY_DICTIONARY_IDENTITY,))
        client.dictionary = fake_identity(rev)
        host = StubHost()
        controller = dc.DocumentRunController(client, host, translation_memory=memory)
        host.controller = controller

        source = "Line zero.\n\nLine one."
        pair_source = "Line one."
        draft = empty_workfile()
        draft.update(source=source, target="第零句。", direction="en",
                     alignments=[{"source": {"start": 0, "end": 10, "text": "Line zero."},
                                  "target": {"start": 0, "end": 4, "text": "第零句。"}},
                                 {"source": {"start": 12, "end": 21, "text": pair_source}, "target": None}])
        controller.edits.open_document(draft)
        controller.translator.translate_run = translation_runner.Translation(
            generation=0, source=source, direction="en", target="第零句。",
            segment=12, count=1, done=0, revision=controller.edits.document_revision,
        )
        controller.translator.translate_state = "paused"
        assert controller.translator.resumable() is not None, "fixture failed: not a resumable press"

        # Re-pairing identical text in the same document invalidates the paused scope.
        controller.edits.record_alignment(controller.edits.ownership, action="pending", source=(13, 21))
        assert controller.translator.resumable() is None

        controller.translator.start_translation()
        await settle(controller)

        assert client.dictionary_calls == 1, "the identity was not asked for before a fresh run"

    asyncio.run(scenario())


def test_memory_off_replays_only_the_contiguous_block_before_the_gap():
    async def scenario():
        source = "甲\n\n乙\n\n丙\n\n丁\n\n戊"
        target = "A\n\nB\n\nC"
        draft = dict(empty_workfile(), source=source, target=target, direction="en")
        draft["alignments"] = [
            dict(source=dict(start=i, end=i+1, text=source[i]),
                 target=None if j is None else dict(start=j, end=j+1, text=target[j]))
            for i, j in ((0, 0), (3, None), (6, 3), (9, 6), (12, None))
        ]
        controller, client, host = make(FakeClient(), draft)
        host.precedents = False
        host.segment = controller.edits.current_pairs()[-1]
        controller.translator.start_translation(single_segment=True)
        await settle(controller)
        body = client.translation_calls[0]["body"]
        assert body["scope"] == [dict(start=12, end=13)]
        assert [d.get("target") for d in body["done"]] == [None, "B", "C"]
        assert not body["document_memory"] and not {"choices", "profiles"} & body.keys()
        assert all(not {"refs", "baseline"} & row.keys() for row in body["done"])

    asyncio.run(scenario())


@pytest.mark.parametrize("where", ["inside", "paragraph_start", "append_sentence"])
def test_source_correction_does_not_duplicate_an_existing_translation(where):
    """The corrected paragraph is translated again and written over its old translation."""
    async def scenario():
        controller, client, _ = make(FakeClient(), translation_draft())
        controller.translator.start_translation()
        await settle(controller)
        target = controller.edits.payload["target"]
        pos, size, text = {
            "inside": (PIECES[1].core_start + 1, 1, "改"),
            "paragraph_start": (PIECES[1].core_start, 0, "新"),
            "append_sentence": (len(SOURCE), 0, "又一句。"),
        }[where]
        controller.edits.edit_text("source", SOURCE[:pos] + text + SOURCE[pos+size:])
        client.translation_calls.clear()
        controller.translator.start_translation()
        await settle(controller)
        corrected = 3 if where == "append_sentence" else 1
        said = controller.edits.payload["source"].split("\n\n")[corrected]
        assert [call["text"] for call in client.translation_calls] == [said]
        assert target == written(4)
        assert controller.edits.payload["target"] == target.replace(f"[{CORES[corrected]}]", f"[{said}]")

    asyncio.run(scenario())


def test_handwritten_next_paragraph_wins_over_inflight_translation():
    async def scenario():
        controller, client, _ = make(FakeClient(), translation_draft())
        gate = asyncio.Event()
        client.hold["translate"] = (3, gate)
        controller.translator.start_translation()
        await until(lambda: len(client.translation_calls) == 3)
        manual = written(2) + "My third paragraph."
        controller.edits.edit_text("target", manual)
        gate.set()
        await settle(controller)
        # There are two possible sources for "My third paragraph".
        # Keep the text, stop charging, and let one decision resume the rest.
        assert controller.edits.payload["target"] == manual
        assert len(client.translation_calls) == 3
        edits = controller.edits
        assert edits.ownership.planned.unresolved
        s = PIECES[2]
        edits.record_alignment(edits.ownership, "align", (s.core_start, s.core_end), (len(written(2)), len(manual)))
        controller.translator.start_translation()
        await settle(controller)
        assert controller.edits.payload["target"] == manual + "\n\n" + f"[{CORES[3]}]"
        assert len(client.translation_calls) == 4

    asyncio.run(scenario())


@pytest.mark.parametrize("packed", [False, True])
def test_inserted_paragraph_is_the_only_request_and_lands_between_its_neighbors(packed):
    async def scenario():
        source = "甲。\n\n乙。" if packed else SOURCE
        controller, client, _ = make(FakeClient(), document_draft(source, ""))
        controller.translator.start_translation()
        await settle(controller)
        if packed:
            # The first delivery has a single pair. Accept paragraph
            # boundaries before using them for a future local insertion.
            edits = controller.edits
            assert len(edits.ownership.planned.done) == 1
            edits.record_alignment(edits.ownership, "order", (0, len(source)), (0, len(edits.ownership.target)))
            assert len(edits.ownership.planned.done) == 2
        pos = source.index("\n\n") + 2
        controller.edits.edit_text("source", source[:pos] + "新段。\n\n" + source[pos:])
        client.translation_calls.clear()
        controller.translator.start_translation()
        await settle(controller)
        assert [call["text"] for call in client.translation_calls] == ["新段。"]
        expected = ("[甲。\n\n[新段。]\n\n乙。]" if packed else
                    written(1) + "[新段。]\n\n" + written(4)[len(written(1)):])
        assert controller.edits.payload["target"] == expected

    asyncio.run(scenario())


def test_pending_personal_examples_batch_unique_text_and_keep_each_span(tmp_path, monkeypatch):
    source = "甲\n\n乙\n\n甲"
    controller, _, _ = make(payload=document_draft(source, ""))
    runner = controller.translator
    run = translation_runner.Translation(runner.translate_generation, source, "en", "")
    doc = translation_runner.DocumentText(source)
    body = {"source": source, "done": []}
    memory = tm.TranslationMemory(tmp_path / "tm.sqlite3")
    memory.add("甲", "A", "en")
    memory.add("乙", "B", "en")
    batches = []
    select = memory.few_shot_batch

    def record(texts, *args):
        batches.append(texts)
        return select(texts, *args)

    monkeypatch.setattr(memory, "few_shot_batch", record)
    runner._personal_references(run, doc, body, [], memory, (None, None))
    assert batches == [["甲", "乙"]]
    assert [(e["start"], e["end"], e["target"]) for e in body["examples"]] == [
        (0, 1, "A"), (3, 4, "B"), (6, 7, "A"),
    ]
    memory.clear()
    runner._personal_references(run, doc, body, [], memory, (None, None))
    assert body["examples"] == []


def test_restored_history_respects_current_personal_reference_consent(monkeypatch):
    from wuwaterm_client.knowledge import CAPABILITY_USER_MEMORY_CONTEXT
    from wuwaterm_client.services.translation_runner import Translation

    controller, _, host = make(payload=copy_payload_for_alignment_test("甲\n\n乙", "A", None))
    host.precedents = True
    runner = controller.translator
    runner._capabilities = frozenset({CAPABILITY_USER_MEMORY_CONTEXT})
    refs = [dict(kind=k, source="甲", target="A") for k in ("user_glossary", "memory_reference", "dictionary_reference")]
    history = [dict(start=0, end=1, origin="machine", target="A", refs=refs)]
    monkeypatch.setattr(runner, "_done_rows", lambda run: history)
    run = Translation(runner.translate_generation, "甲\n\n乙", "en", "A", scope=[(3, 4)], mark=1)
    for allowed in (False, True, False):
        monkeypatch.setattr(host, "send_user_memory_references", lambda: allowed, raising=False)
        _, body = runner._document_body(run)
        assert body["done"][0]["refs"] == (refs if allowed else refs[2:])


def test_same_words_can_change_ownership_without_leaking_into_the_next_edit() -> None:
    from wuwaterm_client.document.ownership import Document

    controller, _, _ = make(FakeClient(capabilities=()), document_draft("A", "甲"))
    store = controller.edits
    before = store.ownership
    value = store.draft_snapshot()
    assert not store.apply_edit(value, landing=Document.seed("B", "甲")).committed
    assert store.ownership is before and not store.can_undo()
    chosen = Document.seed("A", "甲", [dict(start=0, end=1, left=0, right=1, human=True)])
    assert store.apply_edit(value, landing=chosen).committed
    assert store.ownership is chosen
    controller.undo()
    assert store.ownership is before
    controller.redo()
    assert store.ownership is chosen

def test_a_manually_paired_manuscript_uses_the_same_check_scope_in_planning_and_result_display() -> None:
    async def scenario():
        controller, client, _ = make(FakeClient(), {**empty_workfile(), **manuscript()})
        edits = controller.edits
        assert edits.record_alignment(edits.ownership, "confirm")
        controller.reviews.start_review()
        await settle(controller)
        assert len(client.review_calls) == 3
        assert all(call["alignments"] for call in client.review_calls)
        assert controller.reviews.segment_statuses(edits.current_pairs()) == ["reviewed"] * 3
        controller.reviews.start_review()
        await settle(controller)
        assert len(client.review_calls) == 3
    asyncio.run(scenario())


def test_many_short_confirmed_pairs_survive_request_limits_and_checking_twice() -> None:
    async def scenario():
        source = "\n".join(["甲"] * 65)
        target = "\n".join(f"Line {i}." for i in range(65))
        controller, client, _ = make(FakeClient(), {**empty_workfile(), "source": source, "target": target, "direction": "en"})
        edits = controller.edits
        assert not edits.long_now()
        assert edits.record_alignment(edits.ownership, "confirm")
        assert edits.long_now()
        controller.reviews.start_review()
        await settle(controller)
        calls = client.review_calls
        assert [len(c["alignments"]) for c in calls] == [64, 1]
        assert [row["target"]["text"] for c in calls for row in c["alignments"]] == target.splitlines()
        assert controller.reviews.segment_statuses(edits.current_pairs()) == ["reviewed"] * 2
        controller.reviews.start_review()
        await settle(controller)
        assert len(calls) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("count", [50, 55])
def test_stream_outlives_native_undo_window_and_keeps_earlier_commands(count):
    from wuwaterm_client.document.ownership import mark

    controller, _, _ = make(payload=document_draft("A", ""))
    edits = controller.edits
    source = "\n".join(["甲"] * count)
    edits.edit_text("source", source, edit=(0, 1, len(source)))
    edits.ownership = mark(edits.ownership, 7)
    run = translation_runner.Translation(1, source, "en", "", mark=7, revision=edits.document_revision)
    for i in range(count):
        run.target, *_ = controller.translator._write_segment(run, 2 * i, 2 * i + 1, "A", [])
        run.revision = edits.document_revision
    assert len(edits.history.undo) == 2
    assert run.target == "\n".join(["A"] * count)
    for command, expected in [(controller.undo, (source, "")), (controller.undo, ("A", "")),
                              (controller.redo, (source, "")), (controller.redo, (source, run.target))]:
        assert command()
        doc = edits.ownership
        assert (doc.source, doc.target) == expected
        assert doc.query("text", side="target") == doc.target
    edits.edit_text("target", run.target + "!", edit=(len(run.target), len(run.target), 1))
    assert controller.undo() and edits.ownership.target == run.target
    assert controller.undo() and not edits.ownership.target


def edited_empty_windows(side, insertions):
    # Both gaps before b and d share the next core's start. The trailing
    # empty window must move with the preceding text.
    def pane(keys):
        spans = {key: {"start": i * 1052, "end": i * 1052 + 1050, "text": key * 1050}
                 for i, key in enumerate(keys)}
        return "\n\n".join(span["text"] for span in spans.values()), spans

    source, sources = pane("bde" if side == "source" else "abcdef")
    target, targets = pane("bde" if side == "target" else "abcdef")
    links = [{"source": span, "target": targets.get(key)} for key, span in sources.items()]
    controller, _, _ = make(payload=copy_payload_for_alignment_test(source, target, links))
    store = controller.edits
    assert len(store.records(None)) == 6
    text = store.payload[side]
    edits = []
    for key in reversed(insertions):
        at = text.index(key)
        text = text[:at] + "X" + text[at:]
        edits.append((side, at, at, 1))
    if len(edits) == 1:
        store.edit_text(side, text, edit=edits[0][1:])
    else:
        store.apply_edit({side: text}, edits=edits)
    assert not store.ownership.step["review"]["window_structural_change"]
    return controller


@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize("insertions", [("b",), ("d",), ("b", "d")])
def test_edit_after_empty_windows_preserves_review_order(side, insertions):
    from wuwaterm_client import manuscript

    controller = edited_empty_windows(side, insertions)
    payload = controller.reviews.file_payload()
    native = controller.edits.ownership.native.review_slice(0, 6)["pairs"]
    assert [sr._cores(row) for row in payload["segments"]] == [(s[2:], t[2:]) for _, _, _, s, t in native]
    saved = manuscript.parse_workfile(manuscript.serialize_workfile(payload))
    assert saved["segments"] == payload["segments"]


def test_long_manuscript_end_of_unit_edit_refreshes_only_its_merged_window(monkeypatch):
    from wuwaterm_client.document import ownership

    calls = []

    class CountedSession:
        def __init__(self, session):
            self.session = session

        def __getattr__(self, name):
            return getattr(self.session, name)

        def review_slice(self, start, end):
            if start != end:
                calls.append(("slice", start, end))
            return self.session.review_slice(start, end)

        def review_hashes(self, start, end):
            calls.append(("hash", start, end))
            return self.session.review_hashes(start, end)

    from dataclasses import replace
    source = "\n".join(["甲" * 42] * 3200)
    controller, _, _ = make(payload=document_draft(source, source.replace("甲", "a")))
    store = controller.edits
    store.ownership = replace(store.ownership, session=CountedSession(store.ownership.native))
    store.records(None)
    calls.clear()
    at = 43 * 50 + 42
    with monkeypatch.context() as guard:
        guard.setattr(ownership, "_json", lambda **kw: pytest.fail("JSON on typing path"))
        store.edit_text("source", source[:at] + "字" + source[at:], edit=(at, at, 1))
        assert store.current_pairs()[1].source.core_end == 43 * 82
    assert store.ownership.step["delta"]["changed_units"] == [50]
    assert store.ownership.step["review"]["changed_windows"] == [1]
    assert calls == [("slice", 1, 2), ("hash", 1, 2)]
    records = store.records(None)
    assert len(records) == 79
    assert records[1]["source_end"] == 43 * 82
    assert records[2]["source_start"] == 43 * 82 + 1
    assert calls[2:] == []

    # A status/title observer reads the live draft synchronously, including
    # between edits in one undo group. A late check belongs to its occurrence.
    from wuwaterm_client import manuscript as files
    from wuwaterm_client.services.workspace_io import build_report_input

    def changed(review):
        assert store.dirty and store.payload["source"] == store.ownership.source
        assert len(store.payload["segments"]) == len(records)

    store.on_changed = changed
    reviews = controller.reviews
    client = controller.api_client
    source = store.payload["source"]
    last = records[-1]["source_start"]
    store.edit_text("source", source[:last] + TERM + source[last + 1:], edit=(last, last + 1, 1))
    for i in range(len(records)):
        request = sr.plan_request(store.review_payload(), i, BASIS)
        store.put_parts(sr.apply_response(store.review_payload(), request,
                                         term_report(request.source, request.target), BASIS).parts)
    assert all(row["status"] == "done" for row in store.payload["segments"])
    reviews.term_basis = BASIS
    updated = {**BASIS, "matcher_revision": "3" * 64}
    client.term = lambda call: term_report(call["source"], call["target"], basis=updated)

    async def scenario():
        gate = asyncio.Event()
        client.hold["review_pair"] = (1, gate)
        check = asyncio.create_task(reviews.check_term(len(records) - 1, reviews.semantic_generation,
                                                       store.dispatch_keys()))
        await until(lambda: client.review_calls)
        calls.clear()
        for i in range(30):
            text = store.payload["source"]
            pos = at + 1 + i
            store.edit_text("source", text[:pos] + "字" + text[pos:], edit=(pos, pos, 1))
            assert store.records(BASIS)[-1]["source_start"] == last + i + 1
        assert calls == [("slice", 1, 2), ("hash", 1, 2)] * 30
        assert store.payload["segments"][1]["status"] == "pending"
        gate.set()
        assert await check is None

    asyncio.run(scenario())
    saved = files.parse_workfile(files.serialize_workfile(reviews.file_payload()))
    assert saved["segments"][-1]["status"] == "done"
    assert saved["segments"][-1]["basis"] == updated
    assert [sr._cores(row) for row in saved["segments"]] == [sr.pair_core(pair) for pair in store.current_pairs()]
    finding, = build_report_input(controller)["segment_terms"][-1]["findings"]
    assert finding["source_span"]["start"] == last + 30


def test_first_landing_over_whitespace_keeps_all_49_earlier_edits():
    from wuwaterm_client.document.ownership import mark

    controller, _, _ = make(payload=document_draft("甲", " "))
    store = controller.edits
    for i in range(49):
        store.edit_text("source", "甲" * (i + 2), edit=(i + 1, i + 1, 1), pasted=True)
    store.ownership = mark(store.ownership, 7)
    run = translation_runner.Translation(1, "甲" * 50, "en", " ", mark=7, revision=store.document_revision)
    assert controller.translator._write_segment(run, 0, 50, "A", [])[0] == "A"
    for n in range(50, 0, -1):
        assert controller.undo()
        assert (store.ownership.source, store.ownership.target) == ("甲" * n, " ")
    for _ in range(50):
        assert controller.redo()
    assert store.ownership.target == "A"


def test_preview_of_blank_target_does_not_consume_redo():
    from wuwaterm_client.document.ownership import mark

    controller, _, _ = make(payload=document_draft("甲", " "))
    store = controller.edits
    store.ownership = mark(store.ownership, 1)
    store.edit_text("target", "手写")
    assert controller.undo()
    run = translation_runner.Translation(1, "甲", "en", " ", mark=1)
    assert controller.translator._draft_spot(run, {"start": 0}, 0, 1, "A") == (0, 1, "", "")
    assert controller.redo()
    assert store.ownership.query("text", side="target") == "手写"


def test_append_to_reviewed_core_invalidates_that_result_and_undo_restores_it():
    controller, _, _ = make(payload=document_draft("甲", "A"))
    edits = controller.edits
    pair, = edits.current_pairs()
    result = sessions.SegmentResult("甲", "A", (0, 1), (0, 1), None)
    controller.session.add(result)
    end = pair.target.core_end
    edits.edit_text("target", "AB", edit=(end, end, 1))
    assert result.invalid
    assert controller.undo() and not result.invalid


def test_full_history_stream_restores_each_review_decision_and_cursor():
    from wuwaterm_client.document.ownership import mark

    reviewed, _, _ = asyncio.run(decision_scene())
    assert reviewed.reviews.ignore_issue(only_issue(reviewed)).committed
    source = "\n".join(["甲" * 42] * 55)
    controller, _, host = make(payload=document_draft(source, ""))
    edits = controller.edits
    assert edits.records(None)
    result = sessions.SegmentResult(source[:42], "", (0, 42), (0, 0), None)
    controller.session.add(result)

    def snapshot():
        doc = edits.ownership
        assert doc.query("text", side="source") == edits.payload["source"] == doc.source
        assert doc.query("text", side="target") == edits.payload["target"] == doc.target
        return edits.draft_snapshot(), doc.native.save_state_json(True), controller.session.snapshot(), host.view

    states = []
    for i in range(49):
        host.view = {"side": "source", "cursor": i}
        states.append(snapshot())
        at = i * 43
        source = source[:at] + "乙" + source[at + 1:]
        if i == 0:
            edits.apply_edit({"source": source, "semantic_decisions": reviewed.edits.decisions()})
        else:
            edits.edit_text("source", source, edit=(at, at + 1, 1), pasted=True)
    host.view = {"side": "target", "cursor": 0}
    edits.ownership = mark(edits.ownership, 7)
    states.append(snapshot())
    run = translation_runner.Translation(1, source, "en", "", mark=7, revision=edits.document_revision)
    for a in range(0, len(source), 43):
        run.target, *_ = controller.translator._write_segment(run, a, a + 42, "A", [])
        run.revision = edits.document_revision
        assert edits.ownership.step_id == 50
    assert run.target == "\n".join(["A"] * 55)
    host.view = {"side": "target", "cursor": len(run.target)}
    states.append(snapshot())
    for command, expected in ((controller.undo, reversed(states[:-1])), (controller.redo, states[1:])):
        for state in expected:
            host.view = command().entry.view
            assert snapshot() == state
        assert command() is None
    host.view = controller.undo().entry.view
    edits.edit_text("target", "手写")
    assert controller.redo() is None
    host.view = controller.undo().entry.view
    assert snapshot() == states[-2]


def test_full_history_typing_never_replays_or_rereads_native_steps(monkeypatch):
    from wuwaterm_client.document.ownership import ManuscriptSession

    controller, _, _ = make(payload=document_draft("甲", "A"))
    edits = controller.edits
    for i in range(50):
        edits.edit_text("target", "A" * (i + 2), pasted=True, edit=(i + 1, i + 1, 1))

    def unexpected(*args):
        pytest.fail("editing sought through history or fetched metadata already in the step")

    with monkeypatch.context() as guard:
        for name in ("undo_to", "undo", "redo", "redo_to", "info", "unit_stats"):
            guard.setattr(ManuscriptSession, name, unexpected)
        for i in range(51, 81):
            edits.edit_text("target", "A" * (i + 1), edit=(i, i, 1))
            assert edits.ownership.info["count"] == 1
            assert edits.ownership.stats["target_chars"] == i + 1
            assert edits.ownership.step_id == 51
    for i in range(51, 1, -1):
        assert controller.undo() and edits.ownership.target == "A" * i
    assert controller.undo() is None


@pytest.mark.parametrize(("delay", "attempts"), [(0.001, 4), (0.04, 2)])
def test_stalled_rate_limit_pauses_then_resumes_only_missing_units(monkeypatch, delay, attempts):
    import json

    import document_stream as ds
    import httpx

    from wuwaterm_client import api

    # Keep the real SSE parser, retry loop and controller. Scale the time budget
    # down so both the count and the cumulative deadline can be exercised.
    monkeypatch.setattr(api, "_MAX_RATE_WAIT", 0.06)
    source = "甲" * 1000 + "\n\n" + "乙" * 1000
    pieces = segment_text(source)
    requests = []

    def respond(request):
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={"api_version": "v1", "capabilities": ["document-translation-v1"],
                                             "request_id": "caps"})
        requests.append(json.loads(request.content))
        number = len(requests)
        assert number <= attempts + 3
        stream = ds.begin(2 if number <= 2 else 1)
        if number in (2, attempts + 3):
            piece = pieces[0 if number == 2 else 1]
            unit = {k: getattr(piece, k) for k in ("start", "end", "core_start", "core_end")}
            stream += ds.frame("unit", **unit)
            stream += ds.frame("segment", **unit, text="A" if number == 2 else "B", kind="llm", dictionary_miss=False)
        if number == attempts + 3:
            stream += ds.complete(1)
        else:
            stream += ds.frame("complete", status="partial", reason="rate_limited",
                               retry_after=delay, usage={"model_calls": int(number == 2)})
        return httpx.Response(200, content=stream)

    async def scenario():
        client = api.ApiClient("https://example.invalid", token_provider=lambda: "test-token",
                               _test_transport=httpx.MockTransport(respond))
        try:
            controller, _, _ = make(client, document_draft(source, ""))
            runner = controller.translator
            runner.start_translation()
            await settle(controller, limit=30)
            assert runner.translate_state == "paused" and len(requests) == attempts + 2
            assert controller.edits.payload["target"].strip() == "A"
            assert requests[2]["done"] and all(r["done"] == requests[2]["done"] for r in requests[2:])
            runner.start_translation()
            await settle(controller, limit=30)
            assert requests[-1]["done"] == requests[2]["done"]
            assert controller.edits.payload["target"].split() == ["A", "B"]
        finally:
            await client.aclose()

    asyncio.run(scenario())
