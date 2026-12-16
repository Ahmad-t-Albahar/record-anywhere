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
    assert (appdata / "AccessibleRecorder" / "settings.json").exists()
