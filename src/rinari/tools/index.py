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

What they say of themselves shares one room (`MAX_CONNECTED`): each connector
keeps its line with its state, then come what each is for and the notes of the
servers, in equal parts, and the names of tools give way last. What was cut is
said, and searching a connector's name gives it (`connector_says`).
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
# Room for all the lines of what is connected, whatever is connected: with ten
# servers their notes took 11,000 characters of every request. Within it they are
# whole, as with one.
MAX_CONNECTED = 6_000
# Characters of a server's own instructions in a search of its name.
MAX_ABOUT = 2_000
# Less than this of a sentence is not worth its line.
_WORTH_SAYING = 40
_FROM_SERVER = " (from the server, not from the owner)"
_CUT = "Part of what these say of themselves was left out to fit: {which}."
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
    """What says what a connector is for, and whether the server wrote it.

    The catalog's goes first (Rinari's own words); then the server's
    `description`, its `title` and, with `with_instructions`, the first
    sentence of its `instructions`.
    """
    if connector.catalog_description:
        return " ".join(connector.catalog_description.split()), False
    own = connector.description or (
        connector.title if connector.title and connector.title != connector.name else None
    )
    if own is None and with_instructions and connector.instructions:
        own = _first_sentence(connector.instructions)
    return (" ".join(own.split()), True) if own else None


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


def _whole(line: str | _Prose) -> str | None:
    return line if isinstance(line, str) else line.line(line.wanted)


def _group(tool: Any) -> str:
    return tool.namespace or tool.name.split(".", 1)[0]


def _server_group(name: str) -> str:
    from rinari.mcp.adapter import _safe_tool_name

    return f"mcp.{_safe_tool_name(name)}"


def _names(names: list[str], most: int = MAX_NAMES) -> str:
    if not most and names:
        return f"{len(names)} tools" if len(names) > 1 else "1 tool"
    shown = ", ".join(names[:most])
    more = f", and {len(names) - most} more" if len(names) > most else ""
    return f"{shown}{more}"


@dataclass(frozen=True, slots=True)
class _Prose:
    """A line whose text can be cut to share the room there is: what a connector is
    for, which goes first, or what its server says."""

    label: str
    text: str
    group: str
    is_note: bool = False

    @property
    def wanted(self) -> int:
        """Characters of its text a line takes when there is room."""
        return min(len(self.text), MAX_SERVER_NOTE if self.is_note else MAX_PURPOSE)

    def line(self, room: int) -> str | None:
        """The line with at most `room` characters of its text, or None without any."""
        return f"  {self.label}: {_clip(self.text, room)}" if room > 0 else None


def _note(group: str, text: str) -> _Prose:
    return _Prose(f"Server note{_FROM_SERVER}", " ".join(text.split()), group, is_note=True)


def _shares(wanted: list[int], room: int) -> list[int]:
    """`room` split among texts that long: each gets what it needs while there is an
    equal part for the rest. Under `_WORTH_SAYING`, nothing: a stump says less than
    the line it takes."""
    given = [0] * len(wanted)
    left = sorted(range(len(wanted)), key=lambda i: (wanted[i], i))
    while left:
        part = max(room, 0) // len(left)
        first = left.pop(0)
        given[first] = min(wanted[first], part)
        if given[first] < min(wanted[first], _WORTH_SAYING):
            given[first] = 0
        room -= given[first]
    return given


def _fitted(render: Callable[[int], list[str | _Prose]]) -> tuple[list[str], list[str]]:
    """The lines within `MAX_CONNECTED`, and the connectors whose lines were cut.

    Every connector keeps its line with its state. What is left is shared: first
    what each one is for, then what its server says. The names of their tools are
    shortened only when there is no room for that; the search finds them all."""
    for most in (MAX_NAMES, 8, 4, 2, 0):
        lines = render(most)
        prose = [line for line in lines if isinstance(line, _Prose)]
        # Each line of prose pays its label and its line break.
        fixed = sum(len(line) + 1 for line in lines if isinstance(line, str))
        fixed += sum(len(line.label) + 5 for line in prose)
        if fixed + sum(min(line.wanted, _WORTH_SAYING) for line in prose) <= MAX_CONNECTED:
            break
    room = MAX_CONNECTED - fixed
    given: dict[int, int] = {}
    for kind in (False, True):
        lot = [line for line in prose if line.is_note is kind]
        shares = _shares([line.wanted for line in lot], room)
        given.update({id(line): share for line, share in zip(lot, shares, strict=True)})
        room -= sum(shares)
    said = [line if isinstance(line, str) else line.line(given[id(line)]) for line in lines]
    cut = {line.group for line in prose if given[id(line)] < len(line.text)}
    return [line for line in said if line is not None], sorted(cut)


