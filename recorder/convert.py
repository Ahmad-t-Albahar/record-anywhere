"""Convert raw session parts to the user's chosen format, and check the result.

WAV, FLAC, OGG and MP3 are written with soundfile (libsndfile).
M4A (AAC) and Opus are encoded by an ffmpeg found on PATH.

The caller deletes the original recording once save_session returns, so it must
only return when every part was written, reopened and checked.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Callable

import soundfile as sf

from . import naming
from .session import Part, SAMPLE_BYTES, Session, reason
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
WAV_MAX_BYTES = 2**32 - 4096  # a WAV file's header can't describe more
_saving = threading.Lock()  # one save at a time, so two can't choose the same file names


class ConversionError(Exception):
    pass


class PartialSaveError(ConversionError):
    """Some parts were saved (written) and some weren't. The original must be kept."""

    def __init__(self, written: list[Path], problems: list[str]):
        super().__init__("\n".join(problems))
        self.written = written


def find_ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def available_formats(ffmpeg: str | None) -> list[str]:
    from .settings import FORMATS
    return [f for f in FORMATS if f not in FFMPEG_FORMATS or ffmpeg]


def _encode(raw: Path, samplerate: int, channels: int, tmp: Path, fmt: str, ffmpeg: str | None) -> None:
    with open(raw, "rb"):
        pass  # if it's locked, this says so plainly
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


def _same_audio(raw: Path, frames: int, samplerate: int, channels: int, saved: Path) -> bool:
    """WAV and FLAC lose nothing, so every sample must match the original."""
    with open(raw, "rb") as original, sf.SoundFile(saved) as got:
        if (got.frames, got.samplerate, got.channels) != (frames, samplerate, channels):
            return False
        while frames:
            n = min(frames, BLOCK)
            want = original.read(n * channels * SAMPLE_BYTES)
            if len(want) != n * channels * SAMPLE_BYTES or got.read(n, dtype="int16").astype("<i2").tobytes() != want:
                return False
            frames -= n
    return True


def _decoded_frames(saved: Path, fmt: str, samplerate: int, channels: int, ffmpeg: str | None) -> int:
    """Play the whole file back, as fast as possible, and count what comes out."""
    if fmt in _SF_FORMATS:
        with sf.SoundFile(saved) as got:
            return sum(len(b) for b in got.blocks(blocksize=BLOCK, dtype="float32"))
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror", "-i", str(saved),
           "-f", "s16le", "-ar", str(samplerate), "-ac", str(channels), "-"]
    size = 0
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW) as p:
        while chunk := p.stdout.read(1 << 20):
            size += len(chunk)
    if p.returncode != 0:
        raise ConversionError("The saved file couldn't be played back.")
    return size // (channels * SAMPLE_BYTES)


def _check(raw: Path, frames: int, samplerate: int, channels: int, saved: Path, fmt: str,
           ffmpeg: str | None) -> None:
    """Reopen a saved file. Raises unless it holds the whole recording.

    MP3, OGG, M4A and Opus change the samples on purpose, so there only the length can be
    compared. Encoders pad the end by up to a few hundredths of a second.
    """
    if fmt in ("wav", "flac"):
        ok = _same_audio(raw, frames, samplerate, channels, saved)
    else:
        got = _decoded_frames(saved, fmt, samplerate, channels, ffmpeg)
        ok = got > 0 and -samplerate // 50 <= got - frames <= samplerate // 10
    if not ok:
        raise ConversionError("The saved file didn't match the recording.")
    with open(saved, "rb+") as fh:  # it must be on the disk before the original goes
        os.fsync(fh.fileno())


def _publish(tmp: Path, out: Path, overwrite: bool) -> Path:
    """Give a checked file its final name. Only a file the user agreed to replace is replaced."""
    if overwrite:
        os.replace(tmp, out)
        return out
    while True:
        free = naming.unique_path(out.parent, out.stem, out.suffix[1:])
        try:
            os.rename(tmp, free)  # on Windows this refuses to replace a file
            return free
        except FileExistsError:
            pass


