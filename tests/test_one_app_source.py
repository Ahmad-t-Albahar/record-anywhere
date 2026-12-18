"""Recording one app's sound: process helpers, engine wiring, the app picker and Start flow."""
import ctypes
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from recorder import audio, settings as settings_mod, winaudio
from recorder.audio import CHANNELS, SAMPLERATE, Recorder
from recorder.winaudio import AudioApp, root_process

wx = pytest.importorskip("wx")
from test_msaa_names import ROLE_LIST, ROLE_PUSHBUTTON, ROLE_TEXT, mnemonics, msaa  # noqa: E402


# ---------------------------------------------------------------- pure helpers
def test_root_process_walks_up_same_program_only():
    table = {1: (0, "explorer.exe"), 10: (1, "chrome.exe"), 11: (10, "chrome.exe"), 12: (11, "chrome.exe"),
             20: (1, "python.exe")}
    assert root_process(12, table) == 10      # audio helper -> main browser process
    assert root_process(10, table) == 10
    assert root_process(20, table) == 20      # parent is a different program
    assert root_process(99, table) == 99      # unknown pid is returned unchanged
    assert root_process(12, table, stop={10}) == 11  # never folds into the recorder itself


def test_root_process_survives_parent_loops():
    assert root_process(5, {5: (6, "a.exe"), 6: (5, "a.exe")}) in (5, 6)


def test_friendly_names():
    assert winaudio.friendly_name("", "nvda.exe") == "NVDA"
    assert winaudio.friendly_name("", "C:/x/Some Player.exe") == "Some Player"
    assert winaudio.friendly_name(sys.executable)  # real file: version info or file name


def test_one_app_sources_and_settings_round_trip(tmp_path):
    assert settings_mod.available_sources()[-2:] == ["app", "app_mic"]  # supported on this Windows
    path = tmp_path / "s.json"
    settings_mod.save(settings_mod.Settings(source="app", app_exe="firefox.exe", app_name="Firefox"), path)
    loaded = settings_mod.load(path)
    assert (loaded.source, loaded.app_exe, loaded.app_name) == ("app", "firefox.exe", "Firefox")


def test_find_running_app_prefers_sound_and_never_returns_itself(monkeypatch):
    monkeypatch.setattr(winaudio, "list_audio_apps", lambda: [AudioApp(77, "python.exe", "Python", True)])
    assert winaudio.find_running_app("PYTHON.EXE") == 77
    monkeypatch.setattr(winaudio, "list_audio_apps", lambda: [])
    me = os.getpid()
    monkeypatch.setattr(winaudio, "process_table", lambda: {me: (1, "python.exe"), 5: (1, "python.exe")})
    assert winaudio.find_running_app("python.exe") == 5
    monkeypatch.setattr(winaudio, "process_table", lambda: {me: (1, "python.exe")})
    assert winaudio.find_running_app("python.exe") is None
    assert winaudio.find_running_app("") is None


# ---------------------------------------------------------------- engine wiring (fake devices)
class FakeDevice:
    def __init__(self, level):
        self.level = level

    def recorder(self, samplerate, channels, blocksize):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def record(self, numframes):
        time.sleep(numframes / SAMPLERATE / 4)
        return np.full((numframes, CHANNELS), self.level, np.float32)


