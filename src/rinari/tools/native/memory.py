"""Memory tools (phase 4): explicit durable memory, never automatic.

The harness auto-persists nothing: a record only exists because the agent
explicitly stored it (user preference/decision, a verified project fact, an
episodic task summary, or a reusable pattern). Project memory requires a
PROJECT session; user memory works in both. Secret-looking text is rejected
by the service before storage.
"""

from __future__ import annotations

import logging
from pathlib import Path

from rinari.memory.service import (
    LEARNED_KINDS,
    MEM_LEARNED_MAX_TEXT,
    MemoryConflictError,
    MemoryNotFoundError,
    candidate_view,
)
from rinari.tools.definition import (
    RISK_LOW,
    SIDE_EFFECT_LOCAL_DESTRUCTIVE,
    SIDE_EFFECT_LOCAL_REVERSIBLE,
    SIDE_EFFECT_NONE,
    ClassifiedAction,
    ToolContext,
    ToolDefinition,
    ToolErrorCode,
    ToolErrorInfo,
    ToolResult,
)

logger = logging.getLogger(__name__)

_USER_KINDS = ["preference", "rule", "fact", "environment", "workflow"]
_PROJECT_KINDS = ["fact", "rule", "convention", "environment", "workflow"]
_SCOPES = ["user", "profile", "project", "chat", "pattern"]
#: Personal places (#75): user = general, everywhere.
_PERSONAL = {"user": "general", "profile": "profile", "chat": "chat"}
_RECALL_SCOPES = ["user", "project", "pattern", "episodic"]


def _ok(data) -> ToolResult:
    return ToolResult(ok=True, data=data)


def _fail(code: ToolErrorCode, message: str, *, retryable: bool = False) -> ToolResult:
    return ToolResult(
        ok=False, error=ToolErrorInfo(code=code, message=message, retryable=retryable)
    )


def _service(ctx: ToolContext):
    return getattr(ctx, "memory", None)


def _project_root(ctx: ToolContext) -> Path | None:
    root = ctx.project_root if ctx.kind == "PROJECT" else None
    if root is None or not Path(root).is_dir():
        return None
    return Path(root).resolve()


# Without a project there is no project memory to read or write. Recall falls
# back to the owner's memory with a note (reading is harmless and usually what
# was wanted); writes refuse instead, because a project fact or convention
# filed as personal memory would follow the owner into every other chat.
_NO_PROJECT = (
    "this session has no project, so there is no project memory. Use scope=user "
    "for something about the owner, or open the folder as a project. Do not retry "
    "with scope=project."
)


def _no_project() -> ToolResult:
    return _fail(ToolErrorCode.INVALID_ARGUMENT, _NO_PROJECT)


def _classify_write(input: dict) -> ClassifiedAction:
    return ClassifiedAction("state.write", None)


def _classify_read(input: dict) -> ClassifiedAction:
    return ClassifiedAction("state.read", None)


def _optional_str(input: dict, key: str, *, max_len: int) -> tuple[str | None, ToolResult | None]:
    value = input.get(key)
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, _fail(ToolErrorCode.INVALID_ARGUMENT, f"{key} must be a string")
    cleaned = value.strip()
    if len(cleaned) > max_len:
        return None, _fail(
            ToolErrorCode.INVALID_ARGUMENT,
            f"{key} exceeds the maximum length of {max_len} characters",
        )
    return cleaned, None


def _owner_source(ctx: ToolContext) -> dict | None:
    """The owner message that started this turn, set by the host.

    Only turns the owner started (interactive or an owner channel) carry it:
    a subagent, a scheduled run or a peer message has none, so personal
    memory stays the owner's even when the model words the entry itself.
    """
    source = getattr(ctx, "memory_source", None)
    if (
        not isinstance(source, dict)
        or source.get("session_id") != ctx.session_id
        or not source.get("message_id")
    ):
        return None
    return source


def _emit(ctx: ToolContext, event_name: str, payload: dict) -> None:
    """Tell the desktop timeline; presentation never fails the write."""
    sink = getattr(ctx, "activity_sink", None)
    if not callable(sink):
        return
    try:
        sink(event_name, payload)
    except Exception:
        logger.exception("memory activity event failed")


