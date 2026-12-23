"""Bounded, cancellable requests to the owning channel host over Engine Protocol."""

from __future__ import annotations

import contextlib
import hashlib
import json
import threading
import time

from rinari.engine_protocol.errors import INVALID_PARAMS, EngineProtocolError
from rinari.shared.errors import CancelledError
from rinari.tools.definition import ToolErrorCode, ToolErrorInfo, ToolResult
from rinari.tools.outcome import uncertain_data, uncertain_message

# Channel calls that only read: cancelling one changes nothing outside.
_READ_ONLY_TOOLS = frozenset({"channel.info", "channel.delivery_get"})


def _stopped(turn, ctx) -> bool:
    if turn.cancel_requested.is_set() or turn.done.is_set():
        return True
    if not ctx.cancellation:
        return False
    try:
        ctx.cancellation.throw_if_cancelled()
    except CancelledError:
        return True
    return False


def validate_channel(value):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"binding_id", "capabilities"}:
        raise EngineProtocolError(INVALID_PARAMS, "Invalid channel binding")
    if not isinstance(value["binding_id"], str) or not 1 <= len(value["binding_id"]) <= 128:
        raise EngineProtocolError(INVALID_PARAMS, "Invalid channel binding identity")
    from rinari.tools.native.channel import CAPABILITIES as allowed

    caps = value["capabilities"]
    if not isinstance(caps, list) or any(not isinstance(c, str) or c not in allowed for c in caps):
        raise EngineProtocolError(INVALID_PARAMS, "Invalid channel capabilities")
    return {"binding_id": value["binding_id"], "capabilities": sorted(set(caps))}


#: The binding of owner.deliver: the host picks the owner's own private chat.
OWNER_BINDING = "owner"


class BoundChannel:
    """A turn's way to its host's chat: the call, plus what the binding grants."""

    def __init__(self, call, capabilities):
        self._call = call
        self.capabilities = tuple(capabilities or ())

    def __call__(self, tool, arguments, ctx):
        return self._call(tool, arguments, ctx)


