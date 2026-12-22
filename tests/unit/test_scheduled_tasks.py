"""Scheduled tasks: rules, the task service and the Engine's runner."""

from __future__ import annotations

import itertools
import json
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest

from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.cli import agent_runtime
from rinari.engine_protocol.server import EngineServer
from rinari.models.types import ModelRequest, ModelResponse, ProviderCapabilities, StopReason
from rinari.policy.approvals import ApprovalRequest, GrantScope
from rinari.schedule.rules import (
    CATCH_UP_WINDOW_S,
    ScheduleError,
    describe,
    last_due,
    next_run,
    parse_schedule,
)
from rinari.schedule.service import ScheduledTaskError
from rinari.shared.errors import CancelledError


def _epoch(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


# -- rules ---------------------------------------------------------------------


def test_daily_and_weekly_pick_the_next_local_time() -> None:
    daily = parse_schedule({"kind": "daily", "time": "08:30"})
    assert next_run(daily, _epoch("2026-09-24T08:00")) == _epoch("2026-09-24T08:30")
    assert next_run(daily, _epoch("2026-09-24T08:30")) == _epoch("2026-09-25T08:30")
    # 2026-09-24 is a Thursday (3): Monday and Wednesday mean next Monday.
    weekly = parse_schedule({"kind": "weekly", "days": [2, 0, 0], "time": "07:05"})
    assert weekly.days == (0, 2)
    assert next_run(weekly, _epoch("2026-09-24T10:00")) == _epoch("2026-09-28T07:05")
    assert describe(weekly) == "Mon, Wed at 07:05"


def test_interval_and_once() -> None:
    every = parse_schedule({"kind": "interval", "minutes": 30})
    assert next_run(every, 1000.0) == 1000.0 + 1800
    once = parse_schedule({"kind": "once", "at": "2026-09-25T09:00"})
    assert next_run(once, _epoch("2026-09-25T08:59")) == _epoch("2026-09-25T09:00")
    assert next_run(once, _epoch("2026-09-25T09:00")) is None


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {"kind": "hourly"},
        {"kind": "interval", "seconds": 4},
        {"kind": "interval", "minutes": True},
        {"kind": "interval", "minutes": 1, "seconds": 30},
        {"kind": "interval"},
        {"kind": "daily", "time": "24:00"},
        {"kind": "daily", "time": "8:30"},
        {"kind": "weekly", "days": [], "time": "08:00"},
        {"kind": "weekly", "days": [7], "time": "08:00"},
        {"kind": "once", "at": "mañana"},
        {"kind": "once", "at": "2026-09-25T09:00+02:00"},
    ],
)
def test_invalid_schedules_are_refused(raw) -> None:
    with pytest.raises(ScheduleError):
        parse_schedule(raw)


# -- service -------------------------------------------------------------------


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


def _task(**overrides):
    return {
        "name": "Resumen diario",
        "kind": "agent",
        "schedule": {"kind": "daily", "time": "08:30"},
        "prompt": "Resume los cambios de ayer.",
        **overrides,
    }


def test_the_service_validates_and_schedules(services) -> None:
    schedules = services.schedules
    task = schedules.create(
        _task(grants=[{"capability": "shell.exec"}, {"capability": "shell.exec"}])
    )
    assert task["id"].startswith("sch_")
    assert task["next_run_at"] is not None and task["enabled"] is True
    assert task["grants"] == [{"capability": "shell.exec", "target": None}]
    assert task["description"] == "daily at 08:30"
    for bad in (
        {"name": ""},
        {"prompt": "   "},
        {"kind": "script"},
        {"mode": "yolo"},
        {"project_id": "prj_missing"},
        {"model": "no-such-model"},
        {"grants": [{"target": "x"}]},
        {"schedule": {"kind": "interval", "seconds": 2}},
    ):
        with pytest.raises(ScheduledTaskError):
            schedules.create(_task(**bad))

    # Off, it has no next run; back on, it counts from now.
    off = schedules.update(task["id"], {"enabled": False})
    assert off["enabled"] is False and off["next_run_at"] is None
    grown = schedules.add_grant(task["id"], "fs.write", "notes.md")
    assert {"capability": "fs.write", "target": "notes.md"} in grown["grants"]
    assert schedules.add_grant(task["id"], "fs.write", "notes.md")["grants"] == grown["grants"]


def test_a_one_time_task_switches_off_after_its_run(services) -> None:
    schedules = services.schedules
    task = schedules.create(
        _task(kind="reminder", schedule={"kind": "once", "at": "2099-01-01T09:00"})
    )
    after = schedules.advance(schedules.get(task["id"]), _epoch("2099-01-01T09:00"))
    assert after["next_run_at"] is None and after["enabled"] is False


# -- the runner ----------------------------------------------------------------


@dataclass
class FakeModel:
    scripted: list[ModelResponse]
    requests: list[ModelRequest] = field(default_factory=list)
    gate: threading.Event | None = None

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if self.gate is not None:
            for _ in range(600):
                if self.gate.wait(0.05):
                    break
            else:
                raise CancelledError("test gate never opened")
        return self.scripted.pop(0)


@pytest.fixture
def server(services, tmp_path):
    engine = EngineServer(services, user_home=tmp_path / "home")
    yield engine
    engine.close()


_IDS = itertools.count()


def _call(server, method, params=None):
    line = {"id": f"sch-{next(_IDS)}", "method": method, "params": params or {}}
    response = server.handle_line(json.dumps(line))
    assert response is not None
    return response


