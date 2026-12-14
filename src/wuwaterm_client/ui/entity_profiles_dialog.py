"""Edit the v7 entity profiles: the character cards a translation keeps
consistent (names, renderings, pronouns and forms of address).

The dialog only edits the list. It trims and validates before it accepts
(public Web ``contracts/manuscript-v7/SPEC.md``: the writer normalizes, the
reader rejects), so a saved card is always storable. Applying the result to the
manuscript - as one undoable edit - is the caller's job, which keeps this
widget away from the payload and the save state.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .. import manuscript, strings
from .components import FieldError

# The capped fields of the SPEC, uncapped pronoun aside, with their labels.
_FIELD_CAPS = (
    ("name", manuscript.MAX_PROFILE_NAME_SCALARS, strings.ENTITY_PROFILES_NAME),
    ("rendering", manuscript.MAX_PROFILE_RENDERING_SCALARS, strings.ENTITY_PROFILES_RENDERING),
    ("address", manuscript.MAX_PROFILE_ADDRESS_SCALARS, strings.ENTITY_PROFILES_ADDRESS),
)


class EntityProfileCard(QFrame):
    """One profile: four fields and its remove button."""

    changed = Signal()
    remove_requested = Signal(object)

    def __init__(self, profile: Mapping[str, Any] | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("entityProfileCard")
        profile = profile or {}
        grid = QGridLayout(self)
        grid.setContentsMargins(10, 8, 10, 8)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)
        self.name_edit = QLineEdit(self)
        self.name_edit.setPlaceholderText(strings.ENTITY_PROFILES_NAME)
        self.rendering_edit = QLineEdit(self)
        self.rendering_edit.setPlaceholderText(strings.ENTITY_PROFILES_RENDERING)
        self.address_edit = QLineEdit(self)
        self.address_edit.setPlaceholderText(strings.ENTITY_PROFILES_ADDRESS)
        # Qt counts UTF-16 units; a scalar may be a surrogate pair, so the hard
        # widget cap is twice the contract's and the exact check runs on accept.
        for edit, (_key, cap, _label) in zip(
                (self.name_edit, self.rendering_edit, self.address_edit), _FIELD_CAPS):
            edit.setMaxLength(cap * 2)
        self.pronoun_combo = QComboBox(self)
        for value, label in strings.ENTITY_PROFILES_PRONOUNS:
            self.pronoun_combo.addItem(label, value)
        wanted = profile.get("pronoun", "")
        self.pronoun_combo.setCurrentIndex(max(0, self.pronoun_combo.findData(wanted)))
        self.name_edit.setText(str(profile.get("name", "")))
        self.rendering_edit.setText(str(profile.get("rendering", "")))
        self.address_edit.setText(str(profile.get("address", "")))
        for column, (label, widget) in enumerate((
            (strings.ENTITY_PROFILES_NAME, self.name_edit),
            (strings.ENTITY_PROFILES_RENDERING, self.rendering_edit),
        )):
            grid.addWidget(_caption(label, self), 0, column)
            grid.addWidget(widget, 1, column)
        for column, (label, widget) in enumerate((
            (strings.ENTITY_PROFILES_PRONOUN, self.pronoun_combo),
            (strings.ENTITY_PROFILES_ADDRESS, self.address_edit),
        )):
            grid.addWidget(_caption(label, self), 2, column)
            grid.addWidget(widget, 3, column)
        self.remove_button = QPushButton(strings.ENTITY_PROFILES_REMOVE, self)
        self.remove_button.setObjectName("secondaryButton")
        self.remove_button.clicked.connect(lambda: self.remove_requested.emit(self))
        grid.addWidget(self.remove_button, 4, 0, 1, 2)
        self.name_edit.textChanged.connect(self.changed)
        self.rendering_edit.textChanged.connect(self.changed)
        self.address_edit.textChanged.connect(self.changed)
        self.pronoun_combo.currentIndexChanged.connect(self.changed)

    def values(self) -> dict[str, str]:
        """The fields as typed, untrimmed."""
        return {
            "name": self.name_edit.text(),
            "rendering": self.rendering_edit.text(),
            "pronoun": str(self.pronoun_combo.currentData()),
            "address": self.address_edit.text(),
        }


def _unsafe(text: str) -> bool:
    """A NUL or an unpaired surrogate: what the container refuses to store."""
    return "\x00" in text or any("\ud800" <= char <= "\udfff" for char in text)


def _caption(text: str, parent: QWidget) -> QLabel:
    label = QLabel(text, parent)
    label.setObjectName("secondaryText")
    return label


class EntityProfilesDialog(QDialog):
    """0 to 6 profile cards; ``profiles()`` is set once the dialog is accepted."""

    def __init__(
        self,
        profiles: Sequence[Mapping[str, Any]] = (),
        *,
        ledger_supported: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(strings.ENTITY_PROFILES_TITLE)
        self.setObjectName("entityProfilesDialog")
        self.setMinimumWidth(460)
        self._validated: list[dict[str, str]] | None = None
        self._cards: list[EntityProfileCard] = []
        layout = QVBoxLayout(self)
        hint = QLabel(strings.ENTITY_PROFILES_HINT.format(
            count=manuscript.MAX_ENTITY_PROFILES,
            scalars=manuscript.MAX_ENTITY_PROFILE_SCALARS,
        ), self)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        # Editing and saving is allowed either way; the notice only says whether
        # the backend will use the profiles as translation background.
        self.backend_notice = QLabel(
            strings.ENTITY_PROFILES_BACKEND_READY if ledger_supported else strings.ENTITY_PROFILES_BACKEND_LEGACY,
            self,
        )
        self.backend_notice.setObjectName("secondaryText")
        self.backend_notice.setWordWrap(True)
        layout.addWidget(self.backend_notice)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        host = QWidget(scroll)
        self._cards_layout = QVBoxLayout(host)
        self._cards_layout.setContentsMargins(0, 0, 0, 0)
        self._cards_layout.setSpacing(8)
        self._cards_layout.addStretch(1)
        scroll.setWidget(host)
        layout.addWidget(scroll, 1)
        self.budget_label = QLabel(self)
        self.budget_label.setObjectName("secondaryText")
        layout.addWidget(self.budget_label)
        actions = QHBoxLayout()
        self.add_button = QPushButton(strings.ENTITY_PROFILES_ADD, self)
        self.add_button.setObjectName("secondaryButton")
        self.add_button.clicked.connect(lambda: self.add_profile())
        self.clear_button = QPushButton(strings.ENTITY_PROFILES_CLEAR, self)
        self.clear_button.setObjectName("secondaryButton")
        self.clear_button.clicked.connect(self.clear_profiles)
        actions.addWidget(self.add_button)
        actions.addWidget(self.clear_button)
        actions.addStretch(1)
        layout.addLayout(actions)
        self.error = FieldError(self)
        layout.addWidget(self.error)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(strings.MANUSCRIPT_SAVE)
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(strings.CANCEL_BUTTON)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        for profile in list(profiles)[:manuscript.MAX_ENTITY_PROFILES]:
            self.add_profile(profile)
        # No cards is a real state too: set the empty budget and the disabled
        # clear button now, not only after the first change.
        self._refresh()

    # -- cards ---------------------------------------------------------------

    def add_profile(self, profile: Mapping[str, Any] | None = None) -> EntityProfileCard | None:
        if len(self._cards) >= manuscript.MAX_ENTITY_PROFILES:
            return None
        card = EntityProfileCard(profile, self)
        card.remove_requested.connect(self.remove_profile)
        card.changed.connect(self._refresh)
        self._cards_layout.insertWidget(self._cards_layout.count() - 1, card)
        self._cards.append(card)
        self._refresh()
        return card

    def remove_profile(self, card: EntityProfileCard) -> None:
        if card in self._cards:
            self._cards.remove(card)
            self._cards_layout.removeWidget(card)
            card.setParent(None)
            card.deleteLater()
            self._refresh()

    def clear_profiles(self) -> None:
        for card in list(self._cards):
            self.remove_profile(card)

    def cards(self) -> list[EntityProfileCard]:
        return list(self._cards)

    # -- budget and validation ----------------------------------------------

    def _used(self) -> int:
        return sum(len(value) for card in self._cards for value in card.values().values())

    def _refresh(self) -> None:
        used, count = self._used(), len(self._cards)
        self.budget_label.setText(strings.ENTITY_PROFILES_BUDGET.format(
            count=count, limit_count=manuscript.MAX_ENTITY_PROFILES,
            used=used, limit=manuscript.MAX_ENTITY_PROFILE_SCALARS,
        ))
        over = used > manuscript.MAX_ENTITY_PROFILE_SCALARS
        self.budget_label.setProperty("tone", "warn" if over else "")
        self.budget_label.style().unpolish(self.budget_label)
        self.budget_label.style().polish(self.budget_label)
        self.add_button.setEnabled(count < manuscript.MAX_ENTITY_PROFILES)
        self.clear_button.setEnabled(count > 0)
        self.error.clear()

    def _validated_profiles(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        keys: set[str] = set()
        for index, card in enumerate(self._cards, 1):
            profile = {key: manuscript.trim_edge_blanks(value) for key, value in card.values().items()}
            if not profile["name"]:
                raise ValueError(strings.ENTITY_PROFILES_EMPTY_NAME.format(index=index))
            if any(_unsafe(profile[key]) for key in ("name", "rendering", "address")):
                raise ValueError(strings.ENTITY_PROFILES_UNSAFE_TEXT.format(index=index))
            for key, cap, label in _FIELD_CAPS:
                if len(profile[key]) > cap:
                    raise ValueError(strings.ENTITY_PROFILES_FIELD_TOO_LONG.format(
                        index=index, field=label, limit=cap))
            key = manuscript.entity_profile_name_key(profile["name"])
            if key in keys:
                raise ValueError(strings.ENTITY_PROFILES_DUPLICATE_NAME.format(index=index))
            keys.add(key)
            out.append(profile)
        used = manuscript.entity_profile_scalars(out)
        if used > manuscript.MAX_ENTITY_PROFILE_SCALARS:
            raise ValueError(strings.ENTITY_PROFILES_OVER_BUDGET.format(
                used=used, limit=manuscript.MAX_ENTITY_PROFILE_SCALARS))
        return out

    def accept(self) -> None:
        try:
            self._validated = self._validated_profiles()
        except ValueError as exc:
            self.error.show_error(str(exc))
            return
        super().accept()

    def profiles(self) -> list[dict[str, str]]:
        """The trimmed, validated profiles; empty until the dialog is accepted."""
        return [dict(profile) for profile in self._validated or []]
