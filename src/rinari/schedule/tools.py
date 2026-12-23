"""`schedule.propose`: the model drafts a scheduled task, the owner creates it.

The tool validates the draft exactly as `schedule.create` would and returns
it as a proposal; nothing is stored. The desktop shows it as a card and only
the owner's confirmation (`schedule.create`) makes it a task — the model never
schedules work on its own, and never grants itself permissions for later.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass
class ScheduleToolHost:
    service: Any
    #: The session's project: a proposal made in a project runs there.
    project_id: str | None = None
    #: Rinari Agency: the agent whose conversation this is. Its proposals are
    #: its permanent rules, and a rule is always confirmed by the owner.
    agent_id: str | None = None
    #: Rinari Agency: the ids of the rules that work for the team whose chief's post
    #: this conversation is (empty anywhere else). The chief manages them too.
    team_rules: Callable[[str], set[str]] | None = None


def schedule_tools(host: ScheduleToolHost):
    from rinari.schedule.service import ScheduledTaskError
    from rinari.tools.definition import (
        ClassifiedAction,
        ToolDefinition,
        ToolErrorCode,
        ToolErrorInfo,
        ToolResult,
    )

    def mine(task: dict[str, Any]) -> bool:
        # An agent's tools reach only its own rules; Rinari's, the owner's tasks
        # (never an agent's rule).
        return task.get("agent_id") == host.agent_id if host.agent_id else not task.get("agent_id")

    def fail(code, message: str):
        return ToolResult(ok=False, error=ToolErrorInfo(code, message), origin="schedule")

    def reach(ctx) -> Callable[[dict[str, Any]], bool]:
        """Mine, and, in a team chief's post, every routine that works for the team."""
        session_id = getattr(ctx, "session_id", "") or ""
        team = host.team_rules(session_id) if host.team_rules and session_id else set()
        return lambda task: mine(task) or task["id"] in team

    def find(ref: Any, ctx=None) -> tuple[dict[str, Any] | None, str | None]:
        """One I can manage, by id or by its exact name (any case)."""
        if not isinstance(ref, str) or not ref.strip():
            return None, "task must be a task's id or name (see schedule.list)"
        managed = reach(ctx)
        tasks = [task for task in host.service.list() if managed(task)]
        for task in tasks:
            if task["id"] == ref:
                return task, None
        named = [task for task in tasks if (task.get("name") or "").lower() == ref.strip().lower()]
        if len(named) == 1:
            return named[0], None
        if all(mine(task) for task in named):
            # Two projects may each have one named the same: the one meant here is
            # this conversation's, or else its project's.
            session_id = getattr(ctx, "session_id", "") or ""
            for place in ((session_id, None), (None, host.project_id or None)):
                here = [task for task in named if _place(task) == place]
                if len(here) == 1:
                    return here[0], None
        if named:
            ids = ", ".join(f"{t['id']} in {project_of(t) or 'no project'}" for t in named)
            return None, f"Several tasks are named {ref}: use one id ({ids})."
        return None, f"No task of yours named {ref} (see schedule.list)."

    def changed(task_id: str, change: str) -> None:
        if getattr(host.service, "on_changed", None) is not None:
            host.service.on_changed(task_id, change)

    def project_of(task: dict[str, Any]) -> str | None:
        # Two tasks may share a name in different projects: this tells which is which.
        return host.service.project_name(task.get("project_id"))

    def view(task: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": task["id"],
            "name": task["name"],
            "project": project_of(task),
            "kind": task.get("kind"),
            "when": task.get("description"),
            "enabled": bool(task.get("enabled")),
            **({} if task.get("enabled") else {"off_reason": task.get("off_reason")}),
            "next_run_local": _local(task.get("next_run_at")) if task.get("enabled") else None,
            "here": task.get("target") == "this_conversation",
            "notify": task.get("notify") or "all",
            **({"use_last_result": True} if task.get("use_last_result") else {}),
            "prompt": (task.get("prompt") or "")[:300],
            **({"mine": False} if host.agent_id and task.get("agent_id") != host.agent_id else {}),
        }

    def list_mine(arguments, ctx):
        if host.service is None:
            return fail(ToolErrorCode.DEPENDENCY_ERROR, "scheduling is not available")
        managed = reach(ctx)
        tasks = [view(task) for task in host.service.list() if managed(task)]
        return ToolResult(ok=True, data={"tasks": tasks}, origin="schedule")

    def update(arguments, ctx):
        if host.service is None:
            return fail(ToolErrorCode.DEPENDENCY_ERROR, "scheduling is not available")
        args = dict(arguments or {})
        task, problem = find(args.pop("task", None), ctx)
        if task is None:
            return fail(ToolErrorCode.NOT_FOUND, problem or "not found")
        changes = ("name", "schedule", "prompt", "notify", "use_last_result")
        patch = {key: args[key] for key in changes if key in args}
        if "enabled" in args:
            if not isinstance(args["enabled"], bool):
                return fail(ToolErrorCode.INVALID_ARGUMENT, "enabled must be true or false")
            if args["enabled"] and task.get("paused_by"):
                # Paused by the owner's stop: only the owner switches it back on.
                return fail(
                    ToolErrorCode.INVALID_ARGUMENT,
                    "The owner paused it with a stop; only the owner resumes it.",
                )
            patch["enabled"] = args["enabled"]
        if not patch:
            return fail(
                ToolErrorCode.INVALID_ARGUMENT,
                "Say what changes: schedule, prompt, name or enabled.",
            )
        try:
            saved = host.service.update(task["id"], patch)
        except ScheduledTaskError as exc:
            return fail(ToolErrorCode.INVALID_ARGUMENT, str(exc))
        changed(saved["id"], "updated")
        return ToolResult(ok=True, data={"status": "updated", **view(saved)}, origin="schedule")

    def cancel(arguments, ctx):
        if host.service is None:
            return fail(ToolErrorCode.DEPENDENCY_ERROR, "scheduling is not available")
        task, problem = find((arguments or {}).get("task"), ctx)
        if task is None:
            return fail(ToolErrorCode.NOT_FOUND, problem or "not found")
        host.service.delete(task["id"])
        changed(task["id"], "deleted")
        return ToolResult(
            ok=True,
            data={"status": "cancelled", "id": task["id"], "name": task["name"]},
            origin="schedule",
        )

    def propose(arguments, ctx):
        args = dict(arguments or {})
        if host.service is None:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(ToolErrorCode.DEPENDENCY_ERROR, "scheduling is not available"),
                origin="schedule",
            )
        if args.pop("in_this_project", True) and host.project_id:
            args.setdefault("project_id", host.project_id)
        # «Repetir aquí»: this conversation, with its history, instead of a
        # fresh session for every run. Only the conversation it was asked in.
        args.pop("target", None)
        args.pop("session_id", None)
        if args.pop("in_this_conversation", False):
            args["target"] = "this_conversation"
            args["session_id"] = getattr(ctx, "session_id", "") or None
        # Grants are the owner's to give, in the confirmation card.
        args.pop("grants", None)
        args.pop("enabled", None)
        # Scheduling goes by permissions like any other action: the tool is a
        # `state.write`, which read-only refuses and the writing modes allow,
        # and each run asks for what it needs (no grants). The one exception
        # is structural: a run of a scheduled task does not schedule more,
        # or a task every few minutes would multiply.
        if (getattr(ctx, "origin_kind", "user") or "user") == "schedule":
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(
                    ToolErrorCode.INVALID_ARGUMENT,
                    "A scheduled run cannot schedule more tasks.",
                ),
                origin="schedule",
            )
        command = args.get("kind") == "command"
        if command and host.agent_id:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(
                    ToolErrorCode.INVALID_ARGUMENT,
                    "A command task is the owner's to confirm: an Agency agent cannot "
                    "create one. Use kind 'tool' or 'agent'.",
                ),
                origin="schedule",
            )
        if command and isinstance(args.get("command"), dict) and args["command"].get("env"):
            return fail(
                ToolErrorCode.INVALID_ARGUMENT,
                "The owner confirms the command as they see it, and its env is not shown: "
                "set the variables in the command itself.",
            )
        if host.agent_id:
            args["agent_id"] = host.agent_id
        elif args.get("kind") == "tool":
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(
                    ToolErrorCode.INVALID_ARGUMENT,
                    "Only a Rinari Agency agent's rules call a connector without the model.",
                ),
                origin="schedule",
            )
        # The same name again, in the same place, is the same task changed
        # (owner, 22-oct: «cada minuto» left the 30-second one running too). In
        # another project it is another task.
        same = [
            task
            for task in host.service.list()
            if mine(task)
            and (task.get("name") or "").lower() == str(args.get("name") or "").strip().lower()
            and _place(task) == _place(args)
        ]
        if len(same) == 1 and not command:
            # Asked for again it is on: a one-time task switches off as it fires. One a
            # stop of the owner paused stays off until the owner resumes it.
            stopped = bool(same[0].get("paused_by"))
            try:
                saved = host.service.update(
                    same[0]["id"], args if stopped else {**args, "enabled": True}
                )
            except ScheduledTaskError as exc:
                return fail(ToolErrorCode.INVALID_ARGUMENT, str(exc))
            changed(saved["id"], "updated")
            return ToolResult(
                ok=True,
                data={
                    "status": "updated",
                    "task_id": saved["id"],
                    "description": saved.get("description") or "",
                    "enabled": saved["enabled"],
                    "next_run_at": None if stopped else saved.get("next_run_at"),
                    "next_run_local": None if stopped else _local(saved.get("next_run_at")),
                    "note": "A task of yours had this name here: it was changed, not duplicated."
                    + (
                        " It stays off: the owner paused it with a stop and only the owner "
                        "resumes it."
                        if stopped
                        else ""
                    ),
                },
                origin="schedule",
            )
        try:
            # M-7: a command runs on the owner's machine without the model, so the
            # owner confirms it (the card opens it in Tareas); the rest is created.
            proposed = host.service.propose(
                args, session_id=getattr(ctx, "session_id", "") or "", create=not command
            )
        except ScheduledTaskError as exc:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(ToolErrorCode.INVALID_ARGUMENT, str(exc)),
                origin="schedule",
            )
        return ToolResult(
            ok=True,
            data=(
                {
                    "status": "created",
                    "task_id": proposed["task"]["id"],
                    "description": proposed["description"],
                    "next_run_at": proposed["task"]["next_run_at"],
                    # The machine's local time: what to tell the owner.
                    "next_run_local": _local(proposed["task"]["next_run_at"]),
                    "note": (
                        "Scheduled. It has no permissions granted in advance: a run asks "
                        "for what it needs. The owner can undo it from the notice."
                    ),
                    **_already_here(host.service, proposed["task"]),
                }
                if proposed["created"]
                else {
                    "status": "proposed",
                    "proposal": proposed["proposal"],
                    "description": proposed["description"],
                    "note": "Nothing is scheduled until the owner confirms this proposal "
                    "(a notice opens it in Tareas). Tell the owner to confirm it there.",
                }
            ),
            origin="schedule",
        )

    return [
        ToolDefinition(
            name="schedule.propose",
            ways=(("prompt",), ("tool",), ("command",)),
            description=(
                "Schedule a task when the owner asks for something to happen later or "
                "repeatedly (a reminder, or a prompt Rinari runs at that time). It is created "
                "at once, as permissions allow. It never carries permissions: a run asks for "
                "what it needs. "
                "schedule is local time: {kind: once, at: 'YYYY-MM-DDTHH:MM'} | "
                "{kind: once, after: {minutes, hours, days}} (counted from now, no need to "
                "know the time) | {kind: interval, minutes} or {kind: interval, seconds} "
                "(from 5 seconds; a run never overlaps the previous one, it is skipped) | "
                "{kind: daily, time: 'HH:MM'} | {kind: weekly, days: [0-6, 0=Monday], "
                "time: 'HH:MM'} | {kind: cron, expr: 'minute hour day month weekday'}. For kind "
                "'agent' each run starts in a fresh session, so the prompt must stand alone, "
                "unless in_this_conversation is true: then it runs in this conversation as a "
                "new message, with its history. use_last_result gives each run, as data, what "
                "the last one made (to compare, or to go on where it left). In a Rinari "
                "Agency agent's conversation this creates one of its permanent rules, and "
                "kind 'tool' calls one of its connectors with "
                "fixed arguments and no model: tool = {server, tool, arguments, on_result: "
                "nothing | notify | agent | deliver, deliver: {server, tool, arguments with "
                "'{result}'}, max_per_day, only_if_contains: exact text the result must "
                "contain (e.g. 'failure' for a CI)}. watch = {path} runs it only when that "
                "folder changed since the last check. deliver_to (an agent's rule only) also "
                "posts each run's result: {kind: office, team: '<team name>'} writes it in the "
                "office of a team you work in, as you (e.g. a one-line reminder every 30 "
                "minutes: kind reminder, schedule {kind: interval, minutes: 30}, prompt the "
                "line, deliver_to {kind: office, team}); {kind: agent, agent: '<teammate>'} "
                "mentions that teammate in your shared office and wakes only them. "
                "kind 'command' runs a shell command at that time without the model: "
                "command = {command, shell: default | cmd | powershell | bash, cwd, timeout_s, "
                "on_result: notify_failure | agent | nothing}; it is proposed and the owner "
                "confirms it (nothing runs until then), and a command Rinari never runs is "
                "refused at each run. "
                "The same name again in the same place changes that task; to see, change or "
                "stop what you scheduled use schedule.list, schedule.update and schedule.cancel."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "maxLength": 80},
                    "kind": {"type": "string", "enum": ["agent", "reminder", "tool", "command"]},
                    "tool": {"type": "object"},
                    "command": {"type": "object"},
                    "watch": {"type": "object"},
                    "schedule": {"type": "object"},
                    "prompt": {"type": "string", "maxLength": 8000},
                    "mode": {"type": "string", "enum": ["plan", "build", "review"]},
                    "notify": {
                        "type": "string",
                        "enum": ["all", "problems", "none"],
                        "description": "How much its runs notify the owner: every run (all, "
                        "the default), only a failure or one that needs them (problems), or "
                        "nothing that pops up (none). Set it when the owner asks.",
                    },
                    "skills": {"type": "array", "items": {"type": "string"}},
                    "in_this_project": {"type": "boolean"},
                    "in_this_conversation": {"type": "boolean"},
                    "use_last_result": {"type": "boolean"},
                    "deliver_to": {
                        "type": "object",
                        "properties": {
                            "kind": {"type": "string", "enum": ["office", "agent"]},
                            "team": {"type": "string", "description": "A team's name."},
                            "agent": {"type": "string", "description": "A teammate's name."},
                        },
                        "required": ["kind"],
                        "additionalProperties": False,
                    },
                },
                "required": ["name", "kind", "schedule"],
                "additionalProperties": False,
            },
            capabilities=("state.write",),
            side_effects="local_reversible",
            # On demand, as the standard says (docs/tools.md §63): the conversation's
            # facts name it, so a model knows it can schedule before it answers.
            always_loaded=False,
            classify=lambda _i: ClassifiedAction("state.write"),
            handler=propose,
        ),
        ToolDefinition(
            name="schedule.list",
            description=(
                "What you scheduled (your rules, as an Agency agent; a team's chief also sees "
                "every routine that works for its team, marked mine: false): each task's id, "
                "name, when it runs, whether it is on and its next run in local time."
            ),
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            capabilities=("state.read",),
            side_effects="none",
            always_loaded=False,
            classify=lambda _i: ClassifiedAction("state.read"),
            handler=list_mine,
        ),
        ToolDefinition(
            name="schedule.update",
            ways=(
                ("schedule",),
                ("prompt",),
                ("name",),
                ("enabled",),
                ("notify",),
                ("use_last_result",),
            ),
            description=(
                "Change one of your scheduled tasks (task: its id or name): its schedule (same "
                "shapes as schedule.propose), prompt, name or use_last_result, or switch it off "
                "(enabled: false) and back on. It keeps its id and history."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "task": {"type": "string"},
                    "name": {"type": "string", "maxLength": 80},
                    "schedule": {"type": "object"},
                    "prompt": {"type": "string", "maxLength": 8000},
                    "enabled": {"type": "boolean"},
                    "use_last_result": {"type": "boolean"},
                    "notify": {"type": "string", "enum": ["all", "problems", "none"]},
                },
                "required": ["task"],
                "additionalProperties": False,
            },
            capabilities=("state.write",),
            side_effects="local_reversible",
            always_loaded=False,
            classify=lambda _i: ClassifiedAction("state.write"),
            handler=update,
        ),
        ToolDefinition(
            name="schedule.cancel",
            description=(
                "Remove one of your scheduled tasks (task: its id or name): it never runs again. "
                "A team's chief can also remove a teammate's routine of that team."
            ),
            input_schema={
                "type": "object",
                "properties": {"task": {"type": "string"}},
                "required": ["task"],
                "additionalProperties": False,
            },
            capabilities=("state.write",),
            side_effects="local_reversible",
            always_loaded=False,
            classify=lambda _i: ClassifiedAction("state.write"),
            handler=cancel,
        ),
    ]


def _place(task: dict[str, Any]) -> tuple[str | None, str | None]:
    """Where a task's name means that one task: the conversation it runs in, or its
    project (or no project) when each run has a conversation of its own."""
    session_id = task.get("session_id") or None
    return session_id, None if session_id else task.get("project_id") or None


def _already_here(service: Any, task: dict[str, Any]) -> dict[str, Any]:
    """What else the same owner already runs in this conversation, so a new task that
    does the same job replaces the old one instead of running beside it (22-oct)."""
    others = service.siblings(task) if hasattr(service, "siblings") else []
    if not others:
        return {}
    return {
        "already_here": [
            {"id": other["id"], "name": other["name"], "when": other.get("description")}
            for other in others
        ],
        "already_here_note": (
            "These already run in this conversation. If the new task does the same job "
            "as one of them, cancel the old one (schedule.cancel) or change it "
            "(schedule.update) instead of keeping both: each run costs a full turn."
        ),
    }


def _local(epoch: float | None) -> str | None:
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M") if epoch else None


__all__ = ["ScheduleToolHost", "schedule_tools"]
