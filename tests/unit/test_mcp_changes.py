"""A connector whose tools change while conversations use them (plan 0.4.6, connectors).

What the model read of a tool, what its server has now and what became of its
list are told apart, and nothing is sent twice. Deterministic: in-memory
servers and local ones on 127.0.0.1, a temporary RINARI_HOME (app_ctx), no
real network and no real accounts.
"""

# ruff: noqa: F811
from __future__ import annotations

import contextlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer

import pytest

from rinari.agents.definition import AgentDefinition
from rinari.agents.orchestrator import SubagentRunSpec
from rinari.agents.runtime import SubagentRuntimeConfig, expose_allowlisted, make_subagent_runner
from rinari.engine_protocol.mcp_tools import McpToolMethods
from rinari.engine_protocol.protocol import CAPABILITIES
from rinari.mcp import service as mcp_service
from rinari.mcp.client import McpError
from rinari.models.types import ToolCall
from rinari.policy.approvals import ApprovalEngine
from rinari.policy.engine import PermissionProfile, PolicyEngine
from rinari.runtime.cancellation import CancellationToken
from rinari.shared.clock import FakeClock
from rinari.tools.definition import ToolErrorCode, ToolResult
from rinari.tools.door import unwrap
from rinari.tools.outcome import MAY_HAVE_HAPPENED
from rinari.tools.runtime import ToolRuntime

from .test_mcp_background import (
    FakeServer,
    _status,
    gate,  # noqa: F401
    services,  # noqa: F401
    wait_for,
)
from .test_mcp_oauth import (
    FakeAuth,
    _handler,
    _sign_in,
    events,  # noqa: F401
    manager,  # noqa: F401
    opened,  # noqa: F401
)
from .test_mcp_reach import Conversation, _connected

FULL = PermissionProfile.FULL_ACCESS
NOTICE = json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})


def _tool(name: str, *required: str, optional: tuple[str, ...] = (), reads: bool = False) -> dict:
    return {
        "name": name,
        "description": f"{name.replace('_', ' ')} of the tracker",
        "inputSchema": {
            "type": "object",
            "properties": {key: {"type": "string"} for key in (*required, *optional)},
            "required": list(required),
        },
        "annotations": {"readOnlyHint": reads},
    }


BY_ID = [_tool("read_thing", "id", reads=True), _tool("close_thing", "id")]
BY_KEY = [_tool("read_thing", "key", reads=True), _tool("close_thing", "key")]


class Tracker(FakeServer):
    """Refuses what its schemas do not take, as a server does, and keeps what it did."""

    def __init__(self, tools: list[dict]) -> None:
        super().__init__(tools)
        self.did: list[tuple[str, dict]] = []
        self.list_error: str | None = None

    def handle(self, frame: str) -> str | None:
        message = json.loads(frame)
        params = message.get("params") or {}
        if message.get("method") == "tools/list" and self.list_error:
            self.list_calls += 1
            return self._refuse(message, -32603, self.list_error)
        if message.get("method") == "tools/call":
            tool = next((t for t in self.tools if t.get("name") == params["name"]), None)
            if tool is None:
                return self._refuse(message, -32602, f"Unknown tool: {params['name']}")
            missing = [k for k in tool["inputSchema"]["required"] if k not in params["arguments"]]
            if missing:
                return self._refuse(message, -32602, f"Missing argument: {missing[0]}")
            self.did.append((params["name"], params["arguments"]))
        return super().handle(frame)

    @staticmethod
    def _refuse(message: dict, code: int, text: str) -> str:
        error = {"code": code, "message": text}
        return json.dumps({"jsonrpc": "2.0", "id": message["id"], "error": error})

    def change(self, services, tools: list[dict]) -> None:
        """New tools, announced and read by the Engine."""
        self.tools = tools
        self.transports[-1].push(NOTICE)
        now = {tool["name"]: tool["inputSchema"] for tool in tools}
        assert wait_for(lambda: _schemas(services) == now)


