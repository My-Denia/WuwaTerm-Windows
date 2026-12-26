"""Immutable editor snapshots, with half-open Unicode scalar offsets (not UTF-16).

Seed known Core/TM pairs with Document.seed. A file or crash draft carries a
Document as state.encode writes it; Document.reopen reads the texts of a file
without one and treats imported pairs as machine; pass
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
from functools import lru_cache
from bisect import bisect_left, bisect_right
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, replace
from itertools import chain, groupby, islice, takewhile
from operator import itemgetter
from typing import Any, NamedTuple

from .. import gc_pause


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


@dataclass(frozen=True, slots=True, eq=False)
class Stood:
    """How a target line read when taken as-is; ``kept`` is its approval or None."""
    text: str
    kept: object = None


class Piece(NamedTuple):
    text: str
    owners: tuple = ()
    original: bool = False
    mixed: bool = False
    request: object = None
    offset: int = 0
    stood: Stood | None = None


_NEWLINE = re.compile(r"\r\n|\r|\n")
_INK = re.compile(r"\S")


def _rows(text):
    return [m.span() for m in re.finditer(r"\S(?:[^\r\n]*\S)?", text)]


# A rewrite of many lines gives every one of them the same long owner list.
# These read such a list once, however many pieces hold it.
def _owner_lists(pieces):
    """Each distinct owner list of ``pieces`` once, in the order met."""
    return list({id(p.owners): p.owners for p in pieces if p.owners}.values())


_shared = ((), frozenset())  # the last long list and its set, for the blocks holding only it


def _keyset(lists):
    global _shared
    if len(lists) != 1 or len(lists[0]) <= _BLOCK:
        return frozenset().union(*lists)
    owners, keys = _shared
    if owners is not lists[0]:
        _shared = owners, keys = lists[0], frozenset(lists[0])
    return keys


def _keys(parts):
    """The owners found on one side."""
    if parts._keys is None:
        parts._keys = frozenset().union(*{id(keys): keys for keys in (run.keys for run in parts.runs)}.values())
    return parts._keys


def _multi(parts):
    """Owners appearing in more than one block of ``parts``."""
    if parts._multi is None:
        runs = parts.runs
        all_keys = _keys(parts)
        if sum(len(run.keys) for run in runs) == len(all_keys):
            parts._multi = frozenset()
        else:
            seen, multi = set(), set()
            for run in runs:
                rk = run.keys
                if rk:
                    if not seen.isdisjoint(rk):
                        multi.update(seen & rk)
                    seen.update(rk)
            parts._multi = frozenset(multi)
    return parts._multi


class _Cuts:
    """The cut lines of one side while splices of that side are applied: kept so
    that a splice costs what it cuts, not all that was cut before it."""

    def __init__(self, doc, side):
        self.name = "removed_src" if side == "source" else "removed_tgt"
        self.other = doc.tgt if side == "source" else doc.src  # unchanged by these splices
        self.alive = None
        self.held, self.numbers = {}, {}  # number -> record, in order; its text -> numbers
        self.count = 0
        self.looked = False  # every unowned line has been held against every cut one
        self.add(getattr(doc, self.name))

    def __contains__(self, value):
        return value in self.numbers

    def add(self, records):
        """Keep those whose owner is still on the other side; the rest can never be given back."""
        if records and self.alive is None:
            self.alive = _keys(self.other)
        for record in records:
            if any(not self.alive.isdisjoint(p.owners) for p in record[1]):
                self.held[self.count] = record
                self.numbers.setdefault(record[0], deque()).append(self.count)
                self.count += 1

    def take(self, value):
        """The earliest record that reads as ``value``."""
        numbers = self.numbers[value]
        record = self.held.pop(numbers.popleft())
        if not numbers:
            del self.numbers[value]
        return record


def _pieces(text, keys=(), original=False, mixed=False):
    return tuple(Piece(m[0]) if m[0].isspace() else Piece(m[0], keys, original, mixed)
                 for m in re.finditer(r"\S+|[^\S\r\n]+|[\r\n]+", text))


def _pair(source, target, baseline=None, refs=(), human=False, typed=False, drafted=False):
    """Pieces of one new unit. Only hand-written translation is not original.
    ``drafted``: the caller knows a model wrote ``baseline`` (``target`` when
    none is given). Without that the owners carry no draft to be written over."""
    baseline = target if baseline is None and not human else baseline
    if source.strip() and target.strip() and not re.search(r"[\r\n]", source + target):
        unit = Unit(source, target, baseline, tuple(refs), human, (1, 1))
        key = (Owner(unit, source.strip(), target.strip(), baseline if drafted else None),)
        if not re.search(r"\s", source + target):
            return (Piece(source, key, True),), (Piece(target, key, not typed),)
        return _pieces(source, key, True), _pieces(target, key, not typed)
    src, tgt, base = map(_rows, (source, target, baseline or ""))
    unit = Unit(source, target, baseline, tuple(refs), human, (len(src), len(tgt)))
    if not src or not tgt:
        raise ValueError("a pair needs text on both sides")
    if len(src) != len(tgt):
        key = (Owner(unit, source.strip(), target.strip(), baseline if drafted else None),)
        return _pieces(source, key, True), _pieces(target, key, not typed)
    first, second = [], []
    for i, ((a, b), (x, y)) in enumerate(zip(src, tgt)):
        said = baseline[slice(*base[i])] if drafted and len(base) == len(src) else None
        key = (Owner(unit, source[a:b], target[x:y], said),)
        first.extend(_pieces(source[src[i - 1][1] if i else 0:b], key, True))
        second.extend(_pieces(target[tgt[i - 1][1] if i else 0:y], key, not typed))
    return tuple(first) + _pieces(source[b:]), tuple(second) + _pieces(target[y:])


def _same(p, q):
    return ((p.owners is q.owners or p.owners == q.owners)
            and p.original == q.original and not p.mixed and not q.mixed
            and p.stood is q.stood)


_BLOCK = 256  # pieces: an English line is some twenty-five
_NEAR = 64  # pieces on either side of a splice that reach the next line


class _Run:
    """An immutable block of pieces, caching what whole-document passes ask of it."""
    __slots__ = ("items", "size", "_keys", "_loose", "_ranges", "_encoded", "_suspect", "_guarded", "_all_stood")

    def __init__(self, items):
        self.items = items
        self.size = sum(len(p.text) for p in items)
        self._keys = self._loose = self._ranges = self._encoded = self._suspect = self._guarded = self._all_stood = None

    @property
    def all_stood(self) -> bool:
        """Whether every non-blank piece here already carries a ``Stood`` mark."""
        if self._all_stood is None:
            self._all_stood = all(p.stood is not None or not p.text.strip() for p in self.items)
        return self._all_stood

    @property
    def guarded(self) -> bool:
        """Whether any piece here has a machine baseline or non-null stood."""
        if self._guarded is None:
            self._guarded = (
                any(k.baseline is not None for k in self.keys)
                or any(p.stood is not None and p.stood.kept is not None for p in self.items)
            )
        return self._guarded

    @property
    def keys(self):
        if self._keys is None:
            self._keys = _keyset(_owner_lists(self.items))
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

    @property
    def suspect(self):
        """Owners in this block that are not a single, unshared range matching
        ``owner.source`` inside this block."""
        if self._suspect is None:
            ranges, _ = self.ranges
            seen, bad, seen_lists = set(), set(), set()
            text = "".join(p.text for p in self.items)
            for a, b, p, _ in ranges:
                owners = p.owners
                if not owners:
                    continue
                if len(owners) == 1:
                    k = owners[0]
                    if k in seen:
                        bad.add(k)
                    else:
                        seen.add(k)
                        if b - a != len(k.source) or not text.startswith(k.source, a):
                            bad.add(k)
                elif id(owners) not in seen_lists:
                    seen_lists.add(id(owners))
                    bad.update(owners)
                    seen.update(owners)
            self._suspect = frozenset(bad)
        return self._suspect


class Parts:
    """Pieces kept in blocks: an edit rebuilds the blocks it touches and shares the rest."""
    __slots__ = ("runs", "size", "changed", "_keys", "_multi")

    def __init__(self, runs=()):
        self.runs = runs
        self.size = sum([run.size for run in runs])
        self.changed = None  # of the source side, once untranslated() has read it
        self._keys = self._multi = None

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
    # What is not paired yet is left so until paragraphs arrive: their numbers
    # differ, or agree only since some were taken out, as between a cut and its
    # paste. This session's own knowledge, never stored.
    held: bool = False
    # The translation nobody has given a source was all typed by hand, each
    # paragraph below the last: it answers the first paragraphs waiting there.
    # Never stored either: a file holds the pairs.
    typed: bool = False
    # Paragraphs came or went while the two sides did not agree: that they agree
    # since says nothing. Never stored.
    chance: bool = False
    # The units paired in order all the same, until a press has said so. Never stored.
    counted: frozenset = frozenset()
    # Another translation was written over all of the last one, and the source is
    # the same since. Never stored.
    renewed: bool = False

    def __post_init__(self):
        for name in ("src", "tgt"):
            object.__setattr__(self, name, Parts.of(getattr(self, name)))

    @classmethod
    def reopen(cls, source, target, alignments=None, confirmed=()):
        """By the alignments when there are any, else by the paragraphs, one to
        one. With fewer in the translation nothing says which are missing: ``plan``
        asks. ``confirmed``: translation ranges a person approved before this session."""
        by_line = False
        if alignments:
            pairs = _spans(source, target, alignments)
        else:
            src, tgt = _paired(source, target)
            if len(tgt) > len(src):
                return replace(cls.seed(source, target), uncertain=True)
            if len(tgt) < len(src):
                return cls.seed(source, target)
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
        """Units in document order: start/end/left/right and optional baseline,
        refs, human, and drafted: a model wrote it (see ``_pair``)."""
        src, tgt = [], []
        a = x = 0
        for unit in units:
            b, y = unit["start"], unit["left"]
            if not a <= b < unit["end"] <= len(source) or not x <= y < unit["right"] <= len(target):
                raise ValueError("invalid alignment")
            src.extend(_pieces(source[a:b]))
            tgt.extend(_pieces(target[x:y], original=True))
            a, x = unit["end"], unit["right"]
            first, second = _pair(source[b:a], target[y:x], unit.get("baseline"), unit.get("refs", ()),
                                  unit.get("human", False), drafted=unit.get("drafted", False))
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


def _standing(old, added):
    """Carry ``stood`` from ``old`` onto ``added`` at matching character offsets."""
    marks = tuple(old)
    if not any(p.stood is not None for p in marks):
        return added
    i, left, out = 0, 0, []
    for p in added:
        while i < len(marks) and left >= len(marks[i].text):
            left -= len(marks[i].text)
            i += 1
        left += len(p.text)
        out.append(p._replace(stood=marks[i].stood if i < len(marks) else None))
    return tuple(out)


def _bind(parts, patches, *, keep_stood=True):
    if len(patches) <= 8:  # cheaper than rebuilding every block
        for a, b, new in sorted(patches, key=itemgetter(0), reverse=True):
            head, rest = _cut(parts, a)
            old, tail = _cut(rest, b - a)
            parts = head + (_standing(old, new) if keep_stood else new) + tail
        return parts
    # Batch adoptions have endpoints at existing piece boundaries.
    flat, output, pos, i = tuple(parts), [], 0, 0
    for a, b, new in sorted(patches, key=lambda x: x[0]):
        old = []
        while pos < b:
            (output if pos < a else old).append(flat[i])
            pos += len(flat[i].text)
            i += 1
        output.extend(_standing(old, new) if keep_stood else new)
    return Parts.of(tuple(output) + flat[i:])


def _line_span(pieces):
    """Characters up to the first line break met in ``pieces``."""
    total = 0
    for p in pieces:
        if _break(p.text):
            break
        total += len(p.text)
    return total


def _beside(pieces, gap=""):
    """The first words met in ``pieces`` when at most one line break leads to
    them, counting those already in ``gap``."""
    for p in pieces:
        if p.text.strip():
            return p if len(_NEWLINE.findall(gap)) <= 1 else None
        gap += p.text
    return None


def _match(text, parts, spans, cuts, insertions=()):
    """Give each of ``spans`` that reads as a cut line the owners that line had.
    Only a span without owners takes them, or one that has just arrived
    (``insertions``)."""
    patches, starts = [], []
    for x, y in spans:
        value = text[x:y]
        if value not in cuts:
            continue
        i = bisect_left(starts, x)
        if i and patches[i - 1][1] > x or i < len(starts) and starts[i] < y:
            continue
        if (x, y) not in insertions and any(p.owners for p in _cut(_cut(parts, x)[1], y - x)[0]):
            continue
        starts.insert(i, x)
        patches.insert(i, (x, y, tuple(p._replace(request=None, offset=0) for p in cuts.take(value)[1])))
    return patches


def _lines_reading(text, value):
    """(start, end) of each line that is ``value`` and blanks."""
    at = text.find(value)
    while at >= 0:
        if _alone(text, at, at + len(value)):
            yield at, at + len(value)
        at = text.find(value, at + 1)


def _recover(doc, side):
    """Match whole lines in document order, retaining unowned runs inside a cut
    line, and recover the originally written spelling after a
    character-at-a-time cut: the pass a plan makes over a whole side."""
    name = "src" if side == "source" else "tgt"
    text, parts = getattr(doc, side), getattr(doc, name)
    other = doc.tgt if name == "src" else doc.src
    if not any(run.loose for run in parts.runs):
        return doc
    cuts = _Cuts(doc, side)
    kept = cuts.count  # what follows is rebuilt each time, never remembered
    seen = set(_keys(parts))
    known = {(value, key) for value, pieces in cuts.held.values()
             for owners in _owner_lists(pieces) for key in owners}
    spelled = []
    for owners in _owner_lists(other):
        for key in owners:
            if key not in seen:
                seen.add(key)
                value = getattr(key, side)
                if (value, key) not in known:
                    spelled.append((value, _pieces(value, (key,), True)))
    cuts.add(spelled)
    patches = _match(text, parts, _rows(text), cuts)
    saved = tuple(record for number, record in cuts.held.items() if number < kept)
    return replace(doc, **{name: _bind(parts, patches), cuts.name: saved})


def edit(doc, side, start=None, end=None, text=None, *, hand=False, whole=False):
    """A list of dicts is one history step; coordinates follow the preceding
    splice. One replacement is a list of one.

    Paragraphs that pair one to one before an edit moves them are paired first:
    afterwards their numbers say something else."""
    splices = (
        [dict(side=side, start=start, end=end, text=text, hand=hand, whole=whole)]
        if isinstance(side, str)
        else list(side)
    )
    return keeping(doc, _edit(doc, splices))


def _whole(text: str, start: int, end: int) -> bool:
    """Whether nothing of ``text`` is written outside ``[start, end)``."""
    return not text[:start].strip() and not text[end:].strip()


def _below(doc: Document, splice) -> bool:
    """Whether the one splice that left ``doc`` only added, below all else on that side."""
    return (
        splice["start"] == splice["end"]
        and not getattr(doc, splice["side"])[splice["start"] + len(splice["text"]):].strip()
    )


def _edit(doc, splices):
    now = _settled(doc) if any(q["side"] == "source" or _moves_lines(doc, q) for q in splices) else doc
    before = now
    gained = dict(source=0, target=0)
    one = splices[0] if len(splices) == 1 else None
    whole = any(q.get("whole") for q in splices)
    for name, group in groupby(splices, itemgetter("side")):
        group_list = list(group)
        if name in ("source", "target") and len(group_list) > 1:
            cuts = _Cuts(now, name)
            batched = _batch_splice(now, cuts, name, group_list)
            if batched is not None:
                now = batched
                continue
        cuts = None
        for splice in group_list:
            if cuts is None and name in ("source", "target"):
                cuts = _Cuts(now, name)
            prev = now
            if one is not None:
                whole = whole or _whole(getattr(now, name), splice["start"], splice["end"])
            now = _splice(now, cuts, splice["side"], splice["start"], splice["end"], splice["text"],
                          splice.get("rewrite", ""))
            gained[name] += _gain(getattr(prev, name), splice["start"], splice["end"], splice["text"])
        now = replace(now, **{cuts.name: tuple(cuts.held.values())})
    grown = any(n > 0 for n in gained.values())
    if any(gained.values()):
        chance = (
            not grown
            or (not whole and _loose(before) and (before.chance or one is None or not _below(now, one)))
        )
        now = replace(now, held=not grown, chance=chance)
    # A whole new translation is written for the source, or for one still to come; one older than a new source is not.
    translation = all(q["side"] == "target" for q in splices)
    if whole and (translation or doc.renewed):
        now = replace(now, chance=False, counted=frozenset())
    renewed = translation and (doc.renewed or (whole and bool(doc.target.strip())))
    if renewed != now.renewed:
        now = replace(now, renewed=renewed)
    if all(q["side"] == "source" for q in splices):
        return now
    typed = len(splices) == 1 and _typed(now, splices[0], gained["target"])
    return now if typed == now.typed else replace(now, typed=typed)


def _typed(doc, splice, gained):
    """``typed`` of ``doc`` after its one splice, which added ``gained`` paragraphs."""
    text, hand = splice["text"], bool(splice.get("hand"))
    if gained < 0 or (text.strip() and not hand):
        return False
    if not gained or not text.strip():
        return doc.typed
    above, rest = _cut(doc.tgt, splice["start"])
    if _loose_parts(_cut(rest, len(text))[1]):
        return False
    # Below what was typed it goes on with it; below translation that has its
    # source it starts anew, when nothing else has none.
    for p in reversed(above):
        if p.text.strip():
            return not _loose_parts(above) if p.owners else doc.typed
    return True


def _line_at(text, start, end):
    """The lines ``[start, end)`` stands on."""
    after = _NEWLINE.search(text, end)
    return max(text.rfind("\n", 0, start), text.rfind("\r", 0, start)) + 1, after.start() if after else len(text)


def _gain(text, start, end, inserted):
    """How many paragraphs a replacement adds: the lines beside it say whether what
    it touches stands alone."""
    a, b = _line_at(text, start, end)
    a, b = _line_at(text, max(a - 1, 0), min(b + 1, len(text)))
    count = _PARAGRAPH.findall if _BLANK.search(text) else _rows
    return len(count(text[a:start] + inserted + text[end:b])) - len(count(text[a:b]))


def _moves_lines(doc, splice):
    """Whether a splice takes whole lines of translation out, brings some, cuts
    one in two or starts one above others. Joining lines and typing on below do
    not count: that is how translation is written, and the paragraphs of an
    unfinished one can agree by chance."""
    a, b, text, hand, t = splice["start"], splice["end"], splice["text"], bool(splice.get("hand")), doc.target
    if b > len(t):
        return False  # placed in what a splice before it left, which has been asked already
    taken = t[a:b]
    if taken.strip():
        return not text.strip() and any(_alone(t, a + x, a + y) for x, y in _rows(taken))
    first, last = _line_at(t, a, b)
    below = _loose_parts(_cut(doc.tgt, b)[1])
    if not _break(text):
        return bool(text.strip()) and (below or not hand) and not t[first:last].strip()
    return (below or not hand) if text.strip() else bool(t[first:a].strip() and t[b:last].strip())


def _loose_parts(parts):
    return any(run.loose for run in parts.runs)


def _loose(doc):
    """Whether source and translation both have text nobody has given a pair."""
    return _loose_parts(doc.src) and _loose_parts(doc.tgt)


def unpaired(doc: Document) -> bool:
    """Whether source and translation both have text whose pair is missing: none
    was given, or it has been deleted. Cheap enough for every keystroke."""
    source, target = _keys(doc.src), _keys(doc.tgt)
    return all(any(run.loose for run in parts.runs) or not mine <= other
               for parts, mine, other in ((doc.src, source, target), (doc.tgt, target, source)))


def _settled(doc):
    """``doc`` with translation nobody has given a source paired where its
    paragraphs answer the waiting ones one to one."""
    if doc.held or not _loose(doc):
        return doc
    paired = _sound(doc, True, None).document
    return replace(paired, by_line=doc.by_line, held=_loose(paired))


def _slice_runs(parts: Parts, cuts: list[int]) -> list[tuple[Piece, ...]]:
    """Split ``parts`` at sorted non-decreasing scalar offsets in a single O(N) pass.

    Returns ``len(cuts) + 1`` tuples of pieces corresponding to the intervals between
    adjacent offsets ``0, cuts[0], cuts[1], ..., parts.size``.
    """
    out: list[list[Piece]] = [[] for _ in range(len(cuts) + 1)]
    seg_idx = 0
    n_cuts = len(cuts)
    pos = 0
    for run in parts.runs:
        run_end = pos + run.size
        while seg_idx < n_cuts and cuts[seg_idx] <= pos:
            seg_idx += 1
        if seg_idx >= n_cuts or run_end <= cuts[seg_idx]:
            out[seg_idx].extend(run.items)
            pos = run_end
            continue
        for p in run.items:
            p_text = p.text
            p_off = p.offset
            p_end = pos + len(p_text)
            while seg_idx < n_cuts and cuts[seg_idx] <= p_end:
                split_at = cuts[seg_idx] - pos
                if split_at > 0:
                    out[seg_idx].append(p._replace(text=p_text[:split_at], offset=p_off))
                    p_text = p_text[split_at:]
                    p_off += split_at
                    pos += split_at
                seg_idx += 1
            if p_text:
                out[seg_idx].append(p._replace(text=p_text, offset=p_off) if p_off != p.offset else p)
                pos = p_end
    return [tuple(bucket) for bucket in out]


def _batch_splice(doc: Document, cuts: _Cuts, side: str, group: list[dict[str, Any]]) -> Document | None:
    """Single-pass O(N) equivalent of sequential ``_splice`` for non-overlapping,
    distinct-line, single-line replacements with non-empty text.

    Returns ``None`` whenever any precondition is not met, letting ``_edit`` run
    the sequential ``_splice`` loop untouched.
    """
    if cuts.held or cuts.numbers:
        return None
    old = getattr(doc, side)
    old_len = len(old)
    # Normalize descending or ascending sequential coordinates to original offsets.
    normalized: list[tuple[int, int, str, int]] = []  # (orig_start, orig_end, text, app_order)
    desc_ok = True
    prev_start = old_len
    for idx, sp in enumerate(group):
        if sp.get("rewrite", ""):
            return None
        s, e, text = sp["start"], sp["end"], sp["text"]
        if not (0 <= s <= e <= prev_start) or not text.strip() or _NEWLINE.search(text):
            desc_ok = False
            break
        normalized.append((s, e, text, idx))
        prev_start = s
    if not desc_ok:
        normalized.clear()
        delta = 0
        prev_orig_end = 0
        for idx, sp in enumerate(group):
            if sp.get("rewrite", ""):
                return None
            s, e, text = sp["start"], sp["end"], sp["text"]
            orig_s, orig_e = s - delta, e - delta
            if not (prev_orig_end <= orig_s <= orig_e <= old_len) or not text.strip() or _NEWLINE.search(text):
                return None
            normalized.append((orig_s, orig_e, text, idx))
            delta += len(text) - (orig_e - orig_s)
            prev_orig_end = orig_e
    ordered = sorted(normalized, key=lambda item: item[0])
    # Require every splice to sit on a distinct non-blank line without line breaks.
    line_bounds: list[tuple[int, int]] = []
    prev_line_b = -1
    for orig_s, orig_e, _text, _idx in ordered:
        if _NEWLINE.search(old[orig_s:orig_e]):
            return None
        a = max(old.rfind("\n", 0, orig_s), old.rfind("\r", 0, orig_s)) + 1
        found = _NEWLINE.search(old, orig_e)
        b = found.start() if found else old_len
        if a <= prev_line_b or not old[a:b].strip():
            return None
        line_bounds.append((a, b))
        prev_line_b = b

    name = "src" if side == "source" else "tgt"
    parts = getattr(doc, name)

    # Slice the entire Parts once at every (line_a, orig_s, orig_e, line_b).
    cut_offsets: list[int] = []
    for (a, b), (orig_s, orig_e, _text, _idx) in zip(line_bounds, ordered, strict=True):
        cut_offsets.extend((a, orig_s, orig_e, b))
    buckets = _slice_runs(parts, cut_offsets)

    # Count post-slice pieces per owner key once across the whole document so a
    # piece split across a splice boundary is counted in both its kept and deleted
    # halves, matching sequential `_cut` + `_splice`.
    owner_counts: dict[Any, int] = {}
    for bucket in buckets:
        for p in bucket:
            for k in p.owners:
                owner_counts[k] = owner_counts.get(k, 0) + 1
    # For splice j (in ascending order):
    #   buckets[4*j]     = untouched before line j
    #   buckets[4*j + 1] = lhs of line j
    #   buckets[4*j + 2] = deleted of splice j
    #   buckets[4*j + 3] = rhs of line j
    #   buckets[4*m]     = untouched after last line
    m = len(ordered)
    combined_by_pos: list[tuple[Piece, ...]] = [() for _ in range(m)]

    # Apply piece/owner logic in exact original application order so cross-line
    # shared owners produce identical `lost` sets to sequential `_splice`.
    app_order = sorted(range(m), key=lambda j: ordered[j][3])
    for j in app_order:
        _orig_s, _orig_e, text, _app_idx = ordered[j]
        lhs = buckets[4 * j + 1]
        deleted = buckets[4 * j + 2]
        rhs = buckets[4 * j + 3]
        lists = _owner_lists(deleted)
        del_counts: dict[Any, int] = {}
        for p in deleted:
            for k in p.owners:
                del_counts[k] = del_counts.get(k, 0) + 1
        lost = dict.fromkeys(
            k for owners in lists for k in owners if owner_counts.get(k, 0) == del_counts.get(k, 0)
        )
        if side == "source":
            mixed = bool(lost) and any((not p.owners or p.mixed) and p.text.strip() for p in deleted)
        else:
            mixed = bool(lost) and any(p.mixed and p.text.strip() for p in deleted)
        l = next((p for p in reversed(lhs) if p.text.strip()), None)
        r = next((p for p in rhs if p.text.strip()), None)
        everything = tuple(lost)
        if side == "target" and not everything and l is None and r is None and lists:
            everything = tuple(dict.fromkeys(k for owners in lists for k in owners))
            mixed = mixed or any(p.mixed and p.text.strip() for p in deleted)
        choices = [p for p in (l, r) if p]
        donor = next((p for p in choices if not p.owners), choices[0] if choices else None)
        keys = everything
        if donor and donor.owners:
            keys += tuple(k for k in donor.owners if k not in lost)
        added = _pieces(text, keys, False, mixed or bool(donor and donor.mixed))
        for k, cnt in del_counts.items():
            owner_counts[k] = owner_counts.get(k, 0) - cnt
        for p in added:
            for k in p.owners:
                owner_counts[k] = owner_counts.get(k, 0) + 1
        combined_by_pos[j] = lhs + added + rhs

    # Rebuild full text and Parts in a single linear pass.
    text_pieces: list[str] = []
    cursor = 0
    for orig_s, orig_e, text, _idx in ordered:
        text_pieces.append(old[cursor:orig_s])
        text_pieces.append(text)
        cursor = orig_e
    text_pieces.append(old[cursor:])
    new_text = "".join(text_pieces)

    all_pieces: list[Piece] = []
    for j in range(m):
        all_pieces.extend(buckets[4 * j])
        all_pieces.extend(combined_by_pos[j])
    all_pieces.extend(buckets[4 * m])
    new_parts = Parts.of(all_pieces)
    return replace(doc, **{side: new_text, name: new_parts, cuts.name: tuple(cuts.held.values())})


def _splice(doc, cuts, side, start, end, text, rewrite=""):
    """One replacement; ``cuts`` holds this side's cut lines meanwhile.

    ``rewrite``: whole lines of the translation rewritten, "line" one for one or
    "run" lines that do not pair off. The new ones stay with every owner of the
    old, also one that stands on a neighbouring line too.

    ``mixed`` on a translation piece only tells ``translations_of`` that which of
    several lines are its owner's is unknown: a run writing more than one sets it,
    and nothing else does. On the source it marks text that took in words with no
    owner."""
    if side not in ("source", "target") or not 0 <= start <= end <= len(getattr(doc, side)):
        raise ValueError("invalid edit")
    name = "src" if side == "source" else "tgt"
    old = getattr(doc, side)
    left, tail = _cut(getattr(doc, name), start)
    deleted, right = _cut(tail, end - start)
    lists = _owner_lists(deleted)
    # A list still standing next door keeps all its owners: none to spell out. One
    # list may hold thousands, and a paste rewrites thousands of lines under it.
    stays = len(lists) == 1 and any(p.owners is lists[0]
                                    for p in chain(islice(reversed(left), _NEAR), islice(right, _NEAR)))
    lost = {} if stays else dict.fromkeys(k for owners in lists for k in owners)
    for run in (*left.runs, *right.runs):
        if not lost:
            break
        if not run.keys.isdisjoint(lost):  # no set is made for the many blocks without them
            for key in lost.keys() & run.keys:
                del lost[key]
    a = max(old.rfind("\n", 0, start), old.rfind("\r", 0, start)) + 1
    b = min((i for i in (old.find("\n", end), old.find("\r", end)) if i >= 0), default=len(old))
    taken = lists if rewrite else lost  # whose owners, and marks, the new text takes on
    if side == "source":
        mixed = bool(taken) and any((not p.owners or p.mixed) and p.text.strip() for p in deleted)
    else:
        mixed = bool(taken) and (rewrite == "run" and sum(bool(t.strip()) for t in _NEWLINE.split(text)) > 1
                                 or any(p.mixed and p.text.strip() for p in deleted))
    # Separate the touched line from untouched pieces on both sides.
    left, lhs = _cut(left, left.size - _line_span(reversed(left)))
    rhs, right = _cut(right, _line_span(right))
    lhs, rhs = tuple(lhs), tuple(rhs)
    l = next((p for p in reversed(lhs) if p.text.strip()), None)
    r = next((p for p in rhs if p.text.strip()), None)
    added, moved, at = [], [], start
    lines = re.split(f"({_NEWLINE.pattern})", text)
    if not rewrite:
        everything = tuple(lost)
    else:  # the list itself when there is one, so that lines go on sharing it
        everything = lists[0] if len(lists) == 1 else tuple(dict.fromkeys(k for owners in lists for k in owners))
    # Translation written where a line of a longer translation stood stays that
    # translation's: without an owner, the next paragraph waiting would take it as
    # its own and never be translated.
    if side == "target" and not everything and l is None and r is None and text.strip():
        if lists:  # over whole lines, in one step
            everything = tuple(dict.fromkeys(k for owners in lists for k in owners))
            mixed = mixed or any(p.mixed and p.text.strip() for p in deleted)
        elif (not rewrite and not any(p.text.strip() for p in deleted)
                and not _BLANK.search(text.strip())):
            # On a line emptied before: the records say whose line went. Several
            # paragraphs arriving there are more than that line was.
            gone = {k for _, pieces in cuts.held.values() for p in pieces for k in p.owners}
            lead, tail = text[:len(text) - len(text.lstrip())], text[len(text.rstrip()):]
            for near in (_beside(reversed(left), lead), _beside(right, tail)):
                if near and not everything:
                    everything = tuple(k for k in near.owners if k in gone)
        if everything and sum(bool(t.strip()) for t in _NEWLINE.split(text)) > 1:
            mixed = True  # may hold a paragraph added beside it: see translations_of
    for index, line in enumerate(lines):
        here, at = at, at + len(line)
        if index % 2:
            added.append(Piece(line))
            continue
        if line.strip() in cuts:
            # A line that was cut earlier arrives as itself; recovery gives it its owners.
            added.extend(_pieces(line))
            moved.append((here + len(line) - len(line.lstrip()), here + len(line.rstrip())))
            continue
        choices = [p for p in (l if not added else None, r if index == len(lines) - 1 else None) if p]
        donor = next((p for p in choices if not p.owners), choices[0] if choices else None)
        # The same tuple for every line that takes nothing from a neighbour.
        keys = everything
        if donor and donor.owners:
            seen = set(everything) if rewrite else lost  # the neighbour may be on the list already
            keys += tuple(k for k in donor.owners if k not in seen)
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
    cut = all(not line.strip() or line.strip() in cuts for line in lines[::2])
    held = set().union(*_owner_lists(combined)) if lost else set()
    vanished = {k for k in lost if k not in held}
    records, original = [], getattr(doc, name)
    for lo, hi in _rows(old[a:b]):
        whole = cut and start <= a + lo and a + hi <= end
        if whole or vanished:
            group = _cut(_cut(original, a + lo)[1], hi - lo)[0]
            if any(p.owners if whole else not vanished.isdisjoint(p.owners) for p in group):
                records.append((old[a + lo:a + hi], tuple(group)))
    text, parts = old[:start] + text + old[end:], left + tuple(combined) + right
    new = replace(doc, **{side: text, name: parts})
    # Give cut lines back to lines that read as they did: those touched here,
    # and, for a line just cut, any that was already standing elsewhere.
    cuts.add(records)
    if not cuts.numbers:
        return new
    lo, hi = a, b + len(text) - len(old)
    spans = [(lo + i, lo + j) for i, j in _rows(text[lo:hi])]
    if records:
        values = {value for value, _ in records if value in cuts}
        if not cuts.looked or len(values) > 16:  # one pass over the text is then cheaper
            spans, cuts.looked = _rows(text), True
        else:
            spans = sorted(set(spans).union(*(_lines_reading(text, value) for value in values)))
    arrived = set(moved)
    patches = _match(text, parts, moved + [span for span in spans if span not in arrived], cuts, arrived)
    return replace(new, **{name: _bind(parts, patches)})


class Slot(NamedTuple):
    start: int
    end: int
    at: int
    before: tuple[int, int] | None
    after: tuple[int, int] | None
    replace: tuple[int, int] | None = None  # the old translation of changed source


class Notice(NamedTuple):
    kind: str
    first: int
    last: int

    @property
    def message(self):
        lines = str(self.first) if self.first == self.last else f"{self.first}–{self.last}"
        return f"第 {lines} 行：" + {
            "align": "认不出哪段对哪段，请让译文段数不多于原文（用空行分段）后再按“翻译”。",
            "kept": "按现有译文处理，请核对。", "mixed": "混有未译内容，请在原文里选中后右键「翻译选区」。",
            "manual": "按你写的译文处理，请核对。",
            "counted": "段落增删过后，两边段数才一样。译文按顺序对应，请核对。", "order": "请按原文顺序移动译文。",
            "rewrite": "原文已改写，译文还是旧的，要重译请在原文里选中后右键「翻译选区」。",
            "changed": "原文改过了，继续翻译会重译。",
            "short": "译文比原文少，不知道缺的是哪些。",
            "ambiguous": "请补全或删去对应译文。", "mismatch": "原文和译文段数不一样，请核对；要重译请在原文里选中后右键「翻译选区」。",
            "blocked": "没有安全落点，请在原文里连相邻段一起选中后右键「翻译选区」。"}[self.kind]


class Short(NamedTuple):
    """A stretch of source with fewer paragraphs of translation than it has: only
    the person knows which are missing (notice ``short``). ``paragraphs``: where
    each of its paragraphs is; ``translated``: how many stand on the other side."""

    paragraphs: list
    translated: int


class Plan(NamedTuple):
    document: Document
    pending: list[Slot]
    notices: list[Notice]
    done: list[dict]
    short: Sequence[Short] = ()
    lumped: bool = False  # more translation than source somewhere was paired as one


def numbered(source: str, short: Short) -> tuple[str, list[int]]:
    """What its paragraphs are called: numbers from 1 in the whole source, by
    "paragraph", or by "line" where they are lines of one paragraph."""
    starts = [a for a, _ in _paragraphs(source)]
    numbers = [bisect_right(starts, a) for a, _ in short.paragraphs]
    if all(m < n for m, n in zip(numbers, numbers[1:])):
        return "paragraph", numbers
    breaks = [m.start() for m in _NEWLINE.finditer(source)]
    return "line", [bisect_left(breaks, a) + 1 for a, _ in short.paragraphs]


def _named(source, written, first, count):
    """[(source, written)] index pairs of a stretch with more paragraphs of
    ``source`` than are ``written``, ``count`` of them missing from the ``first``
    on, or None when nobody has said."""
    if first is None or first > written:
        return None
    every = source - written
    count = every if first == written else min(count, every)
    # With more missing further on, only the paragraph after these is known.
    return [(i if i < first else i + count, i) for i in range(written if count == every else first + 1)]


# A line with nothing but spaces; CRLF is one break, never two.
_BLANK = re.compile(r"(?:\r\n|\r(?!\n)|\n)[^\S\r\n]*(?:\r\n|\r|\n)")
_PARAGRAPH = re.compile(r"{0}(?:(?:{1}){0})*".format(r"[^\S\r\n]*\S[^\r\n]*", _NEWLINE.pattern))


@lru_cache(maxsize=4)
def _paragraphs(text, blank=None):
    if blank is None:
        blank = bool(_BLANK.search(text))
    if not blank:
        return _rows(text)
    return [m.span() for m in _PARAGRAPH.finditer(text)]


def _paired(gap, written, blank=None):
    """Cut a gap of the source and its hand-written translation the same way.
    ``blank``: blank lines part that translation."""
    if not _BLANK.search(gap):
        return _rows(gap), _rows(written)
    source = _paragraphs(gap, True)
    if blank is None:
        blank = bool(_BLANK.search(written))
    if blank or all(not re.search(r"[\r\n]", gap[a:b]) for a, b in source):
        return source, _paragraphs(written, blank)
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
    stale: tuple | None = None  # the translation to write over, of changed source
    others: tuple = ()  # stretches of [left, right) that translate another block's text


def _words(text):
    """What a text says, spacing and line breaks aside."""
    return "".join(text.split())


def _stands(text, at, words, step):
    """Whether ``words`` read from ``at`` on (``step`` 1) or up to it (-1)."""
    for c in words[::step]:
        while 0 <= at - (step < 0) < len(text) and text[at - (step < 0)].isspace():
            at += step
        if not 0 <= at - (step < 0) < len(text) or text[at - (step < 0)] != c:
            return False
        at += step
    return True


def _changed(doc, translated):
    """(a, b, owners) of each stretch of source that no longer says what its
    translation was written from, in order. Owners whose text interleaves or is
    shared are one stretch. ``translated``: the owners found on the target."""
    runs = doc.src.runs
    candidates = set(_multi(doc.src))
    for run in runs:
        if run.suspect:
            candidates.update(run.suspect)
    candidates &= translated
    if not candidates:
        return []
    lists, last_owners, spans = {}, None, None  # id(owner list) -> (owners, its stretches)
    pos, held, broken = 0, None, False

    def record(a, b, p):
        nonlocal last_owners, spans
        if p.owners is not last_owners:
            last_owners = p.owners
            spans = lists.setdefault(id(last_owners), (last_owners, []))[1] if last_owners else None
        if spans is not None:
            spans.append((a, b))

    for run in runs:
        if candidates.isdisjoint(run.keys):
            if held is not None:
                ranges, trailing = run.ranges
                if ranges or trailing:
                    record(*held)
                    held = None
                    broken = True
            else:
                broken = True
            pos += run.size
            continue
        ranges, trailing = run.ranges
        for a, b, p, after_break in ranges:
            if held and not broken and not after_break and _same(held[2], p):
                held = (held[0], pos + b, p)
            else:
                if held:
                    record(*held)
                held = (pos + a, pos + b, p)
            broken = False
        broken = broken or trailing
        pos += run.size
    if held:
        record(*held)
    s, found = doc.source, {}  # owner -> the lists it is on
    for owners, stretches in lists.values():
        for k in owners:
            if k in candidates:
                found.setdefault(k, []).append(stretches)
    read, groups, odd = {}, [], set()
    for k, on in found.items():
        one = len(on) == 1 and len(on[0]) == 1  # a stretch of its own, the usual case
        a, b = on[0][0] if one else (min(x[0][0] for x in on), max(x[-1][1] for x in on))
        groups.append((a, b, k))
        if one and b - a == len(k.source) and s.startswith(k.source, a):
            continue
        for x in on:  # a list shared by thousands of owners is read once
            if id(x) not in read:
                read[id(x)] = "".join(_words(s[u:v]) for u, v in x)
        size, then = sum(len(read[id(x)]) for x in on), _words(k.source)
        if size == len(then):
            # One owner's words may be on several lists: joined as they stand.
            now = read[id(on[0])] if len(on) == 1 else "".join(
                _words(s[u:v]) for u, v in sorted(chain.from_iterable(on)))
            if (now == then
                    # Whole lines moved elsewhere say what they said.
                    or sorted(_words(s[u:v]) for x in on for u, v in x)
                    == sorted(filter(None, map(_words, _NEWLINE.split(k.source))))):
                continue
        # Another translation took over part of it, which is still beside this one.
        elif size < len(then) and (_stands(s, a, then, 1) or _stands(s, b, then, -1)):
            continue
        odd.add(k)
    if not odd:
        return []
    joined = []
    for a, b, k in sorted(groups, key=itemgetter(0, 1)):
        if joined and a < joined[-1][1]:
            joined[-1][1] = max(joined[-1][1], b)
            joined[-1][2].append(k)
        else:
            joined.append([a, b, [k]])
    odd_joined = [entry for entry in joined if not odd.isdisjoint(entry[2])]
    starts = [entry[0] for entry in odd_joined]
    ends = [entry[1] for entry in odd_joined]
    extra = []
    pos = 0
    for run in runs:
        run_end = pos + run.size
        if bisect_right(ends, pos) < bisect_left(starts, run_end):
            ranges, _ = run.ranges
            for a, b, p, _ in ranges:
                if len(p.owners) == 1:
                    k = p.owners[0]
                    if k in translated and k not in candidates:
                        ga, gb = pos + a, pos + b
                        if bisect_right(ends, ga) < bisect_left(starts, gb):
                            extra.append((ga, gb, k))
        pos = run_end
    if extra:
        keep_keys = {k for _, _, ks in odd_joined for k in ks}
        combined = [g for g in groups if g[2] in keep_keys]
        combined.extend(extra)
        odd_joined = []
        for a, b, k in sorted(combined, key=itemgetter(0, 1)):
            if odd_joined and a < odd_joined[-1][1]:
                odd_joined[-1][1] = max(odd_joined[-1][1], b)
                odd_joined[-1][2].append(k)
            else:
                odd_joined.append([a, b, [k]])
    return [(a, b, keys) for a, b, keys in odd_joined
            # Several run onto one line still say, in order, what each said; one
            # whose words a saved file could not quote says nothing to compare.
            if not odd.isdisjoint(keys)
            and (not all(k.source for k in keys) or _words(s[a:b]) != "".join(_words(k.source) for k in keys))]


def _drafted(owners):
    """Whether a model wrote all their translation and a person chose none of it."""
    return all(k.baseline is not None and not k.unit.human for k in owners)


def _replaceable(doc, changed):
    """(a, b, owners, (x, y)) for those of ``changed`` whose translation still is
    what a model wrote: only there may a new one be written over it."""
    drafted = [(a, b, owners) for a, b, owners in changed if _drafted(owners)]
    if not drafted:
        return []
    spans = translations_of(doc, [(a, b) for a, b, _ in drafted])
    return [(a, b, owners, span) for (a, b, owners), span in zip(drafted, spans)
            if span and _words(doc.target[slice(*span)]) == "".join(_words(k.baseline) for k in owners)
            and not any(p.stood and p.stood.kept for p in _cut(_cut(doc.tgt, span[0])[1], span[1] - span[0])[0])]


def _gather(spans, more):
    """Each owner keeps where it first starts and where it last ends."""
    for key, (a, b) in more.items():
        spans[key] = (spans[key][0] if key in spans else a, b)


def _blocks(doc, warn, replaced=()):
    """``replaced``: what ``_replaceable`` found, each a block of its own."""
    layout = doc.source.replace("\r", "\n")
    live = _keys(doc.src)
    targets, manual, blocks = {}, [], []
    idle = []  # where translation without live source starts
    starts, ends, holders = [], [], []  # the owned ranges of the translation
    # Owners whose translation is read again after another's: part of it moved.
    last, split = (), set()
    held, reach, kept = None, 0, True  # one list on range after range only reaches further
    def settle():
        for k in held or ():
            targets[k][1], targets[k][2] = reach, targets[k][2] and kept
    for x, y, p in _ranges(doc.tgt):
        if not p.owners:
            manual.append((x, y, not p.original))
            idle.append(x)
            continue
        starts.append(x)
        ends.append(y)
        holders.append(p.owners)
        if p.owners is held:
            reach, kept = y, kept and p.original
            continue
        settle()
        held, reach, kept = p.owners, y, p.original
        for k in p.owners:
            if k in targets and k not in last:
                split.add(k)
            targets.setdefault(k, [x, y, True])
        if not live.isdisjoint(p.owners):
            last = p.owners
        else:
            idle.append(x)
    settle()
    # Words of the person that read as they did when paired are the translation of
    # a source since deleted, not a new one; with nothing left of that source there is
    # another text, and which translation answers it is asked of the numbers again.
    revised = {k for k, (x, y, original) in targets.items()
               if not original and k not in live and (not live or _words(doc.target[x:y]) != _words(k.target))}
    if revised:
        manual.extend((x, y, not p.original) for x, y, p in _ranges(doc.tgt)
                      if live.isdisjoint(p.owners) and not revised.isdisjoint(p.owners))
        manual.sort()
    high, seen, before = -1, set(), {}
    upcoming = iter(replaced)
    redo = next(upcoming, None)
    held, reach = None, None  # as above: the list of the range before, and where it now ends
    def stretch():
        for k in before if reach is not None else ():
            blocks[-1].keys[k] = (blocks[-1].keys[k][0], reach)
    for a, b, p in _ranges(doc.src):
        while redo and a >= redo[1]:
            redo = next(upcoming, None)
        if redo and a >= redo[0]:
            lo, hi, owners, over = redo
            if not (blocks and blocks[-1].stale == over):
                stretch()
                held, reach, before = None, None, {}
                seen.update(owners)
                high = max(high, over[0])
                blocks.append(_Block(lo, hi, dict.fromkeys(owners, (lo, hi)), *over, changed=True, stale=over))
            continue
        again = p.owners is held
        if not again:
            stretch()
            reach = None
        keys = before if again else {k: (a, b) for k in p.owners if k in targets}
        held = p.owners if keys else None  # a range without keys ends the stretch
        prev = blocks[-1] if blocks else None
        if not keys:
            if not prev or prev.keys:
                prev = _Block(a, b, {})
                blocks.append(prev)
            prev.end = b
            continue
        changed = not p.original or p.mixed
        for k in () if again else keys:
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
        if again:
            prev.end, reach = b, b
            prev.changed |= changed
            continue
        key = next(iter(keys))
        x, y, _ = targets[key]
        if len(keys) > 1:
            x, y = min(targets[k][0] for k in keys), max(targets[k][1] for k in keys)
        if prev and prev.keys and not prev.stale and (
                key.unit is next(iter(prev.keys)).unit or x < prev.right and y > prev.left
                or x >= prev.right and "\n" in layout[prev.end:a] and not _break(doc.target[prev.right:x])):
            prev.end, prev.left, prev.right = b, min(x, prev.left), max(y, prev.right)
            _gather(prev.keys, keys)
            prev.changed |= changed
        else:
            blocks.append(_Block(a, b, keys, x, y, changed))
    stretch()
    # A single translation spanning a gap belongs to its first block.
    for i, gap in enumerate(blocks[1:-1], 1):
        if not gap.keys:
            left, right = blocks[i - 1], blocks[i + 1]
            if (left.right == right.left and "\n" in layout[left.end:right.start]
                    and not (left.stale or right.stale)):
                left.right, left.changed = right.right, True
                _gather(left.keys, right.keys)
    _find_others(blocks, starts, ends, holders, live)
    return blocks, targets, manual, idle


def _find_others(blocks, starts, ends, holders, live):
    """A block's translation runs from the first to the last word of its owners'.
    Note what lies between that translates live source of other blocks."""
    other = {}
    for block in blocks:
        if not block.keys or block.stale:
            continue
        mine, others = block.keys.keys(), []
        other.clear()
        for i in range(bisect_left(starts, block.left), bisect_left(starts, block.right)):
            owners = holders[i]
            found = other.get(id(owners))
            if found is None:  # a list shared by many ranges is read once
                found = other[id(owners)] = mine.isdisjoint(owners) and not live.isdisjoint(owners)
            if found:
                others.append((starts[i], ends[i]))
        if others:
            block.others = tuple(others)


def _own_text(t, block):
    """[left, right) of ``t`` less the other blocks' stretches. Of the blanks around
    and between those taken out together one run stays: the first that breaks the
    line, else the first there is."""
    if not block.others:
        return t[block.left:block.right]
    parts, before, pos = [], "", block.left
    for x, y in (*block.others, (block.right, block.right)):
        chunk, pos = t[pos:x], y
        words = chunk.strip()
        head = chunk[:len(chunk) - len(chunk.lstrip())]  # all of it when blank
        if head and (not before or _NEWLINE.search(head) and not _NEWLINE.search(before)):
            before = head
        if words:
            if parts:
                parts.append(before)
            parts.append(words)
            before = chunk[len(chunk.rstrip()):]
    return "".join(parts)


def _alone(s, a, b):
    """Whether only blanks share the lines of s[a:b]. Looks no further than them:
    it is asked for every changed row."""
    while a and s[a - 1].isspace() and s[a - 1] not in "\r\n":
        a -= 1
    while b < len(s) and s[b].isspace() and s[b] not in "\r\n":
        b += 1
    return (not a or s[a - 1] in "\r\n") and (b == len(s) or s[b] in "\r\n")


def _differing(now, then):
    """Lines ``[first, last)`` of ``then`` that ``now`` no longer says."""
    now, then = ([_words(text[a:b]) for a, b in _rows(text)] for text in (now, then))
    head = tail = 0
    while head < min(len(now), len(then)) and now[head] == then[head]:
        head += 1
    while tail < min(len(now), len(then)) - head and now[-1 - tail] == then[-1 - tail]:
        tail += 1
    return head, len(then) - tail


def _drafts(block, s):
    """What a machine wrote for the lines of ``block``."""
    base, stop = "", None
    for k, (start, end) in block.keys.items():
        if k.baseline is not None:
            between = s[stop:start] if stop is not None and start >= stop else None
            base += ("" if stop is None else between if between is not None and not between.strip() else "\n") + k.baseline
            stop = end
    return base


def _done(block, targets, s, t, warn, floor):
    a, b, keys = block.start, block.end, block.keys
    first = next(iter(keys))
    unit = first.unit
    raw = unit.source
    lo = a - (len(raw) - len(raw.lstrip()))
    if lo >= floor and raw.strip() == s[a:b] and s.startswith(raw, lo):
        a, b = lo, lo + len(raw)
    text = _own_text(t, block)
    full = s[a:b] == raw
    row = dict(start=a, end=b, origin="machine", target=text)
    if full and not block.changed and not unit.human and text == unit.target.strip() and all(targets[k][2] and k.unit is unit for k in keys):
        if unit.refs:
            row["refs"] = list(unit.refs)
        return row
    units = list(dict.fromkeys(k.unit for k in keys))
    rows = _rows(s[a:b])
    counts = len(rows), len(_rows(text))
    if counts != unit.lines and (counts[0] != counts[1] or unit.lines[0] != unit.lines[1]):
        # Lines only split or run together, every word kept, differ in nothing.
        same = _words(s[a:b]) == "".join(_words(u.source) for u in units)
        if not (same and _words(text) == "".join(_words(u.target) for u in units)):
            # Each line had its own translation: name those whose translation differs.
            if same and len(units) == 1 and unit.lines == (len(rows), len(rows)):
                first_line, last_line = _differing(text, unit.target)
                last_line = min(max(last_line, first_line + 1), len(rows))
                warn(a + rows[min(first_line, len(rows) - 1)][0], a + rows[last_line - 1][1], "mismatch")
            else:
                warn(a, b, "mismatch")
    # The whole unit is still here, its source rewritten or not. A row sharing a
    # source line may be only a part of its unit, so units run together on one
    # line are compared only while their source is unchanged.
    whole = full or len(units) == 1 and len(keys) == unit.lines[0] and _alone(s, a, b)
    edited = any(not targets[k][2] for k in keys) or (whole and text != unit.target.strip())
    if edited or len(units) > 1 or any(u.human for u in units):
        row["origin"] = "human"
        base = (unit.baseline if len(units) == 1 and whole else None) or _drafts(block, s)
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


def untranslated_spans(doc: Document) -> list[tuple[int, int]]:
    """Source ranges that have no translation."""
    return [(block.start, block.end) for block in _blocks(doc, lambda *_: None)[0] if not block.keys]


def changed_spans(doc: Document) -> list[tuple[int, int]]:
    """Source ranges whose words no longer match what their translation was written from."""
    return [(a, b) for a, b, _ in _changed(doc, _keys(doc.tgt))]


def untranslated(doc: Document) -> bool:
    """Cheap enough for every keystroke: some source text has no translation
    left, or says something else than the model's translation was written from."""
    if any(run.loose for run in doc.src.runs):
        return True
    translated = _keys(doc.tgt)
    if not _keys(doc.src) <= translated:
        return True
    # Every owner of the source is translated here, so what changed follows from
    # the source alone: typing in the translation does not read it all again.
    if doc.src.changed is None:
        doc.src.changed = _changed(doc, translated)
    return bool(_replaceable(doc, doc.src.changed))


