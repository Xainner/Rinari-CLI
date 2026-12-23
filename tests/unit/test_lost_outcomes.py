"""What left this machine and never said how it ended keeps that word: in the
result the model reads, in the history it is told of later, and after a Stop."""

from __future__ import annotations

import itertools
import json
import re
import threading
import time
from types import SimpleNamespace

import pytest

from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.cli import agent_runtime
from rinari.context.settle import settle_old_observations
from rinari.engine_protocol import direct_use
from rinari.engine_protocol import turns as turns_module
from rinari.engine_protocol.channels import ChannelBroker
from rinari.engine_protocol.server import EngineServer
from rinari.models.types import (
    ChatMessage,
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    StopReason,
    ToolCall,
)
from rinari.runtime.agent import tool_message
from rinari.runtime.cancellation import CancellationToken
from rinari.tools.definition import ToolErrorCode, ToolErrorInfo, ToolResult, TurnState
from rinari.tools.outcome import MAY_HAVE_HAPPENED, uncertain_data


class FakeModel:
    model_id = "fake-one"

    def __init__(self, *scripted: ModelResponse) -> None:
        self.scripted = list(scripted)
        self.requests: list[ModelRequest] = []

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(streaming=False, tool_calls=True, max_context_tokens=64_000)

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return self.scripted.pop(0) if self.scripted else ModelResponse(content="Un título")


def _calls(name: str, arguments: dict) -> ModelResponse:
    call = ToolCall(id=f"call_{name}", name=name, arguments=arguments)
    return ModelResponse(content="", tool_calls=(call,), stop_reason=StopReason.TOOL_CALLS)