def wait_for(cond, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_engine_records_one_app(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(audio, "_get_app", lambda pid: seen.setdefault("pid", pid) and FakeDevice(0.3))
    rec = Recorder(tmp_path / "s", on_error=lambda m: None)
    rec.start("app", app_pid=4242, app_name="Firefox")
    assert rec._sources[0].label == "Firefox"
    assert wait_for(lambda: rec.elapsed() > 0.1)
    session = rec.stop()
    data = np.fromfile(session.part_paths()[0], "<i2")
    assert seen["pid"] == 4242 and abs(int(np.median(data)) - int(0.3 * 32767)) <= 1


def test_engine_mixes_app_with_microphone_as_clock(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "_get_mic", lambda i: FakeDevice(0.1))
    monkeypatch.setattr(audio, "_get_app", lambda pid: FakeDevice(0.2))
    rec = Recorder(tmp_path / "s", on_error=lambda m: None)
    rec.start("app_mic", app_pid=1, app_name="Spotify")
    assert [s.label for s in rec._sources] == ["Microphone", "Spotify"]
    assert wait_for(lambda: rec.elapsed() > 0.2)
    data = np.fromfile(rec.stop().part_paths()[0], "<i2")
    assert abs(int(np.median(data)) - int(0.3 * 32767)) <= 1


def test_engine_refuses_app_source_without_app(tmp_path):
    rec = Recorder(tmp_path / "s", on_error=lambda m: None)
    with pytest.raises(ValueError, match="No app"):
        rec.start("app")
    assert rec.state == "idle"


# ---------------------------------------------------------------- GUI: picker, settings, start flow
FAKE_APPS = [AudioApp(100, "firefox.exe", "Firefox", True), AudioApp(200, "spotify.exe", "Spotify", False)]


@pytest.fixture(scope="module")
def app():
    a = wx.App.Get() or wx.App(False)
    yield a


def test_app_picker_names_order_and_preselection(app):
    from recorder.dialogs import AppPickerDialog
    dlg = AppPickerDialog(None, current_exe="SPOTIFY.EXE", list_apps=lambda: FAKE_APPS)
    try:
        assert msaa(dlg.help)[0] == "Help:"
        assert msaa(dlg.listbox) == ("Apps using sound:", ROLE_LIST)
        assert [dlg.listbox.GetString(i) for i in range(dlg.listbox.GetCount())] == \
            ["Firefox, playing now", "Spotify"]
        assert dlg.listbox.GetSelection() == 1          # remembered app is preselected
        buttons = [msaa(b)[0] for b in dlg.GetChildren() if isinstance(b, wx.Button)]
        assert buttons == ["Refresh list", "OK", "Cancel"]
        letters = mnemonics(dlg)
        assert len(letters) == len(set(letters)), letters
    finally:
        dlg.Destroy()


def test_app_picker_empty_list_refuses_ok_and_explains(app, monkeypatch):
    from recorder.dialogs import AppPickerDialog
    shown = []
    monkeypatch.setattr(wx, "MessageBox", lambda msg, *a, **k: shown.append(msg) or wx.OK)
    dlg = AppPickerDialog(None, list_apps=lambda: [])
    try:
        dlg.on_ok(None)
        assert dlg.chosen is None and "Choose an app" in shown[0]
        dlg.on_refresh(None)
        assert "No apps are using sound" in dlg.help.GetValue()
    finally:
        dlg.Destroy()


def test_app_picker_reports_listing_errors_instead_of_crashing(app):
    from recorder.dialogs import AppPickerDialog

    def broken():
        raise OSError("access denied")
    dlg = AppPickerDialog(None, list_apps=broken)
    try:
        assert "Couldn't list apps" in dlg.help.GetValue() and dlg.listbox.GetCount() == 0
    finally:
        dlg.Destroy()


@pytest.fixture
def frame(app, appdata, tmp_path):
    from recorder.app import MainFrame
    f = MainFrame(settings_mod.Settings(destination=str(tmp_path / "rec"), source="app",
                                        app_exe="firefox.exe", app_name="Firefox"), register_hotkeys=False)
    yield f
    f.app_watch.Stop()
    f.cues.close()
    f.Destroy()


def test_start_uses_running_remembered_app_without_asking(frame, monkeypatch):
    calls = {}
    monkeypatch.setattr(winaudio, "find_running_app", lambda exe: 4321 if exe == "firefox.exe" else None)
    monkeypatch.setattr(frame, "choose_app", lambda **k: pytest.fail("should not ask"))
    monkeypatch.setattr(frame.recorder, "start", lambda *a, **k: calls.update(k))
    frame._do_start()
    assert calls["app_pid"] == 4321 and calls["app_name"] == "Firefox"
    assert calls["discard_seconds"] == 0.0      # cues can't reach a one-app recording
    assert frame.GetStatusBar().GetStatusText() == "Recording part 1 from Firefox."
    assert frame.app_watch.IsRunning()


def test_start_asks_when_app_not_running_and_cancel_starts_nothing(frame, monkeypatch):
    asked = {}
    monkeypatch.setattr(winaudio, "find_running_app", lambda exe: None)
    monkeypatch.setattr(frame, "choose_app", lambda **k: asked.update(k) or None)
    monkeypatch.setattr(frame.recorder, "start", lambda *a, **k: pytest.fail("must not start"))
    frame._do_start()
    assert asked["title"] == "Firefox isn't running. Choose app to record"
    assert frame.GetStatusBar().GetStatusText() == "Recording not started: no app was chosen."


def test_app_closing_during_recording_is_reported_once(frame, monkeypatch):
    frame.recorder._state = "recording"
    frame._app_pid, frame._app_warned = 999999, False
    monkeypatch.setattr(winaudio, "is_running", lambda pid: False)
    frame._check_app_alive()
    assert frame.GetStatusBar().GetStatusText().startswith("Firefox has closed. Recording continues")
    frame.set_status("something else")
    frame._check_app_alive()
    assert frame.GetStatusBar().GetStatusText() == "something else"
    frame.recorder._state = "idle"


def _settings_dialog(frame, source):
    from recorder.audio import Device
    from recorder.dialogs import SettingsDialog
    frame.settings.source = source
    frame.settings.app_exe = frame.settings.app_name = ""
    return SettingsDialog(frame, frame.settings, formats=["wav"], microphones=[Device("m", "M")],
                          speakers=[Device("s", "S")], try_hotkeys=lambda m: {}, list_apps=lambda: FAKE_APPS)


def _choose_first_app(monkeypatch):
    from recorder import dialogs

    class Picker:
        def __init__(self, parent, **kw):
            self.chosen = FAKE_APPS[0]

        def ShowModal(self):
            return wx.ID_OK

        def Destroy(self):
            pass
    monkeypatch.setattr(dialogs, "AppPickerDialog", Picker)


def _select_source(dlg, source):
    dlg.source.SetSelection(dlg.sources.index(source))
    event = wx.CommandEvent(wx.wxEVT_RADIOBOX, dlg.source.GetId())
    event.SetInt(dlg.source.GetSelection())
    dlg.source.GetEventHandler().ProcessEvent(event)


def test_choose_app_button_shows_only_for_one_app_sources(frame, monkeypatch):
    """Regression (NVDA session 2026-11-07): an app could be chosen while Source was
    "Computer sound". Now the button exists only for the one-app sources, so no
    automatic switching or extra message is needed."""
    shown = []
    monkeypatch.setattr(wx, "MessageBox", lambda msg, *a, **k: shown.append(msg) or wx.OK)
    _choose_first_app(monkeypatch)
    dlg = _settings_dialog(frame, "loopback")
    try:
        assert not dlg.choose_app.IsShown()
        _select_source(dlg, "app")
        assert dlg.choose_app.IsShown()
        assert msaa(dlg.choose_app)[0] == "Choose app to record (currently none chosen)..."
        # Tab order: the button comes straight after the Source group.
        stops = [c for c in dlg.GetChildren() if c.IsShown() and c.AcceptsFocus()]
        assert stops[stops.index(dlg.source) + 1] is dlg.choose_app
        dlg.on_choose_app(None)
        assert msaa(dlg.choose_app)[0] == "Choose app to record (currently Firefox)..."
        assert shown == []                      # no "source changed" message any more
        _select_source(dlg, "app_mic")
        assert dlg.choose_app.IsShown()
        _select_source(dlg, "mic")
        assert not dlg.choose_app.IsShown()
        _select_source(dlg, "app")
        monkeypatch.setattr(dlg, "EndModal", lambda code: None)
        dlg.on_ok(None)
        assert (dlg.result.source, dlg.result.app_exe, dlg.result.app_name) == ("app", "firefox.exe", "Firefox")
    finally:
        # SetSelection also queues a native radio-button click; handle it while the
        # dialog still exists, not after Destroy() (it raised "object has been deleted").
        wx.GetApp().Yield(True)
        dlg.Destroy()


def test_choose_app_button_shown_when_dialog_opens_on_app_source(frame):
    dlg = _settings_dialog(frame, "app_mic")
    try:
        assert dlg.choose_app.IsShown()
    finally:
        dlg.Destroy()


def test_menu_choose_app_only_available_for_one_app_sources(frame, monkeypatch):
    _choose_first_app(monkeypatch)
    frame.settings.source = "mic"
    frame.update_controls()
    assert not frame.mi_choose_app.IsEnabled()
    frame.settings.source = "app"
    frame.update_controls()
    assert frame.mi_choose_app.IsEnabled()
    frame.choose_app()
    saved = settings_mod.load()
    assert (saved.source, saved.app_exe) == ("app", "firefox.exe")
    assert frame.GetStatusBar().GetStatusText() == "Firefox chosen."


def test_choose_app_menu_item_exists(frame):
    assert frame.mi_choose_app.GetItemLabelText() == "Choose app to record..."


# ---------------------------------------------------------------- real Windows capture (opt-in, plays sound)
TONE = ("import sys, numpy as np, soundcard as sc; f=float(sys.argv[1]); sr=48000; "
        "t=np.arange(int(sr*8))/sr; "
        "sc.default_speaker().play((0.02*np.sin(2*np.pi*f*t)).astype(np.float32), samplerate=sr, channels=1)")


@pytest.mark.skipif(not os.environ.get("RECORDER_AUDIO_TESTS"),
                    reason="plays two quiet tones; set RECORDER_AUDIO_TESTS=1 to run")
def test_real_capture_records_only_the_chosen_app():
    env = {k: v for k, v in os.environ.items()}
    a = subprocess.Popen([sys.executable, "-c", TONE, "440"], env=env)
    b = subprocess.Popen([sys.executable, "-c", TONE, "880"], env=env)
    try:
        apps, listed = {}, []
        end = time.monotonic() + 5
        # One entry per program: the two tone processes are both python.exe, so they share one entry.
        # Wait until it is playing: a session is briefly listed as inactive before its sound starts,
        # and in a virtual environment (python.exe is a launcher that starts the real interpreter
        # as a child process) the first look often lands in that gap.
        while time.monotonic() < end and not (listed and all(app.playing for app in listed)):
            time.sleep(0.25)
            apps = {app.pid: app for app in winaudio.list_audio_apps()}
            listed = [app for pid, app in apps.items() if pid in (a.pid, b.pid)]
        assert len(listed) == 1 and listed[0].playing and listed[0].exe.lower() == "python.exe", apps
        assert os.getpid() not in apps          # the recorder never lists itself
        results = {}

        def capture(pid):
            with winaudio.ProcessLoopbackDevice(pid).recorder(SAMPLERATE, CHANNELS, 960) as r:
                results[pid] = np.concatenate([r.record(960) for _ in range(50)])

        for proc in (a, b):
            t = threading.Thread(target=capture, args=(proc.pid,))
            t.start()
            t.join()
        for proc, hz in ((a, 440), (b, 880)):
            data = results[proc.pid].mean(axis=1)
            spec = np.abs(np.fft.rfft(data))
            assert round(float(np.fft.rfftfreq(len(data), 1 / SAMPLERATE)[spec.argmax()])) == hz
            assert np.abs(data).max() < 0.03          # one quiet tone, not both mixed
    finally:
        for proc in (a, b):
            proc.kill()


def test_resume_skips_nothing_for_a_one_app_recording(frame, monkeypatch):
    """Regression: Start skipped nothing, but Resume threw away the cue's length of the app's sound."""
    resumed = {}
    frame.cues.enabled = True
    monkeypatch.setattr(frame.cues, "play", lambda cue: None)
    monkeypatch.setattr(frame.recorder, "resume", lambda **k: resumed.update(k))
    frame.recorder._state = "paused"
    try:
        frame._do_pause()
    finally:
        frame.recorder._state = "idle"
    assert resumed["discard_seconds"] == 0.0


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def wait(self, handle, ms):
        self.now += ms / 1000
        return 0x102  # WAIT_TIMEOUT


def test_silent_app_still_fills_real_time(monkeypatch):
    """Regression: with no packets at all, one 20 ms block was padded per second of waiting."""
    clock = FakeClock()
    monkeypatch.setattr(winaudio.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(ctypes.windll.kernel32, "WaitForSingleObject", clock.wait)
    rec = winaudio._Recorder(1, SAMPLERATE, CHANNELS)
    rec._event = None
    rec._drain = lambda: 0
    rec._last_audio = clock.now
    total = 0
    while clock.now < 10:
        total += len(rec.record(960))
    assert total / SAMPLERATE == pytest.approx(clock.now, abs=0.6)
