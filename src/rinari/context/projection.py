"""Versioned, non-destructive provider projection of durable conversation history."""

from rinari.context.compact_state import CompactState
from rinari.context.keep import instruction_indexes, owner_written
from rinari.context.tokens import estimate_message_tokens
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


def select_tail(history, budget):
    """Keep the latest instruction and complete call/result blocks, or fail.

    The instruction is the owner's latest message (and a later one from a
    scheduled task or another agent), never the runtime note after it: the
    clock and state notes travel as user messages too, and taking the last
    user message for the instruction let a mid-turn compaction summarize the
    owner's request away while it kept a note. Everything after the
    instruction stays whenever it fits; otherwise the oldest rounds of the
    turn are summarized and the instruction goes first, word for word.
    """
    if not history:
        return 0, []
    keep = instruction_indexes(history)
    costs = [estimate_message_tokens(message) for message in history]
    suffix_cost = sum(costs)
    for cut in range(len(history)):
        kept = [index for index in keep if index < cut]
        cost = suffix_cost + sum(costs[index] for index in kept)
        if history[cut].role != "tool" and cost <= budget:
            return cut, [*(history[index] for index in kept), *history[cut:]]
        suffix_cost -= costs[cut]
    raise ContextPreparationError(
        "The latest user message and its tool results do not fit the context budget.",
        hint="Reduce the input or choose a model with a larger context window.",
    )


def latest_exchange(history):
    """Cut before the owner's latest message: what a manual compaction keeps.

    Runtime notes travel as user messages too (`origin.kind` harness, peer…);
    the exchange starts at the last message the owner wrote. A cut of 0 means
    there is nothing older to summarize.
    """
    owner = [i for i, m in enumerate(history) if owner_written(m)]
    cut = owner[-1] if owner else 0
    return cut, history[cut:]
