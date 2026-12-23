"""Provider-independent compact state (harness.md sections 67-68).

Compaction must preserve task truth, not a free-form "conversation summary".
`CompactState` is the structured record of that truth: it can be persisted
in `sessions.compact_state_json`, rendered as a prompt segment, and rebuilt
on resume without any provider-specific thread/summary data.

Extraction is deliberately rule-based and conservative: every field is only
filled from evidence actually present in the conversation or in persisted
store state. Missing evidence stays empty; the harness never invents state.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from typing import Any

from rinari.models.types import ROLE_ASSISTANT, ROLE_TOOL, ROLE_USER, ChatMessage

GOAL_MAX_CHARS = 300
CONSTRAINT_MAX_CHARS = 200
MAX_CONSTRAINTS = 10
# Constraints carried across compactions. Beyond this, the oldest go first.
MAX_MERGED_CONSTRAINTS = 20
MAX_LIST_ITEMS = 50

# A user message that starts with one of these sets the goal explicitly and
# replaces the one carried from earlier compactions.
_GOAL_MARKERS: tuple[str, ...] = (
    "new goal:",
    "change of goal:",
    "goal:",
    "nuevo objetivo:",
    "cambio de objetivo:",
    "objetivo:",
)

# A user message counts as a standing constraint when it uses imperative
# preference language (bilingual; conservative on purpose).
_CONSTRAINT_MARKERS: tuple[str, ...] = (
    "siempre",
    "nunca",
    "prefiero",
    "prefiero que",
    "debes",
    "debe ",
    "usar ",
    "usar solo",
    "always",
    "never",
    "i prefer",
    "prefer ",
    "you must",
    "you should always",
    "don't",
    "do not",
    "avoid ",
)

# Tool calls that mutate the working tree, and the argument name that names
# the target file for each.
_CHANGE_TOOLS: dict[str, str] = {
    "fs.write": "path",
    "fs.patch": "path",
    "fs.mkdir": "path",
    "fs.rename": "path",
    "fs.delete": "path",
}


@dataclass(frozen=True, slots=True)
class CompactState:
    goal: str = ""
    constraints: tuple[str, ...] = ()
    decisions: tuple[str, ...] = ()
    tasks_completed: tuple[str, ...] = ()
    tasks_active: tuple[str, ...] = ()
    tasks_blocked: tuple[str, ...] = ()
    changed_files: tuple[str, ...] = ()
    validations: tuple[str, ...] = ()
    approvals: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()
    artifacts: tuple[str, ...] = ()
    project_root: str = ""
    provider_model: str = ""
    compacted_at: str = ""

    def is_empty(self) -> bool:
        return not any(
            (
                self.goal,
                self.constraints,
                self.decisions,
                self.tasks_completed,
                self.tasks_active,
                self.tasks_blocked,
                self.changed_files,
                self.validations,
                self.approvals,
                self.blockers,
                self.artifacts,
            )
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> CompactState:
        if not data:
            return cls()
        list_fields = (
            "constraints",
            "decisions",
            "tasks_completed",
            "tasks_active",
            "tasks_blocked",
            "changed_files",
            "validations",
            "approvals",
            "blockers",
            "artifacts",
        )
        kwargs: dict[str, Any] = {}
        for class_field in fields(cls):
            key = class_field.name
            if key in data:
                value = data[key]
                if key in list_fields:
                    value = tuple(str(v) for v in (value or ()))
                kwargs[key] = value
        return cls(**kwargs)

    def render_prompt(self) -> str:
        lines: list[str] = [
            "Compact state (harness): earlier conversation was compacted. This is "
            "the preserved task truth; details that are no longer verifiable "
            "here must be re-checked, not assumed."
        ]
        if self.goal:
            lines.append(f"Goal: {self.goal}")
        if self.constraints:
            lines.append("Constraints (later entries prevail when they conflict):")
            lines.extend(f"- {c}" for c in self.constraints)
        if self.decisions:
            lines.append("Decisions:")
            lines.extend(f"- {d}" for d in self.decisions)
        tasks = (
            [(f"- done: {t}") for t in self.tasks_completed]
            + [(f"- active: {t}") for t in self.tasks_active]
            + [(f"- blocked: {t}") for t in self.tasks_blocked]
        )
        if tasks:
            lines.append("Task graph:")
            lines.extend(tasks)
        if self.changed_files:
            lines.append("Changed files:")
            lines.extend(f"- {p}" for p in self.changed_files)
        if self.validations:
            lines.append("Validation evidence:")
            lines.extend(f"- {v}" for v in self.validations)
        if self.approvals:
            lines.append("Approvals granted:")
            lines.extend(f"- {a}" for a in self.approvals)
        if self.blockers:
            lines.append("Unresolved/blockers:")
            lines.extend(f"- {b}" for b in self.blockers)
        if self.artifacts:
            lines.append("Artifacts:")
            lines.extend(f"- {a}" for a in self.artifacts)
        if self.project_root:
            lines.append(f"Project root: {self.project_root}")
        if self.provider_model:
            lines.append(f"Provider/model: {self.provider_model}")
        return "\n".join(lines)


def as_called(name: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The tool a call ran and its arguments, also when it went through the tool door."""
    from rinari.tools.exposure import DOOR_TOOL

    if name != DOOR_TOOL:
        return name, arguments
    inner = arguments.get("arguments")
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except ValueError:
            inner = None
    return str(arguments.get("name") or name), inner if isinstance(inner, dict) else {}


