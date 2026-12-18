"""Presencia on a server uses a computer directly (idea-presencia §7.2, RC-17)."""

from __future__ import annotations

import base64
import io
import itertools
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from rinari.application.provider_service import AddProviderInput
from rinari.application.services import build_services
from rinari.cli import agent_runtime
from rinari.engine_protocol import direct_use
from rinari.engine_protocol import turns as turns_module
from rinari.engine_protocol.direct_use import DirectCaller
from rinari.engine_protocol.server import EngineServer
from rinari.models.types import (
    ChatMessage,
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    StopReason,
    ToolSchema,
)
from rinari.tools.definition import TurnState


class FakeModel:
    def __init__(self, *texts: str) -> None:
        self.scripted = [ModelResponse(content=t, stop_reason=StopReason.END_TURN) for t in texts]
        self.requests: list[ModelRequest] = []
        self.model_id = "fake-one"

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(streaming=False, tool_calls=True, max_context_tokens=64_000)

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return self.scripted.pop(0) if self.scripted else ModelResponse(content="Un título")


@pytest.fixture
def services(app_ctx, tmp_path):
    user_home = tmp_path / "home"
    user_home.mkdir()
    container = build_services(app_ctx, user_home=user_home)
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


_ids = itertools.count()


def _call(server, method, params=None):
    line: dict = {"id": f"r-{method}-{next(_ids)}", "method": method}
    if params is not None:
        line["params"] = params
    return server.handle_line(json.dumps(line))


def _ok(server, method, params=None):
    response = _call(server, method, params)
    assert response is not None and response["ok"] is True, response
    return response["result"]


def _refused(server, method, params=None) -> str:
    response = _call(server, method, params)
    assert response is not None and response["ok"] is False, response
    return response["error"]["message"]


class Events:
    def __init__(self, server) -> None:
        self.server = server
        self.seen: list[dict] = []

    def until(self, predicate, timeout: float = 30.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.seen.extend(self.server.drain_events())
            for evt in self.seen:
                if predicate(evt):
                    return evt
            time.sleep(0.02)
        raise AssertionError("timed out")

    def named(self, name: str, session_id: str | None = None) -> dict:
        return self.until(
            lambda e: (
                e.get("event") == name
                and (session_id is None or e["payload"].get("session_id") == session_id)
            )
        )

    def finished(self, run_id: str) -> dict:
        return self.until(
            lambda e: (
                e.get("event") == "environment.tool.finished"
                and e["payload"]["run"]["run_id"] == run_id
            )
        )["payload"]["run"]


PC = {"id": "env_pc", "name": "PC de casa", "online": True, "direct": True}
LAPTOP = {"id": "env_lap", "name": "Portátil", "online": True}
OFF = {"id": "env_off", "name": "Oficina", "online": False, "direct": True}


def _declare(server, *environments) -> None:
    _ok(
        server,
        "host.declare",
        {"kind": "gateway", "channels": ["telegram"], "environments": list(environments)},
    )


def _presencia(server, services, tmp_path) -> str:
    sid = _ok(server, "session.create", {"cwd": str(tmp_path), "chat": True})["session"]["id"]
    services.ctx.session_repo.set_lineage(sid, None, "presence", {})
    return sid


def _live_turn(server, sid, **fields):
    turn = turns_module._ActiveTurn(
        turn_id=f"turn_{time.monotonic_ns()}",
        session_id=sid,
        session=None,
        done=threading.Event(),
        **fields,
    )
    with server.turns._lock:
        server.turns._turns[turn.turn_id] = turn
    return turn


def _ctx(sid, tmp_path, call="call_1"):
    return SimpleNamespace(
        tool_call_id=call,
        deadline_at=None,
        cancellation=None,
        session_id=sid,
        turn_state=TurnState(),
        artifact_store=None,
        artifact_root=tmp_path / "artifacts",
    )


def _use(server, turn, args, ctx):
    """Run environment.use on a worker, as the tool runtime would."""
    outcome: dict = {}
    worker = threading.Thread(
        target=lambda: outcome.setdefault("result", server.turns.direct.request(turn, args, ctx)),
        daemon=True,
    )
    worker.start()
    return worker, outcome


def _requested(server, sid, timeout=10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for evt in server.drain_events():
            payload = evt.get("payload", {})
            if evt.get("event") == "channel.requested" and payload.get("session_id") == sid:
                pending = _ok(server, "channel.pending", {})["requests"]
                return next(r for r in pending if r["request_id"] == payload["request_id"])
        time.sleep(0.02)
    raise AssertionError("timed out waiting for channel.requested")


def _resolve(server, asked, result) -> None:
    _ok(
        server,
        "channel.resolve",
        {"request_id": asked["request_id"], "binding_id": "environment", "result": result},
    )


def _png() -> str:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 10, 10)).save(out, format="PNG")
    return base64.b64encode(out.getvalue()).decode("ascii")


