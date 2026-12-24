"""Immutable editor snapshots, with half-open Unicode scalar offsets (not UTF-16).

Seed known Core/TM pairs with Document.seed. Never serialize Document: save
export_alignments(doc), and leave alignments out when Document.reopen(source,
target) would pair the same way. None means the file format cannot hold the
pairs: save without them and tell the user 重开后请核对对应位置. Saving never
fails over alignment. Document.reopen treats imported pairs as machine; pass
confirmed=[(x, y)], the translation ranges the workfile marks as confirmed,
hand-protected or finished, to send those as human with their loaded text as
baseline (so only what the user changes later is claimed). Keep immutable
snapshots in the undo history.
Use Windows last_edit (raw offsets, not Qt contentsChange); on Web convert
UTF-16 boundaries by counting Unicode scalars in the prefix. Call edit with
one replacement or a list in application order. Queue checked results while
IME is composing. A whole composition is one replacement of its net change,
applied before landing queued results. Skip it only when that net change is
empty: a cancelled composition may not restore the selection it covered.
On Translate call plan, display notices, adopt plan.document, send done and
pending ranges. Before sending store mark(plan, unique_request_id). Both
adoptions replace the current snapshot without creating an undo step.
Pass land the latest snapshot, request ID, sent source, segment.start/end
(not core_start/core_end), unmodified segment.text without outer whitespace
(except the one space Core puts before a continuation on the same line)
and references. None invalidates the rest of this request. Never reuse an ID:
undo can restore old marks. Apply only the inserted target difference between
snapshots (includes indentation and line breaks), not just segment.text.
A landed write is an undo step where the client's automatic writes can be
undone; consecutive writes of one request join it. Suppress edit callbacks
during program writes and undo/redo. Never land drafts.
replace_pair writes one new translation over an existing one (retranslating a
selection), or one a person chose from memory or the panel (human=True). A
whole-manuscript retranslation replaces the target and seeds its
units. realign applies a user's hand-made alignment to the pairs that differ;
it changes which goes with which, never where the words came from.
"""
from __future__ import annotations
import re
from bisect import bisect_left, bisect_right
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


_NEWLINE = re.compile(r"\r\n|\r|\n")


def _rows(text):
    return [m.span() for m in re.finditer(r"\S(?:[^\r\n]*\S)?", text)]


def _keys(parts):
    """The owners found on one side."""
    return set().union(*[run.keys for run in parts.runs])


def _standing(records, other):
    """The cut lines whose owner is still on the other side; the rest can never be given back."""
    if not records:
        return []
    alive = _keys(other)
    return [r for r in records if any(not alive.isdisjoint(p.owners) for p in r[1])]


def _pieces(text, keys=(), original=False, mixed=False):
    return tuple(Piece(m[0]) if m[0].isspace() else Piece(m[0], keys, original, mixed)
                 for m in re.finditer(r"\S+|[^\S\r\n]+|[\r\n]+", text))


def _pair(source, target, baseline=None, refs=(), human=False, typed=False):
    """Pieces of one new unit. Only hand-written translation is not original."""
    baseline = target if baseline is None and not human else baseline
    if source.strip() and target.strip() and not re.search(r"[\r\n]", source + target):
        unit = Unit(source, target, baseline, tuple(refs), human, (1, 1))
        key = (Owner(unit, source.strip(), target.strip(), baseline),)
        if not re.search(r"\s", source + target):
            return (Piece(source, key, True),), (Piece(target, key, not typed),)
        return _pieces(source, key, True), _pieces(target, key, not typed)
    src, tgt, base = map(_rows, (source, target, baseline or ""))
    unit = Unit(source, target, baseline, tuple(refs), human, (len(src), len(tgt)))
    if not src or not tgt:
        raise ValueError("a pair needs text on both sides")
    if len(src) != len(tgt):
        key = (Owner(unit, source.strip(), target.strip(), baseline),)
        return _pieces(source, key, True), _pieces(target, key, not typed)
    first, second = [], []
    for i, ((a, b), (x, y)) in enumerate(zip(src, tgt)):
        key = (Owner(unit, source[a:b], target[x:y], baseline[slice(*base[i])] if len(base) == len(src) else None),)
        first.extend(_pieces(source[src[i - 1][1] if i else 0:b], key, True))
        second.extend(_pieces(target[tgt[i - 1][1] if i else 0:y], key, not typed))
    return tuple(first) + _pieces(source[b:]), tuple(second) + _pieces(target[y:])


def _same(p, q):
    return p.owners == q.owners and p.original == q.original and not p.mixed and not q.mixed


_BLOCK = 64


class _Run:
    """An immutable block of pieces, caching what whole-document passes ask of it."""
    __slots__ = ("items", "size", "_keys", "_loose", "_ranges")

    def __init__(self, items):
        self.items = items
        self.size = sum(len(p.text) for p in items)
        self._keys = self._loose = self._ranges = None

    @property
    def keys(self):
        if self._keys is None:
            self._keys = frozenset(k for p in self.items for k in p.owners)
        return self._keys

    @property
    def loose(self):
        """Whether visible text here has no owner."""
        if self._loose is None:
            self._loose = any(not p.owners and p.text.strip() for p in self.items)
        return self._loose

    @property
    def ranges(self):
        """([start, end, piece, after a line break], ends with one)."""
        if self._ranges is None:
            found, pos, broken = [], 0, False
            for p in self.items:
                end = pos + len(p.text)
                if not p.text.isspace():
                    if found and not broken and _same(found[-1][2], p):
                        found[-1] = (found[-1][0], end, p, found[-1][3])
                    else:
                        found.append((pos, end, p, broken))
                    broken = False
                elif "\n" in p.text or "\r" in p.text:
                    broken = True
                pos = end
            self._ranges = found, broken
        return self._ranges


