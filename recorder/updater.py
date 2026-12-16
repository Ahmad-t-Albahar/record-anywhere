"""Updates from this project's GitHub releases.

Flow: fetch_latest() reads the latest release; prepare_update() downloads the
zip, checks it against the release's .sha256 file and unpacks it next to the
app folder; launch_swap() starts a hidden PowerShell helper and the app exits.
The helper waits for the app to close, renames the app folder to
"<folder>.old", moves the new one in and starts it with --updated. The new
copy calls finish_update() to delete the .old folder. If anything fails before
that, the helper puts the old folder back and starts it with --update-failed.

Only the packaged app (sys.frozen) can install; from source, the user is sent
to the release page instead.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import __version__

REPO = "Ahmad-t-Albahar/record-anywhere"
# RECORD_ANYWHERE_UPDATE_API lets a developer point the updater at a test server.
API_URL = os.environ.get("RECORD_ANYWHERE_UPDATE_API") or f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
ASSET_NAME = "RecordAnywhere-windows-x64.zip"
EXE_NAME = "RecordAnywhere.exe"
USER_AGENT = f"RecordAnywhere-updater/{__version__}"
TIMEOUT = 20
CHUNK = 64 * 1024

SWAP_SCRIPT = r"""
param([int]$AppPid, [string]$AppDir, [string]$NewDir, [string]$Exe)
$ErrorActionPreference = 'Stop'
try { Start-Transcript -Path (Join-Path $env:TEMP 'RecordAnywhere-update.log') -Force | Out-Null } catch {}
Set-Location -LiteralPath (Split-Path -Parent $AppDir)
$old = "$AppDir.old"
$appLeaf = Split-Path -Leaf $AppDir
$oldLeaf = Split-Path -Leaf $old
function Start-App([string]$flag) { Start-Process -FilePath (Join-Path $AppDir $Exe) -ArgumentList $flag }
try { Wait-Process -Id $AppPid -Timeout 60 -ErrorAction SilentlyContinue } catch {}
Start-Sleep -Milliseconds 500
if (Test-Path -LiteralPath $old) { Remove-Item -LiteralPath $old -Recurse -Force }
$moved = $false
for ($i = 0; $i -lt 20 -and -not $moved; $i++) {
    try { Rename-Item -LiteralPath $AppDir -NewName $oldLeaf; $moved = $true } catch { Start-Sleep -Milliseconds 500 }
}
if (-not $moved) { Start-App '--update-failed'; exit 1 }
try {
    Rename-Item -LiteralPath $NewDir -NewName $appLeaf
} catch {
    Rename-Item -LiteralPath $old -NewName $appLeaf
    Start-App '--update-failed'
    exit 1
}
$p = Start-Process -FilePath (Join-Path $AppDir $Exe) -ArgumentList '--updated' -PassThru
Start-Sleep -Seconds 8
if ($p.HasExited -and $p.ExitCode -ne 0 -and (Test-Path -LiteralPath $old)) {
    Remove-Item -LiteralPath $AppDir -Recurse -Force
    Rename-Item -LiteralPath $old -NewName $appLeaf
    Start-App '--update-failed'
    exit 1
}
"""


# A hidden console of its own. Not DETACHED_PROCESS: PowerShell started without
# any console exits at once without running the script.
SWAP_FLAGS = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP


class UpdateError(Exception):
    """Something went wrong; the message is user-facing."""


class UpdateCancelled(Exception):
    pass


@dataclass
class Release:
    version: str
    notes: str
    zip_url: str
    sha_url: str | None
    page_url: str


# ------------------------------------------------------------------ versions
def parse_version(text: str) -> tuple[int, ...]:
    text = text.strip().lstrip("vV")
    if not re.fullmatch(r"\d+(\.\d+)*", text):
        raise ValueError(text)
    parts = [int(p) for p in text.split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_newer(latest: str, current: str) -> bool:
    try:
        return parse_version(latest) > parse_version(current)
    except ValueError:
        return False


def check_due(last_check: str, today: dt.date | None = None) -> bool:
    """Automatic checks happen at most once a day."""
    today = today or dt.date.today()
    return last_check != today.isoformat()


# ------------------------------------------------------------------ release info
def release_from_json(data: dict) -> Release:
    assets = {a.get("name"): a.get("browser_download_url") for a in data.get("assets", [])}
    if ASSET_NAME not in assets:
        raise UpdateError("The latest release has no Windows download.")
    return Release(
        version=str(data.get("tag_name", "")).lstrip("vV"),
        notes=str(data.get("body") or "").strip(),
        zip_url=assets[ASSET_NAME],
        sha_url=assets.get(ASSET_NAME + ".sha256"),
        page_url=str(data.get("html_url") or RELEASES_PAGE),
    )


def _request(url: str) -> urllib.request.Request:
    return urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})


def fetch_latest(opener: Callable = urllib.request.urlopen) -> Release:
    try:
        with opener(_request(API_URL), timeout=TIMEOUT) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (OSError, http.client.HTTPException) as exc:
        raise UpdateError(f"Couldn't reach GitHub. Check the internet connection. ({exc})") from exc
    except ValueError as exc:
        raise UpdateError("GitHub sent an answer the app couldn't read.") from exc
    if not isinstance(data, dict):
        raise UpdateError("GitHub sent an answer the app couldn't read.")
    return release_from_json(data)


# ------------------------------------------------------------------ download and unpack
def _download(url: str, dest: Path, opener: Callable, progress: Callable[[int], None] | None,
              cancelled: Callable[[], bool]) -> None:
    with opener(_request(url), timeout=TIMEOUT) as response, open(dest, "wb") as out:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        while True:
            if cancelled():
                raise UpdateCancelled()
            chunk = response.read(CHUNK)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if progress and total:
                progress(min(99, done * 100 // total))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _safe_extract(zip_path: Path, dest: Path) -> None:
    root = dest.resolve()
    with zipfile.ZipFile(zip_path) as z:
        for name in z.namelist():
            target = (dest / name).resolve()
            if root != target and root not in target.parents:
                raise UpdateError("The download contains unsafe file names, so it wasn't installed.")
        z.extractall(dest)


def prepare_update(release: Release, staging: Path, *, progress: Callable[[int], None] | None = None,
                   opener: Callable = urllib.request.urlopen,
                   cancelled: Callable[[], bool] = lambda: False) -> Path:
    """Download, verify and unpack into staging. Returns the folder holding the new exe.

    On any failure or cancel, staging is removed again.
    """
    if not release.sha_url:
        raise UpdateError("The latest release has no checksum file, so it can't be checked safely.")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    try:
        zip_path = staging / ASSET_NAME
        try:
            with opener(_request(release.sha_url), timeout=TIMEOUT) as response:
                expected = re.search(rb"[0-9a-fA-F]{64}", response.read())
            _download(release.zip_url, zip_path, opener, progress, cancelled)
        except (OSError, http.client.HTTPException) as exc:
            raise UpdateError(f"The download failed. ({exc})") from exc
        if not expected or _sha256(zip_path) != expected.group().decode().lower():
            raise UpdateError("The download didn't pass its safety check, so it wasn't installed.")
        unpacked = staging / "unpacked"
        try:
            _safe_extract(zip_path, unpacked)
        except (zipfile.BadZipFile, NotImplementedError, EOFError, RuntimeError, zlib.error) as exc:
            raise UpdateError("The download is damaged.") from exc
        zip_path.unlink()
        found = [p.parent for p in unpacked.rglob(EXE_NAME)]
        if not found:
            raise UpdateError("The download doesn't contain the app.")
        if progress:
            progress(100)
        return found[0]
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


# ------------------------------------------------------------------ install
def can_install() -> bool:
    return bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    return Path(sys.executable).resolve().parent


def staging_dir() -> Path:
    """Next to the app folder, so the final move is a rename on the same drive."""
    folder = app_dir()
    return folder.with_name(folder.name + ".update")


def swap_command(script: Path, *, pid: int, app_dir: Path, new_dir: Path) -> list[str]:
    windir = os.environ.get("SystemRoot", r"C:\Windows")
    powershell = str(Path(windir) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    return [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-WindowStyle", "Hidden", "-File", str(script),
            "-AppPid", str(pid), "-AppDir", str(app_dir), "-NewDir", str(new_dir), "-Exe", EXE_NAME]


def launch_swap(new_app: Path) -> None:
    """Start the helper; the caller must exit straight after."""
    folder = app_dir()
    staging = staging_dir()
    final_new = staging.with_name(folder.name + ".new")
    if final_new.exists():
        shutil.rmtree(final_new)
    new_app.rename(final_new)          # the folder holding the new exe, on the same drive
    shutil.rmtree(staging, ignore_errors=True)
    script = final_new.with_name(folder.name + "-update.ps1")
    script.write_text(SWAP_SCRIPT, encoding="utf-8-sig")
    subprocess.Popen(swap_command(script, pid=os.getpid(), app_dir=folder, new_dir=final_new),
                     creationflags=SWAP_FLAGS, close_fds=True,
                     cwd=str(folder.parent))  # not the app folder, or it can't be renamed


def finish_update(folder: Path | None = None) -> None:
    """Run by the new copy after an update: remove the old copy and the helper script."""
    folder = folder or app_dir()
    shutil.rmtree(folder.with_name(folder.name + ".old"), ignore_errors=True)
    try:
        folder.with_name(folder.name + "-update.ps1").unlink()
    except OSError:
        pass