# -- the setting, per computer ------------------------------------------------------


def test_the_owner_turns_it_on_per_computer_and_every_window_hears_it(server):
    assert _ok(server, "environment.get")["environment"]["direct"] is False
    changed = _ok(server, "environment.update", {"direct": True})["environment"]
    assert changed["direct"] is True
    assert _ok(server, "environment.get")["environment"]["direct"] is True
    events = [e for e in server.drain_events() if e.get("event") == "environment.changed"]
    assert events and events[-1]["payload"]["environment"]["direct"] is True
    named = _ok(server, "environment.update", {"name": "Mi PC"})["environment"]
    assert named["name"] == "Mi PC" and named["direct"] is True  # the name keeps it
    assert _ok(server, "environment.update", {"direct": False})["environment"]["direct"] is False
    assert "boolean" in _refused(server, "environment.update", {"direct": "yes"})
    assert "required" in _refused(server, "environment.update", {})


def test_the_host_marks_the_computers_that_allow_it(server):
    _declare(server, PC, LAPTOP)
    host = _ok(server, "host.get")["host"]
    assert host["environments"] == [PC, LAPTOP]  # `direct` only where it is on
    bad = {**PC, "direct": "yes"}
    assert "direct?" in _refused(server, "host.declare", {"kind": "gateway", "environments": [bad]})


def test_the_tool_is_hers_on_demand_announced_and_denied_where_it_must_be(services, server):
    from rinari.policy.engine import PermissionProfile, PolicyAction, PolicyEngine, SessionScope
    from rinari.tools.availability import availability
    from rinari.tools.catalog import builtin_catalog
    from rinari.tools.runtime import PEER_ORIGIN_DENIED_TOOLS

    tool = builtin_catalog().get("environment.use")
    assert tool.always_loaded is False and tool.namespace == "environment"
    assert "environment.use" in PEER_ORIGIN_DENIED_TOOLS
    with_host = SimpleNamespace(
        channel_host=None, owner_host=None, errand_host=lambda *a: None, direct_host=lambda *a: 0
    )
    assert agent_runtime._host_tools(services, with_host) == (
        "environment.errand",
        "environment.use",
    )
    assert availability("environment.use", with_host)["available"] is True
    errand_only = SimpleNamespace(errand_host=lambda *a: None, direct_host=None)
    assert availability("environment.use", errand_only)["available"] is False
    assert availability("environment.errand", errand_only)["available"] is True
    _declare(server, PC, LAPTOP)
    plain = agent_runtime._environments_fact(services)
    assert "direct" not in plain and "environment.use" not in plain
    hers = agent_runtime._environments_fact(services, direct=True)
    assert "PC de casa (online, direct)" in hers and "Portátil (online)" in hers
    assert "environment.use" in hers
    # What she opened on that computer (a tab, a window) is followed up there too.
    assert "close it through environment.use" in hers
    policy = PolicyEngine()

    def decided(profile):
        scope = SessionScope(kind="CHAT", root=None, cwd=Path.cwd(), profile=profile)
        return policy.decide("environment.use", scope).action

    assert decided(PermissionProfile.WORKSPACE) is PolicyAction.ALLOW
    assert decided(PermissionProfile.READ_ONLY) is PolicyAction.DENY


# -- asking (the server) -------------------------------------------------------------


