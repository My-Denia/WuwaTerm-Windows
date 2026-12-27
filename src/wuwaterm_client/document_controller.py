"""Execution controller of the manuscript workbench: operations spanning multiple services.

Composes five pure-Python boundaries (no desktop toolkit and no HTTP client):

* ``document.alignment_state.AlignmentState`` — immutable ``PairingSnapshot`` and alignment queries
* ``document.edit_store.DocumentEditStore`` — payload, revision, edit transactions, history, choices
* ``services.provenance_service.DictionaryProvenanceService`` — single live dictionary provenance source
* ``services.review_coordinator.ReviewCoordinator`` — term review, structure check, semantic review
* ``services.translation_runner.TranslationRunner`` — translation, retranslation, continuation, TM prefill

Call each service directly for operations it owns. Only coordination
between services belongs here.
"""
from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from . import consistency_lqa as clqa
from . import semantic
from . import semantic_session as sessions
from . import structured_formats as sf
from . import targeted_review as tr
from . import translation_memory as tm
from .document.alignment_state import AlignmentState
from .document.ownership import Document
from .document.edit_store import DocumentEditStore
from .document_edits import AlignmentRemap, CommandOutcome, EditOutcome, HistoryOutcome
from .errors import ERROR_CORE_START_FAILED, message_for
from .manuscript import ReviewReport
from .services.provenance_service import DictionaryIdentity, DictionaryProvenanceService
from .services.review_coordinator import ReviewCoordinator
from .services.translation_runner import TranslationRunner


@runtime_checkable
class WorkbenchApiClient(Protocol):
    """The narrow client call surface this workbench makes, and nothing else."""

    async def get_capabilities(self) -> frozenset[str]: ...
    async def get_dictionary(self) -> "DictionaryIdentity | None": ...
    async def review_pair(
        self,
        source: str,
        target: str,
        direction: str,
        *,
        alignments: list[dict[str, Any]] | None = None,
        resolutions: list[dict[str, Any]] | None = None,
        resolution_context: dict[str, str] | None = None,
        features: Sequence[str] = (),
    ) -> ReviewReport: ...
    async def semantic_review(
        self,
        source: str,
        target: str,
        direction: str,
        *,
        before: dict[str, str] | None = None,
        precedents: Sequence[Mapping[str, Any]] = (),
    ) -> semantic.SemanticReviewReport: ...
    async def review_targets(
        self,
        direction: str,
        segments: Sequence[tr.TargetedReviewSegment | Mapping[str, Any]],
        *,
        capabilities: Collection[str] | None = None,
    ) -> tr.TargetedReviewResult | None: ...
    async def review_repair_preview(
        self,
        source: str,
        target: str,
        direction: str,
        edit: tr.TargetedRepairEdit | Mapping[str, Any],
        *,
        segment_id: str | None = None,
        capabilities: Collection[str] | None = None,
    ) -> tr.TargetedRepairPreviewResult | None: ...
    async def translate_document(self, prepare, receive, *, capabilities_changed=None) -> None: ...


@runtime_checkable
class WorkbenchHost(Protocol):
    """What the Qt half provides for a run: rendering and the editor write."""

    def refresh_semantic(self) -> None: ...
    def refresh_segments(self) -> None: ...
    def refresh_segments_if_shown(self) -> None: ...
    def update_controls(self) -> None: ...
    def render_semantic_progress(self) -> None: ...
    def show_segment_term_report(self) -> None: ...
    def show_term_report(self, report: ReviewReport) -> None: ...
    def editor_state(self) -> dict[str, Any]: ...
    def render_review_state(self) -> None: ...
    def clear_report(self) -> None: ...
    def report_status(self, text: str) -> None: ...
    def report_unstorable_report(self, code: str) -> None: ...
    def report_translation_complete(self, mismatched: int, note: str = "") -> None: ...
    def trust_review_snapshot(self, snapshot: dict[str, Any]) -> None: ...
    def precedents_selected(self) -> bool: ...
    def selected_segment(self) -> Any: ...
    def render_structure(self) -> None: ...
    def apply_target_edits(
        self,
        document: Document,
        edits: list[tuple[Any, ...]],
        *,
        remap: AlignmentRemap,
        join: int | None = None,
    ) -> bool: ...


