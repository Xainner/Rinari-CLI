"""Presencia turned off is off (owner, 0.4.6).

Nothing but the owner's own typing starts a turn in her conversation while she
is off: no watched chat's report, environment errand's report, child's report,
ended process, connector job, scheduled run, channel message or autonomy wake.
What came for her meanwhile is kept and reaches her once she is on again. Her
automation turn in flight stops when she is turned off; the owner's own turn
finishes.
"""

from __future__ import annotations

import itertools
import json
import threading
import time
from types import SimpleNamespace

import pytest

from rinari import presence
from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.children.store import ChildRecord
from rinari.cli import agent_runtime
from rinari.engine_protocol.protocol import CAPABILITIES
from rinari.engine_protocol.server import EngineServer
from rinari.models.types import ModelRequest, ModelResponse, ProviderCapabilities, StopReason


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
    line = {"id": f"off{next(_ids)}", "method": method, "params": params or {}}
    response = server.handle_line(json.dumps(line))
    assert response is not None
    return response


def _ok(response):
    assert response["ok"], response
    return response["result"]


class _Model:
    """Scripted answers; held while `hold` is clear. `on_answer` runs right before
    an answer is handed back (a cut that lands with the answer)."""

    def __init__(self, *answers: str, hold: threading.Event | None = None) -> None:
        self.answers = list(answers)
        self.requests: list[ModelRequest] = []
        self.hold = hold
        self.on_answer = None

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if self.hold is not None:
            self.hold.wait(10)
        if self.on_answer is not None:
            self.on_answer()
        return ModelResponse(content=self.answers.pop(0), stop_reason=StopReason.END_TURN)


@pytest.fixture
def model(monkeypatch):
    fake = _Model()
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, record: fake)
    return fake


@pytest.fixture
def frames(server):
    seen: list[dict] = []
    server._turns.add_observer(seen.append)
    return seen


def _said(model: _Model) -> str:
    return "\n".join(str(m.content or "") for request in model.requests for m in request.messages)


def _presence(server) -> str:
    return _ok(_call(server, "presence.set", {"enabled": True}))["presence"]["session"]["id"]


def _switch(server, on: bool) -> None:
    _ok(_call(server, "presence.set", {"enabled": on}))


