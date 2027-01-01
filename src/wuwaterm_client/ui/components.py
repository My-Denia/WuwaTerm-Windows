"""The shared widgets every view in this client is assembled from.

Two rules shape this module.

Components receive their display text from the caller or read it from
``strings``. They own shape and state rather than wording.

The second is that a Qt widget does not restyle itself when a dynamic
property changes. ``setProperty`` alone leaves the old style applied; the
style has to be told to recompute with ``unpolish``/``polish``. Doing that at
every call site is how half of them end up missing it and the badge stays the
wrong color, so every property switch in this codebase goes through
``set_dynamic_property`` below and lives inside a component method. Call sites
never touch a dynamic property directly.
"""

from __future__ import annotations

import math

from collections.abc import Callable, Sequence

from PySide6.QtCore import QEvent, QMargins, QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPainter, QTextCursor
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStyle,
    QStyleOptionComboBox,
    QStyleOptionSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .. import strings, theme
from .editor_widget import scroll_to_position, top_position
from .icons import icon

# How long the endpoint chip stays highlighted after the address changes.
# Long enough to be noticed while looking elsewhere on screen, short enough
# that it is over before it reads as a new permanent state.
FLASH_MILLISECONDS = 240

# How many times the first-show correction measures the frame it really has and
# takes back what is outside the desktop. Two rounds settle the workspace case;
# the third exists so a window that cannot shrink any further stops rather than
# looping.
FRAME_FIT_ATTEMPTS = 3

# The severities a banner understands. A caller passing anything else gets the
# neutral treatment rather than an exception: a mis-labelled banner is bad, a
# window that fails to draw an error is worse.
BANNER_SEVERITIES = ("danger", "warn", "info", "muted")

# The four match kinds the badge can draw. Anything else - a kind this client
# release has never heard of - degrades to the neutral shape while the caller
# still shows the server's own word for it.
BADGE_KINDS = ("exact", "fuzzy", "llm", "noop")
FALLBACK_BADGE_KIND = "noop"

# "This banner is not about a request." Distinct from None, which means "a
# request happened and produced no id" - those two must not render the same,
# because only one of them is something an operator could be asked about.
NO_REQUEST = "\x00no-request"


def repolish(widget: QWidget) -> None:
    """Make the style recompute this widget after a dynamic property changed."""
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def set_dynamic_property(widget: QWidget, name: str, value: object) -> None:
    """Set a style-selectable property AND make it take effect.

    The pairing is the whole point: `setProperty` on its own changes what a
    selector would match without asking anything to match again.
    """
    if widget.property(name) != value:
        widget.setProperty(name, value)
        repolish(widget)


def mark_field_invalid(widget: QWidget, invalid: bool) -> None:
    """Turn an input control's outline to the danger color, or back.

    Kept next to the field-error label because the two always move together:
    an outline with no explanation says something is wrong without saying
    what, and an explanation with no outline does not say where.
    """
    set_dynamic_property(widget, "invalid", bool(invalid))


# keyring's backend CLASS NAMES, mapped to what the row should read. Same
# shape as the view-level tables elsewhere in this package: strings.py holds
# the words, the consumer holds which value earns which word. "Keyring" is the
# stand-in keyring installs when it can find no usable backend at all - its
# get and set both raise.
_CREDENTIAL_BACKEND_LABELS = {
    "WinVaultKeyring": strings.CREDENTIAL_BACKEND_WINDOWS,
    "Keyring": strings.CREDENTIAL_BACKEND_UNAVAILABLE,
    "fail.Keyring": strings.CREDENTIAL_BACKEND_UNAVAILABLE,
}


def apply_credential_backend(label: QLabel, raw_backend: str) -> None:
    """Say where the credential lives, in the interface's language.

    `raw_backend` is a keyring CLASS NAME, so it is neither text this program
    wrote nor text Qt supplies - the third way English reaches the screen past
    every gate. The reader of this row wants to know where their token is, not
    which class implements it; the class name stays one hover away for the one
    case that needs it, which is working out why keyring chose that backend.

    An unrecognised backend degrades to the raw name, for the same reason an
    unknown term category does: a readable English word is a defect anyone can
    see and report, and a blank is not.
    """
    label.setText(_CREDENTIAL_BACKEND_LABELS.get(raw_backend, raw_backend))
    label.setToolTip(
        strings.CREDENTIAL_BACKEND_TOOLTIP.format(backend=raw_backend)
    )


def _clear_layout(layout: QHBoxLayout | QVBoxLayout) -> None:
    """Remove and destroy every item currently in a layout."""
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()


PROVIDER_LABELS = {
    "deepseek": strings.LLM_PROVIDER_DEEPSEEK,
    "openai": strings.LLM_PROVIDER_OPENAI,
    "custom": strings.LLM_PROVIDER_CUSTOM,
}


class BootstrapBridge(QObject):
    """Marshals worker-thread dictionary progress onto the Qt main thread."""

    progressReceived = Signal(object)


def copy_to_clipboard(text: str) -> bool:
    clipboard = QGuiApplication.clipboard()
    if clipboard is None or not text:
        return False
    clipboard.setText(text)
    return True


def make_card(
    title: str, parent: QWidget, *, spacing: int = 8
) -> tuple[QFrame, QVBoxLayout]:
    """A titled card surface (``objectName="card"``) and its content layout."""
    frame = QFrame(parent)
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(spacing)
    caption = QLabel(title, frame)
    caption.setObjectName("cardTitle")
    layout.addWidget(caption)
    return frame, layout


