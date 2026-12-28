"""Crash-safe session storage.

While recording, audio goes straight to disk as raw 16-bit PCM part files
(part001.raw, part002.raw ...) next to a small session.json describing the
format. Raw PCM has no header to finalise, so whatever reached the disk before
a crash is playable after recovery.

A session folder is deleted only when every part was saved and the saved files
were checked, when the user confirms discarding it, or when it holds no audio at
all. A part that can't be looked at is never taken for an empty one: see scan().
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import naming

SAMPLE_BYTES = 2  # int16
TRASH_SUFFIX = ".deleting"  # a session folder that is already saved or discarded


@dataclass(frozen=True)
class Part:
    """One raw part with audio in it, or one that couldn't be checked (problem says why)."""
    path: Path
    frames: int = 0
    problem: str = ""


def reason(exc: BaseException) -> str:
    """A short cause for a message: 'Access is denied' rather than the errno and path."""
    return (getattr(exc, "strerror", None) or str(exc) or type(exc).__name__).rstrip(".")


def _is_raw_part(name: str) -> bool:
    return name.startswith("part") and name.endswith(".raw")


class Session:
    def __init__(self, folder: Path, meta: dict):
        self.folder = folder
        self.meta = meta
        self._fh = None
        self._last_sync = 0.0

    # ---- creation / discovery -------------------------------------------------
    @classmethod
    def create(cls, root: Path, samplerate: int, channels: int,
               started: _dt.datetime | None = None) -> "Session":
        started = started or _dt.datetime.now()
        folder = root / f"{started:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        folder.mkdir(parents=True)
        meta = {
            "version": 1,
            "started": started.isoformat(timespec="seconds"),
            "samplerate": samplerate,
            "channels": channels,
            "sample_format": "s16le",
            "state": "recording",
            "parts": [],
        }
        session = cls(folder, meta)
        session._save_meta()
        return session

    @classmethod
    def load(cls, folder: Path) -> "Session | None":
        # The .tmp copy is only there if the app or the PC died while updating session.json.
        for name in ("session.json", "session.json.tmp"):
            try:
                meta = json.loads((folder / name).read_text(encoding="utf-8"))
                if (int(meta["samplerate"]) > 0 and int(meta["channels"]) > 0
                        and all(isinstance(p, str) for p in list(meta["parts"]))):
                    return cls(folder, meta)
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return None

    @staticmethod
    def _folders(root: Path) -> list[Path]:
        if not root.is_dir():
            return []
        return [c for c in sorted(root.iterdir()) if c.is_dir() and not c.name.endswith(TRASH_SUFFIX)]

    @staticmethod
    def find_all(root: Path) -> list["Session"]:
        return [s for s in map(Session.load, Session._folders(root)) if s is not None]

    @staticmethod
    def find_unreadable(root: Path) -> list[Path]:
        """Folders that hold audio, or can't be opened, but whose session.json can't be read."""
        found = []
        for folder in Session._folders(root):
            if Session.load(folder) is None:
                try:
                    if not any(_is_raw_part(n) for n in os.listdir(folder)):
                        continue
                except OSError:
                    pass
                found.append(folder)
        return found

    @staticmethod
    def empty_trash(root: Path) -> None:
        """Finish deleting sessions whose clean-up was cut short (see delete)."""
        if root.is_dir():
            for child in root.iterdir():
                if child.name.endswith(TRASH_SUFFIX):
                    shutil.rmtree(child, ignore_errors=True)

    # ---- properties -------------------------------------------------------------
    @property
    def samplerate(self) -> int:
        return int(self.meta["samplerate"])

    @property
    def channels(self) -> int:
        return int(self.meta["channels"])

    @property
    def started(self) -> _dt.datetime:
        try:
            return _dt.datetime.fromisoformat(self.meta["started"])
        except (KeyError, ValueError):
            return _dt.datetime.fromtimestamp(self.folder.stat().st_mtime)

    @property
    def state(self) -> str:
        return self.meta.get("state", "recording")

    def scan(self) -> list[Part]:
        """Every part that has audio or might have; an empty list means there is truly none.

        Parts known to be shorter than one frame are left out. A part that is
        missing or can't be examined is returned with a problem, and so is a raw
        file on disk that session.json doesn't list (it may not have been updated
        before a power cut), so that nothing is deleted without being saved.
        """
        names = list(self.meta["parts"])
        try:
            extra = [n for n in os.listdir(self.folder) if _is_raw_part(n) and n not in names]
            names += sorted(extra, key=lambda n: (len(n), n))
        except OSError as exc:  # there may be parts nobody knows about
            return [Part(self.folder, problem=reason(exc))]
        parts = []
        frame = self.channels * SAMPLE_BYTES
        for name in names:
            path = self.folder / name
            try:
                size = path.stat().st_size
            except OSError as exc:
                parts.append(Part(path, problem=reason(exc)))
                continue
            if size >= frame:
                parts.append(Part(path, size // frame))
        return parts

    def part_paths(self) -> list[Path]:
        """Parts that contain at least one whole frame and can be examined now."""
        return [p.path for p in self.scan() if not p.problem]

    def duration(self) -> float:
        return sum(p.frames for p in self.scan()) / self.samplerate

    # ---- writing (called from the writer thread only) ----------------------------
    def open_part(self) -> Path:
        self.close_part()
        name = f"part{len(self.meta['parts']) + 1:03d}.raw"
        path = self.folder / name
        # The file first: a crash in between leaves an extra file, not a listed part that is missing.
        self._fh = open(path, "ab", buffering=0)
        self.meta["parts"].append(name)
        self._save_meta()
        return path

    def write(self, pcm: bytes) -> None:
        if self._fh is None:
            self.open_part()
        self._fh.write(pcm)
        now = time.monotonic()
        if now - self._last_sync > 5.0:  # survive power loss, not just a crash
            os.fsync(self._fh.fileno())
            self._last_sync = now

    def close_part(self) -> None:
        if self._fh is not None:
            try:
                os.fsync(self._fh.fileno())
            finally:
                self._fh.close()
                self._fh = None

    @property
    def has_open_part(self) -> bool:
        return self._fh is not None

    def mark_stopped(self) -> None:
        self.meta["state"] = "stopped"
        try:
            self.close_part()
            self._save_meta()
        except OSError:
            pass  # e.g. a full disk: the audio is there and must still be offered for saving

    def note_temp(self, path: Path | None) -> None:
        """Remember the unfinished output file of a save, so it can be removed if the app dies."""
        self.meta.pop("temp", None)
        if path is not None:
            self.meta["temp"] = str(path)
        try:
            self._save_meta()
        except OSError:
            pass  # the save matters more; at worst an unfinished file stays behind

    def clear_temp(self) -> None:
        """Remove the unfinished file of an earlier save, and only that exact file."""
        name = self.meta.get("temp")
        if not isinstance(name, str):
            return
        if naming.is_temp(Path(name)):
            try:
                Path(name).unlink(missing_ok=True)
            except OSError:
                return  # in use: try again next time
        self.note_temp(None)

    def delete(self) -> str:
        """Delete the session: only after a checked save, a confirmed discard, or if it is empty.

        The folder is renamed first, which works for all of it or none of it, so a
        file held by another program can't leave half a recording behind.
        Returns "deleted", "kept" (nothing was touched) or "leftover" (it is no longer
        a recording, and empty_trash removes the rest at the next start).
        """
        self.close_part()
        self.clear_temp()
        trash = self.folder.with_name(self.folder.name + TRASH_SUFFIX)
        for attempt in range(3):
            try:
                os.rename(self.folder, trash)
                break
            except FileNotFoundError:
                return "deleted"
            except OSError:  # often a virus scanner or the search indexer, gone in a moment
                if attempt == 2:
                    return "kept"
                time.sleep(0.1)
        shutil.rmtree(trash, ignore_errors=True)
        return "leftover" if trash.exists() else "deleted"

    def _save_meta(self) -> None:
        tmp = self.folder / "session.json.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.meta, fh, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.folder / "session.json")
