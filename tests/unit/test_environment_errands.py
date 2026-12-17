"""Plan «Entornos», E6a: errands between environments (D16-D20)."""

from __future__ import annotations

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
from rinari.engine_protocol import turns as turns_module
from rinari.engine_protocol.errands import MAX_CHAIN, ErrandStore, clean_report
from rinari.engine_protocol.server import EngineServer
from rinari.models.types import ModelRequest, ModelResponse, ProviderCapabilities, StopReason
from rinari.skills.service import quotes_owner


class FakeModel:
    def __init__(self, scripted: list[ModelResponse]) -> None:
        self.scripted = scripted
        self.requests: list[ModelRequest] = []

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return self.scripted.pop(0)


def _answers(*texts: str) -> FakeModel:
    return FakeModel([ModelResponse(content=t, stop_reason=StopReason.END_TURN) for t in texts])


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


def _chat(server, tmp_path) -> str:
    return _ok(server, "session.create", {"cwd": str(tmp_path), "chat": True})["session"]["id"]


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

    def done(self, session_id: str) -> dict:
        return self.until(
            lambda e: (
                e.get("event") in {"turn.completed", "turn.failed"}
                and e["payload"].get("session_id") == session_id
            )
        )


def _idle(server, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while server.has_active_turns() and time.time() < deadline:
        time.sleep(0.02)


PC = {"id": "env_pc", "name": "PC de casa", "online": True}
OFF = {"id": "env_off", "name": "Portátil", "online": False}


def _declare(server, *environments) -> None:
    _ok(
        server,
        "host.declare",
        {"kind": "gateway", "channels": ["telegram"], "environments": list(environments)},
    )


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


def _ctx(sid, call="call_1"):
    return SimpleNamespace(tool_call_id=call, deadline_at=None, cancellation=None, session_id=sid)


def _ask(server, turn, args, call="call_1"):
    """Run environment.errand on a worker, as the tool runtime would."""
    outcome: dict = {}
    worker = threading.Thread(
        target=lambda: outcome.setdefault(
            "result", server.turns.errands.request(turn, args, _ctx(turn.session_id, call))
        ),
        daemon=True,
    )
    worker.start()
    return worker, outcome


def _requested(server, sid, timeout=10.0) -> dict:
    """The host's view: the event names the call, `channel.pending` has it whole."""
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


# -- the host declares where errands can go ------------------------------------------


def test_the_host_declares_the_other_environments_and_bad_shapes_are_refused(server):
    _declare(server, PC, OFF)
    host = _ok(server, "host.get")["host"]
    assert host["environments"] == [PC, OFF]
    assert server.turns.host.environment("pc DE casa")["id"] == "env_pc"
    assert server.turns.host.environment("env_off")["name"] == "Portátil"
    for bad in (
        [{"id": "x", "name": "X"}],
        [{"id": "x", "name": "X", "online": True, "url": "h"}],
        [PC, {**PC, "name": "Otra"}],
        "PC",
    ):
        response = _call(server, "host.declare", {"kind": "desktop", "environments": bad})
        assert response["ok"] is False and response["error"]["code"] == "INVALID_PARAMS"


def test_the_tool_is_on_demand_announced_with_the_environments_and_denied_where_it_must_be(
    services, server
):
    from rinari.tools.catalog import builtin_catalog
    from rinari.tools.runtime import PEER_ORIGIN_DENIED_TOOLS

    tool = builtin_catalog().get("environment.errand")
    assert tool.always_loaded is False
    assert "environment.errand" in PEER_ORIGIN_DENIED_TOOLS
    asking = SimpleNamespace(channel_host=None, owner_host=None, errand_host=lambda *a: None)
    assert agent_runtime._host_tools(services, asking) == ("environment.errand",)
    assert agent_runtime._environments_fact(services) is None
    _declare(server, PC, OFF)
    fact = agent_runtime._environments_fact(services)
    assert "PC de casa (online)" in fact and "Portátil (offline)" in fact
    assert "environment.errand" in fact
    from rinari.policy.engine import PermissionProfile, PolicyAction, PolicyEngine, SessionScope

    policy = PolicyEngine()

    def decided(profile):
        scope = SessionScope(kind="CHAT", root=None, cwd=Path.cwd(), profile=profile)
        return policy.decide("environment.errand", scope).action

    assert decided(PermissionProfile.WORKSPACE) is PolicyAction.ALLOW
    assert decided(PermissionProfile.READ_ONLY) is PolicyAction.DENY


# -- asking --------------------------------------------------------------------------


def test_an_errand_says_why_it_cannot_go(server, tmp_path):
    sid = _chat(server, tmp_path)
    turn = _live_turn(server, sid)
    nowhere = server.turns.errands.request(
        turn, {"environment": "PC", "instruction": "x" * 20}, _ctx(sid)
    )
    assert nowhere.error.code.value == "UNSUPPORTED"
    _declare(server, PC, OFF)
    unknown = server.turns.errands.request(
        turn, {"environment": "Oficina", "instruction": "busca el informe"}, _ctx(sid)
    )
    assert unknown.error.code.value == "NOT_FOUND" and "«PC de casa»" in unknown.error.message
    tired = _live_turn(server, sid, errand_chain=MAX_CHAIN)
    cut = server.turns.errands.request(
        tired, {"environment": "PC de casa", "instruction": "busca el informe"}, _ctx(sid)
    )
    assert cut.error.code.value == "POLICY_DENIED" and str(MAX_CHAIN) in cut.error.message
    errand_turn = _live_turn(server, sid, origin={"kind": "environment", "errand_id": "e1"})
    hop = server.turns.errands.request(
        errand_turn, {"environment": "PC de casa", "instruction": "busca el informe"}, _ctx(sid)
    )
    assert hop.error.code.value == "POLICY_DENIED" and "cannot send another" in hop.error.message
    assert server.turns.errands.announce(errand_turn) == []
    assert _ok(server, "environment.errand.list", {})["errands"] == []


def test_an_errand_goes_to_the_host_with_the_owners_words_and_returns_at_once(server, tmp_path):
    _declare(server, PC)
    sid = _chat(server, tmp_path)
    turn = _live_turn(
        server, sid, via={"window": "telegram"}, owner_text="Búscame el informe en la PC"
    )
    worker, outcome = _ask(
        server, turn, {"environment": "pc de casa", "instruction": "Find the report in Documents"}
    )
    asked = _requested(server, sid)
    assert asked["binding_id"] == "environment" and asked["tool"] == "environment.errand"
    arguments = asked["arguments"]
    assert arguments["environment"] == {"id": "env_pc", "name": "PC de casa"}
    assert arguments["instruction"] == "Find the report in Documents"
    assert arguments["owner_message"] == "Búscame el informe en la PC"
    assert arguments["via"] == {"window": "telegram"}
    assert arguments["from"]["session_id"] == sid and arguments["from"]["environment"]["id"]
    errand_id = arguments["errand_id"]
    _resolve(server, asked, {"ok": True, "data": {"session_id": "ses_there"}})
    worker.join(timeout=5)
    result = outcome["result"]
    assert result.ok and result.data["state"] == "sent" and result.data["errand_id"] == errand_id
    [listed] = _ok(server, "environment.errand.list", {})["errands"]
    assert listed["state"] == "running" and listed["target_session_id"] == "ses_there"
    assert "owner_message" not in listed and "via" not in listed  # the protocol does not show them


def test_an_errand_the_host_refuses_fails_and_wakes_nothing(server, tmp_path):
    _declare(server, PC)
    sid = _chat(server, tmp_path)
    turn = _live_turn(server, sid)
    worker, outcome = _ask(
        server, turn, {"environment": "PC de casa", "instruction": "do it there"}
    )
    asked = _requested(server, sid)
    _resolve(
        server,
        asked,
        {"ok": False, "error": {"code": "NETWORK_ERROR", "message": "PC de casa went offline"}},
    )
    worker.join(timeout=5)
    assert outcome["result"].error.message == "PC de casa went offline"
    [errand] = _ok(server, "environment.errand.list", {"open": False})["errands"]
    assert errand["state"] == "failed" and errand["reported"] is True


def test_an_errand_to_an_environment_that_is_off_waits_with_the_host(server, tmp_path):
    _declare(server, PC, OFF)
    sid = _chat(server, tmp_path)
    turn = _live_turn(server, sid)
    worker, outcome = _ask(
        server, turn, {"environment": "Portátil", "instruction": "busca el informe"}
    )
    asked = _requested(server, sid)
    # The host is asked to keep it until that environment connects.
    assert asked["arguments"]["queue"] is True
    assert asked["arguments"]["environment"] == {"id": "env_off", "name": "Portátil"}
    _resolve(server, asked, {"ok": True, "data": {"queued": True}})
    worker.join(timeout=5)
    result = outcome["result"]
    assert result.ok and result.data["state"] == "queued"
    assert "«Portátil» is not connected now" in result.data["note"]
    [listed] = _ok(server, "environment.errand.list", {})["errands"]
    assert listed["state"] == "requested"
    # When it ran there, its report wakes the conversation as any other.
    _ok(
        server,
        "environment.errand.report",
        {"errand_id": listed["errand_id"], "state": "done", "report": {"text": "Listo"}},
    )
    [ended] = _ok(server, "environment.errand.list", {"open": False})["errands"]
    assert ended["state"] == "done"


def test_a_host_that_cannot_keep_it_refuses_as_before(server, tmp_path):
    _declare(server, PC, OFF)
    sid = _chat(server, tmp_path)
    turn = _live_turn(server, sid)
    worker, outcome = _ask(
        server, turn, {"environment": "Portátil", "instruction": "busca el informe"}
    )
    asked = _requested(server, sid)
    _resolve(
        server,
        asked,
        {
            "ok": False,
            "error": {"code": "NETWORK_ERROR", "message": "Portátil is not connected now"},
        },
    )
    worker.join(timeout=5)
    assert outcome["result"].error.message == "Portátil is not connected now"
    [errand] = _ok(server, "environment.errand.list", {"open": False})["errands"]
    assert errand["state"] == "failed"


def test_an_online_environment_is_never_asked_to_queue(server, tmp_path):
    _declare(server, PC)
    sid = _chat(server, tmp_path)
    turn = _live_turn(server, sid)
    worker, outcome = _ask(server, turn, {"environment": "PC de casa", "instruction": "do it"})
    asked = _requested(server, sid)
    assert "queue" not in asked["arguments"]
    # A host that answers «queued» for an online one is not taken for it.
    _resolve(server, asked, {"ok": True, "data": {"queued": True}})
    worker.join(timeout=5)
    assert outcome["result"].data["state"] == "sent"


# -- doing ---------------------------------------------------------------------------


def _start(server, errand_id, *, session="ses_asks", instruction="Find the report", **extra):
    return _ok(
        server,
        "environment.errand.start",
        {
            "errand_id": errand_id,
            "from": {
                "environment": {"id": "env_srv", "name": "Servidor"},
                "session_id": session,
                "title": "Informe del mes",
            },
            "instruction": instruction,
            **extra,
        },
    )


def test_the_environment_asked_does_it_in_one_conversation_per_asking_one(
    server, services, monkeypatch
):
    fake = _answers("Found it: C:/Docs/informe.pdf", "Second one done")
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: fake)
    events = Events(server)
    started = _start(
        server,
        "err_1",
        owner_message="búscame el informe",
        reply={"channel": "telegram", "chat": "c-9"},
        via={"window": "telegram"},
    )
    assert started["created"] is True
    sid = started["errand"]["session_id"]
    record = services.sessions.show(sid)
    assert record.lineage_kind == "errand" and record.title == "Informe del mes"
    assert record.brief["environment_name"] == "Servidor"
    turn_started = events.named("turn.started", sid)["payload"]
    origin = turn_started["origin"]
    assert origin["kind"] == "environment" and origin["owner_message"] == "búscame el informe"
    assert origin["reply"] == {"channel": "telegram", "chat": "c-9"}
    assert turn_started["message"] == "Find the report"  # the chat shows the instruction
    finished = events.named("environment.errand.finished")["payload"]["errand"]
    assert finished["errand_id"] == "err_1" and finished["state"] == "done"
    assert finished["report"]["text"] == "Found it: C:/Docs/informe.pdf"
    assert finished["source"] == {
        "environment": {"id": "env_srv", "name": "Servidor"},
        "session_id": "ses_asks",
    }
    said = "\n".join(str(m.content or "") for m in fake.requests[0].messages)
    assert "Errand from «Servidor»" in said and "búscame el informe" in said
    # The same errand twice is one; the next one reuses the conversation.
    assert _start(server, "err_1")["created"] is False
    _idle(server)
    again = _start(server, "err_2", instruction="Now the second one")
    assert again["errand"]["session_id"] == sid
    events.until(
        lambda e: (
            e.get("event") == "environment.errand.finished"
            and e["payload"]["errand"]["errand_id"] == "err_2"
        )
    )
    got = _ok(server, "environment.errand.get", {"errand_id": "err_2"})["errand"]
    assert got["direction"] == "in" and got["state"] == "done"
    assert _ok(server, "environment.errand.get", {"errand_id": "nope"})["errand"] is None