class Parts:
    """Pieces kept in blocks: an edit rebuilds the blocks it touches and shares the rest."""
    __slots__ = ("runs", "size")

    def __init__(self, runs=()):
        self.runs = runs
        self.size = sum([run.size for run in runs])

    @classmethod
    def of(cls, items):
        if type(items) is cls:
            return items
        items = tuple(items)
        return cls(tuple(_Run(items[i:i + _BLOCK]) for i in range(0, len(items), _BLOCK)))

    def __iter__(self):
        for run in self.runs:
            yield from run.items

    def __reversed__(self):
        for run in reversed(self.runs):
            yield from reversed(run.items)

    def __eq__(self, other):
        return isinstance(other, Parts) and (self is other or tuple(self) == tuple(other))

    def __hash__(self):
        return hash(tuple(self))

    def __add__(self, other):
        left, right = self.runs, Parts.of(other).runs
        if left and right and len(left[-1].items) + len(right[0].items) <= _BLOCK:
            left, right = left[:-1], (_Run(left[-1].items + right[0].items),) + right[1:]
        return Parts(left + right)


@dataclass(frozen=True)
class Document:
    source: str
    target: str
    src: Parts
    tgt: Parts
    uncertain: bool = False
    # Paragraphs paired line by line on reopening; the first plan says so.
    by_line: bool = False
    removed_src: tuple = ()
    removed_tgt: tuple = ()

    def __post_init__(self):
        for name in ("src", "tgt"):
            object.__setattr__(self, name, Parts.of(getattr(self, name)))

    @classmethod
    def reopen(cls, source, target, alignments=None, confirmed=()):
        """``confirmed``: translation ranges a person approved before this session."""
        by_line = False
        if alignments:
            pairs = _spans(source, target, alignments)
        else:
            src, tgt = _paired(source, target)
            if len(tgt) > len(src):
                return replace(cls.seed(source, target), uncertain=True)
            pairs = [(a, b, x, y) for (a, b), (x, y) in zip(src, tgt)]
            # Blank lines cut the source and none the translation: line by line.
            by_line = bool(target.strip() and _BLANK.search(source) and not _BLANK.search(target)
                           and not any(re.search(r"[\r\n]", source[a:b]) for a, b in src))
        units = []
        for a, b, x, y in pairs:
            unit = dict(start=a, end=b, left=x, right=y)
            if any(l < y and x < r for l, r in confirmed):
                unit.update(human=True, baseline=target[x:y])
            units.append(unit)
        return replace(cls.seed(source, target, units), by_line=by_line)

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
            tgt.extend(_pieces(target[x:y], original=True))
            a, x = unit["end"], unit["right"]
            first, second = _pair(source[b:a], target[y:x], unit.get("baseline"), unit.get("refs", ()), unit.get("human", False))
            src.extend(first)
            tgt.extend(second)
        return cls(source, target, tuple(src) + _pieces(source[a:]), tuple(tgt) + _pieces(target[x:], original=True))


def _spans(source, target, alignments):
    """Aligned (a, b, x, y) rows with text on both sides."""
    for row in alignments:
        if row["target"]:
            a, b = row["source"]["start"], row["source"]["end"]
            x, y = row["target"]["start"], row["target"]["end"]
            if source[a:b].strip() and target[x:y].strip():
                yield a, b, x, y


def _split(items, at):
    for i, p in enumerate(items):
        if not at:
            return items[:i], items[i:]
        if at < len(p.text):
            return items[:i] + (p._replace(text=p.text[:at]),), (p._replace(text=p.text[at:], offset=p.offset + at),) + items[i + 1:]
        at -= len(p.text)
    return items, ()


def _cut(parts, at):
    runs = parts.runs
    for i, run in enumerate(runs):
        if at < run.size:
            if not at:
                return Parts(runs[:i]), Parts(runs[i:])
            head, tail = _split(run.items, at)
            return Parts(runs[:i] + (_Run(head),)), Parts((_Run(tail),) + runs[i + 1:])
        at -= run.size
    if at:
        raise ValueError("offset outside manuscript")
    return parts, Parts()


def _ranges(parts):
    """Visible stretches as (start, end, piece). The words of
    one line with the same ownership count as one."""
    pos, held, broken = 0, None, False
    for run in parts.runs:
        ranges, trailing = run.ranges
        for a, b, p, after_break in ranges:
            if held and not broken and not after_break and _same(held[2], p):
                held = (held[0], pos + b, p)
            else:
                if held:
                    yield held
                held = (pos + a, pos + b, p)
            broken = False
        broken = broken or trailing
        pos += run.size
    if held:
        yield held


def _bind(parts, patches):
    if not patches:
        return parts
    if len(patches) == 1:
        a, b, new = patches[0]
        return _cut(parts, a)[0] + new + _cut(parts, b)[1]
    # Batch adoptions have endpoints at existing piece boundaries.
    flat, output, pos, i = tuple(parts), [], 0, 0
    for a, b, new in sorted(patches, key=lambda x: x[0]):
        while pos < b:
            if pos < a:
                output.append(flat[i])
            pos += len(flat[i].text)
            i += 1
        output.extend(new)
    return Parts.of(tuple(output) + flat[i:])


