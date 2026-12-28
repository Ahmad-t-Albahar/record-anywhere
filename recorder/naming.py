"""File naming and time formatting helpers (pure functions)."""
from __future__ import annotations

import datetime as _dt
import re
import secrets
from pathlib import Path

_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_TEMP_STEM = re.compile(r"ra-saving-[0-9a-f]{16}")
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                   *(f"LPT{i}" for i in range(1, 10))}


def default_name(when: _dt.datetime) -> str:
    return when.strftime("Recording %Y-%m-%d %H-%M-%S")


def validate_name(name: str) -> str | None:
    """Return a user-facing problem with a file name, or None if it is fine."""
    stripped = name.strip()
    if not stripped:
        return "The name is empty."
    bad = sorted(set(_INVALID.findall(stripped)))
    if bad:
        shown = " ".join(c if c.isprintable() else "control character" for c in bad)
        return f"The name can't contain these characters: {shown}"
    if stripped.endswith("."):
        return "The name can't end with a full stop."
    if stripped.split(".")[0].upper() in _RESERVED_NAMES:
        return f"{stripped} is a name Windows reserves."
    if len(stripped) > 180:
        return "The name is too long."
    return None


def part_names(base: str, count: int) -> list[str]:
    """One part keeps the plain name; several parts are numbered from 1."""
    base = base.strip()
    if count <= 1:
        return [base]
    return [f"{base} part {i}" for i in range(1, count + 1)]


def unique_path(folder: Path, stem: str, ext: str, taken: set[Path] | None = None) -> Path:
    """folder/stem.ext, or 'stem (2).ext' and so on if that already exists."""
    taken = taken or set()
    candidate = folder / f"{stem}.{ext}"
    n = 2
    while candidate.exists() or candidate in taken:
        candidate = folder / f"{stem} ({n}).{ext}"
        n += 1
    return candidate


def output_paths(folder: Path, base: str, count: int, ext: str) -> list[Path]:
    taken: set[Path] = set()
    paths = []
    for stem in part_names(base, count):
        p = unique_path(folder, stem, ext, taken)
        taken.add(p)
        paths.append(p)
    return paths


def create_temp(folder: Path, suffix: str) -> Path:
    """Make a new, empty file for a save in progress. It never reuses a file that is already there."""
    while True:
        path = folder / f"ra-saving-{secrets.token_hex(8)}{suffix}"
        try:
            open(path, "x").close()
            return path
        except FileExistsError:
            pass


def is_temp(path: Path) -> bool:
    return _TEMP_STEM.fullmatch(path.stem) is not None


def _unit(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def spoken_duration(seconds: float) -> str:
    """'1 hour 2 minutes 3 seconds' – reads naturally with a screen reader."""
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(_unit(h, "hour"))
    if m:
        parts.append(_unit(m, "minute"))
    if s or not parts:
        parts.append(_unit(s, "second"))
    return " ".join(parts)


def clock_duration(seconds: float | None) -> str:
    """'1:02:03' or '2:03' for list columns; empty when unknown."""
    if seconds is None:
        return ""
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
