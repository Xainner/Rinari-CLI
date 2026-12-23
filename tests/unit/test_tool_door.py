"""tool.call, the door to tools outside the conversation's list (F42)."""

from __future__ import annotations

from rinari.models.types import ToolCall
from rinari.tools.definition import ToolDefinition
from rinari.tools.door import door_text, door_tool, exact_call, unwrap
from rinari.tools.registry import ToolRegistry


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register_all(
        [
            ToolDefinition(
                name="documents.create",
                description="Create a document.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": ["docx", "pptx"]},
                        "title": {"type": "string"},
                        "pages": {"type": "integer"},
                    },
                    "required": ["kind", "title"],
                },
                always_loaded=False,
            ),
            ToolDefinition(
                name="mcp.Lab.generate_image",
                description="Generate an image.",
                input_schema={"type": "object", "properties": {}},
                manifest={"source": "mcp", "server": "Lab"},
            ),
            door_tool(),
        ]
    )
    return registry


def test_the_exact_call_fills_the_required_arguments_in_order() -> None:
    tool = _registry().get("documents.create")
    assert exact_call(tool) == {
        "name": "documents.create",
        "arguments": {"kind": "<docx|pptx>", "title": "<title>"},
    }
    assert door_text([tool]) == door_text([tool])


def test_other_calls_pass_through_untouched() -> None:
    call = ToolCall("1", "fs.read", {"path": "a"})
    assert unwrap(call, _registry()) == (call, None)


def test_arguments_as_text_or_as_an_object_and_a_separator_typo() -> None:
    registry = _registry()
    text = ToolCall("1", "tool.call", {"name": "documents.create", "arguments": '{"kind": "docx"}'})
    real, error = unwrap(text, registry)
    assert error is None and real == ToolCall("1", "documents.create", {"kind": "docx"})
    obj = ToolCall("2", "tool.call", {"name": "mcp_Lab_generate_image", "arguments": {}})
    real, error = unwrap(obj, registry)
    assert error is None and real.name == "mcp.Lab.generate_image"
    empty = ToolCall("3", "tool.call", {"name": "mcp.Lab.generate_image"})
    assert unwrap(empty, registry)[0].arguments == {}


def test_the_door_does_not_open_itself_and_needs_a_name() -> None:
    registry = _registry()
    _real, error = unwrap(
        ToolCall("1", "tool.call", {"name": "tool.call", "arguments": "{}"}), registry
    )
    assert error is not None and error.error.retryable
    _real, error = unwrap(ToolCall("2", "tool.call", {"arguments": "{}"}), registry)
    assert error is not None and "needs `name`" in error.error.message


def test_arguments_that_are_not_an_object_show_the_schema() -> None:
    registry = _registry()
    real, error = unwrap(
        ToolCall("1", "tool.call", {"name": "documents.create", "arguments": "[1, 2]"}), registry
    )
    assert real.name == "documents.create"
    assert "must be a JSON object" in error.error.message
    assert error.error.details["parameters"]["required"] == ["kind", "title"]


def test_the_door_itself_refuses_to_run_outside_the_loop() -> None:
    result = door_tool().handler({"name": "fs.read", "arguments": "{}"}, None)
    assert not result.ok


def test_the_door_takes_an_object_and_its_note_is_not_call_syntax() -> None:
    """Audit 2026-11, C2: JSON inside a string doubled every escape and local
    models copied `tool.call {...}` into their text instead of calling."""
    door = door_tool()
    assert door.input_schema["properties"]["arguments"]["type"] == ["object", "string"]
    assert "as text" not in door.description
    note = door_text([_registry().get("documents.create")])
    assert "tool.call {" not in note
    assert (
        "run it with tool.call: name documents.create, "
        'arguments (fill each <...>) {"kind": "<docx|pptx>"' in note
    )
    long_text = 'a "quoted"\nline ' * 200
    real, error = unwrap(
        ToolCall(
            "1",
            "tool.call",
            {"name": "documents.create", "arguments": {"kind": "docx", "title": long_text}},
        ),
        _registry(),
    )
    assert error is None and real.arguments["title"] == long_text


# -- 2026-12 tool review, 1: the door named as the tool, nested doors, `tool_call` --


def _fs_registry() -> ToolRegistry:
    """A neutral catalog: a reader, a writer and a tool that takes any key."""
    registry = _registry()
    registry.register_all(
        [
            ToolDefinition(
                name="notes.read",
                description="Read a note.",
                input_schema={
                    "type": "object",
                    "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}},
                    "required": ["path"],
                },
            ),
            ToolDefinition(
                name="notes.write",
                description="Write a note.",
                input_schema={
                    "type": "object",
                    "properties": {"path": {"type": "string"}, "text": {"type": "string"}},
                    "required": ["path", "text"],
                },
            ),
            ToolDefinition(
                name="anything.goes",
                description="Takes any key.",
                input_schema={"type": "object", "additionalProperties": True},
            ),
        ]
    )
    return registry


def _door(arguments, call_id="1", name="tool.call") -> ToolCall:
    return ToolCall(call_id, name, arguments)


def test_a_door_inside_the_door_is_unwrapped_once_and_twice() -> None:
    registry = _fs_registry()
    once = _door(
        {"name": "tool.call", "arguments": {"name": "notes.read", "arguments": {"path": "a"}}}
    )
    real, error = unwrap(once, registry)
    assert error is None and real == ToolCall("1", "notes.read", {"path": "a"})
    twice = _door(
        {
            "name": "tool.call",
            "arguments": {
                "name": "tool.call",
                "arguments": {"name": "notes.write", "arguments": {"path": "a", "text": "b"}},
            },
        }
    )
    real, error = unwrap(twice, registry)
    assert error is None and real == ToolCall("1", "notes.write", {"path": "a", "text": "b"})


