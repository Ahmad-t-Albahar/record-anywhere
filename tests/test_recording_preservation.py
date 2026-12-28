"""The original recording must outlive any failed, partial or unverified save.

These run the app's real save, recovery and discard code (MainFrame.offer_save, _start_save,
save_pending, check_recovery) on real session folders filled with made-up audio. Only the
windows themselves are answered by the test. They say nothing about NVDA or focus.
"""
import errno
import itertools
import json
import os
import threading
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from recorder import audio, convert
from recorder.session import Session

wx = pytest.importorskip("wx")

SR, CH = 48000, 2
FFMPEG = convert.find_ffmpeg()


# ---------------------------------------------------------------- made-up recordings
def tone(freq, seconds=0.25):
    t = np.arange(int(SR * seconds)) / SR
    return audio.to_pcm16(np.stack([np.sin(2 * np.pi * freq * t)] * CH, axis=1).astype(np.float32) * 0.5)


def make_session(frame, *freqs, stopped=True):
    """A session with one part per frequency, so every part has different audio."""
    s = Session.create(frame.sessions_root, SR, CH)
    for i, freq in enumerate(freqs):
        if i:
            s.open_part()
        s.write(tone(freq))
    if stopped:
        s.mark_stopped()
    else:
        s.close_part()
    return s


def snapshot(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.iterdir()} if folder.is_dir() else {}


def pcm(path: Path) -> bytes:
    data, sr = sf.read(path, dtype="int16")
    assert sr == SR
    return data.astype("<i2").tobytes()


# ---------------------------------------------------------------- the app, with its windows answered
class App:
    """The real MainFrame plus canned answers. `boxes` is every message box, in order."""

    def __init__(self, frame, monkeypatch, tmp_path):
        self.frame, self.out = frame, tmp_path / "rec"
        self.boxes: list[str] = []
        self.dialogs: list[dict] = []        # every Save dialog shown
        self.recovery_texts: list[str] = []  # every "Recover recording" question
        self.statuses: list[str] = []
        self.save_answer = (wx.ID_SAVE, "Talk", "wav", None)
        self.box_answer = wx.YES
        self.recovery_answer = wx.ID_YES
        me = self

        class FakeSaveDialog:
            def __init__(self, parent, **kw):
                me.dialogs.append(kw)

            def ShowModal(self):
                answer, self.name, self.fmt, self.path = me.save_answer
                return answer

            def Destroy(self):
                pass

        class FakeQuestion:
            def __init__(self, parent, message, caption, style):
                me.recovery_texts.append(message)

            def SetYesNoCancelLabels(self, *a):
                pass

            def ShowModal(self):
                return me.recovery_answer

            def Destroy(self):
                pass

        def box(message, caption="", *a, **k):
            me.boxes.append(message)
            return me.box_answer
        monkeypatch.setattr("recorder.app.SaveDialog", FakeSaveDialog)
        monkeypatch.setattr(wx, "MessageDialog", FakeQuestion)
        monkeypatch.setattr(wx, "MessageBox", box)
        monkeypatch.setattr(frame, "_bring_to_front", lambda: None)
        real_status = frame.set_status
        monkeypatch.setattr(frame, "set_status", lambda t: (me.statuses.append(t), real_status(t)))

    def restart(self):
        """What the next start of the app does with recordings left on disk."""
        self.frame.saving.clear()
        self.frame.check_recovery()

    @property
    def outputs(self) -> list[str]:
        return sorted(p.name for p in self.out.iterdir()) if self.out.is_dir() else []

    def claimed_success(self) -> bool:
        return any(s.startswith("Saved ") for s in self.statuses)


@pytest.fixture(scope="module")
def wx_app():
    yield wx.App.Get() or wx.App(False)


