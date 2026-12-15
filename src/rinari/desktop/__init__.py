"""The owner's desktop, level 1 of Rinari's hands (plan 0.4.6 §8, idea-orbe.md §4.1).

Open an app, a page, a file or a folder (with its default app or one the
owner names); press the media keys, or ask the system what is playing and
play or pause it; list and handle windows. Nothing here reads the screen or moves the mouse: that is
level 3 (computer use).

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
from rinari.desktop.settings import allowed, set_allowed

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
    "default_backend",
    "set_allowed",
]
