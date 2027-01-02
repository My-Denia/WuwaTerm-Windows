"""One native manuscript session per open document. Revisions retain scalar texts
and metadata. A session may only be queried at its current step.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import Any, NamedTuple
from uuid import uuid4

from wuwaterm.native_kernel import require_native_module

ManuscriptSession = require_native_module().ManuscriptSession


def _json(**args):
    return json.dumps(args, ensure_ascii=False, allow_nan=False)


@dataclass(eq=False)
class Revision:
    # Multiple edits inside one native step share its ID. Only the last
    # revision of that step can ever be queried again.
    current: bool = True


@dataclass(frozen=True, eq=False)
class Document:
    _source: str | None
    _target: str | None
    session: Any
    step: dict
    request: Any = None
    revision: Revision = field(default_factory=Revision)
    restored_protection: bool = False
    journal: object = field(default_factory=object, repr=False)

    @property
    def source(self) -> str:
        if self._source is None:
            object.__setattr__(self, "_source", self.native.read_text("source"))
        return self._source

    @property
    def target(self) -> str:
        if self._target is None:
            object.__setattr__(self, "_target", self.native.read_text("target"))
        return self._target

    def text_len(self, side: str) -> int:
        cached = self._source if side == "source" else self._target
        return len(cached) if cached is not None else self.native.text_len(side)

    def text_len_utf16(self, side: str) -> int:
        return self.native.text_len_utf16(side)

    def utf16_to_scalar(self, side: str, utf16: int) -> int:
        return self.native.utf16_to_scalar(side, utf16)

    def scalar_to_utf16(self, side: str, scalar: int) -> int:
        return self.native.scalar_to_utf16(side, scalar)

    def read_slice(self, side: str, start: int = 0, end: int | None = None) -> str:
        cached = self._source if side == "source" else self._target
        return cached[start:end] if cached is not None else self.native.read_slice(side, start, end)

    def has_non_blank(self, side: str) -> bool:
        cached = self._source if side == "source" else self._target
        return bool(cached.strip()) if cached is not None else bool(self.stats[f"{side}_non_ws_chars"])

    @property
    def state_rev(self) -> int:
        return self.native.state_rev()

    def mark_saved(self) -> None:
        self.native.mark_saved()

    def clear_saved(self) -> None:
        self.native.clear_saved()

    def is_dirty(self) -> bool:
        return self.native.is_dirty()

    def state_digest(self) -> str:
        return self.native.state_digest()

    def edit_utf16(
        self, side: str, from_u16: int, to_u16: int, text: str,
        *, coalesce: bool = False, pasted: bool = False, inferred: bool = False,
    ) -> Document:
        step = self.native.edit_utf16_with_flags(
            side, from_u16, to_u16, text, coalesce=coalesce, pasted=pasted, inferred=inferred,
        )
        return self.advanced(step, (None, self._target) if side == "source" else (self._source, None))

    def edit_batch_utf16(self, edits, *, coalesce: bool = False) -> Document:
        touched = {side for side, *_ in edits}
        texts = (None if "source" in touched else self._source, None if "target" in touched else self._target)
        return self.advanced(self.native.edit_batch_utf16(edits, coalesce=coalesce), texts)

    @property
    def step_id(self):
        return self.step["step_id"]

    @property
    def transaction(self) -> tuple[object, int]:
        # A fork inherits transaction IDs. A replacement starts a new namespace.
        return self.journal, self.step_id

    def mark_step(self):
        """A client-only decision advances history without changing text or review geometry."""
        return replace(self, step=self.native.mark_step())

    @property
    def native(self):
        if self.session.step_id != self.step_id or not self.revision.current:
            raise ValueError("obsolete manuscript revision")
        return self.session

    @cached_property
    def info(self):
        return self.step.get("info") or self.native.info()

    @cached_property
    def stats(self):
        return self.step.get("stats") or self.native.unit_stats()

    @property
    def inferred(self):
        return self.info["inferred"]

    @classmethod
    def open(cls, source, target, *, key=None, **fields):
        key = key or uuid4().hex
        if fields:
            session = ManuscriptSession.open_json(_json(op="open", key=key, source=source, target=target, **fields))
        else:
            session = ManuscriptSession(key, source, target)
        return cls(source, target, session, {"step_id": session.step_id})

    @classmethod
    def reopen(cls, source, target, alignments=None, confirmed=(), *, format_envelope=None):
        return cls.open(source, target, alignments=alignments, confirmed=confirmed, format_envelope=format_envelope)

    @classmethod
    def seed(cls, source, target="", units=(), *, format_envelope=None):
        return cls.open(source, target, units=units, format_envelope=format_envelope)

    def fork(self):
        """Isolate a speculative replacement from the visible document."""
        return replace(self, session=self.native.fork(), request=None)

    @cached_property
    def review_links(self):
        return self.query("review_links")

    def query(self, op, **fields):
        return json.loads(self.native.request_json(_json(op=op, **fields)))

    def advanced(self, step, texts=None):
        splices = step["splices"]
        if splices and isinstance(splices[0], dict):
            step["splices"] = [(r["side"], r["start"], r["end"], r["text"]) for r in splices]
        if texts is None:
            touched = {side for side, *_ in step["splices"]}
            texts = (
                None if "source" in touched else self._source,
                None if "target" in touched else self._target,
            )
        if step["step_id"] == self.step_id:
            # A speculative group may make several writes before it lands.
            # Only its first receipt reports discarded transactions.
            for name in ("evicted_tx_ids", "truncated_tx_ids"):
                if self.step.get(name):
                    step[name] = self.step[name]
            self.revision.current = False
        return Document(*texts, self.session, step, self.request, restored_protection=self.restored_protection,
                        journal=self.journal)

    def change(self, op, *, texts=None, **fields):
        return self.advanced(self.query(op, **fields), texts)

    def reuse(self, matches):
        changed = self.change("reuse", matches=matches)
        return changed, [(side, a, b, len(text)) for side, a, b, text in changed.step["splices"]]

    @cached_property
    def planned(self):
        return _plan(self)

    @property
    def delivery_check(self):
        hints = self.native.delivery_check()
        return hints.get("unchanged") or hints.get("repeated")

    @property
    def resumable(self) -> bool:
        return self.info["resumable"]

    @property
    def needs_pairing(self) -> bool:
        return bool(self.text_len("target") and self.info["pending"] and not self.resumable)

    def protection_json(self, *, listed=False):
        return self.native.request_json(_json(op="protection", listed=listed))

    def protection(self, *, listed=False):
        return json.loads(self.protection_json(listed=listed))

    def restore(self, entries, version=None):
        if not entries:
            return self
        detached = not self.info["linked"] or any(
            row["kind"] in ("loose", "proposal") for row in self.query("layout")[1])
        return replace(self.change("restore_protection", entries=entries, version=version),
                       restored_protection=detached)


def edit(doc, side, start=None, end=None, text=None, *, texts=None, coalesce=False):
    if isinstance(side, str):
        step, touched = doc.native.edit_text(side, start, end, text, coalesce=coalesce), {side}
    elif not side:
        return doc
    else:
        touched = {r["side"] for r in side}
        if texts is None:
            texts = (None if "source" in touched else doc._source, None if "target" in touched else doc._target)
        if any(r.get(k) for r in side for k in ("hand", "transfer", "pasted", "inferred")):
            return doc.change("edit", edits=side, texts=texts)
        step = doc.native.edit_batch([(r["side"], r["start"], r["end"], r["text"]) for r in side])
    if texts is None:
        texts = (None if "source" in touched else doc._source, None if "target" in touched else doc._target)
    return doc.advanced(step, texts)


class Slot(NamedTuple):
    start: int
    end: int
    at: int
    replace: tuple[int, int] | None = None


class Notice(NamedTuple):
    kind: str
    first: int
    last: int

    @property
    def message(self):
        if self.kind == "mismatch":
            return "还有未配对的译文，请按 Ctrl+Shift+M 核对。"
        lines = str(self.first) if self.first == self.last else f"{self.first}–{self.last}"
        return f"第 {lines} 行：" + {
            "align": "两侧分段不同，请选中对应内容配对。",
            "counted": "请核对原文与译文的顺序，再确认对应。", "order": "译文顺序不同，已保留确认的对应关系。",
            "rewrite": "原文已改写，已保留之前的译文。按 Ctrl+Shift+M 核对，确认或重译这段。",
            "changed": "原文改过了，继续翻译会重译。",
            "short": "译文较少，请核对对应段落。",
            "ambiguous": "按 Ctrl+Shift+M 核对原文与译文。",
            "blocked": "没有安全落点，请在原文里连相邻段一起选中后右键「翻译选区」。"}[self.kind]


class Plan(NamedTuple):
    pending: list[Slot]
    notices: list[Notice]
    done: list[dict]
    unresolved: list
    proposed: list
    omitted: list


def _plan(doc, split=False):
    p = json.loads(doc.native.plan_json(split))
    return Plan([Slot(r["start"], r["end"], r["at"], tuple(r["replace"]) if r.get("replace") else None)
                 for r in p["pending"]],
                [Notice(**n) for n in p["notices"]], p["done"],
                p["unresolved"], p["proposed"], p["omitted"])


def plan(doc, *, split=False):
    return _plan(doc, True) if split else doc.planned


def translations_of(doc, spans):
    return [None if r is None else tuple(r) for r in doc.query("translations", ranges=spans)]


def translation_of(doc, a, b):
    return translations_of(doc, [(a, b)])[0]


def realign(doc, alignments, *, action="align"):
    if not alignments:
        return doc
    return doc.change("align", pairs=alignments, action=action)


def mark(doc, request, ranges=None, *, over=None):
    if request is None:
        raise ValueError("missing request identity")
    doc.query("mark", ranges=ranges, over=over)
    return replace(doc, request=request)


def asked(doc, request):
    return request is not None and request == doc.request and doc.query("asked")


class Landing(NamedTuple):
    document: Document
    source: tuple[int, int]
    at: int
    over: tuple[int, int] | None
    prefix: str
    suffix: str


def land_over(doc, request, sent, start, end, text, refs=(), *, human=False):
    if request is None or doc.request != request or not 0 <= start < end <= len(sent):
        return None
    _ = doc.target
    result = json.loads(doc.native.land_json(_json(op="land", range=[start, end],
                                                  sent=sent[start:end], text=text, refs=refs, human=human)))
    if result is None:
        return None
    reply = result["landing"]
    x = reply["at"]
    over = tuple(reply["over"]) if reply["over"] else None
    updated = doc.advanced(result["step"])
    return Landing(updated, tuple(reply["source"]), x, over, reply["prefix"], reply["suffix"])