@pytest.fixture
def services(app_ctx, tmp_path):
    user_home = tmp_path / "home"
    user_home.mkdir()
    container = build_services(app_ctx, user_home=user_home)
    container.providers.add(
        AddProviderInput(
            alias="fake",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    container.models.add("fake", "fake-model-1", "fake-one")
    container.providers.use("fake")
    return container


@pytest.fixture
def server(services, tmp_path):
    engine = EngineServer(services, user_home=tmp_path / "home")
    yield engine
    engine.close()


_ids = itertools.count()


def _ok(server, method, params=None):
    line = {"id": f"r-{next(_ids)}", "method": method, "params": params or {}}
    response = server.handle_line(json.dumps(line))
    assert response is not None and response["ok"] is True, response
    return response["result"]


def _chat(server, tmp_path) -> str:
    return _ok(server, "session.create", {"cwd": str(tmp_path), "chat": True})["session"]["id"]


def _until(found, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = found()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("timed out")


# -- a channel call -----------------------------------------------------------------------


def _bound() -> SimpleNamespace:
    return SimpleNamespace(
        channel={"binding_id": "chat-1", "capabilities": ["channel.reply", "channel.info"]},
        operation_id="op-1",
        turn_id="turn-1",
        session_id="ses-1",
        cancel_requested=threading.Event(),
        done=threading.Event(),
    )


@pytest.mark.parametrize("tool", ["channel.reply", "channel.info"])
def test_a_send_cut_by_the_token_answers_instead_of_leaving_nothing(tool) -> None:
    """The turn's own token used to raise: the call was left with «Tool execution
    cancelled», and nobody was told the message may be out."""
    token = CancellationToken()
    ctx = SimpleNamespace(tool_call_id="c1", deadline_at=None, cancellation=token)
    seen: list[str] = []

    def emit(name, _payload):
        seen.append(name)
        if name == "channel.requested":
            token.cancel()

    result = ChannelBroker().call(_bound(), emit, tool, {"text": "hola"}, ctx)

    assert result.error.code is ToolErrorCode.CANCELLED
    assert seen == ["channel.requested", "channel.cancelled"]
    if tool == "channel.info":
        assert result.data is None and MAY_HAVE_HAPPENED not in result.error.message
    else:
        assert result.data["outcome"] == "unknown"
        assert MAY_HAVE_HAPPENED in result.error.message


@pytest.mark.parametrize("tool", ["channel.reply", "channel.info"])
def test_a_host_that_never_answers_leaves_a_send_unknown_and_a_read_repeatable(tool) -> None:
    ctx = SimpleNamespace(tool_call_id="c1", deadline_at=time.time() + 0.1, cancellation=None)
    result = ChannelBroker().call(_bound(), lambda *_: None, tool, {"text": "hola"}, ctx)

    assert result.error.code is ToolErrorCode.TIMEOUT
    if tool == "channel.info":
        assert result.error.retryable is True and result.data is None
    else:
        assert result.error.retryable is False
        assert result.data["outcome"] == "unknown"
        assert result.data["state"] == "uncertain" and result.data["delivery_id"]


def test_after_a_stop_the_next_turn_reads_that_the_message_may_be_out(
    server, services, tmp_path, monkeypatch
) -> None:
    sid = _chat(server, tmp_path)
    fake = FakeModel(
        _calls("capability.search", {"query": "channel reply"}),
        _calls("channel.reply", {"text": "Voy para allá"}),
        ModelResponse(content="Claro.", stop_reason=StopReason.END_TURN),
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    _ok(
        server,
        "operation.start",
        {
            "operation_id": "op-send",
            "session_id": sid,
            "message": "Contéstale que voy",
            "channel": {"binding_id": "chat-1", "capabilities": ["channel.reply"]},
        },
    )
    _until(lambda: _ok(server, "channel.pending")["requests"])
    _ok(server, "session.turn.cancel", {"session_id": sid})
    ended = _until(
        lambda: [
            e["event"]
            for e in server.drain_events()
            if e["event"] in {"turn.completed", "turn.cancelled", "turn.failed"}
        ]
    )
    assert ended == ["turn.cancelled"]
    _until(lambda: not server.has_active_turns())

    _ok(server, "session.turn.start", {"session_id": sid, "message": "¿Le llegó?"})
    # The turn's own request: the chat keeps its first title through the Stop,
    # and a better one is asked for again.
    asked = _until(lambda: [r for r in fake.requests[2:] if r.tools])
    told = [m.content for m in asked[0].messages if m.role == "tool"]
    assert any('"outcome": "unknown"' in text and MAY_HAVE_HAPPENED in text for text in told), told


# -- another computer ----------------------------------------------------------------------

PC = {"id": "env_pc", "name": "PC de casa", "online": True, "direct": True}


def _live_turn(server, sid):
    turn = turns_module._ActiveTurn(
        turn_id=f"turn_{time.monotonic_ns()}", session_id=sid, session=None, done=threading.Event()
    )
    with server.turns._lock:
        server.turns._turns[turn.turn_id] = turn
    return turn


def _environment_ctx(sid, tmp_path, deadline=None):
    return SimpleNamespace(
        tool_call_id="call_1",
        deadline_at=deadline,
        cancellation=None,
        session_id=sid,
        turn_state=TurnState(),
        artifact_store=None,
        artifact_root=tmp_path / "artifacts",
    )


def test_a_tool_run_there_without_an_answer_carries_the_same_word(
    server, services, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(direct_use, "WAIT_S", 0.2)
    _ok(server, "host.declare", {"kind": "gateway", "channels": [], "environments": [PC]})
    sid = _chat(server, tmp_path)
    services.ctx.session_repo.set_lineage(sid, None, "presence", {})
    result = server.turns.direct.request(
        _live_turn(server, sid),
        {"environment": "PC de casa", "tool": "shell.exec", "arguments": {"command": "dir"}},
        _environment_ctx(sid, tmp_path),
    )
    assert result.error.code is ToolErrorCode.TIMEOUT
    assert result.data == {
        "environment": "PC de casa",
        "tool": "shell.exec",
        "outcome": "unknown",
    }


def test_an_errand_the_host_never_confirmed_carries_the_same_word(server, tmp_path) -> None:
    _ok(server, "host.declare", {"kind": "gateway", "channels": [], "environments": [PC]})
    sid = _chat(server, tmp_path)
    result = server.turns.errands.request(
        _live_turn(server, sid),
        {"environment": "PC de casa", "instruction": "Abre el informe"},
        _environment_ctx(sid, tmp_path, deadline=time.time() + 0.2),
    )
    assert result.error.code is ToolErrorCode.TIMEOUT
    assert result.data["state"] == "uncertain" and result.data["outcome"] == "unknown"


# -- the note that takes the place of an old result ------------------------------------------


def _settled(result: ToolResult) -> str:
    call = ToolCall(id="c1", name="orders.create", arguments={})
    history = [
        ChatMessage.assistant("", tool_calls=(call,)),
        tool_message(call, call.name, result),
    ]
    return settle_old_observations(history, boundary=len(history))[1].content


def test_an_old_result_is_read_again_never_done_again() -> None:
    note = _settled(ToolResult(ok=True, data={"order": "o-1", "detail": "x" * 2000}))
    assert note.startswith("[Earlier result of orders.create")
    assert "Run the tool again" not in note
    assert "never repeat an action to see its result" in note
    assert "never said whether" not in note


def test_an_old_result_that_never_said_how_it_ended_still_says_so() -> None:
    lost = ToolResult(
        ok=False,
        data=uncertain_data({"sent": "x" * 2000}),
        error=ToolErrorInfo(ToolErrorCode.TIMEOUT, "No answer"),
    )
    assert "check that before repeating it" in _settled(lost)


@pytest.mark.parametrize(
    ("tool", "granted", "look"),
    [
        ("channel.reply", [], "Look at the chat"),
        ("channel.reply", ["channel.delivery_get"], "channel.delivery_get"),
        ("owner.deliver", ["channel.delivery_get"], "Look at the chat"),
    ],
)
def test_an_unconfirmed_delivery_says_what_to_look_at(tool, granted, look) -> None:
    bound = _bound()
    bound.channel["capabilities"] += ["owner.deliver", *granted]
    ctx = SimpleNamespace(tool_call_id="c1", deadline_at=time.time() + 0.1, cancellation=None)
    result = ChannelBroker().call(bound, lambda *_: None, tool, {"text": "hola"}, ctx)

    assert "it may have arrived" in result.error.message and look in result.error.message


@pytest.mark.parametrize(
    "granted",
    [
        ("channel.reply",),
        ("channel.send_attachment",),
        ("channel.poll", "channel.react"),
        ("channel.reply", "channel.send_attachment", "channel.delivery_get"),
    ],
)
def test_the_prompt_names_only_the_chat_tools_that_can_be_used(granted) -> None:
    said = agent_runtime._channel_policy(SimpleNamespace(capabilities=granted))
    assert set(re.findall(r"channel\.\w+", said)) - {"channel.info"} == set(granted)
    assert "before" in agent_runtime._unconfirmed_delivery_line(None)
