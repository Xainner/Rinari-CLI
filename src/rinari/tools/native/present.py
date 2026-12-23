"""file.present: hand files, folders or pages to the owner (plan 0.4.0 #35).

A path written in the answer is only text: some models write a Markdown link,
others a path in backticks the owner cannot open. With this tool the desktop
draws a card for each item (a player for audio and video, a preview for
images and PDFs, the first rows of a sheet, a folder's first names, a page or
a local preview) and opens it in the side panel. Only what the conversation
may read can be presented: the project or workspace folders and this
conversation's saved outputs (artifact://), plus web and local URLs.
"""

from __future__ import annotations

import contextlib
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from rinari.tools.definition import (
    RISK_LOW,
    SIDE_EFFECT_NONE,
    ToolContext,
    ToolDefinition,
    ToolErrorCode,
    ToolErrorInfo,
    ToolResult,
)

MAX_ITEMS = 20
MAX_ENTRIES = 8
MAX_CAPTION_CHARS = 200
# Up to here two files are the same when their bytes are; a larger one is told
# from its other versions by its size and date, without reading it.
MAX_HASHED_BYTES = 64 * 1024 * 1024
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1", "0.0.0.0"}
_OFFICE = {".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls", ".odt", ".ods", ".odp"}
_SHEET = {".csv", ".tsv"}
_MARKDOWN = {".md", ".markdown"}
_HTML = {".html", ".htm"}
_ARCHIVE = {".zip"}

DESCRIPTION = (
    "Hand files, folders or pages to the user so they can open them: deliverables you "
    "made (audio, video, images, documents, sheets, sites), not every file you touched. "
    "The app shows a card with a player or preview. items: [{path | url, caption?}]; "
    "paths inside the project or workspace, or artifact://; urls for a page or a local "
    "preview (http://localhost:5173). This is how the user sees an image, capture or "
    "download a tool made for you; each one is shown once."
)

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items"],
    "properties": {
        "items": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_ITEMS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "path": {"type": "string"},
                    "url": {"type": "string"},
                    # No maxLength: the handler trims a long caption to
                    # MAX_CAPTION_CHARS instead of failing the call (review
                    # 2026-12, A8).
                    "caption": {"type": "string"},
                },
            },
        },
    },
}


def _fail(code: ToolErrorCode, message: str) -> ToolResult:
    return ToolResult(ok=False, error=ToolErrorInfo(code=code, message=message, retryable=False))


def _kind(path: Path) -> tuple[str, str]:
    """Card kind and MIME: image, audio, video, pdf, office, sheet, html,
    markdown, text, archive or file."""
    from rinari.engine_protocol.desktop import _file_kind

    head = b""
    with contextlib.suppress(OSError), path.open("rb") as handle:
        head = handle.read(64)
    sniffed, mime = _file_kind(path, head)
    suffix = path.suffix.lower()
    if sniffed in ("image", "audio", "video", "pdf"):
        return sniffed, mime
    if suffix in _OFFICE:
        return "office", mime
    if suffix in _SHEET:
        return "sheet", mime
    if suffix in _HTML:
        return "html", "text/html"
    if suffix in _MARKDOWN:
        return "markdown", "text/markdown"
    if suffix in _ARCHIVE:
        return "archive", "application/zip"
    return ("text" if sniffed == "text" else "file"), mime


def _folder(path: Path) -> dict[str, Any]:
    names: list[str] = []
    count = 0
    with contextlib.suppress(OSError):
        for child in sorted(path.iterdir(), key=lambda c: (not c.is_dir(), c.name.lower())):
            count += 1
            if len(names) < MAX_ENTRIES:
                names.append(child.name + ("/" if child.is_dir() else ""))
    return {"kind": "folder", "entry_count": count, "entries": names}


def _archive(path: Path) -> dict[str, Any]:
    with contextlib.suppress(OSError, zipfile.BadZipFile), zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        return {"entry_count": len(names), "entries": names[:MAX_ENTRIES]}
    return {}


