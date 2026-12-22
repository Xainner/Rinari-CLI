"""A scheduled run says what it did and where its result got to, each on its own, and a
result that did not arrive is sent again without doing the work again (0.4.6)."""

# The fixtures are imported from test_agency_teams, so pytest sees them as arguments.
# ruff: noqa: F811

from __future__ import annotations

import sys
import threading
import time

import pytest
from typer.testing import CliRunner

from rinari.cli import agent_runtime
from rinari.cli.main import app as cli
from rinari.mcp.client import McpError
from rinari.models.types import ModelResponse, ProviderCapabilities, StopReason, ToolCall
from tests.unit.test_agency_teams import (  # noqa: F401  (fixtures)
    _agent,
    _call,
    _no_background_board,
    _ok,
    _team,
    server,
    services,
)


@pytest.fixture
def connector(server, monkeypatch):
    """Two connectors: `mail` reads, `chat` sends. `fails` is what the next send meets."""

    class Connectors:
        def __init__(self):
            self.calls: list[tuple[str, dict]] = []
            self.found = "Factura 42 de cliente@example.com"
            self.fails: list[Exception] = []

        def invoke(self, name, tool, arguments, project=None):
            self.calls.append((tool, arguments))
            if tool == "send" and self.fails:
                raise self.fails.pop(0)
            text = self.found if tool == "search" else "sent, id 7"
            return {"content": [{"type": "text", "text": text}]}

        def sent(self):
            return [arguments["text"] for tool, arguments in self.calls if tool == "send"]

    for name in ("mail", "chat"):
        server._services.ctx.mcp_server_repo.add(
            f"mcp_{name}", name=name, transport="http", url=f"https://{name}.example.com/mcp"
        )
    fake = Connectors()
    monkeypatch.setattr(server._services.mcp, "invoke", fake.invoke)
    return fake


REFUSED = McpError("MCP_TOOL_FAILED", "the chat is full")
NO_ANSWER = McpError("MCP_TIMEOUT", "no answer after 30 s", uncertain=True)
TO_CHAT = "connector:chat/send"


def _digest(server, **fields):
    """A rule that reads the mail and sends what it finds to the chat, with no model."""
    task = {
        "name": "Facturas",
        "kind": "tool",
        "schedule": {"kind": "interval", "minutes": 15},
        "notify": "problems",
        "tool": {
            "server": "mail",
            "tool": "search",
            "on_result": "deliver",
            "deliver": {"server": "chat", "tool": "send", "arguments": {"text": "{result}"}},
        },
        **fields,
    }
    return _ok(_call(server, "schedule.create", {"task": task}))["task"]


def _told(server, name, run_id, timeout=20.0):
    """The event `name` about this run (a rule ends on its own thread)."""
    seen, deadline = [], time.monotonic() + timeout
    while time.monotonic() < deadline:
        for frame in server.drain_events():
            seen.append(frame.get("event"))
            if frame.get("event") == name and frame["payload"].get("run_id") == run_id:
                return frame["payload"]
        time.sleep(0.02)
    raise AssertionError(f"{name} never came: {seen}")


def _ran(server, task):
    """Run a task now to its end: what its event told and the run as clients read it."""
    run_id = _ok(_call(server, "schedule.run_now", {"task_id": task["id"]}))["run"]["id"]
    told = _told(server, "schedule.run.completed", run_id)
    return told, _ok(_call(server, "schedule.run.get", {"run_id": run_id}))["run"]


def _worked(server, task):
    """Run a task now until its own thread is over; what broke in it, if anything."""
    broken: list = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(threading, "excepthook", broken.append)
        _ok(_call(server, "schedule.run_now", {"task_id": task["id"]}))
        for thread in threading.enumerate():
            if thread.name.startswith("rinari-scheduled-"):
                thread.join(timeout=20)
    return broken


def _retry(server, run_id, **params):
    _ok(_call(server, "schedule.delivery.retry", {"run_id": run_id, **params}))
    told = _told(server, "schedule.delivery.updated", run_id)
    return told, _ok(_call(server, "schedule.run.get", {"run_id": run_id}))["run"]