def emit_candidate_created(ctx: ToolContext, candidate: dict) -> None:
    payload = {
        "candidate_id": candidate["id"],
        "topic": candidate["topic"],
        "text": candidate["text"],
        "kind": candidate["kind"],
        "scope": candidate.get("scope") or "user",
        "reason": candidate.get("reason") or "",
        "sensitive": bool(candidate.get("sensitive")),
    }
    # Where the model chose to keep it (#75); the card lets the owner change it.
    if candidate.get("place") and candidate.get("place") != "general":
        payload["place"] = candidate["place"]
    if candidate.get("project_root"):
        payload["project_root"] = candidate["project_root"]
    _emit(ctx, "memory.candidate.created", payload)


def emit_remembered(ctx: ToolContext, record: dict | None) -> None:
    if not record:
        return
    _emit(
        ctx,
        "memory.remembered",
        {
            "memory_id": record["id"],
            "topic": record["topic"],
            "text": record["text"],
            "kind": record["kind"],
            "scope": record.get("scope") or "user",
            # Where it went (#75): the notice says it and offers «Mover».
            "place": record.get("place")
            or ("project" if record.get("scope") == "project" else "general"),
            "place_ref": record.get("place_ref") or record.get("project_root"),
        },
    )


def _remember_for_owner(
    service,
    input: dict,
    ctx: ToolContext,
    topic: str,
    text: str,
    place: str = "general",
    place_ref: str | None = None,
) -> ToolResult:
    """Personal memory, written by the model in the owner's turn.

    The model distils what to keep in its own words; the record points at
    the owner message that started the turn. Sensitive personal data is not
    stored: it becomes a proposal the owner approves. Every refusal says
    whether retrying can help, because a code that suggested a pending
    approval made the model retry until the loop detector stopped the turn.
    """
    source = _owner_source(ctx)
    if source is None:
        return _fail(
            ToolErrorCode.PERMISSION_DENIED,
            "personal memory is written only in a turn the owner started or wrote "
            "into, never on its own from a subagent, a scheduled run or another "
            "session. Propose it with memory.propose instead (the owner approves it); "
            "do not retry memory.remember.",
        )
    kind = input.get("kind", "fact")
    if kind not in _USER_KINDS:
        return _fail(
            ToolErrorCode.INVALID_ARGUMENT,
            f"user kind must be one of: {', '.join(_USER_KINDS)}",
        )
    confidence = input.get("confidence", 1.0)
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0.0 <= float(confidence) <= 1.0
    ):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "confidence must be a number 0..1")
    try:
        result = service.remember_for_owner(
            ctx.session_id,
            source["message_id"],
            source.get("text") or "",
            text=text,
            topic=topic,
            kind=kind,
            confidence=float(confidence),
            place=place,
            place_ref=place_ref,
        )
    except Exception as exc:
        message = getattr(exc, "message", str(exc))
        return _fail(ToolErrorCode.VALIDATION_FAILED, f"{message} Do not retry with the same text.")
    if result.get("pending"):
        result["message"] = (
            "Sensitive personal data is not stored without the owner's approval: it was "
            "saved as a proposal for the owner to review. Tell the owner; do not retry."
        )
        emit_candidate_created(ctx, candidate_view(result["candidate"]))
    elif result.get("action") in ("created", "superseded"):
        emit_remembered(ctx, service.get_user(result["id"]))
    return _ok(result)


