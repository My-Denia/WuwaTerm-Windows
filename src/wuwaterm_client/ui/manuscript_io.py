"""Structured file import/export, clipboard continuity and work-position persistence."""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog

from .. import semantic_session as sessions
from .. import strings
from .. import structured_formats as sf
from ..config import MAX_PANEL_WIDTH, MIN_PANEL_WIDTH
from ..document.ownership import Document
from ..manuscript import empty_workfile
from ..services.workspace_io import STRUCTURED_SUFFIXES as _STRUCTURED_SUFFIXES
from ..services.workspace_io import TEXT_SUFFIXES as _TEXT_SUFFIXES
from ..services.workspace_io import (
    atomic_write_bytes,
    build_proofsheet_export,
    build_prose_export,
    build_structured_export,
    format_envelope_payload,
    read_import_text,
    read_json_import,
    read_structured_import,
    render_report_markdown,
    restore_structured_envelope,
    structured_error_text,
)
from .editor_widget import LosslessEditor


def _view_module():
    """Resolve ``manuscript_view`` hooks dynamically so monkeypatches on that module apply."""
    return sys.modules[f"{__package__}.manuscript_view"]


def _structured_kind_label(kind: str) -> str:
    """What an imported structured file is, for a status line."""
    return strings.STRUCTURED_KIND_LABELS.get(kind, kind)


