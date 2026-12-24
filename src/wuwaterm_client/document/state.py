"""A Document as plain JSON that leaves out its two texts.

``encode`` writes which source every translated character belongs to; ``decode``
rebuilds the same Document over the same texts, or returns None when the state
does not fit them. Requests in flight are not kept. Offsets and lengths count
Unicode scalars, and blank is the kernel's WHITESPACE. The layout is shared with
the web client, byte for byte: see contracts/translation-state.json.

A crash draft keeps the lines cut from the manuscript, so that one pasted back
is itself again. A manuscript file (``removed=False``) is sent to other people:
it leaves out the records of cut lines and whatever only they refer to.
"""

from __future__ import annotations

import re

from ..segmentation import WHITESPACE
from .ownership import Document, Owner, Parts, Unit, _pieces

VERSION = 1
_INK = re.compile(f"[^{''.join(map(re.escape, sorted(WHITESPACE)))}]")
_UNCERTAIN, _BY_LINE, _INFERRED = 1, 2, 4
_ORIGINAL, _MIXED = 1, 2


def _lead(text):
    """How many blank characters ``text`` starts with."""
    ink = _INK.search(text)
    return len(text) if ink is None else ink.start()


def encode(doc: Document, inferred: bool = False, *, removed: bool = True) -> dict:
    attrs, attr_ids = [[0]], {((), False, False): 0}
    owners, owner_ids = [], {}

    def attr(p):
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
        return found

    def runs(pieces, first=None):
        """[length, attr, ...] over the text. A run starts at a visible character
        whose attribute differs; whitespace stays with the run before it."""
        out, pos = [], 0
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
            if first is not None:
                for owner in p.owners:
                    first.setdefault(owner, pos)
            pos += size
        return out

    at_source, at_target = {}, {}  # where each owner is first seen on each side
    source, target = runs(doc.src, at_source), runs(doc.tgt, at_target)
    cut = [[[text, runs(pieces)] for text, pieces in records] if removed else []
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

    def held(text, body, pos):
        """``[offset, length]`` when the text stands there, else the text."""
        if text and pos is not None:
            pos -= _lead(text)
            if pos >= 0 and body.startswith(text, pos):
                return [pos, len(text)]
        return text

    def texts(item, at):
        x, y = at
        return [held(item.source, doc.source, x), held(item.target, doc.target, y),
                held(item.baseline, doc.target, y)]

    listed = []
    for owner in owners:
        unit, i = owner.unit, unit_ids[owner.unit]
        same = (owner.source, owner.target, owner.baseline) == (unit.source, unit.target, unit.baseline)
        listed.append(i if same else [i, *texts(owner, (at_source.get(owner), at_target.get(owner)))])
    return {
        "version": VERSION,
        "flags": _UNCERTAIN * doc.uncertain | _BY_LINE * doc.by_line | _INFERRED * inferred,
        "source": source,
        "target": target,
        "attrs": attrs,
        "owners": listed,
        "units": [[*texts(unit, at), int(unit.human), *unit.lines,
                   [[ref["kind"], ref["source"], ref["target"]] for ref in unit.refs]]
                  for unit, at in zip(units, unit_at)],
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


def decode(state, source: str, target: str) -> tuple[Document, bool] | None:
    """The Document and whether its pairing was still unsaid, or None."""
    try:
        if _count(state["version"]) != VERSION:
            return None
        flags = _count(state["flags"], 8)

        def text(value, body, optional=False):
            if value is None and optional:
                return None
            if type(value) is list:
                pos, size = value
                if _count(pos) + _count(size) > len(body):
                    raise ValueError("invalid translation state")
                return body[pos:pos + size]
            return _string(value)

        def texts(entry):
            x, y, base = entry
            return text(x, source), text(y, target), text(base, target, optional=True)

        units = []
        for x, y, base, human, m, n, refs in state["units"]:
            refs = tuple(dict(kind=_string(k), source=_string(s), target=_string(t)) for k, s, t in refs)
            units.append(Unit(*texts((x, y, base)), refs, bool(_count(human, 2)), (_count(m), _count(n))))
        owners = []
        for entry in state["owners"]:
            if type(entry) is int:
                unit = units[_count(entry, len(units))]
                owners.append(Owner(unit, unit.source, unit.target, unit.baseline))
            else:
                i, *rest = entry
                owners.append(Owner(units[_count(i, len(units))], *texts(rest)))
        attrs = []
        for bits, *ids in state["attrs"]:
            bits = _count(bits, 4)
            attrs.append((tuple(owners[_count(i, len(owners))] for i in ids),
                          bool(bits & _ORIGINAL), bool(bits & _MIXED)))

        def pieces(runs, body):
            out, pos = [], 0
            if type(runs) is not list or len(runs) % 2:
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

        cut = [tuple((_string(value), pieces(runs, value)) for value, runs in state[key])
                   for key in ("removed_source", "removed_target")]
        doc = Document(source, target, Parts.of(pieces(state["source"], source)),
                       Parts.of(pieces(state["target"], target)),
                       bool(flags & _UNCERTAIN), bool(flags & _BY_LINE), *cut)
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    return doc, bool(flags & _INFERRED)
