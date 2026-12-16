"""Per-app audio on Windows: list apps using sound, and capture one app's output.

Uses WASAPI "process loopback" (Windows 10 version 2004 / build 19041 and later)
through comtypes, so no extra package is needed. Capture includes the chosen
process and the processes it started (process tree), which covers browsers
that play sound from helper processes.

Threading: COM objects here must be created and used on the same worker
thread. ProcessLoopbackDevice.recorder() initialises COM (multithreaded) on the
calling thread, so call it from the capture thread, never the GUI thread.
"""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from ctypes import HRESULT, POINTER, byref, c_uint32, c_uint64, c_void_p, wintypes
from dataclasses import dataclass
from pathlib import Path

import numpy as np

MIN_BUILD = 19041  # Windows 10 version 2004


def is_supported() -> bool:
    return sys.platform == "win32" and sys.getwindowsversion().build >= MIN_BUILD


# ---------------------------------------------------------------- processes (ctypes only)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if sys.platform == "win32" else None
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
TH32CS_SNAPPROCESS = 0x2


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                ("szExeFile", ctypes.c_wchar * 260)]


def process_table() -> dict[int, tuple[int, str]]:
    """pid -> (parent pid, exe file name) for every running process."""
    table: dict[int, tuple[int, str]] = {}
    snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap in (0, -1, ctypes.c_void_p(-1).value):
        return table
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = _kernel32.Process32FirstW(snap, byref(entry))
        while ok:
            table[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile)
            ok = _kernel32.Process32NextW(snap, byref(entry))
    finally:
        _kernel32.CloseHandle(snap)
    return table


def root_process(pid: int, table: dict[int, tuple[int, str]], stop: set[int] | frozenset = frozenset()) -> int:
    """Walk up through parents with the same exe name (browser helpers -> main process).

    Never walks into a pid in `stop` (the recorder itself), so an app the recorder
    started is not folded into the recorder's own process.
    """
    if pid not in table:
        return pid
    exe = table[pid][1].lower()
    seen = {pid}
    while True:
        parent = table[pid][0]
        if parent in seen or parent in stop or parent not in table or table[parent][1].lower() != exe:
            return pid
        seen.add(parent)
        pid = parent


def process_path(pid: int) -> str:
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, byref(size)):
            return buf.value
        return ""
    finally:
        _kernel32.CloseHandle(handle)


def is_running(pid: int) -> bool:
    handle = _kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        return _kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still running
    finally:
        _kernel32.CloseHandle(handle)


# Programs whose own description is unhelpful as a spoken name.
NAME_OVERRIDES = {"nvda.exe": "NVDA", "nvda_slave.exe": "NVDA", "jfw.exe": "JAWS", "narrator.exe": "Narrator"}


def friendly_name(path: str, fallback: str = "") -> str:
    """The program's own description (e.g. 'Firefox'), else its file name without .exe."""
    override = NAME_OVERRIDES.get(Path(path or fallback).name.lower())
    if override:
        return override
    if path:
        try:
            ver = ctypes.windll.version
            size = ver.GetFileVersionInfoSizeW(path, None)
            if size:
                data = ctypes.create_string_buffer(size)
                if ver.GetFileVersionInfoW(path, 0, size, data):
                    trans, tlen = c_void_p(), wintypes.UINT()
                    if ver.VerQueryValueW(data, "\\VarFileInfo\\Translation", byref(trans), byref(tlen)) and tlen.value:
                        lang, cp = ctypes.cast(trans, POINTER(wintypes.WORD * 2)).contents
                        for key in ("FileDescription", "ProductName"):
                            val, vlen = c_void_p(), wintypes.UINT()
                            q = f"\\StringFileInfo\\{lang:04x}{cp:04x}\\{key}"
                            if ver.VerQueryValueW(data, q, byref(val), byref(vlen)) and vlen.value > 1:
                                text = ctypes.wstring_at(val, vlen.value - 1).strip()
                                if text:
                                    return text
        except OSError:
            pass
    name = Path(path).stem if path else Path(fallback).stem
    return name or fallback or "Unknown app"


