"""What a permission is about, as data a person can be shown.

A client writes its own words in the owner's language, so nothing here is a
sentence: kinds, codes and the values themselves. What a grant covers is read
from the very target it is matched by (`policy.approvals`), never from a
description, so the list and the card cannot promise less than is allowed.
"""

from __future__ import annotations

from typing import Any

from rinari.policy.approvals import _EXACT, PATH_BOUND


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