class ChannelBroker:
    def __init__(self):
        self.lock = threading.RLock()
        self.pending = {}
        # delivery_id -> where an accepted delivery was asked for, until the
        # host reports how it ended (channel.delivery.report).
        self.accepted = {}

    def call(self, turn, emit, tool, arguments, ctx, *, wait_s: float = 120):
        """Ask the host and wait for its answer: `wait_s` at most (and the turn's deadline)."""
        binding = turn.channel
        if not binding or tool not in binding["capabilities"] or not ctx.tool_call_id:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(
                    ToolErrorCode.PERMISSION_DENIED, "Channel capability unavailable"
                ),
            )
        identity = hashlib.sha256((turn.operation_id + ":" + ctx.tool_call_id).encode()).hexdigest()
        payload = {
            "request_id": identity,
            "operation_id": turn.operation_id,
            "turn_id": turn.turn_id,
            "session_id": turn.session_id,
            "binding_id": binding["binding_id"],
            "tool": tool,
            "arguments": arguments,
        }
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        wait = threading.Event()
        entry = {"event": wait, "payload": payload, "fingerprint": fingerprint, "result": None}
        with self.lock:
            if identity in self.pending:
                raise EngineProtocolError(INVALID_PARAMS, "Channel call already pending")
            self.pending[identity] = entry

        def abandoned(reason: str) -> None:
            # The host may still be working on it (a tool on another computer):
            # it hears that nobody waits for it any more.
            with contextlib.suppress(Exception):
                emit(
                    "channel.cancelled",
                    {
                        "request_id": identity,
                        "binding_id": binding["binding_id"],
                        "session_id": turn.session_id,
                        "turn_id": turn.turn_id,
                        "reason": reason,
                    },
                )

        def unanswered(code: ToolErrorCode, message: str) -> ToolResult:
            # The host had the request already: what it asks for may be out.
            # Returned, not raised: a cancelled call kept no word of it.
            return ToolResult(
                ok=False,
                data=uncertain_data({"delivery_id": identity, "state": "uncertain"}),
                error=ToolErrorInfo(code, message),
            )

        reads = tool in _READ_ONLY_TOOLS
        try:
            emit("channel.requested", payload)
            deadline = min(ctx.deadline_at or float("inf"), time.time() + wait_s)
            while not wait.wait(0.05):
                if _stopped(turn, ctx):
                    abandoned("cancelled")
                    if reads:
                        return ToolResult(
                            ok=False,
                            error=ToolErrorInfo(ToolErrorCode.CANCELLED, "Channel call cancelled"),
                        )
                    return unanswered(
                        ToolErrorCode.CANCELLED, uncertain_message("Channel call cancelled")
                    )
                if time.time() >= deadline:
                    abandoned("timeout")
                    if reads:
                        return ToolResult(
                            ok=False,
                            error=ToolErrorInfo(
                                ToolErrorCode.TIMEOUT,
                                "The chat did not answer in time",
                                retryable=True,
                            ),
                        )
                    return unanswered(
                        ToolErrorCode.TIMEOUT,
                        "Delivery not confirmed: it may have arrived. "
                        + (
                            "Look at the chat before sending it again."
                            # The tool that answers is the host's to grant.
                            if tool == "owner.deliver"
                            or "channel.delivery_get" not in binding["capabilities"]
                            else "Ask channel.delivery_get with its delivery_id before sending "
                            "it again."
                        ),
                    )
            result = entry["result"]
            if result.get("ok") is True:
                data = result.get("data", {})
                if isinstance(data, dict) and data.get("accepted") is True:
                    # A long send (a big file through a relay): the host took it
                    # and says later how it ended.
                    delivery_id = str(data.get("delivery_id") or identity)
                    with self.lock:
                        self.accepted[delivery_id] = {
                            "delivery_id": delivery_id,
                            "session_id": turn.session_id,
                            "turn_id": turn.turn_id,
                            "binding_id": binding["binding_id"],
                            "tool": tool,
                        }
                        while len(self.accepted) > 500:
                            self.accepted.pop(next(iter(self.accepted)))
                    data = {**data, "delivery_id": delivery_id}
                return ToolResult(ok=True, data=data)
            return ToolResult(
                ok=False,
                data=result.get("data"),
                error=ToolErrorInfo(
                    ToolErrorCode(result["error"]["code"]), result["error"]["message"]
                ),
            )
        finally:
            with self.lock:
                self.pending.pop(identity, None)

    def resolve(self, params):
        with self.lock:
            entry = self.pending.get(params.get("request_id"))
            if entry is None:
                return {"status": "expired"}
            if params.get("binding_id") != entry["payload"]["binding_id"]:
                raise EngineProtocolError(INVALID_PARAMS, "Channel binding mismatch")
            result = params.get("result")
            if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                raise EngineProtocolError(INVALID_PARAMS, "Invalid channel result")
            if not result["ok"]:
                error = result.get("error", {})
                if error.get("code") not in set(ToolErrorCode) or not isinstance(
                    error.get("message"), str
                ):
                    raise EngineProtocolError(INVALID_PARAMS, "Invalid channel error")
            if entry["result"] is not None and entry["result"] != result:
                raise EngineProtocolError(INVALID_PARAMS, "Conflicting channel result")
            entry["result"] = result
            entry["event"].set()
            return {"status": "resolved"}

    def list(self):
        with self.lock:
            return {"requests": [e["payload"] for e in self.pending.values()]}

    def report(self, params):
        """How an accepted delivery ended; returns where it was asked for (or None)."""
        delivery_id = params.get("delivery_id")
        status = params.get("status")
        if not isinstance(delivery_id, str) or not delivery_id:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'delivery_id' is required")
        if status not in ("delivered", "failed"):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'status' must be delivered or failed")
        reason = params.get("reason")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 2000):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'reason' must be a short string")
        with self.lock:
            return self.accepted.pop(delivery_id, None)
