"""Tool contract: definition, result envelope, and context (tools.md 60-62).

`ToolDefinition` is the canonical metadata every tool source (native,
plugin, MCP, OpenAPI) normalizes into. `ToolResult` is the common
envelope; error codes follow the standard error classes in tools.md 62.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from rinari.models.types import ToolSchema
from rinari.policy.engine import PermissionProfile
from rinari.policy.sandbox import FilesystemSandbox, ProcessLimits
from rinari.shared.clock import Clock

RISK_LOW = "low"
RISK_MEDIUM = "medium"
RISK_HIGH = "high"
RISK_CRITICAL = "critical"

SIDE_EFFECT_NONE = "none"
SIDE_EFFECT_LOCAL_REVERSIBLE = "local-reversible"
SIDE_EFFECT_LOCAL_DESTRUCTIVE = "local-destructive"
SIDE_EFFECT_REMOTE_REVERSIBLE = "remote-reversible"
SIDE_EFFECT_REMOTE_DESTRUCTIVE = "remote-destructive"
SIDE_EFFECT_COMMUNICATION = "communication"
SIDE_EFFECT_FINANCIAL = "financial"
SIDE_EFFECT_CREDENTIAL = "credential"


class ToolErrorCode(StrEnum):
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    NOT_FOUND = "NOT_FOUND"
    ALREADY_EXISTS = "ALREADY_EXISTS"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    AUTH_EXPIRED = "AUTH_EXPIRED"
    RATE_LIMITED = "RATE_LIMITED"
    TIMEOUT = "TIMEOUT"
    NETWORK_ERROR = "NETWORK_ERROR"
    DEPENDENCY_ERROR = "DEPENDENCY_ERROR"
    CONFLICT = "CONFLICT"
    RESOURCE_EXHAUSTED = "RESOURCE_EXHAUSTED"
    SANDBOX_VIOLATION = "SANDBOX_VIOLATION"
    POLICY_DENIED = "POLICY_DENIED"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    APPROVAL_DENIED = "APPROVAL_DENIED"
    # M-11: nobody answered within the hour. Not the owner's «no».
    APPROVAL_EXPIRED = "APPROVAL_EXPIRED"
    CANCELLED = "CANCELLED"
    PARTIAL_FAILURE = "PARTIAL_FAILURE"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    TOOL_NOT_FOUND = "TOOL_NOT_FOUND"
    # El recurso existe pero su contenido no es texto legible (una página que
    # llegó binaria o comprimida). Nunca se entrega como texto al modelo.
    CONTENT_BINARY = "CONTENT_BINARY"
    # La operación existe pero este backend no la implementa. Se distingue de
    # DEPENDENCY_ERROR a propósito: aquel es reintentable y este no lo es
    # —volver a intentarlo dará lo mismo—. Lo pide el documento 03 §4.2, que
    # exige correspondencia explícita para «operación no soportada» en vez de
    # dejar que una herramienta desaparezca en silencio del escritorio.
    UNSUPPORTED = "UNSUPPORTED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class ToolErrorInfo:
    code: ToolErrorCode
    message: str
    retryable: bool = False
    details: Any = None


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    uri: str
    name: str
    kind: str = "file"


@dataclass(frozen=True, slots=True)
class ToolResult:
    ok: bool
    data: Any = None
    error: ToolErrorInfo | None = None
    artifacts: tuple[ArtifactRef, ...] = ()
    tool_call_id: str = ""
    duration_ms: float = 0.0
    timestamp: str = ""
    side_effects: tuple[str, ...] = ()
    truncated: bool = False
    origin: str = "native"
    # Presentation-only data is kept separate from the model observation so a
    # spilled command result still retains its exit code and visible preview.
    presentation: Any = None
    # Internal capture only; runtime redacts and spills it before publication.
    captured_output: Any = None
    # Ephemeral sanitized source for fair allocation before persisting tool messages.
    full_observation: Any = field(default=None, repr=False, compare=False)
    # Validated, immutable image references; never serialized as model text.
    images: tuple[Any, ...] = ()
    # Short runtime remarks for the model, e.g. how its arguments were
    # normalized. Serialized next to the data so the model learns the
    # canonical spelling instead of repeating the variant.
    notes: tuple[str, ...] = ()

    def to_model_text(self, tool: str | None = None) -> str:
        """Serialize the model observation without dropping evidence.

        Always serializes the envelope (ok/error code/retryability/
        artifacts/truncation) so the model can retry, fall back, and
        recover instead of guessing from a bare string.
        """
        import json

        if tool in COMMAND_OUTPUT_TOOLS and _is_process_output(self.data):
            return self._command_text(tool)
        envelope: dict[str, Any] = {"ok": self.ok}
        if tool is not None:
            envelope["tool"] = tool
        if self.notes:
            envelope["notes"] = list(self.notes)
        process = self.data if isinstance(self.data, dict) else {}
        if "exit_code" in process:
            code = process["exit_code"]
            envelope["process_status"] = (
                "running"
                if code is None
                else "stopped"
                if process.get("stop_requested")
                else "exited_as_expected"
                if process.get("as_expected")
                else "failed"
                if code != 0
                else "exited_zero"
            )
            envelope["task_verified"] = False
        if self.ok and process.get("success") is False:
            # The call worked and the other side refused it (an HTTP 4xx/5xx):
            # `ok` keeps the first fact, this the second.
            envelope["outcome"] = "rejected"
        if self.ok:
            envelope["data"] = self.data
        else:
            if self.data is not None:
                envelope["data"] = self.data
            err = self.error
            envelope["error"] = {
                "code": err.code.value if err is not None else "UNKNOWN",
                "message": err.message if err is not None else "unknown error",
                "retryable": bool(err.retryable) if err is not None else False,
            }
            if err is not None and err.details is not None:
                envelope["error"]["details"] = err.details
        if self.artifacts:
            envelope["artifacts"] = [a.uri for a in self.artifacts]
        if self.truncated:
            envelope["truncated"] = True
        if self.duration_ms:
            envelope["duration_ms"] = round(self.duration_ms, 1)
        try:
            text = json.dumps(envelope, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = (
                '{"ok": false, "error": {"code": "UNKNOWN", '
                '"message": "unserializable result", "retryable": false}}'
            )
        return text

    def _command_text(self, tool: str) -> str:
        """Process output as plain text sections, for the model.

        The JSON envelope escaped every newline and quote of stdout/stderr and
        repeated the command and working directory the model had just sent:
        about 14% of shell output tokens were envelope. Evidence is the same:
        status, error, exit code, both streams, truncation and recovery
        pointers. The command and cwd come back only when something failed,
        where the resolved form helps diagnose it.
        """
        import json

        data = self.data
        code = data.get("exit_code")
        failed = not self.ok or (code is not None and code != 0)
        lines: list[str] = []
        if not self.ok:
            err = self.error
            name = err.code.value if err is not None else "UNKNOWN"
            retry = " (retryable)" if err is not None and err.retryable else ""
            lines.append(f"error: {name}{retry}: {err.message if err else 'unknown error'}")
            if err is not None and err.details is not None:
                lines.append(
                    "error_details: " + json.dumps(err.details, ensure_ascii=False, default=str)
                )
        status = (
            "running"
            if code is None
            else "exited_zero"
            if code == 0
            else "stopped"
            if self.data.get("stop_requested")
            else "exited_as_expected"
            if self.data.get("as_expected")
            else "failed"
        )
        timing = f", {round(self.duration_ms)} ms" if self.duration_ms else ""
        lines.append(f"exit_code: {code} ({status}; task not verified{timing})")
        if self.notes:
            # How the call was understood (e.g. timeout_ms read as timeout_s).
            lines.append("notes: " + "; ".join(self.notes))
        # Rendered below, echoes of the request, or bookkeeping the model
        # cannot act on.
        hidden = {
            "exit_code",
            "stdout",
            "stderr",
            "running",
            "truncated",
            "delivery_partial",
            "source_partial",
            "result_ref",
            "recovery",
            "target_id",
            "revision",
            "shell",
        }
        if not failed or tool != "shell.exec":
            # shell.exec reports the resolved command (shell wrapper included);
            # ssh.run's is only a display of the script the model wrote.
            hidden.add("command")
        if not failed:
            hidden |= {"cwd", "timeout"}
        recovery = data.get("recovery")
        if isinstance(recovery, dict) and recovery.get("uri"):
            source = " (the capture itself was cut)" if data.get("source_partial") else ""
            lines.append(
                "partial: head and tail shown; full text with fs.read_lines "
                f'{{"path": "{recovery["uri"]}", "start": 1}} or fs.search_text{source}'
            )
            hidden_note = True
        else:
            hidden_note = False
        if data.get("truncated"):
            lines.append("truncated: output exceeded the capture limit")
        for key, value in data.items():
            if key in hidden or value is None or (hidden_note and key == "note"):
                continue
            rendered = (
                value
                if isinstance(value, str)
                else json.dumps(value, ensure_ascii=False, default=str)
            )
            lines.append(f"{key}: {rendered}")
        named = recovery.get("uri") if isinstance(recovery, dict) else None
        others = [a.uri for a in self.artifacts if a.uri != named]
        if others:
            lines.append("artifacts: " + " ".join(others))
        streams = [
            (name, data.get(name))
            for name in ("stdout", "stderr")
            if isinstance(data.get(name), str) and data.get(name)
        ]
        for name, text in streams:
            lines.append(f"--- {name} ---")
            lines.append(text.removesuffix("\n"))
        if not streams:
            lines.append("(no output)")
        return "\n".join(lines)

    @staticmethod
    def truncation_mark() -> str:
        return "\n[output truncated]"


# Tools whose observation is process output: the model reads them as plain
# text sections (ToolResult._command_text) instead of a JSON envelope.
COMMAND_OUTPUT_TOOLS = frozenset({"shell.exec", "ssh.run"})


def _is_process_output(data: Any) -> bool:
    """A result that carries a process's stdout/stderr (not a background handle)."""
    return isinstance(data, dict) and any(
        isinstance(data.get(key), str) for key in ("stdout", "stderr")
    )


