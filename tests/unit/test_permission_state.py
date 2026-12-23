"""The profile in force, from when, and what became of a late answer.

A name nobody knows is refused where it is asked for, never where it is stored:
what was saved with an old name still opens, and means what it meant.
"""

from __future__ import annotations

import json
import time

import pytest

from rinari.cli import agent_runtime
from rinari.engine_protocol import turns as turns_module
from rinari.engine_protocol.server import EngineServer

from .test_session_grants import (  # noqa: F401  (fixtures)
    ENDINGS,
    IDS,
    Scripted,
    _server,
    _services,
    ask,
    chat,
    play,
    write,
)

VALID = "Valid profiles: read-only, workspace, full-access."


def refused(server, method: str, **params) -> dict:
    line = {"id": f"x{next(IDS)}", "method": method, "params": params}
    reply = server.handle_line(json.dumps(line))
    assert reply["ok"] is False, reply
    return reply["error"]


def stored_as(server, session_id: str, name: str) -> None:
    server._services.ctx.db.execute(
        "UPDATE sessions SET permission_profile = ? WHERE id = ?", (name, session_id)
    )


# -- names ---------------------------------------------------------------------


def test_an_unknown_profile_is_refused_the_same_way_everywhere(server, tmp_path) -> None:
    sid = chat(server, tmp_path)
    before = len(ask(server, "session.list")["sessions"])
    created = refused(server, "session.create", chat=True, permission_profile="full_access")
    changed = refused(server, "session.permission.set", ref=sid, permission_profile="full_access")
    assert created == changed
    assert created["message"] == f"Unknown permission profile: 'full_access'. {VALID}"
    assert len(ask(server, "session.list")["sessions"]) == before
    assert ask(server, "session.get", ref=sid)["session"]["permission_profile"] == "workspace"


@pytest.mark.parametrize(
    ("asked", "given"),
    [
        ({}, "workspace"),
        ({"permission_profile": ""}, "workspace"),
        ({"permission_profile": None}, "workspace"),
        ({"permission_profile": "full-access"}, "full-access"),
        # Its former name still says what it said.
        ({"permission_profile": "safe"}, "read-only"),
    ],
)
def test_what_is_not_said_gets_the_default(server, asked, given) -> None:
    session = ask(server, "session.create", chat=True, **asked)["session"]
    assert session["permission_profile"] == session["effective_permission_profile"] == given


@pytest.mark.parametrize(("name", "means"), [("safe", "read-only"), ("trusted", "workspace")])
def test_what_was_stored_with_an_old_name_opens_and_means_the_same(
    server, tmp_path, monkeypatch, name, means
) -> None:
    sid, out = chat(server, tmp_path), tmp_path / "out"
    out.mkdir()
    stored_as(server, sid, name)
    session = ask(server, "session.open", ref=sid)["session"]
    assert session["permission_profile"] == session["effective_permission_profile"] == means
    # What it says is what it does: read-only does not even ask.
    asked = play(
        server,
        monkeypatch,
        sid,
        Scripted(write(out / "a")),
        *(["deny"] if means == "workspace" else []),
    )
    assert len(asked) == (1 if means == "workspace" else 0)
    child = server.turns.children.create(
        sid, title="Child", prompt="Something on its own.", origin="start"
    )["child_session_id"]
    assert server._services.sessions.show(child).permission_profile == means


@pytest.mark.parametrize("name", ["safe", "trusted"])
def test_a_project_whose_default_is_an_old_name_still_opens(server, tmp_path, name) -> None:
    (tmp_path / "site").mkdir()
    project = ask(server, "project.add", path=str(tmp_path / "site"))["project"]
    services = server._services
    record = services.ctx.project_repo.get(project["id"])
    record.metadata["permission_profile"] = name
    services.ctx.project_repo.update(record)
    session = ask(server, "session.create", project_id=project["id"])["session"]
    # Not a default there is: the usual one, as before.
    assert session["permission_profile"] == "workspace"


@pytest.mark.parametrize(("name", "means"), [("safe", "read-only"), ("trusted", "workspace")])
def test_agents_and_tasks_with_an_old_name_still_run(
    server, tmp_path, monkeypatch, name, means
) -> None:
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_: Scripted())
    db = server._services.ctx.db
    agent = ask(server, "agency.agent.create", agent={"name": "Mail"})["agent"]
    db.execute("UPDATE agency_agents SET permission_profile = ?", (name,))
    stored = server._services.ctx.agency_repo.get(agent["id"])
    opened = server._agency._open_chat(stored)
    assert server._services.sessions.show(opened).permission_profile == means

    task = {
        "name": "Daily",
        "kind": "agent",
        "schedule": {"kind": "daily", "time": "08:30"},
        "prompt": "Sum up the changes.",
    }
    for fields in ({"permission_profile": "workspace"}, {"agent_id": agent["id"]}):
        made = ask(server, "schedule.create", task={**task, **fields})["task"]
        if "permission_profile" in fields:
            db.execute(
                "UPDATE scheduled_tasks SET permission_profile = ? WHERE id = ?", (name, made["id"])
            )
        run = ask(server, "schedule.run_now", task_id=made["id"])["run"]
        assert server._services.sessions.show(run["session_id"]).permission_profile == means


