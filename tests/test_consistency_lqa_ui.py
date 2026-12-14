"""Qt UI integration tests for consistency LQA card and official-term collision hints."""
from __future__ import annotations

import httpx
import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from wuwaterm_client import consistency_lqa as clqa  # noqa: E402
from wuwaterm_client import strings  # noqa: E402
from wuwaterm_client import termbase as tb  # noqa: E402
from wuwaterm_client.api import ApiClient, TermMatch  # noqa: E402
from wuwaterm_client.config import ClientConfig  # noqa: E402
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
        win.terms_view.official_matches_updated.emit(
            (TermMatch(zh="共鸣回路", en="Forte Circuit", category="core_term", score=1.0, reason="exact"),)
        )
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
        win.manuscript_view._refresh_my_terms()
        hit_texts = "\n".join(win.manuscript_view.my_terms.hit_texts())
        assert "Forte Circuit" in hit_texts
        assert strings.TERMBASE_OFFICIAL_COLLISION_BADGE in hit_texts
    finally:
        win.manuscript_view.cancel_background_work(clear_recovery_draft=True)
        win.hide()
        win.deleteLater()
