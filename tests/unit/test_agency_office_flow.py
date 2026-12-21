"""Rinari Agency: what the studio run of 2026-10-21 found in the office.

Video was handed an errand that needed Image's character first and could not
wait for it; Image's delivery reached the office cut at 600 characters; what
the posts presented with file.present never showed in the office.
"""

# The fixtures are imported from test_agency_teams, so pytest sees them as arguments.
# ruff: noqa: F811

from __future__ import annotations

import pytest

from tests.unit.test_agency_teams import (  # noqa: F401  (fixtures)
    _agent,
    _call,
    _finish,
    _no_background_board,
    _ok,
    _post,
    _team,
    _tools,
    server,
    services,
    turns,
)


def _studio(server):
    writer, image, video = (_agent(server, name) for name in ("Writer", "Image", "Video"))
    team = _team(server, "Estudio", [writer, image, video])
    return team, writer, image, video


def _errands_from_writer(server, team, writer, turns):
    """The owner asks Writer; Writer leaves one errand to Image and one to Video."""
    _ok(_call(server, "agency.office.post", {"team_id": team["id"], "text": "@Writer un cuento"}))
    tools = _tools(server, _post(team, writer))
    to_image = tools["errand.create"].handler({"title": "El personaje", "to": "Image"}, None)
    to_video = tools["errand.create"].handler({"title": "El video", "to": "Video"}, None)
    assert to_image.ok and to_video.ok
    _finish(server, _post(team, writer), "")
    return to_image.data["errand_id"], to_video.data["errand_id"]


def _office(server, team):
    return _ok(_call(server, "agency.office.list", {"team_id": team["id"]}))["messages"]


def test_an_agent_working_an_errand_waits_for_a_teammate_and_then_finishes_it(
    server, turns
) -> None:
    team, writer, image, video = _studio(server)
    image_errand, video_errand = _errands_from_writer(server, team, writer, turns)
    pv, pi = _post(team, video), _post(team, image)
    assert {turn["session_id"] for turn in turns[-2:]} == {pi, pv}
    repo = server._services.ctx.team_repo

    waited = _tools(server, pv)["office.wait"].handler({"for": "Image"}, None)
    assert waited.ok, waited.error
    _finish(server, pv, "")
    # The errand stays Video's, in progress: nothing was delivered.
    assert repo.errand(video_errand)["status"] == "in_progress"
    assert not [
        m for m in _office(server, team) if (m.get("notice") or {}).get("kind") == "delivered"
    ]

    before = len(turns)
    _finish(server, pi, "El personaje: un zorro ártico. artifact://ses/images/zorro.png")
    assert repo.errand(image_errand)["status"] == "delivered"
    woken = [turn for turn in turns[before:] if turn["session_id"] == pv]
    # Woken once, to go on with its errand (not as a new mention).
    assert len(woken) == 1
    assert woken[0]["origin"]["kind"] == "agency_errand"
    assert woken[0]["origin"]["errand_id"] == video_errand
    assert "zorro ártico" in woken[0]["message"]

    _finish(server, pv, "Video listo: artifact://ses/videos/zorro.mp4")
    errand = repo.errand(video_errand)
    assert errand["status"] == "delivered"
    assert "zorro.mp4" in errand["result"]["summary"]


def test_a_wait_inside_an_errand_whose_teammate_leaves_blocks_it_with_why(server, turns) -> None:
    team, writer, image, video = _studio(server)
    _, video_errand = _errands_from_writer(server, team, writer, turns)
    pv = _post(team, video)
    assert _tools(server, pv)["office.wait"].handler({"for": "Image"}, None).ok
    _finish(server, pv, "")
    _ok(_call(server, "agency.team.leave", {"team_id": team["id"], "agent_id": image["id"]}))
    server._teams._expire_waits()
    errand = server._services.ctx.team_repo.errand(video_errand)
    assert errand["status"] == "blocked" and errand["return_reason"] == "wait_cancelled"


