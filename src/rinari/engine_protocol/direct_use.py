"""Presencia uses a computer directly from the server (idea-presencia §7.2, RC-17).

With «Allow Rinari to use this computer from your server» on there
(`environment.update` `direct`, one per computer), Presencia living on a
server runs one of her tools on that computer as if she lived there:

- asking (the server's Engine): `environment.use` names the computer, the tool
  and its arguments. It exists only in her conversation, when the host declares
  a computer with `direct`. The host gets `channel.requested` (binding
  `environment`, tool `environment.use`) and the call waits for its answer;
- doing (the computer's Engine): `environment.tool.run` runs it in one
  conversation of its own per asking conversation, under that computer's
  policy and with the asking conversation's permission profile (her
  full-access there asks for nothing here either; workspace asks what it
  asks): a question is asked there, and the host passes it on to the chat he
  talks from. Its end is
  `environment.tool.finished`: the observation the model reads, its images and
  whether it read outside content, which the host hands back to the server.

The computer runs it as a turn, so the policy, the approvals, the timeline and
the guard for outside content are the ones of any tool there. Its model is a
`DirectCaller`: it asks for that one call and hands back what came of it. A
model call that is not the turn's own (a summary when the conversation grows,
a title) goes to the conversation's real model.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import logging
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from rinari.engine_protocol.errands import (
    _CLOSED,
    ENVIRONMENT_BINDING,
    LINEAGE_ERRAND,
    ORIGIN_KIND,
    _environment_ref,
    _ident,
    _text,
)
from rinari.engine_protocol.errors import INVALID_PARAMS, EngineProtocolError
from rinari.engine_protocol.messages import event

logger = logging.getLogger(__name__)

DIRECT_TOOL = "environment.use"
FINISHED = "environment.tool.finished"
#: The families of tools another computer runs for her: its files, terminal,
#: git, documents, browser and desktop. Not memory, chats, channels, errands
#: or anything that is about the conversation itself.
FAMILIES = frozenset(
    {
        "fs",
        "search",
        "shell",
        "process",
        "git",
        "documents",
        "spreadsheets",
        "pdf",
        "image",
        "browser",
        "desktop",
    }
)
#: The permission profiles a direct conversation can take from the asking one.
PROFILES = frozenset({"read-only", "workspace", "full-access"})
#: How long the asking turn waits for the result (the tool's own limits apply there).
WAIT_S = 600
#: Images handed back with a result, and the bytes of each.
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 8 * 1024 * 1024
OWNER_MESSAGE_MAX = 4000
#: Where the computer keeps the conversation of each asking conversation.
CONVERSATIONS_KEY = "environment_direct_conversations_v1"
MAX_CONVERSATIONS = 200


def _refuse(code: Any, message: str, data: dict[str, Any] | None = None) -> Any:
    from rinari.tools.definition import ToolErrorInfo, ToolResult

    return ToolResult(ok=False, data=data, error=ToolErrorInfo(code, message))


class DirectUse:
    def __init__(self, turns: Any) -> None:
        self._turns = turns
        self._services = turns._services
        self._lock = threading.Lock()
        # run_id -> the caller of its turn here, until the turn ends.
        self._runs: dict[str, DirectCaller] = {}
        # This computer as a result names it; set by the server.
        self.here: Any = None
        # Whether the owner lets Presencia use this computer from a server.
        self.allowed: Any = None

    # -- asking (the server's Engine) -------------------------------------------

    def offered(self, turn: Any, record: Any) -> bool:
        """Whether this turn may use another computer directly: Presencia's own
        conversation, never inside an errand, with a computer that allows it."""
        return self.refusal(turn, record) is None

    def refusal(self, turn: Any, record: Any) -> str | None:
        """Why this turn may not use another computer directly, or None if it may.

        The turn hands the reason to its tools, so environment.use and
        capability.search say which condition failed (2026-12 review, 2).
        """
        from rinari.tools.native import environment

        if getattr(record, "lineage_kind", None) != "presence":
            return environment.NOT_PRESENCE
        if turn.remote_target:
            return environment.REMOTE_TARGET
        if self._turns.errands.in_errand(turn):
            return environment.IN_ERRAND
        host = self._turns.host
        if host is None or not any(item.get("direct") for item in host.environments()):
            return environment.NO_COMPUTER
        return None

    def request(self, turn: Any, args: dict[str, Any], ctx: Any) -> Any:
        """`environment.use`: ask the host to run it there and wait for the result."""
        from rinari.tools.definition import ToolErrorCode, ToolErrorInfo, ToolResult

        host = self._turns.host
        direct = [item for item in (host.environments() if host else []) if item.get("direct")]
        if not direct:
            from rinari.tools.native.environment import NO_COMPUTER, direct_use_unavailable

            # The computer turned it off since the turn began.
            return _refuse(
                ToolErrorCode.UNSUPPORTED,
                direct_use_unavailable(ctx, NO_COMPUTER),
            )
        names = [item["name"] for item in direct]
        wanted = str(args.get("environment") or "")
        target = host.environment(wanted)
        if target is None or not target.get("direct"):
            return _refuse(
                ToolErrorCode.NOT_FOUND,
                f"No computer called «{wanted}» lets you use it directly. Those that do: "
                + ", ".join(f"«{name}»" for name in names)
                + ".",
                {"environments": names},
            )
        if not target["online"]:
            return _refuse(
                ToolErrorCode.NETWORK_ERROR,
                f"«{target['name']}» is not connected now. A step there can wait for it as an "
                "errand (environment.errand), which starts when it connects.",
            )
        tool = str(args.get("tool") or "").strip()
        if tool.split(".")[0] not in FAMILIES:
            return _refuse(
                ToolErrorCode.INVALID_ARGUMENT,
                f"environment.use runs that computer's file, terminal, git, document, browser "
                f"and desktop tools; {tool or 'the tool'} is not one of them.",
            )
        arguments = args.get("arguments")
        if not isinstance(arguments, dict):
            return _refuse(ToolErrorCode.INVALID_ARGUMENT, "`arguments` must be an object.")
        services = self._services
        run_id = services.ctx.ids.new("direct")
        title = None
        profile = None
        with contextlib.suppress(Exception):
            asking = services.sessions.show(turn.session_id)
            title = asking.title
            profile = asking.permission_profile
        source: dict[str, Any] = {"session_id": turn.session_id}
        if title:
            source["title"] = title
        if profile in PROFILES:
            # Her permissions go with her: the computer's conversation takes them.
            source["permission_profile"] = profile
        here = self._here()
        if here is not None:
            source["environment"] = here
        payload: dict[str, Any] = {
            "run_id": run_id,
            "environment": {"id": target["id"], "name": target["name"]},
            "tool": tool,
            "arguments": arguments,
            "from": source,
        }
        owner_message = (getattr(turn, "owner_text", "") or "").strip()[:OWNER_MESSAGE_MAX]
        if owner_message:
            payload["owner_message"] = owner_message
        if turn.via:
            payload["via"] = dict(turn.via)
        bound = SimpleNamespace(
            channel={"binding_id": ENVIRONMENT_BINDING, "capabilities": [DIRECT_TOOL]},
            operation_id=turn.operation_id or turn.turn_id,
            turn_id=turn.turn_id,
            session_id=turn.session_id,
            cancel_requested=turn.cancel_requested,
            done=turn.done,
        )
        result = self._turns.channels.call(
            bound, self._turns._activity_cb(turn), DIRECT_TOOL, payload, ctx, wait_s=WAIT_S
        )
        name = target["name"]
        if not result.ok:
            error = result.error
            if error is not None and error.code is ToolErrorCode.TIMEOUT:
                message = (
                    f"«{name}» did not answer within {WAIT_S // 60} minutes. What the tool did "
                    "there is not known: look before running it again."
                )
            else:
                message = f"On «{name}»: {error.message if error else 'it could not run'}"
            data = {"environment": name, "tool": tool}
            if isinstance(result.data, dict) and result.data.get("outcome"):
                data["outcome"] = result.data["outcome"]
            return ToolResult(
                ok=False,
                data=data,
                error=ToolErrorInfo(
                    error.code if error else ToolErrorCode.DEPENDENCY_ERROR, message
                ),
            )
        run = result.data if isinstance(result.data, dict) else {}
        images, artifacts = self._keep_images(ctx, run.get("images"), name)
        if run.get("external") and getattr(ctx, "turn_state", None) is not None:
            # What that computer's tool read from outside is outside content here too.
            ctx.turn_state.mark_external(f"{tool} on {name}", f"environment:{target['id']}")
        data = {"environment": name, "tool": tool, "output": str(run.get("observation") or "")}
        if "artifact://" in data["output"]:
            # A big output was saved there: its saved file is read there, not here.
            data["note"] = (
                f"The artifact:// paths in this output are files on «{name}», not here: read "
                "them there with environment.use (tool fs.read_lines or fs.search_text, path = "
                "that artifact:// path)."
            )
        if run.get("ok") is True:
            return ToolResult(
                ok=True,
                data=data,
                images=images,
                artifacts=artifacts,
                truncated=bool(run.get("truncated")),
            )
        error = run.get("error") if isinstance(run.get("error"), dict) else {}
        try:
            code = ToolErrorCode(str(error.get("code") or ""))
        except ValueError:
            code = ToolErrorCode.DEPENDENCY_ERROR
        return ToolResult(
            ok=False,
            data=data,
            error=ToolErrorInfo(code, f"On «{name}»: {error.get('message') or 'it failed'}"),
            images=images,
            artifacts=artifacts,
        )

    def _keep_images(self, ctx: Any, raw: Any, name: str) -> tuple[tuple, tuple]:
        """The images a result brought, kept here so the model sees them."""
        from rinari.models.images import ImageReference
        from rinari.tools.definition import ArtifactRef

        images: list[Any] = []
        artifacts: list[Any] = []
        for index, item in enumerate(raw if isinstance(raw, list) else []):
            if len(images) >= MAX_IMAGES or not isinstance(item, dict):
                break
            try:
                data = base64.b64decode(str(item.get("data") or ""), validate=True)
            except (binascii.Error, ValueError):
                continue
            if not data or len(data) > MAX_IMAGE_BYTES:
                continue
            mime = item.get("mime") if item.get("mime") in ("image/jpeg", "image/png") else None
            if mime is None:
                continue
            digest = hashlib.sha256(data).hexdigest()
            label = "".join(c if c.isalnum() else "-" for c in name.casefold()).strip("-")
            file_name = (
                f"{label or 'computer'}-{index + 1}.{'png' if mime == 'image/png' else 'jpg'}"
            )
            try:
                uri, path = self._store(ctx, data, digest, file_name)
            except Exception:
                logger.exception("environment.use: an image could not be kept")
                continue
            images.append(ImageReference(uri, path, digest, mime))
            artifacts.append(ArtifactRef(uri, path.name, "image"))
        return tuple(images), tuple(artifacts)

    @staticmethod
    def _store(ctx: Any, data: bytes, digest: str, name: str) -> tuple[str, Path]:
        store = getattr(ctx, "artifact_store", None)
        if store is None:
            folder = Path(getattr(ctx, "artifact_root", None) or tempfile.gettempdir())
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / name
            path.write_bytes(data)
            return f"file://{path}", path
        from rinari.artifacts.transfer import import_file

        with tempfile.TemporaryDirectory(prefix="rinari-direct-") as scratch:
            draft = Path(scratch) / name
            draft.write_bytes(data)
            record = import_file(
                store,
                ctx.session_id,
                draft,
                expected_hash=digest,
                cancellation=getattr(ctx, "cancellation", None),
                provenance=f"environment.use:{name}",
            )
        return record.uri(), store._storage_path(record.storage_path)

    def _here(self) -> dict[str, str] | None:
        with contextlib.suppress(Exception):
            here = self.here() if callable(self.here) else None
            if isinstance(here, dict) and here.get("id"):
                return {"id": str(here["id"]), "name": str(here.get("name") or "")}
        return None

    # -- doing (the computer's Engine) ------------------------------------------

    def run(self, params: dict[str, Any]) -> dict[str, Any]:
        """`environment.tool.run`: run one tool here for Presencia on a server.

        Returns at once; the result is `environment.tool.finished`."""
        run_id = _ident(params.get("run_id"), "run_id")
        if not (callable(self.allowed) and self.allowed()):
            raise EngineProtocolError(
                INVALID_PARAMS,
                "This computer does not let Rinari use it from a server: the owner turns it "
                "on in its Settings.",
            )
        source = params.get("from")
        if not isinstance(source, dict):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'from' must be {environment, session_id, title?}."
            )
        environment = _environment_ref(source.get("environment"), "from.environment")
        source_session = _ident(source.get("session_id"), "from.session_id")
        source_title = _text(source.get("title"), "from.title", 200)
        # An older server or Gateway does not send it: the conversation keeps its own.
        source_profile = source.get("permission_profile")
        if source_profile not in PROFILES:
            source_profile = None
        tool = _text(params.get("tool"), "tool", 128, required=True) or ""
        if tool.split(".")[0] not in FAMILIES:
            raise EngineProtocolError(INVALID_PARAMS, f"Tool {tool!r} is not run from outside.")
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'arguments' must be an object.")
        owner_message = _text(params.get("owner_message"), "owner_message", OWNER_MESSAGE_MAX)
        from rinari.engine_protocol.environments import parse_via

        via = parse_via(params.get("via"))
        with self._lock:
            if run_id in self._runs:
                return {"run": {"run_id": run_id, "session_id": self._runs[run_id].session_id}}
            session_id = self._conversation(
                environment, source_session, source_title, source_profile
            )
        origin: dict[str, Any] = {
            "kind": ORIGIN_KIND,
            "direct": {"run_id": run_id, "tool": tool, "arguments": arguments},
            "environment": environment,
            "session_id": source_session,
            "request": tool,
        }
        if owner_message:
            origin["owner_message"] = owner_message
        if via is not None:
            origin["via"] = via
        message = (
            f"[Rinari, from «{environment['name']}», uses {tool} on this computer: the owner "
            "lets her use it directly in Settings.]"
        )
        try:
            self._turns.start_turn(
                session_id,
                message,
                display_message=tool,
                origin=origin,
                memory_origin="automation",
                via=via,
            )
        except EngineProtocolError as exc:
            from rinari.engine_protocol import errors

            if exc.code != errors.TURN_RUNNING:
                raise
            # Another use runs here: this one goes right after it.
            self._turns.queue_add(
                session_id,
                message,
                origin=origin,
                display_message=tool,
                memory_origin="automation",
            )
        return {"run": {"run_id": run_id, "session_id": session_id}}

    def cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        """`environment.tool.cancel`: nobody waits for that use any more (the turn
        that asked was stopped, or gave up). Running, it is stopped; waiting
        behind another, it never starts. Either way its end is said."""
        import collections

        run_id = _ident(params.get("run_id"), "run_id")
        turns = self._turns
        dropped: Any = None
        dropped_from = ""
        with turns._lock:
            running = next(
                (
                    active
                    for active in turns._turns.values()
                    if not active.done.is_set()
                    and (self.spec(active) or {}).get("run_id") == run_id
                ),
                None,
            )
            if running is None:
                for session_id, pending in list(turns._queue.items()):
                    for item in pending:
                        if ((item.origin or {}).get("direct") or {}).get("run_id") == run_id:
                            dropped, dropped_from = item, session_id
                            break
                    if dropped is not None:
                        kept = collections.deque(i for i in pending if i is not dropped)
                        if kept:
                            turns._queue[session_id] = kept
                        else:
                            turns._queue.pop(session_id, None)
                        break
        if running is not None:
            with contextlib.suppress(EngineProtocolError):
                turns.cancel_turn(running.session_id, running.turn_id)
            return {"cancelled": "running"}
        if dropped is not None:
            spec = (dropped.origin or {}).get("direct") or {}
            turns.emit_external(
                event(
                    FINISHED,
                    {
                        "run": {
                            "run_id": run_id,
                            "session_id": dropped_from,
                            "turn_id": None,
                            "tool": str(spec.get("tool") or ""),
                            "ok": False,
                            "observation": "",
                            "images": [],
                            "external": False,
                            "error": {
                                "code": "CANCELLED",
                                "message": "it was stopped there before it ran",
                            },
                        }
                    },
                )
            )
            turns.emit_external(
                event(
                    "session.queue.updated",
                    {"session_id": dropped_from, "pending": turns._pending_count(dropped_from)},
                )
            )
            return {"cancelled": "queued"}
        return {"cancelled": None}

    def _conversation(
        self,
        environment: dict[str, str],
        source_session: str,
        title: str | None,
        profile: str | None = None,
    ) -> str:
        """The conversation here of that asking conversation, made again if gone.

        With `profile`, it has the asking conversation's permission profile: a
        new one is born with it and a kept one follows when it changed there."""
        services = self._services
        repo = services.ctx.config_repo
        key = f"{environment['id']}:{source_session}"
        kept: dict[str, str] = {}
        with contextlib.suppress(Exception):
            stored = repo.get_json(CONVERSATIONS_KEY)
            kept = {str(k): str(v) for k, v in stored.items()} if isinstance(stored, dict) else {}
        existing = kept.get(key)
        if existing:
            with contextlib.suppress(Exception):
                record = services.sessions.show(existing)
                if record.state not in _CLOSED:
                    if profile is not None and record.permission_profile != profile:
                        self._follow_profile(record.id, profile)
                    return record.id
        cwd: Path = services.ctx.home / "workspaces" / services.ctx.ids.new("chat")
        cwd.mkdir(parents=True, exist_ok=True)
        record = services.sessions.new(
            cwd=cwd,
            title=title or None,
            forced_chat=True,
            default_mode="build",
            permission_profile=profile,
        )
        brief = {
            "environment_id": environment["id"],
            "environment_name": environment["name"],
            "session_id": source_session,
            "direct": True,
        }
        if title:
            brief["title"] = title
        services.ctx.session_repo.set_lineage(record.id, None, LINEAGE_ERRAND, brief)
        kept[key] = record.id
        while len(kept) > MAX_CONVERSATIONS:
            kept.pop(next(iter(kept)))
        with contextlib.suppress(Exception):
            from rinari.shared.clock import now_iso

            repo.set_json(CONVERSATIONS_KEY, kept, now_iso(services.ctx.clock))
        with contextlib.suppress(Exception):
            from rinari.engine_protocol.snapshots import session_to_dict

            # Announced with its lineage, so every window shows whose it is.
            self._turns.emit_external(
                event(
                    "session.created",
                    {"session": session_to_dict(services.sessions.show(record.id))},
                )
            )
        return record.id

    def _follow_profile(self, session_id: str, profile: str) -> None:
        """The asking conversation changed its profile: this one follows, and says so."""
        services = self._services
        with contextlib.suppress(Exception):
            record = services.sessions.set_permission(session_id, profile)
            from rinari.engine_protocol.snapshots import session_to_dict

            view = session_to_dict(record)
            self._turns.emit_external(
                event(
                    "session.permission.changed",
                    {
                        "session_id": record.id,
                        "permission_profile": view["permission_profile"],
                        "effective_permission_profile": view["effective_permission_profile"],
                    },
                )
            )

    @staticmethod
    def spec(turn: Any) -> dict[str, Any] | None:
        """The call a direct use's turn runs, from its origin (never from a model)."""
        origin = getattr(turn, "origin", None) or {}
        direct = origin.get("direct") if origin.get("kind") == ORIGIN_KIND else None
        if not isinstance(direct, dict) or not isinstance(direct.get("tool"), str):
            return None
        return direct

    def caller(self, turn: Any, main: Any) -> DirectCaller | None:
        """The model of a direct use's turn; None for any other turn."""
        spec = self.spec(turn)
        if spec is None:
            return None
        caller = DirectCaller(spec, main, turn.session_id)
        with self._lock:
            self._runs[str(spec.get("run_id") or "")] = caller
        return caller

    def hook(self, turn: Any) -> Any:
        """The loop's tool hook for a direct use's turn: what its call came to."""
        spec = self.spec(turn)
        if spec is None:
            return None
        run_id = str(spec.get("run_id") or "")

        def on_tool(phase: str, name: str, detail: Any) -> None:
            if phase != "end":
                return
            with self._lock:
                caller = self._runs.get(run_id)
            if caller is not None:
                caller.ended(detail)

        return on_tool

    def after_turn(self, turn: Any) -> None:
        """A direct use's turn ended here: hand back what came of it."""
        spec = self.spec(turn)
        if spec is None:
            return
        run_id = str(spec.get("run_id") or "")
        with self._lock:
            caller = self._runs.pop(run_id, None)
        try:
            run = self._result(turn, spec, caller)
            self._turns.emit_external(event(FINISHED, {"run": run}))
        except Exception:
            logger.exception("environment.use: the result could not be handed back")

    def _result(self, turn: Any, spec: dict[str, Any], caller: DirectCaller | None) -> dict:
        tool = str(spec.get("tool") or "")
        run: dict[str, Any] = {
            "run_id": str(spec.get("run_id") or ""),
            "session_id": turn.session_id,
            "turn_id": turn.turn_id,
            "tool": tool,
        }
        state = getattr(getattr(turn, "session", None), "context", None)
        turn_state = getattr(getattr(state, "tool_ctx", None), "turn_state", None)
        run["external"] = bool(getattr(turn_state, "external_content", False))
        terminal = (turn.terminal_event or "turn.completed").removeprefix("turn.")
        result = caller.result if caller is not None else None
        observation = caller.observation if caller is not None else None
        if result is None and observation is None:
            message = {
                "cancelled": "it was stopped there before it ran",
                "failed": "the turn that runs it failed there",
            }.get(terminal, "it did not run there")
            error = getattr(turn, "goal_error", ("", ""))
            if error and error[1]:
                message += f": {error[1]}"
            run.update(
                ok=False,
                observation="",
                images=[],
                error={
                    "code": "CANCELLED" if terminal == "cancelled" else "DEPENDENCY_ERROR",
                    "message": message,
                },
            )
            return run
        ok = bool(result.ok) if result is not None else False
        run["ok"] = ok
        run["observation"] = observation or ""
        run["truncated"] = bool(getattr(result, "truncated", False))
        run["images"] = _encoded(
            (caller.images if caller is not None and caller.images else ())
            or tuple(getattr(result, "images", ()) or ())
        )
        if not ok:
            error = getattr(result, "error", None)
            run["error"] = {
                "code": getattr(getattr(error, "code", None), "value", "DEPENDENCY_ERROR"),
                "message": str(getattr(error, "message", "") or "it failed"),
            }
        return run