def changed_paths(tool: str, arguments: dict[str, Any]) -> list[str]:
    """The files a call changes: the one it names, or those of its list."""
    if (arg_name := _CHANGE_TOOLS.get(tool)) is None:
        return []
    listed = arguments.get("files")
    rows = listed if isinstance(listed, list) else [arguments]
    paths = [row.get(arg_name) for row in rows if isinstance(row, dict)]
    return [path for path in paths if isinstance(path, str) and path]


def _did_its_work(result: str | None) -> bool:
    """A tool result that does not report the call failed.

    Results are an envelope (`ToolResult.to_model_text`) whose `ok` says
    whether the call did its work; a refused, failed or interrupted write
    (`ok` false, or an unknown outcome) changed nothing that is known.
    """
    try:
        envelope = json.loads(result or "")
    except (TypeError, ValueError):
        return True
    return not (isinstance(envelope, dict) and envelope.get("ok") is False)


def extract_from_history(
    history: tuple[ChatMessage, ...] | list[ChatMessage],
) -> CompactState:
    """Rule-based extraction of goal/constraints/changed files from messages.

    Only conversation-visible facts; store-based evidence (tasks, validation,
    artifacts, approvals) is merged separately with `merge_evidence`. A file
    counts as changed only when the call that changes it has a result that
    does not report a failure.
    """
    goal = scheduled = ""
    constraints: list[str] = []
    changed: list[str] = []
    seen_files: set[str] = set()
    results = {
        message.tool_call_id: message.content
        for message in history
        if message.role == ROLE_TOOL and message.tool_call_id
    }

    for message in history:
        text = (message.content or "").strip()
        if (message.origin or {}).get("kind") == "harness":
            # Runtime notes are not the owner's goal or constraints.
            continue
        if (message.origin or {}).get("kind") == "schedule":
            # A task that runs here asks for its own work, not for the conversation's.
            scheduled = scheduled or text[:GOAL_MAX_CHARS]
            continue
        if message.role == ROLE_USER and text:
            if not goal:
                goal = text[:GOAL_MAX_CHARS]
            lowered = text.lower()
            has_marker = any(marker in lowered for marker in _CONSTRAINT_MARKERS)
            if has_marker and len(constraints) < MAX_CONSTRAINTS:
                constraints.append(text[:CONSTRAINT_MAX_CHARS])
        if message.role == ROLE_ASSISTANT:
            for call in message.tool_calls:
                paths = changed_paths(*as_called(call.name, call.arguments))
                if not paths or call.id not in results or not _did_its_work(results[call.id]):
                    continue
                for path in paths:
                    if path not in seen_files:
                        seen_files.add(path)
                        if len(changed) < MAX_LIST_ITEMS:
                            changed.append(path)

    return CompactState(
        # In a conversation of its own the task's is the only goal there is.
        goal=goal or scheduled,
        constraints=tuple(constraints),
        changed_files=tuple(changed),
    )


