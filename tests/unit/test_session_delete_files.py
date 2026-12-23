"""The files a conversation leaves go with it when it is deleted (0.4.6).

Only its rows went. The whole outputs its tools saved, the copies that undo its
changes, what it downloaded and its chat folder stayed for ever, with nothing
left that named them.
"""

from __future__ import annotations

import json
import os
import threading
import time
from hashlib import sha256
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import pytest

from rinari.agents.orchestrator import agent_session
from rinari.application.session_files import _NAMED_IN, SessionFiles
from rinari.engine_protocol.protocol import CAPABILITIES
from rinari.storage.records import SessionEventRecord, SessionMessageRecord
from rinari.storage.repositories.agency import TeamRepository
from tests.unit import test_session_delete as deletion
from tests.unit.test_removal import _link, _write, open_elsewhere
from tests.unit.test_session_delete import _call, _delete, _insert, _terminal

services, server = deletion.services, deletion.server
both_clients = pytest.mark.parametrize("client", ["terminal", "protocol"])
_turns = count()


def _chat(server) -> tuple[str, Path]:
    """A chat without a folder of the owner's: its id, and the one made for it."""
    session = _call(server, "session.create", {"chat": True})["result"]["session"]
    return session["id"], Path(session["current_cwd"])


def _artifacts(services, session_id: str) -> Path:
    return services.ctx.layout.artifacts_dir / session_id


def _change(services, session_id: str, path: Path, before: str) -> Path:
    """A turn of it writes a file that said `before`; the copy kept to undo that."""
    _write(path, before)
    record = services.sessions.show(session_id)
    tracker = services.changes.begin(services, record, f"turn_{next(_turns)}")
    seen = tracker.before_tool("fs.write", {"path": str(path)}, SimpleNamespace(cwd=path.parent))
    _write(path, "after")
    tracker.after_tool(seen)
    tracker.finalize()
    digest = sha256(before.encode()).hexdigest()
    return services.changes.blobs.root / digest[:2] / digest


def _show(services, session_id: str, path: Path) -> None:
    """It hands that file to the owner (`file.present`)."""
    event = SessionEventRecord(
        id=services.ctx.ids.new("evt"),
        session_id=session_id,
        seq=0,
        type="file.presented",
        payload={"present_id": "p", "items": [{"path": str(path), "name": path.name}]},
        created_at="2026-12-22T10:00:00Z",
    )
    services.ctx.event_repo.insert(event)


def _pending(services) -> list[str]:
    return list(services.ctx.config_repo.keys_with_prefix("session.files."))


def _files(removed: int, kept: dict[Path, bool] | None = None, pending: int = 0) -> dict:
    """The report of a deletion; `kept`, each place and whether something uses it."""
    places = [{"path": str(path), "in_use": used} for path, used in (kept or {}).items()]
    return {"removed": removed, "pending": pending, "kept": places}


@pytest.mark.parametrize("cascade", [False, True])
@both_clients
def test_what_nobody_can_reach_any_more_goes(client, cascade, services, server, tmp_path) -> None:
    home = services.ctx.home

    def leave(session_id: str) -> list[Path]:
        job = {"job_id": "att", "session_id": session_id, "attachments": [{"name": "will.pdf"}]}
        jobs = home / "artifacts" / ".attachment_jobs"
        return [
            _write(_artifacts(services, session_id) / "runtime" / "call.txt"),
            _write(
                _artifacts(services, agent_session(session_id, "agt_001")) / "runtime" / "a.txt"
            ),
            _write(home / "browser" / "profiles" / session_id / "one" / "Cookies"),
            _write(jobs / f"att_{session_id}.json", json.dumps(job)),
            _change(services, session_id, tmp_path / "papers" / f"{session_id}.md", session_id),
        ]

    (gone, folder), (other, others_folder) = _chat(server), _chat(server)
    left, others = leave(gone), leave(other)
    (folder / "empty").mkdir()

    report, error = _delete(client, server, gone, cascade=cascade)

    assert error is None
    assert report["files"] == _files(removed=5)
    assert not [path for path in left if path.exists()]
    assert not folder.exists()
    assert not _artifacts(services, gone).exists()
    assert all(path.exists() for path in others) and others_folder.is_dir()
    assert (tmp_path / "papers" / f"{gone}.md").read_text(encoding="utf-8") == "after"
    assert _pending(services) == []


