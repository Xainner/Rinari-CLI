"""The `tool.call` template shown for a tool: valid once filled, honest about blanks."""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import rinari
from rinari.agency.tools import direct_tools, presence_tools, team_tools
from rinari.agents.tools import agent_tools
from rinari.mcp.resources import resource_tools
from rinari.schedule.tools import schedule_tools
from rinari.skills.tools import skill_tools
from rinari.tools import door
from rinari.tools.catalog import builtin_catalog
from rinari.tools.definition import ToolDefinition
from rinari.tools.door import door_text, door_tool, exact_call, how_to_call
from rinari.tools.native.artifact_import import artifact_import_tools
from rinari.tools.native.audio import speak_tools
from rinari.tools.native.autonomy import autonomy_tools
from rinari.tools.native.channel import channel_tools
from rinari.tools.native.chat_hands import chat_hand_tools
from rinari.tools.native.children import child_tools
from rinari.tools.native.desktop import desktop_tools
from rinari.tools.native.image_create import image_create_tools
from rinari.tools.native.job_watch import job_watch_tools
from rinari.tools.native.messages import message_tools
from rinari.tools.native.rinari_state import rinari_state_tools
from rinari.tools.native.ssh import ssh_tools
from rinari.tools.schema import validate_against

_BLANK = re.compile(r"^<.+>$")
# Their schemas come from a connected server or an imported document.
_DYNAMIC = {"mcp/adapter.py", "openapi/tools.py"}


def _every_tool() -> list[ToolDefinition]:
    """The inspection catalog plus what only a session, or an option, registers.

    A list, not a registry: a name offered by two packs has two schemas.
    """
    catalog = builtin_catalog()
    found = [catalog.get(name) for name in catalog.names()]
    host = MagicMock()
    for tools in (
        agent_tools(host),
        skill_tools(host),
        schedule_tools(host),
        rinari_state_tools(host),
        speak_tools(host),
        ssh_tools(None),
        team_tools(host),
        direct_tools(host),
        presence_tools(host),
        resource_tools(),
        artifact_import_tools(host, remote_target=None),
        channel_tools(host),
        autonomy_tools(host),
        chat_hand_tools(host),
        message_tools(host),
        child_tools(host),
        desktop_tools(host),
        image_create_tools(host),
        job_watch_tools(host),
        [door_tool()],
    ):
        found.extend(tools)
    return found


def _variants(schema) -> list[dict]:
    """A schema and every branch under it: any of them may type a blank."""
    if not isinstance(schema, dict):
        return []
    found = [schema]
    for keyword in ("allOf", "anyOf", "oneOf"):
        for branch in schema.get(keyword) or ():
            found.extend(_variants(branch))
    return found


def _samples(node: dict) -> list:
    if "enum" in node:
        return list(node["enum"])
    kind = node.get("type", "string")
    kind = kind[0] if isinstance(kind, list) else kind
    number = node.get("minimum", 1)
    text = "x" * max(1, node.get("minLength", 1))
    samples = {"string": text, "integer": number, "number": number, "boolean": True}
    if kind == "array":
        # A list too long to show is one blank for the whole list.
        return [_samples(node.get("items", {}))[:1] * node.get("minItems", 0)]
    return [samples.get(kind, {})]


