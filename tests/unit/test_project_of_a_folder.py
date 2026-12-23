"""A command of the terminal works on the project its folder is in (0.4.6).

A session started in a folder of a project is of that project, but `rinari tasks`,
`verify`, `cache`, `agents` and `plugins` took the folder itself: what was saved from
one inside the project was seen neither from its root, nor by the agent, nor in the
app. And `--project .` was kept as «.», the same for every project.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from rinari.cli.commands import work
from tests.unit import test_session_delete as deletion
from tests.unit.test_plugins_runtime import make_plugin_dir
from tests.unit.test_session_delete import _terminal

services = deletion.services


@pytest.fixture(params=["its markers", "the app"])
def project(request, services, tmp_path) -> Path:
    """Known by its `.git`, or by being one of Rinari's with nothing in it that says so."""
    root = tmp_path / "app"
    (root / "src").mkdir(parents=True)
    if request.param == "its markers":
        (root / ".git").mkdir()
    else:
        services.projects.create(name="App", folders=[str(root)])
    return root


def _data(*command):
    done = _terminal(*command, as_json=True)
    assert done.exit_code == 0, done.output
    return json.loads(done.stdout)["data"]


def _titles(*command) -> list[str]:
    return [task["title"] for task in _data("tasks", "list", *command)]


def test_the_tasks_of_a_folder_are_its_projects(services, project, monkeypatch) -> None:
    monkeypatch.chdir(project)
    plan = _data("tasks", "add", "Plan it")
    monkeypatch.chdir(project / "src")
    build = _data("tasks", "add", "Build it", "--depends-on", plan["id"])
    assert build["project_root"] == str(project)
    assert _titles() == _titles("--project", str(project)) == ["Plan it", "Build it"]
    assert [task["id"] for task in _data("tasks", "blockers")] == [build["id"]]
    assert _data("tasks", "tree")["depths"][build["id"]] == 1
    assert _data("tasks", "show", plan["id"])["title"] == "Plan it"
    # Where the agent of this project looks.
    assert len(services.ctx.task_repo.list(str(project))) == 2


def test_a_task_saved_under_a_folder_of_the_project_is_still_its_own(
    services, project, tmp_path, monkeypatch
) -> None:
    inner = project / "vendor"
    inner.mkdir()
    services.projects.create(name="Vendor", folders=[str(inner)])
    for title, folder in (("Before", project / "src"), ("Theirs", inner), ("Far", tmp_path)):
        task = services.tasks.add(project, title)  # Saved as the terminal did from there.
        services.ctx.task_repo.update(task["id"], {"project_root": str(folder)})
        if title == "Before":
            before = task["id"]
    monkeypatch.chdir(project)
    after = _data("tasks", "add", "After", "--depends-on", before)["id"]
    assert _titles() == ["Before", "After"]
    waits = _terminal("tasks", "update", after, "--status", "in_progress")
    assert before in waits.output
    _data("tasks", "update", before, "--acceptance", "- [x] seen", "--validation", "- [x] seen")
    assert _data("tasks", "update", before, "--status", "done")["status"] == "done"
    assert _data("tasks", "update", after, "--status", "in_progress")["status"] == "in_progress"


def test_what_was_checked_in_a_folder_is_evidence_of_its_project(
    services, project, monkeypatch
) -> None:
    ran = []

    def run(command, cwd, timeout_s):
        ran.append(Path(cwd))
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(work, "run_program", run)
    monkeypatch.chdir(project / "src")
    _data("verify", "--", "check")
    # Its own check runs where it is: the manifest is the project's.
    (project / "package.json").write_text("{}", "utf-8")
    _data("verify")
    assert ran == [project / "src", project]
    kept = services.ctx.validation_repo.list(str(project), limit=5)
    assert {record["command"] for record in kept} == {"check", "npm test -- --silent"}


def test_what_was_checked_in_a_copy_is_evidence_of_the_copy(services, project, monkeypatch) -> None:
    copy = project / ".rinari-worktrees" / "rinari" / "fix"
    copy.mkdir(parents=True)
    monkeypatch.setattr(
        work, "run_program", lambda command, *_a, **_k: subprocess.CompletedProcess(command, 0)
    )
    monkeypatch.chdir(copy)
    _data("verify", "--", "check")
    assert services.ctx.validation_repo.list(str(project), limit=5) == []
    assert len(services.ctx.validation_repo.list(str(copy), limit=5)) == 1


def test_an_agent_and_a_plugin_go_to_the_project(services, project, tmp_path, monkeypatch) -> None:
    services.trust.add(project)
    monkeypatch.chdir(project / "src")
    _data("agents", "create", "scribe")
    assert (project / ".rinari" / "agents" / "scribe.md").is_file()
    assert "scribe" in {agent["name"] for agent in _data("agents", "list")}
    assert _data("agents", "show", "scribe")["name"] == "scribe"
    assert [row["ok"] for row in _data("agents", "validate", "scribe")] == [True]

    plugin = str(make_plugin_dir(tmp_path / "made"))
    assert (
        "is not trusted"
        not in _terminal("plugins", "install", plugin, "--source", "project").output
    )
    installed = project / ".rinari" / "plugins" / "demo"
    assert installed.is_dir()
    assert _data("plugins", "remove", "demo", "--source", "project") == {"removed": True}
    assert not installed.exists() and list((project / "src").iterdir()) == []


def test_the_index_is_the_projects_unless_a_folder_is_named(services, project, monkeypatch) -> None:
    (project / "main.py").write_text("def start():\n    return 1\n", "utf-8")
    monkeypatch.chdir(project / "src")
    assert _terminal("cache", "build").exit_code == 0
    assert _data("cache", "status")["project_root"] == str(project)
    found = _data("index", "search", "start")["symbols"]
    assert [symbol["rel_path"] for symbol in found] == ["main.py"]
    assert _data("index", "build", str(project / "src"))["project_root"] == str(project / "src")


def test_what_is_remembered_of_a_project_is_kept_by_its_root(
    services, project, tmp_path, monkeypatch
) -> None:
    here = ("--scope", "project", "--project")
    monkeypatch.chdir(project)
    saved = _data("memory", "add", "The port is 8080", *here, ".", "--topic", "port")["id"]
    assert services.memory.repo.project_get(str(project), saved) is not None
    monkeypatch.chdir(project / "src")
    assert [row["id"] for row in _data("memory", "list", *here, "..")["project"]] == [saved]
    assert _data("memory", "show", saved, *here, ".")["text"] == "The port is 8080"
    found = _data("context", "retrieve", "port", "--project", ".")["results"]
    assert [item["source"] for item in found] == ["memory"]

    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    assert _data("memory", "list", *here, ".")["project"] == []
    wrong = _terminal("memory", "add", "Lost", *here, "no-such-folder", "--topic", "port")
    assert wrong.exit_code == 7 and "Folder not found" in wrong.output


def test_what_a_project_made_and_did_is_found_from_any_folder_of_it(
    services, project, tmp_path, monkeypatch
) -> None:
    mine = services.sessions.new(project)
    services.artifacts.create_text(mine.id, "notes", "a.txt", "seen", project_root=str(project))
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    services.sessions.new(other)  # The latest one of all.
    monkeypatch.chdir(project / "src")
    assert len(_data("artifacts", "list", "--project", ".")) == 1
    assert _data("trace", "--project", ".")["session"] == mine.id
    assert _data("flow")["scope"]["id"] == mine.project_id
    unknown = _terminal("trace", "--project", str(tmp_path))
    assert unknown.exit_code == 7 and "No registered project" in unknown.output
