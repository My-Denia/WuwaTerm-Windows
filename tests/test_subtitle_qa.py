"""Subtitle QA card (``subtitle-qa-v1``) and bilingual proofsheet export UI tests."""

from __future__ import annotations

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
            card.findings_list.row_at_proxy(i).text()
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

        card.errors_only_check.setChecked(True)
        filtered = [
            card.findings_list.row_at_proxy(i).text()
            for i in range(card.findings_list.count())
        ]
        assert len(filtered) == 1 and "时间重叠" in filtered[0]
        card.findings_list.setCurrentRow(0)
        assert view.target_edit.selected_raw_text() == target_two

        card.errors_only_check.setChecked(False)
        assert card.findings_list.count() == 3
    finally:
        view.close()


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
            card.findings_list.row_at_proxy(i).text()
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
        assert view.export_proofsheet()
        assert tsv_path.exists()
        tsv_bytes = tsv_path.read_bytes()
        assert not tsv_bytes.startswith(b"\xef\xbb\xbf")
        assert tsv_bytes.decode("utf-8").splitlines()[0].startswith("序号\t开始\t结束\t")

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


def test_proofsheet_notes_include_structure_check_views(qapp, tmp_path: Path) -> None:
    view = _fresh_view()
    try:
        _import_srt(view, tmp_path, SRT_CLEAN)
        envelope = view._workspace.structured
        assert envelope is not None

        class _View:
            index = 1
            result = {
                "findings": [{"rule_id": "placeholder_missing", "source_span": None, "target_span": None}],
                "omitted": 0,
                "layout": {
                    "source_paragraphs": 1, "target_paragraphs": 1,
                    "source_lines": 2, "target_lines": 1,
                },
            }

            @property
            def layout_differs(self) -> bool:
                return True

        monkeypatch_cached = view._cached_pairs
        view._cached_pairs = lambda: None  # type: ignore[method-assign]
        try:
            view._l1_views = [_View()]
            notes = view._proofsheet_segment_notes(envelope)
        finally:
            view._cached_pairs = monkeypatch_cached  # type: ignore[method-assign]
        assert 1 in notes
        assert "格式核查" in notes[1]
        assert "段落 1→1，行数 2→1" in notes[1]
        assert "译文缺少占位符或标签" in notes[1]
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
