"""A Document as plain JSON that leaves out its two texts.

``encode`` writes which source every translated character belongs to; ``decode``
rebuilds the same Document over the same texts, or returns None when the state
does not fit them. Requests in flight are not kept. Offsets and lengths count
Unicode scalars, and blank is the kernel's WHITESPACE. The layout is shared with
the web client, byte for byte: see contracts/translation-state.json.

A crash draft keeps what was deleted or changed, so that a line put back is
itself again. A manuscript file (``draft=False``) is sent to other people: it
leaves out the records of cut lines, and every source or translation text that
no longer stands in the document is null there (read as empty, which never
equals the document). The only old text it keeps is the machine's draft of a
translation that has changed, while its pair is still whole; where a machine's
translation is null, reading takes that draft for it. A text whose words all
still stand at its place, only blanks or line breaks different, is in the
document and is written as the string: a line split in two must not read back as
changed.
"""

from __future__ import annotations

import re
from itertools import islice

from ..segmentation import WHITESPACE
from .ownership import Document, Owner, Parts, Unit, _changed, _keys, _pieces, _recover

VERSION = 2
_INK = re.compile(f"[^{''.join(map(re.escape, sorted(WHITESPACE)))}]")
_UNCERTAIN, _BY_LINE, _INFERRED = 1, 2, 4
_ORIGINAL, _MIXED = 1, 2


def _lead(text):
    """How many blank characters ``text`` starts with."""
    ink = _INK.search(text)
    return len(text) if ink is None else ink.start()


def encode(doc: Document, inferred: bool = False, *, draft: bool = True) -> dict:
    changed = set()
    if not draft:
        # What planning would recognise again must not be lost with its text.
        doc = _recover(_recover(doc, "source"), "target")
        changed = {k for _, _, keys in _changed(doc, _keys(doc.tgt)) for k in keys}
    attrs, attr_ids = [[0]], {((), False, False): 0}
    owners, owner_ids = [], {}

    lists = {}  # by identity first: hashing a long owner list for every piece adds up

    def attr(p):
        quick = (id(p.owners), p.original, p.mixed)
        found = lists.get(quick)
        if found is not None:
            return found
        key = (p.owners, p.original, p.mixed)
        found = attr_ids.get(key)
        if found is None:
            entry = [_ORIGINAL * p.original | _MIXED * p.mixed]
            for owner in p.owners:
                if owner not in owner_ids:
                    owner_ids[owner] = len(owners)
                    owners.append(owner)
                entry.append(owner_ids[owner])
            found = attr_ids[key] = len(attrs)
            attrs.append(entry)
        lists[quick] = found
        return found

    def runs(pieces, first=None):
        """[length, attr, ...] over the text. A run starts at a visible character
        whose attribute differs; whitespace stays with the run before it."""
        out, pos, read = [], 0, set()  # owner lists already noted: a rewrite repeats one
        for p in pieces:
            size = len(p.text)
            # Only the leading blanks join the previous run: a blank piece of the
            # module can also hold controls the shared constant counts as visible.
            blank = _lead(p.text)
            if blank:
                if out:
                    out[-2] += blank
                else:
                    out += [blank, 0]
            if blank < size:
                k = attr(p)
                if out and out[-1] == k:
                    out[-2] += size - blank
                else:
                    out += [size - blank, k]
            if first is not None and id(p.owners) not in read:
                read.add(id(p.owners))
                for owner in p.owners:
                    first.setdefault(owner, pos)
            pos += size
        return out

    at_source, at_target = {}, {}  # where each owner is first seen on each side
    source, target = runs(doc.src, at_source), runs(doc.tgt, at_target)
    cut = [[[text, runs(pieces)] for text, pieces in records] if draft else []
           for records in (doc.removed_src, doc.removed_tgt)]

    units, unit_ids, unit_at = [], {}, []
    for owner in owners:
        if owner.unit not in unit_ids:
            unit_ids[owner.unit] = len(units)
            units.append(owner.unit)
            unit_at.append([None, None])
        spot = unit_at[unit_ids[owner.unit]]
        for side, seen in enumerate((at_source, at_target)):
            pos = seen.get(owner)
            if pos is not None and (spot[side] is None or pos < spot[side]):
                spot[side] = pos

    def held(text, body, pos, keep):
        """``[offset, length]`` when the text stands there; else the text if it
        is kept and known, or None. ``pos`` is its first owned piece, so what
        leads it is blank as the module splits, not as runs are."""
        if text and pos is not None:
            pos -= len(text) - len(text.lstrip())
            if pos >= 0 and body.startswith(text, pos):
                return [pos, len(text)]
            if not keep:  # every word of it is still here, only spaced otherwise
                words = _INK.findall(text)
                keep = words == [m[0] for m in islice(_INK.finditer(body, max(pos, 0)), len(words))]
        return (text or None) if keep else None

    def texts(item, at, whole, says):
        """``says``: the source standing still says what it was written from, so
        it is quoted also out of place."""
        x, y = at
        return [held(item.source, doc.source, x, draft or says), held(item.target, doc.target, y, draft),
                None if item.baseline is None else held(item.baseline, doc.target, y, draft or whole)]

    # A pair is whole while each of its owners still has both sides.
    both = [owner in at_source and owner in at_target for owner in owners]
    standing = [0] * len(units)
    for owner, two in zip(owners, both):
        standing[unit_ids[owner.unit]] += two
    stale = {owner.unit for owner in changed}
    whole = [n >= (unit.lines[0] if unit.lines[0] == unit.lines[1] else 1) for unit, n in zip(units, standing)]
    written = [texts(unit, at, full, full and unit not in stale) for unit, at, full in zip(units, unit_at, whole)]

    listed = []
    for owner, two in zip(owners, both):
        i = unit_ids[owner.unit]
        mine = texts(owner, (at_source.get(owner), at_target.get(owner)), two, two and owner not in changed)
        listed.append(i if mine == written[i] else [i, *mine])
    return {
        "version": VERSION,
        "flags": _UNCERTAIN * doc.uncertain | _BY_LINE * doc.by_line | _INFERRED * inferred,
        "source": source,
        "target": target,
        "attrs": attrs,
        "owners": listed,
        "units": [[*said, int(unit.human), *unit.lines,
                   [[ref["kind"], ref["source"], ref["target"]] for ref in unit.refs]]
                  for unit, said in zip(units, written)],
        "removed_source": cut[0],
        "removed_target": cut[1],
    }


