"""Plan «Entornos», E1: where an Engine lives, who hosts it, and what windows need."""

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
from rinari.engine_protocol.environments import (
    PRIVATE_KEY_SECRET,
    HostState,
    parse_via,
    place_hint,
    with_via,
)
from rinari.engine_protocol.errors import EngineProtocolError
from rinari.engine_protocol.server import EngineServer
from rinari.models.types import ModelRequest, ModelResponse, ProviderCapabilities, StopReason
from rinari.policy.approvals import ApprovalRequest


class FakeModel:
    def __init__(self, scripted: list[ModelResponse]) -> None:
        self.scripted = scripted
        self.requests: list[ModelRequest] = []

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(streaming=False, tool_calls=True, structured_output=True)

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return self.scripted.pop(0)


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


def _events(server, name, session_id=None, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        for evt in server.drain_events():
            payload = evt.get("payload", {})
            if evt.get("event") == name and (
                session_id is None or payload.get("session_id") == session_id
            ):
                return evt
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {name}")


def _until_done(server, session_id, timeout=30.0) -> list[dict]:
    seen: list[dict] = []
    deadline = time.time() + timeout
    while time.time() < deadline:
        for evt in server.drain_events():
            if evt.get("payload", {}).get("session_id") != session_id:
                continue
            seen.append(evt)
            if evt.get("event") in {"turn.completed", "turn.failed", "turn.cancelled"}:
                return seen
        time.sleep(0.02)
    return seen


# -- identity -------------------------------------------------------------------------


def test_the_hello_names_the_environment_by_its_random_id_not_its_path(server, services):
    greeting = server.hello()
    environment = greeting["environment"]
    home = services.ctx.home
    assert environment["id"] == (home / "home-id").read_text(encoding="utf-8").strip()
    # home_id stays the digest of the path; two servers with the same path share it.
    assert environment["id"] != greeting["home_id"]
    assert environment["public_key"].startswith("x25519:")
    assert environment["name"] and environment["name_set"] is False
    # The private half is a secret of this environment, never in the hello or the file.
    assert services.credentials.exists(f"file://{PRIVATE_KEY_SECRET}")
    stored = (home / "environment.json").read_text(encoding="utf-8")
    # The file points at the secret; the private half itself is not in it.
    assert services.credentials.resolve(f"file://{PRIVATE_KEY_SECRET}") not in stored
    assert json.loads(stored)["key_ref"] == f"file://{PRIVATE_KEY_SECRET}"
    # The same key on every greeting.
    assert server.hello()["environment"]["public_key"] == environment["public_key"]
    assert greeting["capabilities"]["environment_identity_v1"] is True


def test_the_public_key_matches_the_private_half_kept_as_a_secret(server, services):
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    public = server.hello()["environment"]["public_key"].removeprefix("x25519:")
    private = base64.b64decode(services.credentials.resolve(f"file://{PRIVATE_KEY_SECRET}"))
    derived = (
        X25519PrivateKey.from_private_bytes(private)
        .public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    assert base64.urlsafe_b64encode(derived).decode().rstrip("=") == public


def test_a_copied_data_folder_gets_a_new_key_pair_and_keeps_its_id(server, services):
    """environment.json travels with a copied folder; the private half does not."""
    first = server.hello()["environment"]
    # The copy lands on a machine whose credential store never held the key.
    assert services.credentials.delete(f"file://{PRIVATE_KEY_SECRET}")
    again = server.hello()["environment"]
    assert again["id"] == first["id"]
    assert again["public_key"] and again["public_key"] != first["public_key"]
    assert services.credentials.exists(f"file://{PRIVATE_KEY_SECRET}")
    # From then on the new pair is stable.
    assert server.hello()["environment"]["public_key"] == again["public_key"]


def test_renewing_gives_a_new_id_and_key_and_keeps_name_and_secrets(server, services):
    """D1: the Gateway saw this id from two machines; the copy renews itself."""
    _ok(server, "environment.update", {"name": "PC de casa"})
    _events(server, "environment.changed")  # the rename's own notice
    services.credentials.store_secret("providers/openai", "sk-test-kept")
    before = server.hello()["environment"]

    renewed = _ok(server, "environment.renew")["environment"]
    assert renewed["id"] != before["id"]
    assert renewed["public_key"] and renewed["public_key"] != before["public_key"]
    assert renewed["name"] == "PC de casa" and renewed["name_set"] is True
    assert _events(server, "environment.changed")["payload"]["environment"]["id"] == renewed["id"]
    assert server.hello()["environment"] == renewed
    home = services.ctx.home
    assert (home / "home-id").read_text(encoding="utf-8").strip() == renewed["id"]
    assert before["id"] in (home / "home-id.previous").read_text(encoding="utf-8").split()
    # Secrets saved before stay resolvable.
    assert services.credentials.resolve("file://providers/openai") == "sk-test-kept"
    assert server.hello()["capabilities"]["environment_renew_v1"] is True


def test_the_os_store_keeps_reading_secrets_saved_under_the_old_id(tmp_path):
    from rinari.application.credentials import CredentialStore
    from rinari.shared.paths import HomeLayout, renew_home_identifier

    class Vault:
        def __init__(self):
            self.entries = {}

        def get_password(self, service, key):
            return self.entries.get((service, key))

        def set_password(self, service, key, value):
            self.entries[(service, key)] = value

        def delete_password(self, service, key):
            if (service, key) not in self.entries:
                raise KeyError(key)
            del self.entries[(service, key)]

    vault = Vault()
    layout = HomeLayout(tmp_path / "home")
    first = CredentialStore(layout, keyring_backend=vault)
    old_scope = first.scope
    ref = first.store_secret("providers/openai", "sk-under-old-id")
    assert ref.startswith("keyring://")

    _old, new_scope = renew_home_identifier(layout.root)
    first.rescope(new_scope, (old_scope,))
    after = CredentialStore(layout, keyring_backend=vault)
    for store in (first, after):
        assert store.scope == new_scope
        assert store.resolve(ref) == "sk-under-old-id"
        assert store.exists(ref)
    # New writes land under the new id; deleting clears every copy.
    after.store_secret("providers/openai", "sk-new")
    stored = vault.get_password(f"rinari/{new_scope}/providers/openai", "providers/openai")
    assert stored == "sk-new"
    assert after.resolve(ref) == "sk-new"
    assert after.delete(ref)
    assert not after.exists(ref)
    assert not any(key == "providers/openai" for (_service, key) in vault.entries)


def test_an_environment_is_renamed_and_goes_back_to_the_machine_name(server):
    machine = server.hello()["environment"]["name"]
    renamed = _ok(server, "environment.update", {"name": "  PC   de casa "})["environment"]
    assert renamed["name"] == "PC de casa" and renamed["name_set"] is True
    assert _events(server, "environment.changed")["payload"]["environment"]["name"] == "PC de casa"
    assert server.hello()["environment"]["name"] == "PC de casa"
    reset = _ok(server, "environment.update", {"name": None})["environment"]
    assert reset["name"] == machine and reset["name_set"] is False
    assert _call(server, "environment.update", {"name": "   "})["ok"] is False
    assert _call(server, "environment.update", {})["ok"] is False


# -- the host ---------------------------------------------------------------------------


def test_the_host_declares_what_it_has_and_the_engine_keeps_the_last_declaration(server):
    assert _ok(server, "host.get")["host"] is None
    declared = _ok(
        server,
        "host.declare",
        {
            "kind": "desktop",
            "server": {"name": "Mi servidor", "online": True, "channels": ["telegram"]},
            "browser": True,
        },
    )
    assert declared["host"] == {
        "kind": "desktop",
        "name": None,
        "channels": [],
        "server": {"name": "Mi servidor", "online": True, "channels": ["telegram"]},
        "browser": True,
        "environments": [],
    }
    assert declared["environment"]["id"]
    assert declared["delivery"]["available"] is True
    _ok(server, "host.declare", {"kind": "desktop", "server": None})
    got = _ok(server, "host.get")
    assert got["host"]["server"] is None
    assert got["delivery"] == {"available": False, "channels": [], "reason": "no_server"}
    for bad in (
        {"kind": "phone"},
        {"kind": "desktop", "channels": ["sms"]},
        {"kind": "desktop", "server": {"name": "x"}},
        {"kind": "desktop", "browser": "yes"},
    ):
        assert _call(server, "host.declare", bad)["ok"] is False, bad


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        (None, {"available": False, "channels": [], "reason": "no_server"}),
        ({"kind": "desktop"}, {"available": False, "channels": [], "reason": "no_server"}),
        (
            {"kind": "desktop", "server": {"name": "S", "online": False, "channels": ["discord"]}},
            {
                "available": False,
                "channels": ["discord"],
                "reason": "server_offline",
                "server": "S",
            },
        ),
        (
            {"kind": "desktop", "server": {"name": "S", "online": True}},
            {"available": False, "channels": [], "reason": "no_channels", "server": "S"},
        ),
        (
            {"kind": "gateway", "channels": ["whatsapp", "telegram"]},
            {"available": True, "channels": ["telegram", "whatsapp"]},
        ),
        ({"kind": "gateway"}, {"available": False, "channels": [], "reason": "no_channels"}),
    ],
)
def test_what_the_owner_chat_can_reach_follows_the_host(declared, expected):
    host = HostState()
    if declared is not None:
        host.declare(declared)
    assert host.delivery() == expected