def test_a_cancelled_errand_is_not_resumed_when_the_teammate_posts(server, turns) -> None:
    team, writer, image, video = _studio(server)
    _, video_errand = _errands_from_writer(server, team, writer, turns)
    pv, pi = _post(team, video), _post(team, image)
    assert _tools(server, pv)["office.wait"].handler({"for": "Image"}, None).ok
    _finish(server, pv, "")
    _ok(_call(server, "agency.errand.cancel", {"errand_id": video_errand}))
    before = len(turns)
    _finish(server, pi, "El personaje")
    assert pv not in [turn["session_id"] for turn in turns[before:]]


def test_a_delivery_reaches_the_office_whole(server, turns) -> None:
    team, writer, image, _video = _studio(server)
    image_errand, _ = _errands_from_writer(server, team, writer, turns)
    long = "Guion completo. " + "El zorro corre por la nieve. " * 60
    assert len(long) > 1500
    _finish(server, _post(team, image), long)
    delivered = next(
        m
        for m in _office(server, team)
        if m.get("errand_id") == image_errand and (m.get("notice") or {}).get("kind") == "delivered"
    )
    assert delivered["text"].endswith(long.strip())


def test_what_a_post_presents_shows_in_the_office_without_its_private_path(server, turns) -> None:
    team, writer, image, _video = _studio(server)
    _errands_from_writer(server, team, writer, turns)
    pi = _post(team, image)
    server._teams._observe(
        {
            "event": "file.presented",
            "payload": {
                "session_id": pi,
                "present_id": "call-1",
                "items": [
                    {
                        "path": "C:/Users/owner/.rinari/artifacts/ses/images/zorro.png",
                        "uri": "artifact://ses/images/zorro.png",
                        "name": "zorro.png",
                        "kind": "image",
                        "mime": "image/png",
                        "caption": "El personaje",
                    },
                    {"path": "C:/tmp/sin-uri.txt", "name": "sin-uri.txt", "kind": "text"},
                ],
            },
        }
    )
    files = [m for m in _office(server, team) if (m.get("notice") or {}).get("kind") == "files"]
    assert len(files) == 1
    card = files[0]
    assert card["system"] is True and card["agent_id"] == image["id"]
    assert card["notice"]["items"] == [
        {
            "uri": "artifact://ses/images/zorro.png",
            "name": "zorro.png",
            "kind": "image",
            "mime": "image/png",
            "caption": "El personaje",
        }
    ]
    # A notice: it wakes nobody.
    before = len(turns)
    server._teams.tick()
    assert len(turns) == before


def test_a_direct_chat_presenting_a_file_leaves_nothing_in_any_office(server, turns) -> None:
    team, *_ = _studio(server)
    server._teams._observe(
        {
            "event": "file.presented",
            "payload": {
                "session_id": "ses_not_a_post",
                "items": [{"uri": "artifact://x/y/z.png", "name": "z.png"}],
            },
        }
    )
    assert not _office(server, team)


def test_an_errand_the_owner_left_is_released_by_the_teammates_post_in_another_chain(
    server, turns
) -> None:
    team, _writer, image, video = _studio(server)
    pv, pi = _post(team, video), _post(team, image)
    errand = {"title": "El video", "to_agent_id": video["id"]}
    made = _ok(_call(server, "agency.errand.create", {"team_id": team["id"], "errand": errand}))
    errand_id = made["errand"]["id"]
    assert turns[-1]["session_id"] == pv
    assert _tools(server, pv)["office.wait"].handler({"for": "Image"}, None).ok
    _finish(server, pv, "")
    # The owner asks Image in the office: its own chain, not the errand's.
    _ok(_call(server, "agency.office.post", {"team_id": team["id"], "text": "@Image el personaje"}))
    before = len(turns)
    _finish(server, pi, "Aquí está el zorro.")
    woken = [turn for turn in turns[before:] if turn["session_id"] == pv]
    assert len(woken) == 1 and woken[0]["origin"]["errand_id"] == errand_id


