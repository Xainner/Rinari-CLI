"""Parallel pure filesystem reads, after ToolRuntime authorizes every path."""

import time

from rinari.shared.errors import CancelledError
from rinari.tools.definition import ToolErrorCode, ToolErrorInfo, ToolResult
from rinari.tools.executor import map_reads

PATHS_SCHEMA = {
    "type": "array",
    "items": {"type": "string", "minLength": 1},
    "minItems": 1,
    "maxItems": 16,
    "uniqueItems": True,
}


def read_batch(paths, ctx, handler):
    def read(path):
        try:
            if ctx.cancellation:
                ctx.cancellation.throw_if_cancelled()
            if ctx.deadline_at is not None and time.time() >= ctx.deadline_at:
                raise TimeoutError("Read deadline exceeded")
            # Each file of the batch pages within its share of the budget.
            result = handler({"path": path, "_page_chars": shares.get(path)}, ctx)
        except (OSError, ValueError, CancelledError, TimeoutError) as exc:
            code = (
                ToolErrorCode.CANCELLED
                if isinstance(exc, CancelledError)
                else ToolErrorCode.TIMEOUT
                if isinstance(exc, TimeoutError)
                else ToolErrorCode.NOT_FOUND
                if isinstance(exc, FileNotFoundError)
                else ToolErrorCode.INVALID_ARGUMENT
            )
            result = ToolResult(ok=False, error=ToolErrorInfo(code, type(exc).__name__))
        return {
            "path": path,
            "ok": result.ok,
            "data": result.data,
            "error": (
                {"code": result.error.code.value, "message": result.error.message}
                if result.error
                else None
            ),
        }

    shares = _shares(paths, ctx)
    rows = map_reads(read, paths, limit=ctx.max_concurrency)
    data = {"files": rows, "file_count": len(rows)}
    failed = [row for row in rows if not row["ok"]]
    if not failed:
        return ToolResult(ok=True, data=data)
    missing = [row for row in failed if row["error"]["code"] == ToolErrorCode.NOT_FOUND.value]
    summary = _summary(len(rows), missing, [row for row in failed if row not in missing])
    if len(missing) == len(failed) < len(rows):
        # A path that does not exist is an answer, not a failed batch: the
        # model went to find out what «Some reads failed» already held, four
        # times out of four (review 2026-12, A4).
        return ToolResult(ok=True, data={**data, "note": summary})
    other = next((row for row in failed if row not in missing), failed[0])
    return ToolResult(
        ok=False, data=data, error=ToolErrorInfo(ToolErrorCode(other["error"]["code"]), summary)
    )


def _summary(total: int, missing: list[dict], other: list[dict]) -> str:
    """«1 of 2 does not exist: notes.md» and, after it, what failed for another reason."""
    parts = []
    if missing:
        verb = "does" if len(missing) == 1 else "do"
        names = ", ".join(row["path"] for row in missing)
        parts.append(f"{len(missing)} of {total} {verb} not exist: {names}")
    if other:
        reasons = "; ".join(f"{row['path']} ({row['error']['message']})" for row in other)
        parts.append(f"{len(other)} of {total} failed: {reasons}")
    return "; ".join(parts)


def _shares(paths, ctx) -> dict:
    """Max-min fair page sizes: small files whole, large ones share the rest."""

    # Room for the batch envelope (paths, hashes); the rest is text.
    budget = int(ctx.observation_budget_bytes * 0.92) - 200 * len(paths)
    sizes = {}
    for path in paths:
        try:
            sizes[path] = ctx.sandbox.resolve(path, base=ctx.cwd).stat().st_size
        except Exception:
            sizes[path] = 0
    shares = {}
    pending = sorted(paths, key=lambda item: sizes[item])
    remaining = budget
    while pending:
        share = max(2000, remaining // len(pending))
        path = pending[0]
        if sizes[path] <= share:
            shares[path] = None  # fits whole
            remaining -= sizes[path]
            pending.pop(0)
            continue
        for path in pending:
            shares[path] = share
        break
    return shares
