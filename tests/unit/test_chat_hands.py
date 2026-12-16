"""Presencia's hands on the owner's chats (plan 0.4.6 §9.2).

She opens a normal chat in a project, writes to any chat, stops a running
turn and is woken here when a chat she watches ends, also across a restart.
What she writes is not the owner's word in that chat.
"""

from __future__ import annotations

import itertools
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.cli import agent_runtime
from rinari.engine_protocol.chat_hands import PREFIX
from rinari.engine_protocol.server import EngineServer
from rinari.engine_protocol.turns import _origin_kind
from rinari.models.types import (
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    StopReason,
    ToolCall,
)
from rinari.shared.errors import InvalidUsageError, NotFoundError
from rinari.tools.native.chat_hands import chat_hand_tools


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
    line = {"id": f"h{next(_ids)}", "method": method, "params": params or {}}
    response = server.handle_line(json.dumps(line))
    assert response is not None
    return response


def _ok(response):
    assert response["ok"], response
    return response["result"]


class _Script:
    """A model per conversation: Presencia's and the chats'."""

    def __init__(self, presence, chat, hold: threading.Event | None = None) -> None:
        self.lines = {"presence": list(presence), "chat": list(chat)}
        self.requests: dict[str, list[ModelRequest]] = {"presence": [], "chat": []}
        self.hold = hold

    def caller(self, _services, record):
        role = "presence" if record.lineage_kind == "presence" else "chat"
        script = self

        class _Caller:
            def capabilities(self) -> ProviderCapabilities:
                return ProviderCapabilities(
                    streaming=False, tool_calls=True, structured_output=True
                )

            def invoke(self, request: ModelRequest) -> ModelResponse:
                script.requests[role].append(request)
                if role == "chat" and script.hold is not None:
                    script.hold.wait(10)
                return script.lines[role].pop(0)

        return _Caller()


def _text(content: str) -> ModelResponse:
    return ModelResponse(content=content, stop_reason=StopReason.END_TURN)


def _tool(name: str, args: dict, call_id: str = "c1") -> ModelResponse:
    return ModelResponse(
        content="", tool_calls=(ToolCall(call_id, name, args),), stop_reason=StopReason.TOOL_CALLS
    )


def _presence(server) -> str:
    return _ok(_call(server, "presence.set", {"enabled": True}))["presence"]["session"]["id"]


def _repo(tmp_path: Path, name: str = "panel") -> Path:
    path = tmp_path / name
    (path / ".rinari").mkdir(parents=True)
    (path / ".rinari" / "project.toml").write_text("", encoding="utf-8")
    return path


def _until(server, predicate, timeout=30.0) -> list[dict]:
    seen: list[dict] = []
    deadline = time.time() + timeout
    while time.time() < deadline:
        seen.extend(server.drain_events())
        if predicate(seen):
            return seen
        time.sleep(0.02)
    raise AssertionError("never happened: " + json.dumps([e.get("event") for e in seen])[:2000])


def _ended(session_id: str, count: int = 1):
    def check(seen):
        return (
            sum(
                1
                for e in seen
                if e.get("event") in ("turn.completed", "turn.failed", "turn.cancelled")
                and e.get("payload", {}).get("session_id") == session_id
            )
            >= count
        )

    return check


def _messages(services, session_id: str) -> list[dict]:
    rows = services.ctx.db.query(
        "SELECT role, content, display_content, origin_json FROM session_messages "
        "WHERE session_id = ? ORDER BY seq",
        (session_id,),
    )
    return [{**dict(row), "origin": json.loads(row["origin_json"] or "null")} for row in rows]


def test_what_presencia_writes_is_not_the_owners_word():
    assert _origin_kind({"kind": "user", "source": "presence"}) == "child_brief"
    assert _origin_kind({"kind": "user"}) == "user"