def convert_raw(raw: Path, samplerate: int, channels: int, out: Path, fmt: str,
                ffmpeg: str | None = None, *, frames: int | None = None, overwrite: bool = False,
                note_temp: Callable[[Path | None], None] = lambda path: None) -> Path:
    """Convert one raw s16le file and return the path it was saved to.

    It is written to a new temporary file and only renamed once it has been checked.
    frames: how much audio raw must hold; default, what is there now.
    note_temp: told the temporary file's path, then None once that file is gone.
    """
    if frames is None:
        frames = raw.stat().st_size // (channels * SAMPLE_BYTES)
    if fmt == "wav" and frames * channels * SAMPLE_BYTES > WAV_MAX_BYTES:
        raise ConversionError("It's too long for a WAV file, which holds about "
                              f"{WAV_MAX_BYTES // (channels * SAMPLE_BYTES * samplerate * 3600)} hours. "
                              "Choose FLAC instead: it's lossless too")
    tmp = naming.create_temp(out.parent, out.suffix)
    note_temp(tmp)
    try:
        _encode(raw, samplerate, channels, tmp, fmt, ffmpeg)
        _check(raw, frames, samplerate, channels, tmp, fmt, ffmpeg)
        saved = _publish(tmp, out, overwrite)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
            note_temp(None)
        except OSError:
            pass  # still noted, so the next save or a discard removes it
        raise
    note_temp(None)
    return saved


def describe_problems(parts: list[Part]) -> list[str]:
    """'Part 2 can't be read (Access is denied).' for each part with a problem."""
    if len(parts) == 1:
        return [f"The recording can't be read ({p.problem})." for p in parts if p.problem]
    return [f"Part {i} can't be read ({p.problem})." for i, p in enumerate(parts, start=1) if p.problem]


def save_session(session: Session, folder: Path, base: str, fmt: str,
                 ffmpeg: str | None = None,
                 progress: Callable[[int, int], None] | None = None,
                 explicit_first: Path | None = None) -> list[Path]:
    """Convert every part of a session. Returns the files written.

    Returns only if all of the recording was saved and checked; then, and only then, may the
    original be deleted. Otherwise it saves what it can and raises: PartialSaveError
    if some parts were saved, or a plain ConversionError if none were.

    explicit_first: a path the user picked in a Save As dialog (already confirmed
    for overwrite). With several parts it supplies the folder and base name.
    """
    if explicit_first is not None:
        folder, base = explicit_first.parent, explicit_first.stem
    with _saving:
        parts = session.scan()
        if not parts:
            raise ConversionError("The recording is empty.")
        if all(p.problem for p in parts):
            raise ConversionError("\n".join(describe_problems(parts)))
        if folder.resolve().is_relative_to(session.folder.parent.resolve()):  # it would be deleted too
            raise ConversionError("That folder is where the app keeps unsaved recordings. Choose another one.")
        folder.mkdir(parents=True, exist_ok=True)
        session.clear_temp()
        single = explicit_first is not None and len(parts) == 1
        outputs = [explicit_first] if single else naming.output_paths(folder, base, len(parts), fmt)
        written, problems, first_error = [], [], None
        for i, (part, out) in enumerate(zip(parts, outputs), start=1):
            if progress:
                progress(i, len(parts))
            if part.problem:
                problems.append(f"Part {i} can't be read ({part.problem}).")
                continue
            try:
                written.append(convert_raw(part.path, session.samplerate, session.channels, out, fmt, ffmpeg,
                                           frames=part.frames, overwrite=single, note_temp=session.note_temp))
            except Exception as exc:
                first_error = first_error or exc
                problems.append(f"Part {i} wasn't saved ({reason(exc)})." if len(parts) > 1 else f"{reason(exc)}.")
        if not problems and session.scan() != parts:
            problems.append("The recording changed while it was being saved.")
        if written and problems:
            raise PartialSaveError(written, problems) from first_error
        if problems:
            raise ConversionError("\n".join(problems)) from first_error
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
