"""What is said of a connector's tool is what its call meets (plan 0.4.6, connectors).

The index of what is connected, `capability.search`, `capability.activate` and
the door read one evaluation (`mcp.reach`): a tool the owner blocked, the
conversation's mode stops or whose server is away is not offered as something
to call, and what would solve it is said. Deterministic: in-memory servers, a
temporary RINARI_HOME (app_ctx) and no network.
"""

# ruff: noqa: F811
from __future__ import annotations

import dataclasses
import json

import pytest

from rinari.capability_search import capability_activation_tools, capability_search_tool
from rinari.mcp.transport import TransportError
from rinari.models.types import ToolCall
from rinari.policy.approvals import ApprovalEngine
from rinari.policy.engine import PermissionProfile, PolicyEngine
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.shared.clock import FakeClock
from rinari.tools.definition import ToolContext, ToolDefinition, ToolErrorCode
from rinari.tools.door import door_tool, unwrap
from rinari.tools.exposure import ToolExposure
from rinari.tools.index import connected_index
from rinari.tools.registry import ToolRegistry
from rinari.tools.runtime import ToolRuntime

from .test_mcp_background import (
    NEW_TOOL,
    READ_TOOL,
    FailingTransport,
    FakeServer,
    _status,
    gate,  # noqa: F401
    services,  # noqa: F401
    wait_for,
)

WIPE_TOOL = {
    "name": "wipe_thing",
    "description": "Wipe a thing from the tracker",
    "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}},
    "annotations": {"destructiveHint": True},
}
NAMES = ("read_thing", "close_thing", "wipe_thing")
RENEWAL_FAILED = TransportError(
    "TRANSPORT_AUTH", "the sign-in renewal failed", http_status=401, hint="reauth_required"
)


class Tracker(FakeServer):
    """Three tools, and the calls that reached it."""

    def __init__(self, **options) -> None:
        super().__init__([READ_TOOL, NEW_TOOL, WIPE_TOOL], **options)
        self.calls: list[str] = []

    def handle(self, frame: str) -> str | None:
        message = json.loads(frame)
        if message.get("method") == "tools/call":
            self.calls.append(message["params"]["name"])
        return super().handle(frame)


class Conversation:
    """A conversation's registry, context and runtime, as a turn has them."""

    def __init__(
        self, services, tmp_path, profile=PermissionProfile.WORKSPACE, *, session="s-reach", **ctx
    ) -> None:
        root = tmp_path / "work"
        root.mkdir(exist_ok=True)
        self.mcp = services.mcp
        self.registry = ToolRegistry()
        self.ctx = ToolContext(
            session_id=session,
            kind="CHAT",
            cwd=root,
            project_root=None,
            user_home=tmp_path,
            profile=profile,
            sandbox=FilesystemSandbox(read_root=root, write_roots=(root,)),
            limits=ProcessLimits(),
            artifact_root=tmp_path / "artifacts",
            clock=FakeClock(),
            exposure=ToolExposure(),
            mcp=services.mcp,
            **ctx,
        )
        self.registry.register(capability_search_tool(self.registry))
        self.registry.register_all(capability_activation_tools(self.registry))
        self.registry.register(door_tool())
        self.registry.context = self.ctx
        services.mcp.follow(self.registry)
        self.asked: list[str] = []
        self.runtime = ToolRuntime(
            self.registry,
            PolicyEngine(),
            ApprovalEngine(prompt=lambda request: self.asked.append(request.description) or "y"),
            clock=FakeClock(),
        )

    def index(self) -> str:
        return connected_index(self.registry, self.mcp) or ""

    def search(self, query: str) -> dict:
        return self.runtime.execute("capability.search", {"query": query}, self.ctx).data

    def row(self, name: str) -> dict:
        found = self.search(f"mcp.tracker.{name}")["results"]
        return next(row for row in found if row["name"] == f"mcp.tracker.{name}")

    def activate(self, *names: str):
        return self.runtime.execute("capability.activate", {"names": list(names)}, self.ctx)

    def call(self, name: str):
        return self.runtime.execute(f"mcp.tracker.{name}", {}, self.ctx)


