"""Immutable editor snapshots, with half-open Unicode scalar offsets (not UTF-16).

Seed known program/TM pairs with Document.seed or import with Document.reopen.
Keep the entire Document on each history step. Undo/redo restores it directly.
Pass edit either one splice or a list of splices in application order. For
IME keep the pre-composition selection and submit its committed replacement
once. Do not submit preedit or write results until composition ends.
On Translate call plan, adopt plan.document, display notices and send done
and the pending source ranges. Store mark(plan, unique_request_id) before
sending. For each checked segment call land on the latest snapshot with
the sent source and original offsets. Stop on None; otherwise commit only
the inserted target text and retain the returned snapshot. Never re-edit
that insertion. Repeat plan/mark on resume. Drafts never enter this model.
"""
from __future__ import annotations
import re
from bisect import bisect_left
from dataclasses import dataclass, replace
from typing import NamedTuple


@dataclass(frozen=True, eq=False)
class Unit:
    source: str
    target: str
    baseline: str | None
    refs: tuple
    human: bool
    lines: tuple


@dataclass(frozen=True, slots=True, eq=False)
class Owner:
    unit: Unit
    source: str
    target: str
    baseline: str | None


class Piece(NamedTuple):
    text: str
    owners: tuple = ()
    original: bool = False
    mixed: bool = False
    request: object = None
    offset: int = 0


def _rows(text):
    return [m.span() for m in re.finditer(r"\S(?:[^\r\n]*\S)?", text)]


def _pieces(text, keys=(), original=False, mixed=False):
    return tuple(Piece(m[0]) if m[0].isspace() else Piece(m[0], keys, original, mixed)
                 for m in re.finditer(r"\S+|[^\S\r\n]+|[\r\n]+", text))


def _pair(source, target, baseline=None, refs=(), human=False):
    baseline = target if baseline is None and not human else baseline
    if source.strip() and target.strip() and not re.search(r"[\r\n]", source + target):
        unit = Unit(source, target, baseline, tuple(refs), human, (1, 1))
        key = (Owner(unit, source.strip(), target.strip(), baseline),)
        if not re.search(r"\s", source + target):
            return (Piece(source, key, True),), (Piece(target, key, not human),)
        return _pieces(source, key, True), _pieces(target, key, not human)
    src, tgt, base = map(_rows, (source, target, baseline or ""))
    unit = Unit(source, target, baseline, tuple(refs), human, (len(src), len(tgt)))
    if not src or not tgt:
        raise ValueError("a pair needs text on both sides")
    if len(src) != len(tgt):
        key = (Owner(unit, source.strip(), target.strip(), baseline),)
        return _pieces(source, key, True), _pieces(target, key, not human)
    first, second = [], []
    for i, ((a, b), (x, y)) in enumerate(zip(src, tgt)):
        key = (Owner(unit, source[a:b], target[x:y], baseline[slice(*base[i])] if len(base) == len(src) else None),)
        first.extend(_pieces(source[src[i - 1][1] if i else 0:b], key, True))
        second.extend(_pieces(target[tgt[i - 1][1] if i else 0:y], key, not human))
    return tuple(first) + _pieces(source[b:]), tuple(second) + _pieces(target[y:])


@dataclass(frozen=True)
class Document:
    source: str
    target: str
    src: tuple
    tgt: tuple
    uncertain: bool = False
    removed_src: tuple = ()
    removed_tgt: tuple = ()

    @classmethod
    def reopen(cls, source, target, alignments=None):
        if alignments:
            return cls.seed(source, target, [dict(start=r["source"]["start"], end=r["source"]["end"],
                left=r["target"]["start"], right=r["target"]["end"], human=True)
                for r in alignments if r["target"]])
        src, tgt = _paragraphs(source), _paragraphs(target)
        if len(tgt) > len(src):
            return replace(cls.seed(source, target), uncertain=True)
        return cls.seed(source, target, [dict(start=a, end=b, left=x, right=y, human=True)
                                        for (a, b), (x, y) in zip(src, tgt)])

    @classmethod
    def seed(cls, source, target="", units=()):
        """Units in document order: start/end/left/right and optional baseline, refs, human."""
        src, tgt = [], []
        a = x = 0
        for unit in units:
            b, y = unit["start"], unit["left"]
            if not a <= b < unit["end"] <= len(source) or not x <= y < unit["right"] <= len(target):
                raise ValueError("invalid alignment")
            src.extend(_pieces(source[a:b]))
            tgt.extend(_pieces(target[x:y]))
            a, x = unit["end"], unit["right"]
            first, second = _pair(source[b:a], target[y:x], unit.get("baseline"), unit.get("refs", ()), unit.get("human", False))
            src.extend(first)
            tgt.extend(second)
        return cls(source, target, tuple(src) + _pieces(source[a:]), tuple(tgt) + _pieces(target[x:]))


