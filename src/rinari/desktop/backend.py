"""What a desktop backend does, and how an app name is found among the installed ones.

A backend only talks to the system: list the installed apps, launch one,
hand a URI or a path to the system's default handler, press a media key,
list the windows and act on one. Choosing what the owner meant (matching a
name, telling apart a page from a file) is done once, above it, so every
platform behaves the same.
"""

from __future__ import annotations

import os
import re
import sys
import unicodedata
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

MEDIA_ACTIONS = ("play_pause", "next", "previous", "volume_up", "volume_down", "mute")
WINDOW_ACTIONS = ("focus", "minimize", "maximize", "restore", "close")


class DesktopError(Exception):
    """A desktop action that did not happen, said so the model can act on it.

    `code`: `not_found`, `ambiguous` (`choices` holds the candidates),
    `unsupported` (this system cannot do it) or `failed`.
    """

    def __init__(self, code: str, message: str, *, choices: list[str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.choices = list(choices or [])


@dataclass(frozen=True, slots=True)
class AppEntry:
    name: str
    app_id: str


@dataclass(frozen=True, slots=True)
class WindowInfo:
    id: int
    title: str
    app: str
    minimized: bool = False
    maximized: bool = False
    focused: bool = False
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        state = "minimized" if self.minimized else ("maximized" if self.maximized else "normal")
        return {
            "id": self.id,
            "title": self.title,
            "app": self.app,
            "state": state,
            "focused": self.focused,
        }


@dataclass(frozen=True, slots=True)
class ScreenRect:
    """A monitor's area in physical pixels, as the system reports it."""

    x: int
    y: int
    width: int
    height: int

    def as_dict(self) -> dict:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}


class DesktopBackend(ABC):
    """One platform's desktop. Every method raises DesktopError, never an OS error."""

    platform: str = "unknown"

    @abstractmethod
    def apps(self) -> list[AppEntry]:
        """The apps the owner can start (the Start menu, the applications folder)."""

    @abstractmethod
    def launch_app(self, app: AppEntry) -> None: ...

    def launch_name(self, name: str) -> bool:
        """Let the system find `name` by itself (Windows' App Paths, the PATH).

        Returns False when the system does not know it either.
        """
        return False

    @abstractmethod
    def open_uri(self, uri: str) -> None:
        """A page or a link (`https:`, `mailto:`, `spotify:`...) with its default app."""

    @abstractmethod
    def open_path(self, path: str) -> None:
        """A file with its default app, or a folder in the file explorer."""

    @abstractmethod
    def media_key(self, action: str, times: int = 1) -> None: ...

    @abstractmethod
    def windows(self) -> list[WindowInfo]:
        """The windows the owner would see in Alt+Tab, the focused one marked."""

    @abstractmethod
    def window_action(self, window_id: int, action: str) -> bool:
        """Act on a window. False when the system refused (focus can be refused)."""

    def fullscreen(self) -> ScreenRect | None:
        """The monitor an app fills right now (a game, a video, a slideshow).

        The desktop app hides Rinari's orb on that monitor. None when nothing
        fills a screen, or where the platform cannot tell.
        """
        return None


def normalize(text: str) -> str:
    """Lower case, no accents, words split by single spaces."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()
    return " ".join(re.findall(r"[a-z0-9]+", plain))


def _score(query: str, name: str) -> int:
    if not query or not name:
        return 0
    if name == query:
        return 100
    if name.startswith(query + " ") or name.startswith(query):
        return 80
    words = set(name.split())
    wanted = query.split()
    if all(word in words for word in wanted):
        return 60
    if query in name:
        return 40
    return 0


def match_apps(query: str, apps: list[AppEntry]) -> list[AppEntry]:
    """The installed apps that best match `query`, best first (empty: none)."""
    wanted = normalize(query)
    scored = [(_score(wanted, normalize(app.name)), app) for app in apps]
    best = max((score for score, _ in scored), default=0)
    if best == 0:
        return []
    seen: set[str] = set()
    found: list[AppEntry] = []
    for score, app in sorted(scored, key=lambda pair: (-pair[0], len(pair[1].name))):
        if score != best or app.name in seen:
            continue
        seen.add(app.name)
        found.append(app)
    return found


def has_display() -> bool:
    """Whether this process runs where someone sees a desktop."""
    if sys.platform in ("win32", "darwin"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def default_backend() -> DesktopBackend | None:
    """This system's desktop, or None where there is none to use."""
    if not has_display():
        return None
    if sys.platform == "win32":
        from rinari.desktop.windows import WindowsDesktop

        return WindowsDesktop()
    from rinari.desktop.posix import PosixDesktop

    return PosixDesktop()


__all__ = [
    "MEDIA_ACTIONS",
    "WINDOW_ACTIONS",
    "AppEntry",
    "DesktopBackend",
    "DesktopError",
    "ScreenRect",
    "WindowInfo",
    "default_backend",
    "has_display",
    "match_apps",
    "normalize",
]
