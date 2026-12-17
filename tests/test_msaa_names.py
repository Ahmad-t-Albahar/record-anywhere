"""Automated accessible-name checks (MSAA), using the snippet from the
accessible-app-developer skill. This is automated evidence only, not NVDA
verification: it proves what name Windows exposes, not what NVDA speaks.
"""
import ctypes
import datetime as dt
from ctypes import POINTER, byref

import pytest

wx = pytest.importorskip("wx")
comtypes_client = pytest.importorskip("comtypes.client")

IAccessible = comtypes_client.GetModule("oleacc.dll").IAccessible
ROLE_PUSHBUTTON, ROLE_LIST, ROLE_TEXT, ROLE_COMBOBOX, ROLE_CHECKBUTTON = 0x2B, 0x21, 0x2A, 0x2E, 0x2C


ROLE_GROUPING, ROLE_RADIOBUTTON = 0x14, 0x2D
VK_DOWN, WM_KEYDOWN, WM_KEYUP = 0x28, 0x100, 0x101


def post_key(hwnd, vk):
    """Queue a key press for one window, through the normal message loop.

    The flags match a real Down Arrow press: repeat count 1, scan code 0x50 and the
    extended-key bit, which wxPython 4.4 checks to tell the arrow keys from the keypad.
    """
    scan = ctypes.windll.user32.MapVirtualKeyW(vk, 0)  # MAPVK_VK_TO_VSC
    lparam = 1 | scan << 16 | 1 << 24
    ctypes.windll.user32.PostMessageW(hwnd, WM_KEYDOWN, vk, lparam)
    ctypes.windll.user32.PostMessageW(hwnd, WM_KEYUP, vk, lparam | 0xC0000000)


def msaa(window):
    hwnd = window if isinstance(window, int) else window.GetHandle()
    acc = POINTER(IAccessible)()
    ctypes.oledll.oleacc.AccessibleObjectFromWindow(
        hwnd, ctypes.c_long(-4), byref(IAccessible._iid_), byref(acc))
    return acc.accName(0), acc.accRole(0)


def visible_children(window):
    """(class, name, role) of every visible native child window, in creation order."""
    from ctypes import wintypes
    out = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        if ctypes.windll.user32.GetWindowLongW(hwnd, -16) & 0x10000000:  # WS_VISIBLE
            buf = ctypes.create_unicode_buffer(64)
            ctypes.windll.user32.GetClassNameW(hwnd, buf, 64)
            out.append((buf.value, *msaa(hwnd)))
        return True
    ctypes.windll.user32.EnumChildWindows(window.GetHandle(), cb, 0)
    return out


def radio_group(window, group_name):
    """Names of the radio buttons following a grouping, and the hidden-dummy check."""
    kids = visible_children(window)
    i = next(i for i, k in enumerate(kids) if k[1:] == (group_name, ROLE_GROUPING))
    names = []
    for cls, name, role in kids[i + 1:]:
        if role != ROLE_RADIOBUTTON:
            break
        names.append(name)
    return names


def pump(seconds, until=lambda: False):
    """Let real Windows input and paint messages through for a while."""
    import time
    end = time.monotonic() + seconds
    while time.monotonic() < end and not until():
        wx.Yield()
        time.sleep(0.02)


def mnemonics(window):
    """Alt+letter shortcuts of visible labelled controls (StaticText, buttons, radio groups...)."""
    letters = []
    for child in window.GetChildren():
        label = child.GetLabel() if child.IsShown() else ""
        if "&" in label.replace("&&", ""):
            letters.append(label[label.index("&") + 1].lower())
    return letters


@pytest.fixture(scope="module")
def app():
    a = wx.App(False)
    yield a


@pytest.fixture
def frame(app, appdata, tmp_path):
    from recorder.app import MainFrame
    from recorder.settings import Settings
    f = MainFrame(Settings(destination=str(tmp_path / "rec")), register_hotkeys=False)
    yield f
    f.cues.close()
    f.Destroy()


def test_main_window_names(frame):
    expected = [
        (frame.btn_start, "Start recording", ROLE_PUSHBUTTON),
        (frame.btn_pause, "Pause", ROLE_PUSHBUTTON),
        (frame.btn_resume, "Resume", ROLE_PUSHBUTTON),
        (frame.btn_stop, "Stop", ROLE_PUSHBUTTON),
        (frame.btn_split, "Split into new part", ROLE_PUSHBUTTON),
        (frame.btn_time, "Elapsed time", ROLE_PUSHBUTTON),
        (frame.list, "Recordings list:", ROLE_LIST),
        (frame.btn_play, "Play", ROLE_PUSHBUTTON),
        (frame.btn_rename, "Rename...", ROLE_PUSHBUTTON),
        (frame.btn_delete, "Delete...", ROLE_PUSHBUTTON),
        (frame.btn_folder, "Open containing folder", ROLE_PUSHBUTTON),
        (frame.btn_copy, "Copy path", ROLE_PUSHBUTTON),
        (frame.btn_settings, "Settings...", ROLE_PUSHBUTTON),
    ]
    for ctrl, name, role in expected:
        assert msaa(ctrl) == (name, role), ctrl.GetLabel()


