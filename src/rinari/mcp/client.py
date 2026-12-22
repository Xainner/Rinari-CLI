"""MCP client: initialize handshake + method wrappers (phase 5).

Thin, synchronous wrapper over a transport. The service owns one client per
connected server; the agent loop never talks JSON-RPC directly.

Cancellation: the methods a tool call uses take the turn's cancellation
token. When the turn is cancelled the call stops waiting, the server is told
with `notifications/cancelled` and the call fails with `MCP_CANCELLED`. It is
not a server failure: the client stays connected for the next call, and the
answer that arrives late is dropped. `initialize` is never cancelled (MCP
spec), so `connect` takes no token.
"""

from __future__ import annotations

import contextlib
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .protocol import (
    METHOD_INITIALIZE,
    METHOD_INITIALIZED,
    METHOD_PROMPTS_GET,
    METHOD_PROMPTS_LIST,
    METHOD_RESOURCES_LIST,
    METHOD_RESOURCES_READ,
    METHOD_TOOLS_CALL,
    METHOD_TOOLS_LIST,
    McpMessage,
    cancelled_notification,
    initialize_params,
    next_id,
    notification,
    request,
)
from .transport import McpTransport, TransportError, is_cancelled

#: Server notification that its tool list changed (MCP `tools.listChanged`).
TOOLS_LIST_CHANGED = "notifications/tools/list_changed"
#: Pages read from one paginated list before giving up.
MAX_LIST_PAGES = 50
#: Why a list the server gives page by page may lack some of its items.
PARTIAL_REASONS = {
    "page_limit": f"it has more than the {MAX_LIST_PAGES} pages Rinari reads",
    "repeated_cursor": "the server repeats a page instead of giving the next one",
}
#: `reason` of the `notifications/cancelled` sent when a turn is cancelled.
CANCEL_REASON = "The user cancelled the turn"


class McpError(Exception):
    """Structured MCP failure (code + message)."""

    def __init__(
        self,
        code: str,
        message: str,
        retryable: bool = False,
        *,
        http_status: int | None = None,
        hint: str | None = None,
        uncertain: bool = False,
        unsent: bool = False,
        answered: bool = False,
    ) -> None:
        super().__init__(message)
        # MCP_NOT_CONNECTED | MCP_PROTOCOL | MCP_TIMEOUT | MCP_DEPENDENCY
        # | MCP_TOOL_FAILED | MCP_NOT_FOUND | MCP_SPAWN_FAILED | MCP_CANCELLED
        # | MCP_AUTH_REJECTED | MCP_UNREACHABLE | MCP_TLS | MCP_HTTP_ERROR
        # | MCP_TRANSPORT_UNSUPPORTED | MCP_SESSION_EXPIRED | MCP_SECRET_MISSING
        self.code = code
        self.message = message
        self.retryable = retryable
        # Remote transports: the HTTP status behind the failure, when any.
        self.http_status = http_status
        # Stable machine-readable key for the client UI (see docs/commands.md).
        self.hint = hint
        # The request reached the server and no answer came back (a timeout,
        # a cut connection, a cancel): it may have been carried out. Whoever
        # knows whether the call only reads decides if it may be repeated
        # (mcp.adapter, tools.outcome).
        self.uncertain = uncertain
        # It never left: the connection had been closed by then (another
        # conversation reconnected it), so it can go on the one there is now.
        self.unsent = unsent
        # The server answered, and its answer is the failure: it refused the
        # call or its tool failed. Its tools may have changed (mcp.versions).
        self.answered = answered

    @staticmethod
    def from_transport(exc: TransportError, *, after_request: bool = False) -> McpError:
        return McpError(
            _transport_code(exc),
            exc.message,
            retryable=exc.code in _RETRYABLE,
            http_status=exc.http_status,
            hint=exc.hint or _DEFAULT_HINTS.get(exc.code),
            unsent=after_request and exc.sent is False,
            uncertain=after_request and _may_have_arrived(exc),
        )


