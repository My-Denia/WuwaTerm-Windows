"""A top-level window's visible frame must fit its logical work area."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QMargins, QPoint, QRect, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QDialogButtonBox,
    QLabel,
    QPushButton,
    QWidget,
)

from wuwaterm_client import strings, theme  # noqa: E402
from wuwaterm_client.api import TermsResult  # noqa: E402
from wuwaterm_client.config import APPEARANCE_LIGHT, ClientConfig  # noqa: E402
from wuwaterm_client.ui import components  # noqa: E402
from wuwaterm_client.ui.terms_view import TermsView  # noqa: E402
from wuwaterm_client.ui.main_window import (  # noqa: E402
    MainWindow,
    WINDOW_ABSOLUTE_MINIMUM,
    WINDOW_DEFAULT_SIZE,
    WINDOW_PREFERRED_MINIMUM,
)
from wuwaterm_client.ui.settings_dialog import (  # noqa: E402
    SETTINGS_ABSOLUTE_MINIMUM,
    SETTINGS_DEFAULT_SIZE,
    SETTINGS_PREFERRED_MINIMUM,
    SettingsDialog,
)

TIGHT_WORKSPACE = (683, 384)
ROOMY_WORKSPACE = (2560, 1440)
FRAME = QMargins(8, 30, 8, 8)
WINDOW_SIZES = [
    (WINDOW_PREFERRED_MINIMUM, WINDOW_DEFAULT_SIZE, WINDOW_ABSOLUTE_MINIMUM),
    (SETTINGS_PREFERRED_MINIMUM, SETTINGS_DEFAULT_SIZE, SETTINGS_ABSOLUTE_MINIMUM),
]


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.mark.parametrize("preferred,default,floor", WINDOW_SIZES)
def test_frame_and_client_fit_a_tight_workspace(preferred, default, floor):
    minimum, size = components.clamp_to_workspace(
        TIGHT_WORKSPACE, preferred, default, floor, FRAME
    )
    assert minimum[0] + FRAME.left() + FRAME.right() <= TIGHT_WORKSPACE[0]
    assert minimum[1] + FRAME.top() + FRAME.bottom() <= TIGHT_WORKSPACE[1]
    assert size == (667, 346)
    assert minimum[1] == 346  # Smaller than the main window's 380px floor.


@pytest.mark.parametrize("preferred,default,floor", WINDOW_SIZES)
def test_roomy_workspace_preserves_preferred_sizes(preferred, default, floor):
    assert components.clamp_to_workspace(
        ROOMY_WORKSPACE, preferred, default, floor, FRAME
    ) == (preferred, default)


def test_zero_margins_and_no_screen_keep_the_old_fallback(qapp, monkeypatch):
    assert components.clamp_to_workspace(
        TIGHT_WORKSPACE, (600, 300), (760, 560), (320, 240), QMargins()
    ) == ((600, 300), TIGHT_WORKSPACE)
    monkeypatch.setattr(components, "_available_workspace", lambda _widget: None)
    widget = QWidget()
    components.fit_to_workspace(widget, (600, 400), (760, 560), (320, 240))
    assert widget.minimumSize().toTuple() == (600, 400)
    assert widget.size().toTuple() == (760, 560)
    widget.show()
    qapp.processEvents()
    assert widget.size().toTuple() == (760, 560)
    widget.close()


@pytest.mark.parametrize("screen_changes_on_show", [False, True])
def test_first_show_rechecks_delayed_margins_and_minimum(
    qapp, monkeypatch, screen_changes_on_show
):
    work = QRect(0, 0, *TIGHT_WORKSPACE)
    roomy = QRect(0, 0, *ROOMY_WORKSPACE)
    monkeypatch.setattr(
        components, "_available_workspace",
        lambda widget: roomy if screen_changes_on_show and not widget.isVisible() else work,
    )
    monkeypatch.setattr(
        components, "_frame_margins",
        lambda widget: FRAME if widget.isVisible() else QMargins(),
    )
    widget = QWidget()
    components.fit_to_workspace(
        widget, WINDOW_PREFERRED_MINIMUM, WINDOW_DEFAULT_SIZE, WINDOW_ABSOLUTE_MINIMUM
    )
    assert widget.size().toTuple() == (
        WINDOW_DEFAULT_SIZE if screen_changes_on_show else TIGHT_WORKSPACE
    )
    assert widget.minimumSize().toTuple() == (
        WINDOW_PREFERRED_MINIMUM if screen_changes_on_show else TIGHT_WORKSPACE
    )
    widget.show()
    qapp.processEvents()
    assert widget.size().toTuple() == (667, 346)
    assert widget.minimumSize().toTuple() == (667, 346)
    assert work.contains(widget.windowHandle().frameGeometry())
    widget.close()


def test_later_resize_and_position_survive_hide_show(qapp, monkeypatch):
    work = QRect(0, 0, *TIGHT_WORKSPACE)
    monkeypatch.setattr(components, "_available_workspace", lambda _widget: work)
    monkeypatch.setattr(components, "_frame_margins", lambda _widget: FRAME)
    widget = QWidget()
    components.fit_to_workspace(widget, (300, 200), (760, 560), (200, 150))
    widget.show()
    qapp.processEvents()
    widget.resize(500, 250)
    widget.windowHandle().setFramePosition(QPoint(50, 40))
    widget.hide()
    widget.show()
    before = widget.windowHandle().frameGeometry()
    qapp.processEvents()
    assert widget.size().toTuple() == (500, 250)
    assert widget.windowHandle().frameGeometry() == before
    widget.close()


@pytest.mark.parametrize("origin", [(-800, -300), (120, 75)])
@pytest.mark.parametrize("edge", ["left", "right", "top", "bottom"])
def test_first_show_moves_only_the_frame_edge_outside_the_workspace(
    qapp, monkeypatch, origin, edge
):
    work = QRect(*origin, *TIGHT_WORKSPACE)
    monkeypatch.setattr(components, "_available_workspace", lambda _widget: work)
    widget = QWidget()
    components.fit_to_workspace(widget, (200, 120), (320, 180), (100, 80))
    positions = {
        "left": (work.left() - 50, work.top() + 30),
        "right": (work.right() + 50, work.top() + 30),
        "top": (work.left() + 30, work.top() - 50),
        "bottom": (work.left() + 30, work.bottom() + 50),
    }
    window = widget.windowHandle()
    window.setFramePosition(QPoint(*positions[edge]))
    widget.show()
    before = window.frameGeometry()
    qapp.processEvents()
    after = window.frameGeometry()
    assert work.contains(after)
    assert getattr(after, edge)() == getattr(work, edge)()
    if edge in ("left", "right"):
        assert after.top() == before.top()
    else:
        assert after.left() == before.left()
    widget.close()


def test_roomy_position_and_default_are_not_changed(qapp, monkeypatch):
    work = QRect(100, 75, *ROOMY_WORKSPACE)
    monkeypatch.setattr(components, "_available_workspace", lambda _widget: work)
    monkeypatch.setattr(components, "_frame_margins", lambda _widget: FRAME)
    widget = QWidget()
    components.fit_to_workspace(
        widget, WINDOW_PREFERRED_MINIMUM, WINDOW_DEFAULT_SIZE, WINDOW_ABSOLUTE_MINIMUM
    )
    widget.windowHandle().setFramePosition(QPoint(250, 150))
    widget.show()
    before = widget.windowHandle().frameGeometry()
    qapp.processEvents()
    assert widget.size().toTuple() == WINDOW_DEFAULT_SIZE
    assert widget.minimumSize().toTuple() == WINDOW_PREFERRED_MINIMUM
    assert widget.windowHandle().frameGeometry() == before
    widget.close()


def _assert_reachable(window, control):
    assert control.isVisibleTo(window)
    assert control.width() > 0 and control.height() > 0
    bounds = QRect(control.mapTo(window, QPoint(0, 0)), control.size())
    assert window.rect().contains(bounds), (bounds, window.rect())


def test_terms_tab_order_follows_the_visual_row(qapp):
    class Configured:
        is_configured = True

    view = TermsView(Configured())
    view.resize(1000, 700)
    view.show()
    view.query_edit.setFocus()
    qapp.processEvents()
    try:
        assert qapp.focusWidget() is view.query_edit
        QTest.keyClick(view.query_edit, Qt.Key.Key_Tab)
        assert qapp.focusWidget() is view.source_lang_selector
        QTest.keyClick(view.source_lang_selector, Qt.Key.Key_Tab)
        assert qapp.focusWidget() is view.category_filter
        QTest.keyClick(view.category_filter, Qt.Key.Key_Tab)
        assert qapp.focusWidget() is view.search_button
    finally:
        view.close()


def test_terms_empty_state_keeps_the_search_under_the_title(qapp):
    class Unconfigured:
        is_configured = False

    view = TermsView(Unconfigured())
    view.resize(1000, 700)
    view.show()
    qapp.processEvents()
    try:
        title = next(
            label
            for label in view.findChildren(QLabel)
            if label.text() == strings.PAGE_TITLE_TERMS
        )
        assert title.height() < 40
        assert view.query_edit.geometry().top() < 100
        assert view.status_label.geometry().height() < 40
    finally:
        view.close()


@pytest.mark.parametrize("size", [(1000, 700), (640, 380), (580, 380)])
def test_terms_empty_state_keeps_its_copy_together(qapp, size):
    """The card fills the page; the words inside it must stay one block.

    The page title and the status line used to absorb the empty state's
    leftover height, so they were given fixed vertical policies. The card took
    the height instead - and the same distribution happened one level down
    inside it: a one-line title became a 285px box, its subtitle sat 250px
    below it, and the action row stretched into a band with the button
    floating in the middle of it.

    Every row here is a label whose text is one line at these widths, so the
    numbers are about the layout, not about where the text happened to wrap.
    """

    class Configured:
        is_configured = True

    view = TermsView(Configured())
    view.resize(*size)
    view.show()
    qapp.processEvents()
    try:
        # The real no-match state, through the view's own render path: title,
        # subtitle and the bridge button that carries the query onward.
        view._render_result(
            TermsResult(query="音之门", matches=(), request_id="req-empty")
        )
        qapp.processEvents()
        card = view.empty_card
        title = card.findChild(QLabel, "emptyTitle")
        subtitle = card.findChild(QLabel, "emptySubtitle")
        action = card.findChild(QWidget, "emptyAction")
        button = card.findChild(QPushButton)
        assert title is not None and subtitle is not None and action is not None
        assert button is not None and button.parentWidget() is action

        # Each row keeps the height its text needs. Before this, the title
        # was 40% of the card and the button sat in a band twice its height.
        line = title.fontMetrics().height()
        assert title.height() <= 2 * line
        assert subtitle.height() <= 3 * line
        assert action.height() <= 2 * button.height()

        # The three lines are one block: the subtitle sits directly under the
        # title, and the button directly under the subtitle, at the layout's
        # own 8px spacing rather than wherever a share of the leftover height
        # put them.
        assert 0 <= subtitle.geometry().top() - title.geometry().bottom() <= 12
        assert 0 <= action.geometry().top() - subtitle.geometry().bottom() <= 12

        # ...and the block is centred in the card as a group.
        block_centre = (title.geometry().top() + action.geometry().bottom()) / 2
        assert abs(block_centre - card.height() / 2) <= 0.05 * card.height()
    finally:
        view.close()


def test_real_windows_keep_actions_and_editors_reachable_at_client_budget(
    qapp, monkeypatch
):
    work = QRect(0, 0, *TIGHT_WORKSPACE)
    monkeypatch.setattr(components, "_available_workspace", lambda _widget: work)
    monkeypatch.setattr(components, "_frame_margins", lambda _widget: FRAME)
    previous = qapp.styleSheet()
    qapp.setStyleSheet(theme.load_stylesheet(APPEARANCE_LIGHT))
    main = MainWindow(ClientConfig())
    dialog = SettingsDialog(ClientConfig())
    try:
        for window in (main, dialog):
            window.show()
            qapp.processEvents()
            assert window.size().toTuple() == (667, 346)
            assert window.minimumHeight() == 346
            assert work.contains(window.windowHandle().frameGeometry())

        _assert_reachable(main, main.menuBar())
        file_actions = main.menuBar().actions()[0].menu().actions()[:4]
        assert [action.text() for action in file_actions] == [
            strings.MANUSCRIPT_NEW, strings.MANUSCRIPT_OPEN,
            strings.MANUSCRIPT_SAVE, strings.MANUSCRIPT_SAVE_AS,
        ]
        assert all(action.isEnabled() for action in file_actions)
        for control in (
            main.manuscript_view.new_button, main.manuscript_view.open_button,
            main.manuscript_view.save_button, main.manuscript_view.save_as_button,
            main.manuscript_view.source_edit.viewport(),
            main.manuscript_view.target_edit.viewport(),
        ):
            _assert_reachable(main, control)

        box = dialog.findChild(QDialogButtonBox)
        assert box is not None
        for button in (QDialogButtonBox.StandardButton.Ok, QDialogButtonBox.StandardButton.Cancel):
            _assert_reachable(dialog, box.button(button))
    finally:
        dialog.close()
        main.close()
        qapp.setStyleSheet(previous)


def test_a_fractional_pixel_ratio_holds_back_a_logical_pixel(qapp, monkeypatch) -> None:
    """150% scaling rounds in device pixels, not logical ones.

    Qt reports the native decoration margins as whole logical pixels while the
    frame it moves is made of whole device pixels, so a window placed exactly
    against the right edge ends up two device pixels past it. The clamp reserves
    one logical pixel at a fractional ratio - and nothing at 100%, where a
    logical pixel already is a whole device pixel.
    """
    work = QRect(0, 0, 1450, 940)
    frame = QMargins(8, 30, 8, 8)
    monkeypatch.setattr(components, "_available_workspace", lambda _widget: work)
    monkeypatch.setattr(components, "_frame_margins", lambda _widget: frame)
    sizes = {}
    for ratio in (1.0, 1.5):
        monkeypatch.setattr(components, "_device_pixel_ratio", lambda _widget, ratio=ratio: ratio)
        widget = QWidget()
        components.fit_to_workspace(widget, (960, 640), (1440, 910), (640, 380))
        widget.show()
        qapp.processEvents()
        try:
            assert components.frame_overflow(work, widget.windowHandle().frameGeometry()) == (0, 0, 0, 0)
            sizes[ratio] = widget.size().toTuple()
        finally:
            widget.close()
    assert sizes[1.0] == (1434, 902)
    assert sizes[1.5] == (1433, 901)


def test_the_rounding_guard_is_zero_only_at_a_whole_ratio() -> None:
    assert [components.rounding_guard(r) for r in (1.0, 2.0, 3.0)] == [0, 0, 0]
    assert components.rounding_guard(1.5) == 1
    assert components.rounding_guard(1.25) == 1
    assert components.rounding_guard(0.75) == 2
    assert components.rounding_guard(0) == 0


def test_frame_overflow_names_each_edge() -> None:
    work = QRect(100, 50, 200, 100)
    inside = QRect(120, 60, 100, 50)
    assert components.frame_overflow(work, inside) == (0, 0, 0, 0)
    assert components.frame_overflow(work, QRect(90, 40, 100, 50)) == (10, 10, 0, 0)
    assert components.frame_overflow(work, QRect(250, 140, 100, 50)) == (0, 0, 50, 40)


def test_a_frame_qt_reports_too_large_is_shrunk_to_the_workspace(qapp, monkeypatch) -> None:
    """The measured frame is the authority, not the arithmetic.

    Stubbed to keep the size it was given, the clamp would leave a window
    wider than the desktop; the first-show correction has to take the rest
    back from the frame Qt really has.
    """
    work = QRect(0, 0, 400, 300)
    monkeypatch.setattr(components, "_available_workspace", lambda _widget: work)
    monkeypatch.setattr(components, "_frame_margins", lambda _widget: QMargins())
    monkeypatch.setattr(
        components,
        "clamp_to_workspace",
        lambda size, minimum, default, floor, margins=None, **kwargs: (minimum, default),
    )
    widget = QWidget()
    components.fit_to_workspace(widget, (100, 80), (600, 500), (50, 40))
    widget.show()
    qapp.processEvents()
    try:
        # As small as its own floor allows and no wider than the desktop: the
        # exact numbers depend on the frame this platform draws.
        assert widget.width() < 600 and widget.height() < 500
        assert work.contains(widget.windowHandle().frameGeometry())
    finally:
        widget.close()


def test_the_correction_never_grows_back_to_the_minimum_the_fit_gave_up(
    qapp, monkeypatch
) -> None:
    """A tight workspace makes the fit give up its preferred minimum.

    The first-show correction clamps the minimum down to what the desktop can
    hold; measuring the frame afterwards must use THAT floor. Using the minimum
    the window arrived with resized it back up, which put it outside the
    desktop again and dropped the reposition it was about to do.
    """
    work = QRect(0, 0, 800, 600)
    roomy = QRect(0, 0, 2560, 1440)
    monkeypatch.setattr(
        components, "_available_workspace",
        lambda widget: roomy if not widget.isVisible() else work,
    )
    monkeypatch.setattr(components, "_frame_margins", lambda _widget: FRAME)
    # 150% scaling: the rounding guard is the reserved logical pixel.
    monkeypatch.setattr(components, "_device_pixel_ratio", lambda _widget: 1.5)
    widget = QWidget()
    components.fit_to_workspace(
        widget, WINDOW_PREFERRED_MINIMUM, WINDOW_DEFAULT_SIZE, WINDOW_ABSOLUTE_MINIMUM
    )
    assert widget.minimumSize().toTuple() == WINDOW_PREFERRED_MINIMUM
    widget.windowHandle().setFramePosition(QPoint(50, 50))
    widget.show()
    qapp.processEvents()
    try:
        # 800-16-1 by 600-38-1: the new floor, smaller than the preference.
        assert widget.minimumSize().toTuple() == (783, 561)
        assert widget.size().toTuple() == (783, 561), "the frame fit grew the window back"
        assert work.contains(widget.windowHandle().frameGeometry())
    finally:
        widget.close()