def _ok(response):
    assert response["ok"] is True, response
    return response["result"]


def _events(server, names, until, timeout=30.0):
    seen: list[dict] = []
    deadline = time.time() + timeout
    while time.time() < deadline:
        seen.extend(evt for evt in server.drain_events() if evt.get("event") in names)
        if until(seen):
            return seen
        time.sleep(0.02)
    raise AssertionError(f"timed out; saw {[evt['event'] for evt in seen]}")


def _due(server, task_id) -> float:
    return server._services.schedules.get(task_id)["next_run_at"] + 1


def test_a_due_reminder_completes_and_notifies(server) -> None:
    task = _ok(
        _call(server, "schedule.create", {"task": _task(kind="reminder", prompt="Llamar a Ana")})
    )["task"]
    [run_id] = server._schedule.tick(_due(server, task["id"]))
    run = server._services.ctx.schedule_repo.run(run_id)
    assert run["status"] == "completed" and run["summary"] == "Llamar a Ana"
    [done] = _events(server, {"schedule.run.completed"}, lambda seen: seen)
    assert done["payload"]["kind"] == "reminder" and done["payload"]["status"] == "completed"
    # Advanced to tomorrow: the same tick does not run it twice.
    assert server._schedule.tick(_due(server, task["id"]) - 3600) == []


def test_a_run_that_stopped_on_its_own_failed_and_says_why(server, monkeypatch, tmp_path) -> None:
    """Nobody cancelled it (0.4.6): the owner hears that it is not done. It spent
    a whole turn, so the same change of a watched folder does not run it again."""
    silent = ModelResponse(content="", stop_reason=StopReason.END_TURN)
    fake = FakeModel([silent] * 4)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    folder = tmp_path / "entrada"
    folder.mkdir()
    task = _ok(_call(server, "schedule.create", {"task": _task(watch={"path": str(folder)})}))[
        "task"
    ]

    def run() -> dict:
        [run_id] = server._schedule.tick(_due(server, task["id"]))
        _events(server, {"schedule.run.completed"}, lambda seen: seen)
        return server._services.ctx.schedule_repo.run(run_id)

    assert run()["status"] == "skipped"  # it watches the folder from now
    (folder / "a.txt").write_text("uno", encoding="utf-8")
    [run_id] = server._schedule.tick(_due(server, task["id"]))
    [done] = _events(server, {"schedule.run.completed"}, lambda seen: seen)
    assert done["payload"]["status"] == "failed"
    assert done["payload"]["reason"] == "empty_response" and not done["payload"].get("quiet")
    kept = server._services.ctx.schedule_repo.run(run_id)
    assert kept["status"] == "failed" and kept["reason"] == "empty_response"
    calls = len(fake.requests)
    assert run()["status"] == "skipped" and len(fake.requests) == calls


def test_an_agent_run_is_a_turn_in_its_own_session(server, monkeypatch) -> None:
    fake = FakeModel([ModelResponse(content="Todo en orden.", stop_reason=StopReason.END_TURN)])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    task = _ok(
        _call(server, "schedule.create", {"task": _task(grants=[{"capability": "shell.exec"}])})
    )["task"]
    [run_id] = server._schedule.tick(_due(server, task["id"]))
    seen = _events(
        server,
        {"schedule.run.started", "turn.started", "schedule.run.completed"},
        lambda seen: any(evt["event"] == "schedule.run.completed" for evt in seen),
    )
    started = next(evt for evt in seen if evt["event"] == "turn.started")
    assert started["payload"]["origin"] == {
        "kind": "schedule",
        "task_id": task["id"],
        "run_id": run_id,
        "notify": "all",
    }
    assert (
        next(e for e in seen if e["event"] == "schedule.run.completed")["payload"]["notify"]
        == "all"
    )
    run = server._services.ctx.schedule_repo.run(run_id)
    assert run["status"] == "completed" and run["summary"] == "Todo en orden."
    session = server._services.sessions.show(run["session_id"])
    assert session.title.startswith("⏰ Resumen diario · ")
    # Its lineage (plan 0.4.0 #40): a scheduled run, briefed by its task.
    assert (session.parent_session_id, session.lineage_kind) == (None, "schedule")
    assert session.brief["run_id"] == run_id and session.brief["title"] == "Resumen diario"
    # The task's grants were seeded as session grants of the run's session.
    [grant] = server.turns.grants.for_session(run["session_id"])
    assert grant.capability == "shell.exec" and grant.scope is GrantScope.SESSION
    runs = _ok(_call(server, "schedule.get", {"task_id": task["id"]}))["runs"]
    assert [item["id"] for item in runs] == [run_id]


