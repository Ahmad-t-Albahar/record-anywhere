import datetime as dt

from recorder import naming


def test_default_name():
    assert naming.default_name(dt.datetime(2026, 11, 6, 14, 3, 9)) == "Recording 2026-11-06 14-03-09"


def test_part_names():
    assert naming.part_names("Talk", 1) == ["Talk"]
    assert naming.part_names("Talk ", 3) == ["Talk part 1", "Talk part 2", "Talk part 3"]


def test_unique_paths_skip_existing(tmp_path):
    (tmp_path / "Talk part 1.mp3").write_bytes(b"x")
    paths = naming.output_paths(tmp_path, "Talk", 2, "mp3")
    assert [p.name for p in paths] == ["Talk part 1 (2).mp3", "Talk part 2.mp3"]


def test_unique_single(tmp_path):
    (tmp_path / "A.wav").write_bytes(b"x")
    (tmp_path / "A (2).wav").write_bytes(b"x")
    assert naming.unique_path(tmp_path, "A", "wav").name == "A (3).wav"


def test_validate_name():
    assert naming.validate_name("Lecture 1") is None
    assert naming.validate_name("  ") == "The name is empty."
    assert "can't contain" in naming.validate_name("a/b?c")
    assert naming.validate_name("CON") is not None
    assert naming.validate_name("name.") is not None


def test_spoken_and_clock_durations():
    assert naming.spoken_duration(0) == "0 seconds"
    assert naming.spoken_duration(61) == "1 minute 1 second"
    assert naming.spoken_duration(3725) == "1 hour 2 minutes 5 seconds"
    assert naming.spoken_duration(120) == "2 minutes"
    assert naming.clock_duration(65.4) == "1:05"
    assert naming.clock_duration(3725) == "1:02:05"
    assert naming.clock_duration(None) == ""