def make_scroll_area(
    widget: QWidget, parent: QWidget, *, object_name: str | None = None
) -> QScrollArea:
    area = QScrollArea(parent)
    if object_name:
        area.setObjectName(object_name)
    area.setWidget(widget)
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    return area


def make_label(
    text: str = "",
    parent: QWidget | None = None,
    *,
    object_name: str | None = None,
    word_wrap: bool = False,
    buddy: QWidget | None = None,
    selectable: bool = False,
    visible: bool = True,
) -> QLabel:
    label = QLabel(text, parent) if text else QLabel(parent)
    if object_name:
        label.setObjectName(object_name)
    if word_wrap:
        label.setWordWrap(True)
    if buddy is not None:
        label.setBuddy(buddy)
    if selectable:
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    if not visible:
        label.setVisible(False)
    return label


def make_button(
    text: str = "",
    parent: QWidget | None = None,
    *,
    object_name: str | None = None,
    clicked=None,
    checkable: bool = False,
    visible: bool = True,
    enabled: bool = True,
    tooltip: str | None = None,
    focus_policy: Qt.FocusPolicy | None = None,
) -> QPushButton:
    button = QPushButton(text, parent) if text else QPushButton(parent)
    if object_name:
        button.setObjectName(object_name)
    if checkable:
        button.setCheckable(True)
    if not visible:
        button.setVisible(False)
    if not enabled:
        button.setEnabled(False)
    if tooltip is not None:
        button.setToolTip(tooltip)
    if focus_policy is not None:
        button.setFocusPolicy(focus_policy)
    if clicked is not None:
        button.clicked.connect(clicked)
    return button


def show_field_error(edit: QWidget, error: "FieldError", text: str) -> None:
    error.show_error(text)
    mark_field_invalid(edit, True)
    edit.setFocus()


def clear_field_error(edit: QWidget, error: "FieldError") -> None:
    error.clear()
    mark_field_invalid(edit, False)


def confirm_yes_no(parent: QWidget, title: str, message: str) -> bool:
    question = QMessageBox(parent)
    question.setWindowTitle(title)
    question.setText(message)
    question.setIcon(QMessageBox.Icon.Question)
    question.setStandardButtons(
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
    )
    question.button(QMessageBox.StandardButton.Yes).setText(strings.DIALOG_YES_BUTTON)
    question.button(QMessageBox.StandardButton.No).setText(strings.DIALOG_NO_BUTTON)
    question.setDefaultButton(QMessageBox.StandardButton.No)
    return question.exec() == QMessageBox.StandardButton.Yes