def test_only_presencia_outside_an_errand_with_a_computer_that_allows_it(
    server, services, tmp_path
):
    sid = _presencia(server, services, tmp_path)
    record = services.sessions.show(sid)
    turn = _live_turn(server, sid)
    assert server.turns.direct.offered(turn, record) is False  # nothing declared
    _declare(server, LAPTOP)
    assert server.turns.direct.offered(turn, record) is False  # none allows it
    _declare(server, PC, LAPTOP)
    assert server.turns.direct.offered(turn, record) is True
    other = _ok(server, "session.create", {"cwd": str(tmp_path), "chat": True})["session"]["id"]
    assert (
        server.turns.direct.offered(_live_turn(server, other), services.sessions.show(other))
        is False
    )
    errand = _live_turn(server, sid, origin={"kind": "environment", "errand_id": "e1"})
    assert server.turns.direct.offered(errand, record) is False


def test_it_says_why_it_cannot_run(server, services, tmp_path):
    sid = _presencia(server, services, tmp_path)
    turn = _live_turn(server, sid)
    ctx = _ctx(sid, tmp_path)
    use = server.turns.direct.request
    args = {"environment": "PC de casa", "tool": "fs.read", "arguments": {"path": "a.txt"}}
    assert use(turn, args, ctx).error.code.value == "UNSUPPORTED"
    _declare(server, PC, LAPTOP, OFF)
    laptop = use(turn, {**args, "environment": "Portátil"}, ctx)
    assert laptop.error.code.value == "NOT_FOUND"
    assert "«PC de casa»" in laptop.error.message and "«Oficina»" in laptop.error.message
    off = use(turn, {**args, "environment": "oficina"}, ctx)
    assert off.error.code.value == "NETWORK_ERROR" and "environment.errand" in off.error.message
    memory = use(turn, {**args, "tool": "memory.add"}, ctx)
    assert memory.error.code.value == "INVALID_ARGUMENT"
    loose = use(turn, {**args, "arguments": "path=a.txt"}, ctx)
    assert loose.error.code.value == "INVALID_ARGUMENT"
    assert server.drain_events() is not None
    assert _ok(server, "channel.pending", {})["requests"] == []


def test_it_goes_to_the_host_and_brings_back_the_result_with_its_images(server, services, tmp_path):
    _declare(server, PC)
    sid = _presencia(server, services, tmp_path)
    turn = _live_turn(server, sid, via={"window": "telegram"}, owner_text="Revisa mi escritorio")
    ctx = _ctx(sid, tmp_path)
    worker, outcome = _use(
        server,
        turn,
        {"environment": "pc de casa", "tool": "desktop.snapshot", "arguments": {"screen": True}},
        ctx,
    )
    asked = _requested(server, sid)
    assert asked["binding_id"] == "environment" and asked["tool"] == "environment.use"
    arguments = asked["arguments"]
    assert arguments["environment"] == {"id": "env_pc", "name": "PC de casa"}
    assert arguments["tool"] == "desktop.snapshot" and arguments["arguments"] == {"screen": True}
    assert arguments["owner_message"] == "Revisa mi escritorio"
    assert arguments["via"] == {"window": "telegram"}
    assert arguments["from"]["session_id"] == sid and arguments["run_id"].startswith("direct")
    _resolve(
        server,
        asked,
        {
            "ok": True,
            "data": {
                "ok": True,
                "observation": json.dumps({"ok": True, "data": {"window": "Notas"}}),
                "images": [
                    {"mime": "image/png", "data": _png()},
                    {"mime": "text/html", "data": "x"},
                ],
                "external": True,
            },
        },
    )
    worker.join(timeout=5)
    result = outcome["result"]
    assert result.ok
    assert result.data["environment"] == "PC de casa" and result.data["tool"] == "desktop.snapshot"
    assert '"window": "Notas"' in result.data["output"]
    [image] = result.images  # the one that is not an image stays out
    assert Path(image.path).read_bytes()[:4] == b"\x89PNG" and image.mime == "image/png"
    assert ctx.turn_state.external_content is True
    assert "environment:env_pc" in ctx.turn_state.origins


