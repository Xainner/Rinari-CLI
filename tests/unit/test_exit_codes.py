"""A script reads the exit code, with `--json` or without it (0.4.6).

`rinari --json verify` ended in 0 with the tests failing: the JSON branch
returned before the exit code, there and in six more commands.
"""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from rinari.application.context import build_app_context
from rinari.cli import deps as cli_deps
from rinari.cli import main as cli_main
from rinari.evals.reports import save_report
from rinari.runtime.agent import TurnResult
from rinari.shared.paths import ENV_HOME
from tests.unit.test_cli_commands_coverage import _provider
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

    monkeypatch.setattr(system.shutil, "which", lambda _name: git)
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
