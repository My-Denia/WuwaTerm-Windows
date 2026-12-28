"""Compare native units in each editor's reading order. The editor owns undo."""
from PySide6.QtCore import QPoint, QSignalBlocker, QStringListModel, Qt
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
        self.intro = QLabel(self)
        self.intro.setWordWrap(True)
        layout.addWidget(self.intro)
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

        choices = QHBoxLayout()
        choices.addStretch()
        layout.addLayout(choices)
        self.buttons = {}
        for key, text in (("undo", "撤销"), ("redo", "重做"), ("locate", "定位正文"), ("clear", "取消选择"),
                          ("close", "完成"), ("confirm", ""), ("translate", ""), ("divide", ""),
                          ("release", "解除对应"), ("pending", "留待翻译"), ("omit", "跳过选段"),
                          ("order", "按顺序配对"), ("align", "配成一组")):
            if key == "locate":
                tools.addStretch()
            button = QPushButton(text, self)
            button.setAutoDefault(False)
            button.clicked.connect(lambda checked=False, k=key: self.choose(k))
            self.buttons[key] = button
            (tools if key in ("undo", "redo", "locate", "clear", "close") else choices).addWidget(button)
        self.buttons["align"].setShortcut(QKeySequence("Ctrl+Return"))
        self.buttons["align"].setToolTip("配对当前选中的文字（Ctrl+Enter）")
        self.buttons["undo"].setShortcut(QKeySequence.StandardKey.Undo)
        self.buttons["redo"].setShortcut(QKeySequence.StandardKey.Redo)
        self.render()

    def render(self):
        previous = getattr(self, "lanes", None)
        self.document = doc = self.edits.ownership
        self.lanes = doc.query("layout")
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
            self.labels[side].setText(f"{body.accessibleName()} · {len(lane)}")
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
            if not span and len(self.selected[1 - side]) == 1:
                other = self.lanes[1 - side][self.selected[1 - side][0]]["other"]
                if other is not None:
                    span = tuple(self.lanes[side][other]["span"])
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
        n = len(doc.planned.proposed)
        self.intro.setText("分别选择原文和译文，按住 Shift 可连选。双击可定位正文。" if not a and not b
                           else "仅使用划选的部分。未划选的一侧将使用所选整段。" if partial
                           else f"已选原文 {a} 段、译文 {b} 段。可在预览中划选一部分。")
        btn["undo"].setEnabled(doc is not self.initial and self.edits.can_undo())
        btn["redo"].setEnabled(self.edits.can_redo())
        btn["confirm"].setText(f"按顺序确认 {n} 对")
        btn["confirm"].setVisible(bool(n and not a and not b))
        btn["locate"].setVisible(bool(a or b))
        btn["clear"].setVisible(bool(a or b))
        btn["align"].setText("配对选区" if partial else "配成一组")
        btn["align"].setVisible(bool(a and b))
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
        if action == "clear":
            for view in self.lists:
                view.clearSelection()
            return
        try:
            source, target = (None, None) if action in ("undo", "redo") else (self.selection(0), self.selection(1))
        except ValueError:
            self.intro.setText("请在预览中选中要配对的文字，空白处不能单独配对。")
            return
        if action == "divide":
            other = self.lanes[0][self.selected[0][0]]["other"]
            target = tuple(self.lanes[1][other]["span"])
            action = "order"
        after = self.apply(self.document, action, source, target)
        if after is None or action == "confirm":
            self.accept()
        else:
            self.render()
