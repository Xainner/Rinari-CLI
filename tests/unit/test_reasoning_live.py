"""A model thinking shows signs of life, and a local model's <think> stays out
of its answer (audit 2026-11, C4)."""

from __future__ import annotations

import json
import time
from dataclasses import replace

import httpx

from rinari.models.types import ChatMessage, ModelRequest
from rinari.providers.adapters.openai_compatible import OpenAICompatibleAdapter
from rinari.providers.adapters.think import ThinkSplitter, split_final
from rinari.runtime.agent import ReasoningProgress


def _sse(*deltas: dict, finish: str = "stop") -> bytes:
    lines = ["data: " + json.dumps({"choices": [{"delta": delta}]}) for delta in deltas]
    lines.append("data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": finish}]}))
    lines.append("data: [DONE]")
    return ("\n".join(lines) + "\n").encode()


def _stream(body: bytes, *, observer=None, chat=False):
    def handler(request: httpx.Request) -> httpx.Response:
        if chat:
            return httpx.Response(200, json=json.loads(body))
        return httpx.Response(200, content=body)

    adapter = OpenAICompatibleAdapter(
        "http://127.0.0.1:8080/v1", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    request = replace(
        ModelRequest(model="local", messages=(ChatMessage("user", "hi"),)),
        reasoning_observer=observer,
    )
    if chat:
        return adapter.invoke(request, None, None), []
    shown: list[str] = []
    return adapter.invoke_stream(request, None, None, shown.append), shown


def test_the_splitter_holds_a_tag_split_across_pieces() -> None:
    thought: list[str] = []
    splitter = ThinkSplitter(thought.append)
    pieces = ["  <thi", "nk>weigh", "ing it</th", "ink>\n\nThe ", "answer."]
    shown = "".join(splitter.feed(piece) for piece in pieces) + splitter.finish()
    assert shown == "The answer."
    assert "".join(thought) == "weighing it"
    plain = ThinkSplitter()
    assert plain.feed("No ") + plain.feed("<think> here") + plain.finish() == "No <think> here"
    cut = ThinkSplitter(thought.append)
    assert cut.feed("<think>still going") + cut.finish() == ""


def test_split_final_handles_a_block_opened_in_the_prompt() -> None:
    assert split_final("<think>a</think>\nAnswer") == ("Answer", True)
    assert split_final("reasoning the template opened\n</think>\n\nAnswer") == ("Answer", True)
    assert split_final("Close it with </think> like this.") == (
        "Close it with </think> like this.",
        False,
    )
    assert split_final("An answer that mentions </think> after <think>") == (
        "An answer that mentions </think> after <think>",
        False,
    )
    assert split_final("Plain") == ("Plain", False)


def test_a_streamed_think_block_is_reasoning_not_answer() -> None:
    thought: list[str] = []
    response, shown = _stream(
        _sse({"content": "<think>"}, {"content": "let me see"}, {"content": "</think>Hello!"}),
        observer=thought.append,
    )
    assert response.content == "Hello!"
    assert "".join(shown) == "Hello!"
    assert "".join(thought) == "let me see"
    assert response.continuation["message"]["content"] == "Hello!"


def test_an_answer_made_only_of_thinking_is_empty() -> None:
    response, shown = _stream(_sse({"content": "<think>just thoughts</think>"}))
    assert response.content == "" and shown == []


def test_reasoning_content_reaches_the_observer_and_not_the_answer() -> None:
    thought: list[str] = []
    response, shown = _stream(
        _sse({"reasoning_content": "first "}, {"reasoning_content": "second"}, {"content": "Done"}),
        observer=thought.append,
    )
    assert "".join(thought) == "first second"
    assert response.content == "Done" and shown == ["Done"]


def test_a_whole_response_drops_its_think_block_too() -> None:
    body = json.dumps(
        {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "<think>hmm</think>\nYes."},
                    "finish_reason": "stop",
                }
            ]
        }
    ).encode()
    response, _ = _stream(body, chat=True)
    assert response.content == "Yes."
    assert response.continuation["message"]["content"] == "Yes."


def test_progress_is_throttled_and_shows_the_last_line() -> None:
    events = []
    progress = ReasoningProgress(lambda event, payload: events.append((event, payload)), "model_2")
    progress("Looking at the files.\nThe parser fails on ")
    progress("empty input.")  # within the same second
    assert len(events) == 1
    event, payload = events[0]
    assert event == "model.reasoning"
    assert payload == {
        "model_call_id": "model_2",
        "chars": len("Looking at the files.\nThe parser fails on "),
        "tail": "The parser fails on",
    }
    progress._last = time.monotonic() - 2
    progress(" So I will")
    assert events[-1][1]["tail"] == "The parser fails on empty input. So I will"
    assert events[-1][1]["chars"] > payload["chars"]
