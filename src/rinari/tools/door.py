"""The door: one fixed tool that carries calls to tools outside the list (F42).

A conversation keeps the same tool list from its first request to the next
point where its cache is lost anyway (model switch, compaction): any change in
the middle stops the provider's prompt cache for the rest of the conversation.
Tools outside that list are found with capability.search, whose result gives
the schema and the exact call, and run through `tool.call`. The schema travels
in the history, which only grows at the end.

The door is only the transport. The loop unwraps a `tool.call` before anything
else sees it, so policy, approvals, the timeline and the logs see the real
tool name and its arguments, validated with that tool's own schema.
"""

from __future__ import annotations

import difflib
import json
import logging
from typing import Any

from rinari.models.types import ToolCall
from rinari.tools.definition import (
    ClassifiedAction,
    ToolDefinition,
    ToolErrorCode,
    ToolErrorInfo,
    ToolResult,
)
from rinari.tools.exposure import DOOR_TOOL

# Matches offered when the requested name is not a registered tool.
_MATCHES = 3


def door_tool() -> ToolDefinition:
    def handler(_arguments: dict, _ctx) -> ToolResult:
        # The loop unwraps the door before running anything; reaching this
        # handler means a caller skipped that step.
        return ToolResult(
            ok=False,
            error=ToolErrorInfo(
                ToolErrorCode.INVALID_ARGUMENT,
                "tool.call is unwrapped by the agent loop; call the tool by its name here.",
            ),
            origin="capability",
        )

    return ToolDefinition(
        name=DOOR_TOOL,
        # Arguments as an object (audit 2026-11, C2): asking for JSON written
        # inside a string doubled every escape, broke long texts and taught
        # local models to write the call as text. Text is still accepted.
        description=(
            "Run a tool that is not in your tool list, by its exact name. Find it with "
            "capability.search, which gives its parameters, and put the tool's own "
            "arguments in `arguments`. A tool that is in your list is called directly."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Exact tool name, e.g. browser.open."},
                "arguments": {
                    "type": ["object", "string"],
                    "description": "The tool's arguments as an object ({} for none).",
                },
            },
            "required": ["name", "arguments"],
        },
        capabilities=("state.read",),
        risk="low",
        idempotent=False,
        namespace="tool",
        manifest={"source": "native", "kind": "tool-door"},
        classify=lambda _input: ClassifiedAction("state.read"),
        handler=handler,
    )


_LOG = logging.getLogger(__name__)

# How far into a schema a template goes: a `$ref` that points back to itself
# would otherwise never end.
_MAX_DEPTH = 6
# Choices longer than this are not repeated in the blank: the schema beside it
# has them.
_MAX_CHOICES = 60
# A list that demands more elements than this is one blank: repeating the
# element 1,536 times says nothing more and fills the history.
_MAX_SHOWN = 4
# Objects that hold each other eight ways multiply into megabytes; past this an
# example shows nothing and the schema beside it is the help.
_MAX_EXAMPLE = 8_000
_COMBINATORS = ("allOf", "anyOf", "oneOf")


def _deref(node: Any, root: dict[str, Any]) -> dict[str, Any]:
    """The schema a local `$ref` points to; connector schemas often use them."""
    for _ in range(_MAX_DEPTH):
        if not isinstance(node, dict):
            return {}
        ref = node.get("$ref")
        if not isinstance(ref, str) or not ref.startswith("#/"):
            return node
        target: Any = root
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if isinstance(target, dict):
                target = target.get(part)
            elif isinstance(target, list) and part.isdecimal() and int(part) < len(target):
                target = target[int(part)]
            else:
                target = None
        # `true`, a list or nothing says nothing about the value: any will do.
        target = target if isinstance(target, dict) else {}
        node = {**target, **{k: v for k, v in node.items() if k != "$ref"}}
    return {}


def _required(node: Any) -> list[str]:
    keys = node.get("required") if isinstance(node, dict) else None
    return [k for k in keys if isinstance(k, str)] if isinstance(keys, list) else []


