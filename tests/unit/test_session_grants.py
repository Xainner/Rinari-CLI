"""What a conversation was allowed can be seen and taken back (session_grants_v1).

Taking a permission back holds before the next tool call: of a turn that is
running, of the conversations that got a copy, and after a restart. What
something else allows stays allowed.
"""

from __future__ import annotations

import itertools
import json
import shutil
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from rinari.agents.runtime import _SubagentRunner
from rinari.application.context import build_app_context
from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.cli import agent_runtime
from rinari.engine_protocol.server import EngineServer
from rinari.memory.service import MemoryService
from rinari.models.types import (
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    StopReason,
    ToolCall,
)
from rinari.policy.approval_store import ApprovalStore, ProjectGrantStore
from rinari.policy.approvals import ApprovalEngine, ApprovalGrant, ApprovalRequest, GrantScope
from rinari.policy.engine import PermissionProfile, PolicyEngine
from rinari.policy.network import NetworkPolicy
from rinari.policy.operations import coverage
from rinari.policy.session_grants import SessionGrantRegistry, SessionGrants, stored_grants
from rinari.runtime.cancellation import CancellationToken
from rinari.shared.clock import FakeClock
from rinari.storage.db import Database
from rinari.storage.migrations.runner import MigrationRunner, discover_migrations
from rinari.tools.native import all_native_tools
from rinari.tools.registry import ToolRegistry
from rinari.tools.runtime import ToolRuntime

from .test_permission_scopes import _db
from .test_permissions_v3 import _ctx

DONE = ModelResponse(content="done", stop_reason=StopReason.END_TURN)
IDS = itertools.count()
ENDINGS = {"turn.completed", "turn.failed", "turn.cancelled", "turn.stopped"}


def write(path: Path) -> ModelResponse:
    call = ToolCall(f"w-{path.name}", "fs.write", {"path": str(path), "content": "x"})
    return ModelResponse(content="", tool_calls=(call,))


class Scripted:
    """Plays its answers. `before[n]` runs in the turn, just before its n-th one."""

    def __init__(self, *steps: ModelResponse, before=None) -> None:
        self.steps = list(steps)
        self.before = before or {}
        self.requests: list[ModelRequest] = []

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        step = self.before.pop(len(self.requests), None)
        if step is not None:
            step()
        return self.steps.pop(0) if self.steps else DONE


@pytest.fixture(name="services")
def _services(app_ctx, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    container = build_services(app_ctx, user_home=home)
    container.providers.add(
        AddProviderInput(
            alias="fake", provider_type="openai", endpoint="http://127.0.0.1:9/v1", secret="x"
        )
    )
    container.models.add("fake", "fake-model-1", "fake-one")
    container.providers.use("fake")
    return container


@pytest.fixture(name="server")
def _server(services, tmp_path):
    engine = EngineServer(services, user_home=tmp_path / "home")
    yield engine
    engine.close()


def ask(server, method: str, **params) -> dict:
    line = {"id": f"r{next(IDS)}", "method": method, "params": params}
    reply = server.handle_line(json.dumps(line))
    assert reply["ok"], reply
    return reply["result"]


def chat(server, tmp_path, name: str = "work") -> str:
    folder = tmp_path / name
    folder.mkdir()
    return ask(server, "session.create", cwd=str(folder), chat=True)["session"]["id"]


def play(server, monkeypatch, session_id: str, model: Scripted, *answers: str) -> list[dict]:
    """A turn whose approvals get `answers` in order: what it asked for."""
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_: model)
    ask(server, "session.turn.start", session_id=session_id, message="go")
    return follow(server, session_id, *answers)


def follow(server, session_id: str, *answers: str) -> list[dict]:
    left, asked, deadline = list(answers), [], time.time() + 30
    while time.time() < deadline:
        for sent in server.drain_events():
            payload = sent.get("payload") or {}
            if payload.get("session_id") != session_id:
                continue
            if sent["event"] == "approval.requested":
                asked.append(payload)
                assert left, f"asked once more: {payload['description']}"
                answer = {"approval_id": payload["approval_id"], "decision": left.pop(0)}
                ask(server, "approval.resolve", **answer)
            elif sent["event"] in ENDINGS:
                assert not left, f"never asked: {left}"
                return asked
        time.sleep(0.01)
    raise AssertionError("the turn did not end")