def partial_correspondence(doc: Document) -> list[tuple[int, int]] | None:
    """While some source has no translation: (source, target) offsets where each
    translated stretch starts and ends, never going back. None otherwise."""
    def stretches(parts):
        lists = {}  # a list shared by thousands of lines is read once
        for a, b, p in _ranges(parts):
            if p.owners:
                lists.setdefault(id(p.owners), [p.owners, a, b])[2] = b
        spans = {}
        for owners, a, b in lists.values():
            for k in owners:
                x, y = spans.get(k, (a, b))
                spans[k] = min(x, a), max(y, b)
        return spans

    translated = _keys(doc.tgt)
    if all(not translated.isdisjoint(p.owners) for _, _, p in _ranges(doc.src)):
        return None
    source, target = stretches(doc.src), stretches(doc.tgt)
    points = [(0, 0)]
    for (a, b), (x, y) in sorted((source[k], target[k]) for k in source.keys() & target.keys()):
        for s, t in ((a, x), (b, y)):
            if s >= points[-1][0] and t >= points[-1][1]:  # a moved line gives none
                points.append((s, t))
    return points


def translation_of(doc: Document, a, b):
    """(x, y) holding the translation of exactly source [a, b), () when it has
    none, or None when [a, b) cuts a pair or other text sits inside that span:
    replacing it would lose that text."""
    return translations_of(doc, [(a, b)])[0]


