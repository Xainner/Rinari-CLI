"""When a scheduled task runs, as clients read it, and running one by hand (0.4.6)."""

# The fixtures are imported from test_scheduled_tasks, so pytest sees them as arguments.
# ruff: noqa: F811

from __future__ import annotations

import threading
from datetime import datetime

import pytest

from rinari.cli import agent_runtime
from rinari.schedule.rules import CATCH_UP_WINDOW_S, parse_schedule, upcoming
from tests.unit.test_schedule_here import FakeModel
from tests.unit.test_scheduled_tasks import (  # noqa: F401  (fixtures)
    _call,
    _command_task,
    _due,
    _epoch,
    _events,
    _finished,
    _ok,
    _task,
    server,
    services,
)


def _created(server, **overrides):
    return _ok(_call(server, "schedule.create", {"task": _task(**overrides)}))["task"]


def _shown(server, task_id):
    return _ok(_call(server, "schedule.get", {"task_id": task_id}))["task"]


def _by_hand(server, task_id):
    return _ok(_call(server, "schedule.run_now", {"task_id": task_id}))["run"]


@pytest.mark.parametrize(
    ("schedule", "now", "times"),
    [
        (
            {"kind": "daily", "time": "08:30"},
            "2026-09-24T08:00",
            ["24T08:30", "25T08:30", "26T08:30"],
        ),
        (
            {"kind": "weekly", "days": [0, 3], "time": "07:05"},
            "2026-09-24T07:00",
            ["24T07:05", "28T07:05", "31T07:05"],
        ),
        (
            {"kind": "interval", "minutes": 90},
            "2026-09-24T07:00",
            ["24T07:30", "24T09:00", "24T10:30"],
        ),
        ({"kind": "cron", "expr": "0 9 24,26 9 *"}, "2026-09-24T07:00", ["24T09:00", "26T09:00"]),
        ({"kind": "once", "at": "2026-09-24T09:00"}, "2026-09-24T07:00", ["24T09:00"]),
    ],
)
def test_a_schedule_says_the_next_times_it_comes_round(schedule, now, times) -> None:
    def day(text):  # 31 September does not exist: it is 1 October
        return _epoch(f"2026-10-01T{text[3:]}" if text.startswith("31") else f"2026-09-{text}")

    parsed = parse_schedule(schedule)
    found = upcoming(parsed, day(times[0]), _epoch(now), 3)
    assert found[: len(times)] == [day(text) for text in times]
    if schedule["kind"] == "once":
        assert len(found) == 1
    # One that nothing was open to run comes first, and then only what is ahead.
    if schedule["kind"] == "daily":
        late = upcoming(parsed, _epoch("2026-09-20T08:30"), _epoch("2026-09-24T10:00"), 3)
        assert late == [_epoch(f"2026-09-{day}T08:30") for day in (20, 25, 26)]


def test_a_task_gives_its_next_three_times_by_the_clock_that_runs_it(server) -> None:
    task = _created(server, schedule={"kind": "daily", "time": "08:30"})
    times = task["next_runs"]
    assert times[0]["at"] == task["next_run_at"] and len(times) == 3
    for time in times:
        # A client in another place reads the hour there, and how far it is from UTC then.
        local = datetime.fromisoformat(time["local"])
        assert (local.hour, local.minute) == (8, 30) and local.timestamp() == time["at"]
    listed = _ok(_call(server, "schedule.list"))
    here = datetime.now().astimezone()
    assert listed["timezone"] == {"name": here.tzname(), "utc_offset": here.isoformat()[-6:]}
    assert (
        _ok(_call(server, "schedule.get", {"task_id": task["id"]}))["timezone"]
        == (listed["timezone"])
    )
    # Off, it has none: the date it was going to run is not its next one.
    patch = {"task_id": task["id"], "patch": {"enabled": False}}
    off = _ok(_call(server, "schedule.update", patch))["task"]
    assert (off["next_run_at"], off["next_runs"]) == (None, [])