def test_a_post_reads_its_teammates_workspace_and_writes_only_its_own(server, turns) -> None:
    """Video could not read the guion Writer left in its folder (POLICY_DENIED), so
    both copied files to the owner's Desktop to pass them along (studio run 3)."""
    from pathlib import Path

    from rinari.cli.agent_runtime import _engine_home_guard
    from rinari.policy.engine import PermissionProfile, PolicyAction, PolicyEngine, SessionScope

    team, writer, _image, video = _studio(server)
    other = _agent(server, "Otro")
    _team(server, "Aparte", [other])
    services = server._services
    home = services.ctx.layout.root.resolve()

    def guard_of(session_id):
        record = services.sessions.show(session_id)
        return Path(record.current_cwd).resolve(), _engine_home_guard(
            services, record, Path(record.current_cwd)
        )

    writer_folder, _ = guard_of(_post(team, writer))
    guion = writer_folder / "guion.md"
    guion.parent.mkdir(parents=True, exist_ok=True)
    guion.write_text("Pico y el copo", encoding="utf-8")
    policy = PolicyEngine()

    def decide(session_id, capability, path):
        folder, guard = guard_of(session_id)
        guard.pop("shared_artifact_sessions", None)  # the tools' part, not the policy's
        scope = SessionScope(
            kind="CHAT", root=folder, cwd=folder, profile=PermissionProfile.FULL_ACCESS, **guard
        )
        return policy.decide(capability, scope, path=str(path)).action

    pv = _post(team, video)
    assert decide(pv, "fs.read", guion) is PolicyAction.ALLOW
    assert decide(pv, "fs.write", guion) is PolicyAction.DENY  # it reads, never writes there
    assert decide(other["session_id"], "fs.read", guion) is PolicyAction.DENY
    assert decide(pv, "fs.read", home / "state.db") is PolicyAction.DENY
    assert decide(pv, "fs.read", home / "workspaces") is PolicyAction.DENY


def test_a_workspace_file_a_post_presents_reaches_the_office_by_uri(server, turns) -> None:
    from pathlib import Path

    team, writer, *_ = _studio(server)
    pw = _post(team, writer)
    folder = Path(server._services.sessions.show(pw).current_cwd)
    folder.mkdir(parents=True, exist_ok=True)
    guion = folder / "pico-y-el-copo.md"
    guion.write_text("# Pico y el copo", encoding="utf-8")
    server._teams._observe(
        {
            "event": "file.presented",
            "payload": {
                "session_id": pw,
                "items": [{"path": str(guion), "name": guion.name, "kind": "markdown"}],
            },
        }
    )
    files = [m for m in _office(server, team) if (m.get("notice") or {}).get("kind") == "files"]
    assert len(files) == 1
    (item,) = files[0]["notice"]["items"]
    assert item["name"] == "pico-y-el-copo.md" and "path" not in item
    assert item["uri"].startswith(f"artifact://{pw}/")
    assert server._services.artifacts.get(item["uri"]) == guion.read_bytes()
    assert guion.exists()  # copied, never moved out of the agent's folder


def test_teammates_learn_where_a_presented_file_and_each_folder_are(server, turns) -> None:
    """Image and Video searched Rinari's home for the guion Writer presented by name
    (studio run 4): the office line carries its URI and team.members each folder."""
    team, writer, image, _video = _studio(server)
    pw = _post(team, writer)
    server._teams._observe(
        {
            "event": "file.presented",
            "payload": {
                "session_id": pw,
                "items": [{"uri": f"artifact://{pw}/media/guion.md", "name": "guion.md"}],
            },
        }
    )
    _ok(_call(server, "agency.office.post", {"team_id": team["id"], "text": "@Image mira"}))
    assert f"guion.md (artifact://{pw}/media/guion.md)" in turns[-1]["message"]
    members = _tools(server, _post(team, image))["team.members"].handler({}, None)
    folders = {m["name"]: m["folder"] for m in members.data["members"]}
    assert folders["Writer"] == server._services.sessions.show(pw).current_cwd


