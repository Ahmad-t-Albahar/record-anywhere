import soundfile as sf

from recorder.cues import CUE_NAMES, SOUNDS, cue_would_be_recorded


def test_cue_files_are_shipped_and_short():
    for name in CUE_NAMES:
        info = sf.info(str(SOUNDS / f"{name}.wav"))
        assert info.duration < 1.0, name


def test_cue_capture_rule():
    # Microphone only: never captured through loopback.
    assert not cue_would_be_recorded("mic", "", "", "spk")
    # Defaults on both sides mean the same device.
    assert cue_would_be_recorded("loopback", "", "", "spk")
    assert cue_would_be_recorded("both", "spk", "", "spk")
    # A separate cue device is safe.
    assert not cue_would_be_recorded("both", "", "headset", "spk")
    assert not cue_would_be_recorded("loopback", "speakers2", "", "spk")
