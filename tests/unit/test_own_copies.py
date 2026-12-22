"""What is done in a copy of the project says nothing about the project (2026-12 review).

A subagent may work in a copy of its own (`use_worktree`), and so may a child
conversation: a folder inside the project, made from its last commit. What is
written, looked at, run and verified there is about that copy until its branch
is merged.
"""

from __future__ import annotations

import os
import subprocess
import sys
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from rinari.agents.worktree_manager import WorktreeManager
from rinari.changes.tracker import TurnChangeTracker, scan
from rinari.cli import agent_runtime, slash
from rinari.cli.session_flow import _snapshot
from rinari.models.types import ModelResponse, ProviderCapabilities, StopReason, ToolCall
from rinari.shared.clock import FakeClock
from rinari.shared.copies import copy_of, own_copy, work_tree
from rinari.storage.records import WorktreeBaselineRecord
from rinari.tools.definition import TurnState, work_path
from rinari.tools.native.git import git_diff, git_log, git_status
from rinari.verify.revision import revision

from . import test_engine_turns as base
from .test_approval_pause import _start, _until_end
from .test_engine_turns import _req
from .test_subagent_inheritance_review import _parent_ctx

services = base.services
server = base.server

RIGHT = "def add(a, b):\n    return a + b\n"
WRONG = "def add(a, b):\n    return a - b\n"
CHECK = (
    "import sys\n"
    "from app import add\n"
    "ok = add(1, 2) == 3\n"
    "print('1 passed' if ok else '1 failed')\n"
    "sys.exit(0 if ok else 1)\n"
)


