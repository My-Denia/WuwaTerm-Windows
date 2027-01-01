from wuwaterm_client.ui import main_window as ui


def assert_three_areas_reachable(window: ui.MainWindow) -> None:
    assert window.stack.count() == 3
    assert [window.stack.widget(index) for index in range(3)] == [
        window.manuscript_view, window.terms_view, window.status_view,
    ]
    for page, view in (
        (ui.PAGE_TRANSLATE, window.manuscript_view),
        (ui.PAGE_STATUS, window.status_view),
        (ui.PAGE_TERMS, window.terms_view),
    ):
        window._nav_by_page[page].click()
        assert window.stack.currentWidget() is view
        assert window._nav_by_page[page].isChecked()
        assert sum(button.isChecked() for button in window.nav_buttons) == 1
    window.status_action.trigger()
    assert window.stack.currentWidget() is window.status_view
    assert window._nav_by_page[ui.PAGE_STATUS].isChecked()
