from __future__ import annotations

import os
from pathlib import Path

from lib.core import CliError

TEXT_FILE = "emails.txt"


def folders(root: Path, deadline: float, skip: set[str]) -> tuple[dict, list, bool]:
    return {}, [], False


def to_text(folder: Path) -> dict:
    raise CliError("saved-email conversion is not part of this edition")


def recycle(paths: list[Path]) -> list[Path]:
    if not paths or os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes

    class _Op(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16), ("aborted", wintypes.BOOL),
                    ("mappings", ctypes.c_void_p), ("title", wintypes.LPCWSTR)]

    names = ctypes.create_unicode_buffer("\0".join(str(p) for p in paths) + "\0")
    op = _Op(None, 3, ctypes.cast(names, wintypes.LPCWSTR), None, 0x4 | 0x10 | 0x40 | 0x400, False, None, None)
    ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return [p for p in paths if not p.exists()]