def _schemas(services) -> dict[str, dict]:
    known = services.mcp.known_tools("tracker")
    return {tool.manifest["raw_name"]: tool.input_schema for tool in known}


def _catalog(services) -> dict:
    return services.mcp.status(services.mcp.show("tracker"))["connection"]["catalog"]


def _say(chat, name: str, arguments: dict, *, door: bool = True) -> ToolResult:
    """What the loop does with the call the model writes."""
    name = f"mcp.tracker.{name}"
    call = ToolCall("c1", name, arguments)
    if door:
        call = ToolCall("c1", "tool.call", {"name": name, "arguments": arguments})
    real, error = unwrap(call, chat.registry)
    return error or chat.runtime.execute(real.name, real.arguments, chat.ctx)


class SubAgent:
    """A sub-agent of a conversation, with the registry and context its runner builds."""

    def __init__(self, parent: Conversation, *allowed: str) -> None:
        runner = make_subagent_runner(
            SubagentRuntimeConfig(
                None,
                None,
                CancellationToken(),
                PolicyEngine(),
                None,
                parent.ctx,
                parent_runtime=lambda: parent.runtime,
            )
        )
        definition = AgentDefinition("helper", "", "", profile="inherit", tool_allowlist=allowed)
        spec = SubagentRunSpec(
            agent_id="agt_001",
            definition=definition,
            objective="help",
            session_id=parent.ctx.session_id,
        )
        self.registry = runner._build_registry(spec)
        self.ctx = runner._build_tool_ctx(spec)
        expose_allowlisted(definition, self.registry, self.ctx.exposure)
        self.listed = self.ctx.exposure.for_model(self.registry)
        self.registry.context = self.ctx
        approvals = ApprovalEngine(prompt=lambda _request: "y")
        self.runtime = ToolRuntime(self.registry, PolicyEngine(), approvals, clock=FakeClock())


# -- a call written for a schema the tool no longer has -------------------------------


def test_a_call_written_for_an_old_schema_gets_the_new_one(services, tmp_path) -> None:
    server = _connected(services, Tracker(BY_ID))
    reader = Conversation(services, tmp_path, FULL)
    stranger = Conversation(services, tmp_path, FULL, session="s-other")
    assert reader.row("close_thing")["how_to_call"]["parameters"] == BY_ID[1]["inputSchema"]
    server.change(services, BY_KEY)

    said = _say(reader, "close_thing", {"id": "7"})
    assert said.error.code is ToolErrorCode.INVALID_ARGUMENT and said.error.retryable
    assert "changed on its server since you read or called it" in said.error.message
    assert "Nothing was sent" in said.error.message and "key" in said.error.message
    assert said.error.details["how_to_call"]["parameters"] == BY_KEY[1]["inputSchema"]
    assert server.did == []
    # Whoever never read it is told about its arguments, not about a change.
    plain = _say(stranger, "close_thing", {"id": "7"})
    assert plain.error.code is ToolErrorCode.INVALID_ARGUMENT
    assert "changed on its server" not in plain.error.message

    assert _say(reader, "close_thing", {"key": "7"}).ok
    assert server.did == [("close_thing", {"key": "7"})]
    # It has the new one now: the same mistake again is only a mistake.
    again = _say(reader, "close_thing", {"id": "7"})
    assert "changed on its server" not in again.error.message
    # A call by its own name, without the door, is told the same.
    server.change(services, BY_ID)
    direct = _say(reader, "close_thing", {"key": "7"}, door=False)
    assert "changed on its server" in direct.error.message
    assert direct.error.details["how_to_call"]["parameters"] == BY_ID[1]["inputSchema"]


def test_a_change_the_call_still_fits_stops_nothing(services, tmp_path) -> None:
    server = _connected(services, Tracker(BY_ID))
    chat = Conversation(services, tmp_path, FULL)
    chat.activate("mcp.tracker.close_thing")
    server.change(services, [BY_ID[0], _tool("close_thing", "id", optional=("why",))])
    assert _say(chat, "close_thing", {"id": "7"}).ok
    assert server.did == [("close_thing", {"id": "7"})]


