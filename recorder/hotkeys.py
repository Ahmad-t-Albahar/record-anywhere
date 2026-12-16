"""Global hotkey parsing, formatting and conflict detection (no wx import here).

A hotkey is written as text, e.g. "Ctrl+Alt+Shift+R", because a typed text field
is easier to use with a screen reader than a key-capture control.
"""
from __future__ import annotations

from dataclasses import dataclass

# Windows RegisterHotKey modifier flags.
MOD_ALT = 0x1
MOD_CONTROL = 0x2
MOD_SHIFT = 0x4
MOD_WIN = 0x8

_MODIFIER_NAMES = {
    "ctrl": MOD_CONTROL, "control": MOD_CONTROL,
    "alt": MOD_ALT,
    "shift": MOD_SHIFT,
    "win": MOD_WIN, "windows": MOD_WIN,
}
_MODIFIER_ORDER = [(MOD_CONTROL, "Ctrl"), (MOD_ALT, "Alt"), (MOD_SHIFT, "Shift"), (MOD_WIN, "Win")]

# Key name -> Windows virtual-key code.
KEYS: dict[str, int] = {}
for _c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789":
    KEYS[_c] = ord(_c)
for _n in range(1, 13):
    KEYS[f"F{_n}"] = 0x6F + _n
KEYS.update({
    "Space": 0x20, "PageUp": 0x21, "PageDown": 0x22, "End": 0x23, "Home": 0x24,
    "Left": 0x25, "Up": 0x26, "Right": 0x27, "Down": 0x28,
    "Pause": 0x13, "Backspace": 0x08,
})
_KEY_LOOKUP = {k.lower(): k for k in KEYS}
_KEY_ALIASES = {"pgup": "PageUp", "pgdn": "PageDown", "spacebar": "Space"}

# Keys never allowed as the main key: NVDA modifiers, and keys that break typing.
FORBIDDEN_KEYS = {"insert", "capslock", "caps lock", "numpad0", "numpadinsert",
                  "escape", "esc", "tab", "enter", "return", "delete", "del"}

# Combinations used by Windows or NVDA that an app must not take.
RESERVED = {
    "Ctrl+Alt+N": "starts NVDA",
    "Ctrl+Alt+Delete": "Windows security screen",
    "Ctrl+Shift+Esc": "Task Manager",
    "Alt+F4": "closes the active window",
    "Alt+Space": "window menu",
    "Ctrl+Alt+Left": "rotates the screen on some laptops",
    "Ctrl+Alt+Right": "rotates the screen on some laptops",
    "Ctrl+Alt+Up": "rotates the screen on some laptops",
    "Ctrl+Alt+Down": "rotates the screen on some laptops",
    "Alt+Win+R": "Xbox Game Bar recording",  # written in the order str(Hotkey) uses
    "Win+L": "locks Windows",
    "Win+D": "shows the desktop",
    "Win+H": "Windows voice typing",
}

ACTIONS = ["start", "pause", "stop", "split", "time"]
ACTION_LABELS = {
    "start": "Start recording",
    "pause": "Pause or resume",
    "stop": "Stop recording",
    "split": "Split into a new part",
    "time": "Report elapsed time",
}
DEFAULT_HOTKEYS = {
    "start": "Ctrl+Alt+Shift+R",
    "pause": "Ctrl+Alt+Shift+P",
    "stop": "Ctrl+Alt+Shift+S",
    "split": "Ctrl+Alt+Shift+N",
    "time": "Ctrl+Alt+Shift+T",
}


class HotkeyError(ValueError):
    """The text is not a usable hotkey. The message is user-facing."""


@dataclass(frozen=True)
class Hotkey:
    modifiers: int
    key: str  # canonical key name from KEYS

    @property
    def vk(self) -> int:
        return KEYS[self.key]

    def __str__(self) -> str:
        parts = [name for flag, name in _MODIFIER_ORDER if self.modifiers & flag]
        return "+".join(parts + [self.key])


def parse(text: str) -> Hotkey:
    """Parse "Ctrl+Alt+Shift+R" (any case, spaces allowed) into a Hotkey."""
    cleaned = text.strip()
    if not cleaned:
        raise HotkeyError("is empty")
    tokens = [t.strip() for t in cleaned.replace(" ", "").split("+")]
    if any(not t for t in tokens):
        raise HotkeyError(f"“{text}” is not a valid key combination")
    *mod_tokens, key_token = tokens
    modifiers = 0
    for tok in mod_tokens:
        flag = _MODIFIER_NAMES.get(tok.lower())
        if flag is None:
            raise HotkeyError(f"“{tok}” is not a modifier. Use Ctrl, Alt, Shift or Win")
        if modifiers & flag:
            raise HotkeyError(f"“{tok}” appears twice")
        modifiers |= flag
    low = key_token.lower()
    if low in FORBIDDEN_KEYS:
        raise HotkeyError(f"{key_token} can't be used: it is an NVDA or editing key")
    if low in _MODIFIER_NAMES:
        raise HotkeyError("must end with a key, not a modifier")
    key = _KEY_LOOKUP.get(low) or _KEY_ALIASES.get(low)
    if key is None:
        raise HotkeyError(f"“{key_token}” is not a supported key. Use a letter, digit, F1 to F12, "
                          "or Space, Home, End, PageUp, PageDown, arrow keys, Pause, Backspace")
    if not modifiers & (MOD_CONTROL | MOD_ALT | MOD_WIN):
        raise HotkeyError("needs Ctrl, Alt or Win, otherwise it would block normal typing")
    return Hotkey(modifiers, key)


def check_all(texts: dict[str, str], actions: list[str] | None = None) -> dict[str, str]:
    """Validate a full set of action -> hotkey text.

    Returns action -> user-facing error message (empty dict means no conflicts).
    Registration conflicts with other programs are found later by Windows.
    """
    errors: dict[str, str] = {}
    seen: dict[Hotkey, str] = {}
    for action in actions or ACTIONS:
        text = texts.get(action, "")
        label = ACTION_LABELS[action]
        try:
            hk = parse(text)
        except HotkeyError as exc:
            errors[action] = f"{label} hotkey {exc}."
            continue
        reason = RESERVED.get(str(hk))
        if reason:
            errors[action] = f"{label} hotkey {hk} is reserved: {reason}."
            continue
        if hk in seen:
            other = ACTION_LABELS[seen[hk]]
            errors[action] = f"{label} hotkey {hk} is already used for {other}."
            continue
        seen[hk] = action
    return errors
