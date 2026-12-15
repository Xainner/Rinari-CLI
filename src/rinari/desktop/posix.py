"""Linux and macOS desktops, with the tools those systems already bring.

Opening uses `xdg-open` (Linux) or `open` (macOS), and `gtk-launch` or
`open -a` with an app the owner named. Media and windows use `playerctl`,
`pactl` and `wmctrl` on Linux, and `osascript` for the volume on macOS; where
the tool is missing the action says so instead of failing in the dark.
"""

from __future__ import annotations

import configparser
import os
import shutil
import subprocess
import sys
from pathlib import Path

from rinari.desktop.backend import (
    AppEntry,
    DesktopBackend,
    DesktopError,
    MediaSession,
    WindowInfo,
    refuse_interpreter,
)

_LINUX_MEDIA = {
    "play_pause": ["playerctl", "play-pause"],
    "next": ["playerctl", "next"],
    "previous": ["playerctl", "previous"],
    "volume_up": ["pactl", "set-sink-volume", "@DEFAULT_SINK@", "+5%"],
    "volume_down": ["pactl", "set-sink-volume", "@DEFAULT_SINK@", "-5%"],
    "mute": ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle"],
}
_MAC_VOLUME = {
    "volume_up": "set volume output volume ((output volume of (get volume settings)) + 6)",
    "volume_down": "set volume output volume ((output volume of (get volume settings)) - 6)",
    "mute": "set volume output muted (not (output muted of (get volume settings)))",
}


def _run(argv: list[str], *, wait: bool = True) -> None:
    if shutil.which(argv[0]) is None:
        raise DesktopError("unsupported", f"This system lacks {argv[0]}, which this needs.")
    try:
        if wait:
            done = subprocess.run(argv, capture_output=True, timeout=15, check=False)
            if done.returncode != 0:
                message = done.stderr.decode("utf-8", "replace").strip()[:200]
                raise DesktopError("failed", f"{argv[0]} failed: {message or done.returncode}")
        else:
            subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DesktopError("failed", f"{argv[0]} failed: {exc}") from exc


def _linux_apps() -> list[AppEntry]:
    homes = [Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")]
    homes += [Path(p) for p in (os.environ.get("XDG_DATA_DIRS") or "/usr/share").split(":")]
    found: dict[str, AppEntry] = {}
    for base in homes:
        folder = base / "applications"
        if not folder.is_dir():
            continue
        for entry in sorted(folder.glob("*.desktop")):
            parser = configparser.ConfigParser(interpolation=None, strict=False)
            try:
                parser.read(entry, encoding="utf-8")
                section = parser["Desktop Entry"]
            except (configparser.Error, KeyError, UnicodeDecodeError):
                continue
            if section.get("NoDisplay", "false").lower() == "true":
                continue
            name = section.get("Name", "").strip()
            if name and entry.stem not in found:
                found[entry.stem] = AppEntry(name=name, app_id=entry.stem)
    return list(found.values())


def _mac_apps() -> list[AppEntry]:
    found = []
    for base in (Path("/Applications"), Path.home() / "Applications", Path("/System/Applications")):
        if base.is_dir():
            found += [AppEntry(name=app.stem, app_id=str(app)) for app in base.glob("*.app")]
    return found


class PosixDesktop(DesktopBackend):
    def __init__(self) -> None:
        self.platform = "macos" if sys.platform == "darwin" else "linux"

    def apps(self) -> list[AppEntry]:
        return _mac_apps() if self.platform == "macos" else _linux_apps()

    def launch_app(self, app: AppEntry) -> None:
        if self.platform == "macos":
            _run(["open", "-a", app.app_id])
        else:
            _run(["gtk-launch", app.app_id], wait=False)

    def open_uri(self, uri: str) -> None:
        _run(["open" if self.platform == "macos" else "xdg-open", uri], wait=False)

    def open_path(self, path: str) -> None:
        _run(["open" if self.platform == "macos" else "xdg-open", path], wait=False)

    def open_with(self, app: AppEntry | None, name: str, target: str) -> str:
        if self.platform == "macos":
            where = app.app_id if app else name
            refuse_interpreter(Path(where).stem)
            _run(["open", "-a", where, target])
            return app.name if app else name
        if app is not None:
            refuse_interpreter(app.app_id)
            _run(["gtk-launch", app.app_id, target], wait=False)
            return app.name
        program = shutil.which(name.strip())
        if program is None:
            raise DesktopError("not_found", f"No installed app is called «{name}».")
        refuse_interpreter(program)
        _run([program, target], wait=False)
        return name

    def media_sessions(self) -> list[MediaSession]:
        if self.platform == "macos":
            raise DesktopError("unsupported", "macOS does not say what is playing here yet.")
        if shutil.which("playerctl") is None:
            raise DesktopError("unsupported", "This system lacks playerctl, which says what plays.")
        fmt = "{{playerName}}\t{{lc(status)}}\t{{title}}\t{{artist}}"
        done = subprocess.run(
            ["playerctl", "-a", "metadata", "--format", fmt],
            capture_output=True,
            timeout=15,
            check=False,
        )
        found: list[MediaSession] = []
        for line in done.stdout.decode("utf-8", "replace").splitlines():
            parts = [*line.split("\t"), "", "", "", ""][:4]
            if parts[0]:
                found.append(MediaSession(parts[0], parts[0], parts[2], parts[3], parts[1]))
        playing = next((row for row in found if row.status == "playing"), None)
        current = playing or (found[0] if found else None)
        return [
            MediaSession(row.app_id, row.app, row.title, row.artist, row.status, row is current)
            for row in found
        ]

    def media_control(self, session: MediaSession, action: str) -> list[MediaSession]:
        _run(["playerctl", "-p", session.app_id, action])
        return self.media_sessions()

    def media_key(self, action: str, times: int = 1) -> None:
        for _ in range(max(1, times)):
            if self.platform == "macos":
                script = _MAC_VOLUME.get(action)
                if script is None:
                    raise DesktopError("unsupported", "macOS has no way to press that media key.")
                _run(["osascript", "-e", script])
            else:
                _run(_LINUX_MEDIA[action])

    def windows(self) -> list[WindowInfo]:
        if self.platform == "macos":
            raise DesktopError("unsupported", "Listing windows is not available on macOS yet.")
        if shutil.which("wmctrl") is None:
            raise DesktopError("unsupported", "This system lacks wmctrl, which lists windows.")
        done = subprocess.run(["wmctrl", "-lp"], capture_output=True, timeout=15, check=False)
        found = []
        for line in done.stdout.decode("utf-8", "replace").splitlines():
            parts = line.split(None, 4)
            if len(parts) == 5 and parts[1] != "-1":
                found.append(WindowInfo(id=int(parts[0], 16), title=parts[4], app=parts[3]))
        return found

    def window_action(self, window_id: int, action: str) -> bool:
        if self.platform == "macos":
            raise DesktopError("unsupported", "Handling windows is not available on macOS yet.")
        ref = hex(window_id)
        commands = {
            "focus": ["wmctrl", "-ia", ref],
            "close": ["wmctrl", "-ic", ref],
            "maximize": ["wmctrl", "-ir", ref, "-b", "add,maximized_vert,maximized_horz"],
            "restore": ["wmctrl", "-ir", ref, "-b", "remove,maximized_vert,maximized_horz"],
            "minimize": ["xdotool", "windowminimize", str(window_id)],
        }
        _run(commands[action])
        return True


__all__ = ["PosixDesktop"]
