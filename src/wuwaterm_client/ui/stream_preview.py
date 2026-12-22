"""An ephemeral, read-only surface, outside the document and its undo history."""
from PySide6.QtWidgets import QPlainTextEdit


class StreamPreview(QPlainTextEdit):
    def __init__(self, parent):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setMaximumHeight(115)
        self.setAccessibleName("翻译预览")
        self.hide()

    def render(self, text: str | None):
        if text is None:
            self.clear()
            self.hide()
        else:
            self.setPlainText("未完成预览 · 中断后可重试\n" + text)
            self.show()
            self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
