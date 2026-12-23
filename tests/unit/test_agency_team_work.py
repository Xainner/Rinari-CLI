"""Rinari Agency replan (22-oct), phases 2 to 4: how a team works on its own.

The team's manual reaches every post; routines are its agents' rules in their
posts; flows hand work on step by step with the approval each step names; the
overview shows the team in one call.
"""

# The fixtures are imported from test_agency_teams, so pytest sees them as arguments.
# ruff: noqa: F811

from __future__ import annotations

from tests.unit.test_agency_teams import (  # noqa: F401  (fixtures)
    _agent,
    _call,
    _finish,
    _invoked,
    _no_background_board,
    _ok,
    _post,
    _team,
    _tools,
    server,
    services,
    turns,
)

EVERY_MINUTE = {"kind": "interval", "minutes": 1}


def _studio(server):
    writer, image, video = (_agent(server, name) for name in ("Writer", "Image", "Video"))
    team = _team(server, "Estudio", [writer, image, video], chief_agent_id=writer["id"])
    return team, writer, image, video


def _place(server, team, agent) -> str:
    from rinari.cli.agent_runtime import _agency_place

    services = server._services
    record = services.sessions.show(_post(team, agent))
    return "\n".join(_agency_place(services, record, services.ctx.agency_repo.get(agent["id"])))


def _office(server, team):
    return _ok(_call(server, "agency.office.list", {"team_id": team["id"]}))["messages"]


def _errands(server, team, run_id):
    return [
        item
        for item in server._services.ctx.team_repo.errands(team["id"])
        if item.get("production_run_id") == run_id
    ]


# -- the manual (phase 2) ------------------------------------------------------------------


def test_the_manual_reaches_every_post_and_the_chief_keeps_the_team_set_up(server) -> None:
    team, writer, image, _video = _studio(server)
    manual = "Cada mañana Image revisa las noticias; los guiones pasan por Writer."
    _ok(_call(server, "agency.team.update", {"team_id": team["id"], "patch": {"manual": manual}}))
    assert server._services.ctx.team_repo.get(team["id"])["manual"] == manual
    chief, member = _place(server, team, writer), _place(server, team, image)
    assert manual in chief and manual in member
    assert "team.routine.create" in chief and "flow.save" in chief
    assert "As chief, keep the team set up" not in member
    assert "only the chief answers the owner" in member


def test_a_post_knows_its_periodic_work_is_a_routine(server) -> None:
    team, writer, *_ = _studio(server)
    text = _place(server, team, writer)
    assert "team.routine.create" in text and "flow.start" in text


# -- routines (phase 2) ------------------------------------------------------------------


def test_the_owner_creates_a_routine_and_the_same_name_updates_it(server) -> None:
    team, _writer, image, _video = _studio(server)
    params = {
        "team_id": team["id"],
        "agent_id": "Image",
        "name": "Noticias",
        "schedule": EVERY_MINUTE,
        "prompt": "Revisa las noticias del oro",
    }
    routine = _ok(_call(server, "agency.routine.create", params))["routine"]
    assert routine["agent_id"] == image["id"] and routine["enabled"]
    assert routine["when"] and routine["next_run_at"] is not None
    task = server._services.schedules.get(routine["id"])
    assert task["session_id"] == _post(team, image) and task["target"] == "this_conversation"
    again = {**params, "schedule": {"kind": "interval", "minutes": 5}}
    _ok(_call(server, "agency.routine.create", again))
    listed = _ok(_call(server, "agency.routine.list", {"team_id": team["id"]}))["routines"]
    assert len(listed) == 1 and listed[0]["schedule"]["minutes"] == 5


def test_only_the_chief_sets_a_teammates_routine(server) -> None:
    team, writer, image, video = _studio(server)
    args = {"agent": "Video", "name": "Render", "schedule": EVERY_MINUTE, "prompt": "Renderiza"}
    refused = _tools(server, _post(team, image))["team.routine.create"].handler(args, None)
    assert not refused.ok and "chief" in refused.error.message
    own = _tools(server, _post(team, image))["team.routine.create"].handler(
        {**args, "agent": None, "name": "Mía"}, None
    )
    assert own.ok, own.error
    done = _tools(server, _post(team, writer))["team.routine.create"].handler(args, None)
    assert done.ok and done.data["agent"] == "Video"
    seen = _tools(server, _post(team, video))["team.routines"].handler({}, None)
    assert {(r["name"], r["agent"]) for r in seen.data["routines"]} == {
        ("Mía", "Image"),
        ("Render", "Video"),
    }


