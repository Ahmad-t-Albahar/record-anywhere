"""Audio capture engine. Runs entirely off the GUI thread.

Threads:
  * one capture thread per source (microphone and/or WASAPI loopback), each
    pushing float32 blocks into a queue;
  * one writer thread that mixes, applies pause/split/discard and writes
    16-bit PCM to the session's current part file.

The GUI talks to Recorder through its public methods (thread-safe) and gets
errors back through the on_error callback, which it must marshal with
wx.CallAfter.
"""
from __future__ import annotations

import queue
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from .session import Session

SAMPLERATE = 48000
CHANNELS = 2
BLOCK = 960  # 20 ms
MAX_SECONDARY_BACKLOG = SAMPLERATE // 4  # drop older loopback audio beyond 250 ms of drift


@dataclass
class Device:
    id: str
    name: str


def list_microphones() -> list[Device]:
    import soundcard as sc
    return [Device(m.id, m.name) for m in sc.all_microphones(include_loopback=False)]


def list_speakers() -> list[Device]:
    import soundcard as sc
    return [Device(s.id, s.name) for s in sc.all_speakers()]


def default_speaker_id() -> str:
    import soundcard as sc
    return sc.default_speaker().id


def _get_mic(device_id: str):
    import soundcard as sc
    if device_id:
        return sc.get_microphone(device_id, include_loopback=False)
    return sc.default_microphone()


def _get_loopback(speaker_id: str):
    import soundcard as sc
    speaker_id = speaker_id or sc.default_speaker().id
    return sc.get_microphone(speaker_id, include_loopback=True)


def _get_app(pid: int):
    """Capture one app (and the processes it started) through WASAPI process loopback."""
    from .winaudio import ProcessLoopbackDevice
    return ProcessLoopbackDevice(pid)