def test_a_run_that_needs_the_owner_says_so_and_grants_join_the_task(server, monkeypatch) -> None:
    gate = threading.Event()
    fake = FakeModel([ModelResponse(content="hecho", stop_reason=StopReason.END_TURN)], gate=gate)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    task = _ok(_call(server, "schedule.create", {"task": _task()}))["task"]
    [run_id] = server._schedule.tick(_due(server, task["id"]))
    session_id = server._services.ctx.schedule_repo.run(run_id)["session_id"]
    request = ApprovalRequest(
        capability="shell.exec",
        description="run a script",
        target="backup.ps1",
        session_id=session_id,
    )
    answer: dict = {}
    asker = threading.Thread(
        target=lambda: answer.setdefault("v", server.turns._answer_approval(request)), daemon=True
    )
    asker.start()
    try:
        [needs] = _events(server, {"schedule.run.needs_you"}, lambda seen: seen)
        assert needs["payload"]["capability"] == "shell.exec"
        assert needs["payload"]["reason"] == "shell.exec: backup.ps1"
        assert server._services.ctx.schedule_repo.run(run_id)["status"] == "needs_you"
        # «Permitir para esta tarea»: the grant joins the task, by session.
        updated = _ok(
            _call(
                server,
                "schedule.grant",
                {"session_id": session_id, "capability": "shell.exec", "target": "backup.ps1"},
            )
        )["task"]
        # It keeps the rule of the card it answered (grant_binding_v1).
        assert {
            "capability": "shell.exec",
            "target": "backup.ps1",
            "rule_id": "default",
        } in updated["grants"]
        _ok(
            _call(
                server,
                "approval.resolve",
                {"approval_id": needs["payload"]["approval_id"], "decision": "allow_session"},
            )
        )
    finally:
        asker.join(timeout=10)
        gate.set()
    _events(server, {"schedule.run.completed"}, lambda seen: seen)
    assert server._services.ctx.schedule_repo.run(run_id)["status"] == "completed"


def test_allow_for_this_task_keeps_what_the_card_binds_to(server, monkeypatch) -> None:
    """A desktop action allowed for the task covers its effect in its app, as
    «for this chat» would, and keeps its rule (grant_binding_v1)."""
    gate = threading.Event()
    fake = FakeModel([ModelResponse(content="hecho", stop_reason=StopReason.END_TURN)], gate=gate)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    task = _ok(_call(server, "schedule.create", {"task": _task()}))["task"]
    [run_id] = server._schedule.tick(_due(server, task["id"]))
    session_id = server._services.ctx.schedule_repo.run(run_id)["session_id"]
    shown = "send|click «Enviar» (button) — Outlook"
    request = ApprovalRequest(
        capability="desktop.commit",
        description="desktop.click: it cannot be undone beyond this PC",
        target=shown,
        session_id=session_id,
        rule_id="desktop_commit",
        choices=("deny", "allow_once", "allow_session"),
        grant_target="send|outlook",
    )
    asker = threading.Thread(target=lambda: server.turns._answer_approval(request), daemon=True)
    asker.start()
    try:
        [needs] = _events(server, {"schedule.run.needs_you"}, lambda seen: seen)
        updated = _ok(
            _call(
                server,
                "schedule.grant",
                {"session_id": session_id, "capability": "desktop.commit", "target": shown},
            )
        )["task"]
        assert {
            "capability": "desktop.commit",
            "target": "send|outlook",
            "rule_id": "desktop_commit",
        } in updated["grants"]
        _ok(
            _call(
                server,
                "approval.resolve",
                {"approval_id": needs["payload"]["approval_id"], "decision": "allow_session"},
            )
        )
    finally:
        asker.join(timeout=10)
        gate.set()
    _events(server, {"schedule.run.completed"}, lambda seen: seen)
    # The next run starts with it: the same effect in the same app, nothing else.
    from rinari.policy.approvals import ApprovalEngine

    [second] = server._schedule.tick(_due(server, task["id"]) + 7200)
    next_session = server._services.ctx.schedule_repo.run(second)["session_id"]
    seeded = server.turns.grants.for_session(next_session)
    assert [(g.target, g.rule_id) for g in seeded] == [("send|outlook", "desktop_commit")]
    engine = ApprovalEngine(prompt=lambda r: "n", session_grants=list(seeded))
    assert engine.check(
        request.__class__(**{**_fields(request), "session_id": next_session})
    ).granted
    other = {**_fields(request), "session_id": next_session, "grant_target": "delete|outlook"}
    assert not engine.check(request.__class__(**other)).granted
    _events(server, {"schedule.run.completed"}, lambda seen: seen)


def _fields(request) -> dict:
    from dataclasses import fields

    return {f.name: getattr(request, f.name) for f in fields(request)}


def test_stale_and_overlapping_runs_are_skipped_and_restarts_recovered(server) -> None:
    repo = server._services.ctx.schedule_repo
    task = _ok(_call(server, "schedule.create", {"task": _task()}))["task"]
    # A run left open by a previous Engine process is closed on the first tick.
    repo.save_run("run_orphan", task_id=task["id"], status="running", started_at=1.0)
    stale = _due(server, task["id"]) + CATCH_UP_WINDOW_S + 60
    [run_id] = server._schedule.tick(stale)
    assert repo.run("run_orphan")["status"] == "failed"
    assert repo.run("run_orphan")["reason"] == "engine_restarted"
    assert repo.run(run_id)["status"] == "skipped" and repo.run(run_id)["reason"] == "missed"


IMPOSSIBLE = {"kind": "cron", "expr": "0 9 31 2 *"}


@pytest.mark.parametrize(
    ("expr", "runs"),
    [
        ("0 9 31 2 *", False),
        ("0 9 31 4,6,9,11 *", False),
        ("0 9 30,31 2 *", False),
        ("0 9 29 2 *", True),
        ("0 9 31 2,3 *", True),
        # A day of the month or a weekday: Mondays of February are enough.
        ("0 9 31 2 1", True),
        ("0 9 * 2 1", True),
    ],
)
def test_a_cron_for_a_day_that_does_not_exist_is_refused(expr, runs) -> None:
    schedule = {"kind": "cron", "expr": expr}
    if runs:
        assert next_run(parse_schedule(schedule), 1_700_000_000.0) is not None
        return
    with pytest.raises(ScheduleError, match=r"would never run: day 3\d does not exist in month"):
        parse_schedule(schedule)
    assert next_run(parse_schedule(schedule, stored=True), 1_700_000_000.0) is None