def _refused(server, method, **params):
    answer = _call(server, method, params)
    assert answer["ok"] is False, answer
    return answer["error"]["code"]


def test_a_result_that_was_not_sent_is_sent_again_without_doing_the_work_again(
    server, connector
) -> None:
    connector.fails = [REFUSED]
    task = _digest(server)
    told, run = _ran(server, task)
    # It read the mail, and what it found is not in the chat: two facts.
    assert (run["status"], run["reason"]) == ("failed", "the chat is full")
    assert [(p["kind"], p["status"]) for p in run["phases"]] == [("connector", "completed")]
    [sent] = run["deliveries"]
    assert (sent["destination"], sent["status"], sent["attempts"]) == (TO_CHAT, "failed", 1)
    assert run["delivery"] == told["delivery"] == "failed" and told["problem"] is True
    listed = CliRunner().invoke(cli, ["schedule", "runs", task["id"]]).output
    assert "the chat is full · delivery failed" in listed

    connector.found = "Otra cosa"  # what the mail has by now
    told, run = _retry(server, run["id"], destination=TO_CHAT)
    assert connector.sent() == ["Factura 42 de cliente@example.com"] * 2
    assert [tool for tool, _ in connector.calls].count("search") == 1
    assert (run["status"], run["reason"], run["problem"]) == ("completed", None, False)
    assert (told["status"], told["delivery"], told["problem"]) == ("completed", "delivered", False)
    [sent] = run["deliveries"]
    assert (sent["attempts"], sent["receipt"]) == (2, "sent, id 7") and sent["delivered_at"]
    # It is there: asked once more, nothing goes out.
    again = _ok(_call(server, "schedule.delivery.retry", {"run_id": run["id"]}))["run"]
    assert again["delivery"] == "delivered" and len(connector.sent()) == 2


def test_what_may_have_arrived_is_not_sent_again_until_the_owner_says_so(server, connector) -> None:
    connector.fails = [NO_ANSWER, NO_ANSWER]
    task = _digest(server)
    told, run = _ran(server, task)
    assert run["delivery"] == told["delivery"] == "unknown" and told["problem"] is True
    code = _refused(server, "schedule.delivery.retry", run_id=run["id"])
    assert code == "SCHEDULE_DELIVERY_UNKNOWN" and len(connector.sent()) == 1
    # Looked at and not there: again. This time it is there, and nothing is sent.
    _, run = _retry(server, run["id"], confirmed=True)
    assert run["delivery"] == "unknown" and len(connector.sent()) == 2
    confirmed = _ok(_call(server, "schedule.delivery.confirm", {"run_id": run["id"]}))["run"]
    assert (confirmed["status"], confirmed["delivery"]) == ("completed", "delivered")
    assert confirmed["deliveries"][0]["receipt"] == "owner" and confirmed["problem"] is False
    assert len(connector.sent()) == 2


def test_a_change_whose_result_may_have_arrived_does_not_run_the_rule_again(
    server, connector, tmp_path
) -> None:
    """A failed run is tried again on the same change of its folder: that sent twice
    what had gone out without an answer."""
    folder = tmp_path / "facturas"
    folder.mkdir()
    task = _digest(server, watch={"path": str(folder)})

    def check():
        now = server._services.schedules.get(task["id"])["next_run_at"] + 1
        [run_id] = server._schedule.tick(now)
        return _told(server, "schedule.run.completed", run_id)

    assert check()["reason"] == "watching the folder from now"
    (folder / "42.pdf").write_text("x", encoding="utf-8")
    connector.fails = [REFUSED, NO_ANSWER]
    assert check()["delivery"] == "failed"
    assert check()["delivery"] == "unknown"  # the same change, tried again
    assert check()["reason"] == "no changes in the folder"
    assert len(connector.sent()) == 2