def tab_stops(frame):
    return [w for w in frame.panel.GetChildren() if w.IsShown() and w.AcceptsFocus()]


def fake_recordings(frame, tmp_path, n=2):
    from recorder.library import Recording
    items = [Recording(tmp_path / f"r{i}.wav", dt.datetime(2026, 11, 6, 12, i), 1.0) for i in range(n)]
    frame._list_generation += 1
    frame._populate(frame._list_generation, items, None)


def test_idle_empty_shows_only_start_list_and_settings(frame):
    assert tab_stops(frame) == [frame.btn_start, frame.list, frame.btn_settings]
    assert frame.mi_actions["start"].IsEnabled()
    assert not any(frame.mi_actions[a].IsEnabled() for a in ("pause", "stop", "split"))


def test_list_buttons_appear_only_with_recordings(frame, tmp_path):
    fake_recordings(frame, tmp_path)
    assert tab_stops(frame) == [frame.btn_start, frame.list, frame.btn_play, frame.btn_rename,
                                frame.btn_delete, frame.btn_folder, frame.btn_copy, frame.btn_settings]
    fake_recordings(frame, tmp_path, n=0)
    assert tab_stops(frame) == [frame.btn_start, frame.list, frame.btn_settings]


def test_recording_and_paused_states_show_matching_buttons(frame):
    frame.recorder._state = "recording"
    frame.update_controls()
    assert tab_stops(frame) == [frame.btn_pause, frame.btn_stop, frame.btn_split,
                                frame.list, frame.btn_settings]
    assert not frame.mi_actions["start"].IsEnabled() and frame.mi_actions["stop"].IsEnabled()
    frame.recorder._state = "paused"
    frame.update_controls()
    assert tab_stops(frame) == [frame.btn_resume, frame.btn_stop, frame.btn_split,
                                frame.list, frame.btn_settings]
    frame.recorder._state = "idle"


def test_hidden_focused_button_hands_focus_to_its_replacement(frame, tmp_path):
    """Pressing Pause hides it; focus must go to Resume, not the top of the panel."""
    frame.Show()
    frame.Raise()
    wx.Yield()
    frame.recorder._state = "recording"
    frame.update_controls()
    frame.btn_pause.SetFocus()
    wx.Yield()
    if wx.Window.FindFocus() is not frame.btn_pause:
        pytest.skip("test window couldn't take keyboard focus (another window is in front)")
    frame.recorder._state = "paused"
    frame.update_controls(focus_hint=frame.btn_resume)
    assert wx.Window.FindFocus() is frame.btn_resume
    frame.recorder._state = "idle"
    frame.update_controls(focus_hint=frame.btn_start)
    assert wx.Window.FindFocus() is frame.btn_start
    # Deleting the last recording from the Delete button: focus falls back to the list.
    fake_recordings(frame, tmp_path, n=1)
    frame.btn_delete.SetFocus()
    fake_recordings(frame, tmp_path, n=0)
    assert wx.Window.FindFocus() is frame.list


def test_save_dialog_names(frame):
    from recorder.dialogs import SaveDialog
    dlg = SaveDialog(frame, started=dt.datetime(2026, 11, 6, 14, 30), duration=75, parts=2,
                     destination="C:\\Rec", default_format="mp3",
                     formats=["wav", "flac", "mp3"], missing_ffmpeg=True)
    try:
        assert msaa(dlg.details) == ("Recording details:", ROLE_TEXT)
        assert msaa(dlg.name_ctrl) == ("File name:", ROLE_TEXT)
        assert msaa(dlg.fmt_ctrl) == ("Format", ROLE_GROUPING)
        assert radio_group(dlg, "Format") == ["WAV (uncompressed)", "FLAC (lossless)", "MP3"]
        assert dlg.name_ctrl.GetValue() == "Recording 2026-11-06 14-30-00"
        assert dlg.fmt_ctrl.GetStringSelection() == "MP3"
        assert "1 minute 15 seconds" in dlg.details.GetValue()
        assert "ffmpeg wasn't found" in dlg.details.GetValue()
        names = [msaa(b)[0] for b in dlg.GetChildren() if isinstance(b, wx.Button)]
        assert names == ["Save", "Save as...", "Discard...", "Decide later"]
        assert wx.Window.FindFocus() in (dlg.name_ctrl, None)  # None when the window isn't shown
    finally:
        dlg.Destroy()