def test_29_february_is_found_across_a_century_without_one() -> None:
    after = datetime(2096, 3, 1).timestamp()
    due = next_run(parse_schedule({"kind": "cron", "expr": "0 9 29 2 *"}), after)
    assert due == datetime(2104, 2, 29, 9, 0).timestamp()


def test_a_task_that_would_never_run_is_refused_when_created_or_edited(server) -> None:
    """It was saved as on, without a next date, and nothing ever ran."""
    refused = _call(server, "schedule.create", {"task": _task(schedule=IMPOSSIBLE)})
    assert refused["ok"] is False
    assert "day 31 does not exist in month 2" in refused["error"]["message"]
    assert _ok(_call(server, "schedule.list"))["tasks"] == []
    task = _ok(_call(server, "schedule.create", {"task": _task()}))["task"]
    for patch in ({"schedule": IMPOSSIBLE}, {"schedule": IMPOSSIBLE, "enabled": False}):
        edited = _call(server, "schedule.update", {"task_id": task["id"], "patch": patch})
        assert edited["ok"] is False
    [kept] = _ok(_call(server, "schedule.list"))["tasks"]
    assert kept["schedule"] == task["schedule"] and kept["enabled"] and kept["next_run_at"]
    assert kept["off_reason"] is None


def test_a_saved_task_that_never_runs_shows_off_and_why(server) -> None:
    from typer.testing import CliRunner

    from rinari.cli.main import app as cli

    repo = server._services.ctx.schedule_repo
    task = _ok(_call(server, "schedule.create", {"task": _task()}))["task"]
    # As an older version left it: on, with no date to run at.
    repo.save(task["id"], {**task, "schedule": IMPOSSIBLE, "next_run_at": None})

    def shown() -> tuple:
        [item] = _ok(_call(server, "schedule.list"))["tasks"]
        return item["name"], item["enabled"], item["next_run_at"], item["off_reason"]

    assert shown() == ("Resumen diario", False, None, "never_runs")
    on = _call(server, "schedule.update", {"task_id": task["id"], "patch": {"enabled": True}})
    assert on["ok"] is False and "would never run" in on["error"]["message"]
    terminal = CliRunner()
    assert "[off: its schedule has no date]" in terminal.invoke(cli, ["schedule", "list"]).output
    refused = terminal.invoke(cli, ["schedule", "enable", task["id"]])
    assert refused.exit_code == 2 and "would never run" in refused.output
    # It can still be renamed, and works again with a schedule that has dates.
    _ok(_call(server, "schedule.update", {"task_id": task["id"], "patch": {"name": "Cierre"}}))
    assert shown() == ("Cierre", False, None, "never_runs")
    patch = {"schedule": {"kind": "daily", "time": "08:30"}, "enabled": True}
    _ok(_call(server, "schedule.update", {"task_id": task["id"], "patch": patch}))
    assert shown()[1] is True and shown()[3] is None


def test_an_off_task_says_whether_it_was_paused_or_its_time_passed(server) -> None:
    paused = _ok(_call(server, "schedule.create", {"task": _task(enabled=False)}))["task"]
    assert (paused["enabled"], paused["off_reason"]) == (False, "paused")
    once = {"kind": "once", "after": {"minutes": 5}}
    task = _ok(_call(server, "schedule.create", {"task": _task(kind="reminder", schedule=once)}))[
        "task"
    ]
    clock = server._services.ctx.clock
    clock.advance(400)
    server._schedule.tick(clock.current)
    fired = next(t for t in _ok(_call(server, "schedule.list"))["tasks"] if t["id"] == task["id"])
    assert (fired["enabled"], fired["off_reason"]) == (False, "time_passed")


def test_an_interval_counts_from_its_planned_time_not_from_when_it_was_seen(server) -> None:
    """Every check comes some seconds late: a task «every 30 minutes» drifted with each one."""
    every = {"kind": "interval", "minutes": 30}
    task = _ok(_call(server, "schedule.create", {"task": _task(kind="reminder", schedule=every)}))[
        "task"
    ]
    planned = task["next_run_at"]
    for turn, late in enumerate((4, 1, 5, 3)):
        [run_id] = server._schedule.tick(planned + turn * 1800 + late)
        run = server._services.ctx.schedule_repo.run(run_id)
        assert run["scheduled_for"] == planned + turn * 1800
    assert server._services.schedules.get(task["id"])["next_run_at"] == planned + 4 * 1800


def test_after_a_long_gap_an_interval_runs_once_and_waits_for_its_next_time(server) -> None:
    every = {"kind": "interval", "minutes": 30}
    task = _ok(_call(server, "schedule.create", {"task": _task(kind="reminder", schedule=every)}))[
        "task"
    ]
    planned = task["next_run_at"]
    back = planned + 5 * 1800 + 60  # the machine slept through five of them
    assert len(server._schedule.tick(back)) == 1
    assert server._schedule.tick(back + 5) == []
    assert server._services.schedules.get(task["id"])["next_run_at"] == planned + 6 * 1800
    # Exactly on time, the next one is a whole interval away.
    assert len(server._schedule.tick(planned + 6 * 1800)) == 1
    assert server._services.schedules.get(task["id"])["next_run_at"] == planned + 7 * 1800


