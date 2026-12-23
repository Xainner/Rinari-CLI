"""Whether a connector's tool can run now (plan 0.4.6, connectors).

The index of what is connected, `capability.search`, `capability.activate` and
the door all ask here, so none of them offers a call that would be refused: a
blocked tool came back from the search as available, with its exact call, and
the model learned otherwise by making it. What it looks at is what the call
will meet, the owner's Block, the conversation's mode and the server's
connection, and it says what would solve it. It never has the last word: a
call is still judged when it runs, with its arguments.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

#: `requires`: what only the owner can do.
NEEDS_PERMISSION = "permission"
NEEDS_RECONNECT = "reconnect"
NEEDS_TURNING_ON = "turn_on"

#: What a call to a known tool meets, by the state of its server.
RUNS = "runs"
WAITS = "waits"  # connecting: the call waits for it
TRIES = "tries"  # not connected: the call connects it first, if it can
FAILS = "fails"  # nothing brings it back but the owner


@dataclass(frozen=True, slots=True)
class Refusal:
    """What stops every call of a tool in this conversation, as it is now."""

    label: str  # said before the names of the tools it stops
    reason: str  # said of one of them: what stops it and who can lift it


def _blocked(facts: Any) -> Refusal:
    from rinari.policy.mcp_tools import SOURCE_TOOL

    what = "this tool" if facts.decision_source == SOURCE_TOOL else f"the tools of {facts.server}"
    return Refusal(
        "Blocked by the owner in Settings → Connectors",
        f"The owner blocked {what} in Settings → Connectors, and only they can allow it "
        "there. Say so if the task needs it, instead of trying another way.",
    )


@functools.cache
def _policy() -> Any:
    from rinari.policy.engine import PolicyEngine

    return PolicyEngine()  # what it says of a connector's tool needs no setting of its own


def call_meets(row: Mapping[str, Any]) -> str:
    """What a call to a known tool of a server meets (a row of `McpService`)."""
    status = row.get("status")
    if status == "connected":
        return RUNS
    if status == "connecting":
        return WAITS
    if status in ("reauth_required", "disabled"):
        return FAILS
    return TRIES


class Reach:
    """What stands between a conversation and its connectors' tools, read once."""

    def __init__(self, ctx: Any) -> None:
        from rinari.tools.definition import ToolContext
        from rinari.tools.runtime import _current_permissions, scope_from_context

        # Outside a turn there is no mode to judge with, only the owner's Block.
        in_turn = isinstance(ctx, ToolContext)
        self._ctx = _current_permissions(ctx) if in_turn else ctx
        self._scope = scope_from_context(self._ctx) if in_turn else None
        self._standing: dict[str, Mapping[str, Any] | None] = {}

    def of(self, tool: Any) -> dict[str, Any] | None:
        """`{available, reason, requires}` when something stands between this
        conversation and a connector's tool, or None. `available` is None when
        only the call can tell."""
        refusal, asks = self._judged(tool)
        if refusal is not None:
            return _said(False, refusal.reason, NEEDS_PERMISSION)
        server = str((tool.manifest or {}).get("server") or "")
        down = self._connection(server) if server else None
        if down is not None or asks is None:
            return down
        return _said(
            True,
            f"The owner is asked before it runs, unless they already allowed it here: {asks}.",
        )

    # -- the owner's Block and the conversation's mode ----------------------

    def refusal(self, tool: Any) -> Refusal | None:
        """Why no call of `tool` would be allowed now, or None."""
        return self._judged(tool)[0]

    def mode(self) -> Refusal | None:
        """Why the conversation's mode allows no connector's tool, or None."""
        from rinari.policy.engine import _READ_ONLY_SAYS, PermissionProfile

        if self._scope is None or self._scope.profile is not PermissionProfile.READ_ONLY:
            return None
        return Refusal(
            "read-only conversation", _READ_ONLY_SAYS.format(what="call the tools of a connector")
        )

    def forbids(self, tool: Any) -> Refusal | None:
        """Why no call of one of Rinari's own tools would be allowed now, or None.

        Judged with the most harmless arguments a call can have, a file in the
        conversation's folder and a public address: what depends on the arguments
        is for the call to say."""
        from rinari.policy.engine import CAPABILITY_NETWORK, PolicyAction, PolicyEngine
        from rinari.policy.network import MODE_OFF
        from rinari.tools.runtime import (
            PEER_ORIGIN_DENIED_CAPABILITIES,
            PEER_ORIGIN_DENIED_TOOLS,
        )

        if self._scope is None:
            return None
        try:
            actions = tool.classify_actions({})
        except (KeyError, TypeError, ValueError):
            return None  # it cannot be judged without its arguments
        if self._ctx.origin_kind == "peer" and (
            tool.name in PEER_ORIGIN_DENIED_TOOLS
            or any(action.capability in PEER_ORIGIN_DENIED_CAPABILITIES for action in actions)
        ):
            return Refusal(
                "Not in a turn started by another agent's message",
                "This turn was started by another agent's message, and those only read: the "
                "owner has to ask for it as their own task.",
            )
        # The owner's own setting for the network, which the plain one has not.
        network = getattr(self._ctx.network, "policy", None)
        policy = PolicyEngine(network=network) if network is not None else _policy()
        for action in actions:
            decision = policy.decide(
                action.capability,
                self._scope,
                path=self._scope.cwd / "file",
                host="example.com",
                risk=tool.risk,
                risk_class=tool.side_effects,
            )
            if decision.action is PolicyAction.DENY:
                reason = f"{str(decision.reason).rstrip('.')}."
                off = network is not None and network.mode == MODE_OFF
                if off and action.capability == CAPABILITY_NETWORK:
                    reason += " The owner can turn it on in the settings."
                elif "The owner" not in reason:
                    reason += " The owner can change the permissions of this conversation."
                return Refusal("Not allowed here", reason)
        return None

    def _judged(self, tool: Any) -> tuple[Refusal | None, str | None]:
        """(what refuses every call, why the owner would be asked), as the call
        itself is judged: a connector's tool is judged without its arguments."""
        from rinari.policy.engine import PolicyAction
        from rinari.policy.mcp_tools import DECISION_DENY, RULE_BLOCKED
        from rinari.tools.runtime import PEER_ORIGIN_DENIED_CAPABILITIES

        action = tool.classify_action({})
        facts = getattr(action, "mcp", None)
        if self._scope is None:
            stopped = facts is not None and facts.decision == DECISION_DENY
            return (_blocked(facts) if stopped else None), None
        if self._ctx.origin_kind == "peer" and action.capability in PEER_ORIGIN_DENIED_CAPABILITIES:
            return Refusal(
                "Not in a turn started by another agent's message",
                "This turn was started by another agent's message, and those only read with a "
                "connector: the owner has to ask for it as their own task.",
            ), None
        decision = _policy().decide(
            action.capability, self._scope, risk=tool.risk, risk_class=tool.side_effects, mcp=facts
        )
        if decision.action is PolicyAction.ASK:
            return None, str(decision.reason)
        if decision.action is not PolicyAction.DENY:
            return None, None
        if decision.rule_id == RULE_BLOCKED:
            return _blocked(facts), None
        return self.mode() or Refusal("Not allowed here", f"{decision.reason}."), None

    # -- the connection -----------------------------------------------------

    def _connection(self, server: str) -> dict[str, Any] | None:
        """What a call meets when its server is not connected, or None."""
        from rinari.tools.index import SIGN_IN_AGAIN, needs_sign_in, unavailable_reason

        if server not in self._standing:
            look = getattr(getattr(self._ctx, "mcp", None), "standing", None)
            self._standing[server] = look(server) if callable(look) else {"status": "connected"}
        row = self._standing[server]
        if row is None:
            return _said(False, f"MCP server {server} is no longer among the connectors.")
        status, hint = str(row.get("status")), row.get("hint")
        meets = call_meets(row)
        if meets == RUNS:
            return None
        if meets == WAITS:
            return _said(True, f"MCP server {server} is connecting: a call waits for it.")
        if meets == FAILS:
            needs = NEEDS_TURNING_ON if status == "disabled" else NEEDS_RECONNECT
            return _said(False, str(unavailable_reason(server, status, hint)), needs)
        return _said(
            None,
            f"MCP server {server} is not connected now{f' ({hint})' if hint else ''}. A call "
            "connects it again if it can, or says when it is tried next; if it fails, tell the "
            "owner, who can check it in Settings → Connectors."
            + (f" {SIGN_IN_AGAIN}" if needs_sign_in(hint) else ""),
        )