def translations_of(doc: Document, spans):
    """``translation_of`` for each of ``spans``, which are ascending and apart,
    in one pass over the document.

    Lines written over one translated unit that do not pair off with what they
    replaced stay its translation, but may hold a paragraph added beside it: while
    they span a line break, no span with that unit is replaced.

    Only blocks holding an owner found in a span are read through: a keystroke
    asks about a line or two of a long manuscript."""
    starts, ends = [a for a, _ in spans], [b for _, b in spans]
    wanted, pos = set(), 0  # at least every owner found in a span
    for run in doc.src.runs:
        if bisect_right(ends, pos) < bisect_left(starts, pos + run.size):
            wanted |= run.keys
        pos += run.size
    home, inside = {}, [{} for _ in spans]  # owner -> its one span, -1 when it has more than that
    pos, done = 0, set()
    for run in doc.src.runs:
        if wanted.isdisjoint(run.keys):
            pos += run.size
            continue
        for p in run.items:
            end = pos + len(p.text)
            first, last = bisect_right(ends, pos), bisect_left(starts, end)
            at = -1
            if last - first == 1:
                a, b = spans[first]
                # A boundary inside a piece cuts that pair too.
                if not (p.text[:max(0, a - pos)].strip() or p.text[b - pos:].strip()):
                    at = first
            for i in range(first, last):
                if (id(p.owners), i) not in done:
                    done.add((id(p.owners), i))
                    inside[i].update(dict.fromkeys(p.owners))
            if (id(p.owners), at, "home") not in done:
                done.add((id(p.owners), at, "home"))
                for k in p.owners:
                    if home.setdefault(k, at) != at:
                        home[k] = -1
            pos = end
    clean = [all(home[k] == i for k in keys) for i, keys in enumerate(inside)]
    own, count, homes, pos = [[] for _ in spans], 0, {}, 0
    sole, heads, beside = {}, {}, set()  # such lines: their unit, where its first starts, spans not to replace
    written = _keys(doc.src)  # an owner not met above, but still in the source, is in no span
    for run in doc.tgt.runs:
        if wanted.isdisjoint(run.keys):
            count += bool(run.ranges[0])  # its text still separates what is on either side
            pos += run.size
            continue
        for p in run.items:
            end = pos + len(p.text)
            if p.text.strip():
                found = homes.get(id(p.owners))
                if found is None:
                    found = homes[id(p.owners)] = {home.get(k, -1) for k in p.owners if k in written}
                for i in found:
                    if i >= 0:
                        # Another span's owner, or one with more than one place, shares it.
                        clean[i] = clean[i] and len(found) == 1
                        own[i].append((count, pos, end))
                        if not p.mixed:
                            continue
                        unit = sole.get(id(p.owners))
                        if unit is None:
                            units = {k.unit for k in p.owners}
                            unit = sole[id(p.owners)] = units.pop() if len(units) == 1 else False
                        if unit and _NEWLINE.search(doc.target, heads.setdefault((i, unit), pos), end):
                            beside.add(i)
                count += 1
            pos = end
    result = []
    for i, (ok, found) in enumerate(zip(clean, own)):
        if not ok or i in beside or found and found[-1][0] - found[0][0] + 1 != len(found):
            result.append(None)
        else:
            result.append((found[0][1], found[-1][2]) if found else ())
    return result