def _git(cwd, *args) -> str:
    identity = ["-c", "user.name=T", "-c", "user.email=t@example.test"]
    done = subprocess.run(
        ["git", *identity, *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return done.stdout


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "app"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "T")
    _git(root, "config", "user.email", "t@example.test")
    (root / "app.py").write_text("def add(a, b):\n    return b + a\n", encoding="utf-8")
    (root / "check.py").write_text(CHECK, encoding="utf-8")
    (root / ".gitignore").write_text("__pycache__/\n.rinari/\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


@pytest.fixture
def copy(repo) -> Path:
    return WorktreeManager(repo).create("agt_009").path


# -- which copy a path is in --------------------------------------------------------


def test_a_path_is_in_the_innermost_copy_or_in_none(tmp_path) -> None:
    root = tmp_path / "app"
    one = root / ".rinari-worktrees" / "rinari" / "agt-001"
    inner = one / ".rinari-worktrees" / "rinari" / "agt-002"
    assert copy_of(str(one)) == copy_of(str(one / "src" / "x.py")) == str(one)
    assert copy_of(str(inner / "x.py")) == str(inner)
    for other in (root, root / "src", root / ".rinari-worktrees", one.parent):
        assert copy_of(str(other)) == ""
    assert copy_of("http://localhost:5173/x") == copy_of("") == copy_of(None) == ""


def test_who_works_in_a_copy_works_in_that_tree(tmp_path) -> None:
    root = tmp_path / "app"
    one = root / ".rinari-worktrees" / "rinari" / "agt-001"
    two = root / ".rinari-worktrees" / "rinari" / "agt-002"
    for folder in (one / "web" / "src", two, root / "src"):
        folder.mkdir(parents=True)
    # In the project, wherever the conversation was opened from.
    assert own_copy(root, root) is own_copy(root, root / "src") is own_copy(root, None) is None
    assert work_tree(root, root / "src") == work_tree(root, root, root / "src") == root
    # In a copy, and in the subfolder of it that the project is.
    assert own_copy(root, one / "web") == work_tree(root, one / "web") == one / "web"
    assert work_tree(root, one / "web", one / "web" / "src") == one / "web"
    # Another tree than the one they work in: the project, or the whole of that copy.
    assert work_tree(root, one / "web", root / "src") == root
    assert work_tree(root, root, one / "web") == one and work_tree(root, one, two) == two
    # A project may be a copy itself; a copy that is gone is no tree.
    assert own_copy(one, one / "web") is None and work_tree(one, one / "web") == one
    assert work_tree(root, one.parent / "agt-009") == root
    assert work_tree(None, root) is None and work_tree(None, one) == one


# -- the turn's own facts -------------------------------------------------------------


def test_the_turn_keeps_each_tree_apart(tmp_path) -> None:
    root = work_path(str(tmp_path / "app"), None)
    own = work_path(str(tmp_path / "app" / ".rinari-worktrees" / "rinari" / "agt-001"), None)
    page, note = work_path("index.html", root), work_path("notes.md", own)
    turn = TurnState()
    agent = turn.for_agent()
    turn.note_write([page])
    agent.note_run("npm test", own)
    assert not turn.ran_since_last_write("npm test", root)  # it ran on another tree
    assert agent.ran_since_last_write("npm test", own)
    turn.note_run("npm test", root)
    agent.note_write([note])
    assert turn.ran_since_last_write("npm test", root)  # that write is not in the project
    assert not agent.ran_since_last_write("npm test", own)
    agent.note_look("file", note)
    agent.note_look("page", "http://localhost:5173/", own)
    assert agent.looked_since_last_write(own) and not turn.looked_since_last_write(root)
    turn.note_look("page", "http://localhost:5173/", root)
    assert turn.looked_since_last_write(root)


# -- a subagent in its copy ----------------------------------------------------------


class _Both:
    """Answers the turn (it can delegate) and its subagent apart; the last answer stays."""

    def __init__(self, mother, child):
        self._scripts = {"mother": list(mother), "child": list(child)}
        self.requests = []

    def capabilities(self):
        return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

    def invoke(self, request):
        self.requests.append(request)
        names = {tool.name for tool in request.tools or ()}
        script = self._scripts["mother" if "agent.spawn" in names else "child"]
        return script.pop(0) if len(script) > 1 else script[0]


def _call(tool, **arguments):
    return ModelResponse(content="", tool_calls=(ToolCall(f"c{id(arguments)}", tool, arguments),))


def _say(text):
    return ModelResponse(content=text, stop_reason=StopReason.END_TURN)


def _check(**more):
    return _call("shell.exec", argv=[sys.executable, "check.py"], **more)


def _by_hand():
    from rinari.tools.definition import command_text

    command = command_text({"argv": [sys.executable, "check.py"]})
    return _call("verify.record", kind="test", result="passed", command=command, summary="ok")


_TAGS = count()
SPAWN = _call("agent.spawn", agent="implementer", objective="prueba la suma", use_worktree=True)
WAIT = _call("agent.wait", agent_id="agt_001", timeout_s=60)
DONE = _say("Arreglé la suma y las pruebas pasan.")
LOOKED = _call("verify.record", kind="manual", result="passed", summary="abrí la página")


def _project_chat(server, services, repo) -> str:
    made = server.handle_line(_req("new", "session.create", {"cwd": str(repo)}))
    assert made["ok"], made
    session = made["result"]["session"]
    assert session["kind"] == "PROJECT"
    services.sessions.set_permission(session["id"], "full-access")
    return session["id"]


def _verdict(server, sid, message="arregla la suma y pruébala", *, everything=False):
    server.drain_events()
    _start(server, sid, message, tag=f"t{next(_TAGS)}")
    seen = _until_end(server, sid, timeout=60)
    assert seen[-1]["event"] == "turn.completed", seen[-1]
    [gate] = [evt["payload"] for evt in seen if evt["event"] == "verification.completed"]
    return (gate, seen) if everything else gate


@pytest.mark.parametrize(
    ("mother", "child", "outcome", "code"),
    [
        # She breaks the sum; the copy, made from the last commit, still passes.
        (
            [_call("fs.write", path="app.py", content=WRONG), SPAWN, WAIT, DONE],
            [_check(verifies="test"), _say("Pasan.")],
            "IMPLEMENTED_UNVERIFIED",
            "no_evidence",
        ),
        (
            [_call("fs.write", path="app.py", content=WRONG), SPAWN, WAIT, DONE],
            [_check(), _by_hand(), _say("Pasan.")],
            "IMPLEMENTED_UNVERIFIED",
            "no_evidence",
        ),
        # She never opened her page; it read its own notes back.
        (
            [_call("fs.write", path="index.html", content="<h1>"), SPAWN, WAIT, LOOKED, DONE],
            [
                _call("fs.write", path="NOTES.md", content="notas"),
                _call("fs.read", path="NOTES.md"),
                _say("Notas hechas."),
            ],
            "IMPLEMENTED_UNVERIFIED",
            "declared",
        ),
        # Her tests pass; an idea it tried in its copy does not work.
        (
            [
                _call("fs.write", path="app.py", content=RIGHT),
                _check(verifies="test"),
                SPAWN,
                WAIT,
                DONE,
            ],
            [
                _call("fs.write", path="app.py", content=WRONG),
                _check(verifies="test"),
                _say("Esa idea no sirve."),
            ],
            "DONE",
            "passed",
        ),
        # Her tests passed; what it writes in its copy changes nothing of hers.
        (
            [
                _call("fs.write", path="app.py", content=RIGHT),
                _check(),
                SPAWN,
                WAIT,
                _by_hand(),
                DONE,
            ],
            [_call("fs.write", path="NOTES.md", content="notas"), _say("Notas hechas.")],
            "DONE",
            "passed",
        ),
    ],
    ids=["passes-there", "by-hand-there", "looks-there", "fails-there", "writes-there"],
)
def test_what_a_subagent_does_in_its_copy_is_not_the_projects(
    server, services, repo, monkeypatch, mother, child, outcome, code
) -> None:
    model = _Both(mother, child)
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: model)
    gate = _verdict(server, _project_chat(server, services, repo))
    assert (gate["outcome"], gate["details"][0]["code"]) == (outcome, code), gate["reasons"]


def test_a_check_the_turn_runs_in_a_copy_says_that_it_is_about_the_copy(
    server, services, repo, copy, monkeypatch
) -> None:
    mother = [
        _call("fs.write", path="app.py", content=WRONG),
        _check(verifies="test", cwd=str(copy)),
        DONE,
    ]
    model = _Both(mother, [])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *args: model)
    gate = _verdict(server, _project_chat(server, services, repo))
    assert (gate["outcome"], gate["details"][0]["code"]) == (
        "IMPLEMENTED_UNVERIFIED",
        "no_evidence",
    )
    assert services.verification.latest(repo) == []
    [record] = services.verification.latest(copy)
    assert record["result"] == "passed"
    told = "\n".join(str(message.content) for message in model.requests[-1].messages)
    assert '"counts_as": "copy"' in told