def test_a_big_output_saved_there_is_read_there(server, services, tmp_path):
    _declare(server, PC)
    sid = _presencia(server, services, tmp_path)
    turn = _live_turn(server, sid)
    worker, outcome = _use(
        server,
        turn,
        {"environment": "pc de casa", "tool": "browser.snapshot", "arguments": {}},
        _ctx(sid, tmp_path),
    )
    saved = "artifact://ses_pc/runtime/snapshot.json"
    observation = json.dumps({"ok": True, "data": {"result_ref": saved, "delivery_partial": True}})
    _resolve(
        server,
        _requested(server, sid),
        {"ok": True, "data": {"ok": True, "observation": observation}},
    )
    worker.join(timeout=5)
    note = outcome["result"].data["note"]
    assert "files on «PC de casa», not here" in note and "environment.use" in note
    assert "fs.read_lines" in note


def test_the_computer_reads_what_it_saved_for_her(server, services, tmp_path, monkeypatch):
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: FakeModel())
    _ok(server, "environment.update", {"direct": True})
    events = Events(server)
    sid = _run(server, "direct_1", "fs.list", {"path": str(tmp_path)})["run"]["session_id"]
    events.finished("direct_1")
    _wait_idle(server)
    saved = Path(services.ctx.layout.artifacts_dir) / sid / "runtime" / "big.json"
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text("primera\nCodex Resets Alert\n", encoding="utf-8")
    _run(server, "direct_2", "fs.read_lines", {"path": f"artifact://{sid}/runtime/big.json"})
    read = events.finished("direct_2")
    assert read["ok"] is True and "Codex Resets Alert" in read["observation"]


def test_what_failed_there_fails_here_and_says_where(server, services, tmp_path):
    _declare(server, PC)
    sid = _presencia(server, services, tmp_path)
    turn = _live_turn(server, sid)
    args = {"environment": "PC de casa", "tool": "fs.read", "arguments": {"path": "nope.txt"}}
    worker, outcome = _use(server, turn, args, _ctx(sid, tmp_path))
    asked = _requested(server, sid)
    _resolve(
        server,
        asked,
        {
            "ok": True,
            "data": {
                "ok": False,
                "observation": '{"ok": false, "error": {"code": "NOT_FOUND"}}',
                "error": {"code": "NOT_FOUND", "message": "nope.txt does not exist"},
            },
        },
    )
    worker.join(timeout=5)
    failed = outcome["result"]
    assert failed.ok is False and failed.error.code.value == "NOT_FOUND"
    assert failed.error.message == "On «PC de casa»: nope.txt does not exist"
    assert '"NOT_FOUND"' in failed.data["output"]
    # The host could not reach it at all.
    worker, outcome = _use(server, turn, args, _ctx(sid, tmp_path, "call_2"))
    asked = _requested(server, sid)
    _resolve(
        server,
        asked,
        {
            "ok": False,
            "error": {"code": "NETWORK_ERROR", "message": "PC de casa is not connected now"},
        },
    )
    worker.join(timeout=5)
    unreachable = outcome["result"]
    assert unreachable.error.code.value == "NETWORK_ERROR"
    assert unreachable.error.message.startswith("On «PC de casa»:")


def test_no_answer_in_time_says_what_is_not_known(server, services, tmp_path, monkeypatch):
    monkeypatch.setattr(direct_use, "WAIT_S", 0.3)
    _declare(server, PC)
    sid = _presencia(server, services, tmp_path)
    turn = _live_turn(server, sid)
    result = server.turns.direct.request(
        turn,
        {"environment": "PC de casa", "tool": "shell.exec", "arguments": {"command": "dir"}},
        _ctx(sid, tmp_path),
    )
    assert result.error.code.value == "TIMEOUT"
    assert "look before running it again" in result.error.message
    reasons = [
        e["payload"]["reason"]
        for e in server.drain_events()
        if e.get("event") == "channel.cancelled"
    ]
    assert reasons == ["timeout"]


# -- doing (the computer) -----------------------------------------------------------


def _run(server, run_id, tool, arguments, *, session="ses_srv_presence", profile=None, **extra):
    source = {
        "environment": {"id": "env_srv", "name": "Servidor"},
        "session_id": session,
        "title": "Rinari",
    }
    if profile is not None:
        source["permission_profile"] = profile
    return _ok(
        server,
        "environment.tool.run",
        {
            "run_id": run_id,
            "from": source,
            "tool": tool,
            "arguments": arguments,
            **extra,
        },
    )