def grants(server, session_id: str) -> list[dict]:
    return ask(server, "session.grants.list", ref=session_id)["grants"]


def test_taking_one_back_holds_in_the_turn_that_is_running(server, tmp_path, monkeypatch) -> None:
    sid, out = chat(server, tmp_path), tmp_path / "out"
    out.mkdir()

    def take_back() -> None:
        (grant,) = grants(server, sid)
        reply = ask(server, "session.grants.revoke", ref=sid, id=grant["id"])
        assert reply == {"session_id": sid, "revoked": [grant["id"]], "children": []}

    asked = play(
        server,
        monkeypatch,
        sid,
        Scripted(write(out / "a"), write(out / "b"), write(out / "c"), before={3: take_back}),
        "allow_session",
        "deny",
    )
    # Asked for the first, not for the second, and again once it was taken back.
    assert [payload["target"] for payload in asked] == [str(out / "a"), str(out / "c")]
    assert sorted(path.name for path in out.iterdir()) == ["a", "b"]
    assert grants(server, sid) == []


def test_taking_it_back_reaches_the_copies_of_the_conversations_opened_from_it(
    server, tmp_path, monkeypatch
) -> None:
    mother, out, own = chat(server, tmp_path), tmp_path / "out", tmp_path / "own"
    out.mkdir()
    own.mkdir()
    play(server, monkeypatch, mother, Scripted(write(out / "a")), "allow_session")
    (grant,) = grants(server, mother)

    def take_back() -> None:
        reply = ask(server, "session.grants.revoke", ref=mother, id=grant["id"])
        assert reply["revoked"] == [grant["id"]]
        assert [each["session_id"] for each in reply["children"]] == [child]

    script = Scripted(
        write(out / "b"),
        write(own / "a"),
        write(out / "c"),
        write(own / "b"),
        before={3: take_back},
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_: script)
    child = server.turns.children.create(
        mother, title="Copies", prompt="Copy the files that are left.", origin="start"
    )["child_session_id"]
    copy = next(each for each in stored_grants(server._services.ctx.db, child))
    # It got a copy and an answer of its own: only the copy goes.
    asked = follow(server, child, "allow_session", "deny")
    assert [payload["target"] for payload in asked] == [str(own / "a"), str(out / "c")]
    assert (out / "b").exists() and not (out / "c").exists() and (own / "b").exists()
    (left,) = grants(server, child)
    assert left["id"] != copy.grant_id and left["covers"]["values"] == [str(own)]


def test_the_list_says_what_where_since_when_and_from_whom(server, tmp_path, monkeypatch) -> None:
    mother, out = chat(server, tmp_path), tmp_path / "out"
    out.mkdir()
    play(server, monkeypatch, mother, Scripted(write(out / "a")), "allow_session")
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_: Scripted())
    child = server.turns.children.create(
        mother, title="Copies", prompt="Copy the files that are left.", origin="start"
    )["child_session_id"]
    follow(server, child)

    (hers,), (copy,) = grants(server, mother), grants(server, child)
    here = ask(server, "environment.get")["environment"]
    assert hers == {
        "id": hers["id"],
        "capability": "fs.write",
        "rule_id": "write_outside_root",
        "covers": {"kind": "paths", "values": [str(out)]},
        "machine": {"id": here["id"], "name": here["name"]},
        "lasts": "conversation",
        "granted_at": hers["granted_at"],
        "source": {"kind": "owner"},
        "children": {
            "inherit": True,
            "copies": [{"id": copy["id"], "session_id": child, "title": "Copies"}],
        },
    }
    title = server._services.sessions.show(mother).title or ""
    assert copy["source"] == {"kind": "parent", "session_id": mother, "title": title}
    assert copy["granted_at"] == hers["granted_at"]


def test_every_grant_acts_on_this_computer_also_one_for_commands_on_others(
    server, tmp_path
) -> None:
    sid = chat(server, tmp_path)
    kept = server.turns.grants.for_session(sid)
    for rule in ("shell_remote", "shell_external_mutation"):
        kept.append(_grant(sid, None, capability="shell.exec", rule_id=rule))
    remote, here = grants(server, sid)
    this = {key: ask(server, "environment.get")["environment"][key] for key in ("id", "name")}
    # `shell_remote` says by its rule that it reaches others: here is what runs it.
    assert remote["machine"] == here["machine"] == this
    assert remote["covers"]["kind"] == "any"