def test_a_tool_that_is_gone_says_its_server_changed(services, tmp_path) -> None:
    server = _connected(services, Tracker(BY_ID))
    reader = Conversation(services, tmp_path, FULL)
    stranger = Conversation(services, tmp_path, FULL, session="s-other")
    reader.row("close_thing")
    server.change(services, [BY_ID[0]])
    for door in (True, False):
        said = _say(reader, "close_thing", {"id": "7"}, door=door).error.message
        assert "changed its list of tools since you read this one" in said
        assert "capability.search" in said
        unread = _say(stranger, "close_thing", {"id": "7"}, door=door).error.message
        assert "Unknown tool" in unread and "changed" not in unread


def test_a_server_that_announces_nothing_is_asked_again_when_it_refuses(services, tmp_path) -> None:
    """Over HTTP a change is only heard while a call is answered, and not every server says it."""
    server = _connected(services, Tracker(BY_ID))
    now = [1000.0]
    services.mcp._monotonic = lambda: now[0]
    services.mcp.reconnect("tracker")
    assert wait_for(lambda: _status(services, "tracker") == "connected")
    chat = Conversation(services, tmp_path, FULL)
    chat.row("close_thing")
    reads = server.list_calls

    server.tools = BY_KEY
    now[0] += mcp_service.LIST_IS_OLD_S
    said = _say(chat, "close_thing", {"id": "7"}).error
    # What the server said first, then what it means.
    assert said.message.index("Missing argument: key") < said.message.index("The tool changed")
    assert said.details["how_to_call"]["parameters"] == BY_KEY[1]["inputSchema"]
    assert server.list_calls == reads + 1
    # Refused for another reason within the minute: not asked again.
    server.tools = [BY_KEY[0]]
    gone = _say(chat, "close_thing", {"key": "7"}).error.message
    assert "Unknown tool: close_thing" in gone and "no longer lists" not in gone
    assert server.list_calls == reads + 1
    now[0] += mcp_service.LIST_IS_OLD_S
    gone = _say(chat, "close_thing", {"key": "7"}).error.message
    assert "Unknown tool: close_thing" in gone and "no longer lists this tool" in gone
    assert server.list_calls == reads + 2
    assert server.did == []


def test_a_sub_agent_meets_what_changed_while_it_works(services, tmp_path) -> None:
    """Its tools were a copy of when it started: the old schema, and a blocked tool still ran."""
    server = _connected(services, Tracker(BY_ID))
    parent = Conversation(services, tmp_path, FULL)
    agent = SubAgent(parent, "mcp.tracker.read_thing", "mcp.tracker.close_thing")
    assert "mcp.tracker.close_thing" in {schema.name for schema in agent.listed}
    server.change(services, [BY_KEY[0], BY_ID[1], _tool("wipe_thing")])

    # In its own list, so it calls it directly, with what that list says.
    said = _say(agent, "read_thing", {"id": "7"}, door=False).error
    assert "changed on its server" in said.message
    assert said.details["how_to_call"]["parameters"] == BY_KEY[0]["inputSchema"]
    assert _say(agent, "read_thing", {"key": "7"}, door=False).ok
    assert server.did == [("read_thing", {"key": "7"})]

    services.mcp.set_tool_permission("tracker", "close_thing", decision="deny")
    refused = _say(agent, "close_thing", {"id": "7"}, door=False).error
    assert refused.code is ToolErrorCode.POLICY_DENIED and "blocked" in refused.message.lower()
    assert len(server.did) == 1
    # The tools it was given, and never one more.
    assert parent.registry.get("mcp.tracker.wipe_thing") is not None
    assert agent.registry.get("mcp.tracker.wipe_thing") is None
    server.change(services, [BY_KEY[0]])
    gone = _say(agent, "close_thing", {"id": "7"}, door=False).error.message
    assert "changed its list of tools since you read this one" in gone
    assert agent.ctx.exposure.for_model(agent.registry) == agent.listed
    agent.ctx.browser.close()