def _line_span(pieces):
    """Characters up to the first line break met in ``pieces``."""
    total = 0
    for p in pieces:
        if _break(p.text):
            break
        total += len(p.text)
    return total


def _recover(doc, side, touched=None, lost=(), insertions=()):
    """Match whole lines in document order, retaining unowned runs inside a cut line."""
    name = "src" if side == "source" else "tgt"
    text, parts = getattr(doc, side), getattr(doc, name)
    other = doc.tgt if name == "src" else doc.src
    records = [*getattr(doc, "removed_" + name), *lost]
    if touched is not None and not records:
        return doc
    if touched is None and not any(run.loose for run in parts.runs):
        return doc
    records = _standing(records, other)
    kept = len(records)  # what follows is rebuilt each time, never remembered
    if touched is None:
        # Recover the originally written spelling after a character-at-a-time cut.
        seen = _keys(parts)
        known = {(value, key) for value, pieces in records for p in pieces for key in p.owners}
        for p in other:
            for key in p.owners:
                if key not in seen:
                    seen.add(key)
                    value = getattr(key, side)
                    if (value, key) not in known:
                        records.append((value, _pieces(value, (key,), True)))
    a, b = touched if touched and not lost else (0, len(text))
    spans = [(a + i, a + j) for i, j in _rows(text[a:b])]
    spans = list(insertions) + [span for span in spans if span not in insertions]
    available = {}
    for i in reversed(range(len(records))):
        available.setdefault(records[i][0], []).append(i)
    patches, used = [], set()
    for x, y in spans:
        queue = available.get(text[x:y])
        if not queue or any(x < r and l < y for l, r, _ in patches):
            continue
        if (x, y) not in insertions and any(p.owners for p in _cut(_cut(parts, x)[1], y - x)[0]):
            continue
        i = queue.pop()
        used.add(i)
        patches.append((x, y, tuple(Piece(p.text, p.owners, p.original, p.mixed) for p in records[i][1])))
    saved = tuple(record for i, record in enumerate(records[:kept]) if i not in used)
    return replace(doc, **{name: _bind(parts, patches), "removed_" + name: saved})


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
    a = max(old.rfind("\n", 0, start), old.rfind("\r", 0, start)) + 1
    b = min((i for i in (old.find("\n", end), old.find("\r", end)) if i >= 0), default=len(old))
    mixed = bool(lost) and any((not p.owners or p.mixed) and p.text.strip() for p in deleted)
    # Separate the touched line from untouched pieces on both sides.
    left, lhs = _cut(left, left.size - _line_span(reversed(left)))
    rhs, right = _cut(right, _line_span(right))
    lhs, rhs = tuple(lhs), tuple(rhs)
    l = next((p for p in reversed(lhs) if p.text.strip()), None)
    r = next((p for p in rhs if p.text.strip()), None)
    added, moved, at = [], [], start
    lines = re.split(f"({_NEWLINE.pattern})", text)
    other = doc.tgt if name == "src" else doc.src
    gone = {value for value, _ in _standing(getattr(doc, "removed_" + name), other)}
    for index, line in enumerate(lines):
        here, at = at, at + len(line)
        if index % 2:
            added.append(Piece(line))
            continue
        if line.strip() in gone:
            # A line that was cut earlier arrives as itself; recovery gives it its owners.
            added.extend(_pieces(line))
            moved.append((here + len(line) - len(line.lstrip()), here + len(line.rstrip())))
            continue
        choices = [p for p in (l if not added else None, r if index == len(lines) - 1 else None) if p]
        donor = next((p for p in choices if not p.owners), choices[0] if choices else None)
        keys = tuple(dict.fromkeys((*lost, *(donor.owners if donor else ()))))
        added.extend(_pieces(line, keys, False, mixed or bool(donor and donor.mixed)))
    combined = list(lhs) + list(added) + list(rhs)
    before, after = any(p.original for p in lhs), any(p.original for p in rhs)
    if len(lines) > 1 and before != after:
        for n in (range(len(combined)) if after else reversed(range(len(combined)))):
            if _break(combined[n].text):
                break
            combined[n] = combined[n]._replace(owners=(), mixed=False)
    # So that a cut line can come back as itself, remember it: each line removed
    # whole by a cut or a paste of cut lines (a rewrite replaces it instead), and
    # each that takes an owner with it.
    cut = all(not line.strip() or line.strip() in gone for line in lines[::2])
    vanished = [k for k in lost if not any(k in p.owners for p in combined)]
    records, original = [], getattr(doc, name)
    for lo, hi in _rows(old[a:b]):
        whole = cut and start <= a + lo and a + hi <= end
        if whole or vanished:
            group = _cut(_cut(original, a + lo)[1], hi - lo)[0]
            if any(p.owners if whole else any(k in vanished for k in p.owners) for p in group):
                records.append((old[a + lo:a + hi], tuple(group)))
    new = replace(doc, **{side: old[:start] + text + old[end:], name: left + tuple(combined) + right})
    return _recover(new, side, (a, b + len(text) - (end - start)), records, moved)


class Slot(NamedTuple):
    start: int
    end: int
    at: int
    before: tuple[int, int] | None
    after: tuple[int, int] | None


