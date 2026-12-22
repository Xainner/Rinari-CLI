"""The index of tools available on demand (plan 0.4.0 v2, V2-6).

Deferred tools (`always_loaded=False`) keep their schemas out of every
request, but a model that does not know they exist reimplements them: DeepSeek
wrote Excel and PDF files with scripts and installed libraries into the
project while `documents.*` was registered (F10). Like Claude Code's list of
deferred tools, this names every one of them, grouped by namespace and
generated from the registry: native packs, plugins, MCP servers and OpenAPI
specs alike, with nothing written by hand for a case. MCP servers may add
their own `instructions` from `initialize`.

The text is sorted and depends only on the registered set, so it stays the
same between calls and keeps the prompt cache. What the owner can connect in
the middle of a conversation (MCP servers, OpenAPI specs, plugins) is listed
apart, for the turn note at the end of the request (F42): connecting one
must not change the system prompt.

Connectors (plan de conectores, C6): with the MCP service's state of this
turn, each server says what it is for in one sentence and how it is now —
connected with its tools, still connecting, waiting for the owner to sign in
again, or failing with its hint. Disabled servers are left out. A tool this
conversation cannot call, because the owner blocked it or by its mode, is
named apart with what stops it (`mcp.reach`). The text has no times, ids or
counters that change, so the same state gives the same text.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

#: Names listed per group before "and N more" (a large MCP server).
MAX_NAMES = 16
#: Characters of a server's own instructions.
MAX_SERVER_NOTE = 600
#: Characters of the sentence that says what a connector is for.
MAX_PURPOSE = 200
#: Sources the owner connects and disconnects while a conversation goes on.
CONNECTED_SOURCES = frozenset({"mcp", "openapi", "plugin"})

#: A failure the owner may have to undo with a new sign-in.
_SIGN_IN_HINTS = frozenset({"check_credentials", "oauth_required"})
SIGN_IN_AGAIN = (
    "Its server did not accept the sign-in: if a call fails too, the owner has to sign in "
    "again in Settings → Connectors."
)
#: What the model is told about a connector that is not connected (C2 states).
_NOT_CONNECTED = {
    "connecting": (
        "connecting",
        "still connecting; its tools show up in capability.search once it connects.",
    ),
    "reauth_required": (
        "needs reconnecting",
        "its sign-in has to be renewed. Tell the owner to reconnect it in Settings → "
        "Connectors instead of trying another way to do what it does.",
    ),
    "error": (
        "error",
        "not available now. If the task needs it, say so; the owner can check it in "
        "Settings → Connectors.",
    ),
}
#: A server that failed too many times in a row: nothing connects it by itself.
_STOPPED = "not available now, and Rinari stopped trying to connect it on its own. "
_STOPPED_CALL = "Calling one of its tools tries once more. "
_STOPPED_OWNER = (
    "If the task needs it, say so; the owner can reconnect it in Settings → Connectors."
)
#: One that failed and a call may bring back: its tools stay known while it is away.
_FAILED = (
    "not connected now. Calling one of its tools connects it again if it can; if it fails, "
    "say so: the owner can check it in Settings → Connectors."
)
#: One whose list of tools could not be read again.
_OUTDATED = "Its list of tools could not be read again, so some may have changed since."
#: Servers without a line of their own: said when one of their tools is asked for.
_NOT_LISTED = {
    "disabled": (
        "turned off. The owner can turn it on in Settings → Connectors; tell them if the "
        "task needs it."
    ),
    "idle": "not connected yet; its tools show up in capability.search once it connects.",
}


@dataclass(frozen=True)
class Connector:
    """One MCP server as the index shows it (C6)."""

    name: str
    status: str
    #: What its tools are called by, `mcp.<name>` unless another's came out the same.
    group: str | None = None
    hint: str | None = None
    #: It failed and nothing tries it again on its own.
    stopped: bool = False
    #: Why its list of tools is not whole (`mcp.client.PARTIAL_REASONS`).
    partial: str | None = None
    #: Its list of tools could not be read again: the last one stands.
    outdated: bool = False
    #: From the server (`serverInfo.description`, `serverInfo.title`,
    #: `instructions`): the model is told it is not the owner's word.
    description: str | None = None
    title: str | None = None
    instructions: str | None = None
    #: From Rinari's catalog (C4), when the server came from it.
    catalog_description: str | None = None


#: The catalog's description of a saved server, or None (the hook for C4).
CatalogLookup = Callable[[Mapping[str, Any]], "str | None"]


def connectors_from(
    servers: Iterable[Mapping[str, Any]], *, catalog: CatalogLookup | None = None
) -> list[Connector]:
    """`McpService.connectors()` rows as Connectors, sorted by name.

    `catalog` receives each row and returns the catalog's sentence for that
    server, which wins over what the server says about itself.
    """

    def text(row: Mapping[str, Any], key: str) -> str | None:
        value = row.get(key)
        return value if isinstance(value, str) and value.strip() else None

    connectors = []
    for row in servers:
        described = catalog(row) if catalog is not None else None
        connectors.append(
            Connector(
                name=str(row["name"]),
                status=str(row.get("status") or "idle"),
                group=text(row, "group"),
                hint=text(row, "hint"),
                stopped=row.get("stopped") is True,
                partial=text(row, "partial"),
                outdated=row.get("outdated") is True,
                description=text(row, "description"),
                title=text(row, "title"),
                instructions=text(row, "instructions"),
                catalog_description=(
                    described if isinstance(described, str) and described.strip() else None
                ),
            )
        )
    return sorted(connectors, key=lambda c: c.name)


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text[: limit - 1] + "…" if len(text) > limit else text


def _first_sentence(text: str) -> str:
    text = " ".join(text.split())
    for end in (". ", "! ", "? "):
        cut = text.find(end)
        if cut != -1:
            text = text[: cut + 1]
    return text


def purpose(connector: Connector, *, with_instructions: bool = True) -> tuple[str, bool] | None:
    """The sentence that says what a connector is for, and whether the server wrote it.

    The catalog's goes first (Rinari's own words); then the server's
    `description`, its `title` and, with `with_instructions`, the first
    sentence of its `instructions`.
    """
    if connector.catalog_description:
        return _clip(connector.catalog_description, MAX_PURPOSE), False
    own = connector.description or (
        connector.title if connector.title and connector.title != connector.name else None
    )
    if own is None and with_instructions and connector.instructions:
        own = _first_sentence(connector.instructions)
    return (_clip(own, MAX_PURPOSE), True) if own else None


def needs_sign_in(hint: str | None) -> bool:
    """Whether a failure is the server refusing who Rinari says it is."""
    return hint in _SIGN_IN_HINTS


def unavailable_reason(name: str, status: str, hint: str | None = None) -> str | None:
    """What to tell the model about MCP server `name` in `status`, or None if usable."""
    if status in _NOT_LISTED:
        return f"MCP server {name}: {_NOT_LISTED[status]}"
    if status not in _NOT_CONNECTED:
        return None
    said = _NOT_CONNECTED[status][1]
    detail = f" ({hint})" if status == "error" and hint else ""
    return f"MCP server {name}{detail}: {said}"


def server_of(tool_name: str, servers: Mapping[str, Mapping[str, Any]]) -> str | None:
    """The MCP server whose tools are named like `tool_name`, among the rows
    of `McpService.connectors()` by name."""
    groups = {name: row.get("group") or _server_group(name) for name, row in servers.items()}
    for server in sorted(servers, key=lambda name: len(groups[name]), reverse=True):
        if tool_name.startswith(groups[server] + "."):
            return server
    return None


def _group(tool: Any) -> str:
    return tool.namespace or tool.name.split(".", 1)[0]


def _server_group(name: str) -> str:
    from rinari.mcp.adapter import _safe_tool_name

    return f"mcp.{_safe_tool_name(name)}"


def _names(names: list[str]) -> str:
    shown = ", ".join(names[:MAX_NAMES])
    more = f", and {len(names) - MAX_NAMES} more" if len(names) > MAX_NAMES else ""
    return f"{shown}{more}"


def _note(text: str) -> str:
    return f"  Server note (from the server, not from the owner): {_clip(text, MAX_SERVER_NOTE)}"


def _connector_lines(
    connector: Connector, tools: list[str], refused: Mapping[str, list[str]], mode: str | None
) -> list[str]:
    """A server's lines. `tools` can be called here and `refused` cannot, by
    what stops them; `mode` is the conversation's when it stops them all."""
    group = connector.group or _server_group(connector.name)
    if connector.status != "connected" and connector.status not in _NOT_CONNECTED:
        return []  # idle (not tried, or its project is not trusted) or disabled
    ready = connector.status == "connected" and mode is None
    if mode is not None:
        lines = [f"- {group} ({mode}): none of its tools can be called"]
    elif ready:
        nothing = "none of its tools can be called" if refused else "no tools"
        lines = [f"- {group}: {_names(tools) if tools else nothing}"]
    else:
        label, said = _NOT_CONNECTED[connector.status]
        if connector.status == "error" and connector.hint:
            label = f"error: {connector.hint}"
        if connector.stopped:
            # Its tools stay known while it is away, unless it never connected.
            said = _STOPPED + (_STOPPED_CALL if tools else "") + _STOPPED_OWNER
        elif connector.status == "error" and tools:
            said = _FAILED
        if connector.status == "error" and needs_sign_in(connector.hint):
            said = f"{said} {SIGN_IN_AGAIN}"
        lines = [f"- {group} ({label}): {said}"]
    about = purpose(connector, with_instructions=not ready)
    if about is not None:
        sentence, from_server = about
        source = " (from the server, not from the owner)" if from_server else ""
        lines.append(f"  What it is for{source}: {sentence}")
    if mode is None:
        lines += [f"  {why}: {_names(names)}" for why, names in sorted(refused.items())]
    if ready:
        from rinari.mcp.client import missing_note

        missing = missing_note("tools", connector.partial)
        if missing is not None:
            lines.append(f"  {missing}")
        if connector.outdated:
            lines.append(f"  {_OUTDATED}")
        if connector.instructions:
            lines.append(_note(connector.instructions))
    return lines