class ClassifiedAction:
    """What the action touches, extracted from the tool input.

    `mode` qualifies network actions: "read" (default) fetches, "send" puts
    data on the wire (a request body, a non-GET method).
    """

    def __init__(
        self,
        capability: str,
        target: str | None = None,
        mode: str | None = None,
        cwd: str | None = None,
        cost_basis: str | None = None,
        mcp: Any = None,
        grant_key: str | None = None,
        bound_to: str | None = None,
        shell: str | None = None,
        env: tuple[str, ...] = (),
    ) -> None:
        self.capability = capability
        self.target = target
        self.mode = mode
        # What «allow for this conversation» binds to when that is narrower
        # than the rule: an irreversible desktop effect in one app (effect|app).
        self.grant_key = grant_key
        # MCP calls: the tool's annotations and the owner's setting
        # (policy.mcp_tools.McpToolFacts, C5).
        self.mcp = mcp
        # Paid actions (an image service): how the service charges for it,
        # as it declares (`included`, `local`, `per_image`, `unknown`).
        self.cost_basis = cost_basis
        # Shell-like actions: the folder the command runs in, when the call
        # names one (`cwd` argument). Policy judges paths from there.
        self.cwd = cwd
        # And what reads the command (policy.command_line): the same text is
        # not the same commands in cmd, PowerShell and bash. None: not known.
        self.shell = shell
        # The variables the call sets for it (command_env).
        self.env = env
        # What the card (or a grant) covered when it is a place that can change
        # before the action runs: the app an input on this PC goes to. The
        # handler checks right before acting that it is still that one.
        self.bound_to = bound_to

    @property
    def fs_path(self) -> str | None:
        return self.target if self.capability.startswith("fs.") else None

    @property
    def command(self) -> str | None:
        return self.target if self.capability == "shell.exec" else None


