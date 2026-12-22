"""Model-facing orchestrator tools (phase 6): agent.spawn/wait/... (phase 6).

Tool semantics (TODO.md "Agent Orchestrator"):

    agent.spawn      start a bounded subagent (budget/depth/concurrency enforced)
    agent.wait       block until the agent reaches a terminal state
    agent.status     non-blocking state
    agent.message    push a follow-up instruction to a running agent
    agent.cancel     cancel (propagates to tools/model call)
    agent.result     the structured AgentResult once terminal
    agent.synthesize merge several results: duplicate work, contradictions,
                     task-graph join

Spawning, messaging and cancelling are classified `agent.delegate` (plan
0.4.0 #5): allowed in every profile, because a child inherits the parent's
profile and can only narrow it. A read-only (PLAN/REVIEW) session gets
read-only reviewers, and its spawns never create a worktree. `state.write`
keeps guarding validation records. The orchestrator itself is the source of
truth for limits; these tools only delegate.
"""

from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass
class AgentToolHost:
    orchestrator: object
    known_agents: tuple[str, ...] = ()


def _agent_tools(host: AgentToolHost):
    from rinari.tools.definition import (
        ClassifiedAction,
        ToolDefinition,
        ToolErrorCode,
        ToolErrorInfo,
        ToolResult,
    )

    orch = host.orchestrator

    def _err(code: str | None, message: str):
        return ToolResult(
            ok=False,
            error=ToolErrorInfo(
                ToolErrorCode.RESOURCE_EXHAUSTED
                if (code or "").startswith("LIMIT")
                else ToolErrorCode.UNKNOWN,
                message,
            ),
        )

    def spawn(arguments, ctx):
        agent = str((arguments or {}).get("agent") or "")
        objective = str((arguments or {}).get("objective") or "")
        context = (arguments or {}).get("context") or {}
        if not isinstance(context, dict):
            return _err(None, "context must be an object")
        use_worktree = bool((arguments or {}).get("use_worktree", False))
        try:
            agent_id = orch.spawn(
                agent,
                objective,
                context={str(k): str(v) for k, v in context.items()},
                use_worktree=use_worktree,
                parent_budget=getattr(ctx, "parent_budget", None),
                turn_state=getattr(ctx, "turn_state", None),
            )
        except Exception as exc:
            return _err(getattr(exc, "code", ""), str(exc))
        data = orch.status(agent_id)
        from rinari.tools.follow_ups import AFTER_AGENT_SPAWN, follow_ups

        # agent.status, agent.message… are on demand: this result says how
        # to call them (tool review 2026-12, B5).
        then = follow_ups(ctx, AFTER_AGENT_SPAWN)
        return ToolResult(
            ok=True,
            data={
                "agent_id": agent_id,
                "agent": agent,
                "state": data["state"],
                "profile": data["profile"],
                "worktree": data["worktree"],
                "limits": {
                    "max_concurrent": orch.max_concurrent,
                    "max_depth": orch.max_depth,
                    "max_total": orch.max_total,
                },
                **({"follow_up_tools": then} if then else {}),
            },
            origin="agents",
        )

    # The agents this conversation was told that wait for the owner's approval.
    told: set[str] = set()

    def waits_for_owner(ctx, agent_ids) -> dict[str, str]:
        """What a wait that ran out says of the agents whose step waits for the
        owner's approval (up to an hour): «waiting» alone read as a stuck agent."""
        asking = _asking(ctx, agent_ids)
        told.update(asking)
        if not asking:
            return {}
        return {
            "note": (
                f"{', '.join(asking)}: not stuck, waiting for the user to approve a step. Wait "
                "for it again or go on with other work; if you cancel it, that step was not done."
            )
        }

    def wait(arguments, ctx):
        if "agent_ids" in arguments:
            ids = arguments["agent_ids"]
            deadline = time.time() + min(float(arguments.get("timeout_s", 300)), 600)
            if ctx.deadline_at is not None:
                deadline = min(deadline, ctx.deadline_at)
            while True:
                if ctx.cancellation:
                    ctx.cancellation.throw_if_cancelled()
                if _owner_wrote(ctx):
                    return _owner_wrote_result({"agent_ids": ids})
                rows = []
                fresh = False
                finished = 0
                for agent_id in ids:
                    result = orch.result(agent_id)
                    delivered = result is not None and orch.result_delivered(agent_id)
                    rows.append(
                        {
                            "agent_id": agent_id,
                            "result": _result_dict(result) if result else None,
                            "state": orch.status(agent_id)["state"],
                            **({"delivered_before": True} if delivered else {}),
                        }
                    )
                    finished += result is not None
                    # A result the model already read does not end the wait:
                    # the coordinator re-asked 25 times in a row once the first
                    # child was done (F38, plan 0.4.0 v2, V2-12).
                    fresh |= result is not None and not delivered
                terminal = fresh or finished == len(ids)
                if terminal or time.time() >= deadline:
                    for row in rows:
                        if row["result"] is not None:
                            orch.note_result_delivered(row["agent_id"])
                    data = {"agents": rows, "timed_out": not terminal}
                    if not terminal:
                        data |= waits_for_owner(ctx, ids)
                    return ToolResult(ok=True, data=data, origin="agents")
                time.sleep(0.05)
        agent_id = str((arguments or {}).get("agent_id") or "")
        timeout = float((arguments or {}).get("timeout_s", 300) or 300)
        deadline = time.time() + min(timeout, 600)
        if ctx.deadline_at is not None:
            deadline = min(deadline, ctx.deadline_at)
        while True:
            if ctx.cancellation:
                ctx.cancellation.throw_if_cancelled()
            if _owner_wrote(ctx):
                return _owner_wrote_result({"agent_id": agent_id})
            remaining = deadline - time.time()
            if remaining <= 0:
                return ToolResult(
                    ok=True,
                    data={
                        "agent_id": agent_id,
                        "status": "waiting",
                        "timed_out": True,
                        **waits_for_owner(ctx, [agent_id]),
                    },
                    origin="agents",
                )
            try:
                result = orch.wait(agent_id, timeout_s=min(remaining, 0.25))
                break
            except Exception as exc:
                if getattr(exc, "code", "") != "AGENT_NOT_TERMINAL":
                    return _err(getattr(exc, "code", ""), str(exc))
        orch.note_result_delivered(agent_id)
        return ToolResult(ok=True, data=_result_dict(result), origin="agents")

    def status(arguments, ctx):
        agent_id = str((arguments or {}).get("agent_id") or "")
        try:
            data = (
                {**orch.status(agent_id), **waits_for_owner(ctx, [agent_id])}
                if agent_id
                else orch.list()
            )
        except Exception as exc:
            return _err(getattr(exc, "code", ""), str(exc))
        return ToolResult(ok=True, data=data, origin="agents")

    def message(arguments, ctx):
        agent_id = str((arguments or {}).get("agent_id") or "")
        text = str((arguments or {}).get("text") or "")
        if not agent_id or not text:
            return _err(None, "agent_id and text required")
        try:
            delivery = orch.deliver(
                agent_id,
                text,
                parent_budget=getattr(ctx, "parent_budget", None),
                turn_state=getattr(ctx, "turn_state", None),
                steer_id=getattr(ctx, "tool_call_id", "") or None,
            )
        except Exception as exc:
            return _err(getattr(exc, "code", ""), str(exc))
        note = (
            "The agent had already finished; it is running again on this follow-up. "
            "Wait for its new result with agent.wait."
            if delivery == "resumed"
            else "The agent reads this before its next step."
        )
        return ToolResult(
            ok=True,
            data={"agent_id": agent_id, "accepted": True, "delivery": delivery, "note": note},
            origin="agents",
        )

    def cancel(arguments, ctx):
        agent_id = str((arguments or {}).get("agent_id") or "")
        if not agent_id:
            return _err(None, "agent_id required")
        # Given up on while the owner had not answered it: that step stays one
        # nobody answered. Cancelled for another reason, nobody needs the answer.
        gave_up = agent_id in told and bool(_asking(ctx, [agent_id]))
        try:
            cancelled = orch.cancel(agent_id, reason="unanswered" if gave_up else "coordinator")
        except Exception as exc:
            return _err(getattr(exc, "code", ""), str(exc))
        return ToolResult(
            ok=True, data={"agent_id": agent_id, "cancelled": cancelled}, origin="agents"
        )

    def result(arguments, ctx):
        agent_id = str((arguments or {}).get("agent_id") or "")
        if not agent_id:
            return _err(None, "agent_id required")
        r = orch.result(agent_id)
        if r is None:
            state = orch.status(agent_id)["state"]
            return ToolResult(
                ok=True,
                data={"agent_id": agent_id, "state": state, "result": None},
                origin="agents",
            )
        orch.note_result_delivered(agent_id)
        return ToolResult(ok=True, data=_result_dict(r), origin="agents")

    def synthesize(arguments, ctx):
        ids = (arguments or {}).get("agent_ids") or []
        if not isinstance(ids, list) or not ids:
            return _err(None, "agent_ids: list of agent ids required")
        try:
            report = orch.synthesize([str(i) for i in ids])
        except Exception as exc:
            return _err(getattr(exc, "code", ""), str(exc))
        for agent_id in ids:
            orch.note_result_delivered(str(agent_id))
        return ToolResult(ok=True, data=report, origin="agents")

    read = ("state.read",)
    write = ("agent.delegate",)
    return [
        ToolDefinition(
            name="agent.spawn",
            description=(
                "Spawn a specialist subagent (explore, reviewer, debugger, "
                "researcher, implementer, verifier) with a bounded objective. "
                "Returns agent_id; collect its result with agent.wait. "
                "Concurrent/depth/total limits are enforced."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "agent": {"type": "string"},
                    "objective": {"type": "string"},
                    "context": {"type": "object"},
                    "use_worktree": {"type": "boolean"},
                },
                "required": ["agent", "objective"],
            },
            capabilities=write,
            side_effects="local_reversible",
            idempotent=False,
            classify=lambda _i: ClassifiedAction("agent.delegate"),
            handler=spawn,
        ),
        ToolDefinition(
            name="agent.wait",
            description="Block until a subagent is terminal, then return its structured result.",
            input_schema={
                "type": "object",
                "properties": {
                    "agent_id": {"type": "string"},
                    "agent_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 8,
                        "uniqueItems": True,
                    },
                    "timeout_s": {"type": "number"},
                },
                "oneOf": [{"required": ["agent_id"]}, {"required": ["agent_ids"]}],
            },
            capabilities=read,
            classify=lambda _i: ClassifiedAction("state.read"),
            handler=wait,
        ),
        ToolDefinition(
            name="agent.status",
            always_loaded=False,
            description="Non-blocking status of one agent (or all when agent_id omitted).",
            input_schema={
                "type": "object",
                "properties": {"agent_id": {"type": "string"}},
            },
            capabilities=read,
            classify=lambda _i: ClassifiedAction("state.read"),
            handler=status,
        ),
        ToolDefinition(
            name="agent.message",
            always_loaded=False,
            description=(
                "Send a follow-up instruction to a subagent. A running agent reads it "
                "before its next step; a finished one runs again on it, with its "
                "previous result as context."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "agent_id": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["agent_id", "text"],
            },
            capabilities=write,
            side_effects="local_reversible",
            idempotent=False,
            classify=lambda _i: ClassifiedAction("agent.delegate"),
            handler=message,
        ),
        ToolDefinition(
            name="agent.cancel",
            always_loaded=False,
            description="Cancel a running subagent; propagates to its model call and tools.",
            input_schema={
                "type": "object",
                "properties": {"agent_id": {"type": "string"}},
                "required": ["agent_id"],
            },
            capabilities=write,
            side_effects="local_reversible",
            idempotent=False,
            classify=lambda _i: ClassifiedAction("agent.delegate"),
            handler=cancel,
        ),
        ToolDefinition(
            name="agent.result",
            always_loaded=False,
            description="Fetch the structured AgentResult of an agent (null while still running).",
            input_schema={
                "type": "object",
                "properties": {"agent_id": {"type": "string"}},
                "required": ["agent_id"],
            },
            capabilities=read,
            classify=lambda _i: ClassifiedAction("state.read"),
            handler=result,
        ),
        ToolDefinition(
            name="agent.synthesize",
            always_loaded=False,
            description=(
                "Merge several subagent results: per-agent summaries, "
                "duplicate-work detection, validation contradictions, and the "
                "tasks ready to be marked done."
            ),
            input_schema={
                "type": "object",
                "properties": {"agent_ids": {"type": "array", "items": {"type": "string"}}},
                "required": ["agent_ids"],
            },
            capabilities=read,
            classify=lambda _i: ClassifiedAction("state.read"),
            handler=synthesize,
        ),
    ]


