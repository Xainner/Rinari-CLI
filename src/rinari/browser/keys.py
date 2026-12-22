"""The key events that type a character, as `Input.dispatchKeyEvent` takes them.

A page and Chromium both read the key, not only its text: a "." sent as the key
46 is Delete, and an Enter without its text sends no form. So each character
goes as the key of a US keyboard that makes it; one that keyboard does not have
(an accent, an emoji) goes with its text alone.
"""

from __future__ import annotations

from typing import Any

SHIFT = 8

#: character -> (code, virtual key, needs Shift)
_KEYS: dict[str, tuple[str, int, bool]] = {" ": ("Space", 32, False)}
for _letter in "abcdefghijklmnopqrstuvwxyz":
    _upper = _letter.upper()
    _KEYS[_letter] = (f"Key{_upper}", ord(_upper), False)
    _KEYS[_upper] = (f"Key{_upper}", ord(_upper), True)
for _digit, _symbol in zip("0123456789", ")!@#$%^&*(", strict=True):
    _KEYS[_digit] = (f"Digit{_digit}", ord(_digit), False)
    _KEYS[_symbol] = (f"Digit{_digit}", ord(_digit), True)
for _plain, _shifted, _code, _virtual in (
    (";", ":", "Semicolon", 186),
    ("=", "+", "Equal", 187),
    (",", "<", "Comma", 188),
    ("-", "_", "Minus", 189),
    (".", ">", "Period", 190),
    ("/", "?", "Slash", 191),
    ("`", "~", "Backquote", 192),
    ("[", "{", "BracketLeft", 219),
    ("\\", "|", "Backslash", 220),
    ("]", "}", "BracketRight", 221),
    ("'", '"', "Quote", 222),
):
    _KEYS[_plain] = (_code, _virtual, False)
    _KEYS[_shifted] = (_code, _virtual, True)


def _press(key: str, text: str, code: str, virtual: int, shift: bool) -> list[dict[str, Any]]:
    named = {"key": key, "windowsVirtualKeyCode": virtual}
    if code:
        named["code"] = code
    if shift:
        named["modifiers"] = SHIFT
    return [{"type": "keyDown", "text": text, **named}, {"type": "keyUp", **named}]


def enter(*, shift: bool = False) -> list[dict[str, Any]]:
    """Enter as a person presses it: it sends the form or the message."""
    return _press("Enter", "\r", "Enter", 13, shift)


def key_events(char: str) -> list[dict[str, Any]]:
    """What typing one character is. A line break is Shift+Enter, which breaks the
    line where Enter alone would send; a tab is its text, since the key would
    leave the field."""
    if char == "\n":
        return enter(shift=True)
    if char == "\t":
        return [{"type": "char", "text": char}]
    code, virtual, shift = _KEYS.get(char, ("", 0, False))
    return _press(char, char, code, virtual, shift)
