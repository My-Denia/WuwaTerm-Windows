"""Pure-Python review coordinator and view helpers (no Qt, no HTTP).

Owns short-manuscript document review, long-manuscript segmented term & semantic
review, deterministic structure checks (Layer 1), semantic decisions, and pure
helpers shared by the Qt Model/View layer.
"""
from __future__ import annotations

import asyncio
import bisect
import copy
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

from .. import segment_records as sr
from .. import semantic, strings, structure
from .. import semantic_session as sessions
from .. import targeted_review as tr
from ..document.edit_store import DocumentEditStore
from ..document_edits import (
    REASON_FULL,
    REASON_NOT_APPLICABLE,
    REASON_RECONFIRM,
    REASON_REJECTED,
    REASON_STALE,
    REASON_UNSAFE_REPAIR,
    CommandOutcome,
)
from ..errors import (
    ERROR_CANCELLED,
    ERROR_CORE_DISCONNECTED,
    ERROR_CORE_START_FAILED,
    ERROR_FORBIDDEN,
    ERROR_INSECURE_ENDPOINT,
    ERROR_INVALID_REQUEST,
    ERROR_LLM_BUDGET_EXHAUSTED,
    ERROR_LLM_UNAVAILABLE,
    ERROR_NOT_CONFIGURED,
    ERROR_OFFLINE,
    ERROR_RATE_LIMITED,
    ERROR_UNAUTHORIZED,
    ClientError,
)
from ..manuscript import (
    MAX_HISTORY_SEGMENTS,
    MAX_SEMANTIC_DECISIONS,
    MAX_SEMANTIC_HISTORY,
    WorkfileError,
    semantic_payload_fits,
    serialize_workfile,
)
from ..segmentation import STATUS_NEEDS_MANUAL_SPLIT, STATUS_READY

QUOTA_CODES = frozenset({ERROR_RATE_LIMITED, ERROR_LLM_BUDGET_EXHAUSTED})
FATAL_CODES = frozenset({
    ERROR_UNAUTHORIZED,
    ERROR_FORBIDDEN,
    ERROR_NOT_CONFIGURED,
    ERROR_INSECURE_ENDPOINT,
    ERROR_OFFLINE,
    ERROR_CORE_DISCONNECTED,
    ERROR_CORE_START_FAILED,
    ERROR_LLM_UNAVAILABLE,
})
REPEATED_FAILURES = 2


def features_kw(features: Sequence[str]) -> dict[str, tuple[str, ...]]:
    """``review_pair``'s ``features`` argument, only when there are features."""
    return {"features": tuple(features)} if features else {}


def issue_pair_index(issue: sessions.LiveIssue, pairs: Sequence[Any]) -> int | None:
    """The current pair whose core holds the issue (its source span, else target span)."""
    span, side = (issue.source_span, "source") if issue.source_span is not None else (issue.target_span, "target")
    if span is None:
        return None
    i = bisect.bisect_left(pairs, span["end"], key=lambda pair: getattr(pair, side).core_end)
    return i if i < len(pairs) and getattr(pairs[i], side).core_start <= span["start"] else None


@dataclass(frozen=True)
class IssueSummary:
    listed: tuple[tuple[sessions.LiveIssue, str], ...]
    covered: int
    pending: Mapping[str, int]
    handled: int

    @property
    def pending_count(self) -> int:
        return len(self.listed) - self.handled


