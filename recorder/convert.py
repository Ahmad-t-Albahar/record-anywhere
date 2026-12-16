"""Convert raw session parts to the user's chosen format.

WAV, FLAC, OGG and MP3 are written with soundfile (libsndfile).
M4A (AAC) and Opus are encoded by an ffmpeg found on PATH.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable

import soundfile as sf

from . import naming
from .session import Session
from .settings import FFMPEG_FORMATS

_SF_FORMATS = {
    "wav": ("WAV", "PCM_16"),
    "flac": ("FLAC", "PCM_16"),
    "ogg": ("OGG", "VORBIS"),
    "mp3": ("MP3", "MPEG_LAYER_III"),
}
_FFMPEG_CODECS = {
    "m4a": ["-c:a", "aac", "-b:a", "192k"],
    "opus": ["-c:a", "libopus", "-b:a", "128k"],
}
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
BLOCK = 48000


class ConversionError(Exception):
    pass


def find_ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def available_formats(ffmpeg: str | None) -> list[str]:
    from .settings import FORMATS
    return [f for f in FORMATS if f not in FFMPEG_FORMATS or ffmpeg]


def _temp_name(out: Path) -> Path:
    return out.with_name(f"{out.stem}.saving{out.suffix}")


def convert_raw(raw: Path, samplerate: int, channels: int, out: Path, fmt: str,
                ffmpeg: str | None = None) -> None:
    """Convert one raw s16le file to out (written via a temp name, then renamed)."""
    tmp = _temp_name(out)
    try:
        if fmt in _SF_FORMATS:
            container, subtype = _SF_FORMATS[fmt]
            with sf.SoundFile(raw, "r", samplerate=samplerate, channels=channels,
                              format="RAW", subtype="PCM_16", endian="LITTLE") as src, \
                 sf.SoundFile(tmp, "w", samplerate=samplerate, channels=channels,
                              format=container, subtype=subtype) as dst:
                for block in src.blocks(blocksize=BLOCK, dtype="int16" if fmt in ("wav", "flac") else "float32"):
                    dst.write(block)
        elif fmt in _FFMPEG_CODECS:
            if not ffmpeg:
                raise ConversionError(f"{fmt.upper()} needs ffmpeg, which wasn't found on PATH.")
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                   "-f", "s16le", "-ar", str(samplerate), "-ac", str(channels), "-i", str(raw),
                   *_FFMPEG_CODECS[fmt], str(tmp)]
            result = subprocess.run(cmd, capture_output=True, text=True, creationflags=_NO_WINDOW)
            if result.returncode != 0:
                raise ConversionError(f"ffmpeg failed: {result.stderr.strip()[-300:]}")
        else:
            raise ConversionError(f"Unknown format {fmt}")
        os.replace(tmp, out)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def save_session(session: Session, folder: Path, base: str, fmt: str,
                 ffmpeg: str | None = None,
                 progress: Callable[[int, int], None] | None = None,
                 explicit_first: Path | None = None) -> list[Path]:
    """Convert every part of a session. Returns the files written.

    explicit_first: a path the user picked in a Save As dialog (already confirmed
    for overwrite). With several parts it supplies the folder and base name.
    """
    parts = session.part_paths()
    if not parts:
        raise ConversionError("The recording is empty.")
    if explicit_first is not None:
        folder, base = explicit_first.parent, explicit_first.stem
    folder.mkdir(parents=True, exist_ok=True)
    if explicit_first is not None and len(parts) == 1:
        outputs = [explicit_first]
    else:
        outputs = naming.output_paths(folder, base, len(parts), fmt)
    written = []
    for i, (raw, out) in enumerate(zip(parts, outputs), start=1):
        if progress:
            progress(i, len(parts))
        convert_raw(raw, session.samplerate, session.channels, out, fmt, ffmpeg)
        written.append(out)
    return written


def audio_duration(path: Path) -> float | None:
    """Duration in seconds, or None if it can't be read."""
    try:
        return sf.info(str(path)).duration
    except Exception:
        pass
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        out = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                              "-of", "default=nw=1:nk=1", str(path)],
                             capture_output=True, text=True, timeout=10, creationflags=_NO_WINDOW)
        return float(out.stdout.strip())
    except (ValueError, OSError, subprocess.SubprocessError):
        return None
