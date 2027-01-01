"""Qt UI and async 4-state official-collision tests for consistency LQA."""

from __future__ import annotations

import asyncio

import httpx
import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QComboBox, QFrame, QLabel, QPushButton, QSpinBox  # noqa: E402

from wuwaterm_client import consistency_lqa as clqa  # noqa: E402
from wuwaterm_client import strings  # noqa: E402
from wuwaterm_client import termbase as tb  # noqa: E402
from wuwaterm_client.document.ownership import Document, plan  # noqa: E402
from wuwaterm_client.api import ApiClient, TermMatch  # noqa: E402
from wuwaterm_client.config import ClientConfig  # noqa: E402
from wuwaterm_client.errors import ClientError  # noqa: E402
from wuwaterm_client.manuscript import empty_workfile  # noqa: E402
from wuwaterm_client.official_collisions import OfficialCollisionSource  # noqa: E402
from wuwaterm_client.ui.main_window import MainWindow  # noqa: E402
from wuwaterm_client.ui.manuscript_view import ManuscriptView  # noqa: E402
from wuwaterm_client.ui.termbase_dialog import MyTermsPanel, TermbaseDialog  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _uncheck(card, segment):
    model = card.preview_scroll.model()
    row = next(i for i, patch in enumerate(card.active_preview.patches) if patch.segment_index == segment)
    assert model.setData(model.index(row), Qt.CheckState.Unchecked, Qt.ItemDataRole.CheckStateRole)


def _paired(payload):
    """Open the links the translator already accepted before proofreading."""
    doc = Document.reopen(payload["source"], payload["target"], payload.get("alignments"))
    if not payload.get("alignments") and plan(doc).proposed:
        doc = Document.reopen(doc.source, doc.target, plan(doc).proposed)
    return doc.restore(payload.get("paragraph_protection"))


def _dummy_client() -> ApiClient:
    async def handler(_request):  # pragma: no cover
        raise AssertionError("no network call expected")

    return ApiClient("https://test.invalid", _test_transport=httpx.MockTransport(handler))


def test_termbase_dialog_and_my_terms_panel_show_non_blocking_official_collision_hints(qapp, tmp_path) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-14T00:00:00Z")
    store.add(source="星声", target="星之声", direction="en", kind="preferred_term")
    official = clqa.build_official_term_index([clqa.KnownOfficialTerm(zh="星声", en="Astrite")])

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


def test_grouped_speaker_jump_does_not_land_on_an_earlier_mention(qapp):
    source = "🌓我听到心了。\r\n心：来了。\r\n心：再会。"
    target = "🌓I heard Hsin.\r\nHeart: Here.\r\nHsin: Bye."
    doc = Document.seed(source, target, [dict(start=0, end=len(source), left=0, right=len(target))])
    view = ManuscriptView(ApiClient(None))
    try:
        view.set_inspector_visible(True)
        view._replace_document(dict(empty_workfile(), source=source, target=target, direction="en"), None, doc)
        issue, = view._consistency_scan.inconsistencies
        expected = {"Heart": (9, 16), "Hsin": (16, 30)}
        for variant in issue.variants:
            occurrence, = variant.occurrences
            assert (occurrence.source_span.start, occurrence.target_span.start) == expected[variant.display]
        jumps = [b for b in view.consistency_card.findChildren(QPushButton)
                 if b.text() == strings.MANUSCRIPT_CONSISTENCY_JUMP_SEGMENT.format(n=1)]
        assert len(jumps) == 2
        landed = []
        for button in jumps:
            button.click()
            landed.append((view.source_edit.raw_selection(), view.target_edit.raw_selection()))
        assert sorted(landed) == [((9, 10), (16, 21)), ((16, 17), (30, 34))]
        assert view.target_edit.raw_text() == target
        card = view.consistency_card
        assert card._snapshot and card._issues_layout.count()
        assert view.new_document()
        assert card._snapshot is card._render_key is None
        assert not card._issues_layout.count()
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_review_chooses_any_name_and_occurrence_without_building_every_card(qapp):
    names = ["故人" + chr(0x4e01 + i) for i in range(48)]
    source = "\n\n".join(f"{name}：来吧。" for name in names for _ in range(9))
    target = "\n\n".join((["Rover: Here."] + ["Traveller: Here."] * 8) * len(names))
    payload = dict(empty_workfile(), source=source, target=target, direction="en")
    view = ManuscriptView(ApiClient(None))
    try:
        view.set_inspector_visible(True)
        view._replace_document(payload, None, _paired(payload))
        host = view.consistency_card.issues_host
        picker = host.findChild(QComboBox)
        assert picker.count() == len(names)
        picker.setCurrentText(names[-1])
        number = host.findChild(QSpinBox)
        assert number.maximum() == 8
        assert len(host.findChildren(QPushButton)) <= 5
        number.setValue(8)
        assert view.target_edit.raw_selection()[0] == target.rindex("Traveller")
        assert view.source_edit.raw_selection()[0] == source.rindex(names[-1])
        last = next(button for button in host.findChildren(QPushButton)
                    if button.text() == strings.MANUSCRIPT_CONSISTENCY_JUMP_SEGMENT.format(n=432))
        view._refresh_consistency_lqa()
        assert host.findChild(QComboBox) is picker
        assert picker.currentText() == names[-1]
        assert last in host.findChildren(QPushButton) and last.isEnabled()
        view.consistency_card.invalidate_actions()
        assert not last.isEnabled()
        view.target_edit.set_raw_cursor_offset(0)
        host.findChild(QSpinBox).setValue(4)
        assert view.target_edit.raw_selection() is None and view.target_edit.raw_cursor_offset() == 0
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_consistency_card_reuses_detail_widgets_when_unchanged_and_isolates_same_spelling(
    qapp, tmp_path
) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-14T00:00:00Z")
    store.add(source="秧秧", target="Yangyang", direction="en", kind="preferred_term")
    view = ManuscriptView(_dummy_client(), termbase_store=store)
    try:
        src = "秧秧：请看这里。\n\n秧秧：快跟我来。\n\n秧秧：等等我。"
        tgt = "Yangyang: Look over here.\n\nYanyang: Follow me.\n\nYanying: Wait."
        payload = empty_workfile()
        payload.update(source=src, target=tgt, direction="en")
        view.set_inspector_visible(True)
        view._replace_document(payload, None, _paired(payload))

        card = view.consistency_card
        picker_before = card.issues_host.findChild(QComboBox)
        card_before = card.issues_host.findChild(QFrame, "consistencyItem")
        assert picker_before is not None and card_before is not None
        buttons_before = list(card.issues_host.findChildren(QPushButton))
        labels_before = list(card.issues_host.findChildren(QLabel))

        # Repeated identical notifications must reuse picker, detail card, labels, and buttons.
        for _ in range(3):
            view._refresh_consistency_lqa()
        assert card.issues_host.findChild(QComboBox) is picker_before
        assert card.issues_host.findChild(QFrame, "consistencyItem") is card_before
        assert list(card.issues_host.findChildren(QPushButton)) == buttons_before
        assert list(card.issues_host.findChildren(QLabel)) == labels_before

        # Collision-state-only change updates controls in place without rebuilding detail widgets.
        scan = view._consistency_scan
        card.render_scan(
            scan,
            on_unify=view._open_consistency_preview,
            on_jump=view._jump_to_span,
            enabled=True,
            collisions={clqa._collision_key("秧秧"): "checking"},
            on_retry_collision=view.retry_official_collision_check,
        )
        assert list(card.issues_host.findChildren(QPushButton)) == buttons_before
        unify_btns = [
            b for b in buttons_before
            if b.objectName() == "secondaryButton" and b.text() != strings.MANUSCRIPT_CONSISTENCY_RETRY_COLLISION
        ]
        assert len(unify_btns) >= 4  # 3 variants + 1 personal glossary entry under same spelling
        assert all(not b.isEnabled() for b in unify_btns)

        card.render_scan(
            scan,
            on_unify=view._open_consistency_preview,
            on_jump=view._jump_to_span,
            enabled=True,
            collisions={},
            on_retry_collision=view.retry_official_collision_check,
        )
        assert list(card.issues_host.findChildren(QPushButton)) == buttons_before
        assert all(b.isEnabled() for b in unify_btns)

        # Same-spelling entries (inconsistency vs personal glossary drift) keep distinct requests/scopes.
        captured: list[tuple[clqa.ConsistencyPropagationRequest, str, str]] = []
        card.render_scan(
            scan,
            on_unify=lambda req, s, t: captured.append((req, s, t)),
            on_jump=view._jump_to_span,
            enabled=True,
            collisions={},
        )
        variant_btn = next(
            b for b in unify_btns
            if b.text() == strings.MANUSCRIPT_CONSISTENCY_UNIFY_TO.format(target="Yangyang")
        )
        glossary_btn = next(
            b for b in unify_btns
            if b.text() == strings.MANUSCRIPT_CONSISTENCY_APPLY_GLOSSARY.format(target="Yangyang")
        )
        variant_btn.click()
        glossary_btn.click()
        assert [req.kind for req, _, _ in captured] == [
            "source_rendering_inconsistency",
            "personal_glossary_drift",
        ]
        assert captured[0][0].entry_id == "" and captured[1][0].entry_id != ""
        assert captured[0][0].expected_snapshot is scan.snapshot
        assert captured[1][0].expected_snapshot is scan.snapshot
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_review_distinguishes_repeated_speakers_inside_one_translation_unit(qapp):
    source = "心：一。\r\n心：二。\r\n心：三。"
    target = "Heart: One.\r\nHsin: Two.\r\nHeart: Three."
    doc = Document.seed(source, target, [dict(start=0, end=len(source), left=0, right=len(target))])
    view = ManuscriptView(ApiClient(None))
    try:
        view.set_inspector_visible(True)
        view._replace_document(dict(empty_workfile(), source=source, target=target, direction="en"), None, doc)
        number = view.consistency_card.issues_host.findChild(QSpinBox)
        assert number.maximum() == 2
        number.setValue(2)
        assert view.source_edit.raw_selection()[0] == source.rindex("心")
        assert view.target_edit.raw_selection()[0] == target.rindex("Heart")
        assert view.target_edit.raw_text() == target
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_manuscript_view_consistency_card_unify_jump_and_single_step_undo(qapp, tmp_path) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-14T00:00:00Z")
    view = ManuscriptView(_dummy_client(), termbase_store=store)
    try:
        src = "秧秧：请看这里。\n\n秧秧：快跟我来。\n\n秧秧：等等我。"
        tgt = "Yangyang: Look over here.\n\nYanyang: Follow me quickly.\n\nYanyang: Wait for me."
        payload = empty_workfile()
        payload.update(source=src, target=tgt, direction="en")
        view.set_inspector_visible(True)
        view._replace_document(payload, None, _paired(payload))

        assert not view.consistency_card.isHidden()
        assert view.layers_card.consistency_overview.text() == strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_COUNT.format(n=1)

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
        # Unified single path: clicking unify opens the inline preview without writing yet.
        assert not view.consistency_card.preview_host.isHidden()
        assert view.target_edit.raw_text() == tgt
        assert not view.undo_button.isEnabled()
        assert view.consistency_card.selected_preview_segments() == (1, 2)
        assert view.consistency_card.preview_apply_button.isEnabled()

        view.consistency_card.preview_apply_button.click()
        assert view.consistency_card.preview_host.isHidden()
        assert view.target_edit.raw_text() == "Yangyang: Look over here.\n\nYangyang: Follow me quickly.\n\nYangyang: Wait for me."
        assert view.undo_button.isEnabled()
        assert not view.consistency_card.review_changed_host.isHidden()

        view.undo_button.click()
        assert view.target_edit.raw_text() == tgt
        assert not view.undo_button.isEnabled()
        assert view.consistency_card.review_changed_host.isHidden()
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
        win.manuscript_view._replace_document(payload, None, _paired(payload))
        win.terms_view.official_matches_updated.emit(
            (TermMatch(zh="共鸣回路", en="Forte Circuit", category="core_term", score=1.0, reason="exact"),)
        )
        win.manuscript_view._open_inspector(win.manuscript_view.reference_scroll)
        assert "Forte Circuit" in "\n".join(win.manuscript_view.my_terms.hit_texts())

        payload2 = empty_workfile()
        payload2.update(source="共鸣回路", target="Other", direction="en")
        win.manuscript_view._replace_document(payload2, None, _paired(payload2))
        win.manuscript_view._refresh_my_terms()
        assert strings.TERMBASE_OFFICIAL_COLLISION_BADGE not in "\n".join(win.manuscript_view.my_terms.hit_texts())
    finally:
        win.manuscript_view.cancel_background_work(clear_recovery_draft=True)
        win.hide()
        win.deleteLater()


