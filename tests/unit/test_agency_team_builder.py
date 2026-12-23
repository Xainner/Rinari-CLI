"""«Arma tu equipo con Rinari»: a description becomes a proposal the owner reviews,
and the confirmed proposal becomes the team, all at once or nothing."""

# The fixtures are imported from test_agency_teams, so pytest sees them as arguments.
# ruff: noqa: F811

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import pytest

from rinari.agency.plan import (
    Inventory,
    PlanError,
    parse_json,
    pending_pieces,
    questions_of,
    validate_plan,
)
from rinari.agency.templates import templates
from rinari.mcp import catalog
from rinari.mcp.oauth import OAuthStore
from rinari.mcp.transport import TransportError
from rinari.models.types import ModelResponse, StopReason
from tests.unit.test_agency_teams import (  # noqa: F401  (fixtures)
    _agent,
    _call,
    _no_background_board,
    _ok,
    server,
    services,
    turns,
)
from tests.unit.test_mcp_background import FailingTransport, FakeServer, wait_for

EVERY_DAY = {"kind": "daily", "time": "09:00"}


@dataclass
class _Caller:
    answers: list[str]
    model_id: str = "fake"

    def __post_init__(self) -> None:
        self.requests = []

    def invoke(self, request):
        self.requests.append(request)
        return ModelResponse(content=self.answers.pop(0), stop_reason=StopReason.END_TURN)


