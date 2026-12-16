import pytest

from recorder import hotkeys
from recorder.hotkeys import MOD_ALT, MOD_CONTROL, MOD_SHIFT, HotkeyError, check_all, parse


def test_parse_default_and_round_trip():
    hk = parse("Ctrl+Alt+Shift+R")
    assert hk.modifiers == MOD_CONTROL | MOD_ALT | MOD_SHIFT
    assert hk.vk == ord("R")
    assert str(hk) == "Ctrl+Alt+Shift+R"


def test_parse_is_case_and_order_insensitive():
    assert parse(" shift + alt + ctrl + r ") == parse("Ctrl+Alt+Shift+R")
    assert str(parse("alt+control+f9")) == "Ctrl+Alt+F9"
    assert parse("Ctrl+Alt+F9").vk == 0x78


@pytest.mark.parametrize("text", ["", "R", "Shift+R", "Ctrl+Alt+Insert", "Ctrl+CapsLock",
                                  "Ctrl+Alt", "Hyper+R", "Ctrl+Ctrl+R", "Ctrl++R", "Ctrl+Alt+Tab",
                                  "Ctrl+Alt+Banana"])
def test_parse_rejects(text):
    with pytest.raises(HotkeyError):
        parse(text)


def test_defaults_are_valid_and_distinct():
    assert check_all(hotkeys.DEFAULT_HOTKEYS) == {}


def test_duplicate_detected_on_second_action():
    keys = dict(hotkeys.DEFAULT_HOTKEYS, stop="ctrl+alt+shift+r")
    errors = check_all(keys)
    assert list(errors) == ["stop"]
    assert "already used for Start recording" in errors["stop"]


def test_reserved_combination_detected():
    keys = dict(hotkeys.DEFAULT_HOTKEYS, time="Ctrl+Alt+N")
    errors = check_all(keys)
    assert "starts NVDA" in errors["time"]


def test_invalid_text_reported_with_action_name():
    errors = check_all(dict(hotkeys.DEFAULT_HOTKEYS, split="Shift+N"))
    assert errors["split"].startswith("Split into a new part hotkey")


def test_every_reserved_combination_can_match():
    """Regression: 'Win+Alt+R' never matched, because hotkeys are written as Alt+Win+R."""
    from recorder.hotkeys import RESERVED, HotkeyError, parse
    for text in RESERVED:
        try:
            hk = parse(text)
        except HotkeyError:
            continue  # refused already, so it can never be entered
        assert str(hk) == text, text
    assert "Xbox" in check_all(dict(hotkeys.DEFAULT_HOTKEYS, split="Win+Alt+R"))["split"]