class Banner(QFrame):
    """One message, one severity, up to a handful of actions.

    At most one message is shown at a time: a second call replaces the first
    rather than stacking, because two red boxes for one action read as two
    failures. The request-id row underneath is laid out for every REQUEST
    outcome, even one that carries no id - hiding it there would change the
    banner's height between an error the owner can quote to an operator and
    one they cannot, and a box that resizes as it changes wording is a box
    people stop reading. It is absent entirely when the banner is not about
    a request at all; see `show_message`.
    """

    dismissed = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("banner")
        self._dismissal_key: object = None
        self._message_text = ""
        self._request_id: str | None = None
        self._showing = False

        # Deliberately textless: the severity mark is drawn by the stylesheet
        # from the `severity` property, so there is no glyph to translate and
        # no bitmap to ship.
        self._icon = QLabel(self)
        self._icon.setObjectName("bannerIcon")

        self._text_label = QLabel(self)
        self._text_label.setObjectName("bannerText")
        self._text_label.setWordWrap(True)
        self._text_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )

        self._actions_host = QWidget(self)
        self._actions_host.setObjectName("bannerActions")
        self._actions_layout = QHBoxLayout(self._actions_host)
        self._actions_layout.setContentsMargins(0, 0, 0, 0)
        self._actions_layout.setSpacing(8)

        self._close_button = QPushButton(strings.ACTION_DISMISS, self)
        self._close_button.setObjectName("linkButton")
        self._close_button.clicked.connect(self._dismiss)

        self._request_id_label = QLabel(self)
        self._request_id_label.setObjectName("captionText")
        self._request_id_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )

        self._copy_button = QPushButton(strings.REQUEST_ID_COPY_BUTTON, self)
        self._copy_button.setObjectName("linkButton")
        self._copy_button.clicked.connect(self._on_copy_clicked)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)
        top_row.addWidget(self._icon)
        top_row.addWidget(self._text_label, 1)
        top_row.addWidget(self._actions_host)
        top_row.addWidget(self._close_button)

        # A widget rather than a bare layout, because the row is shown for a
        # request outcome and hidden for everything else, and only a widget
        # can be toggled as one.
        self._request_id_row = QWidget(self)
        id_row = QHBoxLayout(self._request_id_row)
        id_row.setContentsMargins(0, 0, 0, 0)
        id_row.setSpacing(8)
        self._diagnostics = QPushButton(strings.TRANSLATE_DIAGNOSTICS, self)
        self._diagnostics.setObjectName("linkButton")
        self._diagnostics.setCheckable(True)
        self._diagnostics.toggled.connect(self._request_id_label.setVisible)
        self._request_id_label.hide()
        id_row.addWidget(self._diagnostics)
        id_row.addWidget(self._request_id_label)
        id_row.addWidget(self._copy_button)
        id_row.addStretch(1)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 5, 12, 5)
        layout.setSpacing(4)
        layout.addLayout(top_row)
        layout.addWidget(self._request_id_row)

        self._apply_request_id(NO_REQUEST)
        set_dynamic_property(self, "severity", BANNER_SEVERITIES[-1])
        self.setVisible(False)

    # -- public API --------------------------------------------------------

    @property
    def message_text(self) -> str:
        """What the banner currently says, or the empty string when cleared."""
        return self._message_text

    @property
    def request_id(self) -> str | None:
        return self._request_id

    def show_message(
        self,
        text: str,
        severity: str,
        actions: Sequence[tuple[str, Callable[[], None]]] = (),
        closable: bool = True,
        request_id: str | None = NO_REQUEST,
        *,
        dismissal_key: object = None,
        primary: bool = False,
        fields: Sequence[QWidget] = (),
    ) -> None:
        """Replace whatever the banner was showing with this message.

        ``primary``: the first action is what most people want.
        ``fields``: what the actions read, shown before them and gone with them.

        ``request_id`` has three states, not two, and the third is why the
        default is a sentinel rather than ``None``. A request that failed
        without an id still gets the row - a placeholder, so the block does
        not change height between an outcome that carries one and one that
        does not. But a banner about something that was never a request at
        all - no address configured, the credential store unavailable - has
        no id to be missing, and printing "request ID: -" there invites the
        owner to go asking an operator about a call this client never made.
        Omitting the argument means exactly that: no request, no row.
        """
        value = severity if severity in BANNER_SEVERITIES else BANNER_SEVERITIES[-1]
        self._dismissal_key = dismissal_key
        self._message_text = text
        self._text_label.setText(text)
        for widget in (self, self._icon, self._text_label):
            set_dynamic_property(widget, "severity", value)

        _clear_layout(self._actions_layout)
        for field in fields:
            self._actions_layout.addWidget(field)
        for index, (label, callback) in enumerate(actions):
            button = QPushButton(label, self._actions_host)
            button.setObjectName("primaryButton" if primary and not index else "secondaryButton")
            button.clicked.connect(lambda _checked=False, cb=callback: cb())
            self._actions_layout.addWidget(button)
        self._actions_host.setVisible(bool(actions))

        self._close_button.setVisible(bool(closable))
        self._apply_request_id(request_id)

        self._showing = True
        self.setVisible(True)

    def focus_action(self) -> None:
        """Put the keyboard on the first action."""
        self._actions_layout.itemAt(0).widget().setFocus()

    def _dismiss(self) -> None:
        key = self._dismissal_key
        self.clear()
        self.dismissed.emit(key)

    def clear(self) -> None:
        """Take the banner off screen and forget what it said."""
        self._dismissal_key = None
        self._message_text = ""
        self._text_label.setText("")
        _clear_layout(self._actions_layout)
        self._actions_host.setVisible(False)
        self._apply_request_id(NO_REQUEST)
        self._showing = False
        self.setVisible(False)

    def is_showing(self) -> bool:
        """Whether a message is currently displayed.

        Tracked rather than read from `isVisible`, which is False for every
        widget whose window has not been shown - including in the test
        suite, where no window ever is.
        """
        return self._showing

    # -- internals ---------------------------------------------------------

    def _apply_request_id(self, request_id: str | None) -> None:
        applicable = request_id is not NO_REQUEST
        self._request_id = request_id if applicable else None
        self._diagnostics.setChecked(False)
        self._request_id_row.setVisible(applicable)
        if not applicable:
            return
        shown = self._request_id if self._request_id else strings.REQUEST_ID_PLACEHOLDER
        self._request_id_label.setText(
            strings.REQUEST_ID_LABEL.format(request_id=shown)
        )
        self._request_id_label.setToolTip(shown)
        self._copy_button.setEnabled(self._request_id is not None)

    def _on_copy_clicked(self) -> None:
        if self._request_id:
            copy_to_clipboard(self._request_id)


class KindBadge(QFrame):
    """Where a translation came from, encoded three ways at once.

    Shape, hue and word each carry the whole answer, so the badge survives a
    grayscale screenshot and a reader who cannot separate the hues. An
    unrecognised kind keeps the server's own word and takes the neutral
    shape, rather than being silently mapped onto a kind it is not.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("kindBadge")

        self._dot = QLabel(self)
        self._dot.setObjectName("kindDot")

        self._label = QLabel(self)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 2, 8, 2)
        layout.setSpacing(4)
        layout.addWidget(self._dot)
        layout.addWidget(self._label)

        self._current_kind = FALLBACK_BADGE_KIND
        self.set_kind(FALLBACK_BADGE_KIND, "")

    @property
    def current_kind(self) -> str:
        """The kind actually applied - the fallback when the input was unknown."""
        return self._current_kind

    @property
    def label_text(self) -> str:
        return self._label.text()

    def set_kind(self, kind: str, label_text: str) -> None:
        value = kind if kind in BADGE_KINDS else FALLBACK_BADGE_KIND
        self._current_kind = value
        for widget in (self, self._dot):
            set_dynamic_property(widget, "kind", value)
        self._label.setText(label_text)


class FieldError(QLabel):
    """The one line under an input that says what is wrong with it.

    Takes no height while there is nothing to say: a permanently reserved
    error row trains the eye to skip the place errors appear.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("fieldError")
        self.setWordWrap(True)
        self.setVisible(False)

    def show_error(self, text: str) -> None:
        self.setText(text)
        self.setVisible(True)

    def clear(self) -> None:
        self.setText("")
        self.setVisible(False)

    def is_showing(self) -> bool:
        return bool(self.text())


