"""Qt's immutable snapshot reference. The native module owns the bilingual model.

Editor offsets are Unicode scalar indices. The editor already has both strings,
so only transaction deltas cross the native boundary. Undo retains a snapshot,
never a diff guessed from the restored text. Request tokens stay in this process.
"""
from __future__ import annotations

import json
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, NamedTuple
from uuid import uuid4

from wuwaterm.native_kernel import require_native_module

_kernel = require_native_module().manuscript


def _call(snapshot, **args):
    handle, reply = _kernel(json.dumps(args, ensure_ascii=False, allow_nan=False), snapshot)
    info, value = json.loads(reply)
    return handle, info, value


def review_positions(edits, ranges):
    """Follow scalar ranges through one transaction. A touched range is stale."""
    return _call(None, op="review_positions", edits=edits, ranges=ranges)[2] if ranges else []


def review_map(records, cores, progress, saved):
    """Source ranges already follow the Qt transactions. Only a file can need fingerprint recovery."""
    return _call(
        None, op="review_map",
        old=[(r["source_start"], r["source_end"]) for r in records],
        new=[source for source, _ in cores],
        saved=saved, current=progress["current"], completed=progress["completed"],
    )[2]


@dataclass(frozen=True, eq=False)
class Document:
    source: str
    target: str
    snapshot: Any
    info: dict
    request: Any = None
    # Dispatching a request changes only its ticket, never what is saved.
    revision: object = field(default_factory=object)
    restored_protection: bool = False

    @property
    def inferred(self):
        return self.info["inferred"]

    @classmethod
    def open(cls, source, target, **fields):
        handle, info, _ = _call(None, op="open", key=uuid4().hex, source=source, target=target, **fields)
        return cls(source, target, handle, info)

    @classmethod
    def reopen(cls, source, target, alignments=None, confirmed=()):
        return cls.open(source, target, alignments=alignments, confirmed=confirmed)

    @classmethod
    def seed(cls, source, target="", units=()):
        return cls.open(source, target, units=units)

    def checkpoint(self) -> Callable[[Document], Document]:
        """Keep the ropes in history. A live operation may still hold this exact view."""
        held = weakref.ref(self)
        snapshot, info, request, revision = self.snapshot, self.info, self.request, self.revision
        restored_protection = self.restored_protection

        def restore(current: Document) -> Document:
            if (live := held()) is not None:
                return live
            source, target = snapshot.changed_texts(current.snapshot)
            return Document(
                current.source if source is None else source,
                current.target if target is None else target,
                snapshot, info, request, revision, restored_protection,
            )

        return restore

    def query(self, op, **fields):
        return _call(self.snapshot, op=op, **fields)[2]

    def change(self, op, *, texts=None, token=None, **fields):
        handle, info, _ = _call(self.snapshot, op=op, **fields)
        source, target = texts or (self.source, self.target)
        detached = self.restored_protection
        if op == "restore_protection":
            # The native layout distinguishes loose text and unaccepted
            # proposals from actual links. Only the former need legacy data.
            detached = not self.info["linked"] or any(
                row["kind"] in ("loose", "proposal") for row in self.query("layout")[1]
            )
        return Document(source, target, handle, info, self.request if token is None else token,
                        self.revision if op == "mark" else object(), detached)

    def reuse(self, matches) -> tuple[Document, list[tuple[str, int, int, int]]]:
        """Apply the kernel's ascending original target edits in a single pass."""
        handle, info, changes = _call(self.snapshot, op="reuse", matches=matches)
        chunks, edits = [], []
        cursor = 0
        for start, end, inserted in changes:
            chunks.extend((self.target[cursor:start], inserted))
            edits.append(("target", start, end, len(inserted)))
            cursor = end
        chunks.append(self.target[cursor:])
        edits.reverse()
        return Document(self.source, "".join(chunks), handle, info, restored_protection=self.restored_protection), edits

    @cached_property
    def planned(self):
        return _plan(self)

    @property
    def delivery_check(self):
        return self.info.get("unchanged") or self.info.get("repeated")

    @property
    def resumable(self) -> bool:
        return self.info["resumable"]

    @property
    def needs_pairing(self) -> bool:
        return bool(self.target and self.info["pending"] and not self.resumable)

    def protection(self, *, listed=False):
        """Compatibility field for v6 files. New decisions live on the units."""
        return self.query("protection", listed=listed)

    def restore(self, entries, version=None):
        return self.change("restore_protection", entries=entries, version=version) if entries else self


def edit(doc, side, start=None, end=None, text=None, *, texts=None):
    edits = [dict(side=side, start=start, end=end, text=text)] if isinstance(side, str) else side
    if not edits:
        return doc
    if texts is None:
        handle, info, _ = _call(doc.snapshot, op="edit", edits=edits)
        changed = {item["side"] for item in edits}
        source = _call(handle, op="text", side="source")[2] if "source" in changed else doc.source
        target = _call(handle, op="text", side="target")[2] if "target" in changed else doc.target
        return Document(source, target, handle, info, doc.request, restored_protection=doc.restored_protection)
    return doc.change("edit", texts=texts, edits=edits)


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
    p = doc.query("plan", split=split)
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
    return doc.change("mark", token=request, ranges=ranges, over=over)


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
    handle, info, reply = _call(doc.snapshot, op="land", range=[start, end],
                                sent=sent[start:end], text=text, refs=refs, human=human)
    if reply is None:
        return None
    x = reply["at"]
    over = tuple(reply["over"]) if reply["over"] else None
    target = doc.target[:x] + reply["written"] + doc.target[over[1] if over else x:]
    updated = Document(doc.source, target, handle, info, request, restored_protection=doc.restored_protection)
    return Landing(updated, tuple(reply["source"]), x, over, reply["prefix"], reply["suffix"])
