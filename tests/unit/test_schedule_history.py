"""The history of a scheduled task stays short without losing what the owner has to know,
and says in numbers how its runs go (0.4.6)."""

# The fixtures are imported from test_schedule_deliveries, so pytest sees them as arguments.
# ruff: noqa: F811

from __future__ import annotations

import json
import threading

import pytest
from typer.testing import CliRunner

from rinari.cli import agent_runtime
from rinari.cli.main import app as cli
from rinari.policy.approvals import ApprovalRequest
from rinari.schedule.rules import parse_schedule, times_before
from rinari.storage.repositories import schedules as history
from tests.unit.test_schedule_deliveries import (  # noqa: F401  (fixtures)
    NO_ANSWER,
    REFUSED,
    TO_CHAT,
    _agent,
    _call,
    _digest,
    _no_background_board,
    _ok,
    _ran,
    _retry,
    _team,
    _told,
    connector,
    server,
    services,
)
from tests.unit.test_schedule_here import FakeModel, _wait
from tests.unit.test_scheduled_tasks import _epoch, _task

EVERY_MINUTE = {"kind": "interval", "minutes": 1}


def _created(server, **overrides):
    return _ok(_call(server, "schedule.create", {"task": _task(**overrides)}))["task"]


def _found(server, task):
    return _ok(_call(server, "schedule.get", {"task_id": task["id"]}))


def _due(server, task):
    return server._services.schedules.get(task["id"])["next_run_at"]


def _repo(server):
    return server._services.ctx.schedule_repo


def _ended(server, run_id):
    _wait(lambda: _repo(server).run(run_id)["finished_at"] is not None)
    return _repo(server).run(run_id)


def _completed(frame):
    return frame.get("event") == "schedule.run.completed"


def _row(server, task, run_id, status="completed", **fields):
    result = fields.pop("result", None)
    _repo(server).save_run(
        run_id,
        task_id=task["id"],
        status=status,
        **{"started_at": 1.0, "finished_at": 2.0, "record": {}, **fields},
    )
    if result:
        _repo(server).keep_result(run_id, task["id"], result, cut=False)


def _sent(server, task, run_id, **fields):
    office = ("office:team_1", {"kind": "office", "team_id": "team_1"})
    _repo(server).hand_over(run_id, task["id"], record={}, targets=[office], at=2.0)
    _repo(server).save_delivery(run_id, office[0], **fields)


def _kept(server, task):
    return {run["id"] for run in _repo(server).runs(task["id"], limit=200)}


# -- one row for the same skip -------------------------------------------------------


def test_the_same_skip_again_is_one_run_that_says_how_many(server) -> None:
    """Every few seconds, it filled the history and hid what had happened."""
    task = _created(server, schedule=EVERY_MINUTE)
    _repo(server).save_run("run_asks", task_id=task["id"], status="needs_you", started_at=1.0)
    server._schedule._recovered = True
    first, told = _due(server, task), []
    for _ in range(22):
        told += server._schedule.tick(_due(server, task))
    runs = _found(server, task)["runs"]
    assert [run["id"] for run in runs] == [told[-1], "run_asks"]
    skip = runs[0]
    assert (skip["reason"], skip["times"]) == ("previous_run_active", 22)
    assert (skip["since"], skip["scheduled_for"]) == (first, first + 21 * 60)
    # Each was told as it happened, and the last one is the run there is to ask for.
    names = [frame["payload"]["run_id"] for frame in server.drain_events() if _completed(frame)]
    assert names == told and len(set(told)) == 22
    shown = CliRunner().invoke(cli, ["schedule", "runs", task["id"]]).output
    assert "previous_run_active (22 times since " in shown


def test_only_the_same_skip_of_its_own_checks_is_told_as_one(server, connector) -> None:
    tool = {
        "server": "mail",
        "tool": "search",
        "on_result": "notify",
        "only_if_contains": "factura",
    }
    task = _digest(server, tool=tool)

    def checks(found, by_hand=False):
        connector.found = found
        if by_hand:
            return _ran(server, task)
        [run_id] = server._schedule.tick(_due(server, task))
        return _ended(server, run_id)

    for _ in range(3):
        checks("")
    for _ in range(2):  # the owner asked for each of these
        checks("", by_hand=True)
    for found in ("", "Hola", "Hola", "Factura 42", "Hola"):
        checks(found)
    runs = _found(server, task)["runs"]
    assert [(run["reason"] or run["status"], run["trigger"], run["times"]) for run in runs] == [
        ("condition not met", "schedule", 1),
        ("completed", "schedule", 1),
        ("condition not met", "schedule", 2),
        ("nothing new", "schedule", 1),
        ("nothing new", "manual", 1),
        ("nothing new", "manual", 1),
        ("nothing new", "schedule", 3),
    ]


