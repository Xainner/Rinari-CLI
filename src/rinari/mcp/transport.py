"""MCP transports: the channel under the wire.

- `StdioTransport`: spawns the server as a subprocess and speaks
  newline-delimited JSON-RPC 2.0 on its stdin/stdout. A reader thread routes
  each response to the request waiting for its JSON-RPC id, so two sessions
  can call the same server at once, and hands the notifications the server
  sends on its own (`notifications/tools/list_changed`…) to `on_notification`.
- `InProcessTransport`: an in-memory channel around a synchronous handler
  callable. Used by tests (and future embedded servers) so the protocol,
  client and adapter are testable without spawning processes.

All satisfy the `McpTransport` contract: start / send / notify / close, plus
the optional `on_notification` callback the client sets. The remote
Streamable HTTP transport lives in `http_transport.py`.

Cancellation: `send` takes the turn's cancellation token. When it fires, the
wait ends at once with `TRANSPORT_CANCELLED` and the request is forgotten, so
an answer that comes later is dropped; the client then tells the server with
`notifications/cancelled`. A cancelled request is not a broken connection:
the transport stays open for the next one.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .protocol import McpMessage, parse_message

# A call that keeps reporting progress may wait this long in all.
MAX_PROGRESS_WAIT_S = 30 * 60.0
# How often a cancellable wait looks at the turn's cancellation.
CANCEL_POLL_S = 0.05
# Put in a waiting request's box when another frame arrives: renews the wait.
_TICK = object()


class TransportError(Exception):
    """Structured transport failure."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: int | None = None,
        hint: str | None = None,
        sent: bool | None = None,
    ) -> None:
        super().__init__(message)
        # TRANSPORT_START | TRANSPORT_CLOSED | TRANSPORT_TIMEOUT | TRANSPORT_IO
        # | TRANSPORT_CANCELLED (the turn was cancelled: not a failure)
        # HTTP: TRANSPORT_AUTH | TRANSPORT_UNREACHABLE | TRANSPORT_TLS
        # | TRANSPORT_NOT_FOUND | TRANSPORT_SESSION_EXPIRED | TRANSPORT_HTTP
        # | TRANSPORT_PROTOCOL | TRANSPORT_UNSUPPORTED
        self.code = code
        self.message = message
        self.http_status = http_status
        self.hint = hint
        # False: the request never left (nothing reached the server). None:
        # not known, so a timeout or a cut connection may follow a request the
        # server already carried out.
        self.sent = sent


def is_cancelled(cancellation: Any) -> bool:
    """Whether a cancellation token (or None: not cancellable) has fired."""
    return cancellation is not None and bool(getattr(cancellation, "cancelled", False))


def cancelled_error() -> TransportError:
    return TransportError(
        "TRANSPORT_CANCELLED",
        "the request was cancelled before the server answered",
        hint="cancelled",
    )


def closed_error() -> TransportError:
    """The connection was closed before the request left."""
    return TransportError("TRANSPORT_CLOSED", "transport is closed", sent=False)


class McpTransport:
    """Channel contract for the MCP client."""

    #: Called with each notification the server sends on its own (no id). The
    #: client sets it; it runs on the transport's thread and must not block.
    on_notification: Callable[[McpMessage], None] | None = None

    def start(self) -> None: ...

    def send(self, payload: str, timeout_s: float, cancellation: Any = None) -> McpMessage:
        """The answer to one request. `cancellation` (the turn's token, never
        given for `initialize`) ends the wait with `TRANSPORT_CANCELLED`."""
        ...

    def notify(self, payload: str) -> None: ...

    def close(self) -> None: ...


