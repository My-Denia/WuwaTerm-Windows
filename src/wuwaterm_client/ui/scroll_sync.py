"""Qt maps the visible line inside a linked passage. Only the owning
document can supply the counterpart, including one moved out of order.
Unlinked drafts can follow line numbers or scrollbar fractions for
reading without creating a translation relationship.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from PySide6.QtCore import QObject, Signal

from ..document.ownership import Document
from .editor_widget import LosslessEditor


def map_offset(origin: LosslessEditor, follower: LosslessEditor, offset: int, bounds) -> int | None:
    """Qt already indexes each line, including the ones outside the viewport."""
    if bounds is None:
        if origin.blockCount() != follower.blockCount():
            return None
        a, b = 0, len(origin.raw_text())
        c, d = 0, len(follower.raw_text())
    else:
        (a, b), (c, d) = bounds
    if offset <= a:
        return c
    if offset >= b:
        return d

    def block(editor, at):
        return editor.document().findBlock(editor.position_of_raw_offset(at)).blockNumber()

    first = block(origin, a)
    lines = block(origin, b) - first
    if lines and lines == block(follower, d) - block(follower, c):
        delta = block(origin, offset) - first

        def line(editor, n, start, end):
            row = editor.document().findBlockByNumber(n)
            return (max(start, editor.raw_offset_at_position(row.position())),
                    min(end, editor.raw_offset_at_position(row.position() + row.length() - 1)))

        a, b = line(origin, first + delta, a, b)
        c, d = line(follower, block(follower, c) + delta, c, d)
    return c if b <= a else round(c + (offset - a) * (d - c) / (b - a))


class ScrollSync(QObject):
    """Keep two editors' vertical scroll positions in step."""

    toggled = Signal(bool)

    def __init__(self, source: LosslessEditor, target: LosslessEditor, document: Callable[[], Document],
                 parent: QObject | None = None, *, paused: Callable[[], bool] | None = None) -> None:
        super().__init__(parent)
        self._source = source
        self._target = target
        self._document = document
        self._paused = paused or (lambda: False)
        self._enabled = True
        self._lock = False
        self._suspended = 0
        source.verticalScrollBar().valueChanged.connect(lambda _value: self._follow(source))
        target.verticalScrollBar().valueChanged.connect(lambda _value: self._follow(target))

    # -- the switch --------------------------------------------------------
    def is_enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self._enabled:
            return
        self._enabled = enabled
        self.toggled.emit(enabled)
        if enabled:
            # Turning it on lines the target up with the source at once.
            self._follow(self._source)

    @contextmanager
    def suspended(self) -> Iterator[None]:
        """Scroll both editors on purpose without either one dragging the other."""
        self._suspended += 1
        try:
            yield
        finally:
            self._suspended -= 1

    # -- following ---------------------------------------------------------
    def _follow(self, origin: LosslessEditor) -> None:
        if not self._enabled or self._lock or self._suspended:
            return
        follower = self._target if origin is self._source else self._source
        # Only editors on screen follow each other. A closed window's scroll
        # bars still change while it is torn down, and its editors must not
        # be asked for positions then.
        if not (origin.isVisible() and follower.isVisible()) or self._paused():
            return
        self._lock = True
        try:
            top = origin.raw_offset_at_top()
            if top is None:
                return
            doc = self._document()
            bounds = doc.query("reading", side=origin.side, at=top) if doc.info["linked"] else None
            position = map_offset(origin, follower, top, bounds)
            if position is None:
                self._by_ratio(origin, follower)
            else:
                follower.scroll_to_raw_offset(position)
        finally:
            self._lock = False

    @staticmethod
    def _by_ratio(origin: LosslessEditor, follower: LosslessEditor) -> None:
        source_bar, follower_bar = origin.verticalScrollBar(), follower.verticalScrollBar()
        span = source_bar.maximum() - source_bar.minimum()
        ratio = 0.0 if span <= 0 else (source_bar.value() - source_bar.minimum()) / span
        follower_bar.setValue(round(follower_bar.minimum()
                                    + ratio * (follower_bar.maximum() - follower_bar.minimum())))