# -- a child conversation in its copy -------------------------------------------------


@pytest.fixture
def model(monkeypatch) -> dict:
    """What answers each conversation from now on: `model[session_id] = _Both(…)`.

    The mother is woken when her child ends: she must not take its script.
    """
    models: dict = {}
    quiet = _Both([_say("Listo.")], [_say("Listo.")])
    monkeypatch.setattr(
        agent_runtime, "_caller_for", lambda _services, record: models.get(record.id, quiet)
    )
    return models


def _child_chat(server, services, project) -> tuple[str, Path]:
    mother = _project_chat(server, services, project)
    opened = server._turns.children.create(
        mother, title="Suma nueva", prompt="Espera las instrucciones del dueño.", origin="start"
    )
    child = opened["child_session_id"]
    _until_end(server, child, timeout=30)
    services.sessions.set_permission(child, "full-access")
    return child, Path(opened["worktree_path"])


def test_a_child_conversation_works_and_is_judged_in_its_copy(
    server, services, repo, model
) -> None:
    """Its relative paths and its commands went to the project's folder, where it
    was told not to work."""
    child, own = _child_chat(server, services, repo)
    before = (repo / "app.py").read_text(encoding="utf-8")
    model[child] = _Both(
        [_call("fs.write", path="app.py", content=RIGHT), _check(verifies="test"), DONE], []
    )
    gate, seen = _verdict(server, child, everything=True)
    assert gate["outcome"] == "DONE"
    assert (own / "app.py").read_text(encoding="utf-8") == RIGHT
    assert (repo / "app.py").read_text(encoding="utf-8") == before
    assert services.verification.latest(repo) == [] and len(services.verification.latest(own)) == 1
    [changes] = [evt["payload"] for evt in seen if evt["event"] == "turn.changes.completed"]
    assert [row["path"] for row in changes["files"]] == ["app.py"]
    # A change after the check, in the copy, makes it old.
    model[child] = _Both(
        [_check(verifies="test"), _call("fs.write", path="app.py", content=WRONG), DONE], []
    )
    gate = _verdict(server, child)
    assert (gate["outcome"], gate["details"][0]["code"]) == ("IMPLEMENTED_UNVERIFIED", "stale")