def test_settings_dialog_names(frame):
    from recorder.audio import Device
    from recorder.dialogs import SettingsDialog
    dlg = SettingsDialog(frame, frame.settings, formats=["wav", "flac"],
                         microphones=[Device("m1", "Mic One")],
                         speakers=[Device("s1", "Speaker One")], try_hotkeys=lambda m: {})
    try:
        assert msaa(dlg.folder) == ("Default save folder:", ROLE_TEXT)
        assert msaa(dlg.fmt) == ("Default format", ROLE_GROUPING)
        assert radio_group(dlg, "Default format") == ["WAV (uncompressed)", "FLAC (lossless)"]
        assert msaa(dlg.source) == ("Source", ROLE_GROUPING)
        assert radio_group(dlg, "Source") == ["Microphone", "Computer sound",
                                              "Microphone and computer sound", "One app's sound",
                                              "One app's sound and microphone"]
        assert msaa(dlg.choose_app) == ("Choose app to record (currently none chosen)...", ROLE_PUSHBUTTON)
        assert msaa(dlg.mic)[0] == "Microphone:"
        assert msaa(dlg.loop)[0] == "Computer sound device to record:"
        assert msaa(dlg.play_cues) == ("Play sound cues", ROLE_CHECKBUTTON)
        assert msaa(dlg.cue)[0] == "Sound cue device:"
        for action, label in [("start", "Start recording hotkey:"), ("pause", "Pause or resume hotkey:"),
                              ("stop", "Stop recording hotkey:"), ("split", "Split into a new part hotkey:")]:
            assert msaa(dlg.hotkey_fields[action]) == (label, ROLE_TEXT)
    finally:
        dlg.Destroy()


def test_settings_rejects_duplicate_hotkey_and_focuses_field(frame, monkeypatch):
    from recorder.dialogs import SettingsDialog
    shown = []
    monkeypatch.setattr(wx, "MessageBox", lambda msg, *a, **k: shown.append(msg) or wx.OK)
    dlg = SettingsDialog(frame, frame.settings, formats=["wav"], microphones=[], speakers=[],
                         try_hotkeys=lambda m: {})
    try:
        dlg.hotkey_fields["stop"].SetValue("Ctrl+Alt+Shift+R")
        dlg.on_ok(None)
        assert dlg.result is None
        assert "already used for Start recording" in shown[0]
    finally:
        dlg.Destroy()


def test_real_hotkey_registration_and_conflict(frame):
    """Registers the default keys with Windows, then proves a second owner is refused."""
    refused = frame.register_hotkeys(frame.settings.hotkeys)
    try:
        if refused:
            pytest.skip(f"another program owns a default hotkey: {refused}")
        other = wx.Frame(None)
        try:
            from recorder.hotkeys import parse
            hk = parse(frame.settings.hotkeys["start"])
            ok = ctypes.windll.user32.RegisterHotKey(other.GetHandle(), 1, hk.modifiers, hk.vk)
            assert not ok  # Windows refuses: our app owns it
        finally:
            other.Destroy()
    finally:
        frame.unregister_hotkeys()


def test_alt_shortcuts_are_unique_in_every_window(frame, tmp_path):
    """Regression: the save dialog had Alt+D on both Recording details and Discard."""
    from recorder.audio import Device
    from recorder.dialogs import SaveDialog, SettingsDialog
    fake_recordings(frame, tmp_path)
    for state in ("idle", "recording", "paused"):
        frame.recorder._state = state
        frame.update_controls()
        letters = mnemonics(frame.panel)
        assert len(letters) == len(set(letters)), (state, letters)
    frame.recorder._state = "idle"
    save = SaveDialog(frame, started=dt.datetime(2026, 11, 6), duration=1, parts=1, destination="C:/R",
                      default_format="wav", formats=["wav"], missing_ffmpeg=False)
    settings = SettingsDialog(frame, frame.settings, formats=["wav"], microphones=[Device("m", "M")],
                              speakers=[Device("s", "S")], try_hotkeys=lambda m: {})
    try:
        for dlg in (save, settings):
            letters = mnemonics(dlg)
            assert len(letters) == len(set(letters)), (dlg.GetTitle(), letters)
        assert "c" in mnemonics(save)  # Dis&card
    finally:
        save.Destroy()
        settings.Destroy()


