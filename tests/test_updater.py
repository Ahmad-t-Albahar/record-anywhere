import datetime as dt
import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

from recorder import updater as up


def release_json(tag="v1.2.0", assets=("RecordAnywhere-windows-x64.zip", "RecordAnywhere-windows-x64.zip.sha256")):
    return {
        "tag_name": tag,
        "body": "Faster saving.",
        "html_url": "https://github.com/Ahmad-t-Albahar/record-anywhere/releases/tag/" + tag,
        "assets": [{"name": n, "browser_download_url": f"https://example.invalid/{n}"} for n in assets],
    }


class FakeResponse(io.BytesIO):
    def __init__(self, data: bytes):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def fake_opener(files: dict):
    """files: url -> bytes. Records the requests it was given."""
    seen = []

    def opener(request, timeout=None):
        url = request if isinstance(request, str) else request.full_url
        seen.append(request)
        if url not in files:
            raise OSError(f"no route to {url}")
        return FakeResponse(files[url])
    opener.seen = seen
    return opener


# ------------------------------------------------------------------ versions
@pytest.mark.parametrize("latest,current,newer", [
    ("v1.2.0", "1.1.0", True),
    ("1.1.10", "1.1.9", True),
    ("v1.1.0", "1.1.0", False),
    ("v1.0.9", "1.1.0", False),
    ("v2", "1.9.9", True),
])
def test_is_newer(latest, current, newer):
    assert up.is_newer(latest, current) is newer


def test_bad_version_is_never_newer():
    assert up.is_newer("nightly", "1.0.0") is False


# ------------------------------------------------------------------ release info
def test_release_from_json_finds_zip_and_checksum():
    rel = up.release_from_json(release_json())
    assert rel.version == "1.2.0"
    assert rel.notes == "Faster saving."
    assert rel.zip_url.endswith("RecordAnywhere-windows-x64.zip")
    assert rel.sha_url.endswith(".sha256")


def test_release_without_zip_is_an_error():
    with pytest.raises(up.UpdateError):
        up.release_from_json(release_json(assets=("notes.txt",)))


def test_fetch_latest_asks_github_with_user_agent():
    opener = fake_opener({up.API_URL: json.dumps(release_json()).encode()})
    rel = up.fetch_latest(opener=opener)
    assert rel.version == "1.2.0"
    assert opener.seen[0].get_header("User-agent").startswith("RecordAnywhere")


def test_fetch_latest_network_error_is_an_update_error():
    with pytest.raises(up.UpdateError):
        up.fetch_latest(opener=fake_opener({}))


def test_fetch_latest_bad_json_is_an_update_error():
    with pytest.raises(up.UpdateError):
        up.fetch_latest(opener=fake_opener({up.API_URL: b"<html>"}))


# ------------------------------------------------------------------ download and verify
def make_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("RecordAnywhere/RecordAnywhere.exe", b"new exe")
        z.writestr("RecordAnywhere/_internal/data.txt", b"data")
    return buf.getvalue()


def test_prepare_update_downloads_verifies_and_unpacks(tmp_path):
    data = make_zip()
    sha = hashlib.sha256(data).hexdigest()
    rel = up.release_from_json(release_json())
    opener = fake_opener({rel.zip_url: data, rel.sha_url: f"{sha}  RecordAnywhere-windows-x64.zip\n".encode()})
    progress = []
    new_dir = up.prepare_update(rel, tmp_path / "staging", progress=progress.append, opener=opener)
    assert (new_dir / "RecordAnywhere.exe").read_bytes() == b"new exe"
    assert (new_dir / "_internal" / "data.txt").exists()
    assert progress and progress[-1] == 100


def test_prepare_update_refuses_wrong_checksum(tmp_path):
    rel = up.release_from_json(release_json())
    opener = fake_opener({rel.zip_url: make_zip(), rel.sha_url: b"0" * 64})
    with pytest.raises(up.UpdateError, match="check"):
        up.prepare_update(rel, tmp_path / "staging", opener=opener)
    assert not (tmp_path / "staging").exists()


def test_prepare_update_refuses_release_without_checksum(tmp_path):
    rel = up.release_from_json(release_json(assets=("RecordAnywhere-windows-x64.zip",)))
    with pytest.raises(up.UpdateError):
        up.prepare_update(rel, tmp_path / "staging", opener=fake_opener({rel.zip_url: make_zip()}))