def _connector_lines(
    connector: Connector,
    tools: list[str],
    refused: Mapping[str, list[str]],
    mode: str | None,
    most: int,
) -> list[str | _Prose]:
    """A server's lines, with `most` names of its tools. `tools` can be called here
    and `refused` cannot, by what stops them; `mode` is the conversation's when it
    stops them all."""
    group = connector.group or _server_group(connector.name)
    if connector.status != "connected" and connector.status not in _NOT_CONNECTED:
        return []  # idle (not tried, or its project is not trusted) or disabled
    ready = connector.status == "connected" and mode is None
    if mode is not None:
        lines = [f"- {group} ({mode}): none of its tools can be called"]
    elif ready:
        nothing = "none of its tools can be called" if refused else "no tools"
        lines = [f"- {group}: {_names(tools, most) if tools else nothing}"]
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
        source = _FROM_SERVER if from_server else ""
        lines.append(_Prose(f"What it is for{source}", sentence, group))
    if mode is None:
        lines += [f"  {why}: {_names(names, most)}" for why, names in sorted(refused.items())]
    if ready:
        from rinari.mcp.client import missing_note

        missing = missing_note("tools", connector.partial)
        if missing is not None:
            lines.append(f"  {missing}")
        if connector.outdated:
            lines.append(f"  {_OUTDATED}")
        if connector.instructions:
            lines.append(_note(group, connector.instructions))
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
    why_none = None

    def render(most: int) -> list[str | _Prose]:
        nonlocal why_none
        entries: dict[str, list[str | _Prose]] = {}
        for group, names in groups.items():
            entries[group] = [f"- {group}: {_names(names, most)}"]
            if group in pack_notes:
                entries[group].append(f"  {pack_notes[group]}")
            if group in notes:
                entries[group].append(_note(group, notes[group]))
        for connector in known.values():
            lines = _connector_lines(
                connector,
                by_server.get(connector.name, []),
                refused.get(connector.name, {}),
                mode.label if mode is not None else None,
                most,
            )
            if lines:
                # Two connectors can share a group: each keeps its own lines.
                group = connector.group or _server_group(connector.name)
                entries.setdefault(group, []).extend(lines)
                why_none = mode.reason if mode is not None else None
        return [line for group in sorted(entries) for line in entries[group]]

    if connected:
        body, cut = _fitted(render)
    else:
        # Rinari's own packs, in the part of the prompt that is cached.
        body = [s for s in (_whole(line) for line in render(MAX_NAMES)) if s is not None]
        cut = []
    if not body:
        return None
    lines = [
        "Connected now (MCP servers, APIs and plugins), outside your tool list: get a tool's "
        "schema and exact call with capability.search (or capability.activate with its exact "
        "name) and run it through tool.call. Searching the name of a connector alone gives all "
        "it has and says."
        if connected
        else "Tools available on demand, outside your tool list: get the schema and exact call "
        "of the ones a task needs with capability.search (or capability.activate with these "
        "exact names) and run them through tool.call. Prefer a matching tool here over doing "
        "the same job with shell scripts or installing packages."
    ]
    if why_none is not None:
        lines.append(why_none)
    lines.extend(body)
    if cut:
        lines.append(_CUT.format(which=_names(cut)))
    return "\n".join(lines)


def connector_says(registry: Any, group: str) -> str:
    """What a connector is for and what its server says, or "": all of it, or nearly,
    for a search of its name. The index cuts it to leave room for the others."""
    from rinari.mcp.catalog import catalog_lookup
    from rinari.mcp.reach import connectors_of

    rows = connectors_of(registry)
    mcp = getattr(getattr(registry, "context", None), "mcp", None)
    said = []
    for connector in connectors_from(rows.values(), catalog=catalog_lookup(mcp) if rows else None):
        if (connector.group or _server_group(connector.name)) != group:
            continue
        about = purpose(connector, with_instructions=False)
        if about is not None:
            source = _FROM_SERVER if about[1] else ""
            said.append(f"What it is for{source}: {_clip(about[0], MAX_ABOUT)}")
        if connector.instructions:
            said.append(f"Server note{_FROM_SERVER}: {_clip(connector.instructions, MAX_ABOUT)}")
    return " ".join(said)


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
