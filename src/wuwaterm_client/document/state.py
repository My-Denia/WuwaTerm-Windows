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
import time
from itertools import islice

from ..segmentation import WHITESPACE
from .ownership import Document, Owner, Parts, Unit, _changed, _keys, _pieces, _recover, _settled

VERSION = 2
_INK = re.compile(f"[^{''.join(map(re.escape, sorted(WHITESPACE)))}]")
_WS_STR = "".join(sorted(WHITESPACE))
_UNCERTAIN, _BY_LINE, _INFERRED = 1, 2, 4
_ORIGINAL, _MIXED = 1, 2


def _run_encoded(run):
    """Cached per-block runs and first-seen relative owner offsets for ``_Run``."""
    cached = run._encoded
    if cached is not None:
        return cached
    ws, ws_str = WHITESPACE, _WS_STR
    lead = 0
    spans = []
    first = []
    pos = 0
    seen_owners, seen_lists = set(), set()
    for p in run.items:
        text = p.text
        size = len(text)
        blank = 0 if (not size or text[0] not in ws) else size - len(text.lstrip(ws_str))
        if blank:
            if spans:
                spans[-1][0] += blank
            else:
                lead += blank
        if blank < size:
            po = p.owners
            if (spans and spans[-1][1] is po
                    and spans[-1][2] is p.original and spans[-1][3] is p.mixed):
                spans[-1][0] += size - blank
            else:
                spans.append([size - blank, po, p.original, p.mixed])
        if p.owners:
            oid = id(p.owners)
            if oid not in seen_lists:
                seen_lists.add(oid)
                for owner in p.owners:
                    if owner not in seen_owners:
                        seen_owners.add(owner)
                        first.append((owner, pos))
        pos += size
    cached = (lead, tuple(tuple(s) for s in spans), tuple(first))
    run._encoded = cached
    return cached


