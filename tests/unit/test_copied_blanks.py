"""An example's blank sent as it is never leaves this computer."""

from __future__ import annotations

import pytest

from rinari.tools.definition import ClassifiedAction, ToolDefinition, ToolResult
from tests.unit.test_tool_contract import _ctx, _runtime, project  # noqa: F401

_SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "buttons": {"type": "array", "items": {"type": "object"}},
    },
}


def _call(project, effects, arguments):  # noqa: F811
    tmp, root = project
    sent: list[dict] = []
    tool = ToolDefinition(
        name="demo.send",
        description="",
        input_schema=_SCHEMA,
        side_effects=effects,
        classify=lambda args: ClassifiedAction("fs.read", ""),
        handler=lambda args, ctx: sent.append(args) or ToolResult(ok=True, data={}),
    )
    return _runtime([tool]).execute("demo.send", arguments, _ctx(tmp, root)), sent


@pytest.mark.parametrize(
    "effects", ["communication", "financial", "remote-reversible", "remote-destructive"]
)
@pytest.mark.parametrize("arguments", [{"text": "<text>"}, {"buttons": [{"label": "<label>"}]}])
def test_a_blank_copied_literally_is_refused_outside(project, effects, arguments):  # noqa: F811
    result, sent = _call(project, effects, arguments)

    assert not result.ok and result.error.code.value == "INVALID_ARGUMENT"
    assert "blank <" in result.error.message and not sent


@pytest.mark.parametrize(
    "effects,arguments",
    [
        ("none", {"text": "<text>"}),
        ("local-reversible", {"text": "<text>"}),
        ("communication", {"text": "<b>hola</b>"}),
        ("communication", {"text": "<path>"}),
    ],
)
def test_reads_local_work_and_real_text_are_left_alone(project, effects, arguments):  # noqa: F811
    _result, sent = _call(project, effects, arguments)

    assert sent == [arguments]
