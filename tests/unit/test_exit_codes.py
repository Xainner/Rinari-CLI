"""A script reads the exit code, with `--json` or without it (0.4.6).

`rinari --json verify` ended in 0 with the tests failing: the JSON branch
returned before the exit code, there and in six more commands.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from rinari.agents.orchestrator import AgentResult
from rinari.application.context import build_app_context
from rinari.application.services import build_services
from rinari.cli import deps as cli_deps
from rinari.cli import main as cli_main
from rinari.evals.reports import save_report
from rinari.mcp.service import McpService
from rinari.mcp.transport import InProcessTransport
from rinari.runtime.agent import TurnResult
from rinari.shared.paths import ENV_HOME
from tests.unit.test_cli_commands_coverage import _provider
from tests.unit.test_mcp_runtime import FakeMcpServer
from tests.unit.test_openapi_runtime import PETSTORE
from tests.unit.test_plugins_runtime import make_plugin_dir
from tests.unit.test_session_delete import _terminal


@pytest.fixture
def work(tmp_path, monkeypatch):
    folder = tmp_path / "work"
    folder.mkdir()
    monkeypatch.setenv(ENV_HOME, str(tmp_path / "rinari-home"))
    monkeypatch.chdir(folder)
    return folder


def _exits(*command) -> tuple[int, dict]:
    """Its exit code, the same with `--json`, and what `--json` says."""
    text, told = _terminal(*command), _terminal(*command, as_json=True)
    answer = json.loads(told.stdout)
    assert told.exit_code == text.exit_code, (text.output, answer)
    assert answer["ok"] is True  # It ran: what it found is in its data, as always.
    return told.exit_code, answer["data"]


@pytest.mark.parametrize(("ends", "result", "code"), [(0, "passed", 0), (3, "failed", 1)])
def test_a_check_that_fails(work, ends, result, code) -> None:
    exits, data = _exits("verify", "--", sys.executable, "-c", f"raise SystemExit({ends})")
    assert (exits, data["result"], data["exit"]) == (code, result, ends)


@pytest.mark.parametrize("place", ["before", "after"])
def test_an_option_of_the_program_that_is_checked_is_its_own(
    work, monkeypatch, capsys, place
) -> None:
    """`rinari verify -- jest --json` ran `jest`, and recorded that it passed."""
    monkeypatch.setattr(cli_deps, "_global_json", False)
    check = ["--", sys.executable, "-c", "import sys; print(sys.argv[1:])", "--json"]
    asked = ["--json", "verify"] if place == "before" else ["verify", "--json"]
    for args, as_json in (([*asked, *check], True), (["verify", *check], False)):
        monkeypatch.setattr(cli_deps, "_global_json", False)
        monkeypatch.setattr(sys, "argv", ["rinari", *args])
        with pytest.raises(SystemExit) as ended:
            cli_main.main()
        said = capsys.readouterr().out
        assert ended.value.code == 0 and "['--json']" in said, said
        assert said.startswith("{") is as_json


@pytest.mark.parametrize(
    ("command", "kind", "code"),
    [
        ("ask", "answer", 0),
        ("plan", "truncated", 0),
        ("agent", "error", 1),
        ("review", "loop", 1),
        ("run", "cancelled", 130),
    ],
)
def test_a_task_that_does_not_end_in_an_answer(work, monkeypatch, command, kind, code) -> None:
    from rinari.cli import agent_runtime

    _provider()
    ended = TurnResult(kind=kind, content="said", tool_calls=0, usage=None)
    session = SimpleNamespace(end=lambda: None)
    monkeypatch.setattr(agent_runtime, "build_agent_session", lambda *_a, **_k: session)
    monkeypatch.setattr(agent_runtime, "run_turn", lambda *_a, **_k: ended)
    exits, data = _exits(command, "look at the notes")
    assert (exits, data["kind"]) == (code, kind)


# `_session` is where `rinari "<prompt>"` goes.
@pytest.mark.parametrize("command", ["_session", "chat"])
@pytest.mark.parametrize(
    ("kind", "code"),
    [("answer", 0), ("truncated", 0), ("error", 1), ("loop", 1), ("cancelled", 130)],
)
def test_a_prompt_given_to_a_session_ends_as_a_run_does(
    work, monkeypatch, command, kind, code
) -> None:
    from rinari.cli import agent_runtime

    _provider()
    ended = TurnResult(kind=kind, content="said", tool_calls=0, usage=None)
    session = SimpleNamespace(end=lambda: None, pending_attachments=[], promoted_root=None)
    monkeypatch.setattr(agent_runtime, "build_agent_session", lambda *_a, **_k: session)
    monkeypatch.setattr(agent_runtime, "run_turn", lambda *_a, **_k: ended)
    monkeypatch.setattr(agent_runtime, "prepare_attachment_message", lambda _s, p: p)
    exits, data = _exits(command, "look at the notes")
    assert (exits, data["turn"]["kind"]) == (code, kind)


@pytest.mark.parametrize(("tool", "code"), [("fs.read", 0), ("fs.write", 1)])
def test_an_agent_that_is_not_valid(work, tool, code) -> None:
    agents = work / ".rinari" / "agents"
    agents.mkdir(parents=True)
    (agents / "scribe.md").write_text(
        f"---\nname: scribe\nprofile: read-only\ntools: {tool}\n---\nRead the notes.\n", "utf-8"
    )
    assert _terminal("trust", "add", ".").exit_code == 0
    exits, data = _exits("agents", "validate", "scribe")
    assert (exits, [row["ok"] for row in data]) == (code, [code == 0])


@pytest.mark.parametrize(("then", "code"), [("passed", 0), ("failed", 1)])
def test_a_run_that_got_worse(work, then, code) -> None:
    ctx = build_app_context()
    try:
        for run, status in (("run_1", "passed"), ("run_2", then)):
            results = [{"case_id": "demo.case", "status": status}]
            save_report(ctx.layout, {"run_id": run, "results": results})
    finally:
        ctx.close()
    exits, data = _exits("eval", "compare", "run_1", "run_2")
    assert (exits, len(data["regressions"])) == (code, code)


@pytest.mark.parametrize(("git", "code"), [("git", 0), (None, 1)])
def test_a_diagnosis_with_a_failure(work, monkeypatch, git, code) -> None:
    from rinari.cli.commands import system

    monkeypatch.setattr(system.shutil, "which", lambda _name, **_path: git)
    exits, data = _exits("doctor")
    assert (exits, data["failed"]) == (code, code)


@pytest.mark.parametrize(("schema", "code"), [({"type": "object"}, 0), ({}, 1)])
def test_a_tool_that_is_not_well_made(work, monkeypatch, schema, code) -> None:
    from rinari.cli.commands import tools

    tool = SimpleNamespace(name="demo", input_schema=schema, handler=print)
    registry = SimpleNamespace(names=lambda: ["demo"], get=lambda _name: tool)
    monkeypatch.setattr(tools, "_registry", lambda: registry)
    exits, data = _exits("tools", "doctor")
    assert (exits, len(data["problems"])) == (code, code)


def test_a_completion_without_its_shell(work) -> None:
    exits, data = _exits("completion")
    assert exits == 2 and "--shell" in data["hint"]


# --- What said FAIL and ended as a success, with `--json` and without it -------


@pytest.mark.parametrize(("ends", "code"), [(0, 0), (3, 1)])
def test_a_program_of_the_sandbox_that_fails(work, ends, code) -> None:
    program = ["--", sys.executable, "-c", f"raise SystemExit({ends})"]
    exits, data = _exits("sandbox", "exec", "--yes", *program)
    assert (exits, data["exit"]) == (code, ends)


@pytest.mark.parametrize(
    ("status", "code"), [("completed", 0), ("failed", 1), ("budget", 1), ("cancelled", 130)]
)
def test_an_agent_that_does_not_end_its_task(work, monkeypatch, status, code) -> None:
    from rinari.cli import agent_runtime

    _provider()
    result = AgentResult(agent="explore", objective="look", status=status, summary="said")
    orchestrator = SimpleNamespace(spawn=lambda *_a, **_k: "agt_1", wait=lambda *_a, **_k: result)
    session = SimpleNamespace(orchestrator=orchestrator, end=lambda: None)
    monkeypatch.setattr(agent_runtime, "build_agent_session", lambda *_a, **_k: session)
    exits, data = _exits("agents", "run", "explore", "look")
    assert (exits, data["status"]) == (code, status)


def test_an_agent_that_does_not_exist_is_not_a_valid_one(work) -> None:
    assert _exits("agents", "validate", "nobody") == (7, [])


def test_a_spec_that_no_longer_reads(work) -> None:
    spec = work / "pets.json"
    spec.write_text(json.dumps(PETSTORE), "utf-8")
    assert _terminal("api", "add", "pets", str(spec)).exit_code == 0
    exits, data = _exits("api", "validate", "pets")
    assert (exits, data["ok"]) == (0, True)
    spec.write_text("{", "utf-8")
    exits, data = _exits("api", "validate", "pets")
    assert (exits, data["ok"]) == (1, False)


def test_a_skill_that_is_not_well_made(work) -> None:
    made = _terminal("skills", "create", "tidy", "-d", "Puts things in order.", as_json=True)
    file = Path(json.loads(made.stdout)["data"]["path"])
    for command in ("validate", "test"):
        exits, data = _exits("skills", command, "tidy")
        assert (exits, data["ok"]) == (0, True)
    file.write_text(file.read_text("utf-8").split("# Procedure")[0], "utf-8")
    for command in ("validate", "test"):
        exits, data = _exits("skills", command, "tidy")
        assert (exits, data["ok"]) == (1, False)
    assert _exits("skills", "test", "nobody")[0] == 1


def test_a_server_that_does_not_answer(work, monkeypatch) -> None:
    assert _terminal("mcp", "add", "notes", "--", "no-such-program-for-notes").exit_code == 0
    exits, data = _exits("mcp", "test", "notes")
    assert (exits, data["ok"]) == (1, False)
    server = FakeMcpServer(tools=[{"name": "read", "inputSchema": {"type": "object"}}])
    monkeypatch.setattr(
        McpService, "_transport_from_draft", lambda *_a, **_k: InProcessTransport(server.handle)
    )
    exits, data = _exits("mcp", "test", "notes")
    assert (exits, data["ok"]) == (0, True)


def test_a_secret_that_is_not_there(work, monkeypatch) -> None:
    monkeypatch.setenv("NOTES_API_KEY", "sk-not-real")
    key = ("--api-key-env", "NOTES_API_KEY")
    assert _terminal("providers", "add", "openai", "--name", "notes", *key).exit_code == 0
    assert _exits("secrets", "test", "notes") == (0, {"provider": "notes", "resolvable": True})
    monkeypatch.delenv("NOTES_API_KEY")
    assert _exits("secrets", "test", "notes") == (1, {"provider": "notes", "resolvable": False})


def test_a_plugin_that_does_not_load(work, tmp_path) -> None:
    assert _exits("plugins", "doctor")[0] == 0
    good, bad = tmp_path / "good", tmp_path / "bad"
    for folder, body in ((good, None), (bad, "raise RuntimeError('no')")):
        plugin = make_plugin_dir(folder, folder.name, entrypoint_body=body)
        assert _terminal("plugins", "install", str(plugin)).exit_code == 0
        assert _exits("plugins", "doctor")[0] == int(folder is bad)


def test_a_project_plugin_that_waits_for_trust(work, tmp_path) -> None:
    (work / ".git").mkdir()
    assert _terminal("trust", "add", str(work)).exit_code == 0
    plugin = str(make_plugin_dir(tmp_path / "made"))
    assert _terminal("plugins", "install", plugin, "--source", "project").exit_code == 0
    assert _terminal("trust", "remove", str(work)).exit_code == 0
    exits, data = _exits("plugins", "doctor")
    codes = [diag["code"] for diag in data["plugins"][0]["diagnostics"]]
    assert (exits, codes) == (0, ["TRUST_REQUIRED"])


def _user_hooks(hooks: list[dict]) -> None:
    ctx = build_app_context()
    try:
        file = build_services(ctx).hooks.user_hooks_file()
    finally:
        ctx.close()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(hooks), "utf-8")


@pytest.mark.parametrize(("event", "code"), [("PreToolUse", 0), ("NoSuchEvent", 1)])
def test_a_hook_that_cannot_be_read(work, event, code) -> None:
    _user_hooks([{"name": "h", "event": event, "handler_type": "python", "handler": "m:f"}])
    assert _exits("hooks", "doctor")[0] == code


@pytest.mark.parametrize(("ends", "code"), [(0, 0), (3, 1)])
def test_a_hook_that_fails(work, tmp_path, ends, code) -> None:
    said = _terminal("hooks", "test", "PreToolUse")
    assert (said.exit_code, said.output.strip()) == (0, "No hooks for PreToolUse.")
    hook = {"name": "h", "event": "PreToolUse", "handler_type": "shell", "command": f"exit {ends}"}
    _user_hooks([{**hook, "capabilities": ["shell.exec"]}])
    exits, data = _exits("hooks", "test", "PreToolUse")
    assert (exits, [outcome["ok"] for outcome in data["outcomes"]]) == (code, [code == 0])


def test_validating_a_skill_that_is_not_there(work) -> None:
    result = _terminal("skills", "validate", "nobody")
    assert result.exit_code == 1 and "skill not found: nobody" in result.stderr


@pytest.mark.parametrize(
    "command",
    [
        ("mcp", "remove", "nothing"),
        ("api", "remove", "nothing"),
        ("plugins", "remove", "nothing"),
        ("artifacts", "remove", "artifact://ses_x/a/b"),
        ("skills", "remove", "nothing"),
        ("network", "remove", "nothing.example.com"),
        ("trust", "remove", "."),
        ("undo", "remove", "chk_nothing"),
    ],
)
def test_removing_what_is_not_there(work, command) -> None:
    text, told = _terminal(*command), _terminal(*command, as_json=True)
    assert (text.exit_code, told.exit_code) == (1, 1), text.output
    answer = json.loads(told.stdout)
    assert answer["ok"] is False and command[-1].strip(".") in answer["error"]["message"]
