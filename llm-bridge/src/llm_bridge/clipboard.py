from __future__ import annotations

import ctypes
import re
import sys
import time
from ctypes import wintypes
from pathlib import Path

import pyperclip

CF_HDROP = 15
_CF_HTML_START_RE = re.compile(r"StartFragment:(\d+)")
_CF_HTML_END_RE = re.compile(r"EndFragment:(\d+)")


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


def read_html_clipboard() -> str | None:
    """
    Read Windows clipboard 'HTML Format' (CF_HTML) fragment when present.
    Useful when copying rendered responses from web UIs that strip ``` fences from plain text.
    """
    if sys.platform != "win32":
        return None

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterClipboardFormatW.restype = wintypes.UINT

    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL

    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE

    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID

    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL

    kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t

    cf_html = user32.RegisterClipboardFormatW("HTML Format")
    if not cf_html or not user32.IsClipboardFormatAvailable(cf_html):
        return None

    opened = False
    for _ in range(5):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.02)

    if not opened:
        return None

    try:
        handle = user32.GetClipboardData(cf_html)
        if not handle:
            return None
        size = kernel32.GlobalSize(handle)
        ptr = kernel32.GlobalLock(handle)
        if not ptr or size == 0:
            return None
        try:
            raw_bytes = ctypes.string_at(ptr, size).rstrip(b"\x00")
        finally:
            kernel32.GlobalUnlock(handle)

        header = raw_bytes[:512].decode("ascii", errors="ignore")
        m_start = _CF_HTML_START_RE.search(header)
        m_end = _CF_HTML_END_RE.search(header)
        if m_start and m_end:
            start, end = int(m_start.group(1)), int(m_end.group(1))
            if 0 <= start <= end <= len(raw_bytes):
                return raw_bytes[start:end].decode("utf-8", errors="replace") or None

        return raw_bytes.decode("utf-8", errors="replace")
    finally:
        user32.CloseClipboard()