# -- flows (phase 3) ------------------------------------------------------------------


def _flow(server, team, steps):
    flow = {"name": "Pieza", "steps": steps}
    return _ok(_call(server, "agency.flow.save", {"team_id": team["id"], "flow": flow}))["flow"]


def test_a_flow_hands_each_step_on_with_what_the_earlier_ones_delivered(server, turns) -> None:
    team, writer, image, video = _studio(server)
    flow = _flow(
        server,
        team,
        [
            {
                "name": "Personaje",
                "agents": ["Image"],
                "instructions": "Dibuja",
                "approval": "auto",
            },
            {"name": "Video", "agents": ["Video"], "instructions": "Anima", "approval": "chief"},
        ],
    )
    assert flow["steps"][0]["agents"] == [image["id"]]
    run = _ok(
        _call(
            server,
            "agency.flow.start",
            {"team_id": team["id"], "flow_id": flow["id"], "input": "Un zorro"},
        )
    )["run"]
    assert run["status"] == "running" and run["step_name"] == "Personaje"
    (first,) = _errands(server, team, run["id"])
    assert first["to_agent_id"] == image["id"] and first["flow_step"] == 0
    assert turns[-1]["session_id"] == _post(team, image)
    assert "Un zorro" in turns[-1]["message"] and first["body"] == "Dibuja"
    # M-1: the flow hands the next step on; the agent does not @mention it too.
    assert "the flow hands step 2 («Video») to Video" in turns[-1]["message"]

    # Auto approval: accepted as delivered, and the next step is left at once.
    _finish(server, _post(team, image), "El zorro ártico dibujado")
    repo = server._services.ctx.team_repo
    assert repo.errand(first["id"])["status"] == "reviewed"
    second = next(e for e in _errands(server, team, run["id"]) if e["flow_step"] == 1)
    assert second["to_agent_id"] == video["id"] and second["from_agent_id"] == writer["id"]
    # The errand keeps the owner's words; the model gets the run's context.
    assert second["body"] == "Anima"
    started = turns[-1]
    assert started["session_id"] == _post(team, video)
    assert "step 2 of 2" in started["message"] and "El zorro ártico dibujado" in started["message"]
    assert "It is the last step" in started["message"]
    assert "Un zorro" in started["message"]

    # Chief approval: the chief is woken to review; accepting it finishes the run.
    before = len(turns)
    _finish(server, _post(team, video), "Video listo")
    assert _post(team, writer) in [t["session_id"] for t in turns[before:]]
    review = _tools(server, _post(team, writer))["errand.review"].handler(
        {"errand_id": second["id"], "accepted": True}, None
    )
    assert review.ok, review.error
    done = repo.flow_run(run["id"])
    assert done["status"] == "done" and len(done["outputs"]) == 2
    states = [
        (m.get("notice") or {}).get("state")
        for m in _office(server, team)
        if (m.get("notice") or {}).get("kind") == "flow"
    ]
    assert states == ["started", "step", "done"]
    report = _office(server, team)[-1]
    assert "Video listo" in report["text"] and report["mentions"] == [writer["id"]]
    # M-2: the chief is asked to tell the owner in their language, once.
    assert "in their language and your own words" in report["text"]
    assert report["author_kind"] == "system"
    # Busy reviewing: the report waits in its queue until that turn ends.
    _finish(server, _post(team, writer), "")
    told = turns[-1]
    assert told["session_id"] == _post(team, writer)
    assert "⟦Rinari⟧" in told["message"] and "Report the result to the owner" in told["message"]


def test_the_same_long_report_twice_in_one_chain_is_posted_once(server) -> None:
    """M-1: the chief's summary came out four times in the office."""
    team, writer, _image, _video = _studio(server)
    board = server._teams
    summary = "Resumen de la vuelta: " + "los tests pasaron de 348 a 440. " * 10
    first = board.post_message(team, summary, author_agent_id=writer["id"], chain_id="c1", hop=1)
    again = board.post_message(team, summary, author_agent_id=writer["id"], chain_id="c1", hop=2)
    assert again["id"] == first["id"]
    assert [m["text"] for m in _office(server, team)].count(summary) == 1
    # A short answer may repeat: «Listo» is never held back.
    board.post_message(team, "Listo", author_agent_id=writer["id"], chain_id="c1", hop=3)
    board.post_message(team, "Listo", author_agent_id=writer["id"], chain_id="c1", hop=4)
    assert [m["text"] for m in _office(server, team)].count("Listo") == 2