# ---------------------------------------------------------------- COM interfaces
import comtypes  # noqa: E402  (after the pure-ctypes helpers so they import without COM)
from comtypes import COMMETHOD, GUID, IUnknown, COMObject  # noqa: E402

CLSCTX_ALL = 0x17


class IMMDevice(IUnknown):
    _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
    _methods_ = [
        COMMETHOD([], HRESULT, "Activate", (["in"], POINTER(GUID), "iid"), (["in"], wintypes.DWORD, "dwClsCtx"),
                  (["in"], c_void_p, "pActivationParams"), (["out"], POINTER(c_void_p), "ppInterface")),
        COMMETHOD([], HRESULT, "OpenPropertyStore", (["in"], wintypes.DWORD, "stgmAccess"), (["out"], POINTER(c_void_p), "pp")),
        COMMETHOD([], HRESULT, "GetId", (["out"], POINTER(wintypes.LPWSTR), "ppstrId")),
        COMMETHOD([], HRESULT, "GetState", (["out"], POINTER(wintypes.DWORD), "pdwState")),
    ]


class IMMDeviceCollection(IUnknown):
    _iid_ = GUID("{0BD7A1BE-7A1A-44DB-8397-CC5392387B5E}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(wintypes.UINT), "pcDevices")),
        COMMETHOD([], HRESULT, "Item", (["in"], wintypes.UINT, "nDevice"), (["out"], POINTER(POINTER(IMMDevice)), "ppDevice")),
    ]


class IMMDeviceEnumerator(IUnknown):
    _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
    _methods_ = [
        COMMETHOD([], HRESULT, "EnumAudioEndpoints", (["in"], ctypes.c_int, "dataFlow"), (["in"], wintypes.DWORD, "dwStateMask"),
                  (["out"], POINTER(POINTER(IMMDeviceCollection)), "ppDevices")),
    ]


CLSID_MMDeviceEnumerator = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")


class IAudioSessionControl2(IUnknown):
    _iid_ = GUID("{bfb7ff88-7239-4fc9-8fa2-07c950be9c6d}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetState", (["out"], POINTER(ctypes.c_int), "pRetVal")),
        COMMETHOD([], HRESULT, "GetDisplayName", (["out"], POINTER(wintypes.LPWSTR), "pRetVal")),
        COMMETHOD([], HRESULT, "SetDisplayName", (["in"], wintypes.LPCWSTR, "Value"), (["in"], POINTER(GUID), "EventContext")),
        COMMETHOD([], HRESULT, "GetIconPath", (["out"], POINTER(wintypes.LPWSTR), "pRetVal")),
        COMMETHOD([], HRESULT, "SetIconPath", (["in"], wintypes.LPCWSTR, "Value"), (["in"], POINTER(GUID), "EventContext")),
        COMMETHOD([], HRESULT, "GetGroupingParam", (["out"], POINTER(GUID), "pRetVal")),
        COMMETHOD([], HRESULT, "SetGroupingParam", (["in"], POINTER(GUID), "Override"), (["in"], POINTER(GUID), "EventContext")),
        COMMETHOD([], HRESULT, "RegisterAudioSessionNotification", (["in"], c_void_p, "NewNotifications")),
        COMMETHOD([], HRESULT, "UnregisterAudioSessionNotification", (["in"], c_void_p, "NewNotifications")),
        COMMETHOD([], HRESULT, "GetSessionIdentifier", (["out"], POINTER(wintypes.LPWSTR), "pRetVal")),
        COMMETHOD([], HRESULT, "GetSessionInstanceIdentifier", (["out"], POINTER(wintypes.LPWSTR), "pRetVal")),
        COMMETHOD([], HRESULT, "GetProcessId", (["out"], POINTER(wintypes.DWORD), "pRetVal")),
        COMMETHOD([], HRESULT, "IsSystemSoundsSession"),
        COMMETHOD([], HRESULT, "SetDuckingPreference", (["in"], wintypes.BOOL, "optOut")),
    ]


