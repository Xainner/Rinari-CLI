"""`rinari mcp`: a project's server is its folder's alone, and no secret is printed."""

from __future__ import annotations

import json
import subprocess

import pytest
from typer.testing import CliRunner

from rinari.cli.main import app
from rinari.shared.paths import ENV_HOME

SECRET = "sk-VERYSECRET-1234567890"


@pytest.fixture
def cli(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_HOME, str(tmp_path / "home"))
    monkeypatch.setenv("RINARI_KEYRING", "0")

    def call(*args, folder=None):
        if folder is not None:
            monkeypatch.chdir(folder)
        return CliRunner().invoke(app, list(args))

    return call


@pytest.fixture
def folders(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for folder in (a, b):
        folder.mkdir()
        subprocess.run(["git", "init", "-q", str(folder)], check=True)
    return a, b


def _servers(call):
    return json.loads(call("--json", "mcp", "list").output)["data"]["servers"]


@pytest.mark.parametrize(
    "args",
    [
        ("mcp", "disable", "notes", "--scope", "project"),
        ("mcp", "enable", "notes", "--scope", "project"),
        ("mcp", "remove", "notes", "--scope", "project"),
        ("mcp", "add", "notes", "--scope", "project", "--", "server-of-b"),
    ],
)
def test_another_folder_never_touches_a_projects_server(cli, folders, args):
    a, b = folders
    cli("mcp", "add", "notes", "--scope", "project", "--", "server-of-a", folder=a)
    before = _servers(cli)
    assert before[0]["project_root"]
    out = cli(*args, folder=b)
    assert "removed notes" not in out.output
    assert _servers(cli) == before


def test_project_names_another_folder_for_remove(cli, folders):
    a, b = folders
    cli("mcp", "add", "notes", "--scope", "project", "--", "server-of-a", folder=a)
    assert "not found" in cli("mcp", "remove", "notes", "--project", str(b)).output
    assert _servers(cli)
    assert "removed notes" in cli("mcp", "remove", "notes", "--project", str(a)).output
    assert not _servers(cli)


def test_no_command_prints_a_secret_passed_to_a_program(cli, tmp_path):
    added = cli(
        "mcp",
        "add",
        "local",
        "--",
        "npx",
        "srv",
        f"--api-key={SECRET}",
        "--token",
        "plainvalue99",
        folder=tmp_path,
    )
    outputs = [added.output, cli("mcp", "list").output, cli("mcp", "show", "local").output]
    for verb in ("disable", "enable", "show"):
        outputs.append(cli("--json", "mcp", verb, "local").output)
    for output in outputs:
        assert SECRET not in output and "plainvalue99" not in output
    assert "npx srv" in outputs[2]


def test_a_key_in_the_address_is_not_printed(cli, tmp_path):
    cli("mcp", "add", "api", "--url", f"https://example.com/mcp?token={SECRET}", folder=tmp_path)
    for args in (("mcp", "list"), ("mcp", "show", "api"), ("--json", "mcp", "disable", "api")):
        out = cli(*args)
        assert out.exit_code == 0 and SECRET not in out.output