def _connected(services, server: FakeServer | None = None) -> FakeServer:
    server = server or Tracker()
    services.mcp.add("tracker", ["fake-tracker"])
    services.mcp._transport_for = server.transport
    services.mcp.connect("tracker")
    return server


@pytest.mark.parametrize("setting", [None, "allow", "ask", "deny"])
@pytest.mark.parametrize("profile", list(PermissionProfile))
def test_what_is_said_of_a_tool_is_what_its_call_meets(
    services, tmp_path, profile, setting
) -> None:
    server = _connected(services)
    services.mcp.set_default_permission("tracker", setting)
    chat = Conversation(services, tmp_path, profile)
    index = chat.index()

    for name in NAMES:
        said, given = chat.row(name), chat.activate(f"mcp.tracker.{name}")
        server.calls.clear()
        chat.asked.clear()
        met = chat.call(name)
        refused = met.error is not None and met.error.code is ToolErrorCode.POLICY_DENIED

        assert refused is (server.calls == [])  # a refused call never reaches the server
        assert (said["available"] is False) is refused, (name, said)
        assert ("how_to_call" in said) is not refused
        assert given.ok is not refused
        assert (f"mcp.tracker.{name}" in index.split("Blocked by the owner")[0]) is not refused
        # That the owner is asked first is said, and only when they are.
        assert ("The owner is asked" in said["reason"]) is bool(chat.asked)
        if not refused:
            (call,) = given.data["outside_list"]
            assert ("The owner is asked" in call.get("note", "")) is bool(chat.asked)


def test_a_blocked_tool_is_named_with_the_setting_that_stops_it(services, tmp_path) -> None:
    """It came back `available: true` with its call, and the call was refused."""
    server = _connected(services)
    services.mcp.set_tool_permission("tracker", "close_thing", decision="deny")
    chat = Conversation(services, tmp_path)

    lines = chat.index().splitlines()
    assert "- mcp.tracker: mcp.tracker.read_thing, mcp.tracker.wipe_thing" in lines
    assert "  Blocked by the owner in Settings → Connectors: mcp.tracker.close_thing" in lines

    data = chat.search("close thing tracker")
    best = data["results"][0]
    assert best["name"] == "mcp.tracker.close_thing" and best["available"] is False
    assert "blocked this tool in Settings → Connectors" in best["reason"]
    assert best["requires"] == ["permission"] and "how_to_call" not in best
    assert "cannot be called here" in data["guidance"] and best["reason"] in data["guidance"]

    # The others asked for with it still come with their call.
    both = chat.activate("mcp.tracker.close_thing", "mcp.tracker.read_thing").data
    assert [row["name"] for row in both["outside_list"]] == ["mcp.tracker.read_thing"]
    assert both["unavailable"] == {"mcp.tracker.close_thing": best["reason"]}

    # The door suggests by arguments and by name only what a call would run.
    for arguments in ({"id": "7"}, {"name": "mcp.tracker.close_things", "arguments": {}}):
        _real, error = unwrap(ToolCall("c1", "tool.call", arguments), chat.registry)
        offered = [match["name"] for match in error.error.details["matches"]]
        assert "mcp.tracker.read_thing" in offered
        assert "mcp.tracker.close_thing" not in offered
    assert server.calls == []

    # Allowed again by the owner: the next look says so.
    services.mcp.set_tool_permission("tracker", "close_thing", decision="allow")
    assert chat.row("close_thing")["available"] is True
    assert "Blocked by the owner" not in chat.index()