def test_where_a_missing_thing_exists_depends_on_the_host():
    gateway, desktop = HostState(), HostState()
    gateway.declare({"kind": "gateway"})
    desktop.declare({"kind": "desktop"})
    assert "Settings → Dictation" in place_hint(desktop, "speech")
    assert "Settings" in place_hint(None, "speech")
    server_hint = place_hint(gateway, "speech")
    assert "server" in server_hint and "Settings → Dictation" not in server_hint
    assert "Rinari app" in place_hint(gateway, "browser")
    assert place_hint(desktop, "browser") == ""


# -- where a message came from ------------------------------------------------------------


def test_via_is_validated_and_kept_in_the_origin():
    assert parse_via(None) is None
    assert parse_via({"window": "telegram", "device": " phone "}) == {
        "window": "telegram",
        "device": "phone",
    }
    for bad in ({"window": "sms"}, {"window": "web", "extra": 1}, {"window": "web", "device": ""}):
        with pytest.raises(EngineProtocolError):
            parse_via(bad)
    assert with_via(None, None) is None
    assert with_via(None, {"window": "web"}) == {"kind": "user", "via": {"window": "web"}}
    assert with_via({"kind": "user", "command": "learn"}, {"window": "discord"}) == {
        "kind": "user",
        "command": "learn",
        "via": {"window": "discord"},
    }