def test_an_errand_names_the_teammates_and_their_jobs_to_pass_their_part(server, turns) -> None:
    """The MetaTrader chief did a whole errand alone, noting the research was missing,
    with a researcher in the team: its prompt said only «do it» (21-oct)."""
    operator = _agent(server, "Operator", role="Operar MetaTrader")
    researcher = _agent(server, "Investigador", role="Buscar noticias del oro")
    team = _team(server, "Mesa", [operator, researcher], chief_agent_id=operator["id"])
    errand = {"title": "Operar si es viable", "to_agent_id": operator["id"]}
    _ok(_call(server, "agency.errand.create", {"team_id": team["id"], "errand": errand}))
    prompt = turns[-1]["message"]
    assert turns[-1]["session_id"] == _post(team, operator)
    assert "- Investigador: Buscar noticias del oro" in prompt
    assert "- Operator" not in prompt
    assert "office.wait" in prompt


# -- one team's life (owner, 22-oct) ----------------------------------------------------------


def _rule_in_post(server, agent, session_id, name="Vigilancia"):
    task = server._services.schedules.create(
        {
            "name": name,
            "kind": "agent",
            "schedule": {"kind": "interval", "seconds": 30},
            "prompt": "Revisa",
            "agent_id": agent["id"],
            "target": "this_conversation",
            "session_id": session_id,
        }
    )
    return task["id"]


def test_archiving_a_team_stops_its_turns_waits_and_rules_and_unarchiving_resumes_them(
    server, turns, monkeypatch
) -> None:
    """An archived team kept its agents working: turns, waits and a rule in a post."""
    team, writer, image, _video = _studio(server)
    pw, pi = _post(team, writer), _post(team, image)
    rule = _rule_in_post(server, writer, pw)
    _ok(
        _call(server, "agency.office.post", {"team_id": team["id"], "text": "@Writer @Image hagan"})
    )
    assert _tools(server, pi)["office.wait"].handler({"for": "Writer"}, None).ok
    cancelled = []
    monkeypatch.setattr(server._turns, "cancel_turn", lambda sid, **kw: cancelled.append(sid))
    archived = _ok(_call(server, "agency.team.archive", {"team_id": team["id"]}))
    assert archived["paused_rules"] == 1
    assert pw in cancelled and pi in cancelled
    assert pi not in server._teams._waits
    repo = server._services.ctx.schedule_repo
    assert repo.get(rule)["enabled"] is False and repo.get(rule)["paused_by"] == "team_archived"
    # Nothing of it starts any more, not even a message that mentions one of its posts.
    before = len(turns)
    server._teams.post_message(
        team, "@Image ya", author_agent_id=writer["id"], chain_id=None, hop=1
    )
    server._teams.tick()
    assert len(turns) == before
    listed = _ok(_call(server, "agency.team.list", {"archived": True}))["teams"]
    assert [t["id"] for t in listed] == [team["id"]]
    back = _ok(_call(server, "agency.team.unarchive", {"team_id": team["id"]}))
    assert back["resumed_rules"] == 1 and repo.get(rule)["enabled"] is True


def test_a_team_is_stopped_and_resumed_alone(server, turns, monkeypatch) -> None:
    team, writer, image, _video = _studio(server)
    other, *_ = _studio(server)
    _rule_in_post(server, writer, _post(team, writer))
    errand = {"title": "Algo", "to_agent_id": image["id"]}
    made = _ok(_call(server, "agency.errand.create", {"team_id": team["id"], "errand": errand}))
    monkeypatch.setattr(server._turns, "cancel_turn", lambda sid, **kw: None)
    stopped = _ok(_call(server, "agency.team.stop", {"team_id": team["id"]}))
    assert stopped["paused_rules"] == 1 and stopped["blocked_errands"] == 1
    teams = {t["id"]: t for t in _ok(_call(server, "agency.team.list", {}))["teams"]}
    assert teams[team["id"]]["stopped"] is True and teams[other["id"]]["stopped"] is False
    # The other team keeps working.
    before = len(turns)
    _ok(_call(server, "agency.office.post", {"team_id": other["id"], "text": "@Writer hola"}))
    assert len(turns) == before + 1
    before = len(turns)
    server._teams.post_message(
        team, "@Image ya", author_agent_id=writer["id"], chain_id=None, hop=1
    )
    server._teams.tick()
    assert len(turns) == before
    resumed = _ok(_call(server, "agency.team.resume", {"team_id": team["id"]}))
    assert resumed["resumed_rules"] == 1 and resumed["restored_errands"] == 1
    assert server._services.ctx.team_repo.errand(made["errand"]["id"])["status"] in (
        "pending",
        "in_progress",
    )


