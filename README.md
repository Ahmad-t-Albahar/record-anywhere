# Record Anywhere

Record Anywhere is an audio recorder for Windows built for keyboard and screen reader use (tested with NVDA 2026.3). wxPython (Phoenix) GUI with native controls only.

## Features

- Global hotkeys that work from any program. Defaults:
  - Ctrl+Alt+Shift+R: start recording
  - Ctrl+Alt+Shift+P: pause or resume
  - Ctrl+Alt+Shift+S: stop (opens the save dialog)
  - Ctrl+Alt+Shift+N: split into a new part
  - Ctrl+Alt+Shift+T: report elapsed time. **Switched off for now** while the feature is redesigned.
    The code is kept; set `ELAPSED_TIME = True` in `recorder/features.py` to bring back the button,
    menu item, hotkey, time cue and its Settings fields.
- Tape-recorder sound cues for start, pause, resume, stop and split (plus time, when switched on). They're kept out of the recording: capture skips the cue's length after start and resume, and splits leave a short gap when the cue would play on the device being recorded.
- Sources: microphone, computer sound (WASAPI loopback) or both mixed, with device selection.
- **One app's sound** (optionally mixed with the microphone): records only the app you choose, plus any helper
  programs it starts, using Windows' per-app capture (Windows 10 version 2004 or later; no extra packages).
  - Choose the app in Settings (Choose app) or from Recording, Choose app to record. The list shows apps that have
    used sound, with those playing now first; press Refresh if one is missing.
  - The choice is remembered by program name. If that program isn't running when you press Start, the list opens.
  - The recorder's own sound cues, NVDA speech and other apps are not recorded in this mode.
  - If the app closes while recording, the status bar says so and the recording continues (silently) until you stop.
  - Several running copies of the same program appear as one entry.
- Split into numbered parts ("Name part 1", "Name part 2").
- Crash-safe: audio goes straight to disk as raw PCM. After a crash, the next start offers to recover it.
- The original stays until it's safe: it's deleted only when every part has been saved, reopened and checked, or when you confirm Discard. WAV and FLAC are compared sample by sample; for the other formats the length is checked. If a part can't be read or saved, the app says which, saves the rest and keeps the original so you can try again.
- Save dialog: name pre-filled with date and time, then format (WAV, FLAC, MP3, OGG, plus M4A and Opus when ffmpeg is on PATH). Choose Save, Save as, Discard (with confirmation) or Decide later.
- Recordings list (native report list): Enter plays, F2 renames, Delete moves to the Recycle Bin, Ctrl+C copies the path, and the Applications key opens an actions menu.
- Only the buttons that can act are shown. When a button disappears, focus moves to its replacement.
- State is in the status bar: NVDA+Shift+End (laptop layout) or NVDA+End (desktop layout).
- Settings are saved in `%APPDATA%\RecordAnywhere\settings.json`. Unsaved and interrupted sessions live in `%APPDATA%\RecordAnywhere\sessions`. Settings from the old `AccessibleRecorder` folder are moved there on first start.

## Download

Get `RecordAnywhere-windows-x64.zip` from the Releases page, unzip it anywhere and run `RecordAnywhere.exe`. No installation or Python needed. Windows 10 or 11, 64-bit.

## Updates

- Help, Check for updates looks for a newer release on GitHub. It says when you're up to date, or shows what's new with Install now and Later.
- The app also checks by itself when it starts, at most once a day. Turn this off in Settings with "Check for updates when the app starts". With no internet connection, the automatic check stays silent.
- Install now downloads the new version, checks it against the release's checksum file, then restarts the app. Your settings and recordings are kept. If the new version can't start, the old one is put back.
- Updates never happen while you're recording or a recording is being saved.
- When running from source, the update dialog offers the download page instead of installing.

## Run from source

Requirements: Python 3.15 and the packages in `requirements.txt` (`pip install -r requirements.txt`). ffmpeg on PATH is optional, for M4A and Opus.

```
python -m recorder
```

Or double-click `run.pyw` for no console window.

## Tests

```
python -m pytest -q tests
```

- Recording preservation tests: blocked, missing and unlisted parts, failed and shortened saves, restarts, discards and failed clean-up, through the app's own save and recovery code with made-up audio.
- Unit tests: hotkeys, naming, settings, sessions and crash recovery, the capture engine with fake devices, mixing, conversion to every format, the library and the cue rules.
- MSAA tests: accessible names, roles and tab order of every window, unique Alt shortcuts, radio-button arrow keys, and focus repair.
- Opt-in desktop test: it takes over the screen for about 15 seconds.
- Opt-in audio test: `RECORDER_AUDIO_TESTS=1` plays two quiet tones and checks that only the chosen app is recorded.
- Updater tests: version checks, reading the release, the checksum check, refusing unsafe zips, the update dialog and setting.
- Opt-in end-to-end update test: `RECORDER_UPDATE_TESTS=1` builds the app, serves a fake newer release from 127.0.0.1 and checks that a built copy really updates itself. It takes about a minute and shows windows for about 30 seconds.

```
set RECORDER_DESKTOP_TESTS=1
python -m pytest -q tests -k background
```

### Before every release

Run every test, including all the opt-in ones, and publish only if they all pass:

```
set RECORDER_AUDIO_TESTS=1
set RECORDER_DESKTOP_TESTS=1
set RECORDER_UPDATE_TESTS=1
python -m pytest -q tests
```

## Build

```
pip install pyinstaller
pyinstaller --noconfirm RecordAnywhere.spec
```

The app is written to `dist\RecordAnywhere`.

Each release needs two files: `RecordAnywhere-windows-x64.zip` (the zipped `RecordAnywhere` folder) and `RecordAnywhere-windows-x64.zip.sha256` (its SHA-256 checksum). The updater refuses a release without the checksum file. Bump `__version__` in `recorder/__init__.py` and tag the release `v` plus that version.

## Credits

The sound cues were created with ElevenLabs sound effects.