class TurnState:
    """Per-turn facts the policy needs. Subagents share their parent's, through
    a view of their own (`for_agent`) for what is only theirs.

    `external_content` turns on once the turn has read something from outside
    the machine (a web page, an internet API, an MCP result): from then on,
    sending data out asks even in full-access.
    """

    def __init__(self) -> None:
        self.external_content = False
        self.sources: list[str] = []
        # Every origin of that content (unbounded, unlike `sources`): the
        # guard tells a connector's own results from anyone else's (C5).
        self.origins: set[str] = set()
        # Deliveries (P1): what file.present already showed this turn, by
        # artifact URI or content hash, and the images a tool made for the
        # owner. One picture gets one card; one never shown is shown at the end.
        self.presented: set[str] = set()
        self.to_present: list[dict] = []
        # The owner wrote while the turn runs (P7): a wait (a child, a port,
        # a while) ends at once, since waiting is no work to lose. Only the
        # conversation the owner wrote to (`owner_session`) reacts; its
        # subagents share this state and keep waiting.
        self.owner_wrote = threading.Event()
        self.owner_session: str | None = None
        # The owner's conversation waits for this turn (set by the host):
        # an approval nobody answers pauses it there, where going on
        # without that step would decide for them. `unanswered` is the
        # step it paused on, and the turn ends after that round.
        self.attended = False
        # Nobody is there to see how the turn goes (set by the host too: a
        # scheduled run, an errand). Neither is said of a terminal's turn.
        self.unattended = False
        # The owner's default, which its provider no longer lists: refused, the
        # turn goes on with the fallback even with them there.
        self.default_left_list = False
        self.unanswered: dict[str, Any] | None = None
        # The steps an approval of the turn (or of a subagent) asked for and
        # nobody answered in time, each with how it is told. None once that same
        # step was answered after all, or let through by what the owner allowed
        # since. `asking` is how many cards are open for each step.
        self.lapsed: dict[tuple[str, ...], str | None] = {}
        self.asking: dict[tuple[str, ...], list[str]] = {}
        self._settled: set[tuple[str, ...]] = set()
        # What the turn wrote and looked at, in order (2026-12 review): a
        # manual check counts as observed only when what the turn delivered
        # was looked at after its last write (`looked_since_last_write`).
        # Paths are normalized (`work_path`); `page` is the local page the
        # browser last loaded this turn, None after a page on the web. A copy
        # of the project that an agent works in is a tree of its own: what is
        # done in it says nothing about the project, nor the other way round.
        self.written: set[str] = set()
        self.page: str | None = None
        # The blocker the model last gave verify.evaluate this turn (None once
        # it evaluates again without one): the turn's verdict is BLOCKED too.
        self.blocked: str | None = None
        # Its subagents note theirs here too, each from its own thread.
        self._lock = threading.Lock()
        self._step = 0
        # The last write in each tree (`copy_of`, "" for the project).
        self._last_write: dict[str, int] = {}
        # The last look at each (kind, target, tree): a cap on the log forgot
        # the look at what was delivered once enough other reads came after it.
        self._looks: dict[tuple[str, str, str], int] = {}
        # Commands that ended well, by text and folder: their step.
        self._runs: dict[tuple[str, str], int] = {}

    def owner_is_waiting(self, session_id: str | None) -> bool:
        return self.owner_wrote.is_set() and session_id == self.owner_session

    def pauses_unanswered(self, session_id: str | None) -> bool:
        """Whether an approval nobody answered pauses the turn. Only for the
        conversation's own calls (a subagent goes on and reports), and not
        while a message of the owner waits to be read: they are there."""
        return self.attended and session_id == self.owner_session and not self.owner_wrote.is_set()

    def note_asked(self, step: tuple[str, ...], who: str) -> None:
        """A card opens for `step`, asked by the session `who`; `note_closed`
        when it is gone."""
        with self._lock:
            self.asking.setdefault(step, []).append(who)

    def note_closed(self, step: tuple[str, ...], who: str) -> None:
        with self._lock:
            askers = self.asking.get(step, [])
            if who in askers:
                askers.remove(who)
            if not askers:
                self.asking.pop(step, None)
                self._settled.discard(step)

    def is_asking(self, who: str) -> bool:
        """Whether a card of `who` waits for the owner's answer."""
        with self._lock:
            return any(who in askers for askers in self.asking.values())

    def note_answered(self, step: tuple[str, ...]) -> None:
        """The owner answered `step`, or it needed no answer: it no longer lapses,
        nor does another card open for it (two agents asked for the same)."""
        with self._lock:
            if step in self.asking:
                self._settled.add(step)
            if step in self.lapsed:
                self.lapsed[step] = None

    def note_lapse(self, step: tuple[str, ...], told: str) -> None:
        """Nobody answered `step` in time, or before who asked was given up on."""
        with self._lock:
            self.lapsed[step] = None if step in self._settled else told

    def for_agent(self) -> AgentTurnState:
        """The turn's state as a subagent sees it (`AgentTurnState`)."""
        return AgentTurnState(self)

    def note_write(self, paths) -> None:
        from rinari.shared.copies import copy_of

        paths = set(paths)
        with self._lock:
            self._step += 1
            self._last_write.update(dict.fromkeys(map(copy_of, paths), self._step))
            self.written.update(paths)

    def note_look(self, kind: str, target: str, folder: str | None = None) -> None:
        """`kind` file (a file read back) or page (a local page the browser
        showed). An address says nothing of whose page it is: it is of the tree
        of `folder`, where who looked works."""
        from rinari.shared.copies import copy_of

        tree = copy_of(folder if "://" in target else target)
        with self._lock:
            self._step += 1
            self._looks[(kind, target, tree)] = self._step

    def note_run(self, command: str, cwd: str) -> None:
        """A command that ended well in `cwd`: exit 0, no failure in its output."""
        with self._lock:
            self._step += 1
            self._runs[(command, cwd)] = self._step

    def ran_since_last_write(self, command: str, cwd: str = "") -> bool:
        """Whether `command` (run in `cwd`), or a broader run of it, ended well
        after the turn's last write in that tree."""
        import os

        from rinari.shared.copies import copy_of
        from rinari.verify.gate import broader_command

        tree = copy_of(cwd)
        with self._lock:
            last = self._last_write.get(tree, 0)
            runs = [run for run, step in self._runs.items() if step > last]
        return any(
            copy_of(folder) == tree and broader_command(text, folder, command, cwd, os.path.exists)
            for text, folder in runs
        )

    def looked_since_last_write(self, root: str | None = None) -> bool:
        """Whether the turn looked at what it delivered in the tree of `root`
        after its last write there: a file it wrote, read back; a local page
        (served on this machine, or a page file it wrote or inside `root`).
        With no write seen, a look at anything inside `root` counts. `root` is
        normalized as `work_path`."""
        import os

        from rinari.shared.copies import copy_of

        prefix = root.rstrip(os.sep) + os.sep if root else None
        tree = copy_of(root)
        with self._lock:
            last = self._last_write.get(tree, 0)
            looks = [look for look, step in self._looks.items() if step > last]
            written = {path for path in self.written if copy_of(path) == tree}
        for kind, target, place in looks:
            if place != tree:
                continue
            inside = prefix is not None and (target + os.sep).startswith(prefix)
            if target in written or (kind == "page" and (inside or "://" in target)):
                return True
            if not written and inside:
                return True
        return False

    def mark_external(self, source: str, origin: str | None = None) -> None:
        """`origin` says who the content came from (`mcp:<server>` for a
        connector, C5); without it the source itself is the origin."""
        self.external_content = True
        self.origins.add(origin or source or "unknown")
        if source and source not in self.sources and len(self.sources) < 20:
            self.sources.append(source)