class EmptyStateCard(QFrame):
    """What an area shows before it has anything to show.

    Two shapes, one widget: a title with an optional subtitle and action, and
    a numbered checklist for the state where the client cannot do anything
    until the owner has configured it. They are one widget because they
    occupy the same place and only one of them is ever true.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("emptyCard")

        self._title = QLabel(self)
        self._title.setObjectName("emptyTitle")
        self._title.setWordWrap(True)
        self._title.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._subtitle = QLabel(self)
        self._subtitle.setObjectName("emptySubtitle")
        self._subtitle.setWordWrap(True)
        self._subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._subtitle.setVisible(False)

        self._steps_host = QFrame(self)
        self._steps_host.setObjectName("stepList")
        self._steps_layout = QVBoxLayout(self._steps_host)
        self._steps_layout.setContentsMargins(0, 0, 0, 0)
        self._steps_layout.setSpacing(8)
        self._steps_host.setVisible(False)

        # A QFrame, not a bare QWidget: the stylesheet's base `QWidget` rule
        # paints the canvas colour, so this row drew a lighter band across the
        # sunken card behind its button. `QFrame` is the container shape the
        # stylesheet deliberately leaves transparent.
        self._action_host = QFrame(self)
        self._action_host.setObjectName("emptyAction")
        self._action_layout = QHBoxLayout(self._action_host)
        self._action_layout.setContentsMargins(0, 0, 0, 0)
        self._action_layout.setSpacing(8)
        self._action_layout.addStretch(1)
        self._action_host.setVisible(False)

        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        # The card fills whatever area its page gives it, so the leftover
        # height has to land somewhere. Without these two stretches
        # QBoxLayout shares it out among the rows themselves: on the lookup
        # page a one-line title became a 285px box, its subtitle sat 250px
        # below it, and the action row stretched into a band. Spacers take
        # all of it, so every row keeps the height its text needs and the
        # block stays together in the middle of the card - the same
        # leftover-space-in-a-label defect the page title had, one level in.
        layout.addStretch(1)
        layout.addWidget(self._title)
        layout.addWidget(self._subtitle)
        layout.addWidget(self._steps_host)
        layout.addWidget(self._action_host)
        layout.addStretch(1)

    @property
    def title_text(self) -> str:
        return self._title.text()

    @property
    def subtitle_text(self) -> str:
        return self._subtitle.text()

    def set_content(
        self,
        title: str,
        subtitle: str = "",
        action: tuple[str, Callable[[], None]] | None = None,
        *,
        secondary_action: tuple[str, Callable[[], None]] | None = None,
    ) -> None:
        self._title.setText(title)
        self._title.setVisible(bool(title))
        self._subtitle.setText(subtitle)
        self._subtitle.setVisible(bool(subtitle))
        self._clear_steps()
        self._steps_host.setVisible(False)
        self._set_action(action, secondary_action=secondary_action)

    def set_steps(
        self,
        steps: Sequence[tuple[str, bool]],
        action: tuple[str, Callable[[], None]] | None = None,
        *,
        secondary_action: tuple[str, Callable[[], None]] | None = None,
    ) -> None:
        """Draw the checklist form: each step, and whether it is already done.

        The done flags are decided by the caller from configuration and the
        credential store. Nothing here asks the network anything - the state
        this card describes is precisely the one in which no request may be
        sent.
        """
        self._clear_steps()
        for text, done in steps:
            row = QFrame(self._steps_host)
            row.setObjectName("stepItem")

            row_label = QLabel(text, row)
            row_label.setWordWrap(True)

            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(8)
            row_layout.addWidget(row_label, 1)
            if done:
                mark = QLabel(row)
                mark.setPixmap(icon("check", "success").pixmap(16, 16))
                row_layout.addWidget(mark)
                row_layout.addWidget(QLabel(strings.STEP_DONE_MARK, row))

            set_dynamic_property(row, "done", bool(done))
            self._steps_layout.addWidget(row)

        self._steps_host.setVisible(bool(steps))
        self._subtitle.setVisible(bool(self._subtitle.text()))
        self._set_action(action, secondary_action=secondary_action)

    def _clear_steps(self) -> None:
        _clear_layout(self._steps_layout)

    def _set_action(
        self,
        action: tuple[str, Callable[[], None]] | None,
        *,
        secondary_action: tuple[str, Callable[[], None]] | None = None,
    ) -> None:
        _clear_layout(self._action_layout)
        if action is None and secondary_action is None:
            self._action_host.setVisible(False)
            return
        self._action_layout.addStretch(1)
        for style_name, spec in (
            ("primaryButton", action),
            ("secondaryButton", secondary_action),
        ):
            if spec is None:
                continue
            label, callback = spec
            button = QPushButton(label, self._action_host)
            button.setObjectName(style_name)
            button.clicked.connect(lambda _checked=False, cb=callback: cb())
            self._action_layout.addWidget(button)
        self._action_layout.addStretch(1)
        self._action_host.setVisible(True)


class StatusStrip(QLabel):
    """The single quiet line at the bottom, overwritten by the next action.

    It carries confirmations - cancelled, copied, saved - and never an
    alarm: anything the owner has to act on belongs in a banner or on the
    field that caused it.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("statusStrip")

    def set_text(self, text: str) -> None:
        self.setText(text)

    def clear(self) -> None:
        self.setText("")