def test_async_collision_four_state_machine_revision_swap_and_cancel(qapp, tmp_path) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-14T00:00:00Z")
    entry_id = store.add(source="Skyward", target="天际", direction="zh", kind="preferred_term")["id"]

    store.add(source="Private entry", target="稿件里没有这个词", direction="zh", kind="preferred_term")
    store.add(source="词", target="Word", direction="en", kind="preferred_term")

    class _BatchClient:
        def __init__(self) -> None:
            self.is_configured = True
            self.dictionary_revision = "rev-1"
            self.gate: asyncio.Event | None = None
            self.fail_on: set[str] = set()
            self.hits_for_skyward: dict[str, str] | None = None
            self.calls: list[tuple[str, tuple[tuple[str, str], ...]]] = []

        def official_collision_source(self):
            return OfficialCollisionSource(
                scope="dictionary", ready=True, revision=self.dictionary_revision
            )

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
            view.set_inspector_visible(True)
            view._replace_document(payload, None, _paired(payload))
            task1 = view.provenance._official_collision_task
            assert task1 is not None
            await asyncio.sleep(0)
            assert view.provenance.official_collision_state("Skyward", "zh") == "checking"
            assert client.calls == [("rev-1", (("Skyward", "zh"),))]
            checking_btns = [
                b for b in view.consistency_card.findChildren(QPushButton)
                if b.text() == strings.MANUSCRIPT_CONSISTENCY_APPLY_GLOSSARY.format(target="天际")
            ]
            assert len(checking_btns) == 1 and not checking_btns[0].isEnabled()
            assert any(lbl.text() == strings.MANUSCRIPT_CONSISTENCY_COLLISION_CHECKING.format(source="Skyward")
                       for lbl in view.consistency_card.findChildren(QLabel))

            client.gate.set()
            await task1
            client.gate = None
            assert view.provenance.official_collision_state("Skyward", "zh") == "checked"
            apply_btns = [
                b for b in view.consistency_card.findChildren(QPushButton)
                if b.text() == strings.MANUSCRIPT_CONSISTENCY_APPLY_GLOSSARY.format(target="天际")
            ]
            assert len(apply_btns) == 1 and apply_btns[0].isEnabled()

            # 2. Revision swap fails on rev-2 -> settles in failed state with retry, no passive loop.
            client.dictionary_revision = "rev-2"
            client.fail_on = {"rev-2"}
            view._refresh_my_terms()
            assert view.provenance._official_collision_task is not None
            await view.provenance._official_collision_task
            assert view.provenance.official_collision_state("Skyward", "zh") == "failed"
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
            assert view.provenance._official_collision_task is not None
            await view.provenance._official_collision_task
            assert view.provenance.official_collision_state("Skyward", "zh") == "checked"

            # Unified preview/apply path for a colliding rule reports explicit official block.
            blocked_preview = view._open_consistency_preview(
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
            assert blocked_preview is not None and blocked_preview.official_collision is not None
            assert not view.consistency_card.preview_apply_button.isEnabled()
            view._apply_active_consistency_preview((0,))
            assert view.target_edit.raw_text() == "苍穹：小心。"
            assert strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source="Skyward") in view.status_label.text()
            view._cancel_active_consistency_preview()

            # 4. Old-revision failure during revision swap rev-3 -> rev-4 discards failure and reschedules rev-4.
            client.dictionary_revision = "rev-3"
            client.fail_on = {"rev-3"}
            gate_v3 = asyncio.Event()
            client.gate = gate_v3
            view._refresh_my_terms()
            old_task = view.provenance._official_collision_task
            assert old_task is not None
            await asyncio.sleep(0)
            client.dictionary_revision = "rev-4"
            client.hits_for_skyward = None
            gate_v4 = asyncio.Event()
            client.gate = gate_v4
            gate_v3.set()
            await old_task
            new_task = view.provenance._official_collision_task
            assert new_task is not None and new_task is not old_task
            gate_v4.set()
            await new_task
            assert view.provenance.official_collision_state("Skyward", "zh") == "checked"

            # 5. Document switch cancels in-flight lookup cleanly without polluting next draft.
            client.dictionary_revision = "rev-5"
            gate_v5 = asyncio.Event()
            client.gate = gate_v5
            view._refresh_my_terms()
            in_flight = view.provenance._official_collision_task
            assert in_flight is not None
            await asyncio.sleep(0)
            payload2 = empty_workfile()
            payload2.update(source="Other text.", target="另一段。", direction="zh")
            view._replace_document(payload2, None, _paired(payload2))
            gate_v5.set()
            await in_flight
            if view.provenance._official_collision_task is not None:
                await view.provenance._official_collision_task
            assert view.target_edit.raw_text() == "另一段。"
            assert view.provenance._official_collision_task is None
            assert all(queries == (("Skyward", "zh"),) for _, queries in client.calls)
        finally:
            view.cancel_background_work(clear_recovery_draft=True)
            view.close()

    asyncio.run(_run())