def _url_item(url: str, caption: str) -> tuple[dict[str, Any] | None, str | None]:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None, f"Only http(s) URLs can be presented: {url}"
    local = parts.hostname in _LOCAL_HOSTS
    return {
        "kind": "preview" if local else "web",
        "url": url,
        "name": parts.netloc if local else parts.hostname,
        "caption": caption,
    }, None


def _path_item(
    ctx: ToolContext, raw: str, caption: str
) -> tuple[dict[str, Any] | None, ToolResult | None]:
    from rinari.tools.native.fs import _resolve_read

    resolved, error = _resolve_read(ctx, raw)
    if error is not None or resolved is None:
        return None, error
    item: dict[str, Any] = {
        "path": str(resolved),
        "name": resolved.name,
        "caption": caption,
    }
    uri = raw if raw.startswith("artifact://") else _artifact_uri(ctx, resolved)
    if uri:
        # A saved output named by its file path (P3): the desktop opens it by
        # URI; the path itself is the Engine's private store.
        item["uri"] = uri
    if resolved.is_dir():
        item.update(_folder(resolved))
        return item, None
    kind, mime = _kind(resolved)
    item.update(kind=kind, mime=mime)
    with contextlib.suppress(OSError):
        item["size_bytes"] = resolved.stat().st_size
    if kind == "archive":
        item.update(_archive(resolved))
    return item, None


def _artifact_uri(ctx: ToolContext, resolved: Path) -> str | None:
    """`artifact://<session>/<namespace>/<name>` for a path inside this
    conversation's saved outputs.

    Only a URI the store can open: a file the store keeps is named by its own
    URI; a file loose in the conversation's folder (a browser download, an
    older capture) is imported first. A path is never turned into a URI the
    store does not know (`artifact://<session>/<file>` broke opening it).
    """
    root = getattr(ctx, "artifact_root", None)
    session_id = getattr(ctx, "session_id", None)
    if not root or not session_id:
        return None
    try:
        base = (Path(root) / session_id).resolve()
        relative = resolved.resolve().relative_to(base)
    except (OSError, ValueError):
        return None
    if not relative.parts or resolved.is_dir():
        return None
    store = getattr(ctx, "artifact_store", None)
    if store is None:
        return None
    if len(relative.parts) == 2:
        uri = f"artifact://{session_id}/{relative.as_posix()}"
        with contextlib.suppress(Exception):
            store.meta(uri)
            return uri
    from rinari.artifacts.transfer import import_file

    try:
        record = import_file(
            store,
            session_id,
            resolved,
            cancellation=getattr(ctx, "cancellation", None),
            provenance=f"file.present:{resolved}",
        )
    except Exception:
        return None
    return record.uri()


