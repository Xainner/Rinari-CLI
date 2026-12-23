"""Production SubagentRunner: scoped AgentLoop per subagent (phase 6).

Children inherit the parent catalog and permission ceiling. Explicit agent
restrictions narrow that scope. Approvals route through the parent's consent
surface; budgets and cancellation remain linked to the spawning turn.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from rinari.agents.orchestrator import (
    AgentResult,
    SubagentRunSpec,
    extract_evidence,
    parse_validation_block,
)
from rinari.policy.approvals import ApprovalEngine
from rinari.policy.engine import PermissionProfile, PolicyEngine
from rinari.runtime.agent import AgentContext, AgentLoop
from rinari.runtime.budget import BudgetMeter, TurnBudgetLimits
from rinari.runtime.cancellation import CancellationToken
from rinari.shared.copies import work_tree
from rinari.shared.errors import CancelledError
from rinari.tools.native import all_native_tools
from rinari.tools.registry import ToolRegistry
from rinari.tools.runtime import ToolRuntime

_WRITE_TOOLS = frozenset({"fs.write", "fs.patch"})
_PROGRESS_LIMIT = 2000


class _ChildProgress:
    """What a subagent actually did, from its own tool and model events.

    A subagent stopped by the budget, a cancellation or an error has no final
    answer to parse, and the coordinator used to receive an empty result even
    when files had been written: it then redid the work.
    """

    def __init__(self) -> None:
        self.files: list[str] = []
        self.tools = 0
        self.last_progress = ""

    def note(self, event: str, payload: dict) -> None:
        if event == "tool.completed":
            self.tools += 1
            if payload.get("tool") in _WRITE_TOOLS and payload.get("ok") is not False:
                for path in _written_paths(payload.get("observation")):
                    if path not in self.files:
                        self.files.append(path)
        elif event == "model.content.completed":
            text = str(payload.get("content") or "").strip()
            if text:
                self.last_progress = text[:_PROGRESS_LIMIT]

    def summary(self, status: str) -> str:
        lines = [f"Stopped before finishing ({status}); {self.tools} tool calls ran."]
        if self.files:
            lines.append("Files written: " + ", ".join(self.files[:20]))
        if self.last_progress:
            lines.append("Last progress: " + self.last_progress)
        return "\n".join(lines)


def expose_allowlisted(definition, registry, exposure) -> None:
    """Show a child every tool its definition names, on-demand ones included.

    A definition that lists a tool means the child needs it; it must not hide
    behind capability.search, which the allowlist may not even include.
    """
    if not definition.tool_allowlist or exposure is None:
        return
    names = [name for name in registry.names() if definition.allows(name)]
    if names:
        exposure.activate(names, reason=f"agent {definition.name}", scope="session")


def _written_paths(observation: object) -> list[str]:
    import json

    if isinstance(observation, str):
        try:
            observation = json.loads(observation)
        except ValueError:
            return []
    if not isinstance(observation, dict) or observation.get("ok") is False:
        return []
    data = observation.get("data")
    if not isinstance(data, dict):
        return []
    if data.get("path"):
        return [str(data["path"])]
    rows = data.get("files")
    return (
        [str(row["path"]) for row in rows if isinstance(row, dict) and row.get("path")]
        if (isinstance(rows, list))
        else []
    )


class _LinkedToken(CancellationToken):
    """Cancelled when either its own flag or the parent session token sets."""

    def __init__(self, own: CancellationToken, parent: CancellationToken | None) -> None:
        super().__init__()
        self._own = own
        self._parent = parent

    @property
    def cancelled(self) -> bool:
        return (
            super().cancelled
            or self._own.cancelled
            or (self._parent is not None and self._parent.cancelled)
        )

    @property
    def reason(self) -> str:
        """The parent's cut takes this one with it: that is the reason then."""
        if self._parent is not None and self._parent.cancelled:
            return self._parent.reason
        return self._own.reason or super().reason

    def cancel(self, reason: str = "") -> None:
        super().cancel(reason)
        self._own.cancel(reason)
        if self._parent is not None:
            self._parent.cancel(reason)

    def throw_if_cancelled(self, message: str = "Operation cancelled") -> None:
        # The base implementation checks only the internal flag; the link
        # must be honored at every throw site (loop boundaries, tools).
        if self.cancelled:
            raise CancelledError(message, hint="The subagent was interrupted.")
        super().throw_if_cancelled(message)