class ElidedLabel(QLabel):
    """One line of text that elides instead of widening its row.

    The full text stays available as the tooltip and to screen readers, so a
    narrow window can still show both ends of a filename or request id.
    """

    def __init__(self, parent: QWidget | None = None, *, mode=Qt.TextElideMode.ElideRight) -> None:
        super().__init__(parent)
        self._mode = mode
        self._full_text = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)

    def full_text(self) -> str:
        return self._full_text

    def set_full_text(self, text: str, tooltip: str | None = None) -> None:
        self.setToolTip(tooltip if tooltip is not None else text)
        if text == self._full_text:
            return
        self._full_text = text
        self.setAccessibleName(text)
        self._elide()

    def _elide(self) -> None:
        width = max(0, self.contentsRect().width())
        super().setText(self.fontMetrics().elidedText(self._full_text, self._mode, width))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._elide()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange) and hasattr(self, "_full_text"):
            self._elide()


class EndpointChip(QFrame):
    """Which server this client talks to, or that it has none.

    The configured wording says "configured" and stops there. This client has
    not spoken to the address before its first successful request, so any
    word implying a live connection would be a claim it has never checked.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("endpointChip")

        self._dot = QLabel(self)
        self._dot.setObjectName("endpointDot")

        self._state_label = QLabel(self)

        self._address_label = QLabel(self)
        self._address_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )

        state_row = QHBoxLayout()
        state_row.setContentsMargins(0, 0, 0, 0)
        state_row.setSpacing(4)
        state_row.addWidget(self._dot)
        state_row.addWidget(self._state_label)
        state_row.addStretch(1)

        layout = QVBoxLayout(self)
        layout.setSpacing(2)
        layout.addLayout(state_row)
        layout.addWidget(self._address_label)

        self._address_text = ""
        self._configured = False
        self._restore_timer = QTimer(self)
        self._restore_timer.setSingleShot(True)
        self._restore_timer.timeout.connect(self._end_flash)
        set_dynamic_property(self, "state", "missing")
        set_dynamic_property(self._dot, "state", "missing")

    @property
    def is_configured(self) -> bool:
        return self._configured

    @property
    def address_text(self) -> str:
        """The full address, before it is shortened to fit the chip."""
        return self._address_text

    def set_state(
        self,
        configured: bool,
        label_text: str,
        address_text: str,
        tooltip: str,
    ) -> None:
        self._configured = bool(configured)
        state = "ok" if configured else "missing"
        for widget in (self, self._dot):
            set_dynamic_property(widget, "state", state)
        self._state_label.setText(label_text)
        self._address_text = address_text
        self._apply_address_elide()
        self.setToolTip(tooltip)

    def flash(self) -> None:
        """Highlight the chip once, so a change of address is noticed."""
        set_dynamic_property(self, "flash", True)
        self._restore_timer.start(FLASH_MILLISECONDS)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt's name
        super().resizeEvent(event)
        self._apply_address_elide()

    def _apply_address_elide(self) -> None:
        """Shorten the address in the middle so both ends stay readable.

        The head names the scheme and host, the tail names the path - the two
        halves an owner uses to recognise which service this is. Dropping
        either would make two different addresses look the same.
        """
        metrics = self._address_label.fontMetrics()
        available = max(self._address_label.width(), 0)
        if available <= 0:
            self._address_label.setText(self._address_text)
            return
        self._address_label.setText(
            metrics.elidedText(
                self._address_text, Qt.TextElideMode.ElideMiddle, available
            )
        )

    def _end_flash(self) -> None:
        set_dynamic_property(self, "flash", False)


class ProgressLine(QProgressBar):
    """A hairline that says work is in progress and nothing more.

    Indeterminate on purpose: this client cannot know how far along a request
    is, and a bar that invents a percentage is worse than one that admits it
    does not know. It never blocks input - no modal, no overlay.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("progressLine")
        self.setRange(0, 0)
        self.setTextVisible(False)
        self._running = False
        self.setVisible(False)

    def start(self) -> None:
        self._running = True
        self.setVisible(True)

    def stop(self) -> None:
        self._running = False
        self.setVisible(False)

    def is_running(self) -> bool:
        """Tracked rather than read back from visibility, which is False for
        every widget in a window that was never shown."""
        return self._running


def fit_to_workspace(
    widget: QWidget,
    preferred_minimum: tuple[int, int],
    default_size: tuple[int, int],
    absolute_minimum: tuple[int, int],
) -> None:
    """Size a top-level widget against the desktop it will actually appear on.

    Qt reports both the workspace and window geometry in logical pixels. The
    window's client area must leave room for the visible frame as well as the
    taskbar, even when that leaves less room than the desired minimum.

    Native frame margins may change on first show. Recheck once after that
    show, without resetting a size or position that already fits.
    """
    widget.ensurePolished()
    widget.winId()  # Create the native window before asking for its frame.
    available = _available_workspace(widget)
    if available is None:
        # Without a screen there is no measured limit to apply.
        widget.setMinimumSize(*preferred_minimum)
        widget.resize(*default_size)
    else:
        minimum, size = clamp_to_workspace(
            (available.width(), available.height()),
            preferred_minimum,
            default_size,
            absolute_minimum,
            _frame_margins(widget),
            guard=rounding_guard(_device_pixel_ratio(widget)),
        )
        widget.setMinimumSize(*minimum)
        widget.resize(*size)

    if not hasattr(widget, "_workspace_fit_correction"):
        widget._workspace_fit_correction = _FirstShowWorkspaceFit(widget)