def test_a_computer_that_does_not_allow_it_refuses(server):
    message = _refused(
        server,
        "environment.tool.run",
        {
            "run_id": "direct_1",
            "from": {"environment": {"id": "env_srv", "name": "Servidor"}, "session_id": "s"},
            "tool": "fs.read",
            "arguments": {"path": "a.txt"},
        },
    )
    assert "Settings" in message


def test_the_computer_runs_it_in_her_conversation_with_its_permissions(
    server, services, tmp_path, monkeypatch
):
    main = FakeModel()
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: main)
    _ok(server, "environment.update", {"direct": True})
    note = tmp_path / "nota.txt"
    note.write_text("La reunión es el martes.", encoding="utf-8")
    events = Events(server)
    started = _run(
        server,
        "direct_1",
        "fs.read",
        {"path": str(note)},
        owner_message="¿qué dice mi nota?",
        via={"window": "telegram"},
    )["run"]
    sid = started["session_id"]
    record = services.sessions.show(sid)
    assert record.lineage_kind == "errand" and record.brief["direct"] is True
    assert record.brief["environment_name"] == "Servidor" and record.title == "Rinari"
    origin = events.named("turn.started", sid)["payload"]["origin"]
    assert origin["kind"] == "environment" and origin["direct"]["tool"] == "fs.read"
    assert origin["owner_message"] == "¿qué dice mi nota?"
    run = events.finished("direct_1")
    assert run["ok"] is True and run["session_id"] == sid and run["tool"] == "fs.read"
    assert "La reunión es el martes." in run["observation"]
    assert run["external"] is False and run["images"] == []
    # Its own loop never reached the real model.
    assert all(not request.tools for request in main.requests)
    # The next one reuses the conversation; a tool that failed says how.
    _wait_idle(server)
    second = _run(server, "direct_2", "fs.read", {"path": str(tmp_path / "falta.txt")})["run"]
    assert second["session_id"] == sid
    failed = events.finished("direct_2")
    assert failed["ok"] is False and failed["error"]["code"]
    assert "falta.txt" in failed["observation"] or failed["error"]["message"]
    assert "Tool 'memory.add'" in _refused(
        server,
        "environment.tool.run",
        {
            "run_id": "direct_3",
            "from": {"environment": {"id": "env_srv", "name": "Servidor"}, "session_id": "s"},
            "tool": "memory.add",
            "arguments": {},
        },
    )


def test_her_permission_profile_goes_with_the_call(server, services, tmp_path):
    _declare(server, PC)
    sid = _presencia(server, services, tmp_path)
    services.sessions.set_permission(sid, "full-access")
    turn = _live_turn(server, sid)
    worker, _outcome = _use(
        server,
        turn,
        {"environment": "pc de casa", "tool": "fs.read", "arguments": {"path": "a.txt"}},
        _ctx(sid, tmp_path),
    )
    asked = _requested(server, sid)
    assert asked["arguments"]["from"]["permission_profile"] == "full-access"
    _resolve(server, asked, {"ok": False, "error": {"code": "NETWORK_ERROR", "message": "x"}})
    worker.join(timeout=5)


def test_the_computers_conversation_takes_her_permission_profile(
    server, services, tmp_path, monkeypatch
):
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: FakeModel())
    _ok(server, "environment.update", {"direct": True})
    outside = tmp_path / "fuera"
    outside.mkdir()
    events = Events(server)
    # Her full access there asks for nothing here: writing outside its folder runs.
    first = _run(
        server,
        "direct_1",
        "fs.write",
        {"path": str(outside / "a.txt"), "content": "hola"},
        session="ses_srv_full",
        profile="full-access",
    )["run"]
    sid = first["session_id"]
    assert services.sessions.show(sid).permission_profile == "full-access"
    assert events.finished("direct_1")["ok"] is True
    assert (outside / "a.txt").read_text(encoding="utf-8") == "hola"
    _wait_idle(server)
    # She moves to Project there: the conversation here follows, says so, and asks.
    server.drain_events()
    events = Events(server)
    second = _run(
        server,
        "direct_2",
        "fs.write",
        {"path": str(outside / "b.txt"), "content": "hola"},
        session="ses_srv_full",
        profile="workspace",
    )["run"]
    assert second["session_id"] == sid
    changed = events.named("session.permission.changed", sid)["payload"]
    assert changed["permission_profile"] == "workspace"
    asked = events.named("approval.requested", sid)["payload"]
    _ok(server, "approval.resolve", {"approval_id": asked["approval_id"], "decision": "deny"})
    assert events.finished("direct_2")["ok"] is False
    _wait_idle(server)
    # An older server sends none (or one it does not know): it keeps its own.
    _run(server, "direct_3", "fs.read", {"path": str(outside / "a.txt")}, session="ses_srv_full")
    events.finished("direct_3")
    _wait_idle(server)
    _run(
        server,
        "direct_4",
        "fs.read",
        {"path": str(outside / "a.txt")},
        session="ses_srv_full",
        profile="root",
    )
    events.finished("direct_4")
    _wait_idle(server)
    assert services.sessions.show(sid).permission_profile == "workspace"