def test_coexisting_variant_and_personal_rule_share_collision_gate_across_checking_failed_and_blocked(
    qapp, tmp_path
) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-14T00:00:00Z")
    entry_id = store.add(source="秧秧", target="Yanyang", direction="en", kind="preferred_term")["id"]

    class _CoexistClient:
        def __init__(self) -> None:
            self.is_configured = True
            self.dictionary_revision = "rev-1"
            self.gate: asyncio.Event | None = None
            self.should_fail = False
            self.official_hit: dict[str, str] | None = None

        def official_collision_source(self):
            return OfficialCollisionSource(
                scope="dictionary", ready=True, revision=self.dictionary_revision
            )

        async def lookup_official_collisions(self, queries):
            rev = self.dictionary_revision
            if self.gate is not None:
                await self.gate.wait()
            if self.should_fail:
                raise ClientError("offline_lookup_failed")
            hits = {}
            if self.official_hit is not None:
                for src, d in queries:
                    if src == "秧秧" and d == "en":
                        hits[(src, d)] = dict(self.official_hit, source=src, direction=d)
            return rev, hits

    client = _CoexistClient()
    view = ManuscriptView(client, termbase_store=store)
    src = "秧秧：请看这里。\n\n秧秧：快跟我来。"
    tgt = "Yangyang: Look over here.\n\nYanyang: Follow me."
    variant_req = clqa.ConsistencyPropagationRequest(
        kind="source_rendering_inconsistency",
        source="秧秧",
        chosen_target="Yanyang",
    )
    glossary_req = clqa.ConsistencyPropagationRequest(
        kind="personal_glossary_drift",
        source="秧秧",
        entry_id=entry_id,
        raw_target="Yanyang",
        expected_target="Yanyang",
        entry_kind="preferred_term",
    )

    async def _run() -> None:
        try:
            payload = empty_workfile()
            payload.update(source=src, target=tgt, direction="en")

            # 1. checking state: BOTH variant unify and personal glossary buttons disabled; direct calls blocked.
            client.gate = asyncio.Event()
            view._replace_document(payload, None, _paired(payload))
            assert view.provenance._official_collision_task is None
            view.set_inspector_visible(True)
            in_flight = view.provenance._official_collision_task
            assert in_flight is not None
            await asyncio.sleep(0)
            assert view.provenance.official_collision_state("秧秧", "en") == "checking"
            action_btns = [
                b for b in view.consistency_card.findChildren(QPushButton)
                if b.objectName() == "secondaryButton"
            ]
            assert len(action_btns) >= 3  # 2 variant buttons + 1 personal glossary button
            assert all(not b.isEnabled() for b in action_btns)

            for req in (variant_req, glossary_req):
                p_check = view._open_consistency_preview(req, "秧秧", "Yanyang")
                assert p_check is not None and p_check.collision_state == "checking"
                assert not view.consistency_card.preview_apply_button.isEnabled()
                view._apply_active_consistency_preview((0,))
                view._cancel_active_consistency_preview()
            assert view.target_edit.raw_text() == tgt
            assert not view.undo_button.isEnabled()

            # 2. failed state: BOTH entries stay disabled, retry button is offered, preview/apply blocked.
            client.should_fail = True
            client.gate.set()
            await in_flight
            client.gate = None
            assert view.provenance.official_collision_state("秧秧", "en") == "failed"
            unify_btns = [
                b for b in view.consistency_card.findChildren(QPushButton)
                if b.objectName() == "secondaryButton" and b.text() != strings.MANUSCRIPT_CONSISTENCY_RETRY_COLLISION
            ]
            retry_btns = [
                b for b in view.consistency_card.findChildren(QPushButton)
                if b.text() == strings.MANUSCRIPT_CONSISTENCY_RETRY_COLLISION
            ]
            assert unify_btns and all(not b.isEnabled() for b in unify_btns)
            assert len(retry_btns) == 1 and retry_btns[0].isEnabled()

            for req in (variant_req, glossary_req):
                p_fail = view._open_consistency_preview(req, "秧秧", "Yanyang")
                assert p_fail is not None and p_fail.collision_state == "failed"
                assert not view.consistency_card.preview_apply_button.isEnabled()
                view._apply_active_consistency_preview((0,))
                view._cancel_active_consistency_preview()
            assert view.target_edit.raw_text() == tgt
            assert not view.undo_button.isEnabled()

            # 3. confirmed official collision: retry confirms official term -> BOTH entries blocked.
            client.should_fail = False
            client.official_hit = {"zh": "秧秧", "en": "Yangyang"}
            retry_btns[0].click()
            retry_task = view.provenance._official_collision_task
            assert retry_task is not None
            await retry_task
            assert view.provenance.official_collision_state("秧秧", "en") == "checked"
            blocked_btns = [
                b for b in view.consistency_card.findChildren(QPushButton)
                if b.objectName() == "secondaryButton"
            ]
            assert blocked_btns and all(not b.isEnabled() for b in blocked_btns)
            assert any(
                strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source="秧秧") in lbl.text()
                for lbl in view.consistency_card.findChildren(QLabel)
            )

            assert [lbl.text() for lbl in view.consistency_card.findChildren(QLabel)
                    if "Yangyang" in lbl.text()] == [
                strings.MANUSCRIPT_CONSISTENCY_CANDIDATE.format(zh="秧秧", en="Yangyang")]

            for req in (variant_req, glossary_req):
                p_blk = view._open_consistency_preview(req, "秧秧", "Yanyang")
                assert p_blk is not None and p_blk.official_collision is not None
                assert not view.consistency_card.preview_apply_button.isEnabled()
                view._apply_active_consistency_preview((0,))
                view._cancel_active_consistency_preview()
            assert view.target_edit.raw_text() == tgt
            assert not view.undo_button.isEnabled()
            assert strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source="秧秧") in view.status_label.text()
        finally:
            view.cancel_background_work(clear_recovery_draft=True)
            view.close()

    asyncio.run(_run())


