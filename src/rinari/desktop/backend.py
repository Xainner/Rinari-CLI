"""What a desktop backend does, and how an app name is found among the installed ones.

A backend only talks to the system: list the installed apps, launch one,
hand a URI or a path to the system's default handler (or to an app the owner
named), press a media key, read and drive what is playing, list the windows
and act on one. Choosing what the owner meant (matching a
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
# Through the system's media controls, not a key: they know what is playing.
MEDIA_CONTROLS = ("status", "play", "pause")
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
class MediaSession:
    """An app showing media controls (a song, a video), as the system reports it.

    `status`: playing, paused, stopped, changing, opened, closed or unknown.
    `current`: the one the system's media keys act on now.
    """

    app_id: str
    app: str
    title: str
    artist: str
    status: str
    current: bool = False

    def as_dict(self) -> dict:
        row: dict = {"app": self.app, "title": self.title, "status": self.status}
        if self.artist:
            row["artist"] = self.artist
        if self.current:
            row["current"] = True
        return row


@dataclass(frozen=True, slots=True)
class ScreenRect:
    """A monitor's area in physical pixels, as the system reports it."""

    x: int
    y: int
    width: int
    height: int

    def as_dict(self) -> dict:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}


_NO_HANDS = (
    "This system cannot read the screen or use the mouse and keyboard yet: open things "
    "(desktop.open) or handle windows (desktop.windows) instead."
)


class DesktopBackend(ABC):
    """One platform's desktop. Every method raises DesktopError, never an OS error."""

    platform: str = "unknown"
    # How long an opened app or page may take to show its window or new title.
    settle_s: float = 4.0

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

    def open_with(self, app: AppEntry | None, name: str, target: str) -> str:
        """`target` (a link, or an absolute path that exists) with the app the owner named.

        `app` is the installed app that matched `name`, if any. Returns the
        app's name as it was used.
        """
        raise DesktopError(
            "unsupported",
            "This system cannot choose the app here: open it without app and it goes to "
            "its default one.",
        )

    @abstractmethod
    def media_key(self, action: str, times: int = 1) -> None: ...

    def media_sessions(self) -> list[MediaSession]:
        """What shows media controls now, the current one marked."""
        raise DesktopError("unsupported", "This system does not say what is playing.")

    def media_control(self, session: MediaSession, action: str) -> list[MediaSession]:
        """`play` or `pause` on that session; returns the sessions right after."""
        raise DesktopError(
            "unsupported", "This system cannot play or pause one app; press play_pause."
        )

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

    # -- level 3: the screen, the controls and the real mouse and keyboard ----
    # (idea-orbe.md §4.3). Rectangles and points are the screen's physical
    # pixels. A platform without them says so (`unsupported`), and the tools
    # tell the model to open things instead.

    def window_info(self, window_id: int) -> WindowInfo:
        """Any visible window by its id, also one Alt+Tab leaves out (a tool window)."""
        for row in self.windows():
            if row.id == window_id:
                return row
        raise DesktopError("not_found", "No open window has that id; list the windows again.")

    def window_rect(self, window_id: int) -> ScreenRect:
        """What the window shows on screen, without the invisible resize borders."""
        raise DesktopError("unsupported", _NO_HANDS)

    def screens(self) -> list[ScreenRect]:
        """Every monitor's area."""
        raise DesktopError("unsupported", _NO_HANDS)

    def capture(self, area: ScreenRect, window_id: int | None = None) -> bytes:
        """A PNG of `area`; with `window_id`, of that window alone (even behind others)."""
        raise DesktopError("unsupported", _NO_HANDS)

    def controls(
        self, window_id: int, area: ScreenRect, on_screen: bool, limit: int
    ) -> tuple[list, int]:
        """The window's controls worth naming (backend rows with `role`, `name`,
        `rect`, `actions`...) and how many more were left out."""
        raise DesktopError("unsupported", _NO_HANDS)

    def control_action(
        self, handle, action: str, value: str = "", direction: str = "", amount: int = 1
    ) -> dict:
        """Act through a control's own pattern: invoke, toggle, select, expand,
        collapse, set_value, focus or scroll. Returns its state right after."""
        raise DesktopError("unsupported", _NO_HANDS)

    def focused_control(self) -> dict:
        """The control with the keyboard focus: {role, name, password}; {} when
        nothing has it; {"unknown": True} when the app would not say."""
        return {}

    def foreground(self) -> int | None:
        """The window in front, by id."""
        return None

    def window_at(self, x: int, y: int) -> int | None:
        """The top-level window under that point."""
        return None

    def owner_pid(self, window_id: int) -> int | None:
        return None

    def click(self, x: int, y: int, button: str = "left", count: int = 1) -> None:
        raise DesktopError("unsupported", _NO_HANDS)

    def wheel(self, x: int, y: int, direction: str, amount: int) -> None:
        raise DesktopError("unsupported", _NO_HANDS)

    def drag(self, start: tuple[int, int], end: tuple[int, int]) -> None:
        raise DesktopError("unsupported", _NO_HANDS)

    def type_text(self, text: str, still_ok=None) -> int:
        """Type `text` into the window in front; `still_ok()` is asked between
        characters and stops the typing when it says no. Returns how many went."""
        raise DesktopError("unsupported", _NO_HANDS)

    def press(self, keys: list[str], times: int = 1) -> None:
        raise DesktopError("unsupported", _NO_HANDS)

    def last_input(self) -> int | None:
        """The system's mark of the last mouse or keyboard input, anyone's."""
        return None

    def idle_ms(self) -> int | None:
        """How long no one has touched the mouse or the keyboard; None when unknown."""
        return None

    def cursor(self) -> tuple[int, int] | None:
        """Where the mouse pointer is, in physical pixels; None when unknown."""
        return None

    def clipboard_read(self) -> str:
        raise DesktopError("unsupported", _NO_HANDS)

    def clipboard_write(self, text: str) -> None:
        raise DesktopError("unsupported", _NO_HANDS)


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