def _filled(value, schemas: list[dict]):
    """`value` with each blank replaced by something of the type declared there."""
    nodes = [node for schema in schemas for node in _variants(schema)]
    if isinstance(value, dict):
        return {
            key: _filled(
                item, [n["properties"][key] for n in nodes if key in n.get("properties", {})]
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_filled(item, [n["items"] for n in nodes if "items" in n]) for item in value]
    if isinstance(value, str) and _BLANK.match(value):
        for node in nodes:
            for sample in _samples(node):
                if not validate_against(node, sample):
                    return sample
        return value
    # Anything that is not a blank must be the only value the schema allows.
    assert any(n.get("const") == value or n.get("enum") == [value] for n in nodes), (
        f"{value!r} is offered as if it were a value to send"
    )
    return value


def test_every_template_is_valid_once_its_blanks_are_filled() -> None:
    broken = {}
    for tool in _every_tool():
        schema = tool.input_schema or {}
        try:
            arguments = _filled(exact_call(tool)["arguments"], [schema])
        except AssertionError as exc:
            broken[tool.name] = str(exc).splitlines()[0]
            continue
        if errors := validate_against(schema, arguments):
            broken[tool.name] = errors[0]
    assert not broken, f"{len(broken)} templates break their schema: {broken}"


def test_no_module_that_defines_tools_is_left_out_of_that_walk() -> None:
    root = Path(rinari.__file__).parent
    walked = {tool.handler.__module__ for tool in _every_tool()}
    missing = [
        relative
        for path in root.rglob("*.py")
        if "ToolDefinition(\n" in path.read_text(encoding="utf-8")
        and (relative := path.relative_to(root).as_posix()) not in _DYNAMIC
        and "rinari." + relative[:-3].replace("/", ".") not in walked
    ]
    assert not missing


def _arguments(schema: dict) -> dict:
    return exact_call(ToolDefinition(name="a.b", description="", input_schema=schema))["arguments"]


def _object(required: list[str], /, **properties) -> dict:
    return {"type": "object", "properties": properties, "required": required}


_TEXT = {"type": "string"}


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        # A blank names what goes there and, unless it is text, its type.
        (
            _object(
                ["path", "line", "ratio", "force"],
                path=_TEXT,
                line={"type": "integer", "minimum": 1},
                ratio={"type": "number"},
                force={"type": "boolean"},
            ),
            {
                "path": "<path>",
                "line": "<line: integer, min 1>",
                "ratio": "<ratio: number>",
                "force": "<force: boolean>",
            },
        ),
        # One allowed value is written; several are a choice left to the model.
        (
            _object(
                ["a", "b", "c"],
                a={"const": "fixed"},
                b={"type": "string", "enum": ["only"]},
                c={"type": "string", "enum": ["stop", "start"]},
            ),
            {"a": "fixed", "b": "only", "c": "<stop|start>"},
        ),
        (
            _object(["c"], c={"enum": [f"choice-{n}" for n in range(40)]}),
            {"c": "<c: one of its enum>"},
        ),
        # Nested objects and lists, with as many elements as are demanded.
        (
            _object(
                ["steps", "tags", "pair", "env"],
                steps={"type": "array", "items": _object(["name"], name=_TEXT, note=_TEXT)},
                tags={"type": "array", "items": _TEXT},
                pair={"type": "array", "items": _TEXT, "minItems": 2},
                env={"type": "object"},
            ),
            {
                "steps": [{"name": "<name>"}],
                "tags": ["<tags>"],
                "pair": ["<pair>", "<pair>"],
                "env": "<env: object>",
            },
        ),
        # Alternatives: one of them, never none and never two.
        (
            {
                "type": "object",
                "properties": {"url": _TEXT, "source_id": _TEXT},
                "anyOf": [{"required": ["url"]}, {"required": ["source_id"]}],
            },
            {"url": "<url>"},
        ),
        (
            {
                **_object(["path"], path=_TEXT, old=_TEXT),
                "oneOf": [{"required": ["old"]}, {"required": []}],
            },
            {"path": "<path>", "old": "<old>"},
        ),
        (
            {
                "type": "object",
                "properties": {"a": _TEXT, "b": _TEXT},
                "oneOf": [{"required": ["a", "b"]}, {"required": ["b"]}],
            },
            {"b": "<b>"},
        ),
        (
            {
                "type": "object",
                "oneOf": [
                    _object(["op", "id"], op={"const": "drop"}, id=_TEXT),
                    _object(["op", "id"], op={"const": "keep"}, id=_TEXT),
                ],
            },
            {"op": "drop", "id": "<id>"},
        ),
        (
            {"allOf": [_object(["a"], a=_TEXT), _object(["b"], b={"type": "integer"})]},
            {"a": "<a>", "b": "<b: integer>"},
        ),
        # What connectors send: references, nullable values, type lists.
        (
            {
                **_object(["where", "n"], where={"$ref": "#/$defs/Place"}),
                "$defs": {"Place": _object(["city"], city=_TEXT)},
            },
            {"where": {"city": "<city>"}, "n": "<n>"},
        ),
        (
            _object(
                ["a", "b"],
                a={"anyOf": [{"type": "null"}, {"type": "integer"}]},
                b={"type": ["null", "string"]},
            ),
            {"a": "<a: integer>", "b": "<b>"},
        ),
    ],
)
def test_a_template_for_each_kind_of_construction(schema, expected) -> None:
    assert _arguments(schema) == expected


