"""Exercise manuscript editing against a scripted document SSE service."""
from __future__ import annotations

import asyncio
import json
import re

import document_stream as ds
import httpx
import pytest
import qasync
from manuscript_ui import save_manuscript_as
from PySide6.QtCore import Qt
from PySide6.QtGui import QInputMethodEvent, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton
from segment_fixture import alignment_rows
from wuwaterm.segmentation import segment_text

from wuwaterm_client import consistency_lqa, strings
from wuwaterm_client.api import ApiClient
from wuwaterm_client.document.ownership import plan
from wuwaterm_client.manuscript import empty_workfile
from wuwaterm_client.recovery import load_recovery
from wuwaterm_client.segmentation import SEGMENT_LIMIT
from wuwaterm_client.ui.editor_widget import scroll_to_position
from wuwaterm_client.ui.manuscript_view import ManuscriptView
from wuwaterm_client.ui.pairing import PairingDialog

SOURCE = "\n\n".join(f"{name}段。" * 400 for name in "甲乙丙丁")
PIECES = segment_text(SOURCE, SEGMENT_LIMIT)
CORES = [SOURCE[p.core_start:p.core_end] for p in PIECES]


def written(count: int) -> str:
    """What a run writes for its first ``count`` pieces, separators included."""
    return "".join(SOURCE[p.start:p.core_start] + f"[{SOURCE[p.core_start:p.core_end]}]" + SOURCE[p.core_end:p.end]
                   for p in PIECES[:count])


def failure(code: str = "internal", status: int = 500) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": "x"}, "request_id": "e"})


class Transport:
    """Answers capabilities and translations. ``fail`` maps the nth translation
    request (1-based) to an error; ``gate`` to an event it waits on first."""

    def __init__(self, fail=None, gate=None, spaced=False, answers=None) -> None:
        self.fail, self.gate, self.answers = fail or {}, gate or {}, answers or {}
        self.spaced = spaced  # as Core does before a continuation on one line
        self.sent: list[dict] = []
        self.requests = []
        self.preferences = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={"api_version": "v1", "capabilities": ["document-translation-v1"],
                                             "request_id": "caps"})
        assert request.url.path == "/v1/documents/translations"
        body = json.loads(request.content)
        self.requests.append(body)
        self.preferences.append(request.headers.get("prefer"))
        units = []
        for span in body["scope"]:
            a, b = span["start"], span["end"]
            for part in segment_text(body["source"][a:b]):
                if any(d["start"] == a+part.start for d in body["done"]):
                    continue
                units.append({"start": a+part.start, "end": a+part.end,
                                  "core_start": a+part.core_start, "core_end": a+part.core_end})

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(stream):
                yield ds.begin(len(units))
                for unit in units:
                    yield ds.frame("unit", **unit)
                    text = body["source"][unit["core_start"]:unit["core_end"]]
                    self.sent.append({"text": text})
                    number = len(self.sent)
                    if number in self.gate:
                        await self.gate[number].wait()
                    if number in self.fail:
                        yield ds.frame("error", **self.fail[number].json()["error"])
                        return
                    space = " " if self.spaced and body["source"][:unit["core_start"]].strip(" \n") else ""
                    if space and body["source"][unit["core_start"] - 1] == "\n":
                        space = ""
                    said = self.answers.get(number, f"{space}[{text}]")
                    yield ds.frame("segment", **unit, text=said, kind="llm", dictionary_miss=False)
                yield ds.complete(len(units))
        return httpx.Response(200, stream=Stream())

    async def reached(self, number: int) -> None:
        for _ in range(500):
            if len(self.sent) >= number:
                return
            await asyncio.sleep(0)
        raise AssertionError(f"request {number} was never sent")


def make_view(transport: Transport, source: str = SOURCE, target: str = "", alignments=None) -> ManuscriptView:
    client = ApiClient("https://example.invalid", token_provider=lambda: "test-token",
                       _test_transport=httpx.MockTransport(transport))
    view = ManuscriptView(client)
    value = empty_workfile()
    value.update(source=source, target=target, direction="en")
    if alignments is not None:
        value["alignments"] = alignments
    view._replace_document(value)
    view._update_controls()
    return view


async def settle(view: ManuscriptView) -> None:
    for _ in range(200):
        task = view._controller.translator.translate_task
        if task is None:
            return
        await asyncio.wait([task])
        # Undo can stop and detach a run while its stream is still active.
        current = task is view._controller.translator.translate_task
        if current or not task.cancelled():
            task.result()
        if current:
            return
    raise AssertionError("translation did not settle")


def test_structure_check_reenabled_after_translation_cancelled_with_inspector_closed(qapp):
    from test_tm_workbench_ui import two_segments

    async def scenario():
        transport = Transport(gate={1: asyncio.Event()})
        view = make_view(transport, *two_segments())
        view.set_inspector_visible(True)
        button = view.layers_card.l1_run_button
        assert button.isEnabled()
        view.translate_button.click()
        await transport.reached(1)
        assert not button.isEnabled()
        view.set_inspector_visible(False)
        view.cancel_button.click()
        await settle(view)
        view.set_inspector_visible(True)
        assert button.isEnabled()

    asyncio.run(scenario())


async def uninterrupted() -> tuple[str, list[dict]]:
    transport = Transport()
    view = make_view(transport)
    view.translate_button.click()
    await settle(view)
    return view.target_edit.raw_text(), transport.sent


def failed_text(index: int, done: int) -> str:
    return strings.MANUSCRIPT_TRANSLATE_FAILED.format(
        index=index, total=len(PIECES), done=done, reason=strings.ERROR_MSG_INTERNAL)


def test_whole_retranslation_is_atomic_even_on_late_failure_and_retry(qapp):
    async def scenario():
        transport = Transport(fail={3: failure()})
        old = "Edited first.\n\nEdited ending."
        view = make_view(transport, target=old)
        view._confirm_retranslate_protected = lambda _: True
        store = view._controller.edits
        before = store.ownership
        view.source_edit.translateRequested.emit(True)
        await settle(view)
        assert view._translate_state == "failed"
        assert store.ownership is before and view.target_edit.raw_text() == old
        assert not view.undo_button.isEnabled()
        assert "原译文已保留" in view.status_label.text()
        view.translate_button.click()
        await settle(view)
        assert [item["text"] for item in transport.sent] == CORES[:3] + CORES[2:]
        first, resumed = transport.preferences
        assert re.fullmatch("retranslate=[0-9a-f]{32}", first) and resumed == first
        assert transport.requests[-1]["scope"][0]["start"] == PIECES[2].start
        assert view.target_edit.raw_text() == written(4)
        view.undo_button.click()
        assert not view.undo_button.isEnabled()
        assert store.ownership is before and view.target_edit.raw_text() == old
        view.redo_button.click()
        assert store.ownership.target == view.target_edit.raw_text() == written(4)
        view.close()
    asyncio.run(scenario())


def test_a_failure_at_piece_three_keeps_pieces_one_and_two_and_a_retry_resumes_there(qapp) -> None:
    async def scenario():
        reference, reference_sent = await uninterrupted()
        assert reference == written(4)
        gate = asyncio.Event()
        transport = Transport(fail={3: failure()}, gate={4: gate})
        view = make_view(transport)
        view.translate_button.click()
        await settle(view)
        # Pieces 1 and 2 are in the target, with their separators, as one edit.
        assert view.target_edit.raw_text() == written(2)
        assert view.target_edit.raw_text().endswith("\n\n")
        assert view.undo_button.isEnabled()
        assert view.status_label.text() == failed_text(3, 2)
        assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_RETRY
        assert view.translate_button.isEnabled()

        view.translate_button.click()
        await transport.reached(4)
        assert view.status_label.text() == strings.MANUSCRIPT_TRANSLATE_RETRYING.format(index=3, total=4)
        gate.set()
        await settle(view)
        first, resumed = transport.requests
        assert transport.preferences == [None, "resume"]
        assert first["scope"] == [{"start": 0, "end": len(SOURCE)}]
        assert resumed["scope"] == [{"start": PIECES[2].start, "end": len(SOURCE)}]
        assert [(r["start"], r["end"]) for r in resumed["done"]] == [(p.start, p.end) for p in PIECES[:2]]
        assert transport.sent[3]["text"] == CORES[2] and transport.sent[3] == reference_sent[2]
        assert [b["text"] for b in transport.sent] == CORES[:3] + CORES[2:]
        assert view.target_edit.raw_text() == reference
        assert not view.status_label.text()
        # All four scripted replies are the original text in square brackets.
        assert "第 1 段" in view.delivery_banner.message_text
        assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE
        view.undo_button.click()
        assert view.target_edit.raw_text() == written(2)
        view.undo_button.click()
        assert view.target_edit.raw_text() == "" and not view.undo_button.isEnabled()
    asyncio.run(scenario())


@pytest.mark.parametrize("repeat", [False, True], ids=["returned-source", "carried-over-line"])
def test_delivery_check_offers_scoped_retranslation_and_local_approval(qapp, tmp_path, repeat) -> None:
    async def scenario():
        middle = "\n".join(f"第{i}步，沿着标记穿过山谷，和同伴一起找到传送点再回来。" for i in range(1, 43))
        before, after = "🪴" + CORES[0], CORES[-1]
        tail = "A lighthouse keeper waited for the ferry at the old pier."
        first = f"🛶 First.\n{tail}" if repeat else "First."
        if repeat:
            middle = "绕过山谷，等同伴回来再传送。" * 80
        answer = f"🪴 A path.\n{tail}\nAnd the next step." if repeat else middle
        transport = Transport(answers={1: first, 2: answer, 3: "Last.", 4: "Middle."})
        view = make_view(transport, f"{before}\n\n{middle}\n\n{after}")
        view.resize(880, 680)
        view.show()
        try:
            view.translate_button.click()
            await settle(view)
            qapp.processEvents()
            banner = view.delivery_banner
            assert banner.isVisible() and "第 2 段" in banner.message_text
            assert not view._controller.edits.ownership.resumable
            a, b = len(before) + 2, len(before) + 2 + len(middle)

            def click(label):
                next(btn for btn in banner.findChildren(QPushButton) if btn.isVisible() and btn.text() == label).click()

            click("对照这段")
            assert view.source_edit.raw_selection() == (a, b)
            assert view.target_edit.selected_raw_text() == (tail if repeat else middle)
            click("保留这段译文" if repeat else "这次保留原文")
            assert view.target_edit.raw_text() == f"{first}\n\n{answer}\n\nLast."
            assert not banner.is_showing() and len(transport.sent) == 3
            assert [p["protected"] for p in view._controller.edits.memory_units()] == [False, True, False]
            reopened = restored_from_draft(view, transport, tmp_path)
            assert reopened.target_edit.raw_text() == view.target_edit.raw_text()
            assert not reopened._controller.edits.ownership.delivery_check
            assert [p["protected"] for p in reopened._controller.edits.memory_units()] == [False, True, False]
            reopened.close()
            await reopened._api_client.aclose()
            view.undo_button.click()
            assert banner.is_showing()
            view.redo_button.click()
            assert not banner.is_showing()
            view.undo_button.click()
            qapp.processEvents()
            click(strings.MANUSCRIPT_RETRANSLATE_SEGMENT)
            await settle(view)
            assert transport.requests[-1]["scope"] == [{"start": a, "end": b}]
            assert len(transport.sent) == 4 and not banner.is_showing()
            assert transport.preferences[0] is None
            assert re.fullmatch("retranslate=[0-9a-f]{32}", transport.preferences[1])
            assert view.target_edit.raw_text() == f"{first}\n\nMiddle.\n\nLast."
        finally:
            view.close()
            await view._api_client.aclose()

    asyncio.run(scenario())


