"""Audit 2026-11 B6: the harness state in the conversation carries only what changed."""

from __future__ import annotations

from rinari.context.settle import settle_old_observations, superseded_states
from rinari.models.types import ChatMessage, ToolCall
from rinari.prompts.assembler import PromptBundle, known_turn_state


def _bundle(**blocks: str) -> PromptBundle:
    items = tuple((key, f"## {key}\n{text}") for key, text in blocks.items())
    return PromptBundle(
        system_prompt="system",
        history=(),
        turn_context="\n\n".join(block for _, block in items),
        turn_blocks=items,
    )


def test_the_first_note_is_whole_and_later_ones_carry_only_what_changed() -> None:
    history: list[ChatMessage] = [ChatMessage.user("hola")]
    memory = "- Prefers concise answers\n" + "- a long record\n" * 400

    first = _bundle(memory=memory, tasks="step 1 of 3", environment="branch: main")
    note = first.turn_state_update(history)
    assert note is not None and note.origin["full"] is True
    assert "Prefers concise answers" in note.content and "step 1 of 3" in note.content
    history.append(note)

    # Nothing changed: nothing new in the conversation.
    assert first.turn_state_update(history) is None

    # A finished step resent the whole block, memory included, before.
    second = _bundle(memory=memory, tasks="step 2 of 3", environment="branch: main")
    update = second.turn_state_update(history)
    assert update is not None and "full" not in update.origin
    assert "step 2 of 3" in update.content
    assert "Prefers concise answers" not in update.content
    assert len(update.content) < 400
    assert list(update.origin["segments"]) == ["tasks"]
    history.append(update)
    assert second.turn_state_update(history) is None

    # A part that is gone is named, so the model stops relying on it.
    third = _bundle(memory=memory, tasks="step 2 of 3")
    gone = third.turn_state_update(history)
    assert gone is not None and "No longer current: environment." in gone.content
    history.append(gone)
    assert "environment" not in known_turn_state(history)
    assert third.turn_state_update(history) is None


def test_a_compacted_history_or_an_old_note_gets_the_whole_state_again() -> None:
    state = _bundle(memory="- uses pytest", tasks="step 1")
    # A note from before updates said nothing of its parts.
    old = ChatMessage.harness("<turn-context>whole state</turn-context>", "turn-state")
    again = state.turn_state_update([ChatMessage.user("hola"), old])
    assert again is not None and again.origin["full"] is True

    # Compaction kept only a later update: the memory note is not there.
    update = _bundle(memory="- uses pytest", tasks="step 2").turn_state_update([again])
    assert update is not None and list(update.origin["segments"]) == ["tasks"]
    after = state.turn_state_update([ChatMessage.user("summary"), update])
    assert after is not None and "uses pytest" in after.content


def test_old_state_notes_shrink_with_the_old_rounds_only_when_fully_replaced() -> None:
    whole = _bundle(memory="- uses pytest", tasks="step 1").turn_state_update([])
    assert whole is not None
    history = [ChatMessage.user("go"), whole]
    for i in range(3):
        call = ToolCall(id=f"c{i}", name="fs.read", arguments={"path": f"f{i}"})
        history += [
            ChatMessage.assistant("", (call,)),
            ChatMessage.tool_result(f"c{i}", "fs.read", "x"),
        ]
    tasks = _bundle(memory="- uses pytest", tasks="step 2").turn_state_update(history)
    assert tasks is not None
    history.append(tasks)
    # Only the tasks were replaced: the first note still holds the memory.
    assert superseded_states(history) == set()
    memory = _bundle(memory="- uses ruff", tasks="step 2").turn_state_update(history)
    assert memory is not None
    history.append(memory)
    assert superseded_states(history) == {1}

    shaped = settle_old_observations(history, boundary=3)
    assert "earlier state" in shaped[1].content and "uses pytest" not in shaped[1].content
    assert shaped[len(history) - 1] == history[-1]
    # Before the boundary moves past it, the note is sent as it was.
    assert settle_old_observations(history, boundary=0)[1] == whole
