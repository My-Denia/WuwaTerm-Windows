"""Which table column is translated, and which column the translation goes into.

A Wiki table or an unpacked skill list usually holds several columns, and the
one that should be translated is not always the one the importer guessed. This
dialog only picks the two column numbers: the caller re-reads the same parsed
rows under the new mapping (``structured_formats.reconfigure_csv_columns``), so
nothing here touches a file or the draft.

The picker is a plain two-combo form. Adding a target column is offered as an
explicit choice because a source-only table must not lose its metadata columns
to a guessed target.
"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from .. import strings


class StructuredColumnsDialog(QDialog):
    """Pick the source and target column of an imported CSV/TSV table."""

    def __init__(
        self,
        headers: tuple[str, ...],
        source_col_index: int,
        target_col_index: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(strings.STRUCTURED_COLUMNS)
        self.setObjectName("structuredColumnsDialog")
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(strings.STRUCTURED_COLUMNS_SOURCE, self))
        self.source_combo = QComboBox(self)
        for index, header in enumerate(headers):
            self.source_combo.addItem(_column_label(index, header), index)
        self.source_combo.setCurrentIndex(max(0, self.source_combo.findData(source_col_index)))
        layout.addWidget(self.source_combo)
        layout.addWidget(QLabel(strings.STRUCTURED_COLUMNS_TARGET, self))
        self.target_combo = QComboBox(self)
        self.target_combo.addItem(strings.STRUCTURED_COLUMNS_TARGET_NONE, -1)
        for index, header in enumerate(headers):
            self.target_combo.addItem(_column_label(index, header), index)
        self.target_combo.setCurrentIndex(max(0, self.target_combo.findData(target_col_index)))
        layout.addWidget(self.target_combo)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(strings.STRUCTURED_COLUMNS)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(strings.CANCEL_BUTTON)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def selection(self) -> tuple[int, int]:
        """The picked ``(source, target)`` column numbers; ``-1`` means "add a column"."""
        return int(self.source_combo.currentData()), int(self.target_combo.currentData())


def _column_label(index: int, header: str) -> str:
    name = header.strip() or f"#{index + 1}"
    return f"{index + 1}. {name}"
