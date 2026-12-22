"""The schema of a connector's tool a conversation read, and the tool as it is now
(plan 0.4.6, connectors).

A server changes its tools while conversations use them. A call written from
the schema the model read three turns ago was refused as if the model had got
it wrong, or sent to a server that no longer takes it. Which one each
conversation read is remembered, so that such a call is answered with the
schema as it is now. Whether a call may run is not decided here.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from dataclasses import replace
from typing import Any

from rinari.tools.definition import ToolErrorCode, ToolErrorInfo, ToolResult


def schema_version(schema: Any) -> str:
    """The same for the same input schema, whatever order its keys came in."""
    text = json.dumps(schema or {}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _server(tool: Any) -> str | None:
    """The server a tool belongs to, or None for any other tool."""
    manifest = tool.manifest or {}
    if manifest.get("source") != "mcp" or not manifest.get("raw_name"):
        return None
    return str(manifest.get("server") or "") or None


def _read(ctx: Any) -> dict[str, tuple[str, str]] | None:
    """What this conversation read, {tool: (server, version)}, or None without MCP."""
    remember = getattr(getattr(ctx, "mcp", None), "schemas_read", None)
    return remember(str(getattr(ctx, "session_id", ""))) if callable(remember) else None


def shown(ctx: Any, tool: Any) -> None:
    """The model is given this tool's schema: remember which one it is."""
    server, read = _server(tool), _read(ctx)
    if server is not None and read is not None:
        read[tool.name] = (server, schema_version(tool.input_schema))


def for_an_old_schema(tool: Any, arguments: dict[str, Any], ctx: Any) -> ToolResult | None:
    """The answer to a call that fitted the schema the model read and no longer
    fits, or None. One that still fits goes on: a new optional field is nothing
    to it. Either way the model has the current schema from here on."""
    read = _read(ctx) if _server(tool) is not None else None
    if read is None:
        return None
    before = read.get(tool.name)
    shown(ctx, tool)
    if before is None or before == read[tool.name]:
        return None
    from rinari.tools.door import how_to_call
    from rinari.tools.schema import coerce_types, validate_against

    arguments, _notes = coerce_types(tool.input_schema, arguments)
    errors = validate_against(tool.input_schema, arguments)
    if not errors:
        return None
    return ToolResult(
        ok=False,
        error=ToolErrorInfo(
            ToolErrorCode.INVALID_ARGUMENT,
            f"{tool.name} changed on its server since you read or called it, and this call no "
            f"longer fits it: {'; '.join(errors[:5])}. Nothing was sent. how_to_call has the "
            "tool as it is now.",
            retryable=True,
            details={"how_to_call": how_to_call(tool)},
        ),
        origin="mcp",
    )


def no_longer_there(name: str, ctx: Any) -> str | None:
    """Why a tool this conversation read is gone from it, or None if it read none."""
    read = (_read(ctx) or {}).get(name)
    if read is None:
        return None
    server = read[0]
    if ctx.mcp.standing(server) is None:
        return f"MCP server {server} is no longer among the connectors."
    if any(tool.name == name for tool in ctx.mcp.known_tools(server)):
        return f"MCP server {server} is no longer one of this conversation's connectors."
    return (
        f"MCP server {server} changed its list of tools since you read this one, and it is no "
        "longer there: look for what does its work now with capability.search."
    )


def after_a_refusal(
    error: ToolErrorInfo, ctx: Any, server: str, raw: str, version: str
) -> ToolErrorInfo:
    """The failure of a call its server answered, with what changed of the tool.

    Not every server says that its tools changed, and over HTTP it is only
    heard while a call is answered. A refusal is the sign that a list read long
    ago may be old, so the server is asked for it again before the model is
    left with an error about a schema it cannot see.
    """
    look = getattr(ctx.mcp, "listed_now", None)
    if not callable(look):
        return error
    tool, whole = look(server, raw, cancellation=getattr(ctx, "cancellation", None))
    if tool is None:
        said = " Its server no longer lists this tool: look for another with capability.search."
        return replace(error, message=f"{error.message}{said}") if whole else error
    if schema_version(tool.input_schema) == version:
        return error
    from rinari.tools.door import how_to_call

    shown(ctx, tool)
    return replace(
        error,
        message=f"{error.message} The tool changed on its server since its schema was read: "
        "how_to_call has it as it is now.",
        details={**(error.details or {}), "how_to_call": how_to_call(tool)},
    )


def keep_current(registry: Any, ctx: Any) -> None:
    """A sub-agent's registry is a copy of its parent's: from its first search or
    call, the connectors' tools in it are kept as they are now. The ones in its
    own list it has read as the list says, which stays as it was."""
    follow = getattr(getattr(ctx, "mcp", None), "follow_copy", None)
    if not callable(follow):
        return
    with contextlib.suppress(Exception):  # what it was given still stands
        given = follow(registry, getattr(ctx, "project_root", None))
        listed = getattr(getattr(ctx, "exposure", None), "fixed", None) or ()
        for schema in listed if given else ():
            if schema.name in given:
                version = (given[schema.name], schema_version(schema.parameters))
                _read(ctx).setdefault(schema.name, version)


__all__ = [
    "after_a_refusal",
    "for_an_old_schema",
    "keep_current",
    "no_longer_there",
    "schema_version",
    "shown",
]
