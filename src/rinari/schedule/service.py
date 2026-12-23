"""Scheduled tasks: what they are and what they may do.

A task is created by the owner (from the desktop form, the CLI, or by
confirming a `schedule.propose` card): the model never creates one. Creating
it is also approving what it needs — its `grants` are seeded as session grants
of every run, so a run does not stop to ask for what the owner already allowed.
Anything outside them still asks, and the run shows as `needs_you`.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rinari.schedule import record as records
from rinari.schedule.rules import (
    Schedule,
    ScheduleError,
    describe,
    following,
    last_due,
    next_run,
    out_of_reach,
    parse_schedule,
    resolve_after,
    time_zone,
    times_before,
    upcoming,
    wall_clock,
)

KINDS = ("agent", "reminder", "command", "tool", "flow")
# A «command» task (plan 0.4.0 #50) runs without the model: zero tokens.
# A «tool» task (Rinari Agency, permanent rules) calls a connector tool with
# fixed arguments, also without the model, and drops the result somewhere.
TOOL_ON_RESULT = ("nothing", "notify", "agent", "deliver")
# A «flow» task (Rinari Agency, «Arma tu equipo») starts one of a team's flows
# with a fixed input, also without the model: the flow's steps do the work.
MAX_FLOW_INPUT = 8000
MAX_TOOL_ARGUMENTS = 8000
MAX_PER_DAY = 1000
#: In a delivery's arguments, replaced by the text the first tool returned.
RESULT_PLACEHOLDER = "{result}"
SHELLS = ("default", "cmd", "powershell", "bash")
ON_RESULT = ("nothing", "notify_failure", "agent")
MAX_COMMAND = 4000
DEFAULT_COMMAND_TIMEOUT_S = 600
MAX_COMMAND_TIMEOUT_S = 3600
MODES = ("plan", "build", "review")
# None: the project's default permission mode (plan permisos v4 P-5).
PERMISSION_PROFILES = ("read-only", "workspace", "full-access")
MAX_NAME = 80
MAX_PROMPT = 8000
MAX_GRANTS = 50
MAX_SKILLS = 10
#: How many of its next times a task is given with.
NEXT_RUNS = 3
RUN_STATUSES = (
    "queued",
    "running",
    "needs_you",
    "completed",
    "failed",
    "cancelled",
    "blocked",
    "skipped",
)
#: Where an agent task runs: a fresh session each time, or the conversation it
#: was asked in, as one more message with its history («Repetir aquí»).
TARGETS = ("new_session", "this_conversation")
#: How much a task notifies: every run, only a failure or a run that needs the
#: owner, or nothing that pops up (its runs stay in its history).
NOTIFY = ("all", "problems", "none")


class ScheduledTaskError(ValueError):
    """Invalid input for a task; the message is safe to show."""


def _command(raw: Any) -> dict[str, Any]:
    """What a «command» task runs, and what happens with its output (#50)."""
    if not isinstance(raw, dict):
        raise ScheduledTaskError("A command task needs its command.")
    command = raw.get("command")
    if not isinstance(command, str) or not command.strip() or len(command) > MAX_COMMAND:
        raise ScheduledTaskError(f"The command must be 1..{MAX_COMMAND} characters.")
    shell = raw.get("shell") or "default"
    if shell not in SHELLS:
        raise ScheduledTaskError(f"Shell must be one of {', '.join(SHELLS)}.")
    cwd = raw.get("cwd") or None
    if cwd is not None and (not isinstance(cwd, str) or len(cwd) > 1000):
        raise ScheduledTaskError("The folder must be a path.")
    timeout = raw.get("timeout_s", DEFAULT_COMMAND_TIMEOUT_S)
    if (
        not isinstance(timeout, int)
        or isinstance(timeout, bool)
        or not 1 <= timeout <= MAX_COMMAND_TIMEOUT_S
    ):
        raise ScheduledTaskError(f"The time limit must be 1..{MAX_COMMAND_TIMEOUT_S} seconds.")
    env = raw.get("env") or {}
    if not isinstance(env, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in env.items()
    ):
        raise ScheduledTaskError("Environment variables must be text.")
    on_result = raw.get("on_result") or "notify_failure"
    if on_result not in ON_RESULT:
        raise ScheduledTaskError(f"on_result must be one of {', '.join(ON_RESULT)}.")
    return {
        "command": command.strip(),
        "shell": shell,
        "cwd": cwd,
        "timeout_s": timeout,
        "env": dict(env),
        "on_result": on_result,
    }


def _tool_call(raw: Any, what: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ScheduledTaskError(f"{what} needs its server and tool.")
    server = raw.get("server")
    tool = raw.get("tool")
    if not isinstance(server, str) or not server.strip() or len(server) > 200:
        raise ScheduledTaskError(f"{what} needs its connector (server).")
    if not isinstance(tool, str) or not tool.strip() or len(tool) > 256:
        raise ScheduledTaskError(f"{what} needs its tool.")
    arguments = raw.get("arguments") or {}
    if not isinstance(arguments, dict):
        raise ScheduledTaskError(f"{what}: arguments must be an object.")
    try:
        size = len(json.dumps(arguments))
    except (TypeError, ValueError):
        raise ScheduledTaskError(f"{what}: arguments must be plain JSON.") from None
    if size > MAX_TOOL_ARGUMENTS:
        raise ScheduledTaskError(
            f"{what}: arguments must be under {MAX_TOOL_ARGUMENTS} characters."
        )
    return {"server": server.strip(), "tool": tool.strip(), "arguments": arguments}


def _flow(raw: Any) -> dict[str, Any]:
    """What a «flow» task starts: `{team_id, flow_id, input}`."""
    if not isinstance(raw, dict):
        raise ScheduledTaskError("A flow task needs its team and flow.")
    team_id = raw.get("team_id")
    flow_id = raw.get("flow_id")
    if not isinstance(team_id, str) or not team_id.strip():
        raise ScheduledTaskError("A flow task needs its team (team_id).")
    if not isinstance(flow_id, str) or not flow_id.strip():
        raise ScheduledTaskError("A flow task needs its flow (flow_id).")
    text = raw.get("input") or ""
    if not isinstance(text, str) or len(text) > MAX_FLOW_INPUT:
        raise ScheduledTaskError(f"A flow's input must be text up to {MAX_FLOW_INPUT} characters.")
    return {"team_id": team_id.strip(), "flow_id": flow_id.strip(), "input": text.strip()}


def _tool(raw: Any) -> dict[str, Any]:
    """What a «tool» task calls and where the result goes (Rinari Agency).

    The arguments are fixed when the owner creates the rule: an exact
    condition (a sender, a subject) lives in them, so nothing the tool
    returns can change what is called or where it goes.
    """
    spec = _tool_call(raw, "A tool task")
    on_result = raw.get("on_result") or "notify"
    if on_result not in TOOL_ON_RESULT:
        raise ScheduledTaskError(f"on_result must be one of {', '.join(TOOL_ON_RESULT)}.")
    spec["on_result"] = on_result
    if on_result == "deliver":
        spec["deliver"] = _tool_call(raw.get("deliver"), "A delivery")
    max_per_day = raw.get("max_per_day")
    if max_per_day is not None and (
        isinstance(max_per_day, bool)
        or not isinstance(max_per_day, int)
        or not 1 <= max_per_day <= MAX_PER_DAY
    ):
        raise ScheduledTaskError(f"max_per_day must be 1..{MAX_PER_DAY}.")
    spec["max_per_day"] = max_per_day
    contains = raw.get("only_if_contains")
    if contains is not None and (
        not isinstance(contains, str) or not contains.strip() or len(contains) > 200
    ):
        raise ScheduledTaskError("only_if_contains must be text of 1..200 characters.")
    # An exact condition on the result (CI: «failure»), checked without the model.
    spec["only_if_contains"] = contains.strip() if contains else None
    return spec


def _watch(raw: Any) -> dict[str, Any] | None:
    """A folder a rule watches: it runs only when the folder changed."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ScheduledTaskError("watch must be {path}.")
    path = raw.get("path")
    if not isinstance(path, str) or not path.strip() or len(path) > 1000:
        raise ScheduledTaskError("A watched folder needs its path.")
    folder = Path(path.strip()).expanduser()
    if not folder.is_absolute() or not folder.is_dir():
        raise ScheduledTaskError(f"The watched folder must be an existing folder: {path}")
    watch = {"path": str(folder)}
    # Kept while the folder stays the same: a new folder starts from scratch.
    fingerprint = raw.get("fingerprint")
    if isinstance(fingerprint, str) and raw.get("path") == str(folder):
        watch["fingerprint"] = fingerprint
    return watch


def _grant(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ScheduledTaskError("Each grant must be {capability, target?, rule_id?}.")
    capability = raw.get("capability")
    target = raw.get("target")
    rule_id = raw.get("rule_id")
    if not isinstance(capability, str) or not capability.strip() or len(capability) > 120:
        raise ScheduledTaskError("A grant needs a capability.")
    if target is not None and (not isinstance(target, str) or len(target) > 1000):
        raise ScheduledTaskError("A grant target must be text.")
    if rule_id is not None and (not isinstance(rule_id, str) or len(rule_id) > 120):
        raise ScheduledTaskError("A grant rule_id must be text.")
    grant = {"capability": capability.strip(), "target": target or None}
    # The rule that asked (an approval card's): the grant covers that rule only.
    return {**grant, "rule_id": rule_id} if rule_id else grant


class ScheduleService:
    def __init__(
        self,
        repo: Any,
        clock: Any,
        ids: Any,
        *,
        project_exists: Callable[[str], bool] = lambda project_id: True,
        model_exists: Callable[[str], bool] = lambda model: True,
        skill_exists: Callable[[str], bool] = lambda name: True,
        agent_exists: Callable[[str], bool] = lambda agent_id: True,
        session_exists: Callable[[str], bool] = lambda session_id: True,
        project_name: Callable[[str], str | None] = lambda project_id: None,
        flow_status: Callable[[str], str | None] = lambda flow_run_id: None,
        check_model: Callable[[str], None] | None = None,
    ) -> None:
        self._repo = repo
        self._clock = clock
        self._ids = ids
        self._project_exists = project_exists
        self._model_exists = model_exists
        self._check_model = check_model
        self._skill_exists = skill_exists
        self._agent_exists = agent_exists
        self._session_exists = session_exists
        self._project_name = project_name
        self._flow_status = flow_status
        # Set by the Engine server: a validated proposal becomes the
        # `schedule.proposed` event the desktop shows as a card.
        self.on_proposed: Callable[[dict[str, Any]], None] | None = None
        # Set by the Engine server: a task a model changed or removed with its
        # tools (`schedule.changed`, so the desktop's lists follow).
        self.on_changed: Callable[[str, str], None] | None = None
        # Set by the Engine server: the runs of a task cancelled, switched off
        # or deleted that waited in a conversation's queue (already cancelled
        # here) leave that queue. Without an Engine (the terminal) the queue
        # it holds finds them cancelled when it gets to them.
        self.on_runs_cancelled: Callable[[dict[str, Any], list[dict[str, Any]]], None] | None = None
        # Rinari Agency: checks where an agent's rule delivers (`deliver_to`)
        # and returns it with ids; raises ValueError with a safe message.
        self.check_delivery: Callable[[str, Any], dict[str, Any]] | None = None

    # -- validation --------------------------------------------------------

    def _normalize(
        self, raw: dict[str, Any], current: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        merged = {**(current or {}), **raw}
        name = merged.get("name")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_NAME:
            raise ScheduledTaskError(f"The name must be 1..{MAX_NAME} characters.")
        kind = merged.get("kind", "agent")
        if kind not in KINDS:
            raise ScheduledTaskError("Kind must be agent, reminder, command, tool or flow.")
        try:
            # Relative to now only when the schedule itself is being set.
            if "schedule" in raw:
                merged["schedule"] = resolve_after(raw["schedule"], self._clock.now())
            schedule = parse_schedule(merged.get("schedule"), stored="schedule" not in raw)
        except ScheduleError as exc:
            raise ScheduledTaskError(str(exc)) from None
        prompt = merged.get("prompt") or ""
        if not isinstance(prompt, str) or len(prompt) > MAX_PROMPT:
            raise ScheduledTaskError(f"The prompt must be text up to {MAX_PROMPT} characters.")
        command = _command(merged.get("command")) if kind == "command" else None
        tool = _tool(merged.get("tool")) if kind == "tool" else None
        flow = _flow(merged.get("flow")) if kind == "flow" else None
        watch = _watch(merged.get("watch"))
        if watch is not None and kind == "reminder":
            raise ScheduledTaskError("A reminder cannot watch a folder.")
        # A command or tool task needs no prompt; with on_result=agent the
        # prompt is what to ask about the output.
        if not prompt.strip() and kind not in ("command", "tool", "flow"):
            raise ScheduledTaskError("Say what to do (agent) or what to remind (reminder).")
        project_id = merged.get("project_id") or None
        if project_id is not None and (
            not isinstance(project_id, str) or not self._project_exists(project_id)
        ):
            raise ScheduledTaskError(f"Unknown project: {project_id}")
        mode = merged.get("mode") or "build"
        if mode not in MODES:
            raise ScheduledTaskError("Mode must be plan, build or review.")
        permission_profile = merged.get("permission_profile") or None
        if permission_profile is not None and permission_profile not in PERMISSION_PROFILES:
            raise ScheduledTaskError("Permission mode must be read-only, workspace or full-access.")
        model = merged.get("model") or None
        if model is not None and (not isinstance(model, str) or not self._model_exists(model)):
            raise ScheduledTaskError(f"Unknown model: {model}")
        if model is not None and model != (current or {}).get("model") and self._check_model:
            self._check_model(model)
        skills = merged.get("skills") or []
        if not isinstance(skills, list) or len(skills) > MAX_SKILLS:
            raise ScheduledTaskError(f"Skills must be a list of up to {MAX_SKILLS} names.")
        for skill in skills:
            if not isinstance(skill, str) or not self._skill_exists(skill):
                raise ScheduledTaskError(f"Unknown skill: {skill}")
        grants_raw = merged.get("grants") or []
        if not isinstance(grants_raw, list) or len(grants_raw) > MAX_GRANTS:
            raise ScheduledTaskError(f"Grants must be a list of up to {MAX_GRANTS}.")
        grants: list[dict[str, Any]] = []
        for grant in map(_grant, grants_raw):
            if grant not in grants:
                grants.append(grant)
        agent_id = merged.get("agent_id") or None
        if agent_id is not None and (
            not isinstance(agent_id, str) or not self._agent_exists(agent_id)
        ):
            raise ScheduledTaskError(f"Unknown agent: {agent_id}")
        enabled = merged.get("enabled", True)
        notify = merged.get("notify") or "all"
        if notify not in NOTIFY:
            raise ScheduledTaskError(f"notify must be one of {', '.join(NOTIFY)}.")
        if not isinstance(enabled, bool):
            raise ScheduledTaskError("'enabled' must be a boolean.")
        target = merged.get("target") or "new_session"
        if target not in TARGETS:
            raise ScheduledTaskError("Target must be new_session or this_conversation.")
        session_id = merged.get("session_id") or None
        if target == "this_conversation":
            if kind != "agent":
                raise ScheduledTaskError("Only an agent task can run in its conversation.")
            if not isinstance(session_id, str) or not self._session_exists(session_id):
                raise ScheduledTaskError(f"Unknown conversation: {session_id}")
            # It runs with the conversation's own model, mode and permissions,
            # and asks for what it needs: a grant would outlive the run there.
            if grants:
                raise ScheduledTaskError(
                    "A task that runs in its conversation carries no grants: each run asks."
                )
            model, skills, permission_profile = None, [], None
        else:
            session_id = None
        deliver_to = self._delivery(agent_id, merged.get("deliver_to"))
        # Only a turn reads: a reminder, or a command nobody looks into, goes on from nothing.
        reads = kind == "agent" or (command or tool or {}).get("on_result") == "agent"
        use_last_result = merged.get("use_last_result", False)
        if not isinstance(use_last_result, bool):
            raise ScheduledTaskError("'use_last_result' must be a boolean.")
        if raw.get("use_last_result") and not reads:
            raise ScheduledTaskError(
                "Only a task that runs a turn (kind agent, or on_result agent) can use its "
                "last result."
            )
        return {
            "name": name.strip(),
            "kind": kind,
            "schedule": schedule.to_dict(),
            "prompt": prompt.strip(),
            "project_id": project_id,
            "mode": mode,
            "permission_profile": permission_profile,
            "model": model,
            "skills": list(dict.fromkeys(skills)),
            "grants": grants,
            "command": command,
            "tool": tool,
            "flow": flow,
            "watch": watch,
            "agent_id": agent_id,
            "target": target,
            "session_id": session_id,
            "deliver_to": deliver_to,
            "notify": notify,
            "use_last_result": use_last_result and reads,
            "enabled": enabled,
        }

    def _delivery(self, agent_id: str | None, raw: Any) -> dict[str, Any] | None:
        """Where an agent's rule also delivers its result: its team's office or a
        teammate (Rinari Agency). Only an agent's rule has an office."""
        if raw is None or raw == {}:
            return None
        if agent_id is None:
            raise ScheduledTaskError("Only a Rinari Agency agent's rule delivers to an office.")
        if self.check_delivery is None:
            raise ScheduledTaskError("Delivering to an office needs the Agency.")
        try:
            return self.check_delivery(agent_id, raw)
        except ValueError as exc:
            raise ScheduledTaskError(str(exc)) from None

    def validate(self, raw: dict[str, Any]) -> dict[str, Any]:
        """A task as `create` would store it, without storing it (proposals)."""
        return self._normalize(raw)

    def propose(
        self, raw: dict[str, Any], *, session_id: str = "", create: bool = False
    ) -> dict[str, Any]:
        """Validate a model's draft and announce it.

        With `create` (the owner asked in their own turn) the task is created
        at once; otherwise nothing is stored and the owner confirms it. Either
        way it carries no grants: permissions are only the owner's to give,
        and anything a run needs is asked for when it runs."""
        draft = self._normalize(raw)
        draft["grants"] = []
        result: dict[str, Any] = {
            "proposal": draft,
            "description": describe(parse_schedule(draft["schedule"])),
            "session_id": session_id,
            "created": False,
        }
        if create:
            result["task"] = self.create(draft)
            result["created"] = True
        if self.on_proposed is not None:
            self.on_proposed(result)
        return result

    # -- tasks -------------------------------------------------------------

    def siblings(self, task: dict[str, Any]) -> list[dict[str, Any]]:
        """The other enabled tasks of the same owner (agent or not) that run in the same
        conversation: what a new one may repeat. Empty for one in a fresh session."""
        if task.get("target") != "this_conversation" or not task.get("session_id"):
            return []
        return [
            self.view(other)
            for other in self._repo.list()
            if other["id"] != task["id"]
            and other.get("enabled")
            and other.get("session_id") == task["session_id"]
            and other.get("agent_id") == task.get("agent_id")
        ]

    def project_name(self, project_id: str | None) -> str | None:
        """The name of a task's project; None without one, or when it is gone."""
        if not project_id or not self._project_exists(project_id):
            return None
        return self._project_name(project_id)

    def view(self, task: dict[str, Any]) -> dict[str, Any]:
        schedule = self._schedule(task)
        # Without a next date it is off, whoever saved it: it cannot run by itself. And off,
        # the date it was going to run is not its next one.
        upcoming_at = task.get("next_run_at") if task["enabled"] else None
        enabled = upcoming_at is not None
        runs = {
            "last_run": self._repo.last_run(task["id"]),
            # Both may be far behind the last one: a run that waits for a permission is
            # followed by a skip each time its task is due.
            "active_run": self._repo.active_run(task["id"]),
            "last_result_run": self._repo.last_result_run(task["id"]),
        }
        told = {run["id"]: run for run in self._runs(task, [run for run in runs.values() if run])}
        return {
            **task,
            "enabled": enabled,
            "off_reason": None if enabled else self._off_reason(schedule),
            "description": describe(schedule),
            "next_run_at": upcoming_at,
            "next_runs": self._next_runs(schedule, upcoming_at),
            "unseen_problems": self._repo.unseen(task["id"]),
            **{name: told[run["id"]] if run else None for name, run in runs.items()},
        }

    def _next_runs(self, schedule: Schedule, first: float | None) -> list[dict[str, Any]]:
        if first is None:
            return []
        times = upcoming(schedule, first, self._clock.now(), NEXT_RUNS)
        return [{"at": at, "local": wall_clock(at)} for at in times]

    def time_zone(self) -> dict[str, str]:
        """The one every schedule is in: this machine's."""
        return time_zone(self._clock.now())

    def preview(self, raw: Any) -> dict[str, Any]:
        """When a schedule would run if it were saved now."""
        now = self._clock.now()
        try:
            schedule = parse_schedule(resolve_after(raw, now))
        except ScheduleError as exc:
            raise ScheduledTaskError(str(exc)) from None
        first = next_run(schedule, now)
        self._refuse_never({"enabled": True, "schedule": schedule.to_dict(), "next_run_at": first})
        return {
            "schedule": schedule.to_dict(),
            "description": describe(schedule),
            "next_runs": self._next_runs(schedule, first),
        }

    def runs(self, task_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """A task's runs as clients read them, the newest first."""
        return self._runs(self._repo.get(task_id), self._repo.runs(task_id, limit=limit))

    def page(
        self, task_id: str, limit: int, after: tuple[float, int] | None
    ) -> tuple[list[dict[str, Any]], tuple[float, int] | None]:
        """The same in parts: from `after` on, and where the next part begins."""
        runs, following = self._repo.page(task_id, limit, after)
        return self._runs(self._repo.get(task_id), runs), following

    def stats(self, task_id: str | None = None) -> dict[str, Any]:
        """How the last runs went (a task's, or every task's), in numbers."""
        return self._repo.stats(task_id)

    def run(self, run_id: str) -> dict[str, Any]:
        run = self._repo.run(run_id)
        if run is None:
            raise KeyError(run_id)
        return self._runs(self._repo.get(run["task_id"]), [run])[0]

    def _runs(
        self, task: dict[str, Any] | None, runs: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        sent = self._repo.deliveries_of([run["id"] for run in runs])
        return [records.view(run, task, sent.get(run["id"], []), self._flow_status) for run in runs]

    def _off_reason(self, schedule: Schedule) -> str:
        """Why a task that is off does not run: no date matches its schedule, its only
        time went by, or somebody switched it off (`paused_by` says who, if not the owner)."""
        if next_run(schedule, self._clock.now()) is not None:
            return "paused"
        return "time_passed" if schedule.kind == "once" else "never_runs"

    def list(self) -> list[dict[str, Any]]:
        return [self.view(task) for task in self._repo.list()]

    def get(self, task_id: str) -> dict[str, Any]:
        task = self._repo.get(task_id)
        if task is None:
            raise KeyError(task_id)
        return task

    def create(self, raw: dict[str, Any]) -> dict[str, Any]:
        task = self._normalize(raw)
        now = self._clock.now()
        task_id = self._ids.new("sch")
        task.update(created_at=now, updated_at=now)
        task["next_run_at"] = self._first_run(task, now)
        self._refuse_never(task)
        return self.view(self._repo.save(task_id, task))

    def update(self, task_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        current = self.get(task_id)
        if current["next_run_at"] is None:
            # Off, as it is shown: switching it on has to give it a date.
            current = {**current, "enabled": False}
        task = self._normalize(patch, current)
        now = self._clock.now()
        task.update(created_at=current["created_at"], updated_at=now)
        rescheduled = task["schedule"] != current["schedule"] or (
            task["enabled"] and not current["enabled"]
        )
        # A new schedule, or switching a task back on, counts from now: runs
        # missed while it was off are not caught up.
        task["next_run_at"] = self._first_run(task, now) if rescheduled else current["next_run_at"]
        if rescheduled:
            self._refuse_never(task)
        if "enabled" not in patch and not task["enabled"]:
            # Still off, and not by the owner's hand now: who paused it stays known
            # («Detener a todos» switches back on only what it switched off).
            task["paused_by"] = current.get("paused_by")
        keep: tuple[str, ...] = ()
        if not rescheduled:
            # It may be firing right now: the clock moves its date, and an edit about
            # something else does not put back the one it read.
            keep = ("next_run_at",)
            if "enabled" not in patch:
                keep += ("enabled", "paused_by")
        saved = self.view(self._repo.save(task_id, task, keep))
        if "enabled" in patch and not saved["enabled"]:
            # Switched off is stopped: a run that waits for its conversation does
            # not start later. Also when it was already off (a one-time task
            # switches off as it fires, while its run may still wait).
            self._cancel_waiting(saved)
        return saved

    def delete(self, task_id: str) -> bool:
        task = self._repo.get(task_id)
        if task is not None:
            self._cancel_waiting(task)
        return self._repo.delete(task_id)

    def _cancel_waiting(self, task: dict[str, Any]) -> None:
        runs = self._repo.cancel_queued_runs(task["id"], self._clock.now())
        if runs and self.on_runs_cancelled is not None:
            self.on_runs_cancelled(task, runs)

    def add_grant(
        self, task_id: str, capability: str, target: str | None, rule_id: str | None = None
    ) -> dict[str, Any]:
        task = self.get(task_id)
        grant = _grant({"capability": capability, "target": target, "rule_id": rule_id})
        grants = list(task["grants"])
        if grant not in grants:
            grants.append(grant)
        return self.update(task_id, {"grants": grants})

    @staticmethod
    def _refuse_never(task: dict[str, Any]) -> None:
        """A task that is on has a next date. A one-time task at a time that already
        passed would never run and stay on: an agent did that to «stop» its rules
        (22-oct). Stopping is cancelling."""
        if not task.get("enabled") or task.get("next_run_at") is not None:
            return
        try:
            parse_schedule(task["schedule"])
        except ScheduleError as exc:
            raise ScheduledTaskError(f"{exc} Give it another schedule.") from None
        if task["schedule"].get("kind") == "once":
            raise ScheduledTaskError(
                "That time already passed, so it would never run. To stop a task, cancel it "
                "(schedule.cancel) or switch it off; to run it once, give a time ahead or "
                "'after'."
            )

    def _first_run(self, task: dict[str, Any], now: float) -> float | None:
        return next_run(self._schedule(task), now)

    @staticmethod
    def _schedule(task: dict[str, Any]) -> Schedule:
        return parse_schedule(task["schedule"], stored=True)

    def rewind(self, now: float) -> None:
        """Work out again the next time of a task left waiting for a date far ahead."""
        for task in self._repo.list():
            planned = task["next_run_at"]
            if not task["enabled"] or planned is None:
                continue
            schedule = self._schedule(task)
            if out_of_reach(schedule, planned, now):
                self._repo.move_on(task["id"], planned, next_run(schedule, now), now)

    def passed(self, task: dict[str, Any], until: float) -> int:
        """How many of a due task's times nothing was open to run, before the one at `until`."""
        return times_before(self._schedule(task), task["next_run_at"], until)

    def last_due(self, task: dict[str, Any], now: float) -> float:
        """The last time a due task had to run: how late it is counts from it."""
        return last_due(self._schedule(task), task["next_run_at"], now)

    def advance(self, task: dict[str, Any], after: float) -> dict[str, Any] | None:
        """Move a task past the time it was due for (its run started or was skipped).

        To the first time ahead: what a long gap missed does not pile up. A
        one-time task is kept (with its history), switched off. Returns the task
        as it is now, None when it was removed meanwhile.
        """
        planned = task["next_run_at"]
        upcoming = following(self._schedule(task), planned, after)
        self._repo.move_on(task["id"], planned, upcoming, self._clock.now())
        return self._repo.get(task["id"])