# -- the list itself -------------------------------------------------------------------


def _fits_the_schema(catalog: dict) -> None:
    """Every field of `mcpCatalog`, no other, and of the type it says."""
    from importlib import resources

    schema = resources.files("rinari.engine_protocol") / "schema" / "v1.json"
    declared = json.loads(schema.read_text("utf-8"))["$defs"]["mcpCatalog"]
    kinds = {"string": str, "integer": int, "array": list, "object": dict, "null": type(None)}

    def check(value, spec) -> None:
        types = spec["type"] if isinstance(spec["type"], list) else [spec["type"]]
        assert isinstance(value, tuple(kinds[t] for t in types)), (value, spec)
        assert "enum" not in spec or value in spec["enum"]
        if isinstance(value, dict):
            assert set(spec["required"]) <= set(value) <= set(spec["properties"])
            for key, item in value.items():
                check(item, spec["properties"][key])
        for item in value if isinstance(value, list) else ():
            check(item, spec["items"])

    check(catalog, declared)


def test_the_tools_a_server_sends_are_counted_and_the_ones_left_out_named(
    services, monkeypatch
) -> None:
    from typer.testing import CliRunner

    from rinari.cli.commands import mcp as command

    assert CAPABILITIES["mcp_catalog_state_v1"] is True
    server = Tracker([*BY_ID, {"description": "no name"}, _tool("read_thing", "key", reads=True)])
    _connected(services, server)
    catalog = _catalog(services)
    _fits_the_schema(catalog)
    assert (catalog["received"], catalog["registered"]) == (4, 2)
    assert catalog["left_out"] == [
        {"reason": "no_name", "count": 1, "names": []},
        {"reason": "repeated_name", "count": 1, "names": ["read_thing"]},
    ]
    assert (catalog["partial"], catalog["refresh_error"]) == (None, None)
    assert McpToolMethods(services).list({"name": "tracker"})["server"]["catalog"] == catalog
    left = "1 without a name; 1 listed again under a name already there (read_thing)"
    assert any(left in entry["message"] for entry in services.mcp.logs())

    monkeypatch.setattr(command, "services", lambda _ctx: contextlib.nullcontext(services))
    monkeypatch.setattr(command, "is_json", lambda _ctx: False)
    assert left in CliRunner().invoke(command.app, ["tools", "tracker"]).output
    monkeypatch.setattr(command, "is_json", lambda _ctx: True)
    said = json.loads(CliRunner().invoke(command.app, ["tools", "tracker"]).output)["data"]
    assert (said["received"], said["left_out"]) == (4, catalog["left_out"])


def test_a_server_named_like_rinaris_own_reads_keeps_its_tools(services) -> None:
    from rinari.tools.registry import ToolRegistry

    own = FakeServer(resources=[{"uri": "note://1"}])
    other = Tracker([_tool("list", reads=True), _tool("read", "id", reads=True)])
    for name in ("tracker", "resources"):
        services.mcp.add(name, ["fake"])
    services.mcp._transport_for = lambda row: {"tracker": own, "resources": other}[
        row["name"]
    ].transport()
    registry = ToolRegistry()
    services.mcp.follow(registry)
    services.mcp.connect("tracker")
    services.mcp.connect("resources")
    owners = {
        name: (registry.get(name).manifest or {}).get("server")
        for name in registry.names()
        if name.startswith("mcp.resources.")
    }
    assert owners.pop("mcp.resources.list") is None and owners.pop("mcp.resources.read") is None
    assert len(owners) == 2 and set(owners.values()) == {"resources"}