def _properties(node: dict[str, Any]) -> dict[str, Any]:
    found = node.get("properties")
    return found if isinstance(found, dict) else {}


def _merge(node: dict[str, Any], branch: dict[str, Any]) -> dict[str, Any]:
    """A schema and one branch of it, read as one schema."""
    merged = {**node, **branch}
    required = list(dict.fromkeys([*_required(node), *_required(branch)]))
    if required:
        merged["required"] = required
    properties = dict(_properties(node))
    for key, sub in _properties(branch).items():
        old = properties.get(key)
        both = isinstance(old, dict) and isinstance(sub, dict)
        properties[key] = {**old, **sub} if both else sub
    if properties:
        merged["properties"] = properties
    return merged


def _pinned(branch: dict[str, Any]) -> dict[str, Any]:
    """The values a branch fixes, which tell two branches apart."""
    return {
        key: sub.get("const", sub.get("enum"))
        for key, sub in _properties(branch).items()
        if isinstance(sub, dict) and ("const" in sub or "enum" in sub)
    }


def _choose(node: dict[str, Any], keyword: str, branches: list[dict[str, Any]]) -> dict[str, Any]:
    """The branch the template shows: the first that can be sent.

    Under `oneOf` a branch whose keys already complete another one would be
    refused, so a narrower one is shown instead.
    """
    usable = [b for b in branches if b.get("type") != "null"] or branches
    if keyword != "oneOf":
        return usable[0]
    for branch in usable:
        sent = set(_required(node)) | set(_required(branch))
        if not any(
            other is not branch
            and _required(other)
            and set(_required(other)) <= sent
            and _pinned(other) == _pinned(branch)
            for other in branches
        ):
            return branch
    return usable[0]


def _form(schema: Any, root: dict[str, Any], depth: int = 0) -> dict[str, Any]:
    """One way of satisfying `schema`, with its alternatives already chosen."""
    node = _deref(schema, root)
    if depth >= _MAX_DEPTH:
        return node
    for keyword in _COMBINATORS:
        clauses = node.get(keyword)
        if not isinstance(clauses, list) or not clauses:
            continue
        node = {k: v for k, v in node.items() if k != keyword}
        branches = [_deref(clause, root) for clause in clauses]
        picked = branches if keyword == "allOf" else [_choose(node, keyword, branches)]
        for branch in picked:
            node = _merge(node, _form(branch, root, depth + 1))
    return node


def _blank(key: str, kind: str, node: dict[str, Any]) -> str:
    """What goes in a place the model has to fill, never a value it could send.

    Angle brackets, so it does not pass for a path, a name or a command.
    """
    if kind == "string":
        return f"<{key}>"
    least = node.get("minimum")
    bound = f", min {least}" if isinstance(least, (int, float)) and least > 0 else ""
    return f"<{key}: {kind}{bound}>"


def copied_blanks(value: Any, key: str = "") -> list[str]:
    """The arguments whose text is their own blank, `<text>` for `text`."""
    if isinstance(value, dict):
        return [name for k, item in value.items() for name in copied_blanks(item, k)]
    if isinstance(value, list):
        return [name for item in value for name in copied_blanks(item, key)]
    return [key] if key and value == _blank(key, "string", {}) else []


def _value(schema: Any, root: dict[str, Any], key: str, depth: int = 0) -> Any:
    """A literal where the schema allows only one, else a blank of its type."""
    node = _form(schema, root)
    if "const" in node:
        return node["const"]
    kind = node.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "null")
    enum = node.get("enum")
    if isinstance(enum, list) and enum:
        choices = [item for item in enum if item is not None] or enum
        if len(choices) == 1:
            return choices[0]
        listed = "|".join(str(item) for item in choices)
        return f"<{listed}>" if len(listed) <= _MAX_CHOICES else f"<{key}: one of its enum>"
    if kind is None:
        if node.get("properties") or node.get("required"):
            kind = "object"
        else:
            kind = "array" if "items" in node else "string"
    if kind == "null":
        return None
    if depth < _MAX_DEPTH:
        if kind == "object" and _required(node):
            return _fields(node, root, depth + 1)
        if kind == "array":
            if node.get("maxItems") == 0:
                return []
            # One element even where none is demanded: an empty list does not
            # say what goes in it.
            least = node.get("minItems")
            count = max(1, least) if isinstance(least, int) else 1
            if count > _MAX_SHOWN:
                items = _form(node.get("items"), root).get("type")
                of = f" of {items}" if isinstance(items, str) else ""
                return f"<{key}: array{of}, at least {count}>"
            return [_value(node.get("items"), root, key, depth + 1) for _ in range(count)]
    return _blank(key, str(kind), node)