def _count(value, limit=None):
    """``value`` as a non-negative int below ``limit``."""
    if type(value) is not int or value < 0 or (limit is not None and value >= limit):
        raise ValueError("invalid translation state")
    return value


def _string(value):
    if type(value) is not str:
        raise ValueError("invalid translation state")
    return value


def _list(value):
    if type(value) is not list:
        raise ValueError("invalid translation state")
    return value


def decode(state, source: str, target: str) -> tuple[Document, bool] | None:
    """The Document and whether its pairing was still unsaid, or None."""
    try:
        version = _count(state["version"])
        if version not in (1, VERSION):
            return None
        # Version 1 wrote a non-null owner baseline even for translations of unknown
        # origin; ignore v1 owner baselines so nothing from v1 is written over,
        # while keeping unit.baseline for hand-edit diffs.
        trusted = version == VERSION
        flags = _count(state["flags"], 8)

        def text(value, body):
            if value is None:
                return None
            if type(value) is list:
                pos, size = value
                if _count(pos) + _count(size) > len(body):
                    raise ValueError("invalid translation state")
                return body[pos:pos + size]
            return _string(value)

        def texts(entry):
            x, y, base = entry
            return text(x, source) or "", text(y, target) or "", text(base, target)

        units = []
        for x, y, base, human, m, n, refs in _list(state["units"]):
            refs = tuple(dict(kind=_string(k), source=_string(s), target=_string(t)) for k, s, t in _list(refs))
            human = bool(_count(human, 2))
            x, y, base = texts((x, y, base))
            # A machine's translation is its own draft, which a file keeps.
            y = y or ("" if human else base or "")
            units.append(Unit(x, y, base, refs, human, (_count(m), _count(n))))
        owners = []
        for entry in _list(state["owners"]):
            if type(entry) is int:
                unit = units[_count(entry, len(units))]
                # An owner's texts are stripped; its unit keeps the indent.
                owners.append(Owner(unit, unit.source.strip(), unit.target.strip(),
                                    unit.baseline if trusted else None))
            else:
                i, *rest = entry
                unit = units[_count(i, len(units))]
                x, y, base = texts(rest)
                y = y or ("" if unit.human else (base or "").strip())
                owners.append(Owner(unit, x, y, base if trusted else None))
        attrs = []
        for bits, *ids in _list(state["attrs"]):
            bits = _count(bits, 4)
            attrs.append((tuple(owners[_count(i, len(owners))] for i in ids),
                          bool(bits & _ORIGINAL), bool(bits & _MIXED)))

        def pieces(runs, body):
            out, pos = [], 0
            if len(_list(runs)) % 2:
                raise ValueError("invalid translation state")
            for i in range(0, len(runs), 2):
                size, k = _count(runs[i]), _count(runs[i + 1], len(attrs))
                if not size:
                    raise ValueError("invalid translation state")
                out.extend(_pieces(body[pos:pos + size], *attrs[k]))
                pos += size
            if pos != len(body):
                raise ValueError("invalid translation state")
            return tuple(out)

        cut = [tuple((_string(value), pieces(runs, value)) for value, runs in _list(state[key]))
                   for key in ("removed_source", "removed_target")]
        doc = Document(source, target, Parts.of(pieces(state["source"], source)),
                       Parts.of(pieces(state["target"], target)),
                       bool(flags & _UNCERTAIN), bool(flags & _BY_LINE), *cut)
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    return doc, bool(flags & _INFERRED)
