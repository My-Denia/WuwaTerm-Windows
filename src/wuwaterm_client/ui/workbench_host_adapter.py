"""``document_controller.WorkbenchHost``, implemented over one manuscript view.

Split out of ``manuscript_view.py``: the adapter is the whole Qt boundary of a
run — the controller says what happened, this says how the workbench shows it.
Nothing here decides anything about a request, and nothing outside it is called
by the controller, so the runs stay testable without a widget.

``manuscript_view`` re-exports this class, so it stays importable from there.
"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from .. import knowledge, strings
from ..document.ownership import Document
from ..document_controller import WorkbenchHost
from ..errors import ClientError
from .prompt_references_panel import TRANSLATION_KIND_LABELS

if TYPE_CHECKING:  # the view imports this module, so only the annotation needs it
    from .manuscript_view import ManuscriptView


class _WorkbenchHostAdapter(WorkbenchHost):
    def __init__(self, view: ManuscriptView) -> None:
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

    def refresh_semantic(self, *, update_controls: bool = False) -> None:
        view = self._view
        if view.inspector.isHidden() and view._semantic_running() and view._session.results:
            view._open_inspector(view.inspector_scroll)
        # _update_controls also renders progress, including when the inspector is hidden.
        view._refresh_semantic(refresh_progress=not update_controls)
        if update_controls:
            view._update_controls()

    def refresh_segments_if_shown(self, changed_index: int | None = None) -> None:
        view = self._view
        if not view._showing_segments():
            view.segments_page.invalidate_rows(changed_index)
            return
        if changed_index is None:
            view.segments_page.invalidate_rows()
        view._refresh_segments(changed_index)

    def update_controls(self) -> None:
        self._view._update_controls()

    def render_semantic_progress(self) -> None:
        self._view._render_semantic_progress()

    def show_segment_term_report(self) -> None:
        view = self._view
        if view._show_segment_term_report():
            if view.inspector.isHidden():
                view._open_inspector(view.inspector_scroll)
            view._update_controls()
        view._refresh_my_terms()

    def show_term_report(self, report: dict) -> None:
        view = self._view
        if view.inspector.isHidden():
            view._open_inspector(view.inspector_scroll)
        view._show_term_report(report)
        view._refresh_my_terms()

    def editor_state(self) -> dict:
        return self._view._editor_state()

    def render_review_state(self) -> None:
        self._view._render_review_state()
        if self._view._report is None:
            self._view._render_finding(-1)

    def clear_report(self) -> None:
        self._view._clear_term_rows()

    def show_translation_preview(self, text: str | None, start: int = 0, end: int = 0, *, prefix="", suffix="") -> None:
        if text is None:
            with self._view.scroll_sync.suspended():
                self._view.preview.write_through()
        self._view.preview.display(text, start, end, prefix=prefix, suffix=suffix)

    def report_status(self, text: str) -> None:
        self._view.status_label.setText(text)

    def report_translation_error(self, exc: ClientError) -> None:
        self._view.show_translation_error(exc)

    def report_translation_receipt(self, kind: str, miss: bool, request_id: str | None) -> None:
        label = TRANSLATION_KIND_LABELS.get(kind, kind)
        if miss:
            label = strings.MODEL_MISS_BADGE if kind == "llm" else strings.DICTIONARY_MISS_BADGE
        button = self._view.copy_request_button
        self._view.kind_badge.set_kind(kind, label)
        self._view.kind_badge.show()
        button.setProperty("requestId", request_id)
        button.setToolTip(strings.REQUEST_ID_LABEL.format(request_id=request_id))
        button.setVisible(bool(request_id))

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
        view.status_label.setText((strings.MANUSCRIPT_TRANSLATED_MISMATCH.format(count=mismatched) if mismatched
                                   else strings.MANUSCRIPT_TRANSLATED) + note)
        view._update_controls()

    def render_structure(self) -> None:
        view = self._view
        if view.inspector.isHidden() and view._controller.reviews.structure.results:
            view._open_inspector(view.inspector_scroll, view.layers_card)
        view._render_structure()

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

    def confirm_retranslate_protected(self, count: int) -> bool:
        return self._view._confirm_retranslate_protected(count)

    def can_display_target(self, text: str) -> bool:
        return self._view.target_edit.can_display(text)

    def apply_target_edits(
        self,
        document: Document,
        edits: list[tuple[Any, ...]],
    ) -> bool:
        view = self._view
        own = view._controller.edits.ownership
        same_source = document.session is own.session or document.source == view._payload["source"]
        if not same_source or not view.target_edit.can_display(document.target):
            view.preview.display(None)
            return False
        view._apply_edit({"target": document.target}, edits=edits, landing=document)
        view._save_recovery_snapshot()
        return True