class AgentTurnState:
    """The turn's state as one subagent sees it (2026-12 review).

    The turn's facts stay shared: what any agent wrote is the turn's writes,
    and what it read, ran, presented or met from outside counts for the turn
    (in a copy of its own, for that copy: `TurnState` keeps each tree apart).
    What is the agent's own is kept here: the blocker it reported to
    verify.evaluate (a child neither sets nor clears its parent's), the page
    its own browser last loaded, the approval its turn pauses on (none: only
    the conversation pauses) and the message of the owner that ends a wait
    (none: they write to the conversation, and its own instructions read here
    would clear the mark of a message still to read there).
    """

    _OWN = frozenset({"blocked", "page", "unanswered", "owner_wrote"})

    def __init__(self, turn: TurnState) -> None:
        object.__setattr__(self, "_turn", getattr(turn, "_turn", turn))
        object.__setattr__(self, "blocked", None)
        object.__setattr__(self, "page", None)
        object.__setattr__(self, "unanswered", None)
        object.__setattr__(self, "owner_wrote", threading.Event())

    def __getattr__(self, name: str):
        if name == "_turn" or name.startswith("__"):
            raise AttributeError(name)
        return getattr(self._turn, name)

    def __setattr__(self, name: str, value) -> None:
        if name in self._OWN:
            object.__setattr__(self, name, value)
        else:
            setattr(self._turn, name, value)

    def for_agent(self) -> AgentTurnState:
        return AgentTurnState(self._turn)


