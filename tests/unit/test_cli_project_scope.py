"""What is of a project is found, and saved, by the project's folder (0.4.6)."""

from __future__ import annotations

import json

import pytest

from rinari.application.context import build_app_context
from rinari.application.services import build_services
from rinari.mcp.client import McpError
from rinari.shared.paths import ENV_HOME
from tests.unit.test_cli_commands_coverage import _provider
from tests.unit.test_session_delete import _terminal


@pytest.fixture
def work(tmp_path, monkeypatch):
    """A registered project without `.git`."""
    folder = tmp_path / "work"
    (folder / "sub").mkdir(parents=True)
    monkeypatch.setenv(ENV_HOME, str(tmp_path / "rinari-home"))
    monkeypatch.chdir(folder)
    assert _terminal("project", "add", ".").exit_code == 0
    assert _terminal("trust", "add", ".").exit_code == 0
    return folder


@pytest.fixture
def services():
    opened = []

    def build():
        ctx = build_app_context()
        opened.append(ctx)
        return build_services(ctx)

    yield build
    for ctx in opened:
        ctx.close()


def _listed(*command) -> list[str]:
    data = json.loads(_terminal(*command, as_json=True).stdout)["data"]
    return [row["name"] for row in data["skills"]]


def test_a_server_added_from_a_project_is_that_projects_alone(
    work, services, tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(work / "sub")
    added = _terminal("mcp", "add", "local", "--scope", "project", "--", "no-such-program")
    assert added.exit_code == 0, added.output
    other = tmp_path / "other"
    other.mkdir()
    s = services()
    s.trust.add(other)
    row = s.mcp.show("local", "project")
    assert s.mcp._trusted(row, work)
    assert not s.mcp._trusted(row, other)


def test_a_server_saved_without_its_folder_is_offered_nowhere_and_says_so(work, services) -> None:
    s = services()
    s.mcp.add("orphan", ["no-such-program"], scope="project")  # as older versions saved it
    row = s.mcp.show("orphan", "project")
    assert not s.mcp._trusted(row, work)
    with pytest.raises(McpError) as refused:
        s.mcp.connect("orphan", work)
    assert refused.value.hint == "project_unknown"
    assert s.mcp.view(row)["connection"]["hint"] == "project_unknown"
    for command in (("mcp", "list"), ("mcp", "show", "orphan")):
        assert "rinari mcp add orphan --scope project" in _terminal(*command).output
    # Added again from the folder, it is that project's.
    assert _terminal("mcp", "add", "orphan", "--scope", "project", "--", "x").exit_code == 0
    assert s.mcp._trusted(s.mcp.show("orphan", "project"), work)


def test_skills_and_hooks_of_a_project_without_git_are_found_from_inside_it(
    work, monkeypatch
) -> None:
    skill = work / ".rinari" / "skills" / "tidy"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: tidy\ndescription: Tidy the notes of this project.\n---\nTidy.\n", "utf-8"
    )
    hook = {"name": "h", "event": "PreToolUse", "handler_type": "shell", "command": "exit 0"}
    (work / ".rinari" / "hooks.json").write_text(json.dumps([hook]), "utf-8")
    monkeypatch.chdir(work / "sub")
    assert "tidy" in _listed("skills", "list")
    assert "h" in _terminal("hooks", "list").output


def _projects() -> list[tuple[str, bool]]:
    data = json.loads(_terminal("project", "list", as_json=True).stdout)["data"]
    return [(row["id"], row["archived"]) for row in data]


def test_removing_a_project_with_conversations_archives_it(work, services) -> None:
    ((project, _),) = _projects()
    s = services()
    _provider()
    session = s.sessions.new(cwd=work)
    assert session.project_id == project
    removed = _terminal("project", "remove", ".")
    assert removed.exit_code == 0 and "archived" in removed.output
    assert _projects() == [(project, True)]
    assert s.sessions.show(session.id).project_id == project
    # Adding it again brings it back.
    assert _terminal("project", "add", ".").exit_code == 0
    assert _projects() == [(project, False)]


def test_removing_a_project_without_conversations_forgets_it(work) -> None:
    assert _terminal("project", "remove", ".").exit_code == 0
    assert _projects() == []


def test_adding_an_archived_project_brings_it_back(work, services) -> None:
    ((project, _),) = _projects()
    services().projects.archive(project)
    assert _terminal("project", "add", ".").exit_code == 0
    assert _projects() == [(project, False)]


@pytest.mark.parametrize("inside", [".", "sub"])
def test_a_registered_project_without_git_is_seen_as_one(work, monkeypatch, inside) -> None:
    monkeypatch.chdir(work / inside)
    root = str(work.resolve())

    def told(*command) -> dict:
        result = _terminal(*command, as_json=True)
        return json.loads(result.stdout)["data"]

    status = told("status")
    assert (status["kind"], status["project_root"]) == ("PROJECT", root)
    assert told("project", "current")["root"] == root
    assert told("project", "root")["root"] == root
    info = told("project", "info")
    assert (info["root"], info["trust"]["state"]) == (root, "trusted")
    assert told("project", "doctor")["checks"]["detected"] is True
    assert told("project", "permission")["id"] == _projects()[0][0]
    for command in (("permissions", "show"), ("sandbox", "status")):
        said = _terminal(*command)
        assert said.exit_code == 0 and root in said.output, said.output