def _asking(ctx, agent_ids) -> list[str]:
    """Those of these agents with an approval of theirs open."""
    from rinari.agents.orchestrator import agent_session

    check = getattr(getattr(ctx, "turn_state", None), "is_asking", None)
    if not callable(check):
        return []
    return [str(i) for i in agent_ids if check(agent_session(ctx.session_id, str(i)))]


def _owner_wrote(ctx) -> bool:
    """The owner wrote to this conversation while it waits (P7)."""
    turn_state = getattr(ctx, "turn_state", None)
    check = getattr(turn_state, "owner_is_waiting", None)
    return bool(callable(check) and check(getattr(ctx, "session_id", None)))


def _owner_wrote_result(data: dict):
    from rinari.tools.definition import ToolResult

    return ToolResult(
        ok=True,
        data={
            **data,
            "state": "waiting",
            "status": "owner_wrote",
            "timed_out": False,
            "note": (
                "The user wrote while you waited; their message comes next. The agents keep "
                "working: wait for them again with agent.wait when it fits."
            ),
        },
        origin="agents",
    )


def _result_dict(result) -> dict:
    return {
        "agent": result.agent,
        "objective": result.objective,
        "status": result.status,
        "ok": result.ok,
        "summary": result.summary,
        "evidence": list(result.evidence),
        "files_changed": list(result.files_changed),
        "validation": result.validation,
        "validation_result": result.validation_result,
        "patch_present": bool(result.patch),
        "branch": result.branch,
        "commit": result.commit,
        "conflicts": list(result.conflicts),
        "error": result.error,
        "usage": result.usage,
        "provenance": result.provenance,
    }


def agent_tools(host: AgentToolHost):
    return _agent_tools(host)


__all__ = ["AgentToolHost", "agent_tools"]
