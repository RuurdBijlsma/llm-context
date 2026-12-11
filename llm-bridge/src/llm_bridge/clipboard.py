from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes
from pathlib import Path

import pyperclip

CF_HDROP = 15


def read_text() -> str:
    return pyperclip.paste() or ""


def write_text(text: str) -> None:
    pyperclip.copy(text)


def read_file_drop_list() -> list[Path]:
    """
    Read Windows Explorer / IDE FileDropList (CF_HDROP) from clipboard via ctypes.
    Returns an empty list if clipboard does not contain file drops or on non-Windows.
    """
    if sys.platform != "win32":
        return []

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)

    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL

    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE

    shell32.DragQueryFileW.argtypes = [
        wintypes.HANDLE,
        wintypes.UINT,
        wintypes.LPWSTR,
        wintypes.UINT,
    ]
    shell32.DragQueryFileW.restype = wintypes.UINT

    if not user32.IsClipboardFormatAvailable(CF_HDROP):
        return []

    opened = False
    for _ in range(5):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.02)

    if not opened:
        return []

    try:
        hdrop = user32.GetClipboardData(CF_HDROP)
        if not hdrop:
            return []

        count = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
        paths: list[Path] = []
        for idx in range(count):
            length = shell32.DragQueryFileW(hdrop, idx, None, 0)
            if length == 0:
                continue
            buf = ctypes.create_unicode_buffer(length + 1)
            shell32.DragQueryFileW(hdrop, idx, buf, length + 1)
            paths.append(Path(buf.value))
        return paths
    finally:
        user32.CloseClipboard()