class Notice(NamedTuple):
    kind: str
    first: int
    last: int

    @property
    def message(self):
        lines = str(self.first) if self.first == self.last else f"{self.first}–{self.last}"
        return f"第 {lines} 行：" + {
            "align": "认不出哪段对哪段，请让译文段数不多于原文（用空行分段）后再按“翻译”。",
            "kept": "按现有译文处理，请核对。", "mixed": "混有未译内容，请选中重译。",
            "manual": "按你写的译文处理，请核对。", "order": "请按原文顺序移动译文。",
            "rewrite": "原文已改写，译文还是旧的，要重译请选中。",
            "ambiguous": "请补全或删去对应译文。", "mismatch": "两侧行数和翻译时不一样，请核对，要重译请选中。",
            "blocked": "没有安全落点，请选中相邻段一起重译。"}[self.kind]


Plan = NamedTuple("Plan", [("document", Document), ("pending", list[Slot]), ("notices", list[Notice]), ("done", list[dict])])


# A line with nothing but spaces; CRLF is one break, never two.
_BLANK = re.compile(r"(?:\r\n|\r(?!\n)|\n)[^\S\r\n]*(?:\r\n|\r|\n)")


def _paragraphs(text):
    if not _BLANK.search(text):
        return _rows(text)
    line = r"[^\S\r\n]*\S[^\r\n]*"
    return [m.span() for m in re.finditer(rf"{line}(?:(?:{_NEWLINE.pattern}){line})*", text)]


def _paired(gap, written):
    """Cut a gap of the source and its hand-written translation the same way."""
    if not _BLANK.search(gap):
        return _rows(gap), _rows(written)
    source = _paragraphs(gap)
    if (_BLANK.search(written)
            or all(not re.search(r"[\r\n]", gap[a:b]) for a, b in source)):
        return source, _paragraphs(written)
    # Paragraphs of several lines: a translation without a blank line is one of them.
    rows = _rows(written)
    return source, [(rows[0][0], rows[-1][1])] if rows else []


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


def _gather(spans, more):
    """Each owner keeps where it first starts and where it last ends."""
    for key, (a, b) in more.items():
        spans[key] = (spans[key][0] if key in spans else a, b)


def _blocks(doc, warn):
    layout = doc.source.replace("\r", "\n")
    live = _keys(doc.src)
    targets, manual, blocks = {}, [], []
    # Owners whose translation is read again after another's: part of it moved.
    last, split = (), set()
    for x, y, p in _ranges(doc.tgt):
        if not p.owners:
            manual.append((x, y, not p.original))
        for k in p.owners:
            if k in targets and k not in last:
                split.add(k)
            span = targets.setdefault(k, [x, y, True])
            span[1], span[2] = y, span[2] and p.original
        if not live.isdisjoint(p.owners):
            last = p.owners
    revised = {k for k, (_, _, original) in targets.items() if not original and k not in live}
    if revised:
        manual.extend((x, y, not p.original) for x, y, p in _ranges(doc.tgt)
                      if live.isdisjoint(p.owners) and not revised.isdisjoint(p.owners))
        manual.sort()
    high, seen, before = -1, set(), {}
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
        line = layout.rfind("\n", 0, a) + 1
        if p.original:
            originals.add(line)
        else:
            rewritten[line] = b
        changed = not p.original or p.mixed
        for k in keys:
            if k not in seen:
                if targets[k][0] < high or k in split:
                    warn(a, b, "order")
                    changed = True
                high = max(high, targets[k][0])
                seen.add(k)
            elif targets[k][0] < high and k not in before:
                # The same owner again, after one translated further down.
                warn(a, b, "order")
                changed = True
        before = keys
        if p.mixed:
            warn(a, b, "mixed")
        key = next(iter(keys))
        x, y, _ = targets[key]
        if len(keys) > 1:
            x, y = min(targets[k][0] for k in keys), max(targets[k][1] for k in keys)
        if prev and prev.keys and (key.unit is next(iter(prev.keys)).unit or x < prev.right and y > prev.left
                or x >= prev.right and "\n" in layout[prev.end:a] and not _break(doc.target[prev.right:x])):
            prev.end, prev.left, prev.right = b, min(x, prev.left), max(y, prev.right)
            _gather(prev.keys, keys)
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
            if left.right == right.left and "\n" in layout[left.end:right.start]:
                left.right, left.changed = right.right, True
                _gather(left.keys, right.keys)
    return blocks, targets, manual


def _alone(s, a, b):
    """Whether only blanks share the lines of s[a:b]. Looks no further than them:
    it is asked for every changed row."""
    while a and s[a - 1].isspace() and s[a - 1] not in "\r\n":
        a -= 1
    while b < len(s) and s[b].isspace() and s[b] not in "\r\n":
        b += 1
    return (not a or s[a - 1] in "\r\n") and (b == len(s) or s[b] in "\r\n")