def _available_workspace(widget: QWidget) -> QRect | None:
    screen = widget.screen() or QGuiApplication.primaryScreen()
    return screen.availableGeometry() if screen is not None else None


def _device_pixel_ratio(widget: QWidget) -> float:
    """The ratio the window is really drawn at (a seam: one screen, one ratio)."""
    ratio = widget.devicePixelRatioF()
    return ratio if ratio > 0 else 1.0


def rounding_guard(ratio: float) -> int:
    """Logical pixels to hold back so a rounded frame stays inside the screen.

    At a whole ratio a logical pixel is a whole number of device pixels and
    Qt's integer geometry is exact. At 150% it is not: Qt reports the native
    decoration margins as whole logical pixels while the frame it moves is
    made of whole device pixels, so a window placed against the right edge can
    end two device pixels past it. One logical pixel of slack covers that, and
    costs nothing anyone can see.
    """
    if not ratio > 0 or abs(ratio - round(ratio)) < 1e-6:
        return 0
    return max(1, math.ceil(1.0 / ratio))


def frame_overflow(available: QRect, frame: QRect) -> tuple[int, int, int, int]:
    """How far ``frame`` sticks out of ``available``: left, top, right, bottom."""
    return (max(0, available.left() - frame.left()), max(0, available.top() - frame.top()),
            max(0, frame.right() - available.right()), max(0, frame.bottom() - available.bottom()))


def _frame_margins(widget: QWidget) -> QMargins:
    window = widget.windowHandle()
    return window.frameMargins() if window is not None else QMargins()


class _FirstShowWorkspaceFit(QObject):
    """Correct the frame once native decorations have been established."""

    def __init__(self, widget: QWidget) -> None:
        super().__init__(widget)
        self._widget = widget
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._correct)
        widget.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Show:
            widget = getattr(self, "_widget", None)
            if widget is not None and watched is widget:
                widget.removeEventFilter(self)
                self._timer.start(0)
        return False

    def _correct(self) -> None:
        widget = self._widget
        available = _available_workspace(widget)
        window = widget.windowHandle()
        if available is None or window is None:
            return

        old_minimum = (widget.minimumWidth(), widget.minimumHeight())
        old_size = (widget.width(), widget.height())
        minimum, size = clamp_to_workspace(
            (available.width(), available.height()),
            old_minimum,
            old_size,
            (0, 0),
            _frame_margins(widget),
            guard=rounding_guard(_device_pixel_ratio(widget)),
        )
        if minimum != old_minimum:
            widget.setMinimumSize(*minimum)
        if size != old_size:
            widget.resize(*size)

        # The clamp above works on the margins Qt reports. The frame Qt has is
        # the only authority on where the window really ends, so measure it and
        # take back anything still outside - a couple of device pixels at 150%,
        # where the arithmetic had to round them into logical pixels.
        #
        # The floor is the minimum the clamp just set, which is often SMALLER
        # than the one the window arrived with: on a tight workspace the fit
        # gives up a 960x640 preference for what is there. Resizing back up to
        # the old minimum would undo the fit, so it is read here, after the
        # clamp, and only a frame that really is too big for the desktop - not
        # one that is merely in the wrong place - shrinks the client area.
        floor = (widget.minimumWidth(), widget.minimumHeight())
        for _ in range(FRAME_FIT_ATTEMPTS):
            frame = window.frameGeometry()
            left, top, right, bottom = frame_overflow(available, frame)
            if not (left or top or right or bottom):
                break
            excess = (max(0, frame.width() - available.width()), max(0, frame.height() - available.height()))
            if excess != (0, 0):
                size = (max(floor[0], widget.width() - excess[0]),
                        max(floor[1], widget.height() - excess[1]))
                if size != (widget.width(), widget.height()):
                    widget.resize(*size)
                    continue
                # Already at its floor: a bigger desktop is the only fix, but
                # the frame can still be put against the desktop's corner.
            x = max(available.left(), min(frame.left() - left, available.right() - frame.width() + 1))
            y = max(available.top(), min(frame.top() - top, available.bottom() - frame.height() + 1))
            window.setFramePosition(QPoint(x, y))


def clamp_to_workspace(
    workspace: tuple[int, int],
    preferred_minimum: tuple[int, int],
    default_size: tuple[int, int],
    absolute_minimum: tuple[int, int],
    frame_margins: QMargins | None = None,
    *,
    guard: int = 0,
) -> tuple[tuple[int, int], tuple[int, int]]:
    """Clamp client dimensions to the space left after window decorations.

    ``guard`` holds back that many extra logical pixels per axis: see
    `rounding_guard`."""
    if frame_margins is None:
        frame_margins = QMargins()
    budget = (
        max(1, workspace[0] - frame_margins.left() - frame_margins.right() - guard),
        max(1, workspace[1] - frame_margins.top() - frame_margins.bottom() - guard),
    )
    minimum = tuple(
        min(budget[i], max(preferred_minimum[i], absolute_minimum[i]))
        for i in range(2)
    )
    size = tuple(
        min(budget[i], max(default_size[i], minimum[i])) for i in range(2)
    )
    return minimum, size