def test_a_message_says_which_window_it_came_from(server, tmp_path, monkeypatch):
    fake = FakeModel([ModelResponse(content="hola", stop_reason=StopReason.END_TURN)])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    sid = _chat(server, tmp_path)
    _ok(
        server,
        "session.turn.start",
        {"session_id": sid, "message": "hola", "via": {"window": "telegram", "label": "Ana"}},
    )
    seen = _until_done(server, sid)
    started = next(e for e in seen if e["event"] == "turn.started")
    assert started["payload"]["via"] == {"window": "telegram", "label": "Ana"}
    history = _ok(server, "session.history", {"ref": sid})
    owner = next(m for m in history["messages"] if m["role"] == "user")
    assert owner["origin"]["via"] == {"window": "telegram", "label": "Ana"}
    refused = _call(server, "session.turn.start", {"session_id": sid, "message": "x", "via": {}})
    assert refused["ok"] is False


def test_the_model_hears_where_the_owner_writes_from_when_it_changes(server, tmp_path, monkeypatch):
    fake = FakeModel(
        [ModelResponse(content="ok", stop_reason=StopReason.END_TURN) for _ in range(5)]
    )
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    sid = _chat(server, tmp_path)

    def turn(**via) -> list[str]:
        params = {"session_id": sid, "message": "hola", **({"via": via} if via else {})}
        _ok(server, "session.turn.start", params)
        _until_done(server, sid)
        seen = fake.requests[-1].messages
        last_owner = max(i for i, m in enumerate(seen) if m.role == "user" and m.content == "hola")
        return [
            m.content or ""
            for m in seen[last_owner + 1 :]
            if (m.origin or {}).get("source") == "window"
        ]

    # Typed in the app here, as always: nothing to say.
    assert turn() == []
    # From bed, in Telegram: said once, then not again while it stays there.
    (said,) = turn(window="telegram")
    assert "Telegram" in said and "away from this computer" in said
    assert turn(window="telegram") == []
    # Back at the desk, and then from the phone app.
    assert turn() == ["The owner is writing from the Rinari app on this computer again."]
    (phone,) = turn(window="mobile", device="Pixel")
    assert "phone" in phone and "«Pixel»" in phone
    history = _ok(server, "session.history", {"ref": sid})["messages"]
    notes = [m for m in history if (m.get("origin") or {}).get("source") == "window"]
    assert len(notes) == 3  # saved with their turns, so the next request still has them


