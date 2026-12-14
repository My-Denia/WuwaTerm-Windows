"""Qt UI and async 4-state official-collision tests for consistency LQA."""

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
    assert "Astrite" in hit_texts and strings.TERMBASE_OFFICIAL_COLLISION_BADGE in hit_texts

    dialog = TermbaseDialog(store, official_terms=official)
    try:
        assert not dialog.list_collision_hint.isHidden()
        dialog.table.selectRow(0)
        assert "Astrite" in dialog.list_collision_hint.text()

        dialog.source_edit.setText("astrite")
        dialog.direction_combo.setCurrentIndex(dialog.direction_combo.findData("zh"))
        assert not dialog.form_collision_hint.isHidden()
        assert "星声" in dialog.form_collision_hint.text()

        # Non-blocking: personal entry can still be saved.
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
        assert view.consistency_overview.text() == strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_COUNT.format(n=1)

        jump_btns = [
            b for b in view.consistency_card.findChildren(QPushButton)
            if b.text() == strings.MANUSCRIPT_CONSISTENCY_JUMP_SEGMENT.format(n=2)
        ]
        assert len(jump_btns) == 1
        jump_btns[0].click()
        assert view.target_edit.selected_raw_text() == "Yanyang"

        unify_btns = [
            b for b in view.consistency_card.findChildren(QPushButton)
            if b.text() == strings.MANUSCRIPT_CONSISTENCY_UNIFY_TO.format(target="Yangyang")
        ]
        assert len(unify_btns) == 1
        unify_btns[0].click()
        assert view.target_edit.raw_text() == "Yangyang: Look over here.\n\nYangyang: Follow me quickly.\n\nYangyang: Wait for me."
        assert view.undo_button.isEnabled()

        view.undo_button.click()
        assert view.target_edit.raw_text() == tgt
        assert not view.undo_button.isEnabled()
    finally:
        view.close()


def test_terms_view_lookup_matches_feed_official_hints_and_clear_on_doc_switch(qapp, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    win = MainWindow(config=ClientConfig())
    try:
        win.manuscript_view._termbase_store.add(
            source="共鸣回路", target="共鸣回路（测试）", direction="en", kind="preferred_term"
        )
        payload = empty_workfile()
        payload.update(source="共鸣回路", target="Forte Circuit", direction="en")
        win.manuscript_view._replace_document(payload, None)
        win.terms_view.official_matches_updated.emit(
            (TermMatch(zh="共鸣回路", en="Forte Circuit", category="core_term", score=1.0, reason="exact"),)
        )
        assert "Forte Circuit" in "\n".join(win.manuscript_view.my_terms.hit_texts())

        payload2 = empty_workfile()
        payload2.update(source="共鸣回路", target="Other", direction="en")
        win.manuscript_view._replace_document(payload2, None)
        win.manuscript_view._refresh_my_terms()
        assert strings.TERMBASE_OFFICIAL_COLLISION_BADGE not in "\n".join(win.manuscript_view.my_terms.hit_texts())
    finally:
        win.manuscript_view.cancel_background_work(clear_recovery_draft=True)
        win.hide()
        win.deleteLater()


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
                                id=1, category="proper_noun", source_file="derived.json",
                                source_id="tier-base:1", text_key="tier_base_1",
                                zh="派生回路", en="Forte Circuit", pinyin="p", pinyin_abbrev="p",
                            ),
                            score=100.0, reason="exact",
                        ),
                        LookupCandidate(
                            entry=TermEntry(
                                id=2, category="proper_noun", source_file="RoleInfo.json",
                                source_id="row:2", text_key="role_2",
                                zh="共鸣回路", en="Forte Circuit", pinyin="g", pinyin_abbrev="g",
                            ),
                            score=100.0, reason="exact",
                        ),
                    ),
                )
            return LookupResult(query=query, exact=False, candidates=())

    hits = lcc._lookup_official_collisions_sync(_FakeService(), (("Forte  Circuit", "zh"), ("Unknown", "zh")))
    assert hits == {
        ("Forte  Circuit", "zh"): {
            "zh": "共鸣回路", "en": "Forte Circuit", "source": "Forte  Circuit", "direction": "zh",
        }
    }