def test_an_owner_step_waits_for_the_owner_and_a_cancelled_run_cancels_its_errands(
    server, turns
) -> None:
    team, _writer, _image, _video = _studio(server)
    _flow(
        server,
        team,
        [
            {"name": "Borrador", "agents": ["Image"], "approval": "owner"},
            {"name": "Final", "agents": ["Video", "Image"], "approval": "auto"},
        ],
    )
    start = {"team_id": team["id"], "flow_id": "Pieza"}
    run = _ok(_call(server, "agency.flow.start", start))["run"]
    (draft,) = _errands(server, team, run["id"])
    _finish(server, draft["session_id"] or _post(team, _image), "Borrador hecho")
    repo = server._services.ctx.team_repo
    assert repo.errand(draft["id"])["status"] == "delivered"
    assert repo.flow_run(run["id"])["step"] == 0
    _ok(_call(server, "agency.errand.review", {"errand_id": draft["id"], "accepted": True}))
    finals = [e for e in _errands(server, team, run["id"]) if e["flow_step"] == 1]
    assert len(finals) == 2
    cancelled = _ok(_call(server, "agency.flow.run.cancel", {"run_id": run["id"]}))["run"]
    assert cancelled["status"] == "cancelled"
    assert {repo.errand(e["id"])["status"] for e in finals} == {"cancelled"}


def _chief_review_flow(server, team):
    flow = _flow(server, team, [{"name": "Video", "agents": ["Video"], "approval": "chief"}])
    start = {"team_id": team["id"], "flow_id": flow["id"], "input": "Un zorro"}
    return _ok(_call(server, "agency.flow.start", start))["run"]


def test_a_cancelled_run_starts_no_review_and_its_delivery_cannot_go_back_to_work(
    server, turns
) -> None:
    """Stop means stop (0.4.6): the chief's review that waited, and a return that
    would have the step done again, never start after the run is cancelled."""
    team, writer, _image, video = _studio(server)
    run = _chief_review_flow(server, team)
    (errand,) = _errands(server, team, run["id"])
    chief = _post(team, writer)
    # The chief is busy: its review of the delivery waits in its queue.
    server._teams._live[chief] = {"kind": "mention", "team_id": team["id"], "chain_id": "c0"}
    _finish(server, _post(team, video), "Video listo")
    repo = server._services.ctx.team_repo
    assert repo.errand(errand["id"])["status"] == "delivered"
    before = len(turns)
    cancelled = _ok(_call(server, "agency.flow.run.cancel", {"run_id": run["id"]}))["run"]
    assert cancelled["status"] == "cancelled"
    assert repo.errand(errand["id"])["status"] == "cancelled"
    server._teams._live.pop(chief)
    server._teams.tick()
    assert turns[before:] == []
    sent_back = _tools(server, chief)["errand.review"].handler(
        {"errand_id": errand["id"], "accepted": False, "reason": "Otra vez"}, None
    )
    assert not sent_back.ok
    server._teams.tick()
    assert turns[before:] == []
    assert repo.flow_run(run["id"])["status"] == "cancelled"


def test_review_and_dispatch_look_at_the_run_before_any_turn(server, turns) -> None:
    """Even when an errand of the run was not settled (a cancel that raced it)."""
    team, _writer, image, video = _studio(server)
    run = _chief_review_flow(server, team)
    (delivered,) = _errands(server, team, run["id"])
    _finish(server, _post(team, video), "Video listo")
    repo = server._services.ctx.team_repo
    waiting = server._services.teams.create_errand(
        team["id"],
        {"title": "Otra toma", "to_agent_id": image["id"], "production_run_id": run["id"]},
    )
    # The run ended while those errands stayed as they were.
    stopped = repo.flow_run(run["id"])
    repo.save_flow_run(run["id"], {**stopped, "status": "cancelled"})
    before = len(turns)
    refused = _call(
        server,
        "agency.errand.review",
        {"errand_id": delivered["id"], "accepted": False, "reason": "Otra vez"},
    )
    assert refused["ok"] is False
    assert repo.errand(delivered["id"])["status"] == "delivered"
    server._teams.tick()
    assert repo.errand(waiting["id"])["status"] == "cancelled"
    assert [t["session_id"] for t in turns[before:]] == []


