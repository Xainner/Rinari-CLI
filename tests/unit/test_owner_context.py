"""What the owner has in front of them reaches the turn (plan 0.4.6 §11.1).

A chat's side panel and `@Rinari` send `context: {session_id}` with the chat
that is open; Presencia's turns also say which window the owner used last
when they let her use this PC. Both go in the model's copy of the message,
never in what the chat shows.
"""

from __future__ import annotations

import itertools
import json
import os

import pytest

from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.desktop.backend import WindowInfo
from rinari.engine_protocol.errors import EngineProtocolError
from rinari.engine_protocol.owner_context import context_note, parse_context
from rinari.engine_protocol.server import EngineServer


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


_ids = itertools.count(1)


def _call(server, method, params=None):
    line = {"id": f"c{next(_ids)}", "method": method, "params": params or {}}
    response = server.handle_line(json.dumps(line))
    assert response is not None
    return response


def _ok(response):
    assert response["ok"], response
    return response["result"]


def _chat(server, title: str) -> str:
    return _ok(_call(server, "session.create", {"chat": True, "title": title}))["session"]["id"]


def _presence(server) -> str:
    return _ok(_call(server, "presence.set", {"enabled": True}))["presence"]["session"]["id"]


def _record_starts(server):
    started: list[dict] = []

    def start_turn(session_id, message, *args, **kwargs):
        started.append({"session_id": session_id, "message": message, **kwargs})
        return {"status": "started", "turn_id": f"turn-{len(started)}", "session_id": session_id}

    server._turns.start_turn = start_turn
    return started


class _Desktop:
    platform = "windows"

    def __init__(self, rows):
        self.rows = rows

    def windows(self):
        return list(self.rows)


def test_the_context_is_checked() -> None:
    assert parse_context(None) is None
    assert parse_context({}) == {}
    assert parse_context({"session_id": "ses_1"}) == {"session_id": "ses_1"}
    for wrong in ("ses_1", {"session_id": ""}, {"session_id": 3}, {"chat": "ses_1"}):
        with pytest.raises(EngineProtocolError):
            parse_context(wrong)


def test_the_open_chat_goes_to_the_model_not_to_the_chat(server) -> None:
    presence_id = _presence(server)
    chat = _chat(server, "Login del panel")
    started = _record_starts(server)
    _ok(
        _call(
            server,
            "session.turn.start",
            {"session_id": presence_id, "message": "resume esto", "context": {"session_id": chat}},
        )
    )
    turn = started[0]
    assert turn["display_message"] == "resume esto"
    assert "«Login del panel»" in turn["message"]
    assert f"session {chat}" in turn["message"]
    assert turn["message"].endswith("resume esto")

    # Writing in the chat itself adds nothing; a chat that is gone neither.
    _ok(
        _call(
            server,
            "session.turn.start",
            {"session_id": chat, "message": "sigue", "context": {"session_id": chat}},
        )
    )
    assert started[1]["message"] == "sigue"
    assert context_note(server._services, server._turns, chat, {"session_id": "ses_gone"}) is None

    refused = _call(
        server,
        "session.turn.start",
        {"session_id": presence_id, "message": "x", "context": "ses_1"},
    )
    assert not refused["ok"]
    assert len(started) == 2


def test_her_turns_say_the_window_in_front_of_the_owner(server) -> None:
    presence_id = _presence(server)
    chat = _chat(server, "Otro")
    own = os.getpid()
    server._turns.desktop_backend = _Desktop(
        [
            WindowInfo(id=1, title="Rinari", app="Rinari", focused=True, extra={"pid": own}),
            WindowInfo(id=2, title="Factura.pdf", app="Edge", minimized=True, extra={"pid": 9}),
            WindowInfo(id=3, title="main.py - VS Code", app="Code", extra={"pid": 10}),
        ]
    )
    _ok(_call(server, "desktop.set", {"allowed": True}))
    note = context_note(server._services, server._turns, presence_id, None)
    assert note is not None
    assert "«main.py - VS Code» (Code)" in note
    assert "behind Rinari" in note
    assert "Factura" not in note

    # Only in her conversation, and only with the PC switch on.
    assert context_note(server._services, server._turns, chat, None) is None
    _ok(_call(server, "desktop.set", {"allowed": False}))
    assert context_note(server._services, server._turns, presence_id, None) is None


def test_a_message_while_she_works_carries_the_open_chat(server, monkeypatch) -> None:
    """@Rinari while her turn runs: steered, or queued if it just ended."""
    presence_id = _presence(server)
    chat = _chat(server, "Despliegue")
    queued: list[dict] = []

    def queue_add(session_id, message, **kwargs):
        queued.append({"session_id": session_id, "message": message, **kwargs})
        return {"position": 1}

    monkeypatch.setattr(server._turns, "queue_add", queue_add)
    monkeypatch.setattr(server._turns, "_start_next_queued", lambda _session_id: None)
    result = _ok(
        _call(
            server,
            "session.turn.steer",
            {"session_id": presence_id, "message": "¿cómo va?", "context": {"session_id": chat}},
        )
    )
    assert result["delivery"] == "queued"
    assert "«Despliegue»" in queued[0]["message"]
    assert queued[0]["message"].endswith("User request:\n¿cómo va?")
    assert queued[0]["display_message"] == "¿cómo va?"