class StdioTransport(McpTransport):
    def __init__(
        self,
        command: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self._command = list(command)
        self._cwd = cwd
        self._env = env
        self._process: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self._lock = threading.Lock()
        self._closed = False
        # Requests waiting for their answer, by JSON-RPC id. The reader puts
        # the response there, a tick for any other frame and None at EOF.
        self._pending: dict[Any, queue.Queue] = {}
        self._pending_lock = threading.Lock()
        self._eof = False

    def start(self) -> None:
        if self._process is not None:
            return
        env = dict(os.environ)
        if self._env:
            env.update(self._env)
        # `npx`, as most servers are started, is a `.cmd` on Windows.
        from rinari.tools.native.shell import resolve_argv

        try:
            self._process = subprocess.Popen(
                resolve_argv(self._command, env),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                # Its log. Nobody reads it: in a pipe, a server that says much
                # filled it and stopped answering.
                stderr=subprocess.DEVNULL,
                cwd=str(self._cwd) if self._cwd else None,
                env=env,
                # The protocol is UTF-8 whatever the system's encoding is, and a
                # stray line in another one is not the end of the conversation.
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except (OSError, ValueError) as exc:
            raise TransportError(
                "TRANSPORT_START", f"cannot start {self._command[0]}: {exc}"
            ) from exc
        self._reader = threading.Thread(target=self._pump, name="mcp-stdio-reader", daemon=True)
        self._reader.start()

    def _pump(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        try:
            for line in self._process.stdout:
                self._route(line)
        except (OSError, ValueError):
            pass
        finally:
            with self._pending_lock:
                self._eof = True
                waiting = list(self._pending.values())
            for box in waiting:
                box.put(None)  # the server went away

    def _route(self, line: str) -> None:
        message = parse_message(line)
        if message is None:
            return
        if message.is_response:
            with self._pending_lock:
                box = self._pending.get(message.id)
            if box is not None:
                box.put(message)
            return
        # Every other frame renews the waits, so progress notifications keep
        # a long call alive (the ceiling still bounds it).
        self._tick()
        if message.method and message.id is not None:
            self._answer_server_request(message)
            return
        callback = self.on_notification
        if message.method and callback is not None:
            with contextlib.suppress(Exception):  # a listener never breaks the reader
                callback(message)

    def _tick(self) -> None:
        with self._pending_lock:
            waiting = list(self._pending.values())
        for box in waiting:
            box.put(_TICK)

    def _answer_server_request(self, message: McpMessage) -> None:
        """`ping` gets an empty result; anything else was never advertised."""
        if message.method == "ping":
            reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message.id, "result": {}}
        else:
            reply = {
                "jsonrpc": "2.0",
                "id": message.id,
                "error": {"code": -32601, "message": "method not supported by client"},
            }
        self.notify(json.dumps(reply, separators=(",", ":")))

    def send(self, payload: str, timeout_s: float, cancellation: Any = None) -> McpMessage:
        if self._closed:
            raise closed_error()
        try:
            expected = json.loads(payload).get("id")
        except (ValueError, AttributeError) as exc:
            raise TransportError("TRANSPORT_IO", "invalid outgoing frame", sent=False) from exc
        box: queue.Queue = queue.Queue()
        with self._pending_lock:
            if self._eof:
                raise TransportError("TRANSPORT_IO", "server closed the connection", sent=False)
            self._pending[expected] = box
        try:
            with self._lock:
                assert self._process is not None and self._process.stdin is not None
                try:
                    self._process.stdin.write(payload + "\n")
                    self._process.stdin.flush()
                except (OSError, ValueError) as exc:
                    raise TransportError("TRANSPORT_IO", f"write failed: {exc}") from exc
            return self._wait_for_response(box, timeout_s, cancellation)
        finally:
            # Answered, timed out or cancelled: the request is forgotten, so
            # an answer that arrives later finds no box and is dropped.
            with self._pending_lock:
                self._pending.pop(expected, None)

    def _wait_for_response(
        self, box: queue.Queue, timeout_s: float, cancellation: Any = None
    ) -> McpMessage:
        # Every frame from the server restarts the wait, so progress
        # notifications keep a long call alive; the ceiling bounds it in all.
        # A cancellable wait goes in short slices and looks at the turn's
        # cancellation between them.
        start = time.monotonic()
        ceiling = start + max(timeout_s, MAX_PROGRESS_WAIT_S)
        idle_until = start + timeout_s
        while True:
            if is_cancelled(cancellation):
                raise cancelled_error()
            now = time.monotonic()
            if now > ceiling:
                raise TransportError(
                    "TRANSPORT_TIMEOUT", f"server did not answer within {MAX_PROGRESS_WAIT_S:g}s"
                )
            if now >= idle_until:
                raise TransportError(
                    "TRANSPORT_TIMEOUT", f"server did not answer within {timeout_s}s"
                )
            wait = idle_until - now
            if cancellation is not None:
                wait = min(wait, CANCEL_POLL_S)
            try:
                item = box.get(timeout=wait)
            except queue.Empty:
                continue
            if item is None:
                raise TransportError("TRANSPORT_IO", "server closed the connection")
            if item is _TICK:
                idle_until = time.monotonic() + timeout_s
                continue
            return item

    def notify(self, payload: str) -> None:
        if self._closed:
            return
        with self._lock:
            if self._process is None or self._process.stdin is None:
                return
            try:
                self._process.stdin.write(payload + "\n")
                self._process.stdin.flush()
            except (OSError, ValueError):
                pass

    def close(self) -> None:
        self._closed = True
        process = self._process
        if process is None:
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            if sys.platform == "win32":
                from rinari.tools.native.shell import _kill_tree

                _kill_tree(process)  # `npx` runs the server as its child
            else:
                process.kill()
        self._process = None


class InProcessTransport(McpTransport):
    """In-memory transport: `handler(message) -> str | None` frame or None."""

    def __init__(self, handler: Callable[[str], str | None]) -> None:
        self._handler = handler
        self._closed = False

    def start(self) -> None:
        return None

    def send(self, payload: str, timeout_s: float, cancellation: Any = None) -> McpMessage:
        # The handler answers synchronously: there is no wait to cancel.
        if self._closed:
            raise closed_error()
        frame = self._handler(payload)
        if frame is None:
            raise TransportError("TRANSPORT_IO", "server produced no response")
        message = parse_message(frame)
        if message is None:
            raise TransportError("TRANSPORT_IO", "server frame is not valid JSON-RPC")
        return message

    def notify(self, payload: str) -> None:
        if self._closed:
            return
        self._handler(payload)

    def push(self, frame: str) -> None:
        """Deliver a notification from the server (tests, embedded servers)."""
        message = parse_message(frame)
        callback = self.on_notification
        if message is not None and callback is not None and not self._closed:
            callback(message)

    def close(self) -> None:
        self._closed = True


__all__ = [
    "CANCEL_POLL_S",
    "InProcessTransport",
    "McpTransport",
    "StdioTransport",
    "TransportError",
    "cancelled_error",
    "closed_error",
    "is_cancelled",
]