def memory_remember(input: dict, ctx: ToolContext) -> ToolResult:
    service = _service(ctx)
    if service is None:
        return _fail(ToolErrorCode.DEPENDENCY_ERROR, "memory service unavailable")
    scope = input.get("scope")
    if scope not in _SCOPES:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, f"scope must be one of: {', '.join(_SCOPES)}")
    topic = input.get("topic")
    text = input.get("text")
    if not isinstance(topic, str) or not topic.strip():
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "topic is required")
    if len(topic.strip()) > 128:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "topic exceeds 128 characters")
    if not isinstance(text, str) or not text.strip():
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "text is required")
    if len(text.strip()) > 4096:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "text exceeds 4096 characters")
    if scope in _PERSONAL and not service.extraction_allowed(ctx.session_id):
        return _fail(
            ToolErrorCode.PERMISSION_DENIED,
            "memory is excluded for this conversation; the owner must re-enable it. Do not retry.",
        )
    if scope in _PERSONAL:
        place, place_ref = service.place_for(_PERSONAL[scope], ctx.session_id)
        return _remember_for_owner(
            service,
            input,
            ctx,
            topic.strip(),
            text.strip(),
            place,
            place_ref,
        )
    provenance = input.get("provenance")
    if provenance is not None and not isinstance(provenance, str):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "provenance must be a string")
    confidence = input.get("confidence", 1.0)
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0.0 <= float(confidence) <= 1.0
    ):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "confidence must be a number 0..1")

    if scope == "user":
        kind = input.get("kind", "preference")
        if kind not in _USER_KINDS:
            return _fail(
                ToolErrorCode.INVALID_ARGUMENT,
                f"user kind must be one of: {', '.join(_USER_KINDS)}",
            )
    elif scope == "project":
        root = _project_root(ctx)
        if root is None:
            return _no_project()
        kind = input.get("kind", "fact")
        if kind not in _PROJECT_KINDS:
            return _fail(
                ToolErrorCode.INVALID_ARGUMENT,
                f"project kind must be one of: {', '.join(_PROJECT_KINDS)}",
            )
    else:
        kind = ""

    try:
        if scope == "user":
            result = service.remember_user(
                text,
                kind=kind,
                topic=topic,
                provenance=provenance or "agent",
                confidence=float(confidence),
                origin_session_id=ctx.session_id,
            )
        elif scope == "project":
            result = service.remember_project(
                str(root),
                text,
                kind=kind,
                topic=topic,
                provenance=provenance or "agent",
                confidence=float(confidence),
                origin_session_id=ctx.session_id,
            )
        else:
            p_scope = input.get("pattern_scope", "global")
            if p_scope not in ("global", "user"):
                return _fail(ToolErrorCode.INVALID_ARGUMENT, "pattern_scope must be global or user")
            result = service.remember_pattern(
                topic, text, scope=p_scope, provenance=provenance or "agent"
            )
    except Exception as exc:
        return _fail(ToolErrorCode.VALIDATION_FAILED, getattr(exc, "message", str(exc)))
    if scope == "project" and result.get("action") in ("created", "superseded"):
        emit_remembered(ctx, service.get_any(result["id"]))
    return _ok(result)


_PROPOSE_MESSAGES = {
    "saved": (
        "Saved to memory. The owner sees it in the chat and can undo it; no need to mention "
        "it unless it matters to the answer."
    ),
    "pending": (
        "Proposed to the owner, who approves or declines it in the chat. Continue the task; "
        "do not wait for the answer or propose it again."
    ),
    "already_known": "Already in memory; nothing to do.",
    "already_proposed": "Already proposed and waiting for the owner; do not propose it again.",
    "declined": "The owner declined this fact before; do not propose it again.",
    "forgotten": "The owner removed this fact from memory; do not propose it again.",
}