def test_a_read_only_conversation_is_told_once_and_offered_no_call(services, tmp_path) -> None:
    server = _connected(services, Tracker(resources=[{"uri": "file:///a", "name": "a"}]))
    chat = Conversation(services, tmp_path, PermissionProfile.READ_ONLY)

    text = chat.index()
    assert text.count("This conversation is read-only, so it cannot call the tools") == 1
    assert "- mcp.tracker (read-only conversation): none of its tools can be called" in text
    assert "mcp.tracker.read_thing" not in text and "mcp.resources" not in text
    for name in NAMES:
        row = chat.row(name)
        assert row["available"] is False and "read-only" in row["reason"]
        assert "The owner can change its permissions" in row["reason"]
    given = chat.activate("mcp.tracker.read_thing", "mcp.resources.list")
    assert not given.ok and given.error.code is ToolErrorCode.UNSUPPORTED
    assert set(given.error.details["unavailable"]) == {
        "mcp.tracker.read_thing",
        "mcp.resources.list",
    }
    assert server.calls == []

    # Turned off it takes no line, and then there is no mode to explain either.
    services.mcp.disable("tracker")
    chat.registry.register(
        ToolDefinition(
            name="api.pets.list",
            description="List the pets",
            input_schema={"type": "object"},
            manifest={"source": "openapi"},
            always_loaded=False,
        )
    )
    assert "api.pets.list" in chat.index() and "read-only" not in chat.index()


def test_the_owner_changing_the_mode_shows_at_the_next_look(services, tmp_path) -> None:
    _connected(services)
    now = {"profile": PermissionProfile.READ_ONLY}
    chat = Conversation(
        services,
        tmp_path,
        PermissionProfile.READ_ONLY,
        current_permissions=lambda ctx: dataclasses.replace(ctx, profile=now["profile"]),
    )
    assert chat.row("read_thing")["available"] is False
    now["profile"] = PermissionProfile.WORKSPACE
    assert chat.row("read_thing")["available"] is True
    assert "- mcp.tracker: mcp.tracker.close_thing" in chat.index()


def test_a_turn_from_another_agent_only_reads_with_a_connector(services, tmp_path) -> None:
    server = _connected(services)
    chat = Conversation(services, tmp_path, origin_kind="peer")
    assert chat.row("read_thing")["available"] is True
    said = chat.row("close_thing")
    assert said["available"] is False and "another agent's message" in said["reason"]
    assert chat.call("close_thing").error.code is ToolErrorCode.POLICY_DENIED
    assert server.calls == []
    assert "Not in a turn started by another agent's message: mcp.tracker.close_thing" in (
        chat.index()
    )


def test_a_sign_in_being_renewed_is_followed_until_it_is_back(services, tmp_path, gate) -> None:
    server = _connected(services)
    chat = Conversation(services, tmp_path)
    server.call_error = RENEWAL_FAILED
    assert chat.call("read_thing").error.code is ToolErrorCode.AUTH_EXPIRED

    waiting = chat.row("read_thing")
    assert waiting["available"] is False and waiting["requires"] == ["reconnect"]
    assert "Settings → Connectors" in waiting["reason"]
    given = chat.activate("mcp.tracker.read_thing")
    assert not given.ok and waiting["reason"] in given.error.message

    # The owner signs in again: while it connects, a call waits for it.
    server.call_error, server.gate = None, gate
    services.mcp.reconnect("tracker")
    connecting = chat.row("read_thing")
    assert connecting["available"] is True and "a call waits for it" in connecting["reason"]
    assert "how_to_call" in connecting
    (call,) = chat.activate("mcp.tracker.read_thing").data["outside_list"]
    assert call["note"] == connecting["reason"]

    gate.set()
    assert wait_for(lambda: _status(services, "tracker") == "connected")
    back = chat.row("read_thing")
    assert back["available"] is True and "waits" not in back["reason"]
    assert "note" not in chat.activate("mcp.tracker.read_thing").data["outside_list"][0]


def test_a_server_that_failed_says_what_a_call_would_do(services, tmp_path) -> None:
    server = _connected(services)
    chat = Conversation(services, tmp_path)
    server.call_error = TransportError("TRANSPORT_CLOSED", "gone", hint="server_exited")
    server.transports[-1].close()
    assert not chat.call("read_thing").ok
    assert _status(services, "tracker") == "error"

    # Only the call can tell: it connects the server again if it can.
    away = chat.row("read_thing")
    assert away["available"] is None and "connects it again if it can" in away["reason"]
    assert "how_to_call" in away
    assert "Calling one of its tools connects it again if it can" in chat.index()
    server.call_error = None
    assert chat.call("read_thing").ok and chat.row("read_thing")["available"] is True