def explicit_goal(history: tuple[ChatMessage, ...] | list[ChatMessage]) -> str:
    """The latest goal the user set explicitly ("Nuevo objetivo: ..."), if any."""
    goal = ""
    for message in history:
        kind = (message.origin or {}).get("kind")
        if message.role != ROLE_USER or kind in ("harness", "schedule"):
            continue
        text = (message.content or "").strip()
        lowered = text.lower()
        for marker in _GOAL_MARKERS:
            if lowered.startswith(marker):
                goal = text[len(marker) :].strip()[:GOAL_MAX_CHARS] or goal
                break
    return goal


def carry_forward(
    previous: CompactState,
    current: CompactState,
    history: tuple[ChatMessage, ...] | list[ChatMessage],
) -> CompactState:
    """Extend the previous structured state instead of re-deriving it.

    After a compaction the active history is only the tail, so extracting from
    it alone made the first tail message the goal and dropped every earlier
    constraint. The goal carries over until the user sets a new one
    explicitly. Constraints accumulate in order, so a later instruction can
    correct an earlier one (see `render_prompt`) without the earlier one being
    silently lost.
    """
    return dataclasses.replace(
        current,
        goal=explicit_goal(history) or previous.goal or current.goal,
        constraints=tuple(dict.fromkeys((*previous.constraints, *current.constraints)))[
            -MAX_MERGED_CONSTRAINTS:
        ],
        changed_files=tuple(dict.fromkeys((*previous.changed_files, *current.changed_files)))[
            :MAX_LIST_ITEMS
        ],
    )


def merge_evidence(state: CompactState, evidence: dict[str, Any]) -> CompactState:
    """Overlay persisted store evidence (storage-aware layer) on the
    conversation-derived state. Evidence lists replace conversation-derived
    ones of the same kind; the goal never gets dropped."""
    return CompactState(
        goal=state.goal,
        constraints=state.constraints,
        decisions=tuple(str(v) for v in evidence.get("decisions", ()))[:MAX_LIST_ITEMS],
        tasks_completed=tuple(str(v) for v in evidence.get("tasks_completed", ()))[:MAX_LIST_ITEMS],
        tasks_active=tuple(str(v) for v in evidence.get("tasks_active", ()))[:MAX_LIST_ITEMS],
        tasks_blocked=tuple(str(v) for v in evidence.get("tasks_blocked", ()))[:MAX_LIST_ITEMS],
        changed_files=tuple(str(v) for v in evidence.get("changed_files", state.changed_files)),
        validations=tuple(str(v) for v in evidence.get("validations", ()))[:MAX_LIST_ITEMS],
        approvals=tuple(str(v) for v in evidence.get("approvals", ()))[:MAX_LIST_ITEMS],
        blockers=tuple(str(v) for v in evidence.get("blockers", ()))[:MAX_LIST_ITEMS],
        artifacts=tuple(str(v) for v in evidence.get("artifacts", ()))[:MAX_LIST_ITEMS],
        project_root=str(evidence.get("project_root") or ""),
        provider_model=str(evidence.get("provider_model") or ""),
        compacted_at=str(evidence.get("compacted_at") or ""),
    )


def state_to_json(state: CompactState) -> str:
    return json.dumps(state.to_dict(), ensure_ascii=False, sort_keys=True)


def state_from_json(raw: str | None) -> CompactState:
    if not raw:
        return CompactState()
    try:
        return CompactState.from_dict(json.loads(raw))
    except (json.JSONDecodeError, TypeError, ValueError):
        return CompactState()


__all__ = [
    "CompactState",
    "carry_forward",
    "explicit_goal",
    "extract_from_history",
    "merge_evidence",
    "remap_compact_state",
    "state_from_json",
    "state_to_json",
]


def remap_compact_state(
    state: dict[str, Any] | None,
    ids: dict[str, str],
    rewrite: Callable[[str], str] | None = None,
) -> dict[str, Any] | None:
    """The compacted summary of a copy: it covers the same messages, by their new ids.

    A summary whose ``covered_message_ids`` named the old ids would cover
    nothing in the copy, and the model would get the summary and the whole
    history it summarizes."""
    if not state:
        return state
    text = json.dumps(state, ensure_ascii=False)
    copy = json.loads(rewrite(text) if rewrite else text)
    covered = copy.get("covered_message_ids")
    if isinstance(covered, list):
        copy["covered_message_ids"] = [ids.get(str(item), str(item)) for item in covered]
    return copy
