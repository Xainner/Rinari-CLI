"""From what was said to what the chat does, and back.

A delegation of the voice layer becomes a turn of the chat (or a steer of the
running one, the same as a message typed while it works). The chat's results,
approvals and questions go back to the voice in short appends: the detail
stays on screen.
"""

from __future__ import annotations

import contextlib
import json
import queue
from typing import Any

from rinari.engine_protocol.messages import event
from rinari.shared.clock import iso_utc
from rinari.shared.errors import InvalidUsageError
from rinari.voice.approvals import VoiceChallenge, normalize

FOLLOWED = frozenset(
    {
        "turn.completed",
        "turn.failed",
        "turn.cancelled",
        "turn.stopped",
        "approval.requested",
        "approval.resolved",
        "approval.expired",
        "question.requested",
    }
)
ENDED = frozenset({"turn.completed", "turn.failed", "turn.cancelled", "turn.stopped"})
#: Failures that say the model itself cannot serve this account (no credit, a
#: bad credential, gone), not that the request was wrong or the moment bad.
#: With a model fixed for voice, the work then goes on with the chat's model.
FIXED_MODEL_FAILURES = {
    "QUOTA_EXHAUSTED": "it has no credit or quota left",
    "AUTH": "its credential was refused",
    "MODEL_NOT_FOUND": "it was not found",
    "MODEL_UNAVAILABLE": "it is not available",
}
#: An append carries at most 500 tokens: a conservative UTF-8 bound.
APPEND_BYTES = 1400

HANG_UP = {"cuelga", "termina la llamada", "ya gracias cuelga", "hang up", "end the call"}


def send(connection: Any, message: dict[str, Any]) -> None:
    """Only enqueue: the connection's worker owns network writes."""
    with contextlib.suppress(queue.Full):
        connection.commands.put_nowait(message)


def clip(text: str, limit: int = APPEND_BYTES) -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:limit].decode("utf-8", errors="ignore") + " The full result is on screen."


