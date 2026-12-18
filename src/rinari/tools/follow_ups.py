"""Tools that only make sense after another one (tool review 2026-12, B5).

`agent.status`, `agent.result`, `agent.message`, `agent.cancel` and
`agent.synthesize` follow `agent.spawn`; `process.logs`, `process.wait` and
`process.signal` follow `process.start`; `skills.deactivate` follows
`skills.activate`. They are on demand (`always_loaded=False`): a conversation
that never uses the first tool does not pay for them in every request, and the
first tool's result names them with the exact call that runs them (the same
`how_to_call` capability.search gives), so they run through the door without a
search. The criterion is structure, not use: what helps discover (process.list,
skills.list, skills.show) stays in the core.
"""

from __future__ import annotations

from typing import Any

from rinari.tools.exposure import DOOR_TOOL

AFTER_AGENT_SPAWN = (
    "agent.status",
    "agent.result",
    "agent.message",
    "agent.cancel",
    "agent.synthesize",
)
AFTER_PROCESS_START = ("process.logs", "process.wait", "process.signal")
AFTER_SKILLS_ACTIVATE = ("skills.deactivate",)

#: Every follow-up tool, for the tests that keep them out of the core.
FOLLOW_UP_TOOLS = frozenset((*AFTER_AGENT_SPAWN, *AFTER_PROCESS_START, *AFTER_SKILLS_ACTIVATE))


def follow_ups(ctx: Any, names: tuple[str, ...]) -> dict[str, Any] | None:
    """How to call the tools that follow this result, or None when none is needed.

    Tools in the conversation's list are called directly and need nothing.
    The others come with their `how_to_call` the first time this list meets
    them; later results name them, so four spawns do not carry four copies.
    """
    exposure = getattr(ctx, "exposure", None)
    registry = getattr(exposure, "registry", None)
    if exposure is None or registry is None or registry.get(DOOR_TOOL) is None:
        return None
    outside = [
        name
        for name in names
        if registry.get(name) is not None and not exposure.in_list(name, registry)
    ]
    if not outside:
        return None
    from rinari.tools.door import how_to_call

    fresh = exposure.introduce(outside)
    given = [name for name in outside if name not in fresh]
    block: dict[str, Any] = {}
    if fresh:
        block["tools"] = [how_to_call(registry.get(name)) for name in fresh]
    notes = []
    if fresh:
        # Two-model battery: "not in your list" alone sent models to
        # capability.activate first, a round trip that returns this same call.
        notes.append(
            f"Each comes with its schema and exact {DOOR_TOOL}, so capability.activate is "
            f"not needed: run them through {DOOR_TOOL} as each shows."
        )
    if given:
        notes.append(
            f"{', '.join(given)}: through {DOOR_TOOL}, as an earlier result in this "
            "conversation showed."
        )
    block["note"] = " ".join(notes)
    return block
