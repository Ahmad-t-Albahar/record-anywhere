"""Run pytest on a separate, hidden Windows desktop so test windows never reach the user's screen.

Usage: python tests/run_hidden_desktop.py [pytest arguments]
Prints pytest's output and exits with its exit code.
"""
import ctypes
import os
import subprocess
import sys
import tempfile
import uuid
from ctypes import wintypes
from pathlib import Path

GENERIC_ALL = 0x10000000
CREATE_NO_WINDOW = 0x08000000
INFINITE = 0xFFFFFFFF

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32.CreateDesktopW.restype = wintypes.HANDLE
user32.CreateDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p,
                                  wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
user32.CloseDesktop.argtypes = [wintypes.HANDLE]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
                ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


def main(args: list[str]) -> int:
    root = Path(__file__).resolve().parent.parent
    name = f"recorder-tests-{uuid.uuid4().hex[:8]}"
    desktop = user32.CreateDesktopW(name, None, None, 0, GENERIC_ALL, None)
    if not desktop:
        raise ctypes.WinError(ctypes.get_last_error())
    out = Path(tempfile.mkdtemp()) / "pytest-output.txt"
    command = subprocess.list2cmdline([sys.executable, "-m", "pytest", *args])
    cmdline = ctypes.create_unicode_buffer(f'cmd /c "{command} > "{out}" 2>&1"')
    os.environ["PYTHONIOENCODING"] = "utf-8"  # the child inherits it, so the output file is UTF-8
    si = STARTUPINFOW(cb=ctypes.sizeof(STARTUPINFOW), lpDesktop=name)
    pi = PROCESS_INFORMATION()
    try:
        if not kernel32.CreateProcessW(None, cmdline, None, None, False, CREATE_NO_WINDOW, None,
                                       str(root), ctypes.byref(si), ctypes.byref(pi)):
            raise ctypes.WinError(ctypes.get_last_error())
        kernel32.WaitForSingleObject(pi.hProcess, INFINITE)
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code))
        kernel32.CloseHandle(pi.hThread)
        kernel32.CloseHandle(pi.hProcess)
    finally:
        user32.CloseDesktop(desktop)
    sys.stdout.reconfigure(errors="replace")
    sys.stdout.write(out.read_text(encoding="utf-8", errors="replace"))
    return code.value


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:] or ["-q", "tests"]))