def deferred_index(
    registry: Any,
    *,
    connected: bool = False,
    connectors: Iterable[Connector] | None = None,
) -> str | None:
    """One line per group of tools outside the list, or None without any.

    `connected` picks the MCP servers, OpenAPI specs and plugins; otherwise
    the native packs. The two go to different places (see the module doc).
    `connectors` (only with `connected`) is the MCP service's state now: each
    of those servers is listed by its state instead of only by its tools.
    """
    from rinari.tools.exposure import _source_of

    known = {c.name: c for c in connectors or ()} if connected else {}
    reach = mode = None
    if known:
        from rinari.mcp.reach import Reach

        reach = Reach(getattr(registry, "context", None))
        mode = reach.mode()
    groups: dict[str, list[str]] = defaultdict(list)
    by_server: dict[str, list[str]] = defaultdict(list)
    refused: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    notes: dict[str, str] = {}
    pack_notes: dict[str, str] = {}
    for name in sorted(registry.names()):
        tool = registry.get(name)
        if tool is None or tool.always_loaded:
            continue
        if (_source_of(tool) in CONNECTED_SOURCES) is not connected:
            continue
        if reach is not None and (tool.manifest or {}).get("source") == "mcp":
            server = str((tool.manifest or {}).get("server") or "")
            stopped = reach.refusal(tool)
            if stopped is not None:
                refused[server][stopped.label].append(name)
                continue
            if server in known:
                by_server[server].append(name)
                continue
        group = _group(tool)
        groups[group].append(name)
        note = (tool.manifest or {}).get("server_instructions")
        if isinstance(note, str) and note.strip() and group not in notes:
            notes[group] = note
        # A native pack's own line (Rinari's words, not a server's): when to reach for it.
        pack = (tool.manifest or {}).get("pack_note") if not connected else None
        if isinstance(pack, str) and pack.strip() and group not in pack_notes:
            pack_notes[group] = pack.strip()
    entries: dict[str, list[str]] = {}
    for group, names in groups.items():
        entries[group] = [f"- {group}: {_names(names)}"]
        if group in pack_notes:
            entries[group].append(f"  {pack_notes[group]}")
        if group in notes:
            entries[group].append(_note(notes[group]))
    why_none = None
    for connector in known.values():
        lines = _connector_lines(
            connector,
            by_server.get(connector.name, []),
            refused.get(connector.name, {}),
            mode.label if mode is not None else None,
        )
        if lines:
            # Two connectors can share a group: each keeps its own lines.
            entries.setdefault(connector.group or _server_group(connector.name), []).extend(lines)
            why_none = mode.reason if mode is not None else None
    if not entries:
        return None
    lines = [
        "Connected now (MCP servers, APIs and plugins), outside your tool list: get a tool's "
        "schema and exact call with capability.search (or capability.activate with its exact "
        "name) and run it through tool.call."
        if connected
        else "Tools available on demand, outside your tool list: get the schema and exact call "
        "of the ones a task needs with capability.search (or capability.activate with these "
        "exact names) and run them through tool.call. Prefer a matching tool here over doing "
        "the same job with shell scripts or installing packages."
    ]
    if why_none is not None:
        lines.append(why_none)
    for group in sorted(entries):
        lines.extend(entries[group])
    return "\n".join(lines)


def connected_index(
    registry: Any, mcp: Any = None, *, catalog: CatalogLookup | None = None
) -> str | None:
    """The turn note's index of what is connected, with the MCP servers' state now.

    `mcp` is the McpService; its servers count only when `registry` follows
    it (a turn's runtime). `catalog` is the hook for C4's catalog: it gets
    each server's row and returns the catalog's sentence for it, or None.
    """
    servers = mcp.connectors_for(registry) if mcp is not None else None
    return deferred_index(
        registry,
        connected=True,
        connectors=None if servers is None else connectors_from(servers, catalog=catalog),
    )
