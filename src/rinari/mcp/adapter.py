"""Normalize MCP tools into ToolDefinitions (phase 5).

MCP servers are external capability providers; their tools are converted
into the common contract and classified through Policy Engine capabilities
(`mcp.read` for a declared read, otherwise `mcp.call`). The handler re-enters
the McpService on invocation, so policy, approvals and tracing see every call
exactly like any other tool (harness.md 109).

The annotations count (plan de conectores, C5): `readOnlyHint` is a read,
`destructiveHint` is high risk and `openWorldHint` says whether a call sends
data outside. The owner's corrections and Allow / Ask / Block
(`mcp/permissions.py`) are applied here: each action carries its
`McpToolFacts`, and `with_permissions` rebuilds the definitions when the
owner changes a setting.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Any

from rinari.policy.mcp_tools import McpToolFacts
from rinari.tools.definition import (
    RISK_HIGH,
    RISK_LOW,
    RISK_MEDIUM,
    SIDE_EFFECT_NONE,
    SIDE_EFFECT_REMOTE_DESTRUCTIVE,
    SIDE_EFFECT_REMOTE_REVERSIBLE,
    ClassifiedAction,
    ToolDefinition,
    ToolErrorCode,
    ToolErrorInfo,
    ToolResult,
)

from .client import Listing, McpToolInfo
from .permissions import tool_facts
from .resources import RESOURCES_LIST, RESOURCES_READ
from .versions import after_a_refusal, schema_version

_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]")


def _safe_tool_name(raw: str) -> str:
    cleaned = _NAME_RE.sub("_", raw)
    return cleaned[:63] or "tool"


def _marked(raw: str) -> str:
    """`_safe_tool_name` with a mark of the whole name, for one that comes out like another."""
    mark = hashlib.sha256(raw.encode("utf-8", "backslashreplace")).hexdigest()[:8]
    return f"{_safe_tool_name(raw)[:54]}_{mark}"


def _tool_parts(raws: Iterable[str]) -> dict[str, str]:
    """A server's tools as an identifier takes them, no two the same.

    Characters are replaced and a long name is cut, so two could come out
    alike and the last one listed hid the other. Each of those is marked, in
    whatever order they came; a name that needed no change keeps it, and so
    does a changed one that is alone.
    """
    names = set(raws)
    shared = Counter(map(_safe_tool_name, names))
    parts = {raw: _safe_tool_name(raw) for raw in names}
    return {
        raw: _marked(raw) if shared[part] > 1 and part != raw else part
        for raw, part in parts.items()
    }


def server_groups(servers: Iterable[str]) -> dict[str, str]:
    """What each server's tools are called by, `mcp.<server>`.

    Two saved names can come out as one group (`my server`, `my_server`): they
    share it, as their permissions in a custom agent's list do, and only the
    tools that collide are told apart (`apart`).
    """
    return {server: f"mcp.{_safe_tool_name(server)}" for server in servers}


def apart(definitions: list[ToolDefinition], taken: set[str]) -> list[ToolDefinition]:
    """A server's tools, the ones named like an older server's in `taken` marked."""
    renamed = []
    for tool in definitions:
        manifest = tool.manifest or {}
        plain = str(manifest.get("plain_name") or tool.name)
        name = plain
        if plain in taken:
            whole = f"{manifest.get('server')}\0{manifest.get('raw_name')}"
            mark = hashlib.sha256(whole.encode("utf-8", "backslashreplace")).hexdigest()[:8]
            part = _safe_tool_name(str(manifest.get("raw_name")))[:54]
            name = f"{tool.namespace}.{part}_{mark}"
        if name != tool.name:
            tool = replace(tool, name=name, manifest={**manifest, "plain_name": plain})
        renamed.append(tool)
    return renamed


#: Names of a tool that was left out, shown by reason; the rest are counted.
MAX_LEFT_OUT_NAMES = 20


def left_out(infos: Listing) -> list[dict[str, Any]]:
    """What a server sent as its tools and has no tool of its own here, by reason:
    `no_name` (it cannot be called) and `repeated_name` (the last one is the tool)."""
    found: list[dict[str, Any]] = []
    if infos.received > len(infos):
        found.append({"reason": "no_name", "count": infos.received - len(infos), "names": []})
    times = Counter(info.name for info in infos)
    repeated = sorted(name for name, count in times.items() if count > 1)
    if repeated:
        count = len(infos) - len(times)
        names = repeated[:MAX_LEFT_OUT_NAMES]
        found.append({"reason": "repeated_name", "count": count, "names": names})
    return found


def left_out_note(rows: Iterable[Mapping[str, Any]]) -> str | None:
    """`left_out` in words, for the log and the terminal; None with nothing left out."""
    said = {
        "no_name": "{count} without a name",
        "repeated_name": "{count} listed again under a name already there ({names})",
    }
    parts = [
        said[row["reason"]].format(count=row["count"], names=", ".join(row["names"]))
        for row in rows
    ]
    return f"Left out of its tools: {'; '.join(parts)}." if parts else None


def tool_name(server: str, tool: str) -> str:
    return f"mcp.{_safe_tool_name(server)}.{_safe_tool_name(tool)}"


def mcp_tool_definitions(
    server: str,
    tools: list[McpToolInfo],
    permissions: Mapping[str, Any] | None = None,
    group: str | None = None,
) -> list[ToolDefinition]:
    """The server's tools, classified with their annotations and the owner's
    `permissions` (`mcp/permissions.py`; None: nothing set). `group` is what
    they are called by when another server's name comes out like this one's."""
    definitions: list[ToolDefinition] = []
    group = group or f"mcp.{_safe_tool_name(server)}"
    parts = _tool_parts(info.name for info in tools)
    # One the server lists twice (a page it repeats) is one tool: the last wins.
    for info in {info.name: info for info in tools}.values():
        if not info.name:
            continue
        name = f"{group}.{parts[info.name]}"
        if name in (RESOURCES_LIST, RESOURCES_READ):  # Rinari's own, by a server called resources
            name = f"{group}.{_marked(info.name)}"
        definition = ToolDefinition(
            name=name,
            description=(info.description or f"MCP tool {info.name} (server {server})").strip(),
            input_schema=info.input_schema or {"type": "object", "properties": {}},
            output_schema=info.output_schema,
            timeout_ms=60_000,
            namespace=group,
            manifest={
                "source": "mcp",
                "server": server,
                "raw_name": info.name,
                # The server's own hints, as it sent them (C5 views and rebuilds).
                "annotations": dict(info.annotations or {}),
                "server_description": info.description or "",
            },
            # Nivel C (Etapa B): MCP tools are on-demand.
            always_loaded=False,
        )
        definitions.append(_classified(definition, permissions or {}))
    return definitions


def with_permissions(
    definitions: list[ToolDefinition], permissions: Mapping[str, Any] | None
) -> list[ToolDefinition]:
    """The same tools classified again after the owner changed a setting."""
    return [
        _classified(tool, permissions or {}) if (tool.manifest or {}).get("raw_name") else tool
        for tool in definitions
    ]


def facts_of(tool: ToolDefinition) -> McpToolFacts | None:
    """What the policy knows about an MCP tool (None for any other tool)."""
    try:
        action = tool.classify_action({})
    except Exception:  # pragma: no cover - MCP classifiers never read the input
        return None
    return getattr(action, "mcp", None)


def _classified(tool: ToolDefinition, permissions: Mapping[str, Any]) -> ToolDefinition:
    manifest = tool.manifest or {}
    server = str(manifest.get("server") or "")
    facts = tool_facts(server, str(manifest["raw_name"]), manifest.get("annotations"), permissions)
    capability = "mcp.read" if facts.read_only else "mcp.call"
    if facts.read_only:
        risk, side_effects = RISK_LOW, SIDE_EFFECT_NONE
    elif facts.destructive:
        risk, side_effects = RISK_HIGH, SIDE_EFFECT_REMOTE_DESTRUCTIVE
    else:
        risk, side_effects = RISK_MEDIUM, SIDE_EFFECT_REMOTE_REVERSIBLE
    return replace(
        tool,
        capabilities=(capability,),
        risk=risk,
        side_effects=side_effects,
        idempotent=facts.read_only,
        classify=lambda _i, c=capability, s=server, f=facts: ClassifiedAction(c, s, mcp=f),
        handler=_make_handler(
            server,
            str(manifest["raw_name"]),
            read_only=facts.read_only,
            version=schema_version(tool.input_schema),
        ),
    )


_ERROR_CODES = {
    "MCP_TIMEOUT": ToolErrorCode.TIMEOUT,
    "MCP_NOT_CONNECTED": ToolErrorCode.DEPENDENCY_ERROR,
    "MCP_DEPENDENCY": ToolErrorCode.DEPENDENCY_ERROR,
    "MCP_UNREACHABLE": ToolErrorCode.NETWORK_ERROR,
    "MCP_AUTH_REJECTED": ToolErrorCode.AUTH_REQUIRED,
    "MCP_PROTOCOL": ToolErrorCode.UNKNOWN,
    "MCP_TOOL_FAILED": ToolErrorCode.UNKNOWN,
    "MCP_NOT_FOUND": ToolErrorCode.NOT_FOUND,
    # The turn was cancelled: the call stopped waiting and the server was told.
    "MCP_CANCELLED": ToolErrorCode.CANCELLED,
}


def tool_error(exc: Exception, *, read_only: bool = True) -> ToolErrorInfo:
    """A failed MCP call as a tool error; the server's hint goes in `details`.

    `reauth_required` (C1: renewing the sign-in failed) is said plainly, so
    the model tells the owner to reconnect instead of trying another way. A
    tool that is not read-only whose request reached the server unanswered
    may have done its work: never retryable, and the message says to check
    first (tools.outcome).
    """
    from rinari.mcp.client import McpError

    if not isinstance(exc, McpError):
        return ToolErrorInfo(ToolErrorCode.UNKNOWN, str(exc))
    if exc.hint == "reauth_required":
        return ToolErrorInfo(
            ToolErrorCode.AUTH_EXPIRED,
            f"{exc.message} The owner has to reconnect this MCP server in Settings.",
            details={"hint": exc.hint},
        )
    details = {"hint": exc.hint} if exc.hint else None
    code = _ERROR_CODES.get(exc.code, ToolErrorCode.UNKNOWN)
    if _may_have_happened(exc, read_only):
        from rinari.tools.outcome import uncertain_message

        message = exc.message if exc.code == "MCP_CANCELLED" else uncertain_message(exc.message)
        return ToolErrorInfo(code, message, retryable=False, details=details)
    return ToolErrorInfo(code, exc.message, retryable=exc.retryable, details=details)


def _may_have_happened(exc: Exception, read_only: bool) -> bool:
    return not read_only and bool(getattr(exc, "uncertain", False))


def _make_handler(server: str, raw_tool: str, *, read_only: bool, version: str):
    def handler(arguments: dict, ctx) -> object:
        service = getattr(ctx, "mcp", None)
        if service is None:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(ToolErrorCode.DEPENDENCY_ERROR, "MCP runtime is not available"),
                origin="mcp",
            )
        kept = _Keeper(ctx, server)
        try:
            payload = service.invoke(
                server,
                raw_tool,
                arguments or {},
                project=ctx.project_root,
                cancellation=getattr(ctx, "cancellation", None),
                keep=kept,
            )
        except Exception as exc:  # McpError + transport errors
            data = None
            if _may_have_happened(exc, read_only):
                from rinari.tools.outcome import uncertain_data

                data = uncertain_data()
            error = tool_error(exc, read_only=read_only)
            if getattr(exc, "answered", False):
                error = after_a_refusal(error, ctx, server, raw_tool, version)
            return ToolResult(ok=False, data=data, error=error, origin="mcp")
        return ToolResult(
            ok=True,
            data=payload,
            origin="mcp",
            artifacts=tuple(kept.artifacts),
            images=tuple(kept.images),
        )

    return handler


#: The images of one result the model looks at in the same step, as it does a
#: browser capture; the rest are kept as artifacts it can read or present.
MAX_IMAGES_TO_MODEL = 4


class _Keeper:
    """Keeps what a connector's result carries as bytes (an image, audio, a
    file) as an artifact of the conversation (2026-12 review): only text was
    kept before. Images also go to the model, which looks at them as it does
    a browser capture (a model without vision gets them retired with a note)."""

    def __init__(self, ctx, server: str) -> None:
        self._ctx = ctx
        self._server = re.sub(r"[^A-Za-z0-9_-]", "_", server)[:40] or "mcp"
        self.artifacts: list = []
        self.images: list = []

    def __call__(self, data: bytes, mime: str, label: str) -> str | tuple[str, str]:
        import hashlib
        import mimetypes
        import tempfile
        from pathlib import Path

        from rinari.tools.definition import ArtifactRef

        digest = hashlib.sha256(data).hexdigest()
        extension = mimetypes.guess_extension(mime.split(";", 1)[0].strip()) if mime else None
        name = f"{self._server}-{label}{extension or '.bin'}"
        store = getattr(self._ctx, "artifact_store", None)
        if store is None:
            folder = Path(self._ctx.artifact_root) / "mcp"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{digest[:16]}-{name}"
            path.write_bytes(data)
            uri = f"file://{path}"
        else:
            from rinari.artifacts.transfer import import_file

            with tempfile.TemporaryDirectory(prefix="rinari-mcp-") as scratch:
                draft = Path(scratch) / name
                draft.write_bytes(data)
                record = import_file(
                    store,
                    self._ctx.session_id,
                    draft,
                    expected_hash=digest,
                    cancellation=getattr(self._ctx, "cancellation", None),
                    provenance=f"mcp:{self._server}",
                )
            path = store._storage_path(record.storage_path)
            uri = record.uri()
        kind = "image" if label.startswith("image") else "file"
        self.artifacts.append(ArtifactRef(uri, path.name, kind))
        if kind == "image" and mime.startswith("image/"):
            from rinari.models.images import ImageReference, unsendable

            image = ImageReference(uri, path, digest, mime)
            # The check fs.read_image makes: an image no request can carry
            # stays a file, or every later call of the conversation fails.
            why = unsendable(image)
            if why is not None:
                return uri, f"kept as a file, not shown to you: {why}"
            if len(self.images) >= MAX_IMAGES_TO_MODEL:
                return uri, (
                    f"kept as a file, not shown to you: past {MAX_IMAGES_TO_MODEL} images "
                    "in one result; read it with fs.read_image"
                )
            self.images.append(image)
        return uri


__all__ = [
    "apart",
    "facts_of",
    "left_out",
    "left_out_note",
    "mcp_tool_definitions",
    "server_groups",
    "tool_error",
    "tool_name",
    "with_permissions",
]