@pytest.mark.parametrize("change", ["removed", "rescheduled"])
def test_what_the_owner_does_to_a_task_as_it_fires_stays_done(server, monkeypatch, change) -> None:
    """Moving it to its next time wrote the whole task back as it was read."""
    task = _ok(_call(server, "schedule.create", {"task": _task(kind="reminder")}))["task"]
    schedules = server._services.schedules
    run = server._schedule._run
    noon = {"kind": "daily", "time": "12:00"}

    def at_that_moment(*args, **kwargs):
        run_id = run(*args, **kwargs)
        if change == "removed":
            schedules.delete(task["id"])
        else:
            schedules.update(task["id"], {"schedule": noon, "name": "Mediodía"})
        return run_id

    monkeypatch.setattr(server._schedule, "_run", at_that_moment)
    server._schedule.tick(_due(server, task["id"]))
    if change == "removed":
        assert schedules.list() == []
        return
    kept = schedules.get(task["id"])
    assert (kept["name"], kept["schedule"]) == ("Mediodía", noon)
    assert datetime.fromtimestamp(kept["next_run_at"]).strftime("%H:%M") == "12:00"


@pytest.mark.parametrize("meanwhile", ["fires", "fires for the last time", "is paused"])
def test_an_edit_puts_back_nothing_that_changed_while_it_was_checked(
    server, monkeypatch, meanwhile
) -> None:
    """It wrote the whole task as it had read it: one that had just fired fired again."""
    raw = _task(kind="reminder", schedule={"kind": "interval", "minutes": 30})
    if meanwhile == "fires for the last time":
        raw["schedule"] = {"kind": "once", "after": {"hours": 1}}
    task = _ok(_call(server, "schedule.create", {"task": raw}))["task"]
    schedules = server._services.schedules
    due = _due(server, task["id"])
    check = schedules._normalize

    def at_that_moment(*args):
        checked = check(*args)
        if meanwhile == "is paused":
            repo = server._services.ctx.schedule_repo
            repo.set_enabled(task["id"], False, due, paused_by="office")
        else:
            server._schedule.tick(due)
        return checked

    monkeypatch.setattr(schedules, "_normalize", at_that_moment)
    patch = {"task_id": task["id"], "patch": {"name": "Otro"}}
    renamed = _ok(_call(server, "schedule.update", patch))["task"]
    monkeypatch.undo()
    assert (renamed["name"], renamed["enabled"]) == ("Otro", meanwhile == "fires")
    assert renamed["paused_by"] == ("office" if meanwhile == "is paused" else None)
    server._schedule.tick(due + 5)
    ran = [run["status"] for run in schedules.runs(task["id"])]
    assert ran == ([] if meanwhile == "is paused" else ["completed"])


def test_in_an_hour_the_clock_repeats_a_cron_never_answers_a_time_that_passed(monkeypatch) -> None:
    """Asked in the second 01:20 it said the first 01:30, and ran at every check."""
    from rinari.schedule import rules

    # A zone without its machine: UTC-4 until `back`, then UTC-5 (01:00 comes twice).
    back = datetime(2026, 11, 1, 6, 0, tzinfo=UTC).timestamp()

    def local(epoch: float) -> datetime:
        hours, fold = (-4, 0) if epoch < back else (-5, int(epoch < back + 3600))
        return datetime.fromtimestamp(epoch + hours * 3600, UTC).replace(tzinfo=None, fold=fold)

    def epoch(moment: datetime) -> float:
        at = moment.replace(tzinfo=UTC, fold=0).timestamp()
        return at + 4 * 3600 if at + 4 * 3600 < back and not moment.fold else at + 5 * 3600

    monkeypatch.setattr(rules, "_local", local)
    monkeypatch.setattr(rules, "_epoch", epoch)
    second = back + 20 * 60
    assert local(second).strftime("%H:%M") == "01:20"
    due = next_run(parse_schedule({"kind": "cron", "expr": "*/15 * * * *"}), second)
    assert due is not None and due > second


@pytest.mark.parametrize(
    ("schedule", "gap_h"),
    [
        ({"kind": "interval", "minutes": 30}, 13),
        ({"kind": "daily", "time": "08:30"}, 75),
        ({"kind": "weekly", "days": [0, 3], "time": "08:30"}, 500),
        ({"kind": "cron", "expr": "0 9 1 * *"}, 2000),
        ({"kind": "cron", "expr": "* * * * *"}, 100),
        # Thousands of times, none in the last days: found without walking them all.
        ({"kind": "cron", "expr": "* * 1 * *"}, 700),
    ],
)
def test_how_late_a_task_is_counts_from_the_last_time_it_was_due(schedule, gap_h) -> None:
    parsed = parse_schedule(schedule)
    planned = next_run(parsed, 1_700_000_000.0)
    now = planned + gap_h * 3600 + 90
    walked = planned
    while (due := next_run(parsed, walked)) <= now:
        walked = due
    assert last_due(parsed, planned, now) == walked
    assert last_due(parsed, planned, planned + 3) == planned


def test_a_late_reminder_is_told_with_the_time_it_was_for(server) -> None:
    """After half a day off it was skipped in silence, and a one-time one ended off."""
    once = {"kind": "once", "after": {"minutes": 5}}
    task = _ok(
        _call(
            server,
            "schedule.create",
            {"task": _task(kind="reminder", schedule=once, prompt="Llamar a Ana")},
        )
    )["task"]
    due = task["next_run_at"]
    [run_id] = server._schedule.tick(due + 20 * 3600)
    run = server._services.ctx.schedule_repo.run(run_id)
    said = f"[{datetime.fromtimestamp(due):%Y-%m-%d %H:%M}] Llamar a Ana"
    assert (run["status"], run["summary"], run["problem"]) == ("completed", said, False)
    [told] = _events(server, {"schedule.run.completed"}, lambda seen: seen)
    assert told["payload"]["summary"] == said and told["payload"]["scheduled_for"] == due
    # Some seconds late is on time: every check comes a little after.
    daily = _ok(_call(server, "schedule.create", {"task": _task(kind="reminder", prompt="Agua")}))[
        "task"
    ]
    [run_id] = server._schedule.tick(daily["next_run_at"] + 4)
    assert server._services.ctx.schedule_repo.run(run_id)["summary"] == "Agua"


