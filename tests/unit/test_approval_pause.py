"""An approval nobody answers pauses the turn the owner's conversation waits for.

Audit 2026-11 A7, decided by the owner: such a turn stops there and goes on when
they continue; a goal pauses; work nobody waits for (a scheduled run, a team, a
subagent) goes on without that step and says so.
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace

import pytest

from rinari.agents.orchestrator import AgentOrchestrator, Returned
from rinari.application.introspection import Introspection
from rinari.children import ChildStore
from rinari.cli import agent_runtime
from rinari.engine_protocol import turns as turns_module
from rinari.engine_protocol.turns import _attended
from rinari.goals.service import TurnOutcome
from rinari.models.types import (
    ChatMessage,
    ModelResponse,
    ProviderCapabilities,
    StopReason,
    ToolCall,
)
from rinari.policy.approvals import ApprovalEngine
from rinari.runtime.agent import AgentLoop
from rinari.shared.errors import NetworkError
from rinari.tools.definition import ToolErrorCode, TurnState

from . import test_agent_loop as loop_base
from . import test_engine_turns as base
from .test_child_sessions import Routed, _idle, _wait
from .test_engine_turns import FakeModel, _answer, _req, _tool_texts, _work_chat
from .test_scheduled_tasks import _task

services = base.services
server = base.server
env = loop_base.env

TERMINAL = {"turn.completed", "turn.failed", "turn.cancelled", "turn.stopped"}


@pytest.fixture(autouse=True)
def _short_hour(monkeypatch):
    monkeypatch.setattr(turns_module, "APPROVAL_TIMEOUT_S", 0.4)


def _outside(tmp_path, name="note.txt"):
    path = tmp_path / "elsewhere" / name
    path.parent.mkdir(exist_ok=True)
    return path


def _write(call_id, path, content="x"):
    return ToolCall(call_id, "fs.write", {"path": str(path), "content": content})


def _calls(*calls):
    return ModelResponse(content="", tool_calls=tuple(calls))


def _start(server, session_id, message, tag="t"):
    response = server.handle_line(
        _req(tag, "session.turn.start", {"session_id": session_id, "message": message})
    )
    assert response["ok"], response


def _until_end(server, session_id, on_event=None, timeout=20.0):
    seen: list[dict] = []
    deadline = time.time() + timeout
    while time.time() < deadline:
        for evt in server.drain_events():
            if evt.get("payload", {}).get("session_id") != session_id:
                continue
            seen.append(evt)
            if on_event is not None:
                on_event(evt)
            if evt["event"] in TERMINAL:
                return seen
        time.sleep(0.02)
    raise AssertionError(f"no end; saw {[evt['event'] for evt in seen]}")


def _payload(seen, name):
    return next(evt["payload"] for evt in seen if evt["event"] == name)


# -- the owner's conversation -------------------------------------------------------


def test_the_owners_turn_pauses_and_goes_on_when_they_continue(
    server, services, tmp_path, monkeypatch
) -> None:
    sid, work = _work_chat(server, tmp_path, "pause")
    services.sessions.set_permission(sid, "workspace")
    outside = _outside(tmp_path)
    fake = FakeModel(
        [
            _calls(_write("out1", outside), _write("in1", "inside.txt")),
            _calls(_write("out2", outside)),
            _answer(),
        ]
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    _start(server, sid, "anota fuera", "pause-1")
    seen = _until_end(server, sid)

    lapsed = _payload(seen, "approval.expired")
    assert lapsed["reason"] == "timeout" and lapsed["paused"] is True
    stopped = _payload(seen, "turn.stopped")
    assert stopped["reason"] == "approval_expired" and stopped["recoverable"] is True
    assert stopped["details"]["stop"]["approval"]["tool"] == "fs.write"
    assert stopped["unanswered"] == [f"fs.write: {outside.resolve()}"]
    # No more model calls, and the rest of that round waits too.
    assert len(fake.requests) == 1
    assert not outside.exists() and not (work / "inside.txt").exists()
    # The old card is closed: a late press is told so.
    late = server.handle_line(
        _req(
            "pause-late",
            "approval.resolve",
            {"approval_id": lapsed["approval_id"], "decision": "allow_once"},
        )
    )
    assert late["result"]["status"] == "expired" and late["result"]["decision"] == "deny"

    # The owner is back: the model reads what happened, asks again and does it.
    def approve(evt):
        if evt["event"] == "approval.requested":
            server.handle_line(
                _req(
                    "pause-yes",
                    "approval.resolve",
                    {"approval_id": evt["payload"]["approval_id"], "decision": "allow_once"},
                )
            )

    monkeypatch.setattr(turns_module, "APPROVAL_TIMEOUT_S", 30.0)
    _start(server, sid, "continúa", "pause-2")
    seen = _until_end(server, sid, approve)
    assert seen[-1]["event"] == "turn.completed"
    first, second = _tool_texts(fake.requests[1], "out1"), _tool_texts(fake.requests[1], "in1")
    assert "APPROVAL_EXPIRED" in first and "paused here" in first
    assert "Not run" in second
    assert outside.read_text(encoding="utf-8") == "x"


def test_a_message_the_owner_sent_meanwhile_keeps_the_turn_going(
    server, services, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(turns_module, "APPROVAL_TIMEOUT_S", 2)  # time to write to it
    sid, _work = _work_chat(server, tmp_path, "there")
    services.sessions.set_permission(sid, "workspace")
    fake = FakeModel([_calls(_write("out1", _outside(tmp_path))), _answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)

    def steer(evt):
        if evt["event"] == "approval.requested":
            response = server.handle_line(
                _req("there-s", "session.turn.steer", {"session_id": sid, "message": "mejor no"})
            )
            assert response["ok"], response

    _start(server, sid, "anota fuera", "there-1")
    seen = _until_end(server, sid, steer)
    assert "paused" not in _payload(seen, "approval.expired")
    assert seen[-1]["event"] == "turn.completed"
    assert "mejor no" in "\n".join(m.content or "" for m in fake.requests[1].messages)


def test_a_goal_pauses_instead_of_asking_again(server, services, tmp_path, monkeypatch) -> None:
    sid, _work = _work_chat(server, tmp_path, "goal")
    services.sessions.set_permission(sid, "workspace")
    fake = FakeModel([_calls(_write("out1", _outside(tmp_path)))])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    started = server.handle_line(
        _req("goal-1", "session.goal.set", {"session_id": sid, "objective": "anotar fuera"})
    )
    assert started["ok"], started
    seen = _until_end(server, sid)
    assert seen[-1]["event"] == "turn.stopped"
    assert _wait(lambda: services.goals.get(sid).state != "pursuing")
    goal = services.goals.get(sid)
    assert (goal.state, goal.reason) == ("paused", "approval_expired")
    assert len(fake.requests) == 1


def test_the_owners_own_turn_pauses_the_goal_it_ran_beside(
    server, services, tmp_path, monkeypatch
) -> None:
    """Nobody is there to answer: the goal's next turn would ask and wait again."""
    sid, _work = _work_chat(server, tmp_path, "beside")
    services.sessions.set_permission(sid, "workspace")
    services.goals.set(sid, "dejar todo anotado")
    fake = FakeModel([_calls(_write("out1", _outside(tmp_path)))])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    _start(server, sid, "anota fuera", "beside-1")
    seen = _until_end(server, sid)
    assert seen[-1]["event"] == "turn.stopped"
    assert _wait(lambda: services.goals.get(sid).state != "pursuing")
    goal = services.goals.get(sid)
    assert (goal.state, goal.reason) == ("paused", "approval_expired")
    assert _wait(lambda: _idle(server, sid)) and len(fake.requests) == 1