# Live output sink: (stream_name, text_chunk) as bytes arrive from a process.
# Provided by the session host (REPL) for live display; None for one-shot/JSON.
OutputSink = Callable[[str, str], None]


@dataclass(frozen=True, slots=True)
class ToolContext:
    session_id: str
    kind: str
    cwd: Path
    project_root: Path | None
    user_home: Path | None
    profile: PermissionProfile
    sandbox: FilesystemSandbox
    limits: ProcessLimits
    artifact_root: Path
    clock: Clock
    cancellation: Any = None
    observation_budget_bytes: int = 64 * 1024
    round_observation_bytes: int = 256 * 1024
    max_concurrency: int = 4
    environment: dict[str, str] | None = None
    output_sink: OutputSink | None = None
    # Mutable session-scoped process registry for process.* tools (None = disabled).
    ask_user: Any = None
    read_profile: PermissionProfile | None = None
    # Full access asks before sending to a new destination after external
    # content (Ajustes → Permisos, off by default; plan-permisos-v4).
    ask_new_destinations: bool = False
    processes: Any = None
    # TurnState of the running turn (untrusted-content guard); None outside a
    # turn, which the policy reads as "nothing external seen".
    turn_state: Any = None
    # `(ctx) -> ctx` with the session's permissions as they are now (profile,
    # read profile, sandbox), for a turn whose owner may change them while it
    # runs: the runtime applies it before each call. None: they stay fixed.
    current_permissions: Any = None
    # The actions this call was classified as, as the policy and the owner
    # judged them; set by the runtime when it runs the call, for a handler to
    # check right before acting that they still hold (`ClassifiedAction.bound_to`).
    actions: tuple = ()
    # Session-scoped PtyRegistry (tools.native.pty); None on platforms without
    # a POSIX pty or for CHAT sessions that disable interactive processes.
    pty: Any = None
    # WorktreeGuard (projects.worktree) with the session's dirty-tree
    # baseline; None for CHAT sessions or repos without dirty state.
    worktree: Any = None
    # Per-turn filesystem attribution. It is supplied by the engine host and
    # deliberately absent from tool schemas and model-visible context.
    change_tracker: Any = None
    # Engine-private roots are never readable or writable by model tools,
    # including under FULL_ACCESS.
    private_roots: tuple[Path, ...] = ()
    # Rinari Agency: an agent's conversation keeps out of Rinari's own home
    # (policy.engine SessionScope.engine_home), except its own workspace and
    # outputs (open) and installed skills (read only). None: Rinari herself.
    engine_home: Path | None = None
    engine_home_open: tuple[Path, ...] = ()
    engine_home_readable: tuple[Path, ...] = ()
    # Rinari Agency: the other posts of this post's team. What a teammate made
    # (an image, a script) is handed over in the office by its artifact://, so
    # this conversation may read their outputs, never write them.
    shared_artifact_sessions: tuple[str, ...] = ()
    # Session-scoped LspManager (rinari.lsp); None for CHAT sessions or when
    # no language server is registered/available.
    lsp: Any = None
    # Application-level VerificationService (rinari.verify); None only when the
    # session is not wired to the full service container.
    validation: Any = None
    # Application-level MemoryService (rinari.memory); None only when the
    # session is not wired to the full service container.
    memory: Any = None
    # ChecklistService (rinari.checklist): checklist.update keeps the
    # conversation's live list. None outside a desktop or CLI session.
    checklist: Any = None
    # GoalService (rinari.goals) while this conversation pursues a goal;
    # None otherwise, which also hides goal.update.
    goals: Any = None
    # FollowupService (rinari.followups): followup.suggest leaves notes.
    followups: Any = None
    # A project's other trusted working folders (policy treats them as the
    # project). Empty outside multi-folder projects.
    extra_project_roots: tuple[Path, ...] = ()
    # Application-level ContextRetrievalService (rinari.context.retrieval);
    # None only when the session is not wired to the full service container.
    context_retrieval: Any = None
    # Session trust snapshot for the project (drives which project-supplied
    # data the agent may consume, e.g. in verification plans).
    project_trusted: bool = True
    # NetworkGuard (policy.network): network-capable tools must pass every
    # connection target through guard.assert_reachable before dialing.
    network: Any = None
    # Zero-arg factory returning an httpx-compatible client for web.*/http.*
    # tools (test seam: httpx.MockTransport); None -> fresh real client.
    web: Any = None
    # CredentialStore (application.credentials): http.* tools resolve secret
    # references (env://VAR, file://key) for auth injection through it.
    credentials: Any = None
    # Session-scoped BrowserManager (rinari.browser): browser.* tools drive the
    # CDP-connected browser through it; None only for test contexts.
    browser: Any = None
    # Application-level McpService (rinari.mcp): dynamic mcp.* tools resolve a
    # connected client through it. None in test/CHAT contexts without MCP.
    mcp: Any = None
    # Session-scoped ToolExposure (rinari.tools.exposure): dynamic tool
    # exposure (core + activated + recent). None keeps the full registry view.
    exposure: Any = None
    # Parent turn's BudgetMeter for the hierarchical ledger (P0.10): the
    # agent.spawn tool path attaches subagent cost to the spawning turn.
    # None when no parent meter is active (budget-less turns, unit tests).
    parent_budget: Any = None
    # Cooperative execution deadline as wall-clock seconds (P0.5/Etapa C):
    # tool adapters with I/O (HTTP/MCP/browser/subprocess/LSP) must respect
    # it. Sync handlers cannot be preempted; the runtime narrows this per
    # call from ToolDefinition.timeout_ms. None means no deadline.
    deadline_at: float | None = None
    # Public web snapshots only, bounded and scoped to the runtime session.
    web_snapshots: dict[str, Any] = field(default_factory=dict)
    channel_host: Any = None
    # `owner.deliver`: the turn's way to the owner's own chat through its host
    # (owner_delivery_v1). None outside an Engine turn (CLI, subagents).
    owner_host: Any = None
    # `environment.errand`: the turn's way to ask another environment through its
    # host (plan «Entornos», E6a). None when the host declares no other environment.
    errand_host: Any = None
    # `environment.use`: Presencia's way to run one of her tools on a computer
    # whose owner lets her use it directly (idea-presencia §7.2, RC-17). None
    # outside her conversation or when no such computer is declared.
    direct_host: Any = None
    # Why this turn has no `direct_host` (tools.native.environment
    # DIRECT_REFUSALS): environment.use and capability.search say it. Empty
    # outside an Engine turn.
    direct_refusal: str = ""
    # The owner's own words behind a turn that was asked from another environment
    # (an errand, D17): what needs the owner's words reads them, never the
    # instruction Rinari wrote. Set by the Engine from the turn's origin.
    owner_text: str = ""
    # What the Engine's host declared (environments.HostState): tools say from it
    # where something missing here can be had. None outside an Engine.
    host: Any = None
    # Provenance ceiling of the running turn: `user` (owner request),
    # `peer` (started by a message from another agent) or `automation`.
    # A peer-originated turn cannot mutate files, run shell, drive the
    # browser, reach the network with side effects or spawn agents on the
    # strength of that text alone; the runtime enforces it in code.
    origin_kind: str = "user"
    # Slash command that started this turn (`learn`…). Set by the Engine for
    # this turn only; no tool argument reaches it, so the model cannot claim
    # the owner asked for something.
    turn_command: str = ""
    # Engine-private owner message provenance for a memory tool write.  The
    # model cannot set this through a tool schema; the session host may attach
    # it only after validating a persisted owner message.
    memory_source: dict[str, str] | None = None
    # Turn activity sink `(event, payload)` of the host (desktop timeline),
    # for tools whose result the owner acts on in the chat, such as a memory
    # proposal card. None outside a desktop turn (CLI, tests).
    activity_sink: Any = None
    tool_call_id: str = ""
    # SpeechService (speech.service): audio.transcribe listens with the
    # dictation engine (plan 0.4.0 #36). None where there is none.
    speech: Any = None
    # ReadView (tools.read_cache) of the agent conversation running this call:
    # fs.read / fs.read_lines answer an unchanged re-read with a pointer to the
    # earlier result the model still sees. None reads normally (tests, hosts
    # without an AgentLoop).
    reads: Any = None
    # The skills a sub-agent activated for its run, `name -> (version,
    # procedure)`: it has no session record to pin them on. None in a
    # conversation, whose record keeps them.
    skill_pins: dict[str, tuple[str, str]] | None = None
    artifact_store: Any = None
    vision_allowed: bool = False
    image_slots: int | None = None  # Deprecated compatibility field; no session quota.