def test_all_of_them_go_at_once_and_stay_gone_after_a_restart(server, tmp_path) -> None:
    sid = chat(server, tmp_path)
    db = server._services.ctx.db
    kept = server.turns.grants.for_session(sid)
    for target in ("api.example.com", "docs.example.com"):
        kept.append(_grant(sid, target))
    events = [sent["event"] for sent in server.drain_events()]
    assert "session.grants.changed" not in events

    reply = ask(server, "session.grants.revoke", ref=sid, all=True)
    assert len(reply["revoked"]) == 2
    (told,) = [s for s in server.drain_events() if s["event"] == "session.grants.changed"]
    assert told["payload"] == {"session_id": sid, "change": "revoked", "ids": reply["revoked"]}
    assert kept == [] and SessionGrantRegistry(db).for_session(sid) == []
    # A second click finds nothing left, and that is no error.
    assert ask(server, "session.grants.revoke", ref=sid, all=True)["revoked"] == []
    assert ask(server, "session.grants.revoke", ref=sid, id="1")["revoked"] == []


@pytest.mark.parametrize("params", [{}, {"id": "1", "all": True}, {"id": 1}, {"all": "yes"}])
def test_what_to_take_back_is_never_guessed(server, tmp_path, params) -> None:
    sid = chat(server, tmp_path)
    server.turns.grants.for_session(sid).append(_grant(sid, "api.example.com"))
    line = {"id": "r", "method": "session.grants.revoke", "params": {"ref": sid, **params}}
    reply = server.handle_line(json.dumps(line))
    assert reply["ok"] is False and reply["error"]["code"] == "INVALID_PARAMS"
    assert len(grants(server, sid)) == 1


def _grant(session_id: str, target: str | None, **fields) -> ApprovalGrant:
    return ApprovalGrant(
        capability=fields.pop("capability", "network.outbound"),
        scope=GrantScope.SESSION,
        target=target,
        session_id=session_id,
        project_id=fields.pop("project_id", "chats"),
        rule_id=fields.pop("rule_id", "network_send"),
        **fields,
    )


def _send(session_id: str = "s1", **fields) -> ApprovalRequest:
    return ApprovalRequest(
        capability="network.outbound",
        description="",
        target="api.example.com",
        session_id=session_id,
        project_id=fields.pop("project_id", "chats"),
        rule_id="network_send",
        binding_mode="exact",
        choices=("deny", "allow_once", "allow_session", "allow_project"),
        **fields,
    )


def test_what_something_else_allows_stays_allowed(tmp_path) -> None:
    """The project's «always» is taken back in its own place, not here."""
    db = _db(tmp_path)
    registry = SessionGrantRegistry(db)
    project = str(tmp_path / "project")
    store = ProjectGrantStore(tmp_path / "project_grants.json")
    store.add(
        scope_key=project,
        capability="network.outbound",
        rule_id="network_send",
        target="api.example.com",
    )
    mine = registry.for_session("s1").append(_grant("s1", "api.example.com", project_id=project))
    engine = ApprovalEngine(
        prompt=lambda _r: "n", session_grants=registry.for_session("s1"), project_store=store
    )
    assert registry.revoke("s1", mine.grant_id) == {"s1": [mine.grant_id]}
    assert engine.check(_send(project_id=project)).grant.scope is GrantScope.PROJECT
    # In another project it had only the conversation's.
    assert not engine.check(_send(project_id=str(tmp_path / "other"))).granted


def test_only_the_conversation_that_has_it_takes_it_back(tmp_path) -> None:
    registry = SessionGrantRegistry(_db(tmp_path))
    mine = registry.for_session("s1").append(_grant("s1", "api.example.com"))
    for other in (mine.grant_id + "x", "", "-1", "999", "²"):
        assert registry.revoke("s1", other) == {}
    assert registry.revoke("s2", mine.grant_id) == {}
    assert [grant.grant_id for grant in registry.for_session("s1")] == [mine.grant_id]


