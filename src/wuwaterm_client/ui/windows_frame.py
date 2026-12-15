"""Color the native Windows frame without replacing its hit testing or system menu."""

import ctypes

from PySide6.QtCore import Qt

from .. import theme

_DARK_MODE = 20
_BORDER_COLOR = 34
_CAPTION_COLOR = 35
_TEXT_COLOR = 36


def _colorref(hex_color: str) -> int:
    return int.from_bytes(bytes.fromhex(hex_color[1:]), "little")


def apply_frame(window) -> None:
    # Focus can change while Qt destroys a native handle. Frame decoration
    # must also be optional on systems without a functioning DWM API.
    try:
        if window is None or window.type() not in (Qt.WindowType.Window, Qt.WindowType.Dialog):
            return
        scheme = theme.current_scheme()
        colors = theme.TOKENS_BY_SCHEME[scheme]
        handle = window.winId()
        if not handle:
            return
        hwnd = ctypes.c_void_p(int(handle))
        # Older Windows versions ignore unsupported attributes (E_INVALIDARG).
        for attribute, value in (
            (_DARK_MODE, int(scheme == theme.SCHEME_DARK)),
            (_BORDER_COLOR, _colorref(colors["border-subtle"])),
            (_CAPTION_COLOR, _colorref(colors["bg-layer"])),
            (_TEXT_COLOR, _colorref(colors["text-primary"])),
        ):
            data = ctypes.c_uint32(value)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attribute, ctypes.byref(data), ctypes.sizeof(data)
            )
    except (OSError, AttributeError, RuntimeError):
        return
