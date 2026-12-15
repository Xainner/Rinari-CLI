"""The owner's desktop, level 1 of Rinari's hands (plan 0.4.6 §8, idea-orbe.md §4.1).

Open an app, a page, a file or a folder (with its default app or one the
owner names); press the media keys, or ask the system what is playing and
play or pause it; list and handle windows. Level 3 (computer use) looks at a
window's controls and a capture, and acts through the controls or the real
mouse and keyboard (`hands`, `uia`, `win_input`, the tools in
`tools.native.desktop_hands`).

`backend.default_backend()` returns the platform's backend, or None where
there is no desktop to use (a server without a display). The owner's switch
«Permitir que Rinari use esta PC» lives in `settings`; off, no conversation
gets these tools.
"""

from __future__ import annotations

from rinari.desktop.backend import (
    MEDIA_ACTIONS,
    MEDIA_CONTROLS,
    WINDOW_ACTIONS,
    AppEntry,
    DesktopBackend,
    DesktopError,
    MediaSession,
    WindowInfo,
    default_backend,
)
from rinari.desktop.settings import (
    allowed,
    confirm_irreversible,
    set_allowed,
    set_confirm_irreversible,
)

__all__ = [
    "MEDIA_ACTIONS",
    "MEDIA_CONTROLS",
    "WINDOW_ACTIONS",
    "AppEntry",
    "DesktopBackend",
    "DesktopError",
    "MediaSession",
    "WindowInfo",
    "allowed",
    "confirm_irreversible",
    "default_backend",
    "set_allowed",
    "set_confirm_irreversible",
]
