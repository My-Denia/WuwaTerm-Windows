"""Qt UI integration tests for consistency LQA card and official-term collision hints."""
from __future__ import annotations

import asyncio

import httpx
import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QLabel, QPushButton  # noqa: E402

from wuwaterm_client import consistency_lqa as clqa  # noqa: E402
from wuwaterm_client import local_core_client as lcc  # noqa: E402
from wuwaterm_client import strings  # noqa: E402
from wuwaterm_client import termbase as tb  # noqa: E402
from wuwaterm_client.api import ApiClient, TermMatch  # noqa: E402
from wuwaterm_client.config import ClientConfig  # noqa: E402
from wuwaterm_client.errors import ClientError  # noqa: E402
from wuwaterm_client.manuscript import empty_workfile  # noqa: E402
from wuwaterm_client.ui.main_window import MainWindow  # noqa: E402
from wuwaterm_client.ui.manuscript_view import ManuscriptView  # noqa: E402
from wuwaterm_client.ui.termbase_dialog import MyTermsPanel, TermbaseDialog  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _dummy_client() -> ApiClient:
    async def handler(_request):  # pragma: no cover
        raise AssertionError("no network call expected")

    return ApiClient("https://test.invalid", _test_transport=httpx.MockTransport(handler))


def test_termbase_dialog_and_my_terms_panel_show_non_blocking_official_collision_hints(qapp, tmp_path) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-14T00:00:00Z")
    store.add(source="星声", target="星之声", direction="en", kind="preferred_term")
    official = [clqa.KnownOfficialTerm(zh="星声", en="Astrite")]

    panel = MyTermsPanel(store, official_terms=official)
    panel.set_context("消耗星声进行唤取。", "en")
    hit_texts = "\n".join(panel.hit_texts())
    assert "Astrite" in hit_texts
    assert strings.TERMBASE_OFFICIAL_COLLISION_BADGE in hit_texts

    dialog = TermbaseDialog(store, official_terms=official)
    try:
        assert not dialog.list_collision_hint.isHidden()
        dialog.table.selectRow(0)
        assert "Astrite" in dialog.list_collision_hint.text()

        dialog.source_edit.setText("astrite")
        dialog.direction_combo.setCurrentIndex(dialog.direction_combo.findData("zh"))
        assert not dialog.form_collision_hint.isHidden()
        assert "星声" in dialog.form_collision_hint.text()

        # Non-blocking: personal entry can still be saved
        dialog.target_edit.setText("我的译名")
        dialog._submit()
        assert len(store) == 2
    finally:
        dialog.close()


def test_manuscript_view_consistency_card_unify_jump_and_single_step_undo(qapp, tmp_path) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-14T00:00:00Z")
    view = ManuscriptView(_dummy_client(), termbase_store=store)
    try:
        src = "秧秧：请看这里。\n\n秧秧：快跟我来。\n\n秧秧：等等我。"
        tgt = "Yangyang: Look over here.\n\nYanyang: Follow me quickly.\n\nYanyang: Wait for me."
        payload = empty_workfile()
        payload.update(source=src, target=tgt, direction="en")
        view._replace_document(payload, None)

        assert not view.consistency_card.isHidden()
        assert strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_COUNT.format(n=1) == view.consistency_overview.text()

        jump_buttons = [
            btn for btn in view.consistency_card.findChildren(QPushButton)
            if btn.text() == strings.MANUSCRIPT_CONSISTENCY_JUMP_SEGMENT.format(n=2)
        ]
        assert len(jump_buttons) == 1
        jump_buttons[0].click()
        assert view.target_edit.selected_raw_text() == "Yanyang"

        unify_buttons = [
            btn for btn in view.consistency_card.findChildren(QPushButton)
            if "Yangyang" in btn.text() and "统一为" in btn.text()
        ]
        assert len(unify_buttons) == 1
        unify_buttons[0].click()

        assert view._payload["target"] == "Yangyang: Look over here.\n\nYangyang: Follow me quickly.\n\nYangyang: Wait for me."
        assert len(view._undo_history) == 1
        assert not view.consistency_card.feedback_label.isHidden()

        view._undo_replace()
        assert view._payload["target"] == tgt
        assert len(view._undo_history) == 0
    finally:
        view.close()


