"""Verification tools: record evidence, plan verification, evaluate the gate.

The completion gate is a harness decision, not a model claim. A check command
run with `shell.exec` `verifies` records its own evidence, passed or failed
(`record_command_evidence`); `verify.record` keeps what is not a command (a
manual check). The planner (`verify.plan`) and the gate preview
(`verify.evaluate`) are on demand: the harness re-evaluates the gate after
every turn with tool activity (finalize transition), so a "fixed" claim
without passing recorded evidence cannot become DONE.
"""

from __future__ import annotations

from pathlib import Path

from rinari.shared.copies import copy_of, work_tree
from rinari.tools.definition import (
    RISK_LOW,
    SIDE_EFFECT_LOCAL_REVERSIBLE,
    SIDE_EFFECT_NONE,
    ClassifiedAction,
    ToolContext,
    ToolDefinition,
    ToolErrorCode,
    ToolErrorInfo,
    ToolResult,
    work_path,
)


def _ok(data) -> ToolResult:
    return ToolResult(ok=True, data=data)


def _fail(code: ToolErrorCode, message: str, *, retryable: bool = False) -> ToolResult:
    return ToolResult(
        ok=False, error=ToolErrorInfo(code=code, message=message, retryable=retryable)
    )


def _service(ctx: ToolContext):
    return ctx.validation if getattr(ctx, "validation", None) is not None else None


def _root(ctx: ToolContext) -> Path | None:
    root = ctx.project_root if ctx.project_root is not None else ctx.cwd
    if root is None or not Path(root).is_dir():
        return None
    return Path(root).resolve()


def _tree(ctx: ToolContext, folder: str | Path | None = None) -> Path | None:
    """The tree a check in `folder` (or where the caller works) is about: the
    project, or a copy of it. A subagent's checks in its own copy counted for
    the project, whose tests could be failing (2026-12 review)."""
    root = _root(ctx)
    return work_tree(root, ctx.cwd, folder).resolve() if root is not None else None


def _classify_evidence(input: dict) -> ClassifiedAction:
    """Validation evidence goes to Rinari's own records, never the workspace:
    a read-only REVIEW records what it ran like any other mode."""
    return ClassifiedAction("state.evidence", None)


def _classify_state_read(input: dict) -> ClassifiedAction:
    return ClassifiedAction("state.read", None)


def _as_str_list(value, *, max_items: int = 200) -> list[str] | None:
    if value is None:
        return []
    if not isinstance(value, list):
        return None
    items = [str(v) for v in value if str(v).strip()]
    return items[:max_items]


def verify_record(input: dict, ctx: ToolContext) -> ToolResult:
    service = _service(ctx)
    root = _tree(ctx)
    if service is None or root is None:
        return _fail(ToolErrorCode.DEPENDENCY_ERROR, "verification service unavailable")
    kind = input.get("kind")
    result = input.get("result")
    if not isinstance(kind, str) or not isinstance(result, str):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "kind and result are required strings")
    meta: dict = {"by": "declared"}
    passed = result.strip().lower() == "passed"
    command = str(input.get("command") or "").strip()
    by_command = kind.strip().lower() in COMMAND_PROVES
    if passed:
        # A pass the model only declares proves something only when the
        # runtime saw, after the turn's last write, what backs it (2026-12
        # review): the command it names ending well or, for a kind no command
        # proves, a look at what the turn delivered. A <button> never opened,
        # or a test never run, was «verified» by a record alone; reading a
        # file back, or any other command, says nothing about a test.
        state = getattr(ctx, "turn_state", None)
        folder = work_path(str(ctx.cwd or root), None) or ""
        meta["observed"] = state is not None and (
            (bool(command) and state.ran_since_last_write(command, folder))
            or (not by_command and state.looked_since_last_write(work_path(str(root), None)))
        )
    try:
        record = service.record(
            root,
            kind=kind,
            result=result,
            command=str(input.get("command") or ""),
            summary=str(input.get("summary") or ""),
            detail=str(input.get("detail") or ""),
            artifact_ref=input.get("artifact_ref")
            if isinstance(input.get("artifact_ref"), str)
            else None,
            session_ref=ctx.session_id,
            meta=meta,
        )
    except Exception as exc:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, getattr(exc, "message", str(exc)))
    data = {
        "id": record["id"],
        "kind": record["kind"],
        "result": record["result"],
        "summary": record["summary"],
        "created_at": record["created_at"],
    }
    if passed and not meta["observed"]:
        data["counts_as"] = "declared"
        data["why"] = (
            "nothing this turn delivered was looked at after its last write: open, read "
            "or capture the result, then record the check again"
            if not by_command
            else "that command did not end well after the turn's last write: run the check "
            "with shell.exec verifies, which records it"
            if command
            else "it names no command: record it again with the `command` that proved it, or "
            "run the check with shell.exec verifies, which records it"
        )
    return _ok(data)


