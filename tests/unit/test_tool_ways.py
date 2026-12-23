"""A tool that needs one of several optional arguments says so (plan 0.4.6, P2b).

The input schema cannot: the example call was `{}`, which the handler refuses.
"""

from __future__ import annotations

import dataclasses

import pytest

from rinari.tools.door import door_text, how_to_call, ways_missed
from tests.unit.test_every_tool import EVERY
from tests.unit.test_tool_contract import _ctx, _runtime

#: Each tool that declares ways, with all of them.
WITH_WAYS = {
    "browser.click": ["selector", "x + y"],
    "browser.drag": ["from_selector", "from_x + from_y"],
    "desktop.click": ["ref", "x + y", "cell"],
    "desktop.drag": [
        "from_ref + to_ref",
        "from_x + from_y + to_x + to_y",
        "from_cell + to_cell",
    ],
    "documents.create": ["spec", "spec_uri", "template"],
    "file.present": ["items[].path", "items[].url"],
    "job.watch": ["server + tool + until", "cancel"],
    "messages.sent": ["proposal_id", "inbox_id + who + text"],
    "owner.deliver": ["text", "files"],
    "process.logs": ["handle", "name"],
    "process.stop": ["handle", "name", "port"],
    "wait.for": ["port", "url", "output + handle", "file"],
}


def test_the_tools_that_need_one_of_several_arguments_declare_the_ways():
    declared = {
        name: [" + ".join(way) for way in tool.ways]
        for name in EVERY.names()
        if (tool := EVERY.get(name)).ways
    }
    assert declared == WITH_WAYS
    for name in declared:
        tool = EVERY.get(name)
        properties = tool.input_schema["properties"]
        for way in tool.ways:
            for argument in way:
                assert argument.partition("[]")[0] in properties, (name, argument)


@pytest.mark.parametrize("name", sorted(WITH_WAYS))
def test_the_example_shows_one_way_and_names_the_others(name):
    tool = EVERY.get(name)
    arguments = how_to_call(tool)["call"]["arguments"]["arguments"]
    assert ways_missed(tool, arguments) is None
    assert how_to_call(tool)["other_ways"] == WITH_WAYS[name][1:]
    assert f"(or instead: {'; '.join(WITH_WAYS[name][1:])})" in door_text([tool])


@pytest.mark.parametrize("name", ["wait.for", "process.stop", "documents.create"])
def test_a_refused_call_with_no_way_is_told_which_there_are(tmp_path, name):
    runtime = _runtime([EVERY.get(name)])
    result = runtime.execute(name, {}, _ctx(tmp_path, tmp_path))
    assert not result.ok
    if name != "documents.create" or result.error.code.value == "INVALID_ARGUMENT":
        assert f"Ways to call it: {'; '.join(WITH_WAYS[name])}." in result.error.message


def test_a_coordinate_of_zero_is_an_argument_that_came():
    assert ways_missed(EVERY.get("browser.click"), {"x": 0, "y": 0}) is None
    assert ways_missed(EVERY.get("browser.click"), {"x": 0}) is not None


@pytest.mark.fake_answers
def test_a_call_the_handler_accepts_is_not_refused_for_its_ways(tmp_path):
    from rinari.tools.definition import ToolResult

    accepting = dataclasses.replace(
        EVERY.get("process.stop"),
        handler=lambda args, ctx: ToolResult(ok=True, data={}),
        precheck=None,
    )
    result = _runtime([accepting]).execute("process.stop", {}, _ctx(tmp_path, tmp_path))
    assert result.error is None or result.error.code.value != "INVALID_ARGUMENT"
