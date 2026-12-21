"""What every request keeps once trimming and compaction have shaped it.

The provider never receives the raw history: old tool results are settled
into notes (context.settle) and older messages are replaced by a summary
(context.preparation). Whatever must stay in force is therefore checked on
the request being built, never on the history it came from, which still
holds what the request no longer carries:

* the latest instruction survives a compaction word for word, wherever the
  runtime notes that follow it fall;
* a memory that was forgotten, replaced or edited leaves the state notes
  that carried it, once per change;
* every active skill's procedure is in the request, in its current version.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, MutableSequence, Sequence
from dataclasses import replace

from rinari.models.types import ChatMessage

#: Source of the harness state notes kept in the conversation (F42).
_TURN_STATE = "turn-state"
#: Header of the memory block in a state note (`## {SegmentKind.MEMORY}`).
_MEMORY_HEADER = "## memory"


def _kind(message: ChatMessage) -> str:
    return (getattr(message, "origin", None) or {}).get("kind", "user")


def owner_written(message: ChatMessage) -> bool:
    """A message the owner wrote. Runtime notes, other agents and automations
    travel as user messages too, under another `origin.kind`."""
    return message.role == "user" and _kind(message) == "user"


#: The automatic «continue» after a provider limit (engine_protocol.resume):
#: it travels as the owner's message and asks for nothing new.
_AUTO_RESUME = "auto_resume"


def _steer(message: ChatMessage) -> bool:
    """A message sent into a running turn: it adds to the request."""
    return bool((message.origin or {}).get("steer_id"))


def _requests(message: ChatMessage) -> bool:
    """A message that asks for the work: not a note, a steer or a «continue»."""
    return (
        message.role == "user"
        and _kind(message) != "harness"
        and not _steer(message)
        and (message.origin or {}).get("source") != _AUTO_RESUME
    )


def instruction_indexes(history: Sequence[ChatMessage]) -> list[int]:
    """The messages a compaction keeps word for word wherever it cuts.

    The request still being worked on: the owner's latest request, and a
    later one a scheduled task or another agent sent, since either can start
    a turn after the owner last spoke; and every steer sent into the work
    since. A steer adds to the request and never takes its place, nor does
    the automatic «continue» after a provider limit; a clock or state note is
    never the instruction, even though it is the last user message.
    """
    owner = request = None
    for index, message in enumerate(history):
        if not _requests(message):
            continue
        request = index
        if _kind(message) == "user":
            owner = index
    asked = [index for index in (owner, request) if index is not None]
    start = min(asked, default=-1)
    steers = [
        index
        for index, message in enumerate(history)
        if index > start
        and message.role == "user"
        and _kind(message) != "harness"
        and _steer(message)
    ]
    return sorted({*asked, *steers})


def missing_instructions(history: Sequence[ChatMessage], messages: Iterable[ChatMessage]):
    """Ids of the protected messages of `history` that `messages` lack."""
    sent = {message.message_id for message in messages}
    return [
        history[index].message_id
        for index in instruction_indexes(history)
        if history[index].message_id not in sent
    ]


def _digest(text: str) -> str:
    """As `prompts.assembler._digest`: what a state note records it carries."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


# -- memory -----------------------------------------------------------------------


def _held(line: str, held: frozenset[str]) -> bool:
    if not line.strip() or line in held:
        return True
    # A record cut to fit the memory budget ends with an ellipsis.
    return line.endswith("…") and any(item.startswith(line[:-1]) for item in held)


def held_memory(text: str, held: frozenset[str]) -> str:
    """The memory block without the lines no live record holds any more."""
    return "\n".join(line for line in text.split("\n") if _held(line, held)).strip()


def _scrub_note(content: str, held: frozenset[str]) -> tuple[str, str | None]:
    """(the note without retired memory lines, the memory it carried before)."""
    out: list[str] = []
    body: list[str] | None = None
    inside = False
    previous = ""
    for line in content.split("\n"):
        if line == _MEMORY_HEADER:
            inside, body = True, []
        elif inside and (
            line.startswith("</turn-context>")
            # Blocks are joined by a blank line (`turn_state_update`).
            or (not previous and (line.startswith("## ") or line.startswith("No longer current:")))
        ):
            inside = False
        elif inside:
            body.append(line)
            if not _held(line, held):
                previous = line
                continue
        out.append(line)
        previous = line
    return "\n".join(out), ("\n".join(body) if body is not None else None)


def without_retired(message, held: frozenset[str]):
    """A state note without the memory lines no live record holds, or the
    message itself. Works on a stored message record as on a ChatMessage."""
    origin = message.origin or {}
    if origin.get("source") != _TURN_STATE or _MEMORY_HEADER not in (message.content or ""):
        return message
    content, body = _scrub_note(message.content or "", held)
    if content == message.content:
        return message
    segments = origin.get("segments")
    if isinstance(segments, dict) and isinstance(segments.get("memory"), str):
        block = f"{_MEMORY_HEADER}\n{held_memory(body or '', held)}"
        origin = {**origin, "segments": {**segments, "memory": _digest(block)}}
    return replace(message, content=content, origin=origin)