def test_a_long_list_is_one_blank_and_a_short_one_is_shown() -> None:
    vector = {"type": "array", "items": {"type": "number"}, "minItems": 1536}
    four = {"type": "array", "items": _TEXT, "minItems": 4}
    schema = _object(["vector", "four"], vector=vector, four=four)
    assert _arguments(schema) == {
        "vector": "<vector: array of number, at least 1536>",
        "four": ["<four>"] * 4,
    }
    filled = _filled(_arguments(schema), [schema])
    assert not validate_against(schema, filled)


@pytest.mark.parametrize(
    "target",
    [True, False, [{"type": "integer"}], "text", 3, None],
)
def test_a_reference_to_something_that_is_no_schema_still_gives_a_card(target) -> None:
    schema = _object(["payload"], payload={"$ref": "#/$defs/P"}) | {"$defs": {"P": target}}
    assert _arguments(schema) == {"payload": "<payload>"}


def test_a_reference_that_goes_through_a_list_resolves() -> None:
    first = {"anyOf": [_object(["k"], k={"type": "integer"}), {"type": "null"}]}
    schema = _object(["b"], a=first, b={"$ref": "#/properties/a/anyOf/0"})
    assert _arguments(schema) == {"b": {"k": "<k: integer>"}}


def test_a_card_whose_example_cannot_be_built_goes_out_without_it(monkeypatch) -> None:
    def broken(tool):
        raise TypeError("odd schema")

    monkeypatch.setattr(door, "_arguments_of", broken)
    tool = ToolDefinition(name="a.b", description="", input_schema=_object(["q"], q=_TEXT))
    assert how_to_call(tool)["call"] == {"tool": "tool.call", "arguments": {"name": "a.b"}}
    assert door_text([tool]).endswith("run it with tool.call: name a.b")


def test_an_example_that_multiplies_into_megabytes_is_left_out() -> None:
    keys = [f"k{i}" for i in range(8)]
    node = _object(keys, **{key: {"$ref": "#/$defs/n"} for key in keys})
    schema = _object(["f"], f={"$ref": "#/$defs/n"}) | {"$defs": {"n": node}}
    tool = ToolDefinition(name="a.b", description="", input_schema=schema)
    assert "arguments" not in how_to_call(tool)["call"]["arguments"]
    assert len(door_text([tool])) < 4_000


def test_a_schema_that_refers_to_itself_still_ends() -> None:
    node = _object(["next"], next={"$ref": "#/$defs/Node"})
    assert "<next: object>" in json.dumps(_arguments({**node, "$defs": {"Node": node}}))


def test_the_card_says_to_fill_blanks_only_when_there_are_any() -> None:
    def card(schema: dict) -> str:
        return door_text([ToolDefinition(name="a.b", description="", input_schema=schema)])

    assert 'arguments (fill each <...>) {"q": "<q>"}' in card(_object(["q"], q=_TEXT))
    assert card(_object([])).endswith("arguments {}")
