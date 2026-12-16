"""Update checks in the app: menu item, setting, dialog and what happens with each answer."""
import datetime as dt

import pytest

wx = pytest.importorskip("wx")

from recorder import __version__, settings as settings_mod, updater  # noqa: E402
from test_msaa_names import mnemonics, msaa, ROLE_CHECKBUTTON, ROLE_TEXT  # noqa: E402


@pytest.fixture(scope="module")
def app():
    a = wx.App.Get() or wx.App(False)
    yield a


@pytest.fixture
def frame(app, appdata, tmp_path):
    from recorder.app import MainFrame
    f = MainFrame(settings_mod.Settings(destination=str(tmp_path / "rec")), register_hotkeys=False)
    told = []
    f._tell = lambda text, icon=None: told.append(text)
    f.told = told
    yield f
    f.cues.close()
    f.Destroy()


def newer_release():
    major, minor, patch = updater.parse_version(__version__)
    return updater.Release(version=f"{major}.{minor}.{patch + 1}", notes="Better things.",
                           zip_url="https://example.invalid/z.zip", sha_url="https://example.invalid/z.sha256",
                           page_url="https://example.invalid/page")


def test_settings_default_to_checking():
    s = settings_mod.Settings().normalised()
    assert s.check_updates is True and s.last_update_check == ""


def test_bad_update_settings_are_repaired(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"check_updates": "yes", "last_update_check": 5}')
    s = settings_mod.load(path)
    assert s.check_updates is True and s.last_update_check == ""


def test_help_menu_has_check_for_updates(frame):
    help_menu = frame.GetMenuBar().GetMenu(frame.GetMenuBar().FindMenu("Help"))
    labels = [i.GetItemLabelText() for i in help_menu.GetMenuItems()]
    assert "Check for updates..." in labels


def test_settings_dialog_has_update_checkbox(frame):
    from recorder.audio import Device
    from recorder.dialogs import SettingsDialog
    frame.settings.check_updates = False
    dlg = SettingsDialog(frame, frame.settings, formats=["wav"], microphones=[Device("m", "M")],
                         speakers=[Device("s", "S")], try_hotkeys=lambda m: {})
    try:
        assert msaa(dlg.check_updates) == ("Check for updates when the app starts", ROLE_CHECKBUTTON)
        assert dlg.check_updates.GetValue() is False
        dlg.check_updates.SetValue(True)
        dlg.folder.SetValue(frame.settings.destination)
        dlg.EndModal = lambda code: None  # not shown modally in this test
        dlg.on_ok(None)
        assert dlg.result.check_updates is True
    finally:
        dlg.Destroy()


def test_newer_release_is_offered_and_check_date_saved(frame, monkeypatch):
    offered = []
    monkeypatch.setattr(frame, "offer_update", offered.append)
    monkeypatch.setattr(frame, "_other_window_open", lambda: False)  # other tests leave windows behind
    rel = newer_release()
    frame._update_checked(rel, None, manual=False)
    assert offered == [rel]
    assert frame.settings.last_update_check == dt.date.today().isoformat()
    assert settings_mod.load().last_update_check == dt.date.today().isoformat()


def test_newer_release_waits_while_recording(frame, monkeypatch):
    offered = []
    monkeypatch.setattr(frame, "offer_update", offered.append)
    frame.recorder._state = "recording"
    try:
        frame._update_checked(newer_release(), None, manual=False)
    finally:
        frame.recorder._state = "idle"
    assert offered == []
    assert newer_release().version in frame.GetStatusBar().GetStatusText()


def test_manual_check_says_when_up_to_date(frame):
    rel = newer_release()
    rel.version = __version__
    frame._update_checked(rel, None, manual=True)
    assert frame.told and "latest version" in frame.told[-1] and __version__ in frame.told[-1]


def test_automatic_check_is_quiet_when_up_to_date_or_offline(frame):
    rel = newer_release()
    rel.version = __version__
    frame._update_checked(rel, None, manual=False)
    frame._update_checked(None, updater.UpdateError("offline"), manual=False)
    assert frame.told == []


def test_manual_check_reports_errors(frame):
    frame._update_checked(None, updater.UpdateError("Couldn't reach GitHub."), manual=True)
    assert "Couldn't reach GitHub." in frame.told[-1]


def test_automatic_check_respects_setting(frame, monkeypatch):
    started = []
    monkeypatch.setattr(frame, "check_for_updates", lambda manual: started.append(manual))
    monkeypatch.setattr(frame, "_other_window_open", lambda: False)
    frame.settings.check_updates = False
    frame.auto_check_updates()
    assert started == []
    frame.settings.check_updates = True
    frame.settings.last_update_check = dt.date.today().isoformat()
    frame.auto_check_updates()
    assert started == []
    frame.settings.last_update_check = ""
    frame.auto_check_updates()
    assert started == [False]


def test_update_dialog_is_accessible(frame):
    from recorder.dialogs import UpdateDialog
    for can_install in (True, False):
        dlg = UpdateDialog(frame, newer_release(), current=__version__, can_install=can_install)
        try:
            letters = mnemonics(dlg)
            assert len(letters) == len(set(letters)), letters
            assert msaa(dlg.notes) == ("What's new:", ROLE_TEXT)
            assert dlg.notes.GetValue() == "Better things."
            assert dlg.FindWindow(wx.ID_CANCEL) is not None  # Escape means Later
            assert dlg.primary.GetLabel() == ("&Install now" if can_install else "&Open download page")
            assert dlg.GetDefaultItem() is dlg.primary
        finally:
            dlg.Destroy()


def test_automatic_check_waits_for_open_dialogs(frame, monkeypatch):
    started, later = [], []
    monkeypatch.setattr(frame, "check_for_updates", lambda manual: started.append(manual))
    monkeypatch.setattr(frame, "_other_window_open", lambda: True)
    monkeypatch.setattr(wx, "CallLater", lambda ms, fn, *a: later.append(ms))
    frame.auto_check_updates()
    assert started == [] and later == [5000]


def test_progress_never_reaches_the_maximum(frame):
    """Regression: at 100 the progress dialog waited for a Close press and the app hung."""
    calls = []

    class FakeProgress:
        def Update(self, value, text):
            calls.append((value, text))
            return True, False
    frame._progress = FakeProgress()
    try:
        frame._install_progress(50)
        frame._install_progress(100)
    finally:
        frame._progress = None
    assert calls[0] == (50, "Downloading the update, 50 percent.")
    assert calls[1][0] < 100 and "Checking" in calls[1][1]
