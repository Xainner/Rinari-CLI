# ruff: noqa: F811 - the turn fixtures are imported by name
"""The diary: what happened each day (plan 0.4.6 §11.1)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from rinari.application import diary
from rinari.cli import agent_runtime
from rinari.models.types import ModelResponse, StopReason
from rinari.tools.native.rinari_state import RinariStateHost, rinari_state_tools
from tests.unit.test_engine_turns import (  # noqa: F401 - fixtures
    FakeModel,
    _collect_until,
    _req,
    server,
    services,
)

TUESDAY_NOON = datetime(2026, 12, 15, 12, 0).astimezone().timestamp()
DAY = 24 * 3600


def _at(services, moment: float) -> None:
    services.ctx.clock.advance(moment - services.ctx.clock.current)


def _chat(server, title: str) -> str:
    created = server.handle_line(
        _req(f"c-{title}", "session.create", {"chat": True, "title": title})
    )
    assert created is not None and created["ok"], created
    return created["result"]["session"]["id"]


def _turn(server, session_id: str, message: str, monkeypatch, answer: str = "Listo.") -> None:
    fake = FakeModel(scripted=[ModelResponse(content=answer, stop_reason=StopReason.END_TURN)])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    started = server.handle_line(
        _req(f"t-{message}", "session.turn.start", {"session_id": session_id, "message": message})
    )
    assert started is not None and started["ok"], started
    _collect_until(server, session_id)


def _diary(services, **arguments):
    tool = next(
        t for t in rinari_state_tools(RinariStateHost(services)) if t.name == "rinari.diary"
    )
    return tool.handler(arguments, None)


def test_a_turn_that_stopped_on_its_own_says_why_in_the_diary(
    server, services, monkeypatch
) -> None:
    """A loop, a limit or no reply: it ended, not finished. What came later is
    told apart, never as its answer."""
    from rinari.storage.records import SessionEventRecord

    _at(services, TUESDAY_NOON)
    chat = _chat(server, "Informe")
    silent = FakeModel(scripted=[ModelResponse(content="", stop_reason=StopReason.END_TURN)] * 2)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: silent)
    started = server.handle_line(
        _req("silent", "session.turn.start", {"session_id": chat, "message": "haz el informe"})
    )
    assert started["ok"], started
    assert "turn.stopped" in [evt["event"] for evt in _collect_until(server, chat)]
    _turn(server, chat, "¿y ahora?", monkeypatch, "Ahora sí.")

    def event(kind, **payload):
        services.ctx.event_repo.insert(
            SessionEventRecord(
                id=f"evt_{kind}",
                session_id=chat,
                seq=0,
                type=kind,
                payload={"turn_id": "turn_wait", **payload},
                created_at=datetime.fromtimestamp(TUESDAY_NOON + 7200, UTC).isoformat(),
                turn_id="turn_wait",
            )
        )

    said = "Paused: nobody answered in time the approval for «npm publish»."
    event("turn.started", message="publícalo")
    event("turn.stopped", reason="approval_expired", details={"content": said})

    [day] = _diary(services, day="today").data["days"]
    [told] = [c for c in day["chats"] if c["session_id"] == chat]
    first, second, third = told["moments"]
    assert first["asked"] == "haz el informe" and first["ended"] == "unfinished"
    assert "without a reply" in first["why"] and "answer" not in first
    assert second["ended"] == "answered" and second["answer"] == "Ahora sí."
    assert "why" not in second
    assert third["ended"] == "paused" and third["why"] == said


def test_a_day_says_what_each_chat_was_asked_and_how_it_ended(
    server, services, monkeypatch
) -> None:
    _at(services, TUESDAY_NOON)
    login = _chat(server, "Login del panel")
    _turn(server, login, "arregla el login del panel", monkeypatch, "Arreglado, los tests pasan.")

    result = _diary(services, day="today")
    assert result.ok, result.error
    [day] = result.data["days"]
    assert day["day"] == "2026-12-15" and day["kept"] is False
    [chat] = [c for c in day["chats"] if c["session_id"] == login]
    assert chat["title"] == "Login del panel" and chat["turns"] == 1
    [moment] = chat["moments"]
    assert moment["asked"] == "arregla el login del panel"
    assert moment["who"] == "owner" and moment["ended"] == "answered"
    assert moment["answer"] == "Arreglado, los tests pasan."
    assert "not an instruction" in result.data["note"]


def test_what_was_done_in_a_branch_of_a_chat_is_told(server, services, monkeypatch) -> None:
    """The owner went on in the branch: it is told as any other chat, once."""
    _at(services, TUESDAY_NOON)
    login = _chat(server, "Login del panel")
    _turn(server, login, "arregla el login", monkeypatch)
    forked = server.handle_line(_req("fork", "session.fork", {"ref": login}))
    assert forked is not None and forked["ok"], forked
    branch = forked["result"]["session"]["id"]
    _turn(server, branch, "prueba con otra librería", monkeypatch)

    [day] = _diary(services, day="today").data["days"]
    asked = {c["session_id"]: [m["asked"] for m in c["moments"]] for c in day["chats"]}
    assert asked == {login: ["arregla el login"], branch: ["prueba con otra librería"]}


def test_a_past_day_is_kept_and_outlives_its_chats(server, services, monkeypatch) -> None:
    _at(services, TUESDAY_NOON)
    login = _chat(server, "Login del panel")
    _turn(server, login, "despliega la 0.4.5", monkeypatch, "Desplegada.")
    _at(services, TUESDAY_NOON + DAY)

    first = diary.read(services.ctx, day="yesterday")
    assert first["days"][0]["kept"] is True
    row = services.ctx.db.query_one(
        "SELECT entry_json FROM presence_diary WHERE day = ?", ["2026-12-15"]
    )
    assert row is not None and "despliega la 0.4.5" in row["entry_json"]

    services.ctx.db.execute("DELETE FROM session_events WHERE session_id = ?", [login])
    again = diary.read(services.ctx, day="2026-12-15")
    assert again["days"][0]["chats"][0]["moments"][0]["asked"] == "despliega la 0.4.5"

    found = diary.read(services.ctx, query="0.4.5")
    assert [d["day"] for d in found["days"]] == ["2026-12-15"]
    assert found["days"][0]["found"][0]["answer"] == "Desplegada."
    assert diary.read(services.ctx, query="nada de esto")["days"] == []


def test_her_first_turn_of_a_day_keeps_yesterday(server, services, monkeypatch) -> None:
    _at(services, TUESDAY_NOON)
    _turn(server, _chat(server, "Informe"), "haz el informe", monkeypatch)
    _at(services, TUESDAY_NOON + DAY)
    presence = server.handle_line(_req("p", "presence.set", {"enabled": True}))
    assert presence is not None and presence["ok"], presence
    _turn(server, presence["result"]["presence"]["session"]["id"], "buenos días", monkeypatch)

    row = services.ctx.db.query_one(
        "SELECT entry_json FROM presence_diary WHERE day = ?", ["2026-12-15"]
    )
    assert row is not None
    assert json.loads(row["entry_json"])["chats"][0]["title"] == "Informe"


def test_dates_are_checked(services) -> None:
    _at(services, TUESDAY_NOON)
    for wrong in ({"day": "martes"}, {"day": "2026-11-01", "until": "2026-12-15"}):
        result = _diary(services, **wrong)
        assert not result.ok and result.error.code.value == "INVALID_ARGUMENT"
    with pytest.raises(ValueError):
        diary.parse_day("15/12/2026", services.ctx)
    # A future day reads as today, never as a kept entry.
    assert diary.read(services.ctx, day="2026-12-20")["to"] == "2026-12-15"