def test_an_errand_that_comes_while_another_works_waits_its_turn(server, monkeypatch):
    release = threading.Event()

    class Slow(FakeModel):
        def invoke(self, request):
            release.wait(10)
            return super().invoke(request)

    fake = Slow([ModelResponse(content=t, stop_reason=StopReason.END_TURN) for t in ("1", "2")])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: fake)
    events = Events(server)
    first = _start(server, "err_a")
    events.named("turn.started", first["errand"]["session_id"])
    second = _start(server, "err_b")
    assert second["errand"]["state"] == "queued"
    assert second["errand"]["session_id"] == first["errand"]["session_id"]
    release.set()
    for errand_id in ("err_a", "err_b"):
        events.until(
            lambda e, i=errand_id: (
                e.get("event") == "environment.errand.finished"
                and e["payload"]["errand"]["errand_id"] == i
            )
        )


def test_a_deleted_errand_conversation_is_made_again(server, services, monkeypatch):
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: _answers("ok", "ok"))
    events = Events(server)
    first = _start(server, "err_x")["errand"]["session_id"]
    events.until(lambda e: e.get("event") == "environment.errand.finished")
    _idle(server)
    _ok(server, "session.close", {"ref": first})
    second = _start(server, "err_y")["errand"]["session_id"]
    assert second != first