def _fields(node: dict[str, Any], root: dict[str, Any], depth: int) -> dict[str, Any]:
    properties = _properties(node)
    return {key: _value(properties.get(key), root, key, depth) for key in _required(node)}


def _example(schema: dict[str, Any]) -> dict[str, Any]:
    """The arguments a call cannot do without, in schema order, ready to fill."""
    return _fields(_form(schema, schema), schema, 0)


_IN_LIST = "[]."


def _arguments_of(tool: ToolDefinition) -> dict[str, Any]:
    """The example arguments of `tool`: the required ones and its first way."""
    schema = tool.input_schema or {}
    example = _example(schema)
    properties = _properties(_form(schema, schema))
    for name in [n for group in (tool.ways, tool.and_ways) if group for n in group[0]]:
        parent, inside, child = name.partition(_IN_LIST)
        if not inside:
            example[name] = _value(properties.get(name), schema, name)
            continue
        items = _form(properties.get(parent), schema).get("items")
        field = _properties(_form(items, schema)).get(child)
        example[parent] = [{child: _value(field, schema, child)}]
    return example


def _named(way: tuple[str, ...]) -> str:
    return " + ".join(way)


def _complete(way: tuple[str, ...], arguments: dict) -> bool:
    for name in way:
        parent, inside, child = name.partition(_IN_LIST)
        if inside:
            rows = arguments.get(parent)
            rows = rows if isinstance(rows, list) else []
            found = any(isinstance(row, dict) and row.get(child) for row in rows)
        else:
            value = arguments.get(name)
            # A coordinate of 0 and `enabled: false` came; an empty text did not.
            found = value is not None and value not in ("", [])
        if not found:
            return False
    return True


def _other_ways(tool: ToolDefinition) -> list[str]:
    return [_named(way) for group in (tool.ways, tool.and_ways) for way in group[1:]]


def ways_missed(tool: ToolDefinition, arguments: dict) -> str | None:
    """What to add to the refusal of a call that completes none of the tool's ways."""
    groups = [group for group in (tool.ways, tool.and_ways) if group]
    if all(any(_complete(way, arguments) for way in group) for group in groups):
        return None
    listed = ["; ".join(_named(way) for way in group) for group in groups]
    return "Ways to call it: " + ", and with any of: ".join(listed) + "."


def exact_call(tool: ToolDefinition) -> dict[str, Any]:
    """The `tool.call` arguments that run `tool`, ready to fill."""
    return {"name": tool.name, "arguments": _arguments_of(tool)}


def _example_of(tool: ToolDefinition) -> dict[str, Any] | None:
    """The example of `tool`, or None: a schema written by somebody else must
    never take the card, or the whole search, down with it."""
    try:
        example = _arguments_of(tool)
        size = len(json.dumps(example, ensure_ascii=False))
        return example if size <= _MAX_EXAMPLE else None
    except Exception:
        _LOG.warning("no example for %s", tool.name, exc_info=True)
        return None


def how_to_call(tool: ToolDefinition) -> dict[str, Any]:
    """Schema and exact call of one tool outside the list: deterministic, no ids."""
    example = _example_of(tool)
    filled = {} if example is None else {"arguments": example}
    return {
        "name": tool.name,
        "description": tool.description,
        "parameters": tool.input_schema,
        "call": {"tool": DOOR_TOOL, "arguments": {"name": tool.name, **filled}},
        **({"other_ways": others} if (others := _other_ways(tool)) else {}),
    }


