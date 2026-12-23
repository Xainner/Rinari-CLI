"""Cancelling a turn really cancels its MCP calls (TODO «MCP»).

The call stops waiting at once, the server gets `notifications/cancelled`
with the id of the request, the answer that arrives late is dropped and the
connection stays up for the next call. `initialize` is never cancelled.

Deterministic: a local Python process speaks stdio, a local HTTP server on
127.0.0.1 speaks Streamable HTTP (no external network), homes are temporary.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from rinari.application.services import build_services
from rinari.mcp.adapter import mcp_tool_definitions, tool_error
from rinari.mcp.client import McpClient, McpError, McpToolInfo
from rinari.mcp.http_transport import StreamableHttpTransport
from rinari.mcp.transport import InProcessTransport, StdioTransport, TransportError
from rinari.runtime.cancellation import CancellationToken
from rinari.tools.definition import ToolErrorCode
from tests.unit.test_mcp_runtime import make_ctx

# The call returns this soon after the turn is cancelled.
PROMPT_S = 1.0


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def cancel_soon(token: CancellationToken, after_s: float = 0.3) -> list[float]:
    """Cancel `token` from another thread; the list gets the moment it fired."""
    fired: list[float] = []

    def fire() -> None:
        fired.append(time.monotonic())
        token.cancel()

    timer = threading.Timer(after_s, fire)
    timer.daemon = True
    timer.start()
    return fired


def call_cancelled(call) -> tuple[McpError, float]:
    """Run `call(token)` and cancel it while it waits: (error, seconds after cancel)."""
    token = CancellationToken()
    fired = cancel_soon(token)
    with pytest.raises(McpError) as excinfo:
        call(token)
    returned = time.monotonic()
    assert fired, "the call returned before the turn was cancelled"
    return excinfo.value, returned - fired[0]


# ---------------------------------------------------------------------------
# stdio
# ---------------------------------------------------------------------------

_STDIO_SERVER = r"""
import json, sys
hung, cancelled, initialize_cancelled = [], [], []

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def text(rid, value):
    send({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": value}]}})

for line in sys.stdin:
    msg = json.loads(line)
    method, rid = msg.get("method"), msg.get("id")
    if method == "notifications/cancelled":
        request_id = msg["params"]["requestId"]
        cancelled.append(request_id)
        # Answering anyway (a race the spec allows): the client must drop it.
        text(request_id, "late")
        continue
    if rid is None:
        continue
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2025-03-26", "capabilities": {"tools": {}}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": [
            {"name": name, "inputSchema": {"type": "object"}}
            for name in ("hang", "echo", "seen")]}})
    elif method == "tools/call" and msg["params"]["name"] == "hang":
        hung.append(rid)  # never answered on its own
    elif method == "tools/call" and msg["params"]["name"] == "seen":
        text(rid, json.dumps({"hung": hung, "cancelled": cancelled}))
    else:
        text(rid, "echo")
