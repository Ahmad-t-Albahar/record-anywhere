"""Crash-safe session storage.

While recording, audio goes straight to disk as raw 16-bit PCM part files
(part001.raw, part002.raw ...) next to a small session.json describing the
format. Raw PCM has no header to finalise, so whatever reached the disk before
a crash is playable after recovery. A session folder is deleted only after its
parts have been saved in the chosen format, or the user discards it.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import time
import uuid
from pathlib import Path

SAMPLE_BYTES = 2  # int16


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
        try:
            meta = json.loads((folder / "session.json").read_text(encoding="utf-8"))
            int(meta["samplerate"]), int(meta["channels"]), list(meta["parts"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return cls(folder, meta)

    @staticmethod
    def find_all(root: Path) -> list["Session"]:
        if not root.is_dir():
            return []
        found = []
        for child in sorted(root.iterdir()):
            if child.is_dir():
                s = Session.load(child)
                if s is not None:
                    found.append(s)
        return found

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

    def part_paths(self) -> list[Path]:
        """Parts that contain at least one whole frame."""
        frame = self.channels * SAMPLE_BYTES
        paths = []
        for name in self.meta["parts"]:
            p = self.folder / name
            try:
                if p.stat().st_size >= frame:
                    paths.append(p)
            except OSError:
                pass
        return paths

    def part_frames(self, path: Path) -> int:
        return path.stat().st_size // (self.channels * SAMPLE_BYTES)

    def duration(self) -> float:
        return sum(self.part_frames(p) for p in self.part_paths()) / self.samplerate

    # ---- writing (called from the writer thread only) ----------------------------
    def open_part(self) -> Path:
        self.close_part()
        name = f"part{len(self.meta['parts']) + 1:03d}.raw"
        self.meta["parts"].append(name)
        self._save_meta()
        path = self.folder / name
        self._fh = open(path, "ab", buffering=0)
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
        self.close_part()
        self.meta["state"] = "stopped"
        self._save_meta()

    def delete(self) -> None:
        self.close_part()
        shutil.rmtree(self.folder, ignore_errors=True)

    def _save_meta(self) -> None:
        tmp = self.folder / "session.json.tmp"
        tmp.write_text(json.dumps(self.meta, indent=1), encoding="utf-8")
        os.replace(tmp, self.folder / "session.json")