def test_an_errand_turn_delivers_to_the_chat_that_asked(server, tmp_path):
    _ok(server, "host.declare", {"kind": "gateway", "channels": ["telegram"]})
    sid = _chat(server, tmp_path)
    turn = _live_turn(
        server,
        sid,
        origin={
            "kind": "environment",
            "errand_id": "e",
            "reply": {"channel": "telegram", "chat": "c-9"},
        },
    )
    worker = threading.Thread(
        target=lambda: server.turns.deliver_to_owner(turn, {"text": "aquí está"}, _ctx(sid)),
        daemon=True,
    )
    worker.start()
    asked = _requested(server, sid)
    assert asked["arguments"]["reply_to"] == {"channel": "telegram", "chat": "c-9"}
    _ok(
        server,
        "channel.resolve",
        {
            "request_id": asked["request_id"],
            "binding_id": "owner",
            "result": {"ok": True, "data": {"delivered": True}},
        },
    )
    worker.join(timeout=5)


def test_what_was_open_when_the_engine_stopped_is_interrupted(server, services):
    store = ErrandStore(services.ctx.db)
    store.in_insert(
        {
            "errand_id": "err_dead",
            "source_environment_id": "env_srv",
            "source_environment_name": "Servidor",
            "source_session_id": "ses_asks",
            "session_id": "ses_here",
        }
    )
    server.turns.errands.recover()
    errand = _ok(server, "environment.errand.get", {"errand_id": "err_dead"})["errand"]
    assert errand["state"] == "interrupted" and "restarted" in errand["report"]["error"]


