"""turn.finish: the turn's answer, given once and last.

Which text a turn ended with used to be a guess: the last text the model
wrote. A runtime note after a finished summary («say what is left in one
line») made that one line the answer and pushed the summary into the work
above it. With this tool the answer is what the model hands in, and the
turn ends on that call: no further model call reads it back.

The loop decides when the call may run (`AgentLoop`): alone, or with
bookkeeping calls only, and only after those succeeded. A call that went out
with real work was written before that work's results and is refused. The
handler itself only checks the answer and closes the checklist when nothing
is left.
"""

from __future__ import annotations

from typing import Any

from rinari.tools.definition import (
    RISK_LOW,
    SIDE_EFFECT_NONE,
    ClassifiedAction,
    ToolContext,
    ToolDefinition,
    ToolErrorCode,
    ToolErrorInfo,
    ToolResult,
)

FINISH_TOOL = "turn.finish"
LEFT_MAX_ITEMS = 10

DESCRIPTION = (
    "End the turn with your answer to the user, once and last. Call it after you have "
    "seen the results of your work: alone, or only with bookkeeping calls "
    "(checklist.update, followup.suggest, file.present, verify.record, memory). "
    "`answer` is your complete final message in the user's language; the turn ends with "
    "this call. `left` lists what is still open, each with why (it needs the user's "
    "decision, a credential, a check only the user can do, or a concrete blocker); leave "
    "it out when nothing is left, and your checklist is closed for you. The app shows "
    "`left` under the answer, so say in the answer whether something is left but do not "
    "list it again. A reply to a question or a chat needs no tool: just write it."
)

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answer"],
    "properties": {
        "answer": {"type": "string", "minLength": 1, "maxLength": 30000},
        "left": {
            "type": "array",
            "maxItems": LEFT_MAX_ITEMS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["what", "why"],
                "properties": {
                    "what": {"type": "string", "minLength": 1, "maxLength": 200},
                    "why": {"type": "string", "minLength": 1, "maxLength": 300},
                },
            },
        },
    },
}


def finish_left(arguments: dict | None) -> list[dict[str, str]]:
    """The open items of a `turn.finish` call, trimmed; empty ones dropped."""
    items = (arguments or {}).get("left") or []
    left: list[dict[str, str]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        what = " ".join(str(item.get("what") or "").split())
        why = " ".join(str(item.get("why") or "").split())
        if what:
            left.append({"what": what, "why": why})
    return left[:LEFT_MAX_ITEMS]


def finish_answer(arguments: dict | None) -> str:
    return str((arguments or {}).get("answer") or "").strip()


def render_left(answer: str, left: list[dict[str, str]]) -> str:
    """The answer as plain text for readers without the app (a channel, the
    CLI, a mother agent): the open items follow it as a list."""
    if not left:
        return answer
    lines = [f"- {item['what']}" + (f": {item['why']}" if item["why"] else "") for item in left]
    return answer.rstrip() + "\n\n" + "\n".join(lines)


def _finish(arguments: dict, ctx: ToolContext) -> ToolResult:
    answer = finish_answer(arguments)
    if not answer:
        return ToolResult(
            ok=False,
            error=ToolErrorInfo(
                code=ToolErrorCode.INVALID_ARGUMENT,
                message="answer is empty: write your final message to the user in it",
                retryable=True,
            ),
        )
    left = finish_left(arguments)
    closed = False
    if not left:
        closed = _close_checklist(ctx)
    return ToolResult(
        ok=True, data={"finished": True, "left": len(left), "checklist_closed": closed}
    )


def _close_checklist(ctx: ToolContext) -> bool:
    """Nothing is left: the steps still open on the list are done."""
    service = getattr(ctx, "checklist", None)
    if service is None:
        return False
    try:
        current = service.get(ctx.session_id)
        if current is None or current.state != "active":
            return False
        if all(item["status"] == "completed" for item in current.items):
            return False
        checklist = service.complete_all(ctx.session_id)
    except Exception:  # closing the list is a courtesy, never a failed answer
        return False
    if checklist is None:
        return False
    from rinari.tools.native.checklist import _announce

    _announce(ctx, checklist)
    return True


def finish_tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name=FINISH_TOOL,
            bookkeeping=True,
            description=DESCRIPTION,
            input_schema=INPUT_SCHEMA,
            capabilities=("state.mutate",),
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_NONE,
            idempotent=False,
            handler=_finish,
            classify=lambda _input: ClassifiedAction("state.mutate"),
            namespace="turn",
            always_loaded=True,
        )
    ]