def test_pausing_during_piece_three_keeps_pieces_one_and_two_and_continue_resumes_there(qapp) -> None:
    async def scenario():
        reference, _ = await uninterrupted()
        resumed = asyncio.Event()
        transport = Transport(gate={3: asyncio.Event(), 4: resumed})
        view = make_view(transport)
        view.translate_button.click()
        await transport.reached(3)
        assert view.status_label.text() == strings.MANUSCRIPT_TRANSLATING.format(index=3, total=4)
        assert view.cancel_button.text() == strings.MANUSCRIPT_REVIEW_PAUSE and not view.cancel_button.isHidden()
        view.cancel_button.click()
        # The cancelled task has not unwound yet. Its group must already be closed.
        session = view._controller.edits.ownership.native
        session.begin_group()
        session.end_group()
        assert view.target_edit.raw_text() == written(2)
        assert view.status_label.text() == strings.MANUSCRIPT_TRANSLATE_PAUSED.format(done=2, total=4)
        assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_CONTINUE
        # Continue at once, before the cancelled request has unwound.
        view.translate_button.click()
        await transport.reached(4)
        for _ in range(3):
            await asyncio.sleep(0)  # the cancelled request unwinds meanwhile
        assert view._translate_state == "waiting" and view._translating(), "the old task's end must not stop the new run"
        resumed.set()
        await settle(view)
        assert [b["text"] for b in transport.sent] == CORES[:3] + CORES[2:]
        assert view.target_edit.raw_text() == reference
    asyncio.run(scenario())


@pytest.mark.parametrize(("delay", "attempts"), [(0.001, 4), (0.04, 2)])
def test_stalled_rate_limit_pauses_then_resumes_only_missing_units(qapp, monkeypatch, delay, attempts):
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
        view = make_view(respond, source)
        try:
            view.translate_button.click()
            await settle(view)
            assert len(requests) == attempts + 2
            assert view.target_edit.raw_text().strip() == "A"
            assert requests[2]["done"] and all(r["done"] == requests[2]["done"] for r in requests[2:])
            assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_CONTINUE
            view.translate_button.click()
            await settle(view)
            assert requests[-1]["done"] == requests[2]["done"]
            assert view.target_edit.raw_text().split() == ["A", "B"]
        finally:
            await view._api_client.aclose()
            view.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("code", ["rate_limited", "llm_budget_exhausted"])
def test_a_quota_answer_pauses_instead_of_failing(qapp, code) -> None:
    async def scenario():
        reference, _ = await uninterrupted()
        transport = Transport(fail={2: failure(code, 429)})
        view = make_view(transport)
        view.translate_button.click()
        await settle(view)
        assert view.status_label.text() == strings.MANUSCRIPT_TRANSLATE_QUOTA.format(done=1, total=4)
        assert view.target_edit.raw_text() == written(1)
        assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_CONTINUE
        view.translate_button.click()
        await settle(view)
        assert transport.sent[2]["text"] == CORES[1] and view.target_edit.raw_text() == reference
    asyncio.run(scenario())


def test_the_four_states_and_their_buttons_read_differently(qapp) -> None:
    async def scenario():
        first, third = asyncio.Event(), asyncio.Event()
        transport = Transport(fail={2: failure()}, gate={1: first, 3: third})
        view = make_view(transport)
        idle = (view.translate_button.text(), view.translate_button.toolTip())
        seen = {}

        def look(state):
            seen[state] = (view.status_label.text(), view.cancel_button.text(), view.translate_button.text(),
                           view.translate_button.accessibleName(), view.segments_page.translate_segment_button.text())

        view.translate_button.click()
        await transport.reached(1)
        look("waiting")
        first.set()
        await settle(view)
        look("failed")
        view.translate_button.click()
        await transport.reached(3)
        look("retrying")
        view.cancel_button.click()
        look("paused")

        expected = {
            "waiting": strings.MANUSCRIPT_TRANSLATING.format(index=1, total=4),
            "retrying": strings.MANUSCRIPT_TRANSLATE_RETRYING.format(index=2, total=4),
            "paused": strings.MANUSCRIPT_TRANSLATE_PAUSED.format(done=1, total=4),
            "failed": failed_text(2, 1),
        }
        assert {state: seen[state][0] for state in seen} == expected
        assert len(set(expected.values())) == 4
        # While a request is in flight the cancel button reads pause; once it
        # stopped, the translate button offers the next step.
        assert seen["waiting"][1] == seen["retrying"][1] == strings.MANUSCRIPT_REVIEW_PAUSE
        assert seen["paused"][2:] == (strings.MANUSCRIPT_TRANSLATE_CONTINUE,) * 3
        assert seen["failed"][2:] == (strings.MANUSCRIPT_TRANSLATE_RETRY,) * 3
        assert idle[0] == strings.MANUSCRIPT_TRANSLATE and strings.MANUSCRIPT_TRANSLATE in idle[1]
        actions = {strings.MANUSCRIPT_REVIEW_PAUSE, strings.MANUSCRIPT_TRANSLATE_CONTINUE,
                   strings.MANUSCRIPT_TRANSLATE_RETRY, strings.MANUSCRIPT_TRANSLATE}
        assert len(actions) == 4
    asyncio.run(scenario())


def test_one_undo_removes_the_partial_write_and_the_next_press_starts_over(qapp) -> None:
    async def scenario():
        reference, _ = await uninterrupted()
        transport = Transport(fail={3: failure()})
        view = make_view(transport)
        view.translate_button.click()
        await settle(view)
        assert view.target_edit.raw_text() == written(2)
        view.undo_button.click()
        assert view.target_edit.raw_text() == "" and not view.undo_button.isEnabled()
        assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE
        assert view.status_label.text() != failed_text(3, 2)
        view.redo_button.click()
        assert view.target_edit.raw_text() == written(2)
        assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_RESUME
        view.undo_button.click()
        view.translate_button.click()
        await settle(view)
        assert [b["text"] for b in transport.sent] == CORES[:3] + CORES
        assert view.target_edit.raw_text() == reference
    asyncio.run(scenario())


@pytest.mark.parametrize("side", ["source", "target"])
def test_editing_after_a_failure_recomputes_remaining_paragraphs(qapp, side) -> None:
    async def scenario():
        transport = Transport(fail={3: failure()})
        view = make_view(transport)
        view.translate_button.click()
        await settle(view)
        assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_RETRY
        editor = view.source_edit if side == "source" else view.target_edit
        editor.moveCursor(QTextCursor.MoveOperation.End)
        ime = QInputMethodEvent()
        ime.setCommitString("丁")
        QApplication.sendEvent(editor, ime)
        assert view.translate_button.text() != strings.MANUSCRIPT_TRANSLATE_RETRY
        assert view.status_label.text() != failed_text(3, 2)
        if side == "target":
            assert view.translate_button.text() == "核对对应"
            view.translate_button.click()
            picker = view.findChild(PairingDialog)
            assert picker.isVisible() and len(transport.sent) == 3
            for lane in picker.lists:
                lane.setCurrentIndex(lane.model().index(2))
            picker.choose("align")
            picker.accept()
        assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_RESUME
        view.translate_button.click()
        await settle(view)
        if side == "target":
            assert view.target_edit.raw_text() == written(2) + "丁\n\n[" + CORES[3] + "]"
        else:
            assert view.target_edit.raw_text() == written(4)[:-1] + "丁]"
    asyncio.run(scenario())


def test_failure_or_pause_after_source_edit_keeps_real_reason_and_continues_on_edited_text(qapp) -> None:
    async def scenario():
        # 1. Server error after an in-flight source edit preserves the real failure state & message, and Retry finishes.
        gate = asyncio.Event()
        transport = Transport(fail={3: failure()}, gate={3: gate})
        view = make_view(transport)
        view.translate_button.click()
        await transport.reached(3)
        view.source_edit.moveCursor(QTextCursor.MoveOperation.End)
        view.source_edit.insertPlainText("丁")
        gate.set()
        await settle(view)
        assert view.target_edit.raw_text() == written(2) and len(view._controller.edits.history.undo) == 2
        assert view.status_label.text() == failed_text(3, 2)
        view.translate_button.click()
        await settle(view)
        assert view._translate_state == "idle"
        assert view.target_edit.raw_text() == written(4)[:-1] + "丁]"
        await view._api_client.aclose()
        view.close()

        # 2. Pausing after an in-flight source edit preserves the paused state and Continue finishes on edited text.
        gate2 = asyncio.Event()
        transport2 = Transport(gate={3: gate2})
        view2 = make_view(transport2)
        view2.translate_button.click()
        await transport2.reached(3)
        view2.source_edit.moveCursor(QTextCursor.MoveOperation.End)
        view2.source_edit.insertPlainText("戊")
        view2.cancel_button.click()
        assert view2.status_label.text() == strings.MANUSCRIPT_TRANSLATE_PAUSED.format(done=2, total=4)
        gate2.set()
        view2.translate_button.click()
        await settle(view2)
        assert view2._translate_state == "idle"
        assert view2.target_edit.raw_text() == written(4)[:-1] + "戊]"
        await view2._api_client.aclose()
        view2.close()
    asyncio.run(scenario())


def test_a_failed_single_segment_is_offered_again(qapp) -> None:
    source, target = "甲。\n\n乙。\n\n丙。", "A.\n\nC."

    def span(text, quote):
        start = text.index(quote)
        return {"start": start, "end": start + len(quote), "text": quote}
    alignments = [{"source": span(source, "甲。"), "target": span(target, "A.")},
                  {"source": span(source, "乙。"), "target": None},
                  {"source": span(source, "丙。"), "target": span(target, "C.")}]

    async def scenario():
        transport = Transport(fail={1: failure()})
        view = make_view(transport, source, target, alignments)
        view.segments_track_button.click()
        view.segments_page.segment_list.setCurrentRow([p.status for p in view._controller.edits.current_pairs()].index("untranslated"))
        view.segments_page.translate_segment_button.click()
        await settle(view)
        assert view.target_edit.raw_text() == target
        assert view.status_label.text() == strings.MANUSCRIPT_TRANSLATE_SEGMENT_EMPTY_FAILED.format(
            reason=strings.ERROR_MSG_INTERNAL)
        assert view.segments_page.translate_segment_button.text() == strings.MANUSCRIPT_TRANSLATE_RETRY
        view.segments_page.translate_segment_button.click()
        await settle(view)
        assert [b["text"] for b in transport.sent] == ["乙。", "乙。"]
        assert view.target_edit.raw_text() == "A.\n\n[乙。]\n\nC."
        # The review service now groups all three sentences. The completed
        # middle sentence must not select that larger retranslation scope.
        assert view._current_segment() is None
        assert view.segments_page.translate_segment_button.isHidden()
        assert view.segments_page.translate_segment_button.text() == strings.MANUSCRIPT_TRANSLATE_SEGMENT
    asyncio.run(scenario())


def test_review_splits_a_long_answer_without_changing_its_source_unit(qapp) -> None:
    """A review window isn't a translation unit. A long answer can use several."""
    p1 = "今汐在今州城主持议事。" * 100
    # Paragraph 2 has <= 1,800 Chinese scalars (1 piece, 2 sentences), while its
    # English translation exceeds 1,800 scalars and splits into 3 sentences.
    p2 = ("椿静静站在红椿蕊树下，" * 60) + "等候今州来信。" + ("声骸的频率仍在回响，" * 60) + "夜色渐深。"
    source = f"{p1}\n\n{p2}"

    class MismatchTransport:
        def __init__(self) -> None:
            self.calls = 0

        async def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["document-translation-v1"], "request_id": "caps"})
            return ds.answer(request, "Jinhsi presided over the council in Jinzhou. " * 15 + "\n\n"
                + "Camellya stood quietly beneath the Red Camellia tree, " * 22 + "waiting for word. "
                + "A second sentence was added here by the model. "
                + "The Echoes resonated across the courtyard, " * 22 + "as night deepened.")

    async def scenario():
        client = ApiClient("https://example.invalid", token_provider=lambda: "test-token",
                           _test_transport=httpx.MockTransport(MismatchTransport()))
        view = ManuscriptView(client)
        view.resize(1280, 800)
        view.show()
        try:
            value = empty_workfile()
            value.update(source=source, target="", direction="en")
            view._replace_document(value)
            view._update_controls()
            view.translate_button.click()
            await settle(view)
            qapp.processEvents()

            pairs = view._controller.edits.current_pairs()
            assert len(pairs) > 2 and all(p.status == "ready" for p in pairs)
            assert all(p.source.core_end - p.source.core_start <= SEGMENT_LIMIT and
                       p.target.core_end - p.target.core_start <= SEGMENT_LIMIT for p in pairs)
            owned = view._controller.edits.ownership
            assert len(owned.planned.done) == 1 and not owned.planned.unresolved
            assert view.status_label.text() == strings.MANUSCRIPT_TRANSLATED
        finally:
            view.close()
            await client.aclose()

    asyncio.run(scenario())