def test_two_uses_at_once_run_one_after_the_other(server, tmp_path, monkeypatch):
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: FakeModel())
    _ok(server, "environment.update", {"direct": True})
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text("uno", encoding="utf-8")
    b.write_text("dos", encoding="utf-8")
    events = Events(server)
    first = _run(server, "direct_a", "fs.read", {"path": str(a)})["run"]
    second = _run(server, "direct_b", "fs.read", {"path": str(b)})["run"]
    assert first["session_id"] == second["session_id"]
    assert "uno" in events.finished("direct_a")["observation"]
    assert "dos" in events.finished("direct_b")["observation"]


def test_a_use_nobody_waits_for_is_stopped_or_never_starts(server, tmp_path, monkeypatch):
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: FakeModel())
    _ok(server, "environment.update", {"direct": True})
    gate = threading.Event()
    original = DirectCaller.invoke

    def slow(self, request):
        if self._run_id == "direct_a" and request.tools:
            gate.wait(10)
        return original(self, request)

    monkeypatch.setattr(DirectCaller, "invoke", slow)
    note = tmp_path / "a.txt"
    note.write_text("uno", encoding="utf-8")
    events = Events(server)
    first = _run(server, "direct_a", "fs.read", {"path": str(note)})["run"]
    events.named("turn.started", first["session_id"])
    _run(server, "direct_b", "fs.read", {"path": str(note)})
    assert _ok(server, "environment.tool.cancel", {"run_id": "direct_b"}) == {"cancelled": "queued"}
    queued = events.finished("direct_b")
    assert queued["ok"] is False and queued["error"]["code"] == "CANCELLED"
    assert _ok(server, "environment.tool.cancel", {"run_id": "direct_a"}) == {
        "cancelled": "running"
    }
    gate.set()
    stopped = events.finished("direct_a")
    assert stopped["ok"] is False and stopped["error"]["code"] == "CANCELLED"
    assert _ok(server, "environment.tool.cancel", {"run_id": "direct_x"}) == {"cancelled": None}


def test_the_host_hears_when_nobody_waits_any_more(server, services, tmp_path):
    _declare(server, PC)
    sid = _presencia(server, services, tmp_path)
    turn = _live_turn(server, sid)
    args = {"environment": "PC de casa", "tool": "shell.exec", "arguments": {"command": "dir"}}
    worker, outcome = _use(server, turn, args, _ctx(sid, tmp_path))
    asked = _requested(server, sid)
    turn.cancel_requested.set()
    worker.join(timeout=5)
    assert outcome["result"].error.code.value == "CANCELLED"
    events = Events(server)
    gone = events.named("channel.cancelled", sid)["payload"]
    assert gone["request_id"] == asked["request_id"] and gone["reason"] == "cancelled"
    assert gone["binding_id"] == "environment"