def memory_groups(doc: Document, spans: Sequence[tuple[int, int]]):
    """Minimal connected components of ``spans`` joined by live owners.

    Returns ``(first_i, src_spans, tgt_spans, ready, clean, cut)`` per component
    in ascending ``first_i`` order. ``clean`` holds iff both sides are single
    contiguous runs (with only whitespace between merged source spans), no
    foreign or unowned target text lies inside, no live owner escapes or shares
    a target piece outside ``spans``, and no multi-line ``mixed`` rewrite spans
    a newline. ``ready`` additionally requires every non-blank source piece to
    have a live translation.
    """
    if not spans:
        return []
    starts, ends = [a for a, _ in spans], [b for _, b in spans]
    s_lo, s_hi = starts[0], ends[-1]
    src_keys, tgt_keys = _keys(doc.src), _keys(doc.tgt)
    span_keys: list[list] = [[] for _ in spans]
    incomplete = [False] * len(spans)
    wanted, escaped, outside_runs = set(), set(), []
    pos = 0
    for run in doc.src.runs:
        run_end = pos + run.size
        if run_end <= s_lo or pos >= s_hi:
            if run.keys:
                outside_runs.append(run.keys)
            pos = run_end
            continue
        p_pos = pos
        for p in run.items:
            p_end = p_pos + len(p.text)
            if p.text.strip():
                first, last = bisect_right(ends, p_pos), bisect_left(starts, p_end)
                live_p = [k for k in p.owners if k in tgt_keys] if p.owners else ()
                if first < last:
                    if not live_p:
                        for i in range(first, last):
                            if p.text[max(0, starts[i] - p_pos):ends[i] - p_pos].strip():
                                incomplete[i] = True
                    else:
                        outside = (
                            (p_pos < starts[first] and bool(p.text[:starts[first] - p_pos].strip()))
                            or (p_end > ends[last - 1] and bool(p.text[ends[last - 1] - p_pos:].strip()))
                        )
                        for i in range(first, last):
                            if p.text[max(0, starts[i] - p_pos):ends[i] - p_pos].strip():
                                span_keys[i].extend(live_p)
                            if i + 1 < last and p.text[ends[i] - p_pos:starts[i + 1] - p_pos].strip():
                                outside = True
                        wanted.update(live_p)
                        if outside:
                            escaped.update(live_p)
                elif live_p:
                    escaped.update(live_p)
            p_pos = p_end
        pos = run_end
    for rk in outside_runs:
        if not wanted.isdisjoint(rk):
            escaped.update(wanted & rk)

    parent: dict = {}

    def find(k):
        while parent.get(k, k) != k:
            parent[k] = parent.get(parent[k], parent[k])
            k = parent[k]
        return k

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for ks in span_keys:
        for k in ks[1:]:
            union(ks[0], k)

    tgt_hits: dict = {}
    mixed_keys, heads = set(), {}
    if wanted:
        count, pos = 0, 0
        for run in doc.tgt.runs:
            if wanted.isdisjoint(run.keys):
                count += bool(run.ranges[0])
                pos += run.size
                continue
            for p in run.items:
                end = pos + len(p.text)
                if p.text.strip():
                    if p.owners:
                        p_in = [k for k in p.owners if k in wanted]
                        if p_in:
                            k0 = p_in[0]
                            for k in p_in[1:]:
                                union(k0, k)
                            if len(p_in) < len(p.owners) and any(k in src_keys and k not in wanted for k in p.owners):
                                escaped.add(k0)
                            tgt_hits.setdefault(k0, []).append((count, pos, end))
                            if p.mixed and len(units := {k.unit for k in p.owners}) == 1:
                                unit = next(iter(units))
                                if _NEWLINE.search(doc.target, heads.setdefault(unit, pos), end):
                                    mixed_keys.add(k0)
                    count += 1
                pos = end

    def merge_runs(items, text=None):
        runs, (c0, a0, b0) = [], items[0]
        for c, a, b in items[1:]:
            if c == c0 + 1 and (text is None or not text[b0:a].strip()):
                c0, b0 = c, b
            else:
                runs.append((a0, b0))
                c0, a0, b0 = c, a, b
        return (*runs, (a0, b0))

    comp_spans: dict = {}
    groups = []
    for i, ks in enumerate(span_keys):
        if ks:
            comp_spans.setdefault(find(ks[0]), []).append(i)
        else:
            groups.append((i, ((starts[i], ends[i]),), (), False, False, False))
    comp_tgt: dict = {}
    for k, hits in tgt_hits.items():
        comp_tgt.setdefault(find(k), []).extend(hits)
    cut_roots = {find(k) for k in escaped if k in wanted}
    mixed_roots = {find(k) for k in mixed_keys}
    for root, idxs in comp_spans.items():
        s_runs = merge_runs([(i, starts[i], ends[i]) for i in idxs], doc.source)
        hits = sorted(comp_tgt.get(root, ()))
        t_runs = merge_runs(hits) if hits else ()
        cut = root in cut_roots
        clean = (len(s_runs) == 1 and len(t_runs) == 1 and not cut
                 and root not in mixed_roots)
        ready = clean and not any(incomplete[i] for i in idxs)
        groups.append((idxs[0], s_runs, t_runs, ready, clean, cut))
    return sorted(groups, key=lambda g: g[0])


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
    first, second = _pair(doc.source[a:b], text, refs=refs, human=human, drafted=not human)
    return keeping(doc, replace(doc, src=_bind(doc.src, [(a, b, first)]),
                                target=doc.target[:x] + lead + text + doc.target[y:],
                                tgt=_bind(doc.tgt, [(x, y, _pieces(lead) + second)], keep_stood=False)))