def work_path(value: Any, base: Path | str | None) -> str | None:
    """A local path as `TurnState` keeps it (absolute, real, case-normalized);
    None for an address (artifact://, rev_…, a URL) or nothing."""
    import os

    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if "://" in text or text.startswith("rev_"):
        return None
    path = Path(text).expanduser()
    if not path.is_absolute() and base is not None:
        path = Path(base) / path
    return os.path.normcase(os.path.realpath(path))


def command_cwd(input: dict[str, Any]) -> str | None:
    """The `cwd` argument of a shell-like call, if it names one."""
    value = input.get("cwd")
    return value if isinstance(value, str) and value.strip() else None


def command_shell(arguments: dict) -> str:
    """What reads the command of a shell-like call: none of the shells an `argv`."""
    import sys

    from rinari.policy.command_line import NO_SHELL

    if isinstance(arguments.get("argv"), list):
        return NO_SHELL
    shell = str(arguments.get("shell") or "default")
    if shell == "default":
        return "cmd" if sys.platform == "win32" else "sh"
    return shell


# Variables of language, colour and time zone: no program is run for them.
_ENV_OF_LOOKS = re.compile(
    r"LANG|LANGUAGE|LC_\w+|TZ|TERM|COLUMNS|LINES|CI|NO_COLOR|FORCE_COLOR|CLICOLOR(?:_FORCE)?"
    r"|PYTHON(?:IOENCODING|UTF8|UNBUFFERED)",
    re.IGNORECASE,
)