def _wait_idle(server, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while server.has_active_turns() and time.time() < deadline:
        time.sleep(0.02)


# -- its model ----------------------------------------------------------------------


def _request(*tools: ToolSchema, messages=()) -> ModelRequest:
    return ModelRequest(model="x", messages=tuple(messages), tools=tuple(tools))


def _schema(name: str, arguments_type: str = "object") -> ToolSchema:
    return ToolSchema(
        name=name,
        description="",
        parameters={"type": "object", "properties": {"arguments": {"type": arguments_type}}},
    )


def test_its_model_asks_for_the_one_call_and_ends_with_what_came_of_it():
    caller = DirectCaller(
        {"run_id": "r1", "tool": "fs.read", "arguments": {"path": "a"}}, None, "s"
    )
    first = caller.invoke(_request(_schema("fs.read")))
    [call] = first.tool_calls
    assert call.name == "fs.read" and call.arguments == {"path": "a"} and call.id == "r1-1"
    caller.ended(SimpleNamespace(tool_call_id="r1-1", ok=True, images=()))
    done = caller.invoke(
        _request(
            _schema("fs.read"),
            messages=[ChatMessage(role="tool", content="contenido", tool_call_id="r1-1")],
        )
    )
    assert done.tool_calls == () and done.content == "✓ fs.read"
    assert caller.observation == "contenido" and caller.result.ok is True
    assert caller.capabilities().max_context_tokens == 1_000_000  # no model here


def test_outside_the_list_it_goes_through_the_door_as_its_schema_takes_it():
    caller = DirectCaller({"run_id": "r", "tool": "desktop.snapshot", "arguments": {}}, None, "s")
    text_door = caller.invoke(_request(_schema("tool.call", "string")))
    assert text_door.tool_calls[0].name == "tool.call"
    assert text_door.tool_calls[0].arguments == {"name": "desktop.snapshot", "arguments": "{}"}
    caller = DirectCaller({"run_id": "r", "tool": "desktop.snapshot", "arguments": {}}, None, "s")
    object_door = caller.invoke(_request(_schema("tool.call", "object")))
    assert object_door.tool_calls[0].arguments == {"name": "desktop.snapshot", "arguments": {}}


def test_a_call_the_loop_did_not_run_is_asked_again_then_given_up():
    caller = DirectCaller({"run_id": "r", "tool": "fs.read", "arguments": {}}, None, "s")
    ids = [caller.invoke(_request(_schema("fs.read"))).tool_calls[0].id for _ in range(3)]
    assert ids == ["r-1", "r-2", "r-3"]
    given_up = caller.invoke(_request(_schema("fs.read")))
    assert given_up.tool_calls == () and given_up.content == "✗ fs.read"


def test_what_is_not_its_own_loop_goes_to_the_real_model():
    main = FakeModel("Resumen")
    caller = DirectCaller({"run_id": "r", "tool": "fs.read", "arguments": {}}, main, "s")
    from rinari.context.settings import destination

    assert destination(caller) is main  # summaries and the window follow the real model
    assert caller.invoke(_request()).content == "Resumen"
    assert caller.capabilities().max_context_tokens == 64_000
    lone = DirectCaller({"run_id": "r", "tool": "fs.read", "arguments": {}}, None, "s")
    with pytest.raises(RuntimeError):
        lone.invoke(_request())


# -- 2026-12 tool review, 2: why it is not offered ------------------------------------


def test_the_turn_knows_which_condition_failed(server, services, tmp_path):
    from rinari.tools.native import environment

    sid = _presencia(server, services, tmp_path)
    record = services.sessions.show(sid)
    refusal = server.turns.direct.refusal
    assert refusal(_live_turn(server, sid), record) == environment.NO_COMPUTER
    _declare(server, LAPTOP)
    assert refusal(_live_turn(server, sid), record) == environment.NO_COMPUTER
    _declare(server, PC, LAPTOP)
    assert refusal(_live_turn(server, sid), record) is None
    other = _ok(server, "session.create", {"cwd": str(tmp_path), "chat": True})["session"]["id"]
    assert (
        refusal(_live_turn(server, other), services.sessions.show(other))
        == environment.NOT_PRESENCE
    )
    errand = _live_turn(server, sid, origin={"kind": "environment", "errand_id": "e1"})
    assert refusal(errand, record) == environment.IN_ERRAND
    remote = _live_turn(server, sid, remote_target={"id": "box", "revision": 1})
    assert refusal(remote, record) == environment.REMOTE_TARGET


def test_the_prepared_turn_hands_its_tools_the_reason(server, services, tmp_path):
    other = _ok(server, "session.create", {"cwd": str(tmp_path), "chat": True})["session"]["id"]
    session = server.turns._prepare_session(
        _live_turn(server, other), services.sessions.show(other), None
    )
    try:
        tool_ctx = session.context.tool_ctx
        assert tool_ctx.direct_host is None and tool_ctx.direct_refusal == "not_presence"
    finally:
        session.end()
    _declare(server, PC)
    sid = _presencia(server, services, tmp_path)
    session = server.turns._prepare_session(
        _live_turn(server, sid), services.sessions.show(sid), None
    )
    try:
        tool_ctx = session.context.tool_ctx
        assert tool_ctx.direct_host is not None and tool_ctx.direct_refusal == ""
    finally:
        session.end()


@pytest.mark.parametrize(
    ("refusal", "says"),
    [
        ("not_presence", "only for Presencia's own conversation"),
        ("in_errand", "does an errand for another environment"),
        ("no_computer", "No computer of the owner lets you use it directly now"),
    ],
)
@pytest.mark.parametrize("errands", [True, False])
def test_the_tool_says_the_reason_and_offers_errands_only_where_they_exist(refusal, says, errands):
    from rinari.tools.catalog import builtin_catalog

    ctx = SimpleNamespace(
        direct_host=None,
        direct_refusal=refusal,
        errand_host=(lambda *a: None) if errands else None,
    )
    result = builtin_catalog().get("environment.use").handler({}, ctx)
    assert result.ok is False and result.error.code.value == "UNSUPPORTED"
    assert says in result.error.message
    assert ("environment.errand" in result.error.message) is errands


def test_capability_search_gives_the_same_reason(tmp_path):
    from rinari.capability_search import capability_search_tool
    from rinari.tools.catalog import builtin_catalog

    registry = builtin_catalog()
    search = capability_search_tool(registry)
    ctx = SimpleNamespace(direct_host=None, direct_refusal="not_presence", errand_host=None)
    found = search.handler({"query": "environment.use"}, ctx).data["results"]
    row = next(item for item in found if item["name"] == "environment.use")
    assert row["available"] is False
    assert "only for Presencia's own conversation" in row["reason"]
    assert "no environment service" not in row["reason"]
    found = search.handler({"query": "environment.errand"}, ctx).data["results"]
    errand = next(item for item in found if item["name"] == "environment.errand")
    assert errand["available"] is False and "linked to the owner's other" in errand["reason"]


def test_a_direct_use_acts_on_what_the_one_before_looked_at(server, monkeypatch):
    """Each tool she runs here is a turn: the click comes in the turn after the look."""
    clock = [1000.0]
    monkeypatch.setattr(turns_module.time, "monotonic", lambda: clock[0])
    record = SimpleNamespace(id="ses_pc", brief={"direct": True})
    first = server.turns._direct_hands(record)
    assert first.look is None
    seen = object()
    first.look, first.paused, first.waits = seen, True, 2
    clock[0] += 5
    second = server.turns._direct_hands(record)
    # The look goes on; the owner's touch and the waits belong to the turn that saw them.
    assert second.look is seen and second.paused is False and second.waits == 0
    # Another conversation and a turn that is not a direct use start with nothing.
    assert (
        server.turns._direct_hands(SimpleNamespace(id="ses_otra", brief={"direct": True})).look
        is None
    )
    assert server.turns._direct_hands(SimpleNamespace(id="ses_pc", brief={})) is None
    # Long after, the screen is looked at again.
    clock[0] += turns_module.DIRECT_LOOK_S + 1
    assert server.turns._direct_hands(record).look is None


def test_the_desktop_of_a_direct_use_carries_its_hands(server, services, tmp_path, monkeypatch):
    server.turns.desktop_backend = SimpleNamespace()
    record = SimpleNamespace(id="ses_pc", brief={"direct": True}, lineage_kind="errand")
    turn = SimpleNamespace(remote_target=None, channel=None)
    host = server.turns._desktop_host(turn, record)
    host.hands.look = seen = object()
    assert server.turns._desktop_host(turn, record).hands.look is seen
    chat = SimpleNamespace(id="ses_chat", brief=None, lineage_kind=None)
    assert server.turns._desktop_host(turn, chat).hands is None
