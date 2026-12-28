"""Compare native units in each editor's reading order. The editor owns undo."""
from PySide6.QtCore import QItemSelectionModel, QPoint, QSignalBlocker, QStringListModel, Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QListView, QPushButton, QVBoxLayout

from .editor_widget import LosslessEditor

LABELS = {"proposal": "待核对", "changed": "原文已改", "linked": "已对应", "omitted": "已跳过",
          "pending": "待译", "uncertain": "待核对", "loose": "未对应"}


class PairingDialog(QDialog):
    def __init__(self, parent, edits, can_translate, apply):
        super().__init__(parent)
        self.setWindowTitle("核对原文与译文")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(800, 536)
        self.edits, self.apply, self.can_translate = edits, apply, can_translate
        self.initial = edits.ownership
        layout = QVBoxLayout(self)
        tools = QHBoxLayout()
        layout.addLayout(tools)
        guide = QHBoxLayout()
        self.intro = QLabel(self)
        self.intro.setWordWrap(True)
        guide.addWidget(self.intro, 1)
        layout.addLayout(guide)
        columns = QHBoxLayout()
        layout.addLayout(columns, 1)
        self.lists, self.labels, self.previews = [], [], []
        self.displayed = [None, None]
        for title in ("原文", "译文"):
            column = QVBoxLayout()
            columns.addLayout(column, 1)
            body = QListView(self)
            body.setAccessibleName(title)
            body.setSelectionMode(QListView.SelectionMode.ContiguousSelection)
            body.setEditTriggers(QListView.EditTrigger.NoEditTriggers)
            body.setUniformItemSizes(True)
            body.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            body.setResizeMode(QListView.ResizeMode.Adjust)
            body.setModel(QStringListModel(body))
            label = QLabel(title, self)
            label.setBuddy(body)
            preview = LosslessEditor(self)
            preview.selectionChanged.connect(self.actions_for_selection)
            preview.setReadOnly(True)
            preview.setAccessibleName(title + "全文选段")
            preview.setMaximumHeight(8 * max(18, preview.fontMetrics().lineSpacing()))
            column.addWidget(label)
            column.addWidget(body, 1)
            column.addWidget(preview)
            self.lists.append(body)
            self.labels.append(label)
            self.previews.append(preview)
            body.selectionModel().selectionChanged.connect(self.refresh)
            body.doubleClicked.connect(lambda: self.choose("locate"))

        for side, body in enumerate(self.lists):
            other = self.lists[1 - side].verticalScrollBar()
            body.verticalScrollBar().valueChanged.connect(
                lambda value, bar=other: bar.setValue(value) if self.together else None)

        choices = QHBoxLayout()
        choices.addStretch()
        layout.addLayout(choices)
        self.buttons = {}
        for key, text in (("undo", "撤销"), ("redo", "重做"), ("locate", "定位正文"), ("clear", "取消选择"),
                          ("close", "完成"), ("next", ""), ("confirm", ""), ("translate", ""), ("divide", ""),
                          ("release", "解除对应"), ("pending", "留待翻译"), ("omit", "跳过选段"),
                          ("order", "按顺序配对"), ("align", "配成一组")):
            if key == "locate":
                tools.addStretch()
            button = QPushButton(text, self)
            button.setAutoDefault(False)
            button.clicked.connect(lambda checked=False, k=key: self.choose(k))
            self.buttons[key] = button
            row = guide if key == "next" else tools if key in ("undo", "redo", "locate", "clear", "close") else choices
            row.addWidget(button)
        self.buttons["next"].setToolTip("定位下一处待核对的原文或未对应的译文（F4）")
        self.buttons["align"].setToolTip("配对当前选中的文字（Ctrl+Enter）")
        self.buttons["undo"].setShortcut(QKeySequence.StandardKey.Undo)
        self.buttons["redo"].setShortcut(QKeySequence.StandardKey.Redo)
        self.render()

    def render(self):
        previous = getattr(self, "lanes", None)
        self.document = doc = self.edits.ownership
        self.lanes = doc.query("layout")
        left, right = self.lanes
        self.proposals = sum(c["kind"] == "proposal" for c in left)
        self.buttons["confirm"].setText(f"按顺序确认 {self.proposals} 对")
        self.together = len(left) == len(right) and all(c["other"] == i for i, c in enumerate(left))
        self.attention = [(0, i) for i, c in enumerate(left) if c["kind"] in ("changed", "uncertain", "proposal")]
        self.attention.extend((1, i) for i, c in enumerate(right) if c["kind"] == "loose")
        self.buttons["next"].setText(f"下一处待核对（{len(self.attention)}）")
        self.buttons["next"].setShortcut(QKeySequence("F4"))
        self.buttons["next"].setVisible(bool(self.attention))
        for side, body in enumerate(self.lists):
            lane = self.lanes[side]
            text = (doc.source, doc.target)[side]
            row = body.indexAt(QPoint(1, 1)).row()
            top = previous[side][row]["span"][0] if previous and row >= 0 else None
            preview = []
            for i, cell in enumerate(lane, 1):
                a, b = cell["span"]
                other = cell["other"]
                number = "" if other is None else f" ↔ {other + 1}"
                snippet = " ".join(text[a:min(b, a + 120)].split())
                preview.append(f"{i}　{LABELS[cell['kind']]}{number}　{snippet}")
            with QSignalBlocker(body.selectionModel()):
                body.model().setStringList(preview)
            if top is None:
                first = next((i for i, c in enumerate(lane) if c["kind"] not in ("linked", "omitted")), None)
            else:
                first = next((i for i, c in enumerate(lane) if c["span"][1] > top), None)
            if first is not None:
                body.scrollTo(body.model().index(first), QListView.ScrollHint.PositionAtTop)
        self.refresh()

    def refresh(self):
        self.selected = [[i.row() for i in view.selectedIndexes()] for view in self.lists]
        doc = self.document
        for side, preview in enumerate(self.previews):
            span = self.span(side)
            lane, body = self.lanes[side], self.lists[side]
            label = f"{body.accessibleName()} · {len(lane)}"
            if not span and len(self.selected[1 - side]) == 1:
                other = self.lanes[1 - side][self.selected[1 - side][0]]["other"]
                if other is not None:
                    span = tuple(lane[other]["span"])
                    label += f"　预览第 {other + 1} 段"
                    if not self.together:
                        body.scrollTo(body.model().index(other))
            self.labels[side].setText(label)
            preview.setVisible(any(self.selected))
            # Choosing a row on the other side must preserve this selection.
            if span != self.displayed[side]:
                self.displayed[side] = span
                with QSignalBlocker(preview):
                    preview.set_raw_text((doc.source, doc.target)[side][slice(*span)] if span else "")
        self.actions_for_selection()

    def actions_for_selection(self):
        cut = [p.textCursor().hasSelection() for p in self.previews]
        partial = any(cut)
        a, b = (len(rows) or int(selected) for rows, selected in zip(self.selected, cut))
        doc, btn = self.document, self.buttons
        cell = self.lanes[0][self.selected[0][0]] if not partial and a == 1 and not b else None
        # The second preview is shown only when the kernel names a partner.
        peer = not partial and a + b == 1 and all(self.displayed)
        selected = cell if a else self.lanes[1][self.selected[1][0]] if peer else None
        confirm = peer and selected["kind"] in ("proposal", "changed")
        self.intro.setText("分别选择原文和译文，按住 Shift 可连选。双击可定位正文。" if not a and not b
                           else "仅使用划选的部分。未划选的一侧将使用所选整段。" if partial
                           else "核对下方两段。要重新配对，可在另一列选段。" if peer
                           else f"已选原文 {a} 段、译文 {b} 段。可在预览中划选一部分。")
        btn["undo"].setEnabled(doc is not self.initial and self.edits.can_undo())
        btn["redo"].setEnabled(self.edits.can_redo())
        btn["confirm"].setVisible(bool(self.proposals and not a and not b))
        btn["locate"].setVisible(bool(a or b))
        btn["clear"].setVisible(bool(a or b))
        btn["align"].setText("确认这一对" if confirm else "配对选区" if partial else "配成一组")
        btn["align"].setShortcut(QKeySequence("Ctrl+Return"))
        btn["align"].setVisible(bool(a and b) or confirm)
        btn["order"].setVisible(not partial and a == b and a > 1)
        btn["translate"].setVisible(bool(self.can_translate and cell and not partial
                                         and cell["kind"] in ("linked", "changed", "pending")))
        btn["divide"].setVisible(bool(cell and not partial and cell.get("divisions")))
        if cell:
            btn["translate"].setText("翻译所选" if cell["other"] is None else f"重译 → {cell['other'] + 1}")
            btn["divide"].setText(f"按段拆成 {cell.get('divisions')} 对")
        for name in ("release", "pending", "omit"):
            btn[name].setVisible(bool(a and not b))

    def span(self, side):
        rows, lane = self.selected[side], self.lanes[side]
        return (lane[min(rows)]["span"][0], lane[max(rows)]["span"][1]) if rows else None

    def selection(self, side):
        preview = self.previews[side]
        if not preview.textCursor().hasSelection():
            return self.span(side)
        span = preview.raw_selection()
        if not span or not preview.raw_text()[slice(*span)].strip():
            raise ValueError
        start = self.displayed[side][0]
        return start + span[0], start + span[1]

    def choose(self, action):
        if action == "close":
            self.accept()
            return
        if action == "next" and self.attention:
            at = next((i for i, (side, row) in enumerate(self.attention) if row in self.selected[side]), -1)
            side, row = self.attention[(at + 1) % len(self.attention)]
            body = self.lists[side]
            self.lists[1 - side].clearSelection()
            body.selectionModel().setCurrentIndex(body.model().index(row), QItemSelectionModel.SelectionFlag.ClearAndSelect)
            body.scrollTo(body.currentIndex())
            body.setFocus()
            return
        if action == "clear":
            for view in self.lists:
                view.clearSelection()
            return
        try:
            source, target = (None, None) if action in ("undo", "redo") else (self.selection(0), self.selection(1))
        except ValueError:
            self.intro.setText("请在预览中选中要配对的文字，空白处不能单独配对。")
            return
        if action in ("align", "locate") and not any(p.textCursor().hasSelection() for p in self.previews):
            source, target = self.displayed
        if action == "divide":
            other = self.lanes[0][self.selected[0][0]]["other"]
            target = tuple(self.lanes[1][other]["span"])
            action = "order"
        after = self.apply(self.document, action, source, target)
        if after is self.document and action not in ("undo", "redo"):
            self.intro.setText("请选择两侧数量相同的完整段落，或选择配成一组。")
        elif after is None or action == "confirm":
            self.accept()
        else:
            self.render()