@pytest.mark.parametrize(
    "code,hint",
    [
        ("TRANSPORT_NOT_FOUND", "check_endpoint_path"),
        ("TRANSPORT_PROTOCOL", "not_an_mcp_endpoint"),
        ("TRANSPORT_AUTH", "check_credentials"),
        ("TRANSPORT_START", "check_command_installed"),
        ("TRANSPORT_TLS", "check_tls_certificate"),
    ],
)
def test_a_failed_reconnection_a_call_would_try_again_is_offered(
    services, tmp_path, code, hint
) -> None:
    server = _connected(services)
    chat = Conversation(services, tmp_path)
    services.mcp._transport_for = lambda _row: FailingTransport(
        TransportError(code, "down", hint=hint)
    )
    services.mcp.reconnect("tracker")
    assert wait_for(lambda: _status(services, "tracker") == "error")

    away = chat.row("read_thing")
    assert away["available"] is None and hint in away["reason"]
    assert "how_to_call" in away
    assert chat.activate("mcp.tracker.read_thing").ok
    assert "Calling one of its tools connects it again if it can" in chat.index()
    signs = hint == "check_credentials"
    assert ("sign in again" in away["reason"]) == signs
    assert ("sign in again" in chat.index()) == signs

    services.mcp._transport_for = server.transport  # it is back, nobody touched Rinari
    assert chat.call("read_thing").ok


def test_a_connector_that_is_off_is_said_instead_of_unknown(services, tmp_path) -> None:
    _connected(services)
    services.mcp.disable("tracker")
    # As a new Engine finds it: saved, off, and never tried.
    services.mcp._states.clear()
    chat = Conversation(services, tmp_path)
    off = "turned off. The owner can turn it on in Settings → Connectors"

    assert chat.index() == ""  # it takes no line of every request
    assert off in chat.search("close a thing in the tracker")["guidance"]
    assert off not in chat.search("read files")["guidance"]
    given = chat.activate("mcp.tracker.close_thing")
    assert not given.ok and off in given.error.message
    assert off in chat.call("close_thing").error.message
    door = ToolCall("c1", "tool.call", {"name": "mcp.tracker.close_thing", "arguments": {}})
    _real, error = unwrap(door, chat.registry)
    assert off in error.error.message and "Unknown tool" not in error.error.message


def test_a_sub_agent_is_told_about_its_own_reach(services, tmp_path) -> None:
    """Its registry is a copy of the parent's, and its mode may be narrower."""
    server = _connected(services)
    parent = Conversation(services, tmp_path)
    child = ToolRegistry()
    for name in parent.registry.names():
        if name.startswith("mcp."):
            child.register(parent.registry.get(name))
    search = capability_search_tool(child)
    child.context = dataclasses.replace(
        parent.ctx, session_id="s-reach-agt_001", exposure=ToolExposure()
    )

    def found(**changes) -> dict:
        ctx = dataclasses.replace(child.context, **changes)
        return search.handler({"query": "mcp.tracker.read_thing"}, ctx).data

    assert found()["results"][0]["available"] is True
    assert found(profile=PermissionProfile.READ_ONLY)["results"][0]["available"] is False
    services.mcp.disable("tracker")
    off = found()
    assert off["results"] == [] and "turned off" in off["guidance"]
    services.mcp.remove("tracker")
    door = ToolCall("c1", "tool.call", {"name": "mcp.tracker.read_thing", "arguments": {}})
    _real, error = unwrap(door, child)
    assert "no longer among the connectors" in error.error.message
    assert server.calls == []


def test_a_blocked_server_gives_no_resources(services, tmp_path) -> None:
    _connected(services, FakeServer(resources=[{"uri": "x://1", "name": "secret note"}]))
    services.mcp.set_default_permission("tracker", "deny")
    chat = Conversation(services, tmp_path, PermissionProfile.FULL_ACCESS)

    listed = chat.runtime.execute("mcp.resources.list", {}, chat.ctx)
    assert "secret note" not in str(listed.data)
    for name, args in (
        ("mcp.resources.list", {"server": "tracker"}),
        ("mcp.resources.read", {"server": "tracker", "uri": "x://1"}),
    ):
        refused = chat.runtime.execute(name, args, chat.ctx)
        assert not refused.ok and "owner blocked tracker" in refused.error.message
