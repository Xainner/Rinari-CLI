"""Read-only local Git tools (tools.md section 9, local subset).

Remote Git mutations are intentionally absent from the tool catalog; they
remain reachable only through `shell.exec` behind the approval gate
(harness.md section 77: local operations allowed, remote mutation asks).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from rinari.policy.sandbox import SandboxViolationError
from rinari.projects._git_process import run_git
from rinari.shared.copies import work_tree
from rinari.tools.definition import (
    RISK_LOW,
    SIDE_EFFECT_NONE,
    ToolContext,
    ToolDefinition,
    ToolErrorCode,
    ToolErrorInfo,
    ToolResult,
)

GIT_TIMEOUT_S = 30.0
MAX_OUTPUT = 100_000


def _ok(data: Any) -> ToolResult:
    return ToolResult(ok=True, data=data)


def _fail(code: ToolErrorCode, message: str, *, retryable: bool = False) -> ToolResult:
    return ToolResult(
        ok=False, error=ToolErrorInfo(code=code, message=message, retryable=retryable)
    )


def _tree(ctx: ToolContext) -> Path:
    """What git looks at without a `path`: the project, or the copy of it the
    caller works in (a subagent saw its parent's changes as its own)."""
    return work_tree(ctx.project_root, ctx.cwd) or Path(ctx.cwd)


def _bound(text: str) -> tuple[str, bool]:
    if len(text) > MAX_OUTPUT:
        return text[:MAX_OUTPUT], True
    return text, False


def _run_git(ctx: ToolContext, input: dict, *args: str) -> tuple[int, str, bool] | ToolResult:
    """Run a read-only git command; return (code, out, truncated) or an error result.

    Raises SandboxViolationError when the requested path leaves the roots.
    """
    if input.get("path"):
        try:
            if not isinstance(input["path"], str):
                raise TypeError()
            resolved = ctx.sandbox.resolve(input["path"], base=ctx.cwd)
            ctx.sandbox.assert_readable(resolved)
            root: str = str(resolved.parent if resolved.is_file() else resolved)
        except SandboxViolationError as exc:
            return _fail(ToolErrorCode.SANDBOX_VIOLATION, exc.message)
        except TypeError:
            return _fail(ToolErrorCode.INVALID_ARGUMENT, "path must be a string")
    else:
        root = str(_tree(ctx))
    try:
        if ctx.cancellation:
            ctx.cancellation.throw_if_cancelled()
        timeout = GIT_TIMEOUT_S
        if ctx.deadline_at is not None:
            timeout = min(timeout, ctx.deadline_at - time.time())
            if timeout <= 0:
                return _fail(ToolErrorCode.TIMEOUT, "Git deadline exhausted")
        if not Path(root).is_dir():
            return _fail(ToolErrorCode.NOT_FOUND, f"Git working directory not found: {root}")
        process = run_git(Path(root), list(args), timeout_s=timeout, cancellation=ctx.cancellation)
    except FileNotFoundError:
        return _fail(ToolErrorCode.DEPENDENCY_ERROR, "git executable not found")
    if process.timed_out:
        return _fail(
            ToolErrorCode.TIMEOUT, process.error or "git command timed out", retryable=True
        )
    if process.returncode is None:
        return _fail(ToolErrorCode.DEPENDENCY_ERROR, process.error or "git could not start")
    out = process.stdout
    if process.returncode != 0 and process.returncode != 1:
        detail = process.stderr.strip()
        if "not a git repository" in (out + detail).lower():
            return _fail(ToolErrorCode.NOT_FOUND, f"Not a git repository: {root}")
        if "unknown revision" in detail or "bad revision" in detail:
            return _fail(
                ToolErrorCode.NOT_FOUND,
                f"git {args[0]}: no such commit or ref in this repository ({detail[:200]}). "
                "Use git.log to list the real commits.",
            )
        return _fail(ToolErrorCode.UNKNOWN, f"git {args[0]} failed: {detail[:300]}")
    return process.returncode, out, False


def _truncated(out: str) -> bool:
    return len(out) > MAX_OUTPUT


def _not_a_repo(result: ToolResult) -> bool:
    error = result.error
    return error is not None and error.message.startswith("Not a git repository")


def git_status(input: dict, ctx: ToolContext) -> ToolResult:
    result = _run_git(ctx, input, "status", "--porcelain=v1", "-z", "--branch")
    if isinstance(result, ToolResult):
        if _not_a_repo(result):
            # Models call it to look around: a folder without git is an
            # answer, not a failure (F2, plan 0.4.0 v2, V2-14).
            return _ok(
                {
                    "is_repo": False,
                    "branch": None,
                    "dirty": False,
                    "files": [],
                    "total_files": 0,
                    "truncated": False,
                }
            )
        return result
    _, out, _ = result
    base = ctx.sandbox.resolve(input["path"], base=ctx.cwd) if input.get("path") else _tree(ctx)
    branch: str | None = None
    files: list[dict[str, str]] = []
    records = iter(out.split("\0"))
    for line in records:
        if line.startswith("## "):
            branch = line[3:].split(" ")[0]
        elif line:
            raw_path = line[3:]
            entry = {"status": line[:2].strip(), "path": raw_path}
            if any(char in line[:2] for char in "RC"):
                entry["original_path"] = next(records, "")
            entry["ownership"] = _ownership_tag(ctx, base, entry["path"])
            files.append(entry)
    return _ok(
        {
            "branch": branch,
            "dirty": bool(files),
            "files": files[:200],
            "truncated": len(files) > 200,
            "total_files": len(files),
            "ownership_legend": {
                "user": "unchanged since before the session (user work)",
                "modified-in-session": "user change, further modified during the session",
                "new-in-session": "did not exist before the session",
            },
        }
    )


def _ownership_tag(ctx: ToolContext, base: Path, rel_path: str) -> str:
    guard = ctx.worktree
    path = base / rel_path
    if guard is not None:
        try:
            classification = guard.classify(path)
        except Exception:
            classification = None
        if classification is not None:
            return "modified-in-session" if classification == "modified-in-session" else "user"
    return "new-in-session"


def git_diff(input: dict, ctx: ToolContext) -> ToolResult:
    args = ["diff", "--no-color", "--no-ext-diff", "--no-textconv"]
    if input.get("stat", False):
        args.append("--stat=200")
    if input.get("cached", False):
        args.append("--cached")
    if input.get("files"):
        files = input["files"]
        if not isinstance(files, list) or not all(
            isinstance(p, str) and not p.startswith(":") for p in files
        ):
            return _fail(ToolErrorCode.INVALID_ARGUMENT, "files must be literal path strings")
        args += ["--", *files]
    elif input.get("path"):
        # `_run_git` already runs inside `path` (its folder, for a file), so
        # the pathspec is relative to there. Passing `path` again made
        # `path: "src"` diff `src/src`: an empty diff for a modified folder.
        try:
            target = ctx.sandbox.resolve(str(input["path"]), base=ctx.cwd)
        except SandboxViolationError:
            target = None  # `_run_git` reports it with its own error.
        if target is not None:
            args += ["--", target.name if target.is_file() else "."]
    result = _run_git(ctx, input, *args)
    if isinstance(result, ToolResult):
        if _not_a_repo(result):
            return _ok({"is_repo": False, "diff": "", "truncated": False})
        return result
    _, out, _ = result
    bound, truncated = _bound(out)
    return _ok({"diff": bound, "truncated": truncated})


def git_log(input: dict, ctx: ToolContext) -> ToolResult:
    limit = input.get("limit", 20)
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "limit must be an integer")
    offset = max(0, int(input.get("offset", 0)))
    result = _run_git(
        ctx,
        input,
        "log",
        f"-n{limit}",
        f"--skip={offset}",
        "--format=%H%x00%aI%x00%s%x00",
        "--no-color",
    )
    if isinstance(result, ToolResult):
        if "not have any commits yet" in result.error.message:
            return _ok({"entries": [], "truncated": False})
        return result
    _, out, _ = result
    bound, truncated = _bound(out)
    parts = bound.split("\0")
    commits = [
        {"hash": parts[i].strip(), "date": parts[i + 1], "subject": parts[i + 2]}
        for i in range(0, len(parts) - 2, 3)
    ]
    return _ok(
        {
            "entries": [f"{c['hash'][:8]} {c['subject']}" for c in commits],
            "commits": commits,
            "truncated": truncated,
            "next_offset": offset + len(commits) if len(commits) == limit else None,
        }
    )


