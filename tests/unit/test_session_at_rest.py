"""What refuses to close, archive, stop or clear a conversation is the same for
every client (0.4.6): the terminal wrote the state in the row and said it was done,
with a turn running in the app and on Presencia's conversation too.
"""

from __future__ import annotations

import json

import pytest

from tests.unit import test_session_delete as deletion
from tests.unit.test_session_delete import (
    SessionTurnLock,
    _call,
    _chat,
    _terminal,
    lock_path,
)

services, server = deletion.services, deletion.server

#: Each command, and the state it leaves (None: it changes something else).
COMMANDS = {
    ("session", "archive"): "archived",
    ("session", "stop"): "stopped",
    ("session", "cancel"): "interrupted",
    ("stop",): "stopped",
    ("logs", "clear", "--yes"): None,
}
each_command = pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
MARKING = [command for command, state in COMMANDS.items() if state]


def _running(services, session_id: str) -> SessionTurnLock:
    """A turn runs in it, in another process: this is what that one holds."""
    return SessionTurnLock(lock_path(services.ctx.layout.dir("sessions"), session_id), session_id)


def _events(services, session_id: str) -> list[str]:
    return [event.type for event in services.ctx.event_repo.list(session_id)]


@each_command
def test_a_running_turn_refuses_every_command(command, services, tmp_path) -> None:
    session_id = _chat(services, tmp_path)
    before = services.sessions.show(session_id), _events(services, session_id)

    with _running(services, session_id):
        refused = _terminal(*command, session_id, as_json=True)
        told = _terminal(*command, session_id)

    answer = json.loads(refused.output)
    assert (refused.exit_code, answer["error"]["code"]) == (8, "TURN_RUNNING")
    assert "cancel it where it runs" in told.output
    assert (services.sessions.show(session_id), _events(services, session_id)) == before


@each_command
def test_without_one_each_command_leaves_what_it_says(command, services, tmp_path) -> None:
    session_id, state = _chat(services, tmp_path), COMMANDS[command]
    done = _terminal(*command, session_id)
    assert done.exit_code == 0 and session_id in done.output
    if state is None:
        assert _events(services, session_id) == []
        return
    assert state in done.output
    assert services.sessions.show(session_id).state == state
    if state == "archived":
        assert _events(services, session_id)[-1] == "SessionArchived"  # As from the app.


@pytest.mark.parametrize("command", MARKING, ids=" ".join)
def test_presencias_conversation_is_not_stopped_nor_archived(command, services, server) -> None:
    record = _call(server, "presence.set", {"enabled": True})["result"]["presence"]["session"]
    refused = _terminal(*command, record["id"], as_json=True)
    assert (refused.exit_code, json.loads(refused.output)["error"]["code"]) == (8, "CONFLICT")
    assert services.sessions.show(record["id"]).state == "active"


@pytest.mark.parametrize("command", MARKING, ids=" ".join)
def test_an_archived_conversation_does_not_come_back_by_stopping_it(
    command, services, tmp_path
) -> None:
    session_id = _chat(services, tmp_path)
    services.sessions.archive(session_id)
    done = _terminal(*command, session_id)
    assert (done.exit_code, services.sessions.show(session_id).state) == (0, "archived")
    assert "archived" in done.output
    assert _events(services, session_id).count("SessionArchived") == 1


@pytest.mark.parametrize("method", ["session.archive", "session.close"])
def test_the_app_is_refused_by_a_turn_of_the_terminal_too(
    method, services, server, tmp_path
) -> None:
    session_id = _chat(services, tmp_path)
    with _running(services, session_id):
        refused = _call(server, method, {"ref": session_id})
    assert refused["error"]["code"] == "TURN_RUNNING"
    assert services.sessions.show(session_id).state == "active"
    assert _call(server, method, {"ref": session_id})["ok"]


@pytest.mark.parametrize("policy", ["archive", "delete"])
def test_a_project_is_not_half_removed_by_a_turn_of_the_terminal(
    policy, services, server, tmp_path
) -> None:
    folder = tmp_path / "app"
    folder.mkdir()
    project = services.projects.create(name="App", folders=[str(folder)])
    first, second = (services.sessions.new(folder, title=title).id for title in ("Drafts", "Tests"))
    remove = {"project_id": project.id, "session_policy": policy}
    # Whichever of them goes first, the other one's turn is known before.
    for busy in (first, second):
        with _running(services, busy):
            refused = _call(server, "project.remove", remove)
        assert refused["error"]["code"] == "TURN_RUNNING"
        assert {services.sessions.show(ref).state for ref in (first, second)} == {"active"}
    assert _call(server, "project.remove", remove)["result"]["sessions_affected"] == 2


def test_the_terminal_names_a_conversation_by_the_same_rules(services, tmp_path) -> None:
    session_id = _chat(services, tmp_path)
    refused = _terminal("session", "rename", session_id, "  ", as_json=True)
    assert refused.exit_code == 2
    assert _terminal("session", "rename", session_id, " My papers ").exit_code == 0
    assert services.sessions.show(session_id).title == "My papers"
    assert _events(services, session_id)[-1] == "SessionRenamed"