class TranslationPreview(QPlainTextEdit):
    """Display a draft over the editor without modifying its document or undo stack."""

    def __init__(self, editor, label: ElidedLabel):
        super().__init__(editor)
        self.editor = editor
        self.label = label
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAccessibleName(strings.TRANSLATION_PREVIEW)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.setAcceptDrops(False)
        self._dismissed = False
        self._follow = True
        editor.installEventFilter(self)
        if not editor.isReadOnly():
            editor.viewport().installEventFilter(self)
        editor.cursorPositionChanged.connect(self._return_to_editor)
        self.verticalScrollBar().actionTriggered.connect(
            lambda _action: self._user_scrolled(self.verticalScrollBar()))
        # Between two drafts of one run the reader scrolls the editor itself.
        editor.verticalScrollBar().actionTriggered.connect(
            lambda _action: self._user_scrolled(editor.verticalScrollBar()))
        self.hide()

    def link_pane(self, pane, synced):
        """Scrolling ``pane`` chooses the place too, while ``synced()`` ties it to the editor."""
        self._synced = synced
        pane.installEventFilter(self)
        pane.verticalScrollBar().actionTriggered.connect(
            lambda _action: synced() and self.linked_pane_scrolled(pane.verticalScrollBar()))

    def eventFilter(self, obj, event):
        if obj is self.editor and event.type() == QEvent.Type.Resize:
            self.setGeometry(obj.rect())
        elif event.type() == QEvent.Type.KeyPress:
            # Paging and arrow keys scroll an editable pane without actionTriggered.
            places = obj.verticalScrollBar().value(), self.editor.verticalScrollBar().value()
            QTimer.singleShot(0, self, lambda: self._scrolled_by_key(obj, *places))
        elif (event.type() == QEvent.Type.MouseButtonPress and obj is self.editor.viewport()
              and not self.editor.document().isEmpty()):
            self._dismissed = True  # The user returned to the editor between two drafts.
        return False

    def dismiss(self):
        self.display(None)
        self._dismissed = True

    def _return_to_editor(self):
        if not self.isHidden() and not self.editor.isReadOnly() and not self.editor.document().isEmpty():
            self.dismiss()

    def mousePressEvent(self, event):
        self._return_to_editor()
        if not self.editor.isReadOnly():
            self.editor.setFocus()
        event.accept()

    def _user_scrolled(self, bar):
        self._follow = bar.sliderPosition() >= bar.maximum()

    def linked_pane_scrolled(self, bar):
        """The reader scrolled a pane that scroll sync ties to the editor underneath."""
        self._user_scrolled(bar)
        before = self.editor.verticalScrollBar().value()  # sync moves the editor after this signal
        QTimer.singleShot(0, self, lambda: self._show_editor_place(before))

    def _scrolled_by_key(self, pane, before, editor_before):
        bar = pane.verticalScrollBar()
        if bar.value() == before:
            return
        if pane is self.editor:
            self._user_scrolled(bar)
        elif self._synced():
            self._user_scrolled(bar)
            self._show_editor_place(editor_before)

    def _show_editor_place(self, before):
        # Nothing to show when sync moved nothing: an empty editor under a blank
        # translation, a wheel step past the end, an open composition.
        if self.isHidden() or self.editor.verticalScrollBar().value() == before:
            return
        top = top_position(self.editor) or 0
        if top > self._span.selectionStart() - len(self._prefix):
            top += self.document().characterCount() - self.editor.document().characterCount()
        scroll_to_position(self, top)

    def display(self, text: str | None, start=None, end=0, *, prefix="", suffix=""):
        if text is None:
            # A run starts or ends here; what the reader chose during it is forgotten.
            self._dismissed = False
            self._follow = True
            self._hide()
            return
        if self._dismissed:
            return
        first = self.isHidden()
        if first:
            self._heading = self.label.full_text()
            self.label.set_full_text(strings.TRANSLATION_PREVIEW)
            self.setGeometry(self.editor.rect())
            # A quick reply replaces the entire answer. Only a range preview
            # needs the surrounding manuscript and its reading position.
            self.setPlainText("" if start is None else self.editor.toPlainText())
            top = QTextCursor(self.document())
            if start is not None:
                top.setPosition(top_position(self.editor) or 0)
            top.setKeepPositionOnInsert(True)
            self._span = QTextCursor(self.document())
            if end or start:
                self._span.setPosition(self.editor.position_of_raw_offset(start))
                self._span.setPosition(self.editor.position_of_raw_offset(end), QTextCursor.MoveMode.KeepAnchor)
            self.show()
            self.raise_()
        # Each event replaces this range. The surrounding manuscript stays in place.
        scroll = self.verticalScrollBar().value()
        new_piece = first or self._prefix != prefix
        if new_piece:
            # Replace only the last draft. Rebuilding earlier lines shifts the viewport.
            self._span.insertText(prefix if first else prefix[len(self._prefix):])
            self._prefix = prefix
            draft_start = self._span.position()
            if first:
                self._span.insertText(suffix)
            self._span.setPosition(draft_start)
        else:
            draft_start = self._span.selectionStart()
        self._span.insertText(text)
        self._span.setPosition(draft_start, QTextCursor.MoveMode.KeepAnchor)
        highlight = QTextEdit.ExtraSelection()
        highlight.cursor = self._span
        highlight.format.setBackground(QColor(theme.TOKENS_BY_SCHEME[theme.current_scheme()]["accent-soft-bg"]))
        self.setExtraSelections([highlight])
        if new_piece and self._follow:
            cursor = self.textCursor()
            cursor.setPosition(draft_start)
            self.setTextCursor(cursor)
            self.centerCursor()
        elif first:
            scroll_to_position(self, top.position())
        else:
            self.verticalScrollBar().setValue(scroll)
        if self._follow:
            # Keep the line being written on screen as the draft grows.
            cursor = self.textCursor()
            cursor.setPosition(self._span.selectionEnd())
            self.setTextCursor(cursor)
            # At the end of the document the scroll range grows a moment later.
            QTimer.singleShot(0, self, lambda: self._follow and self.ensureCursorVisible())

    def write_through(self, write=None) -> None:
        """Hand the reading position back on a checked write or a discarded draft."""
        if self.isHidden():
            if write is not None:
                write()
            return
        top, length = top_position(self) or 0, self.document().characterCount()
        end = self._span.selectionEnd()
        self._hide()
        if write is None:
            # Pausing no longer writes a prefix: previous segments are already
            # in the editor. A reader inside the discarded draft stays at its slot.
            if self._span.selectionStart() <= top < end:
                top = self._span.selectionStart()
        policy = self.editor.verticalScrollBarPolicy()
        if write is not None and not self.editor.verticalScrollBar().maximum():
            # The bar this write brings would re-wrap the text after the place is set.
            self.editor.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        if write is not None:
            write()
        if top >= end:
            top += self.editor.document().characterCount() - length
        # A pause drops the unfinished draft: a reader inside it lands on the last line written.
        scroll_to_position(self.editor, min(top, self.editor.document().characterCount() - 1))
        self.editor.setVerticalScrollBarPolicy(policy)

    def _hide(self):
        if not self.isHidden():
            self.hide()
            self._prefix = None
            self.label.set_full_text(self._heading)