def test_only_an_unanswered_approval_pauses_the_goal(services, tmp_path) -> None:
    sid = services.sessions.start(tmp_path).session.id
    services.goals.set(sid, "algo")
    services.goals.begin_iteration(sid)
    goal, go_on = services.goals.after_turn(
        sid, TurnOutcome("stopped", recoverable=True, stop_reason="loop", files_changed=1)
    )
    assert goal.state == "pursuing" and go_on


# -- work nobody waits for -----------------------------------------------------------


@pytest.mark.parametrize(
    ("origin", "attended"),
    [
        (None, True),
        ({"kind": "user", "source": "goal"}, True),
        ({"kind": "user", "source": "auto_resume"}, True),
        ({"kind": "automation", "source": "process_exit"}, True),
        ({"kind": "automation", "source": "child_report"}, True),
        ({"kind": "automation", "source": "chat_report"}, True),
        ({"kind": "automation", "source": "errand_report"}, True),
        ({"kind": "automation", "source": "presence_autonomy"}, False),
        ({"kind": "schedule", "task_id": "t"}, False),
        ({"kind": "agency_errand"}, False),
        ({"kind": "errand"}, False),
    ],
)
def test_who_waits_for_a_turn(origin, attended) -> None:
    assert _attended(origin) is attended


def test_a_scheduled_turn_goes_on_without_the_step(server, services, tmp_path, monkeypatch) -> None:
    sid, work = _work_chat(server, tmp_path, "sched")
    services.sessions.set_permission(sid, "workspace")
    outside = _outside(tmp_path)
    fake = FakeModel([_calls(_write("out1", outside), _write("in1", "inside.txt")), _answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    server.turns.start_turn(
        sid, "revisa", origin={"kind": "schedule", "task_id": "t"}, memory_origin="automation"
    )
    seen = _until_end(server, sid)
    assert "paused" not in _payload(seen, "approval.expired")
    assert seen[-1]["event"] == "turn.completed"
    assert "go on without it" in _tool_texts(fake.requests[1], "out1")
    assert not outside.exists() and (work / "inside.txt").exists()


def test_a_scheduled_run_ends_blocked_and_says_why(server, tmp_path, monkeypatch) -> None:
    outside = _outside(tmp_path)
    fake = FakeModel([_calls(_write("out1", outside)), _answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    created = server.handle_line(_req("run-c", "schedule.create", {"task": _task()}))
    assert created["ok"], created
    task_id = created["result"]["task"]["id"]
    due = server._services.schedules.get(task_id)["next_run_at"] + 1
    [run_id] = server._schedule.tick(due)
    runs = server._services.ctx.schedule_repo
    assert _wait(lambda: runs.run(run_id)["status"] not in ("queued", "running", "needs_you"))
    run = runs.run(run_id)
    assert run["status"] == "blocked"
    # Not only what it wanted: that nobody answered it.
    assert run["reason"].startswith("nobody answered in time: ") and "note.txt" in run["reason"]
    assert not outside.exists()


def test_what_nobody_answered_never_says_a_credential(server, tmp_path, monkeypatch) -> None:
    secret = "gh" + "p_" + "A1b2C3d4" * 4  # made up; the text is cut twelve letters into it
    before = turns_module.UNANSWERED_CHARS - len("shell.exec: echo  ") - 12
    command = f"echo {'x' * before} {secret} > {_outside(tmp_path)}"
    call = ToolCall("s1", "shell.exec", {"command": command})
    fake = FakeModel([_calls(call), _answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    created = server.handle_line(_req("run-s", "schedule.create", {"task": _task()}))
    due = server._services.schedules.get(created["result"]["task"]["id"])["next_run_at"] + 1
    [run_id] = server._schedule.tick(due)
    runs = server._services.ctx.schedule_repo
    assert _wait(lambda: runs.run(run_id)["status"] not in ("queued", "running", "needs_you"))
    run = runs.run(run_id)
    assert run["status"] == "blocked" and "shell.exec: echo xxx" in run["reason"]
    assert run["reason"].endswith("x [REDACTED]") or run["reason"].endswith("x [REDACTED] >")


def test_a_run_cancelled_while_it_waits_is_not_one_nobody_answered(
    server, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(turns_module, "APPROVAL_TIMEOUT_S", 60)
    fake = FakeModel([_calls(_write("out1", _outside(tmp_path))), _answer()])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: fake)
    created = server.handle_line(_req("run-d", "schedule.create", {"task": _task()}))
    assert created["ok"], created
    due = server._services.schedules.get(created["result"]["task"]["id"])["next_run_at"] + 1
    [run_id] = server._schedule.tick(due)
    runs = server._services.ctx.schedule_repo
    assert _wait(lambda: runs.run(run_id)["status"] == "needs_you")
    server.turns.cancel_turn(runs.run(run_id)["session_id"])
    assert _wait(lambda: runs.run(run_id)["status"] not in ("queued", "running", "needs_you"))
    run = runs.run(run_id)
    assert run["status"] == "cancelled" and run["reason"] is None


class _MotherAndChild:
    """Answers the turn (it can delegate) and its subagent apart."""

    def __init__(self, mother, child):
        self._scripts = {"mother": list(mother), "child": list(child)}

    def capabilities(self):
        return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

    def invoke(self, request):
        names = {tool.name for tool in request.tools or ()}
        item = self._scripts["mother" if "agent.spawn" in names else "child"].pop(0)
        return item() if callable(item) else item


def _delegate(*more):
    objective = {"agent": "implementer", "objective": "escribe la nota"}
    return _calls(ToolCall("spawn1", "agent.spawn", objective), *more)


def _scheduled(server, monkeypatch, model, on_event=lambda evt: None):
    """Run a task with this model to its end: its row, and how it was told."""
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: model)
    created = server.handle_line(_req("run-s", "schedule.create", {"task": _task()}))
    assert created["ok"], created
    due = server._services.schedules.get(created["result"]["task"]["id"])["next_run_at"] + 1
    [run_id] = server._schedule.tick(due)
    told: list[dict] = []

    def ended() -> bool:
        for evt in server.drain_events():
            on_event(evt)
            if evt["event"] == "schedule.run.completed":
                told.append(evt["payload"])
        return bool(told)

    assert _wait(ended, 60)
    run = server._services.ctx.schedule_repo.run(run_id)
    assert (run["status"], run["reason"]) == (told[0]["status"], told[0].get("reason"))
    return run


def _short_subagents(monkeypatch) -> None:
    """A subagent has less time than an approval waits: it is cut as soon as its
    mother waits for it."""
    monkeypatch.setattr(turns_module, "APPROVAL_TIMEOUT_S", 60)
    limits = AgentOrchestrator.spawn.__kwdefaults__
    monkeypatch.setattr(AgentOrchestrator.spawn, "__kwdefaults__", {**limits, "timeout_s": 0.0})


def _wait_for_it():
    return _calls(ToolCall("wait1", "agent.wait", {"agent_id": "agt_001", "timeout_s": 300}))


def _wait_once_it_asked(asked):
    """She waits for it when it has already asked, however long it took to start."""

    def item():
        assert asked.wait(20)
        return _wait_for_it()

    return item


def _resolve(server, evt, decision) -> None:
    choice = {"approval_id": evt["payload"]["approval_id"], "decision": decision}
    assert server.handle_line(_req("yes", "approval.resolve", choice))["ok"]


def _read_as_unanswered(services, run) -> bool:
    """What Rinari reads of the run: one turn (its subagent is not another one)."""
    [turn] = Introspection(services).session(run["session_id"])["turns"]
    assert turn["outcome"] == "answered"
    said = "Nobody answered an approval in time: that step was not done."
    return said in turn.get("anomalies", [])


def test_a_scheduled_run_whose_subagent_was_cut_while_it_asked_ends_blocked(
    server, services, tmp_path, monkeypatch
) -> None:
    """It is cut with its approval still open, and the run goes on to its answer
    without that step."""
    _short_subagents(monkeypatch)
    outside, asked = _outside(tmp_path), threading.Event()
    model = _MotherAndChild(
        [_delegate(), _wait_once_it_asked(asked), _answer(), _answer()],
        [_calls(_write("c1", outside))],
    )
    run = _scheduled(
        server,
        monkeypatch,
        model,
        lambda evt: asked.set() if evt["event"] == "approval.requested" else None,
    )
    assert run["status"] == "blocked" and not outside.exists()
    assert run["reason"].startswith("nobody answered in time: ") and "note.txt" in run["reason"]
    assert _read_as_unanswered(services, run)


@pytest.mark.parametrize("answer", ["allow_once", "deny", "allow_session", "full-access"])
def test_a_permission_that_lapsed_and_was_answered_later_does_not_block_the_run(
    server, services, tmp_path, monkeypatch, answer
) -> None:
    """Its subagent was cut while it asked; then the owner is there. They answer
    when the mother asks for the same, allow this folder on another file, or open
    the permissions of the chat: nobody is waiting for them any more."""
    _short_subagents(monkeypatch)
    note, other = _outside(tmp_path), _outside(tmp_path, "other.txt")
    asked, it_asked, there = [], threading.Event(), threading.Event()

    def owner(evt):
        if evt["event"] == "approval.expired":
            if answer == "full-access":
                services.sessions.set_permission(evt["payload"]["session_id"], answer)
            there.set()
        elif evt["event"] == "approval.requested":
            asked.append(evt["payload"]["target"])
            it_asked.set()
            if len(asked) == 2:
                _resolve(server, evt, answer)

    first = other if answer == "allow_session" else note

    def once_there():
        assert there.wait(20)
        return _calls(_write("m1", first))

    then = [once_there, _calls(_write("m2", note))][: 1 + (first is other)]
    model = _MotherAndChild(
        [_delegate(), _wait_once_it_asked(it_asked), *then, _answer(), _answer()],
        [_calls(_write("c1", note))],
    )
    run = _scheduled(server, monkeypatch, model, owner)
    assert (run["status"], run["reason"]) == ("completed", None)
    assert note.exists() is (answer != "deny") and len(asked) == (
        1 if answer == "full-access" else 2
    )
    assert not _read_as_unanswered(services, run)


def test_a_mother_that_gives_up_on_an_unanswered_subagent_ends_blocked(
    server, services, tmp_path, monkeypatch
) -> None:
    """Her wait ran out long before the approval would: she is told what the
    subagent waits for, and cancelling it leaves that step asked and not done."""
    monkeypatch.setattr(turns_module, "APPROVAL_TIMEOUT_S", 60)
    outside, asked = _outside(tmp_path), threading.Event()

    def once_it_asks():
        assert asked.wait(20)
        return _calls(ToolCall("wait1", "agent.wait", {"agent_id": "agt_001", "timeout_s": 0.3}))

    give_up = _calls(ToolCall("stop1", "agent.cancel", {"agent_id": "agt_001"}))
    model = _MotherAndChild(
        [_delegate(), once_it_asks, give_up, _answer(), _answer()],
        [_calls(_write("c1", outside))],
    )
    run = _scheduled(
        server,
        monkeypatch,
        model,
        lambda evt: asked.set() if evt["event"] == "approval.requested" else None,
    )
    assert run["status"] == "blocked" and not outside.exists()
    assert run["reason"].startswith("nobody answered in time: ") and "note.txt" in run["reason"]
    assert _read_as_unanswered(services, run)
    [waited] = [
        message.content
        for message in services.ctx.message_repo.list(run["session_id"])
        if message.tool_call_id == "wait1"
    ]
    assert '"waiting"' in waited and "waiting for the user to approve a step" in waited


def test_a_subagent_its_mother_cancelled_left_no_permission_unanswered(
    server, services, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(turns_module, "APPROVAL_TIMEOUT_S", 60)
    outside, asked = _outside(tmp_path), threading.Event()

    def change_of_plans():
        assert asked.wait(20)
        return _calls(ToolCall("stop1", "agent.cancel", {"agent_id": "agt_001"}))

    model = _MotherAndChild(
        [_delegate(), change_of_plans, _wait_for_it(), _answer(), _answer()],
        [_calls(_write("c1", outside))],
    )
    run = _scheduled(
        server,
        monkeypatch,
        model,
        lambda evt: asked.set() if evt["event"] == "approval.requested" else None,
    )
    assert (run["status"], run["reason"]) == ("completed", None) and not outside.exists()
    assert not _read_as_unanswered(services, run)


def test_of_two_approvals_at_once_the_one_nobody_answered_is_named(
    server, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(turns_module, "APPROVAL_TIMEOUT_S", 3)
    lapses, granted = _outside(tmp_path, "lapses.txt"), _outside(tmp_path, "granted.txt")
    there, asked = threading.Event(), threading.Event()
    runs, waits_for = server._services.ctx.schedule_repo, []

    def once_it_is_there():  # hers lapses in three seconds, however long it took to start
        assert there.wait(20)
        return _calls(_write("m1", lapses))

    def after_the_other():
        there.set()
        assert asked.wait(20)
        return _calls(_write("c1", granted))

    def answer(evt):
        if evt["event"] == "approval.requested" and "lapses" in evt["payload"]["target"]:
            asked.set()
        elif evt["event"] == "approval.requested":
            _resolve(server, evt, "allow_once")
        elif evt["event"] == "approval.resolved":
            waits_for.extend((run["status"], run["reason"]) for run in runs.unfinished_runs())

    model = _MotherAndChild(
        [_delegate(), once_it_is_there, _answer(), _answer()],
        [after_the_other, _answer()],
    )
    run = _scheduled(server, monkeypatch, model, answer)
    assert run["status"] == "blocked" and granted.exists() and not lapses.exists()
    assert "lapses.txt" in run["reason"] and "granted.txt" not in run["reason"]
    [(status, wanted)] = waits_for  # with one answered it still waited for the other
    assert status == "needs_you" and "lapses.txt" in wanted


def _provider_down():
    raise NetworkError("the provider is down", details={"retryable": False})


@pytest.mark.parametrize(
    ("then", "status", "said"),
    [
        # It goes round without answering: still, what is missing is that permission.
        ([ModelResponse(content="", stop_reason=StopReason.END_TURN)] * 4, "blocked", "note.txt"),
        # It broke: its error, which was hidden behind the permission.
        ([_provider_down] * 4, "failed", "the provider is down"),
    ],
)
def test_a_run_that_lapsed_and_then_stopped_or_broke(
    server, tmp_path, monkeypatch, then, status, said
) -> None:
    model = _MotherAndChild([_calls(_write("out1", _outside(tmp_path))), *then], [])
    run = _scheduled(server, monkeypatch, model)
    assert run["status"] == status and said in run["reason"]
    assert run["reason"].startswith("nobody answered in time: ") is (status == "blocked")


def test_a_subagents_approval_does_not_pause_the_turn(env) -> None:
    """It shares the turn's state, under its own session: it goes on and reports."""
    state = TurnState()
    state.attended, state.owner_session = True, "the-mother"
    asked = []

    def nobody(request):
        asked.append(request.pauses())
        return "paused" if request.pauses() else "expired"

    env["runtime"].approvals = ApprovalEngine(prompt=nobody)
    ctx = replace(env["ctx"].tool_ctx, turn_state=state)
    result = env["runtime"].execute("fs.write", {"path": "../n.txt", "content": "x"}, ctx)
    assert asked == [False] and state.unanswered is None
    assert result.error.code is ToolErrorCode.APPROVAL_EXPIRED
    assert "go on without it" in result.error.message


# -- what the pause keeps --------------------------------------------------------------


def test_a_pause_keeps_what_subagents_brought_back(env) -> None:
    state = TurnState()
    state.attended, state.owner_session = True, "s1"
    ctx = env["ctx"]
    ctx.tool_ctx = replace(ctx.tool_ctx, turn_state=state)
    read = []
    ctx.collect_subagent_results = lambda cancel: Returned(
        "explore: the port is 8123", lambda: read.append(len(ctx.history))
    )
    env["runtime"].approvals = ApprovalEngine(
        prompt=lambda request: "paused" if request.pauses() else "expired"
    )
    model = FakeModel([_calls(_write("out1", "../n.txt"))])
    result = AgentLoop(model, env["runtime"], env["assembler"]).turn(ctx, "anota")
    assert (result.kind, result.stop_reason) == ("approval_expired", "approval_expired")
    assert result.recoverable and "did not deny it" in result.content
    kept: list[ChatMessage] = [m for m in ctx.history if "the port is 8123" in (m.content or "")]
    assert len(kept) == 1
    # In the conversation, so read: the next turn does not announce it again.
    assert read == [ctx.history.index(kept[0]) + 1]


def test_a_child_that_paused_waits_for_the_owner_and_its_mother_hears(
    server, services, tmp_path, monkeypatch
) -> None:
    routed = Routed()
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: routed.caller(rec.id))
    mother, _work = _work_chat(server, tmp_path, "mother")
    services.sessions.set_permission(mother, "workspace")
    outside = _outside(tmp_path)
    real = Routed.caller

    def caller(self, session_id):
        if session_id != mother:
            self.scripts.setdefault(session_id, [_calls(_write("out1", outside))])
        return real(self, session_id)

    monkeypatch.setattr(Routed, "caller", caller)
    opened = server._turns.children.create(
        mother, title="Anotar", prompt="Anota fuera.", origin="start", done_when="hay nota"
    )
    child = opened["child_session_id"]
    store = ChildStore(services.ctx.db)
    assert _wait(lambda: store.get(child).state == "waiting")
    assert _wait(lambda: routed.requests.get(mother))
    assert _wait(lambda: _idle(server, mother) and _idle(server, child))
    heard = "\n".join(str(m.content or "") for m in routed.requests[mother][0].messages)
    assert "nobody answered in time the approval" in heard
    assert not outside.exists()
