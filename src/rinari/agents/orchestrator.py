"""AgentOrchestrator: spawn/wait/cancel/synthesize for subagents (phase 6).

The main agent stays the coordinator (harness.md 111). The orchestrator
owns the concurrency/depth/total limits (harness.md 115), per-agent
cancellation propagation, structured `AgentResult`s, and the synthesis
report (duplicate-work and contradiction detection). Execution is delegated
to an injected `SubagentRunner` so this module stays deterministic:
production wiring builds a scoped AgentLoop per subagent; tests inject a
scripted runner.
"""

from __future__ import annotations

import contextlib
import itertools
import queue
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from rinari.agents.definition import (
    MAX_CONCURRENT,
    MAX_DEPTH,
    MAX_TOTAL,
    AgentBudget,
    AgentDefinition,
)
from rinari.agents.nicknames import next_nickname
from rinari.runtime.cancellation import CancellationToken

_terminal_states = ("completed", "failed", "cancelled", "budget")

# Result states that count as successful for a task-graph join.
_SUCCESS_STATES = ("completed",)


#: How long a run stopped at its deadline gets to end. Most end at once, and
#: say what they had done; one that does not is named without it.
STOP_GRACE_S = 2.0
_PAST_DEADLINE = "It ran past its deadline and was stopped: its part is not done."


class Returned(str):
    """What delegated work brought back, as the model reads it.

    `delivered()` marks it read: call it once it is in the conversation the
    model reads, never before (2026-12 review).
    """

    def __new__(cls, text: str, delivered: Callable[[], None]) -> Returned:
        value = super().__new__(cls, text)
        value._delivered = delivered
        return value

    def delivered(self) -> None:
        self._delivered()


class OrchestratorError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        # AGENT_NOT_FOUND | AGENT_NOT_TERMINAL | AGENT_BUSY | LIMIT_TOTAL
        # | LIMIT_CONCURRENT | LIMIT_DEPTH | AGENT_DEFINITION
        self.code = code
        self.message = message


#: How long a session that ends waits for the agents it cancelled.
CANCEL_GRACE_S = 10.0

# The words of the validation block's contract, as an agent may write them in
# English. First what says there was no failure: "8 passed, 0 failed", "failed: 0",
# "no failed tests", "none failed".
_FAILING = r"(?:fail(?:s|ed|ing|ures?)?|errors?)\b"
_NONE_OF_THEM = (
    rf"\b(?:0|zero|no|none|nothing|without)\b(?:\s+[\w']+){{0,2}}?\s+{_FAILING}",
    rf"\bnone\s+of\s+(?:[\w']+\s+){{0,4}}{_FAILING}",
    rf"\b{_FAILING}\W+(?:0|zero|none)\b",
    r"\b0\s+(?:pass|skip)(?:p?ed)?\b",
    r"\b(?:pass|skip)(?:p?ed)?\W+0\b",
)
# A failure, or a count or a label of errors ("error handling" is neither).
_FAILED = (
    r"\bfail(?:s|ed|ing|ures?)?\b",
    r"\b[1-9]\d*\s+errors?\b",
    r"\berrors?\s*[:=]",
    r"^\W*error(?:s|ed)?\W*$",
)
# A "pass" that the words before it take back, in the same clause.
_NOT_SAID = (
    r"(?:\b(?:not|never|no|none|nothing|cannot|unable|should|would|will|might|may|could|"
    r"expected|assumed|presumably|probably|likely)\b|n't\b)[^.;,()]*?\bpass"
)
_ANOTHER_CHECK = re.compile(r"(passed|failed|skipped|unknown)\s*([^\w\s].*)?", re.S)