def door_text(tools: list[ToolDefinition]) -> str:
    """The same block for the same tools, every time: it lives in the history."""
    blocks = []
    for tool in tools:
        arguments = _example_of(tool)
        example = "" if arguments is None else json.dumps(arguments, ensure_ascii=False)
        schema = json.dumps(tool.input_schema or {}, ensure_ascii=False, sort_keys=True)
        fill = " (fill each <...>)" if '"<' in example else ""
        others = "; ".join(_other_ways(tool))
        if others:
            example += f" (or instead: {others})"
        # In words, not as call syntax a model could copy into its text (C1, C2).
        blocks.append(
            f"- {tool.name}: {tool.description}\n  parameters: {schema}\n"
            f"  run it with {DOOR_TOOL}: name {tool.name}"
            + (f", arguments{fill} {example}" if example else "")
        )
    return "\n".join(blocks)


def _matches(name: str, registry) -> list[str]:
    from rinari.capability_search import search_capabilities

    names = [n for n in registry.names() if n != DOOR_TOOL]
    close = difflib.get_close_matches(name, names, n=_MATCHES, cutoff=0.5)
    query = name.replace(".", " ").replace("_", " ")
    searched = [row["name"] for row in search_capabilities(registry, query, limit=_MATCHES * 2)]
    return list(dict.fromkeys([*close, *(n for n in searched if n != DOOR_TOOL)]))[:_MATCHES]


def _calls_of(tools: list[ToolDefinition], registry) -> list[dict[str, Any]]:
    """`how_to_call` of each tool offered here, which the model has read from now on."""
    from rinari.mcp.versions import shown

    for tool in tools:
        shown(getattr(registry, "context", None), tool)
    return [how_to_call(tool) for tool in tools]


def _error(message: str, details: dict[str, Any]) -> ToolResult:
    return ToolResult(
        ok=False,
        error=ToolErrorInfo(ToolErrorCode.INVALID_ARGUMENT, message, True, details),
        origin="capability",
    )


def _not_connected(name: str, registry) -> ToolResult | None:
    """Why an MCP tool that is not registered cannot run yet (C6), or None.

    A server that is off, still connecting, failing or waiting for a new
    sign-in has no tools in the registry; the model is told that instead of
    "unknown tool".
    """
    from rinari.mcp.reach import absent_server

    absent = absent_server(name, registry)
    if absent is None:
        return None
    row, reason = absent
    server = str(row["name"])
    reauth = row.get("status") == "reauth_required"
    return ToolResult(
        ok=False,
        error=ToolErrorInfo(
            ToolErrorCode.AUTH_EXPIRED if reauth else ToolErrorCode.DEPENDENCY_ERROR,
            reason,
            retryable=row.get("status") == "connecting",
            details={"server": server, "status": row.get("status")},
        ),
        origin="mcp",
    )


# Doors one call may pass through (2026-12 review, 1): a model that wrapped
# its call in tool.call twice still means the tool inside. A fourth is refused.
_MAX_DOORS = 3
_DOOR_KEYS = frozenset({"name", "arguments"})
# Added by the registry to many schemas; it says nothing about which tool fits.
_INCIDENTAL_KEYS = frozenset({"request_id"})


def _empty_call() -> dict[str, Any]:
    return {"name": "<tool name>", "arguments": {}}


def _lookup(name: str, registry) -> ToolDefinition | None:
    """The registered tool `name` means, with the separator spellings resolved."""
    from rinari.tools.runtime import resolve_tool_name

    tool = registry.get(name)
    if tool is None:
        resolved = resolve_tool_name(name, registry.names())
        tool = registry.get(resolved) if resolved else None
    return tool


def _is_door(name: str, registry) -> bool:
    """`tool.call`, or a spelling of it the rest of the Engine resolves too
    (`tool_call`), unless a registered tool has that exact name."""
    if name == DOOR_TOOL:
        return True
    if not name or registry.get(name) is not None:
        return False
    from rinari.tools.runtime import resolve_tool_name

    names = registry.names()
    if DOOR_TOOL not in names:
        names = [*names, DOOR_TOOL]
    return resolve_tool_name(name, names) == DOOR_TOOL