#: What a command can declare it checks (`shell.exec` `verifies`, review 2026-12 B2).
COMMAND_KINDS = ("test", "lint", "build")
#: The kinds a command proves: a pass of one recorded by hand needs the command
#: it names to have ended well after the turn's last write.
COMMAND_PROVES = ("test", "lint", "typecheck", "build", "schema")
# The end of a run is where test runners and builds print their summary.
_STDOUT_TAIL = 3000
_STDERR_TAIL = 1500


def check_identity(command: str, cwd: str | Path | None) -> str:
    """Which check a command run is: its text with spaces collapsed, and the
    folder it ran in. A later pass of the same run, or of a broader run of it
    (`gate.broader_run`), resolves its failure."""
    import hashlib

    folder = _folder(cwd)
    text = " ".join(str(command or "").split())
    return hashlib.sha256(f"{text}\0{folder}".encode()).hexdigest()[:16]


def command_meta(command: str, cwd: str | Path | None, **more) -> dict:
    """What the runtime knows of a check command run, for its record: the
    check it is and the folder it ran in, so a broader run can be told."""
    return {"by": "command", "check": check_identity(command, cwd), "cwd": _folder(cwd), **more}


def _folder(cwd: str | Path | None) -> str:
    import os

    return os.path.normcase(os.path.realpath(str(cwd))) if cwd else ""


def record_command_evidence(
    ctx: ToolContext,
    kind: str,
    command: str,
    stdout: str,
    stderr: str,
    *,
    cwd: str | Path | None = None,
    exit_code: int | None = 0,
) -> dict:
    """Record what a check command showed, as verify.record would.

    The model declares what the command checks (`verifies`); the Engine never
    guesses it from the command text. Exit 0 records `passed` and another exit
    `failed`: a failed check stays a failure for the gate until a later pass
    of the same command in the same folder, or of a broader run of it (2026-12
    review). A run past its time (`exit_code` None) is kept as `error` marked
    `unfinished`: it proves nothing either way. The completion gate reads a pass's
    output with the same checks as any other record (`gate.is_false_success`):
    «0 passed» or a FAILED line still counts as a failure. A later change to
    the workspace makes it stale, as it does any evidence. A run in a copy of
    the project is evidence about that copy, and says so to who works elsewhere.
    """
    from rinari.verify.gate import detect_failure_markers, detect_zero_run, is_false_success

    service = _service(ctx)
    root = _tree(ctx, cwd)
    if service is None or root is None:
        return {"recorded": False, "why": "this session keeps no validation evidence"}
    out = stdout[-_STDOUT_TAIL:].rstrip()
    err = stderr[-_STDERR_TAIL:].rstrip()
    detail = "\n".join(
        part
        for part in (
            f"--- stdout (end) ---\n{out}" if out else "",
            f"--- stderr (end) ---\n{err}" if err else "",
        )
        if part
    )
    lines = [line.strip() for line in f"{out}\n{err}".splitlines() if line.strip()]
    result = "passed" if exit_code == 0 else "error" if exit_code is None else "failed"
    ended = "timed out" if exit_code is None else f"exit {exit_code}"
    summary = f"{kind}: {ended}" + (f", {lines[-1][:200]}" if lines else "")
    try:
        record = service.record(
            root,
            kind=kind,
            result=result,
            command=command,
            summary=summary,
            detail=detail,
            session_ref=ctx.session_id,
            meta=command_meta(
                command, cwd or ctx.cwd, **({"unfinished": True} if exit_code is None else {})
            ),
        )
    except Exception as exc:
        return {"recorded": False, "why": getattr(exc, "message", str(exc))}
    evidence = {"recorded": True, "id": record["id"], "kind": kind, "result": result}
    if exit_code is None:
        evidence["counts_as"] = "unfinished"
        evidence["why"] = (
            "it did not finish, so it proves nothing either way: run it again with more "
            "time or a narrower scope"
        )
    elif result != "passed":
        evidence["why"] = (
            "a failed check counts until this command, or a broader run of it, passes again "
            "in the same folder"
        )
    elif is_false_success(record):
        text = f"{record.get('summary') or ''}\n{record.get('detail') or ''}"
        markers = detect_failure_markers(text) or (["nothing ran"] if detect_zero_run(text) else [])
        evidence["counts_as"] = "failed"
        evidence["why"] = f"the output shows {', '.join(markers[:3])}"
    if copy_of(root) and root != _tree(ctx):
        evidence["counts_as"] = "copy"
        said = f"{evidence['why']}; " if evidence.get("why") else ""
        evidence["why"] = (
            f"{said}it ran in a copy of the project, so it says nothing about the project: "
            "once that branch is merged, run it there"
        )
    return evidence