@both_clients
def test_downloads_go_with_cascade_and_the_chat_folder_with_its_files_only_if_asked(
    client, services, server
) -> None:
    for cascade, files in ((False, False), (True, False), (False, True), (True, True)):
        session_id, folder = _chat(server)
        services.artifacts.create_text(session_id, "notes", "plan.md", "hello")
        downloaded = _write(_artifacts(services, session_id) / "report.pdf")
        made = _write(folder / "my thesis.docx")

        report, _ = _delete(client, server, session_id, cascade=cascade, files=files)

        assert report["cascade"]["artifacts_removed"] == int(cascade)
        places = {} if cascade else {downloaded.parent: False}
        if not files:
            places[folder] = False
        assert report["files"] == _files(removed=2 * cascade + files, kept=places)
        assert downloaded.exists() is not cascade
        assert made.exists() is not files and folder.exists() is not files


def test_a_file_put_there_while_it_is_deleted_stays(services, server) -> None:
    """The folder was empty when the deletion looked."""
    session_id, folder = _chat(server)
    files = services.sessions.files
    leaving = files.leaving(services.sessions.show(session_id), cascade=True)
    put = _write(folder / "new.md")

    files.remove(session_id, leaving)

    assert put.exists()


def _said(services, session_id: str, turn_id: str, *outputs: Path) -> None:
    """Its history has tool results that name those saved outputs."""
    messages = [
        SessionMessageRecord(
            id=services.ctx.ids.new("msg"),
            session_id=session_id,
            seq=0,
            role="tool",
            content=json.dumps({"artifact": _uri(services, output)}) + ".",
            turn_id=turn_id,
        )
        for output in outputs
    ]
    services.ctx.message_repo.append_many(session_id, messages)


def _uri(services, output: Path) -> str:
    return "artifact://" + output.relative_to(services.ctx.layout.artifacts_dir).as_posix()


@pytest.mark.parametrize("cascade", [False, True])
@both_clients
def test_a_saved_output_stays_while_an_old_branch_names_it(
    client, cascade, services, server
) -> None:
    source, _ = _chat(server)
    runtime = _artifacts(services, source) / "runtime"
    early, late, unnamed = (_write(runtime / f"call-{n}.txt") for n in ("1", "2", "3"))
    helper = _artifacts(services, agent_session(source, "agt_001")) / "runtime" / "call-4.txt"
    child = services.sessions.fork(source).session.id
    grandchild = services.sessions.fork(child).session.id
    # Branches made before 0.4.6: what they copied names the files of the source.
    for branch in (source, child, grandchild):
        _said(services, branch, "turn_a", early, _write(helper))
    _said(services, source, "turn_b", late)

    for gone in (child, source):
        _delete(client, server, gone, cascade=cascade)
        _terminal("artifacts", "gc")
        assert early.exists() and helper.exists()
    # The branch was cut before it, and nobody else names it.
    assert not late.exists() and not unnamed.exists()
    assert _call(server, "artifact.read", {"uri": _uri(services, early)})["ok"]

    report, _ = _delete(client, server, grandchild, cascade=cascade)

    assert report["files"]["kept"] == []
    assert not _artifacts(services, source).exists() and not helper.parent.parent.exists()


def test_delete_files_must_be_a_boolean(server) -> None:
    session_id, _ = _chat(server)
    answer = _call(server, "session.delete", {"ref": session_id, "delete_files": "yes"})
    assert answer["error"]["code"] == "INVALID_PARAMS"


@pytest.mark.parametrize("policy", ["remove", "delete"])
def test_deleting_a_project_keeps_the_files_of_its_chats(
    policy, services, server, tmp_path
) -> None:
    session_id, folder = _chat(server)
    made = _write(folder / "my thesis.docx")
    root = _write(tmp_path / "app" / "a.py").parent
    project = services.projects.create(name="App", folders=[str(root)])
    services.sessions.move(session_id, project.id)
    params = {
        "project_id": project.id,
        "session_policy": "delete" if policy == "remove" else "archive",
    }

    answer = _call(server, "project.remove", params)["result"]
    if policy == "delete":
        answer = _call(server, "project.delete", {"project_id": project.id})["result"]

    assert answer["files"] == _files(removed=0, kept={folder: False})
    assert made.exists()