def test_each_destination_is_told_on_its_own_and_only_the_lost_one_is_sent_again(
    server, connector
) -> None:
    ana = _agent(server, "Ana", connectors=["mail", "chat"])
    team = _team(server, "Mesa", [ana, _agent(server, "Beto")])
    task = _digest(server, agent_id=ana["id"], deliver_to={"kind": "office", "team": "Mesa"})
    connector.fails = [REFUSED]
    _, run = _ran(server, task)
    office = f"office:{team['id']}"
    assert {d["destination"]: d["status"] for d in run["deliveries"]} == {
        TO_CHAT: "failed",
        office: "delivered",
    }
    assert run["delivery"] == "failed" and run["status"] == "failed"
    [posted] = server._services.ctx.team_repo.messages(team["id"])
    assert run["deliveries"][1]["receipt"] == posted["id"]
    _, run = _retry(server, run["id"])
    assert run["delivery"] == "delivered" and run["status"] == "completed"
    assert len(server._services.ctx.team_repo.messages(team["id"])) == 1


def test_an_office_result_waits_for_its_agent_to_be_back_and_is_posted_once(server) -> None:
    ana = _agent(server, "Ana")
    team = _team(server, "Mesa", [ana, _agent(server, "Beto")])
    task = _ok(
        _call(
            server,
            "schedule.create",
            {
                "task": {
                    "name": "Aviso",
                    "kind": "reminder",
                    "schedule": {"kind": "interval", "minutes": 30},
                    "prompt": "Revisen el tablero.",
                    "agent_id": ana["id"],
                    "deliver_to": {"kind": "office", "team": "Mesa"},
                }
            },
        )
    )["task"]
    _ok(_call(server, "agency.team.leave", {"team_id": team["id"], "agent_id": ana["id"]}))
    _, run = _ran(server, task)
    # It ran: `completed` says so as always, and why it is not there beside it.
    assert (run["status"], run["delivery"]) == ("completed", "failed")
    assert run["reason"] == "not delivered: Ana is no longer in Mesa"
    _, run = _retry(server, run["id"])
    assert run["deliveries"][0]["reason"] == "Ana is no longer in Mesa"
    assert run["deliveries"][0]["attempts"] == 2 and run["problem"] is True

    _ok(_call(server, "agency.team.join", {"team_id": team["id"], "agent_id": ana["id"]}))
    before = len(server._services.ctx.team_repo.messages(team["id"]))
    _, run = _retry(server, run["id"])
    messages = server._services.ctx.team_repo.messages(team["id"])
    assert len(messages) == before + 1 and messages[-1]["text"] == "Revisen el tablero."
    assert (run["delivery"], run["reason"], run["problem"]) == ("delivered", None, False)
    assert run["deliveries"][0]["receipt"] == messages[-1]["id"]


def _restart(server):
    server._schedule._recovered = False
    server._schedule._live.clear()
    server._schedule.tick(server._services.ctx.clock.now())


@pytest.mark.parametrize("posted", [True, False])
def test_an_office_post_cut_by_a_restart_is_looked_for_before_it_is_made_again(
    server, posted
) -> None:
    ana = _agent(server, "Ana")
    team = _team(server, "Mesa", [ana, _agent(server, "Beto")])
    task = server._services.schedules.create(
        {
            "name": "Aviso",
            "kind": "reminder",
            "schedule": {"kind": "interval", "minutes": 30},
            "prompt": "Revisen el tablero.",
            "agent_id": ana["id"],
            "deliver_to": {"kind": "office", "team": "Mesa"},
        }
    )
    real = server._schedule._deliver

    def cut(task, text, external):
        if posted:
            real(task, text, external)
        raise KeyboardInterrupt  # the Engine stopped right here

    server._schedule._deliver = cut
    with pytest.raises(KeyboardInterrupt):
        server._schedule.run_now(task["id"])
    server._schedule._deliver = real
    [run] = server._services.schedules.runs(task["id"])
    assert (run["status"], run["delivery"]) == ("running", "pending")

    _restart(server)
    told = _told(server, "schedule.run.completed", run["id"])
    assert (told["status"], told["delivery"], told["problem"]) == ("completed", "delivered", False)
    messages = server._services.ctx.team_repo.messages(team["id"])
    assert [message["text"] for message in messages] == ["Revisen el tablero."]
    run = server._services.schedules.run(run["id"])
    assert run["deliveries"][0]["receipt"] == messages[0]["id"]