def _delivery_keys(item: dict[str, Any]) -> set[str]:
    """What makes two cards the same file: its content, or its URI or URL.

    A made image's dated copy (by URI) and the copy the model saved in the
    project (by path) are one picture, not two cards (owner's demo,
    2026-11-02). A file written again under the same name is another one: its
    name counts only when its content cannot be read.
    """
    path = item.get("path")
    if path and item.get("kind") != "folder":
        import hashlib

        with contextlib.suppress(OSError):
            stat = Path(path).stat()
            if stat.st_size > MAX_HASHED_BYTES:
                return {f"file:{path}:{stat.st_size}:{stat.st_mtime_ns}"}
            with Path(path).open("rb") as stream:
                return {"sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()}
    return {str(item[key]) for key in ("uri", "url") if item.get(key)}


def unshown_items(ctx: ToolContext, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The items not shown yet this turn (nor twice in `items`)."""
    seen = getattr(getattr(ctx, "turn_state", None), "presented", None)
    if seen is None:
        return list(items)
    fresh: list[dict[str, Any]] = []
    taken: set[str] = set()
    for item in items:
        keys = _delivery_keys(item)
        if keys and keys & (seen | taken):
            continue
        taken.update(keys)
        fresh.append(item)
    return fresh


def present_items(
    ctx: ToolContext, items: list[dict[str, Any]], present_id: str
) -> list[dict[str, Any]]:
    """Emit one card for the items not shown yet this turn; return those shown.

    An item counts as shown only once its card went out (2026-12 review): with
    no place to show it (a subagent, a terminal session) or a card that
    failed, nothing is marked and nothing is returned, so the call does not
    say «presented» and the turn's end can still show it.
    """
    fresh = unshown_items(ctx, items)
    sink = getattr(ctx, "activity_sink", None)
    if not fresh or not callable(sink):
        return []
    try:
        sink("file.presented", {"present_id": present_id, "items": fresh})
    except Exception:
        return []
    seen = getattr(getattr(ctx, "turn_state", None), "presented", None)
    if seen is not None:
        for item in fresh:
            seen.update(_delivery_keys(item))
    return fresh


def _card(ctx: ToolContext, index: int, entry: Any) -> dict[str, Any] | ToolResult:
    """One item as the app shows it, or the error that says why it cannot."""
    if not isinstance(entry, dict):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, f"item {index} must be an object")
    caption = entry.get("caption") if isinstance(entry.get("caption"), str) else ""
    caption = " ".join(caption.split())[:MAX_CAPTION_CHARS]
    path, url = entry.get("path"), entry.get("url")
    if bool(path) == bool(url):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, f"item {index}: give a path or a url")
    if url:
        item, message = _url_item(str(url), caption)
        return item or _fail(ToolErrorCode.INVALID_ARGUMENT, message or "invalid url")
    item, error = _path_item(ctx, str(path), caption)
    return item or error or _fail(ToolErrorCode.NOT_FOUND, f"cannot present {path}")


def _not_presentable(index: int, entry: Any, error: ToolErrorInfo) -> dict[str, Any]:
    given = entry if isinstance(entry, dict) else {}
    named = {key: str(given[key]) for key in ("path", "url") if given.get(key)}
    return {"item": index, **named, "code": str(error.code), "reason": error.message}


def _present(arguments: dict, ctx: ToolContext) -> ToolResult:
    raw_items = (arguments or {}).get("items")
    if not isinstance(raw_items, list) or not raw_items:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "items must be a non-empty list")
    if len(raw_items) > MAX_ITEMS:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, f"at most {MAX_ITEMS} items")
    items: list[dict[str, Any]] = []
    # One that cannot be shown does not keep the others from the user.
    failed: list[dict[str, Any]] = []
    for index, entry in enumerate(raw_items):
        card = _card(ctx, index, entry)
        if isinstance(card, dict):
            items.append(card)
        elif len(raw_items) == 1:
            return card
        else:
            failed.append(_not_presentable(index, entry, card.error))
    if not items:
        reasons = "; ".join(item["reason"] for item in failed)
        return ToolResult(
            ok=False,
            error=ToolErrorInfo(
                code=ToolErrorCode(failed[0]["code"]),
                message=f"None of the {len(failed)} items can be shown: {reasons}",
                retryable=False,
                details={"failed": failed},
            ),
        )
    fresh = unshown_items(ctx, items)
    shown = present_items(ctx, fresh, getattr(ctx, "tool_call_id", "") or "present")
    data: dict[str, Any] = {
        "presented": len(shown),
        "items": [{"name": i["name"], "kind": i["kind"]} for i in shown],
    }
    notes: list[str] = []
    if fresh and not shown:
        # A card nobody saw is no delivery: a subagent and a terminal session
        # have no place to show one.
        data["not_shown"] = len(fresh)
        notes.append(
            "Nothing was shown: there is no place to show files here (a subagent or a "
            "terminal session). Name them, with their paths, in your answer or report."
        )
    elif len(fresh) < len(items):
        notes.append("Some items were already shown to the user this turn; not shown again.")
    if len(fresh) < len(items):
        data["already_shown"] = len(items) - len(fresh)
    if failed:
        data["failed"] = failed
        notes.append(
            f"{len(failed)} of the {len(raw_items)} items could not be shown and the user does "
            "not have them: `failed` says why."
        )
    if notes:
        data["note"] = " ".join(notes)
    return ToolResult(ok=True, data=data)


def present_tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name="file.present",
            ways=(("items[].path",), ("items[].url",)),
            bookkeeping=True,
            description=DESCRIPTION,
            input_schema=INPUT_SCHEMA,
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_NONE,
            idempotent=True,
            handler=_present,
            namespace="file",
            always_loaded=True,
        )
    ]