# -- in force, and from when -----------------------------------------------------


def test_the_profile_in_force_says_why_it_is_less_than_the_one_chosen(server, tmp_path) -> None:
    sid = chat(server, tmp_path)
    server.drain_events()
    planned = ask(server, "session.mode.set", ref=sid, mode="plan")["permissions"]
    assert planned == {
        "profile": "workspace",
        "effective": "read-only",
        "restricted_by": "mode",
        "applies": "now",
    }
    chosen = ask(server, "session.permission.set", ref=sid, permission_profile="full-access")
    assert chosen["permissions"] == {**planned, "profile": "full-access"}
    assert ask(server, "session.permission.get", ref=sid)["permissions"] == chosen["permissions"]
    told = {sent["event"]: sent["payload"] for sent in server.drain_events()}
    assert told["session.mode.changed"] == {
        "session_id": sid,
        "mode": "plan",
        "permissions": planned,
    }
    assert told["session.permission.changed"] == {
        "session_id": sid,
        "permission_profile": "full-access",
        "effective_permission_profile": "read-only",
        "permissions": chosen["permissions"],
    }


def test_a_change_says_it_reaches_the_turn_that_is_running(server, tmp_path, monkeypatch) -> None:
    sid, out, said = chat(server, tmp_path), tmp_path / "out", []
    out.mkdir()

    def restrict() -> None:
        reply = ask(server, "session.permission.set", ref=sid, permission_profile="read-only")
        said.append(reply["permissions"]["applies"])

    def at_its_end(sent: dict) -> None:
        # Whoever reads the end event may ask before the turn lets go.
        if sent["event"] == "turn.completed":
            now = ask(server, "session.permission.get", ref=sid)["permissions"]
            said.append(now["applies"])

    server.turns.add_observer(at_its_end)
    script = Scripted(write(out / "a"), write(out / "b"), before={2: restrict})
    play(server, monkeypatch, sid, script, "allow_session")
    assert said == ["next_tool", "now"]
    assert [path.name for path in out.iterdir()] == ["a"]
    after = ask(server, "session.permission.get", ref=sid)["permissions"]
    assert (after["effective"], after["applies"]) == ("read-only", "now")


def test_a_turn_that_only_reads_keeps_reading_until_it_ends(server, tmp_path, monkeypatch) -> None:
    """/init reads whatever the conversation may do: a change waits for the next turn."""
    sid, said = chat(server, tmp_path), []

    def widen() -> None:
        (turn,) = [turn for turn in server.turns._turns.values() if turn.session_id == sid]
        turn.read_only = True
        reply = ask(server, "session.permission.set", ref=sid, permission_profile="full-access")
        said.append(reply["permissions"]["applies"])

    play(server, monkeypatch, sid, Scripted(before={1: widen}))
    assert said == ["next_turn"]


# -- an answer that comes late ---------------------------------------------------


def waiting(server, monkeypatch, session_id: str, path) -> dict:
    """A turn whose approval nobody has answered yet."""
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_: Scripted(write(path)))
    ask(server, "session.turn.start", session_id=session_id, message="go")
    return until(server, session_id, "approval.requested")


def until(server, session_id: str, *names: str) -> dict:
    deadline = time.time() + 30
    while time.time() < deadline:
        for sent in server.drain_events():
            payload = sent.get("payload") or {}
            if sent["event"] in names and payload.get("session_id") == session_id:
                return payload
        time.sleep(0.01)
    raise AssertionError(names)


def test_the_first_answer_counts_and_the_next_one_learns_it(server, tmp_path, monkeypatch) -> None:
    sid = chat(server, tmp_path)
    card = waiting(server, monkeypatch, sid, tmp_path / "a")["approval_id"]
    first = ask(server, "approval.resolve", approval_id=card, decision="deny")
    assert first == {
        "status": "resolved",
        "approval_id": card,
        "decision": "deny",
        "applied": True,
    }
    late = {**first, "applied": False, "reason": "answered"}
    # In another window at once, after the turn, and with an Engine that never knew it.
    assert ask(server, "approval.resolve", approval_id=card, decision="allow_once") == late
    until(server, sid, *ENDINGS)
    assert ask(server, "approval.resolve", approval_id=card, decision="allow_once") == late
    server.turns._closed_approvals.clear()
    assert ask(server, "approval.resolve", approval_id=card, decision="allow_once") == late
    assert not (tmp_path / "a").exists()