class ManuscriptIOMixin:
    """Structured imports/exports, report/prose exports, drag-drop, clipboard and work position."""

    def _export(self, title, suggested, filters, *, content, overwrite, failed, done) -> bool:
        """Choose the destination once and protect the open manuscript for every export."""
        name, _ = QFileDialog.getSaveFileName(self, title, suggested, filters)
        if not name:
            return False
        destination = Path(name)
        if self._path is not None and destination.resolve() == self._path.resolve():
            self.status_label.setText(overwrite)
            return False
        try:
            atomic_write_bytes(destination, content(destination))
        except sf.StructuredFormatError as exc:
            self.status_label.setText(failed.format(reason=structured_error_text(exc.code)))
            return False
        except OSError as exc:
            self.status_label.setText(failed.format(reason=str(exc)))
            return False
        self.status_label.setText(done)
        return True

    def export_prose(self, _checked: bool = False) -> bool:
        return self._input_ready() and self._export(
            strings.MANUSCRIPT_EXPORT_PROSE, "wuwaterm-prose.txt", strings.MANUSCRIPT_PROSE_FILTER,
            content=lambda _: build_prose_export(self._payload),
            overwrite=strings.MANUSCRIPT_EXPORT_PROSE_OVER_MANUSCRIPT,
            failed=strings.MANUSCRIPT_EXPORT_PROSE_FAILED, done=strings.MANUSCRIPT_EXPORT_PROSE_DONE)

    def report_markdown(self) -> str:
        return render_report_markdown(self._controller)

    def export_report(self, _checked: bool = False) -> bool:
        return self._input_ready() and self._export(
            strings.MANUSCRIPT_EXPORT_REPORT, "wuwaterm-report.md", strings.MANUSCRIPT_REPORT_FILTER,
            content=lambda _: self.report_markdown().encode("utf-8"),
            overwrite=strings.MANUSCRIPT_EXPORT_OVER_MANUSCRIPT,
            failed=strings.MANUSCRIPT_EXPORT_FAILED, done=strings.MANUSCRIPT_EXPORT_DONE)

    def _restore_structure(self, stored: dict) -> tuple[sf.StructuredEnvelope | None, str]:
        """Only keep a reproducible skeleton alongside the two editable texts."""
        parsed, _reason = restore_structured_envelope(stored)
        if parsed is None or not (self.source_edit.can_display(parsed.source)
                                  and self.target_edit.can_display(parsed.target)):
            # The raw text is user data, but a skeleton that does not reproduce
            # cannot be trusted, so it leaves the draft instead of riding along
            # in every later save (the Web does the same). The original file on
            # disk still holds it, and the bilingual source and target stay
            # untouched.
            return None, strings.MANUSCRIPT_SKELETON_REJECTED
        return parsed.envelope, strings.MANUSCRIPT_SKELETON_RESTORED

    def _files_dropped(self, paths: list[str], side: str) -> None:
        self._after_layout(lambda: self.import_files(paths, side))

    def dragEnterEvent(self, event) -> None:
        if LosslessEditor.local_files(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        if LosslessEditor.local_files(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:
        files = LosslessEditor.local_files(event.mimeData())
        if not files:
            super().dropEvent(event)
            return
        event.acceptProposedAction()
        self._files_dropped(files, "source")

    def import_files(self, paths: list[str], side: str = "source") -> bool:
        """What dropped files mean: a WuwaTerm document opens, text replaces one
        side, and a structured source (SRT/CSV/TSV/key-value JSON) replaces the
        whole document while keeping its skeleton for the export."""
        if not self._input_ready():
            return False
        if len(paths) != 1:
            self.status_label.setText(strings.IMPORT_ONE_FILE_ONLY)
            return False
        path = Path(paths[0])
        suffix = path.suffix.lower()
        if suffix == ".wuwaterm":
            return self.open_path(path)
        if suffix == ".json":
            kind, parsed, error = read_json_import(path)
            if error is not None:
                self.status_label.setText(error)
                return False
            if kind == "structured" and parsed is not None:
                return self._import_structured(parsed)
            # A manuscript opens as itself; a report, glossary or memory file
            # is refused there with its own message.
            return bool(self.open_path(path))
        if suffix in _STRUCTURED_SUFFIXES:
            parsed, error = read_structured_import(path)
            if parsed is None:
                self.status_label.setText(error or strings.IMPORT_UNSUPPORTED_TYPE)
                return False
            return self._import_structured(parsed)
        if suffix in _TEXT_SUFFIXES:
            text = self._read_import_text(path)
            return text is not None and self._replace_side(side, text)
        self.status_label.setText(strings.IMPORT_UNSUPPORTED_TYPE)
        return False

    def _import_structured(self, parsed: sf.ParsedStructured) -> bool:
        """Hold an imported structured file: its text as paragraphs, its skeleton for export."""
        # Checked here first so the owner is never asked to save a draft that
        # would then be refused; the replacement entry checks again because a
        # column switch reaches it without passing through this method.
        if not self._structured_texts_displayable(parsed):
            return False
        if not self.confirm_discard():
            return False
        return self._replace_with_structured(parsed, strings.IMPORT_STRUCTURED_DONE.format(
            kind=_structured_kind_label(parsed.envelope.kind),
            segments=parsed.envelope.segment_count,
        ))

    def _structured_texts_displayable(self, parsed: sf.ParsedStructured) -> bool:
        """Whether both editors hold the import's texts unchanged.

        Qt normalises a few characters and ``set_raw_text`` refuses a text it
        would change, which would happen after the old draft, its skeleton and
        its undo history were gone. Every path that replaces the draft with an
        import asks this first.
        """
        if not self.source_edit.can_display(parsed.source) or not self.target_edit.can_display(parsed.target):
            self.status_label.setText(strings.MANUSCRIPT_UNSUPPORTED_TEXT)
            return False
        return True

    def _replace_with_structured(self, parsed: sf.ParsedStructured, notice: str) -> bool:
        """The one way an imported structured file replaces the open draft."""
        if not self._structured_texts_displayable(parsed):
            return False
        value = empty_workfile()
        value.update(
            source=parsed.source,
            target=parsed.target,
            direction=self._controller.edits.meta("direction"),
            alignments=parsed.alignments,
            format_envelope=format_envelope_payload(parsed.envelope),
        )
        cells = None
        if parsed.cell_pairs:
            cells = Document.seed(parsed.source, parsed.target, parsed.cell_pairs,
                                  format_envelope=value["format_envelope"])
        self._replace_document(value, None, cells, imported=parsed.envelope)
        self.status_label.setText(notice)
        return True

    def export_structured(self, _checked: bool = False) -> bool:
        if not self._input_ready():
            return False
        envelope = self._structured
        if envelope is None:
            self.status_label.setText(strings.MANUSCRIPT_EXPORT_STRUCTURED_NONE)
            return False
        try:
            content, suggested = build_structured_export(self._controller.edits.ownership, envelope)
        except sf.StructuredFormatError as exc:
            self.status_label.setText(strings.MANUSCRIPT_EXPORT_STRUCTURED_FAILED.format(
                reason=structured_error_text(exc.code)))
            return False
        return self._export(
            strings.MANUSCRIPT_EXPORT_STRUCTURED, suggested,
            strings.MANUSCRIPT_STRUCTURED_FILTERS.get(envelope.kind, strings.MANUSCRIPT_PROSE_FILTER),
            content=lambda _: content, overwrite=strings.MANUSCRIPT_EXPORT_STRUCTURED_OVER_MANUSCRIPT,
            failed=strings.MANUSCRIPT_EXPORT_STRUCTURED_FAILED,
            done=strings.MANUSCRIPT_EXPORT_STRUCTURED_DONE.format(kind=_structured_kind_label(envelope.kind)))

    def export_proofsheet(self, _checked: bool = False) -> bool:
        if not self._input_ready():
            return False
        envelope = self._structured
        if envelope is None:
            self.status_label.setText(strings.MANUSCRIPT_PROOFSHEET_NONE)
            return False
        qa = {"preset": self._effective_subtitle_qa_preset()} if envelope.kind == "srt" else None
        notes = self._proofsheet_segment_notes(envelope)

        def build(destination):
            return build_proofsheet_export(self._controller.edits.ownership, envelope, destination=destination,
                                           segment_notes=notes, header_locale="zh", qa_config=qa)

        try:
            csv, suggested = build("proofsheet.csv")
        except sf.StructuredFormatError as exc:
            self.status_label.setText(strings.MANUSCRIPT_PROOFSHEET_FAILED.format(
                reason=structured_error_text(exc.code)))
            return False
        return self._export(
            strings.MANUSCRIPT_EXPORT_PROOFSHEET, suggested, strings.MANUSCRIPT_PROOFSHEET_FILTER,
            content=lambda path: build(path)[0] if path.suffix.lower() == ".tsv" else csv,
            overwrite=strings.MANUSCRIPT_PROOFSHEET_OVER_MANUSCRIPT, failed=strings.MANUSCRIPT_PROOFSHEET_FAILED,
            done=strings.MANUSCRIPT_PROOFSHEET_DONE.format(kind=_structured_kind_label(envelope.kind)))

    def choose_structured_columns(self, _checked: bool = False) -> bool:
        """Re-read the imported table under another source/target column pair."""
        if not self._input_ready():
            return False
        envelope = self._structured
        if envelope is None or not envelope.is_table:
            self.status_label.setText(strings.STRUCTURED_COLUMNS_NOT_TABLE)
            return False
        dialog = _view_module().StructuredColumnsDialog(
            envelope.headers,
            envelope.source_col_index if envelope.source_col_index is not None else 0,
            envelope.target_col_index if envelope.target_col_index is not None else -1,
            self,
        )
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return False
            source_col, target_col = dialog.selection()
        finally:
            dialog.deleteLater()
        if (source_col, target_col) == (envelope.source_col_index, envelope.target_col_index):
            self.status_label.setText(strings.STRUCTURED_COLUMNS_UNCHANGED)
            return False
        try:
            parsed = sf.reconfigure_csv_columns(envelope, source_col, target_col)
        except sf.StructuredFormatError as exc:
            self.status_label.setText(
                strings.STRUCTURED_COLUMNS_FAILED.format(reason=structured_error_text(exc.code))
            )
            return False
        # Refused before the question and before anything is cleared: asking to
        # discard a draft for a switch that would fail would be a trap.
        if not self._structured_texts_displayable(parsed):
            return False
        if self._structured_switch_loses_work(envelope) and not self._confirm_structured_switch():
            return False
        return self._replace_with_structured(parsed, strings.STRUCTURED_COLUMNS_DONE.format(
            count=parsed.envelope.segment_count))

    def _structured_switch_loses_work(self, envelope: sf.StructuredEnvelope) -> bool:
        """Whether this draft holds work a column switch would replace.

        The same test the Web applies: any text or review state that differs from
        what the import put there. Untouched imports switch without a question.
        """
        edits = self._controller.edits
        records = edits.meta("segments") or ()
        return bool(
            edits.ownership.revision is not envelope.import_revision
            or edits.meta("choices")
            or edits.meta("history")
            or self._decisions()
            or edits.meta("entity_profiles")
            or any(record.get("result") is not None for record in records)
        )

    def _confirm_structured_switch(self) -> bool:
        return self._confirm_dialog(
            strings.STRUCTURED_COLUMNS_CONFIRM_TITLE,
            strings.STRUCTURED_COLUMNS_CONFIRM,
            strings.STRUCTURED_COLUMNS_CONFIRM_YES,
        )

    def _read_import_text(self, path: Path) -> str | None:
        text, error = read_import_text(path)
        if error is not None:
            self.status_label.setText(error)
        return text

    def _replace_side(self, side: str, text: str) -> bool:
        """One undoable import. Text alone cannot transfer links from the old side."""
        editor = self.target_edit if side == "target" else self.source_edit
        if not editor.can_display(text):
            self.status_label.setText(strings.MANUSCRIPT_UNSUPPORTED_TEXT)
            return False
        if self._controller.edits.ownership.text_len(side) == len(text) and self._payload[side] == text:
            self.status_label.setText(strings.IMPORT_UNCHANGED)
            return False
        self._finish(self._controller.edits.replace_side(side, text), editors=True)
        self.status_label.setText(strings.IMPORT_REPLACED[side])
        return True

    @staticmethod
    def _clipboard_files() -> list[str]:
        """Local files on the clipboard, also when only spelled as file URLs.

        Copying a file in Explorer puts its URL on the clipboard, and the
        plain-text form of that is the full path. A path is never manuscript
        text: it would be saved, exported and sent with the next review.
        """
        mime = QApplication.clipboard().mimeData()
        files = LosslessEditor.local_files(mime)
        if files or mime is None or not mime.hasText():
            return files
        lines = [line.strip() for line in mime.text().splitlines() if line.strip()]
        if lines and all(line.lower().startswith("file:") for line in lines):
            return [QUrl(line).toLocalFile() or line for line in lines]
        return []

    def paste_as(self, side: str) -> bool:
        if not self._input_ready():
            return False
        files = self._clipboard_files()
        if files:
            return self.import_files(files, side)
        text = QApplication.clipboard().text()
        if not text:
            self.status_label.setText(strings.CLIPBOARD_EMPTY)
            return False
        return self._replace_side(side, text)

    def copy_target(self) -> bool:
        text = self.target_edit.raw_text()
        if not text:
            self.status_label.setText(strings.COPY_TARGET_EMPTY)
            return False
        QApplication.clipboard().setText(text)
        self.status_label.setText(strings.COPY_TARGET_DONE)
        return True

    def new_from_clipboard(self) -> bool:
        if not self._input_ready():
            return False
        files = self._clipboard_files()
        if files:
            if len(files) != 1 or Path(files[0]).suffix.lower() not in _TEXT_SUFFIXES:
                return self.import_files(files, "source")
            text = self._read_import_text(Path(files[0]))
            if text is None:
                return False
        else:
            text = QApplication.clipboard().text()
        return self.new_from_text(text)

    def new_from_text(self, text: str) -> bool:
        if not text:
            self.status_label.setText(strings.CLIPBOARD_EMPTY)
            return False
        # Checked before the old draft is given up, not after.
        if not self.source_edit.can_display(text):
            self.status_label.setText(strings.MANUSCRIPT_UNSUPPORTED_TEXT)
            return False
        if not self.new_document():
            return False
        return self._replace_side("source", text)

    def work_position(self) -> dict:
        """Where the owner was, as plain data for the recent list.

        Pure reads of widget state; called on save, leave and close, never
        while typing.
        """
        editor = self.source_edit if self._last_side == "source" else self.target_edit
        issue = self._current_issue()
        width = None
        if not self.inspector.isHidden():
            value = self.work_splitter.sizes()[1]
            if MIN_PANEL_WIDTH <= value <= MAX_PANEL_WIDTH:
                width = value
        return {
            "cursor": {"side": editor.side, "offset": editor.raw_cursor_offset()},
            "scroll": {"source": self.source_edit.verticalScrollBar().value(),
                       "target": self.target_edit.verticalScrollBar().value()},
            "selected_issue_id": self._issue_anchor(issue) if issue is not None else self._pending_issue_id,
            "panel_width": width,
        }

    def restore_work_position(self, entry: dict) -> None:
        """Apply a stored position to the open document; clamps if it changed."""
        cursor = entry.get("cursor")
        if isinstance(cursor, dict) and cursor.get("side") in ("source", "target") \
                and isinstance(cursor.get("offset"), int):
            editor = self.source_edit if cursor["side"] == "source" else self.target_edit
            editor.set_raw_cursor_offset(cursor["offset"])
            self._last_side = cursor["side"]
        width = entry.get("panel_width")
        if isinstance(width, int) and not isinstance(width, bool) and not self.inspector.isHidden():
            self.work_splitter.setSizes([max(1, sum(self.work_splitter.sizes()) - width), width])
        issue_id = entry.get("selected_issue_id")
        self._pending_issue_id = issue_id if isinstance(issue_id, str) else None
        scroll = entry.get("scroll")
        if isinstance(scroll, dict):
            # After layout: before it the scrollbars have no range to clamp to,
            # and setting the caret above scrolls to make it visible.
            self._restore_serial += 1
            serial = self._restore_serial
            self._after_layout(lambda: self._restore_scroll(serial, scroll))

    def _restore_scroll(self, serial: int, scroll: dict) -> None:
        if serial != self._restore_serial:
            return
        with self.scroll_sync.suspended():
            for side, editor in (("source", self.source_edit), ("target", self.target_edit)):
                value = scroll.get(side)
                if isinstance(value, int) and not isinstance(value, bool):
                    editor.verticalScrollBar().setValue(value)

    def _texts_tag(self) -> str:
        doc = self._controller.edits.ownership
        key = (doc.revision, doc.state_rev)
        cached = getattr(self, "_texts_tag_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        digest = hashlib.sha256()
        chunk = 65536
        for i, side in enumerate(("source", "target")):
            if i:
                digest.update(b"\0")
            length = doc.text_len(side)
            for start in range(0, length, chunk):
                digest.update(doc.read_slice(side, start, min(length, start + chunk)).encode("utf-8"))
        tag = digest.hexdigest()[:16]
        self._texts_tag_cache = (key, tag)
        return tag

    @staticmethod
    def _occurrence(issue: sessions.LiveIssue) -> str:
        def bounds(span: dict | None) -> str:
            return "-" if span is None else f'{span["start"]}-{span["end"]}'

        return "|".join((issue.issue["fingerprint"], bounds(issue.source_span), bounds(issue.target_span)))

    def _issue_anchor(self, issue: sessions.LiveIssue) -> str:
        """One occurrence of an issue: the texts it was measured in, its
        fingerprint and both spans in whole-text coordinates.

        The fingerprint alone repeats for identical paragraphs, so restoring
        by it selected the first copy rather than the one the owner was on.
        """
        return f"{self._texts_tag()}|{self._occurrence(issue)}"

    def _select_pending_issue(self) -> None:
        if self._pending_issue_id is None or self._current_issue() is not None or not self.semantic_page.semantic_list.count():
            return
        tag, _, occurrence = self._pending_issue_id.partition("|")
        if tag != self._texts_tag():
            self._pending_issue_id = None
            return
        matches = [row for row, item in enumerate(self.semantic_page.semantic_list.source_model)
                   if self._occurrence(item.row_id) == occurrence]
        if len(matches) == 1:
            self._pending_issue_id = None
            self.semantic_page.semantic_list.setCurrentRow(matches[0])
