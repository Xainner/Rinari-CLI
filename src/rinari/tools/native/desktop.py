"""`desktop.*`: open things, press media keys and handle windows on the owner's PC.

Level 1 of Rinari's hands (plan 0.4.6 §8, idea-orbe.md §4.1). Nothing here
reads the screen or moves the mouse. The host (`DesktopHost`) is given to a
local turn only when the owner's switch «Permitir que Rinari use esta PC» is
on and this system has a desktop. Any chat finds the tools with
`capability.search`; Presencia has them loaded (CU-5, the owner's decision).
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rinari.desktop.backend import (
    MEDIA_ACTIONS,
    MEDIA_CONTROLS,
    WINDOW_ACTIONS,
    AppEntry,
    DesktopBackend,
    DesktopError,
    MediaSession,
    match_apps,
    normalize,
)
from rinari.tools.definition import (
    RISK_LOW,
    RISK_MEDIUM,
    SIDE_EFFECT_LOCAL_REVERSIBLE,
    ClassifiedAction,
    ToolDefinition,
    ToolErrorCode,
    ToolErrorInfo,
    ToolResult,
)

OPEN_DESCRIPTION = (
    "Open something on the owner's PC with its usual app: an installed app by its name "
    "(«Spotify», «Calculadora»), a web page or a link in the default browser, or a file or "
    "folder. app opens the page, file or folder with that installed app instead "
    "(«Chrome», «VLC»). To play a song or a video, find its page (web.search) and open its "
    "URL: no clicking needed. kind says how to read target (app, url, path); auto guesses. "
    "A name that fits several apps returns them to choose from. The result's window is the "
    "window that appeared or changed; without one, nothing showed yet: look (desktop.windows, "
    "or desktop.media status for something that plays) before saying it is open."
)
MEDIA_DESCRIPTION = (
    "Media on the owner's PC. status says what plays now: each app showing media controls, "
    "its title and whether it is playing or paused (the way to know a song or a video really "
    "plays). play and pause act on the app playing now, or on app, and leave it alone if it "
    "already is: use them rather than play_pause, which flips blindly. Keys: play_pause, "
    "next, previous, volume_up, volume_down, mute; steps repeats a volume key (each press is "
    "about 2%)."
)
WINDOWS_DESCRIPTION = (
    "The owner's open windows. list gives each one's id, title, app, state and whether it "
    "has the focus. focus, minimize, maximize, restore or close act on one, by its id from "
    "the list or by a piece of its title that only it has. close asks the app to close, as "
    "its X button does: it may ask to save."
)

# The line beside these tools in a chat's list of tools on demand: the owner's
# own apps are these, not Rinari's browser (a separate one inside the app).
PACK_NOTE = (
    "The owner's own PC and apps: «my Chrome», «my Spotify», «on my PC» mean these, not your "
    "browser.* (a separate browser inside the app). Say something is open or playing only "
    "once desktop.open's window or desktop.media status shows it."
)

_SCHEME = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]+):")
_DRIVE = re.compile(r"^[a-zA-Z]:[\\/]")
_BLOCKED_SCHEMES = frozenset({"javascript", "data", "vbscript", "about"})
_WEB_SCHEMES = frozenset({"http", "https"})
# Opening one of these runs a program or a script: it is judged as a command.
_RUNS = frozenset(
    {
        ".exe", ".bat", ".cmd", ".com", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse",
        ".wsf", ".wsh", ".msi", ".msp", ".scr", ".pif", ".hta", ".cpl", ".reg", ".sh",
        ".command", ".jar", ".py", ".pyw",
    }
)  # fmt: skip
_CHOICES_SHOWN = 8


@dataclass(slots=True)
class DesktopHost:
    """The desktop a turn may use. `loaded`: its tools are in the fixed list.

    `confirm`: what cannot be undone beyond this PC (send, buy, publish,
    delete) asks the owner first (RC-2, on by default). `hands`: the turn's
    last look and whether the owner took the mouse back (level 3).
    """

    backend: DesktopBackend
    loaded: bool = False
    confirm: bool = True
    hands: Any = None


def _looks_like_path(text: str) -> bool:
    return bool(
        _DRIVE.match(text)
        or text.startswith(("\\\\", "/", "~", "./", "../", ".\\", "..\\"))
        or "/" in text
        or "\\" in text
    )


def _read(target: str, kind: str) -> tuple[str, str]:
    """(how, what): how is `url`, `path` or `app`. Never touches the disk."""
    text = target.strip()
    if kind == "auto":
        scheme = _SCHEME.match(text)
        if scheme and not _DRIVE.match(text):
            kind = "url"
        elif _looks_like_path(text):
            kind = "path"
        else:
            kind = "app"
    if kind == "url":
        scheme = _SCHEME.match(text)
        if scheme is None:
            return "url", "https://" + text.lstrip("/")
        if scheme.group(1).lower() == "file":
            from urllib.parse import unquote, urlparse

            parsed = urlparse(text)
            path = unquote(parsed.path)
            if _DRIVE.match(path.lstrip("/")):
                path = path.lstrip("/")
            return "path", path
    return kind, text


def _how(args: dict) -> tuple[str, str]:
    """`_read`, knowing that with app a bare name is a file to hand it, not an app."""
    kind = str(args.get("kind") or "auto")
    how, what = _read(str(args.get("target") or ""), kind)
    if how == "app" and kind == "auto" and str(args.get("app") or "").strip():
        how = "path"
    return how, what


def _classify_open(args: dict) -> list[ClassifiedAction]:
    how, what = _how(args)
    act = ClassifiedAction("desktop.act", what)
    if how == "url":
        scheme = (_SCHEME.match(what).group(1) if _SCHEME.match(what) else "").lower()
        if scheme in _WEB_SCHEMES:
            return [ClassifiedAction("network.outbound", what), act]
        return [act]
    if how == "path" and Path(what).suffix.lower() in _RUNS:
        return [ClassifiedAction("shell.exec", f'start "" "{what}"'), act]
    return [act]


def _error(exc: DesktopError) -> ToolResult:
    code = {
        "not_found": ToolErrorCode.NOT_FOUND,
        "ambiguous": ToolErrorCode.INVALID_ARGUMENT,
        "invalid": ToolErrorCode.INVALID_ARGUMENT,
        "unsupported": ToolErrorCode.UNSUPPORTED,
    }.get(exc.code, ToolErrorCode.DEPENDENCY_ERROR)
    details = {"choices": exc.choices} if exc.choices else None
    return ToolResult(
        ok=False,
        error=ToolErrorInfo(code=code, message=exc.message, retryable=False, details=details),
    )


# After opening: how often to look at the windows, and how many looks in a row
# the same window and title must hold to count as settled (a page's title
# changes once it loads).
_POLL_S = 0.25
_STABLE_LOOKS = 3


def _pick_app(name: str, backend: DesktopBackend) -> AppEntry | None:
    """The installed app the owner meant, None when none fits; several raise."""
    found = match_apps(name, backend.apps())
    if len(found) > 1 and normalize(found[0].name) != normalize(name):
        names = [app.name for app in found[:_CHOICES_SHOWN]]
        raise DesktopError(
            "ambiguous",
            f"Several apps fit «{name}»: {', '.join(names)}. Call again with the full name.",
            choices=names,
        )
    return found[0] if found else None


def _checked_url(what: str) -> str:
    scheme = _SCHEME.match(what)
    if scheme and scheme.group(1).lower() in _BLOCKED_SCHEMES:
        raise DesktopError("invalid", "That kind of link is not opened on the owner's PC.")
    return what


def _existing_path(what: str, ctx: Any) -> Path:
    path = Path(os.path.expandvars(os.path.expanduser(what)))
    if not path.is_absolute():
        path = Path(getattr(ctx, "cwd", None) or Path.cwd()) / path
    if not path.exists():
        raise DesktopError("not_found", f"There is no file or folder at {path}.")
    return path


def _windows_now(backend: DesktopBackend) -> dict[int, str] | None:
    try:
        return {row.id: row.title for row in backend.windows()}
    except Exception:
        return None


def _appeared(backend: DesktopBackend, before: dict[int, str] | None) -> dict[str, Any]:
    """The window that appeared or changed title after opening, once it settles.

    So the model says «opened» from what the system shows, not from having
    asked (a page that opened in a tab behind, an app still starting).
    """
    if before is None:
        return {}
    deadline = time.monotonic() + max(0.0, float(getattr(backend, "settle_s", 0.0)))
    last = None
    seen: tuple[int, str] | None = None
    stable = 0
    while True:
        try:
            rows = backend.windows()
        except Exception:
            break
        changed = [row for row in rows if before.get(row.id) != row.title]
        pick = next((row for row in changed if row.focused), changed[0] if changed else None)
        if pick is not None:
            key = (pick.id, pick.title)
            stable = stable + 1 if key == seen else 1
            seen, last = key, pick
            if stable >= _STABLE_LOOKS:
                break
        if time.monotonic() >= deadline:
            break
        time.sleep(_POLL_S)
    if last is not None:
        return {"window": {"title": last.title, "app": last.app}}
    return {
        "window": None,
        "note": "No window appeared or changed yet: it may still be loading or have opened "
        "behind another. Look with desktop.windows (or desktop.media status for something "
        "that plays) before saying it is open.",
    }


def _open(host: DesktopHost, args: dict, ctx: Any) -> ToolResult:
    how, what = _how(args)
    app_name = str(args.get("app") or "").strip()
    backend = host.backend
    before = _windows_now(backend)
    try:
        if app_name:
            if how == "app":
                raise DesktopError(
                    "invalid",
                    "app opens a page, a file or a folder with that app; to start the app "
                    "itself, put its name in target.",
                )
            if how == "url":
                target, kind = _checked_url(what), "url"
            else:
                path = _existing_path(what, ctx)
                target, kind = str(path), ("folder" if path.is_dir() else "file")
            used = backend.open_with(_pick_app(app_name, backend), app_name, target)
            data: dict[str, Any] = {"opened": target, "kind": kind, "app": used}
        elif how == "url":
            target = _checked_url(what)
            backend.open_uri(target)
            data = {"opened": target, "kind": "url"}
        elif how == "path":
            path = _existing_path(what, ctx)
            backend.open_path(str(path))
            data = {"opened": str(path), "kind": "folder" if path.is_dir() else "file"}
        else:
            app = _pick_app(what, backend)
            if app is not None:
                backend.launch_app(app)
                data = {"opened": app.name, "kind": "app"}
            elif backend.launch_name(what):
                data = {"opened": what, "kind": "app"}
            else:
                raise DesktopError(
                    "not_found",
                    f"No installed app is called «{what}». If it is a web service, open its "
                    "page (kind: url).",
                )
    except DesktopError as exc:
        return _error(exc)
    data.update(_appeared(backend, before))
    return ToolResult(ok=True, data=data)


_NOTHING_PLAYS = (
    "No app shows media controls now (nothing open that plays, or a page still loading). "
    "Wait a moment and look again with status, or press play_pause."
)


def _pick_session(rows: list[MediaSession], app: str, action: str) -> MediaSession:
    if not rows:
        raise DesktopError("not_found", _NOTHING_PLAYS)
    if app.strip():
        wanted = normalize(app)
        found = [
            row
            for row in rows
            if wanted
            and (
                wanted in normalize(row.app)
                or wanted in normalize(row.app_id)
                or wanted in normalize(row.title)
            )
        ]
        if not found:
            names = ", ".join(row.app for row in rows)
            raise DesktopError("not_found", f"No app showing media controls fits «{app}»: {names}.")
        current = [row for row in found if row.current]
        if len(found) > 1 and not current:
            names = [f"{row.app}: {row.title}" for row in found[:_CHOICES_SHOWN]]
            raise DesktopError(
                "ambiguous", f"Several fit «{app}»: {'; '.join(names)}.", choices=names
            )
        return (current or found)[0]
    if action == "pause":
        playing = [row for row in rows if row.status == "playing"]
        if playing:
            return next((row for row in playing if row.current), playing[0])
    return next((row for row in rows if row.current), rows[0])


def _media(host: DesktopHost, args: dict, _ctx: Any) -> ToolResult:
    action = str(args.get("action") or "")
    backend = host.backend
    try:
        if action == "status":
            rows = backend.media_sessions()
            data: dict[str, Any] = {"action": action, "sessions": [row.as_dict() for row in rows]}
            playing = [row for row in rows if row.status == "playing"]
            if playing:
                data["playing"] = playing[0].as_dict()
            if not rows:
                data["note"] = _NOTHING_PLAYS
            return ToolResult(ok=True, data=data)
        if action in ("play", "pause"):
            session = _pick_session(backend.media_sessions(), str(args.get("app") or ""), action)
            wanted = "playing" if action == "play" else "paused"
            if session.status == wanted:
                return ToolResult(
                    ok=True, data={"action": action, "already": True, "session": session.as_dict()}
                )
            after = next(
                (
                    row
                    for row in backend.media_control(session, action)
                    if row.app_id == session.app_id
                ),
                None,
            )
            data = {"action": action, "session": (after or session).as_dict()}
            if after is None:
                data["note"] = f"{session.app} stopped showing media controls."
            elif after.status != wanted:
                data["note"] = f"{session.app} took it but still reports {after.status}."
            return ToolResult(ok=True, data=data)
        steps = int(args.get("steps") or 1) if action in ("volume_up", "volume_down") else 1
        backend.media_key(action, steps)
    except DesktopError as exc:
        return _error(exc)
    return ToolResult(ok=True, data={"action": action, "steps": steps})


def _pick_window(backend: DesktopBackend, ref: str) -> Any:
    rows = backend.windows()
    text = ref.strip()
    if text.isdigit():
        for row in rows:
            if row.id == int(text):
                return row
        raise DesktopError("not_found", "No open window has that id; list the windows again.")
    wanted = normalize(text)
    found = [row for row in rows if wanted and wanted in normalize(row.title)]
    if not found:
        raise DesktopError("not_found", f"No open window's title has «{text}».")
    if len(found) > 1:
        names = [f"{row.id}: {row.title}" for row in found[:_CHOICES_SHOWN]]
        raise DesktopError(
            "ambiguous",
            f"Several windows fit «{text}»; use one's id: {'; '.join(names)}.",
            choices=names,
        )
    return found[0]


def _windows(host: DesktopHost, args: dict, _ctx: Any) -> ToolResult:
    action = str(args.get("action") or "list")
    try:
        if action == "list":
            rows = [row.as_dict() for row in host.backend.windows()]
            return ToolResult(ok=True, data={"windows": rows, "count": len(rows)})
        ref = str(args.get("window") or "")
        if not ref.strip():
            raise DesktopError("invalid", f"{action} needs window: an id from list.")
        row = _pick_window(host.backend, ref)
        done = host.backend.window_action(row.id, action)
    except DesktopError as exc:
        return _error(exc)
    data: dict[str, Any] = {
        "window": {"id": row.id, "title": row.title, "app": row.app},
        "action": action,
        "done": bool(done),
    }
    if not done and action == "focus":
        data["note"] = (
            "Windows did not bring it to the front (it keeps another app in front while the "
            "owner uses it); it is restored and waiting in the taskbar."
        )
    elif not done:
        data["note"] = "Windows did not take the request."
    return ToolResult(ok=True, data=data)


def _classify_media(args: dict) -> ClassifiedAction:
    action = str(args.get("action") or "")
    if action == "status":
        return ClassifiedAction("desktop.read")
    return ClassifiedAction("desktop.act", action)


def _classify_windows(args: dict) -> ClassifiedAction:
    action = str(args.get("action") or "list")
    if action == "list":
        return ClassifiedAction("desktop.read")
    if action == "close":
        return ClassifiedAction("desktop.close", str(args.get("window") or ""))
    return ClassifiedAction("desktop.act", str(args.get("window") or ""))


def desktop_tools(host: DesktopHost | None) -> list[ToolDefinition]:
    """Level 1 (open, media, windows) and level 3 (look and act: `desktop_hands`)."""
    from rinari.tools.native.desktop_hands import hands_tools

    return [*_level_one(host), *hands_tools(host)]


def desktop_note() -> str:
    """The desktop pack's one line in the list of tools on demand (both levels)."""
    from rinari.tools.native.desktop_hands import HANDS_NOTE

    return f"{PACK_NOTE} {HANDS_NOTE}"


