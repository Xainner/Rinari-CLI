"""What a skill needs from the machine it runs on (plan «Entornos», E7a, R3, R23).

A skill of the owner's library follows them to every environment, and each
environment runs it with its own shell. When a skill needs something of one
machine, it says so in the two fields of the standard skill format the Engine
already reads, so it stays valid in other tools that use that format:

- ``metadata``, for what can be checked: ``requires-os`` (``windows``,
  ``macos``, ``linux``) and ``requires-bins`` (programs that must be on the
  ``PATH``), each a list separated by commas or spaces;
- ``compatibility``, free text for what cannot (a GPU, a folder): shown as it
  is, never checked.

Nothing is guessed from a skill's scripts, paths or names: that would be a
hint tied to cases and fails both ways (a ``.ps1`` runs on a server with
PowerShell; a Python skill may need the PC's GPU). A skill that declares
nothing is tried, and a real failure is explained as it happens.
"""

from __future__ import annotations

import re
import shutil
import sys
from typing import Any

#: The checkable requirements, as `metadata` keys.
OS_KEY = "requires-os"
BINS_KEY = "requires-bins"

_OS_ALIASES = {
    "windows": "windows",
    "win": "windows",
    "win32": "windows",
    "macos": "macos",
    "mac": "macos",
    "darwin": "macos",
    "osx": "macos",
    "linux": "linux",
}


def this_os() -> str:
    """The platform of this Engine, in the words a skill uses."""
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform


def _items(value: str | None) -> list[str]:
    return [item for item in re.split(r"[,\s]+", (value or "").strip()) if item]


def declared(metadata: dict[str, str] | None, compatibility: str = "") -> dict[str, Any]:
    """What the skill declares: the systems it runs on, the programs it needs
    and the free text."""
    data = metadata or {}
    systems = []
    for item in _items(data.get(OS_KEY)):
        name = _OS_ALIASES.get(item.lower(), item.lower())
        if name not in systems:
            systems.append(name)
    programs = list(dict.fromkeys(_items(data.get(BINS_KEY))))
    return {"os": systems, "bins": programs, "compatibility": (compatibility or "").strip()}


def check(
    metadata: dict[str, str] | None,
    compatibility: str = "",
    *,
    which=None,
    platform: str | None = None,
) -> dict[str, Any]:
    """The declared requirements checked here, for real: this platform and the
    programs on this Engine's ``PATH``.

    Returns ``{available, missing, requires}``. ``missing`` lists what fails:
    ``{"kind": "os", "needs": [...], "here": "<os>"}`` and
    ``{"kind": "bin", "name": "<program>"}``. ``compatibility`` is never part
    of ``available``."""
    wanted = declared(metadata, compatibility)
    here = platform or this_os()
    missing: list[dict[str, Any]] = []
    if wanted["os"] and here not in wanted["os"]:
        missing.append({"kind": "os", "needs": list(wanted["os"]), "here": here})
    for program in wanted["bins"]:
        if not (which or shutil.which)(program):
            missing.append({"kind": "bin", "name": program})
    return {"available": not missing, "missing": missing, "requires": wanted}


def describe_missing(missing: list[dict[str, Any]]) -> str:
    """What is missing, in a sentence for the model."""
    parts = []
    for item in missing:
        if item.get("kind") == "os":
            needs = " or ".join(item.get("needs") or [])
            parts.append(f"it runs on {needs} and this environment is {item.get('here')}")
        elif item.get("kind") == "bin":
            parts.append(f"{item.get('name')} is not on this environment's PATH")
    return "; ".join(parts)


__all__ = ["BINS_KEY", "OS_KEY", "check", "declared", "describe_missing", "this_os"]