def realign(doc: Document, alignments) -> Document:
    """Apply a hand-made alignment: rebuild only the pairs that differ from what
    the document already holds. No text changes, and neither does its origin."""
    def trim(text, a, b):
        cut = text[a:b]
        return a + len(cut) - len(cut.lstrip()), b - len(cut) + len(cut.rstrip())

    quiet = lambda *_: None
    blocks, targets, *_ = _blocks(doc, quiet)
    old = [(k, _done(k, targets, doc.source, doc.target, quiet, 0)) for k in blocks if k.keys]
    clean = translations_of(doc, [(k.start, k.end) for k, _ in old]) if old else []
    pairs = [(k.start, k.end, k.left, k.right)
             for (k, _), span in zip(old, clean) if span == (k.left, k.right)]

    def trimmed(a, b, x, y):
        return (*trim(doc.source, a, b), *trim(doc.target, x, y))

    held = {trimmed(*pair) for pair in pairs}
    # A paragraph over neighbouring pairs whose lines go one to one says nothing
    # more: where each begins and ends, by which run of neighbours it is in.
    begins, ends, run, prev = {}, {}, 0, None
    for a, b, x, y in pairs:
        if len(_rows(doc.source[a:b])) != len(_rows(doc.target[x:y])):
            prev = None
            continue
        gaps = (doc.source[prev[0]:a], doc.target[prev[1]:x]) if prev and x >= prev[1] else None
        # Blank between them, and both sides go on to a new line or neither does.
        if (gaps is None or (gaps[0] + gaps[1]).strip()
                or len({bool(re.search(r"[\r\n]", gap)) for gap in gaps}) != 1):
            run += 1
        a, c, x, z = trimmed(a, b, x, y)
        begins[a, x] = ends[c, z] = run
        prev = b, y
    hand = [(x, y) for x, y, p in _ranges(doc.tgt) if not p.original]
    for a, b, x, y in _spans(doc.source, doc.target, alignments):
        a, b = trim(doc.source, a, b)
        x, y = trim(doc.target, x, y)
        if (a, b, x, y) in held or (a, x) in begins and begins[a, x] == ends.get((b, y)):
            continue
        rows = [(k, row) for k, row in old if k.left < y and x < k.right]
        typed = any(left < y and x < right for left, right in hand)
        human = typed or any(row["origin"] == "human" for _, row in rows)
        # What the machine had, so that only what the user changed stays claimed.
        had = [key for k, _ in rows for key in k.keys]
        drafted = bool(had) and all(key.baseline is not None for key in had)
        # Not what stands there: a translation whose source was deleted, and that a person changed, may be in it.
        before = (row.get("baseline") if row["origin"] == "human" else (_drafts(k, doc.source) or row["target"])
                  for k, row in rows)
        refs = tuple(dict.fromkeys(tuple(sorted(ref.items())) for _, row in rows for ref in row.get("refs", ())))
        first, second = _pair(doc.source[a:b], doc.target[x:y], "\n".join(v for v in before if v) or None,
                              tuple(map(dict, refs)), human, typed, drafted)
        doc = replace(doc, src=_bind(doc.src, [(a, b, first)]), tgt=_bind(doc.tgt, [(x, y, second)]))
    # The user has said what belongs to what: stop re-inferring it on every press.
    return replace(doc, uncertain=False) if alignments else doc