def test_the_same_permission_given_twice_is_one_to_take_back(tmp_path) -> None:
    """Two agents ask for the same at once and both are answered: taking it back
    must not leave a second one allowing it."""
    registry = SessionGrantRegistry(_db(tmp_path))
    kept = registry.for_session("s1")
    first = kept.append(_grant("s1", "api.example.com"))
    assert kept.append(_grant("s1", "api.example.com")) == first
    assert len(kept) == len(SessionGrants(kept._db, "s1")) == 1
    registry.revoke("s1", first.grant_id)
    assert not ApprovalEngine(prompt=lambda _r: "n", session_grants=kept).check(_send()).granted


def test_a_call_judged_before_it_was_taken_back_is_judged_again(tmp_path) -> None:
    """The reads of a round are judged together: while one waits for its answer
    the permission of another may go, and that one has not run yet."""
    ctx = _ctx(tmp_path, profile=PermissionProfile.WORKSPACE)
    registry = SessionGrantRegistry(_db(tmp_path))
    out = tmp_path / "out"
    out.mkdir()
    grant = registry.for_session("s1").append(
        _grant("s1", str(out), capability="fs.write", rule_id="write_outside_root")
    )
    asked: list[ApprovalRequest] = []
    tools = ToolRegistry()
    tools.register_all(all_native_tools())
    runtime = ToolRuntime(
        tools,
        PolicyEngine(network=NetworkPolicy()),
        ApprovalEngine(
            prompt=lambda r: (asked.append(r), "n")[1], session_grants=registry.for_session("s1")
        ),
        clock=ctx.clock,
    )
    arguments = {"path": str(out / "a"), "content": "x"}
    first = runtime.prepare("fs.write", arguments, ctx, "c1")
    second = runtime.prepare("fs.write", {**arguments, "path": str(out / "b")}, ctx, "c2")
    assert runtime.execute("fs.write", arguments, ctx, prepared=first).ok and asked == []
    registry.revoke("s1", grant.grant_id)
    result = runtime.execute("fs.write", arguments, ctx, prepared=second)
    assert not result.ok and [r.rule_id for r in asked] == ["write_outside_root"]
    assert not (out / "b").exists()


def test_a_call_of_a_subagent_is_judged_again_once_the_grant_is_gone(tmp_path) -> None:
    """A subagent asks through its parent: the same holds for what it was let do."""
    ctx = _ctx(tmp_path, profile=PermissionProfile.WORKSPACE)
    registry = SessionGrantRegistry(_db(tmp_path))
    out = tmp_path / "out"
    out.mkdir()
    grant = registry.for_session("s1").append(
        _grant("s1", str(out), capability="fs.write", rule_id="write_outside_root")
    )
    asked: list[ApprovalRequest] = []
    parent = SimpleNamespace(
        approvals=ApprovalEngine(
            prompt=lambda r: (asked.append(r), "n")[1], session_grants=registry.for_session("s1")
        )
    )
    spec = SimpleNamespace(
        token=CancellationToken(),
        session_id="s1",
        agent_id="agent_1",
        definition=SimpleNamespace(name="worker"),
    )
    config = SimpleNamespace(parent_runtime=lambda: parent, parent_token=None)
    tools = ToolRegistry()
    tools.register_all(all_native_tools())
    runtime = ToolRuntime(
        tools,
        PolicyEngine(network=NetworkPolicy()),
        _SubagentRunner(config)._approvals(spec),
        clock=ctx.clock,
    )
    arguments = {"path": str(out / "a"), "content": "x"}
    judged = runtime.prepare("fs.write", arguments, ctx, "c1")
    registry.revoke("s1", grant.grant_id)

    result = runtime.execute("fs.write", arguments, ctx, prepared=judged)

    assert not result.ok and [r.rule_id for r in asked] == ["write_outside_root"]
    assert not (out / "a").exists()