def retire_memory(history: MutableSequence[ChatMessage], held: frozenset[str]) -> bool:
    """Take out of the state notes the memory lines no live record holds.

    The conversation keeps the memory it was shown in its state notes (F42),
    and a forgotten, replaced or edited record went out again with them in
    every request. The notes are rewritten in place, so the next request no
    longer carries it; each records the digest of the memory it now carries,
    which the assembler compares with the current block. A record still live
    keeps its line whatever the ranking shows: a note changes once per edit
    or forget, never per turn. Exports apply the same filter to the stored
    notes (`MemoryService.redact_for_export`).
    """
    changed = False
    for index, message in enumerate(history):
        kept = without_retired(message, held)
        if kept is not message:
            history[index] = kept
            changed = True
    return changed


# -- skills -----------------------------------------------------------------------

#: The tool whose result carries an activated skill's procedure (F43).
ACTIVATE_TOOL = "skills.activate"
#: Source of a skill procedure the harness sends again.
SKILL_SOURCE = "skill"


def _as_sent(procedure: str) -> str:
    """A procedure as a note sends it: with credentials hidden."""
    from rinari.shared.redaction import redact_text

    return redact_text(procedure)


def _as_delivered(procedure: str) -> str:
    """A procedure as an activation result delivers it. The result is redacted
    over its JSON text (`runtime.agent.tool_message`), where a newline is two
    characters a secret's value can run into: the procedure is redacted the
    same way, as a JSON string, and read back."""
    from rinari.shared.redaction import redact_text

    try:
        value = json.loads(redact_text(json.dumps(procedure, ensure_ascii=False)))
    except ValueError:
        value = None
    return value if isinstance(value, str) else _as_sent(procedure)


def skill_digest(procedure: str) -> str:
    """Which procedure a delivery carries, from the text an activation result
    delivers: `delivery` reads the same text back from one. Its version is
    not enough: a skill can be edited without a new one."""
    return _digest(_as_delivered(procedure))


def delivery(message: ChatMessage) -> tuple[str, str] | None:
    """(skill name, procedure digest) when the message carries a procedure intact.

    An activation result settled into a note (context.settle) carries none.
    """
    origin = message.origin or {}
    if message.role == "user" and origin.get("source") == SKILL_SOURCE:
        name, digest = origin.get("skill"), origin.get("digest")
        return (name, digest) if isinstance(name, str) and isinstance(digest, str) else None
    if message.role != "tool" or message.name != ACTIVATE_TOOL:
        return None
    try:
        envelope = json.loads(message.content or "")
    except (TypeError, ValueError):
        return None
    data = envelope.get("data") if isinstance(envelope, dict) else None
    if not isinstance(data, dict):
        return None
    name, procedure = data.get("name"), data.get("procedure")
    if isinstance(name, str) and isinstance(procedure, str) and procedure:
        # Already as delivered: the result was redacted as it entered the chat.
        return name, _digest(procedure)
    return None


def skill_note(name: str, version: str, procedure: str) -> ChatMessage:
    """The current procedure of an active skill, sent again."""
    label = f" (version {version})" if version else ""
    message = ChatMessage.harness(
        f'<skill-procedure name="{name}">\n'
        f"The procedure of the active skill {name}{label}, sent again because this "
        "conversation no longer carries it as it is now. Follow it from here on; it "
        f"replaces any earlier version.\n\n{_as_sent(procedure)}\n</skill-procedure>",
        SKILL_SOURCE,
    )
    origin = {
        **(message.origin or {}),
        "skill": name,
        "version": version,
        "digest": skill_digest(procedure),
    }
    return replace(message, origin=origin)


def keep_skills(
    messages: Iterable[ChatMessage],
    active: Iterable[tuple[str, str, str]],
    in_prompt: Iterable = (),
) -> list[ChatMessage]:
    """Notes that send again the active procedures `messages` lack.

    `active` is every skill in force as (name, version, procedure) and
    `in_prompt` the ones the system prompt carries (`ActiveSkill`). Delivered
    means carried intact, in its current version, by this request: an
    activation result settled into a note or summarized away by a compaction
    does not count, nor does another version of the procedure.
    """
    current = {
        name: (version, procedure, skill_digest(procedure))
        for name, version, procedure in active
        if procedure
    }
    delivered = {
        skill.name
        for skill in in_prompt
        if skill.name in current and skill_digest(skill.summary) == current[skill.name][2]
    }
    for message in messages:
        found = delivery(message)
        if found is not None and found[0] in current and found[1] == current[found[0]][2]:
            delivered.add(found[0])
    return [
        skill_note(name, version, procedure)
        for name, (version, procedure, _digest_) in current.items()
        if name not in delivered
    ]


__all__ = [
    "ACTIVATE_TOOL",
    "SKILL_SOURCE",
    "delivery",
    "held_memory",
    "instruction_indexes",
    "keep_skills",
    "missing_instructions",
    "owner_written",
    "retire_memory",
    "skill_digest",
    "skill_note",
    "without_retired",
]