@pytest.mark.parametrize("what", ["agent", "team"])
def test_deleting_an_agent_or_a_team_keeps_the_files_of_its_chats(what, services, server) -> None:
    agent = _call(server, "agency.agent.create", {"agent": {"name": "Writer"}})["result"]["agent"]
    if what == "agent":
        got = _call(server, "agency.agent.get", {"agent_id": agent["id"]})["result"]["agent"]
        session_id = got["session_id"]
        params = {"agent_id": agent["id"]}
    else:
        team = _call(server, "agency.team.create", {"team": {"name": "Desk"}})["result"]["team"]
        joined = {"team_id": team["id"], "agent_id": agent["id"]}
        assert _call(server, "agency.team.join", joined)["ok"]
        session_id = TeamRepository(services.ctx.db).posts(team["id"])[0]["session_id"]
        params = {"team_id": team["id"]}
    folder = Path(services.sessions.show(session_id).current_cwd)
    made = _write(folder / "report.md")

    assert _call(server, f"agency.{what}.archive", params)["ok"]
    answer = _call(server, f"agency.{what}.delete", params)["result"]

    assert answer["files"]["kept"] == [{"path": str(folder), "in_use": False}]
    assert made.exists()


def test_the_storage_cleaning_names_the_folders_it_would_take(services, server) -> None:
    session_id, folder = _chat(server)
    _write(folder / "report.docx", "hello")
    services.sessions.delete(session_id, cascade=True)

    usage = _call(server, "storage.usage")["result"]

    row = next(row for row in usage["sections"] if row["id"] == "workspaces")
    assert row["folders"] == [{"path": str(folder), "bytes": 5}]
    assert row["reclaimable"] == 5


def test_what_stayed_of_its_artifacts_goes_when_the_owner_asks(services, server) -> None:
    session_id, _ = _chat(server)
    services.artifacts.create_text(session_id, "notes", "plan.md", "hello")
    _write(_artifacts(services, session_id) / "report.pdf")
    services.sessions.delete(session_id)
    assert _artifacts(services, session_id).exists()

    result = _terminal("artifacts", "gc")

    assert (result.exit_code, result.output) == (0, "Deleted 2 orphaned artifact(s).\n")
    assert not _artifacts(services, session_id).exists()


def test_a_copy_that_two_conversations_need_stays_until_the_last(
    services, server, tmp_path
) -> None:
    (first, _), (second, _) = _chat(server), _chat(server)
    copy = _change(services, first, tmp_path / "one.md", "the same words")
    assert _change(services, second, tmp_path / "two.md", "the same words") == copy

    services.sessions.delete(first)
    assert copy.read_text(encoding="utf-8") == "the same words"
    services.sessions.delete(second)
    assert not copy.exists()


def test_a_turn_that_writes_during_the_deletion_keeps_its_copy(
    services, server, tmp_path, monkeypatch
) -> None:
    """Both had the same copy, and the deletion looked before this turn's change was in.

    What a tool changes is in as soon as it ends (`TurnChangeTracker.after_tool`)."""
    (gone, _), (other, _) = _chat(server), _chat(server)
    copy = _change(services, gone, tmp_path / "one.md", "the same words")
    repo = services.ctx.turn_change_repo
    real = repo.keep

    def after_the_deletion(changeset, files, undone):
        monkeypatch.setattr(repo, "keep", real)
        services.sessions.delete(gone)
        assert not copy.exists()
        real(changeset, files, undone)

    monkeypatch.setattr(repo, "keep", after_the_deletion)
    _change(services, other, tmp_path / "two.md", "the same words")

    assert copy.read_text(encoding="utf-8") == "the same words"


@both_clients
def test_a_branch_keeps_the_folder_it_works_in(client, services, server) -> None:
    source, folder = _chat(server)
    made = _write(folder / "data.csv")
    branch = _call(server, "session.branch", {"ref": source})["result"]["session"]["id"]

    report, _ = _delete(client, server, source, cascade=True, files=True)
    assert report["files"] == _files(removed=0, kept={folder: True})
    assert made.exists()

    report, _ = _delete(client, server, branch, cascade=True, files=True)
    assert report["files"] == _files(removed=1)
    assert not folder.exists()


def test_a_folder_where_another_conversation_works_stays_whole(services, server) -> None:
    session_id, folder = _chat(server)
    made = _write(folder / "data.csv")
    inner = _write(folder / "app" / "main.py").parent
    other = services.sessions.new(inner, title="Tests", forced_chat=True)

    files = services.sessions.delete(session_id, cascade=True, delete_files=True)["files"]
    assert files == _files(removed=0, kept={folder: True})
    assert made.exists()

    # The last one to work there takes it.
    assert services.sessions.delete(other.id, cascade=True, delete_files=True)["files"] == _files(
        removed=2
    )
    assert not folder.exists()