def _done(block, targets, s, t, warn, floor):
    a, b, keys = block.start, block.end, block.keys
    first = next(iter(keys))
    unit = first.unit
    raw = unit.source
    lo = a - (len(raw) - len(raw.lstrip()))
    if lo >= floor and raw.strip() == s[a:b] and s.startswith(raw, lo):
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
    # The whole unit is still here, its source rewritten or not. A row sharing a
    # source line may be only a part of its unit, so units run together on one
    # line are compared only while their source is unchanged.
    whole = full or len(units) == 1 and len(keys) == unit.lines[0] and _alone(s, a, b)
    edited = any(not targets[k][2] for k in keys) or (whole and text != unit.target.strip())
    if edited or len(units) > 1 or any(u.human for u in units):
        row["origin"] = "human"
        base = unit.baseline if len(units) == 1 and whole else None
        if not base:
            base, stop = "", None
            for k, (start, end) in keys.items():
                if k.baseline is not None:
                    between = s[stop:start] if stop is not None and start >= stop else None
                    base += ("" if stop is None else between if between is not None and not between.strip() else "\n") + k.baseline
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


# The workfile's limits (manuscript.valid_alignments).
_MAX_ROWS, _MAX_ROW = 64, 2000


def _adopt_orphans(doc, rows, merged):
    """Put each translation whose source is gone into the translated row beside
    it: reopening reads text no row covers as the translation of a waiting line.
    False when no row can take it without taking a person's own words too."""
    live = _keys(doc.src)
    revised = {k for p in doc.tgt if not p.original for k in p.owners if k not in live}
    orphans, hand = [], []  # hand: text a person wrote that no row has claimed
    for x, y, p in _ranges(doc.tgt):
        if not doc.target[x:y].strip():
            continue
        if not p.owners or not revised.isdisjoint(p.owners):
            hand.append((x, y))
        elif live.isdisjoint(p.owners):
            orphans.append((x, y))
    for x, y in orphans:
        said = [row for row in rows if row[2] is not None]
        before = next((row for row in reversed(said) if row[2] < y), None)
        after = next((row for row in said if row[3] > x), None)
        if before and before[3] >= y:
            took = before
        elif before and not any(before[3] <= i and j <= x for i, j in hand):
            took, before[3] = before, y
        elif after and not any(y <= i and j <= after[2] for i, j in hand):
            took, after[2] = after, min(after[2], x)
        else:
            return False
        merged[id(took)] = took
    return True


def export_alignments(doc: Document):
    """Workfile rows in source order, or None when the format cannot hold them.

    Crossed pairs merge until their translations are in order, and adjacent
    pairs with matching line counts share a row (reopening pairs them line by
    line again). An untranslated row keeps only where it starts. Hand
    translations are paired first, as a press would.
    """
    built = _export(doc)
    if built is None:
        return None
    s, t = doc.source, doc.target

    def span(text, a, b):
        return dict(start=a, end=b, text=text[a:b])

    return [dict(source=span(s, a, b if x is not None else min(b, a + _MAX_ROW)),
                 target=None if x is None else span(t, x, y)) for a, b, x, y in built[0]]


def _export(doc):
    """The rows as [a, b, x, y] and, by id, those that are not one pair or a run
    of them: they hold a crossing, or they took in an orphaned translation."""
    if doc.uncertain:
        return None
    doc = plan(doc).document
    s, t = doc.source, doc.target
    rows, merged = [], {}  # x is None for an untranslated row
    crossed = []  # where the source is read out of its translation's order
    for block in _blocks(doc, lambda a, b, kind: kind == "order" and crossed.append(a))[0]:
        if not block.keys:
            rows.append([block.start, block.end, None, None])
            continue
        row = [block.start, block.end, block.left, block.right]
        while True:
            last = next((i for i in range(len(rows) - 1, -1, -1) if rows[i][2] is not None), None)
            if last is None or row[2] >= rows[last][3]:
                break
            if any(s[i:j].strip() for i, j, _, _ in rows[last + 1:]):
                return None  # merging would call the untranslated lines between translated
            a, _, x, y = rows[last]
            del rows[last:]
            row = [a, row[1], min(x, row[2]), max(y, row[3])]
            merged[id(row)] = row
        i = bisect_left(crossed, block.start)
        if i < len(crossed) and crossed[i] < block.end:  # lines of one unit changed places
            merged[id(row)] = row
        rows.append(row)

    if not _adopt_orphans(doc, rows, merged):
        return None

    def even(a, b, x, y):
        return len(_rows(s[a:b])) == len(_rows(t[x:y]))

    # Reopening cuts a row of equal line counts into lines and pairs them in
    # order, which such a row does not promise.
    if any(id(row) in merged and even(*row) and len(_rows(s[row[0]:row[1]])) > 1 for row in rows):
        return None

    # A row too long for the file that has equal line counts reads as its lines
    # in order, so cut it there; the joining below puts back what fits. A row that
    # fits stays whole: its ends are what reopening calls one translated stretch.
    lines = []
    for row in rows:
        a, b, x, y = row
        if x is None or id(row) in merged or max(b - a, y - x) <= _MAX_ROW or not even(*row):
            lines.append(row)
        else:
            lines.extend([a + i, a + j, x + k, x + m] for (i, j), (k, m) in zip(_rows(s[a:b]), _rows(t[x:y])))

    joined, open_ = [], False
    for row in lines:
        prev = joined[-1] if joined else None
        fits = row[2] is not None and even(*row)
        if (fits and open_ and not s[prev[1]:row[0]].strip() and not t[prev[3]:row[2]].strip()
                and row[1] - prev[0] <= _MAX_ROW and row[3] - prev[2] <= _MAX_ROW
                and even(prev[0], row[1], prev[2], row[3])):
            prev[1], prev[3] = row[1], row[3]
            if id(row) in merged:
                merged[id(prev)] = prev
        else:
            joined.append(row)
            open_ = fits
    if len(joined) > _MAX_ROWS:
        joined = [row for row in joined if row[2] is not None]
    if len(joined) > _MAX_ROWS or any(x is not None and max(b - a, y - x) > _MAX_ROW for a, b, x, y in joined):
        return None
    return joined, merged


