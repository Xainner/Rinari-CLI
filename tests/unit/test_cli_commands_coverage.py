"""Phase 7 command coverage: the public CLI groups from commands.md.

Covers the deterministic (no model call) subcommands end-to-end through the
Typer app with an isolated RINARI_HOME and working directory.
"""

from __future__ import annotations

import contextlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from typer.main import get_command
from typer.testing import CliRunner

from rinari.application.context import build_app_context
from rinari.cli.main import app
from rinari.shared.paths import ENV_HOME
from rinari.storage.records import SessionEventRecord
from rinari.verify.gate import evaluate_gate

runner = CliRunner()


@pytest.fixture
def env(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv(ENV_HOME, str(tmp_path / "rinari-home"))
    monkeypatch.chdir(work)
    return tmp_path, work


def _call(*args):
    return runner.invoke(app, list(args), catch_exceptions=False)


def _git_init(work):
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    (work / "a.txt").write_text("a\n")
    subprocess.run(["git", "add", "."], cwd=work, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=work,
        check=True,
    )
    return work


def _provider():
    res = _call("providers", "add", "openai", "--name", "fake", "--api-key", "sk-fake-test")
    assert res.exit_code == 0, res.output
    res = _call("models", "add", "--provider", "fake", "--model", "fake-1", "--name", "f1")
    assert res.exit_code == 0, res.output
    res = _call("provider", "use", "fake")
    assert res.exit_code == 0, res.output
    res = _call("model", "use", "f1")
    assert res.exit_code == 0, res.output


# --- profiles ---------------------------------------------------------------


def test_profiles_lifecycle(env):
    res = _call("profiles", "list")
    assert res.exit_code == 0
    assert "workspace" in res.output
    assert "(builtin)" in res.output

    res = _call("profiles", "create", "strict")
    assert res.exit_code == 0

    res = _call("profiles", "use", "strict")
    assert res.exit_code == 0
    res = _call("config", "get", "profile")
    assert res.output.strip() == "strict"

    res = _call("profiles", "clone", "strict", "stricter")
    assert res.exit_code == 0
    res = _call("profiles", "show", "stricter")
    assert res.exit_code == 0
    assert "stricter" in res.output

    # the active profile cannot be removed
    res = _call("profiles", "remove", "strict")
    assert res.exit_code != 0

    res = _call("profiles", "use", "workspace")
    assert res.exit_code == 0
    res = _call("profiles", "remove", "strict")
    assert res.exit_code == 0
    # builtins cannot be removed
    res = _call("profiles", "remove", "workspace")
    assert res.exit_code != 0


# --- project ----------------------------------------------------------------


def test_project_detection_and_registry(env):
    _tmp, work = env
    res = _call("project", "current")
    assert "no project" in res.output

    _git_init(work)
    res = _call("project", "current")
    assert str(work) in res.output

    res = _call("project", "add", str(work))
    assert res.exit_code == 0
    res = _call("project", "list")
    assert str(work) in res.output

    res = _call("project", "remove", str(work))
    assert res.exit_code == 0
    res = _call("project", "list")
    assert "no registered projects" in res.output

    res = _call("project", "doctor")
    assert res.exit_code == 0


def test_project_instructions_on_clean_tree(env):
    _git_init(env[1])
    res = _call("project", "instructions")
    assert res.exit_code == 0


# --- permissions ------------------------------------------------------------


def test_permissions_check_and_show(env):
    _git_init(env[1])
    res = _call("--json", "permissions", "show")
    assert res.exit_code == 0
    data = json.loads(res.output)
    assert data["ok"] is True
    assert data["data"]["kind"] == "PROJECT"

    res = _call("--json", "permissions", "check", "fs.read")
    assert res.exit_code == 0
    assert json.loads(res.output)["data"]["action"] == "allow"

    res = _call("--json", "permissions", "check", "fs.write", "--path", str(env[1] / "a.txt"))
    assert json.loads(res.output)["data"]["action"] == "allow"

    res = _call(
        "--json",
        "permissions",
        "check",
        "fs.write",
        "--path",
        str(env[0] / "outside.txt"),
    )
    # outside the project root: workspace profile does not allow
    assert json.loads(res.output)["data"]["action"] in ("deny", "ask")

    res = _call("permissions", "explain", "network.outbound")
    assert res.exit_code == 0

    res = _call("permissions", "grants")
    assert res.exit_code == 0
    assert "no persistent grants" in res.output


# --- checkpoint -------------------------------------------------------------


def test_checkpoint_full_flow(env):
    work = _git_init(env[1])
    _provider()
    res = _call("--json", "session", "new")
    assert res.exit_code == 0, res.output
    record = json.loads(res.output)["data"]
    assert record["kind"] == "PROJECT"

    (work / "b.txt").write_text("b\n")
    res = _call("--json", "checkpoint", "create", "--label", "wip")
    assert res.exit_code == 0, res.output
    created = json.loads(res.output)["data"]
    assert created["agent_changes"] >= 1

    res = _call("--json", "checkpoint", "list")
    assert json.loads(res.output)["data"][0]["id"] == created["id"]

    res = _call("--json", "checkpoint", "show")
    assert json.loads(res.output)["data"]["id"] == created["id"]

    (work / "b.txt").write_text("c\n")
    for option in ("--preview", "--dry-run"):
        res = _call("checkpoint", "restore", created["id"], option)
        assert res.exit_code == 0 and "[restore ] b.txt" in res.output, res.output
    assert (work / "b.txt").read_text() == "c\n"
    res = _call("--json", "checkpoint", "restore", created["id"])
    assert res.exit_code == 0 and (work / "b.txt").read_text() == "b\n"

    res = _call("--json", "checkpoint", "remove", created["id"])
    assert res.exit_code == 0
    res = _call("--json", "checkpoint", "remove", created["id"])
    assert res.exit_code != 0


# --- sessions export/import -------------------------------------------------


def test_session_export_import_roundtrip(env):
    env[1]
    _provider()
    res = _call("session", "new", "--chat")
    assert res.exit_code == 0, res.output
    assert "CHAT" in res.output

    res = _call("export", "session")  # most recent session
    assert res.exit_code == 0, res.output
    document = json.loads(res.output)
    assert document["version"] == "1"
    session_id = document["session"]["id"]

    out = env[0] / "sess.json"
    res = _call("export", "session", "--out", str(out))
    assert res.exit_code == 0
    assert out.is_file()

    res = _call("import", "session", str(out))
    assert res.exit_code == 0, res.output
    imported = res.output.strip().split()[1]
    assert imported != session_id  # new id assigned on import

    res = _call("session", "list")
    assert res.exit_code == 0
    assert session_id in res.output
    assert imported in res.output


def test_the_docs_name_the_session_commands_that_exist():
    """They listed a `session resume`: going on with one is `rinari resume`."""
    root = get_command(app)
    docs = (Path(__file__).parents[2] / "docs" / "commands.md").read_text("utf-8")
    listed = docs.split("\n# 30. `session`\n")[1].split("```")[1]
    assert set(re.findall(r"^session (\S+)$", listed, re.M)) == set(
        root.commands["session"].commands
    )
    assert set(re.findall(r"rinari session ([a-z]+)", docs)) <= set(
        root.commands["session"].commands
    )
    assert "resume" in root.commands


def test_session_rename_and_stop(env):
    _provider()
    res = _call("session", "new", "--name", "alpha")
    assert res.exit_code == 0
    session_id = res.output.strip().split()[1]

    res = _call("session", "rename", session_id, "beta")
    assert res.exit_code == 0
    res = _call("session", "show", session_id)
    assert "beta" in res.output

    res = _call("stop")
    assert res.exit_code == 0

    res = _call("session", "stop", session_id)
    assert res.exit_code == 0
    res = _call("session", "show", session_id)
    assert "stopped" in res.output


def test_export_config_roundtrip(env):
    tmp = env[0]
    res = _call("config", "set", "user_name", "tester")
    assert res.exit_code == 0, res.output

    out = tmp / "config.json"
    res = _call("export", "config", "--out", str(out))
    assert res.exit_code == 0, res.output
    document = json.loads(out.read_text(encoding="utf-8"))
    assert document["source"] == "rinari-export-config"
    assert document["data"]["user_name"] == "tester"

    # change the value, then import the bundle back
    res = _call("config", "set", "user_name", "changed")
    assert res.exit_code == 0
    res = _call("import", "config", str(out))
    assert res.exit_code == 0, res.output
    res = _call("config", "get", "user_name")
    assert res.output.strip() == "tester"

    res = _call("export", "skills")
    assert res.exit_code == 0

    res = _call("export", "profile", "workspace")
    assert res.exit_code == 0


def test_import_config_refuses_redacted(env):
    tmp = env[0]
    bad = tmp / "bad.json"
    bad.write_text(
        json.dumps(
            {
                "version": 1,
                "source": "rinari-export-config",
                "data": {"user_name": "x", "openai_api_key": "[redacted]"},
            }
        ),
        encoding="utf-8",
    )
    res = _call("import", "config", str(bad))
    assert res.exit_code != 0
    assert "redacted" in res.output


def test_export_config_redacts_secret_named_leaves():
    from rinari.cli.commands.export_import import _redact

    data = _redact(
        {
            "a": {"api_key": "super-secret", "url": "http://x"},
            "env_ref": "${OPENAI_API_KEY}",
            "b": {"auth": {"token": "t-123"}},
        },
        "",
    )
    assert data["a"]["api_key"] == "[redacted]"
    assert data["a"]["url"] == "http://x"
    assert data["env_ref"] == "${OPENAI_API_KEY}"  # env references are safe
    assert data["b"]["auth"]["token"] == "[redacted]"


# --- agents -----------------------------------------------------------------


def test_agents_definitions(env):
    res = _call("agents", "available")
    assert res.exit_code == 0
    assert "explore" in res.output
    assert "implementer" in res.output

    res = _call("agents", "list")
    assert res.exit_code == 0

    res = _call("agents", "show", "explore")
    assert res.exit_code == 0
    # Asked, not promised: it inherits the session's permissions.
    assert "do not change anything" in res.output

    res = _call("agents", "validate")
    assert res.exit_code == 0
    assert "OK:" in res.output

    # scaffold a project agent
    res = _call("agents", "create", "qa")
    assert res.exit_code == 0
    assert (env[1] / ".rinari" / "agents" / "qa.md").is_file()

    # built-in names require --force
    res = _call("agents", "create", "explore")
    assert res.exit_code != 0
    res = _call("agents", "create", "explore", "--force")
    assert res.exit_code == 0

    res = _call("agents", "stop", "whatever")
    assert res.exit_code != 0
    assert "interactive session" in res.output


def test_agents_project_agents_are_trust_gated(env):
    work = _git_init(env[1])
    res = _call("agents", "create", "qa")
    assert res.exit_code == 0
    (work / ".rinari" / "agents" / "extra.md").write_text(
        "---\nname: extra\ndescription: x\nprofile: read-only\n---\n"
    )
    # untrusted projects must not expose project agents
    res = _call("agents", "list")
    assert res.exit_code == 0
    assert "qa" not in res.output

    res = _call("trust", "add", str(work))
    assert res.exit_code == 0, res.output

    res = _call("agents", "list")
    assert res.exit_code == 0
    assert "qa" in res.output
    assert "extra" in res.output


# --- tools ------------------------------------------------------------------


def test_tools_inspection(env):
    res = _call("tools", "list")
    assert res.exit_code == 0
    assert "fs.read" in res.output

    res = _call("tools", "search", "git")
    assert res.exit_code == 0
    assert "git.branch" in res.output

    res = _call("tools", "show", "fs.read")
    assert res.exit_code == 0
    assert "low" in res.output

    res = _call("tools", "permissions", "fs.write")
    assert res.exit_code == 0

    res = _call("tools", "doctor")
    assert res.exit_code == 0
    assert "OK" in res.output


# --- traces / logs / metrics -------------------------------------------------


def test_trace_logs_metrics_on_session(env):
    _provider()
    res = _call("--json", "session", "new", "--chat")
    assert res.exit_code == 0
    session_id = json.loads(res.output)["data"]["id"]

    res = _call("--json", "trace")
    assert res.exit_code == 0
    data = json.loads(res.output)["data"]
    assert data["session"] == session_id

    res = _call("--json", "logs", "tail")
    assert res.exit_code == 0

    res = _call("--json", "logs", "search", "Session")
    assert res.exit_code == 0

    res = _call("--json", "metrics", "all")
    assert res.exit_code == 0
    metrics = json.loads(res.output)["data"]
    assert "sessions" in metrics
    assert "model" in metrics

    for sub in ("sessions", "models", "tools", "skills", "agents", "cost", "latency", "success"):
        res = _call("--json", "metrics", sub)
        assert res.exit_code == 0, (sub, res.output)
        json.loads(res.output)
    success = json.loads(_call("--json", "metrics", "success").output)["data"]
    assert "task_success" in success and "human_intervention" in success


def test_the_success_rate_counts_what_the_completion_gate_writes(env):
    """It looked for a word no turn closes with, so it was always 0."""
    _provider()
    session_id = json.loads(_call("--json", "session", "new", "--chat").output)["data"]["id"]
    verdicts = [
        evaluate_gate(records=records).to_dict()
        for records in (
            [{"kind": "test", "result": "passed"}],
            [{"kind": "test", "result": "failed"}],
            [],
        )
    ]
    stored = [
        *(("CompletionGateEvaluated", payload) for payload in verdicts),
        ("CompletionGateEvaluated", {"outcome": "VERIFIED"}),
        ("approval.requested", {"capability": "shell.exec"}),
    ]
    with contextlib.closing(build_app_context()) as ctx:
        for name, payload in stored:
            seq = ctx.event_repo.next_seq(session_id)
            ctx.event_repo.insert(
                SessionEventRecord(
                    id=f"evt-{seq}",
                    session_id=session_id,
                    seq=seq,
                    type=name,
                    payload=payload,
                    created_at="2026-01-01T00:00:00Z",
                )
            )

    success = json.loads(_call("--json", "metrics", "success").output)["data"]
    # An old event's word still counts.
    assert success["task_success"]["verified_gate_evaluations"] == 2
    assert success["task_success"]["gate_evaluations"] == 4
    assert success["task_success"]["rate"] == 0.5
    assert success["human_intervention"]["approval_requests"] == 1
    assert "2/4 verified (rate=0.5)" in _call("metrics", "success").output


# --- secrets ----------------------------------------------------------------


def test_secrets_never_echo_values(env):
    res = _call("secrets", "list")
    assert res.exit_code == 0
    assert "no providers with secrets" in res.output

    _provider()
    res = _call("--json", "secrets", "list")
    assert res.exit_code == 0
    rows = json.loads(res.output)["data"]
    assert rows, "expected one provider secret"
    assert "sk-fake-test" not in res.output


# --- sandbox ----------------------------------------------------------------


def test_sandbox_status_and_test(env):
    (env[1] / "a.txt").write_text("a\n")
    res = _call("--json", "sandbox", "status")
    assert res.exit_code == 0
    data = json.loads(res.output)["data"]
    assert data["profile"] in ("workspace", "read-only", "full-access")
    assert data["home_locked"] is True

    res = _call("--json", "sandbox", "test", str(env[1] / "a.txt"), "--mode", "read")
    assert json.loads(res.output)["data"]["allowed"] is True

    res = _call("--json", "sandbox", "show", str(env[1] / "a.txt"))
    assert json.loads(res.output)["data"]["read"] is True

    res = _call("sandbox", "profiles")
    assert res.exit_code == 0
    assert "read-only" in res.output

    # sandbox exec runs a bounded command in the sandbox workdir
    import sys

    res = _call("sandbox", "exec", "--yes", "--", sys.executable, "-c", "print('inside')")
    assert res.exit_code == 0, res.output
    assert "inside" in res.output


def test_commands_of_the_terminal_find_a_cmd_script(env, tmp_path, monkeypatch):
    """`npm test` is one on Windows: `rinari verify` failed with a traceback."""
    import os
    import sys

    if sys.platform != "win32":
        pytest.skip("cmd scripts are Windows'")
    programs = tmp_path / "programs"
    programs.mkdir()
    (programs / "fake-npm.cmd").write_text("@echo ran %*\r\n", encoding="utf-8")
    monkeypatch.setenv("PATH", f"{programs};{os.environ['PATH']}")
    res = _call("sandbox", "exec", "--yes", "--", "fake-npm", "test")
    assert res.exit_code == 0 and "ran test" in res.output, res.output
    res = _call("verify", "fake-npm", "test")
    assert res.exit_code == 0, res.output


RUNS_A_PROGRAM = (["verify", "--"], ["sandbox", "exec", "--yes", "--"])


def _validations():
    ctx = build_app_context()
    try:
        rows = ctx.db.query("SELECT result, summary, detail FROM validation_records")
        return [(row["result"], row["summary"], row["detail"]) for row in rows]
    finally:
        ctx.close()


def test_the_command_verify_suggests_is_one_it_takes(env):
    """`rinari verify pytest -q` was refused: «No such option: -q»."""
    res = _call("verify")
    assert res.exit_code == 2 and "rinari verify -- pytest -q" in res.output, res.output


@pytest.mark.parametrize("command", RUNS_A_PROGRAM)
@pytest.mark.parametrize("program", ["no-such-program", "./no-such-program"])
def test_a_program_that_does_not_exist_is_named_in_one_line(env, command, program):
    """Both ended in a FileNotFoundError traceback."""
    res = _call(*command, program, "test")
    assert res.exit_code == 7, res.output
    assert res.output.strip() == f"error: Program not found: {program}"
    assert _validations() == []  # nothing ran, so nothing was checked


@pytest.mark.parametrize("command", RUNS_A_PROGRAM)
def test_a_program_that_does_not_start_says_why_in_one_line(env, command, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(subprocess, "run", refuse)
    res = _call(*command, sys.executable, "--version")
    assert res.exit_code == 12, res.output
    assert res.output.strip() == f"error: {sys.executable} did not start: Permission denied"


def test_a_folder_that_does_not_exist_is_not_a_missing_program(env, tmp_path):
    gone = tmp_path / "gone"
    res = _call(
        "sandbox", "exec", "--yes", "--project", str(gone), "--", sys.executable, "--version"
    )
    assert res.exit_code == 7, res.output
    assert res.output.strip() == f"error: Folder not found: {gone}"


def test_a_check_that_runs_out_of_time_is_kept_as_unfinished(env, monkeypatch):
    """It ended in a traceback after ten minutes, with no record of the run."""
    run = subprocess.run

    def never_ends(command, **kwargs):
        if sys.executable not in command:
            return run(command, **kwargs)
        raise subprocess.TimeoutExpired(command, kwargs["timeout"], output=b"3 passed so far\n")

    monkeypatch.setattr(subprocess, "run", never_ends)
    res = _call("verify", "--", sys.executable, "-m", "pytest")
    assert res.exit_code == 1, res.output
    assert res.output.splitlines() == [
        "3 passed so far",
        f"[NOT FINISHED] {sys.executable} -m pytest (timed out after 600s)",
    ]
    ((result, summary, detail),) = _validations()
    assert (result, summary) == ("error", "timed out after 600s")
    assert '"unfinished": true' in detail  # as shell.exec keeps it: it proves nothing


# --- update: tests/unit/test_update_rework.py ------------------------------
