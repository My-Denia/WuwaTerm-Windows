"""An ephemeral, read-only surface, outside the document and its undo history."""
from PySide6.QtWidgets import QPlainTextEdit, QPushButton


class StreamPreview(QPlainTextEdit):
    def __init__(self, parent):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setMaximumHeight(115)
        self.setAccessibleName("翻译预览")
        self.hide()
        self.reopen = QPushButton("查看未完成预览", parent)
        self.reopen.hide()
        self.reopen.clicked.connect(self._restore)
        self._interrupted = ""

    def interrupt(self):
        """Remove live output, keeping the interrupted draft available until the next edit."""
        if self.isHidden():
            return
        self._interrupted = self.toPlainText()
        self.clear()
        self.hide()
        self.reopen.show()

    def _restore(self):
        self.reopen.hide()
        self.setPlainText(self._interrupted)
        self.show()

    def render(self, text: str | None):
        self.reopen.hide()
        self._interrupted = ""
        if text is None:
            self.clear()
            self.hide()
        else:
            self.setPlainText("未完成预览 · 中断后可重试\n" + text)
            self.show()
            self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