# Programs that run what they are handed: opening a page or a file «with» one of
# them would run it. Running things is shell.exec, judged as a command.
INTERPRETERS = frozenset(
    {
        "cmd", "powershell", "pwsh", "wt", "windowsterminal", "conhost", "bash", "sh", "zsh",
        "fish", "wsl", "python", "pythonw", "py", "pyw", "node", "deno", "bun", "ruby", "perl",
        "php", "java", "javaw", "wscript", "cscript", "mshta", "rundll32", "regsvr32", "msiexec",
        "reg", "regedit", "schtasks", "sc", "certutil", "bitsadmin", "msbuild", "installutil",
        "forfiles", "explorer", "osascript", "open", "xdg-open", "env", "sudo", "doas",
        "gnome-terminal", "konsole", "xterm", "terminal",
    }
)  # fmt: skip


def refuse_interpreter(program: str) -> None:
    """Raise when `program` (a path or a name) runs what it is handed."""
    stem = os.path.basename(program.replace("\\", "/")).lower()
    stem = stem[:-4] if stem.endswith((".exe", ".com", ".bat", ".cmd")) else stem
    # python3.12, php8, node18: the same program with its version.
    plain = re.sub(r"[\d.]+$", "", stem)
    if stem in INTERPRETERS or plain in INTERPRETERS:
        raise DesktopError(
            "invalid",
            f"{os.path.basename(program)} runs what it is handed: that is a command "
            "(shell.exec), not opening something with an app.",
        )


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
    "INTERPRETERS",
    "MEDIA_ACTIONS",
    "MEDIA_CONTROLS",
    "WINDOW_ACTIONS",
    "AppEntry",
    "DesktopBackend",
    "DesktopError",
    "MediaSession",
    "ScreenRect",
    "WindowInfo",
    "default_backend",
    "has_display",
    "match_apps",
    "normalize",
    "refuse_interpreter",
]