def test_prepare_update_refuses_zip_with_unsafe_paths(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("../evil.txt", b"x")
        z.writestr("RecordAnywhere/RecordAnywhere.exe", b"x")
    data = buf.getvalue()
    rel = up.release_from_json(release_json())
    opener = fake_opener({rel.zip_url: data, rel.sha_url: hashlib.sha256(data).hexdigest().encode()})
    with pytest.raises(up.UpdateError):
        up.prepare_update(rel, tmp_path / "staging", opener=opener)
    assert not (tmp_path / "evil.txt").exists()


def test_prepare_update_can_be_cancelled(tmp_path):
    data = make_zip()
    rel = up.release_from_json(release_json())
    opener = fake_opener({rel.zip_url: data, rel.sha_url: hashlib.sha256(data).hexdigest().encode()})
    with pytest.raises(up.UpdateCancelled):
        up.prepare_update(rel, tmp_path / "staging", opener=opener, cancelled=lambda: True)
    assert not (tmp_path / "staging").exists()


# ------------------------------------------------------------------ scheduling and install support
def test_check_is_due_once_a_day():
    today = dt.date(2026, 12, 17)
    assert up.check_due("", today)
    assert up.check_due("2026-12-16", today)
    assert not up.check_due("2026-12-17", today)
    assert up.check_due("garbage", today)


def test_running_from_source_cannot_install():
    assert up.can_install() is False


def test_finish_update_removes_old_copy(tmp_path):
    app = tmp_path / "RecordAnywhere"
    old = tmp_path / "RecordAnywhere.old"
    app.mkdir()
    (old / "_internal").mkdir(parents=True)
    up.finish_update(app)
    assert not old.exists() and app.exists()


def test_swap_command_runs_the_script_hidden(tmp_path):
    cmd = up.swap_command(tmp_path / "swap.ps1", pid=42, app_dir=tmp_path / "App", new_dir=tmp_path / "App.update")
    assert cmd[0].lower().endswith("powershell.exe")
    assert "-File" in cmd and str(tmp_path / "swap.ps1") in cmd
    assert cmd[cmd.index("-AppPid") + 1] == "42"
    assert cmd[cmd.index("-AppDir") + 1] == str(tmp_path / "App")


def test_swap_helper_actually_runs_with_the_flags_used(tmp_path):
    """Regression: with DETACHED_PROCESS PowerShell exited without running the script."""
    import subprocess
    marker = tmp_path / "ran.txt"
    script = tmp_path / "probe.ps1"
    script.write_text(f"Set-Content -LiteralPath '{marker}' -Value ok", encoding="utf-8-sig")
    cmd = up.swap_command(script, pid=1, app_dir=tmp_path / "A", new_dir=tmp_path / "B")
    cmd = cmd[:cmd.index("-AppPid")]  # the probe takes no parameters
    subprocess.Popen(cmd, creationflags=up.SWAP_FLAGS, close_fds=True).wait(60)
    assert marker.exists()


def test_launch_swap_runs_helper_outside_the_app_folder(tmp_path, monkeypatch):
    """Regression: the helper inherited the app folder as its working folder, which kept it in use."""
    app = tmp_path / "RecordAnywhere"
    app.mkdir()
    staging = tmp_path / "RecordAnywhere.update"
    new_app = staging / "unpacked" / "RecordAnywhere"
    new_app.mkdir(parents=True)
    (new_app / "RecordAnywhere.exe").write_bytes(b"x")
    monkeypatch.setattr(up, "app_dir", lambda: app)
    calls = []
    monkeypatch.setattr(up.subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)))
    up.launch_swap(new_app)
    cmd, kw = calls[0]
    assert Path(kw["cwd"]) == tmp_path
    assert (tmp_path / "RecordAnywhere.new" / "RecordAnywhere.exe").exists()
    assert not staging.exists()
    assert (tmp_path / "RecordAnywhere-update.ps1").exists()


# ------------------------------------------------------------------ unexpected failures become UpdateError
def broken_opener(exc):
    def opener(request, timeout=None):
        raise exc
    return opener


def test_fetch_latest_dropped_connection_is_an_update_error():
    """Regression: IncompleteRead isn't an OSError, so it killed the check and left it 'already checking'."""
    import http.client
    with pytest.raises(up.UpdateError):
        up.fetch_latest(opener=broken_opener(http.client.IncompleteRead(b"")))


def test_prepare_update_dropped_download_is_an_update_error(tmp_path):
    import http.client
    data = make_zip()
    rel = up.release_from_json(release_json())
    opener = fake_opener({rel.sha_url: hashlib.sha256(data).hexdigest().encode()})

    def flaky(request, timeout=None):
        if request.full_url == rel.zip_url:
            raise http.client.IncompleteRead(b"part")
        return opener(request, timeout)
    with pytest.raises(up.UpdateError):
        up.prepare_update(rel, tmp_path / "staging", opener=flaky)
    assert not (tmp_path / "staging").exists()


@pytest.mark.parametrize("exc", [NotImplementedError("compression"), EOFError(), RuntimeError("zlib")])
def test_prepare_update_unreadable_zip_is_an_update_error(tmp_path, monkeypatch, exc):
    data = make_zip()
    rel = up.release_from_json(release_json())
    opener = fake_opener({rel.zip_url: data, rel.sha_url: hashlib.sha256(data).hexdigest().encode()})

    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(zipfile.ZipFile, "extractall", boom)
    with pytest.raises(up.UpdateError):
        up.prepare_update(rel, tmp_path / "staging", opener=opener)
    assert not (tmp_path / "staging").exists()