def _event(server, names, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        for evt in server.drain_events():
            if evt.get("event") in names:
                return evt
        time.sleep(0.02)
    raise AssertionError(f"no {names}")


def _plan(**overrides):
    plan = {
        "team": {"name": "Facturas", "purpose": "Ordenar facturas", "chief": "lector"},
        "agents": [
            {"key": "lector", "name": "Lector", "role": "Lee", "instructions": "Lee."},
            {"key": "archivo", "name": "Archivo", "role": "Guarda", "instructions": "Guarda."},
        ],
        "flow": {
            "name": "Factura",
            "steps": [
                {"name": "Leer", "agents": ["lector"], "instructions": "Lee la factura"},
                {"name": "Guardar", "agents": ["@Archivo"], "instructions": "Guárdala"},
            ],
        },
        "routines": [
            {
                "name": "Cada día",
                "schedule": EVERY_DAY,
                "starts_flow": True,
                "input": "Las facturas nuevas",
            }
        ],
    }
    plan.update(overrides)
    return plan


# -- the proposal, checked -----------------------------------------------------------------


def test_a_proposal_keeps_only_what_the_inventory_has() -> None:
    inventory = Inventory(
        connectors={
            "correo": {"status": "connected", "about": "", "tools": []},
            "mi-github": {"status": "idle", "about": "", "tools": []},
        },
        catalog={"notion": {"name": "Notion", "description": ""}},
        catalog_added={"github": "mi-github"},
        tool_groups={"web": ["web.fetch"]},
    )
    raw = _plan()
    raw["agents"][0]["uses"] = [
        {"kind": "connector", "name": "correo"},
        {"kind": "catalog", "id": "notion"},
        {"kind": "catalog", "id": "github"},
        {"kind": "connector", "name": "drive-inventado"},
        {"kind": "tools", "group": "web"},
        {"kind": "tools", "group": "no-such-group"},
        {"kind": "missing", "need": "enviar SMS"},
    ]
    plan, notes = validate_plan(raw, inventory)
    uses = plan["agents"][0]["uses"]
    assert {"kind": "connector", "name": "correo"} in uses
    assert {"kind": "catalog", "id": "notion", "name": "Notion"} in uses
    # Already added from the catalog: it is the owner's connector.
    assert {"kind": "connector", "name": "mi-github"} in uses
    # Never kept as a connector that does not exist: a missing piece.
    assert {"kind": "missing", "need": "drive-inventado"} in uses
    assert {"kind": "tools", "group": "web"} in uses
    assert not any(u.get("group") == "no-such-group" for u in uses)
    assert any("drive-inventado" in note for note in notes)
    # Checked again (the review sends it back): the same, by the catalog id.
    again, _ = validate_plan(plan, inventory)
    assert again["agents"][0]["uses"] == uses
    assert [p["kind"] for p in pending_pieces(plan)] == ["catalog", "missing", "missing"]


def test_the_chief_is_one_of_the_agents_and_steps_name_them() -> None:
    plan, _ = validate_plan(_plan(), Inventory())
    assert plan["team"]["chief"] == "lector"
    assert [s["agents"] for s in plan["flow"]["steps"]] == [["lector"], ["archivo"]]
    assert all(s["approval"] == "auto" for s in plan["flow"]["steps"])
    no_chief = _plan(team={"name": "X", "chief": "nadie"})
    assert validate_plan(no_chief, Inventory())[0]["team"]["chief"] == "lector"


def test_the_chief_is_never_read_only() -> None:
    """G-4: a read-only chief could not create the routines the owner asked for."""
    raw = _plan()
    for agent in raw["agents"]:
        agent["permission_profile"] = "read-only"
    plan, notes = validate_plan(raw, Inventory())
    profiles = {a["key"]: a["permission_profile"] for a in plan["agents"]}
    assert profiles == {"lector": "workspace", "archivo": "read-only"}
    assert any("chief" in note for note in notes)


def test_a_slip_drops_its_part_and_never_the_whole_proposal() -> None:
    raw = _plan(
        routines=[
            {"name": "Mal", "schedule": {"kind": "daily", "time": "25:99"}, "starts_flow": True},
            {"name": "Sin agente", "schedule": EVERY_DAY, "prompt": "Algo"},
            {"name": "Revisa", "schedule": EVERY_DAY, "agent": "Archivo", "prompt": "Revisa"},
        ]
    )
    raw["team"]["work_folders"] = ["facturas", "C:/Facturas" if True else ""]
    raw["team"]["project_folder"] = "relativa/no"
    plan, notes = validate_plan(raw, Inventory())
    assert [r["name"] for r in plan["routines"]] == ["Revisa"]
    assert plan["routines"][0]["agent"] == "archivo"
    assert plan["team"]["work_folders"] == ["C:/Facturas"]
    assert plan["team"]["project_folder"] is None
    assert len(notes) >= 4
    with pytest.raises(PlanError):
        validate_plan({"agents": []}, Inventory())
    with pytest.raises(PlanError):
        validate_plan({"team": {}, "agents": [{"name": "A"}]}, Inventory())


def test_questions_and_json_in_prose_are_read() -> None:
    assert questions_of(parse_json('Aquí:\n```json\n{"questions": ["¿Dónde?"]}\n```')) == [
        "¿Dónde?"
    ]
    assert questions_of({"questions": ["a", "b", "c", "d"]}) == ["a", "b", "c"]
    with pytest.raises(PlanError):
        parse_json("nada")


def test_an_agent_the_owner_has_is_reused_or_suggested() -> None:
    inventory = Inventory(agents={"agt_1": {"name": "Revisora", "role": "", "connectors": []}})
    raw = _plan()
    raw["agents"][0]["reuse"] = "Revisora"
    raw["agents"][1]["suggest_reuse"] = "revisora"
    plan, _ = validate_plan(raw, inventory)
    first, second = plan["agents"]
    assert first["reuse_agent_id"] == "agt_1" and first["reuse"] is True
    # Suggested: the owner decides before anything is created.
    assert second["reuse_agent_id"] == "agt_1" and second["reuse"] is None
    raw["agents"][1] = {**second, "reuse": False}
    assert (
        validate_plan({**plan, "agents": [first, raw["agents"][1]]}, inventory)[0]["agents"][1][
            "reuse"
        ]
        is False
    )


def test_every_template_is_a_proposal_too() -> None:
    for language in ("en", "es"):
        for item in templates(language):
            plan, notes = validate_plan(item["plan"], Inventory())
            assert notes == [], (item["id"], notes)
            assert plan["flow"] and plan["team"]["manual"]
            assert plan["team"]["chief"] == plan["agents"][0]["key"]
            assert all(step["approval"] == "auto" for step in plan["flow"]["steps"])


# -- the draft -----------------------------------------------------------------------------


def test_the_proposal_arrives_as_an_event_after_one_repair_and_creates_nothing(
    server, monkeypatch
) -> None:
    import json

    caller = _Caller(["No sé hacer eso.", json.dumps(_plan())])
    monkeypatch.setattr(server._planner, "_caller", lambda ref: caller)
    started = _ok(_call(server, "agency.team.draft", {"description": "ordena mis facturas"}))
    ready = _event(server, {"agency.team_draft.ready", "agency.team_draft.failed"})
    assert ready["event"] == "agency.team_draft.ready", ready
    assert ready["payload"]["job_id"] == started["job_id"]
    assert ready["payload"]["kind"] == "plan"
    assert ready["payload"]["plan"]["team"]["name"] == "Facturas"
    # One repair round: the model was told what was wrong with its first answer.
    assert len(caller.requests) == 2
    assert "cannot be used" in caller.requests[1].messages[-1].content
    # Providers that route by session (OpenCode Go) need one on every call.
    assert {request.session_id for request in caller.requests} == {started["job_id"]}
    # The description goes as the owner's message, the inventory in the system one.
    assert "ordena mis facturas" in caller.requests[0].messages[1].content
    assert "inventory" in caller.requests[0].messages[0].content.lower()
    assert server._services.agency.list(None) == []
    assert _ok(_call(server, "agency.team.list"))["teams"] == []


def test_unclear_work_gets_questions_and_a_second_failure_is_said(server, monkeypatch) -> None:
    caller = _Caller(['{"questions": ["¿En qué carpeta?"]}'])
    monkeypatch.setattr(server._planner, "_caller", lambda ref: caller)
    _ok(_call(server, "agency.team.draft", {"description": "guárdalas en mi carpeta"}))
    asked = _event(server, {"agency.team_draft.ready", "agency.team_draft.failed"})
    assert asked["payload"]["kind"] == "questions"
    assert asked["payload"]["questions"] == ["¿En qué carpeta?"]

    monkeypatch.setattr(server._planner, "_caller", lambda ref: _Caller(["no", "tampoco"]))
    _ok(_call(server, "agency.team.draft", {"description": "algo"}))
    failed = _event(server, {"agency.team_draft.ready", "agency.team_draft.failed"})
    assert failed["event"] == "agency.team_draft.failed"


def test_a_draft_needs_a_description_and_a_model(server, monkeypatch) -> None:
    assert _call(server, "agency.team.draft", {"description": " "})["ok"] is False
    monkeypatch.setattr(server._services.providers, "current", lambda: None)
    refused = _call(server, "agency.team.draft", {"description": "un equipo"})
    assert refused["ok"] is False and "provider" in refused["error"]["message"]


# -- creating it ---------------------------------------------------------------------------


def test_apply_creates_the_team_its_flow_and_routine_with_the_chief(server, tmp_path) -> None:
    out = tmp_path / "salidas" / "facturas"
    raw = _plan()
    raw["team"]["work_folders"] = [str(out)]
    result = _ok(_call(server, "agency.team.apply", {"plan": raw}))
    team = result["team"]
    agents = {a["name"]: a for a in server._services.agency.list(None)}
    assert set(agents) == {"Lector", "Archivo"}
    assert team["chief_agent_id"] == agents["Lector"]["id"]
    assert set(team["members"]) == {agents["Lector"]["id"], agents["Archivo"]["id"]}
    # The named folder exists and is trusted: the team writes there without asking.
    assert out.is_dir() and team["folders"] == [str(out.resolve())]
    assert server._services.trust.status(out).state == "trusted"
    flows = _ok(_call(server, "agency.flow.list", {"team_id": team["id"]}))["flows"]
    assert [f["name"] for f in flows] == ["Factura"]
    assert flows[0]["steps"][1]["agents"] == [agents["Archivo"]["id"]]
    routines = _ok(_call(server, "agency.routine.list", {"team_id": team["id"]}))["routines"]
    (routine,) = routines
    assert routine["kind"] == "flow" and routine["enabled"] is True
    assert routine["flow"]["id"] == flows[0]["id"]
    assert result["setup"] == []


def test_the_project_folder_becomes_the_teams_project(server, tmp_path) -> None:
    folder = tmp_path / "repo"
    raw = _plan()
    raw["team"]["project_folder"] = str(folder)
    team = _ok(_call(server, "agency.team.apply", {"plan": raw}))["team"]
    project = server._services.projects.get(team["project_id"])
    assert project.canonical_root == str(folder.resolve())
    # A second team in the same folder takes the same project.
    raw["team"]["name"] = "Otro"
    again = _ok(_call(server, "agency.team.apply", {"plan": raw}))["team"]
    assert again["project_id"] == team["project_id"]


def test_a_suggested_agent_waits_for_the_owners_choice(server) -> None:
    mine = _agent(server, "Revisora")
    raw = _plan()
    raw["agents"][1]["suggest_reuse"] = "Revisora"
    refused = _call(server, "agency.team.apply", {"plan": raw})
    assert refused["ok"] is False and "reuse" in refused["error"]["message"]
    assert len(server._services.agency.list(None)) == 1
    plan = _ok(_call(server, "agency.team.check", {"plan": raw}))["plan"]
    plan["agents"][1]["reuse"] = True
    result = _ok(_call(server, "agency.team.apply", {"plan": plan}))
    assert mine["id"] in result["team"]["members"]
    assert result["created_agents"] and mine["id"] not in result["created_agents"]
    assert len(server._services.agency.list(None)) == 2


def test_a_failure_undoes_everything_it_made(server, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise ValueError("schedule store is down")

    monkeypatch.setattr(server._teams.work, "create_flow_routine", boom)
    refused = _call(server, "agency.team.apply", {"plan": _plan()})
    assert refused["ok"] is False and "schedule store is down" in refused["error"]["message"]
    assert server._services.agency.list(None, include_archived=True) == []
    assert server._services.teams.list(None, include_archived=True) == []


# -- a reused read-only agent as the chief (G-4, 0.4.6) ---------------------------------------


def _reader_elsewhere(server):
    """A read-only agent the owner has, already working in another team."""
    reader = _agent(server, "Revisora", permission_profile="read-only")
    helper = _agent(server, "Ayudante")
    other = _ok(
        _call(
            server,
            "agency.team.create",
            {"team": {"name": "Otro", "members": [helper["id"], reader["id"]]}},
        )
    )["team"]
    raw = _plan()
    raw["agents"][0]["reuse"] = "Revisora"
    return reader, other, raw


def _mode(server, session_id: str) -> str:
    return server._services.sessions.show(session_id).permission_profile


def _post_of(team, agent_id: str) -> str:
    return next(p["session_id"] for p in team["posts"] if p["agent_id"] == agent_id)


def test_a_reused_read_only_chief_keeps_its_card_and_works_in_its_post(server) -> None:
    reader, other, raw = _reader_elsewhere(server)
    team = _ok(_call(server, "agency.team.apply", {"plan": raw}))["team"]
    assert team["chief_agent_id"] == reader["id"]
    # Its card, its direct chat and its post in the other team stay read-only.
    assert server._services.agency.get(reader["id"])["permission_profile"] == "read-only"
    assert _mode(server, reader["session_id"]) == "read-only"
    assert _mode(server, _post_of(other, reader["id"])) == "read-only"
    # As this team's chief it works in the project (G-4).
    assert _mode(server, _post_of(team, reader["id"])) == "workspace"


def test_a_chief_stored_with_the_former_name_of_read_only_works_in_its_post_too(server) -> None:
    reader, _other, raw = _reader_elsewhere(server)
    server._services.ctx.db.execute(
        "UPDATE agency_agents SET permission_profile = 'safe' WHERE id = ?", (reader["id"],)
    )
    team = _ok(_call(server, "agency.team.apply", {"plan": raw}))["team"]
    assert _mode(server, _post_of(team, reader["id"])) == "workspace"


def test_a_failed_build_leaves_a_reused_chief_as_it_was(server, monkeypatch) -> None:
    reader, other, raw = _reader_elsewhere(server)

    def boom(*args, **kwargs):
        raise ValueError("schedule store is down")

    monkeypatch.setattr(server._teams.work, "create_flow_routine", boom)
    assert _call(server, "agency.team.apply", {"plan": raw})["ok"] is False
    assert server._services.agency.get(reader["id"])["permission_profile"] == "read-only"
    assert _mode(server, _post_of(other, reader["id"])) == "read-only"
    assert [t["name"] for t in server._services.teams.list(None, include_archived=True)] == ["Otro"]


def test_editing_a_read_only_chiefs_card_keeps_its_post_working(server) -> None:
    reader, other, raw = _reader_elsewhere(server)
    team = _ok(_call(server, "agency.team.apply", {"plan": raw}))["team"]
    # The agent form always sends the permission mode with the card.
    patch = {"role": "Revisa", "permission_profile": "read-only"}
    _ok(_call(server, "agency.agent.update", {"agent_id": reader["id"], "patch": patch}))
    assert _mode(server, _post_of(team, reader["id"])) == "workspace"
    assert _mode(server, _post_of(other, reader["id"])) == "read-only"
    assert _mode(server, reader["session_id"]) == "read-only"


# -- «To get started» ----------------------------------------------------------------------


def _with_pieces():
    raw = _plan()
    raw["agents"][1]["uses"] = [
        {"kind": "catalog", "id": "notion"},
        {"kind": "missing", "need": "enviar SMS"},
    ]
    return raw


def test_pending_pieces_hold_the_routine_and_the_flow_until_they_are_done(server) -> None:
    result = _ok(_call(server, "agency.team.apply", {"plan": _with_pieces()}))
    team, setup = result["team"], result["setup"]
    assert [(p["kind"], p["status"], p["agent"]) for p in setup] == [
        ("catalog", "pending", "Archivo"),
        ("missing", "pending", "Archivo"),
    ]
    (routine,) = _ok(_call(server, "agency.routine.list", {"team_id": team["id"]}))["routines"]
    assert routine["enabled"] is False
    flow = _ok(_call(server, "agency.flow.list", {"team_id": team["id"]}))["flows"][0]
    started = _call(
        server, "agency.flow.start", {"team_id": team["id"], "flow_id": flow["id"], "input": "x"}
    )
    assert started["ok"] is False

    for piece in setup:
        after = _ok(
            _call(
                server,
                "agency.team.setup.resolve",
                {"team_id": team["id"], "item_id": piece["id"], "action": "manual"},
            )
        )
    assert all(item["status"] == "done" for item in after["setup"])
    (routine,) = _ok(_call(server, "agency.routine.list", {"team_id": team["id"]}))["routines"]
    assert routine["enabled"] is True


class _Services:
    """The servers behind the connectors: each one wants a sign-in to say anything, but
    those in `open_to_anyone`, which list their tools without one."""

    def __init__(self, server) -> None:
        self.server = server
        self.open_to_anyone: set[str] = set()
        self.answers = FakeServer()

    def transport(self, row):
        signed_in = OAuthStore(self.server._services.credentials, row["id"]).load_tokens()
        if signed_in or row["name"] in self.open_to_anyone:
            return self.answers.transport()
        return FailingTransport(
            TransportError(
                "TRANSPORT_AUTH",
                "this server is not signed in",
                http_status=401,
                hint="oauth_required",
            )
        )


@pytest.fixture
def connectors(server, monkeypatch):
    """Connectors connect by themselves, as in a serving Engine; nothing leaves the test."""
    behind = _Services(server)
    mcp = server._services.mcp
    monkeypatch.setattr(mcp, "_transport_for", behind.transport)
    mcp.start_background()
    return behind


def _notion_url() -> str:
    return next(entry for entry in catalog.entries() if entry["id"] == "notion")["server"]["url"]


def _add(server, name, *, url=None, owner=None):
    """The owner adds a connector that needs a sign-in, as the catalog does."""
    fields = {"transport": "http", "url": url or _notion_url(), "auth": {"kind": "oauth"}}
    _ok(_call(server, "mcp.create", {"name": name, **fields, "owner": owner}))
    assert wait_for(lambda: _state(server, name) in ("connected", "error"))


def _state(server, name):
    mcp = server._services.mcp
    return mcp.status(mcp.show(name))["status"]


def _sign_in(server, name):
    """What a sign-in does when the browser comes back: keep the tokens and say so."""
    row = server._services.mcp.show(name)
    OAuthStore(server._services.credentials, row["id"]).save_tokens({"access_token": "a-token"})
    server._mcp_auth._on_event(
        "mcp.auth.finished", {"name": name, "flow_id": "flow-1", "outcome": "signed_in"}
    )


def _made(server, uses, **overrides):
    """A team whose second agent uses that, with a routine a day."""
    raw = _plan(**overrides)
    raw["agents"][1]["uses"] = uses
    return _ok(_call(server, "agency.team.apply", {"plan": raw}))["team"]


def _piece(server, team):
    """The team's only piece as it is kept: asking for the list looks at it again."""
    (piece,) = server._services.teams.get(team["id"])["setup"]
    return piece


def _asked(server, team):
    (piece,) = _ok(_call(server, "agency.team.setup.get", {"team_id": team["id"]}))["setup"]
    return piece


def _routine(server, team):
    (routine,) = _ok(_call(server, "agency.routine.list", {"team_id": team["id"]}))["routines"]
    return routine


def _settled(server, team) -> bool:
    return wait_for(lambda: _piece(server, team)["status"] == "done") and wait_for(
        lambda: _routine(server, team)["enabled"]
    )


NOTION = [{"kind": "catalog", "id": "notion"}]
SMS = [{"kind": "missing", "need": "enviar SMS"}]


@pytest.mark.parametrize("open_to_anyone", [False, True], ids=["refuses", "lists-its-tools"])
def test_a_piece_waits_for_the_sign_in_of_its_connector(server, connectors, open_to_anyone) -> None:
    team = _made(server, NOTION)
    if open_to_anyone:
        connectors.open_to_anyone.add("notion-equipo")
    _add(server, "notion-equipo", owner=f"team:{team['id']}")
    # Added and on is not signed in, not even when the server lists its tools to anyone.
    assert _state(server, "notion-equipo") == ("connected" if open_to_anyone else "error")
    assert _asked(server, team)["status"] == "pending"
    assert _routine(server, team)["enabled"] is False

    server.drain_events()
    _sign_in(server, "notion-equipo")
    # Nobody asks for the list again: it is settled when the connector connects.
    assert _settled(server, team)
    assert _piece(server, team)["resolution"] == "connected:notion-equipo"
    said = [(e["event"], e["payload"].get("team_id")) for e in server.drain_events()]
    assert ("agency.team.changed", team["id"]) in said


def test_a_connector_not_tried_yet_settles_its_piece_when_it_answers(server, connectors) -> None:
    team = _made(server, NOTION)
    connectors.open_to_anyone.add("mi-notion")
    connectors.answers.gate = threading.Event()
    # Added from a terminal: this Engine did not hear it, and it needs no sign-in.
    server._services.ctx.mcp_server_repo.add(
        "mcp_notion", name="mi-notion", transport="http", url=_notion_url()
    )
    assert _state(server, "mi-notion") == "idle"
    assert _asked(server, team)["status"] == "pending"
    assert _asked(server, team)["status"] == "pending"  # still connecting
    assert _routine(server, team)["enabled"] is False

    connectors.answers.gate.set()
    assert _settled(server, team)
    # A connector of everyone reaches this team's posts as the team's.
    assert "mi-notion" in server._services.teams.get(team["id"])["connectors"]


def test_an_assigned_connector_settles_its_piece_once_it_is_ready(server, connectors) -> None:
    team = _made(server, SMS)
    _add(server, "mensajes", url="https://sms.example.com/mcp")
    params = {"team_id": team["id"], "item_id": "piece-1", "action": "assign"}
    after = _ok(_call(server, "agency.team.setup.resolve", {**params, "connector": "mensajes"}))
    (piece,) = after["setup"]
    assert (piece["status"], piece["connector"]) == ("pending", "mensajes")
    assert "mensajes" in server._services.teams.get(team["id"])["connectors"]
    assert _routine(server, team)["enabled"] is False
    _sign_in(server, "mensajes")
    assert _settled(server, team)
    assert _piece(server, team)["resolution"] == "assigned:mensajes"

    # One that works already settles it at once.
    other = _made(server, SMS)
    params["team_id"] = other["id"]
    after = _ok(_call(server, "agency.team.setup.resolve", {**params, "connector": "mensajes"}))
    assert after["setup"][0]["status"] == "done"
    assert _routine(server, other)["enabled"] is True


def test_an_account_of_another_team_covers_no_piece(server, connectors) -> None:
    team, other = _made(server, NOTION), _made(server, SMS)
    _add(server, "notion-otro", owner=f"team:{other['id']}")
    _sign_in(server, "notion-otro")
    assert wait_for(lambda: _state(server, "notion-otro") == "connected")
    assert _asked(server, team)["status"] == "pending"
    params = {"team_id": team["id"], "item_id": "piece-1", "action": "assign"}
    refused = _call(server, "agency.team.setup.resolve", {**params, "connector": "notion-otro"})
    assert refused["ok"] is False and "notion-otro" in refused["error"]["message"]
    assert _piece(server, team)["status"] == "pending"
    assert "notion-otro" not in server._services.teams.get(team["id"])["connectors"]


def test_a_team_made_with_a_signed_out_connector_waits_for_its_sign_in(server, connectors) -> None:
    _add(server, "notion-ana")
    _add(server, "notion-tienda")
    _sign_in(server, "notion-tienda")
    assert wait_for(lambda: _state(server, "notion-tienda") == "connected")
    raw = _plan()
    raw["agents"][1]["uses"] = [{"kind": "connector", "name": "notion-ana"}]
    # The review says so before anything is made.
    assert _ok(_call(server, "agency.team.check", {"plan": raw}))["pending"] == [
        {
            "agent": "archivo",
            "kind": "catalog",
            "catalog_id": "notion",
            "name": "Notion",
            "connector": "notion-ana",
        }
    ]
    team = _ok(_call(server, "agency.team.apply", {"plan": raw}))["team"]
    # The other account works, but it is not the one that was chosen.
    assert _asked(server, team)["status"] == "pending"
    assert _routine(server, team)["enabled"] is False
    assert "notion-tienda" not in server._services.teams.get(team["id"])["connectors"]
    _sign_in(server, "notion-ana")
    assert _settled(server, team)
    assert _piece(server, team)["resolution"] == "connected:notion-ana"


@pytest.mark.parametrize(
    ("stop", "resume", "paused_by"),
    [
        ("agency.team.stop", "agency.team.resume", "team_stopped"),
        ("agency.team.archive", "agency.team.unarchive", "team_archived"),
        ("agency.stop_all", "agency.resume", "agency_stop"),
    ],
)
def test_the_last_piece_starts_nothing_in_a_team_that_is_stopped(
    server, turns, stop, resume, paused_by
) -> None:
    daily = {"name": "Cada día", "schedule": EVERY_DAY, "agent": "archivo", "prompt": "Ordena."}
    team = _made(server, SMS, routines=[daily])
    _ok(_call(server, stop, {"team_id": team["id"]}))
    done = {"team_id": team["id"], "item_id": "piece-1", "action": "manual"}
    assert _ok(_call(server, "agency.team.setup.resolve", done))["setup"][0]["status"] == "done"
    routine = _routine(server, team)
    assert (routine["enabled"], routine["paused_by"]) == (False, paused_by)
    _ok(_call(server, resume, {"team_id": team["id"]}))
    assert _routine(server, team)["enabled"] is True


def test_a_team_back_from_the_archive_finds_its_connector_ready(server, connectors) -> None:
    team = _made(server, NOTION)
    _ok(_call(server, "agency.team.archive", {"team_id": team["id"]}))
    _add(server, "mi-notion")
    _sign_in(server, "mi-notion")
    assert wait_for(lambda: _state(server, "mi-notion") == "connected")
    assert _piece(server, team)["status"] == "pending"  # archived, it takes no changes
    _ok(_call(server, "agency.team.unarchive", {"team_id": team["id"]}))
    assert _piece(server, team)["status"] == "done"
    assert _routine(server, team)["enabled"] is True


def test_a_flow_routine_starts_the_flow_with_no_model(server, turns) -> None:
    team = _ok(_call(server, "agency.team.apply", {"plan": _plan()}))["team"]
    (routine,) = _ok(_call(server, "agency.routine.list", {"team_id": team["id"]}))["routines"]
    ran = _ok(_call(server, "schedule.run_now", {"task_id": routine["id"]}))
    assert ran
    runs = server._services.ctx.team_repo.flow_runs(team["id"])
    assert len(runs) == 1 and runs[0]["input"] == "Las facturas nuevas"
    # The first step went to its agent's post; no one was asked to start the flow.
    assert len(turns) == 1 and "Las facturas nuevas" in turns[0]["message"]


def test_a_post_writes_in_its_teams_work_folders(server, tmp_path) -> None:
    from rinari.cli.agent_runtime import _team_folders

    out = tmp_path / "salida"
    raw = _plan()
    raw["team"]["work_folders"] = [str(out)]
    team = _ok(_call(server, "agency.team.apply", {"plan": raw}))["team"]
    services = server._services
    post = services.sessions.show(team["posts"][0]["session_id"])
    assert _team_folders(services, post) == (out.resolve(),)
    services.trust.remove(out)
    assert _team_folders(services, post) == ()