def release_alignments(doc: Document, alignments) -> Document:
    """Strip ownership from ``alignments`` without touching owners still live outside them."""
    rows = list(_spans(doc.source, doc.target, alignments or ()))
    if not rows:
        return doc

    def strip_parts(parts, ranges, keep=None):
        spans = sorted(ranges)
        out, pos, i = [], 0, 0
        for p in parts:
            end = pos + len(p.text)
            at = pos
            while at < end:
                while i < len(spans) and spans[i][1] <= at:
                    i += 1
                inside = i < len(spans) and spans[i][0] <= at
                to = min(end, spans[i][1] if inside else spans[i][0]) if i < len(spans) else end
                if not inside and at == pos and to == end:
                    out.append(p)
                    break
                seg = p.text[at - pos:to - pos]
                if inside and p.owners:
                    kept = tuple(k for k in p.owners if k in keep) if keep else ()
                    out.append(p._replace(text=seg, owners=kept, mixed=p.mixed and bool(kept), offset=0))
                else:
                    out.append(p._replace(text=seg, offset=p.offset + at - pos))
                at = to
            pos = end
        return Parts.of(tuple(out))

    src = strip_parts(doc.src, ((a, b) for a, b, _, _ in rows))
    tgt = strip_parts(doc.tgt, ((x, y) for _, _, x, y in rows), keep=_keys(src))
    return replace(doc, src=src, tgt=tgt)