def test_stale_button_in_debounce_window_cannot_modify_newly_added_segment(qapp, tmp_path) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-14T00:00:00Z")
    view = ManuscriptView(_dummy_client(), termbase_store=store)
    try:
        src = "秧秧：请看这里。\n\n秧秧：快跟我来。"
        tgt = "Yangyang: Look over here.\n\nYanyang: Follow me."
        payload = empty_workfile()
        payload.update(source=src, target=tgt, direction="en")
        view.set_inspector_visible(True)
        view._replace_document(payload, None, _paired(payload))

        old_btn = next(
            b for b in view.consistency_card.findChildren(QPushButton)
            if b.text() == strings.MANUSCRIPT_CONSISTENCY_UNIFY_TO.format(target="Yangyang")
        )
        assert old_btn.isEnabled()

        # Edit draft to append a new inconsistent segment; do NOT let the 300 ms debounce timer fire yet.
        new_src = src + "\n\n秧秧：等等我。"
        new_tgt = tgt + "\n\nYanyang: Wait for me."
        src_file = tmp_path / "src_new.txt"
        tgt_file = tmp_path / "tgt_new.txt"
        src_file.write_text(new_src, encoding="utf-8", newline="\n")
        tgt_file.write_text(new_tgt, encoding="utf-8", newline="\n")
        assert view.import_files([str(src_file)], "source")
        assert view.import_files([str(tgt_file)], "target")
        undo_depth_before = len(view._controller.edits.history.undo)

        # Old button must be disabled immediately on edit.
        assert not old_btn.isEnabled()
        # Even if clicked or force-emitted before debounce refresh, newly added segment and undo stack stay untouched.
        old_btn.click()
        old_btn.clicked.emit()
        assert view.target_edit.raw_text() == new_tgt
        assert "Yanyang: Wait for me." in view.target_edit.raw_text()
        assert len(view._controller.edits.history.undo) == undo_depth_before
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_save_and_preview_12_patch_batch_partial_uncheck_single_undo_and_skips(qapp, tmp_path) -> None:
    """12 applicable patches + 1 protected + 1 not_found: partial uncheck applies only selected
    in one EditHistory step, one Ctrl+Z restores draft while keeping saved personal term."""
    import hashlib

    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-15T00:00:00Z")
    view = ManuscriptView(_dummy_client(), termbase_store=store)
    try:
        src_lines = [f"主C：请执行第 {i + 1} 轮循环。" for i in range(12)]
        tgt_lines = [f"Carry: Run rotation {i + 1}." for i in range(12)]
        # Paragraph 12 (0-based): protected paragraph with old surface
        src_lines.append("主C：受保护段落。")
        tgt_lines.append("Carry: Protected line.")
        # Paragraph 13 (0-based): prose mention without deterministic old-surface alignment (not_found)
        src_lines.append("今天我们讨论主C在队伍里的站位。")
        tgt_lines.append("Today we discuss positioning in the team.")

        src = "\n\n".join(src_lines)
        tgt = "\n\n".join(tgt_lines)
        payload = empty_workfile()
        payload.update(source=src, target=tgt, direction="en")
        payload["paragraph_protection"] = [{
            "target_index": 12,
            "target_hash": hashlib.sha256(b"Carry: Protected line.").hexdigest(),
            "origin": "manual",
            "source_hash": None,
            "direction": None,
        }]
        view._replace_document(payload, None, _paired(payload))

        entry = store.add(source="主C", target="main DPS", direction="en", kind="preferred_term")
        preview = view._open_termbase_entry_preview(entry, expected_identity=view._current_manuscript_identity())
        assert preview is not None
        assert [item.segment_index for item in preview.patches] == list(range(12))
        skipped_by_seg = {s.segment_index: s.reason for s in preview.skipped_segments}
        assert skipped_by_seg[12] == "protected"
        assert skipped_by_seg[13] == "not_found"
        assert "已验证未忽略" not in view.consistency_card.preview_skipped_label.text()
        assert "受保护段" in view.consistency_card.preview_skipped_label.text()
        assert "未定位旧译" in view.consistency_card.preview_skipped_label.text()

        # Uncheck 2 of the 12 patches (segments 2 and 7) -> apply only 10 patches.
        _uncheck(view.consistency_card, 2)
        _uncheck(view.consistency_card, 7)
        assert len(view.consistency_card.selected_preview_segments()) == 10
        assert strings.MANUSCRIPT_CONSISTENCY_PREVIEW_APPLY.format(n=10) == (
            view.consistency_card.preview_apply_button.text()
        )

        view.consistency_card.preview_apply_button.click()
        after = view.target_edit.raw_text()
        assert after.count("main DPS: Run rotation") == 10
        assert "Carry: Run rotation 3." in after
        assert "Carry: Run rotation 8." in after
        assert "Carry: Protected line." in after
        # Local LQA auto-refreshes and still reports remaining drift segments.
        assert len(view._consistency_scan.glossary_drifts) == 1
        assert 2 in view._consistency_scan.glossary_drifts[0].segment_indices
        assert 7 in view._consistency_scan.glossary_drifts[0].segment_indices

        # One single undo restores the entire batch while keeping the saved termbase entry.
        assert view.undo_button.isEnabled()
        view.undo_button.click()
        assert view.target_edit.raw_text() == tgt
        assert not view.undo_button.isEnabled()
        assert len(store.entries) == 1 and store.entries[0]["id"] == entry["id"]
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_preview_official_collision_blocks_even_official_rendering_and_guides_to_terms_track(
    qapp, tmp_path
) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-15T00:00:00Z")
    view = ManuscriptView(_dummy_client(), termbase_store=store)
    try:
        src = "共鸣者：请看这里。\n\n共鸣者：快跟我来。"
        tgt = "Resonator: Look here.\n\nResonater: Follow me."
        payload = empty_workfile()
        payload.update(source=src, target=tgt, direction="en")
        view._replace_document(payload, None, _paired(payload))
        view.set_lookup_official_matches(
            (TermMatch(zh="共鸣者", en="Resonator", category="core_term", score=1.0, reason="exact"),)
        )
        # Even when saving the exact official rendering "Resonator" as a personal term,
        # preview blocks personal-termbase bypass and guides to official terms track.
        entry = store.add(source="共鸣者", target="Resonator", direction="en", kind="preferred_term")
        preview = view._open_termbase_entry_preview(entry, expected_identity=view._current_manuscript_identity())
        assert preview is not None
        assert preview.official_collision is not None
        assert preview.patches == ()
        assert not view.consistency_card.preview_apply_button.isEnabled()
        assert "Resonator" in view.consistency_card.preview_notice.text()
        assert not view.consistency_card.preview_official_guide_button.isHidden()

        view.consistency_card.preview_official_guide_button.click()
        assert view.track_group.checkedId() == 0
        assert view.target_edit.raw_text() == tgt
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_preview_invalidates_on_draft_edit_and_rechecks_cleanly(qapp, tmp_path) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-15T00:00:00Z")
    view = ManuscriptView(_dummy_client(), termbase_store=store)
    try:
        src = "主C：请看这里。\n\n主C：快跟我来。"
        tgt = "Carry: Look here.\n\nCarry: Follow me."
        payload = empty_workfile()
        payload.update(source=src, target=tgt, direction="en")
        view._replace_document(payload, None, _paired(payload))
        entry = store.add(source="主C", target="main DPS", direction="en", kind="preferred_term")

        preview = view._open_termbase_entry_preview(entry, expected_identity=view._current_manuscript_identity())
        assert preview is not None and view.consistency_card.preview_apply_button.isEnabled()

        # Mutate draft while preview is open -> preview becomes stale and apply is rejected.
        edited = {"target": "Carry: Look here!\n\nCarry: Follow me."}
        outcome = view._controller.edits.apply_edit(edited)
        view._finish(outcome, editors=True)
        assert not view.consistency_card.preview_apply_button.isEnabled()
        assert strings.MANUSCRIPT_CONSISTENCY_PREVIEW_STALE in view.consistency_card.preview_notice.text()
        assert not view.consistency_card.preview_scroll.isEnabled()

        # Even forcing _apply_active_consistency_preview refuses to write.
        view._apply_active_consistency_preview((0, 1))
        assert view.target_edit.raw_text() == "Carry: Look here!\n\nCarry: Follow me."

        # Rechecking may only replace the other occurrence. The edit protected the first.
        view.consistency_card.preview_recheck_button.click()
        assert view.consistency_card.preview_apply_button.isEnabled()
        view.consistency_card.preview_apply_button.click()
        assert view.target_edit.raw_text() == "Carry: Look here!\n\nmain DPS: Follow me."
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_post_apply_scoped_review_button_is_on_demand_and_only_reviews_changed_pairs(qapp, tmp_path) -> None:
    """Applying patches never auto-calls remote review/LLM; clicking the explicit button
    runs ReviewCoordinator strictly on the mapped changed review pair indices (zero leakage in
    top-level or nested context/precedents fields) and marks the report as partial/scoped."""
    import json

    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-15T00:00:00Z")
    review_payloads: list[dict] = []
    semantic_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import hashlib

        body = json.loads(request.content) if request.content else {}
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={
                "api_version": "v1",
                "request_id": "caps",
                "capabilities": ["semantic-review-v1"],
            })
        if request.url.path == "/v1/reviews":
            review_payloads.append(body)
            h_s = hashlib.sha256(body["source"].encode()).hexdigest()
            h_t = hashlib.sha256(body["target"].encode()).hexdigest()
            return httpx.Response(200, json={
                "request_id": "req-r",
                "source_revision": h_s,
                "target_revision": h_t,
                "rule_version": "review-v2",
                "matcher_revision": "a" * 64,
                "dictionary": {"schema_version": "1", "source_commit": "b" * 40, "term_count": 1, "revision": "a" * 64},
                "coverage": {"evaluated": 0, "not_evaluated": 0, "rules": ["review.term_pair", "review.sentence_meaning"]},
                "findings": [],
                "truncated": False,
            })
        if request.url.path == "/v1/semantic-reviews":
            semantic_payloads.append(body)
            h_s = hashlib.sha256(body["source"].encode()).hexdigest()
            h_t = hashlib.sha256(body["target"].encode()).hexdigest()
            return httpx.Response(200, json={
                "request_id": "req-sem",
                "review_version": "semantic-review-v1",
                "source_revision": h_s,
                "target_revision": h_t,
                "term_basis": {"dictionary_revision": "a" * 64, "matcher_revision": "a" * 64},
                "status": "complete",
                "status_reason": None,
                "dropped_unanchored": 0,
                "checked": [
                    "omission",
                    "unsupported_addition",
                    "meaning_shift",
                    "negation_change",
                    "quantity_change",
                    "reference_inconsistency",
                    "term_sense",
                ],
                "issues": [],
                "truncated": False,
                "truncated_reason": None,
                "omitted_issues": 0,
            })
        raise AssertionError(request.url.path)

    client = ApiClient("https://test.invalid", token_provider=lambda: "tok", _test_transport=httpx.MockTransport(handler))
    view = ManuscriptView(client, termbase_store=store)

    async def _run() -> None:
        try:
            filler_s = "用于切分审校段落的长文本内容。" * 60
            filler_t = "Long paragraph content to create distinct review segments. " * 25
            src = "\n\n".join([
                f"普通段零：共鸣者 {filler_s}",
                f"主C：段落一 共鸣者 {filler_s}",
                f"普通段二：{filler_s}",
                f"主C：段落三 {filler_s}",
            ])
            tgt = "\n\n".join([
                f"Plain zero: Resonator {filler_t}",
                f"Carry: Seg one Resonator {filler_t}",
                f"Plain two: {filler_t}",
                f"Carry: Seg three {filler_t}",
            ])
            # Plant a precedent choice inside UNSELECTED segment 0 for a term also appearing in segment 1.
            s0_term_start = src.index("共鸣者")
            s0_term_end = s0_term_start + len("共鸣者")
            payload = empty_workfile()
            payload.update(
                source=src,
                target=tgt,
                direction="en",
                choices=[
                    {
                        "source": src,
                        "source_span": {"start": s0_term_start, "end": s0_term_end, "text": "共鸣者"},
                        "choice": "official_pair",
                        "candidate": {"zh": "共鸣者", "en": "UNSELECTED_PRECEDENT_ZERO"},
                    }
                ],
            )
            view._replace_document(payload, None, _paired(payload))
            view.precedents_check.setChecked(True)
            from wuwaterm_client import semantic_session as _sessions
            assert _sessions.precedent_candidates(view._payload, view._controller.edits.current_pairs()), (
                "precondition: unselected segment 0 choice must be a valid precedent candidate"
            )
            entry = store.add(source="主C", target="main DPS", direction="en", kind="preferred_term")

            preview = view._open_termbase_entry_preview(entry, expected_identity=view._current_manuscript_identity())
            assert preview is not None
            # Uncheck segment 3 so ONLY segment 1 is changed.
            _uncheck(view.consistency_card, 3)
            view.consistency_card.preview_apply_button.click()

            # Zero automatic remote calls on apply!
            assert review_payloads == []
            assert semantic_payloads == []
            assert not view.consistency_card.review_changed_host.isHidden()
            assert view.consistency_card.review_changed_button.text() == (
                strings.MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED.format(n=1)
            )

            # Explicit click triggers scoped review ONLY for the changed segment 1.
            view.consistency_card.review_changed_button.click()
            for _ in range(100):
                tasks = [t for t in (view._controller.reviews.task, view._controller.reviews.semantic_task) if t is not None and not t.done()]
                if not tasks:
                    await asyncio.sleep(0)
                    break
                await asyncio.wait(tasks)

            assert len(review_payloads) == 1
            assert len(semantic_payloads) == 1
            # Verify FULL serialized request bodies (including nested context.before & precedents)
            # contain ZERO text from unselected segments 0, 2, or 3.
            assert "context" not in semantic_payloads[0]
            assert semantic_payloads[0].get("precedents") == []
            for full_body in (*review_payloads, *semantic_payloads):
                serialized = json.dumps(full_body, ensure_ascii=False)
                assert "段落一" in full_body["source"] and "main DPS: Seg one" in full_body["target"]
                for forbidden in (
                    "普通段零",
                    "Plain zero",
                    "普通段二",
                    "Plain two",
                    "段落三",
                    "Seg three",
                    "UNSELECTED_PRECEDENT_ZERO",
                ):
                    assert forbidden not in serialized

            # Scoped long-manuscript report must identify checked/total segments rather than full report.
            assert view._report is not None
            assert view._report.get("scope") == {"checked_segments": 1, "total_segments": 4}
            assert view.report_label.text() == strings.MANUSCRIPT_SCOPED_REPORT.format(
                checked=1,
                total=4,
                count=0,
                not_evaluated=0,
            )

            # Now run a full review across all 4 segments -> establishes valid history for all 4 segments
            # and clears scoped wording back to full current report.
            review_payloads.clear()
            semantic_payloads.clear()
            view._start_review()
            for _ in range(100):
                tasks = [t for t in (view._controller.reviews.task, view._controller.reviews.semantic_task) if t is not None and not t.done()]
                if not tasks:
                    await asyncio.sleep(0)
                    break
                await asyncio.wait(tasks)
            assert view._report is not None
            assert "scope" not in view._report
            assert view.report_label.text() == strings.MANUSCRIPT_CURRENT_REPORT.format(
                count=0,
                not_evaluated=0,
            )

            # With valid history already present on all 4 segments, modify ONLY segment 3 and run scoped
            # review on that 1 segment: other 3 segments' historical results remain valid (shown == 4),
            # yet the report MUST still label this run as partial 1/4 scoped review (not full report).
            review_payloads.clear()
            semantic_payloads.clear()
            preview2 = view._open_termbase_entry_preview(entry, expected_identity=view._current_manuscript_identity())
            assert preview2 is not None and [item.segment_index for item in preview2.patches] == [3]
            view.consistency_card.preview_apply_button.click()
            assert review_payloads == [] and semantic_payloads == []
            assert view.consistency_card.review_changed_button.text() == (
                strings.MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED.format(n=1)
            )
            view.consistency_card.review_changed_button.click()
            for _ in range(100):
                tasks = [t for t in (view._controller.reviews.task, view._controller.reviews.semantic_task) if t is not None and not t.done()]
                if not tasks:
                    await asyncio.sleep(0)
                    break
                await asyncio.wait(tasks)

            assert len(review_payloads) == 1 and len(semantic_payloads) == 1
            assert "段落三" in review_payloads[0]["source"] and "main DPS: Seg three" in review_payloads[0]["target"]
            assert view._report is not None
            assert view._report.get("scope") == {"checked_segments": 1, "total_segments": 4}
            assert view.report_label.text() == strings.MANUSCRIPT_SCOPED_REPORT.format(
                checked=1,
                total=4,
                count=0,
                not_evaluated=0,
            )

            # Triggering another full review afterwards clears partial scope back to full current report.
            view._start_review()
            for _ in range(100):
                tasks = [t for t in (view._controller.reviews.task, view._controller.reviews.semantic_task) if t is not None and not t.done()]
                if not tasks:
                    await asyncio.sleep(0)
                    break
                await asyncio.wait(tasks)
            assert view._report is not None
            assert "scope" not in view._report
            assert view.report_label.text() == strings.MANUSCRIPT_CURRENT_REPORT.format(
                count=0,
                not_evaluated=0,
            )
        finally:
            view.cancel_background_work(clear_recovery_draft=True)
            view.close()

    asyncio.run(_run())


