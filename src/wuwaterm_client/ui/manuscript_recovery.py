"""Crash-recovery draft banner, retry state machine and detached snapshot writing."""
from __future__ import annotations

import sys
import weakref
from pathlib import Path

from .. import segment_records as sr
from .. import strings
from ..document_edits import copy_payload
from ..manuscript import WorkfileError
from ..recovery import LEGACY_DRAFT_NAME, REFUSED, RecoveryState, offer_draft
from ..services.workspace_io import has_recovery_content
from .components import Banner
from .error_presentation import SEVERITY_INFO, SEVERITY_WARN

# Tries in a row without a draft on disk before the person is told. A write the
# system refuses outright is told at once.
_DRAFT_MISSES_TOLD = 3
_DRAFT_RETRIES_MS = (3000, 15000, 60000)
_DRAFT_COOLDOWN = 60


def _view_module():
    """Resolve ``manuscript_view`` hooks dynamically so monkeypatches on that module apply."""
    return sys.modules[f"{__package__}.manuscript_view"]


class RecoveryDraftMixin:
    """Offer abandoned drafts, manage retry backoff and submit detached draft writes."""

    @staticmethod
    def _has_recovery_content(payload: dict) -> bool:
        return has_recovery_content(payload)

    def _offer_recovery_draft(self, after: Path | None = None, *, again: bool = False) -> None:
        """Offer a draft whose window is gone, the next one after ``after``.
        ``again``: one was just dealt with, so say which this one is."""
        self._release_offer()
        self.recovery_banner.clear()
        if self._recovery_path is None:
            return
        offer = self._offer = offer_draft(self._recovery_path, self._has_recovery_content, after)
        if offer is None:
            return
        state = offer.state
        discard = (strings.RECOVERY_DISCARD_BUTTON, self._discard_recovery_draft)
        if state.payload is not None:
            message = (
                strings.RECOVERY_DRAFT_BANNER.format(time=state.saved_at)
                if state.saved_at
                else strings.RECOVERY_DRAFT_BANNER_NO_TIME
            )
            if state.dropped_conflicting_choices > 0:
                message += strings.RECOVERY_DROPPED_CONFLICTS_NOTE.format(
                    count=state.dropped_conflicting_choices
                )
            severity = SEVERITY_INFO
            actions = [(strings.RECOVERY_RESTORE_BUTTON, lambda s=state: self._restore_recovery_draft(s)),
                       discard]
        else:
            message, severity, actions = strings.RECOVERY_DRAFT_CORRUPT_BANNER, SEVERITY_WARN, [discard]
        payload = state.payload or {}
        start = (payload.get("source") or payload.get("target") or "").strip().partition("\n")[0][:20]
        if offer.others:
            note = strings.RECOVERY_OTHER_DRAFTS_NOTE if start else strings.RECOVERY_OTHER_DRAFTS_COUNT_NOTE
            message += note.format(count=offer.others, start=start)
            actions.append((strings.RECOVERY_NEXT_BUTTON,
                            lambda path=offer.path: self._offer_recovery_draft(path)))
        elif again and start:
            message += strings.RECOVERY_ANOTHER_DRAFT_NOTE.format(start=start)
        self.recovery_banner.show_message(message, severity, actions=actions, closable=True)

    def _release_offer(self) -> None:
        if self._offer is not None:
            self._offer.release()
            self._offer = None

    def _restore_recovery_draft(self, state: RecoveryState) -> None:
        if state.payload is None:
            return
        payload = dict(state.payload)
        if "translation_state" not in payload and state.translation_state is not None:
            payload["translation_state"] = state.translation_state
        if not self.source_edit.can_display(payload["source"]) or not self.target_edit.can_display(payload["target"]):
            self.status_label.setText(strings.MANUSCRIPT_UNSUPPORTED_TEXT)
            return
        offered = self._offer is not None and self._offer.state is state
        if offered and not self.confirm_discard():
            return
        self.recovery_banner.clear()
        self._replace_document(payload, Path(state.source_path) if state.source_path else None, recovered=True)
        if offered:
            self._take_draft()
        else:
            self._save_recovery_snapshot()
        self._offer_recovery_draft(again=True)  # the next one, if there is one

    def _take_draft(self) -> None:
        """Make the restored draft this window's, with no moment without one on
        disk. One of this version stays where it is: its file and its lock become
        ours. The single draft of 0.26.0 is written anew before it is removed."""
        offer, self._offer = self._offer, None
        if offer.path.name == LEGACY_DRAFT_NAME:
            offer.copied(self._save_recovery_snapshot() and self._drafts.wait())
            return
        self._recovery_path, self._draft_lock = offer.path, offer.lock
        self._save_recovery_snapshot()

    def _discard_recovery_draft(self) -> None:
        if self._offer is not None:
            self._offer.discard()
            self._offer = None
        self._offer_recovery_draft(again=True)

    def _draft_result(self, job) -> None:
        if job is not self._draft_job:
            return
        self._draft_job = None
        pending, self._draft_pending = self._draft_pending, False
        written = job.result()
        if written is True:
            if pending:
                self._save_recovery_snapshot()
            else:
                self._draft_settled()
        else:
            self._draft_missed(written, pending=pending)

    def _draft_missed(self, result=False, *, pending=False) -> None:
        self._draft_misses += 1
        if result is False and self._draft_misses <= len(_DRAFT_RETRIES_MS):
            self._recovery_timer.start(_DRAFT_RETRIES_MS[self._draft_misses - 1])
            if self._draft_misses < _DRAFT_MISSES_TOLD:
                return
        else:
            self._draft_resume_at = _view_module().monotonic() + _DRAFT_COOLDOWN
            if pending:
                self._recovery_timer.start(_DRAFT_COOLDOWN * 1000)
        message = strings.RECOVERY_TOO_LARGE if result is None else strings.RECOVERY_SAVE_FAILED
        if self.draft_warning is None:
            self.draft_warning = Banner(self)
            self._page_layout.insertWidget(self._page_layout.indexOf(self.recovery_banner) + 1, self.draft_warning)
        if self.draft_warning.message_text != message:
            self.status_label.setText(message)
            self.draft_warning.show_message(message, SEVERITY_WARN, actions=[
                ("重试自动保存", self._retry_draft),
                ("另存为", lambda: self.save_document(save_as=True)),
            ], closable=False)

    def _retry_draft(self) -> None:
        self._recovery_timer.stop()
        self._save_recovery_snapshot()

    def retry_unprotected_draft(self) -> None:
        if (self._draft_resume_at and _view_module().monotonic() >= self._draft_resume_at
                and self._draft_job is None and not self._recovery_timer.isActive() and self.document_dirty):
            self._retry_draft()

    def _draft_settled(self) -> None:
        """The latest draft reached disk, or none is needed."""
        self._draft_misses = 0
        self._draft_resume_at = 0.0
        if self.draft_warning is not None:
            self.draft_warning.clear()
        if self.status_label.text() in (strings.RECOVERY_SAVE_FAILED, strings.RECOVERY_TOO_LARGE):
            self.status_label.setText("")

    def _clear_recovery_draft(self) -> None:
        self._recovery_timer.stop()
        self._draft_job = None
        self._draft_pending = False
        if self._draft_lock is not None:
            self._recovery_path = self._drafts.retire(self._recovery_path, self._draft_lock)
            self._draft_lock = None
        self._draft_settled()

    def _save_recovery_snapshot(self) -> bool:
        """Queue at most one detached snapshot, even during streamed edits."""
        if self._recovery_path is None or self._closed:
            return False
        if self._draft_job is not None:
            if not self._draft_job.done():
                return False
            self._draft_result(self._draft_job)
            return self._draft_job is not None
        if self._draft_misses and self._recovery_timer.isActive():
            return False
        self._recovery_timer.stop()
        if self.document_dirty and self._has_recovery_content(self._payload):
            mv = _view_module()
            try:
                if self._draft_lock is None:
                    self._draft_lock = mv.claim_draft(self._recovery_path, writing=True)
                if self._draft_lock is None:
                    self._draft_missed()
                    return False
                snapshot = copy_payload(self._controller.reviews.file_payload(self.bookmarked_segment()))
                # The native session advances in place. Read it here without
                # forking (which would also close the user's undo group).
                frozen = mv.freeze(self._controller.edits.ownership, draft=True)
            except WorkfileError as exc:
                self._draft_missed(None if exc.code == "workfile_too_large" else REFUSED)
                return False
            except (PermissionError, ValueError, TypeError, OverflowError, RecursionError, RuntimeError):
                self._draft_missed(REFUSED)
                return False
            except OSError:
                self._draft_missed()
                return False
            path, source_path = self._recovery_path, self._path
            save = mv.save_recovery

            # Keep the lock alive even if Qt destroys the owner mid-write.
            def write_draft(_lock=self._draft_lock) -> None:
                to_write, _ = sr.with_file_parts(snapshot)
                save(path, to_write, source_path=source_path, frozen=frozen)

            owner = weakref.ref(self)

            def finished(job):
                view = owner()
                if view is not None and not job.cancelled():
                    try:
                        view._draft_finished.emit(job)
                    except RuntimeError:  # Qt already destroyed this window
                        pass

            self._draft_job = self._drafts.submit(write_draft)
            self._draft_job.add_done_callback(finished)
            return True
        return False