def _as_object(raw: Any) -> dict[str, Any] | None:
    """`arguments` as an object (given as one, as JSON text, or absent), or None."""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _carries_call(inner: dict[str, Any], registry) -> bool:
    """Whether a door's `arguments` is itself a door call: {name, arguments}."""
    if "name" not in inner or not set(inner) <= _DOOR_KEYS:
        return False
    name = str(inner.get("name") or "").strip()
    if not name:
        return False
    # {"name": ...} alone is a call only when it names a tool: it could be
    # the arguments of a tool that takes a `name`.
    return "arguments" in inner or _is_door(name, registry) or _lookup(name, registry) is not None


def _required_met(schema: dict[str, Any], keys: set[str]) -> bool:
    """Whether `keys` hold every key the schema requires, alternatives included."""
    if not set(_required(schema)) <= keys:
        return False
    for keyword in ("oneOf", "anyOf", "allOf"):
        clauses = [c for c in schema.get(keyword) or () if isinstance(c, dict)]
        if not clauses:
            continue
        met = sum(set(_required(c)) <= keys for c in clauses)
        if keyword == "allOf" and met != len(clauses):
            return False
        if keyword == "anyOf" and met == 0:
            return False
        if keyword == "oneOf" and met != 1:
            return False
    return True


def _accepting(keys: set[str], registry) -> list[ToolDefinition]:
    """Up to three tools of this conversation whose schema takes exactly `keys`.

    Every required key is there and none is left over. A schema that takes
    any key fits everything, so it is never offered: no guess is better than
    a wrong one.
    """
    if not keys:
        return []
    from rinari.tools.availability import Availability
    from rinari.tools.schema import declared_properties

    look = Availability(getattr(registry, "context", None))
    fits: list[tuple[int, str, ToolDefinition]] = []
    for name in registry.names():
        tool = registry.get(name)
        if tool is None or name == DOOR_TOOL:
            continue
        schema = tool.input_schema or {}
        declared = declared_properties(schema)
        if declared is None or not keys <= declared or not _required_met(schema, keys):
            continue
        if look.of(tool)["available"] is False:
            continue
        # The tightest fit first: the fewest parameters left unused.
        fits.append((len(declared - keys - _INCIDENTAL_KEYS), name, tool))
    fits.sort(key=lambda item: (item[0], item[1]))
    return [tool for _, _, tool in fits[:_MATCHES]]


def _by_arguments(keys: set[str], registry) -> tuple[str, dict[str, Any]]:
    """The sentence and details that name the tools taking these arguments."""
    found = _accepting(keys, registry)
    listed = ", ".join(sorted(keys))
    if found:
        return (
            f" Tools here that take {listed}: {', '.join(t.name for t in found)}.",
            {"matches": _calls_of(found, registry)},
        )
    if keys:
        return (
            f" No tool here takes exactly {listed}; find the tool with capability.search.",
            {"call": _empty_call()},
        )
    return " Find the tool with capability.search.", {"call": _empty_call()}


def _needs_name(arguments: dict[str, Any]) -> set[str]:
    """The keys a door call without `name` brought: the tool's own arguments."""
    inner = _as_object(arguments.get("arguments"))
    if inner:
        return set(inner)
    return {key for key in arguments if key not in _DOOR_KEYS}


def _not_here(name: str, registry) -> ToolResult | None:
    """A tool Rinari has that this conversation does not, with why (A6), or None."""
    from rinari.tools.availability import absent_reason

    reason = absent_reason(name, getattr(registry, "context", None), registry)
    if reason is None:
        return None
    return ToolResult(
        ok=False,
        error=ToolErrorInfo(
            ToolErrorCode.UNSUPPORTED,
            f"{name} is not available in this conversation. {reason}",
            False,
            {"tool": name, "available": False, "reason": reason},
        ),
        origin="capability",
    )