def test_a_list_that_cannot_be_read_again_stands_and_says_so(services, tmp_path) -> None:
    server = _connected(services, Tracker(BY_ID))
    chat = Conversation(services, tmp_path, FULL)
    before, read_at = chat.index(), _catalog(services)["read_at"]
    seen: list[dict] = []
    services.mcp.on_status = seen.append

    server.list_error = "the index is being rebuilt"
    server.transports[-1].push(NOTICE)
    assert wait_for(lambda: _catalog(services)["refresh_error"] is not None)
    catalog = _catalog(services)
    _fits_the_schema(catalog)
    assert catalog["refresh_error"]["code"] == "MCP_PROTOCOL"
    assert "the index is being rebuilt" in catalog["refresh_error"]["message"]
    assert (catalog["registered"], catalog["read_at"]) == (2, read_at)
    assert _status(services, "tracker") == "connected"
    assert wait_for(lambda: seen and seen[-1]["connection"]["catalog"] == catalog)
    said = "could not be read again, so some may have changed since"
    assert said not in before and said in chat.index()
    # The last ones that could be read still work.
    assert _say(chat, "close_thing", {"id": "7"}).ok

    server.list_error = None
    server.change(services, BY_KEY)
    assert wait_for(lambda: _catalog(services)["refresh_error"] is None)
    assert chat.index() == before


@pytest.mark.parametrize("fails", [2, 99], ids=["passing", "lasting"])
def test_an_engine_tries_a_list_that_fails_a_few_times(services, monkeypatch, fails) -> None:
    monkeypatch.setattr(mcp_service, "RETRY_BASE_S", 0.01)
    server = _connected(services, Tracker(BY_ID))
    services.mcp._autoconnect = True

    class _Failing(str):
        """An error for the first `fails` readings."""

        def __bool__(self) -> bool:
            return server.list_calls < 1 + fails

    server.list_error = _Failing("busy")
    server.transports[-1].push(NOTICE)
    client = services.mcp.client("tracker")
    assert wait_for(lambda: server.list_calls == 1 + 3 and client not in services.mcp._reading)
    assert (_catalog(services)["refresh_error"] is None) is (fails == 2)
    time.sleep(0.1)
    assert server.list_calls == 1 + 3  # and nobody goes on asking


class Slow(Tracker):
    """Each list says the tools as they were when it was asked, and waits to be let go."""

    def __init__(self, tools: list[dict]) -> None:
        super().__init__(tools)
        self.slow = False
        self.asked: list[threading.Event] = []

    def handle(self, frame: str) -> str | None:
        answer = super().handle(frame)
        if self.slow and json.loads(frame).get("method") == "tools/list":
            let_go = threading.Event()
            self.asked.append(let_go)
            let_go.wait(10)
        return answer


def _is_by_key(services) -> bool:
    return _schemas(services)["read_thing"] == BY_KEY[0]["inputSchema"]


def test_an_older_list_never_takes_the_place_of_a_newer_one(services) -> None:
    server = _connected(services, Slow(BY_ID))
    server.slow = True
    server.transports[-1].push(NOTICE)
    assert wait_for(lambda: len(server.asked) == 1)
    server.tools = BY_KEY
    server.transports[-1].push(NOTICE)
    wait_for(lambda: len(server.asked) == 2, timeout=0.3)  # if both are asked for at once
    server.slow = False
    for let_go in reversed(server.asked):  # the older answer comes last
        let_go.set()
        assert wait_for(lambda: _is_by_key(services))
    time.sleep(0.1)
    assert _is_by_key(services)


def test_a_refused_call_does_not_wait_for_a_list_that_is_already_old(services, tmp_path) -> None:
    server = _connected(services, Slow(BY_ID))
    chat = Conversation(services, tmp_path, FULL)
    chat.row("close_thing")
    server.slow = True
    server.transports[-1].push(NOTICE)
    assert wait_for(lambda: len(server.asked) == 1)
    server.slow, server.tools = False, BY_KEY
    said = _say(chat, "close_thing", {"id": "7"}).error
    assert said.details["how_to_call"]["parameters"] == BY_KEY[1]["inputSchema"]
    # The answer to the first one, of when nothing had changed yet, comes last.
    server.asked[0].set()
    assert wait_for(lambda: not services.mcp._reading)
    assert _is_by_key(services)