def _cut(parts, at):
    for i, p in enumerate(parts):
        if not at:
            return parts[:i], parts[i:]
        if at < len(p.text):
            return parts[:i] + (p._replace(text=p.text[:at]),), (p._replace(text=p.text[at:], offset=p.offset + at),) + parts[i + 1:]
        at -= len(p.text)
    if at:
        raise ValueError("offset outside manuscript")
    return parts, ()


def _ranges(parts):
    pos = 0
    for p in parts:
        if not p.text.isspace():
            yield pos, pos + len(p.text), p
        pos += len(p.text)


def _bind(parts, patches):
    if not patches:
        return parts
    if len(patches) == 1:
        a, b, new = patches[0]
        return _cut(parts, a)[0] + new + _cut(parts, b)[1]
    # Batch adoptions have endpoints at existing piece boundaries.
    output, pos, i = [], 0, 0
    for a, b, new in sorted(patches, key=lambda x: x[0]):
        while pos < b:
            if pos < a:
                output.append(parts[i])
            pos += len(parts[i].text)
            i += 1
        output.extend(new)
    return tuple(output) + parts[i:]


def _recover(doc, side, touched=None, lost=()):
    name = "src" if side == "source" else "tgt"
    text, parts = getattr(doc, side), getattr(doc, name)
    missing = dict(getattr(doc, "removed_" + name))
    missing.update(lost)
    if touched is None:
        if not any(not p.owners and p.text.strip() for p in parts):
            return doc, []
        live = {k for p in parts for k in p.owners}
        missing = {k: v for k, v in missing.items() if k not in live}
        other = doc.tgt if name == "src" else doc.src
        for p in other:
            for k in p.owners:
                if k not in live:
                    missing.setdefault(k, getattr(k, side))
    if not missing:
        return doc, []
    by_text = {}
    for key, line in missing.items():
        for candidate in {line, getattr(key, side)}:
            by_text.setdefault(candidate, []).append(key)
    matches, ambiguous = {}, []
    a, b = touched if touched and not lost else (0, len(text))
    for lo, hi in _rows(text[a:b]):
        x, y = a + lo, a + hi
        keys = by_text.get(text[x:y])
        if not keys:
            continue
        group = _cut(_cut(parts, x)[1], y - x)[0]
        if any(p.owners for p in group):
            continue
        if len(keys) != 1 or keys[0] in matches:
            ambiguous.append((x, y))
        else:
            matches[keys[0]] = (x, y, _pieces(text[x:y], (keys[0],), True))
    if ambiguous:
        return replace(doc, **{"removed_" + name: tuple(missing.items())}), ambiguous
    for k in matches:
        missing.pop(k)
    return replace(doc, **{name: _bind(parts, list(matches.values())), "removed_" + name: tuple(missing.items())}), []


def edit(doc, side, start=None, end=None, text=None):
    """A list of dicts is one history step; coordinates follow the preceding splice."""
    if not isinstance(side, str):
        for splice in side:
            doc = edit(doc, **splice)
        return doc
    if side not in ("source", "target") or not 0 <= start <= end <= len(getattr(doc, side)):
        raise ValueError("invalid edit")
    name = "src" if side == "source" else "tgt"
    old = getattr(doc, side)
    left, tail = _cut(getattr(doc, name), start)
    deleted, right = _cut(tail, end - start)
    lost = dict.fromkeys(k for p in deleted for k in p.owners)
    if lost:
        for seq in (reversed(left), right):
            for p in seq:
                if not lost:
                    break
                for key in p.owners:
                    lost.pop(key, None)
    a = old.rfind("\n", 0, start) + 1
    b = old.find("\n", end)
    b = len(old) if b < 0 else b
    for lo, _, part in _ranges(deleted):
        for key in part.owners:
            if key in lost:
                lost[key] = old[old.rfind("\n", 0, start + lo) + 1:b].partition("\n")[0].strip()
    mixed = bool(lost) and any((not p.owners or p.mixed) and p.text.strip() for p in deleted)
    # Separate the touched line from untouched pieces on both sides.
    i = next((k + 1 for k in range(len(left) - 1, -1, -1) if "\n" in left[k].text), 0)
    j = next((k for k, p in enumerate(right) if "\n" in p.text), len(right))
    left, lhs = left[:i], left[i:]
    rhs, right = right[:j], right[j:]
    l = next((p for p in reversed(lhs) if p.text.strip()), None)
    r = next((p for p in rhs if p.text.strip()), None)
    added = []
    lines = text.split("\n")
    for index, line in enumerate(lines):
        if index:
            added.append(Piece("\n"))
        choices = [p for p in (l if not added else None, r if index == len(lines) - 1 else None) if p]
        donor = next((p for p in choices if not p.owners), choices[0] if choices else None)
        keys = tuple(dict.fromkeys((*lost, *(donor.owners if donor else ()))))
        added.extend(_pieces(line, keys, False, mixed or bool(donor and donor.mixed)))
    if lost and any(text.strip() in (v, getattr(k, side)) for k, v in getattr(doc, "removed_" + name)):
        added = _pieces(text)
    combined = list(lhs) + list(added) + list(rhs)
    before, after = any(p.original for p in lhs), any(p.original for p in rhs)
    if "\n" in text and before != after:
        for n in (range(len(combined)) if after else reversed(range(len(combined)))):
            if "\n" in combined[n].text:
                break
            combined[n] = combined[n]._replace(owners=(), mixed=False)
    for part in combined:
        for key in part.owners:
            lost.pop(key, None)
    new = replace(doc, **{side: old[:start] + text + old[end:], name: left + tuple(combined) + right})
    return _recover(new, side, (a, b + len(text) - (end - start)), lost)[0]