def test_a_folder_that_anything_names_stays(services, server) -> None:
    """Whatever sets something up from that folder: a task, a connector, a memory…"""
    db = services.ctx.db
    for table, columns in _NAMED_IN:
        for column in columns:
            session_id, folder = _chat(server)
            made = _write(folder / "watch.py")
            _insert(db, table, column, json.dumps({"run": f"python {made}"}))

            files = services.sessions.delete(session_id, cascade=True, delete_files=True)["files"]

            assert files == _files(removed=0, kept={folder: True}), f"{table}.{column}"
            assert made.exists()
            db.execute(f"DELETE FROM {table}")


def test_the_id_of_a_conversation_is_not_its_folder(services, server, tmp_path) -> None:
    """Out of its project it works in a folder with its own id, which is also in a
    task that writes to it, or in the address of one of its artifacts."""
    project = services.projects.create(
        name="App", folders=[str(_write(tmp_path / "app" / "a.py").parent)]
    )
    record = services.sessions.new(Path(project.canonical_root), title="Fix")
    folder = Path(services.sessions.move(record.id, None).current_cwd)
    assert folder.name == record.id
    _write(folder / "data.csv")
    for value in ({"session_id": record.id}, f"see artifact://{record.id}/notes/plan.md"):
        _insert(services.ctx.db, "agency_office_messages", "text", json.dumps(value))
        services.ctx.db.execute("UPDATE agency_office_messages SET id = id || '-'")

    assert services.sessions.delete(record.id, cascade=True, delete_files=True)["files"] == _files(
        removed=1
    )
    assert not folder.exists()


@both_clients
def test_what_another_conversation_showed_or_changed_stays(client, services, server) -> None:
    (session_id, folder), (other, _) = _chat(server), _chat(server)
    shown = _write(folder / "song.mp3")
    edited = folder / "notes.md"
    _change(services, other, edited, "before")
    picture = _write(_artifacts(services, session_id) / "chart.png")
    for path in (shown, picture):
        _show(services, other, path)
    # What it showed itself is its own.
    for name in ("draft.md", "more/draft.md"):
        _show(services, session_id, _write(folder / name))

    report, _ = _delete(client, server, session_id, cascade=True, files=True)

    assert report["files"] == _files(removed=2, kept={picture.parent: True, folder: True})
    assert shown.exists() and picture.exists()
    assert edited.read_text(encoding="utf-8") == "after"
    assert sorted(path.name for path in folder.iterdir()) == ["notes.md", "song.mp3"]


def test_a_folder_of_the_owner_is_never_touched(services, server, tmp_path) -> None:
    """Where it worked, one linked from its own, and one the owner put beside them."""
    papers = _write(tmp_path / "papers" / "thesis.md")
    mine = _write(services.ctx.home / "workspaces" / "mine" / "notes.md")
    for path in (papers, mine):
        record = services.sessions.new(path.parent, title="Papers", forced_chat=True)
        assert services.sessions.delete(record.id, cascade=True, delete_files=True)[
            "files"
        ] == _files(removed=0)
    session_id, folder = _chat(server)
    _link(folder / "papers", papers.parent)

    assert services.sessions.delete(session_id, cascade=True, delete_files=True)["files"] == _files(
        removed=1
    )
    assert not folder.exists()
    assert papers.exists() and mine.exists()


@both_clients
def test_a_file_open_in_a_program_goes_later_and_the_deletion_ends(
    client, services, server, monkeypatch
) -> None:
    session_id, folder = _chat(server)
    held = _write(folder / "report.docx")
    _write(folder / "data.csv")

    with open_elsewhere(held, monkeypatch):
        report, error = _delete(client, server, session_id, cascade=True, files=True)
        assert error is None
        assert report["files"] == _files(removed=1, pending=1)
        assert not _call(server, "session.get", {"ref": session_id})["ok"]
        assert _pending(services) == [f"session.files.{session_id}"]
        services.sessions.files.sweep()
        assert held.exists() and _pending(services)

    # With the next deletion, whichever it is.
    _delete("terminal", server, _chat(server)[0])
    assert not folder.exists()
    assert _pending(services) == []


