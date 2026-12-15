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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rinari.desktop.backend import (
    MEDIA_ACTIONS,
    WINDOW_ACTIONS,
    DesktopBackend,
    DesktopError,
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
    "folder. To play a song or a video, find its page (web.search) and open its URL: no "
    "clicking needed. kind says how to read target (app, url, path); auto guesses. A name "
    "that fits several apps returns them to choose from."
)
MEDIA_DESCRIPTION = (
    "Press a media key on the owner's PC: play_pause, next, previous, volume_up, "
    "volume_down or mute. steps repeats a volume key (each press is about 2%)."
)
WINDOWS_DESCRIPTION = (
    "The owner's open windows. list gives each one's id, title, app, state and whether it "
    "has the focus. focus, minimize, maximize, restore or close act on one, by its id from "
    "the list or by a piece of its title that only it has. close asks the app to close, as "
    "its X button does: it may ask to save."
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
    """The desktop a turn may use. `loaded`: its tools are in the fixed list."""

    backend: DesktopBackend
    loaded: bool = False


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


def _classify_open(args: dict) -> list[ClassifiedAction]:
    target = str(args.get("target") or "")
    how, what = _read(target, str(args.get("kind") or "auto"))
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


def _open(host: DesktopHost, args: dict, ctx: Any) -> ToolResult:
    how, what = _read(str(args.get("target") or ""), str(args.get("kind") or "auto"))
    backend = host.backend
    try:
        if how == "url":
            scheme = _SCHEME.match(what)
            if scheme and scheme.group(1).lower() in _BLOCKED_SCHEMES:
                raise DesktopError("invalid", "That kind of link is not opened on the owner's PC.")
            backend.open_uri(what)
            return ToolResult(ok=True, data={"opened": what, "kind": "url"})
        if how == "path":
            path = Path(os.path.expandvars(os.path.expanduser(what)))
            if not path.is_absolute():
                path = Path(getattr(ctx, "cwd", None) or Path.cwd()) / path
            if not path.exists():
                raise DesktopError("not_found", f"There is no file or folder at {path}.")
            backend.open_path(str(path))
            kind = "folder" if path.is_dir() else "file"
            return ToolResult(ok=True, data={"opened": str(path), "kind": kind})
        found = match_apps(what, backend.apps())
        if len(found) > 1 and normalize(found[0].name) != normalize(what):
            names = [app.name for app in found[:_CHOICES_SHOWN]]
            raise DesktopError(
                "ambiguous",
                f"Several apps fit «{what}»: {', '.join(names)}. Call again with the full name.",
                choices=names,
            )
        if found:
            backend.launch_app(found[0])
            return ToolResult(ok=True, data={"opened": found[0].name, "kind": "app"})
        if backend.launch_name(what):
            return ToolResult(ok=True, data={"opened": what, "kind": "app"})
        raise DesktopError(
            "not_found",
            f"No installed app is called «{what}». If it is a web service, open its page "
            "(kind: url).",
        )
    except DesktopError as exc:
        return _error(exc)


def _media(host: DesktopHost, args: dict, _ctx: Any) -> ToolResult:
    action = str(args.get("action") or "")
    steps = int(args.get("steps") or 1) if action in ("volume_up", "volume_down") else 1
    try:
        host.backend.media_key(action, steps)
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


def _classify_windows(args: dict) -> ClassifiedAction:
    action = str(args.get("action") or "list")
    if action == "list":
        return ClassifiedAction("desktop.read")
    if action == "close":
        return ClassifiedAction("desktop.close", str(args.get("window") or ""))
    return ClassifiedAction("desktop.act", str(args.get("window") or ""))


def desktop_tools(host: DesktopHost | None) -> list[ToolDefinition]:
    loaded = bool(getattr(host, "loaded", False))
    common: dict[str, Any] = {
        "namespace": "desktop",
        "always_loaded": loaded,
        "manifest": {"source": "desktop"},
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
                    "action": {"type": "string", "enum": list(MEDIA_ACTIONS)},
                    "steps": {"type": "integer", "minimum": 1, "maximum": 25},
                },
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_LOCAL_REVERSIBLE,
            idempotent=False,
            handler=bound(_media),
            classify=lambda args: ClassifiedAction("desktop.act", str(args.get("action") or "")),
            capabilities=("desktop.act",),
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
