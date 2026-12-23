"""What a permission is about, as data a person can be shown.

A client writes its own words in the owner's language, so nothing here is a
sentence: kinds, codes and the values themselves. What a grant covers is read
from the very target it is matched by (`policy.approvals`), never from a
description, so the list and the card cannot promise less than is allowed.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import urlsplit

from rinari.policy.approvals import (
    _EXACT,
    PATH_BOUND,
    ApprovalRequest,
    lasting_target,
    session_binding,
)
from rinari.policy.engine import REMOTE_SCRIPT, remote_actions


def reaches_children(capability: str) -> bool:
    """Whether a conversation opened from this one starts with a copy of the
    grant. Writing to other conversations is each one's own."""
    return capability != "session.message"


def coverage(capability: str, rule_id: str | None, target: str | None) -> dict[str, Any]:
    """What a grant kept with `target` covers: `kind` and the `values` it is
    limited to.

    any         every call the rule asks about (or the capability, without a rule)
    next        the next call, and from then on only the folders that one used
                (kept from before a grant named them)
    paths       those folders with what is inside them, or those files
    command     that exact command (in `folder` when it names one)
    app         that `effect` in that app (in any, when it names none)
    host, tool  that destination, that connector tool
    exact       that same target, byte for byte

    (`call`, in an answer that keeps nothing: this one call.)
    """
    if capability == "desktop.commit":
        effect, _, app = (target or "send|").partition("|")
        return {"kind": "app", "values": [app] if app else [], "effect": effect}
    if target is None:
        return {"kind": "next" if rule_id in PATH_BOUND else "any", "values": []}
    if target.startswith(_EXACT):
        folder, _, command = target[len(_EXACT) :].partition("|")
        return {"kind": "command", "values": [command], "folder": folder or None}
    if rule_id in PATH_BOUND or capability in ("fs.read", "fs.write", "git.local"):
        return {"kind": "paths", "values": target.split("\n")}
    if capability == "shell.exec":
        return {"kind": "command", "values": [target], "folder": None}
    if capability == "network.outbound":
        return {"kind": "host", "values": [target]}
    if capability.startswith("mcp."):
        return {"kind": "tool", "values": [target]}
    return {"kind": "exact", "values": [target]}


def describe(
    tool: str,
    action: Any,
    request: ApprovalRequest,
    *,
    arguments: dict[str, Any],
    folder: str | None = None,
    files: Sequence[str] = (),
    page: Callable[[], dict[str, Any] | None] = lambda: None,
) -> dict[str, Any]:
    """What `request` asks for: the action, what it touches, the computer that
    acts, the other machines a command connects to (`reaches`, absent when it
    connects to none) and what each answer allows. Read from the call that will run (its
    classified `action` and `arguments`), never from what the model says of it.

    `machine` is the computer of this Engine, which runs every call, also one
    that connects to others: who knows its name fills it in.
    """
    reaches = _reaches(action, request)
    return {
        "action": {
            "tool": tool,
            "capability": request.capability,
            "rule_id": request.rule_id,
            **({"mode": action.mode or "read"} if request.capability == "network.outbound" else {}),
            **_declared(request),
        },
        "resource": _resource(action, request, arguments, folder, files, page),
        "machine": None,
        **({"reaches": reaches} if reaches else {}),
        "durations": [_duration(request, choice) for choice in request.choices if choice != "deny"],
    }


def _declared(request: ApprovalRequest) -> dict[str, str]:
    """The effect of an irreversible action on this PC is the one thing here
    the model declares: what it does is `resource.control`."""
    if request.capability != "desktop.commit" or "|" not in (request.target or ""):
        return {}
    return {"declared_effect": str(request.target).partition("|")[0]}


def _resource(action, request, arguments, folder, files, page) -> dict[str, Any]:
    capability, target = request.capability, request.target
    shown = [target] if target else []
    if capability in ("fs.read", "fs.write", "git.local"):
        return {"kind": "paths", "values": shown}
    if capability == "shell.exec":
        # What runs wholly over there (`ssh.run`) has no folder of this computer.
        here = {} if getattr(action, "shell", None) == REMOTE_SCRIPT else {"folder": folder}
        return {"kind": "command", "values": shown, **here}
    if capability == "network.outbound":
        # Host and method, as the card's text: a full address may carry a secret
        # in its path or query (a webhook's is its path).
        method = arguments.get("method")
        return {
            "kind": "host",
            "values": shown,
            **({"method": method.upper()} if isinstance(method, str) and method else {}),
        }
    if capability.startswith("browser."):
        where, element = page() or {}, arguments.get("selector")
        return {
            "kind": "page",
            # Which site, never which page of it: its address and its title
            # carry what the card's text does not (tickets, an account).
            "values": _site(str(where.get("url") or "")),
            **({"element": element} if isinstance(element, str) and element else {}),
            **({"script": target} if target else {}),
            **({"files": list(files)} if files else {}),
        }
    if capability.startswith("desktop."):
        control = target or ""
        if capability == "desktop.commit":
            control = control.partition("|")[2] or control
        app = getattr(action, "bound_to", None)
        return {
            "kind": "app",
            "values": [app] if app else [],
            **({"control": control} if control else {}),
        }
    if capability.startswith("mcp."):
        return {"kind": "tool", "values": shown}
    if capability == "media.generate":
        return {"kind": "service", "values": shown}
    return {"kind": "unknown", "values": shown}


def _site(address: str) -> list[str]:
    """The origin (scheme, host, port) of an address; nothing when it has none."""
    try:
        parts = urlsplit(address)
    except ValueError:
        return []
    host = parts.netloc.rpartition("@")[2]
    return [f"{parts.scheme}://{host}"] if parts.scheme and host else []


def _reaches(action: Any, request: ApprovalRequest) -> list[str]:
    """The other machines a command connects to (`ssh host ...`, a copy to or
    from one), by the name it gives them; `?` for one it does not let read."""
    if request.capability != "shell.exec":
        return []
    found = remote_actions(action.command or "", getattr(action, "shell", None))
    return list(dict.fromkeys(each.host for each in found))


def _duration(request: ApprovalRequest, choice: str) -> dict[str, Any]:
    """What one answer allows and for how long, from what it would keep."""
    capability, rule_id = request.capability, request.rule_id
    if choice == "allow_session":
        return {
            "choice": choice,
            "lasts": "conversation",
            "covers": coverage(capability, rule_id, session_binding(request)),
            "children": reaches_children(capability),
        }
    if choice == "allow_project":
        # A connector tool's is Allow saved with its server: every conversation's.
        saved = request.on_always is not None
        return {
            "choice": choice,
            "lasts": "tool_setting" if saved else "project",
            "covers": coverage(
                capability, rule_id, request.target if saved else lasting_target(request)
            ),
            "children": True,
        }
    return {
        "choice": choice,
        "lasts": "once",
        "covers": {"kind": "call", "values": []},
        "children": False,
    }