# -- the times nothing was open for --------------------------------------------------


def test_the_times_a_gap_missed_are_counted_and_no_further_than_a_thousand() -> None:
    def counted(schedule, first, until):
        return times_before(parse_schedule(schedule), _epoch(first), _epoch(until))

    daily = {"kind": "daily", "time": "08:30"}
    assert counted(daily, "2026-09-24T08:30", "2026-09-24T08:30") == 0
    assert counted(daily, "2026-09-24T08:30", "2026-09-28T08:30") == 4
    half = {"kind": "interval", "minutes": 30}
    assert counted(half, "2026-09-24T08:00", "2026-09-24T16:00") == 16
    for busy in ({"kind": "interval", "seconds": 5}, {"kind": "cron", "expr": "* * * * *"}):
        assert counted(busy, "2026-09-01T00:00", "2026-09-28T00:00") == 1000


def test_a_run_after_a_gap_says_how_many_of_its_times_had_passed(server) -> None:
    """Off all night, one run in the morning looked like nothing had been missed."""
    task = _created(server, kind="reminder", schedule={"kind": "interval", "minutes": 30})
    planned = task["next_run_at"]
    server.drain_events()
    [run_id] = server._schedule.tick(planned + 8 * 3600 + 5)
    [run] = _found(server, task)["runs"]
    assert (run["id"], run["status"]) == (run_id, "completed")
    assert (run["missed"], run["since"]) == (16, planned)
    [told] = [frame["payload"] for frame in server.drain_events() if _completed(frame)]
    assert told["missed"] == 16
    # In time, there is nothing to say.
    [run_id] = server._schedule.tick(_due(server, task))
    run = _repo(server).run(run_id)
    assert (run["missed"], run["since"]) == (0, None)
    [told] = [frame["payload"] for frame in server.drain_events() if _completed(frame)]
    assert "missed" not in told


def test_work_that_came_too_late_counts_itself_and_each_time_is_told(server) -> None:
    task = _created(server, schedule={"kind": "daily", "time": "08:30"})
    planned = task["next_run_at"]
    server._schedule.tick(planned + 3 * 86400 - 3600)
    server._schedule.tick(_due(server, task) + 13 * 3600)
    runs = _found(server, task)["runs"]
    # Something that did not happen is never folded into another: each is a problem.
    assert [(run["reason"], run["missed"], run["times"]) for run in runs] == [
        ("missed", 1, 1),
        ("missed", 3, 1),
    ]
    assert [run["since"] for run in runs] == [None, planned]
    assert all(run["problem"] and run["unseen"] for run in runs)


# -- what the owner has not seen -----------------------------------------------------


def test_a_problem_is_unseen_until_a_client_says_that_the_owner_saw_it(server, connector) -> None:
    task = _digest(server)
    for _ in range(2):
        connector.fails = [REFUSED]
        _ran(server, task)
    good = _ran(server, task)[1]
    found = _found(server, task)
    assert [run["unseen"] for run in found["runs"]] == [False, True, True]
    # A client that keeps itself up to date asks for them all the time.
    assert _found(server, task)["task"]["unseen_problems"] == 2
    server.drain_events()

    def seen(**which):
        shown = _ok(_call(server, "schedule.seen", which))["task"]["unseen_problems"]
        changes = [f["payload"] for f in server.drain_events() if f["event"] == "schedule.changed"]
        return shown, [change["change"] for change in changes]

    assert seen(run_id=found["runs"][1]["id"]) == (1, ["seen"])
    assert seen(run_id=good["id"]) == (1, [])
    assert seen(task_id=task["id"]) == (0, ["seen"])
    assert seen(task_id=task["id"]) == (0, [])
    # Nothing else of them changed: they are problems all the same.
    assert [run["problem"] for run in _found(server, task)["runs"]] == [False, True, True]
    for wrong in ({}, {"task_id": "sch_nope"}, {"run_id": "run_nope"}):
        assert _call(server, "schedule.seen", wrong)["ok"] is False


