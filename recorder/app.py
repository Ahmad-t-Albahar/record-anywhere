"""Main window: recording controls, global hotkeys and the recordings list."""
from __future__ import annotations

import ctypes
import datetime as dt
import os
import shutil
import sys
import threading
import webbrowser
from pathlib import Path

import wx

from . import __version__, convert, hotkeys, library, naming, settings as settings_mod, updater
from .features import ELAPSED_TIME, active_actions
from .audio import Recorder, default_speaker_id, list_microphones, list_speakers
from .cues import SAFETY_MARGIN, CuePlayer, cue_would_be_recorded
from .dialogs import (ID_DISCARD, ID_INSTALL, ID_OPEN_PAGE, ID_SAVE_AS, SaveDialog, SettingsDialog,
                      UpdateDialog)
from .session import Session
from . import winaudio
from .settings import APP_SOURCES, SOURCE_LABELS

APP_TITLE = "Record Anywhere"
KEPT = "The app has kept the original recording as it was. Try again from the Recording menu, Save unsaved recordings."
HOTKEY_BASE_ID = 0xB000
MOD_NOREPEAT = 0x4000
ERROR_HOTKEY_ALREADY_REGISTERED = 1409
_user32 = ctypes.windll.user32


class MainFrame(wx.Frame):
    def __init__(self, settings: settings_mod.Settings, *, register_hotkeys: bool = True):
        super().__init__(None, title=APP_TITLE, size=(760, 520))
        self.settings = settings
        self.ffmpeg = convert.find_ffmpeg()
        self.formats = convert.available_formats(self.ffmpeg)
        self.sessions_root = settings_mod.app_data_dir() / "sessions"
        self.recorder = Recorder(self.sessions_root, self._capture_error_from_thread)
        self.cues = CuePlayer()
        self._apply_cue_settings()
        self.registered: dict[str, int] = {}
        self.saving: set[Path] = set()   # session folders being converted
        self.recordings: list[library.Recording] = []
        self._list_generation = 0
        self._pending_index = 0  # list row to select when the selected file is gone
        self._update_busy = False
        self._progress: wx.GenericProgressDialog | None = None
        self._install_cancel = threading.Event()

        self.CreateStatusBar()
        self._build_menu()
        self._build_panel()
        self.Bind(wx.EVT_CLOSE, self.on_close)
        # Watches the recorded app in the one-app sources, to say if it closes.
        self.app_watch = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._check_app_alive, self.app_watch)
        self._app_pid = None
        self._app_warned = False
        self.Bind(wx.EVT_HOTKEY, self.on_hotkey)

        if register_hotkeys:
            refused = self.register_hotkeys(self.settings.hotkeys)
            if refused:
                wx.CallAfter(self._report_refused_hotkeys, refused)
        self.set_status("Ready. Press NVDA+Shift+End (laptop) or NVDA+End (desktop) to read this status bar.")
        self.refresh_list()

    # ---------------------------------------------------------------- layout
    def _build_menu(self) -> None:
        bar = wx.MenuBar()
        file_menu = wx.Menu()
        self.mi_settings = file_menu.Append(wx.ID_PREFERENCES, "&Settings...")
        self.mi_refresh = file_menu.Append(wx.ID_REFRESH, "&Refresh recordings list\tF5")
        self.mi_open_dest = file_menu.Append(wx.ID_ANY, "&Open save folder")
        file_menu.AppendSeparator()
        file_menu.Append(wx.ID_EXIT, "E&xit")
        bar.Append(file_menu, "&File")

        rec = wx.Menu()
        self.mi_actions: dict[str, wx.MenuItem] = {}
        for action in active_actions():  # the elapsed-time item is switched off (features.py)
            self.mi_actions[action] = rec.Append(wx.ID_ANY, "-")
        rec.AppendSeparator()
        self.mi_choose_app = rec.Append(wx.ID_ANY, "Choose &app to record...")
        self.mi_pending = rec.Append(wx.ID_ANY, "Save &unsaved recordings...")
        bar.Append(rec, "&Recording")

        help_menu = wx.Menu()
        self.mi_keys = help_menu.Append(wx.ID_ANY, "&Keyboard shortcuts")
        self.mi_updates = help_menu.Append(wx.ID_ANY, "Check for &updates...")
        help_menu.Append(wx.ID_ABOUT, "&About")
        bar.Append(help_menu, "&Help")
        self.SetMenuBar(bar)
        self._update_menu_labels()

        self.Bind(wx.EVT_MENU, lambda e: self.on_settings(), self.mi_settings)
        self.Bind(wx.EVT_MENU, lambda e: self.refresh_list(), self.mi_refresh)
        self.Bind(wx.EVT_MENU, lambda e: self.open_destination(), self.mi_open_dest)
        self.Bind(wx.EVT_MENU, lambda e: self.Close(), id=wx.ID_EXIT)
        for action, item in self.mi_actions.items():
            self.Bind(wx.EVT_MENU, lambda e, a=action: self.do_action(a), item)
        self.Bind(wx.EVT_MENU, lambda e: self.save_pending(), self.mi_pending)
        self.Bind(wx.EVT_MENU, lambda e: self.choose_app(), self.mi_choose_app)
        self.Bind(wx.EVT_MENU, lambda e: self.show_shortcuts(), self.mi_keys)
        self.Bind(wx.EVT_MENU, lambda e: self.show_about(), id=wx.ID_ABOUT)
        self.Bind(wx.EVT_MENU, lambda e: self.check_for_updates(manual=True), self.mi_updates)

    def _update_menu_labels(self) -> None:
        # Hotkeys go in the label text (not after \t) so wx doesn't try to parse them.
        for action, item in self.mi_actions.items():
            key = self.settings.hotkeys.get(action, "")
            item.SetItemLabel(f"{hotkeys.ACTION_LABELS[action]} ({key})")

    def _build_panel(self) -> None:
        panel = wx.Panel(self)
        self.panel = panel
        # Creation order = tab order. Buttons are named by their own labels.
        self.btn_start = wx.Button(panel, label="&Start recording")
        # Pause and Resume are separate buttons, only one shown at a time, so the
        # focused button's name always says what it will do.
        self.btn_pause = wx.Button(panel, label="&Pause")
        self.btn_resume = wx.Button(panel, label="Res&ume")
        self.btn_stop = wx.Button(panel, label="S&top")
        self.btn_split = wx.Button(panel, label="Spl&it into new part")
        self.btn_time = wx.Button(panel, label="&Elapsed time")

        list_label = wx.StaticText(panel, label="Recordings &list:")  # immediately before the list
        self.list = wx.ListCtrl(panel, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        for col, (title, width) in enumerate([("Name", 330), ("Length", 80), ("Format", 70), ("Date", 150)]):
            self.list.InsertColumn(col, title, width=width)

        self.btn_play = wx.Button(panel, label="Pl&ay")
        self.btn_rename = wx.Button(panel, label="Rena&me...")
        self.btn_delete = wx.Button(panel, label="&Delete...")
        self.btn_folder = wx.Button(panel, label="&Open containing folder")
        self.btn_copy = wx.Button(panel, label="&Copy path")
        self.btn_settings = wx.Button(panel, label="Setti&ngs...")

        top = wx.BoxSizer(wx.HORIZONTAL)
        for b in (self.btn_start, self.btn_pause, self.btn_resume, self.btn_stop, self.btn_split,
                  self.btn_time):
            top.Add(b, 0, wx.ALL, 4)
        actions = wx.BoxSizer(wx.HORIZONTAL)
        for b in (self.btn_play, self.btn_rename, self.btn_delete, self.btn_folder, self.btn_copy):
            actions.Add(b, 0, wx.ALL, 4)
        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(top, 0, wx.ALL, 4)
        sizer.Add(list_label, 0, wx.LEFT | wx.TOP, 8)
        sizer.Add(self.list, 1, wx.EXPAND | wx.ALL, 8)
        sizer.Add(actions, 0, wx.LEFT | wx.RIGHT, 4)
        sizer.Add(self.btn_settings, 0, wx.ALL, 8)
        panel.SetSizer(sizer)

        self.btn_start.Bind(wx.EVT_BUTTON, lambda e: self.do_action("start"))
        self.btn_pause.Bind(wx.EVT_BUTTON, lambda e: self.do_action("pause"))
        self.btn_resume.Bind(wx.EVT_BUTTON, lambda e: self.do_action("pause"))
        self.btn_stop.Bind(wx.EVT_BUTTON, lambda e: self.do_action("stop"))
        self.btn_split.Bind(wx.EVT_BUTTON, lambda e: self.do_action("split"))
        self.btn_time.Bind(wx.EVT_BUTTON, lambda e: self.do_action("time"))
        self.btn_play.Bind(wx.EVT_BUTTON, lambda e: self.play_selected())
        self.btn_rename.Bind(wx.EVT_BUTTON, lambda e: self.rename_selected())
        self.btn_delete.Bind(wx.EVT_BUTTON, lambda e: self.delete_selected())
        self.btn_folder.Bind(wx.EVT_BUTTON, lambda e: self.open_folder_selected())
        self.btn_copy.Bind(wx.EVT_BUTTON, lambda e: self.copy_selected())
        self.btn_settings.Bind(wx.EVT_BUTTON, lambda e: self.on_settings())
        self.list.Bind(wx.EVT_LIST_ITEM_ACTIVATED, lambda e: self.play_selected())
        self.list.Bind(wx.EVT_KEY_DOWN, self.on_list_key)
        self.list.Bind(wx.EVT_CONTEXT_MENU, self.on_list_menu)
        self.Bind(wx.EVT_ACTIVATE, self.on_activate)
        self.update_controls()
        self.btn_start.SetFocus()

    # ---------------------------------------------------------------- visibility
    def update_controls(self, focus_hint: wx.Window | None = None) -> None:
        """Show only the controls that can act now.

        Hiding the focused control would drop focus to the top of the panel (the
        same problem the skill describes for Disable()), so when that happens
        focus moves to focus_hint, or to the most sensible visible control.
        """
        state = self.recorder.state
        active = state in ("recording", "paused")
        has_items = bool(self.recordings)
        visibility = {
            self.btn_start: not active,
            self.btn_pause: state == "recording",
            self.btn_resume: state == "paused",
            self.btn_stop: active,
            self.btn_split: active,
            self.btn_time: active and ELAPSED_TIME,  # switched off in features.py
            self.btn_play: has_items,
            self.btn_rename: has_items,
            self.btn_delete: has_items,
            self.btn_folder: has_items,
            self.btn_copy: has_items,
        }
        focused = wx.Window.FindFocus()
        changed = False
        for ctrl, show in visibility.items():
            if ctrl.IsShown() != show:
                ctrl.Show(show)
                changed = True
        if changed:
            self.panel.Layout()
        enabled = {"start": not active, "pause": active, "stop": active, "split": active, "time": active}
        for action, item in self.mi_actions.items():
            item.Enable(enabled[action])
        # Choosing an app only makes sense for the one-app sources.
        self.mi_choose_app.Enable(self.settings.source in APP_SOURCES)
        # Only move focus if it was in this window and its control just disappeared.
        if focused is not None and focused.GetParent() is self.panel and not focused.IsShown():
            self._focus_fallback(focus_hint)

    def _focus_fallback(self, hint: wx.Window | None = None) -> None:
        for ctrl in (hint, self.btn_start, self.btn_pause, self.btn_resume, self.list):
            if ctrl is not None and ctrl.IsShown():
                ctrl.SetFocus()
                return

    def on_activate(self, event: wx.ActivateEvent) -> None:
        event.Skip()
        if event.GetActive():
            # A hotkey pressed in another program may have hidden the control that
            # had focus here; when the user comes back, land somewhere useful.
            wx.CallAfter(self._check_focus_after_activate)

    def _focus_is_lost(self) -> bool:
        """True when keyboard focus is in this window but on nothing usable.

        NVDA testing found focus left on the frame itself after a dialog opened by
        a global hotkey closed: NVDA announced the window, Tab did nothing and
        nothing was spoken. The frame, its panel, a hidden control or no focus at
        all all count as lost.
        """
        focused = wx.Window.FindFocus()
        if focused is None or focused is self or focused is self.panel:
            return True
        return focused.GetParent() is self.panel and not focused.IsShown()

    def _check_focus_after_activate(self) -> None:
        if not self:
            return
        if wx.GetActiveWindow() is self and self._focus_is_lost():
            self._focus_fallback()

    # ---------------------------------------------------------------- status
    def set_status(self, text: str) -> None:
        self.SetStatusText(text)
        state = {"recording": "Recording", "paused": "Paused"}.get(self.recorder.state)
        self.SetTitle(f"{APP_TITLE} - {state}" if state else APP_TITLE)

    # ---------------------------------------------------------------- hotkeys
    def register_hotkeys(self, mapping: dict) -> dict[str, str]:
        """(Re)register all global hotkeys. Returns {action: message} for refusals."""
        self.unregister_hotkeys()
        refused = {}
        for i, action in enumerate(hotkeys.ACTIONS):
            if action not in active_actions():
                continue  # switched-off features get no global hotkey
            text = mapping.get(action, "")
            try:
                hk = hotkeys.parse(text)
            except hotkeys.HotkeyError as exc:
                refused[action] = f"{hotkeys.ACTION_LABELS[action]} hotkey {exc}."
                continue
            hid = HOTKEY_BASE_ID + i
            if _user32.RegisterHotKey(self.GetHandle(), hid, hk.modifiers | MOD_NOREPEAT, hk.vk):
                self.registered[action] = hid
            else:
                err = ctypes.GetLastError()
                why = ("another program already uses it" if err == ERROR_HOTKEY_ALREADY_REGISTERED
                       else f"Windows error {err}")
                refused[action] = f"{hotkeys.ACTION_LABELS[action]} hotkey {hk} couldn't be registered: {why}."
        return refused

    def unregister_hotkeys(self) -> None:
        for hid in self.registered.values():
            _user32.UnregisterHotKey(self.GetHandle(), hid)
        self.registered = {}

    def try_hotkeys(self, mapping: dict) -> dict[str, str]:
        """Used by Settings: apply new keys, or roll back to the old ones on refusal."""
        refused = self.register_hotkeys(mapping)
        if refused:
            self.register_hotkeys(self.settings.hotkeys)
        return refused

    def _report_refused_hotkeys(self, refused: dict) -> None:
        msg = "\n".join(refused.values()) + "\n\nChoose different keys in Settings."
        self.set_status("Some global hotkeys couldn't be registered. See Settings.")
        wx.MessageBox(msg, "Hotkeys not available", wx.OK | wx.ICON_WARNING, self)

    def on_hotkey(self, event: wx.KeyEvent) -> None:
        for action, hid in self.registered.items():
            if hid == event.GetId():
                self.do_action(action)
                return

    # ---------------------------------------------------------------- recording
    def _apply_cue_settings(self) -> None:
        self.cues.enabled = self.settings.play_cues
        self.cues.device_id = self.settings.cue_device

    def _cue_captured(self) -> bool:
        try:
            default_id = default_speaker_id()
        except Exception:
            default_id = ""
        return cue_would_be_recorded(self.settings.source, self.settings.loopback_device,
                                     self.settings.cue_device, default_id)

    def _lead_in(self, cue: str) -> float:
        """Seconds of capture to skip so a cue just played isn't recorded."""
        if not self.cues.enabled or self.settings.source == "app":
            return 0.0  # the recorder's own cues can't reach a one-app recording
        return self.cues.length(cue) + SAFETY_MARGIN

    def do_action(self, action: str) -> None:
        getattr(self, f"_do_{action}")()
        # Where focus goes if the button just pressed is hidden by the new state.
        state = self.recorder.state
        hint = {"recording": self.btn_pause, "paused": self.btn_resume}.get(state, self.btn_start)
        self.update_controls(focus_hint=hint)

    def _do_start(self) -> None:
        if self.recorder.state != "idle":
            self.set_status("Already recording. " + self._elapsed_text())
            return
        source = self.settings.source
        app_pid = None
        lead_in = self._lead_in("start")
        if source in APP_SOURCES:
            app_pid = self._resolve_app()
            if app_pid is None:
                self.set_status("Recording not started: no app was chosen.")
                return
        self.cues.play("start")
        try:
            self.recorder.start(source, self.settings.mic_device, self.settings.loopback_device,
                                discard_seconds=lead_in, app_pid=app_pid, app_name=self.settings.app_name)
        except Exception as exc:
            self.set_status(f"Couldn't start recording: {exc}")
            wx.MessageBox(f"Couldn't start recording.\n\n{exc}", "Recording error",
                          wx.OK | wx.ICON_ERROR, self)
            return
        if source in APP_SOURCES:
            self._app_pid, self._app_warned = app_pid, False
            self.app_watch.Start(2000)
            extra = " and the microphone" if source == "app_mic" else ""
            self.set_status(f"Recording part 1 from {self.settings.app_name}{extra}.")
        else:
            self.set_status(f"Recording part 1 from {SOURCE_LABELS[source].lower()}.")

    # ---------------------------------------------------------------- one-app sources
    def _resolve_app(self) -> int | None:
        """Process to record: the remembered app if it's running, otherwise ask."""
        exe = self.settings.app_exe
        pid = winaudio.find_running_app(exe) if exe else None
        if pid is not None:
            return pid
        title = f"{self.settings.app_name} isn't running. Choose app to record" if exe else "Choose app to record"
        app = self.choose_app(title=title)
        return app.pid if app else None

    def choose_app(self, title: str = "Choose app to record"):
        """Show the app list; remember and return the chosen app (None if cancelled)."""
        from .dialogs import AppPickerDialog
        self._bring_to_front()  # a global hotkey may have triggered this from another program
        focus_before = wx.Window.FindFocus()
        dlg = AppPickerDialog(self, current_exe=self.settings.app_exe, title=title)
        chosen = dlg.chosen if dlg.ShowModal() == wx.ID_OK else None
        dlg.Destroy()
        self._bring_to_front()
        # Same rule as after the save dialog: restore only a real, visible control.
        if focus_before is not None and focus_before not in (self, self.panel) and focus_before.IsShown():
            focus_before.SetFocus()
        else:
            self._focus_fallback()
        wx.CallLater(300, self._check_focus_after_activate)
        if chosen is not None:
            self.settings.app_exe, self.settings.app_name = chosen.exe, chosen.name
            settings_mod.save(self.settings)
            self.set_status(f"{chosen.name} chosen.")
        return chosen

    def _check_app_alive(self, event=None) -> None:
        if self.recorder.state == "idle" or self._app_pid is None:
            self.app_watch.Stop()
            return
        if not self._app_warned and not winaudio.is_running(self._app_pid):
            self._app_warned = True
            self.set_status(f"{self.settings.app_name} has closed. Recording continues, "
                            "but it will be silent until you stop.")

    def _do_pause(self) -> None:
        state = self.recorder.state
        if state == "recording":
            self.recorder.pause()
            self.cues.play("pause")
            self.set_status("Paused. " + self._elapsed_text())
        elif state == "paused":
            self.cues.play("resume")
            self.recorder.resume(discard_seconds=self._lead_in("resume"))
            self.set_status(f"Recording resumed, part {self.recorder.part_number}.")
        else:
            self.set_status("Not recording. Nothing to pause.")

    def _do_stop(self) -> None:
        if self.recorder.state == "idle":
            self.set_status("Not recording. Nothing to stop.")
            return
        session = self.recorder.stop()
        self.app_watch.Stop()
        self.cues.play("stop")
        self.update_controls(focus_hint=self.btn_start)
        self.set_status("Recording stopped.")
        if session is not None:
            wx.CallAfter(self.offer_save, session)

    def _do_split(self) -> None:
        if self.recorder.state == "idle":
            self.set_status("Not recording. Nothing to split.")
            return
        gap = self._lead_in("split") if self._cue_captured() else 0.0
        if not self.recorder.split(gap_seconds=gap):
            self.set_status(f"Part {self.recorder.part_number} has no audio yet, so it wasn't split.")
            return
        self.cues.play("split")
        paused = " (paused)" if self.recorder.state == "paused" else ""
        self.set_status(f"Part {self.recorder.part_number} started{paused}.")

    def _do_time(self) -> None:
        if self.recorder.state == "idle":
            text = "Not recording."
            self.set_status(text)
        else:
            text = self._elapsed_text()
            self.set_status(text)
        if self.recorder.state != "idle" and self._cue_captured():
            return  # anything audible now would end up in the computer-sound recording
        self.cues.play("time")
        if self.settings.speak_time:
            self.cues.speak(text)

    def _elapsed_text(self) -> str:
        total = naming.spoken_duration(self.recorder.elapsed())
        state = "paused" if self.recorder.state == "paused" else "recorded"
        if self.recorder.part_number > 1:
            part = naming.spoken_duration(self.recorder.part_elapsed())
            return f"{total} {state}. Part {self.recorder.part_number}: {part}."
        return f"{total} {state}."

    def _capture_error_from_thread(self, message: str) -> None:
        wx.CallAfter(self._on_capture_error, message)

    def _on_capture_error(self, message: str) -> None:
        if not self or self.recorder.state == "idle":
            return
        session = self.recorder.stop()
        self.app_watch.Stop()
        self.cues.play("stop")
        self.update_controls(focus_hint=self.btn_start)
        self.set_status(f"Recording stopped because of an error: {message}")
        self._bring_to_front()
        wx.MessageBox(f"Recording stopped because of an error.\n\n{message}\n\n"
                      "The audio recorded so far has been kept.", "Recording error",
                      wx.OK | wx.ICON_ERROR, self)
        if session is not None:
            self.offer_save(session)

    # ---------------------------------------------------------------- saving
    def _bring_to_front(self) -> None:
        """Make the main window the real foreground window.

        Needed when a global hotkey opens a dialog while another program is in
        front. NVDA testing showed that if only the dialog comes forward, Windows
        hands focus back to the other program when the dialog closes, while NVDA
        still announces this window: keys then go to the wrong program, silently.
        Raise()/SetForegroundWindow alone are often refused by Windows' foreground
        lock, so briefly attach to the foreground thread's input queue.
        """
        if self.IsIconized():
            self.Iconize(False)
        self.Show()
        self.Raise()
        hwnd = self.GetHandle()
        foreground = _user32.GetForegroundWindow()
        if foreground == hwnd:
            return
        fg_thread = _user32.GetWindowThreadProcessId(foreground, None)
        my_thread = ctypes.windll.kernel32.GetCurrentThreadId()
        attached = bool(fg_thread) and fg_thread != my_thread and \
            bool(_user32.AttachThreadInput(my_thread, fg_thread, True))
        try:
            _user32.BringWindowToTop(hwnd)
            _user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                _user32.AttachThreadInput(my_thread, fg_thread, False)

    def offer_save(self, session: Session, title: str = "Save recording") -> None:
        if session.folder in self.saving:
            return
        parts = session.scan()
        if not parts:
            session.delete()
            self.set_status("Nothing was recorded, so there is nothing to save.")
            return
        problems = convert.describe_problems(parts)
        if len(problems) == len(parts):  # it may only be locked or out of reach for now
            self._bring_to_front()
            self.set_status("The recording can't be read right now. It is still kept.")
            wx.MessageBox("The recording can't be read right now, so it can't be saved yet.\n\n"
                          + "\n".join(problems) + f"\n\n{KEPT}", title, wx.OK | wx.ICON_WARNING, self)
            return
        self._bring_to_front()
        focus_before = wx.Window.FindFocus()
        dlg = SaveDialog(self, started=session.started, duration=session.duration(), parts=len(parts),
                         problems=problems,
                         destination=self.settings.destination, default_format=self.settings.format,
                         formats=self.formats, missing_ffmpeg=self.ffmpeg is None, title=title)
        result = dlg.ShowModal()
        name, fmt, path = dlg.name, dlg.fmt, dlg.path
        dlg.Destroy()
        self._bring_to_front()  # keep keyboard focus here, not in the program behind
        # When a global hotkey opened the dialog, "focus before" can be the frame
        # itself; restoring that leaves Tab dead (NVDA-verified bug). Only restore
        # a real, visible control; otherwise pick one.
        if focus_before is not None and focus_before not in (self, self.panel) and focus_before.IsShown():
            focus_before.SetFocus()
        else:
            self._focus_fallback()
        # Windows may deliver a late activation after the dialog is gone; check again.
        wx.CallLater(300, self._check_focus_after_activate)
        if result == wx.ID_SAVE:
            self._start_save(session, Path(self.settings.destination), name, fmt, None)
        elif result == ID_SAVE_AS:
            self._start_save(session, path.parent, name, fmt, path)
        elif result == ID_DISCARD:
            self._discard(session, "Recording discarded.")
        else:
            self.set_status("Recording kept for later. Save it from the Recording menu, Save unsaved recordings.")

    def _discard(self, session: Session, done: str) -> None:
        """Delete a recording the user has just confirmed discarding, and say how it went."""
        result = session.delete()
        if result == "deleted":
            self.set_status(done)
            return
        if result == "kept":
            text = ("The recording couldn't be discarded because another program is using it. "
                    "It is still listed under Save unsaved recordings.")
        else:
            text = ("The recording was discarded, but some of its files are in use. "
                    "They will be deleted the next time the app starts.")
        self.set_status(text)
        wx.MessageBox(text, "Discard recording", wx.OK | wx.ICON_WARNING, self)

    def _start_save(self, session: Session, folder: Path, name: str, fmt: str, explicit: Path | None):
        if session.folder in self.saving:
            return
        self.saving.add(session.folder)
        count = len(session.scan())
        self.set_status(f"Saving {count} part{'s' if count > 1 else ''} as {fmt.upper()}...")

        def work():
            try:
                written = convert.save_session(session, folder, name, fmt, self.ffmpeg,
                                               explicit_first=explicit)
                # Every part was saved, reopened and checked: only now may the original go.
                wx.CallAfter(self._save_done, session, written, None, session.delete())
            except Exception as exc:
                wx.CallAfter(self._save_done, session, getattr(exc, "written", []), exc)

        threading.Thread(target=work, name="save", daemon=True).start()

    def _save_done(self, session: Session, written: list[Path], error: Exception | None,
                   cleanup: str = "deleted") -> None:
        self.saving.discard(session.folder)
        names = ", ".join(p.name for p in written)
        if error is not None:
            if written:
                self.set_status(f"Only part of the recording was saved: {names}. The original is still kept.")
                wx.MessageBox(f"Only part of the recording was saved.\n\nSaved: {names}.\n{error}\n\n{KEPT}",
                              "Save error", wx.OK | wx.ICON_ERROR, self)
                self.refresh_list(select=written[0])
                return
            self.set_status("Saving failed: " + str(error).replace("\n", " "))
            wx.MessageBox(f"Saving failed.\n\n{error}\n\n{KEPT}", "Save error", wx.OK | wx.ICON_ERROR, self)
            return
        rest = (" Some temporary files are in use and will be deleted the next time the app starts."
                if cleanup == "leftover" else "")
        self.set_status(f"Saved {names} in {written[0].parent}.{rest}")
        self.refresh_list(select=written[0])
        if cleanup == "kept":
            wx.MessageBox(f"The recording was saved: {names}.\n\nThe app's own copy couldn't be removed because "
                          "another program is using it, so the recording is still listed under Save unsaved "
                          "recordings. You can discard it there.", "Recording saved",
                          wx.OK | wx.ICON_INFORMATION, self)

    def unsaved_sessions(self) -> list[Session]:
        active = self.recorder.session.folder if self.recorder.session else None
        return [s for s in Session.find_all(self.sessions_root)
                if s.folder != active and s.folder not in self.saving]

    def save_pending(self) -> None:
        pending = self.unsaved_sessions()
        unreadable = Session.find_unreadable(self.sessions_root)
        if unreadable:
            self.set_status("Some unsaved recordings can't be opened. They are still kept.")
            wx.MessageBox("These unsaved recordings can't be opened, because their details file can't be read. "
                          "Nothing has been deleted.\n\n" + "\n".join(map(str, unreadable)),
                          "Save unsaved recordings", wx.OK | wx.ICON_WARNING, self)
        elif not pending:
            self.set_status("There are no unsaved recordings.")
            wx.MessageBox("There are no unsaved recordings.", "Save unsaved recordings",
                          wx.OK | wx.ICON_INFORMATION, self)
        for i, s in enumerate(pending, start=1):
            if not s.folder.exists():
                continue  # saved or discarded while an earlier one was being handled
            self.offer_save(s, title=f"Save unsaved recording {i} of {len(pending)}")

    def check_recovery(self) -> None:
        Session.empty_trash(self.sessions_root)
        if Session.find_unreadable(self.sessions_root):
            self.set_status("Some unsaved recordings can't be opened. They are still kept. "
                            "For details, use the Recording menu, Save unsaved recordings.")
        pending = self.unsaved_sessions()
        for s in pending:
            if s.folder in self.saving or not s.folder.exists():
                continue  # dealt with while an earlier question was open
            parts = s.scan()
            if not parts:
                s.delete()
                continue
            kind = "An interrupted recording" if s.state == "recording" else "An unsaved recording"
            problems = "".join(f"{p}\n" for p in convert.describe_problems(parts))
            msg = (f"{kind} from {s.started:%d %B %Y at %H:%M} was found: "
                   f"{len(parts)} part{'s' if len(parts) > 1 else ''}, "
                   f"{naming.spoken_duration(s.duration())}{' that can be read' if problems else ''}.\n{problems}\n"
                   "Recover it now? Choose Later to keep it for next time.")
            dlg = wx.MessageDialog(self, msg, "Recover recording",
                                   wx.YES_NO | wx.CANCEL | wx.ICON_QUESTION)
            dlg.SetYesNoCancelLabels("&Recover", "&Discard", "&Later")
            answer = dlg.ShowModal()
            dlg.Destroy()
            if answer == wx.ID_YES:
                self.offer_save(s, title="Save recovered recording")
            elif answer == wx.ID_NO:
                if wx.MessageBox("Discard this recording permanently? It can't be recovered.",
                                 "Discard recording", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
                                 self) == wx.YES:
                    self._discard(s, "Recovered recording discarded.")
            else:
                self.set_status("Unsaved recording kept. Save it from the Recording menu.")

    # ---------------------------------------------------------------- recordings list
    def refresh_list(self, select: Path | None = None) -> None:
        folder = Path(self.settings.destination)
        if select is None:
            current = self.selected()
            select = current.path if current else None
        self._list_generation += 1
        generation = self._list_generation

        def work():
            items = library.list_recordings(folder)
            library.fill_durations(items, convert.audio_duration)
            wx.CallAfter(self._populate, generation, items, select)

        threading.Thread(target=work, name="list", daemon=True).start()

    def _populate(self, generation: int, items: list[library.Recording], select: Path | None) -> None:
        if generation != self._list_generation or not self:
            return
        self.recordings = items
        self.list.DeleteAllItems()
        for i, r in enumerate(items):
            self.list.InsertItem(i, r.name)
            self.list.SetItem(i, 1, naming.clock_duration(r.duration))
            self.list.SetItem(i, 2, r.format)
            self.list.SetItem(i, 3, f"{r.modified:%Y-%m-%d %H:%M}")
        self.update_controls(focus_hint=self.list)
        if not items:
            return
        index = next((i for i, r in enumerate(items) if r.path == select), None)
        if index is None:
            index = min(self._pending_index, len(items) - 1)
        self._pending_index = 0
        self.list.Select(index)
        self.list.Focus(index)  # focused item only; keyboard focus stays where the user is

    def selected(self) -> library.Recording | None:
        i = self.list.GetFirstSelected()
        if 0 <= i < len(self.recordings):
            return self.recordings[i]
        return None

    def _need_selection(self) -> library.Recording | None:
        r = self.selected()
        if r is None:
            self.set_status("No recording selected. The recordings list is empty or nothing is selected.")
        return r

    def play_selected(self) -> None:
        r = self._need_selection()
        if r:
            try:
                library.play_with_default_app(r.path)
                self.set_status(f"Playing {r.path.name} in your default player.")
            except OSError as exc:
                wx.MessageBox(f"Couldn't play {r.path.name}.\n\n{exc}", "Play", wx.OK | wx.ICON_ERROR, self)

    def rename_selected(self) -> None:
        r = self._need_selection()
        if not r:
            return
        focus_before = wx.Window.FindFocus()
        value = r.name
        while True:
            with wx.TextEntryDialog(self, "New name (the extension is kept):", "Rename recording",
                                    value=value) as dlg:
                if dlg.ShowModal() != wx.ID_OK:
                    break
                value = dlg.GetValue()
            try:
                new_path = library.rename(r.path, value)
            except (ValueError, OSError) as exc:
                wx.MessageBox(str(exc), "Can't rename", wx.OK | wx.ICON_ERROR, self)
                continue
            self.set_status(f"Renamed to {new_path.name}.")
            self.refresh_list(select=new_path)
            break
        if focus_before:
            focus_before.SetFocus()

    def delete_selected(self) -> None:
        r = self._need_selection()
        if not r:
            return
        focus_before = wx.Window.FindFocus()
        if wx.MessageBox(f"Move {r.path.name} to the Recycle Bin?", "Delete recording",
                         wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self) == wx.YES:
            index = self.list.GetFirstSelected()
            try:
                library.move_to_recycle_bin(r.path)
            except OSError as exc:
                wx.MessageBox(str(exc), "Delete", wx.OK | wx.ICON_ERROR, self)
            else:
                self.set_status(f"{r.path.name} moved to the Recycle Bin.")
                self._pending_index = index  # select the next item after refresh
                self.refresh_list(select=Path("::none::"))
        if focus_before:
            focus_before.SetFocus()

    def open_folder_selected(self) -> None:
        r = self.selected()
        if r:
            library.open_containing_folder(r.path)
            self.set_status(f"Opened the folder containing {r.path.name}.")
        else:
            self.open_destination()

    def open_destination(self) -> None:
        folder = Path(self.settings.destination)
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(str(folder))
        self.set_status(f"Opened {folder}.")

    def copy_selected(self) -> None:
        r = self._need_selection()
        if not r:
            return
        if wx.TheClipboard.Open():
            wx.TheClipboard.SetData(wx.TextDataObject(str(r.path)))
            wx.TheClipboard.Close()
            self.set_status(f"Copied the path of {r.path.name}.")
        else:
            self.set_status("Couldn't open the clipboard.")

    def on_list_key(self, event: wx.KeyEvent) -> None:
        key = event.GetKeyCode()
        if key == wx.WXK_F2:
            self.rename_selected()
        elif key == wx.WXK_DELETE:
            self.delete_selected()
        elif key == ord("C") and event.ControlDown():
            self.copy_selected()
        else:
            event.Skip()

    def on_list_menu(self, event) -> None:
        if self.selected() is None:
            return
        menu = wx.Menu()
        entries = [("Pl&ay\tEnter", self.play_selected), ("Rena&me...\tF2", self.rename_selected),
                   ("&Delete...\tDelete", self.delete_selected),
                   ("&Open containing folder", self.open_folder_selected),
                   ("&Copy path\tCtrl+C", self.copy_selected)]
        for label, handler in entries:
            item = menu.Append(wx.ID_ANY, label)
            self.Bind(wx.EVT_MENU, lambda e, h=handler: h(), item)
        self.list.PopupMenu(menu)
        menu.Destroy()

    # ---------------------------------------------------------------- settings / help
    def on_settings(self) -> None:
        try:
            mics, speakers = list_microphones(), list_speakers()
        except Exception:
            mics, speakers = [], []
        focus_before = wx.Window.FindFocus()
        dlg = SettingsDialog(self, self.settings, formats=self.formats, microphones=mics,
                             speakers=speakers, try_hotkeys=self.try_hotkeys)
        if dlg.ShowModal() == wx.ID_OK and dlg.result is not None:
            old_dest = self.settings.destination
            self.settings = dlg.result
            settings_mod.save(self.settings)
            self._apply_cue_settings()
            self._update_menu_labels()
            self.update_controls()  # e.g. the Choose app menu item depends on the source
            note = " Source and device changes apply to the next recording." if self.recorder.state != "idle" else ""
            self.set_status("Settings saved." + note)
            if self.settings.destination != old_dest:
                self.refresh_list()
        dlg.Destroy()
        if focus_before:
            focus_before.SetFocus()

    def shortcuts_text(self) -> str:
        lines = ["Global hotkeys (work from any program):"]
        for a in active_actions():
            lines.append(f"  {hotkeys.ACTION_LABELS[a]}: {self.settings.hotkeys.get(a, '')}")
        lines += ["", "In the recordings list:", "  Enter: play", "  F2: rename",
                  "  Delete: move to Recycle Bin", "  Ctrl+C: copy path",
                  "  Applications key or Shift+F10: actions menu",
                  "", "Anywhere in the window:", "  F5: refresh the recordings list",
                  "  NVDA+Shift+End (laptop) or NVDA+End (desktop): read the status bar"]
        return "\n".join(lines)

    def show_shortcuts(self) -> None:
        dlg = wx.Dialog(self, title="Keyboard shortcuts")
        label = wx.StaticText(dlg, label="&Shortcuts:")
        text = wx.TextCtrl(dlg, value=self.shortcuts_text(), size=(460, 260),
                           style=wx.TE_MULTILINE | wx.TE_READONLY)
        close = wx.Button(dlg, wx.ID_CANCEL, "&Close")
        s = wx.BoxSizer(wx.VERTICAL)
        _ = [s.Add(label, 0, wx.ALL, 8), s.Add(text, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 8),
             s.Add(close, 0, wx.ALIGN_RIGHT | wx.ALL, 8)]
        dlg.SetSizerAndFit(s)
        text.SetFocus()
        dlg.ShowModal()
        dlg.Destroy()

    def show_about(self) -> None:
        wx.MessageBox(f"{APP_TITLE} {__version__}\nAudio recorder built for keyboard and screen reader use.\n"
                      "Sound cues were created with ElevenLabs during development.",
                      "About", wx.OK | wx.ICON_INFORMATION, self)

    # ---------------------------------------------------------------- updates
    def _tell(self, text: str, icon: int = wx.ICON_INFORMATION) -> None:
        wx.MessageBox(text, APP_TITLE, wx.OK | icon, self)

    def _other_window_open(self) -> bool:
        return any(w is not self and w.IsShown() for w in wx.GetTopLevelWindows())

    def _busy(self) -> bool:
        return self.recorder.state != "idle" or bool(self.saving)

    def auto_check_updates(self) -> None:
        """The start-up check: at most once a day, and only if the setting is on."""
        if not self.settings.check_updates or not updater.check_due(self.settings.last_update_check):
            return
        if self._other_window_open():  # e.g. the recovery question: try again shortly
            wx.CallLater(5000, self.auto_check_updates)
            return
        self.check_for_updates(manual=False)

    def check_for_updates(self, manual: bool) -> None:
        if self._update_busy:
            if manual:
                self.set_status("Already checking for updates.")
            return
        self._update_busy = True
        if manual:
            self.set_status("Checking for updates...")

        def work():
            try:
                release, error = updater.fetch_latest(), None
            except updater.UpdateError as exc:
                release, error = None, exc
            except Exception as exc:  # anything else must still end the check
                release, error = None, updater.UpdateError(f"Something unexpected went wrong. ({exc})")
            wx.CallAfter(self._update_checked, release, error, manual)
        threading.Thread(target=work, name="update-check", daemon=True).start()

    def _update_checked(self, release, error, manual: bool) -> None:
        self._update_busy = False
        if error is not None:
            if manual:
                self.set_status("Couldn't check for updates.")
                self._tell(f"Couldn't check for updates. {error}", wx.ICON_WARNING)
            return
        self.settings.last_update_check = dt.date.today().isoformat()
        settings_mod.save(self.settings)
        if not updater.is_newer(release.version, __version__):
            if manual:
                self.set_status("No update available.")
                self._tell(f"You have the latest version, {__version__}.")
            return
        later = (f"Version {release.version} is available. To install it, use Help, Check for updates "
                 "when you've finished recording.")
        if self._busy():
            self.set_status(later)
            if manual:
                self._tell(later)
            return
        if not manual and self._other_window_open():
            self.set_status(later.replace("when you've finished recording", "when you're ready"))
            return
        self.offer_update(release)

    def offer_update(self, release) -> None:
        focus_before = wx.Window.FindFocus()
        dlg = UpdateDialog(self, release, current=__version__, can_install=updater.can_install())
        answer = dlg.ShowModal()
        dlg.Destroy()
        if answer == ID_INSTALL:
            self.install_update(release)
            return
        if answer == ID_OPEN_PAGE:
            webbrowser.open(release.page_url)
            self.set_status("Opened the download page in your browser.")
        else:
            self.set_status("Update postponed. Use Help, Check for updates when you're ready.")
        if focus_before:
            focus_before.SetFocus()

    def install_update(self, release) -> None:
        if self._busy():
            self._tell("Finish recording and saving first, then check for updates again.")
            return
        self._install_cancel.clear()
        # The generic dialog, made of ordinary controls. The native one runs on its own
        # thread and hung or crashed the app when it closed straight after.
        self._progress = wx.GenericProgressDialog("Updating " + APP_TITLE, "Downloading the update...", maximum=100,
                                           parent=self, style=wx.PD_APP_MODAL | wx.PD_CAN_ABORT)
        self.set_status("Downloading the update...")
        last = [-1]

        def progress(percent: int) -> None:
            if percent != last[0]:
                last[0] = percent
                wx.CallAfter(self._install_progress, percent)

        def work():
            new_app, error = None, None
            try:
                new_app = updater.prepare_update(release, updater.staging_dir(), progress=progress,
                                                 cancelled=self._install_cancel.is_set)
            except updater.UpdateCancelled:
                error = ""
            except updater.UpdateError as exc:
                error = str(exc)
            except OSError as exc:
                error = f"The app folder can't be changed, so the update wasn't installed. ({exc})"
            except Exception as exc:  # anything else must still close the progress window
                error = f"Something unexpected went wrong. ({exc})"
            wx.CallAfter(self._install_done, new_app, error)
        threading.Thread(target=work, name="update-download", daemon=True).start()

    def _install_progress(self, percent: int) -> None:
        if self._progress is None:
            return
        # Never send the maximum: at 100 the dialog waits for a Close press and
        # everything behind it stalls. 100 means downloaded; checking comes next.
        text = (f"Downloading the update, {percent} percent." if percent < 100
                else "Checking the download and unpacking it...")
        keep_going, _ = self._progress.Update(min(percent, 99), text)
        if not keep_going:
            self._install_cancel.set()

    def _install_done(self, new_app, error) -> None:
        if self._progress is not None:
            self._progress.Destroy()
            self._progress = None
        if error == "":
            self.set_status("Update cancelled.")
            return
        if error:
            self.set_status("The update wasn't installed.")
            self._tell(f"The update wasn't installed. {error}", wx.ICON_WARNING)
            return
        if self._busy():  # the hotkeys still work during the download
            shutil.rmtree(updater.staging_dir(), ignore_errors=True)
            self.set_status("The update wasn't installed because a recording started. "
                            "Use Help, Check for updates when you've finished recording.")
            return
        try:
            updater.launch_swap(new_app)
        except OSError as exc:
            self._tell(f"The update wasn't installed. ({exc})", wx.ICON_WARNING)
            return
        self.set_status("Installing the update. The app will start again in a few seconds.")
        wx.CallAfter(self.Close)

    # ---------------------------------------------------------------- shutdown
    def on_close(self, event: wx.CloseEvent) -> None:
        if self.saving and event.CanVeto():
            wx.MessageBox("A recording is still being saved. Please wait until the status bar says it's saved.",
                          APP_TITLE, wx.OK | wx.ICON_INFORMATION, self)
            event.Veto()
            return
        if self.recorder.state != "idle" and event.CanVeto():
            answer = wx.MessageBox("A recording is in progress. Stop it and exit?\n\n"
                                   "The recording is kept and offered for saving next time you start the app.",
                                   APP_TITLE, wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION, self)
            if answer != wx.YES:
                event.Veto()
                return
        if self.recorder.state != "idle":
            self.recorder.stop()
        self.app_watch.Stop()
        self.unregister_hotkeys()
        self.cues.close()
        self._list_generation += 1
        self.Destroy()


def main() -> int:
    app = wx.App(False)
    checker = wx.SingleInstanceChecker(f"RecordAnywhere-{wx.GetUserId()}")
    if checker.IsAnotherRunning():
        wx.MessageBox(f"{APP_TITLE} is already running.", APP_TITLE, wx.OK | wx.ICON_INFORMATION)
        return 1
    settings = settings_mod.load()
    frame = MainFrame(settings)
    frame.Show()
    if "--updated" in sys.argv[1:]:
        if updater.can_install():
            updater.finish_update()
        wx.CallAfter(frame._tell, f"{APP_TITLE} was updated to version {__version__}.")
    elif "--update-failed" in sys.argv[1:]:
        wx.CallAfter(frame._tell, "The update couldn't be installed, so the previous version was kept. "
                     "You can try again from Help, Check for updates.", wx.ICON_WARNING)
    else:
        wx.CallLater(3000, frame.auto_check_updates)
    wx.CallAfter(frame.check_recovery)
    app.MainLoop()
    del checker
    return 0