@dataclass(frozen=True, slots=True)
class McpToolInfo:
    name: str
    description: str
    input_schema: dict[str, Any]
    annotations: dict[str, Any]
    output_schema: dict[str, Any] | None = None

    @staticmethod
    def from_raw(raw: dict[str, Any]) -> McpToolInfo:
        schema = raw.get("inputSchema") or {"type": "object", "properties": {}}
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        annotations = raw.get("annotations") or {}
        if not isinstance(annotations, dict):
            annotations = {}
        output_schema = raw.get("outputSchema")
        if not isinstance(output_schema, dict):
            output_schema = None
        return McpToolInfo(
            name=str(raw.get("name") or ""),
            description=str(raw.get("description") or ""),
            input_schema=schema,
            annotations=annotations,
            output_schema=output_schema,
        )


class Listing(list):
    """What a paginated list gave, how many items the server sent for it, and
    why it may not be whole (a key of `PARTIAL_REASONS`), or None."""

    received: int = 0
    partial: str | None = None


def missing_note(what: str, partial: str | None) -> str | None:
    """How a list that is not whole says so, to the model and to people."""
    if partial is None:
        return None
    return f"Some of its {what} may be missing here: {PARTIAL_REASONS.get(partial, partial)}."


class McpClient:
    def __init__(self, transport: McpTransport, timeout_s: float = 30.0) -> None:
        self._transport = transport
        self._timeout_s = timeout_s
        self._started = False
        # Requests waiting for their answer (`retire`).
        self._waiting = 0
        self._count = threading.Lock()
        self._server_info: dict[str, Any] | None = None
        self._capabilities: dict[str, Any] = {}
        self._protocol_version: str | None = None
        self._instructions: str | None = None
        # Who hears the notifications the server sends on its own (C2:
        # `notifications/tools/list_changed` refreshes that server's tools).
        self._listeners: list[Callable[[str, dict[str, Any]], None]] = []
        # The server said its tools changed after the last time they were asked for.
        self.tools_changed = threading.Event()
        transport.on_notification = self._on_notification

    # -- lifecycle -----------------------------------------------------------

    def connect(self) -> dict[str, Any] | None:
        if self._started:
            return self._server_info
        try:
            self._transport.start()
        except TransportError as exc:
            raise McpError.from_transport(exc) from exc
        version = getattr(self._transport, "preferred_protocol_version", None)
        try:
            frame = request(METHOD_INITIALIZE, initialize_params(version))
            message = self._transport.send(frame, self._timeout_s)
        except TransportError as exc:
            self._transport.close()
            raise McpError.from_transport(exc) from exc
        if message.has_error:
            self._transport.close()
            error = message.error if isinstance(message.error, dict) else {}
            raise McpError(
                "MCP_PROTOCOL",
                f"initialize failed: {error.get('message', message.error)}",
                hint="initialize_rejected",
            )
        result = message.result or {}
        if isinstance(result, dict):
            info = result.get("serverInfo")
            self._server_info = info if isinstance(info, dict) else None
            capabilities = result.get("capabilities")
            self._capabilities = capabilities if isinstance(capabilities, dict) else {}
            negotiated = result.get("protocolVersion")
            self._protocol_version = negotiated if isinstance(negotiated, str) else None
            # How to use its tools, in the server's words (MCP `initialize`):
            # shown with its group of tools (plan 0.4.0 v2, V2-6).
            note = result.get("instructions")
            self._instructions = note if isinstance(note, str) and note.strip() else None
        self._transport.notify(notification(METHOD_INITIALIZED))
        self._started = True
        return self._server_info

    def close(self) -> None:
        """Close the connection now, under whoever waits for an answer on it."""
        if not self._started:
            return
        self._started = False
        self._transport.close()

    def retire(self) -> None:
        """Take no more requests, and close once the ones in flight have ended.

        Conversations share this connection, and over HTTP each request has
        one of its own: what one of them met is no reason to cut the others.
        """
        with self._count:
            self._started = False
            idle = not self._waiting
        if idle:
            self._transport.close()

    @property
    def connected(self) -> bool:
        return self._started

    @property
    def server_info(self) -> dict[str, Any] | None:
        return self._server_info

    @property
    def capabilities(self) -> dict[str, Any]:
        """Server capabilities from `initialize` (tools/resources/prompts…)."""
        return self._capabilities

    @property
    def protocol_version(self) -> str | None:
        return self._protocol_version

    @property
    def instructions(self) -> str | None:
        return self._instructions

    def add_listener(self, listener: Callable[[str, dict[str, Any]], None]) -> None:
        """`listener(method, params)` for each server notification.

        It runs on the transport's reader thread: it must hand slow work
        (another request to this server) to its own thread.
        """
        self._listeners.append(listener)

    def _on_notification(self, message: McpMessage) -> None:
        method = message.method
        if not method:
            return
        if method == TOOLS_LIST_CHANGED:
            self.tools_changed.set()
        for listener in list(self._listeners):
            with contextlib.suppress(Exception):
                listener(method, message.params)

    # -- methods ---------------------------------------------------------------

    def _call(self, method: str, params: dict[str, Any] | None, cancellation: Any = None) -> Any:
        with self._count:
            if not self._started:
                raise McpError("MCP_NOT_CONNECTED", "client is not connected", unsent=True)
            self._waiting += 1
        try:
            return self._exchange(method, params, cancellation)
        finally:
            with self._count:
                self._waiting -= 1
                last = not (self._started or self._waiting)
            if last:  # retired meanwhile, by this request or by another
                self._transport.close()

    def _exchange(self, method: str, params: dict[str, Any] | None, cancellation: Any) -> Any:
        if is_cancelled(cancellation):
            raise _call_cancelled(method, sent=False)
        request_id = next_id()
        try:
            frame = request(method, params, request_id)
            message = self._transport.send(frame, self._timeout_s, cancellation=cancellation)
        except TransportError as exc:
            if exc.code == "TRANSPORT_CANCELLED":
                # Not a failure of the server: the client stays connected.
                self._tell_cancelled(request_id)
                raise _call_cancelled(method, sent=True) from exc
            if exc.code in ("TRANSPORT_SESSION_EXPIRED", "TRANSPORT_CLOSED", "TRANSPORT_IO"):
                # The session or the process is gone: the next use reconnects
                # (the service drops clients that are no longer connected).
                self.retire()
            raise McpError.from_transport(exc, after_request=True) from exc
        if message.has_error:
            error = message.error or {}
            if int(error.get("code") or 0) == -32601:
                raise McpError("MCP_NOT_FOUND", f"unknown method: {method}", answered=True)
            said = f"{method} failed: {error.get('message', error)}"
            raise McpError("MCP_PROTOCOL", said, answered=True)
        return message.result

    def _tell_cancelled(self, request_id: Any) -> None:
        """`notifications/cancelled` on its own thread: the cancelled call
        returns at once even when the server is slow to take it (HTTP)."""

        def send() -> None:
            with contextlib.suppress(Exception):  # fire-and-forget, like any notification
                self._transport.notify(cancelled_notification(request_id, CANCEL_REASON))

        threading.Thread(target=send, name="mcp-cancelled", daemon=True).start()

    def _list_all(
        self,
        method: str,
        key: str,
        cancellation: Any = None,
        *,
        read: Callable[[dict[str, Any]], Any] = lambda item: item,
    ) -> Listing:
        """Every page of a paginated list (`nextCursor`), in order.

        A cursor already seen means the server goes in circles; there, and
        past the last page read, the list says it is not whole. `read` turns
        each item into what is kept of it, or None.
        """
        items = Listing()
        cursor: str | None = None
        seen: set[str] = set()
        for _page in range(MAX_LIST_PAGES):
            params = {"cursor": cursor} if cursor else None
            result = self._call(method, params, cancellation)
            page = _as_list(result, key)
            items.received += len(page)
            kept = (read(item) for item in page if isinstance(item, dict))
            items.extend(item for item in kept if item is not None)
            cursor = result.get("nextCursor") if isinstance(result, dict) else None
            if not isinstance(cursor, str) or not cursor:
                return items
            if cursor in seen:
                items.partial = "repeated_cursor"
                return items
            seen.add(cursor)
        items.partial = "page_limit"
        return items

    def list_tools(self, *, cancellation: Any = None) -> Listing:
        self.tools_changed.clear()  # a change from here on may not be in this list
        return self._list_all(
            METHOD_TOOLS_LIST,
            "tools",
            cancellation,
            read=lambda tool: McpToolInfo.from_raw(tool) if tool.get("name") else None,
        )

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        cancellation: Any = None,
    ) -> dict[str, Any]:
        # A progress token lets the server send notifications/progress while
        # it works; each one renews the wait (plan 0.4.0 #48), so a long job
        # that reports progress is not cut at the server timeout.
        params = {
            "name": name,
            "arguments": arguments or {},
            "_meta": {"progressToken": f"rinari-{uuid.uuid4().hex[:12]}"},
        }
        result = self._call(METHOD_TOOLS_CALL, params, cancellation)
        if not isinstance(result, dict):
            return {"content": [], "raw": result}
        if result.get("isError"):
            text = _content_text(result.get("content"))
            raise McpError("MCP_TOOL_FAILED", text or "MCP tool returned an error", answered=True)
        return result

    def list_resources(self, *, cancellation: Any = None) -> Listing:
        return self._list_all(METHOD_RESOURCES_LIST, "resources", cancellation)

    def read_resource(self, uri: str, *, cancellation: Any = None) -> dict[str, Any]:
        result = self._call(METHOD_RESOURCES_READ, {"uri": uri}, cancellation)
        return result if isinstance(result, dict) else {"raw": result}

    def list_prompts(self) -> Listing:
        return self._list_all(METHOD_PROMPTS_LIST, "prompts")

    def get_prompt(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        result = self._call(METHOD_PROMPTS_GET, {"name": name, "arguments": arguments or {}})
        return result if isinstance(result, dict) else {"raw": result}


_TRANSPORT_CODES = {
    "TRANSPORT_TIMEOUT": "MCP_TIMEOUT",
    "TRANSPORT_START": "MCP_SPAWN_FAILED",
    "TRANSPORT_AUTH": "MCP_AUTH_REJECTED",
    "TRANSPORT_UNREACHABLE": "MCP_UNREACHABLE",
    "TRANSPORT_TLS": "MCP_TLS",
    "TRANSPORT_NOT_FOUND": "MCP_NOT_FOUND",
    "TRANSPORT_SESSION_EXPIRED": "MCP_SESSION_EXPIRED",
    "TRANSPORT_HTTP": "MCP_HTTP_ERROR",
    "TRANSPORT_PROTOCOL": "MCP_PROTOCOL",
    "TRANSPORT_UNSUPPORTED": "MCP_TRANSPORT_UNSUPPORTED",
}
_RETRYABLE = frozenset({"TRANSPORT_TIMEOUT", "TRANSPORT_UNREACHABLE", "TRANSPORT_SESSION_EXPIRED"})
# The request was out and what came back, if anything, does not say what the
# server did with it.
_UNANSWERED = frozenset({"TRANSPORT_TIMEOUT", "TRANSPORT_IO", "TRANSPORT_PROTOCOL"})
_DEFAULT_HINTS = {
    "TRANSPORT_START": "check_command_installed",
    "TRANSPORT_TIMEOUT": "server_slow_or_unresponsive",
    "TRANSPORT_IO": "server_exited",
    "TRANSPORT_CLOSED": "server_exited",
}


def _may_have_arrived(exc: TransportError) -> bool:
    """Whether the server may have done what a failed request asked for.

    An HTTP 5xx too: a proxy gives it when the server behind it took the
    request and did not answer in time."""
    if exc.sent is False:
        return False
    return exc.code in _UNANSWERED or (exc.http_status or 0) >= 500


def _call_cancelled(method: str, *, sent: bool) -> McpError:
    """`MCP_CANCELLED`: the turn was cancelled before `method` was answered."""
    if not sent:
        message = f"MCP request {method} was not sent: the turn was cancelled"
    else:
        message = (
            f"MCP request {method} was cancelled with the turn; the server was told to stop, "
            "but it may already have done part of the work. Check before repeating it."
        )
    return McpError("MCP_CANCELLED", message, hint="cancelled", uncertain=sent)


def _transport_code(exc: TransportError) -> str:
    return _TRANSPORT_CODES.get(exc.code, "MCP_DEPENDENCY")


def _as_list(result: Any, key: str) -> list[Any]:
    if isinstance(result, dict):
        value = result.get(key)
        return value if isinstance(value, list) else []
    if isinstance(result, list):
        return result
    return []


def _content_text(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            parts.append(item["text"])
    return "\n".join(parts)


__all__ = [
    "TOOLS_LIST_CHANGED",
    "Listing",
    "McpClient",
    "McpError",
    "McpToolInfo",
    "missing_note",
]