def test_a_step_cancelled_errand_by_errand_never_leaves_the_run_running(server, turns) -> None:
    team, _writer, image, video = _studio(server)
    _flow(
        server,
        team,
        [
            {"name": "Tomas", "agents": ["Image", "Video"], "approval": "auto"},
            {"name": "Montaje", "agents": ["Video"], "approval": "auto"},
        ],
    )
    run = _ok(_call(server, "agency.flow.start", {"team_id": team["id"], "flow_id": "Pieza"}))[
        "run"
    ]
    repo = server._services.ctx.team_repo
    takes = {e["to_agent_id"]: e for e in _errands(server, team, run["id"])}
    # One take delivered (and accepted on its own), the other cancelled: the run goes on.
    _finish(server, _post(team, image), "Toma lista")
    _ok(_call(server, "agency.errand.cancel", {"errand_id": takes[video["id"]]["id"]}))
    assert repo.flow_run(run["id"])["step"] == 1
    (edit,) = [e for e in _errands(server, team, run["id"]) if e["flow_step"] == 1]
    # The only errand of the next step cancelled: nothing to hand on, the run ends.
    _ok(_call(server, "agency.errand.cancel", {"errand_id": edit["id"]}))
    assert repo.flow_run(run["id"])["status"] == "cancelled"


def test_archiving_a_team_ends_its_running_flow(server, turns) -> None:
    team, _writer, _image, video = _studio(server)
    run = _chief_review_flow(server, team)
    _finish(server, _post(team, video), "Video listo")
    _ok(_call(server, "agency.team.archive", {"team_id": team["id"]}))
    repo = server._services.ctx.team_repo
    assert repo.flow_run(run["id"])["status"] == "cancelled"
    assert {e["status"] for e in _errands(server, team, run["id"])} == {"cancelled"}


def _two_auto_steps(server, team):
    return _flow(
        server,
        team,
        [
            {"name": "Personaje", "agents": ["Image"], "approval": "auto"},
            {"name": "Video", "agents": ["Video"], "approval": "auto"},
        ],
    )


def _run_view(server, team, run_id):
    listed = _ok(_call(server, "agency.flow.list", {"team_id": team["id"]}))
    return next(run for run in listed["runs"] if run["id"] == run_id)


def test_editing_a_flow_during_a_run_changes_neither_its_steps_nor_its_approval(
    server, turns
) -> None:
    team, _writer, image, video = _studio(server)
    flow = _two_auto_steps(server, team)
    start = {"team_id": team["id"], "flow_id": flow["id"], "input": "Un zorro"}
    run = _ok(_call(server, "agency.flow.start", start))["run"]
    # While it runs the owner edits the flow: he approves every step now, step 2 is
    # Image's and there is a third one.
    edited = {
        "id": flow["id"],
        "name": "Pieza",
        "steps": [
            {"name": "Boceto", "agents": ["Image"], "approval": "owner"},
            {"name": "Montaje", "agents": ["Image"], "approval": "owner"},
            {"name": "Extra", "agents": ["Video"], "approval": "owner"},
        ],
    }
    _ok(_call(server, "agency.flow.save", {"team_id": team["id"], "flow": edited}))
    (first,) = _errands(server, team, run["id"])
    _finish(server, _post(team, image), "Zorro dibujado")
    repo = server._services.ctx.team_repo
    # The run goes on as it started: step 1 approved on its own, step 2 Video's.
    assert repo.errand(first["id"])["status"] == "reviewed"
    second = next(e for e in _errands(server, team, run["id"]) if e["flow_step"] == 1)
    assert second["to_agent_id"] == video["id"] and second["title"] == "Pieza · Video"
    assert "step 2 of 2" in turns[-1]["message"]
    _finish(server, _post(team, video), "Video listo")
    done = repo.flow_run(run["id"])
    assert done["status"] == "done" and len(done["outputs"]) == 2
    assert _run_view(server, team, run["id"])["steps"] == 2
    # The next run takes the flow as it is now.
    again = _ok(_call(server, "agency.flow.start", start))["run"]
    assert again["steps"] == 3 and again["step_name"] == "Boceto"