class ReviewCoordinator:
    """Coordinates document term review, segmented term/semantic review, and Layer 1 checks."""

    def __init__(
        self,
        *,
        get_api_client: Callable[[], Any],
        host: Any,
        edits: DocumentEditStore,
        session: sessions.Session,
        record_live_review_dictionary: Callable[[Mapping[str, Any] | None], None],
    ) -> None:
        self._get_api_client = get_api_client
        self.host = host
        self._edits = edits
        self.session = session
        self._record_live_review_dictionary = record_live_review_dictionary

        # Short document term review
        self.generation = 0
        self.task: asyncio.Task | None = None
        self.review_state = "none"
        self.review_detail = ""
        self.request_id: str | None = None
        self.capabilities: frozenset[str] | None = None
        self.term_mode = "document"

        # Segmented term & semantic run
        self.semantic_generation = 0
        self.semantic_task: asyncio.Task | None = None
        self.semantic_state = "none"
        self.semantic_detail = ""
        self.known_texts: dict[str, str] = {}
        self.term_basis: dict[str, Any] | None = None

        # Layer 1 deterministic structure check
        self.structure = structure.State()
        self.structure_generation = 0
        self._structure_plan_revision = None
        self._structure_counts_revision = None
        self._structure_counts: tuple[int, int] = (0, 0)
        self._structure_counts_flags: bytearray | None = None
        self._structure_counts_dirty: set[int] | None = None
        self._summary_revision = None
        self.structure_task: asyncio.Task | None = None
        self._structure_progress_status: str | None = None

        # ADR 0024 targeted segment selection & candidate repair preview (runtime only)
        self.repair_preview_task: asyncio.Task | None = None
        # Optional subset of current review pair indices for explicit scoped re-review.
        self.checking: Callable[[], int | None] | None = None
        self.scoped_pair_indices: frozenset[int] | None = None
        # Persisted scope of the latest review run for truthful report labeling
        # even when untouched segments still hold valid results from an earlier run.
        self.report_scope_indices: frozenset[int] | None = None

    @property
    def _api_client(self) -> Any:
        return self._get_api_client()

    # -- state queries ------------------------------------------------------

    def set_capabilities(self, capabilities: frozenset[str] | None) -> None:
        self.capabilities = capabilities
        notifier = getattr(self.host, "on_capabilities_updated", None)
        if callable(notifier):
            notifier(capabilities)

    def semantic_available(self) -> bool:
        return self.capabilities is not None and semantic.CAPABILITY_SEMANTIC_REVIEW in self.capabilities

    def targeted_review_available(self) -> bool:
        return self.capabilities is not None and tr.CAPABILITY_TARGETED_REVIEW in self.capabilities

    def targeted_repair_available(self) -> bool:
        return self.capabilities is not None and tr.CAPABILITY_TARGETED_REPAIR in self.capabilities

    def segment_records(self) -> Sequence[dict[str, Any]] | None:
        """Browsing should not create a check for every segment of a long file."""
        if self._edits.meta("segments") or self._edits.meta("segment_choice_history"):
            return self._edits.records(self.term_basis)
        return None

    def segment_statuses(self, pairs: Sequence) -> list[str]:
        """Describe the requested rows in one pass over current evidence."""
        records = self.segment_records()
        semantic = self.semantic_available()
        payload = self._edits.review_payload() if records else (
            self._edits.payload if semantic and self.session.results else self._edits._payload
        )
        features = self.review_features()
        reviewed = self.session.reviewed(pairs, payload["source"], payload["target"]) if semantic and self.session.results else ()
        document = "pending" if self._edits.long_now() else {
            "current": "current", "stale": "stale", "error": "failed",
        }.get(self.review_state, "pending")

        def status(pair) -> str:
            if pair.status != STATUS_READY:
                return pair.status
            i = pair.index
            term = sr.record_view(records[i], payload, self.term_basis, features).state if records else document
            if term == "current":
                if not semantic or i in reviewed:
                    return "reviewed"
                if self.session.screened_clean(pair):
                    return "incomplete_supplement" if i in self.session.failures else "screened"
            return self.session.failures.get(i, term if term in ("saved", "stale", "failed") else "pending")

        return [status(pair) for pair in pairs]

    def review_features(self) -> tuple[str, ...] | None:
        return sr.session_review_features(self.capabilities)

    def structure_known_unavailable(self) -> bool:
        return not structure.native_check_available()

    def texts_for_reconcile(self) -> dict[str, str]:
        texts = sessions.verified_texts(self._edits.payload.get("semantic_texts") or [])
        texts.update(self.known_texts)
        return texts

    def semantic_texts(self, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        return sessions.semantic_texts_for(
            payload.get("semantic_decisions") or [],
            self.texts_for_reconcile(),
            payload["source"],
            payload["target"],
        )

    def _remember(self, text: str) -> str:
        for key, known in self.known_texts.items():
            if known is text:
                return key
        key = sessions.revision(text)
        self.known_texts[key] = text
        return key

    def restore_semantic(self) -> None:
        """Open verified file references without contacting the service or claiming current coverage."""
        self.known_texts = sessions.verified_texts(self._edits.meta("semantic_texts") or [])
        decisions = self._edits.meta("semantic_decisions")
        history = self._edits.meta("semantic_history")
        if not decisions and not history:
            return
        value = self._edits.payload
        if decisions:
            self._remember(value["source"])
            self._remember(value["target"])
        if not history or any(history[-1][k] != value[k] for k in ("source", "target", "direction")):
            return
        # The reader validated each report against these exact slices. Some
        # older clients recorded the ordinal before a preceding edit.
        ready = {(p.source.core_start, p.source.core_end, p.target.core_start, p.target.core_end): p
                 for p in self._edits.current_pairs() if p.status == STATUS_READY}
        for item in history[-1]["segments"]:
            pair = ready.get((item["source_start"], item["source_end"], item["target_start"], item["target_end"]))
            report = item["report"]
            if pair and report["status"] == "complete" and semantic.history_ids_match(report):
                self._place_report(pair, report, imported=True)

    def reset_session(self) -> None:
        """Discard results for an outgoing document or service before rendering the new one."""
        self.clear_semantic()
        self._structure_plan_revision = self._plan = None
        self._structure_counts_revision = None
        self._structure_counts = (0, 0)
        self._structure_counts_flags = None
        self._structure_counts_dirty = None
        self._summary_revision = self._summary = None
        self.term_basis = None
        self._edits.reset_session_tracking()
        self.cancel_structure_check()
        self.structure = structure.State()

    def issue_state(self, issue: sessions.LiveIssue) -> str:
        payload = self._edits.payload
        return sessions.state_of(issue, self._edits.decision_index(), payload["source"], payload["target"])

    # -- semantic decisions -------------------------------------------------

    def basis_holds(self, issue: sessions.LiveIssue) -> bool:
        result = self.session.report_for(issue)
        if issue.basis_lost or result is None:
            return False
        if result.imported:
            # A person can use a suggestion from the file explicitly, but
            # only while the exact saved passage is still present and paired.
            value = self._edits.payload
            return any(r is result for _, r in self.session.live_results(
                self._edits.current_pairs(), value["source"], value["target"]))
        return self.semantic_available() and sessions.semantic_part_valid(result)

    def _repair_input(self, issue: sessions.LiveIssue, replacement: str):
        """One current, sendable window containing both sides of this issue."""
        span = issue.edit_span()
        if span is None or not self.can_adjust(issue):
            return None
        original = issue.source_span
        for pair in self._edits.current_pairs():
            if pair.status != STATUS_READY:
                continue
            start = pair.target.core_start
            if not start <= span["start"] < span["end"] <= pair.target.core_end:
                continue
            if original and not pair.source.core_start <= original["start"] < original["end"] <= pair.source.core_end:
                continue
            document = self._edits.ownership
            edit = tr.TargetedRepairEdit(
                tr.TargetedRepairSpan(span["start"] - start, span["end"] - start, span["text"]), replacement,
            )
            return pair.index, (
                document.read_slice("source", pair.source.core_start, pair.source.core_end),
                document.read_slice("target", pair.target.core_start, pair.target.core_end),
                self._edits.meta("direction"),
                edit,
            )
        return None

    def repair_preview_for(
        self, issue: sessions.LiveIssue | None, *, alternative: bool = False, replacement: str | None = None,
    ) -> tr.TargetedRepairPreviewResult | str | None:
        if issue is None or not issue.previews:
            return None
        if replacement is None:
            option = self.selected_option(issue, alternative)
            if option is None:
                return None
            replacement = option[0]
        saved = issue.previews.get(replacement)
        if saved:
            current = self._repair_input(issue, replacement)
            if current and current[1] == saved[0]:
                return saved[1]
        return None

    def repair_preview_running(self) -> bool:
        return self.repair_preview_task is not None and not self.repair_preview_task.done()

    def cancel_repair_preview(self) -> None:
        task, self.repair_preview_task = self.repair_preview_task, None
        if task is not None and not task.done():
            task.cancel()

    def start_repair_preview(
        self, issue: sessions.LiveIssue | None, *, alternative: bool = False,
    ) -> asyncio.Task | None:
        if not self.targeted_repair_available() or issue is None or self.repair_preview_running():
            return None
        option = self.selected_option(issue, alternative)
        if not option:
            return None
        wording = option[0]
        context = self._repair_input(issue, wording)
        if not context:
            self.host.report_status(strings.MANUSCRIPT_RECONFIRM_NEEDED)
            return None
        index, request = context
        cached = issue.previews.get(wording)
        if cached and cached[0] == request and not isinstance(cached[1], str):
            return None
        locations = self._edits.dispatch_keys()

        async def run():
            try:
                try:
                    answer = await self._api_client.review_repair_preview(
                        *request, segment_id=f"s{index}", capabilities=self.capabilities,
                    )
                except ValueError:
                    answer = strings.MANUSCRIPT_REPAIR_PREVIEW_LIMIT
                except ClientError as exc:
                    if exc.code == ERROR_CANCELLED:
                        return None
                    answer = exc.message
                if (self.repair_preview_task is asyncio.current_task() and index in self._edits.locations(locations)
                        and self.can_adjust(issue)):
                    issue.previews[wording] = (request, answer or strings.MANUSCRIPT_REPAIR_PREVIEW_UNAVAILABLE)
                    return answer if isinstance(answer, tr.TargetedRepairPreviewResult) else None
            finally:
                if self.repair_preview_task is asyncio.current_task():
                    self.repair_preview_task = None
                    self.host.refresh_semantic(update_controls=True)

        self.repair_preview_task = asyncio.ensure_future(run())
        return self.repair_preview_task

    def can_accept(self, issue: sessions.LiveIssue | None, *, alternative: bool = False) -> bool:
        if not self.can_adjust(issue) or issue.suggestion_span is None or self.repair_preview_running():
            return False
        preview = self.repair_preview_for(issue, alternative=alternative)
        return not isinstance(preview, tr.TargetedRepairPreviewResult) or preview.safe_to_apply

    def can_adjust(self, issue: sessions.LiveIssue | None) -> bool:
        if issue is None or (span := issue.edit_span()) is None:
            return False
        doc = self._edits.ownership
        start, end = span["start"], span["end"]
        return (
            self.basis_holds(issue)
            and self.issue_state(issue) in (sessions.STATE_PENDING, sessions.STATE_NEEDS_RECONFIRM)
            and 0 <= start < end <= doc.text_len("target")
            and doc.read_slice("target", start, end) == span["text"]
        )

    def can_ignore(self, issue: sessions.LiveIssue | None) -> bool:
        return (
            issue is not None
            and self.session.report_for(issue) is not None
            and self.issue_state(issue) in sessions.UNHANDLED
            and sessions.decision_for(issue, self._edits.decision_index()) is None
        )

    @staticmethod
    def selected_option(issue: sessions.LiveIssue, alternative: bool = False) -> tuple[str, str] | None:
        suggestion = issue.issue["suggestion"]
        if suggestion is None:
            return None
        alternatives = issue.issue["alternatives"]
        if alternative and alternatives:
            return alternatives[0]["replacement"], alternatives[0]["term_effect"]
        return suggestion["replacement"], suggestion["term_effect"]

    def record_decision(
        self,
        issue: sessions.LiveIssue,
        decision: str,
        *,
        applied_text: str | None = None,
        target: str | None = None,
        replaced: dict[str, Any] | None = None,
    ) -> CommandOutcome:
        record = sessions.make_decision(issue, decision, applied_text)
        decisions = sessions.with_decision(self._edits.decisions(), issue, record)
        value: dict[str, Any] = {"semantic_decisions": decisions}
        if target is not None:
            value["target"] = target
        candidate = {**self._edits.payload, **value}
        candidate.setdefault("semantic_history", [])
        candidate["semantic_texts"] = self.semantic_texts(candidate)
        if len(decisions) > MAX_SEMANTIC_DECISIONS or not semantic_payload_fits(candidate):
            return CommandOutcome(reason=REASON_FULL)
        edits = None
        if replaced is not None:
            edits = [("target", replaced["start"], replaced["end"], len(applied_text or ""))]
        return CommandOutcome(
            True,
            edit=self._edits.apply_edit(
                value, edits=edits, exempt=issue
            ),
        )

    def accept_issue(
        self, issue: sessions.LiveIssue | None, *, can_display: Callable[[str], bool],
        alternative: bool = False, adjusted: str | None = None,
    ) -> CommandOutcome:
        """Apply a suggestion, alternative or the author's wording through the same checked splice."""
        if issue is None:
            return CommandOutcome(reason=REASON_NOT_APPLICABLE)
        if self.issue_state(issue) == sessions.STATE_STALE:
            return CommandOutcome(reason=REASON_STALE)
        if self.repair_preview_running() or not self.can_adjust(issue):
            return CommandOutcome(reason=REASON_RECONFIRM)
        if adjusted is None:
            option = self.selected_option(issue, alternative)
            if option is None or issue.suggestion_span is None:
                return CommandOutcome(reason=REASON_NOT_APPLICABLE)
            replacement = option[0]
        else:
            if len(adjusted) > semantic.MAX_SIDE_SCALARS:
                return CommandOutcome(reason=REASON_NOT_APPLICABLE)
            replacement = adjusted
        preview = self.repair_preview_for(issue, replacement=replacement)
        if isinstance(preview, tr.TargetedRepairPreviewResult) and not preview.safe_to_apply:
            return CommandOutcome(reason=REASON_UNSAFE_REPAIR)
        span = issue.edit_span()
        try:
            changed = semantic.apply_span(self._edits.payload["target"], span, replacement)
        except semantic.StaleSpan:
            return CommandOutcome(reason=REASON_STALE)
        if not can_display(changed):
            return CommandOutcome(reason=REASON_REJECTED)
        return self.record_decision(
            issue, "accepted" if adjusted is None else "adjusted",
            applied_text=replacement, target=changed, replaced=span,
        )

    def ignore_issue(self, issue: sessions.LiveIssue | None) -> CommandOutcome:
        if not self.can_ignore(issue):
            return CommandOutcome(reason=REASON_NOT_APPLICABLE)
        return self.record_decision(issue, "ignored")

    # -- document review ----------------------------------------------------

    def set_review_state(self, state: str, *, detail: str = "", request_id: str | None = None) -> None:
        self.review_state, self.review_detail, self.request_id = state, detail, request_id
        self.host.render_review_state()

    def cancel_pending(self) -> None:
        self.generation += 1
        task, self.task = self.task, None
        if task is not None and not task.done():
            task.cancel()

    def start_review(self) -> None:
        self._start_review(None)

    def start_scoped_review(self, pair_indices: Collection[int]) -> bool:
        """Explicitly re-review only the mapped review pair indices."""
        wanted = {int(i) for i in pair_indices if not isinstance(i, bool)}
        valid = frozenset(p.index for p in self._edits.current_pairs() if p.status == STATUS_READY and p.index in wanted)
        if not valid:
            return False
        self._start_review(valid)
        return True

    def _start_review(self, scope: frozenset[int] | None) -> None:
        self.cancel_pending()
        self.stop_semantic()
        self.scoped_pair_indices = scope
        self.report_scope_indices = scope
        generation = self.generation
        payload = self._edits.review_payload()
        self.host.clear_report()
        # A regular review will not retry optional AI checks.
        self.session.failures = {i: error for i, error in self.session.failures.items()
                                 if i in self.session.targets and self.session.targets[i] is None}
        self.semantic_state = "none"
        self.set_review_state("reviewing")
        self.task = asyncio.ensure_future(self.run_review(
            generation, payload["source"], payload["target"], payload["direction"], payload["alignments"],
        ))
        self.task.add_done_callback(lambda task: self.task_finished(task, generation))
        self.host.update_controls()

    async def run_review(
        self,
        generation: int,
        source: str,
        target: str,
        direction: str,
        alignments: list[dict[str, Any]] | None,
    ) -> None:
        try:
            capabilities = await self._api_client.get_capabilities()
        except ClientError as exc:
            if generation == self.generation:
                self.scoped_pair_indices = None
                self.set_review_state("error", detail=exc.message, request_id=exc.request_id)
            return
        except asyncio.CancelledError:
            if generation == self.generation:
                self.scoped_pair_indices = None
                self.set_review_state("cancelled")
            return
        if generation != self.generation:
            return
        self.set_capabilities(capabilities)
        document = not self._edits.long_now()
        pairs = self._edits.current_pairs()
        scoped_document_subset = (
            document
            and self.scoped_pair_indices is not None
            and len(pairs) > 1
            and any(pair.index not in self.scoped_pair_indices for pair in pairs)
        )
        self.term_mode = "document" if document else "segments"
        self.rebuild_plan()
        self.host.refresh_semantic()
        if scoped_document_subset:
            ok = await self.run_scoped_document_term_review(generation, source, target, direction)
            if not ok:
                if generation == self.generation:
                    self.scoped_pair_indices = None
                return
        elif document and not await self.run_document_review(generation, source, target, direction, alignments):
            if generation == self.generation:
                self.scoped_pair_indices = None
            return
        if generation != self.generation:
            return
        if not document:
            self.set_review_state("none")
        if not document or self.semantic_available():
            self.start_semantic_run(preserve_scope=True)
        else:
            self.scoped_pair_indices = None
        self.host.update_controls()

    async def run_scoped_document_term_review(
        self,
        generation: int,
        source: str,
        target: str,
        direction: str,
    ) -> bool:
        """Run `/v1/reviews` strictly for scoped pairs on a short multi-pair manuscript."""
        from ..segmentation import pair_is_sendable

        scoped = self.scoped_pair_indices
        if not scoped:
            return False
        all_pairs = self._edits.current_pairs()
        windows = {p.index: all_pairs.links(p.index) for p in all_pairs if p.index in scoped}
        pairs = [
            pair
            for pair in all_pairs
            if pair.index in scoped and pair.status == STATUS_READY and pair_is_sendable(pair, source, target)
        ]
        if not pairs:
            return False
        features = tuple(self.review_features() or ())
        combined_findings: list[dict[str, Any]] = []
        evaluated = 0
        not_evaluated = 0
        truncated = False
        last_request_id: str | None = None
        rules: list[str] = list(sr.COVERAGE_RULES)
        for pair in pairs:
            s_start, s_end = pair.source.core_start, pair.source.core_end
            t_start, t_end = pair.target.core_start, pair.target.core_end
            s_slice = source[s_start:s_end]
            t_slice = target[t_start:t_end]
            pair_alignments = sr.request_rows(windows[pair.index], s_slice, t_slice)
            try:
                report = await self._api_client.review_pair(
                    s_slice,
                    t_slice,
                    direction,
                    alignments=pair_alignments,
                    **features_kw(features),
                )
            except ClientError as exc:
                if generation == self.generation:
                    self.set_review_state("error", detail=exc.message, request_id=exc.request_id)
                return False
            except asyncio.CancelledError:
                if generation == self.generation:
                    self.set_review_state("cancelled")
                return False
            if generation != self.generation:
                return False
            self._record_live_review_dictionary(report.get("dictionary") if isinstance(report, Mapping) else None)
            req_id = report.get("request_id") if isinstance(report, Mapping) else None
            if isinstance(req_id, str) and req_id:
                last_request_id = req_id
            for finding in report.get("findings") or ():
                combined_findings.append(
                    {
                        **finding,
                        "source_span": sessions._offset(finding.get("source_span"), s_start),
                        "target_span": sessions._offset(finding.get("target_span"), t_start),
                    }
                )
            coverage = report.get("coverage") if isinstance(report, Mapping) else None
            if isinstance(coverage, Mapping):
                evaluated += int(coverage.get("evaluated") or 0)
                not_evaluated += int(coverage.get("not_evaluated") or 0)
                if isinstance(coverage.get("rules"), list) and coverage["rules"]:
                    rules = list(coverage["rules"])
            truncated = truncated or bool(report.get("truncated"))
        combined_report = {
            "request_id": last_request_id,
            "findings": combined_findings,
            "coverage": {
                "evaluated": evaluated,
                "not_evaluated": max(0, not_evaluated),
                "rules": rules,
            },
            "truncated": truncated,
            "scope": {
                "checked_segments": len(pairs),
                "total_segments": len(all_pairs),
            },
        }
        self.set_review_state("current", request_id=last_request_id)
        self.host.show_term_report(combined_report)
        self.host.report_status(
            strings.MANUSCRIPT_SCOPED_REPORT_NOTE.format(
                checked=len(pairs),
                total=len(all_pairs),
            )
        )
        self.host.update_controls()
        return True

    async def run_document_review(
        self,
        generation: int,
        source: str,
        target: str,
        direction: str,
        alignments: list[dict[str, Any]] | None,
    ) -> bool:
        features = tuple(self.review_features() or ())
        resolutions, context = self._edits.document_resolutions()
        while True:
            try:
                report = await self._api_client.review_pair(
                    source,
                    target,
                    direction,
                    alignments=alignments,
                    resolutions=resolutions or None,
                    resolution_context=context if resolutions else None,
                    **features_kw(features),
                )
            except ClientError as exc:
                if exc.code == ERROR_INVALID_REQUEST and resolutions and generation == self.generation:
                    resolutions, context = [], None
                    continue
                if generation == self.generation:
                    self.set_review_state("error", detail=exc.message, request_id=exc.request_id)
                return False
            except asyncio.CancelledError:
                if generation == self.generation:
                    self.set_review_state("cancelled")
                return False
            break
        if generation != self.generation:
            return False
        self._record_live_review_dictionary(report.get("dictionary") if isinstance(report, Mapping) else None)
        snapshot = {
            "source": source,
            "target": target,
            "direction": direction,
            "alignments": alignments,
            "report": report,
            "resolutions": list(resolutions),
        }
        history = (self._edits.payload["history"] + [snapshot])[-2:]
        try:
            serialize_workfile({**self._edits.payload, "history": history})
        except WorkfileError as exc:
            self.set_review_state("error", detail=strings.MANUSCRIPT_REPORT_UNSAVEABLE)
            if exc.code == "workfile_duplicate_choices":
                self.host.report_unstorable_report(exc.code)
            return False
        self._edits.payload["history"] = history
        self._edits.trusted_snapshots.append(copy.deepcopy(snapshot))
        self._edits.changed()
        self.set_review_state("current", request_id=report["request_id"])
        self.host.show_term_report(report)
        self.host.report_status(strings.MANUSCRIPT_REPORT_NOTE)
        self.host.update_controls()
        return True

    def task_finished(self, task: asyncio.Task, generation: int) -> None:
        if generation != self.generation:
            return
        self.task = None
        if task.cancelled():
            self.set_review_state("cancelled")
        self.host.update_controls()

    # -- Layer 1: deterministic structure checks ----------------------------

    def structure_running(self) -> bool:
        return self.structure_task is not None and not self.structure_task.done()

    def structure_plan(self) -> tuple[list[Any], list[dict[str, Any]], list[str]]:
        pairs = self._edits.current_pairs()
        if self._structure_plan_revision is not pairs.revision:
            self._plan = structure.plan(pairs, pairs.doc.source, pairs.doc.target)
            self._structure_plan_revision = pairs.revision
        return self._plan

    def document_changed(self, review: Mapping[str, Any] | None) -> None:
        if not review or review["window_structural_change"]:
            self._structure_counts_flags = None
            self._structure_counts_dirty = None
        elif self._structure_counts_dirty is not None:
            self._structure_counts_dirty.update(review["changed_windows"])

    def record_structure_counts(
        self,
        pairs: Sequence[Any],
        total_checkable: int,
        skipped_count: int,
        *,
        flags: bytearray | None = None,
    ) -> None:
        revision = getattr(pairs, "revision", None)
        if revision is not None:
            self._structure_counts = (total_checkable, skipped_count)
            self._structure_counts_revision = revision
            self._structure_counts_flags = flags
            self._structure_counts_dirty = set() if flags is not None else None

    def structure_counts(self, pairs: Sequence[Any] | None = None) -> tuple[int, int]:
        resolved = self._edits.current_pairs() if pairs is None else pairs
        revision = getattr(resolved, "revision", None)
        if revision is not None and self._structure_counts_revision is revision:
            return self._structure_counts
        source = self._edits.ownership
        if (
            revision is not None
            and self._structure_counts_flags is not None
            and self._structure_counts_dirty is not None
            and len(self._structure_counts_flags) == len(resolved)
        ):
            total, skipped = self._structure_counts
            flags = self._structure_counts_flags
            for idx in sorted(self._structure_counts_dirty):
                if 0 <= idx < len(flags):
                    old, new = flags[idx], structure.pair_check_flag(resolved[idx], source)
                    if new != old:
                        total += (new > 0) - (old > 0)
                        skipped += (new == 2) - (old == 2)
                        flags[idx] = new
            self.record_structure_counts(resolved, total, skipped, flags=flags)
            return total, skipped
        flags = bytearray(structure.pair_check_flag(pair, source) for pair in resolved)
        total, skipped = sum(f > 0 for f in flags), flags.count(2)
        self.record_structure_counts(resolved, total, skipped, flags=flags)
        return total, skipped

    def has_structure_batches(self) -> bool:
        pairs = self._edits.cached_pairs()
        if pairs is None:
            return False
        if self._structure_plan_revision is pairs.revision:
            return bool(self._plan[1])
        if self._structure_counts_revision is pairs.revision:
            return self._structure_counts[0] > self._structure_counts[1]
        return False

    @property
    def revision(self):
        # New checks and session resets can change coverage without editing text.
        return (self._edits.document_revision, self.session.revision, self.structure_generation,
                self.structure.phase, len(self.structure.results),
                bool(self.structure.results) and self._edits.cached_pairs() is not None)

    @property
    def summary(self) -> IssueSummary:
        revision = self.revision
        if self._summary_revision != revision:
            listed, covered = self.visible_issues()
            pending = Counter(issue.issue["confidence"] for issue, state in listed if state in sessions.UNHANDLED)
            self._summary = IssueSummary(tuple(listed), covered, MappingProxyType(pending),
                                         len(listed) - pending.total())
            self._summary_revision = revision
        return self._summary

    def visible_issues(self) -> tuple[list[tuple[sessions.LiveIssue, str]], int]:
        """Read each issue once against the same text and decision set.

        Only current structure results can cover open semantic issues. This
        projection is for display. Commands always check the live issue again.
        """
        issues = self.session.issues()
        if not issues:
            return [], 0
        pairs = self._edits.cached_pairs()
        views = {}
        index = self._edits.decision_index()
        source, target = self._edits.payload["source"], self._edits.payload["target"]
        listed = []
        for issue in issues:
            state = sessions.state_of(issue, index, source, target)
            if pairs and self.structure.results and state in sessions.UNHANDLED:
                position = issue_pair_index(issue, pairs)
                if position is not None and position not in views:
                    views[position], = self.structure_views([pairs[position]])
                view = views.get(position)
                if structure.covered_by(issue.issue["category"], issue.source_span, issue.target_span, view):
                    continue
            listed.append((issue, state))
        return listed, len(issues) - len(listed)

    def structure_views(self, pairs: Sequence[Any] | None = None) -> list[structure.View]:
        payload = self._edits.payload
        resolved = self._edits.current_pairs() if pairs is None else pairs
        return structure.views(resolved, payload["source"], payload["target"], self.structure)

    def cancel_structure_check(self) -> None:
        self.structure_generation += 1
        task, self.structure_task = self.structure_task, None
        self._structure_progress_status = None
        if task is not None and not task.done():
            task.cancel()
        if self.structure.phase == "running":
            self.structure.phase = "idle"

    def note_structure_progress(self, text: str) -> None:
        self._structure_progress_status = text

    def _abort_stale_structure_check(self) -> str | None:
        self.structure.phase = "idle"
        self.structure.skipped = 0
        self.structure.error = None
        reader = getattr(self.host, "current_status", None)
        current = reader() if callable(reader) else None
        if not current:
            return None
        if (
            current == self._structure_progress_status
            or current == strings.MANUSCRIPT_L1_RUNNING
            or strings.MANUSCRIPT_TRANSLATE_TM_L1_RUNNING in current
            or strings.TM_AUTO_CHECK_RUNNING in current
        ):
            return strings.MANUSCRIPT_L1_NOT_RUN
        return None

    def start_structure_check(self, *, restart: bool = False) -> bool:
        if self.structure_known_unavailable() or (self.structure_running() and not restart):
            return False
        self.cancel_structure_check()
        generation = self.structure_generation
        self.structure.phase, self.structure.error = "running", None
        self.structure_task = asyncio.ensure_future(self.run_structure_check(generation))
        self.host.render_structure()
        return True

    def _structure_snapshot(self):
        return self._edits.ownership, self._edits.document_revision

    async def run_structure_check(self, generation: int) -> None:
        status_note: str | None = None
        snapshot = self._structure_snapshot()
        try:
            items, batches, skipped = self.structure_plan()
            keys = {item.segment_id: item.key for item in items}
            self.structure.skipped = len(skipped)
            for body in batches:
                response = await asyncio.to_thread(structure.check_batch_native, body)
                if generation != self.structure_generation:
                    return
                if self._structure_snapshot() != snapshot:
                    status_note = self._abort_stale_structure_check()
                    return
                structure.store(self.structure, body, response, keys)
                self.host.render_structure()
            if generation == self.structure_generation:
                if self._structure_snapshot() != snapshot:
                    status_note = self._abort_stale_structure_check()
                    return
                summary = structure.summary(self.structure_views())
                if not items:
                    self.structure.phase = "done"
                    status_note = strings.MANUSCRIPT_L1_NONE
                elif summary.checked == 0:
                    status_note = self._abort_stale_structure_check()
                elif summary.findings + summary.omitted == 0:
                    self.structure.phase = "done"
                    status_note = strings.MANUSCRIPT_L1_CLEAN.format(checked=summary.checked)
                else:
                    self.structure.phase = "done"
                    status_note = strings.MANUSCRIPT_L1_SUMMARY.format(
                        checked=summary.checked,
                        segments=summary.with_findings,
                        count=summary.findings + summary.omitted,
                    )
        except (ValueError, RuntimeError) as exc:
            if generation == self.structure_generation:
                if self._structure_snapshot() != snapshot:
                    status_note = self._abort_stale_structure_check()
                else:
                    reason = str(exc) or strings.ERROR_MSG_UNKNOWN
                    self.structure.phase = "failed"
                    self.structure.error = (reason, None)
                    status_note = strings.MANUSCRIPT_L1_FAILED.format(reason=reason)
        except asyncio.CancelledError:
            if generation == self.structure_generation:
                self.structure.phase = "idle"
        finally:
            if generation == self.structure_generation:
                self.structure_task = None
                self._structure_progress_status = None
                self.host.render_structure()
                if status_note is not None:
                    pairs = self._edits.current_pairs()
                    mismatched = sum(1 for p in pairs if p.status == STATUS_NEEDS_MANUAL_SPLIT)
                    if mismatched > 0:
                        status_note += strings.MANUSCRIPT_TRANSLATE_TM_MISMATCH_NOTE.format(count=mismatched)
                    self.host.report_status(status_note)
                self.host.update_controls()

    # -- segmented term & semantic review -----------------------------------

    def semantic_running(self) -> bool:
        return self.semantic_task is not None and not self.semantic_task.done()

    def check_screened(self) -> bool:
        """Explicitly check the passages skipped by the first pass. No repeat
        capability probe, term check or screen. Never include new passages."""
        if not self.semantic_available() or self.semantic_task or self.task:
            return False
        pairs = self._edits.current_pairs()
        scope = frozenset(p.index for p, state in zip(pairs, self.segment_statuses(pairs), strict=True)
                          if state in ("screened", "incomplete_supplement"))
        if not scope:
            return False
        self.start_semantic_run(supplement=scope)
        self.host.update_controls()
        return True

    def start_semantic_run(self, *, preserve_scope: bool = False, supplement: frozenset[int] | None = None) -> None:
        self.stop_semantic(clear_scope=not preserve_scope)
        if not preserve_scope and supplement is None:
            self.report_scope_indices = None
        self.semantic_state = "running"
        generation = self.semantic_generation
        self.semantic_task = asyncio.ensure_future(self.run_segments(
            generation, self._edits.dispatch_keys(), supplement,
        ))
        self.semantic_task.add_done_callback(lambda task: self.semantic_finished(task, generation))
        self.host.render_semantic_progress()

    def stop_semantic(self, state: str | None = None, *, clear_scope: bool = True) -> None:
        self.semantic_generation += 1
        task, self.semantic_task = self.semantic_task, None
        self.checking = None
        if clear_scope:
            self.scoped_pair_indices = None
        if task is not None and not task.done():
            task.cancel()
        if state is not None:
            self.semantic_state = state

    def clear_semantic(self) -> None:
        self.stop_semantic("none")
        self.cancel_repair_preview()
        self.session.clear()
        self.scoped_pair_indices = None
        self.report_scope_indices = None

    def semantic_finished(self, task: asyncio.Task, generation: int) -> None:
        if generation != self.semantic_generation:
            return
        self.semantic_task = None
        self.checking = None
        self.scoped_pair_indices = None
        if task.cancelled():
            self.semantic_state = "paused"
        elif task.exception() is not None:
            self.semantic_state = "error"
            self.semantic_detail = strings.ERROR_MSG_UNKNOWN
        self.host.refresh_semantic(update_controls=True)
        self.host.refresh_segments_if_shown()

    def next_review(self, skip: set[int]) -> sr.NextReview | None:
        pairs = self._edits.current_pairs()
        terms = self.term_mode == "segments" and self._edits.records(self.term_basis) is not None
        payload = self._edits.review_payload()
        return sr.next_review(
            payload, pairs, self.term_basis, self.session, semantic=self.semantic_available(), terms=terms, skip=skip,
            features=self.review_features(),
        )

    def rebuild_plan(self) -> None:
        payload = self._edits.payload
        source, target = payload["source"], payload["target"]
        pairs = self._edits.current_pairs()
        self.session.rebuild(pairs, source, target, semantic=self.semantic_available())

    async def check_term(
        self, original: int, generation: int, locations: tuple,
    ) -> ClientError | str | None:
        features = self.review_features()
        fell_back = False
        for _ in range(3):
            index = self._edits.locations(locations).get(original)
            if index is None or self._edits.records(self.term_basis) is None:
                return "changed"
            request = sr.plan_request(
                self._edits.review_payload(), index, self.term_basis, allow_resolutions=not fell_back, features=features
            )
            try:
                report = await self._api_client.review_pair(
                    request.source,
                    request.target,
                    request.direction,
                    alignments=request.alignments,
                    resolutions=request.resolutions or None,
                    resolution_context=request.resolution_context,
                    **features_kw(request.features),
                )
            except ClientError as exc:
                if generation != self.semantic_generation or original not in self._edits.locations(locations):
                    return "changed"
                if exc.code == ERROR_INVALID_REQUEST and request.resolutions and not fell_back:
                    fell_back = True
                    continue
                return exc
            if generation != self.semantic_generation:
                return "changed"
            current = self._edits.locations(locations).get(original)
            if current is None or self._edits.records(self.term_basis) is None:
                return "changed"
            if current != index:
                request = replace(request, index=current)
            self._record_live_review_dictionary(report.get("dictionary") if isinstance(report, Mapping) else None)
            applied = sr.apply_response(self._edits.review_payload(), request, report, self.term_basis)
            self.term_basis = applied.basis
            self._edits.put_parts(applied.parts)
            self._edits.changed()
            if applied.outcome == "discarded":
                return "changed"
            if applied.outcome == "not_storable":
                return "not_storable"
            if not applied.again:
                return None
            # A fresh response can realign saved choices. Submit those once.
            fell_back = False
        return None

    async def _select_review_targets(
        self, generation: int, available: set[int], locations: tuple,
    ) -> ClientError | None:
        """Query ``POST /v1/reviews/targets`` when ``targeted-review-v1`` is active."""
        from ..segmentation import pair_is_sendable

        if not (self.semantic_available() and self.targeted_review_available()):
            return None
        payload = self._edits.payload
        source, target, direction = payload["source"], payload["target"], payload["direction"]
        if direction not in tr.DIRECTIONS:
            return None
        pairs = self._edits.current_pairs()
        reviewed = self.session.reviewed(pairs, source, target)
        positions = self._edits.locations(locations)
        candidates = []
        for original in sorted(available):
            i = positions.get(original)
            if i is None or i in self.session.targets:
                continue
            pair = pairs[i]
            if i not in reviewed and pair_is_sendable(pair, source, target):
                candidates.append((f"s{original}", *sr.pair_cores(pair, source, target)))
        batches, _skipped = tr.plan_target_batches(direction, candidates)
        for body in batches:
            positions = self._edits.locations(locations)
            segments = [s for s in body["segments"] if int(s["segment_id"][1:]) in positions]
            if not segments:
                continue
            try:
                result = await self._api_client.review_targets(direction, segments, capabilities=self.capabilities)
            except ClientError as exc:
                if exc.code == ERROR_CANCELLED or exc.code in QUOTA_CODES or exc.code in FATAL_CODES:
                    return exc
                # Non-fatal error: degrade gracefully to legacy un-targeted scheduling.
                return None
            if generation != self.semantic_generation:
                return None
            if result is None:
                return None
            positions = self._edits.locations(locations)
            flagged = {item.segment_id: item for item in result.targets}
            for segment in segments:
                name = segment["segment_id"]
                i = positions.get(int(name[1:]))
                if i is not None:
                    self.session.targets[i] = flagged.get(name)
        self.host.refresh_segments_if_shown()
        return None

    async def run_segments(
        self, generation: int, locations: tuple, supplement: frozenset[int] | None = None,
    ) -> None:
        from ..segmentation import pair_is_sendable

        scope = supplement if supplement is not None else self.scoped_pair_indices
        remaining = set(self._edits.locations(locations) if scope is None else scope)
        failure_streak: tuple[str | None, int] = (None, 0)
        self.rebuild_plan()
        if self.term_mode == "segments":
            self.host.show_segment_term_report()
        target_error = None if supplement is not None else await self._select_review_targets(generation, remaining, locations)
        if generation != self.semantic_generation:
            return
        if target_error is not None:
            if target_error.code == ERROR_CANCELLED:
                return
            if target_error.code in QUOTA_CODES:
                self.semantic_state = "quota"
                return
            self.semantic_state = "error"
            self.semantic_detail = target_error.message
            return
        while generation == self.semantic_generation:
            positions = self._edits.locations(locations)
            if scope is not None and supplement is None:
                self.scoped_pair_indices = self.report_scope_indices = frozenset(
                    positions[i] for i in scope if i in positions)
            candidates = {positions[i]: i for i in remaining if i in positions}
            if not candidates:
                break
            next_review = (sr.NextReview(min(candidates), False, True) if supplement is not None
                           else self.next_review(set(range(len(self._edits.current_pairs()))) - candidates.keys()))
            if next_review is None:
                break
            payload = self._edits.payload
            pairs = self._edits.current_pairs()
            pair = pairs[next_review.index]
            source, target, direction = payload["source"], payload["target"], payload["direction"]
            original = candidates[pair.index]
            remaining.remove(original)
            if not pair_is_sendable(pair, source, target):
                self.session.failures[pair.index] = "needs_manual_split"
                continue
            need_term, need_semantic = next_review.term, next_review.semantic
            self.checking = lambda orig=original: self._edits.locations(locations).get(orig)
            self.host.render_semantic_progress()
            report = None
            error: ClientError | str | None = None
            if need_term:
                error = await self.check_term(original, generation, locations)
                if generation != self.semantic_generation:
                    return
                if error == "changed":
                    self.checking = None
                    continue
                if error is None:
                    self.session.failures.pop(self._edits.locations(locations).get(original), None)
                    self.host.show_segment_term_report()
            try:
                if error is None and need_semantic and generation == self.semantic_generation:
                    positions = self._edits.locations(locations)
                    if original not in positions:
                        self.checking = None
                        continue
                    pairs = self._edits.current_pairs()
                    pair = pairs[positions[original]]
                    doc = self._edits.ownership
                    texts = (
                        doc.read_slice("source", pair.source.core_start, pair.source.core_end),
                        doc.read_slice("target", pair.target.core_start, pair.target.core_end),
                    )
                    allowed = {positions[i] for i in scope if i in positions} if scope is not None else None
                    before = self._edits.context_for(pair) if allowed is None or pair.index - 1 in allowed else None
                    precedents = []
                    if self.host.precedents_selected():
                        included = pairs if allowed is None else [p for p in pairs if p.index in allowed]
                        precedents = semantic.select_precedents(
                            sessions.precedent_candidates(self._edits.payload, included, clamp_to_pair=allowed is not None),
                            texts[0], pair.source.core_start,
                        )
                    report = await self._api_client.semantic_review(
                        *texts, direction, before=before, precedents=precedents
                    )
            except ClientError as exc:
                error = exc
            if generation != self.semantic_generation:
                return
            self.checking = None
            current = self._edits.locations(locations).get(original)
            if current is None:
                continue
            if error is not None:
                code = error if isinstance(error, str) else error.code
                if code == ERROR_CANCELLED:
                    return
                if code in QUOTA_CODES:
                    if supplement is not None:
                        self.session.failures[current] = "failed"
                    self.semantic_state = "quota"
                    return
                failure_streak = (code, failure_streak[1] + 1 if failure_streak[0] == code else 1)
                self.session.failures[current] = "failed"
                if code in FATAL_CODES or failure_streak[1] >= REPEATED_FAILURES:
                    self.semantic_state = "error"
                    if (
                        code == ERROR_LLM_UNAVAILABLE
                        and callable(getattr(self._api_client, "has_llm_configured", None))
                        and not self._api_client.has_llm_configured()
                    ):
                        self.semantic_detail = strings.DIRECT_LLM_MISSING_KEY_SEMANTIC_HINT
                        notifier = getattr(self.host, "report_llm_not_configured", None)
                        if callable(notifier):
                            notifier(strings.DIRECT_LLM_MISSING_KEY_SEMANTIC_HINT)
                    else:
                        self.semantic_detail = (
                            strings.MANUSCRIPT_TERM_NOT_STORABLE if code == "not_storable" else error.message
                        )
                    return
                self.host.refresh_semantic()
                self.host.refresh_segments_if_shown(current)
                continue
            if report is not None and report["status"] != "complete":
                self.session.failures[current] = "not_reviewed"
            else:
                if report is not None:
                    self.store_semantic(self._edits.current_pairs()[current], report)
                failure_streak = (None, 0)
            self.host.refresh_segments_if_shown(current)
        if generation == self.semantic_generation:
            self.semantic_state = "done"
            self.rebuild_plan()
            if self.term_mode == "segments":
                self.host.show_segment_term_report()

    def _place_report(
        self, pair: Any, report: semantic.SemanticReviewReport, *, imported: bool,
    ) -> None:
        source, target = self._edits.payload["source"], self._edits.payload["target"]
        result = self.session.result_for(pair, source, target)
        if result is None:
            result = sessions.SegmentResult(
                *sr.pair_cores(pair, source, target),
                (pair.source.core_start, pair.source.core_end), (pair.target.core_start, pair.target.core_end),
                report,
            )
            self.session.add(result)
        result.report = report
        result.imported = imported
        if report["issues"]:
            source_revision, target_revision = self._remember(source), self._remember(target)
            result.issues = sessions.live_issues_from_report(
                result, pair.index, source_revision, target_revision,
            )
            if imported or not self._edits.decisions():
                for issue in result.issues:
                    issue.preexisting = frozenset()
        else:
            result.issues = []

    def store_semantic(self, pair: Any, report: semantic.SemanticReviewReport) -> None:
        if report["status"] != "complete":
            return
        self._place_report(pair, report, imported=False)
        if self.session.screened_clean(pair):
            self.session.targets.pop(pair.index)
        if self._edits.decisions() and (issues := self.session.issues(fresh_only=True)):
            payload = self._edits.payload
            sessions.apply_reconcile(issues, self._edits.decisions(), self.texts_for_reconcile(),
                                     payload["source"], payload["target"])
        self._edits.clear_saved()
        self._edits.changed()
        self.session.failures.pop(pair.index, None)
        self.host.refresh_semantic(update_controls=True)

    def file_payload(self, segment_cursor: int | None = None) -> dict[str, Any]:
        """One projection for saving and recovery, including a run still in progress."""
        edits = self._edits
        payload = dict(edits.payload, segments=list(edits.payload["segments"]))
        if segment_cursor is not None and edits.long_now() and 0 <= segment_cursor < len(edits.current_pairs()):
            parts = sr.parts_of(payload)
            if not parts.segments:
                # Save the reader's place as a single sparse row, as for files
                # over the record limit. It does not belong in undo or a draft edit.
                pair = edits.current_pairs()[segment_cursor]
                hashes, = edits.ownership.native.review_hashes(segment_cursor, segment_cursor + 1)
                row = sr.new_record(0, sr.pair_core(pair), hashes, edits.pairs_version)
                parts = parts._replace(segments=[row])
                segment_cursor = 0
            payload = sr.with_parts(payload, sr.set_current(parts, segment_cursor))
        if payload.get("semantic_decisions"):
            payload["semantic_texts"] = self.semantic_texts(payload)
        if not self.session.results:
            return payload
        source, target = payload["source"], payload["target"]
        segments = []
        for pair, result in self.session.live_results(self._edits.current_pairs(), source, target):
            if result.report is None:
                continue
            segments.append({
                "segment_index": pair.index,
                "source_start": result.source_core[0],
                "source_end": result.source_core[1],
                "target_start": result.target_core[0],
                "target_end": result.target_core[1],
                "report": result.report,
            })
            if len(segments) == MAX_HISTORY_SEGMENTS:
                break
        snapshot = {"source": source, "target": target, "direction": payload["direction"], "segments": segments}
        history = list(payload.get("semantic_history", []))
        last = history[-1] if history else None
        same_text = last and all(last[k] == payload[k] for k in ("source", "target", "direction"))
        # An empty snapshot prevents deletion + pasting identical words from
        # reviving a reference that was attached to the deleted occurrence.
        if (segments or same_text) and last != snapshot:
            history.append(snapshot)
            payload["semantic_history"] = history[-MAX_SEMANTIC_HISTORY:]
        return payload