# The parent's runtime facts a child also gets (D2).
_CHILD_FACTS = (
    "today",
    "timezone",
    "os",
    "shell",
    "tool_names",
    "version",
    "project_root",
    "project_folders",
    "project_trust",
    "project_trust_note",
)


@dataclass
class SubagentRuntimeConfig:
    """Everything the runner needs from the parent session."""

    caller: Any  # ModelCaller
    base_registry: ToolRegistry | None
    parent_token: CancellationToken
    policy: PolicyEngine
    sandbox_factory: Any  # (profile, cwd, write_roots) -> FilesystemSandbox
    parent_session_ctx: Any  # ToolContext of the session (clock, limits, artifact_root...)
    worktrees: Any | None = None  # WorktreeManager | None
    constitution: str = ""
    soul: str = ""
    runtime_policy: str = ""
    event_sink: Any = None
    hook_sink: Any = None
    parent_runtime: Any = None  # late-bound parent ToolRuntime
    activity_sink: Any = None
    project_instructions: Any = ()
    parent_profile: str = "workspace"
    caller_for: Any = None  # (agent_name) -> ModelCaller | None; None = inherit
    effort_for: Any = None  # (agent_name) -> effort str | None; None = inherit
    # Audit 2026-11, D2: children got no environment, no project instructions
    # and no compaction, so they used the wrong shell, ignored RINARI.md and
    # died when their context filled up.
    prepare_context: Any = None  # the session's context preparation (compaction)
    parent_base: Any = None  # () -> the parent's current AssemblerContext


