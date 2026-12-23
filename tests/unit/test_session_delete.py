"""Deleting a conversation leaves the same behind from the terminal and from the protocol.

`rinari session delete` ran three statements of its own: what memory had taken
from the conversation, its state file, its pins and its baseline stayed, and it
did not look at whether a turn was running in it.
"""

from __future__ import annotations

import json
from itertools import count

import pytest
from typer.testing import CliRunner

from rinari import presence
from rinari.agents.orchestrator import agent_session
from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.cli import deps as cli_deps
from rinari.cli.main import app
from rinari.context.session_state import SessionState, state_path
from rinari.engine_protocol.server import EngineServer
from rinari.sessions.turn_lock import SessionTurnLock, lock_path
from rinari.shared.errors import NotFoundError
from rinari.storage.records import SessionMessageRecord

#: Tables that go on naming a deleted conversation, on purpose.
KEPT = {
    # So a stale backup or an old document does not bring back what memory held.
    "memory_conversation_controls",
    "memory_source_suppressions",
    # The project's and the owner's: the conversation only is where it came from.
    "tasks",
    "validation_records",
    "user_memory",
    "project_memory",
    "worktree_branches",
    # Logs, and what notices by itself that the conversation is gone.
    "network_events",
    "scheduled_tasks",
    "scheduled_runs",
    "session_imports",
    "errands_out",
    "errands_in",
    "presence_inbox",
    "presence_actions",
    # The Agency's own, cleaned with the agent or the team.
    "agency_agents",
    "agency_posts",
    "agency_errands",
    "agency_waits",
    "agency_queue",
    # The other end of a link: a child, a fork or the chat a suggestion opened.
    "sessions",
    "session_children",
    "followup_suggestions",
}
#: They stay unless the owner asks for the cascade.
KEPT_WITHOUT_CASCADE = {
    "checkpoints",
    "artifacts",
    "document_revisions",
    "document_datasets",
    "document_jobs",
}


@pytest.fixture
def services(app_ctx, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    container = build_services(app_ctx, user_home=home)
    container.providers.add(
        AddProviderInput(
            alias="fake",
            provider_type="openai",
            endpoint="http://127.0.0.1:9/v1",
            secret="dummy-secret-not-real",
        )
    )
    container.models.add("fake", "fake-model-1", "fake-one")
    container.providers.use("fake")
    return container


@pytest.fixture
def server(services, tmp_path):
    engine = EngineServer(services, user_home=tmp_path / "home")
    yield engine
    engine.close()


_ids = count()


def _call(server, method, params=None):
    request = {"id": f"r{next(_ids)}", "method": method, "params": params or {}}
    return server.handle_line(json.dumps(request))


def _terminal(*args, as_json=False):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli_deps, "_global_json", as_json)  # What `--json` sets.
        return CliRunner().invoke(app, list(args), catch_exceptions=False)


def _delete(client, server, session_id, *, cascade=False, files=False):
    """Delete it as that client does: (the report, None) or (None, the error code)."""
    if client == "terminal":
        flags = ["--cascade"] * cascade + ["--files"] * files
        result = _terminal("session", "delete", session_id, "--yes", *flags, as_json=True)
        answer = json.loads(result.output)
        assert (result.exit_code == 0) == answer["ok"]
        return (answer["data"], None) if answer["ok"] else (None, answer["error"]["code"])
    params = {"ref": session_id, "cascade": cascade, "delete_files": files}
    answer = _call(server, "session.delete", params)
    if not answer["ok"]:
        return None, answer["error"]["code"]
    result = answer["result"]
    parts = {key: result[key] for key in ("cascade", "files", "memory")}
    return {"id": result["deleted"]["id"], **parts}, None


def _chat(services, tmp_path):
    return services.sessions.new(tmp_path, title="Papers", forced_chat=True).id


def _columns(db, table):
    return list(db.query(f"PRAGMA table_info({table})"))


def _tables(db):
    rows = db.query("SELECT name FROM sqlite_master WHERE type = 'table'")
    return sorted(row["name"] for row in rows if not row["name"].startswith("sqlite_"))