# -- the report comes back ------------------------------------------------------------


def _sent(server, sid, turn, call="call_1"):
    worker, outcome = _ask(
        server, turn, {"environment": "PC de casa", "instruction": "Find it there"}, call
    )
    asked = _requested(server, sid)
    _resolve(server, asked, {"ok": True, "data": {"session_id": "ses_there"}})
    worker.join(timeout=5)
    with server.turns._lock:
        server.turns._turns.pop(turn.turn_id, None)
    turn.done.set()
    return outcome["result"].data["errand_id"]


def test_the_report_wakes_the_conversation_in_the_window_that_asked(server, tmp_path, monkeypatch):
    fake = _answers("Tu informe está en la PC.")
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda s, r: fake)
    _declare(server, PC)
    sid = _chat(server, tmp_path)
    turn = _live_turn(server, sid, via={"window": "telegram"}, errand_chain=2)
    errand_id = _sent(server, sid, turn)
    events = Events(server)
    reported = _ok(
        server,
        "environment.errand.report",
        {
            "errand_id": errand_id,
            "state": "done",
            "report": {
                "text": "Found C:/Docs/informe.pdf",
                "files": ["C:/Docs/informe.pdf"],
                "x": 1,
            },
        },
    )
    assert reported == {"status": "recorded"}
    woke = events.named("turn.started", sid)["payload"]
    assert woke["origin"]["source"] == "errand_report" and woke["origin"]["errand_chain"] == 3
    assert woke["origin"]["errands"] == [errand_id]
    assert woke["origin"]["environments"] == {errand_id: "PC de casa"}
    # The window lists the files it changed there (D20).
    assert woke["origin"]["report_files"] == {errand_id: ["C:/Docs/informe.pdf"]}
    assert woke["via"] == {"window": "telegram"} and woke["message"] == "«PC de casa»"
    events.done(sid)
    said = "\n".join(str(m.content or "") for m in fake.requests[0].messages)
    assert "Found C:/Docs/informe.pdf" in said and "Files there: C:/Docs/informe.pdf" in said
    errand = _ok(server, "environment.errand.get", {"errand_id": errand_id})["errand"]
    assert errand["state"] == "done" and errand["reported"] is True
    again = _ok(server, "environment.errand.report", {"errand_id": errand_id, "state": "failed"})
    assert again == {"status": "already"}
    unknown = _ok(server, "environment.errand.report", {"errand_id": "nope", "state": "done"})
    assert unknown == {"status": "unknown"}


