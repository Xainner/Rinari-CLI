"""Scheduled tasks: closing, late news, zones, clocks and what a history keeps."""

# ruff: noqa: F811

from __future__ import annotations

import io
import json
import threading
from datetime import datetime

import pytest

from rinari.cli import agent_runtime
from rinari.engine_protocol import schedule as engine
from rinari.shared.errors import CancelledError
from rinari.storage.repositories import schedules as history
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

    server._schedule._recovered = False  # the next start
    server._schedule._live.clear()
    server._schedule.tick(due + 30)

    [told] = _ends(server)
    assert (told["run_id"], told["status"], told["reason"], told["problem"]) == (
        run_id,
        "failed",
        engine.ENGINE_RESTARTED,
        True,
    )


def test_a_run_the_owner_stopped_just_before_closing_is_not_told_as_cut(
    server, monkeypatch
) -> None:
    from rinari.engine_protocol.transports.stdio import run_stdio

    fake = _Cut([], gate=threading.Event())
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: fake)
    once = {"kind": "once", "after": {"minutes": 5}}
    task = _ok(_call(server, "schedule.create", {"task": _task(schedule=once)}))["task"]
    [run_id] = server._schedule.tick(task["next_run_at"])
    _wait(lambda: fake.requests)
    repo = server._services.ctx.schedule_repo
    [turn] = [turn for turn in server._turns._turns.values() if not turn.done.is_set()]
    turn.cancel_requested.set()  # the owner's Stop, which the turn has not come to yet
    threading.Timer(0.3, fake.gate.set).start()
    run_stdio(server, io.StringIO(""), io.StringIO(), io.StringIO())
    server.drain_events()

    server._schedule._recovered = False  # the next start
    server._schedule.tick(task["next_run_at"] + 30)
    assert repo.run(run_id)["status"] == "cancelled" and _ends(server) == []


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
    task = _ok(_call(server, "schedule.create", {"task": _task(kind="reminder", schedule=once)}))[
        "task"
    ]
    [run_id] = server._schedule.tick(task["next_run_at"] + 3600)

    repo = server._services.ctx.schedule_repo
    assert (repo.run(run_id)["unseen"], repo.run(run_id)["problem"]) == (True, False)
    assert (
        _ok(_call(server, "schedule.get", {"task_id": task["id"]}))["task"]["unseen_problems"] == 0
    )
    _ok(_call(server, "schedule.seen", {"run_id": run_id}))
    assert repo.run(run_id)["unseen"] is False


def test_a_task_that_always_fails_does_not_grow_without_end(server, monkeypatch) -> None:
    said = "start\n" + "line of a verbose build that fails\n" * 600 + "the error"
    monkeypatch.setattr(history, "KEEP_RUNS", 8)
    monkeypatch.setattr(history, "FULL_PROBLEMS", 3, raising=False)
    repo = server._services.ctx.schedule_repo
    command = {"command": "make"}
    task = _ok(_call(server, "schedule.create", {"task": _task(kind="command", command=command)}))[
        "task"
    ]
    monkeypatch.setattr(
        engine,
        "run_scheduled_command",
        lambda spec, cwd: {"exit_code": 1, "output": said, "error": None, "duration_s": 0.1},
    )
    for _ in range(30):
        _call(server, "schedule.run_now", {"task_id": task["id"]})
        _wait(lambda: _ends(server))  # told once its history is trimmed

    runs = repo.runs(task["id"], limit=100)
    assert len(runs) <= 2 * 8 and all(run["unseen"] for run in runs)
    kept = [repo.result(run["id"]) for run in runs]
    assert all("the error" in item["text"] for item in kept)
    assert all(len(item["text"]) > 10_000 for item in kept[:3])
    assert all(item["cut"] and len(item["text"]) < 2100 for item in kept[3:])


def _local(text: str) -> float:
    return datetime.fromisoformat(text).astimezone().timestamp()


