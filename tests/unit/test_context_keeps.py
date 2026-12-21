"""What every request keeps once trimming and compaction shaped it (lote 0.4.6).

The provider receives a projection of the conversation: settled tool results,
a summary in place of older messages. What must stay in force is checked on
that projection, never on the raw history behind it.
"""

from __future__ import annotations

from rinari.context.preparation import prepare
from rinari.context.projection import select_tail
from rinari.models.types import ChatMessage, ToolCall
from rinari.runtime.cancellation import CancellationToken
from tests.unit.test_context_preparation import setup


def _round(n: int, size: int = 900) -> list[ChatMessage]:
    call = ToolCall(id=f"c{n}", name="fs.read", arguments={"path": f"f{n}.py"})
    return [
        ChatMessage.assistant("", (call,)),
        ChatMessage.tool_result(f"c{n}", "fs.read", f"FILE{n} " + "y" * size),
    ]


def _clock() -> ChatMessage:
    return ChatMessage.harness("Local time now: 2026-12-20 10:00 (Sunday), UTC-06:00.", "clock")


# -- 1. the owner's instruction, not the note after it ------------------------------


def test_the_tail_keeps_the_owner_message_not_the_clock_note_after_it():
    owner = ChatMessage.user("Fix the parser: " + "keep the public API, " * 18)
    history = [
        ChatMessage.user("earlier request"),
        ChatMessage.assistant("done"),
        owner,
        _clock(),
        *_round(1, 1200),
        *_round(2, 40),
        ChatMessage.assistant("almost there"),
    ]
    from rinari.context.tokens import estimate_message_tokens

    # Everything from the owner's message on does not fit; from the clock on does.
    budget = sum(estimate_message_tokens(m) for m in history[3:]) + 5
    cut, tail = select_tail(history, budget)
    assert cut > history.index(owner)
    assert tail[0] is owner
    assert _clock().content not in [m.content for m in tail[:1]]
    assert sum(estimate_message_tokens(m) for m in tail) <= budget


def test_a_mid_turn_compaction_keeps_the_owner_message_word_for_word(app_ctx):
    service, ctx, caller, _calls, rebuild = setup(app_ctx)
    ctx.history.pop()  # the setup's own last message
    owner = ChatMessage.user("Rename the module and keep every import working. " * 12)
    ctx.history.extend([owner, _clock()])
    # More rounds than the retained tail holds: the cut has to fall inside the turn.
    for n in range(8):
        ctx.history.extend(_round(n, 700))
    events = []
    result = prepare(
        service,
        ctx,
        rebuild(ctx),
        caller,
        rebuild,
        lambda _e, payload: events.append(payload),
        CancellationToken(),
    )
    assert [e["status"] for e in events] == ["started", "completed"]
    # The cut fell inside the turn: older rounds of it went to the summary...
    assert "FILE0 " not in "".join(m.content or "" for m in ctx.history)
    # ...but the owner's request reached the request unchanged.
    assert owner in ctx.history
    sent = [m for m in result.messages if m.message_id == owner.message_id]
    assert [m.content for m in sent] == [owner.content]


def test_a_scheduled_instruction_after_the_owner_is_kept_too():
    from rinari.context.keep import instruction_indexes

    scheduled = ChatMessage(
        role="user",
        content="Run the nightly report",
        origin={"kind": "automation", "source": "schedule"},
    )
    history = [
        ChatMessage.user("hello"),
        ChatMessage.assistant("hi"),
        scheduled,
        _clock(),
        ChatMessage.harness("<turn-context>state</turn-context>", "turn-state"),
    ]
    assert instruction_indexes(history) == [0, 2]