def test_the_chiefs_same_name_save_does_not_change_a_running_run(server, turns) -> None:
    team, writer, image, video = _studio(server)
    _two_auto_steps(server, team)
    start = {"team_id": team["id"], "flow_id": "Pieza"}
    run = _ok(_call(server, "agency.flow.start", start))["run"]
    steps = [{"name": "Todo", "agents": ["Writer"], "approval": "chief"}]
    saved = _tools(server, _post(team, writer))["flow.save"].handler(
        {"name": "Pieza", "steps": steps}, None
    )
    assert saved.ok, saved.error
    flows = _ok(_call(server, "agency.flow.list", {"team_id": team["id"]}))["flows"]
    assert [s["name"] for s in flows[0]["steps"]] == ["Todo"]
    view = _run_view(server, team, run["id"])
    assert view["steps"] == 2 and view["step_name"] == "Personaje"
    (first,) = _errands(server, team, run["id"])
    _finish(server, _post(team, image), "Zorro")
    assert server._services.ctx.team_repo.errand(first["id"])["status"] == "reviewed"
    second = next(e for e in _errands(server, team, run["id"]) if e["flow_step"] == 1)
    assert second["to_agent_id"] == video["id"]


def test_a_step_saved_without_an_approval_is_the_chiefs_to_approve(server) -> None:
    team, *_ = _studio(server)
    flow = _flow(server, team, [{"name": "Uno", "agents": ["Image"]}])
    assert flow["steps"][0]["approval"] == "chief"
    # A flow that says its approval keeps it.
    assert _two_auto_steps(server, team)["steps"][0]["approval"] == "auto"


def test_only_the_chief_saves_a_flow_and_any_post_starts_one(server, turns) -> None:
    team, writer, image, _video = _studio(server)
    steps = [{"name": "Uno", "agents": ["Image"]}]
    refused = _tools(server, _post(team, image))["flow.save"].handler(
        {"name": "Corto", "steps": steps}, None
    )
    assert not refused.ok
    saved = _tools(server, _post(team, writer))["flow.save"].handler(
        {"name": "Corto", "steps": steps}, None
    )
    assert saved.ok, saved.error
    unknown = _tools(server, _post(team, writer))["flow.save"].handler(
        {"name": "Mal", "steps": [{"name": "X", "agents": ["Nadie"]}]}, None
    )
    assert not unknown.ok and "Nadie" in unknown.error.message
    started = _tools(server, _post(team, image))["flow.start"].handler({"flow": "corto"}, None)
    assert started.ok, started.error
    listed = _tools(server, _post(team, image))["flow.list"].handler({}, None)
    assert listed.data["flows"][0]["steps"][0]["agents"] == ["Image"]
    assert listed.data["runs"][0]["status"] == "running"


# -- the overview (phase 4) ------------------------------------------------------------------


def test_the_overview_shows_the_team_in_one_call(server, turns) -> None:
    team, _writer, _image, _video = _studio(server)
    _ok(
        _call(
            server,
            "agency.routine.create",
            {
                "team_id": team["id"],
                "agent_id": "Image",
                "name": "Noticias",
                "schedule": EVERY_MINUTE,
                "prompt": "Revisa",
            },
        )
    )
    _flow(server, team, [{"name": "Uno", "agents": ["Video"]}])
    _ok(_call(server, "agency.office.post", {"team_id": team["id"], "text": "Hola equipo"}))
    view = _ok(_call(server, "agency.team.overview", {"team_id": team["id"]}))
    assert view["team"]["id"] == team["id"] and view["team"]["stopped"] is False
    assert len(view["members"]) == 3 and len(view["routines"]) == 1
    assert view["flows"][0]["steps"][0]["agent_names"] == ["Video"]
    assert view["activity"][0]["line"].endswith("Hola equipo")
    assert set(view["spend"]) == {"today", "week", "agents"}
    assert len(view["spend"]["agents"]) == 3
    assert view["spend"]["week"]["tokens"] == 0


