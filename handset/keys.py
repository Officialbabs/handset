"""What a key held with others means: Control (Command on a Mac) with a letter is a shortcut, the
phone's or the window's, and the rest is typing."""

from __future__ import annotations

import gi

gi.require_version("Gdk", "4.0")
from gi.repository import Gdk  # noqa: E402

from . import system  # noqa: E402

SHIFT, CONTROL, ALT = Gdk.ModifierType.SHIFT_MASK, Gdk.ModifierType.CONTROL_MASK, Gdk.ModifierType.ALT_MASK
SUPER, COMMAND = Gdk.ModifierType.SUPER_MASK, Gdk.ModifierType.META_MASK


def main_held(state: Gdk.ModifierType) -> bool:
    """Whether the key shortcuts are made with is held: Control, or Command on a Mac."""
    return bool(state & (COMMAND if system.NAME == "macOS" else CONTROL))


def shortcut(state: Gdk.ModifierType) -> bool:
    """That key alone (or with Shift), as every shortcut that goes to the phone is."""
    others = CONTROL | ALT | SUPER if system.NAME == "macOS" else ALT | SUPER
    return main_held(state) and not state & others


def typing(state: Gdk.ModifierType) -> bool:
    """Whether a key held so types its character. On a Mac Option makes characters (a British
    keyboard's # is Option+3); on Windows AltGr does, which it reports as Control and Alt."""
    if system.NAME == "macOS":
        return not state & (CONTROL | SUPER | COMMAND)
    if system.NAME == "Windows" and state & CONTROL and state & ALT:
        return True
    return not state & (CONTROL | ALT | SUPER)