class IAudioSessionEnumerator(IUnknown):
    _iid_ = GUID("{E2F5BB11-0570-40CA-ACDD-3AA01277DEE8}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(ctypes.c_int), "SessionCount")),
        COMMETHOD([], HRESULT, "GetSession", (["in"], ctypes.c_int, "SessionCount"),
                  (["out"], POINTER(POINTER(IUnknown)), "Session")),
    ]


class IAudioSessionManager2(IUnknown):
    _iid_ = GUID("{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetAudioSessionControl", (["in"], POINTER(GUID), "g"), (["in"], wintypes.DWORD, "f"),
                  (["out"], POINTER(c_void_p), "pp")),
        COMMETHOD([], HRESULT, "GetSimpleAudioVolume", (["in"], POINTER(GUID), "g"), (["in"], wintypes.DWORD, "f"),
                  (["out"], POINTER(c_void_p), "pp")),
        COMMETHOD([], HRESULT, "GetSessionEnumerator", (["out"], POINTER(POINTER(IAudioSessionEnumerator)), "pp")),
    ]


class IAgileObject(IUnknown):
    _iid_ = GUID("{94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90}")
    _methods_ = []


class IActivateAudioInterfaceAsyncOperation(IUnknown):
    _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetActivateResult", (["out"], POINTER(HRESULT), "activateResult"),
                  (["out"], POINTER(POINTER(IUnknown)), "activatedInterface")),
    ]


class IActivateAudioInterfaceCompletionHandler(IUnknown):
    _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
    _methods_ = [
        COMMETHOD([], HRESULT, "ActivateCompleted",
                  (["in"], POINTER(IActivateAudioInterfaceAsyncOperation), "operation")),
    ]


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD), ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD), ("nBlockAlign", wintypes.WORD),
                ("wBitsPerSample", wintypes.WORD), ("cbSize", wintypes.WORD)]


class IAudioClient(IUnknown):
    _iid_ = GUID("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
    _methods_ = [
        COMMETHOD([], HRESULT, "Initialize", (["in"], ctypes.c_int, "ShareMode"), (["in"], wintypes.DWORD, "StreamFlags"),
                  (["in"], ctypes.c_int64, "hnsBufferDuration"), (["in"], ctypes.c_int64, "hnsPeriodicity"),
                  (["in"], POINTER(WAVEFORMATEX), "pFormat"), (["in"], POINTER(GUID), "AudioSessionGuid")),
        COMMETHOD([], HRESULT, "GetBufferSize", (["out"], POINTER(c_uint32), "n")),
        COMMETHOD([], HRESULT, "GetStreamLatency", (["out"], POINTER(ctypes.c_int64), "l")),
        COMMETHOD([], HRESULT, "GetCurrentPadding", (["out"], POINTER(c_uint32), "p")),
        COMMETHOD([], HRESULT, "IsFormatSupported", (["in"], ctypes.c_int, "m"), (["in"], POINTER(WAVEFORMATEX), "f"),
                  (["out"], POINTER(POINTER(WAVEFORMATEX)), "c")),
        COMMETHOD([], HRESULT, "GetMixFormat", (["out"], POINTER(POINTER(WAVEFORMATEX)), "f")),
        COMMETHOD([], HRESULT, "GetDevicePeriod", (["out"], POINTER(ctypes.c_int64), "d"), (["out"], POINTER(ctypes.c_int64), "m")),
        COMMETHOD([], HRESULT, "Start"),
        COMMETHOD([], HRESULT, "Stop"),
        COMMETHOD([], HRESULT, "Reset"),
        COMMETHOD([], HRESULT, "SetEventHandle", (["in"], wintypes.HANDLE, "eventHandle")),
        COMMETHOD([], HRESULT, "GetService", (["in"], POINTER(GUID), "riid"), (["out"], POINTER(c_void_p), "ppv")),
    ]


class IAudioCaptureClient(IUnknown):
    _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetBuffer", (["out"], POINTER(POINTER(ctypes.c_byte)), "ppData"),
                  (["out"], POINTER(c_uint32), "frames"), (["out"], POINTER(wintypes.DWORD), "flags"),
                  (["out"], POINTER(c_uint64), "devpos"), (["out"], POINTER(c_uint64), "qpcpos")),
        COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], c_uint32, "NumFramesRead")),
        COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], POINTER(c_uint32), "n")),
    ]


