"""Conversations share a connector's connection, and none of them waits for another
or loses its call to it.

Deterministic: a local HTTP server on 127.0.0.1 whose `hang` tool answers when
it is let to, a local process that speaks stdio, a temporary RINARI_HOME
(app_ctx), no network.
"""

# ruff: noqa: F811
from __future__ import annotations

import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer

import pytest

from rinari.mcp.client import McpClient, McpError
from rinari.mcp.http_transport import StreamableHttpTransport
from rinari.mcp.transport import StdioTransport
from rinari.runtime.cancellation import CancellationToken

from .test_mcp_background import FakeServer, _status
from .test_mcp_cancel import (
    PROMPT_S,
    HangingRemote,
    _handler,
    call_cancelled,
    services,  # noqa: F401
    stdio_server,  # noqa: F401
    wait_for,
)

RENEWAL_FAILED = McpError(  # what a call gets then
    "MCP_AUTH_REJECTED",
    "the server needs you to sign in again (HTTP 401)",
    http_status=401,
    hint="reauth_required",
)


@pytest.fixture(params=["json", "sse"])
def remote(request):
    state = HangingRemote(request.param)

    class Handler(_handler(state)):
        def _answer(self, rid, result, headers=None) -> None:
            if state.drop_next:  # the connection breaks with the request taken
                state.drop_next = False
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            super()._answer(rid, result, headers)

    state.drop_next = False
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}/mcp"
    yield state
    state.release.set()  # never leave a handler waiting past the test
    server.shutdown()
    server.server_close()


@pytest.fixture
def client(remote, tmp_path):
    connected = McpClient(StreamableHttpTransport(remote.url, home=tmp_path), timeout_s=30)
    connected.connect()
    yield connected
    connected.close()


@pytest.fixture
def pool():
    with ThreadPoolExecutor(2) as threads:
        yield threads


def _text(result: dict) -> str:
    return result["content"][0]["text"]


@pytest.mark.parametrize("turn", [CancellationToken, lambda: None], ids=["a turn", "no turn"])
def test_a_call_does_not_wait_for_the_long_one_of_another(remote, client, pool, turn) -> None:
    """One request at a time went out, so a long job of one conversation held them all."""
    long = pool.submit(client.call_tool, "hang", cancellation=turn())
    assert wait_for(lambda: remote.hung)
    asked = time.monotonic()
    short = pool.submit(client.call_tool, "echo", cancellation=turn())
    assert _text(short.result(5)) == "echo"
    assert time.monotonic() - asked < PROMPT_S and not long.done()
    remote.release.set()
    assert _text(long.result(5)) == "late"


def test_a_call_is_cancelled_at_once_while_another_is_answered(remote, client, pool) -> None:
    """It waited for its turn to be sent, and heard of the cancel when the other had ended."""
    answer = remote.release.set
    remote.release.set = lambda: None  # the server is told of the cancel: not a reason to answer
    long = pool.submit(client.call_tool, "hang")
    assert wait_for(lambda: remote.hung)
    error, after = call_cancelled(lambda token: client.call_tool("hang", cancellation=token))
    assert error.code == "MCP_CANCELLED" and after < PROMPT_S
    assert client.connected and len(remote.hung) == 2 and not long.done()
    answer()
    assert _text(long.result(5)) == "late"


def test_a_request_that_loses_its_connection_does_not_cut_the_others(remote, client, pool) -> None:
    long = pool.submit(client.call_tool, "hang")
    assert wait_for(lambda: remote.hung)
    remote.drop_next = True
    with pytest.raises(McpError) as lost:
        client.call_tool("echo")
    assert lost.value.uncertain and not lost.value.unsent
    # Nothing new goes on it, and the one that was out gets its answer.
    with pytest.raises(McpError) as refused:
        client.call_tool("echo")
    assert refused.value.unsent and not refused.value.uncertain
    assert not client.connected and not client._transport._closed
    remote.release.set()
    assert _text(long.result(5)) == "late"
    assert client._transport._closed  # nobody was left on it


def test_a_sign_in_that_cannot_be_renewed_does_not_cut_a_call_in_flight(
    services, remote, pool
) -> None:
    services.mcp.add("tracker", url=remote.url)
    services.mcp.connect("tracker")
    long = pool.submit(services.mcp.invoke, "tracker", "hang", {})
    assert wait_for(lambda: remote.hung)
    services.mcp._failed_call("tracker", services.mcp.client("tracker"), RENEWAL_FAILED)
    assert _status(services, "tracker") == "reauth_required"
    with pytest.raises(McpError) as asked:
        services.mcp.invoke("tracker", "echo", {})
    assert asked.value.hint == "reauth_required"
    remote.release.set()
    assert _text(long.result(5)) == "late"


class Counted(FakeServer):
    calls = 0

    def handle(self, frame: str) -> str | None:
        self.calls += '"tools/call"' in frame
        return super().handle(frame)


@pytest.mark.parametrize("meanwhile", ["reconnected", "sign-in lost"])
def test_a_call_whose_connection_another_ended_before_it_left(services, meanwhile) -> None:
    """It was never sent: it goes on the connection there is now, or says why there is none."""
    server = Counted()
    services.mcp.add("tracker", ["fake"])
    services.mcp._transport_for = server.transport
    services.mcp.connect("tracker")
    take = services.mcp._client
    before: list[McpClient] = []

    def taken(name, *args, **kwargs):
        client = take(name, *args, **kwargs)
        if not before:  # another conversation, right after this one took it
            before.append(client)
            if meanwhile == "reconnected":
                services.mcp.reconnect(name)
            else:
                services.mcp._failed_call(name, client, RENEWAL_FAILED)
        return client

    services.mcp._client = taken
    if meanwhile == "reconnected":
        assert _text(services.mcp.invoke("tracker", "read_thing", {})) == "done"
        assert services.mcp._clients["tracker"] is not before[0]
        assert server.calls == 1
    else:
        with pytest.raises(McpError) as asked:
            services.mcp.invoke("tracker", "read_thing", {})
        assert asked.value.hint == "reauth_required" and "Connectors" in asked.value.message
        assert server.calls == 0


def test_a_call_that_finds_its_server_ended_goes_on_a_new_one(services, stdio_server) -> None:
    """A process that ended between two calls: the first call after it always failed."""
    services.mcp.add("slow", ["slow-server"])
    services.mcp._transport_for = lambda _row: StdioTransport(stdio_server)
    services.mcp.connect("slow")
    ended = services.mcp.client("slow")._transport
    ended._process.kill()
    assert wait_for(lambda: ended._eof)
    assert _text(services.mcp.invoke("slow", "echo", {})) == "echo"
    assert _status(services, "slow") == "connected"