def test_the_owner_writing_in_a_stopped_teams_office_resumes_it(server, turns, monkeypatch) -> None:
    team, *_ = _studio(server)
    monkeypatch.setattr(server._turns, "cancel_turn", lambda sid, **kw: None)
    _ok(_call(server, "agency.team.stop", {"team_id": team["id"]}))
    before = len(turns)
    _ok(_call(server, "agency.office.post", {"team_id": team["id"], "text": "@Writer sigue"}))
    assert len(turns) == before + 1


# -- «Detener a todos»: the owner goes back to work in one team (0.4.6) ------------------------


def _two_stopped_teams(server, turns, monkeypatch):
    """Two teams of the profile, each with an errand at work, then «Detener a todos»."""
    team, writer, image, video = _studio(server)
    other, _o_writer, o_image, _o_video = _studio(server)
    held = {}
    for each, agent in ((team, image), (other, o_image)):
        errand = {"title": "Algo", "to_agent_id": agent["id"]}
        made = _ok(_call(server, "agency.errand.create", {"team_id": each["id"], "errand": errand}))
        held[each["id"]] = made["errand"]["id"]
    rule = _rule_in_post(server, writer, _post(team, writer))
    other_rule = _rule_in_post(server, _o_writer, _post(other, _o_writer), name="Otra")
    monkeypatch.setattr(server._turns, "cancel_turn", lambda sid, **kw: None)
    _ok(_call(server, "agency.stop_all", {}))
    for each, agent in ((team, image), (other, o_image)):
        _finish(server, _post(each, agent), None, name="turn.cancelled")
    return team, other, held, (rule, other_rule), (writer, image, video)


def _sessions(team) -> set[str]:
    return {post["session_id"] for post in team["posts"]}


def _status(server, errand_id: str) -> str:
    return server._services.ctx.team_repo.errand(errand_id)["status"]


def _halted(server) -> dict[str, bool]:
    return {t["id"]: t["halted"] for t in _ok(_call(server, "agency.team.list", {}))["teams"]}


@pytest.mark.parametrize("act", ["office", "errand", "retry", "flow"])
def test_acting_in_one_team_after_stop_all_resumes_that_team_alone(
    server, turns, monkeypatch, act
) -> None:
    team, other, held, (rule, other_rule), (writer, _image, _video) = _two_stopped_teams(
        server, turns, monkeypatch
    )
    if act == "flow":
        flow = {"name": "Pieza", "steps": [{"name": "Uno", "agents": ["Image"]}]}
        _ok(_call(server, "agency.flow.save", {"team_id": team["id"], "flow": flow}))
    before = len(turns)
    if act == "office":
        _ok(_call(server, "agency.office.post", {"team_id": team["id"], "text": "@Writer sigue"}))
    elif act == "errand":
        errand = {"title": "Otra cosa", "to_agent_id": writer["id"]}
        _ok(_call(server, "agency.errand.create", {"team_id": team["id"], "errand": errand}))
    elif act == "retry":
        _ok(_call(server, "agency.errand.retry", {"errand_id": held[team["id"]]}))
    else:
        _ok(_call(server, "agency.flow.start", {"team_id": team["id"], "flow_id": "Pieza"}))
    server._teams.tick()
    started = {t["session_id"] for t in turns[before:]}
    assert started and started <= _sessions(team)
    # That team works again, with what the stop blocked or paused of it.
    assert _status(server, held[team["id"]]) in ("pending", "in_progress")
    schedules = server._services.ctx.schedule_repo
    assert schedules.get(rule)["enabled"] is True
    # The other team stays stopped until «Reanudar»; the Agency says it is stopped.
    assert _status(server, held[other["id"]]) == "blocked"
    assert schedules.get(other_rule)["enabled"] is False
    assert _ok(_call(server, "agency.status", {}))["stopped"] is True
    assert _halted(server) == {team["id"]: False, other["id"]: True}
    # «Reanudar» puts the rest back to work.
    _ok(_call(server, "agency.resume", {}))
    assert _status(server, held[other["id"]]) == "in_progress"
    assert _halted(server) == {team["id"]: False, other["id"]: False}