def _names_a_session(column):
    return "session" in column and column.endswith(("_id", "_ref"))


def _insert(db, table, name, value, **others):
    """A row that says that there. What else it says, or points to, does not matter."""
    values = {name: value, **others}
    for column in _columns(db, table):
        if column["pk"] or (column["notnull"] and column["dflt_value"] is None):
            text = "TEXT" in column["type"].upper()
            values.setdefault(column["name"], f"{table}.{name}" if text else 7)
    marks = ", ".join("?" for _ in values)
    db.execute("PRAGMA foreign_keys=OFF")
    db.execute("PRAGMA ignore_check_constraints=ON")
    db.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({marks})", list(values.values()))
    db.execute("PRAGMA ignore_check_constraints=OFF")
    db.execute("PRAGMA foreign_keys=ON")


def _fill(services, session_id):
    """One row per table and column that names a conversation, whatever the table."""
    db = services.ctx.db
    filled = set()
    for table in _tables(db):
        for name in [c["name"] for c in _columns(db, table) if _names_a_session(c["name"])]:
            _insert(db, table, name, session_id)
            filled.add(table)
    return filled


def _naming(services, session_id):
    """The tables where the conversation is still named."""
    db, found = services.ctx.db, set()
    for table in _tables(db):
        for column in _columns(db, table):
            if _names_a_session(column["name"]) and db.query(
                f"SELECT 1 FROM {table} WHERE {column['name']} = ? LIMIT 1", (session_id,)
            ):
                found.add(table)
    return found


@pytest.mark.parametrize("cascade", [False, True])
@pytest.mark.parametrize("client", ["terminal", "protocol"])
def test_no_table_keeps_a_deleted_conversation_unless_it_should(
    client, cascade, services, server, tmp_path
) -> None:
    """Read from the schema: a new table that names a conversation has to say
    whether it goes with it (a reference that cascades) or stays (KEPT)."""
    session_id = _chat(services, tmp_path)
    filled = _fill(services, session_id)
    assert {"episodic_memory", "context_pins", "session_goals"} <= filled

    report, error = _delete(client, server, session_id, cascade=cascade)

    assert error is None and report["id"] == session_id
    kept = KEPT if cascade else KEPT | KEPT_WITHOUT_CASCADE
    assert _naming(services, session_id) == kept
    with pytest.raises(NotFoundError):
        services.sessions.show(session_id)


def _files_naming(services, session_id):
    root = services.ctx.layout.root
    return {
        str(path.relative_to(root)).replace("\\", "/").replace(session_id, "ID")
        for path in root.rglob("*")
        if path.is_file() and session_id in str(path)
    }


@pytest.mark.parametrize("cascade", [False, True])
def test_both_clients_leave_the_same_of_a_used_conversation(
    cascade, services, server, tmp_path
) -> None:
    left = {}
    for client in ("terminal", "protocol"):
        session_id = _chat(services, tmp_path)
        services.ctx.message_repo.append_many(
            session_id,
            [
                SessionMessageRecord(
                    id=f"{client}-1", session_id=session_id, seq=0, role="user", content="hello"
                )
            ],
        )
        services.memory.record_episodic(session_id, "", "Read the papers", outcome="done")
        SessionState(state_path(services.ctx.layout, session_id)).put("tools", ["fs.read"])
        sessions = services.ctx.layout.dir("sessions")
        with SessionTurnLock(lock_path(sessions, session_id), session_id):
            pass  # A turn that ran and ended left its lock file.
        services.artifacts.create_text(session_id, "notes", "plan.md", "hello")
        services.checkpoints.repo.insert(
            {
                "id": f"ckpt-{client}",
                "session_ref": session_id,
                "project_root": str(tmp_path),
                "label": "before",
                "agent_changes": 1,
                "user_owned": 0,
                "created_at": "2026-12-22T10:00:00Z",
            }
        )

        report, _ = _delete(client, server, session_id, cascade=cascade)

        assert services.memory.conversation_control(session_id)["mode"] == "deleted"
        assert services.memory.repo.suppressed_message_ids(session_id) == {f"{client}-1"}
        report["id"] = report["memory"]["session_id"] = "ID"
        left[client] = (
            report,
            _naming(services, session_id),
            _files_naming(services, session_id),
        )

    assert left["terminal"] == left["protocol"]
    report, _, files = left["terminal"]
    assert report["memory"]["episodic_removed"] == 1
    assert report["cascade"] == {
        "queue_dropped": 0,
        "checkpoints_removed": int(cascade),
        "checkpoints_kept": int(not cascade),
        "artifacts_removed": int(cascade),
        "artifacts_kept": int(not cascade),
    }
    assert files == (set() if cascade else {"artifacts/ID/notes/plan.md"})