def test_short_manuscript_scoped_review_respects_explicit_alignments_and_truthful_whole_doc_label(
    qapp, tmp_path
) -> None:
    """Short docs with multiple pairs send ONLY the changed pair (zero nested context/precedents
    leakage) and report partial scope; short single-pair docs show a truthful whole-document button
    and full current report."""
    import json

    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-15T00:00:00Z")
    review_payloads: list[dict] = []
    semantic_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import hashlib

        body = json.loads(request.content) if request.content else {}
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={
                "api_version": "v1",
                "request_id": "caps",
                "capabilities": ["semantic-review-v1"],
            })
        if request.url.path == "/v1/reviews":
            review_payloads.append(body)
            return httpx.Response(200, json={
                "request_id": "req-short-r",
                "source_revision": hashlib.sha256(body["source"].encode()).hexdigest(),
                "target_revision": hashlib.sha256(body["target"].encode()).hexdigest(),
                "rule_version": "review-v2",
                "matcher_revision": "a" * 64,
                "dictionary": {"schema_version": "1", "source_commit": "b" * 40, "term_count": 1, "revision": "a" * 64},
                "coverage": {"evaluated": 0, "not_evaluated": 0, "rules": ["review.term_pair", "review.sentence_meaning"]},
                "findings": [],
                "truncated": False,
            })
        if request.url.path == "/v1/semantic-reviews":
            semantic_payloads.append(body)
            return httpx.Response(200, json={
                "request_id": "req-short-sem",
                "review_version": "semantic-review-v1",
                "source_revision": hashlib.sha256(body["source"].encode()).hexdigest(),
                "target_revision": hashlib.sha256(body["target"].encode()).hexdigest(),
                "term_basis": {"dictionary_revision": "a" * 64, "matcher_revision": "a" * 64},
                "status": "complete",
                "status_reason": None,
                "dropped_unanchored": 0,
                "checked": [
                    "omission", "unsupported_addition", "meaning_shift",
                    "negation_change", "quantity_change", "reference_inconsistency", "term_sense",
                ],
                "issues": [],
                "truncated": False,
                "truncated_reason": None,
                "omitted_issues": 0,
            })
        raise AssertionError(request.url.path)

    client = ApiClient("https://test.invalid", token_provider=lambda: "tok", _test_transport=httpx.MockTransport(handler))
    view = ManuscriptView(client, termbase_store=store)

    async def _run() -> None:
        try:
            # Part A1: short manuscript (<=2000 chars) with TWO explicit alignment pairs separated by an
            # untranslated gap -> pair_segments_with_gaps yields 3 pairs (ready indices 0 and 2).
            src = "主C：第一对齐段 共鸣者。\n\n未译中段。\n\n主C：第二对齐段 共鸣者。"
            tgt = "Carry: First aligned Resonator.\n\nCarry: Second aligned Resonator."
            s0_end = len("主C：第一对齐段 共鸣者。")
            s1_start = src.index("主C：第二对齐段 共鸣者。")
            t0_end = len("Carry: First aligned Resonator.")
            t1_start = tgt.index("Carry: Second aligned Resonator.")
            s0_term_start = src.index("共鸣者")
            s0_term_end = s0_term_start + len("共鸣者")
            payload = empty_workfile()
            payload.update(
                source=src,
                target=tgt,
                direction="en",
                alignments=[
                    {
                        "source": {"start": 0, "end": s0_end, "text": src[:s0_end]},
                        "target": {"start": 0, "end": t0_end, "text": tgt[:t0_end]},
                    },
                    {
                        "source": {"start": s1_start, "end": len(src), "text": src[s1_start:]},
                        "target": {"start": t1_start, "end": len(tgt), "text": tgt[t1_start:]},
                    },
                ],
                choices=[
                    {
                        "source": src,
                        "source_span": {"start": s0_term_start, "end": s0_term_end, "text": "共鸣者"},
                        "choice": "official_pair",
                        "candidate": {"zh": "共鸣者", "en": "UNSELECTED_ALIGN_PRECEDENT"},
                    }
                ],
            )
            view._replace_document(payload, None, _paired(payload))
            view.precedents_check.setChecked(True)
            from wuwaterm_client import semantic_session as _sessions
            assert _sessions.precedent_candidates(view._payload, view._controller.edits.current_pairs()), (
                "precondition: unselected segment 0 choice must be a valid precedent candidate"
            )
            entry = store.add(source="主C", target="main DPS", direction="en", kind="preferred_term")

            preview = view._open_termbase_entry_preview(entry, expected_identity=view._current_manuscript_identity())
            assert preview is not None
            # Uncheck alignment 0 so ONLY alignment 1 (review pair index 2) is changed.
            _uncheck(view.consistency_card, 0)
            view.consistency_card.preview_apply_button.click()

            assert review_payloads == [] and semantic_payloads == []
            assert view.consistency_card.review_changed_button.text() == (
                strings.MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED.format(n=1)
            )
            view.consistency_card.review_changed_button.click()
            for _ in range(100):
                tasks = [t for t in (view._controller.reviews.task, view._controller.reviews.semantic_task) if t is not None and not t.done()]
                if not tasks:
                    await asyncio.sleep(0)
                    break
                await asyncio.wait(tasks)

            assert len(review_payloads) == 1 and len(semantic_payloads) == 1
            assert review_payloads[0]["source"] == "主C：第二对齐段 共鸣者。"
            assert review_payloads[0]["target"] == "main DPS: Second aligned Resonator."
            assert semantic_payloads[0]["source"] == "主C：第二对齐段 共鸣者。"
            assert semantic_payloads[0]["target"] == "main DPS: Second aligned Resonator."
            assert "context" not in semantic_payloads[0]
            assert semantic_payloads[0].get("precedents") == []
            for full_body in (*review_payloads, *semantic_payloads):
                serialized = json.dumps(full_body, ensure_ascii=False)
                for forbidden in ("第一对齐段", "First aligned", "未译中段", "UNSELECTED_ALIGN_PRECEDENT"):
                    assert forbidden not in serialized
            assert view._report is not None
            assert view._report.get("scope") == {"checked_segments": 1, "total_segments": 3}
            assert view.report_label.text() == strings.MANUSCRIPT_SCOPED_REPORT.format(
                checked=1,
                total=3,
                count=0,
                not_evaluated=0,
            )

            # Part A2: short manuscript (1801..2000 chars, still <= DOCUMENT_REVIEW_LIMIT) with 2 ready pairs
            # sends ONLY the changed pair (no context.before from pair 0) and reports 1/2 partial scope.
            review_payloads.clear()
            semantic_payloads.clear()
            mid_src = f"主C：段甲。{'甲' * 940}\n\n主C：段乙。{'乙' * 940}"
            mid_tgt = f"Carry: Alpha. {'a' * 930}\n\nCarry: Beta. {'b' * 930}"
            assert len(mid_src) <= 2000 and len(mid_tgt) <= 2000
            mid_payload = empty_workfile()
            mid_payload.update(source=mid_src, target=mid_tgt, direction="en")
            view._replace_document(mid_payload, None, _paired(mid_payload))
            mid_preview = view._open_termbase_entry_preview(entry, expected_identity=view._current_manuscript_identity())
            assert mid_preview is not None
            _uncheck(view.consistency_card, 0)
            view.consistency_card.preview_apply_button.click()
            assert view.consistency_card.review_changed_button.text() == (
                strings.MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED.format(n=1)
            )
            view.consistency_card.review_changed_button.click()
            for _ in range(100):
                tasks = [t for t in (view._controller.reviews.task, view._controller.reviews.semantic_task) if t is not None and not t.done()]
                if not tasks:
                    await asyncio.sleep(0)
                    break
                await asyncio.wait(tasks)
            assert len(review_payloads) == 1 and len(semantic_payloads) == 1
            assert "context" not in semantic_payloads[0]
            for full_body in (*review_payloads, *semantic_payloads):
                serialized = json.dumps(full_body, ensure_ascii=False)
                assert "段乙" in full_body["source"] and "main DPS: Beta." in full_body["target"]
                for forbidden in ("段甲", "Alpha", "甲甲甲", "aaa"):
                    assert forbidden not in serialized
            assert view._report is not None
            assert view._report.get("scope") == {"checked_segments": 1, "total_segments": 2}
            assert view.report_label.text() == strings.MANUSCRIPT_SCOPED_REPORT.format(
                checked=1,
                total=2,
                count=0,
                not_evaluated=0,
            )

            # Part B: short manuscript with NO split (1 whole-doc pair) -> truthful whole-doc label
            # AND full current report wording (not partial/scoped).
            review_payloads.clear()
            semantic_payloads.clear()
            plain_payload = empty_workfile()
            plain_payload.update(source="主C：段一。\n\n主C：段二。", target="Carry: One.\n\nCarry: Two.", direction="en")
            view._replace_document(plain_payload, None, _paired(plain_payload))
            plain_preview = view._open_termbase_entry_preview(entry, expected_identity=view._current_manuscript_identity())
            assert plain_preview is not None
            _uncheck(view.consistency_card, 1)
            view.consistency_card.preview_apply_button.click()
            assert view.consistency_card.review_changed_button.text() == strings.MANUSCRIPT_CONSISTENCY_REVIEW_WHOLE
            view.consistency_card.review_changed_button.click()
            for _ in range(100):
                tasks = [t for t in (view._controller.reviews.task, view._controller.reviews.semantic_task) if t is not None and not t.done()]
                if not tasks:
                    await asyncio.sleep(0)
                    break
                await asyncio.wait(tasks)
            assert view._report is not None
            assert "scope" not in view._report
            assert view.report_label.text() == strings.MANUSCRIPT_CURRENT_REPORT.format(
                count=0,
                not_evaluated=0,
            )
        finally:
            view.cancel_background_work(clear_recovery_draft=True)
            view.close()

    asyncio.run(_run())