class _LoopbackParams(ctypes.Structure):
    _fields_ = [("TargetProcessId", wintypes.DWORD), ("ProcessLoopbackMode", ctypes.c_int)]


class _ActivationParams(ctypes.Structure):
    _fields_ = [("ActivationType", ctypes.c_int), ("ProcessLoopbackParams", _LoopbackParams)]


class _Blob(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.ULONG), ("pBlobData", c_void_p)]


class _PropVariant(ctypes.Structure):
    _fields_ = [("vt", wintypes.USHORT), ("r1", wintypes.WORD), ("r2", wintypes.WORD), ("r3", wintypes.WORD),
                ("blob", _Blob)]


class _CompletionHandler(COMObject):
    _com_interfaces_ = [IActivateAudioInterfaceCompletionHandler, IAgileObject]

    def __init__(self):
        super().__init__()
        self.done = threading.Event()

    def IActivateAudioInterfaceCompletionHandler_ActivateCompleted(self, this, operation):
        self.done.set()
        return 0


def _co_init_mta() -> None:
    try:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    except OSError:
        pass  # this thread already joined an apartment


# ---------------------------------------------------------------- listing apps that use sound
@dataclass
class AudioApp:
    pid: int          # root process of the app (capture includes its children)
    exe: str          # e.g. "firefox.exe", used to remember the choice
    name: str         # e.g. "Firefox"
    playing: bool     # a session is currently active (playing sound)


def list_audio_apps(exclude_pids: set[int] | None = None) -> list[AudioApp]:
    """Apps with an audio session on any active output device, playing ones first.

    Call from a worker thread or the GUI thread; COM is used briefly and released.
    """
    exclude = set(exclude_pids or ()) | {os.getpid()}
    _co_init_mta() if threading.current_thread() is not threading.main_thread() else None
    enumerator = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, CLSCTX_ALL)
    devices = enumerator.EnumAudioEndpoints(0, 1)  # eRender, DEVICE_STATE_ACTIVE
    table = process_table()
    apps: dict[str, AudioApp] = {}
    for i in range(devices.GetCount()):
        device = devices.Item(i)
        try:
            ptr = device.Activate(byref(IAudioSessionManager2._iid_), CLSCTX_ALL, None)
            manager = ctypes.cast(ptr, POINTER(IAudioSessionManager2))
            sessions = manager.GetSessionEnumerator()
        except comtypes.COMError:
            continue
        for j in range(sessions.GetCount()):
            try:
                control = sessions.GetSession(j).QueryInterface(IAudioSessionControl2)
                if control.IsSystemSoundsSession() == 0:  # S_OK: Windows system sounds
                    continue
                pid = control.GetProcessId()
                state = control.GetState()  # 0 inactive, 1 active, 2 expired
            except comtypes.COMError:
                continue
            if not pid or state == 2:
                continue
            root = root_process(pid, table, stop=exclude)
            if root in exclude or pid in exclude:
                continue
            exe = table.get(root, (0, ""))[1] or Path(process_path(root)).name
            if not exe:
                continue
            key = exe.lower()
            app = apps.get(key)
            if app is None:
                app = apps[key] = AudioApp(root, exe, friendly_name(process_path(root), exe), False)
            app.playing = app.playing or state == 1
    return sorted(apps.values(), key=lambda a: (not a.playing, a.name.lower()))


def find_running_app(exe: str) -> int | None:
    """Pid to record for the remembered program, if it's running.

    Prefers an instance that is using sound (playing first), then any running
    instance. Never returns the recorder's own process.
    """
    if not exe:
        return None
    try:
        for app in list_audio_apps():
            if app.exe.lower() == exe.lower():
                return app.pid
    except Exception:
        pass  # fall back to the process list below
    table = process_table()
    me = os.getpid()
    for pid, (_, name) in table.items():
        if pid != me and name.lower() == exe.lower():
            return root_process(pid, table, stop={me})
    return None