def test_the_times_of_a_schedule_are_known_before_it_is_saved(server) -> None:
    def preview(schedule):
        return _call(server, "schedule.preview", {"schedule": schedule})

    shown = _ok(preview({"kind": "daily", "time": "08:30"}))
    task = _created(server, schedule={"kind": "daily", "time": "08:30"})
    assert shown["next_runs"] == task["next_runs"]
    assert (shown["description"], shown["schedule"]) == (task["description"], task["schedule"])
    assert shown["timezone"] == _ok(_call(server, "schedule.list"))["timezone"]
    # A time from now is given as what it means, once.
    soon = _ok(preview({"kind": "once", "after": {"minutes": 30}}))
    assert soon["schedule"]["kind"] == "once" and len(soon["next_runs"]) == 1
    # What saving it would refuse, with the same words.
    for wrong in (
        {"kind": "cron", "expr": "0 9 31 2 *"},
        {"kind": "once", "at": "2020-01-01T09:00"},
        {"kind": "daily"},
        None,
    ):
        refused = preview(wrong)
        saved = _call(server, "schedule.create", {"task": _task(schedule=wrong)})
        assert refused["ok"] is False
        assert refused["error"]["message"] == saved["error"]["message"]
    assert len(_ok(_call(server, "schedule.list"))["tasks"]) == 1


def test_a_run_that_waits_is_not_hidden_by_the_ones_skipped_since(server) -> None:
    """With twenty skips after it, neither the list nor the detail showed it."""
    task = _created(server, schedule={"kind": "interval", "minutes": 1})
    assert (task["last_run"], task["active_run"], task["last_result_run"]) == (None, None, None)
    repo = server._services.ctx.schedule_repo
    repo.save_run("run_good", task_id=task["id"], status="completed", started_at=1.0, summary="Sí")
    repo.save_run("run_asks", task_id=task["id"], status="needs_you", started_at=2.0)
    server._schedule._recovered = True
    for at in range(22):
        server._schedule.tick(_due(server, task["id"]) + at)
    found = _ok(_call(server, "schedule.get", {"task_id": task["id"]}))
    [listed] = _ok(_call(server, "schedule.list"))["tasks"]
    for shown in (found["task"], listed):
        assert (shown["last_run"]["status"], shown["last_run"]["reason"]) == (
            "skipped",
            "previous_run_active",
        )
        assert (shown["active_run"]["id"], shown["active_run"]["status"]) == (
            "run_asks",
            "needs_you",
        )
        assert shown["last_result_run"]["id"] == "run_good"
    repo.save_run("run_asks", status="blocked", finished_at=3.0)
    shown = _shown(server, task["id"])
    assert shown["active_run"] is None and shown["last_result_run"]["id"] == "run_asks"


def test_a_run_by_hand_that_waits_for_its_conversation_comes_first(server) -> None:
    """It has no time yet, and that put it after every other."""
    task = _created(server)
    repo = server._services.ctx.schedule_repo
    repo.save_run("run_old", task_id=task["id"], status="completed", started_at=5.0)
    repo.save_run("run_hand", task_id=task["id"], status="queued", trigger="manual")
    repo.save_run("run_skip", task_id=task["id"], status="skipped", scheduled_for=9.0)
    runs = _ok(_call(server, "schedule.runs", {"task_id": task["id"]}))["runs"]
    assert [run["id"] for run in runs] == ["run_hand", "run_skip", "run_old"]


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize("kind", ["agent", "reminder", "command"])
def test_running_a_task_by_hand_runs_it_and_moves_nothing(server, monkeypatch, kind, on) -> None:
    fake = FakeModel(["Hecho."])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, record: fake)
    wanted = _command_task("echo hecho") if kind == "command" else _task(kind=kind)
    task = _ok(_call(server, "schedule.create", {"task": wanted}))["task"]
    if not on:
        server._services.schedules.update(task["id"], {"enabled": False})
    before = _shown(server, task["id"])
    run = _by_hand(server, task["id"])
    # What it answers is how the run is by then: a reminder is over, the rest has begun.
    assert run["trigger"] == "manual"
    assert run["status"] in (("completed",) if kind == "reminder" else ("running", "completed"))
    done = _finished(server, run["id"])
    assert done["status"] == "completed" and done["summary"]
    after = _shown(server, task["id"])
    for field in ("enabled", "next_run_at", "next_runs", "off_reason"):
        assert after[field] == before[field]