def test_a_resumed_run_does_not_report_pairs_it_cannot_judge_yet(qapp) -> None:
    """A paused stream retains exact completed and pending ranges."""
    async def scenario():
        pause, resume = asyncio.Event(), asyncio.Event()
        transport = Transport(gate={2: pause, 3: resume})
        view = make_view(transport)
        view.resize(1280, 800)
        view.show()
        view.segments_track_button.click()
        try:
            view.translate_button.click()
            await transport.reached(2)
            view.cancel_button.click()
            assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_CONTINUE
            assert view.target_edit.raw_text() == written(1)
            assert not view._translating()
            assert [p.status for p in view._controller.edits.current_pairs()] == ["ready"] + ["untranslated"] * 3
            assert strings.MANUSCRIPT_SEGMENT_STATUS["untranslated"] in view.segments_page.segment_list.model().index(1, 0).data()

            view.translate_button.click()
            await transport.reached(3)
            assert view._translating()
            pairs = view._controller.edits.current_pairs()
            assert [pair.status for pair in pairs] == ["ready"] + ["untranslated"] * 3
            model = view.segments_page.segment_list.model()
            translating = strings.MANUSCRIPT_SEGMENT_STATUS["translating"]
            assert [translating in model.index(i, 0).data() for i in range(4)] == [False, True, True, True]
            view.segments_page.segment_list.setCurrentRow(2)
            qapp.processEvents()
            assert view.segments_page.segment_hint.text() == strings.MANUSCRIPT_SEGMENT_HINT["translating"]

            resume.set()
            await settle(view)
            qapp.processEvents()
            # The run finished, so the pairing is judged again for real.
            pairs = view._controller.edits.current_pairs()
            assert [pair.status for pair in pairs] == ["ready", "ready", "ready", "ready"]
            assert all(translating not in model.index(i, 0).data() for i in range(4))
        finally:
            view.close()

    asyncio.run(scenario())


def test_a_failed_run_that_writes_nothing_puts_the_real_verdict_back(qapp) -> None:
    """A failure before the first finished piece writes nothing, so nothing
    else would rebuild the rows: they used to keep "翻译中，等待配对" for good.
    """
    async def scenario():
        pause = asyncio.Event()
        transport = Transport(fail={3: failure()}, gate={2: pause})
        view = make_view(transport)
        view.resize(1280, 800)
        view.show()
        view.segments_track_button.click()
        try:
            view.translate_button.click()
            await transport.reached(2)
            view.cancel_button.click()
            assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_CONTINUE
            before = view.target_edit.raw_text()
            assert before == written(1)

            view.translate_button.click()
            await settle(view)
            qapp.processEvents()

            assert view._translate_state == "failed"
            assert view.target_edit.raw_text() == before, "the failed piece wrote nothing"
            pairs = view._controller.edits.current_pairs()
            assert [pair.status for pair in pairs] == ["ready"] + ["untranslated"] * 3
            model = view.segments_page.segment_list.model()
            for i in range(1, 4):
                row = model.index(i, 0).data()
                assert strings.MANUSCRIPT_SEGMENT_STATUS["untranslated"] in row
                assert strings.MANUSCRIPT_SEGMENT_STATUS["translating"] not in row
        finally:
            view.close()

    asyncio.run(scenario())


def test_reopened_continuity_retranslate_and_recovery_banner(qapp, tmp_path) -> None:
    """Reopened untranslated segments batch-resume with alignments preserved,
    single-segment retranslate + undo restores prior text/alignments, and
    startup recovery banner offers restore/discard."""
    from wuwaterm_client.recovery import load_recovery, save_recovery

    async def scenario():
        p1 = "甲一。" + "文" * 980
        p2 = "甲二。" + "文" * 980
        p3 = "甲三。" + "文" * 980
        sep = "\n\n"
        source = f"{p1}{sep}{p2}{sep}{p3}"
        target = "Alpha one." + "x" * 980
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
        rec_path = tmp_path / "recovery" / "draft.json"
        client = ApiClient("https://example.invalid", token_provider=lambda: "test-token",
                           _test_transport=httpx.MockTransport(Transport()))
        view = ManuscriptView(client, recovery_path=rec_path)
        view.resize(1280, 800)
        view.show()
        try:
            value = empty_workfile()
            value.update(source=source, target=target, direction="en", alignments=alignments)
            view._replace_document(value)
            view._update_controls()
            assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_RESUME

            view.translate_button.click()
            await settle(view)
            t2 = f"[{p2}]"
            t3 = f"[{p3}]"
            assert view.target_edit.raw_text() == f"{target}\n\n{t2}\n\n{t3}"
            assert len(alignment_rows(view._controller.edits.ownership)) == 3
            assert alignment_rows(view._controller.edits.ownership)[1]["target"]["text"] == t2
            assert alignment_rows(view._controller.edits.ownership)[2]["target"]["text"] == t3
            # Immediate recovery snapshot written on dirty translation.
            view._drafts.wait()
            assert load_recovery(rec_path).status == "valid"

            # Single-segment retranslate + undo restores prior target and alignments.
            view.segments_track_button.click()
            view.segments_page.segment_list.setCurrentRow(0)
            qapp.processEvents()
            assert view.segments_page.translate_segment_button.isVisible()
            assert view.segments_page.translate_segment_button.text() == strings.MANUSCRIPT_RETRANSLATE_SEGMENT
            # This translation came from a file. Replacing it needs consent.
            consent = []
            view._confirm_retranslate_protected = lambda n: consent.append(n) or True
            view.segments_page.translate_segment_button.click()
            await settle(view)
            assert len(consent) == 1
            t1 = f"[{p1}]"
            assert view.target_edit.raw_text() == f"{t1}\n\n{t2}\n\n{t3}"
            assert alignment_rows(view._controller.edits.ownership)[0]["target"]["text"] == t1
            assert alignment_rows(view._controller.edits.ownership)[1]["target"]["text"] == t2
            view.undo_button.click()
            assert view.target_edit.raw_text() == f"{target}\n\n{t2}\n\n{t3}"
            assert alignment_rows(view._controller.edits.ownership)[0]["target"]["text"] == target
            assert alignment_rows(view._controller.edits.ownership)[1]["target"]["text"] == t2
        finally:
            view.close()

        # A window that is gone left its draft; the next one writes its own.
        saved_draft = empty_workfile()
        saved_draft.update(source="甲一。", target="Recovered target.", direction="en")
        left, own = rec_path.with_name("draft-left.json"), rec_path.with_name("draft-next.json")
        save_recovery(left, saved_draft)
        restarted = ManuscriptView(client, recovery_path=own)
        try:
            assert restarted.recovery_banner.is_showing()
            assert strings.RECOVERY_RESTORE_BUTTON in [
                btn.text() for btn in restarted.recovery_banner._actions_host.findChildren(type(restarted.undo_button))
            ]
            # Trigger restore action on recovery banner.
            restore_btn = next(
                btn for btn in restarted.recovery_banner._actions_host.findChildren(type(restarted.undo_button))
                if btn.text() == strings.RECOVERY_RESTORE_BUTTON
            )
            restore_btn.click()
            assert not restarted.recovery_banner.is_showing()
            assert restarted.target_edit.raw_text() == "Recovered target."
            assert restarted.document_dirty
            restarted._drafts.wait()
            # The restored draft is now this window's: same file.
            assert restarted._recovery_path == left and load_recovery(left).status == "valid"
            assert not own.exists()
        finally:
            restarted.cancel_background_work(clear_recovery_draft=True)
            restarted.close()

        # Corrupt draft banner shows without crashing and can be discarded cleanly.
        left.write_text("{corrupt", encoding="utf-8")
        corrupt_view = ManuscriptView(client, recovery_path=own)
        try:
            assert corrupt_view.recovery_banner.is_showing()
            assert corrupt_view.recovery_banner.message_text == strings.RECOVERY_DRAFT_CORRUPT_BANNER
            discard_btn = next(
                btn for btn in corrupt_view.recovery_banner._actions_host.findChildren(type(corrupt_view.undo_button))
                if btn.text() == strings.RECOVERY_DISCARD_BUTTON
            )
            discard_btn.click()
            assert not corrupt_view.recovery_banner.is_showing()
            assert not left.exists()
        finally:
            corrupt_view.cancel_background_work()
            corrupt_view.close()
            await client.aclose()

        # Pending startup recovery draft MUST survive a clean window close when the user never acted on the banner.
        save_recovery(left, saved_draft)
        untouched_view = ManuscriptView(client, recovery_path=own)
        try:
            assert untouched_view.recovery_banner.is_showing()
            untouched_view.cancel_background_work(clear_recovery_draft=True)
            assert load_recovery(left).status == "valid"
        finally:
            untouched_view.close()

        # _replace_one on aligned target remaps alignments cleanly + _save_recovery_snapshot survives WorkfileError.
        rep_view = ManuscriptView(client, recovery_path=rec_path)
        try:
            p_a = "今汐。" + "文" * 980
            p_b = "第二。" + "文" * 980
            t_a = "Someone." + "x" * 980
            t_b = "Two." + "y" * 980
            rep_src = f"{p_a}\n\n{p_b}"
            rep_tgt = f"{t_a}\n\n{t_b}"
            rep_payload = empty_workfile()
            rep_payload.update(
                source=rep_src,
                target=rep_tgt,
                direction="en",
                alignments=[
                    {"source": {"start": 0, "end": len(p_a), "text": p_a}, "target": {"start": 0, "end": len(t_a), "text": t_a}},
                    {"source": {"start": len(p_a) + 2, "end": len(rep_src), "text": p_b}, "target": {"start": len(t_a) + 2, "end": len(rep_tgt), "text": t_b}},
                ],
            )
            rep_view._replace_document(rep_payload)
            from test_manuscript_view import _segment_report
            rep_view._controller.host.show_term_report(_segment_report(rep_src, rep_tgt, [{
                "id": "0:2:今汐", "rule_id": "term", "verdict": "confirmed_conflict",
                "source_span": {"start": 0, "end": 2, "text": "今汐"},
                "target_span": {"start": 0, "end": 7, "text": "Someone"},
                "candidates": [{"zh": "今汐", "en": "Jinhsi", "category": "resonator", "sources": [], "candidate_id": "b" * 64}],
                "candidates_truncated": False,
            }]))
            assert rep_view.select_finding_index(0)
            rep_view.terms_page.replacement_edit.setText("Jinhsi")
            rep_view.terms_page.replace_button.click()
            t_a_new = "Jinhsi." + "x" * 980
            assert rep_view.target_edit.raw_text() == f"{t_a_new}\n\n{t_b}"
            assert alignment_rows(rep_view._controller.edits.ownership)[0]["target"]["text"] == t_a_new
            assert alignment_rows(rep_view._controller.edits.ownership)[1]["target"]["text"] == t_b
            rep_view.undo_button.click()
            assert alignment_rows(rep_view._controller.edits.ownership)[0]["target"]["text"] == t_a

            # _save_recovery_snapshot never raises WorkfileError (even with invalid choices).
            rep_view._payload["choices"] = [{"source": "bad"}]  # type: ignore[list-item]
            rep_view._save_recovery_snapshot()
        finally:
            rep_view.close()
            await client.aclose()

    asyncio.run(scenario())


class InterruptedDraft(httpx.AsyncByteStream):
    """Yield a real stream frame, then let the test interrupt it while it is visible."""

    def __init__(self):
        self.visible = asyncio.Event()
        self.fail = asyncio.Event()

    async def __aiter__(self):
        yield ds.begin(len(self.units))
        for i, unit in enumerate(self.units):
            yield ds.frame("unit", **unit)
            if i == len(self.units)-1:
                yield ds.frame("draft", start=unit["start"], text="Still translating")
            else:
                yield ds.frame("segment", **unit, text="First line.\n"*60, kind="llm", dictionary_miss=False)
        self.visible.set()
        await self.fail.wait()
        yield b'event: error\ndata: {"code":"internal","request_id":"b"}\n\n'

    def __call__(self, request):
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={"api_version": "v1", "request_id": "caps",
                                             "capabilities": ["document-translation-v1"]})
        body = json.loads(request.content)
        self.units = list(ds.spans(body))
        if self.units[0]["start"] == 0:
            self.units = [{"start": p.start, "end": min(p.end, len(body["source"])),
                               "core_start": p.core_start, "core_end": p.core_end} for p in PIECES[:2]]
        return httpx.Response(200, stream=self)


