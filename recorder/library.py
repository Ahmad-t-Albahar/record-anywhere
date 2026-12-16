"""The recordings folder: listing, renaming, deleting to the Recycle Bin."""
from __future__ import annotations

import ctypes
import datetime as _dt
import os
import subprocess
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from . import naming
from .settings import FORMATS


@dataclass
class Recording:
    path: Path
    modified: _dt.datetime
    duration: float | None = None

    @property
    def name(self) -> str:
        return self.path.stem

    @property
    def format(self) -> str:
        return self.path.suffix.lstrip(".").upper()


def list_recordings(folder: Path) -> list[Recording]:
    """Audio files in folder, newest first. Skips files still being saved."""
    if not folder.is_dir():
        return []
    items = []
    for p in folder.iterdir():
        if not p.is_file() or p.suffix.lower().lstrip(".") not in FORMATS:
            continue
        if p.stem.endswith(".saving"):
            continue
        try:
            items.append(Recording(p, _dt.datetime.fromtimestamp(p.stat().st_mtime)))
        except OSError:
            pass
    items.sort(key=lambda r: r.modified, reverse=True)
    return items


_durations: dict[tuple[str, int, int], float | None] = {}


def fill_durations(items: list[Recording], probe) -> None:
    """Set each item's duration, probing only files that are new or changed since the last time."""
    if len(_durations) > 10_000:  # old entries for renamed or deleted files
        _durations.clear()
    for item in items:
        try:
            st = item.path.stat()
        except OSError:
            continue
        key = (str(item.path), st.st_mtime_ns, st.st_size)
        if key not in _durations:
            _durations[key] = probe(item.path)
        item.duration = _durations[key]


def rename(path: Path, new_stem: str) -> Path:
    """Rename keeping the extension. Raises ValueError with a user-facing message."""
    problem = naming.validate_name(new_stem)
    if problem:
        raise ValueError(problem)
    target = path.with_name(new_stem.strip() + path.suffix)
    if str(target) == str(path):  # not ==, which ignores case on Windows
        return path
    if target.exists() and target.resolve() != path.resolve():
        raise ValueError(f"A file named {target.name} already exists.")
    path.rename(target)
    return target


# ---- Recycle Bin via SHFileOperationW ---------------------------------------------
class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


_FO_DELETE = 3
_FOF_SILENT = 0x4
_FOF_NOCONFIRMATION = 0x10
_FOF_ALLOWUNDO = 0x40
_FOF_NOERRORUI = 0x400
_FOF_WANTNUKEWARNING = 0x4000  # ask before deleting for good when a file can't be recycled


def move_to_recycle_bin(path: Path) -> None:
    op = _SHFILEOPSTRUCTW()
    op.wFunc = _FO_DELETE
    op.pFrom = str(path.resolve()) + "\0"  # double-null terminated list
    op.fFlags = _FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_SILENT | _FOF_NOERRORUI | _FOF_WANTNUKEWARNING
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if result != 0 or op.fAnyOperationsAborted:
        raise OSError(f"Couldn't move {path.name} to the Recycle Bin (error {result}).")


def open_containing_folder(path: Path) -> None:
    subprocess.Popen(["explorer", f"/select,{path}"])


def play_with_default_app(path: Path) -> None:
    os.startfile(str(path))  # noqa: S606 - user-chosen local file
