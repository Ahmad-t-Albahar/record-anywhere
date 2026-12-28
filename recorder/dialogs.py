"""Save and Settings dialogs.

Accessibility rules followed (see the accessible-app-developer skill):
  * each wx.StaticText label is created immediately before its control;
  * no SetName() on native controls;
  * real wx.ID_CANCEL buttons so Escape works; SetDefault() on the primary action;
  * errors are shown in a message box and focus moves to the field at fault.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

import wx

from . import hotkeys, naming
from .features import ELAPSED_TIME, active_actions
from .audio import Device
from .settings import APP_SOURCES, FORMAT_LABELS, SOURCE_LABELS, Settings, available_sources

ID_SAVE_AS = wx.NewIdRef()
ID_DISCARD = wx.NewIdRef()
ID_INSTALL = wx.NewIdRef()
ID_OPEN_PAGE = wx.NewIdRef()


def _row(sizer: wx.Sizer, label: wx.Window, control: wx.Window, proportion: int = 0) -> None:
    sizer.Add(label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
    sizer.Add(control, proportion, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)


def _radio_box(parent: wx.Window, label: str, choices: list[str], selection: int) -> wx.RadioBox:
    """A vertical group of native radio buttons; the box label names the group."""
    box = wx.RadioBox(parent, label=label, choices=choices, majorDimension=1, style=wx.RA_SPECIFY_COLS)
    box.SetSelection(selection)
    return box


class SaveDialog(wx.Dialog):
    """Ask what to do with a finished recording.

    After ShowModal():
      wx.ID_SAVE   -> self.name, self.fmt (save to the default folder)
      ID_SAVE_AS   -> self.path, self.fmt (user picked a location)
      ID_DISCARD   -> user confirmed discarding
      wx.ID_CANCEL -> decide later (the recording stays in the unsaved list)
    """

    def __init__(self, parent, *, started, duration: float, parts: int,
                 destination: str, default_format: str, formats: list[str],
                 missing_ffmpeg: bool, title: str = "Save recording", problems: list[str] | None = None):
        super().__init__(parent, title=title)
        self.formats = formats
        self.parts = parts
        self.destination = destination
        self.name = ""
        self.fmt = ""
        self.path: Path | None = None

        details = []
        if problems:
            details = [*problems, "Only the parts that can be read are saved now, and the original recording is kept."]
        details += [
            f"Length: {naming.spoken_duration(duration)}.",
            f"Parts: {parts}." + (" Each part is saved as its own numbered file." if parts > 1 else ""),
            f"Started: {started:%d %B %Y at %H:%M}.",
            f"Save puts the file{'s' if parts > 1 else ''} in: {destination}",
            "Save as lets you choose another location now.",
            "Decide later (Escape) keeps the recording; you can save it from the Recording menu.",
        ]
        if missing_ffmpeg:
            details.append("M4A and Opus are not listed because ffmpeg wasn't found.")

        sizer = wx.BoxSizer(wx.VERTICAL)
        # Label created immediately before each control: that is its accessible name.
        details_label = wx.StaticText(self, label="Recording &details:")
        self.details = wx.TextCtrl(self, value="\n".join(details), size=(460, 120),
                                   style=wx.TE_MULTILINE | wx.TE_READONLY)
        _row(sizer, details_label, self.details, 1)

        name_label = wx.StaticText(self, label="File &name:")
        self.name_ctrl = wx.TextCtrl(self, value=naming.default_name(started))
        _row(sizer, name_label, self.name_ctrl)

        # Radio buttons, not a dropdown: in NVDA testing, choosing in an opened
        # dropdown (Alt+Down, arrows, Enter) kept the old value. Radio buttons
        # select on arrow and have nothing to open or close.
        self.fmt_ctrl = _radio_box(self, "&Format", [FORMAT_LABELS[f] for f in formats],
                                   formats.index(default_format) if default_format in formats else 0)
        sizer.Add(self.fmt_ctrl, 0, wx.EXPAND | wx.ALL, 8)

        buttons = wx.BoxSizer(wx.HORIZONTAL)
        save = wx.Button(self, wx.ID_SAVE, "&Save")
        save_as = wx.Button(self, ID_SAVE_AS, "Save &as...")
        discard = wx.Button(self, ID_DISCARD, "Dis&card...")  # Alt+D belongs to Recording details
        later = wx.Button(self, wx.ID_CANCEL, "Decide &later")
        for b in (save, save_as, discard, later):
            buttons.Add(b, 0, wx.ALL, 4)
        sizer.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 4)
        save.SetDefault()

        save.Bind(wx.EVT_BUTTON, self.on_save)
        save_as.Bind(wx.EVT_BUTTON, self.on_save_as)
        discard.Bind(wx.EVT_BUTTON, self.on_discard)

        self.SetSizerAndFit(sizer)
        self.CentreOnParent()
        self.name_ctrl.SetFocus()
        self.name_ctrl.SelectAll()

    def _selected_format(self) -> str:
        return self.formats[max(self.fmt_ctrl.GetSelection(), 0)]

    def _valid_name(self) -> str | None:
        name = self.name_ctrl.GetValue().strip()
        problem = naming.validate_name(name)
        if problem:
            wx.MessageBox(problem, "Can't use this name", wx.OK | wx.ICON_ERROR, self)
            self.name_ctrl.SetFocus()
            self.name_ctrl.SelectAll()
            return None
        return name

    def on_save(self, event):
        name = self._valid_name()
        if name is None:
            return
        self.name, self.fmt = name, self._selected_format()
        self.EndModal(wx.ID_SAVE)

    def on_save_as(self, event):
        name = self._valid_name()
        if name is None:
            return
        fmt = self._selected_format()
        if self.parts > 1:
            message = f"Choose a folder and base name for the {self.parts} parts"
        else:
            message = "Save recording as"
        start_dir = self.destination if Path(self.destination).is_dir() else str(Path.home())
        with wx.FileDialog(self, message, defaultDir=start_dir, defaultFile=f"{name}.{fmt}",
                           wildcard=f"{FORMAT_LABELS[fmt]} (*.{fmt})|*.{fmt}",
                           style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return  # focus returns to the Save as button
            path = Path(dlg.GetPath())
        if path.suffix.lower() != f".{fmt}":
            path = path.with_name(path.name + f".{fmt}")
        self.path, self.fmt, self.name = path, fmt, path.stem
        self.EndModal(ID_SAVE_AS)

    def on_discard(self, event):
        answer = wx.MessageBox(
            "Discard this recording? It will be deleted permanently and can't be recovered.",
            "Discard recording", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self)
        if answer == wx.YES:
            self.EndModal(ID_DISCARD)


def _keep_saved(devices: list[Device], saved_ids: list[str]) -> list[Device]:
    known = {d.id for d in devices}
    extra = []
    for device_id in saved_ids:
        if device_id and device_id not in known:
            known.add(device_id)
            extra.append(Device(device_id, "Saved device, not connected now"))
    return devices + extra


class SettingsDialog(wx.Dialog):
    """Edit settings. try_hotkeys(new) is called on OK; it registers the keys with
    Windows and returns {action: error} for any that another program owns."""

    def __init__(self, parent, settings: Settings, *, formats: list[str],
                 microphones: list[Device], speakers: list[Device],
                 try_hotkeys: Callable[[dict], dict], sources: list[str] | None = None,
                 list_apps: Callable[[], list] | None = None):
        super().__init__(parent, title="Settings")
        self.settings = settings
        self.sources = sources or available_sources()
        self.list_apps = list_apps
        self.app_exe, self.app_name = settings.app_exe, settings.app_name
        self.formats = formats
        # A saved device that isn't connected now stays in the list, so OK doesn't silently lose it.
        microphones = self.microphones = _keep_saved(microphones, [settings.mic_device])
        speakers = self.speakers = _keep_saved(speakers, [settings.loopback_device, settings.cue_device])
        self.try_hotkeys = try_hotkeys
        self.result: Settings | None = None

        # Two columns to fit the screen. Tab order is creation order, so it still
        # runs down the left column and then down the right one.
        sizer = wx.BoxSizer(wx.VERTICAL)
        columns = wx.BoxSizer(wx.HORIZONTAL)
        left, right = wx.BoxSizer(wx.VERTICAL), wx.BoxSizer(wx.VERTICAL)
        columns.Add(left, 1, wx.EXPAND)
        columns.Add(right, 1, wx.EXPAND)
        sizer.Add(columns, 1, wx.EXPAND)
        col = left

        folder_label = wx.StaticText(self, label="Default save &folder:")
        self.folder = wx.TextCtrl(self, value=settings.destination, size=(420, -1))
        _row(col, folder_label, self.folder)
        browse = wx.Button(self, label="&Browse for folder...")
        col.Add(browse, 0, wx.LEFT | wx.BOTTOM, 8)
        browse.Bind(wx.EVT_BUTTON, self.on_browse)

        self.fmt = _radio_box(self, "Default f&ormat", [FORMAT_LABELS[f] for f in formats],
                              formats.index(settings.format) if settings.format in formats else 0)
        col.Add(self.fmt, 0, wx.EXPAND | wx.ALL, 8)

        self.source = _radio_box(self, "&Source", [SOURCE_LABELS[s] for s in self.sources],
                                 self.sources.index(settings.source) if settings.source in self.sources else 0)
        col.Add(self.source, 0, wx.EXPAND | wx.ALL, 8)

        # Only used by the "One app's sound" sources. The choice is remembered by
        # program name; if the app isn't running at Start, the app list opens.
        # The current app is part of the button's name: a separate read-only field
        # wasn't a Tab stop, and NVDA only read it when the dialog opened (NVDA-verified).
        # It is shown only while a one-app source is selected, so an app can't be
        # chosen for a source that doesn't use it (the NVDA session showed that was
        # confusing). Focus stays on the radio button when it appears or disappears,
        # and it comes straight after the Source group in Tab order.
        self.choose_app = wx.Button(self, label=self._choose_label())
        col.Add(self.choose_app, 0, wx.LEFT | wx.BOTTOM, 8)
        self.choose_app.Bind(wx.EVT_BUTTON, self.on_choose_app)
        self.source.Bind(wx.EVT_RADIOBOX, lambda e: self._update_app_visibility())
        self.choose_app.Show(self.selected_source() in APP_SOURCES)

        col = right

        mic_label = wx.StaticText(self, label="&Microphone:")
        self.mic = wx.Choice(self, choices=["System default microphone"] + [d.name for d in microphones])
        self.mic.SetSelection(self._index(microphones, settings.mic_device))
        _row(col, mic_label, self.mic)

        loop_label = wx.StaticText(self, label="Computer sound &device to record:")
        self.loop = wx.Choice(self, choices=["System default speakers"] + [d.name for d in speakers])
        self.loop.SetSelection(self._index(speakers, settings.loopback_device))
        _row(col, loop_label, self.loop)

        self.play_cues = wx.CheckBox(self, label="&Play sound cues")
        self.play_cues.SetValue(settings.play_cues)
        col.Add(self.play_cues, 0, wx.ALL, 8)

        cue_text = "Sound c&ue and speech device:" if ELAPSED_TIME else "Sound c&ue device:"
        cue_label = wx.StaticText(self, label=cue_text)
        self.cue = wx.Choice(self, choices=["System default speakers"] + [d.name for d in speakers])
        self.cue.SetSelection(self._index(speakers, settings.cue_device))
        _row(col, cue_label, self.cue)

        self.speak_time: wx.CheckBox | None = None
        if ELAPSED_TIME:  # switched off in features.py; its saved value is kept
            self.speak_time = wx.CheckBox(self, label="Speak elapsed &time with Windows speech")
            self.speak_time.SetValue(settings.speak_time)
            col.Add(self.speak_time, 0, wx.ALL, 8)

        self.hotkey_fields: dict[str, wx.TextCtrl] = {}
        for action in active_actions():
            label = wx.StaticText(self, label=f"{hotkeys.ACTION_LABELS[action]} hotkey:")
            field = wx.TextCtrl(self, value=settings.hotkeys.get(action, ""))
            _row(col, label, field)
            self.hotkey_fields[action] = field
        restore = wx.Button(self, label="&Restore default hotkeys")
        col.Add(restore, 0, wx.LEFT | wx.BOTTOM, 8)
        restore.Bind(wx.EVT_BUTTON, self.on_restore)

        self.check_updates = wx.CheckBox(self, label="&Check for updates when the app starts")
        self.check_updates.SetValue(settings.check_updates)
        col.Add(self.check_updates, 0, wx.ALL, 8)

        buttons = self.CreateStdDialogButtonSizer(wx.OK | wx.CANCEL)
        sizer.Add(buttons, 0, wx.EXPAND | wx.ALL, 8)
        self.Bind(wx.EVT_BUTTON, self.on_ok, id=wx.ID_OK)

        self.SetSizerAndFit(sizer)
        self.CentreOnParent()
        self.folder.SetFocus()

    @staticmethod
    def _index(devices: list[Device], device_id: str) -> int:
        for i, d in enumerate(devices, start=1):
            if d.id == device_id:
                return i
        return 0

    @staticmethod
    def _device_id(devices: list[Device], choice: wx.Choice) -> str:
        i = choice.GetSelection()
        return devices[i - 1].id if i > 0 else ""

    def on_browse(self, event):
        with wx.DirDialog(self, "Choose the default save folder", defaultPath=self.folder.GetValue(),
                          style=wx.DD_DEFAULT_STYLE) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                self.folder.SetValue(dlg.GetPath())
        self.folder.SetFocus()

    def _choose_label(self) -> str:
        current = self.app_name or "none chosen"
        return f"C&hoose app to record (currently {current})..."

    def on_choose_app(self, event):
        dlg = AppPickerDialog(self, current_exe=self.app_exe, list_apps=self.list_apps)
        chosen = dlg.chosen if dlg.ShowModal() == wx.ID_OK else None
        dlg.Destroy()
        if chosen is not None:
            self.app_exe, self.app_name = chosen.exe, chosen.name
            # Update the name before focus returns, so NVDA reads the new one.
            self.choose_app.SetLabel(self._choose_label())
            self.Layout()
            self.Fit()
        self.choose_app.SetFocus()

    def selected_source(self) -> str:
        return self.sources[max(self.source.GetSelection(), 0)]

    def _update_app_visibility(self) -> None:
        show = self.selected_source() in APP_SOURCES
        if self.choose_app.IsShown() != show:
            if not show and wx.Window.FindFocus() is self.choose_app:
                self.source.SetFocus()  # never hide the focused control
            self.choose_app.Show(show)
            self.Layout()
            self.Fit()

    def on_restore(self, event):
        for action, field in self.hotkey_fields.items():
            field.SetValue(hotkeys.DEFAULT_HOTKEYS[action])
        wx.MessageBox("Default hotkeys restored. Press OK in Settings to apply them.",
                      "Hotkeys", wx.OK | wx.ICON_INFORMATION, self)

    def _fail(self, message: str, field: wx.Window) -> None:
        wx.MessageBox(message, "Check settings", wx.OK | wx.ICON_ERROR, self)
        field.SetFocus()
        if isinstance(field, wx.TextCtrl):
            field.SelectAll()

    def on_ok(self, event):
        folder = self.folder.GetValue().strip()
        if not folder:
            return self._fail("Enter a default save folder.", self.folder)
        try:
            Path(folder).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return self._fail(f"Can't use that folder: {exc}", self.folder)

        texts = {a: f.GetValue().strip() for a, f in self.hotkey_fields.items()}
        errors = hotkeys.check_all(texts, active_actions())
        if errors:
            first = next(a for a in hotkeys.ACTIONS if a in errors)
            return self._fail("\n".join(errors[a] for a in hotkeys.ACTIONS if a in errors),
                              self.hotkey_fields[first])
        canonical = {a: str(hotkeys.parse(t)) for a, t in texts.items()}
        refused = self.try_hotkeys(canonical)
        if refused:
            first = next(a for a in hotkeys.ACTIONS if a in refused)
            return self._fail("\n".join(refused[a] for a in hotkeys.ACTIONS if a in refused),
                              self.hotkey_fields[first])

        s = Settings(**{**vars(self.settings)})
        s.destination = folder
        s.format = self.formats[max(self.fmt.GetSelection(), 0)]
        s.source = self.selected_source()
        s.app_exe, s.app_name = self.app_exe, self.app_name
        s.mic_device = self._device_id(self.microphones, self.mic)
        s.loopback_device = self._device_id(self.speakers, self.loop)
        s.cue_device = self._device_id(self.speakers, self.cue)
        s.play_cues = self.play_cues.GetValue()
        s.check_updates = self.check_updates.GetValue()
        if self.speak_time is not None:
            s.speak_time = self.speak_time.GetValue()
        # Keep saved keys for switched-off actions so they come back unchanged.
        s.hotkeys = {**self.settings.hotkeys, **canonical}
        self.result = s
        self.EndModal(wx.ID_OK)


class AppPickerDialog(wx.Dialog):
    """Choose the app whose sound to record.

    A native list box (not a dropdown, which misbehaved when opened in NVDA testing).
    Apps that are playing sound right now come first and say so. After OK,
    self.chosen is the AudioApp picked.
    """

    def __init__(self, parent, *, current_exe: str = "", list_apps: Callable[[], list] | None = None,
                 title: str = "Choose app to record"):
        super().__init__(parent, title=title)
        if list_apps is None:
            from .winaudio import list_audio_apps as list_apps
        self.list_apps = list_apps
        self.apps: list = []
        self.chosen = None

        sizer = wx.BoxSizer(wx.VERTICAL)
        help_label = wx.StaticText(self, label="&Help:")
        self.help_text = (
            "Only apps that have played sound since they started are listed. Apps playing sound now come "
            "first. If an app is missing, start playback in it, then press Refresh. "
            "Recording includes the sound of any windows or helper programs the app opens.")
        self.help = wx.TextCtrl(self, size=(440, 90), style=wx.TE_MULTILINE | wx.TE_READONLY,
                                value=self.help_text)
        _row(sizer, help_label, self.help)

        list_label = wx.StaticText(self, label="Apps &using sound:")
        self.listbox = wx.ListBox(self, size=(440, 160), style=wx.LB_SINGLE)
        _row(sizer, list_label, self.listbox, 1)

        refresh = wx.Button(self, label="&Refresh list")
        sizer.Add(refresh, 0, wx.LEFT | wx.BOTTOM, 8)
        refresh.Bind(wx.EVT_BUTTON, self.on_refresh)

        buttons = self.CreateStdDialogButtonSizer(wx.OK | wx.CANCEL)
        sizer.Add(buttons, 0, wx.EXPAND | wx.ALL, 8)
        self.Bind(wx.EVT_BUTTON, self.on_ok, id=wx.ID_OK)
        self.listbox.Bind(wx.EVT_LISTBOX_DCLICK, self.on_ok)  # Enter or double-click chooses

        self.SetSizerAndFit(sizer)
        self.CentreOnParent()
        self.populate(select_exe=current_exe)
        (self.listbox if self.apps else refresh).SetFocus()

    @staticmethod
    def describe(app) -> str:
        return f"{app.name}, playing now" if app.playing else app.name

    def populate(self, select_exe: str = "") -> None:
        try:
            self.apps = list(self.list_apps())
        except Exception as exc:  # COM or permission problems: say so, don't crash
            self.apps = []
            self.help.SetValue(f"Couldn't list apps using sound: {exc}")
        self.listbox.Set([self.describe(a) for a in self.apps])
        if self.apps:
            index = next((i for i, a in enumerate(self.apps) if a.exe.lower() == select_exe.lower()), 0)
            self.listbox.SetSelection(index)

    def on_refresh(self, event):
        current = self.listbox.GetSelection()
        exe = self.apps[current].exe if 0 <= current < len(self.apps) else ""
        self.populate(select_exe=exe)
        count = len(self.apps)
        if count:
            message = f"{count} app{'s' if count != 1 else ''} using sound."
        else:
            message = "No apps are using sound. Start playback in the app, then press Refresh."
        top = self.GetParent().GetTopLevelParent() if self.GetParent() else None
        if top is not None and hasattr(top, "set_status"):
            top.set_status(message)
        # Result goes in the help box (reachable with Shift+Tab); focus stays on Refresh.
        self.help.SetValue(self.help_text + " " + message)

    def on_ok(self, event):
        index = self.listbox.GetSelection()
        if not (0 <= index < len(self.apps)):
            wx.MessageBox("Choose an app from the list first. If it isn't there, start playback in it and "
                          "press Refresh.", "Choose app", wx.OK | wx.ICON_INFORMATION, self)
            self.listbox.SetFocus()
            return
        self.chosen = self.apps[index]
        self.EndModal(wx.ID_OK)


class UpdateDialog(wx.Dialog):
    """Offers a new version. ShowModal returns ID_INSTALL, ID_OPEN_PAGE or wx.ID_CANCEL (Later)."""

    def __init__(self, parent, release, *, current: str, can_install: bool):
        super().__init__(parent, title="Update available")
        sizer = wx.BoxSizer(wx.VERTICAL)
        intro = wx.StaticText(self, label=f"Version {release.version} is available. You have version {current}.")
        sizer.Add(intro, 0, wx.ALL, 8)
        notes_label = wx.StaticText(self, label="&What's new:")
        self.notes = wx.TextCtrl(self, value=release.notes or "No notes for this version.", size=(460, 180),
                                 style=wx.TE_MULTILINE | wx.TE_READONLY)
        _row(sizer, notes_label, self.notes, 1)
        if can_install:
            self.primary = wx.Button(self, ID_INSTALL, "&Install now")
        else:
            # Running from source: the packaged app can't be swapped in here.
            self.primary = wx.Button(self, ID_OPEN_PAGE, "&Open download page")
        later = wx.Button(self, wx.ID_CANCEL, "&Later")
        self.primary.SetDefault()
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.Add(self.primary, 0, wx.RIGHT, 8)
        buttons.Add(later, 0)
        sizer.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        self.primary.Bind(wx.EVT_BUTTON, lambda e: self.EndModal(self.primary.GetId()))
        self.SetSizerAndFit(sizer)
        self.CentreOnParent()
        self.primary.SetFocus()