def _encoded(images: tuple) -> list[dict[str, str]]:
    """The images of a result, as JPEG the asking computer can keep."""
    out: list[dict[str, str]] = []
    for image in images[:MAX_IMAGES]:
        with contextlib.suppress(Exception):
            out.append({"mime": "image/jpeg", "data": image.encoded()})
    return out


class DirectCaller:
    """The model of a direct use: it asks for that one call and hands back its result.

    The real model of the conversation (`main`) answers anything that is not
    the turn's own loop: a summary when the conversation grows, a title.
    """

    #: How many times the call is asked again when the loop did not run it.
    ATTEMPTS = 3

    def __init__(self, spec: dict[str, Any], main: Any, session_id: str) -> None:
        self._tool = str(spec.get("tool") or "")
        self._arguments = spec.get("arguments") if isinstance(spec.get("arguments"), dict) else {}
        self._run_id = str(spec.get("run_id") or "direct")
        if main is not None:
            # destination() follows `main` to the real model for summaries and the window.
            self.main = main
        self.model_id = getattr(main, "model_id", None)
        self.session_id = session_id
        self._ids: list[str] = []
        self.result: Any = None
        self.observation: str | None = None
        self.images: tuple = ()
        self._lock = threading.Lock()

    def capabilities(self) -> Any:
        from rinari.models.types import ProviderCapabilities

        main = getattr(self, "main", None)
        window = None
        with contextlib.suppress(Exception):
            window = main.capabilities().max_context_tokens if main is not None else None
        return ProviderCapabilities(
            streaming=False, tool_calls=True, max_context_tokens=window or 1_000_000
        )

    def ended(self, result: Any) -> None:
        if getattr(result, "tool_call_id", "") in self._ids:
            with self._lock:
                self.result = result

    def invoke(self, request: Any) -> Any:
        from rinari.models.types import ModelResponse, StopReason, ToolCall, Usage

        if not request.tools:
            main = getattr(self, "main", None)
            if main is None:
                raise RuntimeError("A direct use has no model here for this call.")
            return main.invoke(request)
        with self._lock:
            for message in request.messages:
                if message.role == "tool" and message.tool_call_id in self._ids:
                    self.observation = message.content or ""
                    self.images = tuple(message.images or ())
            if self.observation is not None or len(self._ids) >= self.ATTEMPTS:
                done = self.result is not None and bool(getattr(self.result, "ok", False))
                return ModelResponse(
                    content=("✓ " if done else "✗ ") + self._tool,
                    stop_reason=StopReason.END_TURN,
                    usage=Usage(input_tokens=0, output_tokens=0),
                )
            call_id = f"{self._run_id}-{len(self._ids) + 1}"
            self._ids.append(call_id)
        listed = {tool.name: tool for tool in request.tools}
        if self._tool in listed:
            call = ToolCall(id=call_id, name=self._tool, arguments=dict(self._arguments))
        else:
            from rinari.tools.exposure import DOOR_TOOL

            # Outside the list: the door carries it, as it would carry a model's call.
            call = ToolCall(
                id=call_id,
                name=DOOR_TOOL,
                arguments={
                    "name": self._tool,
                    "arguments": _door_arguments(listed.get(DOOR_TOOL), self._arguments),
                },
            )
        return ModelResponse(
            content="",
            tool_calls=(call,),
            stop_reason=StopReason.TOOL_CALLS,
            usage=Usage(input_tokens=0, output_tokens=0),
        )

    def invoke_stream(self, request: Any, on_delta: Any) -> Any:
        if not request.tools and getattr(self, "main", None) is not None:
            return self.main.invoke_stream(request, on_delta)
        response = self.invoke(request)
        if response.content:
            on_delta(response.content)
        return response


def _door_arguments(door: Any, arguments: dict[str, Any]) -> Any:
    """The tool's arguments as the door's schema takes them (an object, or JSON text)."""
    schema = getattr(door, "parameters", None) or {}
    kind = ((schema.get("properties") or {}).get("arguments") or {}).get("type")
    return json.dumps(arguments, ensure_ascii=False) if kind == "string" else dict(arguments)