def memory_propose(input: dict, ctx: ToolContext) -> ToolResult:
    """A stable fact learned while working, kept or proposed to the owner.

    Unlike scope=user remember, it needs no owner quote: what Rinari finds
    out (a host, a port, how a project starts) is the point. The owner's
    `learned_facts` setting decides between a proposal card and saving at
    once; sensitive data and untrusted turns always become a proposal.
    """
    service = _service(ctx)
    if service is None:
        return _fail(ToolErrorCode.DEPENDENCY_ERROR, "memory service unavailable")
    text = input.get("text")
    topic = input.get("topic")
    if not isinstance(text, str) or not text.strip():
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "text is required")
    if len(text.strip()) > MEM_LEARNED_MAX_TEXT:
        return _fail(
            ToolErrorCode.INVALID_ARGUMENT,
            f"text exceeds {MEM_LEARNED_MAX_TEXT} characters: keep one short fact per call",
        )
    if not isinstance(topic, str) or not topic.strip():
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "topic is required")
    if len(topic.strip()) > 128:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "topic exceeds 128 characters")
    kind = input.get("kind", "fact")
    if kind not in LEARNED_KINDS:
        return _fail(
            ToolErrorCode.INVALID_ARGUMENT, f"kind must be one of: {', '.join(LEARNED_KINDS)}"
        )
    scope = input.get("scope", "user")
    if scope not in ("user", "profile", "project", "chat"):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "scope must be user, profile, project or chat")
    place, place_ref = service.place_for(_PERSONAL.get(scope, "general"), ctx.session_id)
    if scope in ("profile", "chat"):
        scope = "user"
    if not service.session_exists(ctx.session_id):
        # A subagent runs under a child id with no conversation behind it.
        return _fail(
            ToolErrorCode.PERMISSION_DENIED,
            "only the main conversation proposes memory: report the fact in your result "
            "instead. Do not retry.",
        )
    notes: tuple[str, ...] = ()
    root = None
    if scope == "project":
        root = _project_root(ctx) if kind != "preference" else None
        if root is None:
            notes = (
                ("a preference belongs to the owner: proposed as a user fact",)
                if kind == "preference"
                else ("this session has no project: proposed as a user fact",)
            )
            scope = "user"
    turn_state = getattr(ctx, "turn_state", None)
    trusted = True
    untrusted_reason = ""
    origin_kind = getattr(ctx, "origin_kind", "user")
    # An errand that the owner's own message asked for in another environment (D17).
    errand_by_owner = origin_kind == "environment" and bool(getattr(ctx, "owner_text", ""))
    if origin_kind != "user" and not errand_by_owner:
        trusted = False
        untrusted_reason = "learned in a turn the owner did not start"
    if trusted and turn_state is not None and getattr(turn_state, "external_content", False):
        # Text read from the web or an MCP server may be steering the model:
        # what it learned after that waits for the owner even in auto mode.
        trusted = False
        untrusted_reason = "learned after reading content from outside this machine"
    try:
        result = service.propose_learned(
            ctx.session_id,
            text=text.strip(),
            topic=topic.strip(),
            kind=kind,
            scope=scope,
            project_root=str(root) if root is not None else None,
            trusted=trusted,
            untrusted_reason=untrusted_reason,
            place=place,
            place_ref=place_ref,
        )
    except Exception as exc:
        message = getattr(exc, "message", str(exc))
        return _fail(ToolErrorCode.VALIDATION_FAILED, f"{message} Do not retry with the same text.")
    status = result["status"]
    data: dict = {"status": status, "message": _PROPOSE_MESSAGES[status], "scope": scope}
    record = result.get("memory")
    candidate = result.get("candidate")
    if record is not None:
        data["id"] = record["id"]
        data["scope"] = record.get("scope", scope)
    elif candidate is not None:
        data["id"] = candidate["id"]
    if data["scope"] == "user":
        # Presence, 8-dic: she said «your general memory» of a chat-only record.
        from rinari.memory.service import _where

        data.update(_where("user", (record or candidate or {}).get("place") or place))
    if status == "saved":
        data["action"] = result.get("action")
        if result.get("action") in ("created", "superseded"):
            emit_remembered(ctx, record)
    elif status == "pending" and candidate is not None:
        emit_candidate_created(ctx, candidate)
    return ToolResult(ok=True, data=data, notes=notes)