def test_format_radio_buttons_change_selection_with_arrow_keys(frame):
    """Regression for the dropdown problem: arrows must change the value immediately.

    Runs under ShowModal: wx handles arrow keys between radio buttons in its
    event loop's message pre-processing, which wx.Yield() alone doesn't do.
    """
    from recorder.dialogs import SaveDialog
    dlg = SaveDialog(frame, started=dt.datetime(2026, 11, 6), duration=1, parts=1, destination="C:/R",
                     default_format="flac", formats=["wav", "flac", "mp3"], missing_ffmpeg=False)
    seen = {}
    steps = [
        lambda: (ctypes.windll.user32.SetForegroundWindow(dlg.GetHandle()), dlg.fmt_ctrl.SetFocus()),
        # Post the key to the focused control rather than simulating input, which would reach whatever
        # window has focus on the user's screen.
        lambda: seen.update(active=dlg.IsActive()) or post_key(ctypes.windll.user32.GetFocus(), VK_DOWN),
        lambda: seen.update(after=dlg.fmt_ctrl.GetStringSelection(), fmt=dlg._selected_format()),
        lambda: dlg.EndModal(wx.ID_CANCEL),
    ]

    def run(i=0):
        steps[i]()
        if i + 1 < len(steps):
            wx.CallLater(300, run, i + 1)

    wx.CallLater(300, run)
    try:
        dlg.ShowModal()
    finally:
        dlg.Destroy()
    if not seen.get("active"):
        pytest.skip("test dialog couldn't become the active window")
    assert seen["after"] == "MP3" and seen["fmt"] == "mp3"


def test_focus_left_on_the_frame_is_repaired(frame):
    """Regression (NVDA-verified bug): after a save dialog opened by a global hotkey
    closed, focus sat on the frame itself and Tab was silent."""
    frame.Show()
    frame.Raise()
    ctypes.windll.user32.SetForegroundWindow(frame.GetHandle())
    pump(0.3)
    if wx.GetActiveWindow() is not frame:
        pytest.skip("test window couldn't become the active window")
    frame.SetFocus()
    pump(0.1)
    assert frame._focus_is_lost()
    frame._check_focus_after_activate()
    pump(0.1)
    assert wx.Window.FindFocus() is frame.btn_start


@pytest.mark.skipif(not __import__("os").environ.get("RECORDER_DESKTOP_TESTS"),
                    reason="takes over the screen; set RECORDER_DESKTOP_TESTS=1 to run")
def test_background_stop_then_save_keeps_focus_on_a_control():
    """Full scenario: record, another program in front, global Stop hotkey, Enter to save."""
    import subprocess
    import sys
    from pathlib import Path
    here = Path(__file__).parent / "desktop"
    out = subprocess.run([sys.executable, str(here / "background_stop_focus.py"), str(here / "helper_window.py")],
                         cwd=str(Path(__file__).parent.parent), capture_output=True, text=True, timeout=60)
    final = [l for l in out.stdout.splitlines() if l.startswith("after save +3s")]
    assert final, out.stdout + out.stderr
    assert "wxFocus=Button:&Start recording" in final[0]
    assert "fg=wxWindowNR:Record Anywhere" in final[0]


def test_elapsed_time_feature_is_switched_off_everywhere(frame, monkeypatch):
    """The code is kept but the feature is hidden (features.ELAPSED_TIME)."""
    import recorder.app as app_mod
    from recorder import features
    from recorder.audio import Device
    from recorder.dialogs import SettingsDialog
    assert features.ELAPSED_TIME is False
    assert "time" not in features.active_actions()
    # No menu item, no button in any state, nothing in the shortcuts help.
    assert "time" not in frame.mi_actions
    for state in ("idle", "recording", "paused"):
        frame.recorder._state = state
        frame.update_controls()
        assert not frame.btn_time.IsShown()
    frame.recorder._state = "idle"
    assert "elapsed" not in frame.shortcuts_text().lower()
    # No global hotkey registered for it.
    frame.register_hotkeys(frame.settings.hotkeys)
    try:
        assert "time" not in frame.registered
    finally:
        frame.unregister_hotkeys()
    # Settings: no time field or speech checkbox, and the saved values survive an OK.
    dlg = SettingsDialog(frame, frame.settings, formats=["wav"], microphones=[Device("m", "M")],
                         speakers=[Device("s", "S")], try_hotkeys=lambda m: {})
    try:
        assert "time" not in dlg.hotkey_fields and dlg.speak_time is None
        labels = " ".join(c.GetLabel() for c in dlg.GetChildren()
                          if not isinstance(c, wx.TextCtrl)).lower()  # field values hold tmp paths
        assert "elapsed" not in labels
        monkeypatch.setattr(dlg, "EndModal", lambda code: None)
        dlg.on_ok(None)
        assert dlg.result.hotkeys["time"] == frame.settings.hotkeys["time"]
        assert dlg.result.speak_time == frame.settings.speak_time
    finally:
        dlg.Destroy()