def test_a_report_that_arrives_while_the_conversation_works_joins_its_turn(server, tmp_path):
    _declare(server, PC)
    sid = _chat(server, tmp_path)
    errand_id = _sent(server, sid, _live_turn(server, sid))
    busy = _live_turn(server, sid)
    _ok(
        server,
        "environment.errand.report",
        {"errand_id": errand_id, "state": "failed", "report": {"error": "no file"}},
    )
    assert len(busy.steering) == 1
    steered = busy.steering[0]
    assert steered.origin["source"] == "errand_report" and steered.origin["errands"] == [errand_id]
    assert "no file" in steered.content
    # Not read yet: it stays pending until the turn reads it.
    assert (
        _ok(server, "environment.errand.get", {"errand_id": errand_id})["errand"]["reported"]
        is False
    )
    server.turns.errands.reports_read(sid, [errand_id])
    assert (
        _ok(server, "environment.errand.get", {"errand_id": errand_id})["errand"]["reported"]
        is True
    )


def test_a_report_read_mid_turn_says_which_errands_it_was():
    """steer.applied carries the errands, so the Engine marks them read (E6a)."""
    from types import SimpleNamespace

    from rinari.models.types import ChatMessage
    from rinari.runtime.agent import AgentLoop

    seen: list[tuple[str, dict]] = []
    loop = AgentLoop.__new__(AgentLoop)
    loop._activity_sink = lambda name, payload: seen.append((name, payload))
    message = ChatMessage(
        role="user",
        content="[report]",
        display_content="«PC de casa»",
        origin={
            "kind": "user",
            "steer_id": "st-1",
            "source": "errand_report",
            "errands": ["err-1"],
            "reports": {"err-1": "Está en D:/Informes"},
            "environments": {"err-1": "PC de casa"},
            "report_files": {"err-1": ["D:/Informes/octubre.pdf"]},
        },
    )
    loop._append_steering(SimpleNamespace(history=[]), [message])
    name, payload = seen[0]
    assert name == "steer.applied" and payload["source"] == "errand_report"
    assert payload["errands"] == ["err-1"]
    assert payload["reports"] == {"err-1": "Está en D:/Informes"}
    assert payload["environments"] == {"err-1": "PC de casa"}
    assert payload["report_files"] == {"err-1": ["D:/Informes/octubre.pdf"]}


def test_the_owner_writing_resets_the_chain_and_gives_the_errand_their_words(server, tmp_path):
    sid = _chat(server, tmp_path)
    turn = _live_turn(server, sid, errand_chain=5, owner_text="")
    server.turns.steer(sid, "y luego mándamelo a Telegram")
    assert turn.errand_chain == 0 and turn.owner_text == "y luego mándamelo a Telegram"
    server.turns.steer(sid, "[report]", source="errand_report", prefix="")
    assert turn.owner_text == "y luego mándamelo a Telegram"


# -- the owner's words (D17) -----------------------------------------------------------


def test_what_needs_the_owners_words_reads_their_message_not_the_instruction():
    assert quotes_owner("Guárdalo como skill: resumir facturas", "resumir facturas")
    assert not quotes_owner("", "resumir facturas del mes")
    assert not quotes_owner("Guárdalo como skill", "corto")
    owner = turns_module._errand_owner_text
    assert owner({"kind": "environment", "owner_message": "hazlo"}) == "hazlo"
    assert owner({"kind": "user", "owner_message": "hazlo"}) == ""
    assert turns_module._origin_kind({"kind": "environment"}) == "environment"


def test_a_report_is_bounded():
    report = clean_report(
        {"text": "x" * 20000, "files": ["a", 3, "b" * 2000], "error": " boom ", "evil": True}
    )
    assert len(report["text"]) == 8000 and report["files"] == ["a"]
    assert report["error"] == "boom" and "evil" not in report and report["summary"]