def _break(text, default=""):
    match = re.search(r"(\r\n|\r|\n)\1?", text)
    return match[0] if match else default


# The last document read: the window asks after every edit what a press would do,
# and the next edit asks the same.
_pressed: tuple[Document, Plan] | None = None
_lines_cache: list[tuple[Document, tuple[Line, ...]]] = []


def plan(doc: Document, *, exact: bool = False, missing=None) -> Plan:
    """What a press would do.

    Translation nobody has given a source is paired with the paragraphs waiting
    beside it. As many as those: in order. More: all of it with all of them, or
    with ``exact`` not at all. Fewer: not at all, unless it was ``typed``
    (``Document``) or the person said which are ``missing`` (``(start, count)``:
    ``count`` of them from the paragraph starting at ``start``, in the stretch
    that has it)."""
    global _pressed
    held = _pressed
    with gc_pause.paused():  # what it reads dies with it, yet would start a full collection
        if held is None or held[0] is not doc:
            held = _pressed = doc, _sound(doc, False, None)
        result = held[1]
        if result.lumped if exact else result.short and missing:
            result = _sound(doc, exact, missing)
        return (
            result._replace(document=replace(result.document, counted=frozenset()))
            if result.document.counted
            else result
        )


def release() -> None:
    """Let go of the last document read: it is closed."""
    global _pressed
    _pressed = None
    _lines_cache.clear()
    _paragraphs.cache_clear()


def _sound(doc, exact, missing):
    result = _plan(doc, exact, missing)
    ranges = [(r["start"], r["end"]) for r in result.done] + [(q.start, q.end) for q in result.pending]
    end = 0
    for a, b in sorted(ranges):
        if not end <= a < b <= len(doc.source):
            # A rule left a gap in the model: call no model and ask the user to look.
            return Plan(doc, [], [Notice("align", 1, doc.source.count("\n") + 1)], [])
        end = b
    return result


def _plan(doc, exact, missing):
    s, t = doc.source, doc.target
    if doc.uncertain:
        given = doc
        doc = Document.reopen(s, t)
        doc = replace(doc, tgt=Parts.of(_standing(given.tgt, doc.tgt)))
        if doc.uncertain:
            return Plan(doc, [], [Notice("align", 1, s.count("\n") + 1)], [])
        # Edits brought the numbers here.
        doc = replace(doc, chance=True, counted=frozenset(k.unit for k in _keys(doc.src)))
    notices, pending, done, short = [], [], [], []
    lumped, told = False, set()
    taken = []  # what is said of the translation paired here
    counted = set(doc.counted)
    breaks = None
    def warn(a, b, kind):
        nonlocal breaks
        if breaks is None:
            breaks = [m.start() for m in _NEWLINE.finditer(s)]
        start = bisect_left(breaks, a) + 1
        if kind in ("rewrite", "changed") and notices and notices[-1].kind == kind and notices[-1].last + 1 == start:
            start = notices.pop().first
        notices.append(Notice(kind, start, bisect_left(breaks, max(a, b - 1)) + 1))

    for side in ("source", "target"):
        doc = _recover(doc, side)
    changed = _changed(doc, _keys(doc.tgt))
    replaced = _replaceable(doc, changed)
    blocks, targets, manual, idle = _blocks(doc, warn, replaced)
    redone = {a for a, *_ in replaced}
    for a, b, _ in changed:
        warn(a, b, "changed" if a in redone else "rewrite")
    used = set()
    patches, translations = [], []
    blank = bool(manual) and bool(_BLANK.search(t))
    for i, block in enumerate(blocks):
        a, b = block.start, block.end
        prev = blocks[i - 1] if i else None
        nxt = blocks[i + 1] if i + 1 < len(blocks) else None

        def opening():  # where a slot for [a, b) may start
            if not prev:
                return 0
            line = max(s.rfind("\n", 0, a), s.rfind("\r", 0, a)) + 1
            return max(line, done[-1]["end"] if done else prev.end, pending[-1].end if pending else 0)

        if block.stale:
            used.update(block.keys)
            pending.append(Slot(opening(), b if nxt else len(s), block.stale[0],
                                (prev.end, prev.right) if prev else None,
                                (nxt.start, nxt.left) if nxt else None, block.stale))
            continue
        if block.keys:
            if used.isdisjoint(block.keys):
                done.append(_done(block, targets, s, t, warn, max(done[-1]["end"] if done else 0, pending[-1].end if pending else 0)))
                used.update(block.keys)
                if counted and any(k.unit in counted for k in block.keys):
                    warn(a, b, "counted")
            else:
                done.append(dict(start=a, end=b, origin="machine"))
            continue
        lo, hi = prev.right if prev else 0, nxt.left if nxt else len(t)
        if lo > hi or (prev and nxt and _break(s[prev.end:nxt.start]) and not _break(t[lo:hi])):
            warn(a, b, "blocked")
            continue
        fills = manual[bisect_left(manual, (lo,)):bisect_left(manual, (hi,))]
        if fills:
            told.update(l for l, _, _ in fills)
            x, y = fills[0][0], fills[-1][1]
            source, written = _paired(s[a:b], t[x:y], blank)
            if any(t[r:l].strip() for (_, r, _), (l, _, _) in zip(fills, fills[1:])):
                warn(a, b, "ambiguous")
                continue
            if len(written) == len(source):
                rows = zip(source, written)
            elif len(written) > len(source):
                if exact:
                    continue
                lumped = True
                rows = [((0, b - a), (0, y - x))]
            else:
                start, count = missing or (None, 0)
                if doc.typed and not doc.held and not _skipped(doc, a, b, prev, x):
                    first = len(written)
                else:
                    first = next((i for i, (u, _) in enumerate(source) if a + u == start), None)
                named = _named(len(source), len(written), first, count)
                if named is None:
                    warn(a, b, "short")
                    short.append(Short([(a + u, a + v) for u, v in source], len(written)))
                    continue
                rows = [(source[i], written[j]) for i, j in named]
            first_fill = 0
            for (u, v), (l, r) in rows:
                while first_fill < len(fills) and fills[first_fill][1] <= x + l:
                    first_fill += 1
                typed = any(hand for _, _, hand in takewhile(lambda f: f[0] < x + r, islice(fills, first_fill, None)))
                first, second = _pair(s[a + u:a + v], t[x + l:x + r], human=typed, typed=typed)
                patches.append((a + u, a + v, first))
                translations.append((x + l, x + r, second))
                if doc.chance and len(written) == len(source):
                    counted.update(k.unit for owners in _owner_lists(first) for k in owners)
                else:
                    taken.append((a + u, a + v, "manual"))
            if len(written) > len(source):
                taken.append((a, b, "mismatch"))
            continue
        at = max(lo, t.rfind("\n", 0, hi) + 1, t.rfind("\r", 0, hi) + 1) if nxt else hi
        if not t[lo:hi].strip() and nxt and _break(s[b:nxt.start]):
            sep = _break(s[b:nxt.start])
            if t[lo:at].endswith(sep) and (not prev or _break(t[lo:at - len(sep)])):
                at -= len(sep)
        elif t[at:hi].strip():
            at = hi
        pending.append(Slot(opening(), b if nxt else len(s), at, (prev.end, prev.right) if prev else None,
                            (nxt.start, nxt.left) if nxt else None))
    # Lines already called rewritten need no second sentence about their counts.
    covered = sorted((n.first, n.last) for n in notices if n.kind in ("rewrite", "changed"))
    def said(n):
        i = bisect_left(covered, (n.last + 1,)) - 1
        return i >= 0 and n.first <= covered[i][1]
    notices[:] = [n for n in notices if n.kind != "mismatch" or not said(n)]
    if patches:
        spans = sorted((a, b) for a, b, _ in translations)
        if any(b > c for (_, b), (c, _) in zip(spans, spans[1:])):
            warn(0, len(s), "ambiguous")
            return Plan(doc, [], notices, done, short)
        paired = replace(
            doc, src=_bind(doc.src, patches), tgt=_bind(doc.tgt, translations), typed=False, counted=frozenset(counted)
        )
        notices = []
        for said in taken:
            warn(*said)
        result = _sound(paired, exact, missing)
        return result._replace(notices=notices + result.notices, lumped=lumped or result.lumped)
    # Translation no source here is waiting for, or whose source went, still stands in the box.
    owned = [block for block in blocks if block.keys]
    rights = [block.right for block in owned]
    near = None
    for x in idle if owned else ():
        if x in told:
            continue
        beside = owned[max(bisect_right(rights, x) - 1, 0)]
        if beside is not near:
            warn(beside.start, beside.end, "mismatch")
        near = beside
    if doc.by_line:  # said once: the adopted document no longer carries it
        result = Plan(replace(doc, by_line=False), pending, notices, done, short)
        return result._replace(notices=notices + kept_notices(s, result))
    return Plan(doc, pending, notices, done, short)