def test_what_the_owner_says_of_a_run_is_of_one_they_have_seen(server, connector) -> None:
    ana = _agent(server, "Ana", connectors=["mail", "chat"])
    team = _team(server, "Mesa", [ana, _agent(server, "Beto")])
    task = _digest(server, agent_id=ana["id"], deliver_to={"kind": "office", "team": "Mesa"})
    _ok(_call(server, "agency.team.leave", {"team_id": team["id"], "agent_id": ana["id"]}))
    connector.fails = [NO_ANSWER]
    _, run = _ran(server, task)
    assert run["unseen"] is True
    arrived = {"run_id": run["id"], "destination": TO_CHAT}
    run = _ok(_call(server, "schedule.delivery.confirm", arrived))["run"]
    # It is not in the office either, and they were looking at it.
    assert [sent["status"] for sent in run["deliveries"]] == ["delivered", "failed"]
    assert (run["problem"], run["unseen"]) == (True, False)
    server.drain_events()
    # Sent there again and lost again is news.
    _, run = _retry(server, run["id"])
    assert (run["problem"], run["unseen"]) == (True, True)


# -- what stays ------------------------------------------------------------------------


def test_the_history_is_bounded_and_keeps_what_may_still_be_needed(server, monkeypatch) -> None:
    """A task every few seconds kept every run it ever made, with all that each one said."""
    monkeypatch.setattr(history, "KEEP_RUNS", 3)
    task = _created(server, kind="reminder", schedule=EVERY_MINUTE)
    other = _created(server, kind="reminder", name="Otra")
    _row(server, other, "run_other", result="De otra tarea")
    _row(server, task, "run_asks", "needs_you", finished_at=None)
    _row(server, task, "run_unseen", "failed", problem=True, result="Por qué falló")
    _row(server, task, "run_seen", "failed", problem=True, unseen=False, result="Ya visto")
    _row(server, task, "run_before", "failed", problem=True)
    db = server._services.ctx.db
    db.execute("UPDATE scheduled_runs SET unseen = NULL WHERE id = 'run_before'")
    for run_id, state in (("run_going", "pending"), ("run_there", "delivered")):
        _row(server, task, run_id, "cancelled", result="Informe entero")
        _sent(server, task, run_id, status=state)
    _row(server, task, "run_good", summary="Precio 2400")
    _row(server, task, "run_last", "cancelled", started_at=2.0)
    for index in range(20):
        # Never the same reason twice in a row, so each is a run.
        reason = ("nothing new", "condition not met")[index % 2]
        _row(server, task, f"run_{index}", "skipped", reason=reason, started_at=3.0)
    server._schedule._recovered = True  # what is in progress or on its way stays so

    # The end of any of its runs is when a task's history is looked at.
    [skip] = server._schedule.tick(_due(server, task))
    kept = {"run_asks", "run_unseen", "run_going", "run_good", "run_last", "run_18", "run_19"}
    # From before 0.4.6: whether it was seen is not known, and is not said.
    assert _kept(server, task) == {skip, "run_before", *kept}
    assert _found(server, task)["task"]["unseen_problems"] == 1
    # What stays has what it made and where it went, and what is gone left nothing behind.
    results = {row["run_id"] for row in db.query("SELECT run_id FROM scheduled_results")}
    assert results == {"run_other", "run_unseen", "run_going"}
    sent = [row["run_id"] for row in db.query("SELECT run_id FROM scheduled_deliveries")]
    assert sent == ["run_going"]
    # The old ones that are left are not what its numbers are of: they went wrong.
    stats = _found(server, task)["stats"]
    assert (stats["failed"], stats["overlaps"], stats["skipped_other"]) == (0, 1, 2)
    assert stats["deliveries"]["pending"] == 1

    # Once each is over, or seen, it goes like the rest.
    _ok(_call(server, "schedule.seen", {"task_id": task["id"]}))
    _repo(server).save_delivery("run_going", "office:team_1", status="delivered")
    _repo(server).save_run("run_asks", status="cancelled", finished_at=4.0)
    [last] = server._schedule.tick(_due(server, task))
    assert _kept(server, task) == {last, skip, "run_19", "run_good"}
    assert _repo(server).run("run_other") is not None


def test_a_task_goes_on_from_its_last_good_run_however_many_failed_since(
    server, monkeypatch
) -> None:
    monkeypatch.setattr(history, "KEEP_RUNS", 3)
    fake = FakeModel(["Sigue igual."])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, record: fake)
    task = _created(server, schedule=EVERY_MINUTE, use_last_result=True)
    _row(server, task, "run_good", summary="Precio 2400")
    for index in range(10):
        _row(server, task, f"run_{index}", "failed", problem=True, unseen=False)
    _row(server, task, "run_asks", "needs_you", finished_at=None)
    server._schedule._recovered = True
    server._schedule.tick(_due(server, task))
    assert len(_kept(server, task)) == 4  # the last three, and the good one
    _repo(server).save_run("run_asks", status="cancelled", finished_at=4.0)
    [run_id] = server._schedule.tick(_due(server, task))
    assert _ended(server, run_id)["status"] == "completed"
    asked = "\n".join(message.content or "" for message in fake.requests[0].messages)
    assert "Precio 2400" in asked