def verify_plan(input: dict, ctx: ToolContext) -> ToolResult:
    service = _service(ctx)
    root = _root(ctx)
    if service is None or root is None:
        return _fail(ToolErrorCode.DEPENDENCY_ERROR, "verification service unavailable")
    changed = _as_str_list(input.get("changed_files"))
    constraints = _as_str_list(input.get("user_constraints"))
    if changed is None:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "changed_files must be an array of paths")
    if constraints is None:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "user_constraints must be an array of strings")
    try:
        plan = service.plan(
            root,
            changed,
            user_constraints=constraints,
            trusted=ctx.project_trusted,
        )
    except Exception as exc:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, getattr(exc, "message", str(exc)))
    return _ok(plan.to_dict())


def verify_evaluate(input: dict, ctx: ToolContext) -> ToolResult:
    service = _service(ctx)
    root = _tree(ctx)
    if service is None or root is None:
        return _fail(ToolErrorCode.DEPENDENCY_ERROR, "verification service unavailable")
    kinds = _as_str_list(input.get("required_kinds"), max_items=10)
    unresolved = _as_str_list(input.get("unresolved"), max_items=50)
    task_ids = _as_str_list(input.get("task_ids"), max_items=50)
    record_ids = _as_str_list(input.get("record_ids"), max_items=50)
    if kinds is None or unresolved is None or task_ids is None or record_ids is None:
        return _fail(
            ToolErrorCode.INVALID_ARGUMENT,
            "required_kinds, unresolved, task_ids and record_ids must be arrays",
        )
    # Ids verify.record just returned, passed as task_ids, were refused as
    # "Task not found" (plan 0.4.0 #61c): they are evidence ids.
    from rinari.verify.records import VALIDATION_ID_PREFIX

    evidence_ids = [i for i in task_ids if i.startswith(f"{VALIDATION_ID_PREFIX}_")]
    task_ids = [i for i in task_ids if i not in evidence_ids]
    record_ids = [*record_ids, *evidence_ids]
    # Ids of this conversation's checklist, passed as task_ids, were refused
    # again and again (F27 bis): they are checklist items, not tasks. An item
    # not completed yet is still open work, so it counts as unresolved.
    checklist_items = _checklist_items(ctx, task_ids)
    if checklist_items:
        task_ids = [i for i in task_ids if i not in checklist_items]
        unresolved = [
            *unresolved,
            *(
                f"checklist item {item_id} ({item.get('status')}): {item.get('content')}"
                for item_id, item in checklist_items.items()
                if item.get("status") != "completed"
            ),
        ]
    if not kinds:
        # What verify.plan said: with no test suite, the evidence is checking
        # the result by hand (manual/custom), not a test the project lacks.
        kinds = ["test"] if service.has_test_suite(root) else []
    blocked_reason = input.get("blocked_reason")
    require_evidence = input.get("require_evidence")
    if not isinstance(blocked_reason, str) and blocked_reason is not None:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "blocked_reason must be a string")
    if not isinstance(require_evidence, bool) and require_evidence is not None:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "require_evidence must be a boolean")
    state = getattr(ctx, "turn_state", None)
    if state is not None:
        # The turn's own verdict keeps it (2026-12 review: the tool said
        # BLOCKED and the turn closed as DONE); evaluating again without one
        # withdraws it.
        state.blocked = (
            blocked_reason.strip() if blocked_reason and blocked_reason.strip() else None
        )
    try:
        decision = service.evaluate(
            root,
            required_kinds=tuple(kinds),
            unresolved=unresolved,
            blocked_reason=blocked_reason,
            task_ids=task_ids,
            require_evidence=True if require_evidence is None else require_evidence,
            record_ids=set(record_ids) if record_ids else None,
        )
    except Exception as exc:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, getattr(exc, "message", str(exc)))
    result = decision.to_dict()
    if checklist_items:
        result["checklist_ids"] = sorted(checklist_items)
        result["note"] = (
            "These ids are checklist items, not tasks (task_…); they were read from the "
            "checklist and any item not completed counts as unresolved."
        )
    return _ok(result)


