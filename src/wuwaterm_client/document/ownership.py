"""Immutable manuscript snapshots. All offsets are half-open Unicode scalar offsets.

Use Document.seed for known pairs, edit for either editor, plan on a press,
then keep the returned document (including recognized moves and manual fills).
Mark its pending ranges before sending. land returns the next snapshot or None
if the result is stale. Undo/redo just restores a previous snapshot.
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
    lines: tuple[int, int]


@dataclass(frozen=True, eq=False)
class Owner:
    unit: Unit
    source: str
    baseline: str | None


class Piece(NamedTuple):
    text: str
    owners: frozenset[Owner] = frozenset()
    original: bool = False
    mixed: bool = False
    request: object = None
    offset: int = 0


def _cut(parts, at):
    for i, part in enumerate(parts):
        if not at:
            return parts[:i], parts[i:]
        if at < len(part.text):
            return (parts[:i] + (part._replace(text=part.text[:at]),),
                    (part._replace(text=part.text[at:], offset=part.offset + at),) + parts[i+1:])
        at -= len(part.text)
    if at:
        raise ValueError("offset outside manuscript")
    return parts, ()


def _rows(text):
    return [(m.start(), m.end()) for m in re.finditer(r"[^\r\n]+", text) if m.group().strip()]


def _pieces(text, owners=(), original=False):
    return tuple(Piece(m[0], frozenset(owners) if m[0][0] not in "\r\n" else frozenset(), original)
                 for m in re.finditer(r"[^\r\n]+|[\r\n]+", text))


def _pair(source, target, baseline=None, refs=(), human=False):
    baseline = target if baseline is None and not human else baseline
    if (source.strip() and target.strip() and not re.search(r"[\r\n]", source + target)):
        unit = Unit(source, target, baseline, tuple(refs), human, (1, 1))
        key = frozenset((Owner(unit, source, baseline),))
        return (Piece(source, key, True),), (Piece(target, key, not human),)
    src, tgt, base = map(_rows, (source, target, baseline or ""))
    unit = Unit(source, target, baseline, tuple(refs), human, (len(src), len(tgt)))
    if not src or not tgt:
        raise ValueError("a pair needs text on both sides")
    if len(src) != len(tgt):
        owner = Owner(unit, source, unit.baseline)
        return _pieces(source, [owner], True), _pieces(target, [owner], not human)
    keys = [Owner(unit, source[a:b], unit.baseline[base[i][0]:base[i][1]] if len(base) == len(src) else None)
            for i, (a, b) in enumerate(src)]

    def tagged(text, rows, original):
        parts, pos = [], 0
        for key, (a, b) in zip(keys, rows):
            if pos < a:
                parts.append(Piece(text[pos:a]))
            parts.append(Piece(text[a:b], frozenset([key]), original))
            pos = b
        if pos < len(text):
            parts.append(Piece(text[pos:]))
        return tuple(parts)
    return tagged(source, src, True), tagged(target, tgt, not human)


@dataclass(frozen=True)
class Document:
    source: str
    target: str
    src: tuple[Piece, ...]
    tgt: tuple[Piece, ...]
    uncertain: bool = False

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
            for (a,b),(x,y) in zip(src,tgt)])

    @classmethod
    def seed(cls, source, target="", units=()):
        """Units are ordered dicts with start/end/left/right, optional baseline, refs, human."""
        src, tgt = [], []
        a = x = 0
        for unit in units:
            b, y = unit["start"], unit["left"]
            if not a <= b < unit["end"] <= len(source) or not x <= y < unit["right"] <= len(target):
                raise ValueError("invalid alignment")
            src.extend(_pieces(source[a:b]))
            tgt.extend(_pieces(target[x:y]))
            a, x = unit["end"], unit["right"]
            first, second = _pair(source[b:a], target[y:x], unit.get("baseline"),
                                  unit.get("refs", ()), unit.get("human", False))
            src.extend(first)
            tgt.extend(second)
        return cls(source, target, tuple(src) + _pieces(source[a:]), tuple(tgt) + _pieces(target[x:]))


def edit(doc: Document, side: str, start: int, end: int, text: str) -> Document:
    if side not in ("source", "target") or not 0 <= start <= end <= len(getattr(doc, side)):
        raise ValueError("invalid edit")
    name = "src" if side == "source" else "tgt"
    old = getattr(doc, side)
    left, tail = _cut(getattr(doc, name), start)
    deleted, right = _cut(tail, end-start)
    lost = {k for p in deleted for k in p.owners}
    if lost and text:
        for seq in (reversed(left), right):
            for p in seq:
                if not lost:
                    break
                lost.difference_update(p.owners)
    mixed = bool(lost) and any((not p.owners or p.mixed) and p.text.strip() for p in deleted)
    l = left[-1] if left and left[-1].text[-1] not in "\r\n" else None
    r = right[0] if right and right[0].text[0] not in "\r\n" else None
    added = []
    for m in re.finditer(r"[^\r\n]+|[\r\n]+", text):
        neighbors = [p for p in (l if not m.start() else None, r if m.end() == len(text) else None) if p]
        donor = next((p for p in neighbors if not p.owners), neighbors[0] if neighbors else None)
        keys = frozenset(lost) | (donor.owners if donor else frozenset())
        added.append(Piece(m[0], keys if m[0].strip() else frozenset(), False, mixed or bool(donor and donor.mixed)))
    if "\n" in text and l and r:
        i, j = len(left), 0
        while i and "\n" not in left[i-1].text:
            i -= 1
        while j < len(right) and "\n" not in right[j].text:
            j += 1
        before, after = any(p.original for p in left[i:]), any(p.original for p in right[:j])
        if before != after:
            def detach(p):
                return p._replace(owners=frozenset(), mixed=False)
            if after:
                left = left[:i] + tuple(map(detach, left[i:]))
            else:
                right = tuple(map(detach, right[:j])) + right[j:]
    return replace(doc, **{side: old[:start]+text+old[end:], name: left + tuple(added) + right})


class Slot(NamedTuple):
    start: int
    end: int
    at: int
    prefix: str
    suffix: str


class Plan(NamedTuple):
    document: Document
    pending: list[Slot]
    notices: list[str]
    done: list[dict]


def _ranges(parts):
    pos = 0
    for p in parts:
        end = pos + len(p.text)
        if p.text.strip():
            yield pos, end, p
        pos = end


def _put(parts, start, end, new):
    left, tail = _cut(parts, start)
    return left + new + _cut(tail, end-start)[1]


def _bind(parts, patches):
    """Replace metadata only. A hand-written manuscript can pair thousands of rows."""
    if not patches:
        return parts
    output, pos, i = [], 0, 0
    for start, end, replacement in sorted(patches, key=lambda item: item[0]):
        while i < len(parts) and pos + len(parts[i].text) <= start:
            output.append(parts[i])
            pos += len(parts[i].text)
            i += 1
        output.extend(replacement)
        while i < len(parts) and pos < end:
            pos += len(parts[i].text)
            i += 1
    return tuple(output) + parts[i:]


def _paragraphs(text):
    if not re.search(r"\n[ \t\r]*\n", text):
        return _rows(text)
    return [m.span() for m in re.finditer(r"[^\r\n]+(?:\r?\n(?![ \t]*\r?\n)[^\r\n]+)*", text) if m[0].strip()]


@dataclass(slots=True)
class _Block:
    """One contiguous source range: a translated group or a pending gap."""
    start: int
    end: int
    keys: set | frozenset
    left: int = 0
    right: int = 0
    changed: bool = False
    vacant: bool = False
    cleared: bool = False


def _blocks(doc, warn):
    """Index live destinations, then sweep the source in reading order."""
    s, t = doc.source, doc.target
    live = {k for p in doc.src for k in p.owners}
    targets, orphan, manual = {}, {}, []
    for x, y, p in _ranges(doc.tgt):
        if not p.owners:
            manual.append((x, y))
        for k in p.owners:
            if k not in live:
                orphan.setdefault(k.source, set()).add(k)
            span = targets.setdefault(k, [x, y, True])
            span[1] = y
            span[2] &= p.original

    for candidates in orphan.values():
        for k in candidates:
            x, y, original = targets[k]
            if not original:
                manual.append((x, y))
    manual.sort()
    # Group source runs by their active unit. Retain owner boundaries inside
    # each run so a cleared translation opens only its own gap.
    blocks = []
    live_targets = targets.keys()
    for a, b, p in _ranges(doc.src):
        key = next(iter(p.owners), None)
        keys = p.owners if len(p.owners) == 1 and key in targets else p.owners & live_targets
        if not keys:
            if blocks and not blocks[-1].keys:
                blocks[-1].end = b
                blocks[-1].cleared |= bool(p.owners)
                blocks[-1].vacant |= not p.owners
            else:
                blocks.append(_Block(a, b, frozenset(), vacant=not p.owners, cleared=bool(p.owners)))
            continue
        if len(keys) == 1:
            key, = keys
            x, y, _ = targets[key]
        else:
            x, y = min(targets[k][0] for k in keys), max(targets[k][1] for k in keys)
        prev = blocks[-1] if blocks else None
        if prev and prev.keys and ((len(keys) == len(prev.keys) == 1 and key.unit is next(iter(prev.keys)).unit)
                                  or ((len(keys) > 1 or len(prev.keys) > 1) and any(k.unit is j.unit for k in keys for j in prev.keys))
                                  or (x < prev.right and y > prev.left)
                                  or (x >= prev.right and "\n" in s[prev.end:a] and "\n" not in t[prev.right:x])):
            prev.end, prev.left, prev.right = b, min(x, prev.left), max(y, prev.right)
            if isinstance(prev.keys, frozenset):
                prev.keys = set(prev.keys)
            prev.keys.update(keys)
            prev.changed |= not p.original or p.mixed
        else:
            blocks.append(_Block(a, b, keys, x, y, not p.original or p.mixed))
        if p.mixed:
            warn(a, "混有未译原文，请选中这段重译。")

    return blocks, targets, orphan, manual


def plan(doc: Document) -> Plan:
    s, t = doc.source, doc.target
    if doc.uncertain:
        return Plan(doc, [], ["第 1 行：请先确认原文和译文的对应位置。"], [])
    notices, pending, done = [], [], []

    breaks = None

    def warn(at, reason):
        nonlocal breaks
        if breaks is None:
            breaks = [m.start() for m in re.finditer("\n", s)]
        line = bisect_left(breaks, at) + 1
        notices.append(f"第 {line} 行：{reason}")

    blocks, targets, orphan, manual = _blocks(doc, warn)
    used = set()
    source_patches, target_patches, adopted = [], [], []
    for i, block in enumerate(blocks):
        a, b, keys = block.start, block.end, block.keys
        x, y, changed = block.left, block.right, block.changed
        prev = blocks[i-1] if i else None
        nxt = blocks[i+1] if i+1 < len(blocks) else None
        if keys:
            if prev and prev.keys and x < prev.right:
                warn(a, "译文顺序不同，请移动译文。")
            if not keys.isdisjoint(used):
                done.append(dict(start=a, end=b, origin="human"))
                continue
            used.update(keys)
            first = next(iter(keys))
            unit = first.unit
            # A checked Core unit can own outer newlines. An untouched
            # replay must send those exact offsets, including a hard cut.
            raw = unit.source
            if len(raw) > b-a and raw.strip("\r\n") == s[a:b]:
                lo = a - (len(raw) - len(raw.lstrip("\r\n")))
                if lo >= (done[-1]["end"] if done else 0) and s.startswith(raw, lo):
                    a, b = lo, lo + len(raw)
            text = t[x:y]
            full = s[a:b] == unit.source
            if (full and not changed and not unit.human and text == unit.target and targets[first][2]
                    and (len(keys) == 1 or all(targets[k][2] and k.unit is unit for k in keys))):
                row = dict(start=a, end=b, origin="machine", target=text)
                if unit.refs:
                    row["refs"] = list(unit.refs)
                done.append(row)
                continue
            ordered = sorted(keys, key=lambda k: (targets[k][0], s.find(k.source, a, b)))
            units = list(dict.fromkeys(k.unit for k in ordered))
            counts = len(_rows(s[a:b])), len(_rows(text))
            if counts != unit.lines and (counts[0] != counts[1] or unit.lines[0] != unit.lines[1]):
                warn(a, "段落不对应，请对齐后重译。")
            human = (changed or len(units) > 1 or unit.human or any(not targets[k][2] for k in keys)
                     or (full and text != unit.target) or counts[0] != counts[1])
            row = dict(start=a, end=b, origin="human" if human else "machine", target=text)
            if human:
                base = unit.baseline if full or (len(units) == 1 and len(keys) == unit.lines[0]) else None
                if not base and all(k.baseline is not None for k in ordered):
                    base = ordered[0].baseline
                    for last, key in zip(ordered, ordered[1:]):
                        pos = s.find(last.source, a, b) + len(last.source)
                        stop = s.find(key.source, pos, b)
                        base += (s[pos:stop] if stop >= pos else "\n") + key.baseline
                if base:
                    row["baseline"] = base
            refs = []
            for u in units:
                for ref in u.refs:
                    if ref not in refs:
                        refs.append(ref)
            if refs:
                row["refs"] = refs
            done.append(row)
            continue
        lo, hi = prev.right if prev else 0, nxt.left if nxt else len(t)
        raw = s[a:b]
        if orphan:
            recovered = {}
            for lo_row, hi_row in _rows(raw):
                matches = orphan.get(raw[lo_row:hi_row])
                if not matches:
                    continue
                if len(matches) != 1 or next(iter(matches)) in recovered:
                    warn(a+lo_row, "有多个相同的原文，请手动对齐。")
                    break
                key, = matches
                recovered[key] = (a+lo_row, a+hi_row, _pieces(key.source, [key], True))
            else:
                if recovered:
                    source_patches.extend(recovered.values())
                    continue
            if recovered or any(raw[l:r] in orphan for l,r in _rows(raw)):
                continue
        if prev and nxt and prev.right == nxt.left and "\n" in s[prev.end:nxt.start]:
            # Two previously separate translations now share one line.
            # Keep that text on the first block only, never invent a split.
            if done and "target" in done[-1]:
                done[-1]["target"] = t[prev.left:nxt.right]
                done[-1]["origin"] = "human"
                used.update(nxt.keys)
        if lo > hi or (prev and nxt and "\n" in s[prev.end:nxt.start] and "\n" not in t[lo:hi]):
            warn(a, "没有安全的插入位置，请对齐后重译。")
            continue
        fills = manual[bisect_left(manual, (lo,)):bisect_left(manual, (hi,))]
        if fills:
            if any(t[r:l].strip() for (_, r), (l, _) in zip(fills, fills[1:])):
                warn(a, "手写译文之间有旧译文，请先对齐。")
                continue
            original = _paragraphs(raw)
            written = _paragraphs(t[fills[0][0]:fills[-1][1]])
            if block.cleared and block.vacant and len(written) < len(original):
                warn(a, "无法确定手写译文对应哪段，请补全或删去手写译文。")
                continue
            if len(written) > len(original):
                written = [(0, fills[-1][1]-fills[0][0])]
                original = [(0, b-a)]
            for (sa, sb), (ta, tb) in zip(original, written):
                l, r = fills[0][0]+ta, fills[0][0]+tb
                first, second = _pair(raw[sa:sb], t[l:r], human=True)
                source_patches.append((a+sa, a+sb, first))
                target_patches.append((l, r, second))
                adopted.append(a+sa)
            continue
        left = hi
        prefix = suffix = ""
        if left and not t[left-1].isspace() and (not prev or "\n" in s[prev.end:a] or t[lo:hi].strip()):
            prefix = "\n\n" if "\n\n" in s[max(0, a-2):a] else "\n"
        if nxt and "\n" in s[b:nxt.start] and not t[left:left+1].isspace():
            suffix = "\n\n" if "\n\n" in s[b:nxt.start] else "\n"
        if suffix and t[lo:hi].endswith(suffix) and (not prev or len(t[lo:hi]) > len(suffix)):
            left -= len(suffix)
            suffix = ""
        pending.append(Slot(a if prev else 0, b if nxt else len(s), left, prefix, suffix))
    if source_patches:
        # Moving text can make two gaps claim the same manual translation.
        spans = sorted((a, b) for a, b, _ in target_patches)
        if any(b > c for (_, b), (c, _) in zip(spans, spans[1:])):
            return Plan(doc, [], ["第 1 行：存在交叉对应，请先移动译文。"], done)
        paired = replace(doc, src=_bind(doc.src, source_patches), tgt=_bind(doc.tgt, target_patches))
        notices = []
        for pos in adopted:
            warn(pos, "按你写的译文处理，请核对。")
        # If this press paired the entire gap, the ranges are already the
        # projection. Avoid walking thousands of newly created units again.
        if (len(blocks) == 1 and target_patches and len(target_patches) == len(source_patches)
                and source_patches[-1][1] == blocks[0].end):
            rows = [dict(start=a, end=b, target=t[x:y], origin="human")
                    for (a, b, _), (x, y, _) in zip(source_patches, target_patches)]
            return Plan(paired, [], notices, rows)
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
    at = 0
    for p in doc.src:
        if p.request == request and p.offset <= start < p.offset + len(p.text):
            a = at + start - p.offset
            break
        at += len(p.text)
    else:
        return None
    b = a + end-start
    if doc.source[a:b] != sent[start:end]:
        return None
    offset = start
    for p in _cut(_cut(doc.src, a)[1], b-a)[0]:
        if p.request != request or p.offset != offset:
            return None
        offset += len(p.text)
    result = plan(doc)
    for slot in result.pending:
        if slot.start <= a < b <= slot.end and text.strip():
            x = slot.at
            raw = doc.source[a:b]
            prefix = slot.prefix + raw[:len(raw)-len(raw.lstrip())]
            suffix = raw[len(raw.rstrip()):] + slot.suffix
            first, second = _pair(raw, text, refs=refs)
            inserted = prefix + text + suffix
            return replace(result.document, src=_put(result.document.src, a, b, first),
                           target=doc.target[:x]+inserted+doc.target[x:],
                           tgt=_put(result.document.tgt, x, x, _pieces(prefix)+second+_pieces(suffix)))
    return None
