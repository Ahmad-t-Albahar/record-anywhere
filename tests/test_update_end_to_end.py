"""End-to-end update: a built copy of the app updates itself for real.

Opt-in (RECORDER_UPDATE_TESTS=1), and part of the checks before every release.
It builds the app with PyInstaller (about a minute), serves a fake "latest
release" from 127.0.0.1, starts the built copy with its own APPDATA, presses
Install now on the update dialog (a click sent to that button only), and checks
that the helper swapped the folders, cleaned up and started the new copy.
Windows appear on the desktop for about 30 seconds.
"""
import ctypes
import functools
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from ctypes import wintypes as w
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("RECORDER_UPDATE_TESTS"),
                                reason="builds the app and shows windows; set RECORDER_UPDATE_TESTS=1 to run")

ROOT = Path(__file__).resolve().parent.parent
u32 = ctypes.windll.user32
BM_CLICK, WM_CLOSE = 0x00F5, 0x0010


def top_windows():
    out = []

    @ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def cb(h, _):
        if u32.IsWindowVisible(h):
            pid = w.DWORD()
            u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
            title = ctypes.create_unicode_buffer(256)
            u32.GetWindowTextW(h, title, 256)
            cls = ctypes.create_unicode_buffer(64)
            u32.GetClassNameW(h, cls, 64)
            out.append((h, pid.value, title.value, cls.value))
        return True
    u32.EnumWindows(cb, 0)
    return out


def child_button(hwnd, text):
    found = []

    @ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def cb(h, _):
        b = ctypes.create_unicode_buffer(256)
        u32.GetWindowTextW(h, b, 256)
        if b.value.replace("&", "") == text:
            found.append(h)
        return True
    u32.EnumChildWindows(hwnd, cb, 0)
    return found[0] if found else None


def wait_for(predicate, timeout, what):
    end = time.time() + timeout
    while time.time() < end:
        result = predicate()
        if result:
            return result
        time.sleep(0.3)
    pytest.fail(f"timed out waiting for {what}")


def zip_folder(folder: Path, dest: Path) -> None:
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for path in folder.rglob("*"):
            z.write(path, Path(folder.name) / path.relative_to(folder))


@pytest.fixture(scope="module")
def built_app(tmp_path_factory):
    out = tmp_path_factory.mktemp("build")
    result = subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--distpath", str(out / "dist"),
                             "--workpath", str(out / "work"), "RecordAnywhere.spec"],
                            cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-3000:]
    return out / "dist" / "RecordAnywhere"


def test_built_app_updates_itself(built_app, tmp_path):
    installed = tmp_path / "installed" / "RecordAnywhere"
    shutil.copytree(built_app, installed)

    # The "new version": the same build plus a marker file, zipped with its checksum.
    server = tmp_path / "server"
    newer = tmp_path / "newer" / "RecordAnywhere"
    shutil.copytree(built_app, newer)
    (newer / "_internal" / "marker.txt").write_text("new build")
    server.mkdir()
    zip_path = server / "RecordAnywhere-windows-x64.zip"
    zip_folder(newer, zip_path)
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    (server / "RecordAnywhere-windows-x64.zip.sha256").write_text(f"{digest}  {zip_path.name}\n")

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(server))
    handler.log_message = lambda *a: None
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    (server / "latest.json").write_text(json.dumps({
        "tag_name": "v99.0.0", "body": "Test release.", "html_url": base,
        "assets": [{"name": n, "browser_download_url": f"{base}/{n}"}
                   for n in (zip_path.name, zip_path.name + ".sha256")]}))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    env = dict(os.environ, APPDATA=str(tmp_path / "appdata"), RECORD_ANYWHERE_UPDATE_API=f"{base}/latest.json")
    old = subprocess.Popen([str(installed / "RecordAnywhere.exe")], env=env, cwd=str(installed))
    new_pid = None
    try:
        dialog = wait_for(lambda: next((h for h, pid, t, _ in top_windows()
                                        if pid == old.pid and t == "Update available"), None),
                          40, "the Update available dialog")
        u32.PostMessageW(child_button(dialog, "Install now"), BM_CLICK, 0, 0)
        assert old.wait(120) == 0, "the old copy didn't close cleanly"

        # The new copy says it was updated in a message box (a different process).
        msg, new_pid = wait_for(lambda: next(((h, pid) for h, pid, t, c in top_windows()
                                              if t == "Record Anywhere" and c == "#32770" and pid != old.pid),
                                             None), 60, "the new copy's 'updated' message")
        assert (installed / "_internal" / "marker.txt").read_text() == "new build"
        # The helper waits 8 seconds before it exits; the new copy has removed the old one by then.
        wait_for(lambda: sorted(p.name for p in installed.parent.iterdir()) == ["RecordAnywhere"],
                 20, "the old copy and helper files to be removed")
    finally:
        for h, pid, _, _ in top_windows():
            if pid in (old.pid, new_pid):
                u32.PostMessageW(h, WM_CLOSE, 0, 0)
        time.sleep(1)
        for h, pid, _, _ in top_windows():
            if pid == new_pid:
                u32.PostMessageW(h, WM_CLOSE, 0, 0)
        if old.poll() is None:
            old.kill()
        if new_pid:
            subprocess.run(["taskkill", "/PID", str(new_pid), "/F"], capture_output=True)
        httpd.shutdown()
