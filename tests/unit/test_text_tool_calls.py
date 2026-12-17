"""Tool calls a local model wrote as text become calls (audit 2026-11, C1)."""

from __future__ import annotations

import json

import httpx

from rinari.models.types import (
    ChatMessage,
    ModelRequest,
    ModelResponse,
    StopReason,
    ToolCall,
    ToolSchema,
)
from rinari.providers.adapters.openai_compatible import OpenAICompatibleAdapter
from rinari.providers.adapters.text_calls import recover

TOOLS = (
    ToolSchema(
        "fs.read",
        "Read a file.",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}},
        },
    ),
    ToolSchema("git.status", "Status.", {"type": "object", "properties": {}}),
)
ALIASES = {"fs_read": "fs.read", "git_status": "git.status"}
WIRE = {real: alias for alias, real in ALIASES.items()}


def _request(tools=TOOLS) -> ModelRequest:
    return ModelRequest(model="local", messages=(ChatMessage("user", "read it"),), tools=tools)


def _recover(text: str, **kwargs) -> ModelResponse:
    response = ModelResponse(
        content=text,
        continuation={"protocol": "chat", "message": {"role": "assistant", "content": text}},
        **kwargs,
    )
    return recover(response, _request(), lambda name: WIRE.get(name, name))


def _calls(response: ModelResponse) -> list[tuple[str, dict]]:
    return [(call.name, call.arguments) for call in response.tool_calls]


def test_hermes_qwen_markup_becomes_a_call_and_leaves_the_text() -> None:
    response = _recover(
        "Let me look.\n<tool_call>\n"
        '{"name": "fs_read", "arguments": {"path": "a.txt"}}\n</tool_call>'
    )
    assert _calls(response) == [("fs_read", {"path": "a.txt"})]
    assert response.content == "Let me look."
    assert response.stop_reason is StopReason.TOOL_CALLS
    replay = response.continuation["message"]
    assert replay["content"] == "Let me look."
    assert replay["tool_calls"][0]["function"] == {
        "name": "fs_read",
        "arguments": '{"path": "a.txt"}',
    }
    assert replay["tool_calls"][0]["id"] == response.tool_calls[0].id


def test_qwen3_coder_xml_reads_values_by_the_declared_type() -> None:
    response = _recover(
        "<tool_call>\n<function=fs.read>\n<parameter=path>\nsrc/a b.py\n</parameter>\n"
        "<parameter=limit>\n40\n</parameter>\n</function>\n</tool_call>"
    )
    assert _calls(response) == [("fs_read", {"path": "src/a b.py", "limit": 40})]
    assert response.content == ""


def test_llama_and_mistral_forms_and_several_calls_in_order() -> None:
    llama = _recover(
        '<function=git_status>{}</function> then <function=fs_read>{"path": "b"}</function>'
    )
    assert _calls(llama) == [("git_status", {}), ("fs_read", {"path": "b"})]
    listed = _recover(
        '[TOOL_CALLS] [{"name": "git_status", "arguments": {}}, '
        '{"name": "fs_read", "arguments": {"path": "c"}}]'
    )
    assert _calls(listed) == [("git_status", {}), ("fs_read", {"path": "c"})]
    args = _recover('[TOOL_CALLS]fs_read[ARGS]{"path": "d"}')
    assert _calls(args) == [("fs_read", {"path": "d"})]


def test_what_is_not_a_call_stays_text() -> None:
    unknown = '<tool_call>{"name": "rm_rf", "arguments": {}}</tool_call>'
    assert _recover(unknown).tool_calls == ()
    mixed = unknown + '<tool_call>{"name": "fs_read", "arguments": {}}</tool_call>'
    assert _recover(mixed).tool_calls == ()  # one unknown name: nothing at all
    fenced = (
        'Write it like this:\n```\n<tool_call>{"name": "fs_read", "arguments": {}}</tool_call>\n```'
    )
    assert _recover(fenced).tool_calls == ()
    broken = '<tool_call>{"name": "fs_read", "arguments": {"path": </tool_call>'
    assert _recover(broken).tool_calls == ()
    cut = '<tool_call>{"name": "fs_read", "arguments": {}}</tool_call>'
    assert _recover(cut, stop_reason=StopReason.MAX_TOKENS).tool_calls == ()
    structured = ModelResponse(
        content='<tool_call>{"name": "fs_read", "arguments": {}}</tool_call>',
        tool_calls=(ToolCall("1", "git_status", {}),),
    )
    assert recover(structured, _request()).tool_calls == structured.tool_calls
    no_tools = ModelResponse(content='<tool_call>{"name": "fs_read", "arguments": {}}</tool_call>')
    assert recover(no_tools, _request(tools=())).tool_calls == ()


def test_a_local_server_that_answers_with_markup_gets_a_call_back() -> None:
    body = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "<tool_call>\n"
                    '{"name": "fs_read", "arguments": {"path": "x"}}\n</tool_call>',
                },
                "finish_reason": "stop",
            }
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    adapter = OpenAICompatibleAdapter(
        "http://127.0.0.1:8080/v1", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    response = adapter.invoke(_request(), None, None, tool_aliases=ALIASES)
    assert _calls(response) == [("fs_read", {"path": "x"})]
    assert response.stop_reason is StopReason.TOOL_CALLS
    # The next request replays it as a structured call, not as the markup.
    replay = response.continuation["message"]
    assert "tool_call" not in (replay["content"] or "")
    assert json.loads(replay["tool_calls"][0]["function"]["arguments"]) == {"path": "x"}
