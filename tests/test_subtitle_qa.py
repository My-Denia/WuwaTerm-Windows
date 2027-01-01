"""Subtitle QA card (``subtitle-qa-v1``) and bilingual proofsheet export UI tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox  # noqa: E402

from wuwaterm_client import strings  # noqa: E402
from wuwaterm_client import structured_formats as sf  # noqa: E402
from wuwaterm_client.api import ApiClient  # noqa: E402
from wuwaterm_client.config import ClientConfig  # noqa: E402
from wuwaterm_client.manuscript import empty_workfile  # noqa: E402
from wuwaterm_client.ui.main_window import MainWindow  # noqa: E402
from wuwaterm_client.ui.manuscript_view import ManuscriptView  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _no_unpatched_modal(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args, **_kwargs):
        raise AssertionError("unexpected modal dialog in headless test")

    monkeypatch.setattr(QMessageBox, "exec", refuse)


SRT_CLEAN = (
    "1\n00:00:01,000 --> 00:00:03,000\n今汐\n\n"
    "2\n00:00:04,000 --> 00:00:06,000\n长离\n"
)
SRT_OVERLAP = (
    "1\n00:00:01,000 --> 00:00:03,500\n今汐\n\n"
    "2\n00:00:03,000 --> 00:00:04,000\n长离\n"
)
SRT_ONE_CUE = "1\n00:00:01,000 --> 00:00:03,000\n今汐\n"
SRT_INCONSISTENT = (
    "1\n00:00:01,000 --> 00:00:03,000\n今汐：请看这里。\n\n"
    "2\n00:00:04,000 --> 00:00:06,000\n今汐：快跟我来。\n\n"
    "3\n00:00:07,000 --> 00:00:09,000\n今汐：等等我。\n"
)


def _fresh_view() -> ManuscriptView:
    view = ManuscriptView(ApiClient(None))
    view.new_document()
    return view


def _import_srt(view: ManuscriptView, tmp_path: Path, text: str, name: str = "ep.srt") -> None:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    assert view.import_files([str(path)], "source")


def _set_target(view: ManuscriptView, target: str) -> None:
    assert view._replace_side("target", target)
    edits = view._controller.edits
    if edits.ownership.planned.proposed:
        assert edits.record_alignment(edits.ownership, "confirm")
    view._refresh_derived()


def test_non_srt_documents_strictly_hide_the_subtitle_qa_card(qapp, tmp_path: Path) -> None:
    view = _fresh_view()
    try:
        assert view.subtitle_qa_card.isHidden()
        csv_path = tmp_path / "table.csv"
        csv_path.write_text("source,target\n今汐,Jinhsi\n", encoding="utf-8")
        assert view.import_files([str(csv_path)], "source")
        assert view.subtitle_qa_card.isHidden()
        view.confirm_discard = lambda: True
        _import_srt(view, tmp_path, SRT_CLEAN)
        assert not view.subtitle_qa_card.isHidden()
        assert "尚未翻译" in view.subtitle_qa_card.summary_label.text()
        assert view.subtitle_qa_card.property("tone") == "neutral"
        assert view.subtitle_qa_card.summary_label.property("pass") is False
        assert view.new_document()
        assert view.subtitle_qa_card.isHidden()
    finally:
        view.close()


def test_subtitle_qa_summary_filter_findings_and_jump(qapp, tmp_path: Path) -> None:
    view = _fresh_view()
    try:
        _import_srt(view, tmp_path, SRT_OVERLAP)
        target_one = "Jinhsi stood upon the ancient walls of Jinzhou and watched the lanterns fade"
        target_two = "Changli"
        _set_target(view, f"{target_one}\n\n{target_two}")
        card = view.subtitle_qa_card
        assert not card.isHidden()
        assert card.current_preset() == "latin_standard"
        summary = card.summary_label.text()
        assert "共 2 条字幕" in summary
        assert "错误 1" in summary and "警告 2" in summary
        expected_peak = max(
            len(target_one) * 1000 / 2500,
            len(target_two) * 1000 / 1000,
        )
        assert strings.SUBTITLE_QA_PEAK.format(value=expected_peak) in summary
        assert card.property("tone") == "danger"
        assert card.summary_label.property("pass") is False

        rows = [
            card.findings_list.row_at_proxy(i).text
            for i in range(card.findings_list.count())
        ]
        assert len(rows) == 3
        assert any(text.startswith("#1 · 00:00:01,000–00:00:03,500 · ") for text in rows)
        assert any("阅读速度过快" in text for text in rows)
        assert any("单行过长" in text for text in rows)
        assert any("#2 · 00:00:03,000–00:00:04,000" in text for text in rows)
        assert any("与第 1 条字幕时间重叠" in text for text in rows)
        joined = "\n".join(rows)
        for internal in ("cps_exceeded", "line_too_long", "timing_overlap", "invalid_duration"):
            assert internal not in joined

        src_resets: list[int] = []
        proxy_resets: list[int] = []
        card.findings_list.source_model.modelReset.connect(lambda: src_resets.append(1))
        card.findings_list.proxy_model.modelReset.connect(lambda: proxy_resets.append(1))

        card.errors_only_check.setChecked(True)
        assert src_resets == [] and proxy_resets == []
        filtered = [
            card.findings_list.row_at_proxy(i).text
            for i in range(card.findings_list.count())
        ]
        assert len(filtered) == 1 and "时间重叠" in filtered[0]
        card.findings_list.setCurrentRow(0)
        assert view.target_edit.selected_raw_text() == target_two

        card.errors_only_check.setChecked(False)
        assert src_resets == [] and proxy_resets == []
        assert card.findings_list.count() == 3
    finally:
        view.close()


def test_subtitle_qa_errors_only_toggle_preserves_selection_without_jumping(qapp) -> None:
    from wuwaterm_client.ui.review_tracks import SubtitleQaCard

    warning_finding = sf.SubtitleQaFinding(
        cue_index=0, slot_start=0, start_ms=1000, end_ms=3000,
        code="line_too_long", severity="warning", observed=50.0, threshold=42.0,
    )
    error_finding = sf.SubtitleQaFinding(
        cue_index=1, slot_start=1, start_ms=2500, end_ms=4000,
        code="timing_overlap", severity="error", observed=500.0, detail="prev_cue:0",
    )
    report = sf.SubtitleQaReport(
        qa_version="subtitle-qa-v1",
        preset="latin_standard",
        thresholds={},
        findings=(warning_finding, error_finding),
        cue_metrics=(),
        summary={"cue_count": 2, "error_count": 1, "warning_count": 1, "translated_count": 2},
    )
    card = SubtitleQaCard()
    jumps: list[sf.SubtitleQaFinding] = []
    row_signals: list[int] = []
    src_resets: list[int] = []
    proxy_resets: list[int] = []
    card.findings_list.currentRowChanged.connect(row_signals.append)
    card.findings_list.source_model.modelReset.connect(lambda: src_resets.append(1))
    card.findings_list.proxy_model.modelReset.connect(lambda: proxy_resets.append(1))
    try:
        card.render_report(report, preset="latin_standard", on_jump=jumps.append)
        card.findings_list.setCurrentRow(1)
        assert jumps == [error_finding]

        jumps.clear()
        row_signals.clear()
        src_resets.clear()
        proxy_resets.clear()

        card.errors_only_check.setChecked(True)
        assert card.findings_list.count() == 1
        assert card.findings_list.currentRow() == 0
        assert card.findings_list.current_row_data().user_data == error_finding
        assert jumps == [] and row_signals == []

        card.errors_only_check.setChecked(False)
        assert card.findings_list.count() == 2
        assert card.findings_list.currentRow() == 1
        assert card.findings_list.current_row_data().user_data == error_finding
        assert jumps == [] and row_signals == []
        assert src_resets == [] and proxy_resets == []
    finally:
        card.close()


def test_subtitle_qa_clean_pass_summary_preset_switch_and_session_state(
    qapp, tmp_path: Path
) -> None:
    view = _fresh_view()
    try:
        _import_srt(view, tmp_path, SRT_ONE_CUE)
        target = "Welcome to the Black Shores"
        _set_target(view, target)
        card = view.subtitle_qa_card
        assert card.current_preset() == "latin_standard"
        assert "全部通过" in card.summary_label.text()
        assert "共 1 条字幕" in card.summary_label.text()
        assert strings.SUBTITLE_QA_PEAK.format(value=len(target) * 1000 / 2000) in card.summary_label.text()
        assert card.property("tone") == "success"
        assert card.summary_label.property("pass") is True
        assert card.findings_list.count() == 0

        # Switching preset recomputes immediately (CJK standard line limit 20).
        card.preset_combo.setCurrentIndex(card.preset_combo.findData("cjk_standard"))
        assert card.current_preset() == "cjk_standard"
        assert "警告 1" in card.summary_label.text()
        assert card.property("tone") == "warn"
        assert card.summary_label.property("pass") is False
        rows = [
            card.findings_list.row_at_proxy(i).text
            for i in range(card.findings_list.count())
        ]
        assert len(rows) == 1 and "单行过长" in rows[0]
        assert "line_too_long" not in rows[0]
        assert "cjk_standard" not in json.dumps(view._payload)
        assert "subtitle_qa_preset" not in view._payload

    finally:
        view.close()

    other = _fresh_view()
    try:
        _import_srt(other, tmp_path, SRT_ONE_CUE, "fresh.srt")
        assert other.subtitle_qa_card.current_preset() == "latin_standard"
        # No manual choice yet: changing the direction moves the default preset.
        other.direction_combo.setCurrentIndex(other.direction_combo.findData("zh"))
        QTest.qWait(400)
        assert other._payload["direction"] == "zh"
        assert other.subtitle_qa_card.current_preset() == "cjk_standard"
    finally:
        other.close()


def test_proofsheet_export_csv_tsv_notes_and_overwrite_guard(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = _fresh_view()
    try:
        _import_srt(view, tmp_path, SRT_INCONSISTENT)
        _set_target(view, "Jinhsi: Look over here.\n\nJinsi: Follow me quickly.\n\nJinsi: Wait for me.")
        card = view.subtitle_qa_card
        assert view._consistency_scan.issues

        csv_path = tmp_path / "out.csv"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(csv_path), ""))
        card.export_button.click()
        qapp.processEvents()
        assert csv_path.exists()
        csv_bytes = csv_path.read_bytes()
        assert csv_bytes.startswith(b"\xef\xbb\xbf")
        csv_text = csv_bytes.decode("utf-8-sig")
        assert csv_text.splitlines()[0].startswith("序号,开始,结束,时长(秒),原文,译文,状态,CPS")
        assert "Jinhsi: Look over here." in csv_text
        assert "跨段异译" in csv_text and "有 2 种译法" in csv_text
        assert view.status_label.text().startswith("已导出双语校对表")

        tsv_path = tmp_path / "out.tsv"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(tsv_path), ""))
        # A hidden sidebar defers the consistency scan; the export still needs it.
        view.set_inspector_visible(False)
        view._refresh_derived()
        assert view.export_proofsheet()
        assert tsv_path.exists()
        tsv_bytes = tsv_path.read_bytes()
        assert not tsv_bytes.startswith(b"\xef\xbb\xbf")
        assert tsv_bytes.decode("utf-8").splitlines()[0].startswith("序号\t开始\t结束\t")
        assert "跨段异译" in tsv_bytes.decode("utf-8")

        # Cancelling writes nothing.
        cancelled = tmp_path / "cancelled.csv"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: ("", ""))
        assert not view.export_proofsheet()
        assert not cancelled.exists()

        # The open manuscript path is protected from being overwritten.
        view._path = tmp_path / "draft.json"
        view._path.write_bytes(b"original manuscript")
        monkeypatch.setattr(
            QFileDialog, "getSaveFileName", lambda *_a: (str(view._path), "")
        )
        assert not view.export_proofsheet()
        assert view.status_label.text() == strings.MANUSCRIPT_PROOFSHEET_OVER_MANUSCRIPT
        assert view._path.read_bytes() == b"original manuscript"

        # A draft that no longer maps onto the skeleton refuses before the dialog.
        _set_target(view, "only one paragraph")
        monkeypatch.setattr(
            QFileDialog, "getSaveFileName",
            lambda *_a: (_ for _ in ()).throw(AssertionError("dialog opened on a failed build")),
        )
        assert not view.export_proofsheet()
        assert "无法导出校对表" in view.status_label.text()
    finally:
        view.close()


def test_proofsheet_notes_include_current_structure_check_and_drop_stale_ones(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = _fresh_view()
    try:
        srt = (
            "1\n00:00:01,000 --> 00:00:03,000\n价格是 100 元。\n\n"
            "2\n00:00:04,000 --> 00:00:06,000\n今汐\n"
        )
        _import_srt(view, tmp_path, srt)
        _set_target(view, "The price is 10 yuan.\n\nJinhsi")

        async def run_structure() -> None:
            assert view._controller.reviews.start_structure_check()
            for _ in range(200):
                task = view._controller.reviews.structure_task
                if task is None or task.done():
                    break
                await asyncio.sleep(0.01)
            assert view._controller.reviews.structure.phase == "done"

        asyncio.run(run_structure())
        assert view._controller.reviews.structure_views(view._controller.edits.current_pairs())[0].flagged

        first = tmp_path / "structure.csv"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(first), ""))
        assert view.export_proofsheet()
        first_text = first.read_bytes().decode("utf-8-sig")
        assert strings.MANUSCRIPT_L1_TITLE in first_text
        assert "译文缺少数字" in first_text

        # Editing the target invalidates that segment's structure result, so
        # its old note must not travel into the next sheet.
        _set_target(view, "The price is 100 yuan.\n\nJinhsi")
        assert view._controller.reviews.structure_views(view._controller.edits.current_pairs())[0].result is None
        second = tmp_path / "structure-edited.csv"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(second), ""))
        assert view.export_proofsheet()
        second_text = second.read_bytes().decode("utf-8-sig")
        assert strings.MANUSCRIPT_L1_TITLE not in second_text
    finally:
        view.close()


def test_subtitle_qa_jump_does_not_highlight_another_cue_when_aligned_target_is_empty(
    qapp, tmp_path: Path
) -> None:
    view = _fresh_view()
    try:
        _import_srt(view, tmp_path, SRT_CLEAN)
        _set_target(view, "Jinhsi\n\nChangli")
        edits = view._controller.edits
        edits.record_alignment(edits.ownership, action="release", source=(0, 2))
        finding = sf.SubtitleQaFinding(
            cue_index=0, slot_start=0, start_ms=1000, end_ms=3000,
            code="untranslated_cue", severity="warning",
        )
        view._jump_to_subtitle_finding(finding)
        assert view.target_edit.selected_raw_text() == ""
        assert view.source_edit.selected_raw_text() == "今汐"
        assert view.status_label.text() == strings.MANUSCRIPT_LOCATED
    finally:
        view.close()


def test_subtitle_qa_invalidates_stale_alerts_and_jumps_before_debounced_refresh(
    qapp, tmp_path: Path
) -> None:
    view = _fresh_view()
    try:
        _import_srt(view, tmp_path, SRT_ONE_CUE)
        _set_target(view, "Welcome to the Black Shores")
        card = view.subtitle_qa_card
        assert "全部通过" in card.summary_label.text()
        assert card.summary_label.property("pass") is True

        view.target_edit.selectAll()
        view.target_edit.insertPlainText("Short")
        assert card.findings_list.count() == 0 and card.findings_list.isHidden()
        assert card.summary_label.text() == strings.SUBTITLE_QA_CHECKING
        assert card.summary_label.property("pass") is False
        assert card._on_jump is None

        QTest.qWait(400)
        assert "全部通过" in card.summary_label.text()
        assert card.summary_label.property("pass") is True
    finally:
        view.close()


def test_file_menu_lists_proofsheet_export_below_structured_export(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    window = MainWindow(config=ClientConfig())
    try:
        file_menu = window.menuBar().actions()[0].menu()
        texts = [action.text() for action in file_menu.actions()]
        structured_index = texts.index(strings.MANUSCRIPT_EXPORT_STRUCTURED)
        assert texts[structured_index + 1] == strings.MANUSCRIPT_EXPORT_PROOFSHEET
    finally:
        window.manuscript_view.cancel_background_work(clear_recovery_draft=True)
        window.hide()
        window.deleteLater()
        qapp.processEvents()


def test_hidden_srt_rechecks_only_the_latest_edit_on_return(qapp, tmp_path, monkeypatch):
    view = _fresh_view()
    _import_srt(view, tmp_path, SRT_ONE_CUE)
    view._open_inspector(view.reference_scroll)
    calls = []
    scan = sf.run_srt_qa

    def count(envelope, target, **kw):
        calls.append(target)
        return scan(envelope, target, **kw)

    monkeypatch.setattr(sf, "run_srt_qa", count)
    _set_target(view, "Old")
    _set_target(view, "New")
    assert not calls and not view.subtitle_qa_card.findings_list.count()
    view._open_inspector(view.inspector_scroll)
    assert calls == ["New"]
    view._refresh_derived()
    assert calls == ["New"]