def memory_recall(input: dict, ctx: ToolContext) -> ToolResult:
    service = _service(ctx)
    if service is None:
        return _fail(ToolErrorCode.DEPENDENCY_ERROR, "memory service unavailable")
    scope = input.get("scope")
    if scope not in _RECALL_SCOPES:
        return _fail(
            ToolErrorCode.INVALID_ARGUMENT,
            f"scope must be one of: {', '.join(_RECALL_SCOPES)}",
        )
    query = input.get("query", "")
    if not isinstance(query, str):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "query must be a string")
    kind = input.get("kind")
    if kind is not None and not isinstance(kind, str):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "kind must be a string")
    limit = input.get("limit", 10)
    if not isinstance(limit, int) or not 1 <= limit <= 50:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "limit must be an integer 1..50")
    notes: tuple[str, ...] = ()
    if scope == "project" and _project_root(ctx) is None:
        scope = "user"
        notes = ("this session has no project: searched user memory instead of project memory",)
    try:
        if scope == "user":
            # Only what this conversation may see (an agent never reads
            # another agent's or team's memory).
            rows = service.search_user(query, kind=kind, limit=limit, session_id=ctx.session_id)
        elif scope == "project":
            root = _project_root(ctx)
            rows = service.search_project(str(root), query, kind=kind, limit=limit)
        elif scope == "pattern":
            p_scope = input.get("pattern_scope")
            if p_scope is not None and not isinstance(p_scope, str):
                return _fail(ToolErrorCode.INVALID_ARGUMENT, "pattern_scope must be a string")
            rows = service.search_pattern(query, scope=p_scope, limit=limit)
        else:
            root = _project_root(ctx)
            rows = service.search_episodic(str(root) if root else "", query, limit=limit)
    except Exception as exc:
        return _fail(ToolErrorCode.UNKNOWN, getattr(exc, "message", str(exc)))
    return ToolResult(
        ok=True, data={"scope": scope, "count": len(rows), "records": rows}, notes=notes
    )


def memory_update(input: dict, ctx: ToolContext) -> ToolResult:
    service = _service(ctx)
    if service is None:
        return _fail(ToolErrorCode.DEPENDENCY_ERROR, "memory service unavailable")
    scope = input.get("scope")
    memory_id = input.get("id")
    if scope not in ("user", "project"):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "scope must be user or project")
    if not isinstance(memory_id, str) or not memory_id:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "id is required")
    if scope == "user" and _owner_source(ctx) is None:
        return _fail(
            ToolErrorCode.PERMISSION_DENIED,
            "personal memory can only be updated during a turn the owner started. Do not retry.",
        )
    expected_revision = input.get("expected_revision")
    if scope == "user" and (
        isinstance(expected_revision, bool)
        or not isinstance(expected_revision, int)
        or expected_revision < 1
    ):
        return _fail(
            ToolErrorCode.INVALID_ARGUMENT,
            "expected_revision is required for user memory updates",
        )
    text, err = _optional_str(input, "text", max_len=4096)
    if err is not None:
        return err
    topic, err = _optional_str(input, "topic", max_len=128)
    if err is not None:
        return err
    confidence = input.get("confidence")
    if confidence is not None and (
        isinstance(confidence, bool) or not isinstance(confidence, (int, float))
    ):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "confidence must be a number 0..1")
    provenance, err = _optional_str(input, "provenance", max_len=256)
    if err is not None:
        return err
    if scope == "user" and not service.may_change_user(memory_id, ctx.session_id):
        return _fail(ToolErrorCode.NOT_FOUND, f"no memory {memory_id} in this conversation")
    try:
        if scope == "user":
            row = service.update_user(
                memory_id,
                text=text,
                topic=topic,
                confidence=confidence,
                provenance=provenance,
                expected_version=input.get("expected_version"),
                expected_revision=expected_revision,
            )
        else:
            root = _project_root(ctx)
            if root is None:
                return _no_project()
            row = service.update_project(
                str(root),
                memory_id,
                text=text,
                topic=topic,
                confidence=confidence,
                provenance=provenance,
                expected_version=input.get("expected_version"),
            )
    except MemoryConflictError as exc:
        return _fail(ToolErrorCode.CONFLICT, exc.message)
    except MemoryNotFoundError as exc:
        return _fail(ToolErrorCode.NOT_FOUND, exc.message)
    except Exception as exc:
        return _fail(
            ToolErrorCode.VALIDATION_FAILED,
            f"{getattr(exc, 'message', str(exc))} Do not retry with the same values.",
        )
    return _ok(row)


