import numpy as np
import pytest
import soundfile as sf

from recorder import audio, convert, library
from recorder.session import Session

SR, CH = 48000, 2
FFMPEG = convert.find_ffmpeg()


def make_session(tmp_path, parts=2, seconds=0.5):
    s = Session.create(tmp_path / "sessions", SR, CH)
    t = np.arange(int(SR * seconds)) / SR
    tone = np.stack([np.sin(2 * np.pi * 440 * t)] * CH, axis=1).astype(np.float32) * 0.5
    for i in range(parts):
        if i:
            s.open_part()
        s.write(audio.to_pcm16(tone))
    s.mark_stopped()
    return s


@pytest.mark.parametrize("fmt", [
    "wav", "flac", "ogg", "mp3",
    pytest.param("m4a", marks=pytest.mark.skipif(not FFMPEG, reason="no ffmpeg")),
    pytest.param("opus", marks=pytest.mark.skipif(not FFMPEG, reason="no ffmpeg")),
])
def test_every_format_round_trips(tmp_path, fmt):
    s = make_session(tmp_path, parts=2)
    out = tmp_path / "out"
    written = convert.save_session(s, out, "Talk", fmt, FFMPEG)
    assert [p.name for p in written] == [f"Talk part 1.{fmt}", f"Talk part 2.{fmt}"]
    for p in written:
        d = convert.audio_duration(p)
        assert d == pytest.approx(0.5, abs=0.1), (p, d)
    assert sorted(out.iterdir()) == sorted(written)  # no temporary file left


def test_wav_is_bit_exact(tmp_path):
    s = make_session(tmp_path, parts=1)
    [p] = convert.save_session(s, tmp_path / "out", "One", "wav")
    assert p.name == "One.wav"
    data, sr = sf.read(p, dtype="int16")
    raw = np.fromfile(s.part_paths()[0], "<i2").reshape(-1, CH)
    assert sr == SR and np.array_equal(data, raw)


def test_save_as_single_uses_exact_path(tmp_path):
    s = make_session(tmp_path, parts=1)
    target = tmp_path / "chosen" / "My file.flac"
    target.parent.mkdir()
    assert convert.save_session(s, tmp_path, "ignored", "flac", explicit_first=target) == [target]


def test_save_as_multi_uses_folder_and_stem(tmp_path):
    s = make_session(tmp_path, parts=2)
    target = tmp_path / "chosen" / "Meeting.wav"
    written = convert.save_session(s, tmp_path, "ignored", "wav", explicit_first=target)
    assert [p.name for p in written] == ["Meeting part 1.wav", "Meeting part 2.wav"]
    assert all(p.parent == target.parent for p in written)


def test_missing_ffmpeg_is_a_clear_error(tmp_path):
    s = make_session(tmp_path, parts=1)
    with pytest.raises(convert.ConversionError, match="needs ffmpeg"):
        convert.save_session(s, tmp_path / "o", "x", "opus", ffmpeg=None)
    assert convert.available_formats(None) == ["wav", "flac", "mp3", "ogg"]


def test_empty_session_is_an_error(tmp_path):
    s = Session.create(tmp_path / "sessions", SR, CH)
    with pytest.raises(convert.ConversionError, match="empty"):
        convert.save_session(s, tmp_path, "x", "wav")


def test_library_lists_renames_and_skips_temp(tmp_path):
    (tmp_path / "b.mp3").write_bytes(b"x")
    (tmp_path / "ra-saving-0123456789abcdef.mp3").write_bytes(b"x")
    (tmp_path / "notes.txt").write_text("x")
    items = library.list_recordings(tmp_path)
    assert [r.path.name for r in items] == ["b.mp3"]
    new = library.rename(items[0].path, "Lecture")
    assert new.name == "Lecture.mp3" and new.exists()
    (tmp_path / "Other.mp3").write_bytes(b"x")
    with pytest.raises(ValueError, match="already exists"):
        library.rename(new, "Other")
    with pytest.raises(ValueError, match="can't contain"):
        library.rename(new, "a:b")


def test_rename_that_only_changes_capitals(tmp_path):
    """Regression: Windows paths compare without case, so this used to do nothing but report success."""
    old = tmp_path / "meeting.flac"
    old.write_bytes(b"x")
    new = library.rename(old, "Meeting")
    assert new.name == "Meeting.flac"
    assert [p.name for p in tmp_path.iterdir()] == ["Meeting.flac"]


def test_recycle_bin_warns_instead_of_deleting_for_good(tmp_path, monkeypatch):
    """Regression: a file too big for the Bin, or on a drive without one, was deleted permanently and silently."""
    import ctypes
    seen = []

    def fake(op):
        seen.append(op._obj.fFlags)
        return 0
    monkeypatch.setattr(ctypes.windll.shell32, "SHFileOperationW", fake)
    f = tmp_path / "a.wav"
    f.write_bytes(b"x")
    library.move_to_recycle_bin(f)
    FOF_WANTNUKEWARNING = 0x4000
    assert seen and seen[0] & FOF_WANTNUKEWARNING


def test_durations_are_probed_once_per_file_version(tmp_path):
    """Regression: every refresh re-read every file, starting ffprobe for each M4A and Opus file."""
    a, b = tmp_path / "a.wav", tmp_path / "b.wav"
    a.write_bytes(b"x")
    b.write_bytes(b"y")
    probed = []

    def probe(p):
        probed.append(p.name)
        return 1.5
    for _ in range(3):
        items = library.list_recordings(tmp_path)
        library.fill_durations(items, probe)
    assert sorted(probed) == ["a.wav", "b.wav"]
    assert all(i.duration == 1.5 for i in items)
    b.write_bytes(b"longer")  # a changed file is probed again
    library.fill_durations(library.list_recordings(tmp_path), probe)
    assert sorted(probed) == ["a.wav", "b.wav", "b.wav"]