def test_the_runs_that_count_for_the_limit_of_a_day_stay_that_day(
    server, connector, monkeypatch
) -> None:
    monkeypatch.setattr(history, "KEEP_RUNS", 1)
    monkeypatch.setattr(history, "GOOD_RUNS", 1)
    tool = {"server": "mail", "tool": "search", "on_result": "notify", "max_per_day": 3}
    task = _digest(server, tool=tool)
    ended = []
    for _ in range(5):
        [run_id] = server._schedule.tick(_due(server, task))
        run = _ended(server, run_id)
        ended.append((run["status"], run["reason"]))
    assert ended == [("completed", None)] * 3 + [("skipped", "daily limit reached")] * 2


def test_what_a_run_said_goes_with_the_conversation_it_said_it_in(server, monkeypatch) -> None:
    long = " ".join(["Largo."] * 200)  # more than its row keeps
    fake = FakeModel([long, long])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, record: fake)
    task = _created(server)
    runs = [_ran(server, task)[1] for _ in range(2)]

    def whole(run):
        return _ok(_call(server, "schedule.run.get", {"run_id": run["id"]}))["result"]

    assert [whole(run)["text"] for run in runs] == [long, long]
    server._services.sessions.delete(runs[0]["session_id"])
    server._schedule.tick(1.0)
    assert whole(runs[0]) is None and whole(runs[1]) is not None


def test_a_conversation_whose_run_is_no_longer_kept_still_says_its_task(
    server, monkeypatch
) -> None:
    fake = FakeModel(["Hecho."])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, record: fake)
    task = _created(server)
    _, run = _ran(server, task)
    _repo(server)._drop([run["id"]])
    # The owner goes on there and answers «allow for this task».
    asked = {"session_id": run["session_id"], "capability": "shell.exec", "target": "git status"}
    allowed = _ok(_call(server, "schedule.grant", asked))["task"]
    assert allowed["id"] == task["id"]
    assert ("shell.exec", "git status") in {
        (g["capability"], g["target"]) for g in allowed["grants"]
    }
    own = _ok(_call(server, "session.create", {}))["session"]["id"]
    refused = _call(server, "schedule.grant", {**asked, "session_id": own})
    assert refused["error"]["message"] == f"Session {own} is not a scheduled run."


def test_the_history_is_read_in_pages_to_its_end(server) -> None:
    task = _created(server)
    for index in range(7):
        # Two at the same moment, and one that has not begun: neither is lost between pages.
        started = None if index == 6 else float(index // 2)
        _row(server, task, f"run_{index}", started_at=started, finished_at=None)
    seen, cursor = [], None
    for size in (3, 3, 1):
        params = {"task_id": task["id"], "limit": 3, "cursor": cursor}
        page = _ok(_call(server, "schedule.runs", params))
        assert len(page["runs"]) == size
        seen += [run["id"] for run in page["runs"]]
        cursor = page["next_cursor"]
        # The one a page ended at may be gone by the time the next is asked for.
        _repo(server)._drop([seen[-1]])
    assert seen == [f"run_{index}" for index in (6, 5, 4, 3, 2, 1, 0)] and cursor is None
    for wrong in ("nope", "bm9wZQ==", 7):
        refused = _call(server, "schedule.runs", {"task_id": task["id"], "cursor": wrong})
        assert refused["error"]["code"] == "INVALID_PARAMS"


# -- in numbers ------------------------------------------------------------------------


def test_a_run_counts_how_often_and_how_long_it_waited_for_a_permission(
    server, monkeypatch
) -> None:
    gate = threading.Event()
    fake = FakeModel(["Hecho."], gate=gate)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, record: fake)
    task = _created(server)
    run_id = _ok(_call(server, "schedule.run_now", {"task_id": task["id"]}))["run"]["id"]
    session_id = _repo(server).run(run_id)["session_id"]

    def asks(target):
        request = ApprovalRequest(
            capability="shell.exec", description="run it", target=target, session_id=session_id
        )
        thread = threading.Thread(
            target=lambda: server.turns._answer_approval(request), daemon=True
        )
        thread.start()
        return _told(server, "schedule.run.needs_you", run_id)["approval_id"], thread

    def answered(approval_id, thread):
        params = {"approval_id": approval_id, "decision": "allow_once"}
        _ok(_call(server, "approval.resolve", params))
        thread.join(timeout=10)

    # Two at once are one wait; a third, later, is another.
    first, second = asks("a.ps1"), asks("b.ps1")
    assert _repo(server).run(run_id)["waits"] == 1
    answered(*first)
    one_left = _repo(server).run(run_id)
    assert (one_left["status"], one_left["waited_s"]) == ("needs_you", 0)
    answered(*second)
    once = _repo(server).run(run_id)
    assert once["status"] == "running" and once["waited_s"] > 0
    answered(*asks("c.ps1"))
    gate.set()
    run = _ended(server, run_id)
    assert run["waits"] == 2 and run["waited_s"] > once["waited_s"]
    stats = _found(server, task)["stats"]
    assert (stats["waits"], stats["waited_s"]) == (2, round(run["waited_s"], 1))