@pytest.mark.parametrize("client", ["terminal", "protocol"])
def test_what_its_subagents_left_goes_with_it(client, services, server, tmp_path) -> None:
    """They work by an id of their own, and what they noted stayed for ever."""
    gone, other = _chat(services, tmp_path), _chat(services, tmp_path)
    for session_id in (gone, other):
        agent = agent_session(session_id, "agt_001")
        services.memory.record_episodic(agent, "", "Read the papers")
        services.artifacts.create_text(agent, "notes", "plan.md", "hello")
        services.retrieval.pin(agent, "term", "papers", "")

    kept, _ = _delete(client, server, gone)
    assert kept["memory"]["episodic_removed"] == 1
    assert kept["cascade"]["artifacts_kept"] == 1
    removed, _ = _delete(client, server, other, cascade=True)
    assert removed["cascade"]["artifacts_removed"] == 1

    left = {
        table: [row[column] for row in services.ctx.db.query(f"SELECT {column} FROM {table}")]
        for table, column in (
            ("episodic_memory", "session_ref"),
            ("context_pins", "session_ref"),
            ("artifacts", "session_ref"),
        )
    }
    assert left == {
        "episodic_memory": [],
        "context_pins": [],
        "artifacts": [agent_session(gone, "agt_001")],
    }


@pytest.mark.parametrize("client", ["terminal", "protocol"])
def test_a_turn_running_in_another_process_refuses_the_deletion(
    client, services, server, tmp_path
) -> None:
    session_id = _chat(services, tmp_path)
    services.memory.record_episodic(session_id, "", "Read the papers")
    queued = {"session_id": session_id, "message": "and then this"}
    assert _call(server, "session.queue.add", queued)["ok"]
    before = _naming(services, session_id)

    # The lock is what every process that runs a turn holds.
    sessions = services.ctx.layout.dir("sessions")
    with SessionTurnLock(lock_path(sessions, session_id), session_id):
        assert _delete(client, server, session_id, cascade=True) == (None, "TURN_RUNNING")
        assert services.sessions.show(session_id).id == session_id
        assert _naming(services, session_id) == before
        waiting = _call(server, "session.queue.list", {"session_id": session_id})["result"]
        assert waiting["queue"] == ["and then this"]

    report, error = _delete(client, server, session_id)
    assert error is None
    assert report["cascade"]["queue_dropped"] == (1 if client == "protocol" else 0)


def test_the_terminal_says_what_stopped_it_and_what_stays(services, tmp_path) -> None:
    session_id = _chat(services, tmp_path)
    sessions = services.ctx.layout.dir("sessions")
    with SessionTurnLock(lock_path(sessions, session_id), session_id):
        refused = _terminal("session", "delete", session_id, "--yes")
    assert refused.exit_code == 8
    assert f"Session {session_id} has a running turn" in refused.output

    for name in ("one.md", "two.md"):
        services.artifacts.create_text(session_id, "notes", name, "hello")
    deleted = _terminal("session", "delete", session_id, "--yes")
    assert deleted.exit_code == 0
    assert deleted.output.splitlines() == [f"deleted {session_id}", "kept: 2 artifacts"]


def test_the_terminal_does_not_delete_presencia(services, server) -> None:
    record = _call(server, "presence.set", {"enabled": True})["result"]["presence"]["session"]
    for client in ("terminal", "protocol"):
        assert _delete(client, server, record["id"]) == (None, "CONFLICT")
    assert presence.is_presence(services.sessions.show(record["id"]))