def test_a_refused_owner_request_resumes_nothing(server, turns, monkeypatch) -> None:
    team, other, held, (rule, _other_rule), _agents = _two_stopped_teams(server, turns, monkeypatch)
    before = len(turns)
    for method, params in (
        ("agency.office.post", {"team_id": team["id"], "text": "   "}),
        ("agency.errand.create", {"team_id": team["id"], "errand": {"title": ""}}),
        ("agency.flow.start", {"team_id": team["id"], "flow_id": "No existe"}),
        ("agency.errand.retry", {"errand_id": "errand_nope"}),
    ):
        assert _call(server, method, params)["ok"] is False, method
    server._teams.tick()
    assert turns[before:] == []
    assert _status(server, held[team["id"]]) == "blocked"
    assert server._services.ctx.schedule_repo.get(rule)["enabled"] is False
    assert _halted(server) == {team["id"]: True, other["id"]: True}


def test_a_new_stop_all_stops_a_team_the_owner_went_back_to_work_in(
    server, turns, monkeypatch
) -> None:
    team, other, _held, _rules, _agents = _two_stopped_teams(server, turns, monkeypatch)
    _ok(_call(server, "agency.office.post", {"team_id": team["id"], "text": "Sigan"}))
    assert _halted(server)[team["id"]] is False
    _ok(_call(server, "agency.stop_all", {}))
    assert _halted(server) == {team["id"]: True, other["id"]: True}
    before = len(turns)
    server._teams.tick()
    assert turns[before:] == []


def test_a_team_or_agent_is_deleted_only_archived_and_takes_what_is_only_its(
    server, turns, monkeypatch
) -> None:
    team, writer, image, _video = _studio(server)
    pw = _post(team, writer)
    rule = _rule_in_post(server, writer, pw)
    refused = _call(server, "agency.team.delete", {"team_id": team["id"]})
    assert refused["ok"] is False
    monkeypatch.setattr(server._turns, "cancel_turn", lambda sid, **kw: None)
    _ok(_call(server, "agency.team.archive", {"team_id": team["id"]}))
    gone = _ok(_call(server, "agency.team.delete", {"team_id": team["id"]}))
    assert gone["deleted_rules"] == 1 and gone["deleted_sessions"] >= 3
    assert server._services.ctx.team_repo.get(team["id"]) is None
    assert server._services.ctx.schedule_repo.get(rule) is None
    # An agent: archived first, then its conversations and rules go with it.
    refused = _call(server, "agency.agent.delete", {"agent_id": image["id"]})
    assert refused["ok"] is False
    _ok(_call(server, "agency.agent.archive", {"agent_id": image["id"]}))
    direct = image["session_id"]
    deleted = _ok(_call(server, "agency.agent.delete", {"agent_id": image["id"]}))
    assert deleted["deleted"] == image["id"]
    assert server._services.ctx.agency_repo.get(image["id"]) is None
    assert server._services.ctx.session_repo.get(direct) is None


def test_saving_the_agency_settings_keeps_a_stopped_team_stopped(
    server, turns, monkeypatch
) -> None:
    team, *_ = _studio(server)
    monkeypatch.setattr(server._turns, "cancel_turn", lambda sid, **kw: None)
    _ok(_call(server, "agency.team.stop", {"team_id": team["id"]}))
    _ok(_call(server, "agency.settings.set", {"errand_mode": "turn"}))
    teams = {t["id"]: t for t in _ok(_call(server, "agency.team.list", {}))["teams"]}
    assert teams[team["id"]]["stopped"] is True