def command_env(arguments: dict) -> tuple[str, ...]:
    """The variables a shell-like call sets, as `NAME=value`: with `PATH` or
    `GIT_EXTERNAL_DIFF` the same text runs another program."""
    env = arguments.get("env")
    if not isinstance(env, dict):
        return ()
    return tuple(
        f"{name}={value}"
        for name, value in sorted(env.items())
        if not _ENV_OF_LOOKS.fullmatch(str(name))
    )


def command_text(arguments: dict) -> str:
    import subprocess

    argv = arguments.get("argv")
    return (
        subprocess.list2cmdline(argv)
        if isinstance(argv, list)
        else str(arguments.get("command") or "")
    )


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None = None
    capabilities: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    risk: str = RISK_LOW
    side_effects: str = SIDE_EFFECT_NONE
    idempotent: bool = True
    timeout_ms: int = 30_000
    max_output_bytes: int | None = None
    handler: Callable[[dict, ToolContext], ToolResult] | None = None
    classify: Callable[[dict], ClassifiedAction] | None = None
    # Algunas herramientas cruzan más de una autoridad. `browser.upload`, por
    # ejemplo, lee un fichero local **y** muta una página remota. Reducirla a
    # una sola acción dejaba una de esas dos decisiones fuera de policy.
    classify_many: Callable[[dict], list[ClassifiedAction]] | None = None
    # Cheap, side-effect-free validation that runs after schema validation and
    # before policy/approvals. Returning a failed ToolResult rejects the call
    # without asking the owner for consent the call could never use (e.g. a
    # peer message to a session outside the group). It never replaces the
    # checks the handler performs after approval: state can change in between.
    precheck: Callable[[dict, ToolContext], ToolResult | None] | None = None
    # Exact argument equivalences (timeout_ms -> timeout_s, a single-file
    # fs.patch spelled with top-level edits...). Runs before validation and
    # classification so policy decides on the canonical call. Returns the new
    # arguments and one note per rewrite; raising ValueError rejects the call
    # with that message. It must never guess a path, a target or a missing
    # value: anything ambiguous is left for validation to reject.
    normalize: Callable[[dict], tuple[dict, list[str]]] | None = None
    always_loaded: bool = True
    # For a tool that needs one of several optional arguments: each way of
    # calling it, as the names it takes ("items[].path" for one inside a list).
    # The input schema cannot say it (some providers refuse a top-level anyOf).
    ways: tuple[tuple[str, ...], ...] = ()
    # A second choice, made whatever the first was (where a drag ends, apart
    # from where it starts): a call takes one of `ways` and one of these.
    and_ways: tuple[tuple[str, ...], ...] = ()
    # Keeping the record of the work, not doing it: the checklist, a note, a
    # file shown, a check recorded, memory. Such calls may go with
    # `turn.finish` in one response, and text written after the last real
    # work of a turn is still that turn's answer.
    bookkeeping: bool = False
    concurrency: str = "serial"
    namespace: str = "core"
    manifest: dict[str, Any] = field(default_factory=dict, compare=False)

    @property
    def is_extension(self) -> bool:
        """A plugin, MCP or OpenAPI tool: its schemas are its author's."""
        source = self.manifest.get("source")
        return source in {"plugin", "mcp", "openapi"} and not self.manifest.get("mcp_resources")

    def to_model_schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            parameters=self.input_schema,
        )

    def classify_action(self, input: dict[str, Any]) -> ClassifiedAction:
        if self.classify is not None:
            return self.classify(input)
        if self.name.startswith("fs.read") or self.name in (
            "fs.list",
            "fs.glob",
            "fs.search_text",
            "fs.stat",
            "fs.diff",
            "fs.exists",
        ):
            return ClassifiedAction("fs.read", str(input.get("path") or ""))
        if self.name in ("fs.write", "fs.patch"):
            return ClassifiedAction("fs.write", str(input.get("path") or ""))
        if self.name == "shell.exec":
            return ClassifiedAction(
                "shell.exec",
                command_text(input),
                cwd=command_cwd(input),
                shell=command_shell(input),
                env=command_env(input),
            )
        if self.name.startswith("git."):
            return ClassifiedAction("git.local", self.project_target(input))
        if "network.outbound" in self.capabilities or self.namespace in ("web", "http", "browser"):
            target = input.get("url") or input.get("href") or input.get("host") or ""
            return ClassifiedAction("network.outbound", str(target))
        return ClassifiedAction(self.name)

    def classify_actions(self, arguments: dict) -> list[ClassifiedAction]:
        if self.classify_many is not None:
            return self.classify_many(arguments)
        if self.name in {"fs.read", "fs.stat"} and "paths" in arguments:
            return [ClassifiedAction("fs.read", path) for path in arguments["paths"]]
        if self.name == "fs.patch" and "files" in arguments:
            return [ClassifiedAction("fs.write", row["path"]) for row in arguments["files"]]
        return [self.classify_action(arguments)]

    @staticmethod
    def project_target(input: dict[str, Any]) -> str | None:
        return str(input.get("path")) if input.get("path") is not None else None