# -- what windows need to stay in sync -------------------------------------------------------


def test_every_conversation_is_announced_when_it_is_created(server, tmp_path):
    sid = _chat(server, tmp_path)
    created = _events(server, "session.created")
    assert created["payload"]["session"]["id"] == sid


def test_live_events_carry_the_seq_they_were_stored_with(server, tmp_path, monkeypatch):
    fake = FakeModel([ModelResponse(content="hola", stop_reason=StopReason.END_TURN)])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    sid = _chat(server, tmp_path)
    _ok(server, "session.turn.start", {"session_id": sid, "message": "hola"})
    seen = _until_done(server, sid)
    live = {e["event"]: e["payload"]["seq"] for e in seen if "seq" in e["payload"]}
    assert {"turn.started", "turn.completed"} <= set(live)
    stored = _ok(server, "session.events", {"ref": sid})["events"]
    by_seq = {row["seq"]: row["type"] for row in stored}
    for name, seq in live.items():
        assert by_seq[seq] == name


def test_the_list_says_what_runs_and_what_waits_and_pages_by_cursor(server, tmp_path):
    (tmp_path / "a").mkdir()
    first = _chat(server, tmp_path / "a")
    second = _chat(server, tmp_path)
    request = ApprovalRequest(
        capability="shell.exec", description="x", target="pytest", session_id=second
    )
    thread = threading.Thread(target=server.turns._answer_approval, args=(request,), daemon=True)
    thread.start()
    try:
        requested = _events(server, "approval.requested", second)["payload"]
        listed = _ok(server, "session.list", {})
        rows = {row["id"]: row for row in listed["sessions"]}
        assert rows[second]["waiting"] == {"approvals": 1, "questions": 0}
        assert rows[first]["waiting"] == {"approvals": 0, "questions": 0}
        assert rows[second]["running"] is False
        page = _ok(server, "session.list", {"limit": 1})
        assert len(page["sessions"]) == 1 and page["next_cursor"]
        rest = _ok(server, "session.list", {"limit": 1, "cursor": page["next_cursor"]})
        assert {page["sessions"][0]["id"], rest["sessions"][0]["id"]} == {first, second}
        latest = max(row["updated_at"] for row in listed["sessions"])
        assert _ok(server, "session.list", {"changed_since": latest})["sessions"] == []
        assert _call(server, "session.list", {"cursor": "not-a-cursor"})["ok"] is False
    finally:
        _ok(
            server,
            "approval.resolve",
            {"approval_id": requested["approval_id"], "decision": "deny"},
        )
        thread.join(timeout=5)