def _checklist_items(ctx: ToolContext, ids: list[str]) -> dict[str, dict]:
    """Items of this conversation's checklist named by `ids` (task ids excluded)."""
    service = getattr(ctx, "checklist", None)
    session_id = getattr(ctx, "session_id", None)
    candidates = [i for i in ids if not i.startswith("task_")]
    if service is None or not session_id or not candidates:
        return {}
    try:
        current = service.get(session_id)
    except Exception:
        return {}
    if current is None:
        return {}
    by_id = {str(item.get("id")): item for item in current.items}
    return {i: by_id[i] for i in candidates if i in by_id}


def verify_tools() -> list[ToolDefinition]:
    kind_values = ["test", "lint", "typecheck", "build", "schema", "manual", "custom"]
    result_values = ["passed", "failed", "error", "skipped"]
    return [
        ToolDefinition(
            name="verify.record",
            bookkeeping=True,
            description=(
                "Record one unit of validation evidence for this project: a check that "
                "is not a command (a manual check), or a run whose shell.exec had no "
                "verifies (name its command). Give kind, result and the meaningful tail "
                "of the output as detail, before declaring work complete."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": kind_values},
                    "result": {"type": "string", "enum": result_values},
                    "command": {"type": "string"},
                    "summary": {"type": "string"},
                    "detail": {"type": "string"},
                    "artifact_ref": {"type": "string"},
                },
                "required": ["kind", "result"],
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_LOCAL_REVERSIBLE,
            idempotent=False,
            timeout_ms=30_000,
            handler=verify_record,
            classify=_classify_evidence,
            namespace="verify",
        ),
        ToolDefinition(
            name="verify.plan",
            # On demand and bookkeeping (review 2026-12, B2): the completion gate
            # does not read them, and turn.finish may go with them.
            always_loaded=False,
            bookkeeping=True,
            description=(
                "Plan what to verify for a set of changed files: targeted tests "
                "(from the repository index or conventions), adjacent tests, whether "
                "the broader suite must run, discovered lint/typecheck/build "
                "commands, and a risk level."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "changed_files": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "user_constraints": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "required": ["changed_files"],
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_NONE,
            idempotent=True,
            timeout_ms=30_000,
            handler=verify_plan,
            classify=_classify_state_read,
            namespace="verify",
        ),
        ToolDefinition(
            name="verify.evaluate",
            # On demand and bookkeeping (review 2026-12, B2): the completion gate
            # does not read them, and turn.finish may go with them.
            always_loaded=False,
            bookkeeping=True,
            description=(
                "Evaluate the completion gate from the latest recorded evidence. "
                "Returns outcome DONE | IMPLEMENTED_UNVERIFIED | PARTIAL | BLOCKED | "
                "FAILED plus reasons and the evidence used. Pass unresolved failures "
                "you are aware of; a claimed success with failing recorded evidence "
                "evaluates to FAILED. Without required_kinds, a project with a test "
                "suite needs a test and one without needs any passing check (manual "
                "counts). record_ids limits it to the evidence verify.record returned."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "required_kinds": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "unresolved": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "blocked_reason": {"type": "string"},
                    "task_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "record_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "require_evidence": {"type": "boolean"},
                },
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_NONE,
            idempotent=True,
            timeout_ms=30_000,
            handler=verify_evaluate,
            classify=_classify_state_read,
            namespace="verify",
        ),
    ]