# -- phase 1 of the Agency replan (22-oct) -----------------------------------------------------


def test_an_owner_message_naming_nobody_goes_to_the_chief(server, turns) -> None:
    team, writer, image, _video = _studio(server)
    assert team["chief_agent_id"] == writer["id"]
    before = len(turns)
    _ok(_call(server, "agency.office.post", {"team_id": team["id"], "text": "Equipo, empiecen"}))
    woken = turns[before:]
    assert [t["session_id"] for t in woken] == [_post(team, writer)]
    assert "as its chief, it comes to you" in woken[0]["message"]
    # Naming someone still goes straight to them, not to the chief.
    before = len(turns)
    _ok(_call(server, "agency.office.post", {"team_id": team["id"], "text": "@Image hola"}))
    assert [t["session_id"] for t in turns[before:]] == [_post(team, image)]


def test_queued_turns_survive_a_restart_and_a_stop(
    server, turns, services, tmp_path, monkeypatch
) -> None:
    """Queued mentions lived only in memory: a restart or a stop lost them (22-oct)."""
    from rinari.engine_protocol.server import EngineServer

    team, writer, image, _video = _studio(server)
    pi = _post(team, image)
    _ok(
        _call(server, "agency.office.post", {"team_id": team["id"], "text": "@Writer @Image hagan"})
    )
    # Image is busy with another turn: Writer's mention of it waits in the queue.
    server._teams.post_message(
        team, "@Image ¿y la imagen?", author_agent_id=writer["id"], chain_id=None, hop=1
    )
    assert server._teams._mentions.get(pi)
    queued = list(server._teams._mentions[pi])
    # A stop keeps the queue; resuming carries on with it.
    monkeypatch.setattr(server._turns, "cancel_turn", lambda sid, **kw: None)
    _ok(_call(server, "agency.team.stop", {"team_id": team["id"]}))
    assert server._teams._mentions.get(pi) == queued
    # A new Engine on the same home finds it again.
    again = EngineServer(services, user_home=tmp_path / "home2")
    try:
        again._teams._recover()
        assert [m["message"]["text"] for m in again._teams._mentions.get(pi, [])] == [
            m["message"]["text"] for m in queued
        ]
    finally:
        again.close()


def test_changing_the_card_reaches_the_agents_posts(server, turns) -> None:
    """A post kept the model and permission the card had when the agent joined."""
    team, writer, *_ = _studio(server)
    pw = _post(team, writer)
    _ok(
        _call(
            server,
            "agency.agent.update",
            {"agent_id": writer["id"], "patch": {"permission_profile": "read-only"}},
        )
    )
    record = server._services.sessions.show(pw)
    assert record.permission_profile == "read-only"
    assert server._services.sessions.show(writer["session_id"]).permission_profile == "read-only"


def _over_budget(server, monkeypatch, sessions):
    """Turns of these sessions are refused by a budget, as the Engine refuses them."""
    from rinari.engine_protocol.errors import AGENT_OVER_BUDGET, EngineProtocolError

    real = server._turns.start_turn

    def start(session_id, message, **kwargs):
        if session_id in sessions:
            raise EngineProtocolError(AGENT_OVER_BUDGET, "Image used today's budget.")
        return real(session_id, message, **kwargs)

    monkeypatch.setattr(server._turns, "start_turn", start)


