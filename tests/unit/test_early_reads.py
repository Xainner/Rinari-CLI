"""Readers start while the model still writes (audit 2026-11, new function 8)."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

import pytest

from rinari.models.types import (
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    StopReason,
    ToolCall,
)
from rinari.runtime.agent import AgentLoop

from .test_agent_loop import env  # noqa: F401  (fixture)


@pytest.fixture
def world(request):
    """The agent-loop world of test_agent_loop: real tools and policy."""
    return request.getfixturevalue("env")


@dataclass
class StreamingCallsModel:
    """Announces each tool call as closed, then waits a moment as a model
    still writing would, and only then ends its response."""

    scripted: list[ModelResponse]
    announce: list[ToolCall] | None = None
    wait_for: threading.Event | None = None
    seen_during_stream: list[bool] = field(default_factory=list)

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(streaming=True, tool_calls=True, structured_output=True)

    def invoke(self, request: ModelRequest) -> ModelResponse:
        return self.scripted.pop(0)

    def invoke_stream(self, request: ModelRequest, on_delta) -> ModelResponse:
        response = self.scripted.pop(0)
        if response.tool_calls and request.tool_call_ready is not None:
            for call in self.announce if self.announce is not None else response.tool_calls:
                request.tool_call_ready(call)
            if self.wait_for is not None:
                self.seen_during_stream.append(self.wait_for.wait(2))
        elif response.content:
            on_delta(response.content)
        return response


def _spy(runtime):
    ran: list[tuple[str, dict]] = []
    started = threading.Event()
    real = runtime._invoke_handler

    def spy(tool, arguments, *rest, **kwargs):
        ran.append((tool.name, dict(arguments)))
        started.set()
        return real(tool, arguments, *rest, **kwargs)

    runtime._invoke_handler = spy
    return ran, started


def _turn(world, model):
    loop = AgentLoop(model, world["runtime"], world["assembler"])
    return loop.turn(world["ctx"], "read it", on_delta=lambda _text: None)


def test_a_read_runs_while_the_model_still_writes_and_only_once(world) -> None:
    (world["root"] / "a.txt").write_text("hello early\n", encoding="utf-8")
    ran, started = _spy(world["runtime"])
    call = ToolCall("r1", "fs.read", {"path": "a.txt"})
    model = StreamingCallsModel(
        scripted=[
            ModelResponse(content="", tool_calls=(call,), stop_reason=StopReason.TOOL_CALLS),
            ModelResponse(content="It says hello."),
        ],
        wait_for=started,
    )
    result = _turn(world, model)
    assert model.seen_during_stream == [True]
    assert [name for name, _ in ran] == ["fs.read"]
    assert result.content == "It says hello."
    tool_message = next(m for m in world["ctx"].history if m.role == "tool")
    assert "hello early" in tool_message.content


def test_a_writer_waits_for_the_finished_response(world) -> None:
    ran, started = _spy(world["runtime"])
    call = ToolCall("w1", "fs.write", {"path": "b.txt", "content": "x"})
    model = StreamingCallsModel(
        scripted=[
            ModelResponse(content="", tool_calls=(call,), stop_reason=StopReason.TOOL_CALLS),
            ModelResponse(content="Written."),
        ],
        wait_for=started,
    )
    _turn(world, model)
    assert model.seen_during_stream == [False]
    assert [name for name, _ in ran] == ["fs.write"]


def test_a_call_the_finished_response_changed_runs_as_written_there(world) -> None:
    (world["root"] / "a.txt").write_text("first\n", encoding="utf-8")
    (world["root"] / "b.txt").write_text("second\n", encoding="utf-8")
    ran, started = _spy(world["runtime"])
    model = StreamingCallsModel(
        scripted=[
            ModelResponse(
                content="",
                tool_calls=(ToolCall("r1", "fs.read", {"path": "b.txt"}),),
                stop_reason=StopReason.TOOL_CALLS,
            ),
            ModelResponse(content="Done."),
        ],
        announce=[ToolCall("r1", "fs.read", {"path": "a.txt"})],
        wait_for=started,
    )
    _turn(world, model)
    assert ran == [("fs.read", {"path": "a.txt"}), ("fs.read", {"path": "b.txt"})]
    tool_message = next(m for m in world["ctx"].history if m.role == "tool")
    assert "second" in tool_message.content and "first" not in tool_message.content


def test_the_switch_turns_it_off(world, monkeypatch) -> None:
    monkeypatch.setenv("RINARI_EARLY_READS", "0")
    (world["root"] / "a.txt").write_text("hello\n", encoding="utf-8")
    ran, started = _spy(world["runtime"])
    model = StreamingCallsModel(
        scripted=[
            ModelResponse(
                content="",
                tool_calls=(ToolCall("r1", "fs.read", {"path": "a.txt"}),),
                stop_reason=StopReason.TOOL_CALLS,
            ),
            ModelResponse(content="Done."),
        ],
        wait_for=started,
    )
    _turn(world, model)
    assert model.seen_during_stream == []  # no listener was offered to the model
    assert [name for name, _ in ran] == ["fs.read"]


class _Heard:
    def __init__(self) -> None:
        self.calls: list[ToolCall] = []

    @property
    def tool_call_ready(self):
        return self.calls.append


def test_anthropic_announces_a_tool_use_block_once_it_is_closed() -> None:
    from rinari.providers.adapters.anthropic import _ToolCallBlockAccumulator

    heard = _Heard()
    calls = _ToolCallBlockAccumulator()
    calls.begin(1, {"type": "tool_use", "id": "t1", "name": "fs.read"})
    calls.append_json(1, '{"path": ')
    calls.append_json(1, '"a.txt"}')
    assert heard.calls == []
    calls.close(1, heard)
    assert [(c.id, c.name, c.arguments) for c in heard.calls] == [
        ("t1", "fs.read", {"path": "a.txt"})
    ]
    calls.close(0, heard)  # a text block closing announces nothing
    assert len(heard.calls) == 1


def test_chat_completions_announce_a_call_when_the_next_one_starts() -> None:
    from rinari.providers.adapters.openai_compatible import _ToolCallAccumulator

    heard = _Heard()
    calls = _ToolCallAccumulator()
    calls.update([{"index": 0, "id": "c1", "function": {"name": "web.fetch", "arguments": "{"}}])
    calls.announce_closed(heard)
    calls.update([{"index": 0, "function": {"arguments": '"url": "https://a.test"}'}}])
    calls.announce_closed(heard)
    assert heard.calls == []  # still being written
    calls.update([{"index": 1, "id": "c2", "function": {"name": "web.fetch", "arguments": ""}}])
    calls.announce_closed(heard)
    calls.announce_closed(heard)
    assert [(c.id, c.arguments) for c in heard.calls] == [("c1", {"url": "https://a.test"})]


def test_responses_announce_a_function_call_when_its_item_is_done() -> None:
    from rinari.providers.adapters.responses import _ResponsesStreamAccumulator

    heard = _Heard()
    acc = _ResponsesStreamAccumulator(None, heard)
    done = {
        "type": "response.output_item.done",
        "output_index": 0,
        "item": {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "git.status",
            "arguments": "{}",
        },
    }
    acc.update(done, lambda _d: None)
    broken = {
        **done,
        "output_index": 1,
        "item": {**done["item"], "call_id": "call_2", "arguments": '{"pa'},
    }
    acc.update(broken, lambda _d: None)
    assert [(c.id, c.name, c.arguments) for c in heard.calls] == [("call_1", "git.status", {})]


def test_a_read_after_a_write_in_the_same_response_reads_what_was_written(world) -> None:
    (world["root"] / "a.txt").write_text("old\n", encoding="utf-8")
    ran, started = _spy(world["runtime"])
    write = ToolCall("w1", "fs.write", {"path": "a.txt", "content": "new\n"})
    read = ToolCall("r1", "fs.read", {"path": "a.txt"})
    model = StreamingCallsModel(
        scripted=[
            ModelResponse(content="", tool_calls=(write, read), stop_reason=StopReason.TOOL_CALLS),
            ModelResponse(content="Done."),
        ],
        wait_for=started,
    )
    _turn(world, model)
    assert model.seen_during_stream == [False]
    assert [name for name, _ in ran] == ["fs.write", "fs.read"]
    results = [m.content for m in world["ctx"].history if m.role == "tool"]
    assert "new" in results[-1] and "old" not in results[-1]