def _said(doc):
    """For each non-blank translation line, the source lines it translates."""
    sources, targets = _rows(doc.source), _rows(doc.target)

    def rows_in(rows, a, b):
        i = max(bisect_right(rows, (a, len(doc.source) + len(doc.target))) - 1, 0)
        while i < len(rows) and rows[i][0] < b:
            if rows[i][1] > a:
                yield i
            i += 1

    owned = {}
    for a, b, p in _ranges(doc.src):
        for i in rows_in(sources, a, b):
            for k in p.owners:
                owned.setdefault(k, set()).add(i)
    said = [set() for _ in targets]
    for x, y, p in _ranges(doc.tgt):
        for j in rows_in(targets, x, y):
            for k in p.owners:
                said[j].update(owned.get(k, ()))
    return said


def inferable(doc: Document) -> bool:
    """Whether reopening without alignments would pair the translations the same way."""
    def trimmed(text, spans):
        return [(a + len(text[a:b]) - len(text[a:b].lstrip()), b - len(text[a:b]) + len(text[a:b].rstrip()))
                for a, b in spans]

    src, tgt = map(trimmed, (doc.source, doc.target), _paired(doc.source, doc.target))
    if len(tgt) > len(src):
        return False
    i, open_ = 0, False
    for block in _blocks(doc, lambda *_: None)[0]:
        if not block.keys:
            if open_ or i < len(tgt):
                return False
            continue
        if not open_ and (i >= len(tgt) or block.start != src[i][0] or block.left != tgt[i][0]):
            return False
        while i < len(tgt) and src[i][1] <= block.end and tgt[i][1] <= block.right:
            i += 1
        open_ = not i or block.end != src[i - 1][1] or block.right != tgt[i - 1][1]
    if open_ or i != len(tgt):
        return False
    # Line by line too: a unit's own lines can have changed places.
    inferred = _said(Document.reopen(doc.source, doc.target))
    return all(then and then <= now for then, now in zip(inferred, _said(doc)))


def untranslated_spans(doc: Document) -> list[tuple[int, int]]:
    """Source ranges that have no translation."""
    return [(block.start, block.end) for block in _blocks(doc, lambda *_: None)[0] if not block.keys]


def untranslated(doc: Document) -> bool:
    """Cheap enough for every keystroke: some source text has no translation left."""
    if any(run.loose for run in doc.src.runs):
        return True
    return not _keys(doc.src) <= _keys(doc.tgt)


def translation_of(doc: Document, a, b):
    """(x, y) holding the translation of exactly source [a, b), () when it has
    none, or None when [a, b) cuts a pair or other text sits inside that span:
    replacing it would lose that text."""
    inside, outside, pos = set(), set(), 0
    for p in doc.src:
        end = pos + len(p.text)
        if a < end and pos < b:
            inside.update(p.owners)
            # A boundary inside a piece cuts that pair too.
            if p.text[:max(0, a - pos)].strip() or p.text[b - pos:].strip():
                outside.update(p.owners)
        else:
            outside.update(p.owners)
        pos = end
    if inside & outside:
        return None
    spans, pos = [], 0
    for p in doc.tgt:
        end = pos + len(p.text)
        if p.text.strip():
            own = not inside.isdisjoint(p.owners)
            if own and not outside.isdisjoint(p.owners):
                return None
            spans.append((pos, end, own))
        pos = end
    found = [i for i, (_, _, own) in enumerate(spans) if own]
    if not found:
        return ()
    if not all(own for _, _, own in spans[found[0]:found[-1] + 1]):
        return None
    return spans[found[0]][0], spans[found[-1]][1]


def _seam(before, after):
    """What a space at the seam of two translations on one line becomes: one
    where a character beside it is ASCII, nothing between two that are not. A
    seam without one anywhere, a word cut in two, gets none."""
    return " " if before[-1].isascii() or after[0].isascii() else ""


def _spacing(before, text):
    """Core starts the translation of a continuation on one line with a space.
    It separates the two and is no part of the translation: the seam decides,
    and none is written where nothing or whitespace already stands ``before``."""
    if not text.startswith(" "):
        return "", text
    text = text[1:]
    return ("" if not before or before.isspace() else _seam(before, text)), text


def replace_pair(doc: Document, a, b, x, y, text, refs=(), human=False) -> Document:
    """Write ``text`` over the translation [x, y) as the new pair of source [a, b)."""
    lead, text = _spacing(doc.target[max(x - 1, 0):x], text)
    first, second = _pair(doc.source[a:b], text, refs=refs, human=human)
    return replace(doc, src=_bind(doc.src, [(a, b, first)]),
                   target=doc.target[:x] + lead + text + doc.target[y:],
                   tgt=_bind(doc.tgt, [(x, y, _pieces(lead) + second)]))