def _wait(until, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if until():
            return
        time.sleep(0.02)
    raise AssertionError("timed out")


def _idle(server, session_id: str) -> None:
    _wait(lambda: not server._turns.has_active_turn(session_id))


def _nothing_started(server, model: _Model, session_id: str) -> None:
    time.sleep(0.2)  # a turn would have started by now, on its own thread
    assert model.requests == []
    assert not server._turns.has_active_turn(session_id)


def test_the_owner_still_talks_to_her_while_she_is_off(server, model) -> None:
    me = _presence(server)
    _switch(server, False)
    model.answers.append("Aquí estoy.")
    _ok(_call(server, "session.turn.start", {"session_id": me, "message": "hola"}))
    _idle(server, me)
    assert len(model.requests) == 1


def test_a_channel_message_for_her_is_refused_with_a_code(server, model) -> None:
    me = _presence(server)
    _switch(server, False)

    def start(operation_id: str, when_busy: str) -> dict:
        return _call(
            server,
            "operation.start",
            {
                "operation_id": operation_id,
                "session_id": me,
                "message": "¿qué hay hoy?",
                "memory_origin": "owner_channel",
                "channel": {"binding_id": "telegram:1", "capabilities": ["channel.reply"]},
                "when_busy": when_busy,
            },
        )

    for when_busy in ("refuse", "queue"):
        refused = start(f"gw-{when_busy}", when_busy)
        assert refused["ok"] is False
        assert refused["error"]["code"] == "PRESENCE_OFF"
        assert refused["error"]["details"] == {"session_id": me}
        # Nothing was kept of it: the same message can come again once she is on.
        assert server._turns.operations.get(f"gw-{when_busy}") is None
    _nothing_started(server, model, me)
    assert CAPABILITIES["presence_off_v1"] is True
    _switch(server, True)
    model.answers.append("Nada pendiente.")
    _ok(start("gw-refuse", "queue"))
    _idle(server, me)
    assert len(model.requests) == 1


def test_a_watched_chats_report_waits_for_her_and_reaches_her_once_on(
    server, services, model, tmp_path
) -> None:
    me = _presence(server)
    chat = services.sessions.new(tmp_path, forced_chat=True, title="Despliegue")
    services.ctx.db.execute(
        "INSERT INTO chat_watches (watcher_session_id, session_id, turn_id, state, created_at, "
        "updated_at) VALUES (?, ?, 'turn_gone', 'watching', 't0', 't0')",
        (me, chat.id),
    )
    _switch(server, False)
    server._turns.hands.recover()  # its turn ended: the report is ready
    _nothing_started(server, model, me)
    [row] = services.ctx.db.query("SELECT state FROM chat_watches", ())
    assert row["state"] == "reported"
    model.answers.append("El despliegue se cortó; lo miro.")
    _switch(server, True)
    _idle(server, me)
    assert len(model.requests) == 1
    assert "«Despliegue»" in _said(model)


def test_an_environment_errands_report_waits_for_her_and_reaches_her_once_on(server, model) -> None:
    me = _presence(server)
    server._turns.errands.store.out_insert(
        {
            "errand_id": "err_off",
            "session_id": me,
            "turn_id": "turn_x",
            "environment_id": "env_pc",
            "environment_name": "PC de casa",
            "instruction": "Busca el informe",
        }
    )
    _switch(server, False)
    reported = _call(
        server,
        "environment.errand.report",
        {"errand_id": "err_off", "state": "done", "report": {"text": "Found C:/Docs/a.pdf"}},
    )
    assert _ok(reported) == {"status": "recorded"}
    _nothing_started(server, model, me)
    model.answers.append("Tu informe está en la PC.")
    _switch(server, True)
    _idle(server, me)
    assert len(model.requests) == 1
    assert "Found C:/Docs/a.pdf" in _said(model)


def test_a_childs_report_waits_for_her_and_reaches_her_once_on(
    server, services, model, tmp_path
) -> None:
    me = _presence(server)
    child = services.sessions.new(tmp_path, forced_chat=True, title="Análisis")
    store = server._turns.children.store
    store.insert(ChildRecord(child_session_id=child.id, parent_session_id=me, origin="start"))
    _switch(server, False)
    store.set_state(child.id, "completed", {"text": "ANÁLISIS LISTO"})
    assert server._turns.children.wake(me) is None
    _nothing_started(server, model, me)
    model.answers.append("El análisis quedó.")
    _switch(server, True)
    _idle(server, me)
    assert len(model.requests) == 1
    assert "«Análisis»" in _said(model)


def test_a_childs_report_the_owner_wrote_reaches_her_once_on(
    server, services, model, tmp_path
) -> None:
    me = _presence(server)
    child = services.sessions.new(tmp_path, forced_chat=True, title="Análisis")
    store = server._turns.children.store
    store.insert(ChildRecord(child_session_id=child.id, parent_session_id=me, origin="start"))
    _switch(server, False)
    report = {"text": "LO HIZO EL DUEÑO", "by_owner": True, "turn_id": "t1"}
    store.set_state(child.id, "completed", report)
    # The child stayed quiet after the owner's turn there: that wake finds her off.
    assert server._turns.children.wake(me, include_owner=True) is None
    _nothing_started(server, model, me)
    model.answers.append("Vi el análisis.")
    _switch(server, True)
    _idle(server, me)
    assert len(model.requests) == 1
    assert "«Análisis»" in _said(model)
    # Once: a later wake finds it read.
    assert server._turns.children.wake(me, include_owner=True) is None
    time.sleep(0.2)
    assert len(model.requests) == 1


def test_on_again_each_thing_that_waited_wakes_her_as_when_she_is_on_once(
    server, services, model, tmp_path
) -> None:
    """A report starts a turn; an Agency delivery waits until she is free and
    starts its own, as it does while she is on. Nothing comes twice."""
    me = _presence(server)
    writer = _ok(_call(server, "agency.agent.create", {"agent": {"name": "Writer"}}))["agent"]
    team = _ok(
        _call(server, "agency.team.create", {"team": {"name": "Canal", "members": [writer["id"]]}})
    )["team"]
    errand = server._services.teams.create_errand(
        team["id"], {"title": "Un guion", "to_agent_id": writer["id"]}, requester_session_id=me
    )
    server._services.ctx.team_repo.save_errand(
        errand["id"], {**errand, "status": "delivered", "result": {"summary": "Guion listo"}}
    )
    _switch(server, False)
    server._teams._direct.setdefault(me, []).append(
        {"team_id": team["id"], "errand_id": errand["id"]}
    )
    chat = services.sessions.new(tmp_path, forced_chat=True, title="Despliegue")
    services.ctx.db.execute(
        "INSERT INTO chat_watches (watcher_session_id, session_id, turn_id, state, created_at, "
        "updated_at) VALUES (?, ?, 'turn_gone', 'watching', 't0', 't0')",
        (me, chat.id),
    )
    server._turns.hands.recover()
    server._teams.tick()
    _nothing_started(server, model, me)
    model.answers += ["Vi el despliegue.", "Reviso el guion."]
    _switch(server, True)
    _idle(server, me)
    assert len(model.requests) == 1
    assert "«Despliegue»" in _last_request(model)
    assert "[Errand delivered]" not in _last_request(model)
    # The board's own tick (every 3 s in a serving Engine), once she is free.
    server._teams.tick()
    _idle(server, me)
    assert len(model.requests) == 2 and "[Errand delivered]" in _last_request(model)
    server._teams.tick()
    server._turns.hands.wake(me)
    time.sleep(0.2)
    assert len(model.requests) == 2


def test_an_ended_process_or_a_job_does_not_wake_her_and_autonomy_cannot(server, model) -> None:
    me = _presence(server)
    _switch(server, False)
    ended = SimpleNamespace(name="build", id="proc_1", exit_code=0)
    server._turns._wake_after_exit(me, SimpleNamespace(pending_wakes=lambda: [ended]))
    # A connector job's watch tries again later, as with a busy turn.
    job = {"kind": "automation", "source": "job_done"}
    assert server._turns.wake(me, "The job is done.", job, "job") == "busy"
    # Even a path that forgot to look is refused where turns start.
    autonomy = server._turns.autonomy
    autonomy._presence_id = me
    started = autonomy._start_turn(
        trigger="order", order=None, reason="x", message="m", display="d", rows=[], now=1.0
    )
    assert started is False
    _nothing_started(server, model, me)
    # On again, the ended process wakes her once.
    model.answers.append("El build terminó bien.")
    _switch(server, True)
    _idle(server, me)
    assert len(model.requests) == 1
    assert "Background work you asked to be woken for ended: build" in _said(model)


def _here(server, session_id: str) -> dict:
    task = {
        "name": "Recordar la factura",
        "kind": "agent",
        "schedule": {"kind": "interval", "minutes": 30},
        "prompt": "Recuérdale al dueño pagar la factura.",
        "target": "this_conversation",
        "session_id": session_id,
    }
    return _ok(_call(server, "schedule.create", {"task": task}))["task"]


def _due(server, task: dict) -> float:
    return server._services.schedules.get(task["id"])["next_run_at"] + 1


def test_a_scheduled_run_in_her_conversation_is_blocked_while_she_is_off(
    server, model, frames
) -> None:
    me = _presence(server)
    task = _here(server, me)
    water = {
        "name": "Agua",
        "kind": "reminder",
        "schedule": {"kind": "interval", "minutes": 30},
        "prompt": "Toma agua.",
    }
    reminder = _ok(_call(server, "schedule.create", {"task": water}))["task"]
    _switch(server, False)
    runs = server._schedule.tick(max(_due(server, task), _due(server, reminder)))
    repo = server._services.ctx.schedule_repo
    by_task = {repo.run(run_id)["task_id"]: repo.run(run_id) for run_id in runs}
    blocked = by_task[task["id"]]
    assert (blocked["status"], blocked["reason"]) == ("blocked", "presence_off")
    # The desktop hears it as a problem, like any run that could not run.
    [told] = [
        f["payload"]
        for f in frames
        if f.get("event") == "schedule.run.completed" and f["payload"]["run_id"] == blocked["id"]
    ]
    assert told["status"] == "blocked" and told["reason"] == "presence_off"
    assert "quiet" not in told
    # A reminder only tells the owner: it still does.
    assert by_task[reminder["id"]]["status"] == "completed"
    _nothing_started(server, model, me)


def test_run_now_in_her_conversation_runs_while_she_is_off(server, model) -> None:
    """«Ejecutar ahora» is the owner's own action, like typing: it runs while she
    is off, and turning her off again while it works lets it finish."""
    me = _presence(server)
    task = _here(server, me)
    _switch(server, False)
    hold = threading.Event()
    model.hold = hold
    model.answers.append("Te recuerdo la factura.")
    run = _ok(_call(server, "schedule.run_now", {"task_id": task["id"]}))["run"]
    _wait(lambda: len(model.requests) == 1)
    _switch(server, False)
    hold.set()
    _idle(server, me)
    final = server._services.ctx.schedule_repo.run(run["id"])
    assert final["status"] == "completed", final
    assert task["prompt"] in _said(model)


def test_run_now_waits_behind_the_owner_and_runs_while_she_is_off(server, model) -> None:
    me = _presence(server)
    task = _here(server, me)
    _switch(server, False)
    hold = threading.Event()
    model.hold = hold
    model.answers += ["Hola.", "Te recuerdo la factura."]
    _ok(_call(server, "session.turn.start", {"session_id": me, "message": "hola"}))
    _wait(lambda: len(model.requests) == 1)
    run = _ok(_call(server, "schedule.run_now", {"task_id": task["id"]}))["run"]
    repo = server._services.ctx.schedule_repo
    assert repo.run(run["id"])["status"] == "queued"
    hold.set()
    _wait(lambda: repo.run(run["id"])["status"] not in ("queued", "running"))
    _idle(server, me)
    assert repo.run(run["id"])["status"] == "completed"
    assert len(model.requests) == 2 and task["prompt"] in _said(model)


def test_a_run_waiting_in_her_queue_does_not_start_once_she_is_off(server, model) -> None:
    hold = threading.Event()
    model.hold = hold
    model.answers.append("Hola.")
    me = _presence(server)
    _ok(_call(server, "session.turn.start", {"session_id": me, "message": "hola"}))
    _wait(lambda: len(model.requests) == 1)
    task = _here(server, me)
    [run_id] = server._schedule.tick(_due(server, task))
    repo = server._services.ctx.schedule_repo
    assert repo.run(run_id)["status"] == "queued"
    _switch(server, False)
    # The owner's own turn goes on.
    assert server._turns.has_active_turn(me)
    hold.set()
    _wait(lambda: repo.run(run_id)["status"] != "queued")
    _idle(server, me)
    run = repo.run(run_id)
    assert (run["status"], run["reason"]) == ("blocked", "presence_off")
    time.sleep(0.2)
    assert len(model.requests) == 1
    assert all(m.content != task["prompt"] for request in model.requests for m in request.messages)


def test_turned_off_between_its_admission_and_its_start_a_run_ends_blocked(server, model) -> None:
    hold = threading.Event()
    model.hold = hold
    model.answers.append("Hola.")
    me = _presence(server)
    _ok(_call(server, "session.turn.start", {"session_id": me, "message": "hola"}))
    _wait(lambda: len(model.requests) == 1)
    task = _here(server, me)
    [run_id] = server._schedule.tick(_due(server, task))
    repo = server._services.ctx.schedule_repo
    assert repo.run(run_id)["status"] == "queued"
    admit = server._turns.queue_admit

    def admitted_then_off(session_id, origin):
        allowed = admit(session_id, origin)
        if allowed and origin.get("kind") == "schedule":
            _switch(server, False)  # the owner turns her off at this very moment
        return allowed

    server._turns.queue_admit = admitted_then_off
    hold.set()
    _wait(lambda: repo.run(run_id)["status"] != "queued", timeout=5)
    _idle(server, me)
    run = repo.run(run_id)
    assert (run["status"], run["reason"]) == ("blocked", "presence_off")
    assert len(model.requests) == 1
    # The task goes on: its next run is not skipped as if this one still ran.
    server._turns.queue_admit = admit
    later = server._schedule.tick(_due(server, task))
    assert [(repo.run(r)["status"], repo.run(r)["reason"]) for r in later] == [
        ("blocked", "presence_off")
    ]


def _off_as_her_turn_starts(server, services, monkeypatch, me) -> None:
    """The owner turns her off once, right as a turn of hers is starting: after
    its first check, before it is registered."""
    touch = services.sessions.touch
    fired: list[bool] = []

    def touched(session_id):
        record = touch(session_id)
        if session_id == me and not fired:
            fired.append(True)
            _switch(server, False)
        return record

    monkeypatch.setattr(services.sessions, "touch", touched)


def test_turned_off_as_her_turn_starts_it_never_reaches_the_model(
    server, services, model, frames, monkeypatch
) -> None:
    me = _presence(server)
    _off_as_her_turn_starts(server, services, monkeypatch, me)
    ended = SimpleNamespace(name="build", id="proc_1", exit_code=0)
    server._turns._wake_after_exit(me, SimpleNamespace(pending_wakes=lambda: [ended]))
    _nothing_started(server, model, me)
    assert [f for f in frames if f.get("event") == "turn.started"] == []
    # The ended process waits for her, and reaches her once she is on again.
    model.answers.append("El build terminó bien.")
    _switch(server, True)
    _idle(server, me)
    assert len(model.requests) == 1
    assert "Background work you asked to be woken for ended: build" in _said(model)


def test_a_delivery_refused_as_she_is_turned_off_waits_for_her(
    server, services, model, frames, monkeypatch
) -> None:
    me = _presence(server)
    writer = _ok(_call(server, "agency.agent.create", {"agent": {"name": "Writer"}}))["agent"]
    team = _ok(
        _call(server, "agency.team.create", {"team": {"name": "Canal", "members": [writer["id"]]}})
    )["team"]
    errand = server._services.teams.create_errand(
        team["id"], {"title": "Un guion", "to_agent_id": writer["id"]}, requester_session_id=me
    )
    repo = server._services.ctx.team_repo
    repo.save_errand(
        errand["id"], {**errand, "status": "delivered", "result": {"summary": "Guion listo"}}
    )
    waiting = {"team_id": team["id"], "errand_id": errand["id"]}
    server._teams._direct.setdefault(me, []).append(waiting)
    _off_as_her_turn_starts(server, services, monkeypatch, me)
    server._teams.tick()
    _nothing_started(server, model, me)
    # Not a chain that could not start: the delivery waits for her.
    assert server._teams._direct.get(me) == [waiting]
    assert [f for f in frames if f.get("event") == "agency.chain.stopped"] == []
    model.answers.append("Reviso el guion.")
    _switch(server, True)
    _idle(server, me)
    assert len(model.requests) == 1
    assert "[Errand delivered]" in _said(model) and "Guion listo" in _said(model)


def test_a_run_refused_as_she_is_turned_off_ends_blocked(
    server, services, model, monkeypatch
) -> None:
    me = _presence(server)
    task = _here(server, me)
    _off_as_her_turn_starts(server, services, monkeypatch, me)
    [run_id] = server._schedule.tick(_due(server, task))
    _nothing_started(server, model, me)
    run = server._services.ctx.schedule_repo.run(run_id)
    assert (run["status"], run["reason"]) == ("blocked", "presence_off")


def test_turned_off_once_her_turn_is_registered_it_stops_before_the_model(
    server, model, frames, monkeypatch
) -> None:
    me = _presence(server)
    before_turn = server._turns.children.before_turn

    def off_now(turn):
        before_turn(turn)
        if turn.session_id == me:
            _switch(server, False)

    monkeypatch.setattr(server._turns.children, "before_turn", off_now)
    exited = {"kind": "automation", "source": "process_exit"}
    assert server._turns.wake(me, "[Rinari] The build ended.", exited, "build") == "started"
    _idle(server, me)
    assert model.requests == []
    ends = [
        f["event"]
        for f in frames
        if f.get("event") in ("turn.completed", "turn.failed", "turn.cancelled")
        and f["payload"].get("session_id") == me
    ]
    assert ends == ["turn.cancelled"]


def _steered_report_then_cut(server, services, model, tmp_path, cut) -> str:
    """A watched chat's report steered into her busy turn, then a cut that lands
    at the same instant as the model's answer."""
    hold = threading.Event()
    model.hold = hold
    model.answers += ["Sigo con el build.", "Vi el despliegue."]
    me = _presence(server)
    exited = {"kind": "automation", "source": "process_exit"}
    assert server._turns.wake(me, "[Rinari] The build ended.", exited, "build") == "started"
    _wait(lambda: len(model.requests) == 1)
    chat = services.sessions.new(tmp_path, forced_chat=True, title="Despliegue")
    services.ctx.db.execute(
        "INSERT INTO chat_watches (watcher_session_id, session_id, turn_id, state, created_at, "
        "updated_at) VALUES (?, ?, 'turn_gone', 'watching', 't0', 't0')",
        (me, chat.id),
    )
    server._turns.hands.recover()  # its turn ended: the report is steered into hers
    model.on_answer = lambda: cut(me)
    hold.set()
    _idle(server, me)
    model.on_answer = None
    return me


def _last_request(model: _Model) -> str:
    return "\n".join(str(m.content or "") for m in model.requests[-1].messages)


def test_a_report_steered_into_her_turn_stays_unread_when_she_is_turned_off_as_it_answers(
    server, services, model, frames, tmp_path
) -> None:
    def turned_off(me: str) -> None:
        presence.set_enabled(services.ctx, False)
        server._turns.presence_stopped(me)  # the cut, last: the answer lands with it

    me = _steered_report_then_cut(server, services, model, tmp_path, turned_off)
    time.sleep(0.2)
    # The model never read it: it is not marked read.
    [row] = services.ctx.db.query("SELECT state FROM chat_watches", ())
    assert row["state"] == "reported"
    assert [f for f in frames if f.get("event") == "steer.applied"] == []
    assert len(model.requests) == 1
    # On again, it reaches her once.
    _switch(server, True)
    _idle(server, me)
    assert len(model.requests) == 2 and "«Despliegue»" in _last_request(model)
    assert services.ctx.db.query("SELECT state FROM chat_watches", ()) == []


def test_a_report_steered_into_a_turn_the_owner_stops_as_it_answers_is_not_lost(
    server, services, model, frames, tmp_path
) -> None:
    me = _steered_report_then_cut(
        server, services, model, tmp_path, lambda me: server._turns.cancel_turn(me)
    )
    time.sleep(0.3)
    _idle(server, me)
    assert [f for f in frames if f.get("event") == "steer.applied"] == []
    # Read means seen: either it still waits, or a later model call carried it.
    rows = services.ctx.db.query("SELECT state FROM chat_watches", ())
    if rows:
        assert [r["state"] for r in rows] == ["reported"]
    else:
        assert len(model.requests) == 2 and "«Despliegue»" in _last_request(model)


def test_turning_her_off_stops_her_automation_turn_in_flight(server, model, frames) -> None:
    hold = threading.Event()
    model.hold = hold
    model.answers.append("Sigo con eso.")
    me = _presence(server)
    exited = {"kind": "automation", "source": "process_exit"}
    assert server._turns.wake(me, "[Rinari] The build ended.", exited, "build") == "started"
    _wait(lambda: len(model.requests) == 1)

    def ends() -> list[str]:
        return [
            f.get("event")
            for f in frames
            if f.get("event") in ("turn.completed", "turn.failed", "turn.cancelled")
            and (f.get("payload") or {}).get("session_id") == me
        ]

    _switch(server, False)
    # It ends while its model call is still out, as a stopped turn does.
    _wait(lambda: ends() != [], timeout=10)
    hold.set()
    _idle(server, me)
    assert ends() == ["turn.cancelled"]