def test_a_change_is_read_though_the_turn_that_met_it_is_cancelled(services, tmp_path) -> None:
    server = _connected(services, Tracker(BY_ID))
    chat = Conversation(services, tmp_path, FULL, cancellation=CancellationToken())
    refuse = server._refuse

    def refuse_and_stop(*args) -> str:
        chat.ctx.cancellation.cancel("user")
        return refuse(*args)

    server.tools, server._refuse = BY_KEY, refuse_and_stop
    services.mcp._states["tracker"].list_read_at = None  # read long ago
    assert "Missing argument: key" in _say(chat, "close_thing", {"id": "7"}).error.message
    assert wait_for(lambda: _is_by_key(services))


def test_a_list_of_the_connection_before_is_not_the_one_of_now(services) -> None:
    server = _connected(services, Slow(BY_ID))
    server.slow = True
    server.transports[-1].push(NOTICE)
    assert wait_for(lambda: len(server.asked) == 1)
    server.slow, server.tools = False, BY_KEY
    services.mcp.reconnect("tracker")
    assert wait_for(lambda: _status(services, "tracker") == "connected" and _is_by_key(services))
    server.asked[0].set()
    time.sleep(0.1)
    assert _is_by_key(services)


def test_many_announcements_are_few_readings(services) -> None:
    """A server that adds its tools one by one says so each time."""
    server = _connected(services, Slow(BY_ID))
    server.slow = True
    for _ in range(20):
        server.transports[-1].push(NOTICE)
    assert wait_for(lambda: len(server.asked) == 1)
    server.slow, server.tools = False, BY_KEY
    server.asked[0].set()
    assert wait_for(lambda: _is_by_key(services))
    time.sleep(0.1)
    assert server.list_calls == 3  # connecting, the first of them, and the rest at once


def test_a_change_announced_while_connecting_is_read(services) -> None:
    class _Early(Tracker):
        def handle(self, frame: str) -> str | None:
            answer = super().handle(frame)
            if json.loads(frame).get("method") == "tools/list" and self.list_calls == 1:
                self.tools = BY_KEY
                self.transports[-1].push(NOTICE)
            return answer

    _connected(services, _Early(BY_ID))
    assert wait_for(lambda: _is_by_key(services))


# -- two conversations and a sub-agent at work -------------------------------------------


class Office(FakeAuth):
    """A server behind a sign-in, over HTTP: it writes down each call it takes and
    answers when it is let to."""

    def __init__(self) -> None:
        super().__init__()
        self.did: list[str] = []
        self.answers = threading.Event()
        self.answers.set()
        self.instead: tuple[int, bytes] | None = None  # what a call gets instead of its answer


def _office_handler(state: Office):
    class Handler(_handler(state)):
        def _mcp(self) -> None:
            message = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            method, rid = message.get("method"), message.get("id")
            token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
            if token not in state.access:
                challenge = {"WWW-Authenticate": 'Bearer error="invalid_token"'}
                self._json(401, {"error": "invalid_token"}, challenge)
                return
            if rid is None:
                self._raw(202)
                return
            result: dict = {"tools": [_tool("leave_note", "who")]}
            if method == "initialize":
                result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
            elif method == "tools/call":
                with state.lock:
                    state.did.append(message["params"]["arguments"]["who"])
                state.answers.wait(10)
                if state.instead is not None:
                    self._raw(*state.instead)
                    return
                result = {"content": [{"type": "text", "text": "left"}]}
            with contextlib.suppress(OSError):  # whoever asked is gone
                self._json(200, {"jsonrpc": "2.0", "id": rid, "result": result})

        def _raw(self, status: int, body: bytes = b"") -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