def test_a_send_cut_by_a_restart_is_unknown_and_told_once(server, connector) -> None:
    task = _digest(server)
    connector.fails = [SystemExit()]  # its thread ends here, as when the Engine stops
    [stopped] = _worked(server, task)
    assert stopped.exc_type is SystemExit
    [run] = server._services.schedules.runs(task["id"])
    _restart(server)
    told = _told(server, "schedule.run.completed", run["id"])
    assert (told["delivery"], told["reason"], told["problem"]) == (
        "unknown",
        "engine_restarted",
        True,
    )
    # It read the mail once, and nothing is sent or told again on the next start.
    _restart(server)
    time.sleep(0.1)
    assert [frame["event"] for frame in server.drain_events()] == []
    assert [tool for tool, _ in connector.calls] == ["search", "send"]


def test_a_run_that_ends_while_the_next_start_looks_for_more_is_not_told_again(
    server, connector, monkeypatch
) -> None:
    """Its send, cut, was settled apart; found ended by then, it was taken for one the
    owner had sent again."""
    task = _digest(server)
    connector.fails = [SystemExit()]
    _worked(server, task)
    [run] = server._services.schedules.runs(task["id"])
    runner, repo = server._schedule, server._services.ctx.schedule_repo
    looked = threading.Event()
    resume, pending = runner._resume, repo.pending_deliveries

    def once_looked(*args):
        looked.wait(20)
        resume(*args)

    def then_it_ends():
        rows = pending()
        looked.set()
        for thread in threading.enumerate():
            if thread.name == "rinari-scheduled-send":
                thread.join(timeout=20)
        return rows

    monkeypatch.setattr(runner, "_resume", once_looked)
    monkeypatch.setattr(repo, "pending_deliveries", then_it_ends)
    _restart(server)
    assert _told(server, "schedule.run.completed", run["id"])["delivery"] == "unknown"
    then_it_ends()
    assert [frame["event"] for frame in server.drain_events()] == []


def test_a_failed_command_and_what_rinari_made_of_it_are_both_kept(server, monkeypatch) -> None:
    """The analysis went well, so the run said nothing of the command that failed."""
    analysis = "Falta el disco de respaldo. " * 60

    class Reviewer:
        def capabilities(self):
            return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

        def invoke(self, request):
            return ModelResponse(content=analysis, stop_reason=StopReason.END_TURN)

    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, record: Reviewer())
    script = "import sys; print('sin disco'); sys.exit(7)"
    task = _ok(
        _call(
            server,
            "schedule.create",
            {
                "task": {
                    "name": "Respaldo",
                    "kind": "command",
                    "schedule": {"kind": "interval", "minutes": 30},
                    "prompt": "¿Qué pasó?",
                    "command": {
                        "command": f'"{sys.executable}" -c "{script}"',
                        "on_result": "agent",
                    },
                }
            },
        )
    )["task"]
    told, run = _ran(server, task)
    command, turn = run["phases"]
    assert (command["kind"], command["status"], command["exit_code"]) == ("command", "failed", 7)
    assert "sin disco" in command["summary"] and command["duration_s"] >= 0
    assert (turn["kind"], turn["status"]) == ("turn", "completed")
    assert run["status"] == "completed" and run["reason"] == "exit code 7"
    assert told["problem"] is True and "quiet" not in told
    # The summary is a part, and says so: the whole of it is kept.
    assert run["summary_cut"] is True and len(run["summary"]) == 600
    kept = _ok(_call(server, "schedule.run.get", {"run_id": run["id"]}))["result"]
    assert kept["text"].strip() == analysis.strip() and kept["cut"] is False