def test_a_nested_door_may_bring_its_arguments_as_text() -> None:
    registry = _fs_registry()
    text = _door(
        {
            "name": "tool.call",
            "arguments": '{"name": "notes.read", "arguments": "{\\"path\\": \\"a\\"}"}',
        }
    )
    real, error = unwrap(text, registry)
    assert error is None and real == ToolCall("1", "notes.read", {"path": "a"})


def test_four_doors_are_refused() -> None:
    def doors(count: int) -> ToolCall:
        """A call to notes.read inside `count` doors, the outermost being the call."""
        arguments: dict = {"name": "notes.read", "arguments": {"path": "a"}}
        for _ in range(count - 1):
            arguments = {"name": "tool.call", "arguments": arguments}
        return _door(arguments)

    assert unwrap(doors(3), _fs_registry()) == (ToolCall("1", "notes.read", {"path": "a"}), None)
    real, error = unwrap(doors(4), _fs_registry())
    assert real.name == "tool.call"
    assert error is not None and "more than 3 times" in error.error.message


def test_the_door_named_as_the_tool_suggests_the_one_that_takes_those_arguments() -> None:
    real, error = unwrap(
        _door({"name": "tool.call", "arguments": {"path": "a", "text": "b"}}), _fs_registry()
    )
    assert real.name == "tool.call"
    message = error.error.message
    assert message.startswith("`name` is the tool you want to run, not tool.call itself")
    assert "notes.write" in message and "notes.read" not in message
    assert [m["name"] for m in error.error.details["matches"]] == ["notes.write"]
    # The tool that takes any key fits everything: never offered.
    assert "anything.goes" not in message


def test_the_door_named_as_the_tool_invents_nothing_when_no_tool_takes_them() -> None:
    _real, error = unwrap(
        _door({"name": "tool.call", "arguments": {"colour": "red", "size": 3}}), _fs_registry()
    )
    message = error.error.message
    assert "No tool here takes exactly colour, size" in message
    assert "matches" not in error.error.details
    # Neither does a required key that is missing: notes.write needs text too.
    _real, error = unwrap(_door({"name": "tool.call", "arguments": {"text": "b"}}), _fs_registry())
    assert "matches" not in error.error.details


def test_at_most_three_tools_are_suggested_tightest_first() -> None:
    registry = _fs_registry()
    for index in range(5):
        registry.register(
            ToolDefinition(
                name=f"paths.tool{index}",
                description="Takes a path.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        **{f"extra{n}": {"type": "string"} for n in range(index)},
                    },
                    "required": ["path"],
                },
            )
        )
    _real, error = unwrap(_door({"name": "tool.call", "arguments": {"path": "a"}}), registry)
    names = [m["name"] for m in error.error.details["matches"]]
    assert names == ["paths.tool0", "notes.read", "paths.tool1"]


def test_a_door_without_a_name_asks_for_an_object_and_suggests_by_its_arguments() -> None:
    _real, error = unwrap(_door({"arguments": {"path": "a", "text": "b"}}), _fs_registry())
    message = error.error.message
    assert "needs `name`" in message and "as an object" in message and "as text" not in message
    assert error.error.details["matches"][0]["name"] == "notes.write"
    _real, error = unwrap(_door({}), _fs_registry())
    assert error.error.details["call"] == {"name": "<tool name>", "arguments": {}}


def test_tool_call_spelled_with_an_underscore_is_the_door() -> None:
    registry = _fs_registry()
    real, error = unwrap(
        _door({"name": "notes.read", "arguments": {"path": "a"}}, name="tool_call"), registry
    )
    assert error is None and real == ToolCall("1", "notes.read", {"path": "a"})
    nested = _door({"name": "Tool_Call", "arguments": {"name": "notes.read", "arguments": {}}})
    assert unwrap(nested, registry) == (ToolCall("1", "notes.read", {}), None)
    # A registered tool with that exact name is that tool, not the door.
    registry.register(
        ToolDefinition(name="tool_call", description="x", input_schema={"type": "object"})
    )
    own = _door({"name": "notes.read"}, name="tool_call")
    assert unwrap(own, registry) == (own, None)


# -- A6: a tool Rinari has, missing from this conversation ---------------------------


def test_a_tool_only_some_conversations_get_says_why_instead_of_unknown() -> None:
    real, error = unwrap(_door({"name": "desktop.click", "arguments": {}}), _fs_registry())
    assert real.name == "desktop.click"
    assert error.error.code.value == "UNSUPPORTED" and not error.error.retryable
    assert error.error.message.startswith("desktop.click is not available in this conversation.")
    assert "Unknown tool" not in error.error.message
    assert error.error.details["available"] is False
    # A name Rinari does not have is still unknown, with the closest names.
    _real, unknown = unwrap(_door({"name": "notes.reed", "arguments": {}}), _fs_registry())
    assert "Unknown tool 'notes.reed'" in unknown.error.message


def test_what_a_sub_agent_was_not_given_is_said_by_its_registry() -> None:
    registry = _fs_registry()
    registry.withheld["notes.delete"] = "This agent (reviewer) was not given it."
    _real, error = unwrap(_door({"name": "notes.delete", "arguments": {}}), registry)
    assert "This agent (reviewer) was not given it." in error.error.message
