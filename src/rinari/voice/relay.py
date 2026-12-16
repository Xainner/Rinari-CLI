"""The Engine's end of a call whose media the app carries over the layer's
own WebSocket (ElevenLabs Agents).

The app holds the signed WebSocket for the audio and relays the rest to the
Engine (`voice.call.relay`): transcripts, tool calls, the start and the end.
This socket turns those into the events the voice service already handles
for GPT-Live, and turns the service's messages back into the layer's, which
the app sends (`voice.call.relay` event). So delegation, spoken approvals,
the cap and the transcript in the chat work the same on every layer.
"""

from __future__ import annotations

import contextlib
import json
import queue
import time
from typing import Any

from rinari.engine_protocol.messages import event
from rinari.voice.layers import DELEGATE_TOOL

#: What the Engine says inside the conversation starts with this, so the voice
#: never takes it for the owner's words (see RULES).
MARK = "[rinari]"
RULES = f"""## Messages from Rinari

Messages that start with {MARK} come from Rinari's side of the call (the result of \
delegated work, an approval to ask, the call itself), not from the owner. Act on them and \
speak to the owner in your own words; never read the marker aloud."""

#: A tool call the service did not answer is answered by now, so the voice never waits.
TOOL_ANSWER_S = 3.0
#: How often the call's running time is counted (the layer reports no usage).
USAGE_EVERY_S = 15.0
#: After asking the app to close, wait this long for its report.
CLOSE_WAIT_S = 3.0
MAX_EVENT_BYTES = 65536


def history_text(history: list[dict[str, Any]]) -> str:
    """The opening history as prompt text: the layer takes no input messages."""
    lines = []
    for message in history:
        role = message.get("role")
        text = "".join(
            part.get("text", "")
            for part in message.get("content") or []
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ).strip()
        if not text:
            continue
        who = {"user": "Owner", "assistant": "You"}.get(role, "Rinari")
        lines.append(f"{who}: {text}")
    return "## Before this call\n\n" + "\n".join(lines) if lines else ""