def test_pending_approvals_are_listed_wait_an_hour_and_the_first_answer_wins(server):
    request = ApprovalRequest(
        capability="shell.exec", description="run", target="pytest", session_id="ses_wait"
    )
    answer: dict = {}
    thread = threading.Thread(
        target=lambda: answer.setdefault("v", server.turns._answer_approval(request)),
        daemon=True,
    )
    thread.start()
    requested = _events(server, "approval.requested", "ses_wait")["payload"]
    assert turns_module.APPROVAL_TIMEOUT_S == 3600.0
    assert requested["expires_at"] > requested["requested_at"]
    pending = _ok(server, "approval.list", {"session_id": "ses_wait"})["approvals"]
    assert [card["approval_id"] for card in pending] == [requested["approval_id"]]
    assert pending[0]["session_id"] == "ses_wait" and pending[0]["target"] == "pytest"
    assert _ok(server, "approval.list", {"session_id": "ses_other"})["approvals"] == []
    first = _ok(
        server,
        "approval.resolve",
        {"approval_id": requested["approval_id"], "decision": "allow_once"},
    )
    thread.join(timeout=5)
    assert first["decision"] == "allow_once" and answer["v"] == "y"
    # A window that answers after it closed learns what was decided, not its own answer.
    late = _ok(
        server, "approval.resolve", {"approval_id": requested["approval_id"], "decision": "deny"}
    )
    assert late == {
        "status": "resolved",
        "approval_id": requested["approval_id"],
        "decision": "allow_once",
        # approval_late_v1: and that its own was not the one that counted.
        "applied": False,
        "reason": "answered",
    }
    assert _ok(server, "approval.list", {})["approvals"] == []


# -- the Gateway patch, inside the Engine -----------------------------------------------------


def test_operation_start_runs_a_command_like_a_desktop_turn(server, tmp_path, monkeypatch):
    fake = FakeModel([ModelResponse(content="ok", stop_reason=StopReason.END_TURN)])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda *_a, **_kw: fake)
    sid = _chat(server, tmp_path)
    _ok(
        server,
        "operation.start",
        {
            "operation_id": "op-review",
            "session_id": sid,
            "message": "/review cambios",
            "command": {"name": "review", "text": "cambios"},
            "via": {"window": "whatsapp"},
        },
    )
    seen = _until_done(server, sid)
    started = next(e for e in seen if e["event"] == "turn.started")
    assert started["payload"]["message"] == "/review cambios"
    assert started["payload"]["origin"]["command"] == "review"
    assert started["payload"]["via"] == {"window": "whatsapp"}
    assert _ok(server, "session.get", {"ref": sid})["session"]["mode"] == "review"


def test_native_chat_tools_come_with_the_binding_that_grants_them():
    from rinari.engine_protocol.channels import validate_channel
    from rinari.tools.native.channel import channel_tools

    binding = validate_channel(
        {"binding_id": "telegram:1", "capabilities": ["channel.reply", "channel.send"]}
    )
    assert binding["capabilities"] == ["channel.reply", "channel.send"]
    with pytest.raises(EngineProtocolError):
        validate_channel({"binding_id": "x", "capabilities": ["channel.other"]})
    names = {tool.name for tool in channel_tools(lambda *a: None, binding["capabilities"])}
    assert "channel.send" in names and "channel.poll" not in names
    assert {"channel.reply", "channel.send_attachment", "channel.delivery_get"} <= names
    # On demand, like every channel tool: the turn's prompt names them.
    assert not any(tool.always_loaded for tool in channel_tools(lambda *a: None, names))


def test_read_only_keeps_only_the_chat_tools_that_change_nothing():
    from rinari.policy.engine import PermissionProfile, PolicyAction, PolicyEngine, SessionScope

    engine = PolicyEngine()
    here = Path.cwd()
    scope = SessionScope(kind="CHAT", root=here, cwd=here, profile=PermissionProfile.READ_ONLY)
    assert engine.decide("channel.info", scope).action is PolicyAction.ALLOW
    refused = engine.decide("channel.send", scope)
    assert refused.action is PolicyAction.DENY and "read-only" in refused.reason
    # G-6: to the owner's own chat changes nothing outside: read-only may deliver.
    assert engine.decide("owner.deliver", scope).action is PolicyAction.ALLOW
    routine = engine.decide("state.write", scope)
    assert routine.action is PolicyAction.DENY and "save routines" in routine.reason
    writes = SessionScope(kind="CHAT", root=here, cwd=here)
    assert engine.decide("channel.poll", writes).action is PolicyAction.ALLOW
    assert engine.decide("owner.deliver", writes).action is PolicyAction.ALLOW