class ChevronComboBox(QComboBox):
    """A combo box whose arrow is the themed chevron icon.

    The stylesheet used to draw the arrow from borders, and Qt renders that
    as a short bar rather than a triangle. Fusion's own arrow brings a bevel
    that the flat theme does not have. The vendored chevron follows the
    theme and the screen's pixel ratio at paint time.
    """

    ARROW_SIZE = 14

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # Loaded once: the icon engine picks the theme's colour at paint time.
        self._arrow = icon("chevron-down", "text-secondary")

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        area = self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox, option, QStyle.SubControl.SC_ComboBoxArrow, self
        )
        side = self.ARROW_SIZE
        target = QRect(area.center().x() - side // 2, area.center().y() - side // 2 + 1, side, side)
        mode = QIcon.Mode.Normal if self.isEnabled() else QIcon.Mode.Disabled
        painter = QPainter(self)
        self._arrow.paint(painter, target, Qt.AlignmentFlag.AlignCenter, mode)
        painter.end()


class _ChevronSpinArrows:
    """The two arrows of a spin box, drawn as the themed chevrons.

    Same defect, same fix as `ChevronComboBox`: the stylesheet built the arrows
    from borders, and Qt painted that as two short bars - visible as such at
    150% scaling, where the numbers and the box scale but the four border
    pixels do not turn into a triangle. The vendored chevrons are painted in
    logical pixels from the subcontrol rect, so they follow both the theme and
    the screen's pixel ratio.

    Mixed in before the spin box class, and it is the spin box's own
    ``paintEvent`` that calls `_paint_arrows` - Qt's own arrow is switched off
    in the stylesheet with ``image: none``.
    """

    ARROW_SIZE = 14

    def _load_arrows(self) -> None:
        # Loaded once: the icon engine picks the theme's colour at paint time.
        self._arrow_up = icon("chevron-up", "text-secondary")
        self._arrow_down = icon("chevron-down", "text-secondary")

    def _paint_arrows(self) -> None:
        option = QStyleOptionSpinBox()
        self.initStyleOption(option)
        mode = QIcon.Mode.Normal if self.isEnabled() else QIcon.Mode.Disabled
        side = self.ARROW_SIZE
        painter = QPainter(self)
        for sub, glyph in ((QStyle.SubControl.SC_SpinBoxUp, self._arrow_up),
                           (QStyle.SubControl.SC_SpinBoxDown, self._arrow_down)):
            area = self.style().subControlRect(
                QStyle.ComplexControl.CC_SpinBox, option, sub, self
            )
            if not area.isValid():
                continue  # a spin box with NoButtons has no arrow rect to paint in
            target = QRect(area.center().x() - side // 2, area.center().y() - side // 2, side, side)
            glyph.paint(painter, target, Qt.AlignmentFlag.AlignCenter, mode)
        painter.end()


class ChevronSpinBox(_ChevronSpinArrows, QSpinBox):
    """A spin box whose arrows are the themed chevrons."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._load_arrows()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt's name
        super().paintEvent(event)
        self._paint_arrows()


class ChevronDoubleSpinBox(_ChevronSpinArrows, QDoubleSpinBox):
    """A decimal spin box whose arrows are the themed chevrons."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._load_arrows()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt's name
        super().paintEvent(event)
        self._paint_arrows()