def test_how_a_tasks_runs_go_is_said_in_numbers_and_nothing_else(server) -> None:
    task = _created(server, name="Nómina de Ana", prompt="Paga a Ana")
    nothing = _found(server, task)["stats"]
    assert nothing["since"] is None and nothing["delay_avg_s"] is None and nothing["missed"] == 0
    _row(server, task, "run_1", scheduled_for=100.0, started_at=104.0, finished_at=164.0)
    _row(
        server,
        task,
        "run_2",
        "failed",
        scheduled_for=1000.0,
        started_at=1010.0,
        finished_at=1030.0,
        summary="Ana gana 2400",
        missed=3,
        since=200.0,
    )
    _row(server, task, "run_3", trigger="manual", started_at=5000.0, finished_at=5001.0)
    overlap = {"reason": "previous_run_active", "scheduled_for": 1500.0, "started_at": None}
    _row(server, task, "run_4", "skipped", times=7, **overlap)
    _row(server, task, "run_5", "skipped", reason="nothing new", times=30, started_at=6000.0)
    _row(server, task, "run_6", "skipped", reason="missed", missed=5, started_at=None, since=50.0)
    _row(server, task, "run_7", "needs_you", started_at=7000.0, finished_at=None)
    _sent(server, task, "run_1", status="delivered", attempts=2)
    _sent(server, task, "run_2", status="pending", attempts=1)
    stats = _found(server, task)["stats"]
    assert stats == {
        "since": 50.0,
        **{"completed": 2, "failed": 1, "blocked": 0, "cancelled": 0},
        **{"missed": 8, "overlaps": 7, "skipped_other": 30},
        **{"waits": 0, "waited_s": 0.0},
        # One started by hand has no time to be late for.
        **{"delay_avg_s": 7.0, "delay_max_s": 10.0},
        **{"duration_avg_s": 27.0, "duration_max_s": 60.0},
        "deliveries": {"pending": 1, "delivered": 1, "failed": 0, "unknown": 0, "repeated": 1},
    }
    # The same for every task, by its id: no name, prompt or result.
    _created(server, name="Otra")
    told = CliRunner().invoke(cli, ["--json", "metrics", "schedules"]).output
    data = json.loads(told)["data"]
    each = {row["id"]: row for row in data["tasks"]}
    assert len(each) == 2
    for found in (each[task["id"]], data):
        assert {key: found[key] for key in stats} == stats
    plain = CliRunner().invoke(cli, ["metrics", "schedules"]).output
    assert "missed=8  overlaps=7" in plain
    for text in (told, plain):
        assert "Ana" not in text and "2400" not in text


@pytest.mark.parametrize("cut", [True, False])
def test_a_wait_that_ends_with_its_turn_is_counted_whole(server, monkeypatch, cut) -> None:
    """Cancelled while it asked, the wait was over too; cut by a restart, how long it had
    been is not known."""
    gate = threading.Event()
    fake = FakeModel(["Hecho."], gate=gate)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, record: fake)
    task = _created(server)
    run_id = _ok(_call(server, "schedule.run_now", {"task_id": task["id"]}))["run"]["id"]
    run = _repo(server).run(run_id)
    asked = {"session_id": run["session_id"], "approval_id": "apr_1", "capability": "shell.exec"}
    server._schedule._observe({"event": "approval.requested", "payload": asked})
    if cut:
        server._schedule._live.clear()
        server._schedule._recover(9e9)
    else:
        _ok(_call(server, "session.turn.cancel", {"session_id": run["session_id"]}))
    done = _ended(server, run_id)
    gate.set()
    assert (done["status"], done["waits"]) == ("failed" if cut else "cancelled", 1)
    assert (done["waited_s"] == 0) is cut