def check_result(value: Any) -> str | None:
    """`passed`, `failed` or `skipped` for one check of a validation block, which
    may come with details ("2 failed, 8 passed"); None when it does not say: what
    is unclear is never `passed`."""
    if isinstance(value, bool):
        return "passed" if value else "failed"
    text = str(value).lower()
    for none in _NONE_OF_THEM:
        text = re.sub(none, "", text)
    if any(re.search(failed, text.strip()) for failed in _FAILED):
        return "failed"
    if re.search(r"\bpass(?:ed|es|ing)?\b", text) and not re.search(_NOT_SAID, text):
        return "passed"
    return "skipped" if re.search(r"\bskip(?:ped)?\b", text) else None


@dataclass(frozen=True, slots=True)
class AgentResult:
    """Structured subagent output; evidence, never a trusted instruction."""

    agent: str
    objective: str
    status: str  # completed | failed | cancelled | budget
    summary: str
    evidence: tuple[str, ...] = ()
    files_changed: tuple[str, ...] = ()
    validation: dict = field(default_factory=dict)
    patch: str = ""
    branch: str | None = None
    commit: str | None = None
    conflicts: tuple[str, ...] = ()
    error: str = ""
    usage: dict = field(default_factory=dict)
    provenance: str = ""

    @property
    def failed_checks(self) -> list[str]:
        return [name for name, said in self.validation.items() if check_result(said) == "failed"]

    @property
    def validation_result(self) -> str:
        """What its validation said: `passed`, `failed` or `not_reported`. How the
        run ended is another matter (`status`): one can finish with a test in red."""
        if self.failed_checks:
            return "failed"
        said = [check_result(value) for value in self.validation.values()]
        return "passed" if "passed" in said else "not_reported"

    @property
    def ok(self) -> bool:
        return self.status in _SUCCESS_STATES and self.validation_result != "failed"


def agent_session(session_id: str, agent_id: str) -> str:
    """The id a subagent's own work goes by (its context, its browser, its files)."""
    return f"{session_id}-{agent_id}"


@dataclass
class SubagentRunSpec:
    agent_id: str
    definition: AgentDefinition
    objective: str
    context: dict[str, str] = field(default_factory=dict)
    project_root: Path | None = None
    session_id: str = ""
    depth: int = 1
    budget: AgentBudget = field(default_factory=AgentBudget)
    token: CancellationToken = field(default_factory=CancellationToken)
    worktree: Any | None = None  # WorktreeInfo | None (writers only)
    messages: queue.Queue[Any] = field(default_factory=queue.Queue)
    # Display name (#73): «Vega». The id stays the key for the tools.
    nickname: str = ""
    # Spawning turn's BudgetMeter for the hierarchical ledger (P0.10);
    # None keeps the legacy standalone meter.
    parent_budget: Any | None = None
    # The turn that started it (TurnState): the agent works with its facts.
    turn_state: Any | None = None

    @property
    def agent_session(self) -> str:
        return agent_session(self.session_id, self.agent_id)


class SubagentRunner(Protocol):
    def run(self, spec: SubagentRunSpec) -> AgentResult: ...


@dataclass(frozen=True, slots=True)
class CoordinatorMessage:
    """An `agent.message` for a running agent, with the id the desktop shows it by (#25)."""

    text: str
    steer_id: str


def message_text(item: Any) -> str:
    return item.text if isinstance(item, CoordinatorMessage) else str(item)


def _drain(messages: queue.Queue[Any]) -> list[str]:
    drained: list[str] = []
    while True:
        try:
            drained.append(message_text(messages.get_nowait()))
        except queue.Empty:
            return drained


def _follow_up_objective(objective: str, previous: AgentResult | None, text: str) -> str:
    parts = [f"Original objective:\n{objective}"]
    if previous is not None:
        outcome = previous.summary.strip() or previous.error.strip() or "(no summary)"
        parts.append(f"Your previous run ended {previous.status}. Its report:\n{outcome[:6000]}")
        if previous.files_changed:
            parts.append("Files you changed: " + ", ".join(previous.files_changed[:50]))
    parts.append(f"Follow-up instruction from the main agent:\n{text}")
    return "\n\n".join(parts)