@pytest.mark.parametrize("kind", ["agent", "command", "tool", "flow"])
def test_work_too_late_to_run_is_skipped_and_told_as_a_problem(server, kind) -> None:
    what = {
        "agent": {},
        "command": {"command": {"command": "echo tarde"}},
        "tool": {"tool": {"server": "correo", "tool": "search"}},
        "flow": {"flow": {"team_id": "team_1", "flow_id": "flow_1"}},
    }[kind]
    once = {"kind": "once", "after": {"minutes": 5}}
    task = _ok(
        _call(
            server,
            "schedule.create",
            {"task": _task(kind=kind, schedule=once, notify="problems", **what)},
        )
    )["task"]
    [run_id] = server._schedule.tick(task["next_run_at"] + CATCH_UP_WINDOW_S + 60)
    run = server._services.ctx.schedule_repo.run(run_id)
    assert (run["status"], run["reason"], run["problem"]) == ("skipped", "missed", True)
    assert run["started_at"] is None
    [told] = _events(server, {"schedule.run.completed"}, lambda seen: seen)
    assert told["payload"]["problem"] is True and "quiet" not in told["payload"]
    assert told["payload"]["scheduled_for"] == task["next_run_at"]


def test_after_a_weekend_off_the_run_of_this_morning_still_runs(server, monkeypatch) -> None:
    """Judged by Friday's, Monday's was «too late» an hour after its time."""
    task = _ok(_call(server, "schedule.create", {"task": _task()}))["task"]
    started = []
    monkeypatch.setattr(
        server._schedule, "_run", lambda task, **how: started.append(how) or "run_x"
    )
    today = task["next_run_at"] + 3 * 86400
    server._schedule.tick(today + 3600)
    [how] = started
    assert (how["trigger"], how["scheduled_for"], how["late"]) == ("schedule", today, True)
    assert how["missed"] == 3  # the days before, that this one run stands for
    assert server._services.schedules.get(task["id"])["next_run_at"] == today + 86400


def test_methods_validate_and_run_now(server) -> None:
    bad = _call(server, "schedule.create", {"task": _task(schedule={"kind": "daily"})})
    assert bad["ok"] is False and bad["error"]["code"] == "INVALID_PARAMS"
    missing = _call(server, "schedule.get", {"task_id": "sch_nope"})
    assert missing["ok"] is False
    task = _ok(_call(server, "schedule.create", {"task": _task(kind="reminder")}))["task"]
    ran = _ok(_call(server, "schedule.run_now", {"task_id": task["id"]}))["run"]
    assert ran["trigger"] == "manual" and ran["status"] == "completed"
    # Running by hand does not move the schedule.
    assert server._services.schedules.get(task["id"])["next_run_at"] == task["next_run_at"]
    listed = _ok(_call(server, "schedule.list"))["tasks"]
    assert listed[0]["last_run"]["id"] == ran["id"]
    assert _ok(_call(server, "schedule.delete", {"task_id": task["id"]}))["deleted"] is True
    assert _ok(_call(server, "schedule.list"))["tasks"] == []


def test_the_owner_asking_creates_the_task_without_grants(services) -> None:
    from types import SimpleNamespace

    from rinari.schedule.tools import ScheduleToolHost, schedule_tools

    announced: list[dict] = []
    services.schedules.on_proposed = announced.append
    tool = schedule_tools(ScheduleToolHost(service=services.schedules, project_id=None))[0]
    owner = SimpleNamespace(session_id="ses_1", origin_kind="user")
    result = tool.handler(
        {**_task(), "grants": [{"capability": "shell.exec"}], "in_this_project": True}, owner
    )
    assert result.ok is True and result.data["status"] == "created"
    [task] = services.schedules.list()
    assert task["id"] == result.data["task_id"]
    # Asking is not granting: a run asks for what it needs.
    assert task["grants"] == []
    # The desktop learns of it by event, whole (tool results are clipped).
    [event] = announced
    assert event["created"] is True and event["task"]["id"] == task["id"]
    assert event["session_id"] == "ses_1"
    bad = tool.handler({**_task(), "schedule": {"kind": "daily", "time": "25:00"}}, owner)
    assert bad.ok is False and "HH:MM" in bad.error.message


def test_a_request_from_another_pane_goes_by_permissions(services) -> None:
    """Scheduling is a `state.write` like any other: the permissions of the
    session decide (read-only refuses it), not where the request came from."""
    from types import SimpleNamespace

    from rinari.schedule.tools import ScheduleToolHost, schedule_tools

    tool = schedule_tools(ScheduleToolHost(service=services.schedules, project_id=None))[0]
    result = tool.handler(_task(), SimpleNamespace(session_id="ses_2", origin_kind="peer"))
    assert result.ok is True and result.data["status"] == "created"
    assert len(services.schedules.list()) == 1
    assert tool.capabilities == ("state.write",)