def test_the_engine_removes_them_when_it_starts(services, server, monkeypatch) -> None:
    session_id, folder = _chat(server)
    held = _write(folder / "report.docx")
    with open_elsewhere(held, monkeypatch):
        services.sessions.delete(session_id, cascade=True, delete_files=True)

    server.start_background()

    deadline = time.monotonic() + 30
    while _pending(services) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not folder.exists()


def test_what_somebody_put_there_since_is_theirs(services, server, monkeypatch) -> None:
    session_id, folder = _chat(server)
    held = _write(folder / "report.docx")
    other, others_folder = _chat(server)
    others_held = _write(others_folder / "report.docx")
    with open_elsewhere(held, monkeypatch), open_elsewhere(others_held, monkeypatch):
        for each in (session_id, other):
            assert (
                services.sessions.delete(each, cascade=True, delete_files=True)["files"]["pending"]
                == 1
            )
    time.sleep(0.05)
    copied = _write(folder / "copied.md")
    if os.name == "nt":  # With the date of its original: Linux does not say more.
        os.utime(copied, (1_000_000_000,) * 2)
    _write(folder / "new.md")
    services.sessions.new(others_folder, title="Goes on with it", forced_chat=True)

    services.sessions.files.sweep()

    assert sorted(path.name for path in folder.iterdir()) == ["copied.md", "new.md"]
    assert others_held.exists()
    assert _pending(services) == []


def test_a_long_removal_goes_on_while_the_client_has_its_answer(services, server) -> None:
    session_id, folder = _chat(server)
    for number in range(20):
        _write(folder / f"{number}.txt")

    deleted = services.sessions.delete(session_id, cascade=True, delete_files=True, seconds=0.0)

    assert deleted["files"]["removed"] == 0 and deleted["files"]["pending"]
    for thread in threading.enumerate():
        if thread.name == "rinari-deleted-files":
            thread.join(30)
    assert not folder.exists() and _pending(services) == []


def test_an_error_with_the_files_does_not_undo_the_deletion(services, server, monkeypatch) -> None:
    session_id, folder = _chat(server)
    _write(folder / "data.csv")

    def fails(*_args, **_kwargs):
        raise OSError("the disk went away")

    with monkeypatch.context() as patch:
        patch.setattr(SessionFiles, "_remove", fails)
        deleted = services.sessions.delete(session_id, cascade=True, delete_files=True)
    assert deleted["files"] == _files(removed=0, pending=1)
    assert services.ctx.session_repo.get(session_id) is None

    services.sessions.files.sweep()
    assert not folder.exists() and _pending(services) == []


def test_how_an_attachment_was_prepared_is_forgotten_in_a_day(services, server) -> None:
    jobs = services.ctx.home / "artifacts" / ".attachment_jobs"
    old, new = (_write(jobs / f"att_{name}.json", "{}") for name in ("old", "new"))
    os.utime(old, (time.time() - 90_000,) * 2)

    services.sessions.files.sweep()
    assert new.exists() and not old.exists()


def test_the_terminal_says_where_files_stay(services, server, monkeypatch) -> None:
    source, folder = _chat(server)
    held = _write(folder / "report.docx")
    branch = services.sessions.fork(source).session.id

    first = _terminal("session", "delete", source, "--yes", "--cascade", "--files").output
    assert first.splitlines() == [
        f"deleted {source}",
        f"kept files: {folder} (something else uses them)",
    ]
    second = _terminal("session", "delete", branch, "--yes").output
    assert second.splitlines() == [f"deleted {branch}", f"kept files: {folder}"]

    other, folder = _chat(server)
    held = _write(folder / "report.docx")
    with open_elsewhere(held, monkeypatch):
        third = _terminal("session", "delete", other, "--yes", "--cascade", "--files").output
    assert third.splitlines() == [
        f"deleted {other}",
        "1 file could not be removed now: later",
    ]


def test_one_deleted_already_says_what_is_still_there(services, server, monkeypatch) -> None:
    assert CAPABILITIES["session_delete_files_v1"]
    session_id, _ = _chat(server)
    held = _write(_artifacts(services, session_id) / "report.docx")
    params = {"session_id": session_id, "cascade": True}
    with open_elsewhere(held, monkeypatch):
        for _ in range(2):
            answer = _call(server, "conversation.delete", params)
            assert answer["result"]["files"] == _files(removed=0, pending=1)
    services.sessions.files.sweep()
    again = _call(server, "conversation.delete", params)["result"]
    assert again["idempotent"] and again["files"] == _files(removed=0)