Slot = NamedTuple("Slot", [("start", int), ("end", int), ("at", int)])


class Notice(NamedTuple):
    kind: str
    first: int
    last: int

    @property
    def message(self):
        lines = str(self.first) if self.first == self.last else f"{self.first}–{self.last}"
        return f"第 {lines} 行：" + {
            "align": "请先确认原文和译文的对应位置。", "mixed": "混有未译内容，请选中重译。",
            "manual": "按你写的译文处理，请核对。", "order": "请按原文顺序移动译文。",
            "rewrite": "原文已改写，译文还是旧的，要重译请选中。",
            "ambiguous": "请补全或删去对应译文。", "mismatch": "段落不对应，请手动对齐。",
            "blocked": "没有安全落点，请选中相邻段一起重译。"}[self.kind]


Plan = NamedTuple("Plan", [("document", Document), ("pending", list[Slot]), ("notices", list[Notice]), ("done", list[dict])])


def _paragraphs(text):
    if not re.search(r"\n[^\S\n]*\n", text):
        return _rows(text)
    return [m.span() for m in re.finditer(r"[^\r\n]+(?:\r?\n(?![^\S\n]*\n)[^\r\n]+)*", text) if m[0].strip()]


@dataclass(slots=True)
class _Block:
    start: int
    end: int
    keys: dict
    left: int = 0
    right: int = 0
    changed: bool = False
    vacant: bool = False
    cleared: bool = False


def _blocks(doc, warn):
    live = {k for p in doc.src for k in p.owners}
    targets, manual, blocks = {}, [], []
    for x, y, p in _ranges(doc.tgt):
        if not p.owners:
            manual.append((x, y))
        for k in p.owners:
            span = targets.setdefault(k, [x, y, True])
            span[1], span[2] = y, span[2] and p.original
    revised = {k for k, (_, _, original) in targets.items() if not original and k not in live}
    if revised:
        manual.extend((x, y) for x, y, p in _ranges(doc.tgt)
                      if live.isdisjoint(p.owners) and not revised.isdisjoint(p.owners))
        manual.sort()
    high, seen = -1, set()
    originals, rewritten = set(), {}
    for a, b, p in _ranges(doc.src):
        keys = {k: (a, b) for k in p.owners if k in targets}
        prev = blocks[-1] if blocks else None
        if not keys:
            if not prev or prev.keys:
                prev = _Block(a, b, {})
                blocks.append(prev)
            prev.end = b
            prev.cleared |= bool(p.owners)
            prev.vacant |= not p.owners
            continue
        line = doc.source.rfind("\n", 0, a) + 1
        if p.original:
            originals.add(line)
        else:
            rewritten[line] = b
        changed = not p.original or p.mixed
        for k in keys:
            if k not in seen:
                if targets[k][0] < high:
                    warn(a, b, "order")
                    changed = True
                high = max(high, targets[k][0])
                seen.add(k)
        if p.mixed:
            warn(a, b, "mixed")
        key = next(iter(keys))
        x, y, _ = targets[key]
        if len(keys) > 1:
            x, y = min(targets[k][0] for k in keys), max(targets[k][1] for k in keys)
        if prev and prev.keys and (key.unit is next(iter(prev.keys)).unit or x < prev.right and y > prev.left
                or x >= prev.right and "\n" in doc.source[prev.end:a] and "\n" not in doc.target[prev.right:x]):
            prev.end, prev.left, prev.right = b, min(x, prev.left), max(y, prev.right)
            prev.keys.update(keys)
            prev.changed |= changed
        else:
            blocks.append(_Block(a, b, keys, x, y, changed))
    for a, b in rewritten.items():
        if a not in originals:
            warn(a, b, "rewrite")
    # A single translation spanning a gap belongs to its first block.
    for i, gap in enumerate(blocks[1:-1], 1):
        if not gap.keys:
            left, right = blocks[i - 1], blocks[i + 1]
            if left.right == right.left and "\n" in doc.source[left.end:right.start]:
                left.right, left.changed = right.right, True
                left.keys.update(right.keys)
    return blocks, targets, manual