# ---------------------------------------------------------------- capture
class _Recorder:
    """Context manager with record(numframes) -> float32 (n, channels), like soundcard's."""

    LOOPBACK, EVENTCALLBACK, AUTOCONVERT, SRC_DEFAULT = 0x00020000, 0x00040000, 0x80000000, 0x08000000

    def __init__(self, pid: int, samplerate: int, channels: int):
        self.pid, self.samplerate, self.channels = pid, samplerate, channels
        self._pending = np.zeros((0, channels), np.float32)
        self._last_audio = 0.0  # when packets last arrived, or silence was last added

    def __enter__(self):
        _co_init_mta()
        params = _ActivationParams(1, _LoopbackParams(self.pid, 0))  # PROCESS_LOOPBACK, include tree
        self._params = params  # keep alive during activation
        pv = _PropVariant(vt=65, blob=_Blob(ctypes.sizeof(params), ctypes.cast(byref(params), c_void_p)))  # VT_BLOB
        handler = _CompletionHandler()
        op = POINTER(IActivateAudioInterfaceAsyncOperation)()
        ctypes.oledll.mmdevapi.ActivateAudioInterfaceAsync(
            ctypes.c_wchar_p("VAD\\Process_Loopback"), byref(IAudioClient._iid_), byref(pv),
            handler.QueryInterface(IActivateAudioInterfaceCompletionHandler), byref(op))
        if not handler.done.wait(5):
            raise RuntimeError("Windows didn't start app capture in time.")
        hr, unk = op.GetActivateResult()
        if hr != 0:
            raise OSError(f"Windows refused to capture that app (error 0x{hr & 0xFFFFFFFF:08X}).")
        self._client = unk.QueryInterface(IAudioClient)
        fmt = WAVEFORMATEX(1, self.channels, self.samplerate, self.samplerate * self.channels * 2,
                           self.channels * 2, 16, 0)
        self._client.Initialize(0, self.LOOPBACK | self.EVENTCALLBACK | self.AUTOCONVERT | self.SRC_DEFAULT,
                                2_000_000, 0, byref(fmt), None)
        self._event = ctypes.windll.kernel32.CreateEventW(None, False, False, None)
        self._client.SetEventHandle(self._event)
        self._capture = ctypes.cast(self._client.GetService(byref(IAudioCaptureClient._iid_)),
                                    POINTER(IAudioCaptureClient))
        self._client.Start()
        self._last_audio = time.monotonic()
        return self

    def _drain(self) -> int:
        got = 0
        while self._capture.GetNextPacketSize():
            data, frames, flags, _, _ = self._capture.GetBuffer()
            if flags & 0x2 or not frames:  # AUDCLNT_BUFFERFLAGS_SILENT
                block = np.zeros((frames, self.channels), np.float32)
            else:
                raw = np.ctypeslib.as_array(ctypes.cast(data, POINTER(ctypes.c_int16)), (frames * self.channels,))
                block = (raw.astype(np.float32) / 32768.0).reshape(-1, self.channels)
            self._capture.ReleaseBuffer(frames)
            self._pending = np.concatenate([self._pending, block])
            got += frames
        return got

    IDLE_SECONDS = 0.5

    def record(self, numframes: int) -> np.ndarray:
        while len(self._pending) < numframes:
            ctypes.windll.kernel32.WaitForSingleObject(self._event, 100)
            now = time.monotonic()
            if self._drain():
                self._last_audio = now
            elif now - self._last_audio > self.IDLE_SECONDS:
                # Safety net: Windows normally sends silence packets. If none come, add
                # silence for the time that really passed, so the timeline keeps real time.
                missing = int((now - self._last_audio) * self.samplerate)
                self._pending = np.concatenate([self._pending, np.zeros((missing, self.channels), np.float32)])
                self._last_audio = now
        out, self._pending = self._pending[:numframes], self._pending[numframes:]
        return out

    def __exit__(self, *exc):
        try:
            self._client.Stop()
        finally:
            ctypes.windll.kernel32.CloseHandle(self._event)
        return False


@dataclass
class ProcessLoopbackDevice:
    pid: int
    name: str = ""

    def recorder(self, samplerate: int, channels: int, blocksize: int = 0) -> _Recorder:
        return _Recorder(self.pid, samplerate, channels)
