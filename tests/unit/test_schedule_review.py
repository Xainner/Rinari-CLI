"""Scheduled tasks: closing, late news, zones, clocks and what a history keeps."""

from __future__ import annotations

import io
import threading

import pytest

from rinari.cli import agent_runtime
from rinari.engine_protocol import schedule as engine
from rinari.shared.errors import CancelledError
from tests.unit.test_schedule_here import (  # noqa: F401  (fixtures)
    FakeModel,
    _call,
    _ok,
    _task,
    _wait,
    server,
    services,
)


class _Cut(FakeModel):
    """Answers nothing until the turn is cut, as a cancelled HTTP call does."""

    def invoke(self, request):
        self.requests.append(request)
        self.gate.wait(20)
        raise CancelledError("The turn was cancelled")


def _ends(server) -> list[dict]:
    events = server.drain_events()
    return [e["payload"] for e in events if e["event"] == "schedule.run.completed"]


@pytest.mark.parametrize("target", ["new_session", "this_conversation"])
def test_a_run_cut_by_closing_the_app_is_told_on_the_next_start(
    server, monkeypatch, target
) -> None:
    from rinari.engine_protocol.transports.stdio import run_stdio

    fake = _Cut([], gate=threading.Event())
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: fake)
    extra = {}
    if target == "this_conversation":
        session = _ok(_call(server, "session.create", {"chat": True}))["session"]
        extra = {"target": target, "session_id": session["id"]}
    once = {"kind": "once", "after": {"minutes": 5}}
    task = _ok(
        _call(server, "schedule.create", {"task": _task(schedule=once, notify="problems", **extra)})
    )["task"]
    due = task["next_run_at"]
    [run_id] = server._schedule.tick(due)
    _wait(lambda: fake.requests)
    threading.Timer(0.3, fake.gate.set).start()
    run_stdio(server, io.StringIO(""), io.StringIO(), io.StringIO())  # the app closed
    server.drain_events()

    server._turns.leaving = False  # the next start
    server._schedule._recovered = False
    server._schedule._live.clear()
    server._schedule.tick(due + 30)

    [told] = _ends(server)
    assert (told["run_id"], told["status"], told["reason"], told["problem"]) == (
        run_id,
        "failed",
        engine.ENGINE_RESTARTED,
        True,
    )


def test_nothing_is_told_as_soon_as_the_engine_starts(server, monkeypatch) -> None:
    ticked = threading.Event()
    monkeypatch.setattr(engine, "TICK_S", 60.0)
    monkeypatch.setattr(server._schedule, "tick", lambda now=None: ticked.set())
    server._schedule.start()
    try:
        assert not ticked.wait(0.3)  # the client has not mounted what listens yet
    finally:
        server._schedule.close()


def test_a_reminder_told_late_stays_to_be_shown_until_seen(server) -> None:
    once = {"kind": "once", "after": {"minutes": 5}}
    task = _ok(
        _call(server, "schedule.create", {"task": _task(kind="reminder", schedule=once)})
    )["task"]
    [run_id] = server._schedule.tick(task["next_run_at"] + 3600)

    repo = server._services.ctx.schedule_repo
    assert (repo.run(run_id)["unseen"], repo.run(run_id)["problem"]) == (True, False)
    assert _ok(_call(server, "schedule.get", {"task_id": task["id"]}))["task"][
        "unseen_problems"
    ] == 0
    _ok(_call(server, "schedule.seen", {"run_id": run_id}))
    assert repo.run(run_id)["unseen"] is False