def _done(block, targets, s, t, warn):
    a, b, keys = block.start, block.end, block.keys
    first = next(iter(keys))
    unit = first.unit
    raw = unit.source
    lo = a - (len(raw) - len(raw.lstrip()))
    if lo >= 0 and raw.strip() == s[a:b] and s.startswith(raw, lo):
        a, b = lo, lo + len(raw)
    text = t[block.left:block.right]
    full = s[a:b] == raw
    row = dict(start=a, end=b, origin="machine", target=text)
    if full and not block.changed and not unit.human and text == unit.target.strip() and all(targets[k][2] and k.unit is unit for k in keys):
        if unit.refs:
            row["refs"] = list(unit.refs)
        return row
    units = list(dict.fromkeys(k.unit for k in keys))
    counts = len(_rows(s[a:b])), len(_rows(text))
    if counts != unit.lines and (counts[0] != counts[1] or unit.lines[0] != unit.lines[1]):
        warn(a, b, "mismatch")
    if block.changed or len(units) > 1 or unit.human or any(not targets[k][2] for k in keys) or (full and text != unit.target.strip()) or counts[0] != counts[1]:
        row["origin"] = "human"
        base = unit.baseline if full or len(units) == 1 and len(keys) == unit.lines[0] else None
        if not base and all(k.baseline is not None for k in keys):
            base = first.baseline
            stop = keys[first][1]
            for k in list(keys)[1:]:
                start, end = keys[k]
                base += (s[stop:start] if start >= stop else "\n") + k.baseline
                stop = end
        if base:
            row["baseline"] = base
    refs = []
    for u in units:
        for ref in u.refs:
            if ref not in refs:
                refs.append(ref)
    if refs:
        row["refs"] = refs
    return row


def plan(doc: Document) -> Plan:
    s, t = doc.source, doc.target
    if doc.uncertain:
        doc = Document.reopen(s, t)
        if doc.uncertain:
            return Plan(doc, [], [Notice("align", 1, s.count("\n") + 1)], [])
    notices, pending, done = [], [], []
    breaks = None
    def warn(a, b, kind):
        nonlocal breaks
        if breaks is None:
            breaks = [m.start() for m in re.finditer("\n", s)]
        start = bisect_left(breaks, a) + 1
        if kind == "rewrite" and notices and notices[-1].kind == kind and notices[-1].last + 1 == start:
            start = notices.pop().first
        notices.append(Notice(kind, start, bisect_left(breaks, max(a, b - 1)) + 1))

    for side in ("source", "target"):
        doc, ambiguous = _recover(doc, side)
        if ambiguous:
            for lo, hi in ambiguous if side == "source" else [(0, len(s))]:
                warn(lo, hi, "ambiguous")
            return Plan(doc, [], notices, [])
    blocks, targets, manual = _blocks(doc, warn)
    used = set()
    patches, translations = [], []
    for i, block in enumerate(blocks):
        a, b = block.start, block.end
        prev = blocks[i - 1] if i else None
        nxt = blocks[i + 1] if i + 1 < len(blocks) else None
        if block.keys:
            if used.isdisjoint(block.keys):
                done.append(_done(block, targets, s, t, warn))
                used.update(block.keys)
            else:
                done.append(dict(start=a, end=b, origin="human"))
            continue
        lo, hi = prev.right if prev else 0, nxt.left if nxt else len(t)
        if lo > hi or (prev and nxt and "\n" in s[prev.end:nxt.start] and "\n" not in t[lo:hi]):
            warn(a, b, "blocked")
            continue
        fills = manual[bisect_left(manual, (lo,)):bisect_left(manual, (hi,))]
        if fills:
            x, y = fills[0][0], fills[-1][1]
            source, written = _paragraphs(s[a:b]), _paragraphs(t[x:y])
            if (block.cleared and block.vacant and len(written) < len(source)
                    or any(t[r:l].strip() for (_, r), (l, _) in zip(fills, fills[1:]))):
                warn(a, b, "ambiguous")
                continue
            if len(written) > len(source):
                written, source = [(0, y - x)], [(0, b - a)]
            for (u, v), (l, r) in zip(source, written):
                first, second = _pair(s[a + u:a + v], t[x + l:x + r], human=True)
                patches.append((a + u, a + v, first))
                translations.append((x + l, x + r, second))
            continue
        at = max(lo, t.rfind("\n", 0, hi) + 1) if nxt else hi
        if not t[lo:hi].strip() and nxt and "\n" in s[b:nxt.start]:
            sep = "\n\n" if "\n\n" in s[b:nxt.start] else "\n"
            if t[lo:at].endswith(sep) and (not prev or "\n" in t[lo:at - len(sep)]):
                at -= len(sep)
        elif t[at:hi].strip():
            at = hi
        line = s.rfind("\n", 0, a) + 1
        pending.append(Slot(max(line, prev.end) if prev else 0, b if nxt else len(s), at))
    if patches:
        spans = sorted((a, b) for a, b, _ in translations)
        if any(b > c for (_, b), (c, _) in zip(spans, spans[1:])):
            warn(0, len(s), "ambiguous")
            return Plan(doc, [], notices, done)
        paired = replace(doc, src=_bind(doc.src, patches), tgt=_bind(doc.tgt, translations))
        notices = []
        for a, b, _ in patches:
            warn(a, b, "manual")
        if len(blocks) == 1 and patches[-1][1] == blocks[0].end:
            return Plan(paired, [], notices, [dict(start=a, end=b, target=t[x:y], origin="human")
                        for (a, b, _), (x, y, _) in zip(patches, translations)])
        result = plan(paired)
        return result._replace(notices=notices + result.notices)
    return Plan(doc, pending, notices, done)