def encode(doc: Document, inferred: bool = False, *, draft: bool = True) -> dict:
    if doc.typed:
        doc = _settled(doc)  # only this session knows how it was written
    changed = set()
    if not draft:
        # What planning would recognise again must not be lost with its text.
        doc = _recover(_recover(doc, "source"), "target")
        changed = {k for _, _, keys in _changed(doc, _keys(doc.tgt)) for k in keys}
    attrs, attr_ids = [[0]], {((), False, False): 0}
    owners, owner_ids = [], {}

    lists = {}  # by identity first: hashing a long owner list for every piece adds up

    def attr(p_owners, p_original, p_mixed):
        quick = (id(p_owners), p_original, p_mixed)
        found = lists.get(quick)
        if found is not None:
            return found
        key = (p_owners, p_original, p_mixed)
        found = attr_ids.get(key)
        if found is None:
            entry = [_ORIGINAL * p_original | _MIXED * p_mixed]
            for owner in p_owners:
                oid = owner_ids.get(owner)
                if oid is None:
                    oid = len(owners)
                    owner_ids[owner] = oid
                    owners.append(owner)
                entry.append(oid)
            found = attr_ids[key] = len(attrs)
            attrs.append(entry)
        lists[quick] = found
        return found

    def runs(pieces, first=None):
        """[length, attr, ...] over the text. A run starts at a visible character
        whose attribute differs; whitespace stays with the run before it."""
        out, pos = [], 0
        blocks = pieces.runs if isinstance(pieces, Parts) else Parts.of(pieces).runs
        for idx, run in enumerate(blocks):
            if draft and idx and idx % 32 == 0:
                time.sleep(0)
            lead, spans, block_first = _run_encoded(run)
            if lead:
                if out:
                    out[-2] += lead
                else:
                    out.append(lead)
                    out.append(0)
            for span_len, po, orig, mixed in spans:
                k = attr(po, orig, mixed)
                if out and out[-1] == k:
                    out[-2] += span_len
                else:
                    out.append(span_len)
                    out.append(k)
            if first is not None:
                for owner, rel in block_first:
                    if owner not in first:
                        first[owner] = pos + rel
            pos += run.size
        return out

    at_source, at_target = {}, {}  # where each owner is first seen on each side
    source, target = runs(doc.src, at_source), runs(doc.tgt, at_target)
    cut = [[[text, runs(pieces)] for text, pieces in records] if draft else []
           for records in (doc.removed_src, doc.removed_tgt)]

    units, unit_ids, unit_at = [], {}, []
    for owner in owners:
        u = owner.unit
        uid = unit_ids.get(u)
        if uid is None:
            uid = len(units)
            unit_ids[u] = uid
            units.append(u)
            unit_at.append([None, None])
        spot = unit_at[uid]
        pos = at_source.get(owner)
        if pos is not None and (spot[0] is None or pos < spot[0]):
            spot[0] = pos
        pos = at_target.get(owner)
        if pos is not None and (spot[1] is None or pos < spot[1]):
            spot[1] = pos

    doc_source, doc_target = doc.source, doc.target

    def held(text, body, pos, keep):
        """``[offset, length]`` when the text stands there; else the text if it
        is kept and known, or None. ``pos`` is its first owned piece, so what
        leads it is blank as the module splits, not as runs are."""
        if text and pos is not None:
            if text[0].isspace():
                pos -= len(text) - len(text.lstrip())
            if pos >= 0 and body.startswith(text, pos):
                return [pos, len(text)]
            if not keep:  # every word of it is still here, only spaced otherwise
                words = _INK.findall(text)
                keep = words == [m[0] for m in islice(_INK.finditer(body, max(pos, 0)), len(words))]
        return (text or None) if keep else None

    # A pair is whole while each of its owners still has both sides.
    both = [owner in at_source and owner in at_target for owner in owners]
    standing = [0] * len(units)
    for owner, two in zip(owners, both):
        standing[unit_ids[owner.unit]] += two
    stale = {owner.unit for owner in changed}
    whole = [n >= (unit.lines[0] if unit.lines[0] == unit.lines[1] else 1) for unit, n in zip(units, standing)]

    written = []
    for idx, (unit, at, full) in enumerate(zip(units, unit_at, whole)):
        if draft and idx and idx % 500 == 0:
            time.sleep(0)
        x, y = at
        hs = held(unit.source, doc_source, x, draft or (full and unit not in stale))
        ht = held(unit.target, doc_target, y, draft)
        if unit.baseline is None:
            hb = None
        elif unit.baseline == unit.target and (draft or not full):
            hb = ht
        else:
            hb = held(unit.baseline, doc_target, y, draft or full)
        written.append([hs, ht, hb])

    listed = []
    for idx, (owner, two) in enumerate(zip(owners, both)):
        if draft and idx and idx % 500 == 0:
            time.sleep(0)
        i = unit_ids[owner.unit]
        unit = units[i]
        u_at = unit_at[i]
        ox, oy = at_source.get(owner), at_target.get(owner)
        w = written[i]
        o_says = draft or (two and owner not in changed)
        u_says = draft or (whole[i] and unit not in stale)
        hs = w[0] if (owner.source == unit.source and ox == u_at[0] and o_says == u_says) else held(
            owner.source, doc_source, ox, o_says)
        ht = w[1] if (owner.target == unit.target and oy == u_at[1]) else held(
            owner.target, doc_target, oy, draft)
        if owner.baseline is None:
            hb = None
        elif owner.baseline == unit.baseline and oy == u_at[1] and (draft or two == whole[i]):
            hb = w[2]
        else:
            hb = held(owner.baseline, doc_target, oy, draft or two)
        mine = [hs, ht, hb]
        listed.append(i if mine == w else [i, hs, ht, hb])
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


def written_by_hand(state: dict, lines) -> dict:
    """Return ``state`` with owners covering ``lines`` (ascending) marked as
    having no machine baseline (``None``), so they reopen as hand-written."""
    if not lines:
        return state
    mine: set[int] = set()
    at = i = 0
    target, attrs = state["target"], state["attrs"]
    for r in range(0, len(target), 2):
        while i < len(lines) and lines[i].end <= at:
            i += 1
        at += target[r]
        if i < len(lines) and lines[i].start < at:
            mine.update(attrs[target[r + 1]][1:])
    if not mine:
        return state
    units = state["units"]
    owners = []
    for oid, owner in enumerate(state["owners"]):
        if oid not in mine:
            owners.append(owner)
        elif type(owner) is int:
            u = units[owner]
            owners.append([owner, u[0], u[1], None])
        else:
            owners.append([owner[0], owner[1], owner[2], None])
    return {**state, "owners": owners}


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