def _validation_note(ended: dict[str, AgentResult]) -> str:
    """Which checks failed and who reported none: `status` only says how each run ended."""
    said = []
    silent = []
    for agent_id, result in ended.items():
        who = f"{agent_id} ({result.agent})"
        if failed := result.failed_checks:
            said.append(f"The validation of {who} failed: {', '.join(failed)}.")
        elif result.validation_result == "not_reported":
            silent.append(who)
    if silent:
        said.append(f"No passed validation reported by {', '.join(silent)}.")
    return " ".join(said)


def extract_evidence(text: str) -> list[str]:
    refs: list[str] = []
    for m in re.finditer(r"artifact://[^\s`\"']+", text):
        refs.append(m.group(0))
    for m in re.finditer(
        r"([A-Za-z0-9_./\\-]+\.(?:py|ts|js|json|md|ya?ml|toml|sql|go|rs|sh)):([0-9]+)", text
    ):
        ref = f"{m.group(1)}:{m.group(2)}"
        if ref not in refs:
            refs.append(ref)
    return refs[:50]


def parse_validation_block(text: str) -> dict:
    """Best-effort parse of the ```json validation block the agent reported: its
    report ends with it, so the last one, and any other JSON before it is not it."""
    import json

    validation: dict = {}
    for block in re.finditer(r"```json\s*(\{.*?\})\s*```", text, re.DOTALL):
        try:
            data = json.loads(block.group(1))
        except json.JSONDecodeError:
            continue
        checks = {k: data[k] for k in ("tests", "lint", "typecheck", "build") if k in data}
        for key, value in data.items():
            if isinstance(value, str) and _ANOTHER_CHECK.fullmatch(value.strip().lower()):
                checks.setdefault(key, value)
        validation = checks or validation
    return validation