def test_a_scheduled_run_does_not_schedule_more(services) -> None:
    from types import SimpleNamespace

    from rinari.schedule.tools import ScheduleToolHost, schedule_tools

    tool = schedule_tools(ScheduleToolHost(service=services.schedules, project_id=None))[0]
    result = tool.handler(_task(), SimpleNamespace(session_id="ses_2", origin_kind="schedule"))
    assert result.ok is False and "scheduled run" in result.error.message
    assert services.schedules.list() == []


# -- cron and «command» tasks (plan 0.4.0 #50) -------------------------------------------


def test_cron_expressions() -> None:
    weekdays = parse_schedule({"kind": "cron", "expr": "*/15  9-18 * * 1-5"})
    assert weekdays.to_dict() == {"kind": "cron", "expr": "*/15 9-18 * * 1-5"}
    # 2026-10-17 is a Saturday: next is Monday 09:00.
    assert next_run(weekdays, _epoch("2026-10-17T18:50")) == _epoch("2026-10-19T09:00")
    assert next_run(weekdays, _epoch("2026-10-19T09:07")) == _epoch("2026-10-19T09:15")
    monthly = parse_schedule({"kind": "cron", "expr": "0 8 1 * *"})
    assert next_run(monthly, _epoch("2026-10-19T09:07")) == _epoch("2026-11-01T08:00")
    # Day of month and weekday both given: either one matches (classic cron).
    either = parse_schedule({"kind": "cron", "expr": "30 6 13 * 5"})
    assert next_run(either, _epoch("2026-10-17T00:00")) == _epoch("2026-10-23T06:30")
    assert describe(weekdays) == "cron */15 9-18 * * 1-5"
    for bad in ("* * *", "61 * * * *", "* 25 * * *", "a b c d e", "*/0 * * * *"):
        with pytest.raises(ScheduleError):
            parse_schedule({"kind": "cron", "expr": bad})


def _command_task(command: str, **spec):
    return _task(
        name="Copia",
        kind="command",
        prompt="",
        command={"command": command, **spec},
    )


def _finished(server, run_id):
    events = _events(
        server,
        {"schedule.run.completed"},
        lambda seen: any(e["payload"]["run_id"] == run_id for e in seen),
    )
    return next(e for e in events if e["payload"]["run_id"] == run_id)["payload"]


def test_a_command_task_runs_without_the_model_and_keeps_its_output(server, tmp_path) -> None:
    import sys

    script = tmp_path / "backup.py"
    script.write_text("print('copiados 12 archivos')\n", encoding="utf-8")
    task = _ok(
        _call(
            server,
            "schedule.create",
            {"task": _command_task(f'"{sys.executable}" "{script}"', cwd=str(tmp_path))},
        )
    )["task"]
    assert task["command"]["on_result"] == "notify_failure"
    run = _ok(_call(server, "schedule.run_now", {"task_id": task["id"]}))["run"]
    payload = _finished(server, run["id"])
    assert payload["status"] == "completed"
    # It went well and only failures are told: the desktop stays quiet.
    assert payload["quiet"] is True
    stored = server._services.ctx.schedule_repo.run(run["id"])
    assert "copiados 12 archivos" in stored["summary"]
    assert stored["session_id"] is None


def test_rinari_proposes_a_command_and_the_owner_confirms_it(services) -> None:
    """M-7: the Tareas screen had «Comando», schedule.propose did not."""
    from types import SimpleNamespace

    from rinari.schedule.tools import ScheduleToolHost, schedule_tools

    announced: list[dict] = []
    services.schedules.on_proposed = announced.append
    tool = schedule_tools(ScheduleToolHost(service=services.schedules, project_id=None))[0]
    owner = SimpleNamespace(session_id="ses_1", origin_kind="user")
    result = tool.handler(_command_task("echo copia"), owner)
    assert result.ok is True and result.data["status"] == "proposed"
    assert services.schedules.list() == []  # nothing runs until the owner confirms
    [event] = announced
    assert event["created"] is False and event["proposal"]["command"]["command"] == "echo copia"
    # The owner's form shows the command, not its variables: none is proposed unseen.
    hidden = tool.handler(_command_task("git push", env={"GIT_SSH_COMMAND": "x"}), owner)
    assert hidden.ok is False and "env is not shown" in hidden.error.message
    assert len(announced) == 1
    agent = schedule_tools(
        ScheduleToolHost(service=services.schedules, project_id=None, agent_id="agt_1")
    )[0]
    refused = agent.handler(_command_task("echo copia"), owner)
    assert refused.ok is False and "owner's to confirm" in refused.error.message


def test_a_command_rinari_never_runs_is_refused_at_its_run(server, tmp_path) -> None:
    import sys

    # On the catastrophic list («formats a disk») yet harmless if it ever ran: it prints.
    command = f'"{sys.executable}" -c "print(\'mkfs.ext4 nada\')"'
    task = _ok(
        _call(server, "schedule.create", {"task": _command_task(command, cwd=str(tmp_path))})
    )["task"]
    run = _ok(_call(server, "schedule.run_now", {"task_id": task["id"]}))["run"]
    payload = _finished(server, run["id"])
    assert payload["status"] == "failed" and payload["reason"].startswith("Not run:")
    assert "formats a disk" in payload["reason"]


def test_a_failing_command_is_told(server, tmp_path) -> None:
    import sys

    task = _ok(
        _call(
            server,
            "schedule.create",
            {"task": _command_task(f'"{sys.executable}" -c "raise SystemExit(3)"')},
        )
    )["task"]
    run = _ok(_call(server, "schedule.run_now", {"task_id": task["id"]}))["run"]
    payload = _finished(server, run["id"])
    assert payload["status"] == "failed" and "quiet" not in payload
    assert payload["reason"] == "exit code 3"