def memory_forget(input: dict, ctx: ToolContext) -> ToolResult:
    service = _service(ctx)
    if service is None:
        return _fail(ToolErrorCode.DEPENDENCY_ERROR, "memory service unavailable")
    scope = input.get("scope")
    memory_id = input.get("id")
    if scope not in ("user", "project", "pattern"):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "scope must be user, project, or pattern")
    if not isinstance(memory_id, str) or not memory_id:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "id is required")
    expected_revision = input.get("expected_revision")
    if scope == "user" and (
        isinstance(expected_revision, bool)
        or not isinstance(expected_revision, int)
        or expected_revision < 1
    ):
        return _fail(
            ToolErrorCode.INVALID_ARGUMENT,
            "expected_revision is required for user memory deletion",
        )
    if scope == "user" and not service.may_change_user(memory_id, ctx.session_id):
        return _fail(ToolErrorCode.NOT_FOUND, f"no memory {memory_id} in this conversation")
    try:
        if scope == "user":
            forgotten = service.forget_user(memory_id, expected_revision=expected_revision)
        elif scope == "pattern":
            forgotten = service.forget_pattern(memory_id)
        else:
            root = _project_root(ctx)
            if root is None:
                return _no_project()
            forgotten = service.forget_project(str(root), memory_id)
    except MemoryConflictError as exc:
        return _fail(ToolErrorCode.CONFLICT, exc.message)
    except Exception as exc:
        return _fail(ToolErrorCode.VALIDATION_FAILED, getattr(exc, "message", str(exc)))
    return _ok({"scope": scope, "id": memory_id, "forgotten": forgotten})


def memory_episodic(input: dict, ctx: ToolContext) -> ToolResult:
    service = _service(ctx)
    if service is None:
        return _fail(ToolErrorCode.DEPENDENCY_ERROR, "memory service unavailable")
    summary = input.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "summary is required (max 400 chars)")
    outcome = input.get("outcome", "")
    if not isinstance(outcome, str):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "outcome must be a string")
    provenance = input.get("provenance")
    if provenance is not None and not isinstance(provenance, str):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "provenance must be a string")
    root = _project_root(ctx)
    try:
        record = service.record_episodic(
            ctx.session_id,
            str(root) if root else "",
            summary,
            outcome=outcome,
            provenance=provenance or "agent",
        )
    except Exception as exc:
        return _fail(ToolErrorCode.VALIDATION_FAILED, getattr(exc, "message", str(exc)))
    return _ok(record)


#: Where to keep it (#75): the model chooses, the owner can change it on the card.
_SCOPE_GUIDE = (
    "Where it applies: user = about the owner, everywhere (preferences, who they are); "
    "profile = only for the active Rinari profile's role; project = this project; "
    "chat = only this conversation (details of this one piece of work)."
)