def unwrap(call: ToolCall, registry) -> tuple[ToolCall, ToolResult | None]:
    """The real call a `tool.call` carries, or the error that explains how to fix it.

    Any other call comes back unchanged. The id stays the same, so the
    result still answers the model's own call. Unwrapping only changes what
    is called: the real call then goes through policy and approvals as if the
    model had named it. A call to a connector's tool, wrapped or not, that no
    longer fits the schema its server has now comes back with that schema.
    """
    from rinari.mcp.versions import for_an_old_schema, keep_current

    context = getattr(registry, "context", None)
    keep_current(registry, context)
    if not _is_door(call.name, registry):
        named = None if call.arguments_invalid else _lookup(call.name, registry)
        return call, for_an_old_schema(named, call.arguments, context) if named else None
    arguments = call.arguments if isinstance(call.arguments, dict) else {}
    doors = 1
    while True:
        requested = str(arguments.get("name") or "").strip()
        if call.arguments_invalid or not requested:
            hint, details = _by_arguments(_needs_name(arguments), registry)
            return ToolCall(id=call.id, name=requested or DOOR_TOOL, arguments=arguments), _error(
                "tool.call needs `name` (the exact tool name) and `arguments` (that tool's own "
                "arguments as an object, {} for none); find the tool and its exact call with "
                "capability.search." + hint,
                details,
            )
        if not _is_door(requested, registry):
            break
        inner = _as_object(arguments.get("arguments"))
        if inner is None or not _carries_call(inner, registry):
            # The door named as the tool to run, with that tool's arguments.
            hint, details = _by_arguments(set(inner or ()), registry)
            return ToolCall(id=call.id, name=DOOR_TOOL, arguments=arguments), _error(
                "`name` is the tool you want to run, not tool.call itself; put that tool's "
                "own arguments in `arguments`." + hint,
                details,
            )
        doors += 1
        if doors > _MAX_DOORS:
            return ToolCall(id=call.id, name=DOOR_TOOL, arguments=arguments), _error(
                f"The call is wrapped in tool.call more than {_MAX_DOORS} times. Call tool.call "
                "once: `name` is the tool to run and `arguments` its own arguments.",
                {"call": _empty_call()},
            )
        arguments = inner
    failed = ToolCall(id=call.id, name=requested, arguments=arguments)
    tool = _lookup(requested, registry)
    if tool is None and (waiting := _not_connected(requested, registry)) is not None:
        return failed, waiting
    if tool is None and (absent := _not_here(requested, registry)) is not None:
        return failed, absent
    if tool is None or tool.name == DOOR_TOOL:
        from rinari.tools.availability import Availability

        look = Availability(getattr(registry, "context", None))
        close = [registry.get(n) for n in _matches(requested, registry)]
        found = [t for t in close if t is not None and look.of(t)["available"] is not False]
        return failed, _error(
            f"Unknown tool {requested!r} for tool.call. Closest: "
            + (", ".join(t.name for t in found) or "none")
            + ". Use one of them as shown, or search with capability.search.",
            {"matches": _calls_of(found, registry)},
        )
    raw = arguments.get("arguments")
    if raw is None or raw == "":
        parsed: Any = {}
    elif isinstance(raw, dict):
        parsed = raw
    else:
        try:
            parsed = json.loads(str(raw))
        except ValueError as exc:
            return replace_name(failed, tool.name), _error(
                f"arguments for {tool.name} is not valid JSON ({exc.msg} at position {exc.pos}); "
                "send the arguments as an object.",
                how_to_call(tool),
            )
    if not isinstance(parsed, dict):
        return replace_name(failed, tool.name), _error(
            f"arguments for {tool.name} must be a JSON object, not {type(parsed).__name__}.",
            how_to_call(tool),
        )
    real = ToolCall(id=call.id, name=tool.name, arguments=parsed)
    return real, for_an_old_schema(tool, parsed, context)


def replace_name(call: ToolCall, name: str) -> ToolCall:
    return ToolCall(id=call.id, name=name, arguments=call.arguments)


__all__ = [
    "DOOR_TOOL",
    "door_text",
    "door_tool",
    "exact_call",
    "how_to_call",
    "unwrap",
]