def test_terms_view_lookup_matches_feed_manuscript_official_collision_hints(qapp, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    win = MainWindow(config=ClientConfig())
    try:
        win.manuscript_view._termbase_store.add(
            source="共鸣回路",
            target="共鸣回路（测试）",
            direction="en",
            kind="preferred_term",
        )
        src = "共鸣回路"
        payload = empty_workfile()
        payload.update(source=src, target="Forte Circuit", direction="en")
        win.manuscript_view._replace_document(payload, None)
        win.terms_view.official_matches_updated.emit(
            (TermMatch(zh="共鸣回路", en="Forte Circuit", category="core_term", score=1.0, reason="exact"),)
        )
        hit_texts = "\n".join(win.manuscript_view.my_terms.hit_texts())
        assert "Forte Circuit" in hit_texts
        assert strings.TERMBASE_OFFICIAL_COLLISION_BADGE in hit_texts

        # Switching or clearing the manuscript must clear stale lookup_official_matches.
        payload2 = empty_workfile()
        payload2.update(source=src, target="Other", direction="en")
        win.manuscript_view._replace_document(payload2, None)
        assert win.manuscript_view._lookup_official_matches == ()
        win.manuscript_view._refresh_my_terms()
        cleared_hits = "\n".join(win.manuscript_view.my_terms.hit_texts())
        assert strings.TERMBASE_OFFICIAL_COLLISION_BADGE not in cleared_hits
    finally:
        win.manuscript_view.cancel_background_work(clear_recovery_draft=True)
        win.hide()
        win.deleteLater()


def test_my_terms_refresh_coalesces_into_single_panel_rebuild(qapp, tmp_path, monkeypatch) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-14T00:00:00Z")
    store.add(source="星声", target="Astrite", direction="en", kind="preferred_term")
    view = ManuscriptView(_dummy_client(), termbase_store=store)
    try:
        payload = empty_workfile()
        payload.update(source="星声", target="Astrite", direction="en")
        view._replace_document(payload, None)
        calls = 0
        original = view.my_terms.refresh

        def counted_refresh() -> None:
            nonlocal calls
            calls += 1
            original()

        monkeypatch.setattr(view.my_terms, "refresh", counted_refresh)
        view._refresh_my_terms()
        assert calls == 1
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_local_core_lookup_official_collisions_prefers_established_and_folds_whitespace() -> None:
    from wuwaterm.lookup import LookupCandidate, LookupResult, TermEntry

    class _FakeService:
        def lookup_exact(self, query: str, limit: int = 5) -> LookupResult:
            assert limit > 100
            if query.replace(" ", "").casefold() == "fortecircuit":
                return LookupResult(
                    query=query,
                    exact=True,
                    candidates=(
                        LookupCandidate(
                            entry=TermEntry(
                                id=1,
                                category="proper_noun",
                                source_file="derived.json",
                                source_id="tier-base:1",
                                text_key="tier_base_1",
                                zh="派生回路",
                                en="Forte Circuit",
                                pinyin="paishenghuilu",
                                pinyin_abbrev="pshl",
                            ),
                            score=100.0,
                            reason="exact",
                        ),
                        LookupCandidate(
                            entry=TermEntry(
                                id=2,
                                category="proper_noun",
                                source_file="RoleInfo.json",
                                source_id="row:2",
                                text_key="role_2",
                                zh="共鸣回路",
                                en="Forte Circuit",
                                pinyin="gongminghuilu",
                                pinyin_abbrev="gmhl",
                            ),
                            score=100.0,
                            reason="exact",
                        ),
                    ),
                )
            return LookupResult(query=query, exact=False, candidates=())

    hits = lcc._lookup_official_collisions_sync(
        _FakeService(),
        (("Forte  Circuit", "zh"), ("Unknown Term", "zh")),
    )
    assert hits == {
        ("Forte  Circuit", "zh"): {
            "zh": "共鸣回路",
            "en": "Forte Circuit",
            "source": "Forte  Circuit",
            "direction": "zh",
        }
    }


def test_manuscript_view_async_official_collision_cache_and_stale_guard(qapp, tmp_path) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-14T00:00:00Z")
    store.add(source="Forte  Circuit", target="强力回路", direction="zh", kind="preferred_term")

    class _FakeBatchClient:
        def __init__(self) -> None:
            self.is_configured = True
            self.dictionary_revision = "rev-1"
            self.calls: list[tuple[tuple[str, str], ...]] = []
            self.gate: asyncio.Event | None = None
            self.zh_label = "共鸣回路"

        async def lookup_official_collisions(self, queries):
            self.calls.append(tuple(queries))
            rev = self.dictionary_revision
            zh_val = self.zh_label
            if self.gate is not None:
                await self.gate.wait()
            hits = {
                (src, d): {"zh": zh_val, "en": "Forte Circuit", "source": src, "direction": d}
                for src, d in queries
                if "forte" in src.lower() and d == "zh"
            }
            return rev, hits

    client = _FakeBatchClient()
    view = ManuscriptView(client, termbase_store=store)

    async def _run() -> None:
        try:
            payload = empty_workfile()
            payload.update(source="Forte  Circuit", target="共鸣回路", direction="zh")
            view._replace_document(payload, None)
            view._refresh_my_terms()
            if view._official_collision_task is not None:
                await view._official_collision_task
            assert len(client.calls) == 1
            hit_texts = "\n".join(view.my_terms.hit_texts())
            assert "共鸣回路" in hit_texts
            assert strings.TERMBASE_OFFICIAL_COLLISION_BADGE in hit_texts

            # Wait: verify initial cache & whitespace-stripped key match ("ForteCircuit" -> cached hit)
            store.add(source="ForteCircuit", target="另一译法", direction="zh", kind="preferred_term")
            view._refresh_my_terms()
            assert view._official_collision_task is None
            assert len(client.calls) == 1

            # Pending offline collision gate blocks premature propagation for personal glossary drift
            entry_id = store.add(source="Skyward", target="天际", direction="zh", kind="preferred_term")["id"]
            payload_gate = empty_workfile()
            payload_gate.update(source="Skyward: Watch out.", target="苍穹：小心。", direction="zh")
            client.gate = asyncio.Event()
            view._replace_document(payload_gate, None)
            in_flight_gate = view._official_collision_task
            assert in_flight_gate is not None
            await asyncio.sleep(0)

            checking_btns = [
                btn for btn in view.consistency_card.findChildren(QPushButton)
                if btn.text() == strings.MANUSCRIPT_CONSISTENCY_APPLY_CHECKING
            ]
            assert len(checking_btns) == 1
            assert not checking_btns[0].isEnabled()

            view._propagate_consistency(
                clqa.ConsistencyPropagationRequest(
                    kind="personal_glossary_drift",
                    source="Skyward",
                    entry_id=entry_id,
                    raw_target="天际",
                    expected_target="天际",
                    entry_kind="preferred_term",
                ),
                "Skyward",
                "天际",
            )
            assert view._payload["target"] == "苍穹：小心。"
            assert len(view._undo_history) == 0

            # Once async lookup confirms no collision for Skyward, button enables and propagation succeeds
            client.gate.set()
            await in_flight_gate
            client.gate = None
            ready_btns = [
                btn for btn in view.consistency_card.findChildren(QPushButton)
                if btn.text() == strings.MANUSCRIPT_CONSISTENCY_APPLY_GLOSSARY.format(target="天际")
            ]
            assert len(ready_btns) == 1 and ready_btns[0].isEnabled()
            ready_btns[0].click()
            assert view._payload["target"] == "天际：小心。"
            assert len(view._undo_history) == 1

            # Revision change clears cache, drops stale rev-2, and auto-reschedules rev-3 without _refresh_my_terms()
            store.remove(entry_id)
            old_gate = asyncio.Event()
            client.gate = old_gate
            client.dictionary_revision = "rev-2"
            client.zh_label = "STALE-REV"
            view._refresh_my_terms()
            in_flight = view._official_collision_task
            assert in_flight is not None
            await asyncio.sleep(0)
            client.dictionary_revision = "rev-3"
            client.zh_label = "共鸣回路-v3"
            new_gate = asyncio.Event()
            client.gate = new_gate
            old_gate.set()
            await in_flight
            rescheduled = view._official_collision_task
            assert rescheduled is not None and rescheduled is not in_flight
            new_gate.set()
            await rescheduled
            assert view._official_collision_cache[("fortecircuit", "zh")].zh == "共鸣回路-v3"

            # Switching manuscript while an async batch is in flight cancels/ignores stale completion
            client.gate = asyncio.Event()
            client.dictionary_revision = "rev-4"
            client.zh_label = "STALE-DOC"
            view._refresh_my_terms()
            in_flight_doc = view._official_collision_task
            assert in_flight_doc is not None
            await asyncio.sleep(0)
            client.zh_label = "共鸣回路-fresh"
            payload2 = empty_workfile()
            payload2.update(source="Other text", target="其他文本", direction="zh")
            view._replace_document(payload2, None)
            client.gate.set()
            await in_flight_doc
            if view._official_collision_task is not None:
                await view._official_collision_task
            cached = view._official_collision_cache.get(("fortecircuit", "zh"))
            assert cached is None or cached.zh != "STALE-DOC"
        finally:
            view.cancel_background_work(clear_recovery_draft=True)
            view.close()

    asyncio.run(_run())


def test_async_official_collision_failure_shows_retry_keeps_guard_and_unlocks_on_retry(qapp, tmp_path) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-14T00:00:00Z")
    entry_id = store.add(source="Skyward", target="天际", direction="zh", kind="preferred_term")["id"]

    class _FlakyBatchClient:
        def __init__(self) -> None:
            self.is_configured = True
            self.dictionary_revision = "rev-1"
            self.should_fail = True
            self.calls = 0

        async def lookup_official_collisions(self, queries):
            self.calls += 1
            if self.should_fail:
                raise ClientError("offline_lookup_failed")
            return self.dictionary_revision, {}

    client = _FlakyBatchClient()
    view = ManuscriptView(client, termbase_store=store)

    async def _run() -> None:
        try:
            payload = empty_workfile()
            payload.update(source="Skyward: Watch out.", target="苍穹：小心。", direction="zh")
            view._replace_document(payload, None)
            in_flight = view._official_collision_task
            assert in_flight is not None
            await in_flight

            assert client.calls == 1
            assert ("skyward", "zh") in view._official_collision_failed
            assert view._official_collision_state("Skyward", "zh") == "failed"

            # UI must leave "checking..." state, show failure + retry button, and keep apply disabled
            checking_btns = [
                btn for btn in view.consistency_card.findChildren(QPushButton)
                if btn.text() == strings.MANUSCRIPT_CONSISTENCY_APPLY_CHECKING
            ]
            assert not checking_btns
            fail_labels = [
                lbl.text() for lbl in view.consistency_card.findChildren(QLabel)
                if strings.MANUSCRIPT_CONSISTENCY_COLLISION_FAILED.format(source="Skyward") in lbl.text()
            ]
            assert fail_labels
            apply_btns = [
                btn for btn in view.consistency_card.findChildren(QPushButton)
                if btn.text() == strings.MANUSCRIPT_CONSISTENCY_APPLY_GLOSSARY.format(target="天际")
            ]
            assert len(apply_btns) == 1 and not apply_btns[0].isEnabled()
            retry_btns = [
                btn for btn in view.consistency_card.findChildren(QPushButton)
                if btn.text() == strings.MANUSCRIPT_CONSISTENCY_RETRY_COLLISION
            ]
            assert len(retry_btns) == 1 and retry_btns[0].isEnabled()

            # Direct propagation must still refuse while failed
            view._propagate_consistency(
                clqa.ConsistencyPropagationRequest(
                    kind="personal_glossary_drift",
                    source="Skyward",
                    entry_id=entry_id,
                    raw_target="天际",
                    expected_target="天际",
                    entry_kind="preferred_term",
                ),
                "Skyward",
                "天际",
            )
            assert view._payload["target"] == "苍穹：小心。"
            assert len(view._undo_history) == 0

            # Passive refresh does not spin failing queries automatically
            view._refresh_my_terms()
            assert client.calls == 1

            # Clicking retry recovers cleanly and unlocks propagation once verified
            client.should_fail = False
            retry_btns[0].click()
            retry_task = view._official_collision_task
            assert retry_task is not None
            await retry_task
            assert client.calls == 2
            assert view._official_collision_state("Skyward", "zh") == "checked"
            assert not any(
                btn.text() == strings.MANUSCRIPT_CONSISTENCY_RETRY_COLLISION
                for btn in view.consistency_card.findChildren(QPushButton)
            )
            ready_btns = [
                btn for btn in view.consistency_card.findChildren(QPushButton)
                if btn.text() == strings.MANUSCRIPT_CONSISTENCY_APPLY_GLOSSARY.format(target="天际")
            ]
            assert len(ready_btns) == 1 and ready_btns[0].isEnabled()
            ready_btns[0].click()
            assert view._payload["target"] == "天际：小心。"
            assert len(view._undo_history) == 1
        finally:
            view.cancel_background_work(clear_recovery_draft=True)
            view.close()

    asyncio.run(_run())


def test_official_collision_state_machine_dialog_error_and_stale_revision_failure(qapp, tmp_path) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-14T00:00:00Z")
    store.add(source="Astral", target="星海", direction="zh", kind="preferred_term")

    class _ControlledBatchClient:
        def __init__(self) -> None:
            self.is_configured = True
            self.dictionary_revision = "rev-1"
            self.fail_on_revs: set[str] = {"rev-1"}
            self.gate: asyncio.Event | None = None
            self.calls: list[tuple[str, tuple[tuple[str, str], ...]]] = []
            self.failed_calls: list[str] = []

        async def lookup_official_collisions(self, queries):
            rev = self.dictionary_revision
            self.calls.append((rev, tuple(queries)))
            if self.gate is not None:
                await self.gate.wait()
            if rev in self.fail_on_revs:
                self.failed_calls.append(rev)
                raise OSError("disk read error")
            return rev, {}

    client = _ControlledBatchClient()
    view = ManuscriptView(client, termbase_store=store)

    async def _run() -> None:
        dialog: TermbaseDialog | None = None
        try:
            payload = empty_workfile()
            payload.update(source="Astral: Look.", target="星界：看。", direction="zh")
            view._replace_document(payload, None)
            if view._official_collision_task is not None:
                await view._official_collision_task
            assert len(client.calls) == 1
            assert view._official_collision_state("Astral", "zh") == "failed"

            # 1. Open dialog under persistent OSError: querying a form term fails once and settles cleanly
            dialog = TermbaseDialog(
                store,
                view,
                official_terms=view._collect_official_terms(store.entries, schedule=False),
                official_lookup=view._cached_official_collision,
                official_query_requester=view._request_official_collision,
            )
            view._active_termbase_dialog = dialog
            idx_zh = dialog.direction_combo.findData("zh")
            dialog.direction_combo.setCurrentIndex(idx_zh)
            dialog.source_edit.setText("Nova")
            form_task = view._official_collision_task
            assert form_task is not None
            await form_task
            assert len(client.calls) == 2
            assert view._official_collision_state("Nova", "zh") == "failed"

            # Passive refreshes, dialog reloads, and re-filling the exact same word must NOT retry
            dialog.source_edit.setText("Nova ")
            view._on_official_collision_state_changed()
            view._refresh_my_terms()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert view._official_collision_task is None
            assert len(client.calls) == 2

            # 4a. Typing a genuinely different word in the dialog clears only that word and runs once
            dialog.source_edit.setText("Forte")
            forte_task = view._official_collision_task
            assert forte_task is not None
            await forte_task
            assert len(client.calls) == 3
            assert view._official_collision_state("Forte", "zh") == "failed"

            # 2. Old-revision task FAILS after revision changed rev-1 -> rev-2: must discard old failure & reschedule rev-2
            gate_v1 = asyncio.Event()
            client.gate = gate_v1
            # Retry Astral explicitly while still on rev-1 so rev-1 task is in flight
            retry_btns = [
                btn for btn in view.consistency_card.findChildren(QPushButton)
                if btn.text() == strings.MANUSCRIPT_CONSISTENCY_RETRY_COLLISION
            ]
            assert len(retry_btns) == 1
            retry_btns[0].click()
            old_rev_task = view._official_collision_task
            assert old_rev_task is not None
            await asyncio.sleep(0)

            # Dictionary swaps to rev-2 (which succeeds), then rev-1 raises OSError
            failed_before = len(client.failed_calls)
            client.dictionary_revision = "rev-2"
            gate_v2 = asyncio.Event()
            client.gate = gate_v2
            gate_v1.set()
            await old_rev_task
            assert len(client.failed_calls) == failed_before + 1
            assert client.failed_calls[-1] == "rev-1"
            new_rev_task = view._official_collision_task
            assert new_rev_task is not None and new_rev_task is not old_rev_task
            assert view._official_collision_revision == "rev-2"
            assert not view._official_collision_failed
            gate_v2.set()
            await new_rev_task
            assert view._official_collision_state("Astral", "zh") == "checked"
            assert view._official_collision_state("Nova", "zh") == "checked"

            # 3. Replacing document while a new batch is in flight cancels it without polluting next state
            client.dictionary_revision = "rev-3"
            gate_v3 = asyncio.Event()
            client.gate = gate_v3
            view._refresh_my_terms()
            cancel_task = view._official_collision_task
            assert cancel_task is not None
            await asyncio.sleep(0)
            payload2 = empty_workfile()
            payload2.update(source="Other manuscript.", target="另一篇稿件。", direction="zh")
            view._replace_document(payload2, None)
            gate_v3.set()
            await cancel_task
            if view._official_collision_task is not None:
                await view._official_collision_task
            assert view._official_collision_state("Astral", "zh") == "checked"
        finally:
            if dialog is not None:
                dialog.close()
            view._active_termbase_dialog = None
            view.cancel_background_work(clear_recovery_draft=True)
            view.close()

    asyncio.run(_run())