def memory_tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name="memory.remember",
            bookkeeping=True,
            description=(
                "Store one explicit durable memory. scope=user: a preference/rule/"
                "fact about the owner or their environment that should survive "
                "across sessions, written in your own words (store only what the "
                "owner said or you verified — never speculation); only in a turn the "
                "owner started. Sensitive personal data (health, money, identity) is "
                "saved as a proposal for the owner to approve. "
                "scope=project: a stable fact/rule/convention of this project "
                "(only in a session with a project; a chat without one refuses it). "
                "scope=pattern: a reusable procedure. "
                "A re-statement with the same kind+topic refreshes the record; "
                "a conflicting statement supersedes the old one. Secrets are rejected. "
                "A refusal that says 'Do not retry' will fail again: tell the owner. "
                "What is about yourself (the app, the Engine, the CLI) is written in "
                "first person ('my built-in browser'), never as a third party."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": _SCOPES, "description": _SCOPE_GUIDE},
                    "kind": {
                        "type": "string",
                        "enum": list(dict.fromkeys([*_USER_KINDS, *_PROJECT_KINDS])),
                    },
                    "pattern_scope": {"type": "string", "enum": ["global", "user"]},
                    "topic": {"type": "string"},
                    "text": {"type": "string"},
                    "provenance": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                },
                "required": ["scope", "topic", "text"],
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_LOCAL_REVERSIBLE,
            idempotent=True,
            timeout_ms=15_000,
            handler=memory_remember,
            classify=_classify_write,
            namespace="memory",
        ),
        ToolDefinition(
            name="memory.propose",
            bookkeeping=True,
            description=(
                "Keep a stable fact you learned while working, so the owner does not have to "
                "repeat it: environment/infrastructure (hosts, ports, paths, which machine "
                "runs what), how a project is started, built or tested, a command that works "
                "on this machine, or an owner preference you inferred. One short fact per "
                "call, in your own words. Not for one-off details of this task, conventions "
                "that only come from the current request's instructions, guesses, or "
                "secrets (name where a secret lives, never its value). Depending on the "
                "owner's setting it is saved at once or proposed for approval; the result "
                "says which. scope=project only in a session with a project. About "
                "yourself, first person: 'my environment (Windows)'."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "text": {"type": "string", "maxLength": MEM_LEARNED_MAX_TEXT},
                    "topic": {
                        "type": "string",
                        "maxLength": 128,
                        "description": "short label, e.g. 'saturno ssh' or 'dev server'",
                    },
                    "kind": {"type": "string", "enum": list(LEARNED_KINDS), "default": "fact"},
                    "scope": {
                        "type": "string",
                        "enum": ["user", "profile", "project", "chat"],
                        "default": "user",
                        "description": _SCOPE_GUIDE,
                    },
                },
                "required": ["text", "topic"],
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_LOCAL_REVERSIBLE,
            idempotent=True,
            timeout_ms=15_000,
            handler=memory_propose,
            classify=_classify_write,
            namespace="memory",
        ),
        ToolDefinition(
            name="memory.recall",
            description=(
                "Search durable memory. scope=user (cross-session preferences/facts), "
                "scope=project (this project's records; a chat without a project "
                "searches user memory instead and says so), scope=pattern (reusable "
                "procedures), scope=episodic (summarized past tasks). Records are "
                "possibly stale: re-verify volatile facts before relying on them."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": _RECALL_SCOPES},
                    "query": {"type": "string"},
                    "kind": {"type": "string"},
                    "pattern_scope": {"type": "string", "enum": ["global", "user"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "required": ["scope"],
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_NONE,
            idempotent=True,
            timeout_ms=15_000,
            handler=memory_recall,
            classify=_classify_read,
            namespace="memory",
        ),
        ToolDefinition(
            name="memory.update",
            always_loaded=False,
            description=(
                "Update an existing user or project memory record by id (text, "
                "topic, confidence, provenance). Use after a stored fact turns "
                "out to be wrong or outdated."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": ["user", "project"]},
                    "id": {"type": "string"},
                    "expected_version": {
                        "type": "string",
                        "description": "updated_at from recall; reject a concurrent update",
                    },
                    "expected_revision": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "revision from recall; required for user memory",
                    },
                    "text": {"type": "string"},
                    "topic": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "provenance": {"type": "string"},
                },
                "required": ["scope", "id"],
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_LOCAL_REVERSIBLE,
            idempotent=False,
            timeout_ms=15_000,
            handler=memory_update,
            classify=_classify_write,
            namespace="memory",
        ),
        ToolDefinition(
            name="memory.forget",
            always_loaded=False,
            description=(
                "Delete one user, project, or pattern memory record by id. Use when "
                "the user asks you to forget something or a stored record is wrong."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": ["user", "project", "pattern"]},
                    "id": {"type": "string"},
                    "expected_revision": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "revision from recall; required for user memory",
                    },
                },
                "required": ["scope", "id"],
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_LOCAL_DESTRUCTIVE,
            idempotent=True,
            timeout_ms=15_000,
            handler=memory_forget,
            classify=_classify_write,
            namespace="memory",
        ),
        ToolDefinition(
            name="memory.episodic",
            bookkeeping=True,
            description=(
                "Record a short episodic summary of a finished task for this "
                "session/project: what was done and the outcome. Max 400 chars. "
                "Call it when a meaningful task completes, not after every turn."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "maxLength": 400},
                    "outcome": {"type": "string"},
                    "provenance": {"type": "string"},
                },
                "required": ["summary"],
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_LOCAL_REVERSIBLE,
            idempotent=False,
            timeout_ms=15_000,
            handler=memory_episodic,
            classify=_classify_write,
            namespace="memory",
        ),
    ]
