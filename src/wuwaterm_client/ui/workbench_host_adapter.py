"""``document_controller.WorkbenchHost``, implemented over one manuscript view.

Split out of ``manuscript_view.py``: the adapter is the whole Qt boundary of a
run — the controller says what happened, this says how the workbench shows it.
Nothing here decides anything about a request, and nothing outside it is called
by the controller, so the runs stay testable without a widget.

``manuscript_view`` re-exports this class, so it stays importable from there.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from .. import knowledge
from .. import strings
from ..api import DictionaryIdentityResult
from ..document_controller import WorkbenchHost
from ..document_edits import AlignmentRemap

if TYPE_CHECKING:  # the view imports this module, so only the annotation needs it
    from .manuscript_view import ManuscriptView


class _WorkbenchHostAdapter(WorkbenchHost):
    def __init__(self, view: "ManuscriptView") -> None:
        self._view = view

    async def wait_for_composition(self) -> None:
        # Replacing the editor document would discard Qt's uncommitted text.
        editors = (self._view.source_edit, self._view.target_edit)
        while any(editor._ime_active for editor in editors):
            changed = asyncio.Event()
            for editor in editors:
                editor.compositionChanged.connect(changed.set)
            try:
                await changed.wait()
            finally:
                for editor in editors:
                    editor.compositionChanged.disconnect(changed.set)

    def refresh_semantic(self) -> None:
        self._view._refresh_semantic()

    def refresh_segments(self) -> None:
        self._view._refresh_segments()

    def refresh_segments_if_shown(self) -> None:
        if self._view._showing_segments():
            self._view._refresh_segments()

    def update_controls(self) -> None:
        self._view._update_controls()

    def render_semantic_progress(self) -> None:
        self._view._render_semantic_progress()

    def show_segment_term_report(self) -> None:
        self._view._show_segment_term_report()
        self._view._refresh_my_terms()

    def show_term_report(self, report: dict) -> None:
        self._view._show_term_report(report)
        self._view._refresh_my_terms()

    def editor_state(self) -> dict:
        return self._view._editor_state()

    def render_review_state(self) -> None:
        self._view._render_review_state()
        if self._view._report is None:
            self._view._render_finding(-1)

    def clear_report(self) -> None:
        self._view._report = None
        self._view._finding_row_ids = []
        self._view._finding_index_by_id = {}
        self._view._group_row_id_by_finding = {}
        self._view.findings.clear()

    def show_translation_preview(self, text: str | None, start: int = 0, end: int = 0, *, prefix="", suffix="") -> None:
        if text is None:
            with self._view.scroll_sync.suspended():
                self._view.preview.write_through()
        self._view.preview.display(text, start, end, prefix=prefix, suffix=suffix)

    def report_status(self, text: str) -> None:
        self._view.status_label.setText(text)

    def report_llm_not_configured(self, message: str | None = None) -> None:
        self._view.show_llm_not_configured_hint(message)

    def current_status(self) -> str:
        return self._view.status_label.text()

    def report_unstorable_report(self, code: str) -> None:
        self._view._conflict_mode = True
        self._view._refresh_conflicts()

    def report_translation_complete(self, mismatched: int, note: str = "") -> None:
        view = self._view
        view.preview.display(None)
        view._mismatch_prompt_active = bool(mismatched)
        view.status_label.setText((strings.MANUSCRIPT_TRANSLATED_MISMATCH.format(count=mismatched) if mismatched
                                   else strings.MANUSCRIPT_TRANSLATED) + note)
        view._update_controls()

    def render_structure(self) -> None:
        self._view._render_structure()

    def trust_review_snapshot(self, snapshot: dict) -> None:
        self._view._session_snapshots.append(snapshot)

    def precedents_selected(self) -> bool:
        return self._view.precedents_check.isChecked()

    def retrieval_mode(self) -> str:
        return self._view.retrieval_bar.retrieval_mode()

    def include_prompt_references(self) -> bool:
        return self._view.retrieval_bar.include_prompt_references()

    def send_user_memory_references(self) -> bool:
        """The explicit, default-off authorization to send local memory content."""
        return bool(self._view.retrieval_bar.send_user_memory_references())

    def termbase_entries(self) -> list:
        """The person's own termbase entries, for user-memory-context-v1.

        An unusable store contributes nothing: its entries list is already
        empty when the file was refused, and a read failure here must not
        stop a translation run.
        """
        store = self._view._termbase_store
        if store is None or not store.usable:
            return []
        return store.entries

    def record_prompt_references(self, record: knowledge.PromptReferenceRecord) -> None:
        self._view._record_prompt_references(record)

    def on_capabilities_updated(self, capabilities: frozenset[str] | None) -> None:
        self._view._on_capabilities_updated(capabilities)

    def selected_segment(self):
        view = self._view
        return view._current_segment() if view._showing_segments() else None

    def apply_target_write(
        self,
        changed: str,
        edit: tuple,
        *,
        remap: AlignmentRemap | None = None,
        clear_protection: bool = False,
    ) -> bool:
        return self.apply_target_edits(changed, [edit], remap=remap, clear_protection=clear_protection)

    def apply_target_edits(
        self,
        changed: str,
        edits: list[tuple],
        *,
        remap: AlignmentRemap | None = None,
        clear_protection: bool = False,
    ) -> bool:
        view = self._view
        if not view.target_edit.can_display(changed):
            view.preview.display(None)
            return False
        value = view._draft_snapshot()
        value["target"] = changed
        if remap is not None:
            value["alignments"] = remap.alignments
        elif value["alignments"] is not None:
            value["alignments"] = []
        # A run-written target becomes those segments' pre-edit baseline;
        # segments the run did not touch keep theirs (a manual edit there
        # is still unconfirmed and must stay comparable).
        written = view._tm_promote_segment_indexes_for_edits(edits)
        view._apply_edit(value, edits=edits, remap=remap, clear_protection=clear_protection)
        view._capture_tm_promote_baselines(written)
        view._save_recovery_snapshot()
        return True

    def tm_provenance(self) -> tuple[str | None, str | None]:
        return self._view._terms_db_revision(), self._view._game_version()

    def record_live_review_dictionary(self, dictionary: Mapping[str, Any] | None) -> None:
        self._view._record_live_review_dictionary(dictionary)

    def begin_dictionary_identity_request(self) -> int:
        return self._view.begin_dictionary_identity_request()

    def apply_dictionary_identity(
        self, identity: "DictionaryIdentityResult | None", *, seq: int | None = None
    ) -> bool:
        return self._view.apply_dictionary_identity(identity, seq=seq)

    def set_service_dictionary(self, identity: "DictionaryIdentityResult | None") -> None:
        self._view.set_service_dictionary(identity)

    def clear_live_provenance(self, *, seq: int | None = None) -> bool:
        return self._view.clear_live_provenance(seq=seq)