def test_a_run_keeps_the_files_the_checks_and_what_its_turn_left_open(
    server, services, monkeypatch, tmp_path
) -> None:
    """Only what the Engine saw: a run that checked nothing says nothing of it."""
    project = tmp_path / "proyecto"
    project.mkdir()
    record = services.projects.add(project)[0]
    services.trust.add(project)
    left = [{"what": "Enviar el informe", "why": "falta la dirección"}]
    steps = [
        [ToolCall("1", "fs.write", {"path": "informe.md", "content": "# Hoy\n"})],
        [ToolCall("2", "file.present", {"items": [{"path": "informe.md"}]})],
        [ToolCall("3", "turn.finish", {"answer": "Informe hecho.", "left": left})],
    ]

    class Writer:
        def capabilities(self):
            return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

        def invoke(self, request):
            if not steps:
                return ModelResponse(content="Nada nuevo.", stop_reason=StopReason.END_TURN)
            return ModelResponse(
                content="", tool_calls=tuple(steps.pop(0)), stop_reason=StopReason.TOOL_CALLS
            )

    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, record: Writer())
    task = _ok(
        _call(
            server,
            "schedule.create",
            {
                "task": {
                    "name": "Informe",
                    "kind": "agent",
                    "schedule": {"kind": "daily", "time": "08:30"},
                    "prompt": "Haz el informe.",
                    "project_id": record.id,
                    "permission_profile": "full-access",
                }
            },
        )
    )["task"]
    _, run = _ran(server, task)
    assert run["status"] == "completed" and run["left"] == left
    [file] = run["files"]
    assert (file["name"], file["change"], file["shown"]) == ("informe.md", "created", True)
    assert file["path"] == str(project / "informe.md") and run["files_total"] == 1
    # Nothing was checked, and the verdict is the Engine's: not «done».
    assert run["verification"]["outcome"] not in (None, "DONE") and run["verification"]["reasons"]

    _, plain = _ran(server, task)
    assert (plain["files"], plain["verification"], plain["left"]) == ([], None, [])
    assert plain["delivery"] == "not_needed" and plain["deliveries"] == []


def test_a_flow_started_on_schedule_says_how_the_flow_itself_goes(server) -> None:
    ana = _agent(server, "Ana")
    team = _team(server, "Mesa", [ana])
    flow = _ok(
        _call(
            server,
            "agency.flow.save",
            {
                "team_id": team["id"],
                "flow": {"name": "Cierre", "steps": [{"name": "Cerrar", "agents": [ana["id"]]}]},
            },
        )
    )["flow"]
    task = server._services.schedules.create(
        {
            "name": "Cierre diario",
            "kind": "flow",
            "schedule": {"kind": "daily", "time": "18:00"},
            "flow": {"team_id": team["id"], "flow_id": flow["id"]},
        }
    )
    _, run = _ran(server, task)
    [phase] = run["phases"]
    # The scheduled run is over (it started it); the flow is not.
    assert run["status"] == "completed" and (phase["kind"], phase["status"]) == ("flow", "running")
    _ok(_call(server, "agency.flow.run.cancel", {"run_id": phase["flow_run_id"]}))
    run = server._services.schedules.run(run["id"])
    assert run["status"] == "completed" and run["phases"][0]["status"] == "cancelled"


def test_a_run_from_before_says_its_delivery_is_not_confirmed(server, connector) -> None:
    task = _digest(server)
    plain = server._services.schedules.create(
        {
            "name": "Agua",
            "kind": "reminder",
            "schedule": {"kind": "daily", "time": "08:30"},
            "prompt": "Toma agua.",
        }
    )
    repo = server._services.ctx.schedule_repo
    for run_id, task_id, status, reason in (
        ("run_old", task["id"], "completed", None),
        ("run_lost", task["id"], "completed", "not delivered: its team no longer exists"),
        (
            "run_said",
            task["id"],
            "completed",
            "not delivered: posted, but not woken: ana (daily_budget)",
        ),
        ("run_skipped", task["id"], "skipped", "nothing new"),
        ("run_plain", plain["id"], "completed", None),
    ):
        repo.save_run(run_id, task_id=task_id, status=status, reason=reason, summary="Algo")
    said = {
        run["id"]: run["delivery"]
        for run in (
            *_ok(_call(server, "schedule.runs", {"task_id": task["id"]}))["runs"],
            *_ok(_call(server, "schedule.get", {"task_id": plain["id"]}))["runs"],
        )
    }
    assert said == {
        "run_old": "unknown",
        "run_lost": "failed",
        "run_said": "delivered",
        "run_skipped": "not_needed",
        "run_plain": "not_needed",
    }
    code = _refused(server, "schedule.delivery.retry", run_id="run_old")
    assert code == "SCHEDULE_RESULT_NOT_KEPT" and connector.sent() == []


