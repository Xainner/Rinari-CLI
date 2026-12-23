"""Shared literal/regex execution through the existing bounded process backend."""

import json
import sys
import tempfile
from pathlib import Path

from rinari.repo.search import is_text_file, walk_files
from rinari.tools.definition import ToolErrorCode, ToolErrorInfo, ToolResult
from rinari.tools.native.shell import shell_exec


def search_text(root, arguments, ctx, *, literal=False, ignore_case=None, relative=None):
    """Search ``root``; by default literal means case-insensitive, absolute paths.

    ``ignore_case`` and ``relative`` default to the historical pairing of each
    mode, so fs.search_text can switch to a regex without changing its shape.
    """
    ignore_case = literal if ignore_case is None else ignore_case
    relative = not literal if relative is None else relative
    paths = []
    # This session's saved outputs (plan 0.4.0 #76) are searched like files.
    own = (Path(ctx.artifact_root) / ctx.session_id).resolve()
    for path in [root] if root.is_file() else walk_files(root, arguments.get("include"), 5001):
        if ctx.cancellation:
            ctx.cancellation.throw_if_cancelled()
        resolved = path.resolve()
        try:
            if own not in resolved.parents:
                ctx.sandbox.assert_readable(resolved)
        except Exception:
            continue
        if not path.is_symlink():
            paths.append(str(path))
    config = {
        "root": str(root),
        "paths": paths[:5000],
        "pattern": arguments["pattern"],
        "literal": literal,
        "ignore_case": ignore_case,
        "limit": min(200, max(1, int(arguments.get("max_results", 100)))),
    }
    with tempfile.TemporaryDirectory(prefix="rinari-search-") as folder:
        manifest = Path(folder) / "scan.json"
        manifest.write_text(json.dumps(config), encoding="utf-8")
        result = shell_exec(
            {
                # -P: it starts in the project, and Python would look there for its
                # own modules first. A `json.py` ran with each search.
                "argv": [sys.executable, "-P", "-m", "rinari.repo.scan_worker", str(manifest)],
                "timeout_s": 15,
            },
            ctx,
        )
    if not result.ok:
        return result
    if result.data["exit_code"] != 0:
        return ToolResult(
            ok=False,
            error=ToolErrorInfo(
                ToolErrorCode.INVALID_ARGUMENT,
                "Search pattern failed or exceeded its per-file time limit",
            ),
        )
    data = json.loads(result.data["stdout"])
    data["truncated"] |= len(paths) > 5000
    if not data["matches"]:
        note = _nothing_searched(root, paths[:5000], arguments.get("include"))
        if note:
            data["note"] = note
    if relative:
        for row in data["matches"]:
            row["file"] = (
                Path(row["file"]).relative_to(root).as_posix() if root.is_dir() else root.name
            )
    return ToolResult(ok=True, data=data, truncated=data["truncated"])


# The scan skips larger files (scan_worker, rg --max-filesize).
_MAX_TEXT_BYTES = 2 * 1024 * 1024


def _nothing_searched(root: Path, paths: list[str], include) -> str | None:
    """Why an empty result means nothing, or None when text was searched.

    An empty search over a PDF, or over a folder with no file to read, came
    back as a plain «no matches»: models changed the pattern three times
    instead of the tool (review 2026-12, A11). Stops at the first text file.
    """
    if not paths:
        if include:
            where = f"no file name under {root} matches include={include!r}"
        else:
            where = f"{root} has no file this conversation may read"
        return f"No file was searched: {where}. Check the path before changing the pattern."
    for name in paths:
        path = Path(name)
        try:
            if path.stat().st_size <= _MAX_TEXT_BYTES and is_text_file(path):
                return None
        except OSError:
            continue
    example = Path(paths[0]).name
    return (
        f"No text file was searched: the {len(paths)} file(s) here (such as {example}) are "
        "binary or larger than 2 MiB, so no pattern can match. Read the text of PDF and "
        "office documents with documents.read, look at PDF pages with fs.read_pdf_pages "
        "and at images with fs.read_image."
    )
