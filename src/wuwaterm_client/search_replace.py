"""Pure-Python in-editor search and scoped replace for manuscript text.

No Qt, no HTTP: offsets are Unicode scalar indices matching Python ``str`` and
``document_edits`` edit transactions, so astral characters (emoji) and CRLF
sequences never shift match boundaries or undo splices.

Only the explicitly selected match or the user's chosen segment can be
changed. Search results are ordered and replacements form one edit.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

SearchSide = Literal["source", "target"]


@dataclass(frozen=True)
class SearchMatch:
    """One match of a query in ``source`` or ``target`` using scalar offsets."""

    side: SearchSide
    start: int
    end: int
    text: str

    def span(self) -> dict[str, int | str]:
        """Span mapping accepted by ``LosslessEditor.select_raw_span``."""
        return {"start": self.start, "end": self.end, "text": self.text}


@dataclass(frozen=True)
class ReplaceResult:
    """Actual changed ranges in right-to-left order for one native edit."""

    text: str
    edits: list[tuple[SearchSide, int, int, int]]
    new_cursor_offset: int


def find_matches(
    text: str,
    query: str,
    *,
    side: SearchSide = "target",
    case_sensitive: bool = False,
    scope: tuple[int, int] | None = None,
    selected_start: int | None = None,
) -> list[SearchMatch]:
    """Literal matches. Even in overlapping text, honour a selection made in the editor."""
    if side not in ("source", "target"):
        raise ValueError(f"unsupported search side: {side!r}")
    if not query or not text:
        return []
    start, end = scope or (0, len(text))
    ranges = [(start, end)]
    if selected_start is not None:
        if not start <= selected_start <= end - len(query):
            return []
        ranges = [(start, selected_start), (selected_start, end)]
    pattern = re.compile(re.escape(query), 0 if case_sensitive else re.IGNORECASE)
    return [
        SearchMatch(side, hit.start(), hit.end(), hit.group())
        for a, b in ranges for hit in pattern.finditer(text, a, b)
    ]


def next_match_index(
    matches: Sequence[SearchMatch],
    *,
    current_index: int | None = None,
    cursor_offset: int | None = None,
    forward: bool = True,
) -> int | None:
    """Choose the next or previous match index, wrapping around at the ends."""
    if not matches:
        return None
    count = len(matches)
    if current_index is not None and 0 <= current_index < count:
        return (current_index + (1 if forward else -1)) % count
    if cursor_offset is not None:
        if forward:
            for idx, match in enumerate(matches):
                if match.start >= cursor_offset:
                    return idx
            return 0
        for idx in range(count - 1, -1, -1):
            if matches[idx].start < cursor_offset:
                return idx
        return count - 1
    return 0 if forward else count - 1


def replace_matches(text: str, matches: Sequence[SearchMatch], replacement: str) -> ReplaceResult | None:
    """Validate against the current editor text before applying any replacements."""
    chunks: list[str] = []
    edits = []
    cursor = last_end = delta = 0
    for match in matches:
        if (not cursor <= match.start < match.end <= len(text)
                or text[match.start:match.end] != match.text or match.side != matches[0].side):
            raise ValueError("match span is stale or out of range")
        chunks.extend((text[cursor:match.start], replacement))
        cursor = match.end
        if match.text != replacement:
            edits.append((match.side, match.start, match.end, len(replacement)))
            delta += len(replacement) - len(match.text)
            last_end = match.end + delta
    if not edits:
        return None
    chunks.append(text[cursor:])
    edits.reverse()
    return ReplaceResult("".join(chunks), edits, last_end)