def test_an_mcp_server_marked_as_own_content_does_not_raise_the_guard(services):
    from rinari.policy.engine import CAPABILITY_MCP_READ
    from rinari.tools.runtime import _external_source

    services.mcp.add("notes", "python -m notes", scope="global")
    action = SimpleNamespace(capability=CAPABILITY_MCP_READ, mcp=SimpleNamespace(server="notes"))
    tool = SimpleNamespace(name="mcp.notes.read", manifest={})
    ctx = SimpleNamespace(mcp=services.mcp)
    assert _external_source(action, tool, ctx) == ("mcp:mcp.notes.read", "mcp:notes")
    services.mcp.set_own_content("notes", True)
    assert _external_source(action, tool, ctx) is None
    services.mcp.set_own_content("notes", False)
    assert _external_source(action, tool, ctx) is not None


def test_own_content_is_set_over_the_protocol_and_survives_an_edit(server, services):
    services.mcp.add("notes", "python -m notes", scope="global")
    marked = _ok(server, "mcp.content_trust.set", {"name": "notes", "own_content": True})
    assert marked["server"]["own_content"] is True
    _ok(server, "mcp.update", {"name": "notes", "command": ["python", "-m", "notes", "--x"]})
    assert services.mcp.owns_content("notes") is True
    assert (
        _call(server, "mcp.content_trust.set", {"name": "nope", "own_content": True})["ok"] is False
    )


# -- owner.deliver --------------------------------------------------------------------------


def test_owner_delivery_says_why_it_cannot_go_from_here():
    refusal = turns_module._owner_delivery_refusal
    no_server = refusal({"available": False, "reason": "no_server"}, "desktop", "last")
    assert "not linked" in no_server[1] and "Settings → Environments" in no_server[1]
    offline = refusal(
        {"available": False, "reason": "server_offline", "server": "S", "channels": []},
        "desktop",
        "last",
    )
    assert offline[0].value == "NETWORK_ERROR" and "cannot be reached" in offline[1]
    none = refusal({"available": False, "reason": "no_channels"}, "gateway", "last")
    assert none[1].startswith("This Rinari server has no chat set up")
    missing = refusal(
        {"available": True, "channels": ["telegram"], "server": "S"}, "desktop", "discord"
    )
    assert missing[0].value == "NOT_FOUND" and "it has telegram" in missing[1]
    assert refusal({"available": True, "channels": ["telegram"]}, "gateway", "last") is None


def _live_turn(server, sid):
    turn = turns_module._ActiveTurn(
        turn_id=f"turn_{time.monotonic_ns()}",
        session_id=sid,
        session=None,
        done=threading.Event(),
    )
    with server.turns._lock:
        server.turns._turns[turn.turn_id] = turn
    return turn


def test_owner_delivery_goes_through_the_broker_to_the_owner_binding(server, tmp_path):
    sid = _chat(server, tmp_path)
    _ok(server, "host.declare", {"kind": "gateway", "channels": ["telegram"]})
    turn = _live_turn(server, sid)
    ctx = SimpleNamespace(
        tool_call_id="call_1", deadline_at=None, cancellation=None, session_id=sid
    )
    outcome: dict = {}
    worker = threading.Thread(
        target=lambda: outcome.setdefault(
            "result", server.turns.deliver_to_owner(turn, {"text": "listo"}, ctx)
        ),
        daemon=True,
    )
    worker.start()
    asked = _events(server, "channel.requested", sid)["payload"]
    assert asked["binding_id"] == "owner" and asked["tool"] == "owner.deliver"
    arguments = asked["arguments"]
    if isinstance(arguments, str):  # the timeline keeps a short copy of the arguments
        arguments = json.loads(arguments)
    assert arguments == {"channel": "last", "files": [], "text": "listo"}
    _ok(
        server,
        "channel.resolve",
        {
            "request_id": asked["request_id"],
            "binding_id": "owner",
            "result": {"ok": True, "data": {"accepted": True, "delivery_id": "d-1"}},
        },
    )
    worker.join(timeout=5)
    assert outcome["result"].ok and outcome["result"].data["delivery_id"] == "d-1"
    # The host says later that it failed: the conversation keeps a notice.
    reported = _ok(
        server,
        "channel.delivery.report",
        {"delivery_id": "d-1", "status": "failed", "reason": "file too large"},
    )
    assert reported == {"status": "recorded"}
    failed = _events(server, "channel.delivery.failed", sid)["payload"]
    assert failed["reason"] == "file too large" and failed["delivery_id"] == "d-1"
    stored = _ok(server, "session.events", {"ref": sid})["events"]
    assert any(row["type"] == "channel.delivery.failed" for row in stored)
    again = _ok(server, "channel.delivery.report", {"delivery_id": "d-1", "status": "delivered"})
    assert again == {"status": "unknown"}