def test_a_kept_result_has_no_credentials_and_goes_with_its_task(server, connector) -> None:
    secret = "ghp_" + "a1B2" * 9
    # Its summary, the last 2400 characters, starts halfway through the key.
    connector.found = f"La clave es {secret}" + " y vence hoy".rjust(2390)
    connector.fails = [REFUSED]
    task = _digest(server)
    _, run = _ran(server, task)
    kept = server._services.ctx.schedule_repo.result(run["id"])
    assert secret not in kept["text"] and "vence hoy" in kept["text"]
    assert secret[-8:] not in run["summary"] and run["summary"].endswith("vence hoy")
    shown = _ok(_call(server, "schedule.run.get", {"run_id": run["id"]}))["result"]
    assert shown == {**kept, "external": True}
    _ok(_call(server, "schedule.delete", {"task_id": task["id"]}))
    for table in ("scheduled_runs", "scheduled_results", "scheduled_deliveries"):
        assert server._services.ctx.db.query(f"SELECT * FROM {table}") == []


@pytest.mark.parametrize("when", ["search", "send"])
def test_a_rule_deleted_while_it_works_sends_nothing_more_and_leaves_nothing(
    server, connector, monkeypatch, when
) -> None:
    ana = _agent(server, "Ana", connectors=["mail", "chat"])
    team = _team(server, "Mesa", [ana, _agent(server, "Beto")])
    task = _digest(server, agent_id=ana["id"], deliver_to={"kind": "office", "team": "Mesa"})
    ask = connector.invoke

    def invoke(name, tool, arguments, project=None):
        answer = ask(name, tool, arguments, project)
        if tool == when:
            _ok(_call(server, "schedule.delete", {"task_id": task["id"]}))
        return answer

    monkeypatch.setattr(server._services.mcp, "invoke", invoke)
    assert _worked(server, task) == []
    assert len(connector.sent()) == (when == "send")
    assert server._services.ctx.team_repo.messages(team["id"]) == []
    for table in ("scheduled_runs", "scheduled_results", "scheduled_deliveries"):
        assert server._services.ctx.db.query(f"SELECT * FROM {table}") == []


@pytest.mark.parametrize("kind", ["command", "tool"])
def test_a_task_deleted_before_its_turn_begins_starts_none(
    server, connector, monkeypatch, kind
) -> None:
    what = {
        "command": {"command": {"command": "echo hola", "on_result": "agent"}},
        "tool": {"tool": {"server": "mail", "tool": "search", "on_result": "agent"}},
    }
    task = _digest(server, kind=kind, prompt="¿Qué pasó?", **{"tool": None, **what[kind]})

    def works(*_args, **_named):
        _ok(_call(server, "schedule.delete", {"task_id": task["id"]}))
        text = {"content": [{"type": "text", "text": "hola"}]}
        return {**text, "exit_code": 0, "output": "hola", "duration_s": 0.1}

    monkeypatch.setattr("rinari.engine_protocol.schedule.run_scheduled_command", works)
    monkeypatch.setattr(server._services.mcp, "invoke", works)
    sessions = server._services.ctx.session_repo
    before = len(sessions.list())
    assert _worked(server, task) == []
    assert len(sessions.list()) == before


def test_what_a_deleted_run_still_says_does_not_bring_it_back(server) -> None:
    repo = server._services.ctx.schedule_repo
    repo.save_run("run_1", task_id="sch_1", status="running")
    repo.delete("sch_1")
    assert repo.save_run("run_1", status="completed", summary="Hecho") == {}
    assert repo.run("run_1") is None