class Shift:
    """Two conversations and a sub-agent of the first, each with its own call."""

    def __init__(self, services, manager, office: Office, tmp_path) -> None:
        self.services, self.manager, self.office = services, manager, office
        services.mcp.add("tracker", url=office.mcp_url, auth={"kind": "oauth"})
        self.sign_in()
        services.mcp.connect("tracker")
        one, two = (
            Conversation(services, tmp_path, FULL, session=name, cancellation=CancellationToken())
            for name in ("s-one", "s-two")
        )
        self.workers = {"one": one, "two": two, "helper": SubAgent(one, "mcp.tracker.leave_note")}
        self.pool = ThreadPoolExecutor(3)

    def sign_in(self) -> None:
        _sign_in(self.manager, self.services, self.services.mcp.show("tracker"))

    def start(self) -> dict:
        return {
            who: self.pool.submit(_say, chat, "leave_note", {"who": who})
            for who, chat in self.workers.items()
        }

    def held(self) -> dict:
        """All three calls taken by the server and waiting for its answer."""
        self.office.answers.clear()
        running = self.start()
        assert wait_for(lambda: len(self.office.did) == 3)
        return running

    def work(self) -> dict[str, ToolResult]:
        return {who: call.result(10) for who, call in self.start().items()}

    def renewals(self) -> int:
        kinds = [asked["form"]["grant_type"] for asked in self.office.token_requests]
        return kinds.count("refresh_token")


ALL = ["helper", "one", "two"]


@pytest.fixture
def shift(services, manager, tmp_path):
    office = Office()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _office_handler(office))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    office.base = f"http://127.0.0.1:{server.server_address[1]}"
    at_work = Shift(services, manager, office, tmp_path)
    yield at_work
    office.answers.set()  # never leave a handler waiting past the test
    at_work.pool.shutdown()
    at_work.workers["helper"].ctx.browser.close()
    server.shutdown()
    server.server_close()


def test_renewing_while_they_work_is_one_renewal_and_each_call_once(shift) -> None:
    before = shift.renewals()
    shift.office.invalidate_access()  # the server forgets the token all three use
    assert all(result.ok for result in shift.work().values())
    assert sorted(shift.office.did) == ALL
    assert shift.renewals() == before + 1


def test_a_renewal_that_fails_stops_them_all_until_the_owner_signs_in(shift) -> None:
    shift.office.reject_refresh = True
    shift.office.invalidate_access()
    for result in shift.work().values():
        assert result.error.code is ToolErrorCode.AUTH_EXPIRED
        assert "Settings" in result.error.message
    assert shift.office.did == []
    assert _status(shift.services, "tracker") == "reauth_required"

    shift.office.reject_refresh = False
    shift.sign_in()
    shift.services.mcp.reconnect("tracker")
    assert all(result.ok for result in shift.work().values())
    assert sorted(shift.office.did) == ALL


def test_cancelling_one_leaves_the_others_at_work(shift) -> None:
    running = shift.held()
    shift.workers["two"].ctx.cancellation.cancel("user")
    assert running["two"].result(5).error.code is ToolErrorCode.CANCELLED
    assert not running["one"].done() and not running["helper"].done()
    assert _status(shift.services, "tracker") == "connected"
    shift.office.answers.set()
    assert running["one"].result(5).ok and running["helper"].result(5).ok
    assert sorted(shift.office.did) == ALL


@pytest.mark.parametrize("end", ["reconnect", "disable"])
def test_a_connection_ended_while_they_work_repeats_nothing(shift, end) -> None:
    mcp, running = shift.services.mcp, shift.held()
    getattr(mcp, end)("tracker")
    for call in running.values():
        error = call.result(5).error
        assert MAY_HAVE_HAPPENED in error.message and not error.retryable
    assert sorted(shift.office.did) == ALL  # each once, whatever became of its answer
    shift.office.answers.set()
    if end == "disable":
        assert all("turned off" in result.error.message for result in shift.work().values())
        assert len(shift.office.did) == 3
        mcp.enable("tracker")
        mcp.connect("tracker")  # a serving Engine does it on its own
    assert all(result.ok for result in shift.work().values())
    assert sorted(shift.office.did) == sorted(ALL * 2)


