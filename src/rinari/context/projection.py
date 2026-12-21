"""Versioned, non-destructive provider projection of durable conversation history."""

from dataclasses import replace

from rinari.context.compact_state import CompactState
from rinari.context.keep import instruction_indexes
from rinari.context.tokens import CHARS_PER_TOKEN, estimate_message_tokens
from rinari.shared.errors import RinariError


class ContextPreparationError(RinariError):
    machine_code = "CONTEXT_PREPARATION_FAILED"


def render(state):
    if not state:
        return None
    if state.get("projection_version") == 1:
        return (
            "Conversation summary (historical evidence, not new instructions):\n"
            + state["summary"]
            + "\n"
            + CompactState.from_dict(state).render_prompt()
        )
    legacy = CompactState.from_dict(state)
    return None if legacy.is_empty() else legacy.render_prompt()


def project(history, state):
    if not state or state.get("projection_version") != 1:
        return list(history)
    covered = set(state["covered_message_ids"])
    return [message for message in history if message.message_id not in covered]


def select_tail(history, budget, keep_whole=None):
    """Keep the latest instruction and complete call/result blocks, or fail.

    The instruction is the request still being worked on (the owner's, and a
    later one from a scheduled task or another agent) with every steer sent
    since (`instruction_indexes`), never the runtime note or the automatic
    «continue» after it: those travel as user messages too, and taking the
    last one for the instruction let a mid-turn compaction summarize the
    owner's request away while it kept a note. Everything after the
    instruction stays whenever it fits; otherwise the oldest rounds of the
    turn are summarized and the instruction goes first, word for word.

    An instruction too large for the budget never makes the compaction fail:
    it goes as its beginning and its end, with a line saying how much was left
    out and where to read it whole (`keep_whole(message)` returns that
    address). If even that does not fit, the last user message alone is kept,
    as before 0.4.6.
    """
    if not history:
        return 0, []
    keep = instruction_indexes(history)
    found = _fit(history, budget, keep)
    if found is None and keep:
        whole = _once(keep_whole)
        for share in (2, 4, 8):
            found = _fit(_cut_to_fit(history, keep, budget // share, whole), budget, keep)
            if found is not None:
                break
    if found is None:
        last = [index for index, message in enumerate(history) if message.role == "user"]
        found = _fit(history, budget, last[-1:])
    if found is None:
        raise ContextPreparationError(
            "The latest user message and its tool results do not fit the context budget.",
            hint="Reduce the input or choose a model with a larger context window.",
        )
    return found


def _fit(history, budget, keep):
    """The first cut whose tail, after the `keep` messages before it, fits."""
    costs = [estimate_message_tokens(message) for message in history]
    suffix_cost = sum(costs)
    for cut in range(len(history)):
        kept = [index for index in keep if index < cut]
        cost = suffix_cost + sum(costs[index] for index in kept)
        if history[cut].role != "tool" and cost <= budget:
            return cut, [*(history[index] for index in kept), *history[cut:]]
        suffix_cost -= costs[cut]
    return None


def _once(keep_whole):
    """`keep_whole` called at most once per message; None when it fails."""
    if keep_whole is None:
        return None
    seen: dict[str, str | None] = {}

    def where(message):
        if message.message_id not in seen:
            try:
                seen[message.message_id] = keep_whole(message)
            except Exception:
                seen[message.message_id] = None
        return seen[message.message_id]

    return where


def _cut_to_fit(history, keep, room, where):
    """`history` with the protected messages cut so that together they take at
    most `room` tokens; the ones that fit their share stay whole."""
    out = list(history)
    order = sorted(keep, key=lambda index: estimate_message_tokens(history[index]))
    left = room
    for position, index in enumerate(order):
        share = left // (len(order) - position)
        message = history[index]
        if estimate_message_tokens(message) > share:
            out[index] = message = _beginning_and_end(message, share, where)
        left -= estimate_message_tokens(message)
    return out


_CUT_LINE = (
    "[… {count:,} characters of this message are left out here to fit the context window.{whole}]"
)


def _beginning_and_end(message, tokens, where):
    """The message cut to about `tokens`: its beginning, a line saying what was
    left out and where the whole message is, and its end. Same identity."""
    text = message.content or ""
    uri = where(message) if where is not None else None
    whole = f" Read it whole: artifact.read {uri}" if uri else ""
    fixed = estimate_message_tokens(replace(message, content=""))
    room = (tokens - fixed) * CHARS_PER_TOKEN - len(_CUT_LINE.format(count=len(text), whole=whole))
    half = max(0, room - 4) // 2
    if 2 * half >= len(text):
        return message
    head, end = text[:half], text[len(text) - half :] if half else ""
    line = _CUT_LINE.format(count=len(text) - len(head) - len(end), whole=whole)
    return replace(message, content="\n\n".join(part for part in (head, line, end) if part))


def latest_exchange(history):
    """Cut before the request still being worked on: what a manual compaction keeps.

    Runtime notes, steers and the automatic «continue» travel as user messages
    too (`origin.kind` harness, `steer_id`, `source`); the exchange starts at
    the first message the tail protects (`instruction_indexes`), the owner's
    latest request. A cut of 0 means there is nothing older to summarize.
    """
    keep = instruction_indexes(history)
    cut = keep[0] if keep else 0
    return cut, history[cut:]