def mark(result: Plan, request) -> Document:
    if request is None:
        raise ValueError("missing request identity")
    slots = iter(result.pending)
    slot = next(slots, None)
    parts, pos = [], 0
    for part in result.document.src:
        if slot and pos >= slot.end:
            slot = next(slots, None)
        if slot and slot.start <= pos < slot.end:
            part = part._replace(request=request, offset=pos)
        parts.append(part)
        pos += len(part.text)
    return replace(result.document, src=tuple(parts))


def land(doc: Document, request, sent: str, start: int, end: int, text: str, refs=()) -> Document | None:
    """Check the live slot after composition ends. A stale answer returns None."""
    if request is None or not 0 <= start < end <= len(sent):
        return None
    pos, offset = 0, start
    for part in doc.src:
        if offset == start and part.request == request and part.offset <= start < part.offset + len(part.text):
            a = pos + start - part.offset
            offset = part.offset + len(part.text)
        elif offset > start:
            if part.request != request or part.offset != offset:
                return None
            offset += len(part.text)
        if offset >= end:
            break
        pos += len(part.text)
    else:
        return None
    b = a + end - start
    if doc.source[a:b] != sent[start:end]:
        return None
    result = plan(doc)
    for slot in result.pending:
        if slot.start <= a < b <= slot.end and text.strip():
            raw = doc.source[a:b]
            x = slot.at
            # Finish a hard-cut line before any separator left by an earlier unit.
            if a and not doc.source[a - 1].isspace() and not raw[0].isspace():
                x = len(doc.target[:x].rstrip("\r\n"))
            left = doc.target[doc.target.rfind("\n", 0, x) + 1:x].strip()
            right = doc.target[x:].split("\n", 1)[0].strip()
            prefix = raw[:len(raw) - len(raw.lstrip())]
            suffix = raw[len(raw.rstrip()):]
            if left and "\n" not in prefix:
                before = doc.source[:a]
                sep = before[len(before.rstrip()):]
                if "\n" in sep:
                    prefix = sep + prefix
            if right and "\n" not in suffix:
                after = doc.source[b:]
                sep = after[:len(after) - len(after.lstrip())]
                if "\n" in sep or "\n" in doc.source[b:slot.end]:
                    suffix += "\n\n" if "\n\n" in sep + doc.source[b:slot.end] else "\n"
            if suffix and doc.target.startswith(suffix, x):
                suffix = ""
            first, second = _pair(raw, text, refs=refs)
            new = _pieces(prefix) + second + _pieces(suffix)
            return replace(doc, src=_bind(doc.src, [(a, b, first)]),
                           target=doc.target[:x] + prefix + text + suffix + doc.target[x:],
                           tgt=_bind(doc.tgt, [(x, x, new)]))
    return None