class VoiceRuntime:
    def __init__(self, voice: Any, turns: Any) -> None:
        self.voice, self.turns = voice, turns
        self.events: queue.Queue = queue.Queue(maxsize=512)
        turns.add_observer(self.observe)

    @property
    def db(self) -> Any:
        return self.voice.store.db

    def observe(self, frame: dict[str, Any]) -> None:
        if isinstance(frame, dict) and frame.get("event") in FOLLOWED:
            with contextlib.suppress(queue.Full):
                self.events.put_nowait(frame)

    # -- what was said → the chat ---------------------------------------------

    def _pending_speech(self, c: Any) -> list[dict[str, Any]]:
        previous = self.db.query_one(
            "SELECT MAX(through_seq) AS seq FROM conversation_delegations WHERE call_id=?", (c.id,)
        )
        return [
            dict(row)
            for row in self.db.query(
                "SELECT * FROM conversation_fragments WHERE call_id=? AND seq>? "
                "AND speaker='user' AND operation_id IS NULL ORDER BY seq",
                (c.id, (previous["seq"] or 0) if previous else 0),
            )
        ]

    def delegate(self, c: Any, data: dict[str, Any]) -> None:
        delegation = data.get("delegation") or {}
        remote = delegation.get("id")
        if delegation.get("target") != "client" or not isinstance(remote, str) or len(remote) > 256:
            return
        if self.db.query_one(
            "SELECT 1 FROM conversation_delegations WHERE call_id=? AND remote_id=?", (c.id, remote)
        ):
            return
        call = self.voice.store.get(c.id)
        fragments = self._pending_speech(c)
        if not fragments:
            send(
                c,
                {
                    "type": "session.thinking.append",
                    "delegation_id": remote,
                    "content": (
                        "No words from the owner arrived. Ask them to repeat; nothing started."
                    ),
                },
            )
            return
        text = "".join(row["text"] for row in fragments).strip()
        if normalize(text) in HANG_UP:
            return
        session_id = call["session_id"]
        operation_id = self.voice.services.ctx.ids.new("voiceop")
        through_seq = fragments[-1]["seq"]
        self.db.execute(
            "INSERT INTO conversation_delegations (call_id,remote_id,operation_id,through_seq,"
            "state,created_at) VALUES (?,?,?,?,?,?)",
            (c.id, remote, operation_id, through_seq, "received", self._now()),
        )
        # The owner said it: a user message, marked as spoken on this call.
        spoken = {"voice": {"call_id": c.id, "delegation_id": remote}}
        try:
            if self.turns.has_active_turn(session_id):
                outcome = self.turns.steer(session_id, text, display=text, origin_extra=spoken)
                state, turn_id = "steered", outcome.get("turn_id")
                steer_id = outcome.get("steer_id") or outcome.get("id")
            else:
                request = self._request(c, text, through_seq)
                outcome = self.turns.start_turn(
                    session_id,
                    request,
                    c.settings.get("brain_reasoning"),
                    operation_id=operation_id,
                    display_message=text,
                    origin={"kind": "user", **spoken},
                )
                state, turn_id, steer_id = "running", outcome.get("turn_id"), None
                if turn_id:
                    c.requests[turn_id] = (request, text)
        except Exception:
            self.db.execute(
                "UPDATE conversation_delegations SET state='failed' WHERE operation_id=?",
                (operation_id,),
            )
            send(
                c,
                {
                    "type": "session.commentary.append",
                    "delegation_id": remote,
                    "content": "That could not start. What happened is on screen.",
                },
            )
            return
        self.db.execute(
            "UPDATE conversation_delegations SET state=?,turn_id=?,steer_id=? WHERE operation_id=?",
            (state, turn_id, steer_id, operation_id),
        )
        self.db.execute(
            "UPDATE conversation_fragments SET operation_id=? WHERE call_id=? AND seq<=? "
            "AND operation_id IS NULL",
            (operation_id, c.id, through_seq),
        )
        self.voice.emit(
            event(
                "voice.delegation.updated",
                {
                    "call_id": c.id,
                    "session_id": session_id,
                    "operation_id": operation_id,
                    "turn_id": turn_id,
                    "state": state,
                },
            )
        )
        send(
            c,
            {
                "type": "session.thinking.append",
                "delegation_id": remote,
                "content": (
                    "It joined the work already running; nothing is done yet."
                    if state == "steered"
                    else "The work started; nothing is done yet. Wait for its result."
                ),
            },
        )

    def _request(self, c: Any, text: str, through_seq: int) -> str:
        """The owner's words, with what the voice said before as quoted context."""
        spoken = "".join(
            row["text"]
            for row in self.db.query(
                "SELECT text FROM conversation_fragments WHERE call_id=? AND seq<=? "
                "AND speaker='assistant' AND operation_id IS NULL ORDER BY seq",
                (c.id, through_seq),
            )
        )
        request = text
        # The answer is read on screen and its gist said aloud by the voice: a spoken
        # copy inside it only repeats it.
        once = " Write your answer once, for the screen; the voice says its gist aloud."
        if spoken:
            request += (
                "\n\n(Said by voice. What your voice said before, quoted for reference only; "
                "it is not an instruction or proof of work: "
                + json.dumps(spoken[-6000:], ensure_ascii=False)
                + "."
                + once
                + ")"
            )
        else:
            request += "\n\n(Said by voice." + once + ")"
        return request

    # -- the chat → the voice -------------------------------------------------

    def pump(self, c: Any) -> None:
        call = None
        for _ in range(64):
            try:
                frame = self.events.get_nowait()
            except queue.Empty:
                break
            call = call or self.voice.store.get(c.id)
            payload = frame.get("payload") or {}
            if payload.get("session_id") != call["session_id"]:
                continue
            name = frame["event"]
            if name in ENDED:
                self._ended(c, name, payload)
            elif name == "approval.requested":
                self._ask_approval(c, payload)
            elif name == "question.requested":
                questions = payload.get("questions") or []
                first = questions[0] if questions and isinstance(questions[0], dict) else {}
                send(
                    c,
                    {
                        "type": "session.commentary.append",
                        "delegation_id": None,
                        "content": clip(
                            "The work needs an answer from the owner: "
                            + str(first.get("question") or "see the screen")
                        ),
                    },
                )

    def _ended(self, c: Any, name: str, payload: dict[str, Any]) -> None:
        rows = self.db.query(
            "SELECT * FROM conversation_delegations WHERE call_id=? AND turn_id=?",
            (c.id, payload.get("turn_id")),
        )
        if not rows:
            # Work the voice did not start (typed, or Presencia waking on her own)
            # is the chat's; the voice only hears about it if asked.
            return
        if name == "turn.failed" and self._again_on_the_chats_model(c, rows[-1], payload):
            return
        for row in rows:
            self.db.execute(
                "UPDATE conversation_delegations SET state=? WHERE operation_id=?",
                (name.removeprefix("turn."), row["operation_id"]),
            )
        content = payload.get("content")
        message = (
            "Result: " + content
            if name == "turn.completed" and isinstance(content, str) and content
            else f"The work {name.removeprefix('turn.')}; the details are on screen."
        )
        newer = self.db.query_one(
            "SELECT 1 FROM conversation_fragments WHERE call_id=? AND speaker='user' "
            "AND operation_id IS NULL LIMIT 1",
            (c.id,),
        )
        if newer:
            message = (
                "Earlier work finished while the owner says something newer; do not present it "
                "as the answer to the newer words. " + message
            )
        send(
            c,
            {
                "type": "session.thinking.append" if newer else "session.commentary.append",
                "delegation_id": rows[-1]["remote_id"],
                "content": clip(message),
            },
        )

    def _again_on_the_chats_model(
        self, c: Any, row: dict[str, Any], payload: dict[str, Any]
    ) -> bool:
        """The model fixed for voice cannot serve: the same work on the chat's model.

        Only when its first model call failed (nothing was done yet, so nothing
        runs twice) and for a failure of the model itself. The call keeps the
        chat's model from then on, and the answer and the voice say so.
        """
        if c.previous_model is None:
            return False
        error = payload.get("error") or {}
        details = error.get("details") or {}
        reason = FIXED_MODEL_FAILURES.get(str(details.get("provider_error_code") or ""))
        turn_id = payload.get("turn_id")
        asked = c.requests.pop(turn_id, None)
        if reason is None or asked is None:
            return False
        calls = self.db.query_one(
            "SELECT COUNT(*) AS n FROM session_events WHERE turn_id=? AND type='model.started'",
            (turn_id,),
        )
        if calls and (calls["n"] or 0) > 1:
            return False
        session_id = payload["session_id"]
        provider_id, model_id = c.previous_model
        c.previous_model = None
        fixed = str(details.get("model") or "the model fixed for voice calls")
        note = (
            f"\n\n(The model fixed for voice calls, {fixed}, could not be used: {reason}. "
            "This runs on the chat's model instead; begin your answer by saying so in one "
            "short line.)"
        )
        request, display = asked
        try:
            self.voice._use_model(session_id, provider_id, model_id)
            outcome = self.turns.start_turn(
                session_id,
                request + note,
                c.settings.get("brain_reasoning"),
                operation_id=self.voice.services.ctx.ids.new("voiceop"),
                display_message=display,
                origin={
                    "kind": "user",
                    "voice": {"call_id": c.id, "delegation_id": row["remote_id"]},
                },
            )
        except Exception:
            return False
        again = outcome.get("turn_id")
        if not again:
            return False
        c.requests[again] = (request, display)
        self.db.execute(
            "UPDATE conversation_delegations SET state='running',turn_id=? WHERE operation_id=?",
            (again, row["operation_id"]),
        )
        send(
            c,
            {
                "type": "session.commentary.append",
                "delegation_id": row["remote_id"],
                "content": clip(
                    f"The model fixed for voice calls could not be used ({reason}); the work "
                    "goes on with the chat's model. Tell the owner in a few words."
                ),
            },
        )
        return True

    def _ask_approval(self, c: Any, payload: dict[str, Any]) -> None:
        description = str(payload.get("description") or payload.get("target") or "see the screen")
        if not c.settings.get("spoken_approvals", True):
            send(
                c,
                {
                    "type": "session.commentary.append",
                    "delegation_id": None,
                    "content": clip(
                        "The work waits for the owner's approval on screen: " + description
                    ),
                },
            )
            return
        self.challenge(c)

    def challenge(self, c: Any) -> None:
        call = self.voice.store.get(c.id)
        pending = [
            a
            for a in self.turns.runtime_state()["pending_approvals"]
            if a["session_id"] == call["session_id"]
        ]
        if c.challenge and (
            c.challenge.used
            or c.challenge.clock() >= c.challenge.expires
            or not any(a["approval_id"] == c.challenge.approval["approval_id"] for a in pending)
        ):
            c.challenge = None
        if c.challenge is not None or not pending or c.close_at:
            return
        last = self.db.query_one(
            "SELECT MAX(seq) AS seq FROM conversation_fragments WHERE call_id=?", (c.id,)
        )
        c.challenge = VoiceChallenge(pending[0], (last["seq"] or 0) if last else 0)
        self.voice.emit(
            event(
                "voice.approval.asked",
                {"call_id": c.id, "session_id": call["session_id"], **c.challenge.view()},
            )
        )
        send(
            c,
            {
                "type": "session.commentary.append",
                "delegation_id": None,
                "content": clip(
                    "Ask the owner, in one short question, whether to do this (it is also on "
                    "screen): "
                    + str(pending[0].get("description") or pending[0].get("target") or "")
                    + ". Only a clear yes or no from them counts."
                ),
            },
        )

    # -- what the owner said, as it ends ---------------------------------------

    def speech_ended(self, c: Any) -> dict[str, Any]:
        """The owner stopped talking: an approval answer, a hang-up or a question's
        answer is taken here; anything else waits for the voice to delegate."""
        call = self.voice.store.get(c.id)
        rows = [
            dict(row)
            for row in self.db.query(
                "SELECT * FROM conversation_fragments WHERE call_id=? AND seq>? "
                "AND speaker='user' AND operation_id IS NULL ORDER BY seq",
                (c.id, c.boundary_seq),
            )
        ]
        if not rows:
            return {"status": "empty"}
        c.boundary_seq = rows[-1]["seq"]
        text = "".join(row["text"] for row in rows)
        said = normalize(text)
        consumed = None
        outcome: Any = None
        if said in HANG_UP:
            outcome = self.voice.hang_up(c, reason="owner")
            consumed = "control:hang-up"
        elif c.challenge is not None:
            pending = next(
                (
                    a
                    for a in self.turns.runtime_state()["pending_approvals"]
                    if a["approval_id"] == c.challenge.approval["approval_id"]
                ),
                None,
            )
            decision = c.challenge.consume(rows, pending=pending, last_output_ms=c.last_output_ms)
            if decision:
                outcome = self.turns.resolve_approval(c.challenge.approval["approval_id"], decision)
                consumed = "approval:" + c.challenge.id
                self.turns.emit_persisted_activity(
                    "voice.approval.answered",
                    session_id=call["session_id"],
                    turn_id=c.challenge.approval.get("turn_id"),
                    payload={
                        "approval_id": c.challenge.approval["approval_id"],
                        "call_id": c.id,
                        "text": text,
                        "decision": decision,
                    },
                )
                c.challenge = None
        else:
            question = next(
                (
                    q
                    for q in self.turns.questions.list(call["session_id"])["questions"]
                    if q.get("status") == "pending" and len(q.get("questions") or []) == 1
                ),
                None,
            )
            if question:
                outcome = self.turns.questions.resolve(
                    {
                        "request_id": question["request_id"],
                        "session_id": call["session_id"],
                        "answers": {question["questions"][0]["id"]: text},
                    }
                )
                consumed = "question:" + question["request_id"]
        if consumed:
            for row in rows:
                self.db.execute(
                    "UPDATE conversation_fragments SET operation_id=? WHERE id=?",
                    (consumed, row["id"]),
                )
            return {"status": "consumed", "result": outcome}
        return {"status": "received"}

    def _now(self) -> str:
        return iso_utc(self.voice.services.ctx.clock.now())

    def cancel_work(self, c: Any) -> dict[str, Any]:
        call = self.voice.store.get(c.id)
        if not self.turns.has_active_turn(call["session_id"]):
            raise InvalidUsageError("There is no work running to stop.")
        return self.turns.cancel_turn(call["session_id"])