def _skipped(doc, a, b, prev, x):
    """Whether translation written at ``x`` for ``a:b`` leaves lines above it
    empty whose translation was taken out: it may be for any of them."""
    return (
        len(_NEWLINE.findall(doc.target[prev.right if prev else 0:x]))
        > len(_NEWLINE.findall(doc.source[prev.end if prev else 0:a]))
        and any(p.owners for p in _cut(_cut(doc.src, a)[1], b - a)[0])
    )


def asked(doc: Document, request) -> bool:
    """Whether some of the source sent with ``request`` now stands in a stretch
    that is asked about: its translation has no place."""
    for stretch in plan(doc).short:
        from_, to = stretch.paragraphs[0][0], stretch.paragraphs[-1][1]
        if any(p.request == request for p in _cut(_cut(doc.src, from_)[1], to - from_)[0]):
            return True
    return False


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
    landed = land_over(doc, request, sent, start, end, text, refs)
    return landed and landed[0]


def land_over(doc: Document, request, sent: str, start: int, end: int, text: str, refs=()):
    """``land``: (the document, the translation range written over or None)."""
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
            if slot.replace:
                return replace_pair(doc, a, b, *slot.replace, text, refs), slot.replace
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
                # A space already there is the following translation's first.
                elif prefix and right[:1].isspace() and (not right.strip() or right[1:2].isspace()):
                    x, prefix, right = x + 1, "", right[1:]
            if right.strip() and not _break(suffix):
                spaced = bool(suffix) or any(c.isspace() for c in doc.source[b - 1:b + 1])
                suffix = _seam(text, right) if spaced and not right[:1].isspace() else ""
            first, second = _pair(raw, text, refs=refs, drafted=True)
            new = _pieces(prefix) + second + _pieces(suffix)
            return replace(doc, src=_bind(doc.src, [(a, b, first)]),
                           target=doc.target[:x] + prefix + text + suffix + doc.target[x:],
                           tgt=_bind(doc.tgt, [(x, x, new)])), None
    return None


class Line(NamedTuple):
    """A non-blank target line and who wrote it: 'machine', 'edited', or 'hand'."""
    start: int
    end: int
    by: str
    stood: Stood | None


KEEP = object()  # sentinel for stand(): leave a line's stood attribute as-is


def _homes(doc: Document) -> dict[Owner, list[int]]:
    """First and last source line index each owner stands on."""
    lists: dict[int, tuple[tuple[Owner, ...], list[int]]] = {}
    rows = _rows(doc.source)
    line, pos = 0, 0
    for p in doc.src:
        while line < len(rows) and rows[line][1] <= pos:
            line += 1
        if p.owners:
            entry = lists.get(id(p.owners))
            if entry is not None:
                entry[1][1] = line
            else:
                lists[id(p.owners)] = (p.owners, [line, line])
        pos += len(p.text)
    found: dict[Owner, list[int]] = {}
    for owners, (first, last) in lists.values():
        for k in owners:
            span = found.get(k)
            if span is not None:
                span[1] = last
            else:
                found[k] = [first, last]
    return found


def target_lines(doc: Document) -> tuple[Line, ...]:
    """Who wrote each non-blank line of the target and how it stood."""
    for cached_doc, cached_lines in _lines_cache:
        if cached_doc is doc:
            return cached_lines
    drafts: dict[int, bool] = {}

    def drafted(owners: tuple[Owner, ...]) -> bool:
        hit = drafts.get(id(owners))
        if hit is None:
            hit = drafts[id(owners)] = any(k.baseline is not None for k in owners)
        return hit

    homes: dict[Owner, list[int]] | None = None

    def home(k: Owner) -> list[int] | None:
        nonlocal homes
        if homes is None:
            homes = _homes(doc)
        return homes.get(k)

    base_lines: dict[Owner, set[str]] = {}

    def wrote_line(k: Owner, text: str) -> bool:
        if k.baseline is None or text == k.baseline or not _break(k.baseline):
            return text == k.baseline
        parts = base_lines.get(k)
        if parts is None:
            parts = base_lines[k] = {part.strip() for part in _NEWLINE.split(k.baseline)}
        return text in parts

    it = iter(_ranges(doc.tgt))
    nxt = next(it, None)
    t = doc.target
    out: list[Line] = []
    for a, b in _rows(t):
        text = t[a:b]
        held: list[list] = []
        whole, machine, stood = True, False, None
        while nxt is not None and nxt[1] <= b:
            ra, rb, p = nxt
            nxt = next(it, None)
            if ra < a:
                continue
            if p.stood is not None and p.stood.text == text:
                stood = p.stood
            owners = p.owners
            n_own = len(owners)
            if not machine and n_own:
                machine = owners[0].baseline is not None if n_own == 1 else drafted(owners)
            if n_own != 1:
                whole = False
            elif held and held[-1][0] is owners[0]:
                held[-1][2] = rb
            else:
                held.append([owners[0], ra, rb])
        if whole:
            if len(held) == 1:
                whole = wrote_line(held[0][0], t[held[0][1]:held[0][2]])
            else:
                whole = bool(held) and all(
                    wrote_line(k, t[x:y]) and (
                        n == 0 or ((hk := home(k)) is not None
                                   and (hp := home(held[n - 1][0])) is not None
                                   and hp[1] == hk[0])
                    )
                    for n, (k, x, y) in enumerate(held)
                )
        out.append(Line(a, b, "machine" if whole else ("edited" if machine else "hand"), stood))
    result = tuple(out)
    _lines_cache.append((doc, result))
    if len(_lines_cache) > 4:
        _lines_cache.pop(0)
    return result


def apply_stood(doc: Document, marks: Sequence[tuple[int, int, Stood]]) -> Document:
    """Stamp ``marks`` (ascending ``(start, end, Stood)`` spans) onto ``doc.tgt``,
    cloning only the ``_Run`` blocks whose pieces actually change."""
    if not marks:
        return doc
    runs, i, pos, changed = [], 0, 0, False
    for run in doc.tgt.runs:
        end = pos + run.size
        while i < len(marks) and marks[i][1] <= pos:
            i += 1
        if i == len(marks) or marks[i][0] >= end:
            runs.append(run)
            pos = end
            continue
        items = []
        run_changed = False
        for p in run.items:
            at, pos = pos, pos + len(p.text)
            while i < len(marks) and marks[i][1] <= at:
                i += 1
            if i < len(marks) and marks[i][0] <= at and p.text.strip():
                want = marks[i][2]
                if p.stood != want:
                    p = p._replace(stood=want)
                    run_changed = True
            items.append(p)
        if run_changed:
            runs.append(_Run(tuple(items)))
            changed = True
        else:
            runs.append(run)
    return replace(doc, tgt=Parts(tuple(runs))) if changed else doc


def stand(doc: Document, kept) -> Document:
    """Stamp ``Stood(line_text, kept(line, index))`` onto target lines where ``kept`` is not ``KEEP``."""
    marks = []
    for idx, line in enumerate(target_lines(doc)):
        said = kept(line, idx)
        if said is not KEEP:
            want = Stood(doc.target[line.start:line.end], said)
            if line.stood != want:
                marks.append((line.start, line.end, want))
    return apply_stood(doc, marks)


def all_stood(doc: Document) -> bool:
    """Whether every non-blank piece in ``doc.tgt`` already carries a ``Stood`` mark."""
    return all(run.all_stood for run in doc.tgt.runs)


MANUAL = {"origin": "manual", "source_hash": None, "direction": None}


def guarded(doc: Document) -> bool:
    """Whether hand edits need protection: a machine baseline or non-null stood."""
    return any(run.guarded for run in doc.tgt.runs)


def keeping(doc: Document, nxt: Document) -> Document:
    """When an edit removes the last thing that called for protection, keep
    already-written/edited lines protected and mark brought lines ``False``
    so subsequent edits stay protected."""
    if not guarded(doc) or guarded(nxt):
        return nxt
    return stand(nxt, lambda line, _i: False if line.stood is not None else MANUAL)