def test_she_opens_a_chat_in_a_project_and_its_report_wakes_her(
    server, services, tmp_path, monkeypatch
):
    project = _ok(_call(server, "project.open", {"path": str(_repo(tmp_path))}))["project"]
    me = _presence(server)
    brief = "Arregla el login del panel y corre sus pruebas."
    script = _Script(
        presence=[
            _tool("chat.projects", {}),
            _tool("chat.open", {"title": "Login del panel", "message": brief, "project": "panel"}),
            _text("Lo abrí en panel; te aviso cuando acabe."),
            _text("Ya terminó: el login quedó arreglado y las pruebas pasan."),
        ],
        chat=[_text("LOGIN ARREGLADO: 12 pruebas en verde.")],
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", script.caller)
    _ok(_call(server, "session.turn.start", {"session_id": me, "message": "arregla el login"}))
    _until(server, _ended(me, 2), timeout=60)

    chats = [s for s in services.sessions.list() if s.id != me and s.title == "Login del panel"]
    assert len(chats) == 1
    chat = chats[0]
    # A normal chat in that project, with her full access (the owner's default).
    assert chat.kind == "PROJECT" and chat.project_id == project["id"]
    assert chat.lineage_kind in (None, "")
    assert chat.permission_profile == "full-access"
    # The chat read her message as hers, not the owner's.
    asked = script.requests["chat"][0].messages
    assert any(PREFIX.strip() in str(m.content) and brief in str(m.content) for m in asked)
    first = next(m for m in _messages(services, chat.id) if m["role"] == "user")
    assert first["display_content"] == brief
    assert first["origin"]["source"] == "presence"
    assert first["origin"]["presence_session_id"] == me
    # Her second turn is the chat's report.
    woke = [
        m for m in _messages(services, me) if (m["origin"] or {}).get("source") == "chat_report"
    ]
    assert len(woke) == 1
    assert "LOGIN ARREGLADO" in woke[0]["content"]
    assert woke[0]["origin"]["chats"] == [chat.id]
    assert services.ctx.db.query("SELECT * FROM chat_watches") == []


def test_with_the_project_setting_the_chat_gets_the_projects_permissions(
    server, services, tmp_path
):
    _ok(_call(server, "project.open", {"path": str(_repo(tmp_path))}))
    me = _presence(server)
    state = _ok(_call(server, "presence.set", {"chat_permissions": "project"}))["presence"]
    assert state["chat_permissions"] == "project" and state["enabled"] is True
    hands = server._turns.hands
    opened = hands.open(
        me,
        {
            "title": "Algo aparte",
            "message": "Revisa el README.",
            "project": "panel",
            "watch": False,
        },
    )
    assert opened["permission_profile"] == "workspace"
    assert opened["watching"] is False
    loose = hands.open(me, {"title": "Charla suelta", "message": "Hola, ¿qué tal?", "watch": False})
    assert services.sessions.show(loose["session_id"]).kind == "CHAT"
    assert _call(server, "presence.set", {"chat_permissions": "all"})["ok"] is False
    assert _call(server, "presence.set", {})["ok"] is False


def test_she_opens_a_chat_on_the_model_the_owner_names(server, services):
    """«Ábreme un chat con mi Qwen»: the chat runs on that model, and a wrong name
    says which ones exist and leaves no empty chat."""
    services.providers.add(
        AddProviderInput(
            alias="lan",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    qwen = services.models.add("lan", "qwen-uncensored", "qwen-uncensored")
    services.models.add("lan", "fake-model-1", "fake-one")  # the same alias on two providers
    me = _presence(server)
    hands = server._turns.hands
    server.drain_events()
    opened = hands.open(
        me,
        {
            "title": "Charla con Qwen",
            "message": "Hola.",
            "model": "qwen-uncensored",
            "watch": False,
        },
    )
    chat = services.sessions.show(opened["session_id"])
    assert (chat.model_id, chat.provider_id) == (qwen.id, qwen.provider_id)
    assert opened["model"] == "lan/qwen-uncensored"
    changed = [e for e in server.drain_events() if e.get("event") == "session.model.changed"]
    assert changed and changed[0]["payload"]["model_id"] == qwen.id

    # The alias on two providers needs the provider.
    with pytest.raises(InvalidUsageError):
        hands.open(me, {"title": "Ambiguo", "message": "Hola.", "model": "fake-one"})
    opened = hands.open(
        me,
        {"title": "Con proveedor", "message": "Hola.", "model": "fake-one", "provider": "lan"},
    )
    assert services.sessions.show(opened["session_id"]).provider_id == qwen.provider_id

    # A wrong name: the tool says which models the provider has, and no chat is left.
    before = len(services.sessions.list())
    result = chat_hand_tools(
        lambda tool, args, ctx: hands.call(SimpleNamespace(session_id=me), tool, args, ctx)
    )
    open_tool = next(tool for tool in result if tool.name == "chat.open")
    failed = open_tool.handler(
        {"title": "Nada", "message": "Hola.", "model": "no-such", "provider": "lan"}, None
    )
    assert failed.ok is False and "qwen-uncensored" in failed.error.message
    assert len(services.sessions.list()) == before


def test_she_writes_into_a_running_turn_stops_it_and_is_not_woken_by_it(
    server, services, tmp_path, monkeypatch
):
    me = _presence(server)
    chat = services.sessions.new(tmp_path, forced_chat=True, title="Pagos")
    hold = threading.Event()
    script = _Script(presence=[], chat=[_text("uno"), _text("dos")], hold=hold)
    monkeypatch.setattr(agent_runtime, "_caller_for", script.caller)
    hands = server._turns.hands
    with pytest.raises(InvalidUsageError):
        hands.watch(me, chat.id)  # nothing running: nothing to wait for
    started = hands.send(me, {"session_id": chat.id, "message": "Cobra la factura 12."})
    assert started["delivery"] == "turn" and started["watching"] is True
    _until(server, lambda seen: server._turns.has_active_turn(chat.id))
    joined = hands.send(me, {"session_id": chat.id, "message": "Y la 13 también."})
    assert joined["delivery"] == "steer" and joined["turn_id"] == started["turn_id"]
    watched = hands.watch(me, chat.id)
    assert watched["turn_id"] == started["turn_id"]
    assert hands.stop(me, chat.id)["status"] == "cancel_requested"
    hold.set()
    _until(server, _ended(chat.id))
    time.sleep(0.3)
    # She stopped it herself: no report wakes her, nothing waits for her.
    assert not [m for m in _messages(services, me) if m["role"] == "user"]
    assert services.ctx.db.query("SELECT * FROM chat_watches") == []
    assert hands.stop(me, chat.id)["status"] == "idle"
    for target in (me, "ses_nope"):
        with pytest.raises((InvalidUsageError, NotFoundError)):
            hands.send(me, {"session_id": target, "message": "hola"})


def test_an_agencys_chat_is_reached_through_an_errand(server, services, tmp_path):
    me = _presence(server)
    chat = services.sessions.new(tmp_path, forced_chat=True, title="Agente")
    services.ctx.db.execute("UPDATE sessions SET agent_id = 'agt_1' WHERE id = ?", (chat.id,))
    with pytest.raises(InvalidUsageError, match="errand"):
        server._turns.hands.send(me, {"session_id": chat.id, "message": "hola"})


def test_a_watched_turn_that_died_with_the_engine_is_reported_after_a_restart(
    server, services, tmp_path, monkeypatch
):
    me = _presence(server)
    chat = services.sessions.new(tmp_path, forced_chat=True, title="Despliegue")
    services.ctx.db.execute(
        "INSERT INTO chat_watches (watcher_session_id, session_id, turn_id, state, created_at, "
        "updated_at) VALUES (?, ?, 'turn_gone', 'watching', 't0', 't0')",
        (me, chat.id),
    )
    script = _Script(presence=[_text("El despliegue se cortó con el reinicio; lo miro.")], chat=[])
    monkeypatch.setattr(agent_runtime, "_caller_for", script.caller)
    server._turns.hands.recover()
    _until(server, _ended(me))
    woke = [
        m for m in _messages(services, me) if (m["origin"] or {}).get("source") == "chat_report"
    ]
    assert len(woke) == 1 and "restarted" in woke[0]["content"]
    assert "interrupted" in woke[0]["content"]


def test_only_presencia_has_the_hands(server, services, tmp_path, monkeypatch):
    chat = services.sessions.new(tmp_path, forced_chat=True, title="Normal")
    script = _Script(
        presence=[],
        chat=[_tool("chat.open", {"title": "Otro chat", "message": "Haz algo útil."}), _text("ok")],
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", script.caller)
    _ok(_call(server, "session.turn.start", {"session_id": chat.id, "message": "abre otro"}))
    _until(server, _ended(chat.id))
    assert [s.title for s in services.sessions.list() if s.title == "Otro chat"] == []


def test_a_message_that_waits_is_reported_when_its_own_turn_ends(
    server, services, tmp_path, monkeypatch
):
    me = _presence(server)
    chat = services.sessions.new(tmp_path, forced_chat=True, title="Facturas")
    hold = threading.Event()
    script = _Script(
        presence=[_text("La segunda ya quedó.")],
        chat=[_text("PRIMERA"), _text("LA DEL DUEÑO"), _text("SEGUNDA HECHA")],
        hold=hold,
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", script.caller)
    _ok(_call(server, "session.turn.start", {"session_id": chat.id, "message": "la primera"}))
    _until(server, lambda seen: server._turns.has_active_turn(chat.id))
    # The owner queued one first: hers is reported, not the turn before it.
    server._turns.queue_add(chat.id, "una mía antes")
    queued = server._turns.hands.send(
        me, {"session_id": chat.id, "message": "Luego haz la segunda.", "when": "after"}
    )
    assert queued["delivery"] == "queued" and queued["turn_id"] is None
    hold.set()
    _until(server, _ended(me), timeout=60)
    woke = [
        m for m in _messages(services, me) if (m["origin"] or {}).get("source") == "chat_report"
    ]
    assert len(woke) == 1
    assert "SEGUNDA HECHA" in woke[0]["content"]
    assert "PRIMERA" not in woke[0]["content"] and "LA DEL DUEÑO" not in woke[0]["content"]
    asked = [
        m
        for m in _messages(services, chat.id)
        if m["role"] == "user" and (m["origin"] or {}).get("source") == "presence"
    ]
    assert [m["display_content"] for m in asked] == ["Luego haz la segunda."]


def test_a_reminder_she_schedules_runs_in_her_conversation(server, services, monkeypatch):
    """«Recuérdame mañana»: a scheduled task in Presencia's conversation runs
    there, with her history and her permissions (plan 0.4.6 §9.2)."""
    from types import SimpleNamespace

    from rinari.schedule.tools import ScheduleToolHost, schedule_tools

    me = _presence(server)
    propose = next(
        t
        for t in schedule_tools(ScheduleToolHost(service=services.schedules))
        if t.name == "schedule.propose"
    )
    made = propose.handler(
        {
            "name": "Recordar la factura",
            "kind": "agent",
            "schedule": {"kind": "once", "after": {"minutes": 30}},
            "prompt": "Recuérdale al dueño pagar la factura del hosting.",
            "in_this_conversation": True,
        },
        SimpleNamespace(session_id=me, origin_kind="user"),
    )
    assert made.ok, made.error
    [task] = services.schedules.list()
    assert (task["target"], task["session_id"]) == ("this_conversation", me)
    script = _Script(presence=[_text("Te recuerdo: hoy vence la factura del hosting.")], chat=[])
    monkeypatch.setattr(agent_runtime, "_caller_for", script.caller)
    [run_id] = server._schedule.tick(services.schedules.get(task["id"])["next_run_at"] + 1)
    deadline = time.time() + 30
    while services.ctx.schedule_repo.run(run_id)["status"] not in ("completed", "failed"):
        assert time.time() < deadline, "the run never ended"
        time.sleep(0.02)
    run = services.ctx.schedule_repo.run(run_id)
    assert run["status"] == "completed" and run["session_id"] == me
    assert services.sessions.show(me).permission_profile == "full-access"
    asked = script.requests["presence"][0].messages
    assert any(task["prompt"] in str(m.content) for m in asked)


def test_a_mothers_message_mid_turn_stays_hers(server, services, tmp_path, monkeypatch):
    """Found with §9.2: a mother's steer into a busy child was stored with no
    author, and the child's chat showed it as the owner's."""
    mother = services.sessions.new(tmp_path, forced_chat=True, title="Madre").id
    hold = threading.Event()
    script = _Script(presence=[], chat=[_text("lista"), _text("ok"), _text("ok")], hold=hold)
    monkeypatch.setattr(agent_runtime, "_caller_for", script.caller)
    children = server._turns.children
    child = children.create(
        mother,
        title="Hija",
        prompt="Revisa docs/ y lista lo desactualizado. Hecho cuando haya una lista.",
        origin="start",
    )["child_session_id"]
    _until(server, lambda seen: server._turns.has_active_turn(child))
    sent = children.message(mother, child, "y revisa también los tests")
    assert sent["delivery"] == "steer"
    hold.set()
    seen = _until(server, _ended(child))
    applied = [e["payload"] for e in seen if e.get("event") == "steer.applied"]
    stored = [
        m for m in _messages(services, child) if (m["origin"] or {}).get("source") == "parent"
    ]
    assert len(stored) == 1 and stored[0]["origin"]["parent_session_id"] == mother
    # The chat learns it mid-turn too, with who wrote it.
    assert [(a["source"], a["parent_session_id"]) for a in applied] == [("parent", mother)]