def test_async_collision_four_state_machine_revision_swap_and_cancel(qapp, tmp_path) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-14T00:00:00Z")
    entry_id = store.add(source="Skyward", target="天际", direction="zh", kind="preferred_term")["id"]

    class _BatchClient:
        def __init__(self) -> None:
            self.is_configured = True
            self.dictionary_revision = "rev-1"
            self.gate: asyncio.Event | None = None
            self.fail_on: set[str] = set()
            self.hits_for_skyward: dict[str, str] | None = None
            self.calls: list[tuple[str, tuple[tuple[str, str], ...]]] = []

        async def lookup_official_collisions(self, queries):
            rev = self.dictionary_revision
            self.calls.append((rev, tuple(queries)))
            if self.gate is not None:
                await self.gate.wait()
            if rev in self.fail_on:
                raise ClientError("offline_lookup_failed")
            hits = {}
            if self.hits_for_skyward is not None:
                for src, d in queries:
                    if src.casefold() == "skyward":
                        hits[(src, d)] = dict(self.hits_for_skyward, source=src, direction=d)
            return rev, hits

    client = _BatchClient()
    view = ManuscriptView(client, termbase_store=store)

    async def _run() -> None:
        try:
            # 1. Pending state blocks premature propagation; completion unlocks apply.
            payload = empty_workfile()
            payload.update(source="Skyward: Watch out.", target="苍穹：小心。", direction="zh")
            client.gate = asyncio.Event()
            view._replace_document(payload, None)
            task1 = view._official_collision_task
            assert task1 is not None
            await asyncio.sleep(0)
            assert view._official_collision_state("Skyward", "zh") == "checking"
            checking_btns = [
                b for b in view.consistency_card.findChildren(QPushButton)
                if b.text() == strings.MANUSCRIPT_CONSISTENCY_APPLY_CHECKING
            ]
            assert len(checking_btns) == 1 and not checking_btns[0].isEnabled()

            client.gate.set()
            await task1
            client.gate = None
            assert view._official_collision_state("Skyward", "zh") == "checked"
            apply_btns = [
                b for b in view.consistency_card.findChildren(QPushButton)
                if b.text() == strings.MANUSCRIPT_CONSISTENCY_APPLY_GLOSSARY.format(target="天际")
            ]
            assert len(apply_btns) == 1 and apply_btns[0].isEnabled()

            # 2. Revision swap fails on rev-2 -> settles in failed state with retry, no passive loop.
            client.dictionary_revision = "rev-2"
            client.fail_on = {"rev-2"}
            view._refresh_my_terms()
            assert view._official_collision_task is not None
            await view._official_collision_task
            assert view._official_collision_state("Skyward", "zh") == "failed"
            assert any(
                strings.MANUSCRIPT_CONSISTENCY_COLLISION_FAILED.format(source="Skyward") in lbl.text()
                for lbl in view.consistency_card.findChildren(QLabel)
            )
            calls_after_fail = len(client.calls)
            view._refresh_my_terms()
            assert len(client.calls) == calls_after_fail  # passive refresh never loops

            # 3. Retry succeeds with an official collision -> blocks propagation with explicit reason.
            client.fail_on.clear()
            client.hits_for_skyward = {"zh": "天穹", "en": "Skyward"}
            retry_btns = [
                b for b in view.consistency_card.findChildren(QPushButton)
                if b.text() == strings.MANUSCRIPT_CONSISTENCY_RETRY_COLLISION
            ]
            assert len(retry_btns) == 1 and retry_btns[0].isEnabled()
            retry_btns[0].click()
            assert view._official_collision_task is not None
            await view._official_collision_task
            assert view._official_collision_state("Skyward", "zh") == "checked"

            # Direct propagation request for a colliding rule reports explicit official block.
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
            assert view.target_edit.raw_text() == "苍穹：小心。"
            assert strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source="Skyward") in view.status_label.text()

            # 4. Old-revision failure during revision swap rev-3 -> rev-4 discards failure and reschedules rev-4.
            client.dictionary_revision = "rev-3"
            client.fail_on = {"rev-3"}
            gate_v3 = asyncio.Event()
            client.gate = gate_v3
            view._refresh_my_terms()
            old_task = view._official_collision_task
            assert old_task is not None
            await asyncio.sleep(0)
            client.dictionary_revision = "rev-4"
            client.hits_for_skyward = None
            gate_v4 = asyncio.Event()
            client.gate = gate_v4
            gate_v3.set()
            await old_task
            new_task = view._official_collision_task
            assert new_task is not None and new_task is not old_task
            gate_v4.set()
            await new_task
            assert view._official_collision_state("Skyward", "zh") == "checked"

            # 5. Document switch cancels in-flight lookup cleanly without polluting next draft.
            client.dictionary_revision = "rev-5"
            gate_v5 = asyncio.Event()
            client.gate = gate_v5
            view._refresh_my_terms()
            in_flight = view._official_collision_task
            assert in_flight is not None
            await asyncio.sleep(0)
            payload2 = empty_workfile()
            payload2.update(source="Other text.", target="另一段。", direction="zh")
            view._replace_document(payload2, None)
            gate_v5.set()
            await in_flight
            if view._official_collision_task is not None:
                await view._official_collision_task
            assert view.target_edit.raw_text() == "另一段。"
        finally:
            view.cancel_background_work(clear_recovery_draft=True)
            view.close()

    asyncio.run(_run())