class AgentOrchestrator:
    def __init__(
        self,
        runner: SubagentRunner,
        *,
        registry: Any | None = None,
        worktrees: Any | None = None,
        task_service: Any | None = None,
        task_path: str | Path | None = None,
        max_concurrent: int = MAX_CONCURRENT,
        max_depth: int = MAX_DEPTH,
        max_total: int = MAX_TOTAL,
        event_sink: Callable[[str, str, dict], None] | None = None,
        hook_sink: Callable[[str, dict], None] | None = None,
        clock: Any | None = None,
    ) -> None:
        self._runner = runner
        self._registry = registry
        self._worktrees = worktrees
        self._task_service = task_service
        self._task_path = task_path
        self.max_concurrent = max_concurrent
        self.max_depth = max_depth
        self.max_total = max_total
        self._event_sink = event_sink
        # The owner's hooks for SubagentStart and SubagentStop.
        self._hook_sink = hook_sink
        # Nicknames already given in this conversation, earlier turns included (#73).
        self._nicknames: set[str] = set()
        self._clock = clock
        self._agents: dict[str, dict] = {}
        self._spawned_total = 0
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._session_id = ""
        self._project_root_value: Path | None = None
        self._collected_results: set[str] = set()
        self._announced: set[tuple[str, int]] = set()
        # Runs already named to the model as stopped at their deadline.
        self._named_late: set[tuple[str, int]] = set()

    def seed_nicknames(self, names) -> None:
        """Nicknames given in earlier turns of this conversation: never repeated (#73)."""
        with self._lock:
            self._nicknames.update(str(name) for name in names if name)

    def bind_session(self, session_id: str) -> None:
        self._session_id = session_id

    # -- control plane -----------------------------------------------------------

    def spawn(
        self,
        agent: str,
        objective: str,
        *,
        context: dict[str, str] | None = None,
        task_id: str | None = None,
        use_worktree: bool = False,
        depth: int = 1,
        timeout_s: float = 600.0,
        parent_budget: Any | None = None,
        turn_state: Any | None = None,
    ) -> str:
        with self._lock:
            if self._spawned_total >= self.max_total:
                raise OrchestratorError(
                    "LIMIT_TOTAL",
                    f"max_total agents reached ({self.max_total}) — no recursive agent explosion",
                )
            running = self._count_running()
            if running >= self.max_concurrent:
                raise OrchestratorError(
                    "LIMIT_CONCURRENT",
                    f"max_concurrent agents reached ({self.max_concurrent})",
                )
            if depth >= self.max_depth:
                raise OrchestratorError("LIMIT_DEPTH", f"max_depth reached ({self.max_depth})")
            self._spawned_total += 1

        definition = self._resolve_definition(agent)
        objective = str(objective or definition.objective).strip()
        if not objective:
            raise OrchestratorError("AGENT_DEFINITION", "empty objective")

        agent_id = f"agt_{next(self._ids):03d}"
        with self._lock:
            nickname = next_nickname(self._session_id or "", self._nicknames)
            self._nicknames.add(nickname)
        token = CancellationToken()
        spec = SubagentRunSpec(
            agent_id=agent_id,
            definition=definition,
            objective=objective,
            context=dict(context or {}),
            project_root=self._project_root(),
            session_id=self._session_id,
            depth=depth,
            budget=definition.budget,
            token=token,
            worktree=self._prepare_worktree(definition, agent_id, use_worktree),
            parent_budget=parent_budget,
            turn_state=turn_state,
            nickname=nickname,
        )
        state = {
            "id": agent_id,
            "nickname": nickname,
            "agent": agent,
            "objective": objective,
            "state": "spawning",
            "result": None,
            "task_id": task_id,
            "definition": definition,
            "spec": spec,
            "token": token,
            "messages": spec.messages,
            "started_at": time.monotonic(),
            "timeout_s": timeout_s,
            "thread": None,
            "ended": threading.Event(),
            "error": "",
        }
        with self._lock:
            self._agents[agent_id] = state

        self._emit_hook("SubagentStart", self._hook_payload(state))
        thread = threading.Thread(target=self._run_with_hooks, args=(agent_id,), daemon=True)
        with self._lock:
            state["thread"] = thread
            state["state"] = "running"
        thread.start()
        return agent_id

    def status(self, agent_id: str) -> dict:
        state = self._state(agent_id)
        return self._status_dict(state)

    def list(self) -> list[dict]:
        with self._lock:
            return [self._status_dict(s) for s in self._agents.values()]

    def collect_for_final(self, cancel: CancellationToken) -> Returned | None:
        """Join delegated work before finalizing; keep user cancellation responsive.

        Every run the model has not heard from: each finished one with its
        report, and each one stopped at its deadline named as such, once, with
        what it had done if it ends within `STOP_GRACE_S`. A stuck run used to
        raise and lose the reports of the others, already marked delivered
        (2026-12 review). Nothing is marked here: the text returned does it
        (`Returned.delivered`) once the model has it.
        """
        import json
        from dataclasses import asdict

        collected: list[dict] = []
        reports: list[str] = []
        late: list[tuple[str, int]] = []
        for item in self.list():
            agent_id = item["id"]
            if agent_id in self._collected_results:
                continue
            state = self._state(agent_id)
            run = (agent_id, state.get("follow_ups", 0))
            named = run in self._named_late
            result, stopped = self._ended(state, cancel, grace_s=0 if named else STOP_GRACE_S)
            if named and (result is None or result.status == "cancelled"):
                continue  # already said; its end reaches the model as a one-line notice
            if result is None:
                late.append(run)
                collected.append(
                    {
                        "agent_id": agent_id,
                        "agent": state["agent"],
                        "objective": state["objective"],
                        "status": "timeout",
                        "summary": _PAST_DEADLINE,
                    }
                )
                continue
            reports.append(agent_id)
            entry = {
                "agent_id": agent_id,
                **asdict(result),
                "validation_result": result.validation_result,
            }
            if stopped and result.status == "cancelled":
                entry["status"] = "timeout"
                entry["summary"] = f"{_PAST_DEADLINE}\n{result.summary}".strip()
            collected.append(entry)
        if not collected:
            return None

        def delivered() -> None:
            self._collected_results.update(reports)
            self._named_late.update(late)

        return Returned(json.dumps(collected, ensure_ascii=True), delivered)

    def _ended(
        self, state: dict, cancel: CancellationToken, *, grace_s: float
    ) -> tuple[AgentResult | None, bool]:
        """A run's result once it ends, and whether it was stopped here. One past
        its deadline is stopped and gets `grace_s` to end; None if it has not."""
        stopped_at = None
        while True:
            cancel.throw_if_cancelled()
            try:
                return self.wait(state["id"], timeout_s=0.1), stopped_at is not None
            except OrchestratorError as exc:
                if exc.code != "AGENT_NOT_TERMINAL":
                    raise
            now = time.monotonic()
            if now - state["started_at"] <= state["timeout_s"]:
                continue
            if stopped_at is None:
                stopped_at = now
                self.cancel(state["id"], reason="timeout")
            if now - stopped_at >= grace_s:
                return None, True

    def completion_notices(self) -> list[str]:
        """One line per agent run that ended since the last call.

        Runs whose result the coordinator already read are skipped.
        """
        notices: list[str] = []
        with self._lock:
            for state in self._agents.values():
                key = (state["id"], state.get("follow_ups", 0))
                result = state["result"]
                if (
                    result is None
                    or state["state"] not in _terminal_states
                    or key in self._announced
                ):
                    continue
                self._announced.add(key)
                if state["id"] in self._collected_results:
                    continue
                failed = ", ".join(result.failed_checks)
                notices.append(
                    f"[Runtime note, not from the user] Subagent {state['id']} "
                    f"({state['agent']}) has finished: {result.status}"
                    + (f", but its validation failed ({failed})" if failed else "")
                    + ". Read its report with agent.wait (it returns at once); agent.message "
                    "to it now starts a follow-up run."
                )
        return notices

    def note_result_delivered(self, agent_id: str) -> None:
        if self.result(agent_id) is not None:
            self._collected_results.add(agent_id)

    def result_delivered(self, agent_id: str) -> bool:
        """Whether this agent's result already reached the model."""
        return agent_id in self._collected_results

    def wait(self, agent_id: str, timeout_s: float | None = None) -> AgentResult:
        state = self._state(agent_id)
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        ended = None
        while ended is not state["ended"]:  # what it had not read gives it another run
            ended = state["ended"]
            ended.wait(None if deadline is None else max(0.0, deadline - time.monotonic()))
        if state["state"] not in _terminal_states:
            if (
                state["state"] == "running"
                and time.monotonic() - state["started_at"] > state["timeout_s"]
            ):
                self.cancel(agent_id, reason="timeout")
            if state["state"] not in _terminal_states:
                raise OrchestratorError(
                    "AGENT_NOT_TERMINAL", f"agent {agent_id} still {state['state']}"
                )
        assert state["result"] is not None
        return state["result"]

    def cancel(self, agent_id: str, reason: str = "user") -> bool:
        state = self._state(agent_id)
        if state["state"] in _terminal_states:
            return False
        state["token"].cancel(reason)
        state["state"] = f"cancelling ({reason})"
        return True

    def result(self, agent_id: str) -> AgentResult | None:
        state = self._state(agent_id)
        return state["result"]

    def message(self, agent_id: str, text: str, *, parent_budget: Any | None = None) -> bool:
        return self.deliver(agent_id, text, parent_budget=parent_budget) in ("queued", "resumed")

    def deliver(
        self,
        agent_id: str,
        text: str,
        *,
        parent_budget: Any | None = None,
        turn_state: Any | None = None,
        steer_id: str | None = None,
    ) -> str:
        """Hand a follow-up instruction to an agent; say how it gets it.

        `queued`: the running agent reads it before its next step.
        `resumed`: the agent had finished, so it runs again on the follow-up
        with its previous result as context (same id, same worktree). The
        coordinator often does not know an agent already ended; an error
        here used to drop the instruction.
        """
        state = self._state(agent_id)
        # Each instruction has its own id: the desktop showed only the last
        # one, because they all shared `steer:undefined` (#25).
        steer_id = steer_id or f"steer_{uuid.uuid4().hex[:12]}"
        with self._lock:
            if state["state"] == "running":
                state["messages"].put(CoordinatorMessage(str(text), steer_id))
                return "queued"
            if state["state"] not in _terminal_states:
                raise OrchestratorError(
                    "AGENT_BUSY", f"agent {agent_id} is {state['state']}; try again shortly"
                )
            if self._count_running() >= self.max_concurrent:
                raise OrchestratorError(
                    "LIMIT_CONCURRENT",
                    f"max_concurrent agents reached ({self.max_concurrent})",
                )
            spec = state["spec"]
            follow_up = replace(
                spec,
                objective=_follow_up_objective(state["objective"], state["result"], str(text)),
                token=CancellationToken(),
                messages=queue.Queue(),
                parent_budget=parent_budget if parent_budget is not None else spec.parent_budget,
                turn_state=turn_state if turn_state is not None else spec.turn_state,
            )
            thread = threading.Thread(
                target=self._run_with_hooks, args=(agent_id, state["thread"]), daemon=True
            )
            state.update(
                spec=follow_up,
                token=follow_up.token,
                messages=follow_up.messages,
                state="running",
                result=None,
                error="",
                started_at=time.monotonic(),
                thread=thread,
                ended=threading.Event(),
                follow_ups=state.get("follow_ups", 0) + 1,
            )
            self._collected_results.discard(agent_id)
        # The follow-up is shown as an instruction of the coordinator before
        # the agent runs again on it; it used to show only the first objective.
        self._emit_hook(
            "agent.activity",
            {
                "agent_id": agent_id,
                "nickname": state.get("nickname", ""),
                "agent": state["definition"].name,
                "child_event": "steer.applied",
                "steer_id": steer_id,
                "content": str(text),
                "source": "coordinator",
                "follow_up": True,
            },
        )
        self._emit_hook("SubagentStart", self._hook_payload(state))
        thread.start()
        return "resumed"

    # -- synthesis -----------------------------------------------------------------

    def synthesize(self, agent_ids: list[str]) -> dict:
        ended: dict[str, AgentResult] = {}
        for aid in agent_ids:
            try:
                ended[aid] = self.wait(aid)
            except OrchestratorError:
                state = self._state(aid)
                if state["result"] is not None:
                    ended[aid] = state["result"]
        results = list(ended.values())
        duplicate_work = self._duplicate_work(results)
        contradictions = self._contradictions(results)
        tasks_to_complete = self._task_join(agent_ids)
        note = _validation_note(ended)
        return {
            "agents": [
                {
                    "agent_id": aid,
                    "agent": r.agent,
                    "status": r.status,
                    "ok": r.ok,
                    "summary": r.summary,
                    "evidence": list(r.evidence),
                    "files_changed": list(r.files_changed),
                    "validation": r.validation,
                    "validation_result": r.validation_result,
                    "usage": r.usage,
                    "error": r.error,
                    "provenance": r.provenance,
                }
                for aid, r in ended.items()
            ],
            "duplicate_work": duplicate_work,
            "contradictions": contradictions,
            "tasks_to_complete": tasks_to_complete,
            "all_ok": all(r.ok for r in results) and not contradictions,
            **({"note": note} if note else {}),
        }

    # -- internals -------------------------------------------------------------------

    def _resolve_definition(self, agent: str) -> AgentDefinition:
        if self._registry is not None:
            definition = self._registry.get(agent, self._project_root())
            if definition is None:
                known = ", ".join(sorted(self._registry.list(self._project_root())))
                raise OrchestratorError(
                    "AGENT_DEFINITION", f"unknown agent {agent!r}; known: {known}"
                )
            return definition
        from rinari.agents.definition import BUILTIN_AGENTS

        if agent not in BUILTIN_AGENTS:
            raise OrchestratorError("AGENT_DEFINITION", f"unknown agent {agent!r}")
        return BUILTIN_AGENTS[agent]

    def _project_root(self) -> Path | None:
        return getattr(self, "_project_root_value", None)

    def set_project_root(self, root: Path | None) -> None:
        self._project_root_value = root

    def _count_running(self) -> int:
        return sum(1 for s in self._agents.values() if s["state"] not in _terminal_states)

    def _state(self, agent_id: str) -> dict:
        with self._lock:
            state = self._agents.get(agent_id)
        if state is None:
            raise OrchestratorError("AGENT_NOT_FOUND", f"unknown agent: {agent_id}")
        return state

    def _prepare_worktree(self, definition: AgentDefinition, agent_id: str, requested: bool):
        writer = definition.profile in {"workspace", "inherit"}
        if not (writer and requested and self._worktrees is not None and self._project_root()):
            return None
        try:
            info = self._worktrees.create(agent_id)
        except Exception:
            return None
        return info

    def _run_with_hooks(self, agent_id: str, previous: threading.Thread | None = None) -> None:
        """A run between the owner's hooks for its start and for its end.

        They run here, on its own thread: a slow one delays this run, as it
        would a tool call, but neither who started it nor who waits for its
        result. `previous`: the run that this one follows, whose hooks go first.
        """
        state = self._agents[agent_id]
        ended = state["ended"]  # this run's: a follow-up has its own
        if previous is not None:
            previous.join()
        self._run_hooks("SubagentStart", self._hook_payload(state))
        try:
            stopped = self._run_agent(agent_id)
        finally:
            ended.set()
        self._run_hooks("SubagentStop", stopped)

    def _run_hooks(self, event: str, payload: dict) -> None:
        if self._hook_sink is None:
            return
        with contextlib.suppress(Exception):  # never fatal, as in the agent loop
            self._hook_sink(event, payload)

    def let_hooks_end(self) -> None:
        """Wait for the hooks of the runs that ended, each with its time limit, and,
        for a while, for the runs still being cancelled: their end hooks are to come."""
        with self._lock:
            ended = [s["thread"] for s in self._agents.values() if s["state"] in _terminal_states]
            ending = [
                s["thread"]
                for s in self._agents.values()
                if s["state"].startswith("cancelling") and s["thread"] is not None
            ]
        for thread in ended:
            thread.join()
        # One wait for them all: a run that does not heed its cancellation is left.
        deadline = time.monotonic() + CANCEL_GRACE_S
        for thread in ending:
            thread.join(max(0.0, deadline - time.monotonic()))

    def _run_agent(self, agent_id: str) -> dict:
        """Run it once; what its SubagentStop says."""
        state = self._agents[agent_id]
        messages = state["messages"]  # this run's: a follow-up has its own
        try:
            result = self._runner.run(state["spec"])
        except Exception as exc:
            result = AgentResult(
                agent=state["agent"],
                objective=state["objective"],
                status="failed",
                summary="",
                error=f"runner crashed: {exc}",
                provenance=state["definition"].provenance,
            )
        with self._lock:
            state["result"] = result
            state["state"] = result.status if result.status in _terminal_states else "failed"
            stopped = self._hook_payload(state)
        self._emit_hook("SubagentStop", stopped)
        self._post_complete(agent_id)
        # An instruction accepted while the run was already wrapping up was
        # never read: it becomes a follow-up run instead of being lost.
        late = _drain(messages)
        if late and result.status != "cancelled":
            with contextlib.suppress(OrchestratorError):
                self.deliver(agent_id, "\n\n".join(late))
        return stopped

    def _post_complete(self, agent_id: str) -> None:
        # No auto task-join here: a concurrent thread can finish before a
        # sibling agent for the same task is even registered, which would
        # complete the task prematurely. Joins are evaluated explicitly at
        # synthesize() time — the coordinator's report point (harness 114).
        return None

    def _task_join(self, agent_ids: list[str]) -> list[str]:
        """Mark owned tasks done when every agent of the task succeeded.

        The trigger set (agent_ids) only selects which tasks to check; the
        decision considers ALL agents assigned to each task, and a check that
        failed for any of them leaves the task open (the coordinator arbitrates
        when it passed for another).
        """
        if self._task_service is None or self._task_path is None:
            return []
        completed: list[str] = []
        with self._lock:
            owned: set[str] = set()
            for aid in agent_ids:
                state = self._agents.get(aid)
                if state is not None and state["task_id"] is not None:
                    owned.add(state["task_id"])
            members: dict[str, list[str]] = {}
            for state in self._agents.values():
                if state["task_id"] in owned:
                    members.setdefault(state["task_id"], []).append(state["id"])
            snapshot = {
                task_id: [self._agents[aid] for aid in aids] for task_id, aids in members.items()
            }
        for task_id, states in snapshot.items():
            if not all(state["result"] is not None and state["result"].ok for state in states):
                continue
            try:
                self._task_service.update(self._task_path, task_id, status="done")
                completed.append(task_id)
            except Exception:
                continue
        return completed

    def _status_dict(self, state: dict) -> dict:
        result = state["result"]
        return {
            "id": state["id"],
            "nickname": state.get("nickname", ""),
            "agent": state["agent"],
            "objective": state["objective"],
            "state": state["state"],
            "task_id": state["task_id"],
            "profile": state["definition"].profile,
            "worktree": state["spec"].worktree.branch if state["spec"].worktree else None,
            "elapsed_s": round(time.monotonic() - state["started_at"], 1),
            "error": state["error"] or (result.error if result else ""),
            "summary": result.summary if result else None,
        }

    def _hook_payload(self, state: dict) -> dict:
        result = state["result"]
        return {
            "agent_id": state["id"],
            "nickname": state.get("nickname", ""),
            "agent": state["agent"],
            "objective": state["objective"][:200],
            "session_id": self._session_id,
            "state": state["state"],
            "status": result.status if result else None,
            "summary": result.summary if result else None,
            "error": result.error if result else None,
        }

    def _emit_hook(self, event: str, payload: dict) -> None:
        if self._event_sink is None:
            return
        with contextlib.suppress(Exception):
            # hooks are observability, not a functional dependency
            self._event_sink(self._session_id, event, payload)

    # -- synthesis helpers -------------------------------------------------------------

    @staticmethod
    def _duplicate_work(results: list[AgentResult]) -> list[dict]:
        seen: dict[str, list[str]] = {}
        for r in results:
            for f in r.files_changed:
                seen.setdefault(f, []).append(r.agent)
        return [
            {"file": f, "agents": sorted(set(agents))}
            for f, agents in sorted(seen.items())
            if len(set(agents)) > 1
        ]

    @staticmethod
    def _contradictions(results: list[AgentResult]) -> list[dict]:
        found: list[dict] = []
        keys: dict[str, dict[str | None, list[str]]] = {}
        for r in results:
            for key, value in r.validation.items():
                keys.setdefault(key, {}).setdefault(check_result(value), []).append(r.agent)
        for key, values in sorted(keys.items()):
            if "passed" in values and "failed" in values:
                found.append(
                    {
                        "check": key,
                        "passed_by": sorted(values.get("passed", [])),
                        "failed_by": sorted(values.get("failed", [])),
                    }
                )
        return found


__all__ = [
    "AgentOrchestrator",
    "AgentResult",
    "OrchestratorError",
    "Returned",
    "SubagentRunSpec",
    "SubagentRunner",
    "extract_evidence",
    "parse_validation_block",
]
