"""Tool-call scheduler (Etapa C / review §5.1-5.2).

Plans each model turn's tool calls into ordered groups. Calls inside one
group are safe to run together (read-only + idempotent + independent);
groups themselves always run in order, and observations are reported back
in the original call order (§5.2 determinism).

Authorization stays on the coordinator. Only explicitly reviewed readers
can enter the shared executor; all other calls are barriers.

Readers (audit 2026-11 B3: 37 calls ran together against 598 in series, six
`http.request` of one response one after another):
- `local-read`: files and artifacts on this machine;
- `read`: reads that go over the network or into a repository (web pages
  and searches, an HTTP GET without a body, git status/diff/log/show). A
  call whose network action sends data (a body, a non-read method) stays
  alone;
- MCP tools whose server marks them read-only (`mcp.read`).
None of them is held by the guard of external content (it gates sending),
so running them together does not skip an approval.
"""

from __future__ import annotations

from typing import Any

from rinari.tools.definition import SIDE_EFFECT_LOCAL_REVERSIBLE, SIDE_EFFECT_NONE


def is_parallelizable(tool: Any, arguments: dict | None = None) -> bool:
    """A reader that changes nothing → may share a group (see module doc)."""
    if tool is None:
        return False
    concurrency = getattr(tool, "concurrency", "serial")
    # A `read` tool may keep what it read as a file (an HTTP response saved
    # as an artifact); nothing else may write.
    allowed = (
        (SIDE_EFFECT_NONE, SIDE_EFFECT_LOCAL_REVERSIBLE)
        if concurrency == "read"
        else (SIDE_EFFECT_NONE,)
    )
    if getattr(tool, "side_effects", None) not in allowed:
        return False
    mcp_read = tuple(getattr(tool, "capabilities", ()) or ()) == ("mcp.read",)
    if concurrency not in ("local-read", "read") and not mcp_read:
        return False
    if concurrency != "read" and not bool(getattr(tool, "idempotent", False)):
        return False
    try:
        actions = tool.classify_actions(arguments or {})
    except Exception:
        return False
    for action in actions:
        if action.capability == "network.outbound":
            if concurrency != "read" or (action.mode or "read") != "read":
                return False
        elif action.capability == "mcp.read":
            if not mcp_read:
                return False
        elif action.capability.startswith(("mcp.", "process.", "shell.", "browser.")):
            return False
    return True


def schedule(
    names: list[str], registry: Any, arguments: list[dict] | None = None
) -> list[list[str]]:
    """Group consecutive parallelizable calls; everything else runs alone."""
    groups: list[list[str]] = []
    current: list[str] = []
    for index, name in enumerate(names):
        tool = registry.get(name)
        if tool is not None and is_parallelizable(
            tool, arguments[index] if arguments is not None else None
        ):
            current.append(name)
            continue
        if current:
            groups.append(current)
            current = []
        groups.append([name])
    if current:
        groups.append(current)
    return groups
