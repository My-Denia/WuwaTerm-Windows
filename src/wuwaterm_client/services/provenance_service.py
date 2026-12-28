"""Resolve live dictionary evidence for translation memory in the open workbench."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Protocol

from .. import semantic
from .. import translation_memory as tm
from ..errors import ERROR_CANCELLED, ClientError

class DictionaryIdentity(Protocol):
    """One ``GET /v1/dictionary`` answer, as far as provenance reads it."""

    revision: str
    source_game_version: str | None


def dictionary_matches_meta(dictionary: Mapping[str, Any], meta: Any) -> bool:
    term_count = dictionary.get("term_count")
    if isinstance(term_count, bool) or not isinstance(term_count, (int, float)):
        return False
    return (
        dictionary.get("schema_version") == meta.schema_version
        and dictionary.get("source_commit") == meta.source_commit
        and term_count == meta.term_count
    )


def identity_matches_meta(identity: Any, meta: Any) -> bool:
    return (
        getattr(identity, "schema_version", None) == meta.schema_version
        and getattr(identity, "source_commit", None) == meta.source_commit
        and getattr(identity, "term_count", None) == meta.term_count
        and tm.normalize_provenance_value(getattr(identity, "source_game_version", None))
        == tm.normalize_provenance_value(getattr(meta, "source_game_version", None))
    )


class DictionaryProvenanceService:
    """Single source of truth for live served-dictionary provenance and sequencing."""

    def __init__(
        self,
        *,
        on_changed: Callable[[], None] | None = None,
        on_meta_refresh_requested: Callable[[], None] | None = None,
    ) -> None:
        self._on_changed = on_changed
        self._on_meta_refresh_requested = on_meta_refresh_requested
        self.service_meta: Any | None = None
        self.service_dictionary: DictionaryIdentity | None = None
        self.live_review_dictionary: dict[str, Any] | None = None
        self.dictionary_request_seq = 0
        self.applied_dictionary_seq = 0

    def set_callbacks(
        self,
        *,
        on_changed: Callable[[], None] | None = None,
        on_meta_refresh_requested: Callable[[], None] | None = None,
    ) -> None:
        self._on_changed = on_changed
        self._on_meta_refresh_requested = on_meta_refresh_requested

    def _notify_changed(self) -> None:
        if self._on_changed is not None:
            self._on_changed()

    def _notify_meta_refresh(self) -> None:
        if self._on_meta_refresh_requested is not None:
            self._on_meta_refresh_requested()

    def retire_requests(self) -> None:
        """Make every pending identity answer older than this decision."""
        self.dictionary_request_seq += 1
        self.applied_dictionary_seq = self.dictionary_request_seq

    def begin_identity_request(self) -> int:
        """Reserve the next monotonic request ordinal for an identity request."""
        self.dictionary_request_seq += 1
        return self.dictionary_request_seq

    def forget_service_dictionary(self) -> bool:
        """Drop the live identity statement and retire every pending request."""
        self.retire_requests()
        if self.service_dictionary is None:
            return False
        self.service_dictionary = None
        return True

    def _drop_conflicting_review_dictionary(self, revision: str | None) -> bool:
        dictionary = self.live_review_dictionary
        if not isinstance(dictionary, dict) or revision is None:
            return False
        recorded = tm.normalize_provenance_value(dictionary.get("revision"))
        if recorded is None or recorded == revision:
            return False
        self.live_review_dictionary = None
        self._notify_meta_refresh()
        return True

    def _write_service_dictionary(self, identity: DictionaryIdentity | None) -> None:
        if identity is self.service_dictionary or identity == self.service_dictionary:
            return
        self.service_dictionary = identity
        if identity is not None:
            self._drop_conflicting_review_dictionary(getattr(identity, "revision", None))
        self._notify_changed()

    def apply_identity(self, identity: DictionaryIdentity | None, *, seq: int | None = None) -> bool:
        """Install an identity answer unless a newer request already decided it."""
        if seq is None:
            seq = self.begin_identity_request()
        if seq < self.applied_dictionary_seq:
            return False
        self.applied_dictionary_seq = seq
        self._write_service_dictionary(identity)
        return True

    def set_service_meta(self, meta: Any | None) -> bool:
        """Retire conflicting statements. Return whether the capabilities must be refreshed."""
        if meta is None:
            changed = (
                self.service_meta is not None
                or self.live_review_dictionary is not None
                or self.service_dictionary is not None
            )
            self.service_meta = None
            self.live_review_dictionary = None
            changed = self.forget_service_dictionary() or changed
            if changed:
                self._notify_changed()
            return False

        previous_meta = self.service_meta
        changed = previous_meta != meta
        reset_capabilities = changed
        self.service_meta = meta
        review_mismatch = (
            self.live_review_dictionary is not None
            and not dictionary_matches_meta(self.live_review_dictionary, meta)
        )
        if review_mismatch:
            self.live_review_dictionary = None
            changed = True
        identity = self.service_dictionary
        identity_mismatch = identity is not None and not identity_matches_meta(identity, meta)
        if identity_mismatch:
            changed = self.forget_service_dictionary() or changed
        elif review_mismatch or (
            previous_meta is not None
            and (
                previous_meta.schema_version != meta.schema_version
                or previous_meta.source_commit != meta.source_commit
                or previous_meta.term_count != meta.term_count
                or tm.normalize_provenance_value(previous_meta.source_game_version)
                != tm.normalize_provenance_value(meta.source_game_version)
            )
        ):
            self.retire_requests()
        if changed:
            self._notify_changed()
        return reset_capabilities

    def clear_live_provenance(self, *, seq: int | None = None) -> bool:
        """Forget both live statements about the served dictionary unless superseded."""
        if seq is not None and seq < self.applied_dictionary_seq:
            return False
        if seq is None:
            self.retire_requests()
        else:
            self.applied_dictionary_seq = max(self.applied_dictionary_seq, seq)
        self.service_dictionary = None
        self.live_review_dictionary = None
        self._notify_changed()
        return True

    def record_live_review_dictionary(self, dictionary: Mapping[str, Any] | None) -> None:
        """A live review can contradict earlier evidence. Repeated confirmations need no UI refresh."""
        if not isinstance(dictionary, Mapping):
            return
        revision = tm.normalize_provenance_value(dictionary.get("revision"))
        if self.service_dictionary and revision and revision != self.service_dictionary.revision:
            self.clear_live_provenance()
            self._notify_meta_refresh()
        elif self.service_meta and not dictionary_matches_meta(dictionary, self.service_meta):
            self.live_review_dictionary = None
            self.retire_requests()
            self._notify_meta_refresh()
            self._notify_changed()
        elif dictionary != self.live_review_dictionary:
            self.live_review_dictionary = dict(dictionary)
            self._notify_changed()

    def reset(self) -> None:
        self.service_meta = None
        self.clear_live_provenance()

    def terms_db_revision(self) -> str | None:
        """The verified live dictionary revision (fail-closed)."""
        identity = self.service_dictionary
        if identity is not None:
            self._drop_conflicting_review_dictionary(getattr(identity, "revision", None))
            return tm.normalize_provenance_value(getattr(identity, "revision", None))
        dictionary = self.live_review_dictionary
        if not isinstance(dictionary, dict):
            return None
        if self.service_meta is not None and not dictionary_matches_meta(dictionary, self.service_meta):
            return None
        return tm.normalize_provenance_value(dictionary.get("revision"))

    def game_version(self) -> str | None:
        """The live game version from identity, meta, or live review dictionary."""
        identity = self.service_dictionary
        if identity is not None:
            return tm.normalize_provenance_value(getattr(identity, "source_game_version", None))
        if self.service_meta is not None:
            return tm.normalize_provenance_value(getattr(self.service_meta, "source_game_version", None))
        dictionary = self.live_review_dictionary
        if isinstance(dictionary, dict):
            for key in ("game_version", "source_game_version"):
                version = tm.normalize_provenance_value(dictionary.get(key))
                if version is not None:
                    return version
        return None

    def tm_provenance(self) -> tuple[str | None, str | None]:
        return self.terms_db_revision(), self.game_version()

    async def refresh_live_dictionary_identity(
        self,
        api_client: Any,
        *,
        on_capabilities: Callable[[frozenset[str]], None],
        current: Callable[[], bool],
    ) -> DictionaryIdentity | None:
        """Resolve foreground and background requests against the same live statements.

        Missing capability or a 404 keeps the review fallback. An unreadable
        identity drops both statements. A cancelled or retired request cannot
        clear a newer answer, publish capabilities, or contact a new service.
        """
        seq = self.begin_identity_request()
        identity = capabilities = None
        try:
            capabilities = await api_client.get_capabilities()
            if not current():
                return None
            if semantic.CAPABILITY_DICTIONARY_IDENTITY in capabilities:
                # Order dictionary replies by the actual dictionary request,
                # not the capability lookup that preceded it.
                seq = self.begin_identity_request()
                identity = await api_client.get_dictionary()
        except Exception as exc:
            if not current() or (isinstance(exc, ClientError) and exc.code == ERROR_CANCELLED):
                return None
            applied = self.clear_live_provenance(seq=seq)
        else:
            if not current():
                return None
            applied = self.apply_identity(identity, seq=seq)
        if not applied:
            return None
        if capabilities is not None:
            on_capabilities(capabilities)
        return identity