@pytest.mark.parametrize("pause", [True, False])
def test_interrupted_second_piece_keeps_only_checked_prefix(qapp, pause) -> None:
    first = "First line.\n" * 60
    stream = InterruptedDraft()
    view = make_view(stream, source="\n\n".join(CORES[:2]))
    view.resize(900, 600)
    view.show()

    async def run():
        view.translate_button.click()
        await asyncio.wait_for(stream.visible.wait(), 2)
        qapp.processEvents()
        assert view.preview.isVisible() and view.preview.toPlainText().endswith("Still translating")
        assert view.preview.viewport().rect().intersects(view.preview.cursorRect())
        highlight, = view.preview.extraSelections()
        assert highlight.cursor.selectedText() == "Still translating"
        if pause:
            view.cancel_button.click()
        else:
            stream.fail.set()
        await settle(view)
        await view._api_client.aclose()

    try:
        asyncio.run(run())
        assert view.preview.isHidden() and view.target_edit.isVisible()
        assert view.target_edit.toPlainText().strip() == first.strip()
        expected = (strings.MANUSCRIPT_TRANSLATE_PAUSED.format(done=1, total=2) if pause else
                    strings.MANUSCRIPT_TRANSLATE_FAILED.format(index=2, total=2, done=1, reason=strings.ERROR_MSG_INTERNAL))
        assert view.status_label.text() == expected
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_late_retranslation_respects_the_live_occurrence_and_fresh_approval(qapp):
    from PySide6.QtCore import QMimeData

    from wuwaterm_client.document.ownership import Document

    async def scenario(action):
        gate = asyncio.Event()
        transport = Transport(gate={1: gate}, answers={1: "Later reply."})
        source, target = "今汐到了。\n\n今汐到了。", "Jinhsi came.\n\nJinhsi came."
        doc = Document.seed(source, target, [
            {"start": a, "end": a + 5, "left": x, "right": x + 12, "drafted": True} for a, x in [(0, 0), (7, 14)]
        ])
        view = make_view(transport)
        view._replace_document(dict(empty_workfile(), source=source, target=target, direction="en"), None, doc)
        store = view._controller.edits
        try:
            if action == "whole":
                view.source_edit.translateRequested.emit(True)
            else:
                view._controller.translator.translate_range(7, 12)
            await transport.reached(1)
            if action in ("confirm", "whole"):
                assert store.confirm(store.active_memory_context(None, 1)[0], "en")
                view._update_controls()
            elif action == "elsewhere":
                view.source_edit.textCursor().insertText("第一处")
                view.target_edit.textCursor().insertText("First 🌙 ")
            else:
                editor = view.source_edit if action == "source" else view.target_edit
                at = editor.raw_text().rindex("\n") + 2
                cursor = editor.textCursor()
                cursor.setPosition(at)
                cursor.setPosition(at + 2, QTextCursor.MoveMode.KeepAnchor)
                editor.setTextCursor(cursor)
                mime = QMimeData()
                mime.setText(editor.selected_raw_text() if action != "undo" else "NEW")
                editor.insertFromMimeData(mime)
                if action == "undo":
                    view.undo_button.click()
            before = store.ownership
            gate.set()
            await settle(view)
            assert len(transport.sent) == 1
            if action == "elsewhere":
                assert view.target_edit.raw_text() == "First 🌙 Jinhsi came.\n\nLater reply."
                assert view.status_label.text().startswith(strings.MANUSCRIPT_RETRANSLATED)
                view.undo_button.click()
                assert store.ownership is before
                view.redo_button.click()
                assert view.target_edit.raw_text().endswith("Later reply.")
            else:
                assert store.ownership is before
                assert view.target_edit.raw_text() == target
        finally:
            gate.set()
            view.cancel_background_work(clear_recovery_draft=True)
            view.close()
            await view._api_client.aclose()

    for action in ("elsewhere", "source", "target", "undo", "confirm", "whole"):
        asyncio.run(scenario(action))