class _SubagentRunner:
    def __init__(self, config: SubagentRuntimeConfig) -> None:
        self._config = config

    def run(self, spec: SubagentRunSpec) -> AgentResult:
        cfg = self._config
        definition = spec.definition
        progress = _ChildProgress()

        def activity(event, payload):
            progress.note(event, payload)
            self._activity(spec, event, payload)

        tool_ctx = self._build_tool_ctx(spec)
        self._activity(
            spec, "agent.context", {"cwd": str(tool_ctx.cwd), "profile": tool_ctx.profile.value}
        )
        registry = self._build_registry(spec)
        expose_allowlisted(definition, registry, tool_ctx.exposure)
        parent_runtime = cfg.parent_runtime() if cfg.parent_runtime else None
        runtime = ToolRuntime(
            registry,
            cfg.policy,
            self._approvals(spec),
            clock=cfg.parent_session_ctx.clock,
            event_sink=(
                (lambda event, payload: cfg.event_sink(spec.session_id, event, payload))
                if cfg.event_sink is not None
                else None
            ),
            # Children spill large output at the same configured threshold.
            **(
                {"spill_threshold_bytes": parent_runtime.spill_threshold_bytes}
                if isinstance(getattr(parent_runtime, "spill_threshold_bytes", None), int)
                else {}
            ),
        )
        # The policy scope is derived from tool_ctx (policy is enforced at
        # runtime, not by prompt text): profile here is the isolation key.
        # Per-agent model override (Phase 7): assigned caller wins, None inherits.
        caller = cfg.caller
        if cfg.caller_for is not None:
            try:
                override = cfg.caller_for(definition.name)
            except Exception:
                override = None
            if override is not None:
                caller = override
        # Per-agent effort (docs/desktop 03-A): stored config reaching the
        # existing reasoning_effort call path; None inherits session effort.
        effort = None
        if callable(getattr(cfg, "effort_for", None)):
            try:
                effort = cfg.effort_for(definition.name)
            except Exception:
                effort = None
        from copy import copy

        from rinari.application.vision import VisionCaller
        from rinari.runtime.model_caller import SessionModelGateway

        visual_caller = caller.current if isinstance(caller, SessionModelGateway) else caller
        if isinstance(visual_caller, VisionCaller):
            caller = copy(visual_caller)
            caller.activity_sink = activity
            caller.budget_getter = lambda: budget
        loop = AgentLoop(
            caller,
            runtime,
            _make_assembler(),
            event_sink=cfg.event_sink,
            hook_sink=cfg.hook_sink,
            activity_sink=activity,
            reasoning_effort=effort,
            prepare_context=cfg.prepare_context,
        )
        base = self._assembler_base(spec, definition, tool_ctx.cwd, registry)
        context = AgentContext(
            session_id=spec.agent_session,
            # The model this agent really calls: its measurements carry it, and
            # an empty one made every child measurement unattributable.
            model_ref=str(
                getattr(getattr(caller, "current", caller), "model_id", None)
                or getattr(cfg.parent_session_ctx, "model_ref", "")
                or ""
            ),
            tool_ctx=tool_ctx,
            assembler_base=base,
            # agent.message: what the coordinator sends while this agent
            # works is read before its next step (it was queued, never read).
            collect_steering=lambda: _coordinator_messages(spec),
            # The skills it activated stay in its requests (keep_skills).
            active_skills=lambda: tuple(
                (name, version, procedure)
                for name, (version, procedure) in (tool_ctx.skill_pins or {}).items()
            ),
        )
        parent_budget = getattr(spec, "parent_budget", None)
        own = definition.budget
        if parent_budget is not None:
            # Hierarchical ledger (P0.10): the child's spend forwards to
            # the spawning turn; the spawn itself is counted with depth. A
            # call ceiling the agent does not set is the parent's, applied to
            # the child's own calls: neither one uses up the other's.
            inherited = parent_budget.limits
            budget = parent_budget.spawn_child(
                TurnBudgetLimits(
                    max_model_calls=own.max_model_calls or inherited.max_model_calls,
                    max_tool_calls=own.max_tool_calls or inherited.max_tool_calls,
                    max_network_calls=own.max_tool_calls,
                    max_wall_time_s=own.max_wall_time_s,
                ),
                depth=spec.depth,
            )
        else:
            defaults = TurnBudgetLimits()
            budget = BudgetMeter(
                TurnBudgetLimits(
                    max_model_calls=own.max_model_calls or defaults.max_model_calls,
                    max_tool_calls=own.max_tool_calls or defaults.max_tool_calls,
                    max_network_calls=own.max_tool_calls,
                    max_wall_time_s=own.max_wall_time_s or defaults.max_wall_time_s,
                ),
                clock=cfg.parent_session_ctx.clock,
            )
        # Cancellation propagation: this subagent token reflects both the
        # orchestrator token (agent.cancel) and the parent session token
        # (session `rinari stop` / Ctrl+C), and cancel flows both ways.
        session_token = getattr(cfg.parent_session_ctx, "cancellation", None)
        cancel = _LinkedToken(spec.token, session_token)
        if isinstance(caller, VisionCaller):
            caller.token = cancel
        result_kind, content = "failed", ""
        error = ""
        try:
            turn = loop.turn(
                context,
                self._objective_prompt(definition, spec),
                cancel=cancel,
                budget=budget,
            )
            result_kind = turn.kind
            content = turn.content or ""
        except CancelledError:
            result_kind = "cancelled"
            content = ""
        except Exception as exc:
            result_kind = "error"
            content = ""
            error = f"{type(exc).__name__}: {exc}"

        status = {
            "answer": "completed",
            "truncated": "completed",
            "cancelled": "cancelled",
            "budget": "budget",
            "max_model_calls": "budget",
            "loop": "failed",
        }.get(result_kind, "failed")
        if error:
            status = "failed"

        import contextlib

        if tool_ctx.browser is not None:
            with contextlib.suppress(Exception):
                tool_ctx.browser.close()
        for process in tool_ctx.processes.list():
            with contextlib.suppress(Exception):
                tool_ctx.processes.kill(process)
        files_changed = list(progress.files)
        for path in self._collect_files(spec, content):
            if path not in files_changed:
                files_changed.append(path)
        if status != "completed":
            content = "\n".join(
                part for part in (content.strip(), progress.summary(status)) if part
            )
        patch, branch, commit, conflicts = "", None, None, ()
        if spec.worktree is not None and cfg.worktrees is not None and status == "completed":
            try:
                worktree_manager = cfg.worktrees
                committed = worktree_manager.commit_result(
                    spec.worktree, f"{definition.name}: {spec.objective[:80]}"
                )
                branch = spec.worktree.branch
                commit = committed.get("commit")
                patch = worktree_manager.patch(spec.worktree)
                files_changed = (
                    worktree_manager.changed_files_against_base(spec.worktree) or files_changed
                )
            except Exception as exc:
                errors = (error + f" worktree collection failed: {exc}").strip()
                if status == "completed":
                    status = "failed"
                    error = errors

        validation = parse_validation_block(content)
        return AgentResult(
            agent=definition.name,
            objective=spec.objective,
            status=status,
            # This is the coordinator's evidence, not a presentation preview.
            # ToolRuntime handles oversized tool delivery through artifacts.
            summary=content.strip(),
            evidence=tuple(extract_evidence(content)),
            files_changed=tuple(files_changed),
            validation=validation,
            patch=patch,
            branch=branch,
            commit=commit,
            conflicts=conflicts,
            error=error,
            usage=budget.snapshot(),
            provenance=definition.provenance,
        )

    # -- pieces ---------------------------------------------------------------

    def _build_registry(self, spec: SubagentRunSpec) -> ToolRegistry:
        definition = spec.definition
        registry = ToolRegistry()
        parent = self._config.parent_runtime() if self._config.parent_runtime else None
        source = parent.registry if parent is not None else self._config.base_registry
        tools = (
            [source.get(name) for name in source.names()]
            if source is not None
            else all_native_tools()
        )
        # What it does not get is said by name when it asks for it (A6).
        parents_only = "A sub-agent does not get it; the conversation that started this agent does."
        for tool in tools:
            if tool is None:
                continue
            # The live checklist is the main conversation's: a child's steps
            # are not the user's list.
            if tool.name.startswith(
                ("agent.", "channel.", "capability.", "checklist.", "followup.")
            ):
                registry.withheld[tool.name] = parents_only
                continue
            # Artifact import is the channel-bound half of attachment
            # delivery. Children must not inherit it with a stale host binding.
            if tool.name == "artifact.import":
                registry.withheld[tool.name] = parents_only
                continue
            # turn.finish is how any agent hands its answer in (0.4.6), not a
            # capability an allowlist grants or withholds.
            if definition.allows(tool.name) or tool.name == "turn.finish":
                registry.register(tool)
            else:
                registry.withheld[tool.name] = (
                    f"This agent ({definition.name}) was not given it; the conversation that "
                    "started it can run it."
                )
        # Discovery closures must search the restricted child catalog.
        from rinari.capability_search import capability_activation_tools, capability_search_tool

        for tool in [capability_search_tool(registry), *capability_activation_tools(registry)]:
            if definition.allows(tool.name):
                registry.register(tool)
            else:
                registry.withheld[tool.name] = (
                    f"This agent ({definition.name}) was not given it; the conversation that "
                    "started it can run it."
                )
        # What search finds runs through the door, always inside this child's
        # own restricted registry (F42).
        from rinari.tools.door import DOOR_TOOL, door_tool

        if registry.get("capability.search") is not None and registry.get(DOOR_TOOL) is None:
            registry.register(door_tool())
        return registry

    def _build_tool_ctx(self, spec: SubagentRunSpec):
        cfg = self._config
        parent_ctx = cfg.parent_session_ctx
        from rinari.tools.native.process import ProcessRegistry

        definition = spec.definition
        worktree_path: Path | None = spec.worktree.path if spec.worktree else None
        # Of a child conversation with a copy of its own: there, like its parent.
        cwd = worktree_path or work_tree(spec.project_root, parent_ctx.cwd) or parent_ctx.cwd
        rank = {
            PermissionProfile.READ_ONLY: 0,
            PermissionProfile.WORKSPACE: 1,
            PermissionProfile.FULL_ACCESS: 2,
        }
        from rinari.policy.sandbox import FilesystemSandbox, working_roots
        from rinari.tools.exposure import ToolExposure

        def permissions(parent) -> tuple[PermissionProfile, FilesystemSandbox]:
            """The child's profile and sandbox under the parent's (never wider)."""
            profile = parent.profile
            if definition.profile != "inherit":
                requested = PermissionProfile(definition.profile)
                if rank[requested] < rank[profile]:
                    profile = requested
            parent_sandbox = parent.sandbox
            unrestricted = profile == PermissionProfile.FULL_ACCESS and parent_sandbox.unrestricted
            if profile == PermissionProfile.READ_ONLY:
                write_roots: tuple[Path, ...] = ()
            elif worktree_path:
                write_roots = (cwd,)
            elif parent_sandbox.unrestricted and not unrestricted:
                # A narrower child of a full-access parent: the parent names no
                # roots, so the child gets the session's own folders instead of
                # none (before, it could not write even inside the project).
                write_roots = working_roots(
                    getattr(parent, "project_root", None),
                    getattr(parent, "cwd", None),
                    tuple(getattr(parent, "extra_project_roots", ()) or ()),
                    getattr(parent, "user_home", None),
                )
            else:
                write_roots = parent_sandbox.write_roots
            return profile, FilesystemSandbox(
                read_root=cwd if worktree_path else parent_sandbox.read_root,
                write_roots=write_roots,
                unrestricted=unrestricted,
                # Reads are free in every profile; the policy still asks for secrets.
                unrestricted_reads=True,
                approved_read_roots=parent_sandbox.approved_read_roots,
            )

        profile, sandbox = permissions(parent_ctx)
        parent_refresh = getattr(parent_ctx, "current_permissions", None)
        current_permissions = None
        if parent_refresh is not None:

            def current_permissions(ctx):
                # The session's permissions now, narrowed for this child again.
                parent_now = parent_refresh(parent_ctx)
                now, sandbox_now = permissions(parent_now)
                if now is ctx.profile and parent_now.read_profile is ctx.read_profile:
                    return ctx
                return replace(
                    ctx, profile=now, sandbox=sandbox_now, read_profile=parent_now.read_profile
                )

        token = _LinkedToken(spec.token, getattr(parent_ctx, "cancellation", None))
        from rinari.browser import BrowserManager
        from rinari.tools.activity import activity_output_sink

        browser = BrowserManager(
            session_id=spec.agent_session,
            # Rinari's home, wherever it is: where deleting the conversation looks.
            home_root=getattr(parent_ctx.browser, "home_root", None)
            or (parent_ctx.user_home or parent_ctx.artifact_root) / ".rinari",
        )
        # The turn that started it: the context the session was built with has none.
        parent_state = spec.turn_state or getattr(parent_ctx, "turn_state", None)
        return replace(
            parent_ctx,
            # Tool output spills use this ID as a directory component.
            # Keep it aligned with the browser's portable child namespace.
            session_id=spec.agent_session,
            # The turn's facts, with what is only its own (`AgentTurnState`).
            turn_state=parent_state.for_agent()
            if hasattr(parent_state, "for_agent")
            else parent_state,
            cwd=cwd,
            project_root=spec.project_root,
            profile=profile,
            sandbox=sandbox,
            current_permissions=current_permissions,
            cancellation=token,
            processes=ProcessRegistry(),
            exposure=ToolExposure(),
            browser=browser,
            pty=None,
            channel_host=None,
            memory_source=None,
            # A child proposes no memory of its own (memory.propose refuses
            # outside the owner's conversation): the parent's timeline sink
            # would otherwise receive events under the child's session id.
            activity_sink=None,
            ask_user=None,
            web_snapshots={},
            # What this agent activates is its own: no session record holds it.
            skill_pins={},
            change_tracker=None,
            worktree=None,
            output_sink=activity_output_sink(
                lambda event, payload: self._activity(spec, event, payload)
            ),
        )

    def _approvals(self, spec):
        parent = self._config.parent_runtime() if self._config.parent_runtime else None
        if parent is None:
            return ApprovalEngine(prompt=None)
        cancellation = _LinkedToken(spec.token, self._config.parent_token)

        class InheritedApprovals:
            def still_allows(self, request, grant):
                return parent.approvals.still_allows(
                    replace(request, session_id=spec.session_id), grant
                )

            def check(self, request):
                return parent.approvals.check(
                    replace(
                        request,
                        session_id=spec.session_id,
                        cancellation=cancellation,
                        description=(
                            f"[{spec.definition.name} · {spec.agent_id}] {request.description}"
                        ),
                    )
                )

        return InheritedApprovals()

    def _activity(self, spec, event, payload):
        if self._config.activity_sink is not None:
            self._config.activity_sink(
                "agent.activity",
                {
                    **payload,
                    "agent_id": spec.agent_id,
                    "nickname": spec.nickname,
                    "agent": spec.definition.name,
                    "child_event": event,
                    "objective": spec.objective,
                },
            )

    def _assembler_base(self, spec: SubagentRunSpec, definition, cwd=None, registry=None) -> Any:
        cfg = self._config
        from rinari.prompts.assembler import AssemblerContext

        parent = None
        if callable(cfg.parent_base):
            try:
                parent = cfg.parent_base()
            except Exception:
                parent = None
        environment = None
        instructions = cfg.project_instructions
        if parent is not None:
            facts = parent.environment or {}
            # What the child needs to work in the same place as its parent
            # (D2); nothing about the owner's chats, schedules or presence.
            environment = {key: facts[key] for key in _CHILD_FACTS if key in facts}
            instructions = parent.project_instructions or instructions
        if cwd is not None:
            environment = {**(environment or {}), "cwd": str(cwd)}
        return AssemblerContext(
            session_kind="PROJECT" if spec.project_root else "CHAT",
            constitution=cfg.constitution,
            runtime_policy=(
                f"You are the {definition.name} subagent (scoped, bounded). "
                f"{definition.objective}\n"
                "Your report goes to the agent that delegated this task, not to the user. "
                "What you write for people (files, documents, messages) follows the "
                "project's instructions and language.\n"
                f"Finish with a ```json validation block "
                f'({{ "tests": "passed|failed|skipped" , "lint": ... }}) when you verified.'
                + _lacking_note(cfg.constitution, registry)
            ),
            soul=cfg.soul,
            project_instructions=instructions,
            environment=environment,
        )

    @staticmethod
    def _objective_prompt(definition, spec: SubagentRunSpec) -> str:
        lines = [
            f"TASK ({definition.name} subagent):",
            spec.objective,
        ]
        if spec.context:
            lines.append("CONTEXT:")
            for key, value in spec.context.items():
                lines.append(f"- {key}: {value}")
        lines.append(
            "Work strictly within this objective. Report a concise summary with "
            "file:line evidence and the validation block."
        )
        return "\n".join(lines)

    def _collect_files(self, spec: SubagentRunSpec, content: str) -> list[str]:
        refs = extract_evidence(content)
        files: list[str] = []
        for ref in refs:
            if not ref.startswith("artifact://"):
                path_part = ref.split(":", 1)[0] if ":" in ref else ref
                if " " not in path_part:
                    files.append(path_part)
        return sorted(set(files))[:40]