"""


@pytest.fixture
def stdio_server(tmp_path: Path) -> list[str]:
    script = tmp_path / "hanging_server.py"
    script.write_text(_STDIO_SERVER, encoding="utf-8")
    return [sys.executable, str(script)]


def _seen(client: McpClient) -> dict[str, list]:
    return json.loads(client.call_tool("seen")["content"][0]["text"])


def test_a_cancelled_stdio_call_returns_at_once_and_tells_the_server(stdio_server) -> None:
    client = McpClient(StdioTransport(stdio_server), timeout_s=30)
    client.connect()
    try:
        error, after = call_cancelled(lambda token: client.call_tool("hang", cancellation=token))

        assert error.code == "MCP_CANCELLED" and error.hint == "cancelled"
        assert "told to stop" in error.message
        assert after < PROMPT_S
        # The request is forgotten, not left waiting in the transport.
        assert client._transport._pending == {}
        # The server got notifications/cancelled with the id of that request.
        assert wait_for(lambda: _seen(client)["cancelled"])
        seen = _seen(client)
        assert seen["cancelled"] == seen["hung"] and len(seen["hung"]) == 1
        # Its late answer was dropped: the next call gets its own answer.
        assert client.connected
        assert client.call_tool("echo")["content"][0]["text"] == "echo"
    finally:
        client.close()


def test_a_cancellable_stdio_wait_still_times_out(stdio_server) -> None:
    client = McpClient(StdioTransport(stdio_server), timeout_s=0.4)
    client.connect()
    try:
        started = time.monotonic()
        with pytest.raises(McpError) as excinfo:
            client.call_tool("hang", cancellation=CancellationToken())
        assert excinfo.value.code == "MCP_TIMEOUT"
        assert time.monotonic() - started < 5
        # A cancellable call that is never cancelled works as before.
        echoed = client.call_tool("echo", cancellation=CancellationToken())
        assert echoed["content"][0]["text"] == "echo"
        # A timeout is not a cancellation: nothing was sent to the server.
        assert _seen(client)["cancelled"] == []
    finally:
        client.close()


class _ClientService:
    """The part of McpService a tool handler uses, over one client."""

    def __init__(self, client: McpClient) -> None:
        self.client = client

    def invoke(self, server, tool, arguments, project=None, *, cancellation=None, keep=None):
        return self.client.call_tool(tool, arguments, cancellation=cancellation)


def test_a_tool_whose_server_went_quiet_may_have_done_its_work(stdio_server, tmp_path) -> None:
    from rinari.tools.outcome import MAY_HAVE_HAPPENED

    client = McpClient(StdioTransport(stdio_server), timeout_s=0.4)
    client.connect()
    try:
        hang = mcp_tool_definitions("slow", [McpToolInfo.from_raw({"name": "hang"})])[0]
        result = hang.handler({}, make_ctx(tmp_path, _ClientService(client)))
    finally:
        client.close()

    assert result.ok is False and result.error.code is ToolErrorCode.TIMEOUT
    # The request reached the server: repeating it could do it twice.
    assert result.error.retryable is False
    assert MAY_HAVE_HAPPENED in result.error.message
    assert result.data == {"outcome": "unknown"}


def test_a_read_only_tool_whose_server_went_quiet_stays_retryable(stdio_server, tmp_path) -> None:
    from rinari.tools.outcome import MAY_HAVE_HAPPENED

    client = McpClient(StdioTransport(stdio_server), timeout_s=0.4)
    client.connect()
    try:
        info = McpToolInfo.from_raw({"name": "hang", "annotations": {"readOnlyHint": True}})
        hang = mcp_tool_definitions("slow", [info])[0]
        result = hang.handler({}, make_ctx(tmp_path, _ClientService(client)))
    finally:
        client.close()

    assert result.error.code is ToolErrorCode.TIMEOUT
    assert result.error.retryable is True
    assert MAY_HAVE_HAPPENED not in result.error.message
    assert result.data is None


def test_a_dropped_connection_after_the_request_is_unknown_not_retryable(tmp_path) -> None:
    from rinari.mcp.transport import TransportError
    from rinari.tools.outcome import MAY_HAVE_HAPPENED

    def handler(frame: str) -> str | None:
        message = json.loads(frame)
        if "id" not in message:
            return None
        result: dict = {"protocolVersion": "2025-03-26", "capabilities": {}}
        return json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result})

    class Dropping(InProcessTransport):
        def send(self, payload, timeout_s, cancellation=None):
            if json.loads(payload).get("method") == "tools/call":
                raise TransportError("TRANSPORT_IO", "the server closed the event stream")
            return super().send(payload, timeout_s, cancellation)

    client = McpClient(Dropping(handler))
    client.connect()
    with pytest.raises(McpError) as excinfo:
        client.call_tool("charge")
    assert excinfo.value.uncertain is True
    error = tool_error(excinfo.value, read_only=False)
    assert error.retryable is False and MAY_HAVE_HAPPENED in error.message


def test_a_call_cancelled_before_it_is_sent_never_reaches_the_server() -> None:
    frames: list[dict] = []

    def handler(frame: str) -> str | None:
        message = json.loads(frame)
        frames.append(message)
        if "id" not in message:
            return None
        result: dict = {"protocolVersion": "2025-03-26", "capabilities": {}}
        return json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result})

    client = McpClient(InProcessTransport(handler))
    client.connect()
    token = CancellationToken()
    token.cancel()
    with pytest.raises(McpError) as excinfo:
        client.call_tool("echo", cancellation=token)
    assert excinfo.value.code == "MCP_CANCELLED"
    assert "not sent" in excinfo.value.message
    methods = [frame.get("method") for frame in frames]
    assert methods == ["initialize", "notifications/initialized"]
    assert client.connected


# ---------------------------------------------------------------------------
# Streamable HTTP
# ---------------------------------------------------------------------------


class HangingRemote:
    """A Streamable HTTP server whose `hang` tool answers only after a cancel."""

    def __init__(self, mode: str) -> None:
        self.mode = mode  # json: no headers until done | sse: headers, then silence
        self.hung: list[Any] = []
        self.cancelled: list[Any] = []
        self.release = threading.Event()
        self.late_sent = threading.Event()
        self.lock = threading.Lock()


def _handler(remote: HangingRemote):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:  # keep test output quiet
            return

        def _send(self, status: int, body: bytes = b"", headers: dict | None = None) -> None:
            self.send_response(status)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _answer(self, rid: Any, result: dict, headers: dict | None = None) -> None:
            body = json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}).encode()
            self._send(200, body, {"Content-Type": "application/json", **(headers or {})})

        def do_DELETE(self) -> None:
            self._send(200)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            msg = json.loads(self.rfile.read(length) or b"{}")
            method, rid = msg.get("method"), msg.get("id")
            if method == "notifications/cancelled":
                with remote.lock:
                    remote.cancelled.append(msg["params"]["requestId"])
                remote.release.set()
                self._send(202)
                return
            if rid is None:
                self._send(202)
                return
            if method == "initialize":
                result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}}
                self._answer(rid, result, {"Mcp-Session-Id": "sess-1"})
                return
            if method == "tools/call" and msg["params"]["name"] == "hang":
                self._hang(rid)
                return
            self._answer(rid, {"content": [{"type": "text", "text": "echo"}]})

        def _hang(self, rid: Any) -> None:
            with remote.lock:
                remote.hung.append(rid)
            late = {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": "late"}]},
            }
            try:
                if remote.mode == "sse":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    note = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
                    self.wfile.write(f"data: {json.dumps(note)}\n\n".encode())
                    self.wfile.flush()
                    remote.release.wait(10)
                    self.wfile.write(f"data: {json.dumps(late)}\n\n".encode())
                    self.wfile.flush()
                else:
                    remote.release.wait(10)
                    self._send(200, json.dumps(late).encode(), {"Content-Type": "application/json"})
            except OSError:
                pass  # the client closed the stream on cancel
            finally:
                remote.late_sent.set()

    return Handler


@pytest.fixture(params=["json", "sse"])
def remote(request):
    state = HangingRemote(request.param)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}/mcp"  # type: ignore[attr-defined]
    yield state
    state.release.set()  # never leave a handler waiting past the test
    server.shutdown()
    server.server_close()


def test_a_cancelled_http_call_returns_at_once_and_tells_the_server(remote, tmp_path) -> None:
    transport = StreamableHttpTransport(remote.url, timeout_s=30, home=tmp_path)
    client = McpClient(transport, timeout_s=30)
    client.connect()
    try:
        error, after = call_cancelled(lambda token: client.call_tool("hang", cancellation=token))

        assert error.code == "MCP_CANCELLED"
        assert after < PROMPT_S
        # The server got notifications/cancelled with the id of that request.
        assert wait_for(lambda: remote.cancelled)
        assert remote.cancelled == remote.hung and len(remote.hung) == 1
        # Its late answer (or the stream it would have used) was dropped.
        assert remote.late_sent.wait(5)
        assert client.connected
        echoed = client.call_tool("echo", cancellation=CancellationToken())
        assert echoed["content"][0]["text"] == "echo"
        assert client.call_tool("echo")["content"][0]["text"] == "echo"
    finally:
        client.close()


# ---------------------------------------------------------------------------
# The service: a cancelled call is not a failure of the server
# ---------------------------------------------------------------------------


@pytest.fixture
def services(app_ctx, tmp_path):
    user_home = tmp_path / "home"
    user_home.mkdir()
    container = build_services(app_ctx, user_home=user_home)
    yield container
    container.mcp.close()


def _view(services, name: str) -> dict:
    return services.mcp.status(services.mcp.show(name))


@pytest.mark.parametrize("token", [None, CancellationToken()], ids=["none", "of a turn"])
def test_closing_the_connection_ends_the_call_that_waits(token) -> None:
    """Also where closing the client does not wake its read (Linux, macOS)."""
    asked, answer = threading.Event(), threading.Event()

    def holds_it(_request: httpx.Request) -> httpx.Response:
        asked.set()
        answer.wait(20)
        return httpx.Response(202)

    client = httpx.Client(transport=httpx.MockTransport(holds_it))
    transport = StreamableHttpTransport("http://tracker.test/mcp", client=client)
    frame = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call"})
    with ThreadPoolExecutor(1) as pool:
        try:
            call = pool.submit(transport.send, frame, 30.0, token)
            assert asked.wait(5)
            transport.close()
            with pytest.raises(TransportError) as excinfo:
                call.result(PROMPT_S)
        finally:
            answer.set()
    # It reached the server, so what it did there is not known.
    assert excinfo.value.code == "TRANSPORT_IO" and excinfo.value.sent is not False


def test_a_cancelled_tool_call_leaves_the_connector_connected(
    services, stdio_server, tmp_path
) -> None:
    services.mcp.add("slow", ["slow-server"])
    services.mcp._transport_for = lambda _row: StdioTransport(stdio_server)
    services.mcp.connect("slow")
    client = services.mcp._clients["slow"]
    hang = mcp_tool_definitions("slow", [McpToolInfo.from_raw({"name": "hang"})])[0]
    ctx = make_ctx(tmp_path, services.mcp)

    fired = cancel_soon(ctx.cancellation)
    result = hang.handler({}, ctx)
    after = time.monotonic() - fired[0]

    assert result.ok is False and result.error.code is ToolErrorCode.CANCELLED
    assert after < PROMPT_S
    view = _view(services, "slow")
    assert view["status"] == "connected"
    assert view["connection"]["code"] is None and view["connection"]["attempts"] == 0
    # The same connection serves the next call.
    assert services.mcp._clients["slow"] is client and client.connected
    assert services.mcp.invoke("slow", "echo", {})["content"][0]["text"] == "echo"
    assert any(
        entry["level"] == "info" and "cancelled" in entry["message"]
        for entry in services.mcp.logs("slow")
    )


class GatedServer:
    """In-memory server whose `initialize` waits for `gate`."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.methods: list[str] = []

    def transport(self, _row=None) -> InProcessTransport:
        return InProcessTransport(self.handle)

    def handle(self, frame: str) -> str | None:
        message = json.loads(frame)
        method, rid = message.get("method"), message.get("id")
        self.methods.append(method)
        if rid is None:
            return None
        if method == "initialize":
            self.gate.wait(10)
            result: dict = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}}
        elif method == "tools/list":
            result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
        else:
            result = {"content": [{"type": "text", "text": "echo"}]}
        return json.dumps({"jsonrpc": "2.0", "id": rid, "result": result})


@pytest.mark.parametrize("who_connects", ["the call", "the engine"])
def test_a_call_waiting_for_its_server_to_connect_stops_on_cancel(services, who_connects) -> None:
    server = GatedServer()
    services.mcp.add("gated", ["gated-server"])
    services.mcp._transport_for = server.transport
    try:
        if who_connects == "the engine":
            services.mcp.start(None)  # the call joins the attempt in flight
            assert wait_for(lambda: "initialize" in server.methods)

        error, after = call_cancelled(
            lambda token: services.mcp.invoke("gated", "echo", {}, cancellation=token)
        )

        assert error.code == "MCP_CANCELLED" and after < PROMPT_S
        assert tool_error(error).code is ToolErrorCode.CANCELLED
        # `initialize` is never cancelled: it finishes and the server connects.
        server.gate.set()
        assert wait_for(lambda: _view(services, "gated")["status"] == "connected")
        assert "notifications/cancelled" not in server.methods
        assert "tools/call" not in server.methods
        assert services.mcp.invoke("gated", "echo", {})["content"][0]["text"] == "echo"
    finally:
        server.gate.set()