def test_work_held_by_a_budget_is_tried_again_on_its_own(server, turns, monkeypatch) -> None:
    """A budget left errands blocked until the owner pressed «Reintentar» (22-oct)."""
    import rinari.engine_protocol.agency_teams as board

    team, _writer, image, _video = _studio(server)
    pi = _post(team, image)
    blocked = {pi}
    _over_budget(server, monkeypatch, blocked)
    errand = {"title": "La imagen", "to_agent_id": image["id"]}
    made = _ok(_call(server, "agency.errand.create", {"team_id": team["id"], "errand": errand}))
    repo = server._services.ctx.team_repo
    held = repo.errand(made["errand"]["id"])
    assert held["status"] == "blocked" and "budget" in held["return_reason"]
    assert held["halted"]["retry"] == "budget"
    # Still over budget: nothing happens before its time.
    server._teams.tick()
    assert repo.errand(held["id"])["status"] == "blocked"
    # The budget allows it again (a new day): the next try starts it.
    blocked.clear()
    monkeypatch.setattr(board, "RETRY_BUDGET_S", 0)
    saved = repo.errand(held["id"])
    repo.save_errand(held["id"], {**saved, "halted": {**saved["halted"], "retry_at": 0}})
    server._teams.tick()
    assert repo.errand(held["id"])["status"] == "in_progress"
    assert turns[-1]["session_id"] == pi


def test_a_failed_errand_is_tried_once_more_and_then_stays_blocked(server, turns) -> None:
    team, _writer, image, _video = _studio(server)
    pi = _post(team, image)
    errand = {"title": "La imagen", "to_agent_id": image["id"]}
    made = _ok(_call(server, "agency.errand.create", {"team_id": team["id"], "errand": errand}))
    repo = server._services.ctx.team_repo
    errand_id = made["errand"]["id"]
    _finish(server, pi, name="turn.failed", error={"message": "provider down"})
    first = repo.errand(errand_id)
    assert first["status"] == "blocked" and first["halted"]["retry"] == "failure"
    repo.save_errand(errand_id, {**first, "halted": {**first["halted"], "retry_at": 0}})
    server._teams.tick()
    assert repo.errand(errand_id)["status"] == "in_progress"
    _finish(server, pi, name="turn.failed", error={"message": "provider down"})
    second = repo.errand(errand_id)
    assert second["status"] == "blocked" and second["halted"] is None


def test_a_mention_held_by_a_budget_waits_in_the_queue_and_is_told_once(
    server, turns, monkeypatch
) -> None:
    team, _writer, image, _video = _studio(server)
    pi = _post(team, image)
    _over_budget(server, monkeypatch, {pi})
    _ok(_call(server, "agency.office.post", {"team_id": team["id"], "text": "@Image la imagen"}))
    queued = server._teams._mentions.get(pi) or []
    assert len(queued) == 1 and queued[0]["retry_at"] > 0
    server._teams.tick()
    notices = [
        m
        for m in _office(server, team)
        if (m.get("notice") or {}).get("reason") == "could_not_start"
    ]
    assert len(notices) == 1


def test_a_rule_that_works_for_a_team_counts_against_its_budget(server, turns) -> None:
    team, writer, *_ = _studio(server)
    task = server._services.schedules.create(
        {
            "name": "Resumen",
            "kind": "agent",
            "schedule": {"kind": "daily", "time": "08:00"},
            "prompt": "Resume",
            "agent_id": writer["id"],
            "deliver_to": {"kind": "office", "team": "Estudio"},
        }
    )
    run = server._schedule.run_now(task["id"])["run"]
    session_id = server._services.ctx.schedule_repo.run(run["id"])["session_id"]
    assert server._services.sessions.show(session_id).team_id == team["id"]


def test_a_post_reads_its_office_further_back_whole(server, turns) -> None:
    """The prompt carries the last 8 to 12 lines, cut at 400 characters (22-oct)."""
    team, writer, image, _video = _studio(server)
    long = "Guion: " + "el zorro corre. " * 60
    _ok(_call(server, "agency.office.post", {"team_id": team["id"], "text": long}))
    for n in range(40):
        server._teams.post_message(
            team, f"nota {n}", author_agent_id=writer["id"], chain_id=None, hop=1, wake=False
        )
    read = _tools(server, _post(team, image))["office.read"].handler
    page = read({"limit": 20}, None)
    assert page.ok and len(page.data["messages"]) == 20 and page.data["more"] is True
    assert page.data["messages"][-1]["line"].endswith("nota 39")
    older = read({"limit": 100, "before": page.data["messages"][0]["id"]}, None)
    first = older.data["messages"][0]["line"]
    assert first.endswith(long.strip()) and older.data["more"] is False