def _make_assembler():
    from rinari.prompts.assembler import PromptAssembler

    return PromptAssembler()


def make_subagent_runner(config: SubagentRuntimeConfig) -> _SubagentRunner:
    return _SubagentRunner(config)


__all__ = ["SubagentRuntimeConfig", "_LinkedToken", "make_subagent_runner"]


def _lacking_note(constitution: Any, registry: Any) -> str:
    """One line for the tools the shared guidelines name that this agent was
    not given (2026-12 review): the constitution told every subagent to keep
    follow-ups with `followup.suggest`, which no subagent has."""
    import re

    withheld = getattr(registry, "withheld", None) or {}
    text = str(getattr(constitution, "text", constitution) or "")
    named = dict.fromkeys(re.findall(r"`([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)`", text))
    lacking = [name for name in named if name in withheld and registry.get(name) is None]
    if not lacking:
        return ""
    return (
        f"\nThe guidelines above name tools you do not have here ({', '.join(lacking)}): "
        "put what they would keep in your report instead."
    )


def _coordinator_messages(spec: SubagentRunSpec) -> list:
    import queue

    from rinari.agents.orchestrator import CoordinatorMessage
    from rinari.models.types import ChatMessage

    messages = []
    while True:
        try:
            item = spec.messages.get_nowait()
        except queue.Empty:
            return messages
        text = item.text if isinstance(item, CoordinatorMessage) else str(item)
        origin: dict = {"kind": "coordinator", "source": "coordinator"}
        if isinstance(item, CoordinatorMessage):
            origin["steer_id"] = item.steer_id
        messages.append(
            ChatMessage(
                role="user",
                content=f"Instruction from the main agent (coordinator):\n{text}",
                display_content=text,
                origin=origin,
            )
        )
