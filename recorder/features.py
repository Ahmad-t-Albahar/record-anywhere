"""Feature switches.

ELAPSED_TIME: the "report elapsed time" action (button, menu item, global
hotkey, time cue and Windows speech, plus its Settings fields). Switched off
while the feature is redesigned. The code is kept; set this
to True to bring every part of it back.
"""
from .hotkeys import ACTIONS

ELAPSED_TIME = False


def active_actions() -> list[str]:
    """Hotkey actions currently offered in the app, in display order."""
    return [a for a in ACTIONS if a != "time" or ELAPSED_TIME]