def test_a_grant_of_one_rule_kept_in_a_file_comes_back_for_that_rule(tmp_path) -> None:
    store = ApprovalStore(tmp_path / "approval_grants.json")
    kept = replace(_grant("s1", None), scope=GrantScope.PERSISTENT)
    store.save({"s1:-": kept})
    assert store.load()["s1:-"].rule_id == "network_send"

    # One written before has none, and opens as it did.
    old = json.loads(store.path.read_text(encoding="utf-8"))
    del old["s1:-"]["rule_id"]
    store.path.write_text(json.dumps(old), encoding="utf-8")
    assert store.load()["s1:-"].rule_id is None


@pytest.mark.parametrize(
    ("capability", "rule_id", "target", "covers"),
    [
        ("shell.exec", "shell_send", None, {"kind": "any", "values": []}),
        ("fs.write", "write_outside_root", None, {"kind": "next", "values": []}),
        (
            "shell.exec",
            "shell_external_mutation",
            "/a\n/b",
            {"kind": "paths", "values": ["/a", "/b"]},
        ),
        (
            "shell.exec",
            "shell_cwd_outside",
            "exact|/srv|make all",
            {"kind": "command", "values": ["make all"], "folder": "/srv"},
        ),
        (
            "shell.exec",
            "read_only_command",
            "npm test",
            {"kind": "command", "values": ["npm test"], "folder": None},
        ),
        ("fs.read", "system_secret", "/h/.ssh/id", {"kind": "paths", "values": ["/h/.ssh/id"]}),
        (
            "network.outbound",
            "network_send",
            "a.example",
            {"kind": "host", "values": ["a.example"]},
        ),
        (
            "mcp.call",
            "mcp_tool_ask",
            "mcp.notes.add",
            {"kind": "tool", "values": ["mcp.notes.add"]},
        ),
        (
            "desktop.commit",
            "desktop_commit",
            "send|mail",
            {"kind": "app", "values": ["mail"], "effect": "send"},
        ),
        # Kept from before it named an effect: it covers a send, never a delete.
        ("desktop.commit", "desktop_commit", None, {"kind": "app", "values": [], "effect": "send"}),
        ("session.message", None, "ses_1", {"kind": "exact", "values": ["ses_1"]}),
    ],
)
def test_what_a_grant_covers_is_read_from_what_it_is_matched_by(
    capability, rule_id, target, covers
) -> None:
    assert coverage(capability, rule_id, target) == covers


def test_a_task_gives_its_run_what_it_was_approved_with(server, tmp_path) -> None:
    sid = chat(server, tmp_path)
    server._services.ctx.session_repo.set_lineage(
        sid, None, "schedule", {"title": "Morning", "request": "r", "task_id": "tsk_1"}
    )
    server.turns.grants.for_session(sid).append(
        replace(_grant(sid, None, project_id=None), source="schedule")
    )
    (given,) = grants(server, sid)
    assert given["source"] == {"kind": "schedule", "task_id": "tsk_1", "title": "Morning"}


def test_grants_from_before_say_where_they_came_from_when_it_can_be_told(tmp_path) -> None:
    """0091: a child's copy keeps the rule and the moment of its mother's."""
    before = tmp_path / "before"
    before.mkdir()
    for migration in discover_migrations():
        if migration.version < 91:
            shutil.copy(migration.path, before)
    db = Database(tmp_path / "state.db")
    MigrationRunner(db, FakeClock(), directory=before).migrate()
    for sid, kind in (("mother", None), ("child", "note"), ("run", "schedule"), ("orphan", "note")):
        db.execute(
            "INSERT INTO sessions (id, kind, created_cwd, current_cwd, provider_id, model_id, "
            "state, created_at, updated_at, last_active_at, lineage_kind) "
            "VALUES (?, 'CHAT', '/w', '/w', 'p', 'm', 'active', 't', 't', 't', ?)",
            (sid, kind),
        )
    for child, parent in (("child", "mother"), ("orphan", "deleted")):
        db.execute(
            "INSERT INTO session_children (child_session_id, parent_session_id, origin, "
            "created_at, updated_at) VALUES (?, ?, 'start', 't', 't')",
            (child, parent),
        )
    rows = [
        ("mother", "write_outside_root", "/a", "chats", "t1"),
        ("mother", "write_outside_root", "/b", "chats", "t1"),
        ("child", "write_outside_root", "/b", "chats", "t1"),
        ("child", "network_send", "api.example.com", "chats", "t2"),
        ("run", "network_send", "api.example.com", None, "t3"),
        ("orphan", "network_send", "api.example.com", "chats", "t4"),
    ]
    for row in rows:
        db.execute(
            "INSERT INTO session_approval_grants (session_id, capability, rule_id, target, "
            "project_id, granted_at) VALUES (?, 'c', ?, ?, ?, ?)",
            row,
        )
    MigrationRunner(db, FakeClock()).migrate()
    kept = db.query("SELECT source, copied_from FROM session_approval_grants ORDER BY id")
    assert [tuple(row) for row in kept] == [
        ("owner", None),
        ("owner", None),
        ("parent", 2),
        ("owner", None),
        ("schedule", None),
        (None, None),
    ]
    assert SessionGrantRegistry(db).revoke("mother", "2") == {"mother": ["2"], "child": ["3"]}