def test_a_run_by_hand_neither_waits_for_the_limit_of_the_day_nor_uses_it_up(
    server, monkeypatch
) -> None:
    """The owner's test of a rule was skipped in silence, or took the rule's only run."""
    monkeypatch.setattr(server._schedule, "_call_rule_tool", lambda *_: "3 correos")
    rule = {
        "name": "Correos",
        "kind": "tool",
        "schedule": {"kind": "interval", "minutes": 1},
        "tool": {"server": "gmail", "tool": "search", "arguments": {}, "max_per_day": 1},
    }
    task = _ok(_call(server, "schedule.create", {"task": rule}))["task"]

    def its_own():
        # The clock of the Engine is what a day is counted with: this one is its own.
        now = server._services.ctx.clock.now()
        server._services.ctx.db.execute(
            "UPDATE scheduled_tasks SET next_run_at = ? WHERE id = ?", (now, task["id"])
        )
        [run_id] = server._schedule.tick(now)
        return _finished(server, run_id)

    assert _finished(server, _by_hand(server, task["id"])["id"])["status"] == "completed"
    assert its_own()["status"] == "completed"  # the test did not take its place
    skipped = its_own()
    assert (skipped["status"], skipped["reason"]) == ("skipped", "daily limit reached")
    assert _finished(server, _by_hand(server, task["id"])["id"])["status"] == "completed"
    # However many checks were skipped since: only the last thousand rows were counted.
    repo = server._services.ctx.schedule_repo
    now = server._services.ctx.clock.now()
    with server._services.ctx.db.transaction():
        for index in range(1001):
            repo.save_run(
                f"run_{index}", task_id=task["id"], status="skipped", scheduled_for=now + index
            )
    assert its_own()["reason"] == "daily limit reached"
    # One a clock that was ahead dated in another year is not of this day either.
    server._services.ctx.db.execute(
        "UPDATE scheduled_runs SET started_at = started_at + 31536000 WHERE status = 'completed' "
        "AND trigger = 'schedule'"
    )
    assert its_own()["status"] == "completed"


def test_a_one_time_task_waits_for_the_run_in_progress_and_is_not_lost(server, monkeypatch) -> None:
    """Its time came while the owner was trying it: it was skipped, and off."""
    gate = threading.Event()
    fake = FakeModel(["Probada.", "Hecha."], gate=gate)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, record: fake)
    task = _created(server, schedule={"kind": "once", "after": {"minutes": 5}})
    tried = _by_hand(server, task["id"])
    due = task["next_run_at"]
    assert server._schedule.tick(due + 1) == []
    shown = _shown(server, task["id"])
    assert shown["enabled"] is True and shown["next_run_at"] == due
    gate.set()
    assert _finished(server, tried["id"])["summary"] == "Probada."
    [run_id] = server._schedule.tick(due + 30)
    assert _finished(server, run_id)["summary"] == "Hecha."
    assert _shown(server, task["id"])["enabled"] is False  # it had its time
    # One that never got to run says so.
    other = _created(server, name="Otra", schedule={"kind": "once", "after": {"minutes": 5}})
    server._services.ctx.schedule_repo.save_run(
        "run_long", task_id=other["id"], status="needs_you", trigger="manual", started_at=1.0
    )
    server.drain_events()
    server._schedule.tick(other["next_run_at"] + CATCH_UP_WINDOW_S + 60)
    [missed] = _events(server, {"schedule.run.completed"}, bool)
    assert (missed["payload"]["reason"], missed["payload"]["problem"]) == ("missed", True)