def to_pcm16(block: np.ndarray) -> bytes:
    return (np.clip(block, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


class _Source(threading.Thread):
    def __init__(self, label: str, opener: Callable, stop: threading.Event,
                 on_error: Callable[[str], None]):
        super().__init__(name=f"capture-{label}", daemon=True)
        self.label = label
        self.opener = opener
        self.stop_event = stop
        self.on_error = on_error
        self.blocks: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=500)
        self.ready = threading.Event()
        self.failed: str | None = None

    def run(self) -> None:
        try:
            device = self.opener()
            with device.recorder(samplerate=SAMPLERATE, channels=CHANNELS, blocksize=BLOCK) as rec:
                self.ready.set()
                while not self.stop_event.is_set():
                    data = rec.record(numframes=BLOCK)
                    try:
                        self.blocks.put(data.astype(np.float32, copy=False), timeout=1)
                    except queue.Full:
                        pass
        except Exception as exc:  # device unplugged, access denied ...
            self.failed = f"{self.label} capture failed: {exc}"
            self.ready.set()
            if not self.stop_event.is_set():
                self.on_error(self.failed)
        finally:
            self.blocks.put(None)  # wake the writer


class Mixer:
    """Combines a primary (clock) source with an optional secondary source.

    The primary source decides how many frames get written; the secondary is
    mixed in best-effort: zero-padded if it is behind, trimmed if it drifts ahead.
    Pure and thread-confined, so it can be unit tested.
    """

    def __init__(self, with_secondary: bool):
        self.with_secondary = with_secondary
        self._backlog = np.zeros((0, CHANNELS), np.float32)

    def add_secondary(self, block: np.ndarray) -> None:
        self._backlog = np.concatenate([self._backlog, block])
        excess = len(self._backlog) - MAX_SECONDARY_BACKLOG
        if excess > 0:
            self._backlog = self._backlog[excess:]

    def mix(self, primary: np.ndarray) -> np.ndarray:
        if not self.with_secondary:
            return primary
        n = len(primary)
        take = self._backlog[:n]
        self._backlog = self._backlog[n:]
        if len(take) < n:
            take = np.concatenate([take, np.zeros((n - len(take), CHANNELS), np.float32)])
        return np.clip(primary + take, -1.0, 1.0)


class Recorder:
    def __init__(self, sessions_root: Path, on_error: Callable[[str], None]):
        self.sessions_root = sessions_root
        self.on_error = on_error
        self._lock = threading.Lock()
        self._state = "idle"
        self._stop = threading.Event()
        self._sources: list[_Source] = []
        self._writer: threading.Thread | None = None
        self.session: Session | None = None
        self._frames = 0
        self._part_frames = 0
        self._part_number = 0
        self._discard = 0
        self._split_gap: int | None = None

    # ---- queries (any thread) --------------------------------------------------
    @property
    def state(self) -> str:
        return self._state

    @property
    def part_number(self) -> int:
        return self._part_number

    def elapsed(self) -> float:
        return self._frames / SAMPLERATE

    def part_elapsed(self) -> float:
        return self._part_frames / SAMPLERATE

    # ---- commands (GUI thread) ---------------------------------------------------
    def start(self, source: str, mic_id: str = "", loopback_id: str = "",
              discard_seconds: float = 0.0, app_pid: int | None = None, app_name: str = "") -> Session:
        if self._state != "idle":
            raise RuntimeError("Already recording")
        self._stop = threading.Event()
        openers = []
        # The first source is the clock for mixing, so the microphone goes first when present.
        if source in ("mic", "both", "app_mic"):
            openers.append(("Microphone", lambda: _get_mic(mic_id)))
        if source in ("loopback", "both"):
            openers.append(("Computer sound", lambda: _get_loopback(loopback_id)))
        if source in ("app", "app_mic"):
            if not app_pid:
                raise ValueError("No app was chosen to record.")
            openers.append((app_name or "App sound", lambda: _get_app(app_pid)))
        if not openers:
            raise ValueError(f"Unknown source {source}")
        self._sources = [_Source(label, op, self._stop, self._source_error) for label, op in openers]
        for s in self._sources:
            s.start()
        for s in self._sources:
            s.ready.wait(5)
        failures = [s.failed for s in self._sources if s.failed]
        if failures or not all(s.ready.is_set() for s in self._sources):
            self._stop.set()
            raise RuntimeError(failures[0] if failures else "The audio device didn't respond.")
        try:
            self.session = Session.create(self.sessions_root, SAMPLERATE, CHANNELS)
        except BaseException:
            self._stop.set()  # close the devices again
            raise
        self._frames = self._part_frames = 0
        self._part_number = 1
        self._discard = int(discard_seconds * SAMPLERATE)
        self._split_gap = None
        self._state = "recording"
        self._writer = threading.Thread(target=self._write_loop, name="writer", daemon=True)
        self._writer.start()
        return self.session

    def pause(self) -> None:
        with self._lock:
            if self._state == "recording":
                self._state = "paused"

    def resume(self, discard_seconds: float = 0.0) -> None:
        with self._lock:
            if self._state == "paused":
                self._discard = int(discard_seconds * SAMPLERATE)
                self._state = "recording"

    def split(self, gap_seconds: float = 0.0) -> bool:
        """End the current part; the next block starts a new one.

        gap_seconds of audio are skipped between parts (used to keep a split
        cue out of a loopback recording). Returns False, and does nothing, when
        the current part has no audio yet (an empty part would be dropped).
        """
        with self._lock:
            if self._state not in ("recording", "paused") or self._part_frames == 0:
                return False
            self._split_gap = int(gap_seconds * SAMPLERATE)
            self._part_number += 1
            self._part_frames = 0
            return True

    def stop(self) -> Session | None:
        if self._state == "idle":
            return None
        with self._lock:
            self._state = "stopping"
        self._stop.set()
        for s in self._sources:
            s.join(3)
        if self._writer:
            self._writer.join(5)
        session = self.session
        if session:
            session.mark_stopped()
        self.session = None
        self._sources = []
        self._state = "idle"
        return session

    # ---- internals ---------------------------------------------------------------
    def _source_error(self, message: str) -> None:
        self.on_error(message)

    def _write_loop(self) -> None:
        primary = self._sources[0]
        secondary = self._sources[1] if len(self._sources) > 1 else None
        mixer = Mixer(secondary is not None)
        session = self.session
        try:
            while True:
                block = primary.blocks.get()
                if block is None:
                    break
                if secondary is not None:
                    while True:
                        try:
                            extra = secondary.blocks.get_nowait()
                        except queue.Empty:
                            break
                        if extra is not None:
                            mixer.add_secondary(extra)
                mixed = mixer.mix(block)
                self._handle_block(session, mixed)
        except Exception as exc:
            self.on_error(f"Writing the recording failed: {exc}")
        finally:
            try:
                session.close_part()
            except Exception:
                pass

    def _handle_block(self, session: Session, block: np.ndarray) -> None:
        with self._lock:
            state = self._state
            if self._split_gap is not None:
                session.close_part()
                self._discard = max(self._discard, self._split_gap)
                self._split_gap = None
                split_now = True
            else:
                split_now = False
            if state != "recording":
                return
            if self._discard > 0:
                self._discard -= len(block)
                return
        if split_now or not session.has_open_part:
            session.open_part()
        session.write(to_pcm16(block))
        with self._lock:
            self._frames += len(block)
            self._part_frames += len(block)