def test_owner_delivery_without_a_server_answers_at_once(server, tmp_path):
    sid = _chat(server, tmp_path)
    turn = _live_turn(server, sid)
    ctx = SimpleNamespace(
        tool_call_id="call_2", deadline_at=None, cancellation=None, session_id=sid
    )
    result = server.turns.deliver_to_owner(turn, {"text": "hola"}, ctx)
    assert not result.ok and result.data["reason"] == "no_server"
    assert "not linked" in result.error.message
    empty = server.turns.deliver_to_owner(turn, {}, ctx)
    assert empty.error.code.value == "INVALID_ARGUMENT"


def test_owner_delivery_is_on_demand_and_said_in_one_fact_when_it_can_reach(
    services, server, tmp_path
):
    from rinari.tools.catalog import builtin_catalog

    tool = builtin_catalog().get("owner.deliver")
    assert tool.always_loaded is False
    record = services.sessions.show(_chat(server, tmp_path))
    assert "owner_chat" not in agent_runtime._runtime_facts(services, record)
    _ok(server, "host.declare", {"kind": "gateway", "channels": ["discord", "telegram"]})
    fact = agent_runtime._runtime_facts(services, record)["owner_chat"]
    assert "discord, telegram" in fact and "owner.deliver" in fact


def test_the_host_tools_are_announced_with_their_call_not_added_to_the_list(services, server):
    """Granted chat tools and owner.deliver go in the turn's tools note, never the core."""
    from rinari.engine_protocol.channels import BoundChannel

    binding = BoundChannel(lambda *a: None, ["channel.reply", "channel.send", "channel.poll"])
    chat = SimpleNamespace(channel_host=binding, owner_host=None)
    assert agent_runtime._host_tools(services, chat) == ("channel.poll", "channel.send")
    owner = SimpleNamespace(channel_host=None, owner_host=lambda *a: None)
    assert agent_runtime._host_tools(services, owner) == ()  # nothing can reach a chat yet
    _ok(server, "host.declare", {"kind": "gateway", "channels": ["telegram"]})
    assert agent_runtime._host_tools(services, owner) == ("owner.deliver",)
    assert "load" not in agent_runtime._native_channel_line(binding)


def test_a_turn_announces_owner_deliver_with_its_exact_call(server, tmp_path, monkeypatch):
    fake = FakeModel([ModelResponse(content="hola", stop_reason=StopReason.END_TURN)])
    monkeypatch.setattr(agent_runtime, "_caller_for", lambda services, rec: fake)
    _ok(server, "host.declare", {"kind": "gateway", "channels": ["telegram"]})
    sid = _chat(server, tmp_path)
    _ok(server, "session.turn.start", {"session_id": sid, "message": "hola"})
    assert _until_done(server, sid)[-1]["event"] == "turn.completed"
    request = fake.requests[0]
    assert "owner.deliver" not in {tool.name for tool in request.tools}
    said = "\n".join(str(m.content or "") for m in request.messages)
    assert "run it with tool.call: name owner.deliver," in said
