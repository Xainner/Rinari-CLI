"""A chat's message while another turn runs in a shared conversation (plan 0.4.6 §7):
`operation.start {when_busy: "queue"}` waits for that turn and keeps its own."""

from __future__ import annotations

import time

from rinari.cli import agent_runtime
from tests.unit import test_checklist as base
from tests.unit.test_checklist import _call, _done
from tests.unit.test_steer_edit import _Gated, _session

services = base.services
server = base.server

CHANNEL = {"binding_id": "telegram:1", "capabilities": ["channel.reply"]}


def _events(server, until, timeout: float = 30.0) -> list[dict]:
    seen: list[dict] = []
    deadline = time.time() + timeout
    while time.time() < deadline:
        seen.extend(server.drain_events())
        if any(until(evt) for evt in seen):
            return seen
        time.sleep(0.02)
    raise AssertionError("timed out")


def _ended(turn_id: str):
    return lambda e: (
        e.get("event") in {"turn.completed", "turn.failed", "turn.cancelled"}
        and e.get("payload", {}).get("turn_id") == turn_id
    )


def _start(server, session_id, operation_id="op-telegram", **extra) -> dict:
    return _call(
        server,
        "operation.start",
        {
            "operation_id": operation_id,
            "session_id": session_id,
            "message": "¿qué te había pedido?",
            "memory_origin": "owner_channel",
            "channel": CHANNEL,
            "via": {"window": "telegram", "label": "Telegram"},
            **extra,
        },
    )


def test_a_chat_message_waits_for_the_running_turn_and_keeps_its_own(server, tmp_path, monkeypatch):
    session_id = _session(server, tmp_path)
    model = _Gated([_done("Lo de la app."), _done("Revisar el deploy.")])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: model)
    first = _call(server, "session.turn.start", {"session_id": session_id, "message": "empieza"})
    assert first["ok"], first
    assert model.waiting.wait(20)

    queued = _start(server, session_id, when_busy="queue")
    assert queued["ok"], queued
    result = queued["result"]
    assert result["state"] == "queued" and result["position"] == 1
    assert server._turns.operations.get("op-telegram")["state"] == "queued"
    listed = _call(server, "session.queue.list", {"session_id": session_id})["result"]
    assert listed["queue"] == ["¿qué te había pedido?"]
    assert listed["entries"][0]["origin"]["via"]["label"] == "Telegram"
    # The same message again (a redelivered update) is the same operation.
    again = _start(server, session_id, when_busy="queue")["result"]
    assert again["turn_id"] == result["turn_id"]
    assert _call(server, "session.queue.list", {"session_id": session_id})["result"]["queue"] == [
        "¿qué te había pedido?"
    ]

    model.gate.set()
    seen = _events(server, _ended(result["turn_id"]))
    started = [
        e
        for e in seen
        if e.get("event") == "turn.started" and e["payload"].get("turn_id") == result["turn_id"]
    ]
    assert started, "the queued operation starts with the turn id it was given"
    done = next(e for e in seen if _ended(result["turn_id"])(e))
    assert done["event"] == "turn.completed"
    assert done["payload"]["content"] == "Revisar el deploy."
    assert server._turns.operations.get("op-telegram")["state"] == "completed"


def test_without_when_busy_a_busy_conversation_still_refuses(server, tmp_path, monkeypatch):
    session_id = _session(server, tmp_path)
    model = _Gated([_done("uno"), _done("dos")])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: model)
    assert _call(server, "session.turn.start", {"session_id": session_id, "message": "empieza"})[
        "ok"
    ]
    assert model.waiting.wait(20)
    refused = _start(server, session_id)
    assert not refused["ok"]
    assert refused["error"]["code"] == "TURN_RUNNING"
    bad = _start(server, session_id, operation_id="op-bad", when_busy="later")
    assert bad["error"]["code"] == "INVALID_PARAMS"
    model.gate.set()


def test_an_idle_conversation_starts_the_operation_at_once(server, tmp_path, monkeypatch):
    session_id = _session(server, tmp_path)
    model = _Gated([_done("hola")])
    model.gate.set()
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: model)
    started = _start(server, session_id, when_busy="queue")["result"]
    assert started["state"] == "running" and "position" not in started
    _events(server, _ended(started["turn_id"]))


def test_a_queued_operation_can_be_cancelled_or_cleared(server, tmp_path, monkeypatch):
    session_id = _session(server, tmp_path)
    model = _Gated([_done("Lo de la app."), _done("no debería correr")])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: model)
    assert _call(server, "session.turn.start", {"session_id": session_id, "message": "empieza"})[
        "ok"
    ]
    assert model.waiting.wait(20)

    cancelled = _start(server, session_id, operation_id="op-stop", when_busy="queue")["result"]
    stopped = _call(server, "operation.cancel", {"operation_id": "op-stop"})
    assert stopped["ok"], stopped
    assert stopped["result"]["state"] == "cancelled"
    seen = _events(server, _ended(cancelled["turn_id"]))
    end = next(e for e in seen if _ended(cancelled["turn_id"])(e))
    assert end["event"] == "turn.cancelled" and end["payload"]["queued"] is True
    assert end["payload"]["operation_id"] == "op-stop"

    cleared = _start(server, session_id, operation_id="op-clear", when_busy="queue")["result"]
    assert _call(server, "session.queue.clear", {"session_id": session_id})["ok"]
    _events(server, _ended(cleared["turn_id"]))
    assert server._turns.operations.get("op-clear")["state"] == "cancelled"

    model.gate.set()
    time.sleep(0.3)
    assert model.calls == 1, "nothing that was dropped ran"


def test_a_queued_operation_is_uncertain_for_an_engine_that_never_had_it(server, tmp_path):
    from rinari.engine_protocol.operations import OperationStore

    session_id = _session(server, tmp_path)
    store = OperationStore(server._services.ctx.layout.root)
    store.claim("op-lost", session_id, "hola", None, "turn-lost", state="queued")
    assert store.get("op-lost")["state"] == "queued"
    assert OperationStore(server._services.ctx.layout.root).get("op-lost")["state"] == "uncertain"
