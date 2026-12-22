"""A team's routines: asked for again, and switched on when the setup ends."""

# ruff: noqa: F811

from __future__ import annotations

from datetime import datetime

from tests.unit.test_agency_team_builder import _plan, _with_pieces
from tests.unit.test_agency_team_work import _studio
from tests.unit.test_agency_teams import (  # noqa: F401  (fixtures)
    _call,
    _no_background_board,
    _ok,
    _post,
    _tools,
    server,
    services,
    turns,
)


def _once(hours: int) -> dict:
    return {"kind": "once", "after": {"hours": hours}}


def _at(server, moment: float) -> None:
    services = server._services
    for clock in (services.ctx.clock, server._teams._clock, services.schedules._clock):
        object.__setattr__(clock, "now", lambda: moment)


def test_a_one_time_routine_asked_for_again_is_on(server, turns) -> None:
    team = _ok(_call(server, "agency.team.apply", {"plan": _plan()}))["team"]
    params = {
        "team_id": team["id"],
        "agent_id": team["posts"][0]["agent_id"],
        "name": "Report",
        "prompt": "Write the report",
    }

    def ask(hours: int) -> dict:
        routine = {**params, "schedule": _once(hours)}
        return _ok(_call(server, "agency.routine.create", routine))["routine"]

    first = ask(1)
    schedules = server._services.schedules
    schedules.advance(schedules.get(first["id"]), first["next_run_at"])
    assert schedules.get(first["id"])["enabled"] is False

    again = ask(2)
    assert again["id"] == first["id"] and again["enabled"] is True

    # The owner's own pause stays theirs.
    schedules.update(first["id"], {"enabled": False})
    assert ask(3)["enabled"] is False


def test_a_routine_held_for_the_setup_counts_from_when_it_is_switched_on(server, turns) -> None:
    result = _ok(_call(server, "agency.team.apply", {"plan": _with_pieces()}))
    team = result["team"]
    [routine] = _ok(_call(server, "agency.routine.list", {"team_id": team["id"]}))["routines"]
    schedules = server._services.schedules
    later = schedules._repo.get(routine["id"])["next_run_at"] + 3 * 86400 + 20 * 3600
    _at(server, later)

    for piece in result["setup"]:
        params = {"team_id": team["id"], "item_id": piece["id"], "action": "manual"}
        _ok(_call(server, "agency.team.setup.resolve", params))

    task = schedules.get(routine["id"])
    assert task["enabled"] and task["next_run_at"] > later


def test_a_one_time_routine_whose_time_came_during_the_setup_is_not_lost(server, turns) -> None:
    plan = _with_pieces()
    at = datetime.fromtimestamp(server._services.ctx.clock.now() + 3600).isoformat()
    plan["routines"][0]["schedule"] = {"kind": "once", "at": at}
    result = _ok(_call(server, "agency.team.apply", {"plan": plan}))
    team = result["team"]
    [routine] = _ok(_call(server, "agency.routine.list", {"team_id": team["id"]}))["routines"]
    schedules = server._services.schedules
    planned = schedules._repo.get(routine["id"])["next_run_at"]
    _at(server, planned + 3600)

    for piece in result["setup"]:
        params = {"team_id": team["id"], "item_id": piece["id"], "action": "manual"}
        _ok(_call(server, "agency.team.setup.resolve", params))

    # As if the app had been closed at its time: it runs now, late.
    assert schedules.get(routine["id"])["enabled"] is True
    [run_id] = server._schedule.tick(planned + 3600)
    assert schedules._repo.run(run_id)["scheduled_for"] == planned


def test_an_agent_is_not_told_that_a_paused_routine_is_active(server) -> None:
    team, writer, _image, _video = _studio(server)
    tools = _tools(server, _post(team, writer))
    args = {"name": "Render", "schedule": {"kind": "interval", "minutes": 5}, "prompt": "Render"}
    first = tools["team.routine.create"].handler(args, None)
    assert first.data["note"].startswith("Active.")
    [routine] = _ok(_call(server, "agency.routine.list", {"team_id": team["id"]}))["routines"]
    server._services.schedules.update(routine["id"], {"enabled": False})

    again = tools["team.routine.create"].handler(args, None)
    assert again.ok and "paused" in again.data["note"]
