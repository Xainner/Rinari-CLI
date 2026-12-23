"""Read-only capability prerequisites. Permissions remain a per-call decision."""

from __future__ import annotations

import functools
import os
import shutil

from rinari.shared.programs import own_program

HOSTS = {
    "browser": "browser",
    "memory": "memory",
    "context": "context_retrieval",
    "verify": "validation",
    "lsp": "lsp",
    "process": "processes",
    "pty": "pty",
    "channel": "channel_host",
    # environment.errand exists only when the host declares other environments.
    "environment": "errand_host",
    # goal.update exists only in a conversation whose goal is pursued.
    "goal": "goals",
}
# A tool whose host is not its family's.
TOOL_HOSTS = {
    # environment.use exists only in Presencia's conversation, with a computer
    # that lets her use it directly.
    "environment.use": "direct_host",
}


def _missing_host(name: str, family: str, ctx) -> str:
    """Why a tool whose host this turn lacks cannot run, as precisely as is known."""
    from rinari.tools.native import environment

    if name == environment.USE_TOOL:
        # Which of its conditions failed (2026-12 review, 2).
        return environment.direct_use_unavailable(ctx)
    if name == environment.ERRAND_TOOL:
        return environment.ERRAND_UNAVAILABLE
    if family == "pty":  # a subagent's, on any system
        return "This session has no pseudo-terminal; use process.start."
    return f"This session has no {family} service."


def availability(name: str, ctx=None) -> dict:
    family = name.split(".")[0]
    if family == "pty" and os.name == "nt":
        return {
            "available": False,
            "reason": "POSIX PTY unavailable on Windows; use process.start.",
            "requires": ["POSIX"],
        }
    binary = {"git": "git", "ssh": "ssh"}.get(family)
    if binary and not shutil.which(own_program(binary)):
        return {
            "available": False,
            "reason": f"Install {binary} and add it to PATH.",
            "requires": [binary],
        }
    host = TOOL_HOSTS.get(name) or HOSTS.get(family)
    if ctx is not None and host and getattr(ctx, host, None) is None:
        return {
            "available": False,
            "reason": _missing_host(name, family, ctx),
            "requires": [host],
        }
    return {
        "available": True if ctx is not None else None,
        "reason": "Permissions and resource availability are checked at execution.",
        "requires": [host] if host else [],
    }


class Availability:
    """`availability` of the registered tools in one conversation. A
    connector's is what its call would meet now (`mcp.reach`), read once."""

    def __init__(self, ctx=None) -> None:
        self._ctx = ctx
        self._reach = None

    def of(self, tool) -> dict:
        return self.met(tool) or availability(tool.name, self._ctx)

    def met(self, tool) -> dict | None:
        """What a call to a connector's tool meets before it runs, or None."""
        if (tool.manifest or {}).get("source") != "mcp":
            return None
        if self._reach is None:
            from rinari.mcp.reach import Reach

            self._reach = Reach(self._ctx)
        return self._reach.of(tool)


# Tools only some conversations get, by what brings them (2026-12 review, A6).
# A conversation without one heard «unknown tool», and a model took it for an
# activation that had expired and gave the task up.
SCOPED_REASONS = {
    "presence": (
        "It is only in Presencia's own conversation, in a turn from the Rinari app (not one "
        "that came from a channel or runs on a remote destination)."
    ),
    "desktop": (
        "The desktop tools are only in a local turn (not one that came from a channel or "
        "runs on a remote destination), on a computer with a desktop whose owner lets Rinari "
        "use it."
    ),
    "children": (
        "Separate sessions are opened only from a turn of the Rinari app, not from one that "
        "came from a channel or runs on a remote destination."
    ),
    "agency": (
        "It belongs to Rinari Agency: only an agent's own conversations have it, and "
        "Presencia's for leaving a team an errand."
    ),
    "channel": "It is only in a conversation bound to a chat channel.",
    "agents": "Sub-agents are only in a main conversation, with sub-agents turned on in settings.",
}
NOT_HERE = "It is not among this conversation's tools."


def _pack_names() -> dict[str, list[str]]:
    """The tools of each scoped pack, by name: read from the packs themselves."""
    from rinari.agency.tools import TeamToolHost, direct_tools, presence_tools, team_tools
    from rinari.agents.tools import AgentToolHost, agent_tools
    from rinari.tools.native.autonomy import autonomy_tools
    from rinari.tools.native.channel import BASE, NATIVE, channel_tools
    from rinari.tools.native.chat_hands import chat_hand_tools
    from rinari.tools.native.children import child_tools
    from rinari.tools.native.desktop import desktop_tools
    from rinari.tools.native.messages import message_tools

    team = TeamToolHost(None, None)
    packs = {
        "presence": lambda: [*chat_hand_tools(None), *autonomy_tools(None), *message_tools(None)],
        "desktop": lambda: desktop_tools(None),
        "children": lambda: child_tools(None),
        "agency": lambda: [*team_tools(team), *direct_tools(team), *presence_tools(team)],
        "channel": lambda: channel_tools(None, [*BASE, *NATIVE]),
        "agents": lambda: agent_tools(AgentToolHost(orchestrator=None)),
    }
    names: dict[str, list[str]] = {}
    for pack, build in packs.items():
        try:
            names[pack] = [tool.name for tool in build()]
        except Exception:  # a pack that cannot be listed is simply not explained
            names[pack] = []
    return names


@functools.cache
def _scoped() -> dict[str, str]:
    return {name: pack for pack, names in _pack_names().items() for name in names}


@functools.cache
def _catalog() -> frozenset[str]:
    from rinari.tools.catalog import builtin_catalog

    return frozenset(builtin_catalog().names())


def absent_reason(name: str, ctx=None, registry=None) -> str | None:
    """Why a tool Rinari has is not in this conversation, or None for a name it has not.

    A sub-agent's registry says what it was not given (`registry.withheld`);
    a tool only some conversations get says which; a connector that is off or
    not connected says what brings it back, and one whose tools changed says
    so of a tool this conversation read; a built-in tool this conversation
    lacks (a remote destination, a channel) says only that.
    """
    withheld = getattr(registry, "withheld", None) or {}
    if name in withheld:
        return withheld[name]
    if name.startswith("mcp."):
        from rinari.mcp.reach import absent_server
        from rinari.mcp.versions import no_longer_there

        absent = absent_server(name, registry)
        return absent[1] if absent is not None else no_longer_there(name, ctx)
    pack = _scoped().get(name)
    if pack is not None:
        return SCOPED_REASONS[pack]
    if name in _catalog():
        info = availability(name, ctx)
        return info["reason"] if info["available"] is False else NOT_HERE
    return None