def test_a_child_of_a_project_in_a_subfolder_works_in_that_subfolder(
    server, services, tmp_path, repo, model
) -> None:
    web = tmp_path / "all" / "web"
    web.parent.mkdir()
    repo.rename(web)
    (web / ".git").rename(web.parent / ".git")
    _git(web.parent, "add", "-A")
    _git(web.parent, "commit", "-q", "-m", "the project is a subfolder")
    services.projects.add(web)
    child, own = _child_chat(server, services, web)
    here = Path(services.sessions.show(child).current_cwd)
    assert here == own / "web" and (here / "app.py").is_file()
    model[child] = _Both(
        [_call("fs.write", path="app.py", content=RIGHT), _check(verifies="test"), DONE], []
    )
    assert _verdict(server, child)["outcome"] == "DONE"
    assert (here / "app.py").read_text(encoding="utf-8") == RIGHT
    assert len(services.verification.latest(here)) == 1
    # The branch is still the whole repository's: the owner merges it as ever.
    merged = server.handle_line(_req("i", "session.child.integrate", {"child_session_id": child}))
    assert merged["ok"] and merged["result"]["integrated"] is True, merged
    assert (web / "app.py").read_text(encoding="utf-8") == RIGHT
    assert services.sessions.show(child).current_cwd == str(web)


@pytest.mark.parametrize("own_copy", [False, True], ids=["with-it", "in-a-copy-of-its-own"])
def test_a_subagent_of_a_child_conversation_starts_from_its_work(
    server, services, repo, model, own_copy
) -> None:
    """It worked in the project's folder, or in a copy of the project's last commit."""
    child, own = _child_chat(server, services, repo)
    (own / "fresh.txt").write_text("de la hija", encoding="utf-8")
    _git(own, "add", "-A")
    _git(own, "commit", "-q", "-m", "lo suyo")
    spawn = _call(
        "agent.spawn", agent="implementer", objective="escribe la nota", use_worktree=own_copy
    )
    read_and_write = [
        _call("fs.read", path="fresh.txt"),
        _call("fs.write", path="n.txt", content="x"),
    ]
    model[child] = _Both([spawn, WAIT, DONE], [*read_and_write, _say("Escrita.")])
    server.drain_events()
    _start(server, child, "delega la nota")
    _until_end(server, child, timeout=60)
    there = repo / ".rinari-worktrees" / "rinari" / "agt-001" if own_copy else own
    assert (there / "n.txt").is_file() and not (repo / "n.txt").exists()
    seen = "\n".join(str(m.content) for request in model[child].requests for m in request.messages)
    assert "de la hija" in seen


