"""Settings stored as JSON in %APPDATA%\\RecordAnywhere\\settings.json."""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .hotkeys import ACTIONS, DEFAULT_HOTKEYS

APP_NAME = "RecordAnywhere"
OLD_APP_NAME = "AccessibleRecorder"  # used before version 1.0.2

FORMATS = ["wav", "flac", "mp3", "ogg", "m4a", "opus"]
FORMAT_LABELS = {
    "wav": "WAV (uncompressed)",
    "flac": "FLAC (lossless)",
    "mp3": "MP3",
    "ogg": "OGG Vorbis",
    "m4a": "M4A (AAC, needs ffmpeg)",
    "opus": "Opus (needs ffmpeg)",
}
FFMPEG_FORMATS = {"m4a", "opus"}

SOURCES = ["mic", "loopback", "both", "app", "app_mic"]
SOURCE_LABELS = {
    "mic": "Microphone",
    "loopback": "Computer sound",
    "both": "Microphone and computer sound",
    "app": "One app's sound",
    "app_mic": "One app's sound and microphone",
}
APP_SOURCES = {"app", "app_mic"}


def available_sources() -> list[str]:
    """Sources this Windows supports (one-app capture needs Windows 10 2004 or later)."""
    from . import winaudio
    return [s for s in SOURCES if s not in APP_SOURCES or winaudio.is_supported()]


def app_data_dir() -> Path:
    base = Path(os.environ.get("APPDATA") or str(Path.home()))
    new, old = base / APP_NAME, base / OLD_APP_NAME
    if old.is_dir() and not new.exists():
        try:
            old.rename(new)  # settings and unsaved sessions move with the folder
        except OSError:
            shutil.copytree(old, new)  # e.g. a file is open: copy instead, leave the old folder
    return new


def default_recordings_dir() -> Path:
    return Path.home() / "Documents" / "Recordings"


@dataclass
class Settings:
    destination: str = field(default_factory=lambda: str(default_recordings_dir()))
    format: str = "flac"
    source: str = "mic"
    mic_device: str = ""        # "" = system default microphone (soundcard id otherwise)
    loopback_device: str = ""   # "" = system default speaker
    cue_device: str = ""        # "" = system default speaker
    play_cues: bool = True
    speak_time: bool = True     # speak elapsed time with Windows speech when the hotkey is pressed
    hotkeys: dict = field(default_factory=lambda: dict(DEFAULT_HOTKEYS))
    app_exe: str = ""           # remembered app for the one-app sources, e.g. "firefox.exe"
    app_name: str = ""          # its spoken name, e.g. "Firefox"
    check_updates: bool = True  # check GitHub for a new version when the app starts
    last_update_check: str = "" # ISO date of the last successful check

    def normalised(self) -> "Settings":
        if self.format not in FORMATS:
            self.format = "flac"
        if self.source not in SOURCES:
            self.source = "mic"
        hk = dict(DEFAULT_HOTKEYS)
        if isinstance(self.hotkeys, dict):
            hk.update({k: str(v) for k, v in self.hotkeys.items() if k in ACTIONS})
        self.hotkeys = hk
        for name in ("destination", "mic_device", "loopback_device", "cue_device", "app_exe", "app_name",
                     "last_update_check"):
            if not isinstance(getattr(self, name), str):
                setattr(self, name, "")
        for name in ("play_cues", "speak_time", "check_updates"):
            if not isinstance(getattr(self, name), bool):
                setattr(self, name, True)
        if not self.destination:
            self.destination = str(default_recordings_dir())
        return self


def load(path: Path | None = None) -> Settings:
    path = path or app_data_dir() / "settings.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Settings().normalised()
    if not isinstance(raw, dict):
        return Settings().normalised()
    known = {f.name for f in fields(Settings)}
    return Settings(**{k: v for k, v in raw.items() if k in known}).normalised()


def save(settings: Settings, path: Path | None = None) -> None:
    path = path or app_data_dir() / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
    os.replace(tmp, path)
