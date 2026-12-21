"""Old tool observations, settled into short notes in the model request.

Every model call used to resend every earlier tool result in full: in real
sessions one file read was sent again 94 times in a turn, and resent
observations were the single largest share of input tokens. The model rarely
needs the raw text of a read it acted on many steps ago, and it can always
read it again.

This only shapes the request. The persisted history keeps every result, and
compaction still decides what the conversation remembers.

When settling happens (F45, plan 0.4.0 v3). Moving the boundary rewrites the
middle of the request, and everything after it is read again: a small cache
loss in the cloud, tens of thousands of tokens of prefill on a local model.
So, like Anthropic's context editing (`trigger` + `clear_at_least`), nothing
settles while the request fits comfortably; once it passes SETTLE_AT of the
window, the old rounds settle in one jump down to SETTLE_TO, and the boundary
stays there until the next crossing. Without a known window the old fixed
blocks of rounds remain, as a fallback.

A jump that cannot reach SETTLE_TO (the newest rounds alone weigh more) left
the request above SETTLE_AT, so the next call moved the boundary one more
round, and the next: a cache break on every call of a long session (audit
2026-11 B1, seen in the Engine log as dozens of «resent differently» in a
row). After a jump the boundary now waits until the request grows REARM of
the window past where the jump left it; compaction takes over before that
matters.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace

from rinari.models.types import ChatMessage

# The newest rounds stay intact: the model is still reasoning about them.
KEEP_ROUNDS = 8
# Older rounds settle this many at a time (one cache break per block).
BLOCK_ROUNDS = 8
# Short results cost little and often carry the whole answer: kept.
MIN_CHARS = 1200
# Settle only past this share of the context window, then down to the other
# in one jump (F45): one cache break every long while, not one per block.
SETTLE_AT = 0.60
SETTLE_TO = 0.35
# After a jump, how much more of the window the request must grow before the
# boundary moves again (B1): one cache break per this much work, not per call.
REARM = 0.10

_REFERENCE = re.compile(r"artifact://[^\s\"'`)\]}]+")
#: A result that never said whether it took effect (tools.outcome).
_UNKNOWN_OUTCOME = re.compile(r'"outcome"\s*:\s*"unknown"')

#: Source of the harness state notes kept in the conversation (F42).
_TURN_STATE = "turn-state"
_SUPERSEDED_STATE = (
    "<turn-context>[An earlier state from the Rinari harness, replaced by the newer "
    "notes after it.]</turn-context>"
)


class SettleState:
    """Where this conversation's settled part ends, kept between calls (F45).

    The boundary is a history index; the id of the message just before it is
    remembered, so a history rewritten by compaction starts over at 0 while
    the same history restored in the next turn keeps it. The session keeps
    it between turns (`to_json`), because the desktop builds a runtime per
    turn and a boundary decided again each turn would move the prefix.
    """

    def __init__(self) -> None:
        self.boundary = 0
        self._anchor: str | None = None
        #: Estimated request size right after the last jump (B1).
        self.settled_used: int | None = None
        #: Whether the boundary follows context pressure (the window is known).
        self.by_pressure = False

    def current(self, history: Sequence[ChatMessage]) -> int:
        if self.boundary and not self.peek(history):
            self.boundary, self._anchor, self.settled_used = 0, None, None
        return self.boundary

    def peek(self, history: Sequence[ChatMessage]) -> int:
        """The boundary for this history, without forgetting it when it does
        not match (a reader, like the summarizer, must not move it)."""
        if not self.boundary:
            return 0
        if self.boundary > len(history) or history[self.boundary - 1].message_id != self._anchor:
            return 0
        return self.boundary

    def move_to(
        self, boundary: int, history: Sequence[ChatMessage], *, used: int | None = None
    ) -> None:
        self.boundary = boundary
        self._anchor = history[boundary - 1].message_id if boundary else None
        self.settled_used = used if boundary else None

    def to_json(self) -> dict:
        data: dict = {"boundary": self.boundary, "anchor": self._anchor}
        if self.settled_used is not None:
            data["used"] = self.settled_used
        return data

    @classmethod
    def from_json(cls, data) -> SettleState:
        state = cls()
        if isinstance(data, dict) and isinstance(data.get("boundary"), int):
            anchor = data.get("anchor")
            if data["boundary"] > 0 and isinstance(anchor, str):
                state.boundary, state._anchor = data["boundary"], anchor
                used = data.get("used")
                if isinstance(used, int) and not isinstance(used, bool) and used >= 0:
                    state.settled_used = used
        return state


def plan_boundary(
    history: Sequence[ChatMessage],
    state: SettleState,
    *,
    window_tokens: int | None,
    fixed_tokens: int = 0,
    keep_rounds: int = KEEP_ROUNDS,
    min_chars: int = MIN_CHARS,
    settle_at: float = SETTLE_AT,
    settle_to: float = SETTLE_TO,
    rearm: float = REARM,
) -> int:
    """The boundary for the next request: unchanged until the request passes
    `settle_at` of the window, then moved once so it drops to `settle_to`.
    After a jump it moves again only once the request grew `rearm` of the
    window past where the jump left it (B1).

    `fixed_tokens` is what the request carries besides the history (system
    prompt, tools). Without a known window the fixed blocks of rounds apply.
    """
    if not window_tokens or window_tokens <= 0:
        state.by_pressure = False
        return settled_boundary(history, keep_rounds=keep_rounds)
    state.by_pressure = True
    from rinari.context.tokens import estimate_message_tokens

    boundary = state.current(history)
    sizes = [estimate_message_tokens(message) for message in history]
    superseded = superseded_states(history)
    settled = [
        estimate_message_tokens(replace(message, content=_note(message)))
        if message.role == "tool" and len(message.content or "") >= min_chars
        else estimate_message_tokens(replace(message, content=_SUPERSEDED_STATE))
        if index in superseded
        else size
        for index, (message, size) in enumerate(zip(history, sizes, strict=True))
    ]
    used = fixed_tokens + sum(settled[:boundary]) + sum(sizes[boundary:])
    trigger = settle_at * window_tokens
    if boundary and state.settled_used is not None:
        trigger = max(trigger, state.settled_used + rearm * window_tokens)
    if used < trigger:
        return boundary
    rounds = [i for i, m in enumerate(history) if m.role == "assistant" and m.tool_calls]
    movable = rounds[: max(0, len(rounds) - keep_rounds)]
    target = settle_to * window_tokens
    moved = boundary
    for candidate in movable:
        if candidate <= moved:
            continue
        used -= sum(sizes[moved:candidate]) - sum(settled[moved:candidate])
        moved = candidate
        if used <= target:
            break
    if moved != boundary:
        state.move_to(moved, history, used=used)
    return moved


def settle_old_observations(
    history: Sequence[ChatMessage],
    *,
    boundary: int | None = None,
    keep_rounds: int = KEEP_ROUNDS,
    block_rounds: int = BLOCK_ROUNDS,
    min_chars: int = MIN_CHARS,
) -> list[ChatMessage]:
    """The history with large results of old tool rounds replaced by a note.

    `boundary` comes from `plan_boundary`; without it the fixed blocks apply.
    """
    if boundary is None:
        boundary = settled_boundary(history, keep_rounds=keep_rounds, block_rounds=block_rounds)
    if not boundary:
        return list(history)
    superseded = {index for index in superseded_states(history) if index < boundary}
    result: list[ChatMessage] = []
    for index, message in enumerate(history):
        if index < boundary and message.role == "tool" and len(message.content or "") >= min_chars:
            message = replace(message, content=_note(message))
        elif index in superseded:
            # A state note whose every part a newer note carries (B6).
            message = replace(message, content=_SUPERSEDED_STATE)
        result.append(message)
    return result


def superseded_states(history: Sequence[ChatMessage]) -> set[int]:
    """Indexes of harness state notes that newer ones fully replace (B6).

    A full note (or one from before notes said their parts) replaces all the
    ones before it; an update replaces the parts it carries. Settled with the
    old rounds, so moving the boundary is also when old copies shrink.
    """
    later: set[str] = set()
    replaced_all = False
    found: set[int] = set()
    for index in range(len(history) - 1, -1, -1):
        origin = history[index].origin or {}
        if origin.get("source") != _TURN_STATE:
            continue
        segments = origin.get("segments")
        keys = {str(key) for key in segments} if isinstance(segments, dict) else None
        if replaced_all or (keys is not None and keys <= later):
            found.add(index)
        if keys is None or origin.get("full"):
            replaced_all = True
        else:
            later |= keys
    return found


def settled_boundary(
    history: Sequence[ChatMessage],
    *,
    keep_rounds: int = KEEP_ROUNDS,
    block_rounds: int = BLOCK_ROUNDS,
) -> int:
    """Index of the first message the next request keeps intact (0: all of them).

    Large tool results before it are settled into a note. The read cache asks
    the same question so it never points the model at text it no longer sees.
    """
    rounds = [i for i, m in enumerate(history) if m.role == "assistant" and m.tool_calls]
    settled = max(0, (len(rounds) - keep_rounds) // block_rounds * block_rounds)
    # Tool results answer the round before them; everything before the first
    # kept round belongs to a settled one.
    return rounds[settled] if settled else 0


def kept_intact(
    message: ChatMessage, index: int, boundary: int, min_chars: int = MIN_CHARS
) -> bool:
    """Whether the message at `index` reaches the next request unchanged."""
    return index >= boundary or message.role != "tool" or len(message.content or "") < min_chars


def _note(message: ChatMessage) -> str:
    text = message.content or ""
    references = list(dict.fromkeys(_REFERENCE.findall(text)))[:3]
    note = (
        f"[Earlier result of {message.name or 'a tool'} ({len(text)} characters) left out "
        "of this request to save context; you already acted on it. Read it again if you need "
        "its exact content; never repeat an action to see its result."
    )
    if _UNKNOWN_OUTCOME.search(text):
        note += " It never said whether it took effect: check that before repeating it."
    if references:
        note += " Full output: " + ", ".join(references) + " (artifact.read)."
    return note + "]"