def test_the_files_shown_are_those_of_the_tree_the_chat_works_in(
    server, services, repo, model
) -> None:
    child, own = _child_chat(server, services, repo)
    (own / "fresh.py").write_text("x = 1\n", encoding="utf-8")
    mother = services.sessions.show(child).parent_session_id
    for session_id, python in (
        (mother, ["app.py", "check.py"]),
        (child, ["app.py", "check.py", "fresh.py"]),
    ):
        query = {"session_id": session_id, "query": ".py"}
        found = server.handle_line(_req(f"f{session_id}", "workspace.file.search", query))
        assert sorted(row["relative_path"] for row in found["result"]["files"]) == python
        listed = server.handle_line(
            _req(f"d{session_id}", "workspace.dir.list", {"session_id": session_id})
        )
        names = [entry["name"] for entry in listed["result"]["entries"]]
        assert [name for name in names if name.endswith(".py")] == python
    # What a client asks the changes, the branch and the files of.
    rows = server.handle_line(_req("list", "session.list", {}))["result"]["sessions"]
    works = {row["id"]: row["work_root"] for row in rows}
    assert works[mother] == str(repo) and works[child] == str(own)


def test_opening_the_project_in_a_terminal_leaves_a_child_in_its_copy(
    server, services, repo, model
) -> None:
    """It took the last conversation of the project, a child, out of its copy."""
    child, own = _child_chat(server, services, repo)
    mother = services.sessions.show(child).parent_session_id
    services.ctx.session_repo.update_fields(child, last_active_at="2099-01-01T00:00:00Z")
    assert services.sessions.start(repo).session.id == mother
    assert services.sessions.resume(child, cwd=repo).session.current_cwd == str(own)
    assert services.sessions.resume(mother, cwd=repo).session.current_cwd == str(repo)


def _terminal(services, record, command) -> str:
    """What Rinari's own terminal answers to `command` in that conversation."""
    console = Console(record=True, no_color=True, width=200)
    slash.handle(SimpleNamespace(record=record, services=services), console, command)
    return console.export_text()


def test_what_the_owner_opens_or_undoes_in_a_child_is_in_its_copy(
    server, services, repo, model, monkeypatch
) -> None:
    """The terminal opened in the project's folder, and `/diff` and `/undo` were
    about its files."""
    child, own = _child_chat(server, services, repo)
    record = services.sessions.show(child)
    mother = services.sessions.show(record.parent_session_id)
    assert server._pty._resolve_cwd(None, child) == own.resolve()
    assert server._pty._resolve_cwd(None, mother.id) == repo.resolve()
    branch = _git(own, "rev-parse", "--abbrev-ref", "HEAD").strip()
    assert record.git_branch == branch != "main"
    # What the project had pending when the child began is not in the copy.
    (repo / "app.py").write_text("# app\n", encoding="utf-8")
    pending = [WorktreeBaselineRecord(child, "app.py", "M", "0" * 64, "2026-12-22")]
    services.ctx.worktree_repo.insert_many(child, pending, taken_at="2026-12-22")
    (own / "app.py").write_text("# copy\n", encoding="utf-8")
    # With no `--session`: the one that works in that folder.
    made = {tree: services.checkpoints.create(tree) for tree in (own, repo)}
    assert [made[own]["project_root"], made[repo]["project_root"]] == [str(own), str(repo)]
    assert (made[own]["session_ref"], made[own]["agent_changes"]) == (child, 1)
    for row, tree, other in ((record, own, repo), (mother, repo, own)):
        diff, points = (_terminal(services, row, word) for word in ("/diff", "/checkpoint"))
        assert ("+# copy" in diff, "+# app" in diff) == (tree == own, tree == repo)
        assert made[tree]["id"] in points and made[other]["id"] not in points
        (tree / "app.py").write_text("# broken\n", encoding="utf-8")
    monkeypatch.setattr("typer.prompt", lambda *args, **kwargs: "y")
    done = _terminal(services, record, "/undo")
    assert "would put back 1 path(s)" in done and "restored" in done and "app.py" in done
    assert [(tree / "app.py").read_text("utf-8") for tree in (own, repo)] == [
        "# copy\n",
        "# broken\n",
    ]
    assert "nothing to undo" in _terminal(services, record, "/undo")
    assert _snapshot(services, record)["git"] == {"branch": branch, "dirty": True}
    assert server._elsewhere._project_of(record) == {
        "root": str(repo),
        "name": "app",
        "remote": None,
        "commit": _git(own, "rev-parse", "HEAD").strip(),
        "branch": branch,
        "dirty": True,
    }