def git_show(input: dict, ctx: ToolContext) -> ToolResult:
    ref = input.get("ref") or "HEAD"
    if not isinstance(ref, str) or not ref.strip() or ref.startswith("-"):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "ref must be a revision, not an option")
    result = _run_git(ctx, input, "show", "--stat", "--no-color", ref)
    if isinstance(result, ToolResult):
        return result
    _, out, _ = result
    bound, truncated = _bound(out)
    return _ok({"ref": ref, "stat": bound, "truncated": truncated})


def git_branch(input: dict, ctx: ToolContext) -> ToolResult:
    result = _run_git(ctx, input, "branch", "--list", "--no-color")
    if isinstance(result, ToolResult):
        return result
    _, out, _ = result
    current = None
    current_result = _run_git(ctx, input, "rev-parse", "--abbrev-ref", "HEAD")
    if not isinstance(current_result, ToolResult) and current_result[1].strip():
        current = current_result[1].strip()
    if current is None:
        # unborn branch (fresh repo): the status header carries the name
        status_result = _run_git(ctx, input, "status", "--porcelain", "--branch")
        if not isinstance(status_result, ToolResult):
            for line in status_result[1].splitlines():
                if line.startswith("## "):
                    current = line[3:].split(" ")[0]
                    break
    branches = [line.lstrip("* ").strip() for line in out.splitlines() if line.strip()]
    return _ok({"current": current, "branches": branches})