def test_failed_segment_retranslation_reveals_original_without_undo(qapp) -> None:
    stream = InterruptedDraft()
    original = "\n\n".join(line * 100 for line in ("First line.", "Second line."))
    src = "\n\n".join(CORES[:2])
    from wuwaterm_client.document.ownership import Document
    from wuwaterm_client.segmentation import _core, _paragraph_ranges
    view = make_view(stream, source=src, target=original)
    doc = Document.seed(src, original, [
        {"start": a, "end": b, "left": x, "right": y, "drafted": True}
        for s, t in zip(_paragraph_ranges(src), _paragraph_ranges(original))
        for a, b in [_core(src, *s)] for x, y in [_core(original, *t)]])
    view._replace_document(dict(empty_workfile(), source=src, target=original, direction="en"), None, doc)
    view.show()

    async def run():
        view.segments_track_button.click()
        view.segments_page.segment_list.setCurrentRow(1)
        view.segments_page.translate_segment_button.click()
        await asyncio.wait_for(stream.visible.wait(), 2)
        assert view.preview.isVisible() and "Still translating" in view.preview.toPlainText()
        stream.fail.set()
        await settle(view)
        await view._api_client.aclose()

    try:
        asyncio.run(run())
        assert view.preview.isHidden() and view.target_edit.isVisible()
        assert view.target_edit.toPlainText() == original
        assert view.status_label.text() == strings.MANUSCRIPT_RETRANSLATE_FAILED.format(
            reason=strings.ERROR_MSG_INTERNAL)
        assert not view.undo_button.isEnabled()
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_single_segment_retranslate_prompts_for_human_text_and_aborts_on_change(qapp) -> None:
    """Single-segment retranslation via the button prompts on edited/confirmed text,
    skips prompts on pure machine, aborts on edits during a modal decision and
    refuses to replace unconfirmed text merely because the counts agree."""
    from PySide6.QtGui import QTextCursor

    from wuwaterm_client import manuscript
    from wuwaterm_client.document import ownership as ow

    src = "\n\n".join(CORES[:2])
    t0, t1 = "Alpha " * 160, "Beta " * 160
    tgt = f"{t0.strip()}\n\n{t1.strip()}"
    doc = ow.Document.seed(src, tgt, [
        {"start": 0, "end": len(CORES[0]), "left": 0, "right": len(t0.strip()), "drafted": True},
        {"start": len(CORES[0]) + 2, "end": len(src), "left": len(t0.strip()) + 2, "right": len(tgt), "drafted": True},
    ])

    view = make_view(Transport())
    view.show()
    try:
        wf = manuscript.empty_workfile()
        wf.update(source=doc.source, target=doc.target, direction="en")
        view._replace_document(wf, None, doc.fork())

        # Edit segment 0 through the real target editor; segment 1 stays pure machine.
        cur = view.target_edit.textCursor()
        cur.setPosition(0)
        cur.insertText("Hand ")
        view.target_edit.setTextCursor(cur)
        qapp.processEvents()
        edited_target = view.target_edit.toPlainText()

        asked: list[int] = []
        launched: list[object] = []
        view._controller.translator._launch = lambda run: launched.append(run)
        view.segments_track_button.click()
        qapp.processEvents()

        # 1. Edited segment 0 via button click prompts and respects cancel (text untouched).
        view.segments_page.segment_list.setCurrentRow(0)
        view._confirm_retranslate_protected = lambda n: (asked.append(n), False)[1]
        view.segments_page.translate_segment_button.click()
        assert asked == [1] and not launched
        assert view.target_edit.toPlainText() == edited_target
        assert view.status_label.text() == strings.MANUSCRIPT_RETRANSLATE_PROTECTED_CANCELLED

        # 2. Mutating the manuscript while the dialog is open aborts without sending.
        def mutate_while_open(n: int) -> bool:
            asked.append(n)
            mcur = view.target_edit.textCursor()
            mcur.setPosition(0)
            mcur.insertText("Changed ")
            qapp.processEvents()
            return True

        view._confirm_retranslate_protected = mutate_while_open
        view.segments_page.translate_segment_button.click()
        assert asked == [1, 1] and not launched
        assert view.status_label.text() == strings.MANUSCRIPT_TRANSLATE_CHANGED

        # 3. Pure machine segment 1 via button click launches without prompting.
        view._refresh_segments()
        view.segments_page.segment_list.setCurrentRow(1)
        view._confirm_retranslate_protected = lambda n: (asked.append(n), False)[1]
        view.segments_page.translate_segment_button.click()
        assert asked == [1, 1] and len(launched) == 1

        # 4. Confirming segment 1 makes the same button click prompt and respect cancel.
        edits = view._controller.edits
        assert edits.confirm(edits.active_memory_context(None, 1)[0], "en")
        view.segments_page.translate_segment_button.click()
        assert asked == [1, 1, 1] and len(launched) == 1

        # 5. A file without a confirmed link never authorises a replacement.
        wf_old = manuscript.empty_workfile()
        wf_old.update(source=src, target=tgt, direction="en")
        view._replace_document(wf_old, None)
        asked.clear()
        launched.clear()
        view.segments_track_button.click()
        view.segments_page.segment_list.setCurrentRow(0)
        view._confirm_retranslate_protected = lambda n: (asked.append(n), False)[1]
        view.segments_page.translate_segment_button.click()
        assert not asked and not launched
        assert view._controller.edits.record_alignment(view._controller.edits.ownership, "confirm")
        view._refresh_segments()
        view.segments_page.translate_segment_button.click()
        assert asked == [1] and not launched

        # 6. Equal counts after an insertion propose a check, not a replacement.
        def load_counted_doc() -> None:
            wf_cnt = manuscript.empty_workfile()
            wf_cnt.update(source="甲。\n\n乙。\n\n丙。", target="", direction="en")
            view._replace_document(wf_cnt, None)
            tcur = view.target_edit.textCursor()
            tcur.select(QTextCursor.SelectionType.Document)
            tcur.insertText("A.\n\nC.")
            tcur.setPosition(4)
            tcur.insertText("B.\n\n")
            qapp.processEvents()

        load_counted_doc()
        launched.clear()
        view.translate_button.click()
        assert not launched
        assert len(ow.plan(view._controller.edits.ownership).proposed) == 3
        view.translate_button.click()
        assert not launched and len(ow.plan(view._controller.edits.ownership).unresolved) == 1

        load_counted_doc()
        asked.clear()
        launched.clear()
        view._confirm_retranslate_protected = lambda n: (asked.append(n), False)[1]
        view._controller.translator.translate_range(0, 2)
        assert not asked and not launched
        assert ow.plan(view._controller.edits.ownership).unresolved

        # 7. Failed single-segment retranslate -> confirm segment -> retry prompts, cancels, and clears cursor.
        wf_retry = manuscript.empty_workfile()
        wf_retry.update(source=doc.source, target=doc.target, direction="en")
        view._replace_document(wf_retry, None, doc)
        view.segments_track_button.click()
        view._refresh_segments()
        view.segments_page.segment_list.setCurrentRow(1)
        asked.clear()
        launched.clear()
        view._confirm_retranslate_protected = lambda n: (asked.append(n), False)[1]
        view.segments_page.translate_segment_button.click()
        assert asked == [] and len(launched) == 1
        failed_run = launched.pop()
        view._controller.translator.translation_stopped(failed_run, "failed", "boom")
        assert view._controller.translator.resumable() is failed_run
        edits = view._controller.edits
        assert edits.confirm(edits.active_memory_context(None, 1)[0], "en")
        view.translate_button.click()
        assert asked == [1] and not launched
        assert view.status_label.text() == strings.MANUSCRIPT_RETRANSLATE_PROTECTED_CANCELLED
        assert view._controller.translator.resumable() is None
        assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE

        # 8. Pasted translation with no protected lines yet still prompts for selection and whole-doc retranslate.
        wf_paste = manuscript.empty_workfile()
        wf_paste.update(source="甲。\n\n乙。", target="", direction="en")
        view._replace_document(wf_paste, None)
        assert view._replace_side("target", "A.\n\nB.")
        asked.clear()
        launched.clear()
        view._confirm_retranslate_protected = lambda n: (asked.append(n), False)[1]
        scur = view.source_edit.textCursor()
        scur.setPosition(0)
        scur.setPosition(2, QTextCursor.MoveMode.KeepAnchor)
        view.source_edit.setTextCursor(scur)
        view.source_edit.translateRequested.emit(False)
        view.source_edit.translateRequested.emit(True)
        assert asked == [0] and not launched

        # 9. Undo after re-pairing: failed selection/segment retranslate clears cursor on next press.
        s_three = "\n\n".join(ch * 1200 + "。" for ch in "甲乙丙")
        t_three = "A.\n\nB.\n\nC."
        al_three = [
            {"source": {"start": 0, "end": 2404, "text": s_three[0:2404]}, "target": {"start": 0, "end": 2, "text": "A."}},
            {"source": {"start": 2406, "end": 3607, "text": s_three[2406:3607]}, "target": {"start": 4, "end": 10, "text": "B.\n\nC."}},
        ]
        for mode in ("selection", "segment"):
            wf_undo = manuscript.empty_workfile()
            wf_undo.update(source=s_three, target=t_three, direction="en", alignments=al_three)
            view._replace_document(wf_undo, None)
            view._update_controls()
            edits = view._controller.edits
            edits.record_alignment(edits.ownership, "align", (0, 1201), (0, 2))
            view._confirm_retranslate_protected = lambda _n: True
            assert view._payload["alignments"] is None
            launched.clear()
            if mode == "selection":
                scur = view.source_edit.textCursor()
                scur.setPosition(0)
                scur.setPosition(1201, QTextCursor.MoveMode.KeepAnchor)
                view.source_edit.setTextCursor(scur)
                view.source_edit.translateRequested.emit(False)
            else:
                view.segments_track_button.click()
                view._refresh_segments()
                view.segments_page.segment_list.setCurrentRow(0)
                view.segments_page.translate_segment_button.click()
            assert len(launched) == 1
            run = launched.pop()
            view._controller.translator.translation_stopped(run, "failed", "boom")
            assert view._controller.translator.resumable() is run
            assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_RETRY
            view.undo_button.click()
            rows = view._controller.edits.ownership.query("memory")
            assert [(row["source"], row["target"]) for row in rows if row["trusted"]] == [
                ([0, 2404], [0, 2]), ([2406, 3607], [4, 10])
            ]
            launched.clear()
            view.translate_button.click()
            assert not launched
            assert view._controller.translator.resumable() is None
            assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE

        # 10. Single-segment run with explicit alignments pausing after unit 1 keeps the resume offer.
        async def check_single_segment_pause_with_alignments() -> None:
            s_a, s_mid, s_c = "甲。", "乙" * 1200 + "。\n\n" + "丙" * 1200 + "。", "丁。"
            s_all = f"{s_a}\n\n{s_mid}\n\n{s_c}"
            t_all = "A.\n\nD."
            i_mid = s_all.index(s_mid)
            i_c = s_all.index(s_c)
            al_pause = [
                {"source": {"start": 0, "end": len(s_a), "text": s_a}, "target": {"start": 0, "end": 2, "text": "A."}},
                {"source": {"start": i_mid, "end": i_mid + len(s_mid), "text": s_mid}, "target": None},
                {"source": {"start": i_c, "end": i_c + len(s_c), "text": s_c}, "target": {"start": 4, "end": 6, "text": "D."}},
            ]
            gate = asyncio.Event()
            transport = Transport(gate={2: gate})
            pview = make_view(transport, source=s_all, target=t_all, alignments=al_pause)
            try:
                pview.segments_track_button.click()
                pview._refresh_segments()
                pview.segments_page.segment_list.setCurrentRow(1)
                pview.segments_page.translate_segment_button.click()
                await transport.reached(2)
                pview.cancel_button.click()
                gate.set()
                await settle(pview)
                assert pview.status_label.text() == "翻译已暂停，这一段已译好 1/2 部分，可以继续。"
                assert pview.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_CONTINUE
            finally:
                pview.cancel_background_work(clear_recovery_draft=True)
                pview.close()

        asyncio.run(check_single_segment_pause_with_alignments())
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_reading_earlier_draft_lines_keeps_the_first_visible_text_across_pieces(qapp) -> None:
    from PySide6.QtCore import QPoint

    view = make_view(Transport())
    view.resize(900, 600)
    view.show()
    preview = view.preview
    try:
        qapp.processEvents()
        pieces = ["\n\n".join(" ".join(f"word{i}.{j}.{k}" for k in range(40 + j)) for j in range(4)) + "\n\n"
                  for i in range(6)]
        for i in range(5):
            preview.display(pieces[i], prefix="".join(pieces[:i]))
            qapp.processEvents()
        bar = preview.verticalScrollBar()
        bar.setSliderPosition(bar.maximum())
        bar.setSliderPosition(bar.maximum() // 2)
        qapp.processEvents()

        def top_text():
            start = preview.cursorForPosition(QPoint(1, 1)).position()
            return preview.toPlainText()[start:start + 60]

        before = top_text()
        preview.display(pieces[5], prefix="".join(pieces[:5]))
        qapp.processEvents()
        assert top_text() == before
        # A blank translation leaves the editor under the drafts empty: a source scroll moves nothing there.
        view.source_edit.verticalScrollBar().setSliderPosition(2)
        qapp.processEvents()
        assert top_text() == before
        bar.setSliderPosition(bar.maximum())
        preview.display("Next", prefix="".join(pieces))
        qapp.processEvents()
        assert preview.viewport().rect().intersects(preview.cursorRect())
    finally:
        view.close()


@pytest.mark.parametrize("scrolled", ["translation", "source"])  # sync is on: either pane chooses the place
def test_batch_fill_keeps_the_reading_place_between_drafts(qapp, scrolled: str) -> None:
    from PySide6.QtCore import QPoint

    def translated(piece: int) -> str:  # every word differs, so a line of text names its place
        return " ".join(f"w{piece}.{i}" for i in range(250))

    requests: asyncio.Queue = asyncio.Queue()

    class Held(httpx.AsyncByteStream):
        """One streamed segment: the test releases its draft, then its checked text."""

        def __init__(self, text: str) -> None:
            self.length, self.text = len(text), translated(CORES.index(text))
            self.draft, self.drafted, self.land = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Frames(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield ds.begin(len(CORES)-1)
            for i, p in enumerate(PIECES[1:], 1):
                unit = {"start": p.core_start, "end": p.core_end, "core_start": p.core_start, "core_end": p.core_end}
                yield ds.frame("unit", **unit)
                text = translated(i)
                stream = Held(CORES[i])
                requests.put_nowait(stream)
                await stream.draft.wait()
                yield ds.frame("draft", start=unit["start"], text=text)
                stream.drafted.set()
                await stream.land.wait()
                yield ds.frame("segment", **unit, text=text, kind="llm", dictionary_miss=False)
            yield ds.complete(len(CORES))

    async def handler(request):
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={"api_version": "v1", "request_id": "caps",
                                             "capabilities": ["document-translation-v1"]})
        return httpx.Response(200, stream=Frames())

    # The first paragraph is translated; the other three are the blanks to fill.
    alignments = [{"source": {"start": p.core_start, "end": p.core_end, "text": core}, "target": None}
                  for p, core in zip(PIECES, CORES)]
    alignments[0]["target"] = {"start": 0, "end": len(translated(0)), "text": translated(0)}
    view = make_view(handler, target=translated(0), alignments=alignments)
    view.resize(900, 600)
    view.show()

    def shown():
        return view.preview if view.preview.isVisible() else view.target_edit

    def top_text(pane=None):
        pane = shown() if pane is None else pane
        start = pane.cursorForPosition(QPoint(1, 1)).position()
        return pane.toPlainText()[start:start + 40]

    def draft_on_screen():
        highlight, = view.preview.extraSelections()
        cursor = view.preview.textCursor()
        cursor.setPosition(highlight.cursor.selectionEnd())
        return view.preview.viewport().rect().contains(view.preview.cursorRect(cursor).center())

    async def next_request():
        stream = await asyncio.wait_for(requests.get(), 2)
        qapp.processEvents()
        return stream

    async def show_draft(stream):
        stream.draft.set()
        await asyncio.wait_for(stream.drafted.wait(), 2)
        for _ in range(3):
            await asyncio.sleep(0)
            qapp.processEvents()

    async def run():
        view.translate_button.click()
        first = await next_request()
        await show_draft(first)
        assert draft_on_screen()
        reading = top_text()
        first.land.set()
        second = await next_request()
        assert view.preview.isHidden() and top_text() == reading
        await show_draft(second)
        assert draft_on_screen()

        bar = (view.preview if scrolled == "translation" else view.source_edit).verticalScrollBar()
        bar.setSliderPosition(2)
        for _ in range(3):
            await asyncio.sleep(0)
            qapp.processEvents()
        reading = top_text()
        if scrolled == "source":  # the draft pane shows the place sync gave the editor under it
            assert reading == top_text(view.target_edit)
        second.land.set()
        third = await next_request()
        assert top_text() == reading
        await show_draft(third)
        assert view.preview.isVisible() and top_text() == reading
        third.land.set()
        await settle(view)
        qapp.processEvents()
        assert top_text() == reading
        await view._api_client.aclose()

    try:
        asyncio.run(run())
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


@pytest.mark.parametrize("ending", ["finish", "pause"])
def test_a_blank_translation_keeps_the_reading_line_when_it_is_written(qapp, ending: str, preserve_theme) -> None:
    from PySide6.QtCore import QPoint

    from wuwaterm_client import theme

    # A wider draft heading used to squeeze the source pane, triggering scroll
    # sync again when the preview handed its place back to the editor.
    theme.apply_theme(qapp, "light", zoom=150 if ending == "pause" else 100)

    def translated(piece: int) -> str:  # every word differs, so a line of text names its place
        return " ".join(f"w{piece}.{i}" for i in range(250))

    held, release = asyncio.Event(), asyncio.Event()

    class Frames(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield ds.begin(len(CORES)-0)
            for i, p in enumerate(PIECES[0:], 0):
                unit = {"start": p.start, "end": p.end, "core_start": p.core_start, "core_end": p.core_end}
                yield ds.frame("unit", **unit)
                text = translated(i)
                yield ds.frame("draft", start=unit["start"], text=text[:600])
                if i == len(CORES)-1:
                    held.set()
                    await release.wait()
                yield ds.frame("segment", **unit, text=text, kind="llm", dictionary_miss=False)
            yield ds.complete(len(CORES))

    async def handler(request):
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={"api_version": "v1", "request_id": "caps",
                                             "capabilities": ["document-translation-v1"]})
        return httpx.Response(200, stream=Frames())

    view = make_view(handler)
    view.resize(900, 600)
    view.show()

    def top_text(pane):
        start = pane.cursorForPosition(QPoint(1, 1)).position()
        return pane.toPlainText()[start:start + 40]

    async def events():
        for _ in range(20):
            await asyncio.sleep(0)
            qapp.processEvents()

    async def run():
        view.translate_button.click()
        await asyncio.wait_for(held.wait(), 2)
        await events()
        # In the second finished piece: more than a page of written text follows it.
        scroll_to_position(view.preview, view.preview.toPlainText().index("w1.50 "))
        bar = view.preview.verticalScrollBar()
        bar.setSliderPosition(bar.value() - 1)
        bar.setSliderPosition(bar.value() + 1)
        await events()
        reading, source = top_text(view.preview), view.source_edit.verticalScrollBar().value()
        widths = view.editor_splitter.sizes()
        if ending == "pause":
            view.cancel_button.click()
        else:
            release.set()
            await settle(view)
        await events()
        assert view.editor_splitter.sizes() == widths
        assert view.preview.isHidden() and top_text(view.target_edit) == reading
        assert view.source_edit.verticalScrollBar().value() == source
        release.set()
        await events()
        await view._api_client.aclose()

    try:
        asyncio.run(run())
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


@pytest.mark.parametrize("keys_in", ["translation", "source"])  # sync is on for the source
def test_a_growing_draft_stays_on_screen_until_the_reader_pages_away(qapp, keys_in: str) -> None:
    lines = "".join(f"paragraph {i} of the manuscript.\n" for i in range(200))
    view = make_view(Transport(), source=lines, target=lines)
    view.resize(900, 600)
    view.show()
    preview = view.preview
    start = lines.index("paragraph 100 ")

    def grow(count):
        preview.display("".join(f"draft {i}\n" for i in range(count)), start, start + 10)
        qapp.processEvents()

    def last_line_on_screen():
        highlight, = preview.extraSelections()
        cursor = preview.textCursor()
        cursor.setPosition(highlight.cursor.selectionEnd())
        return preview.viewport().rect().contains(preview.cursorRect(cursor).center())

    try:
        qapp.processEvents()
        grow(2)
        grow(80)
        assert last_line_on_screen()
        pane = view.source_edit
        if keys_in == "translation":
            preview._hide()  # between two drafts of a run the reader is in the editor itself
            pane = view.target_edit
        QTest.keyClick(pane, Qt.Key.Key_PageUp if pane.textCursor().position() else Qt.Key.Key_PageDown)
        qapp.processEvents()
        grow(80)
        reading = preview.verticalScrollBar().value()
        grow(120)
        assert preview.verticalScrollBar().value() == reading
        assert not last_line_on_screen()
    finally:
        view.close()


def divide_answer(view):
    view.pair_action.trigger()
    picker = view.findChild(PairingDialog)
    source = picker.lists[0]
    source.setCurrentIndex(source.model().index(0))
    split = next(b for b in picker.findChildren(QPushButton) if b.text().startswith("按段拆成"))
    assert split.isVisible()
    split.click()
    picker.accept()


@pytest.mark.parametrize("divided", [True, False])
def test_a_crash_draft_does_not_call_newly_typed_text_translated(qapp, tmp_path, divided) -> None:
    source, target = "Alpha line one.\nBeta line two.\n", "甲一行。\n乙二行。\n"
    view = make_view(Transport(), source=source, target=target, alignments=[{
        "source": {"start": 0, "end": len(source) - 1, "text": source[:-1]},
        "target": {"start": 0, "end": len(target) - 1, "text": target[:-1]},
    }])
    if divided:
        divide_answer(view)
    cursor = view.source_edit.textCursor()
    cursor.setPosition(len("Alpha line one.\n"))
    cursor.insertText("Gamma brand new.\n")
    restored = restored_from_draft(view, Transport(), tmp_path)
    source = restored.source_edit.raw_text()
    progress = restored._controller.edits.ownership.planned
    waiting = [(s.start, s.end) for s in progress.pending] + list(map(tuple, progress.unresolved))
    if divided:
        assert [source[a:b] for a, b in waiting] == ["Gamma brand new."]
    else:
        assert not progress.done
        assert "Gamma brand new." in source[slice(*waiting[0])]
    assert restored.target_edit.raw_text() == target
    view.close()
    restored.close()


def restored_from_draft(view: ManuscriptView, transport: Transport, tmp_path) -> ManuscriptView:
    """A new view holding what a crash now would give back."""
    view._recovery_path = path = tmp_path / "draft.json"
    view._save_recovery_snapshot()
    view._drafts.wait()
    restored = make_view(transport, source="")
    restored._restore_recovery_draft(load_recovery(path))
    return restored


THREE = "甲段。\n\n乙段。\n\n丙段。"


async def translated_view(source: str) -> tuple[Transport, ManuscriptView]:
    transport = Transport()
    view = make_view(transport, source=source)
    view.translate_button.click()
    await settle(view)
    return transport, view


def test_a_recovered_draft_translates_only_the_paragraph_whose_translation_was_deleted(qapp, tmp_path) -> None:
    async def scenario():
        _, view = await translated_view(THREE)
        divide_answer(view)
        cursor = view.target_edit.textCursor()
        cursor.setPosition(view.target_edit.raw_text().index("乙段。"))
        cursor.setPosition(cursor.position() + len("乙段。"), QTextCursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()
        transport = Transport()
        restored = restored_from_draft(view, transport, tmp_path)
        view.close()
        restored.translate_button.click()
        await settle(restored)
        assert [item["text"] for item in transport.sent] == ["乙段。"]
        assert [restored.target_edit.raw_text().count(part) for part in ("甲段。", "乙段。", "丙段。")] == [1, 1, 1]
        restored.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("readable", [True, False])
def test_a_recovered_draft_knows_which_line_translates_which(qapp, tmp_path, readable, legacy) -> None:
    async def scenario():
        _, view = await translated_view("甲段。\n乙段。\n丙段。\n")
        cursor = view.source_edit.textCursor()
        cursor.setPosition(len("甲段。\n"), QTextCursor.MoveMode.KeepAnchor)
        view.source_edit.setTextCursor(cursor)
        view.source_edit.cut()
        view.source_edit.moveCursor(QTextCursor.MoveOperation.End)
        view.source_edit.paste()
        live = plan(view._controller.edits.ownership)
        view._recovery_path = path = tmp_path / "draft.json"
        view._save_recovery_snapshot()
        view._drafts.wait()
        envelope = json.loads(path.read_text(encoding="utf-8"))
        workfile = json.loads(envelope["workfile_json"])
        assert workfile["format"] == "wuwaterm-manuscript-v8" and "translation_state" not in envelope
        assert workfile["translation_state"]["version"] == 3
        if not readable:
            workfile["translation_state"]["version"] = 0
        if legacy:
            envelope["translation_state"] = workfile.pop("translation_state")
            workfile["format"] = "wuwaterm-manuscript-v7"
        envelope["workfile_json"] = json.dumps(workfile)
        path.write_text(json.dumps(envelope), encoding="utf-8")
        view._restore_recovery_draft(load_recovery(path))
        restored = plan(view._controller.edits.ownership)
        assert (strings.MANUSCRIPT_STATE_UNREADABLE in view.status_label.text()) is not readable
        assert ((restored.pending, restored.done, restored.notices) == (live.pending, live.done, live.notices)) is readable
        assert view.source_edit.raw_text() == "乙段。\n丙段。\n甲段。\n"  # the text comes back either way
        view.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("index,sent,target", [
    (0, "乙段。\n\n丙段。", "Kept.\n\n[乙段。\n\n丙段。]"),
    (2, "甲段。\n\n乙段。", "[甲段。\n\n乙段。]\n\nKept."),
])
def test_user_can_locate_an_import_before_resuming_only_the_remainder(qapp, index, sent, target):
    async def scenario():
        transport = Transport()
        view = make_view(transport, source=THREE, target="Kept.")
        try:
            view.translate_button.click()
            qapp.processEvents()
            picker = view.findChild(PairingDialog)
            assert picker and picker.isVisible() and not transport.requests
            for lane, i in zip(picker.lists, (index, 0)):
                lane.setCurrentIndex(lane.model().index(i))
            next(b for b in picker.findChildren(QPushButton) if b.text() == "配成一组").click()
            picker.accept()
            assert not transport.requests
            paired = view._controller.edits.ownership
            assert len(plan(paired).done) == 1
            view.translate_button.click()
            await settle(view)
            assert [item["text"] for item in transport.sent] == [sent]
            assert view.target_edit.raw_text() == target
            view.undo_button.click()
            assert view.target_edit.raw_text() == "Kept."
            assert plan(view._controller.edits.ownership).done == plan(paired).done
            view.undo_button.click()
            assert plan(view._controller.edits.ownership).unresolved
        finally:
            await view._api_client.aclose()
            view.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("leave", [lambda view: view.new_document(), lambda view: view.cancel_background_work()],
                         ids=["new", "closed"])
def test_pairing_picker_leaves_with_the_manuscript(qapp, leave):
    view = make_view(Transport(), source=THREE, target="Kept.")
    view.pair_action.trigger()
    picker = view.findChild(PairingDialog)
    assert picker and picker.isVisible()
    leave(view)
    assert not picker.isVisible()
    view.close()


def test_a_translation_stopped_by_closing_asks_nothing_afterwards(qapp) -> None:
    async def scenario():
        view = make_view(Transport(), source=THREE)
        view.translate_button.click()
        await asyncio.sleep(0)
        view.cancel_background_work()
        for _ in range(20):
            await asyncio.sleep(0.001)
            qapp.processEvents()
        assert view.findChild(PairingDialog) is None
        view.close()

    asyncio.run(scenario())


def test_a_pasted_whole_source_does_not_inherit_pairs_until_confirmed(qapp) -> None:
    async def scenario():
        transport, view = await translated_view(THREE)
        before = len(transport.sent)
        QApplication.clipboard().setText("甲段。\r\n\r\n改过的段。\r\n\r\n丙段。\r\n\r\n丁段。")
        view.paste_as("source")
        view.translate_button.click()
        await settle(view)
        assert not transport.sent[before:]
        picker = view.findChild(PairingDialog)
        assert picker.isVisible() and len(picker.lanes[0]) == 4
        assert not view._controller.edits.ownership.planned.done
        assert "乙段。" in view.target_edit.raw_text()
        picker.reject()
        view.undo_button.click()
        assert view.source_edit.raw_text() == THREE
        assert len(view._controller.edits.ownership.planned.done) == 1
        view.close()

    asyncio.run(scenario())


def test_nothing_is_said_of_a_rewritten_line_once_its_selection_is_translated_again(qapp) -> None:
    async def scenario():
        _, view = await translated_view(THREE)
        divide_answer(view)
        cursor = view.target_edit.textCursor()
        cursor.setPosition(view.target_edit.raw_text().index("乙段。") + len("乙段。"))
        cursor.insertText(" mine")  # a person's translation: only the notice may answer
        cursor = view.source_edit.textCursor()
        cursor.setPosition(THREE.index("乙段") + 1)
        cursor.insertText("改")
        view.translate_button.click()
        await settle(view)
        picker = next(d for d in view.findChildren(PairingDialog) if d.isVisible())
        assert picker.lanes[0][1]["kind"] == "changed"
        picker.reject()
        cursor = view.source_edit.textCursor()
        cursor.setPosition(view.source_edit.raw_text().index("乙改段"))
        cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
        view.source_edit.setTextCursor(cursor)
        asked: list[int] = []
        view._confirm_retranslate_protected = lambda count: (asked.append(count), True)[1]
        view.source_edit.translateRequested.emit(False)
        await settle(view)
        assert asked == [1]
        assert "[乙改段。]" in view.target_edit.raw_text() and "mine" not in view.target_edit.raw_text()
        assert "原文" not in view.status_label.text()
        view.close()

    asyncio.run(scenario())


async def pair_first_and_continue(view, transport):
    assert view.target_edit.raw_text() == "mine"
    assert view._controller.edits.ownership.planned.unresolved
    assert len(transport.sent) == 1
    assert view.translate_button.text() == "核对对应"
    assert view.status_label.text() == strings.MANUSCRIPT_REVIEW_PAIRING
    view.translate_button.click()
    picker = view.findChild(PairingDialog)
    for lane in picker.lists:
        lane.setCurrentIndex(lane.model().index(0))
    picker.choose("align")
    picker.accept()
    assert len(transport.sent) == 1
    view.translate_button.click()
    await settle(view)
    return [item["text"] for item in transport.sent[1:]]


def test_typing_during_a_grouped_reply_requires_pairing_before_resuming(qapp) -> None:
    async def scenario():
        gate = asyncio.Event()
        transport = Transport(gate={1: gate})
        view = make_view(transport, source=THREE)  # one unit of three paragraphs
        view.translate_button.click()
        await transport.reached(1)
        QTest.keyClicks(view.target_edit, "mine")
        gate.set()
        await settle(view)
        assert await pair_first_and_continue(view, transport) == ["乙段。\n\n丙段。"]
        assert view.target_edit.raw_text() == "mine\n\n[乙段。\n\n丙段。]"
        view.close()

    asyncio.run(scenario())


def test_unassigned_target_during_translation_keeps_the_other_sources_available(qapp) -> None:
    async def scenario():
        gate = asyncio.Event()
        transport = Transport(gate={1: gate}, answers={1: "one\ntwo"})  # a line more than the source has
        view = make_view(transport)
        view.translate_button.click()
        await transport.reached(1)
        QTest.keyClicks(view.target_edit, "mine")  # all of the first unit
        gate.set()
        await settle(view)
        assert await pair_first_and_continue(view, transport) == CORES[1:]
        target = view.target_edit.raw_text()
        assert target.startswith("mine") and "two" not in target
        assert [f"[{core}]" in target for core in CORES] == [False, True, True, True]
        assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE
        view.close()

    asyncio.run(scenario())


def test_a_paragraph_left_by_typing_keeps_its_indentation(qapp) -> None:
    async def scenario():
        gate = asyncio.Event()
        transport = Transport(gate={1: gate})
        view = make_view(transport, source="  甲一。\n\n\u3000\u3000乙二。")
        view.translate_button.click()
        await transport.reached(1)
        QTest.keyClicks(view.target_edit, "mine")
        gate.set()
        await settle(view)
        assert await pair_first_and_continue(view, transport) == ["乙二。"]
        assert view.target_edit.raw_text() == "mine\n\n\u3000\u3000[乙二。]"
        view.close()

    asyncio.run(scenario())


def test_scrolling_a_half_translated_manuscript_keeps_the_two_sides_on_the_same_paragraph(qapp) -> None:
    async def scenario():
        source = "\n\n".join(f"第{i}段。" + "风从山谷吹来。" * 28 for i in range(1, 37))  # several units
        transport = Transport(fail={2: failure()})
        view = make_view(transport, source=source)
        view.resize(1000, 400)
        view.show()
        view.translate_button.click()
        await settle(view)
        done = view.target_edit.raw_text().count("段。")
        assert 3 < done < 30

        def top(editor) -> int:  # the paragraph at the top of an editor
            return editor.toPlainText()[: editor.raw_offset_at_top() + 1].count("第")

        def show(editor, paragraph: int) -> None:
            editor.scroll_to_raw_offset(editor.toPlainText().index(f"第{paragraph}段"))
            QApplication.processEvents()

        bar = view.target_edit.verticalScrollBar()
        for value in (bar.maximum(), bar.maximum() - 1, bar.maximum() // 2, 1):  # scrolling back up
            bar.setValue(value)
            QApplication.processEvents()
            assert top(view.source_edit) == top(view.target_edit) <= done
        show(view.source_edit, 2)
        assert top(view.target_edit) == 2
        view.close()

    asyncio.run(scenario())


def test_one_edit_scans_the_terms_once(qapp, monkeypatch, tmp_path) -> None:
    async def scenario():
        _, view = await translated_view("Alpha one.\nBeta one.")
        view.set_inspector_visible(True)
        # Drive both single-shot timers through Qt, including any refresh
        # queued by the first pass. A further pending scan is a failure.
        view._derived_timer.setInterval(0)
        view._caret_timer.setInterval(0)

        def flush():
            qapp.processEvents()
            qapp.processEvents()
            assert not view._derived_timer.isActive()

        flush()
        scans, scan = [], consistency_lqa.scan_consistency_lqa
        monkeypatch.setattr(consistency_lqa, "scan_consistency_lqa",
                            lambda *args, **kwargs: scans.append(1) or scan(*args, **kwargs))
        view.target_edit.textCursor().insertText("x")
        flush()
        assert len(scans) == 1
        for step in (view.undo_button.click, view.redo_button.click):
            scans.clear()
            step()
            flush()
            assert len(scans) == 1

        # Reopening before a scheduled refresh must not scan the new file twice.
        assert save_manuscript_as(view, tmp_path / "review.json")
        view._derived_timer.start()
        scans.clear()
        assert view.open_path(view.document_path)
        flush()
        assert len(scans) == 1
        view.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("pasted", ["New one.\nNew two. ", "New one. New two. "])
def test_sentences_pasted_across_two_lines_are_translated_again(qapp, pasted) -> None:
    async def scenario():
        source = "Alpha one. Alpha two.\nBeta one. Beta two."
        _, view = await translated_view(source)
        cursor = view.source_edit.textCursor()
        cursor.setPosition(source.index("Alpha two."))
        cursor.setPosition(source.index("Beta two."), QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(pasted)
        view.translate_button.click()
        await settle(view)
        target = view.target_edit.raw_text()
        assert "New two." in target and "Alpha two." not in target and "Beta one." not in target
        view.close()

    asyncio.run(scenario())


def test_two_translations_on_one_line_keep_one_space_between_them(qapp) -> None:
    async def scenario():
        source = "甲" * 1000 + "。" + "乙" * 1000 + "。"
        transport = Transport(spaced=True)
        view = make_view(transport, source=source)
        view.translate_button.click()
        await settle(view)
        first, second = f"[{source[:1001]}]", f"[{source[1001:]}]"
        assert view.target_edit.raw_text() == f"{first} {second}"

        cursor = view.source_edit.textCursor()
        cursor.setPosition(1001)
        cursor.setPosition(len(source), QTextCursor.MoveMode.KeepAnchor)
        view.source_edit.setTextCursor(cursor)
        view.source_edit.translateRequested.emit(False)  # the selection alone: the space before it is already there
        await settle(view)
        assert len(transport.sent) == 3
        assert view.target_edit.raw_text() == f"{first} {second}"

        cursor = view.target_edit.textCursor()
        cursor.setPosition(len(first) + 1)
        cursor.setPosition(len(view.target_edit.raw_text()), QTextCursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()
        view.source_edit.moveCursor(QTextCursor.MoveOperation.Start)
        view.translate_button.click()  # the space the removed translation left is used, not passed
        await settle(view)
        assert view.target_edit.raw_text() == f"{first} {second}"
        assert len(transport.sent) == 4
        view.close()

    asyncio.run(scenario())



@pytest.mark.parametrize("first, draft, shown", [
    ("甲句。", "乙句", "甲句。乙句"),  # nothing between two Chinese sentences
    ("One.", " Two", "One. Two"),  # Core's own leading space is not doubled
])
def test_a_draft_is_previewed_with_the_seam_it_will_be_written_with(qapp, first, draft, shown) -> None:
    head = {"start": 0, "end": 4, "core_start": 0, "core_end": 4}
    tail = {"start": 4, "end": 9, "core_start": 5, "core_end": 9}
    previewed = []

    class Frames(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield ds.begin(2) + ds.frame("unit", **head) + ds.frame("unit", **tail)
            yield ds.frame("segment", **head, text=first, kind="llm", dictionary_miss=False)
            yield ds.frame("draft", start=4, text=draft)
            previewed.append(view.preview.toPlainText())
            yield ds.frame("segment", **tail, text=draft, kind="llm", dictionary_miss=False)
            yield ds.complete(2)

    def handler(request):
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={"api_version": "v1", "request_id": "caps",
                                             "capabilities": ["document-translation-v1"]})
        return httpx.Response(200, stream=Frames())

    view = make_view(handler, source="One. Two.")

    async def run():
        view.translate_button.click()
        await settle(view)

    asyncio.run(run())
    assert previewed == [shown]
    assert view.target_edit.raw_text() == shown
    view.close()


def test_a_request_left_early_is_closed_before_the_next_is_sent(qapp) -> None:
    """On the app's own loop, over a real socket: a connection that stays open
    leaves Core translating the rest of the manuscript a second time."""
    source = "甲。\n\n乙。"
    units = [{"start": 0, "end": 4, "core_start": 0, "core_end": 2}, {"start": 4, "end": 6, "core_start": 4, "core_end": 6}]
    done: list[dict] = []

    async def scenario() -> list[bool]:
        gone, closed_in_time = asyncio.Event(), []
        requests = 0

        async def core(reader, writer) -> None:
            nonlocal requests

            def send(data: bytes) -> None:
                writer.write(b"%x\r\n%s\r\n" % (len(data), data))

            try:
                while True:
                    head = await reader.readuntil(b"\r\n\r\n")
                    size = re.search(rb"(?i)content-length: *(\d+)", head)
                    await reader.readexactly(int(size[1]) if size else 0)
                    if head.startswith(b"GET"):
                        body = json.dumps({"api_version": "v1", "capabilities": ["document-translation-v1"],
                                           "request_id": "c"}).encode()
                        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: %d\r\n\r\n%s" % (len(body), body))
                        continue
                    requests += 1
                    if requests == 2:
                        try:
                            await asyncio.wait_for(gone.wait(), 2)
                            closed_in_time.append(True)
                        except TimeoutError:
                            closed_in_time.append(False)
                    writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
                                 b"transfer-encoding: chunked\r\n\r\n")
                    unit = units[requests - 1]
                    send(ds.begin(3 - requests) + ds.frame("unit", **unit)
                         + ds.frame("segment", **unit, text="A.", kind="llm", dictionary_miss=False))
                    if requests == 1:  # still translating: only the client can end this
                        await reader.read()
                        gone.set()
                        return
                    send(ds.complete(1))
                    send(b"")
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            finally:
                writer.close()

        async def prepare() -> dict:
            return {"source": source, "to": "en", "done": list(done)}

        async def receive(event, item) -> bool:
            if event == "segment":
                done.append({"start": item["start"], "end": item["end"], "origin": "machine"})
            return len(done) == 1  # as after an edit: ask again for what is left

        server = await asyncio.start_server(core, "127.0.0.1", 0)
        client = ApiClient(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", token_provider=lambda: "t")
        try:
            await asyncio.wait_for(client.translate_document(prepare, receive), 15)
        finally:
            await client.aclose()
            server.close()
        return closed_in_time

    loop = qasync.QEventLoop(qapp)
    try:
        assert loop.run_until_complete(scenario()) == [True]
    finally:
        loop.close()
        asyncio.set_event_loop(None)


def test_source_edits_and_undo_while_translating_keep_unchanged_and_protect_human_text(qapp) -> None:
    p0 = "第一段今汐在今州城主持议事。" + "风从山谷吹来。" * 140
    p1 = "第二段椿静静站在红椿蕊树下。" + "夜色逐渐深沉。" * 140
    p2 = "第三段忌炎在营帐中部署防线。" + "战鼓隐约回响。" * 140
    p_new = "新增段漂泊者抵达黑海岸。" + "潮声轻轻拍岸。" * 140
    three = f"{p0}\n\n{p1}\n\n{p2}"

    def replace_text(editor, old: str, new: str) -> None:
        idx = editor.toPlainText().index(old)
        cur = editor.textCursor()
        cur.setPosition(idx)
        cur.setPosition(idx + len(old), QTextCursor.MoveMode.KeepAnchor)
        cur.insertText(new)

    def cut_units(body: dict) -> list[dict]:
        src = body["source"]
        done = {d["start"] for d in body.get("done", [])}
        out = []
        for sp in body.get("scope", [{"start": 0, "end": len(src)}]):
            a, b = sp["start"], sp["end"]
            for piece in segment_text(src[a:b], SEGMENT_LIMIT):
                if a + piece.start not in done and piece.core_end > piece.core_start:
                    out.append({
                        "start": a + piece.start, "end": a + piece.end,
                        "core_start": a + piece.core_start, "core_end": a + piece.core_end,
                    })
        return out

    async def run_case(hook, *, source_text: str = three):
        calls, reqs = 0, 0
        req_segments: list[int] = []
        view_ref: list[ManuscriptView] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls, reqs
            if request.url.path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["document-translation-v1"], "request_id": "caps"})
            body = json.loads(request.content)
            reqs += 1
            req_num = reqs
            req_segments.append(0)
            units = cut_units(body)
            src = body["source"]

            class Stream(httpx.AsyncByteStream):
                async def __aiter__(self):
                    nonlocal calls
                    yield ds.begin(len(units))
                    for u in units:
                        calls += 1
                        text = src[u["core_start"]:u["core_end"]]
                        yield ds.frame("unit", **u)
                        hook(view_ref[0], calls, req_num, text)
                        req_segments[-1] += 1
                        yield ds.frame("segment", **u, text=f"EN-{text.strip()[:6]}.", kind="llm", dictionary_miss=False)
                    yield ds.complete(len(units))

            return httpx.Response(200, stream=Stream())

        view = make_view(handler, source=source_text)
        view_ref.append(view)
        try:
            view.translate_button.click()
            await settle(view)
            return view.target_edit.raw_text(), view._translate_state, view.status_label.text(), reqs, req_segments
        finally:
            await view._api_client.aclose()
            view.close()

    async def scenario():
        # 1a. Edit already-translated machine paragraph -> retranslates with new source.
        tgt, state, _, reqs, _ = await run_case(
            lambda v, c, _r, _t: replace_text(v.source_edit, p0[:6], "改后首段今汐") if c == 2 else None
        )
        assert state == "idle" and reqs == 2 and tgt == "EN-改后首段今汐.\n\nEN-第二段椿静静.\n\nEN-第三段忌炎在."

        # 1b. Edit already-translated paragraph whose translation was edited by hand -> NEVER replaced.
        def edit_human_and_source(v, c, _r, _t):
            if c == 2:
                replace_text(v.target_edit, "EN-第一段今汐在.", "MY_HAND_T0.")
                replace_text(v.source_edit, p0[:6], "改后首段今汐")
        tgt, state, status, _, _ = await run_case(edit_human_and_source)
        assert state == "idle" and tgt == "MY_HAND_T0.\n\nEN-第二段椿静静.\n\nEN-第三段忌炎在."
        assert "原文已改写" in status

        # 2a. Edit in-flight paragraph once -> stale answer skipped, new text translated.
        tgt, state, _, reqs, _ = await run_case(
            lambda v, c, _r, _t: replace_text(v.source_edit, p0[:6], "在译改首段今") if c == 1 else None
        )
        assert state == "idle" and reqs == 2 and tgt == "EN-在译改首段今.\n\nEN-第二段椿静静.\n\nEN-第三段忌炎在."

        # 2b. Continuous typing on paragraph 1 -> untouched paragraphs land and requests stay bounded.
        tgt, state, status, reqs, _ = await run_case(
            lambda v, _c, r, t: replace_text(v.source_edit, t[:6], f"连打{r}次首段")
            if t.startswith(("第一", "连打")) else None
        )
        assert state == "idle" and reqs <= 3 and status == strings.MANUSCRIPT_TRANSLATE_CHANGED
        assert "EN-第二段椿静静." in tgt and "EN-第三段忌炎在." in tgt

        # 2c. Earlier request skipped P0 AND landed P1-P2 (resetting empty_skips); editing the last remaining
        # paragraph once on a later request must still finish instead of stopping prematurely.
        def skip_early_then_edit_last_once(v, c, r, t):
            if c == 1:
                replace_text(v.source_edit, p0[:6], "先改首段今汐")
            elif r == 2 and t.startswith("先改首段今汐"):
                replace_text(v.source_edit, "先改首段今汐", "再改首段今汐")
        tgt, state, status, reqs, _ = await run_case(skip_early_then_edit_last_once)
        assert state == "idle" and reqs == 3 and status != strings.MANUSCRIPT_TRANSLATE_CHANGED
        assert tgt == "EN-再改首段今汐.\n\nEN-第二段椿静静.\n\nEN-第三段忌炎在."

        # 2d. Delete a character and retype the exact same character (same source string, broken mark)
        # in both an in-flight paragraph and a later waiting paragraph -> neither stops with destination_changed.
        def delete_and_retype(v, prefix: str) -> None:
            replace_text(v.source_edit, prefix, prefix[1:])
            replace_text(v.source_edit, prefix[1:], prefix)

        tgt, state, status, reqs, _ = await run_case(
            lambda v, c, _r, _t: delete_and_retype(v, p0[:6]) if c == 1 else None
        )
        assert state == "idle" and reqs == 2 and status != strings.MANUSCRIPT_TRANSLATE_CHANGED
        assert tgt == "EN-第一段今汐在.\n\nEN-第二段椿静静.\n\nEN-第三段忌炎在."

        tgt, state, status, reqs, segs = await run_case(
            lambda v, c, _r, _t: delete_and_retype(v, p2[:6]) if c == 1 else None
        )
        assert state == "idle" and reqs == 2 and segs == [2, 1] and status != strings.MANUSCRIPT_TRANSLATE_CHANGED
        assert tgt == "EN-第一段今汐在.\n\nEN-第二段椿静静.\n\nEN-第三段忌炎在."

        # 2e. Clearing the source during translation (before any segment lands, after one segment
        # lands, or after an empty skip) finishes cleanly without falsely reporting completion or
        # MANUSCRIPT_TRANSLATE_CHANGED.
        def skip_then_delete_all(v, _c, r, _t):
            if r == 1:
                replace_text(v.source_edit, p0[:6], "删前改首段今")
            elif r == 2:
                v.source_edit.selectAll()
                v.source_edit.textCursor().removeSelectedText()
        tgt, state, status, reqs, _ = await run_case(skip_then_delete_all, source_text=p0)
        assert state == "idle" and reqs == 2 and tgt == "" and status == ""

        def clear_source_on(call_num: int):
            def hook(v, c, _r, _t):
                if c == call_num:
                    v.source_edit.selectAll()
                    v.source_edit.textCursor().removeSelectedText()
            return hook

        tgt, state, status, _, _ = await run_case(clear_source_on(1), source_text=f"{p0}\n\n{p1}")
        assert state == "idle" and tgt == "" and strings.MANUSCRIPT_TRANSLATED not in status and status == ""

        tgt, state, status, _, _ = await run_case(clear_source_on(2), source_text=f"{p0}\n\n{p1}")
        assert state == "idle" and "EN-第一段今汐在." in tgt and strings.MANUSCRIPT_TRANSLATED not in status and status == ""

        # 3. Edit untranslated paragraph -> translates with updated text.
        tgt, _, _, reqs, _ = await run_case(
            lambda v, c, _r, _t: replace_text(v.source_edit, p2[:6], "未译改三段忌") if c == 1 else None
        )
        assert reqs == 2 and tgt == "EN-第一段今汐在.\n\nEN-第二段椿静静.\n\nEN-未译改三段忌."

        # 3b. Editing paragraph 5 while paragraph 1 is in flight keeps receiving paragraphs 1-4 on the
        # first stream and only replans at unit 5 (no wasted model calls on paragraphs 2-4 or stale 5).
        p3 = "第四段散华守在城门前。" + "雪花无声飘落。" * 140
        p4 = "第五段秧秧整理完情报。" + "微风拂过山坡。" * 140
        five = f"{p0}\n\n{p1}\n\n{p2}\n\n{p3}\n\n{p4}"
        tgt, state, _, reqs, segs = await run_case(
            lambda v, c, _r, _t: replace_text(v.source_edit, p4[:6], "末段改后秧秧") if c == 1 else None,
            source_text=five,
        )
        assert state == "idle" and reqs == 2 and segs == [4, 1]
        assert tgt == "EN-第一段今汐在.\n\nEN-第二段椿静静.\n\nEN-第三段忌炎在.\n\nEN-第四段散华守.\n\nEN-末段改后秧秧."

        # 4. Delete untranslated paragraph and delete in-flight paragraph.
        tgt, _, _, _, _ = await run_case(
            lambda v, c, _r, _t: replace_text(v.source_edit, "\n\n" + p2, "") if c == 1 else None
        )
        assert tgt == "EN-第一段今汐在.\n\nEN-第二段椿静静."
        tgt, _, _, _, _ = await run_case(
            lambda v, c, _r, _t: replace_text(v.source_edit, "\n\n" + p1, "") if c == 2 else None
        )
        assert tgt == "EN-第一段今汐在.\n\nEN-第三段忌炎在."

        # 5. Insert a new paragraph between P0 and P1 while P1 is in flight.
        tgt, _, _, _, _ = await run_case(
            lambda v, c, _r, _t: replace_text(v.source_edit, "\n\n" + p1[:6], "\n\n" + p_new + "\n\n" + p1[:6]) if c == 2 else None
        )
        assert tgt == "EN-第一段今汐在.\n\nEN-新增段漂泊者.\n\nEN-第二段椿静静.\n\nEN-第三段忌炎在."

        # 6. Merge already-translated P0 with in-flight P1 -> lands on the same line, P2 stays separate.
        tgt, _, _, _, _ = await run_case(
            lambda v, c, _r, _t: replace_text(v.source_edit, p0[-6:] + "\n\n" + p1[:6], p0[-6:] + p1[:6]) if c == 2 else None
        )
        assert tgt.startswith("EN-第一段今汐在.") and "\n\nEN-第三段忌炎在." in tgt and "EN-第一段今汐在.\n\n" not in tgt

        # 7a. Undo user's own source edit -> run continues and finishes original text.
        def edit_then_undo(v, c, _r, _t):
            if c == 1:
                replace_text(v.source_edit, p0[:6], "手滑首段今汐")
            elif c == 2:
                v.undo_button.click()
        tgt, _, _, _, _ = await run_case(edit_then_undo)
        assert tgt == "EN-第一段今汐在.\n\nEN-第二段椿静静.\n\nEN-第三段忌炎在."

        # 7b. Undo then redo user's own edit -> run continues with redone text.
        def edit_undo_redo(v, c, _r, _t):
            if c == 1:
                replace_text(v.source_edit, p2[:6], "重做改三段忌")
                v.undo_button.click()
                v.redo_button.click()
        tgt, _, _, _, _ = await run_case(edit_undo_redo)
        assert tgt == "EN-第一段今汐在.\n\nEN-第二段椿静静.\n\nEN-重做改三段忌."

        # 7c. Undo a step written by the run itself -> run stops instead of rewriting it.
        tgt, state, _, reqs, _ = await run_case(lambda v, c, _r, _t: v.undo_button.click() if c == 2 else None)
        assert state == "idle" and reqs == 1 and tgt == ""

        # 7d. Pause after P0 lands, resume, then undo P0 -> stops immediately without waiting or rewriting P0.
        gate_pause = asyncio.Event()
        gate_resume = asyncio.Event()
        tr_pause = Transport(gate={2: gate_pause, 3: gate_resume})
        view_p = make_view(tr_pause)
        try:
            view_p.translate_button.click()
            await tr_pause.reached(2)
            view_p.cancel_button.click()
            assert view_p._translate_state == "paused" and view_p.target_edit.raw_text() == written(1)
            gate_pause.set()
            view_p.translate_button.click()
            await tr_pause.reached(3)
            view_p.undo_button.click()
            assert not view_p._translating() and view_p.target_edit.raw_text() == ""
            gate_resume.set()
            await settle(view_p)
            assert view_p.target_edit.raw_text() == "" and view_p._translate_state == "idle"
        finally:
            await view_p._api_client.aclose()
            view_p.close()

    asyncio.run(scenario())


def test_partial_target_requires_confirmation_whether_typed_or_pasted(qapp):
    async def scenario():
        transport = Transport()
        view = make_view(transport, source=THREE)
        try:
            QTest.keyClicks(view.target_edit, "Typed first.")
            assert view._controller.edits.ownership.needs_pairing
            edits = view._controller.edits
            edits.record_alignment(edits.ownership, "align", (0, 3), (0, len("Typed first.")))
            view.translate_button.click()
            await settle(view)
            assert [item["text"] for item in transport.sent] == ["乙段。\n\n丙段。"]
            assert view.target_edit.raw_text().startswith("Typed first.\n\n")
        finally:
            await view._api_client.aclose()
            view.close()

        # 2. Pasting one paragraph via Ctrl+V during an active run -> stops to ask, no silent pair.
        gate = asyncio.Event()
        tr_paste = Transport(gate={1: gate})
        view_p = make_view(tr_paste, source=THREE)
        try:
            view_p.translate_button.click()
            await tr_paste.reached(1)
            QApplication.clipboard().setText("Pasted one.")
            QTest.keyClick(view_p.target_edit, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
            gate.set()
            await settle(view_p)
            assert view_p.target_edit.raw_text() == "Pasted one."
            assert view_p._controller.edits.ownership.needs_pairing
        finally:
            await view_p._api_client.aclose()
            view_p.close()

    asyncio.run(scenario())