def test_preview_pending_and_failed_collision_blocks_apply_and_recovers_on_recheck(qapp, tmp_path) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-15T00:00:00Z")

    class _CollisionClient:
        def __init__(self) -> None:
            self.is_configured = True
            self.dictionary_revision = "rev-1"
            self.gate: asyncio.Event | None = None
            self.should_fail = False

        def official_collision_source(self):
            return OfficialCollisionSource(
                scope="dictionary", ready=True, revision=self.dictionary_revision
            )

        async def lookup_official_collisions(self, queries):
            rev = self.dictionary_revision
            if self.gate is not None:
                await self.gate.wait()
            if self.should_fail:
                raise ClientError("offline_lookup_failed")
            return rev, {}

    client = _CollisionClient()
    view = ManuscriptView(client, termbase_store=store)

    async def _run() -> None:
        try:
            payload = empty_workfile()
            payload.update(source="主C：准备爆发。", target="Carry: Ready.", direction="en")
            view._replace_document(payload, None, _paired(payload))
            entry = store.add(source="主C", target="main DPS", direction="en", kind="preferred_term")

            # 1. Pending collision check disables apply in preview.
            client.gate = asyncio.Event()
            client.should_fail = True
            preview = view._open_termbase_entry_preview(entry, expected_identity=view._current_manuscript_identity())
            task1 = view.provenance._official_collision_task
            assert preview is not None and task1 is not None
            await asyncio.sleep(0)
            assert preview.collision_state in ("checking", "unscheduled")
            assert preview.plan is None and not preview.patches
            assert not view.consistency_card.preview_apply_button.isEnabled()

            # 2. Failed collision check keeps apply disabled and offers Recheck.
            client.gate.set()
            await task1
            client.gate = None
            assert not view.consistency_card.preview_apply_button.isEnabled()
            assert view.consistency_card.preview_recheck_button.isEnabled()
            assert strings.MANUSCRIPT_CONSISTENCY_PREVIEW_COLLISION_FAILED.format(source="主C") in (
                view.consistency_card.preview_notice.text()
            )

            # 3. Clicking Recheck retries collision lookup; once clean, preview unlocks apply.
            client.should_fail = False
            view.consistency_card.preview_recheck_button.click()
            task2 = view.provenance._official_collision_task
            assert task2 is not None
            await task2
            assert view.consistency_card.preview_apply_button.isEnabled()
            view.consistency_card.preview_apply_button.click()
            assert view.target_edit.raw_text() == "main DPS: Ready."
        finally:
            view.cancel_background_work(clear_recovery_draft=True)
            view.close()

    asyncio.run(_run())


