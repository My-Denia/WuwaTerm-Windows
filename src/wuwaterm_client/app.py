"""Entry point wiring: PySide6 + qasync so httpx runs on the Qt event loop
and an in-flight request can be cancelled from the UI thread."""

from __future__ import annotations

import asyncio
import sys

import qasync
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from . import i18n, strings, theme
from .config import ClientConfig
from .ui.main_window import MainWindow

SELF_CHECK_FLAG = "--self-check"

# Qt 6.7 起 Windows 11 上的默认样式是 windows11,而样式表只覆盖它被写到的那
# 些部件——没被覆盖的部件会保留平台原生外观,于是同一个窗口里出现两种设计语
# 言。统一到一个基底样式,这个变量就消失了。
BASE_STYLE_NAME = "Fusion"


async def _self_check() -> None:
    """Exercise the actual window, managed handshake and shutdown in isolation."""
    import os
    import tempfile
    from pathlib import Path

    from . import segmentation, structure
    from .client_factory import create_dictionary_service
    from .core_manager import CORE_EXECUTABLE_ENV
    from .core_updates import isolate
    from .managed_client import ManagedClient

    # This one-shot process proves the runtime shipped with the GUI: the
    # recorded Core version choice is for normal runs, not for this check.
    isolate()
    if getattr(sys, "frozen", False):
        # This one-shot process must prove the shipped runtime, even on a
        # machine configured to use a different installation during normal use.
        os.environ.pop(CORE_EXECUTABLE_ENV, None)
    segmentation.verify_native_kernel()
    structure.verify_native_structure_check()
    with tempfile.TemporaryDirectory() as data:
        config = ClientConfig()
        service = create_dictionary_service(config, data_dir=Path(data))
        window = MainWindow(config, dictionary_bootstrap=service)
        client = window.api_client
        try:
            if getattr(sys, "frozen", False) and not isinstance(client, ManagedClient):
                raise RuntimeError("packaged direct mode did not select managed Core")
            if isinstance(client, ManagedClient):
                await window.drain_closing_clients()
                if not client.manager.running or client.manager.data_status is None:
                    raise RuntimeError("bundled Core failed to start")
                if "structure-check-v1" not in await client.get_capabilities():
                    raise RuntimeError("Core cannot check document structure")
            if client.is_configured or client.current_origin is not None:
                raise RuntimeError("unexpected initial direct-mode state")
        finally:
            window.close()
            await window.drain_closing_clients()
        if isinstance(client, ManagedClient) and client.manager.running:
            raise RuntimeError("bundled Core failed to stop")


def run(argv: list[str] | None = None) -> int:
    arguments = list(argv if argv is not None else sys.argv)
    self_check = SELF_CHECK_FLAG in arguments
    if self_check:
        arguments = [item for item in arguments if item != SELF_CHECK_FLAG]

    app = QApplication(arguments)
    app.setApplicationName(strings.APP_TITLE)
    app.setStyle(BASE_STYLE_NAME)
    icon = theme.resource_path("app.ico")
    if icon:
        app.setWindowIcon(QIcon(str(icon)))
    if app.platformName() == "windows":
        from .ui.windows_frame import apply_frame

        app.focusWindowChanged.connect(apply_frame)

    # 在构造任何部件之前:Qt 部件在创建时就取好自己的默认文案,右键菜单是现
    # 用现取所以晚装也来得及,但标准按钮盒不是。这里装,后面就没有先英文再中
    # 文的窗口。装的是 Qt 自带部件的那批字(右键菜单、标准按钮),这个程序自
    # 己写的字全部来自 strings.py,与它无关。
    i18n.install_qt_translations(app)

    # 只读一次配置,而且只为了取外观偏好:主窗口有它自己的配置生命周期,这里
    # 不介入。样式在构造主窗口之前下发,窗口第一次显示就是最终外观,不会先闪
    # 一下无样式。
    preferences = ClientConfig.load()
    theme.apply_theme(app, preferences.appearance, zoom=preferences.zoom_percent)
    # 跟随系统是默认值,所以热切换在默认路径上就要工作;固定亮/暗时这个回调
    # 会用记下来的偏好重渲染,等于什么都没变。
    theme.follow_system_scheme(app)

    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)

    # Keep Qt dispatching subprocess pipe events until shutdown has drained.
    app.setQuitOnLastWindowClosed(False)

    async def session():
        closed = asyncio.Event()
        app.lastWindowClosed.connect(closed.set)
        app.aboutToQuit.connect(closed.set)
        window = MainWindow()
        window.show()
        await closed.wait()
        if not window._closed:
            # A forced Qt exit can skip closeEvent. Keep recovery drafts.
            window._schedule_client_close(window.api_client)
        await window.drain_closing_clients()

    with loop:
        if self_check:
            loop.run_until_complete(_self_check())
            return 0
        task = loop.create_task(session())
        task.add_done_callback(lambda _: loop.stop())
        code = loop.run_forever()
        # QApplication.exit() stops dispatch before aboutToQuit waiters can
        # run. Resume just long enough to drain the child and its pipes.
        if not task.done():
            loop.run_until_complete(task)
        task.result()
        return code