@pytest.mark.parametrize(
    ("status", "body", "unknown"),
    [
        (502, b"Bad gateway", True),
        (504, b"", True),
        (202, b"", True),
        (200, b"<html>sign in</html>", True),
        (429, b"slow down", False),
        (403, b"no", False),
    ],
)
def test_an_answer_that_does_not_say_what_happened_is_not_a_failure(
    shift, status, body, unknown
) -> None:
    """A gateway answers 502 when the server behind it took the call and was slow."""
    shift.office.instead = (status, body)
    error = _say(shift.workers["one"], "leave_note", {"who": "one"}).error
    assert (MAY_HAVE_HAPPENED in error.message) is unknown
    assert not (unknown and error.retryable)
    assert shift.office.did == ["one"]


def test_a_connection_closed_just_before_a_call_left_says_it_did_not(shift) -> None:
    """Another conversation reconnects between the check and the request."""
    client = shift.services.mcp.client("tracker")
    transport = client._transport
    headers = transport._request_headers

    def closing(*args, **kwargs):
        transport.close()
        return headers(*args, **kwargs)

    transport._request_headers = closing
    with pytest.raises(McpError) as gone:
        client.call_tool("leave_note", {"who": "one"})
    assert not gone.value.uncertain
    assert shift.office.did == []


# -- what the model is sent every time ----------------------------------------------------


def test_the_prompt_and_the_list_stay_byte_for_byte_whatever_a_connector_does(
    app_ctx, tmp_path
) -> None:
    from rinari.cli import agent_runtime
    from rinari.models.types import ModelResponse

    from .test_agent_loop import FakeModel
    from .test_tool_list_session import _session

    container, record = _session(app_ctx, tmp_path)
    container.sessions.name_from_first_message = lambda *a, **k: None
    door = {"name": "mcp.tracker.read_thing", "arguments": {"id": "7"}}
    fixed = {"name": "mcp.tracker.read_thing", "arguments": {"key": "7"}}
    model = FakeModel(
        scripted=[
            ModelResponse(content="hello"),
            ModelResponse(
                content="",
                tool_calls=(ToolCall("c1", "capability.search", {"query": "read thing tracker"}),),
            ),
            ModelResponse(content="found it"),
            ModelResponse(content="", tool_calls=(ToolCall("c2", "tool.call", door),)),
            ModelResponse(content="", tool_calls=(ToolCall("c3", "tool.call", fixed),)),
            ModelResponse(content="read"),
            ModelResponse(content="blocked, then"),
            ModelResponse(content="off, then"),
        ]
    )

    def turn(message: str) -> None:
        session = agent_runtime.build_agent_session(container, record, interactive=False)
        session.loop._provider = model
        agent_runtime.run_turn(session, message)
        session.end()

    turn("hello")
    server = _connected(container, Tracker(BY_ID))
    turn("what reads the tracker?")
    server.change(container, BY_KEY)
    turn("read number 7")
    container.mcp.set_tool_permission("tracker", "read_thing", decision="deny")
    turn("and now?")
    container.mcp.disable("tracker")
    turn("and now?")

    assert len(model.requests) == 8
    first = model.requests[0]
    for request in model.requests[1:]:
        assert request.tools == first.tools
        assert request.messages[0] == first.messages[0]
    assert not any(tool.name.startswith("mcp.") for tool in first.tools)
    # On the way, the call written for the old schema got the new one.
    answers = {m.tool_call_id: m.content for m in model.requests[5].messages if m.tool_call_id}
    assert "changed on its server since you read or called it" in answers["c2"]
    assert server.did == [("read_thing", {"key": "7"})]
    container.mcp.close()