def test_each_agents_spend_in_the_overview_is_its_work_for_this_team(server) -> None:
    """Nightly 1431: Image showed 4.0M tokens in 7 days, more than its whole team (3.8M)."""
    team, _writer, image, _video = _studio(server)
    _invoked(server, _post(team, image), 100, 50)
    _invoked(server, image["session_id"], 9000, 1000)  # its own chat: not this team's
    view = _ok(_call(server, "agency.team.overview", {"team_id": team["id"]}))
    row = next(item for item in view["spend"]["agents"] if item["name"] == "Image")
    assert row["today"]["tokens"] == row["week"]["tokens"] == 150
    assert view["spend"]["today"]["tokens"] == 150


def test_an_archived_agent_is_no_longer_a_teammate_to_ask(server, turns) -> None:
    """Nightly 1431: a routine of Redactor asked the archived «Analista de oro» (the old
    chief, still with its post) and the chain stopped with could_not_start."""
    team, _writer, image, video = _studio(server)
    _ok(_call(server, "agency.agent.archive", {"agent_id": video["id"]}))
    board = server._teams
    assert "video" not in board._names(team["id"])
    assert "Video" not in board._display_names(team["id"])
    assert [m["name"] for m in board.members(board._repo.get(team["id"]))] == ["Writer", "Image"]
    assert "- Video" not in _place(server, team, image)
    before = len(turns)
    said = _tools(server, _post(team, image))["office.say"].handler({"text": "@Video ayuda"}, None)
    assert said.ok and len(turns) == before
    assert not [
        m for m in _office(server, team) if (m.get("notice") or {}).get("kind") == "stopped"
    ]


def test_the_team_routines_say_how_to_stop_one(server) -> None:
    team, _writer, image, _video = _studio(server)
    listed = _tools(server, _post(team, image))["team.routines"].handler({}, None)
    assert "schedule.cancel" in listed.data["note"]
    place = _place(server, team, image)
    assert "schedule.cancel" in place and "do not ask teammates" in place


def test_the_chief_stops_a_teammates_routine_and_no_one_else_can(server) -> None:
    """MetaTeam (22-oct): told to delete their scheduled tasks, an agent stuck on a long
    turn could not stop its routines and nobody else could."""
    from types import SimpleNamespace

    from rinari.cli.agent_runtime import _chief_team_rules
    from rinari.schedule.tools import ScheduleToolHost, schedule_tools

    team, writer, _image, video = _studio(server)
    services = server._services
    params = {"team_id": team["id"], "agent_id": "Image", "schedule": EVERY_MINUTE}
    _ok(_call(server, "agency.routine.create", {**params, "name": "Velas", "prompt": "Mira"}))

    def tools(agent):
        host = ScheduleToolHost(
            service=services.schedules,
            agent_id=agent["id"],
            team_rules=lambda session_id: _chief_team_rules(services, session_id),
        )
        ctx = SimpleNamespace(session_id=_post(team, agent), origin_kind="user")
        return {tool.name: tool for tool in schedule_tools(host)}, ctx

    video_tools, video_ctx = tools(video)
    assert not video_tools["schedule.cancel"].handler({"task": "Velas"}, video_ctx).ok
    chief_tools, chief_ctx = tools(writer)
    listed = chief_tools["schedule.list"].handler({}, chief_ctx).data["tasks"]
    assert [(item["name"], item.get("mine")) for item in listed] == [("Velas", False)]
    assert chief_tools["schedule.cancel"].handler({"task": "Velas"}, chief_ctx).ok
    assert _ok(_call(server, "agency.routine.list", {"team_id": team["id"]}))["routines"] == []
    # Outside its post (its own chat), the chief reaches only its own.
    direct = SimpleNamespace(session_id=writer["session_id"], origin_kind="user")
    assert chief_tools["schedule.list"].handler({}, direct).data["tasks"] == []


def test_a_post_without_a_project_knows_to_ask_for_full_paths(server) -> None:
    team, writer, _image, _video = _studio(server)
    assert "ask in the office for their full path" in _place(server, team, writer)