def realign(doc: Document, alignments) -> Document:
    """Apply a hand-made alignment: rebuild only the pairs that differ from what
    the document already holds. No text changes, and neither does its origin."""
    def trim(text, a, b):
        cut = text[a:b]
        return a + len(cut) - len(cut.lstrip()), b - len(cut) + len(cut.rstrip())

    quiet = lambda *_: None
    blocks, targets, _ = _blocks(doc, quiet)
    old = [(k, _done(k, targets, doc.source, doc.target, quiet, 0)) for k in blocks if k.keys]
    rows, merged = _export(doc) or ((), {})
    held = [tuple(row) for row in rows if row[2] is not None and id(row) not in merged]
    held += [(k.start, k.end, k.left, k.right) for k, _ in old]
    held = {(*trim(doc.source, a, b), *trim(doc.target, x, y)) for a, b, x, y in held}
    hand = [(x, y) for x, y, p in _ranges(doc.tgt) if not p.original]
    for a, b, x, y in _spans(doc.source, doc.target, alignments):
        a, b = trim(doc.source, a, b)
        x, y = trim(doc.target, x, y)
        if (a, b, x, y) in held:
            continue
        rows = [row for k, row in old if k.left < y and x < k.right]
        typed = any(left < y and x < right for left, right in hand)
        human = typed or any(row["origin"] == "human" for row in rows)
        # What the machine had, so that only what the user changed stays claimed.
        before = (row.get("baseline") if row["origin"] == "human" else row["target"] for row in rows)
        refs = tuple(dict.fromkeys(tuple(sorted(ref.items())) for row in rows for ref in row.get("refs", ())))
        first, second = _pair(doc.source[a:b], doc.target[x:y], "\n".join(v for v in before if v) or None,
                              tuple(map(dict, refs)), human, typed)
        doc = replace(doc, src=_bind(doc.src, [(a, b, first)]), tgt=_bind(doc.tgt, [(x, y, second)]))
    # The user has said what belongs to what: stop re-inferring it on every press.
    return replace(doc, uncertain=False) if alignments else doc


def _break(text, default=""):
    match = re.search(r"(\r\n|\r|\n)\1?", text)
    return match[0] if match else default


def plan(doc: Document) -> Plan:
    result = _plan(doc)
    ranges = [(r["start"], r["end"]) for r in result.done] + [(q.start, q.end) for q in result.pending]
    end = 0
    for a, b in sorted(ranges):
        if not end <= a < b <= len(doc.source):
            # A rule left a gap in the model: call no model and ask the user to look.
            return Plan(doc, [], [Notice("align", 1, doc.source.count("\n") + 1)], [])
        end = b
    return result


def _plan(doc):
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
            breaks = [m.start() for m in _NEWLINE.finditer(s)]
        start = bisect_left(breaks, a) + 1
        if kind == "rewrite" and notices and notices[-1].kind == kind and notices[-1].last + 1 == start:
            start = notices.pop().first
        notices.append(Notice(kind, start, bisect_left(breaks, max(a, b - 1)) + 1))

    for side in ("source", "target"):
        doc = _recover(doc, side)
    blocks, targets, manual = _blocks(doc, warn)
    used = set()
    patches, translations = [], []
    for i, block in enumerate(blocks):
        a, b = block.start, block.end
        prev = blocks[i - 1] if i else None
        nxt = blocks[i + 1] if i + 1 < len(blocks) else None
        if block.keys:
            if used.isdisjoint(block.keys):
                done.append(_done(block, targets, s, t, warn, max(done[-1]["end"] if done else 0, pending[-1].end if pending else 0)))
                used.update(block.keys)
            else:
                done.append(dict(start=a, end=b, origin="machine"))
            continue
        lo, hi = prev.right if prev else 0, nxt.left if nxt else len(t)
        if lo > hi or (prev and nxt and _break(s[prev.end:nxt.start]) and not _break(t[lo:hi])):
            warn(a, b, "blocked")
            continue
        fills = manual[bisect_left(manual, (lo,)):bisect_left(manual, (hi,))]
        if fills:
            x, y = fills[0][0], fills[-1][1]
            source, written = _paired(s[a:b], t[x:y])
            if (block.cleared and block.vacant and len(written) < len(source)
                    or any(t[r:l].strip() for (_, r, _), (l, _, _) in zip(fills, fills[1:]))):
                warn(a, b, "ambiguous")
                continue
            if len(written) > len(source):
                written, source = [(0, y - x)], [(0, b - a)]
            for (u, v), (l, r) in zip(source, written):
                typed = any(hand and i < x + r and x + l < j for i, j, hand in fills)
                first, second = _pair(s[a + u:a + v], t[x + l:x + r], human=typed, typed=typed)
                patches.append((a + u, a + v, first))
                translations.append((x + l, x + r, second))
            continue
        at = max(lo, t.rfind("\n", 0, hi) + 1, t.rfind("\r", 0, hi) + 1) if nxt else hi
        if not t[lo:hi].strip() and nxt and _break(s[b:nxt.start]):
            sep = _break(s[b:nxt.start])
            if t[lo:at].endswith(sep) and (not prev or _break(t[lo:at - len(sep)])):
                at -= len(sep)
        elif t[at:hi].strip():
            at = hi
        line = max(s.rfind("\n", 0, a), s.rfind("\r", 0, a)) + 1
        pending.append(Slot(max(line, done[-1]["end"] if done else prev.end) if prev else 0,
                            b if nxt else len(s), at, (prev.end, prev.right) if prev else None,
                            (nxt.start, nxt.left) if nxt else None))
    if patches:
        spans = sorted((a, b) for a, b, _ in translations)
        if any(b > c for (_, b), (c, _) in zip(spans, spans[1:])):
            warn(0, len(s), "ambiguous")
            return Plan(doc, [], notices, done)
        paired = replace(doc, src=_bind(doc.src, patches), tgt=_bind(doc.tgt, translations))
        notices = []
        for a, b, _ in patches:
            warn(a, b, "manual")
        result = plan(paired)
        return result._replace(notices=notices + result.notices)
    if doc.by_line:  # said once: the adopted document no longer carries it
        result = Plan(replace(doc, by_line=False), pending, notices, done)
        return result._replace(notices=notices + kept_notices(s, result))
    return Plan(doc, pending, notices, done)