@pytest.fixture
def app(wx_app, appdata, tmp_path, monkeypatch):
    from recorder.app import MainFrame
    from recorder.settings import Settings
    f = MainFrame(Settings(destination=str(tmp_path / "rec")), register_hotkeys=False)

    class Now:
        def __init__(self, target):
            self.start = target
    real_thread = threading.Thread

    def thread(*a, name=None, **k):
        """Run the app's own workers straight away, so a test sees the whole flow.

        Other threads stay real: on Windows, subprocess reads ffmpeg's output with them.
        """
        return Now(k["target"]) if name in ("save", "list") else real_thread(*a, name=name, **k)
    real_call_after = wx.CallAfter

    def call_after(fn, *a, **k):
        if threading.current_thread() is threading.main_thread():
            fn(*a, **k)
        else:
            real_call_after(fn, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(threading, "Thread", thread)
        m.setattr(wx, "CallAfter", call_after)
        yield App(f, m, tmp_path)
    f.cues.close()
    f.Destroy()


@pytest.fixture
def block(monkeypatch):
    """block(path) makes Windows refuse to look at a file, as a lock or a lost permission would."""
    blocked = set()
    real_stat = os.stat

    def stat(path, *a, **k):
        if not isinstance(path, int) and str(path) in blocked:
            raise PermissionError(errno.EACCES, "Access is denied", str(path))
        return real_stat(path, *a, **k)
    monkeypatch.setattr(os, "stat", stat)

    class Block:
        def __call__(self, *paths):
            blocked.update(str(p) for p in paths)

        def release(self):
            blocked.clear()
    return Block()


class BrokenSoundFile:
    """Wraps the real SoundFile and breaks chosen files, on writing or (when="r") on reading."""

    def __init__(self, monkeypatch, breaks, how, when="w"):
        real = convert.sf.SoundFile

        def opener(file, mode="r", *a, **k):
            f = real(file, mode, *a, **k)
            if mode == when and breaks(str(file)):
                how(f)
            return f
        monkeypatch.setattr(convert.sf, "SoundFile", opener)


def second_only():
    """Matches only the second file opened: the output of part 2, whatever it's called for now."""
    count = itertools.count(1)
    return lambda path: next(count) == 2


def disk_full(f):
    def write(data):
        raise OSError(errno.ENOSPC, "No space left on device")
    f.write = write


def silently_loses_audio(f):
    f.write = lambda data: None


def read_error(f):
    def blocks(*a, **k):
        yield f.read(960, dtype="int16")
        raise OSError(errno.EIO, "The disk couldn't be read")
    f.blocks = blocks


def reads_short(f):
    f.blocks = lambda *a, **k: iter([f.read(960, dtype="int16")])


def cuts_off_early(f):
    real = f.write
    f.write = lambda data: real(data[:SR // 50])


# ---------------------------------------------------------------- a part that can't be read
def test_blocked_part_is_not_mistaken_for_a_finished_save(app, block):
    s = make_session(app.frame, 440, 660)
    before = snapshot(s.folder)
    block(s.folder / "part002.raw")
    app.frame.offer_save(s)
    block.release()
    assert snapshot(s.folder) == before, "the original recording was changed or deleted"
    assert not app.claimed_success()
    assert len(app.boxes) == 1 and "part 2" in app.boxes[0].lower() and "kept" in app.boxes[0]
    # Part 1 is saved under its own number, not as if it were the whole recording.
    assert app.outputs == ["Talk part 1.wav"]
    assert pcm(app.out / "Talk part 1.wav") == before["part001.raw"]
    # The file is back: the next start offers the whole recording and saves both parts.
    app.boxes.clear()
    app.restart()
    assert app.dialogs[-1]["parts"] == 2
    assert app.outputs == ["Talk part 1 (2).wav", "Talk part 1.wav", "Talk part 2.wav"]
    assert pcm(app.out / "Talk part 1 (2).wav") == before["part001.raw"]
    assert pcm(app.out / "Talk part 2.wav") == before["part002.raw"]
    assert app.claimed_success() and not app.boxes and not s.folder.exists()


def test_missing_part_keeps_everything_and_can_be_put_back(app, tmp_path):
    s = make_session(app.frame, 440, 660)
    before = snapshot(s.folder)
    away = tmp_path / "away.raw"
    os.replace(s.folder / "part001.raw", away)
    app.frame.offer_save(s)
    assert (s.folder / "part002.raw").exists() and not app.claimed_success()
    assert app.outputs == ["Talk part 2.wav"]
    os.replace(away, s.folder / "part001.raw")
    assert snapshot(s.folder) == before


@pytest.mark.parametrize("path_in", ["stop", "menu", "restart"])
def test_all_parts_blocked_is_not_an_empty_recording(app, block, path_in):
    s = make_session(app.frame, 440, 660, stopped=path_in != "restart")
    before = snapshot(s.folder)
    block(*s.folder.glob("part*.raw"))
    {"stop": lambda: app.frame.offer_save(s), "menu": app.frame.save_pending,
     "restart": app.restart}[path_in]()
    block.release()
    assert snapshot(s.folder) == before
    assert "Nothing was recorded, so there is nothing to save." not in app.statuses
    assert not app.dialogs and app.outputs == []  # no Save dialog for audio that can't be read
    assert len(app.boxes) == 1 and "kept" in app.boxes[0]
    app.boxes.clear()
    app.restart()
    assert app.outputs == ["Talk part 1.wav", "Talk part 2.wav"] and not s.folder.exists()


def test_blocked_session_folder_is_kept(app, monkeypatch):
    s = make_session(app.frame, 440)
    before = snapshot(s.folder)
    real = os.listdir, os.scandir, os.stat

    def refuse(fn):
        def f(path=".", *a, **k):
            if not isinstance(path, int) and str(path).startswith(str(s.folder)):
                raise PermissionError(errno.EACCES, "Access is denied", str(path))
            return fn(path, *a, **k)
        return f
    with monkeypatch.context() as m:
        for name, fn in zip(("listdir", "scandir", "stat"), real):
            m.setattr(os, name, refuse(fn))
        app.frame.offer_save(s)
    assert snapshot(s.folder) == before and not app.claimed_success()


def test_really_empty_recording_is_cleared_without_fuss(app):
    s = Session.create(app.frame.sessions_root, SR, CH)
    s.mark_stopped()
    app.frame.offer_save(s)
    assert app.statuses[-1] == "Nothing was recorded, so there is nothing to save."
    assert not s.folder.exists() and not app.boxes and not app.dialogs


def test_empty_part_beside_real_audio_does_not_block_the_save(app):
    s = make_session(app.frame, 440, 660)
    (s.folder / "part002.raw").write_bytes(b"")
    want = (s.folder / "part001.raw").read_bytes()
    app.frame.offer_save(s)
    assert app.outputs == ["Talk.wav"] and pcm(app.out / "Talk.wav") == want
    assert app.claimed_success() and not s.folder.exists()


# ---------------------------------------------------------------- the save itself fails
@pytest.mark.parametrize("how, when", [
    (disk_full, "w"), (silently_loses_audio, "w"), (read_error, "r"), (reads_short, "r")])
def test_failed_or_short_second_part_keeps_the_original(app, monkeypatch, how, when):
    s = make_session(app.frame, 440, 660)
    before = snapshot(s.folder)
    with monkeypatch.context() as m:
        part_2 = second_only() if when == "w" else lambda path: "part002" in path
        BrokenSoundFile(m, part_2, how, when)
        app.frame.offer_save(s)
    assert snapshot(s.folder) == before and not app.claimed_success()
    assert app.outputs == ["Talk part 1.wav"]  # no broken or half-written part 2
    assert len(app.boxes) == 1
    assert "Talk part 1.wav" in app.boxes[0] and "part 2" in app.boxes[0].lower()
    app.boxes.clear()
    app.frame.save_pending()
    assert app.claimed_success() and not app.boxes and not s.folder.exists()
    assert pcm(app.out / "Talk part 2.wav") == before["part002.raw"]


@pytest.mark.parametrize("fmt", [
    "wav", "flac", "ogg", "mp3",
    pytest.param("m4a", marks=pytest.mark.skipif(not FFMPEG, reason="no ffmpeg")),
    pytest.param("opus", marks=pytest.mark.skipif(not FFMPEG, reason="no ffmpeg")),
])
def test_every_format_is_reopened_before_the_original_goes(app, monkeypatch, fmt):
    """The encoder reports success but writes only the first 0.02 of 0.25 seconds."""
    s = make_session(app.frame, 440)
    before = snapshot(s.folder)
    app.save_answer = (wx.ID_SAVE, "Talk", fmt, None)
    real_run = convert.subprocess.run

    def run(cmd, *a, **k):
        return real_run([*cmd[:-1], "-t", "0.02", cmd[-1]] if "-i" in cmd and cmd[-1] != "-" else cmd, *a, **k)
    with monkeypatch.context() as m:
        BrokenSoundFile(m, lambda name: True, cuts_off_early)
        m.setattr(convert.subprocess, "run", run)
        app.frame.offer_save(s)
    assert snapshot(s.folder) == before and not app.claimed_success()
    assert app.outputs == [] and len(app.boxes) == 1
    app.boxes.clear()
    app.frame.save_pending()
    assert app.claimed_success() and not app.boxes and not s.folder.exists()


def test_recording_too_long_for_wav_is_kept_and_flac_is_suggested(app, monkeypatch):
    """Regression: past 4 GB (over 6 hours) the WAV reopened shorter than the recording, which was then deleted."""
    s = make_session(app.frame, 440)
    before = snapshot(s.folder)
    monkeypatch.setattr(convert, "WAV_MAX_BYTES", 40_000)  # so the test needn't write 4 GB
    app.frame.offer_save(s)
    assert snapshot(s.folder) == before and app.outputs == [] and "FLAC" in app.boxes[0]
    app.save_answer = (wx.ID_SAVE, "Talk", "flac", None)
    app.frame.save_pending()
    assert app.outputs == ["Talk.flac"] and not s.folder.exists()


def test_original_that_grows_during_the_save_is_kept(app, monkeypatch):
    """E.g. a part that couldn't be seen at first, or a writer that was slow to stop."""
    s = make_session(app.frame, 440)
    with monkeypatch.context() as m:
        BrokenSoundFile(m, lambda name: True, lambda f: (s.folder / "part002.raw").write_bytes(tone(660)))
        app.frame.offer_save(s)
    assert snapshot(s.folder).get("part002.raw") == tone(660)
    assert (s.folder / "part001.raw").read_bytes() == tone(440)
    assert not app.claimed_success() and len(app.boxes) == 1


# ---------------------------------------------------------------- unfinished files
def leftovers(folder):
    return [p.name for p in folder.iterdir() if p.name.startswith("ra-saving-")]


def make_wav(path, freq):
    """A finished recording that happens to have '.saving' in its name."""
    path.parent.mkdir(exist_ok=True)
    data = np.frombuffer(tone(freq), "<i2").reshape(-1, CH)
    with sf.SoundFile(path, "w", samplerate=SR, channels=CH, format="WAV", subtype="PCM_16") as f:
        f.write(data)
    return path.read_bytes()


@pytest.mark.parametrize("outcome", ["saved", "failed", "retried"])
@pytest.mark.parametrize("freqs, names", [
    ((440,), ["Interview.saving.wav"]),
    ((440, 660), ["Interview part 1.saving.wav", "Interview part 2.saving.wav"])])
def test_recording_with_saving_in_its_name_is_never_touched(app, monkeypatch, outcome, freqs, names):
    """Regression: saving Interview.wav used Interview.saving.wav as its temporary file, so an
    existing recording with that name was overwritten, and deleted if the save failed."""
    mine = {n: make_wav(app.out / n, 880) for n in names}
    s = make_session(app.frame, *freqs)
    before = snapshot(s.folder)
    app.save_answer = (wx.ID_SAVE, "Interview", "wav", None)
    if outcome != "saved":
        with monkeypatch.context() as m:
            BrokenSoundFile(m, lambda path: True, disk_full)
            app.frame.offer_save(s)
        assert app.outputs == sorted(names) and snapshot(s.folder) == before
    if outcome != "failed":
        app.boxes.clear()
        app.frame.offer_save(s)
        assert app.claimed_success() and not app.boxes and len(app.outputs) == 2 * len(freqs)
    assert {n: (app.out / n).read_bytes() for n in names} == mine
    assert not leftovers(app.out)


def test_recording_with_saving_in_its_name_is_listed(app):
    from recorder import library
    make_wav(app.out / "Interview.saving.wav", 880)
    (app.out / "ra-saving-0123456789abcdef.wav").write_bytes(b"a save in progress")
    assert [r.path.name for r in library.list_recordings(app.out)] == ["Interview.saving.wav"]


def test_temporary_file_never_replaces_a_file_that_is_there(app, monkeypatch):
    from recorder import naming
    taken = app.out / "ra-saving-0000000000000000.wav"
    app.out.mkdir()
    taken.write_bytes(b"not mine")
    tokens = iter(["0" * 16, "1" * 16])
    monkeypatch.setattr(naming.secrets, "token_hex", lambda n: next(tokens))
    s = make_session(app.frame, 440)
    app.frame.offer_save(s)
    assert taken.read_bytes() == b"not mine" and app.outputs == ["Talk.wav", taken.name]


class Killed(BaseException):
    """The app dies here: no 'except Exception' clean-up runs."""


@pytest.mark.parametrize("then", ["save", "discard"])
def test_unfinished_file_of_a_killed_save_is_removed_after_restart(app, monkeypatch, then):
    mine = make_wav(app.out / "Talk part 2.saving.wav", 880)
    s = make_session(app.frame, 440, 660)
    audio_before = {n: b for n, b in snapshot(s.folder).items() if n.endswith(".raw")}

    def die(f):
        f.close()
        raise Killed
    with monkeypatch.context() as m:
        BrokenSoundFile(m, second_only(), die)
        with pytest.raises(Killed):
            app.frame.offer_save(s)
    assert len(leftovers(app.out)) == 1
    assert {n: b for n, b in snapshot(s.folder).items() if n.endswith(".raw")} == audio_before
    if then == "discard":
        app.recovery_answer = wx.ID_NO
    app.restart()
    assert not leftovers(app.out) and not s.folder.exists()
    assert (app.out / "Talk part 2.saving.wav").read_bytes() == mine
    if then == "save":
        assert pcm(app.out / "Talk part 2.wav") == audio_before["part002.raw"]


def test_details_file_cannot_point_the_cleanup_at_another_file(app):
    mine = make_wav(app.out / "Mine.wav", 880)
    s = make_session(app.frame, 440)
    s.note_temp(app.out / "Mine.wav")
    app.restart()
    assert (app.out / "Mine.wav").read_bytes() == mine and app.claimed_success()


@pytest.mark.skipif(os.name != "nt", reason="needs a real Windows file lock")
def test_really_locked_part_on_windows(app):
    import ctypes
    s = make_session(app.frame, 440, 660)
    before = snapshot(s.folder)
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype, k.CloseHandle.argtypes = ctypes.c_void_p, [ctypes.c_void_p]
    handle = k.CreateFileW(str(s.folder / "part002.raw"), 0x80000000, 0, None, 3, 0x80, None)  # no sharing
    assert handle != ctypes.c_void_p(-1).value
    try:
        app.frame.offer_save(s)
        assert not app.claimed_success() and len(app.boxes) == 1 and str(s.folder) not in app.boxes[0]
        assert s.delete() == "kept"  # Windows refuses to rename the folder, so nothing is half deleted
    finally:
        k.CloseHandle(handle)
    assert snapshot(s.folder) == before
    app.boxes.clear()
    app.restart()
    assert app.claimed_success() and not app.boxes and not s.folder.exists()


# ---------------------------------------------------------------- success
def test_full_save_matches_the_original_and_is_announced_once(app):
    s = make_session(app.frame, 440, 660)
    before = snapshot(s.folder)
    app.frame.offer_save(s)
    assert app.outputs == ["Talk part 1.wav", "Talk part 2.wav"]
    for i in (1, 2):
        path = app.out / f"Talk part {i}.wav"
        info = sf.info(str(path))
        assert (info.samplerate, info.channels) == (SR, CH)
        assert info.frames == len(before[f"part00{i}.raw"]) // 4
        assert pcm(path) == before[f"part00{i}.raw"]
    assert not s.folder.exists() and not app.boxes
    assert [t for t in app.statuses if t.startswith("Saved ")] == \
        [f"Saved Talk part 1.wav, Talk part 2.wav in {app.out}."]
    app.restart()
    assert not app.recovery_texts  # nothing left to recover


@pytest.mark.parametrize("parts", [1, 2])
def test_save_as_replaces_only_the_file_the_user_confirmed(app, tmp_path, parts):
    target = tmp_path / "chosen" / "Mine.wav"
    target.parent.mkdir()
    target.write_bytes(b"old, the user agreed to replace it")
    other = target.with_name("Mine part 1.wav")
    other.write_bytes(b"unrelated")
    s = make_session(app.frame, *[440, 660][:parts])
    before = snapshot(s.folder)
    app.save_answer = (app_id("ID_SAVE_AS"), "Mine", "wav", target)
    app.frame.offer_save(s)
    assert other.read_bytes() == b"unrelated"
    if parts == 1:
        assert pcm(target) == before["part001.raw"]
    else:
        assert target.read_bytes() == b"old, the user agreed to replace it"
        assert pcm(target.with_name("Mine part 1 (2).wav")) == before["part001.raw"]
        assert pcm(target.with_name("Mine part 2.wav")) == before["part002.raw"]
    assert app.claimed_success() and not s.folder.exists()


def test_failed_save_as_leaves_the_file_it_would_replace(app, tmp_path, monkeypatch):
    target = tmp_path / "chosen" / "Mine.wav"
    target.parent.mkdir()
    target.write_bytes(b"old")
    s = make_session(app.frame, 440)
    before = snapshot(s.folder)
    app.save_answer = (app_id("ID_SAVE_AS"), "Mine", "wav", target)
    BrokenSoundFile(monkeypatch, lambda name: True, disk_full)
    app.frame.offer_save(s)
    assert target.read_bytes() == b"old" and snapshot(s.folder) == before
    assert [p.name for p in target.parent.iterdir()] == ["Mine.wav"]


def test_file_that_appears_during_the_save_is_not_overwritten(app, monkeypatch):
    s = make_session(app.frame, 440)
    want = (s.folder / "part001.raw").read_bytes()
    BrokenSoundFile(monkeypatch, lambda name: True, lambda f: (app.out / "Talk.wav").write_bytes(b"unrelated"))
    app.frame.offer_save(s)
    assert (app.out / "Talk.wav").read_bytes() == b"unrelated"
    assert pcm(app.out / "Talk (2).wav") == want


def test_saving_into_the_recordings_own_folder_is_refused(app):
    """Otherwise the clean-up after the save would delete the saved file too."""
    s = make_session(app.frame, 440)
    before = snapshot(s.folder)
    app.save_answer = (app_id("ID_SAVE_AS"), "Mine", "wav", s.folder / "Mine.wav")
    app.frame.offer_save(s)
    assert snapshot(s.folder) == before and len(app.boxes) == 1


def app_id(name):
    from recorder import dialogs
    return getattr(dialogs, name)


# ---------------------------------------------------------------- saving twice
def test_two_recordings_saved_at_once_under_one_name_both_survive(app, tmp_path):
    """Two real threads, same name: the second must not replace the first."""
    a, b = make_session(app.frame, 440), make_session(app.frame, 660)
    want = {snapshot(s.folder)["part001.raw"] for s in (a, b)}
    gate = threading.Barrier(2, timeout=5)
    errors = []

    def slow(i, n):
        try:
            gate.wait(0.5)  # let both threads choose their file names before either writes
        except threading.BrokenBarrierError:
            pass

    import _thread
    done = [_thread.allocate_lock(), _thread.allocate_lock()]

    def run(s, lock):
        try:
            convert.save_session(s, app.out, "Interview", "wav", progress=slow)
        except Exception as exc:
            errors.append(exc)
        finally:
            lock.release()
    for s, lock in zip((a, b), done):
        lock.acquire()
        _thread.start_new_thread(run, (s, lock))
    for lock in done:
        assert lock.acquire(timeout=10)
    assert not errors
    assert {pcm(app.out / n) for n in app.outputs} == want


def test_second_save_of_the_same_recording_is_ignored(app, monkeypatch):
    s = make_session(app.frame, 440)
    calls = []
    real = convert.save_session

    def saving(*a, **k):
        calls.append(1)
        if len(calls) == 1:  # while the first save is running
            app.frame.offer_save(s)
            app.frame._start_save(s, app.out, "Talk", "wav", None)
        return real(*a, **k)
    monkeypatch.setattr(convert, "save_session", saving)
    app.frame.offer_save(s)
    assert calls == [1] and app.outputs == ["Talk.wav"] and not app.boxes


# ---------------------------------------------------------------- later, restart, discard
def test_decide_later_and_restart_change_nothing(app):
    s = make_session(app.frame, 440, 660, stopped=False)  # as after a crash
    before = snapshot(s.folder)
    app.save_answer = (wx.ID_CANCEL, "", "", None)
    app.frame.offer_save(s)
    assert snapshot(s.folder) == before
    app.recovery_answer = wx.ID_CANCEL
    app.restart()
    assert snapshot(s.folder) == before and "2 parts" in app.recovery_texts[-1]
    app.recovery_answer = wx.ID_YES
    app.save_answer = (wx.ID_SAVE, "Talk", "wav", None)
    app.restart()
    assert app.outputs == ["Talk part 1.wav", "Talk part 2.wav"] and not s.folder.exists()


def test_discard_after_a_crash_needs_its_confirmation(app, block):
    s = make_session(app.frame, 440, 660)
    before = snapshot(s.folder)
    block(s.folder / "part002.raw")
    app.recovery_answer, app.box_answer = wx.ID_NO, wx.NO
    app.restart()
    block.release()
    assert snapshot(s.folder) == before
    app.box_answer = wx.YES
    app.restart()
    assert not s.folder.exists() and app.statuses[-1] == "Recovered recording discarded."


def test_discard_from_the_save_dialog(app):
    s = make_session(app.frame, 440)
    app.save_answer = (app_id("ID_DISCARD"), "", "", None)
    app.frame.offer_save(s)
    assert not s.folder.exists() and app.statuses[-1] == "Recording discarded."


def test_interrupted_details_file_does_not_hide_or_lose_the_audio(app):
    s = make_session(app.frame, 440, 660)
    good = (s.folder / "session.json").read_bytes()
    # Power was lost after the second part began but before the list of parts reached the disk.
    meta = json.loads(good)
    meta["parts"] = ["part001.raw"]
    (s.folder / "session.json").write_text(json.dumps(meta))
    want = [(s.folder / f"part00{i}.raw").read_bytes() for i in (1, 2)]
    app.restart()
    assert [pcm(app.out / f"Talk part {i}.wav") for i in (1, 2)] == want
    assert not s.folder.exists()


def test_full_disk_at_stop_still_offers_the_audio(app, monkeypatch):
    """The details file can't be updated when the recording stops; the audio must still be saveable."""
    s = make_session(app.frame, 440, stopped=False)
    raw = (s.folder / "part001.raw").read_bytes()
    app.frame.recorder.session, app.frame.recorder._state = s, "recording"

    def full(*a, **k):
        raise OSError(errno.ENOSPC, "No space left on device")
    with monkeypatch.context() as m:
        m.setattr(Session, "_save_meta", full)
        app.frame.do_action("stop")
    assert app.frame.recorder.state == "idle"
    assert app.outputs == ["Talk.wav"] and pcm(app.out / "Talk.wav") == raw


def test_unreadable_details_file_is_reported_not_called_empty(app):
    s = make_session(app.frame, 440)
    (s.folder / "session.json").write_bytes(b"\0" * 40)
    before = snapshot(s.folder)
    app.restart()
    app.frame.save_pending()
    assert snapshot(s.folder) == before
    assert "There are no unsaved recordings." not in app.boxes
    assert len(app.boxes) == 1 and s.folder.name in app.boxes[0]


# ---------------------------------------------------------------- the clean-up fails
def test_failed_cleanup_is_said_and_the_original_stays_whole(app, monkeypatch):
    s = make_session(app.frame, 440, 660)
    before = snapshot(s.folder)

    def refuse(*a, **k):
        raise PermissionError(errno.EACCES, "Access is denied")
    with monkeypatch.context() as m:
        for name in ("rename", "unlink", "remove", "rmdir"):  # another program holds the folder
            real = getattr(os, name)
            m.setattr(os, name, lambda p, *a, _r=real, **k:
                      refuse() if str(p).startswith(str(app.frame.sessions_root)) or k.get("dir_fd") else _r(p, *a, **k))
        app.frame.offer_save(s)
    assert app.outputs == ["Talk part 1.wav", "Talk part 2.wav"]
    assert snapshot(s.folder) == before  # all or nothing: never half a recording
    assert len(app.boxes) == 1 and "saved" in app.boxes[0].lower() and "still listed" in app.boxes[0]
    app.recovery_answer = wx.ID_CANCEL
    app.restart()
    assert "2 parts" in app.recovery_texts[-1]


def test_half_finished_cleanup_is_completed_at_the_next_start(app, monkeypatch):
    s = make_session(app.frame, 440, 660)
    real = os.unlink

    def one_locked(p, *a, **k):
        if str(p).endswith("part002.raw"):
            raise PermissionError(errno.EACCES, "Access is denied")
        return real(p, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(os, "unlink", one_locked)
        app.frame.offer_save(s)
    assert app.claimed_success()
    app.restart()
    assert not app.recovery_texts  # what is left of a saved recording is never offered as a recording
    assert list(app.frame.sessions_root.iterdir()) == []
