"""The small adapter fixes of the audit (2026-11, C5)."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest

from rinari.models.types import ChatMessage, ModelRequest, ToolCall
from rinari.providers.adapters import openai_compatible as oc
from rinari.providers.adapters.anthropic import _convert_to_anthropic


@pytest.fixture(autouse=True)
def _fresh_server_memory(monkeypatch):
    """What servers refused or are is remembered per process: not across tests."""
    monkeypatch.setattr(oc, "_REFUSED_FIELDS", {})
    monkeypatch.setattr(oc, "_LLAMA_CPP", set())


def _url() -> str:
    # Each test its own server: what a server refused is remembered per URL.
    return f"http://127.0.0.1:8080/{uuid.uuid4().hex[:6]}/v1"


def _adapter(handler, url):
    return oc.OpenAICompatibleAdapter(
        url, client=httpx.Client(transport=httpx.MockTransport(handler))
    )


def _request(**kwargs) -> ModelRequest:
    return ModelRequest(model="local", messages=(ChatMessage("user", "hi"),), **kwargs)


def _sse(*chunks: dict) -> bytes:
    lines = ["data: " + json.dumps(chunk) for chunk in chunks] + ["data: [DONE]"]
    return ("\n".join(lines) + "\n").encode()


def test_pieces_without_index_or_id_make_one_call_with_one_id() -> None:
    body = _sse(
        {
            "choices": [
                {"delta": {"tool_calls": [{"function": {"name": "fs_read", "arguments": '{"pa'}}]}}
            ]
        },
        {"choices": [{"delta": {"tool_calls": [{"function": {"arguments": 'th": "a"}'}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    )
    url = _url()
    response = _adapter(lambda r: httpx.Response(200, content=body), url).invoke_stream(
        _request(), None, None, lambda _d: None
    )
    assert [(c.name, c.arguments) for c in response.tool_calls] == [("fs_read", {"path": "a"})]
    call_id = response.tool_calls[0].id
    assert call_id.startswith("call_0_")
    replay = response.continuation["message"]["tool_calls"]
    assert [c["id"] for c in replay] == [call_id]
    assert replay[0]["function"]["arguments"] == '{"path": "a"}'


def test_a_new_id_without_index_starts_a_second_call() -> None:
    calls = oc._ToolCallAccumulator()
    pieces = [
        {"id": "a", "function": {"name": "fs_read", "arguments": "{}"}},
        {"id": "b", "function": {"name": "git_status", "arguments": "{"}},
        {"function": {"arguments": "}"}},
    ]
    for piece in pieces:
        calls.update(calls.with_indexes([piece]))
    assert [(c.id, c.name, c.arguments) for c in calls.finalize()] == [
        ("a", "fs_read", {}),
        ("b", "git_status", {}),
    ]


def test_a_whole_response_without_ids_gets_matching_ids() -> None:
    body = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"type": "function", "function": {"name": "fs_read", "arguments": "{}"}},
                        {"type": "function", "function": {"name": "fs_read", "arguments": "{}"}},
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    response = _adapter(lambda r: httpx.Response(200, json=body), _url()).invoke(
        _request(), None, None
    )
    ids = [c.id for c in response.tool_calls]
    assert len(set(ids)) == 2 and all(ids)
    assert [c["id"] for c in response.continuation["message"]["tool_calls"]] == ids


def test_malformed_arguments_are_replayed_as_an_empty_object() -> None:
    replay = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "1",
                "type": "function",
                "function": {"name": "fs_read", "arguments": '{"path": '},
            },
            {
                "id": "2",
                "type": "function",
                "function": {"name": "fs_read", "arguments": '{"path": "b"}'},
            },
        ],
    }
    message = ChatMessage.assistant("", continuation={"protocol": "chat", "message": replay})
    sent = oc._message_to_openai(message)
    assert [c["function"]["arguments"] for c in sent["tool_calls"]] == ["{}", '{"path": "b"}']
    assert (
        replay["tool_calls"][0]["function"]["arguments"] == '{"path": '
    )  # the record is untouched


def test_anthropic_never_gets_an_empty_answer_or_text_block() -> None:
    _, messages = _convert_to_anthropic(
        (
            ChatMessage("user", "first"),
            ChatMessage.assistant(""),
            ChatMessage("user", "second"),
            ChatMessage.assistant("  "),
        )
    )
    assert messages == [{"role": "user", "content": "first\nsecond"}]
    _, mixed = _convert_to_anthropic(
        (
            ChatMessage.assistant("", (ToolCall("t1", "fs.read", {}),)),
            ChatMessage("tool", "result", tool_call_id="t1"),
            ChatMessage.assistant(""),
            ChatMessage("user", ""),
        )
    )
    assert all(
        block.get("text", "x")
        for m in mixed
        for block in (m["content"] if isinstance(m["content"], list) else [])
    )


def test_a_refused_field_is_left_out_from_then_on() -> None:
    url = _url()
    sent: list[dict] = []
    ok = {
        "choices": [{"message": {"role": "assistant", "content": "fine"}, "finish_reason": "stop"}]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body)
        if "temperature" in body:
            return httpx.Response(
                400,
                json={"error": {"message": "Unrecognized request argument supplied: temperature"}},
            )
        return httpx.Response(200, json=ok)

    adapter = _adapter(handler, url)
    request = _request(temperature=0.2)
    assert adapter.invoke(request, None, None).content == "fine"
    assert ["temperature" in body for body in sent] == [True, False]
    assert adapter.invoke(request, None, None).content == "fine"
    assert len(sent) == 3 and "temperature" not in sent[-1]


def test_an_unrelated_400_is_not_retried() -> None:
    url = _url()
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(
            400, json={"error": {"message": "max_tokens is too large: this model allows 8192"}}
        )

    with pytest.raises(Exception, match="too large"):
        _adapter(handler, url).invoke(_request(max_tokens=99999), None, None)
    assert sent and all("max_tokens" in body for body in sent)


def test_llama_cpp_keeps_its_prompt_cache() -> None:
    url = _url()
    sent: list[dict] = []
    ok = {
        "choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
        "timings": {"cache_n": 0, "prompt_n": 10},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=ok)

    adapter = _adapter(handler, url)
    adapter.invoke(_request(), None, None)
    adapter.invoke(_request(), None, None)
    assert "cache_prompt" not in sent[0] and sent[1]["cache_prompt"] is True
    other = _adapter(
        lambda r: (
            sent.append(json.loads(r.content)),
            httpx.Response(200, json={**ok, "timings": None}),
        )[1],
        _url(),
    )
    other.invoke(_request(), None, None)
    assert "cache_prompt" not in sent[-1]