def test_a_team_works_in_its_project_and_moves_with_it(server, tmp_path) -> None:
    """Owner's choice 2A (2026-11-02): a team's posts work in its project's folder."""
    cafe = tmp_path / "nebula-cafe"
    cafe.mkdir()
    project_id = server._services.projects.upsert(cafe).id
    writer, tester = _agent(server, "Writer"), _agent(server, "Tester")
    team = _team(server, "Café", [writer], project_id=project_id)
    services = server._services
    post = services.sessions.show(_post(team, writer))
    assert post.project_id == project_id and post.current_cwd == str(cafe.resolve())
    assert "a relative path in an errand" in _place(server, team, writer)
    # Without a project, the posts go back to a folder of their own.
    plain = _ok(
        _call(server, "agency.team.update", {"team_id": team["id"], "patch": {"project_id": None}})
    )["team"]
    moved = services.sessions.show(_post(plain, writer))
    assert moved.project_id is None and moved.kind == "CHAT"
    assert moved.current_cwd != str(cafe.resolve())
    # Back in the project, a newcomer's post opens there too.
    _ok(
        _call(
            server,
            "agency.team.update",
            {"team_id": team["id"], "patch": {"project_id": project_id}},
        )
    )
    joined = _ok(
        _call(server, "agency.team.join", {"team_id": team["id"], "agent_id": tester["id"]})
    )
    newcomer = services.sessions.show(_post(joined["team"], tester))
    assert newcomer.project_id == project_id
    assert services.sessions.show(_post(joined["team"], writer)).project_id == project_id


def test_a_team_without_a_project_moves_every_post_into_the_one_it_takes(server, tmp_path) -> None:
    """Posts opened as chats kept their folder under Rinari's home as cwd once
    the team took a project: announced in the prompt, then refused (H-03)."""
    cafe = tmp_path / "nebula-cafe"
    cafe.mkdir()
    services = server._services
    project_id = services.projects.upsert(cafe).id
    writer, tester = _agent(server, "Writer"), _agent(server, "Tester")
    team = _team(server, "Café", [writer, tester])
    before = [services.sessions.show(_post(team, agent)) for agent in (writer, tester)]
    assert all(post.kind == "CHAT" and post.project_id is None for post in before)
    moved = _ok(
        _call(
            server,
            "agency.team.update",
            {"team_id": team["id"], "patch": {"project_id": project_id}},
        )
    )["team"]
    root = str(cafe.resolve())
    for agent in (writer, tester):
        post = services.sessions.show(_post(moved, agent))
        assert post.project_id == project_id
        assert post.project_root_snapshot == root
        assert post.current_cwd == root
    assert "a relative path in an errand" in _place(server, moved, writer)


def test_promoting_a_chat_keeps_a_cwd_inside_the_project(services, tmp_path) -> None:
    root = tmp_path / "app"
    (root / "src").mkdir(parents=True)
    chat = services.sessions.new(root / "src", forced_chat=True)
    promoted = services.sessions.promote(chat.id, root)
    assert promoted.current_cwd == str((root / "src").resolve())


def test_a_team_cannot_take_a_project_of_another_profile_or_an_unknown_one(server) -> None:
    writer = _agent(server, "Writer")
    team = _team(server, "Café", [writer])
    unknown = _call(
        server, "agency.team.update", {"team_id": team["id"], "patch": {"project_id": "prj_nope"}}
    )
    assert unknown["ok"] is False


def test_the_chief_is_told_an_errand_it_passed_is_the_teammates_work(server) -> None:
    team, writer, image, _ = _studio(server)
    assert "do not edit the same files yourself" in _place(server, team, writer)
    assert "do not edit the same files yourself" not in _place(server, team, image)


def test_a_routines_last_run_says_why_it_ended_so(server) -> None:
    team, _writer, _image, _video = _studio(server)
    params = {
        "team_id": team["id"],
        "agent_id": "Image",
        "name": "News",
        "schedule": EVERY_MINUTE,
        "prompt": "Read the news",
    }
    routine = _ok(_call(server, "agency.routine.create", params))["routine"]
    repo = server._services.ctx.schedule_repo
    for reason in ("not delivered: no channel", None):
        run = {"status": "completed", "reason": reason}
        repo.last_run = lambda _task_id, run=run: run
        listed = _ok(_call(server, "agency.routine.list", {"team_id": team["id"]}))["routines"]
        seen = _ok(_call(server, "agency.team.overview", {"team_id": team["id"]}))["routines"]
        assert listed[0]["id"] == routine["id"]
        assert listed[0]["last"]["reason"] == seen[0]["last"]["reason"] == reason