def git_tools() -> list[ToolDefinition]:
    base_schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
        },
    }
    return [
        ToolDefinition(
            name="git.status",
            concurrency="read",
            description="Working tree status: branch, dirty flag, and changed files.",
            input_schema=dict(base_schema),
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_NONE,
            handler=git_status,
            namespace="git",
        ),
        ToolDefinition(
            name="git.diff",
            concurrency="read",
            description="Unstaged diff (pass cached=true for the index).",
            input_schema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "File or folder to limit the diff to.",
                    },
                    "cached": {"type": "boolean"},
                    "stat": {"type": "boolean", "default": False},
                    "files": {"type": "array", "items": {"type": "string"}, "maxItems": 100},
                },
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_NONE,
            handler=git_diff,
            namespace="git",
        ),
        ToolDefinition(
            name="git.log",
            concurrency="read",
            always_loaded=False,
            description="Recent commit history (oneline).",
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                    "offset": {"type": "integer", "minimum": 0},
                },
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_NONE,
            handler=git_log,
            namespace="git",
        ),
        ToolDefinition(
            name="git.show",
            concurrency="read",
            always_loaded=False,
            description="Show a commit's metadata and file stats.",
            input_schema={
                "type": "object",
                "properties": {
                    "ref": {"type": "string"},
                    "path": {"type": "string"},
                },
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_NONE,
            handler=git_show,
            namespace="git",
        ),
        ToolDefinition(
            name="git.branch",
            always_loaded=False,
            description="Current branch and local branch list.",
            input_schema=dict(base_schema),
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_NONE,
            handler=git_branch,
            namespace="git",
        ),
    ]