@pytest.mark.parametrize("remembered", [True, False])
@pytest.mark.parametrize(
    ("closes", "reason", "status"),
    [
        ("nobody", "timeout", "expired"),
        ("stop", "turn_cancelled", None),
        ("permissions", "permission_changed", "resolved"),
    ],
)
def test_a_late_answer_says_why_it_did_nothing(
    server, tmp_path, monkeypatch, closes, reason, status, remembered
) -> None:
    sid = chat(server, tmp_path)
    if closes == "nobody":
        monkeypatch.setattr(turns_module, "APPROVAL_TIMEOUT_S", 0.2)
    card = waiting(server, monkeypatch, sid, tmp_path / "a")["approval_id"]
    if closes == "stop":
        ask(server, "session.turn.cancel", session_id=sid)
    elif closes == "permissions":
        ask(server, "session.permission.set", ref=sid, permission_profile="read-only")
    until(server, sid, *ENDINGS)
    if not remembered:
        server.turns._closed_approvals.clear()
    late = ask(server, "approval.resolve", approval_id=card, decision="allow_once")
    assert (late["applied"], late["decision"], late["reason"]) == (False, "deny", reason)
    assert status is None or late["status"] == status


def test_a_button_of_an_engine_that_ended_reads_as_late(
    server, services, tmp_path, monkeypatch
) -> None:
    sid = chat(server, tmp_path)
    card = waiting(server, monkeypatch, sid, tmp_path / "a")["approval_id"]
    ask(server, "session.turn.cancel", session_id=sid)
    until(server, sid, *ENDINGS)
    while server.turns.has_active_turn(sid):
        time.sleep(0.01)
    # As one killed while it waited leaves it: asked, never closed, no lock held.
    services.ctx.db.execute(
        "DELETE FROM session_events WHERE type IN ('approval.expired', 'approval.resolved')"
    )
    another = EngineServer(services, user_home=tmp_path / "home")
    try:
        late = ask(another, "approval.resolve", approval_id=card, decision="allow_once")
        assert late == {
            "status": "expired",
            "approval_id": card,
            "decision": "deny",
            "applied": False,
            "reason": "engine_restarted",
        }
        # One that never was is still an error.
        error = refused(another, "approval.resolve", approval_id="apr_nope", decision="deny")
        assert error["code"] == "APPROVAL_NOT_FOUND"
    finally:
        another.close()


def test_one_that_still_waits_in_another_engine_is_not_late(
    server, services, tmp_path, monkeypatch
) -> None:
    sid = chat(server, tmp_path)
    card = waiting(server, monkeypatch, sid, tmp_path / "a")["approval_id"]
    another = EngineServer(services, user_home=tmp_path / "home")
    try:
        error = refused(another, "approval.resolve", approval_id=card, decision="allow_once")
        assert error["code"] == "APPROVAL_NOT_FOUND"
    finally:
        another.close()
    assert not services.ctx.db.query(
        "SELECT 1 FROM session_events WHERE type = 'ApprovalAnsweredLate'"
    )
    ask(server, "approval.resolve", approval_id=card, decision="allow_once")
    until(server, sid, *ENDINGS)
    assert (tmp_path / "a").exists()


@pytest.mark.parametrize(("closes", "reason"), [("nobody", "timeout"), ("stop", "turn_cancelled")])
def test_an_answer_that_lands_while_it_closes_did_not_count(
    server, tmp_path, monkeypatch, closes, reason
) -> None:
    """Never «applied» for a call that does not run."""
    sid, replies = chat(server, tmp_path), []
    if closes == "nobody":
        monkeypatch.setattr(turns_module, "APPROVAL_TIMEOUT_S", 0.3)
    stored = server.turns._activity_cb

    def answering(turn):
        inner = stored(turn)

        def emit(name, payload):
            if name == "approval.expired" and not replies:
                card = payload["approval_id"]
                replies.append(
                    ask(server, "approval.resolve", approval_id=card, decision="allow_once")
                )
            return inner(name, payload)

        return emit

    monkeypatch.setattr(server.turns, "_activity_cb", answering)
    waiting(server, monkeypatch, sid, tmp_path / "a")
    if closes == "stop":
        ask(server, "session.turn.cancel", session_id=sid)
    until(server, sid, *ENDINGS)

    (late,) = replies
    assert (late["applied"], late["decision"], late["reason"]) == (False, "deny", reason)
    assert not (tmp_path / "a").exists()


def test_an_answer_after_a_stop_the_turn_has_not_seen_did_not_count(
    server, tmp_path, monkeypatch
) -> None:
    sid = chat(server, tmp_path)
    # The waiting turn looks for a stop only now and then.
    monkeypatch.setattr(turns_module, "APPROVAL_POLL_S", 1.0)
    card = waiting(server, monkeypatch, sid, tmp_path / "a")["approval_id"]
    ask(server, "session.turn.cancel", session_id=sid)

    late = ask(server, "approval.resolve", approval_id=card, decision="allow_once")

    until(server, sid, *ENDINGS)
    assert (late["applied"], late["reason"]) == (False, "turn_cancelled")
    assert not (tmp_path / "a").exists()