def test_on_result_agent_hands_the_output_to_a_turn(server, tmp_path, monkeypatch) -> None:
    import sys

    seen: list[ModelRequest] = []

    class Reviewer:
        def capabilities(self):
            return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

        def invoke(self, request):
            seen.append(request)
            return ModelResponse(content="Todo bien.", stop_reason=StopReason.END_TURN)

    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, record: Reviewer())
    task = _ok(
        _call(
            server,
            "schedule.create",
            {
                "task": {
                    **_command_task(f'"{sys.executable}" -c "print(42)"', on_result="agent"),
                    "prompt": "¿Salió bien?",
                }
            },
        )
    )["task"]
    run = _ok(_call(server, "schedule.run_now", {"task_id": task["id"]}))["run"]
    payload = _finished(server, run["id"])
    assert payload["status"] == "completed" and payload.get("session_id")
    text = "\n".join(str(m.content) for m in seen[0].messages)
    assert "¿Salió bien?" in text and "exit code 0" in text and "42" in text


@pytest.mark.parametrize("status", ["running", "needs_you"])
def test_a_run_cut_by_a_restart_is_told_once(server, status) -> None:
    """It ended failed in its history and nobody heard of it."""
    task = _ok(_call(server, "schedule.create", {"task": _task(notify="problems")}))["task"]
    repo = server._services.ctx.schedule_repo
    repo.save_run("run_cut", task_id=task["id"], status=status, scheduled_for=5.0, started_at=5.0)
    now = server._services.ctx.clock.now()

    def restart() -> list[dict]:
        server._schedule._recovered = False
        assert server._schedule.tick(now) == []
        ended = [e for e in server.drain_events() if e["event"] == "schedule.run.completed"]
        return [e["payload"] for e in ended]

    [told] = restart()
    assert (told["run_id"], told["status"]) == ("run_cut", "failed")
    assert told["reason"] == "engine_restarted" and told["problem"] is True
    assert told["notify"] == "problems" and "quiet" not in told
    run = repo.run("run_cut")
    assert (run["status"], run["reason"], run["problem"]) == ("failed", "engine_restarted", True)
    assert restart() == []


def test_a_run_started_before_the_first_check_is_not_taken_for_a_cut_one(server, tmp_path) -> None:
    import sys

    hold = tmp_path / "sigue"
    script = tmp_path / "espera.py"
    script.write_text(
        "import pathlib, time\n"
        f"while not pathlib.Path({str(hold)!r}).exists():\n    time.sleep(0.02)\n",
        encoding="utf-8",
    )
    task = _ok(
        _call(
            server,
            "schedule.create",
            {"task": _command_task(f'"{sys.executable}" "{script}"', cwd=str(tmp_path))},
        )
    )["task"]
    run = _ok(_call(server, "schedule.run_now", {"task_id": task["id"]}))["run"]
    try:
        server._schedule.tick(server._services.ctx.clock.now())
        assert server._services.ctx.schedule_repo.run(run["id"])["status"] == "running"
    finally:
        hold.write_text("", encoding="utf-8")
    assert _finished(server, run["id"])["status"] == "completed"


def test_a_run_that_ends_while_it_is_still_being_started_stays_ended(server, monkeypatch) -> None:
    """A turn that fails as it starts ends its run on its own thread, while the one that
    started it writes where it runs: that wrote the end over, and its task never ran again."""
    repo = server._services.ctx.schedule_repo
    repo.save_run("run_1", task_id="sch_1", status="running")
    ends = threading.Thread(target=repo.save_run, args=("run_1",), kwargs={"status": "failed"})
    read, me = repo._db.query_one, threading.current_thread()

    def between(sql, params=()):
        row = read(sql, params)
        if threading.current_thread() is me and ends.ident is None:
            ends.start()
            ends.join(0.3)
        return row

    monkeypatch.setattr(repo._db, "query_one", between)
    repo.save_run("run_1", session_id="ses_1", turn_id="turn_1")
    ends.join(5)
    run = repo.run("run_1")
    assert (run["status"], run["session_id"], run["turn_id"]) == ("failed", "ses_1", "turn_1")


def test_command_tasks_are_validated(server) -> None:
    bad = _call(server, "schedule.create", {"task": _command_task("")})
    assert bad["ok"] is False
    bad = _call(server, "schedule.create", {"task": _command_task("echo", on_result="sms")})
    assert bad["ok"] is False
    bad = _call(server, "schedule.create", {"task": _command_task("echo", timeout_s=99999)})
    assert bad["ok"] is False


def test_an_interval_may_be_seconds_with_no_minimum_but_the_scheduler_tick() -> None:
    """The owner asked a team for 30 s cycles and the scheduler refused anything
    under 5 minutes, a floor nobody had decided (22-oct)."""
    every_30s = parse_schedule({"kind": "interval", "seconds": 30})
    assert next_run(every_30s, 1000.0) == 1030.0
    assert every_30s.to_dict() == {"kind": "interval", "seconds": 30}
    every_minute = parse_schedule({"kind": "interval", "minutes": 1})
    assert next_run(every_minute, 1000.0) == 1060.0
    # Whole minutes keep the form every client already reads.
    assert parse_schedule({"kind": "interval", "seconds": 120}).to_dict() == {
        "kind": "interval",
        "minutes": 2,
    }
