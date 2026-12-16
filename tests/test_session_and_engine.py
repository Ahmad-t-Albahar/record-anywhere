"""Crash-safe sessions, splitting, pausing and the capture engine (with a fake device)."""
import time

import numpy as np
import pytest

from recorder import audio
from recorder.audio import CHANNELS, SAMPLERATE, Mixer, Recorder
from recorder.session import Session

BLOCK = np.full((960, CHANNELS), 0.25, np.float32)


def frames(path, channels=CHANNELS):
    return path.stat().st_size // (2 * channels)


def make_recorder(tmp_path):
    rec = Recorder(tmp_path / "sessions", on_error=lambda m: None)
    rec.session = Session.create(tmp_path / "sessions", SAMPLERATE, CHANNELS)
    rec._state = "recording"
    rec._part_number = 1
    return rec


def test_session_survives_crash_and_is_found_again(tmp_path):
    root = tmp_path / "sessions"
    s = Session.create(root, SAMPLERATE, CHANNELS)
    s.write(audio.to_pcm16(BLOCK))
    # Simulate a crash: the part is never closed and the session never marked stopped.
    found = Session.find_all(root)
    assert len(found) == 1 and found[0].state == "recording"
    assert found[0].duration() == pytest.approx(960 / SAMPLERATE)
    s.close_part()
    found[0].delete()
    assert Session.find_all(root) == []


def test_split_creates_numbered_parts(tmp_path):
    rec = make_recorder(tmp_path)
    for _ in range(3):
        rec._handle_block(rec.session, BLOCK)
    rec.split()
    for _ in range(2):
        rec._handle_block(rec.session, BLOCK)
    rec.session.mark_stopped()
    parts = rec.session.part_paths()
    assert [p.name for p in parts] == ["part001.raw", "part002.raw"]
    assert [frames(p) for p in parts] == [2880, 1920]
    assert rec.part_number == 2
    assert rec.elapsed() == pytest.approx(4800 / SAMPLERATE)
    assert rec.session.state == "stopped"


def test_split_gap_skips_audio_between_parts(tmp_path):
    rec = make_recorder(tmp_path)
    rec._handle_block(rec.session, BLOCK)
    rec.split(gap_seconds=1920 / SAMPLERATE)  # two blocks of gap
    for _ in range(4):
        rec._handle_block(rec.session, BLOCK)
    rec.session.close_part()
    assert [frames(p) for p in rec.session.part_paths()] == [960, 1920]


def test_pause_writes_nothing_and_resume_discards_lead_in(tmp_path):
    rec = make_recorder(tmp_path)
    rec._handle_block(rec.session, BLOCK)
    rec.pause()
    for _ in range(5):
        rec._handle_block(rec.session, BLOCK)
    rec.resume(discard_seconds=960 / SAMPLERATE)
    for _ in range(3):
        rec._handle_block(rec.session, BLOCK)
    rec.session.close_part()
    assert [frames(p) for p in rec.session.part_paths()] == [960 * 3]


def test_split_while_paused_starts_new_part_on_resume(tmp_path):
    rec = make_recorder(tmp_path)
    rec._handle_block(rec.session, BLOCK)
    rec.pause()
    rec.split()
    rec._handle_block(rec.session, BLOCK)
    rec.resume()
    rec._handle_block(rec.session, BLOCK)
    rec.session.close_part()
    assert [frames(p) for p in rec.session.part_paths()] == [960, 960]


def test_split_before_any_audio_is_refused(tmp_path):
    """Regression: a split during the start cue's lead-in made an empty part that
    was silently dropped while the status bar claimed 'Part 2 started'."""
    rec = make_recorder(tmp_path)
    rec._discard = 1920
    assert rec.split() is False
    assert rec.part_number == 1
    for _ in range(4):
        rec._handle_block(rec.session, BLOCK)
    assert rec.split() is True and rec.part_number == 2
    assert rec.split() is False  # the new part is still empty


def test_mixer_pads_and_trims_secondary():
    m = Mixer(with_secondary=True)
    m.add_secondary(np.full((480, CHANNELS), 0.5, np.float32))
    out = m.mix(np.full((960, CHANNELS), 0.25, np.float32))
    assert out[0, 0] == pytest.approx(0.75) and out[-1, 0] == pytest.approx(0.25)
    m.add_secondary(np.zeros((SAMPLERATE, CHANNELS), np.float32))
    assert len(m._backlog) == audio.MAX_SECONDARY_BACKLOG
    m.add_secondary(np.full((10, CHANNELS), 0.9, np.float32))
    loud = m.mix(np.full((audio.MAX_SECONDARY_BACKLOG, CHANNELS), 0.9, np.float32))
    assert loud.max() <= 1.0


class FakeDevice:
    def __init__(self, fail=False):
        self.fail = fail

    def recorder(self, samplerate, channels, blocksize):
        if self.fail:
            raise RuntimeError("device unplugged")
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def record(self, numframes):
        time.sleep(numframes / SAMPLERATE / 4)  # faster than real time
        return np.full((numframes, CHANNELS), 0.1, np.float32)


def wait_for(cond, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_engine_end_to_end_with_both_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "_get_mic", lambda i: FakeDevice())
    monkeypatch.setattr(audio, "_get_loopback", lambda i: FakeDevice())
    rec = Recorder(tmp_path / "sessions", on_error=lambda m: None)
    session = rec.start("both")
    assert wait_for(lambda: rec.elapsed() > 0.2)
    rec.split()
    assert wait_for(lambda: rec.part_elapsed() > 0.1)
    stopped = rec.stop()
    assert stopped is session and rec.state == "idle"
    assert stopped.state == "stopped"
    parts = stopped.part_paths()
    assert len(parts) == 2
    data = np.fromfile(parts[0], "<i2")
    # 0.1 (mic) + 0.1 (loopback) once the loopback backlog has caught up
    assert abs(int(np.median(data)) - int(0.2 * 32767)) <= 1


def test_engine_reports_device_failure_at_start(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "_get_mic", lambda i: FakeDevice(fail=True))
    rec = Recorder(tmp_path / "sessions", on_error=lambda m: None)
    with pytest.raises(RuntimeError, match="device unplugged"):
        rec.start("mic")
    assert rec.state == "idle"
    assert Session.find_all(tmp_path / "sessions") == []


def test_engine_reports_failure_during_recording(tmp_path, monkeypatch):
    class Dies(FakeDevice):
        calls = 0

        def record(self, numframes):
            Dies.calls += 1
            if Dies.calls > 5:
                raise RuntimeError("unplugged mid-way")
            return super().record(numframes)

    errors = []
    monkeypatch.setattr(audio, "_get_mic", lambda i: Dies())
    rec = Recorder(tmp_path / "sessions", on_error=errors.append)
    rec.start("mic")
    assert wait_for(lambda: errors)
    assert "unplugged mid-way" in errors[0]
    session = rec.stop()
    assert session.duration() > 0  # audio before the failure is kept


def test_engine_closes_devices_if_the_session_cannot_be_created(tmp_path, monkeypatch):
    """Regression: a full or read-only disk left the microphone open until the app quit."""
    monkeypatch.setattr(audio, "_get_mic", lambda i: FakeDevice())

    def no_disk(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(Session, "create", no_disk)
    rec = Recorder(tmp_path / "sessions", on_error=lambda m: None)
    with pytest.raises(OSError):
        rec.start("mic")
    assert rec.state == "idle"
    assert wait_for(lambda: not any(s.is_alive() for s in rec._sources))
