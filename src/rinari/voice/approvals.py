"""Spoken consent, bound to one pending approval of the chat.

With spoken approvals on (Ajustes → Conversación), the voice asks the
question shown on the card and the owner answers in plain words («sí,
mándalo», «no»). An answer counts only when it:
- is the owner's (user transcript), said after the question was asked and
  after the voice stopped talking, so the voice's own echo never approves;
- comes within 30 s of the question;
- is a clear yes or no, and nothing else.
It approves that one operation once; the card keeps working too.
"""

from __future__ import annotations

import secrets
import time
import unicodedata
from typing import Any

WINDOW_S = 30.0
# After the voice stops talking, how long its echo may still arrive.
ECHO_MS = 300

YES = {
    "si",
    "si dale",
    "dale",
    "hazlo",
    "si hazlo",
    "si mandalo",
    "mandalo",
    "si mandala",
    "si envialo",
    "envialo",
    "si adelante",
    "adelante",
    "autorizo",
    "si autorizo",
    "si por favor",
    "claro",
    "si claro",
    "yes",
    "yes do it",
    "do it",
    "go ahead",
    "yes go ahead",
    "send it",
    "yes send it",
    "approve",
    "i approve",
}
NO = {
    "no",
    "no gracias",
    "no lo hagas",
    "mejor no",
    "no lo mandes",
    "cancela",
    "cancelalo",
    "rechazalo",
    "no espera",
    "espera",
    "no do not",
    "dont",
    "dont do it",
    "do not do it",
    "cancel",
    "deny",
    "no thanks",
    "wait",
}


def normalize(text: str) -> str:
    return " ".join(
        "".join(
            c
            for c in unicodedata.normalize("NFKD", text.lower())
            if not unicodedata.combining(c) and (c.isalnum() or c.isspace())
        ).split()
    )


class VoiceChallenge:
    def __init__(self, approval: dict[str, Any], after_seq: int, *, clock=time.monotonic) -> None:
        self.approval = dict(approval)
        self.after_seq = after_seq
        self.clock = clock
        self.expires = clock() + WINDOW_S
        self.used = False
        self.id = secrets.token_hex(16)

    def consume(
        self,
        fragments: list[dict[str, Any]],
        *,
        pending: dict[str, Any] | None,
        last_output_ms: float,
    ) -> str | None:
        if self.used or self.clock() >= self.expires or pending is None:
            return None
        for key in ("approval_id", "turn_id", "session_id"):
            if pending.get(key) != self.approval.get(key):
                return None
        if not fragments or any(
            f["speaker"] != "user" or f["seq"] <= self.after_seq for f in fragments
        ):
            return None
        # Unknown timing, or speech that starts while the voice may still echo: not the owner.
        if any(f.get("start_ms") is None or f.get("end_ms") is None for f in fragments):
            return None
        if min(f["start_ms"] for f in fragments) <= last_output_ms + ECHO_MS:
            return None
        text = normalize("".join(f["text"] for f in fragments))
        decision = "allow_once" if text in YES else "deny" if text in NO else None
        choices = pending.get("choices") or ["allow_once", "deny"]
        if decision is None or decision not in choices:
            return None
        self.used = True
        return decision

    def view(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "approval_id": self.approval["approval_id"],
            "session_id": self.approval["session_id"],
            "turn_id": self.approval.get("turn_id"),
            "expires_in_seconds": max(0.0, self.expires - self.clock()),
        }