@pytest.fixture(name="other")
def _other(services, tmp_path):
    """A second Engine on the same home, with its own connection, as another process has."""
    ctx = build_app_context(home=str(services.ctx.home))
    engine = EngineServer(
        build_services(ctx, user_home=tmp_path / "home"), user_home=tmp_path / "home"
    )
    yield engine
    engine.close()
    ctx.close()


def test_what_another_process_takes_back_no_longer_holds_here(
    server, other, tmp_path, monkeypatch
) -> None:
    session_id, out = chat(server, tmp_path), tmp_path / "out"
    out.mkdir()

    def take_back() -> None:
        ask(other, "session.grants.revoke", ref=session_id, all=True)
        assert grants(server, session_id) == []

    model = Scripted(write(out / "a"), write(out / "b"), before={2: take_back})
    asked = play(server, monkeypatch, session_id, model, "allow_session", "deny")

    assert [each["target"] for each in asked] == [str(out / "a"), str(out / "b")]
    assert not (out / "b").exists()


def test_a_list_that_cannot_be_checked_stays_and_all_empties_it(tmp_path, monkeypatch) -> None:
    db = _db(tmp_path)
    registry = SessionGrantRegistry(db)
    kept = registry.for_session("s1")
    engine = ApprovalEngine(session_grants=kept)
    stored = kept.append(_grant("s1", "a"))
    assert stored.grant_id is not None

    def unreadable(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as broken:
        broken.setattr(db, "query", unreadable)
        assert engine.still_allows(_send(), stored)
    db.execute("DELETE FROM session_approval_grants")

    assert registry.revoke("s1") == {}
    assert list(kept) == []


@pytest.mark.parametrize("how", ["deleted", "forgotten_in_a_restore"])
def test_deleting_the_conversation_in_between_does_not_cut_the_way_back(
    server, tmp_path, monkeypatch, how
) -> None:
    """Mother, child, grandchild: the child goes, the grandchild still has a copy of hers."""
    mother, out = chat(server, tmp_path), tmp_path / "out"
    out.mkdir()
    play(server, monkeypatch, mother, Scripted(write(out / "a")), "allow_session")

    family = [mother]

    def opened(parent: str, title: str) -> str:
        monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_: Scripted())
        child = server.turns.children.create(
            parent, title=title, prompt="Something on its own.", origin="start"
        )["child_session_id"]
        family.append(child)
        follow(server, child)
        # A report wakes the conversation above: wait until all of them stay still.
        calm, deadline = 0, time.time() + 30
        while calm < 40 and time.time() < deadline:
            busy = any(server.turns.has_active_turn(each) for each in family)
            calm = 0 if busy else calm + 1
            time.sleep(0.01)
        return child

    child = opened(mother, "Child")
    grandchild = opened(child, "Grandchild")
    if how == "deleted":
        ask(server, "session.delete", ref=child)
    else:
        memory = MemoryService(server._services.ctx)
        ledger = memory.export_privacy_ledger()
        ledger["conversation_controls"] = [
            {"session_id": child, "mode": "deleted", "deleted_at": "2026-01-01T00:00:00+00:00"}
        ]
        memory.import_privacy_ledger(ledger)

    taken = ask(server, "session.grants.revoke", ref=mother, all=True)

    assert [each["session_id"] for each in taken["children"]] == [grandchild]
    assert grants(server, grandchild) == []
