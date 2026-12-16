import json

from recorder import settings as s
from recorder.hotkeys import DEFAULT_HOTKEYS


def test_defaults_when_missing(tmp_path):
    cfg = s.load(tmp_path / "nope.json")
    assert cfg.format == "flac" and cfg.source == "mic"
    assert cfg.hotkeys == DEFAULT_HOTKEYS


def test_round_trip(tmp_path):
    path = tmp_path / "settings.json"
    cfg = s.Settings(destination=str(tmp_path), format="opus", source="both", cue_device="x",
                     hotkeys=dict(DEFAULT_HOTKEYS, time="Ctrl+Alt+Shift+F9"))
    s.save(cfg, path)
    loaded = s.load(path)
    assert loaded == cfg


def test_bad_values_are_repaired(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"format": "aiff", "source": "radio", "hotkeys": {"start": "Ctrl+Alt+F1",
                                "bogus": "x"}, "unknown": 1, "mic_device": 5}))
    cfg = s.load(path)
    assert cfg.format == "flac" and cfg.source == "mic" and cfg.mic_device == ""
    assert cfg.hotkeys["start"] == "Ctrl+Alt+F1" and "bogus" not in cfg.hotkeys
    assert cfg.hotkeys["stop"] == DEFAULT_HOTKEYS["stop"]


def test_corrupt_file_gives_defaults(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{not json")
    assert s.load(path).format == "flac"


def test_default_location_uses_appdata(appdata):
    s.save(s.Settings())
    assert (appdata / "RecordAnywhere" / "settings.json").exists()


def test_old_folder_is_moved_to_new_name(appdata):
    old = appdata / "AccessibleRecorder"
    (old / "sessions" / "s1").mkdir(parents=True)
    (old / "sessions" / "s1" / "part1.pcm").write_bytes(b"abc")
    s.save(s.Settings(format="mp3"), old / "settings.json")
    assert s.load().format == "mp3"
    assert (appdata / "RecordAnywhere" / "sessions" / "s1" / "part1.pcm").read_bytes() == b"abc"
    assert not old.exists()


def test_new_folder_wins_when_both_exist(appdata):
    s.save(s.Settings(format="mp3"), appdata / "AccessibleRecorder" / "settings.json")
    s.save(s.Settings(format="wav"), appdata / "RecordAnywhere" / "settings.json")
    assert s.load().format == "wav"
    assert (appdata / "AccessibleRecorder").exists()