def test_a_file_pinned_in_a_child_is_the_one_of_its_copy(server, services, repo, model) -> None:
    child, own = _child_chat(server, services, repo)
    (own / "app.py").write_text(RIGHT, encoding="utf-8")
    record = services.sessions.show(child)
    for session_id, cwd, there in (
        (child, record.current_cwd, True),
        (record.parent_session_id, str(repo), False),
    ):
        services.retrieval.pin(session_id, "file", "app.py")
        block = services.retrieval.pinned_block(session_id, record.project_root_snapshot, cwd)
        assert ("return a + b" in block) is there


def test_what_is_kept_of_a_compacted_child_is_of_its_copy(server, services, repo, model) -> None:
    child, own = _child_chat(server, services, repo)
    services.verification.record(repo, kind="test", result="failed", command="npm test")
    services.verification.record(own, kind="test", result="passed", command="npm test")
    record = services.sessions.show(child)
    root, build = record.project_root_snapshot, services.context.build_evidence
    assert build(child, root, record.current_cwd)["validations"] == ["test: passed (npm test)"]
    assert build(record.parent_session_id, root, root)["validations"] == ["test: failed (npm test)"]


def test_the_branch_of_the_last_work_is_noted_for_the_tree_it_was_in(
    server, services, repo, model
) -> None:
    """A child's turn made the branch the project was on the one of its last work:
    the owner was not told of a change of branch made meanwhile."""
    from rinari.projects.branch_tracking import BranchTracker

    child, own = _child_chat(server, services, repo)
    server.drain_events()
    _start(server, child, "sigue")
    _until_end(server, child, timeout=60)
    tracker = BranchTracker(services.ctx.db, services.ctx.clock)
    there, here = (
        tracker.last(os.path.normcase(str(tree.resolve()))) or {} for tree in (own, repo)
    )
    assert there["session_id"] == child and there["branch"].startswith("rinari/")
    assert here.get("session_id") != child


# -- the tools that look at a tree -----------------------------------------------------


def test_git_looks_at_the_copy_it_is_used_in(repo, copy) -> None:
    from dataclasses import replace

    (repo / "app.py").write_text(WRONG, encoding="utf-8")
    (copy / "NOTES.md").write_text("notas\n", encoding="utf-8")
    _git(copy, "add", "NOTES.md")
    _git(copy, "commit", "-q", "-m", "notas")
    (copy / "check.py").write_text(CHECK + "\n", encoding="utf-8")
    project = _parent_ctx(repo, FakeClock())
    there = replace(project, cwd=copy)
    status = git_status({}, there).data
    assert status["branch"].startswith("rinari/")
    assert [row["path"] for row in status["files"]] == ["check.py"]
    assert "check.py" in git_diff({}, there).data["diff"]
    assert "notas" in str(git_log({}, there).data)
    assert [row["path"] for row in git_status({}, project).data["files"]] == ["app.py"]


def test_a_copy_is_no_part_of_the_project(services, repo, copy) -> None:
    from dataclasses import replace

    before = revision(repo), revision(copy)
    (copy / "app.py").write_text(WRONG + "# otra\n", encoding="utf-8")
    assert revision(repo) == before[0] and revision(copy) != before[1]
    assert not [path for path in scan(repo)[0] if ".rinari-worktrees" in path]
    assert _git(repo, "status", "--porcelain") == ""  # nor does git list it there
    # A command run in the copy is followed there.
    record = SimpleNamespace(id="ses_x", project_id=None)
    tracker = TurnChangeTracker(services, record, "turn_x")
    ctx = replace(_parent_ctx(repo, FakeClock()), kind="PROJECT", cwd=copy)
    seen = tracker.before_tool("shell.exec", {"command": "touch made.txt"}, ctx)
    (copy / "made.txt").write_text("x", encoding="utf-8")
    (repo / "hers.txt").write_text("x", encoding="utf-8")
    assert [Path(path).name for path in tracker.after_tool(seen)] == ["made.txt"]