def _level_one(host: DesktopHost | None) -> list[ToolDefinition]:
    loaded = bool(getattr(host, "loaded", False))
    common: dict[str, Any] = {
        "namespace": "desktop",
        "always_loaded": loaded,
        "manifest": {"source": "desktop", "pack_note": desktop_note()},
    }

    def bound(run):
        return lambda args, ctx: run(host, args or {}, ctx)

    return [
        ToolDefinition(
            name="desktop.open",
            description=OPEN_DESCRIPTION,
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["target"],
                "properties": {
                    "target": {"type": "string", "minLength": 1, "maxLength": 2000},
                    "kind": {"type": "string", "enum": ["auto", "app", "url", "path"]},
                    "app": {"type": "string", "minLength": 1, "maxLength": 200},
                },
            },
            risk=RISK_MEDIUM,
            side_effects=SIDE_EFFECT_LOCAL_REVERSIBLE,
            idempotent=False,
            handler=bound(_open),
            classify=lambda args: _classify_open(args)[-1],
            classify_many=_classify_open,
            capabilities=("desktop.act",),
            timeout_ms=45_000,
            **common,
        ),
        ToolDefinition(
            name="desktop.media",
            description=MEDIA_DESCRIPTION,
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": [*MEDIA_CONTROLS, *MEDIA_ACTIONS]},
                    "app": {"type": "string", "maxLength": 200},
                    "steps": {"type": "integer", "minimum": 1, "maximum": 25},
                },
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_LOCAL_REVERSIBLE,
            idempotent=False,
            handler=bound(_media),
            classify=_classify_media,
            capabilities=("desktop.read", "desktop.act"),
            timeout_ms=15_000,
            **common,
        ),
        ToolDefinition(
            name="desktop.windows",
            description=WINDOWS_DESCRIPTION,
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list", *WINDOW_ACTIONS]},
                    "window": {"type": "string", "maxLength": 300},
                },
            },
            risk=RISK_MEDIUM,
            side_effects=SIDE_EFFECT_LOCAL_REVERSIBLE,
            idempotent=False,
            handler=bound(_windows),
            classify=_classify_windows,
            capabilities=("desktop.read", "desktop.act", "desktop.close"),
            timeout_ms=15_000,
            **common,
        ),
    ]


__all__ = ["DesktopHost", "desktop_tools"]