def kept_notices(source, planned: Plan):
    """One notice for each stretch of lines that stays as already translated."""
    breaks = [m.start() for m in _NEWLINE.finditer(source)]
    stretches, open_ = [], False
    rows = [(row["start"], row["end"], True) for row in planned.done]
    for a, b, done in sorted(rows + [(slot.start, slot.end, False) for slot in planned.pending]):
        if done:
            last = bisect_left(breaks, b - 1) + 1
            if open_:
                stretches[-1][1] = last
            else:
                stretches.append([bisect_left(breaks, a) + 1, last])
        open_ = done
    return [Notice("kept", first, last) for first, last in stretches]


def mark(result: Plan, request) -> Document:
    if request is None:
        raise ValueError("missing request identity")
    slots, i = result.pending, 0
    runs, pos = [], 0
    for run in result.document.src.runs:
        while i < len(slots) and slots[i].end <= pos:
            i += 1
        if i == len(slots) or slots[i].start >= pos + run.size:
            runs.append(run)
            pos += run.size
            continue
        items = []
        for part in run.items:
            while i < len(slots) and pos >= slots[i].end:
                i += 1
            slot = slots[i] if i < len(slots) else None
            if slot and pos < slot.start < pos + len(part.text):
                # An indent can straddle the start of a slot; only its second half belongs to it.
                head, (part,) = _split((part,), slot.start - pos)
                items.extend(head)
                pos = slot.start
            if slot and slot.start <= pos < slot.end:
                part = Piece(part.text, part.owners, part.original, part.mixed, request, pos)
            items.append(part)
            pos += len(part.text)
        runs.append(_Run(tuple(items)))
    return replace(result.document, src=Parts(tuple(runs)))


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
    if doc.source[a:b] != sent[start:end] or not doc.source[a:b].strip():
        return None
    result = plan(doc)
    for slot in result.pending:
        if slot.start <= a < b <= slot.end and text.strip():
            raw = doc.source[a:b]
            x = slot.at
            before = doc.source[slot.before[0]:a] if slot.before else ""
            after = doc.source[b:slot.after[0]] if slot.after else ""
            continuation = slot.before and not _break(before)
            if continuation:
                x = slot.before[1]
            prefix = raw[:len(raw) - len(raw.lstrip())]
            suffix = raw[len(raw.rstrip()):]
            left = doc.target[max(doc.target.rfind("\n", 0, x), doc.target.rfind("\r", 0, x)) + 1:x]
            right = re.split(r"[\r\n]", doc.target[x:], 1)[0]
            if left.strip() and not continuation and not _break(prefix):
                prefix = _break(before, "\n") + prefix
            if right.strip() and not _break(suffix) and (not slot.after or _break(after)):
                suffix += _break(after, "\n")
            if suffix and doc.target.startswith(suffix, x):
                suffix = ""
            # An empty line at the landing spot is not yet a paragraph break:
            # add what the source has there and the translation lacks.
            if slot.before and not continuation:
                gap = doc.source[slot.before[0]:a + len(raw) - len(raw.lstrip())]
                have = _NEWLINE.findall(doc.target[slot.before[1]:x] + prefix)
                prefix = "".join(_NEWLINE.findall(gap[len(gap.rstrip()):])[len(have):2]) + prefix
            if slot.after:
                gap = doc.source[a + len(raw.rstrip()):slot.after[0]]
                have = _NEWLINE.findall(suffix + doc.target[x:slot.after[1]])
                suffix += "".join(_NEWLINE.findall(gap[:len(gap) - len(gap.lstrip())])[len(have):2])
            spaced = text.startswith(" ")  # Core's, on a continuation
            text = text.removeprefix(" ")
            # A space in the source, in the translation so far (the unit before,
            # or one since removed) or from Core makes this a spaced seam.
            if continuation and left.strip() and not _break(prefix):
                spaced = spaced or bool(prefix) or left[-1].isspace() or right[:1].isspace()
                spaced = spaced or any(c.isspace() for c in doc.source[max(a - 1, 0):a + 1])
                prefix = _seam(left.rstrip(), text) if spaced else ""
                if prefix and left[-1].isspace():
                    prefix = ""
                elif prefix and right[:1].isspace():
                    x, prefix, right = x + 1, "", right[1:]
            if right.strip() and not _break(suffix):
                spaced = bool(suffix) or any(c.isspace() for c in doc.source[b - 1:b + 1])
                suffix = _seam(text, right) if spaced and not right[:1].isspace() else ""
            first, second = _pair(raw, text, refs=refs)
            new = _pieces(prefix) + second + _pieces(suffix)
            return replace(doc, src=_bind(doc.src, [(a, b, first)]),
                           target=doc.target[:x] + prefix + text + suffix + doc.target[x:],
                           tgt=_bind(doc.tgt, [(x, x, new)]))
    return None