class DocumentRunController:
    """Coordinate cross-service edits, recovery and cancellation."""

    def __init__(
        self,
        api_client: WorkbenchApiClient,
        host: WorkbenchHost,
        clock: Callable[[], float] | None = None,
        translation_memory: tm.TranslationMemory | None = None,
    ) -> None:
        self.api_client = api_client
        self.host = host
        self.alignment = AlignmentState()
        self.provenance = DictionaryProvenanceService()
        self._session = sessions.Session()
        self.edits = DocumentEditStore(
            self.alignment,
            self._session,
            editor_state_provider=lambda: self.host.editor_state(),
            on_direction_changed=self._clear_semantic_if_active,
            clock=clock,
        )
        self.reviews = ReviewCoordinator(
            get_api_client=lambda: self.api_client,
            host=host,
            edits=self.edits,
            alignment=self.alignment,
            session=self._session,
            record_live_review_dictionary=self.record_live_review_dictionary,
        )
        self.translator = TranslationRunner(
            get_api_client=lambda: self.api_client,
            host=host,
            edits=self.edits,
            alignment=self.alignment,
            translation_memory=translation_memory,
            tm_provenance=self._tm_provenance,
            refresh_identity=self.refresh_live_dictionary_identity,
            set_capabilities=self._set_capabilities,
            structure_known_unavailable=self.reviews.structure_known_unavailable,
            start_structure_check=self.reviews.start_structure_check,
            note_structure_progress=self.reviews.note_structure_progress,
        )

    def _clear_semantic_if_active(self) -> bool:
        if (
            self._session.results
            or self.reviews.semantic_running()
            or self.reviews.targeted_checked_keys
            or self.reviews.target_selection
            or self.reviews.repair_previews
            or self.reviews.repair_preview_errors
            or self.reviews.repair_preview_running()
        ):
            self.reviews.clear_semantic()
            return True
        return False

    def _set_capabilities(self, capabilities: frozenset[str] | None) -> None:
        self.reviews.capabilities = capabilities
        notifier = getattr(self.host, "on_capabilities_updated", None)
        if callable(notifier):
            notifier(capabilities)

    @property
    def live_dictionary_identity(self) -> DictionaryIdentity | None:
        return self.provenance.service_dictionary

    @live_dictionary_identity.setter
    def live_dictionary_identity(self, value: DictionaryIdentity | None) -> None:
        self.provenance.service_dictionary = value

    @property
    def session(self) -> sessions.Session:
        return self._session

    # -- alignment & document queries ---------------------------------------

    def pairs_key_now(self) -> tuple[str, str, str]:
        return self.alignment.key_for(self.edits.payload)

    def current_pairs(self) -> list[Any]:
        return self.alignment.current_pairs(self.edits.payload)

    def cached_pairs(self) -> list[Any] | None:
        return self.alignment.cached_pairs(self.edits.payload)

    def segment_key(self, pair: Any) -> tuple[Any, ...]:
        return self.alignment.segment_key(pair, self.edits.payload)

    def long_now(self) -> bool:
        return self.alignment.long_now(self.edits.payload)

    def records(self) -> list[dict[str, Any]] | None:
        return self.edits.records(self.reviews.term_basis)

    def alignments_for(self, source_core: tuple[int, int], target_core: tuple[int, int]) -> list[dict[str, Any]] | None:
        return self.alignment.alignments_for(self.edits.payload, source_core, target_core)

    def context_for(self, pair: Any) -> dict[str, str] | None:
        return self.alignment.context_for(self.edits.payload, pair)

    # -- provenance delegation (single DictionaryProvenanceService) ---------

    def record_live_review_dictionary(self, dictionary: Mapping[str, Any] | None) -> None:
        recorder = getattr(self.host, "record_live_review_dictionary", None)
        if callable(recorder):
            recorder(dictionary)
            return
        self.provenance.record_live_review_dictionary(dictionary)

    def record_live_dictionary_identity(self, identity: DictionaryIdentity | None) -> None:
        self.provenance.service_dictionary = identity
        setter = getattr(self.host, "set_service_dictionary", None)
        if callable(setter):
            setter(identity)

    def _apply_dictionary_identity(self, identity: DictionaryIdentity | None, *, seq: int | None = None) -> bool:
        applier = getattr(self.host, "apply_dictionary_identity", None)
        if callable(applier):
            if applier(identity, seq=seq) is False:
                return False
            self.provenance.service_dictionary = identity
            return True
        return self.provenance.apply_identity(identity, seq=seq)

    def _begin_identity_request(self) -> int | None:
        beginner = getattr(self.host, "begin_dictionary_identity_request", None)
        if callable(beginner):
            return beginner()
        return self.provenance.begin_identity_request()

    def clear_live_provenance(self, *, seq: int | None = None) -> bool:
        clearer = getattr(self.host, "clear_live_provenance", None)
        if callable(clearer):
            applied = clearer() if seq is None else clearer(seq=seq)
            if applied is False:
                return False
            self.provenance.live_review_dictionary = None
            self.provenance.service_dictionary = None
            return True
        return self.provenance.clear_live_provenance(seq=seq)

    async def refresh_live_dictionary_identity(self) -> DictionaryIdentity | None:
        identity = await self.provenance.refresh_live_dictionary_identity(
            self.api_client,
            is_configured=self.translator.client_configured(),
            on_capabilities=self._set_capabilities,
            begin_request=self._begin_identity_request,
            apply_identity=self._apply_dictionary_identity,
            clear_provenance=self.clear_live_provenance,
        )
        if getattr(self.api_client, "core_down", False):
            # This probe was the press's one launch; the press ends here.
            self.translator.stop_translation()
            self.host.report_status(message_for(ERROR_CORE_START_FAILED))
            self.host.update_controls()
        return identity

    def invalidate_provenance_for_credential_change(self) -> None:
        self.provenance.reset_for_credential_change()
        if self.translator.translating():
            self.translator.stop_translation()
            getattr(self.host, "show_translation_preview", lambda _: None)(None)
            self.host.update_controls()
        self.reviews.cancel_pending()
        self.reviews.cancel_repair_preview()
        self.reviews.stop_semantic("paused" if self.reviews.semantic_running() else None)

    def _tm_provenance(self) -> tuple[str | None, str | None]:
        getter = getattr(self.host, "tm_provenance", None)
        if callable(getter):
            return getter()
        return self.provenance.tm_provenance()

    # -- edit store delegation ----------------------------------------------

    def confirm_protection(
        self,
        rows: Sequence[tuple[int, int, str]],
        direction: str,
        *,
        view_state: dict[str, Any] | None = None,
    ) -> bool:
        return self.edits.confirm(rows, direction, view_state=view_state)

    def _commit_consistency_plan(
        self,
        plan: clqa.ConsistencyPropagationPlan,
        *,
        can_display: Callable[[str], bool] | None = None,
        structured_envelope: sf.StructuredEnvelope | None = None,
        view_state: dict[str, Any] | None = None,
    ) -> tuple[clqa.ConsistencyPropagationResult, EditOutcome]:
        """Single commit path for all consistency patch applications (one undoable transaction)."""
        payload = self.edits.payload
        actionable_skipped = tuple(
            s for s in plan.skipped_segments if s.reason not in ("already_matches", "not_applicable")
        )
        reported_skipped = actionable_skipped if (plan.patches or actionable_skipped) else plan.skipped_segments
        if not plan.patches:
            return (
                clqa.ConsistencyPropagationResult(
                    applied=0,
                    skipped=len(reported_skipped),
                    applied_segments=(),
                    skipped_segments=reported_skipped,
                    truncated=plan.truncated,
                ),
                EditOutcome(),
            )
        applied = clqa.apply_consistency_patches_to_draft(
            payload["source"],
            payload["target"],
            payload.get("alignments"),
            plan.patches,
        )
        if applied.applied_count == 0:
            return (
                clqa.ConsistencyPropagationResult(
                    applied=0,
                    skipped=len(reported_skipped),
                    applied_segments=(),
                    skipped_segments=reported_skipped,
                    truncated=plan.truncated,
                ),
                EditOutcome(),
            )
        if (
            (can_display is not None and not can_display(applied.target))
            or (
                structured_envelope is not None
                and not sf.validate_structured_target_slots(
                    structured_envelope,
                    applied.target,
                    source_text=payload["source"],
                    alignments=applied.remap.alignments,
                )
            )
        ):
            return (
                clqa.ConsistencyPropagationResult(
                    applied=0,
                    skipped=len(reported_skipped),
                    applied_segments=(),
                    skipped_segments=reported_skipped,
                    rejected=True,
                    truncated=plan.truncated,
                ),
                EditOutcome(),
            )
        value = self.edits.draft_snapshot()
        value["target"] = applied.target
        value["alignments"] = applied.remap.alignments
        outcome = self.edits.apply_edit(
            value,
            view_state=view_state,
            edits=applied.edits,
            remap=applied.remap,
            preserve_origin=True,
        )
        return (
            clqa.ConsistencyPropagationResult(
                applied=applied.applied_count,
                skipped=len(actionable_skipped),
                applied_segments=applied.applied_segments,
                skipped_segments=actionable_skipped,
                truncated=plan.truncated,
                edits=tuple(applied.edits),
                post_target_spans=applied.post_target_spans,
            ),
            outcome,
        )

    def preview_consistency_fix(
        self,
        request: clqa.ConsistencyPropagationRequest,
        *,
        source_label: str = "",
        target_label: str = "",
        personal_terms: Sequence[clqa.PersonalTermRule | Mapping[str, Any]] | None = None,
        official_terms: clqa.OfficialTermIndex | Sequence[clqa.KnownOfficialTerm | Mapping[str, Any]] | None = None,
        protected_segments: Collection[int] = (),
        document_token: int | None = None,
        collision_state: str = "checked",
    ) -> clqa.ConsistencyPropagationPreview | None:
        """Build an immutable preview bound to the exact live draft snapshot."""
        payload = self.edits.payload
        direction = payload.get("direction")
        if direction not in ("en", "zh"):
            return None
        return clqa.build_consistency_preview(
            payload["source"],
            payload["target"],
            direction,
            request,
            source_label=source_label,
            target_label=target_label,
            alignments=payload.get("alignments"),
            personal_terms=personal_terms,
            official_terms=official_terms,
            protected_segments=protected_segments,
            document_revision=self.edits.document_revision,
            document_token=document_token,
            collision_state=collision_state,  # type: ignore[arg-type]
        )

    def apply_consistency_preview(
        self,
        preview: clqa.ConsistencyPropagationPreview,
        selected_segment_indices: Collection[int],
        *,
        personal_terms: Sequence[clqa.PersonalTermRule | Mapping[str, Any]] | None = None,
        official_terms: clqa.OfficialTermIndex | Sequence[clqa.KnownOfficialTerm | Mapping[str, Any]] | None = None,
        protected_segments: Collection[int] = (),
        document_token: int | None = None,
        can_display: Callable[[str], bool] | None = None,
        structured_envelope: sf.StructuredEnvelope | None = None,
        view_state: dict[str, Any] | None = None,
    ) -> tuple[clqa.ConsistencyPropagationResult, EditOutcome]:
        """Re-verify every preview invariant and commit checked patches in one atomic edit."""
        stale_res = (
            clqa.ConsistencyPropagationResult(0, 1, (), (clqa.ConsistencySkippedSegment(0, "stale_selection"),)),
            EditOutcome(),
        )
        payload = self.edits.payload
        direction = payload.get("direction")
        if direction not in ("en", "zh"):
            return clqa.ConsistencyPropagationResult(0, 0, (), ()), EditOutcome()
        if preview.stale or preview.truncated or preview.collision_state != "checked":
            return (
                clqa.ConsistencyPropagationResult(
                    0,
                    len(preview.skipped_segments) or 1,
                    (),
                    preview.skipped_segments or (clqa.ConsistencySkippedSegment(0, "stale_selection"),),
                    truncated=preview.truncated,
                ),
                EditOutcome(),
            )
        if preview.official_collision is not None or (
            clqa.find_official_term_collision(preview.request.source, direction, official_terms) is not None
        ):
            blocked = (clqa.ConsistencySkippedSegment(0, "official_collision"),)
            return clqa.ConsistencyPropagationResult(0, 1, (), blocked), EditOutcome()
        expected_snap = preview.snapshot
        current_snap = clqa.make_draft_snapshot(
            payload["source"],
            payload["target"],
            direction,
            payload.get("alignments"),
            document_revision=self.edits.document_revision if expected_snap.document_revision is not None else None,
            document_token=document_token if expected_snap.document_token is not None else None,
            protected_segments=protected_segments if expected_snap.protected_segments is not None else None,
        )
        if current_snap != expected_snap:
            return stale_res

        preview_by_seg = {item.patch.segment_index: item.patch for item in preview.items}
        selected_sorted = tuple(sorted({int(i) for i in selected_segment_indices if not isinstance(i, bool)}))
        if not selected_sorted:
            return clqa.ConsistencyPropagationResult(0, 0, (), ()), EditOutcome()
        # Never expand scope beyond what was explicitly shown in the preview.
        if any(idx not in preview_by_seg for idx in selected_sorted):
            return stale_res

        scoped_request = clqa.ConsistencyPropagationRequest(
            kind=preview.request.kind,
            source=preview.request.source,
            chosen_target=preview.request.chosen_target,
            entry_id=preview.request.entry_id,
            raw_target=preview.request.raw_target,
            expected_target=preview.request.expected_target,
            entry_kind=preview.request.entry_kind,
            segment_indices=selected_sorted,
            expected_snapshot=expected_snap,
        )
        live_plan = clqa.plan_consistency_propagation(
            payload["source"],
            payload["target"],
            direction,
            scoped_request,
            alignments=payload.get("alignments"),
            personal_terms=personal_terms,
            official_terms=official_terms,
            protected_segments=protected_segments,
            document_revision=self.edits.document_revision,
            document_token=document_token,
        )
        if live_plan.truncated:
            return (
                clqa.ConsistencyPropagationResult(
                    0, len(live_plan.skipped_segments), (), live_plan.skipped_segments, truncated=True
                ),
                EditOutcome(),
            )
        live_by_seg = {patch.segment_index: patch for patch in live_plan.patches}
        if len(live_by_seg) != len(selected_sorted):
            return stale_res
        for idx in selected_sorted:
            expected_patch = preview_by_seg[idx]
            live_patch = live_by_seg.get(idx)
            if live_patch != expected_patch:
                return stale_res
        return self._commit_consistency_plan(
            live_plan,
            can_display=can_display,
            structured_envelope=structured_envelope,
            view_state=view_state,
        )

    def undo(self, *, view_state: dict[str, Any] | None = None) -> HistoryOutcome | None:
        if self.edits.can_undo():
            self.translator.stop_for_history(undo=True)
        outcome = self.edits.step_history(undo=True, view_state=view_state)
        if outcome is not None:
            self.translator.sync_edits(history=True)
        return outcome

    def redo(self, *, view_state: dict[str, Any] | None = None) -> HistoryOutcome | None:
        if self.edits.can_redo():
            self.translator.stop_for_history(undo=False)
        outcome = self.edits.step_history(undo=False, view_state=view_state)
        if outcome is not None:
            self.translator.sync_edits(history=True)
        return outcome

    def reconfirmable(self, index: int, choice: dict[str, Any]) -> bool:
        return self.edits.reconfirmable(index, choice, self.reviews.term_basis)

    def confirm_choice(self, index: int, choice: dict[str, Any]) -> CommandOutcome:
        return self.edits.confirm_choice(index, choice, self.reviews.term_basis)

    def cancel_review(self) -> None:
        if self.translator.translating():
            run = self.translator.translate_run
            self.translator.stop_translation()
            self.translator.translation_stopped(run, "paused")
            return
        if self.reviews.semantic_running():
            self.reviews.stop_semantic("paused")
            self.host.refresh_semantic()
            self.host.update_controls()
            return
        if self.reviews.task is None:
            return
        self.reviews.cancel_pending()
        self.reviews.set_review_state("cancelled")
        self.host.update_controls()