def _said(available: bool | None, reason: str, *requires: str) -> dict[str, Any]:
    return {"available": available, "reason": reason, "requires": list(requires)}


def connectors_of(registry: Any) -> dict[str, Mapping[str, Any]]:
    """The connectors of the conversation `registry` belongs to, by name."""
    service = getattr(getattr(registry, "context", None), "mcp", None)
    if service is None or not hasattr(service, "connectors_for"):
        return {}
    try:
        rows = service.connectors_for(registry) or ()
    except Exception:  # saying what is missing never breaks a search or a call
        return {}
    return {str(row["name"]): row for row in rows}


def turned_off(registry: Any, named: Callable[[str], bool]) -> list[str]:
    """What to say of the connectors that are off among the ones `named`: no
    list has their tools, so a search for one of them would find nothing."""
    from rinari.tools.index import unavailable_reason

    return [
        str(unavailable_reason(name, "disabled"))
        for name, row in connectors_of(registry).items()
        if row.get("status") == "disabled" and named(name)
    ]


def absent_server(name: str, registry: Any) -> tuple[Mapping[str, Any], str] | None:
    """The connector a tool that is not here is named after, and why its tools
    are not: it is off, waiting for a sign-in, still connecting or failing.
    None for any other name, and for a connector that is connected."""
    from rinari.tools.index import server_of, unavailable_reason

    if not name.startswith("mcp."):
        return None
    rows = connectors_of(registry)
    server = server_of(name, rows)
    if server is None:
        return None
    row = rows[server]
    reason = unavailable_reason(server, str(row.get("status")), row.get("hint"))
    return (row, reason) if reason is not None else None


__all__ = [
    "FAILS",
    "NEEDS_PERMISSION",
    "NEEDS_RECONNECT",
    "NEEDS_TURNING_ON",
    "RUNS",
    "TRIES",
    "WAITS",
    "Reach",
    "Refusal",
    "absent_server",
    "call_meets",
    "connectors_of",
    "turned_off",
]
