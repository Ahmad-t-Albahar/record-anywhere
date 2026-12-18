import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def no_windows_left_behind():
    """Every window a test makes must be gone when the test ends.

    wx only deletes a top-level window after Destroy() once it next yields, and the
    tests never yield after their fixtures call Destroy(). Windows then piled up
    (35 in a full run) and outlived the wx.App; on the real desktop one of them was
    activated while Python exited, its EVT_ACTIVATE handler called wx.CallAfter with
    no app, and Python crashed after printing that every test passed.
    """
    yield
    wx = sys.modules.get("wx")
    if wx is None or wx.GetApp() is None:
        return
    app = wx.GetApp()
    app.Yield(True)  # finish deleting windows the test already destroyed
    leftover = [f"{type(w).__name__} {w.GetTitle()!r}" for w in wx.GetTopLevelWindows()]
    for w in wx.GetTopLevelWindows():
        w.Destroy()
    app.Yield(True)
    assert not leftover, f"test left windows open: {leftover}"


@pytest.fixture
def appdata(tmp_path, monkeypatch):
    """Keep settings and sessions out of the real %APPDATA%."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    return tmp_path / "appdata"