def test_unready_local_dictionary_blocks_preview_apply_until_ready_and_unknown_skip_reason_is_localized(
    qapp, tmp_path
) -> None:
    from wuwaterm_client.ui.review_tracks import ConsistencyLqaCard

    assert ConsistencyLqaCard._skip_reason_label("unexpected_internal_code") == (
        strings.MANUSCRIPT_CONSISTENCY_SKIP_REASON_UNKNOWN
    )

    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-15T00:00:00Z")

    class _LocalUnreadyClient:
        def __init__(self) -> None:
            self.is_configured = True
            self.revision = "rev-local-1"
            self.terms_ready = False
            self.calls = 0

        def official_collision_source(self):
            return OfficialCollisionSource(
                scope="dictionary", ready=self.terms_ready, revision=self.revision
            )

        async def lookup_official_collisions(self, queries):
            self.calls += 1
            return self.revision, {}

    client = _LocalUnreadyClient()
    view = ManuscriptView(client, termbase_store=store)

    async def _run() -> None:
        try:
            payload = empty_workfile()
            payload.update(source="主C：准备爆发。", target="Carry: Ready.", direction="en")
            view._replace_document(payload, None, _paired(payload))
            entry = store.add(source="主C", target="main DPS", direction="en", kind="preferred_term")
            view._refresh_my_terms()

            # Unready local dictionary must NEVER report "checked" or allow apply.
            assert view.provenance.official_collision_state("主C", "en") == "unready"
            preview = view._open_termbase_entry_preview(entry, expected_identity=view._current_manuscript_identity())
            assert preview is not None and preview.collision_state == "unready"
            assert not view.consistency_card.preview_apply_button.isEnabled()
            assert view.consistency_card.preview_recheck_button.isEnabled()
            assert strings.MANUSCRIPT_CONSISTENCY_PREVIEW_COLLISION_UNREADY.format(source="主C") in (
                view.consistency_card.preview_notice.text()
            )
            view._apply_active_consistency_preview((0,))
            assert view.target_edit.raw_text() == "Carry: Ready."
            assert not view.undo_button.isEnabled()
            assert client.calls == 0

            # Once local dictionary becomes ready, Recheck queries collisions and unlocks apply.
            client.terms_ready = True
            view.consistency_card.preview_recheck_button.click()
            task = view.provenance._official_collision_task
            assert task is not None
            await task
            assert client.calls == 1
            assert view.provenance.official_collision_state("主C", "en") == "checked"
            assert view.consistency_card.preview_apply_button.isEnabled()
            view.consistency_card.preview_apply_button.click()
            assert view.target_edit.raw_text() == "main DPS: Ready."
        finally:
            view.cancel_background_work(clear_recovery_draft=True)
            view.close()

    asyncio.run(_run())