class RelaySocket:
    """send/recv/close like a control connection, over the app's relay."""

    def __init__(self, emit: Any, call_id: str, *, clock: Any = time.monotonic) -> None:
        self.emit, self.call_id, self.clock = emit, call_id, clock
        self.inbound: queue.Queue = queue.Queue(maxsize=512)
        self.pending: dict[str, float] = {}
        self.started: float | None = None
        self.last_usage = 0.0
        self.close_asked: float | None = None
        self.closed = False

    # -- the app → the Engine ---------------------------------------------------

    def feed(self, events: Any) -> int:
        if not isinstance(events, list) or len(events) > 64:
            raise ValueError("Invalid relayed events.")
        taken = 0
        for item in events:
            if not isinstance(item, dict) or len(json.dumps(item)) > MAX_EVENT_BYTES:
                continue
            translated = self._inbound(item)
            if translated is not None:
                with contextlib.suppress(queue.Full):
                    self.inbound.put_nowait(translated)
                    taken += 1
        return taken

    def _inbound(self, item: dict[str, Any]) -> dict[str, Any] | None:
        kind = item.get("type")
        if kind == "conversation_initiation_metadata":
            meta = item.get("conversation_initiation_metadata_event") or {}
            if self.started is None:
                self.started = self.last_usage = self.clock()
            remote = meta.get("conversation_id") if isinstance(meta, dict) else None
            return {
                "type": "session.started",
                "remote_id": remote if isinstance(remote, str) and len(remote) <= 256 else None,
            }
        if kind == "user_transcript":
            body = item.get("user_transcription_event") or {}
            text = body.get("user_transcript") if isinstance(body, dict) else None
            if not isinstance(text, str) or not text.strip() or text.lstrip().startswith(MARK):
                return None
            return self._fragment("session.input_transcript.delta", "u", body, text)
        if kind == "agent_response":
            body = item.get("agent_response_event") or {}
            text = body.get("agent_response") if isinstance(body, dict) else None
            if not isinstance(text, str) or not text.strip():
                return None
            return self._fragment("session.output_transcript.delta", "a", body, text)
        if kind == "client_tool_call":
            body = item.get("client_tool_call") or {}
            call_id = body.get("tool_call_id") if isinstance(body, dict) else None
            if not isinstance(call_id, str) or not call_id or len(call_id) > 256:
                return None
            if body.get("tool_name") != DELEGATE_TOOL:
                self._out(
                    {
                        "type": "client_tool_result",
                        "tool_call_id": call_id,
                        "result": "There is no such tool; delegate the task instead.",
                        "is_error": True,
                    }
                )
                return None
            self.pending[call_id] = self.clock()
            return {
                "type": "session.delegation.created",
                "event_id": "el-t-" + call_id,
                "delegation": {"id": call_id, "target": "client"},
            }
        if kind == "session.closed":
            reason = item.get("reason")
            return self._closed(str(reason)[:80] if isinstance(reason, str) else None)
        if kind == "error":
            return {"type": "error"}
        return None

    def _fragment(self, kind: str, prefix: str, body: dict, text: str) -> dict[str, Any] | None:
        event_id = body.get("event_id")
        if type(event_id) is not int and not isinstance(event_id, str):
            return None
        # A whole utterance per event: the service joins fragments as they come.
        return {"type": kind, "event_id": f"el-{prefix}-{event_id}", "delta": text.strip() + " "}

    def _closed(self, reason: str | None) -> dict[str, Any]:
        self.closed = True
        return {"type": "session.closed", "reason": reason, "usage": self._usage()}

    def _usage(self) -> dict[str, Any]:
        seconds = max(0.0, self.clock() - self.started) if self.started is not None else 0.0
        return {"seconds": round(seconds, 1), "standby_seconds": 0.0}

    # -- control-connection interface -----------------------------------------

    def recv(self, timeout: float) -> str:
        try:
            item = self.inbound.get(timeout=timeout)
        except queue.Empty:
            item = self._tick()
            if item is None:
                if self.closed:
                    raise ConnectionError("closed") from None
                raise TimeoutError from None
        return json.dumps(item, ensure_ascii=False)

    def _tick(self) -> dict[str, Any] | None:
        now = self.clock()
        for call_id, since in list(self.pending.items()):
            if now - since >= TOOL_ANSWER_S:
                self._answer(call_id, "Noted.")
        if (
            self.close_asked is not None
            and not self.closed
            and now - self.close_asked > CLOSE_WAIT_S
        ):
            return self._closed("app")
        if self.started is not None and not self.closed and now - self.last_usage >= USAGE_EVERY_S:
            self.last_usage = now
            return {"type": "session.usage.updated", "usage": self._usage()}
        return None

    def send(self, text: str) -> None:
        if self.closed:
            raise ConnectionError("closed")
        message = json.loads(text)
        kind = message.get("type")
        content = message.get("content") if isinstance(message.get("content"), str) else ""
        delegation = message.get("delegation_id")
        if kind in {"session.thinking.append", "session.commentary.append"} and (
            delegation in self.pending
        ):
            self._answer(delegation, content)
        elif kind == "session.thinking.append":
            self._out({"type": "contextual_update", "text": f"{MARK} {content}"})
        elif kind in {"session.commentary.append", "session.instructions.append"}:
            self._out({"type": "user_message", "text": f"{MARK} {content}"})
        elif kind == "session.close":
            self.close_asked = self.clock()
            self._out({"type": "rinari.close"})
        elif kind in {"session.input_audio.mute", "session.input_audio.unmute"}:
            self._out({"type": "rinari." + kind.rsplit(".", 1)[1]})

    def _answer(self, call_id: str, content: str) -> None:
        self.pending.pop(call_id, None)
        self._out(
            {
                "type": "client_tool_result",
                "tool_call_id": call_id,
                "result": content or "Noted.",
                "is_error": False,
            }
        )

    def _out(self, message: dict[str, Any]) -> None:
        self.emit(event("voice.call.relay", {"call_id": self.call_id, "messages": [message]}))

    def close(self) -> None:
        self.closed = True
