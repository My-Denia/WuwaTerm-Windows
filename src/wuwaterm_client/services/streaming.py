"""Document wire offsets count visible Unicode scalars, never local markup."""

from bisect import bisect_left, bisect_right
import re

from ..knowledge import PromptReferences

_BOUNDARY = re.compile(
    r"(?<!\{)\{(?:[0-9]+|[A-Za-z_]\w*)\}(?!\})"
    r"|</?(?:b|i|u|s|br|color|size)(?:=[#a-zA-Z0-9.]+)?\s*/?>"
)


def visible(text):
    return _BOUNDARY.sub("", text)


def pending_ranges(body):
    """Subtract the wire's ordered completed ranges from each requested span."""
    spans = body.get("scope", (dict(start=0, end=len(body["source"])),))
    done = iter(body["done"])
    row = next(done, None)
    result = []
    for span in spans:
        pos, end = span["start"], span["end"]
        while row and row["start"] < end:
            if pos < row["start"]:
                result.append((pos, row["start"]))
            pos = max(pos, row["end"])
            if row["end"] > end:
                break
            row = next(done, None)
        if pos < end:
            result.append((pos, end))
    return result


class DocumentText:
    def __init__(self, raw):
        self.raw = raw
        self.source = visible(raw)
        self.tags = []
        self.at = []
        self.ends = []
        self.removed = [0]
        for match in _BOUNDARY.finditer(raw):
            self.tags.append(match.group())
            self.at.append(match.start() - self.removed[-1])
            self.ends.append(match.end())
            self.removed.append(self.removed[-1] + len(match.group()))

    def offset(self, raw):
        return raw - self.removed[bisect_right(self.ends, raw)]

    def _before(self, at):
        """How many tags come before visible offset ``at``. A closing tag right
        there closes what precedes it, so it is one of them."""
        count = bisect_left(self.at, at)
        while at and count < len(self.tags) and self.at[count] == at and self.tags[count].startswith("</"):
            count += 1
        return count

    def original(self, at):
        if at == len(self.source):
            return len(self.raw)
        return at + self.removed[self._before(at)]

    def fields(self):
        return dict(source=self.source, structures=[dict(at=i, hint="") for i in self.at])

    def restore(self, event, *, start=None, end=None):
        a, b = event["start"], event["end"]
        lo, hi = event["core_start"], event["core_end"]
        if not self.tags:
            return self.source[a:lo] + event["text"] + self.source[hi:b]
        # Reinsert even groups too large for Core to include in parts.
        first = self._before(a)
        last = len(self.tags) if b == len(self.source) else self._before(b)
        if start is not None:
            first = bisect_right(self.ends, start)
            last = bisect_right(self.ends, end)
        parts = event.get("parts")
        if not parts and event["text"]:
            raise ValueError("missing protected parts")
        translated = {p["index"]: p["text"] for p in parts or ()}
        out = []
        for i in range(first, last + 1):
            start = max(a, self.at[i - 1] if i else 0)
            end = min(b, self.at[i] if i < len(self.tags) else b)
            out.append(self.source[start : min(end, lo)])
            if max(start, lo) < min(end, hi) and i not in translated:
                raise ValueError("missing protected text")
            out.append(translated.get(i, ""))
            out.append(self.source[max(start, hi) : end])
            if i < last:
                out.append(self.tags[i])
        return "".join(out)


def references(event, direction):
    raw = event.get("prompt_references")
    if not raw:
        return None, []
    refs = PromptReferences.from_json(raw)
    other = "en" if direction == "zh" else "zh"
    return refs, [
        dict(kind=r.kind, source=r.source or getattr(r, other), target=getattr(r, direction)) for r in refs.items
    ]