def test_official_collision_preview_without_occurrences_blocks_and_hides_skip_details(
    qapp, tmp_path
) -> None:
    """No segment mentions the official word: still blocked and explained, with no skip noise."""
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-15T00:00:00Z")
    view = ManuscriptView(_dummy_client(), termbase_store=store)
    try:
        src = "秧秧：请看这里。\n\n秧秧：快跟我来。"
        tgt = "Yangyang: Look here.\n\nYangyang: Follow me."
        payload = empty_workfile()
        payload.update(source=src, target=tgt, direction="en")
        view._replace_document(payload, None, _paired(payload))
        view.set_lookup_official_matches(
            (TermMatch(zh="共鸣者", en="Resonator", category="core_term", score=1.0, reason="exact"),)
        )
        entry = store.add(source="共鸣者", target="Resonater", direction="en", kind="preferred_term")
        preview = view._open_termbase_entry_preview(
            entry, expected_identity=view._current_manuscript_identity()
        )
        assert preview is not None
        assert preview.official_collision is not None
        assert preview.patches == ()
        assert preview.skipped_segments == ()
        assert not view.consistency_card.preview_apply_button.isEnabled()
        assert "Resonator" in view.consistency_card.preview_notice.text()
        assert view.consistency_card.preview_skipped_label.isHidden()
        assert strings.MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL.format(source="共鸣者") in (
            view.status_label.text()
        )
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_official_collision_preview_lists_only_the_segment_that_mentions_the_term(
    qapp, tmp_path
) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-15T00:00:00Z")
    view = ManuscriptView(_dummy_client(), termbase_store=store)
    try:
        unrelated_src = [f"普通段落 {i}。" for i in range(39)]
        unrelated_tgt = [f"A plain paragraph {i}." for i in range(39)]
        src = "\n\n".join([*unrelated_src, "共鸣者：请看这里。"])
        tgt = "\n\n".join([*unrelated_tgt, "Resonater: Look here."])
        payload = empty_workfile()
        payload.update(source=src, target=tgt, direction="en")
        view._replace_document(payload, None, _paired(payload))
        view.set_lookup_official_matches(
            (TermMatch(zh="共鸣者", en="Resonator", category="core_term", score=1.0, reason="exact"),)
        )
        entry = store.add(source="共鸣者", target="Resonater", direction="en", kind="preferred_term")
        preview = view._open_termbase_entry_preview(
            entry, expected_identity=view._current_manuscript_identity()
        )
        assert preview is not None
        assert preview.official_collision is not None
        assert preview.patches == ()
        assert [(s.segment_index, s.reason) for s in preview.skipped_segments] == [
            (39, "official_collision")
        ]
        assert not view.consistency_card.preview_apply_button.isEnabled()
        expected_details = strings.MANUSCRIPT_CONSISTENCY_PREVIEW_SKIPPED_GROUP.format(
            reason=strings.MANUSCRIPT_CONSISTENCY_SKIP_REASONS["official_collision"],
            segments="40",
            count=1,
        )
        assert view.consistency_card.preview_skipped_label.text() == (
            strings.MANUSCRIPT_CONSISTENCY_PREVIEW_SKIPPED_HEADING.format(n=1, details=expected_details)
        )
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_hidden_inspector_defers_its_cards_until_opened(
    qapp, tmp_path, monkeypatch
) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-25T00:00:00Z")
    view = ManuscriptView(_dummy_client(), termbase_store=store)
    calls: list[tuple[str, str]] = []
    real_scan = clqa.scan_consistency_lqa

    def counting_scan(snapshot, *args, **kwargs):
        calls.append((snapshot.document.source, snapshot.document.target))
        return real_scan(snapshot, *args, **kwargs)

    monkeypatch.setattr(clqa, "scan_consistency_lqa", counting_scan)
    try:
        view.set_inspector_visible(False)
        src = "秧秧：请看这里。\n\n秧秧：快跟我来。\n\n秧秧：等等我。"
        tgt = "Yangyang: Look over here.\n\nYanyang: Follow me quickly.\n\nYanyang: Wait for me."
        payload = empty_workfile()
        payload.update(source=src, target=tgt, direction="en")
        view._replace_document(payload, None, _paired(payload))
        view._refresh_derived()
        assert calls == []

        # Opening the inspector flushes the deferred scan once.
        view.set_inspector_visible(True)
        assert len(calls) == 1
        assert view.layers_card.consistency_overview.text() == strings.MANUSCRIPT_CONSISTENCY_OVERVIEW_COUNT.format(n=1)
        assert view.layers_card.l1_run_button.isEnabled()

        # Closing and reopening with no edits does not rescan.
        view.set_inspector_visible(False)
        view.set_inspector_visible(True)
        assert len(calls) == 1

        view.segments_track_button.click()
        assert not view.consistency_card.isVisibleTo(view)
        view.target_edit.selectAll()
        view.target_edit.insertPlainText(tgt.replace("Yanyang", "Yangyang"))
        view._refresh_derived()
        assert len(calls) == 1
        view.terms_track_button.click()
        assert calls[-1] == (src, view.target_edit.raw_text())
        assert not view._consistency_scan.issues
        view._refresh_derived()
        assert len(calls) == 2
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_bilingual_list_keeps_position_and_choices_through_lookup_and_undo(qapp, tmp_path, monkeypatch) -> None:
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-26T00:00:00Z")
    view = ManuscriptView(_dummy_client(), termbase_store=store)
    try:
        n_a = 131
        n_b = 51
        src_lines = ["秧秧：第0段。"] + [f"秧秧：第{i}段。" for i in range(1, n_a)]
        tgt_lines = ["Yangyang: Segment 0."] + [f"Yanyang: Segment {i}." for i in range(1, n_a)]
        src_lines += ["炽霞：同行0。"] + [f"炽霞：同行{i}。" for i in range(1, n_b)]
        tgt_lines += ["Chixia: Along 0."] + [f"Chixya: Along {i}." for i in range(1, n_b)]
        src = "\n\n".join(src_lines)
        tgt = "\n\n".join(tgt_lines)
        payload = empty_workfile()
        payload.update(source=src, target=tgt, direction="en")
        view._replace_document(payload, None, _paired(payload))
        view.resize(1100, 800)
        view.show()
        qapp.processEvents()

        req_a = clqa.ConsistencyPropagationRequest(
            kind="source_rendering_inconsistency",
            source="秧秧",
            chosen_target="Yangyang",
        )
        displayed = set()
        context = clqa.ConsistencyPropagationPreview.context

        def observed(plan, patch):
            displayed.add(patch.segment_index)
            return context(plan, patch)

        monkeypatch.setattr(clqa.ConsistencyPropagationPreview, "context", observed)
        preview = view._open_consistency_preview(req_a, "秧秧", "Yangyang")
        qapp.processEvents()
        card = view.consistency_card
        rows = card.preview_scroll
        model = rows.model()
        assert preview and model.rowCount() == len(card.selected_preview_segments()) == 130
        assert len(displayed) < 20
        card.preview_select_none_button.click()
        assert card.selected_preview_segments() == () and not card.preview_apply_button.isEnabled()
        card.preview_select_all_button.click()
        assert len(card.selected_preview_segments()) == 130

        # Talk to the native index, including rows that have never been displayed.
        rows.setFocus()
        QTest.keyClick(rows, Qt.Key.Key_End)
        QTest.keyClick(rows, Qt.Key.Key_Space)
        qapp.processEvents()
        last = rows.currentIndex()
        assert last.row() == 129 and last.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Unchecked
        assert "第130段" in last.data() and "Segment 130" in last.data()
        assert 130 not in card.selected_preview_segments()
        assert len(displayed) < 40
        pos = rows.verticalScrollBar().value()
        assert pos > 0
        repaints = []
        rows.model().dataChanged.connect(lambda *_: repaints.append(True))
        view._refresh_consistency_lqa(schedule_lookup=False, force=True)
        qapp.processEvents()
        assert card.active_preview is preview
        assert not repaints
        assert rows.currentIndex() == last
        # A reflow can fit an extra line at the end. Stay on the same row and within the new bounds.
        assert rows.verticalScrollBar().value() == min(pos, rows.verticalScrollBar().maximum())
        assert rows.viewport().rect().intersects(rows.visualRect(last))
        assert 130 not in card.selected_preview_segments()
        card.preview_locate_button.click()
        assert view.status_label.text() == strings.MANUSCRIPT_LOCATED

        req_b = clqa.ConsistencyPropagationRequest(
            kind="source_rendering_inconsistency", source="炽霞", chosen_target="Chixia",
        )
        view._open_consistency_preview(req_b, "炽霞", "Chixia")
        qapp.processEvents()
        assert model.rowCount() == len(card.selected_preview_segments()) == 50
        assert rows.currentIndex().row() == rows.verticalScrollBar().value() == 0
        assert "炽霞" in rows.currentIndex().data()

        view._open_consistency_preview(req_a, "秧秧", "Yangyang")
        QTest.keyClick(rows, Qt.Key.Key_Space)
        card.preview_apply_button.click()
        qapp.processEvents()
        assert card.preview_host.isHidden() and model.rowCount() == 0
        updated = view.target_edit.raw_text()
        assert "Yanyang: Segment 1." in updated
        assert "Yangyang: Segment 130." in updated
        assert updated.count("Yanyang:") == 1

        # Single-step undo restores original text with no leftover preview cards.
        view.undo_button.click()
        qapp.processEvents()
        assert view.target_edit.raw_text() == tgt
        assert card.preview_host.isHidden()
        assert model.rowCount() == 0
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()