# `planned` earlier than the rule reads now: worked out in a zone east of this one.
@pytest.mark.parametrize(
    ("schedule", "planned", "then"),
    [
        ({"kind": "once", "at": "2026-03-10T08:00"}, "2026-03-10T02:00", None),
        ({"kind": "daily", "time": "08:00"}, "2026-03-10T07:00", "2026-03-11T08:00"),
        ({"kind": "daily", "time": "08:00"}, "2026-03-10T02:00", "2026-03-11T08:00"),
        ({"kind": "cron", "expr": "0 8 * * *"}, "2026-03-10T07:00", "2026-03-11T08:00"),
        ({"kind": "cron", "expr": "0 9,17 * * *"}, "2026-03-10T08:00", "2026-03-10T17:00"),
        # Moved east: what is still ahead by this clock was never run.
        ({"kind": "cron", "expr": "0 9,17 * * *"}, "2026-03-10T12:00", "2026-03-10T17:00"),
        ({"kind": "daily", "time": "08:00"}, "2026-03-10T11:00", "2026-03-11T08:00"),
    ],
)
def test_the_same_local_time_does_not_run_twice_after_a_zone_change(
    server, schedule, planned, then
) -> None:
    task = _ok(
        _call(server, "schedule.create", {"task": _task(kind="reminder", schedule=_later())})
    )["task"]
    due = _local(planned)
    server._services.ctx.db.execute(
        "UPDATE scheduled_tasks SET schedule_json = ?, next_run_at = ? WHERE id = ?",
        (json.dumps(schedule), due, task["id"]),
    )
    row = server._services.ctx.schedule_repo.get(task["id"])
    moved = server._services.schedules.advance(row, due + 2)
    assert moved["next_run_at"] == (None if then is None else _local(then))
    assert moved["enabled"] is (then is not None)


def _later() -> dict:
    return {"kind": "once", "after": {"minutes": 5}}


@pytest.mark.parametrize(
    "schedule",
    [
        {"kind": "daily", "time": "09:00"},
        {"kind": "weekly", "time": "09:00", "days": [2]},
        {"kind": "interval", "minutes": 60},
        {"kind": "cron", "expr": "*/30 * * * *"},
    ],
)
def test_a_clock_that_was_far_ahead_does_not_leave_a_task_waiting(server, schedule) -> None:
    task = _ok(
        _call(server, "schedule.create", {"task": _task(kind="reminder", schedule=schedule)})
    )["task"]
    due = task["next_run_at"]
    server._schedule.tick(due + 400 * 86400)  # the wrong clock
    server.drain_events()

    now = due + 3600  # put right
    server._schedule.tick(now)

    after = server._services.schedules.get(task["id"])
    assert after["enabled"] and now < after["next_run_at"] <= now + 7 * 86400
    assert _ends(server) == []


def test_a_run_here_that_ends_while_it_is_being_started_stays_ended(server, monkeypatch) -> None:
    fake = FakeModel(["done"])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: fake)
    session = _ok(_call(server, "session.create", {"chat": True}))["session"]["id"]
    task = _ok(
        _call(
            server,
            "schedule.create",
            {"task": _task(target="this_conversation", session_id=session)},
        )
    )["task"]
    real = server._turns.start_turn

    def slow(session_id, *args, **kwargs):
        out = real(session_id, *args, **kwargs)
        _wait(lambda: not server._turns.has_active_turn(session_id))  # its row is not saved yet
        return out

    monkeypatch.setattr(server._turns, "start_turn", slow)
    # Without the runner's lock, which today also holds the turn's end back: the row
    # must not depend on who holds what.
    run_id = server._schedule._run(
        server._services.schedules.get(task["id"]), trigger="schedule", scheduled_for=1.0
    )

    repo = server._services.ctx.schedule_repo
    assert repo.run(run_id)["status"] == "completed"
    assert repo.run(run_id)["turn_id"] and repo.active_run(task["id"]) is None


def test_a_clock_that_was_reset_moves_no_task(server) -> None:
    every = {"kind": "daily", "time": "09:00"}
    task = _ok(_call(server, "schedule.create", {"task": _task(kind="reminder", schedule=every)}))[
        "task"
    ]
    server._schedule.tick(1.0)  # the machine lost its date
    assert server._services.schedules.get(task["id"])["next_run_at"] == task["next_run_at"]
