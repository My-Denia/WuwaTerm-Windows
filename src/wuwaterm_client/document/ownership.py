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

from ..document_edits import HISTORY_LIMIT

ManuscriptSession = require_native_module().ManuscriptSession


def _json(**args):
    return json.dumps(args, ensure_ascii=False, allow_nan=False)


def splice_texts(source, target, splices):
    texts = {"source": source, "target": target}
    for side, a, b, text in splices:
        old = texts[side]
        texts[side] = old[:a] + text + old[b:]
    return texts["source"], texts["target"]


@dataclass(frozen=True, eq=False)
class Document:
    source: str
    target: str
    session: Any
    step: dict
    request: Any = None
    revision: object = field(default_factory=object)
    restored_protection: bool = False
    depth: int = 0
    retained: dict[int, tuple[int, object]] = field(default_factory=dict, repr=False)

    def __post_init__(self):
        self.retained[self.depth] = (self.step_id, self.revision)

    @property
    def step_id(self):
        return self.step["step_id"]

    @property
    def native(self):
        if self.session.step_id != self.step_id or self.retained.get(self.depth) != (self.step_id, self.revision):
            raise ValueError("obsolete manuscript revision")
        return self.session

    @cached_property
    def info(self):
        return self.native.info()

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
    def reopen(cls, source, target, alignments=None, confirmed=()):
        return cls.open(source, target, alignments=alignments, confirmed=confirmed)

    @classmethod
    def seed(cls, source, target="", units=()):
        return cls.open(source, target, units=units)

    def fork(self):
        """Isolate a speculative replacement from the visible document."""
        other = ManuscriptSession.from_v8_state(self.info["id"], self.source, self.target,
                                                 self.native.save_state_json(True))
        return replace(self, session=other, step={"step_id": other.step_id}, depth=0, retained={}, request=None)

    def query(self, op, **fields):
        return json.loads(self.native.request_json(_json(op=op, **fields)))

    def advanced(self, step, texts=None):
        splices = step["splices"]
        if splices and isinstance(splices[0], dict):
            step["splices"] = [(r["side"], r["start"], r["end"], r["text"]) for r in splices]
        if texts is None:
            texts = splice_texts(self.source, self.target, step["splices"])
        depth = self.depth + (step["step_id"] != self.step_id)
        if depth != self.depth:
            # Discard the previous branch on a new edit. Undo never restores evicted positions.
            for index in range(depth + 1, max(self.retained) + 1):
                del self.retained[index]
            self.retained.pop(depth - HISTORY_LIMIT - 1, None)
        return Document(*texts, self.session, step, self.request, restored_protection=self.restored_protection,
                        depth=depth, retained=self.retained)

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
        return bool(self.target and self.info["pending"] and not self.resumable)

    def protection(self, *, listed=False):
        return self.query("protection", listed=listed)

    def restore(self, entries, version=None):
        if not entries:
            return self
        detached = not self.info["linked"] or any(
            row["kind"] in ("loose", "proposal") for row in self.query("layout")[1])
        return replace(self.change("restore_protection", entries=entries, version=version),
                       restored_protection=detached)


def edit(doc, side, start=None, end=None, text=None, *, texts=None, coalesce=False):
    if isinstance(side, str):
        step = doc.native.edit_text(side, start, end, text, coalesce)
        edits = [(side, start, end, text)]
    elif not side:
        return doc
    else:
        edits = [(r["side"], r["start"], r["end"], r["text"]) for r in side]
        if any(r.get(k) for r in side for k in ("hand", "transfer", "pasted", "inferred")):
            return doc.change("edit", edits=side, texts=texts or splice_texts(doc.source, doc.target, edits))
        step = doc.native.edit_batch(edits)
    return doc.advanced(step, texts or splice_texts(doc.source, doc.target, edits))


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
    result = json.loads(doc.native.land_json(_json(op="land", range=[start, end],
                                                  sent=sent[start:end], text=text, refs=refs, human=human)))
    if result is None:
        return None
    reply = result["landing"]
    x = reply["at"]
    over = tuple(reply["over"]) if reply["over"] else None
    updated = doc.advanced(result["step"])
    return Landing(updated, tuple(reply["source"]), x, over, reply["prefix"], reply["suffix"])
