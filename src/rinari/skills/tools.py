"""Model-facing skill tools (phase 6).

The catalog (summaries) is always in the system prompt; these tools let the
model inspect one skill fully (lazy load) and pin/unpin skills on the
session. Activation is session state + an event trace — it never changes
policy: a skill requesting tools still needs the normal approvals
(harness.md 51).
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from pathlib import Path

from rinari.search_score import IN_ENGLISH
from rinari.skills.manifest import SkillError
from rinari.skills.service import quotes_owner

#: Turn commands that are the owner asking for a skill change: `/learn`,
#: `/lesson` (save what a turn taught) and `/merge-skills`.
OWNER_COMMANDS = frozenset({"learn", "lesson", "merge-skills"})


@dataclass
class SkillToolHost:
    service: object
    project: object | None = None
    #: The other environments the host declares (E6a), for the hint when a
    #: skill cannot run here: `() -> [{id, name, online}]`.
    environments: object | None = None

    def _session_id(self, ctx) -> str:
        return getattr(ctx, "session_id", "") or ""


def _door_calls(ctx, names) -> str:
    """The exact tool.call of each named tool outside the conversation's list."""
    exposure = getattr(ctx, "exposure", None)
    registry = getattr(exposure, "registry", None)
    if exposure is None or registry is None or registry.get("tool.call") is None:
        return ""
    from rinari.mcp.versions import shown
    from rinari.tools.door import door_text

    tools = [
        registry.get(name)
        for name in dict.fromkeys(names or ())
        if registry.get(name) is not None and not exposure.in_list(name, registry)
    ]
    for tool in tools:
        shown(ctx, tool)
    return door_text(tools) if tools else ""


def _requirements_view(manifest) -> dict:
    """What a skill declares it needs and whether this machine has it (E7a)."""
    from rinari.skills.requirements import check

    here = check(manifest.metadata, manifest.compatibility)
    view: dict = {"available": here["available"]}
    if here["missing"]:
        view["missing"] = here["missing"]
    if manifest.compatibility:
        view["compatibility"] = manifest.compatibility
    return view


def _elsewhere_hint(host: SkillToolHost) -> str:
    """Level 3 of section 7: another environment may have it; ask there."""
    listed = []
    with contextlib.suppress(Exception):
        listed = list(host.environments() or []) if callable(host.environments) else []
    online = [str(item.get("name")) for item in listed if item.get("online") and item.get("name")]
    if not online:
        return ""
    return (
        " The owner's other environments online: "
        + ", ".join(online)
        + ". If one of them has what is missing, ask that step there with environment.errand."
    )


def skill_tools(host: SkillToolHost):
    from rinari.tools.definition import (
        ClassifiedAction,
        ToolDefinition,
        ToolErrorCode,
        ToolErrorInfo,
        ToolResult,
    )

    service = host.service

    def _project():
        return host.project

    def _sid(ctx) -> str:
        return getattr(ctx, "session_id", "") or ""

    def _announce(ctx, result: dict) -> None:
        """`skill.proposed` on the turn: the chat shows it as a card.

        Presentation only: a failing sink never fails the save.
        """
        sink = getattr(ctx, "activity_sink", None)
        if not callable(sink):
            return
        try:
            description = ""
            with contextlib.suppress(Exception):
                pending = {p["name"]: p for p in service.learning.pending()}
                if result["name"] in pending:
                    description = pending[result["name"]]["description"]
                else:
                    description = service.get(result["name"], _project()).description
            sink(
                "skill.proposed",
                {
                    "name": result["name"],
                    "status": result["status"],
                    "version": result.get("version"),
                    "previous_version": result.get("previous_version"),
                    "update": bool(result.get("update")),
                    "description": description,
                    "similar_to": result.get("similar_to") or [],
                    "replaces": result.get("replaces") or [],
                    "review": result.get("review"),
                    "pending_reason": result.get("pending_reason"),
                },
            )
        except Exception:  # presentation never fails a write
            return

    def list_(arguments, ctx):
        query = str((arguments or {}).get("query") or "").strip()
        rows = service.search(query, _project()) if query else service.summaries(_project())
        # A sub-agent has the ones it activated for its own run, not its parent's.
        pins = getattr(ctx, "skill_pins", None)
        active = service.active_names(_sid(ctx)) if pins is None else frozenset(pins)
        rows = [{**row, "active": row["name"] in active} for row in rows]
        data: dict[str, object] = {"skills": rows}
        if query and not rows:
            data["note"] = f"No skill matched. {IN_ENGLISH}"
        return ToolResult(ok=True, data=data, origin="skills")

    def show(arguments, ctx):
        name = str((arguments or {}).get("name") or "")
        if not name:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(ToolErrorCode.INVALID_ARGUMENT, "name required"),
                origin="skills",
            )
        try:
            m = service.get(name, _project())
        except SkillError as exc:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(ToolErrorCode.NOT_FOUND, exc.message),
                origin="skills",
            )
        return ToolResult(
            ok=True,
            data={
                "name": m.name,
                "description": m.description,
                "version": m.version,
                "source": m.source,
                "risk": m.risk,
                "triggers": list(m.triggers),
                "required_tools": list(m.required_tools),
                "optional_tools": list(m.optional_tools),
                "format": m.format,
                "folder": str(Path(m.path).parent),
                **_requirements_view(m),
                "body": service.prompt_body(name, _project()),
                "references": service.references(name, _project()),
            },
            origin="skills",
        )

    def read_reference(arguments, ctx):
        args = arguments or {}
        name = str(args.get("name") or "")
        if not name or not args.get("path"):
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(ToolErrorCode.INVALID_ARGUMENT, "name and path required"),
                origin="skills",
            )
        try:
            data = service.read_reference(
                name,
                str(args["path"]),
                _project(),
                offset=args.get("offset") or 0,
                limit=args.get("limit") or 400,
            )
        except SkillError as exc:
            code = (
                ToolErrorCode.NOT_FOUND
                if exc.code == "SKILL_NOT_FOUND"
                else ToolErrorCode.INVALID_ARGUMENT
            )
            return ToolResult(ok=False, error=ToolErrorInfo(code, exc.message), origin="skills")
        return ToolResult(ok=True, data=data, origin="skills")

    def activate(arguments, ctx):
        name = str((arguments or {}).get("name") or "")
        if not name:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(ToolErrorCode.INVALID_ARGUMENT, "name required"),
                origin="skills",
            )
        sid = _sid(ctx)
        if not sid:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(ToolErrorCode.UNKNOWN, "no session context"),
                origin="skills",
            )
        # A sub-agent has no session record: what it activates is its own,
        # for its run (AgentContext.active_skills reads these pins).
        pins = getattr(ctx, "skill_pins", None)
        try:
            if pins is None:
                m = service.activate(name, sid, _project())
            else:
                m = service.activatable(name, _project())
        except SkillError as exc:
            if exc.code == "SKILL_UNAVAILABLE":
                return ToolResult(
                    ok=False,
                    error=ToolErrorInfo(
                        ToolErrorCode.DEPENDENCY_ERROR, exc.message + _elsewhere_hint(host)
                    ),
                    origin="skills",
                )
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(
                    ToolErrorCode.NOT_FOUND
                    if exc.code == "SKILL_NOT_FOUND"
                    else ToolErrorCode.UNKNOWN,
                    exc.message,
                ),
                origin="skills",
            )
        # The tool list never changes (F42): the skill's tools outside it come
        # back here with their exact tool.call, in a text that is the same
        # every time; a policy decision still applies to each when it runs.
        through_door = _door_calls(ctx, m.required_tools)
        # skills.deactivate is on demand (tool review 2026-12, B5).
        from rinari.tools.follow_ups import AFTER_SKILLS_ACTIVATE, follow_ups

        then = follow_ups(ctx, AFTER_SKILLS_ACTIVATE)
        # The procedure comes back in this result, so it enters the
        # conversation where it was activated (F43, like Claude Code): the
        # system prompt and the skill catalog stay the same, and so does the
        # provider's cached prefix.
        try:
            procedure = service.load(m.name, _project())
        except SkillError:
            procedure = ""
        if pins is not None:
            pins[m.name] = (m.version, procedure)
        return ToolResult(
            ok=True,
            data={
                "name": m.name,
                "version": m.version,
                "active": True,
                "procedure": procedure,
                **({"tools_through_door": through_door} if through_door else {}),
                **({"follow_up_tools": then} if then else {}),
                "note": "This is the skill's procedure: follow it from here on.",
            },
            origin="skills",
        )

    def deactivate(arguments, ctx):
        name = str((arguments or {}).get("name") or "")
        sid = _sid(ctx)
        if not name or not sid:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(ToolErrorCode.INVALID_ARGUMENT, "name required"),
                origin="skills",
            )
        pins = getattr(ctx, "skill_pins", None)
        try:
            if pins is None:
                removed = service.deactivate(name, sid, _project())
            else:
                removed = pins.pop(name, None) is not None
        except SkillError as exc:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(ToolErrorCode.UNKNOWN, exc.message),
                origin="skills",
            )
        return ToolResult(
            ok=True,
            data={"name": name, "active": False, "removed": removed},
            origin="skills",
        )

    def propose(arguments, ctx):
        return author(arguments, ctx, save=True)

    def validate_draft(arguments, ctx):
        return author(arguments, ctx, save=False)

    def author(arguments, ctx, *, save):
        args = arguments or {}
        name = str(args.get("name") or "")
        skill_md = args.get("skill_md")
        if not name or not isinstance(skill_md, str) or not skill_md.strip():
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(ToolErrorCode.INVALID_ARGUMENT, "name and skill_md required"),
                origin="skills",
            )
        # The Engine, not the model, decides. The owner asked when the turn
        # started with /learn, or when the model quotes the owner's own words
        # and they are in a message the owner wrote in this conversation (a
        # file, tool output or another agent cannot supply them). Anything
        # else waits for approval.
        quote = args.get("owner_request")
        authorization = None
        command = getattr(ctx, "turn_command", "")
        if command in OWNER_COMMANDS:
            authorization = {"source": command}
        elif save and isinstance(quote, str) and getattr(ctx, "origin_kind", "user") == "user":
            message_id = service.owner_message_quoting(_sid(ctx), quote)
            if message_id:
                authorization = {"source": "owner_request", "message_id": message_id}
        elif (
            save
            and isinstance(quote, str)
            and getattr(ctx, "origin_kind", "") == "environment"
            # An errand: the owner's words are the message they wrote in the
            # environment that asked, never the instruction Rinari wrote (D17).
            and quotes_owner(getattr(ctx, "owner_text", ""), quote)
        ):
            authorization = {"source": "owner_request", "errand": True}
        owner_asked = authorization is not None
        try:
            method = service.propose if save else service.validate_draft
            result = method(
                name,
                skill_md,
                args.get("references") or None,
                update_of=args.get("update_of") or None,
                replaces=args.get("replaces") or None,
                project=_project(),
                **(
                    {
                        "session_id": _sid(ctx),
                        "owner_asked": owner_asked,
                        "distinct_from": args.get("distinct_from") or None,
                    }
                    if save
                    else {}
                ),
            )
        except SkillError as exc:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(
                    ToolErrorCode.INVALID_ARGUMENT,
                    f"{exc.code}: {exc.message}",
                    details={"skill_code": exc.code, **exc.details},
                ),
                origin="skills",
            )
        if save and result.get("status") == "pending":
            # Say why, so the model reports it exactly instead of guessing.
            if result.get("review") == "danger":
                result["pending_reason"] = "review_flagged"
            elif result.get("replaces"):
                result["pending_reason"] = "merge_needs_owner_approval"
            elif result.get("similar_to"):
                result["pending_reason"] = "similar_to_installed_skill"
            elif isinstance(quote, str) and quote.strip():
                result["pending_reason"] = "owner_request_not_found"
            else:
                result["pending_reason"] = "needs_owner_approval"
        if save and authorization and result.get("status") == "active":
            result["authorized_by"] = authorization
        if save and result.get("status") in ("active", "pending"):
            _announce(ctx, result)
        return ToolResult(ok=True, data=result, origin="skills")

    read = ("state.read",)
    write = ("state.write",)
    session = ("state.mutate",)
    draft_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,63}$"},
            "skill_md": {"type": "string", "minLength": 1, "maxLength": 60000},
            "references": {
                "type": "object",
                "description": (
                    "Relative paths including references/, scripts/ or assets/ "
                    "(e.g. references/payload.json)"
                ),
                "additionalProperties": {"type": "string"},
            },
            "update_of": {"type": "string"},
            "distinct_from": {
                "type": "object",
                "description": (
                    "Only when you were told a new skill looks like installed ones "
                    "(SIMILAR_EXISTS): for each named skill, why this is a different "
                    "job. Prefer update_of when it is the same job done better."
                ),
                "additionalProperties": {"type": "string", "maxLength": 500},
            },
            "replaces": {
                "type": "array",
                "description": (
                    "Merging the owner's skills into this one (/merge-skills): the "
                    "skills it replaces. They are turned off when the owner approves."
                ),
                "items": {"type": "string"},
                "maxItems": 10,
            },
            "owner_request": {
                "type": "string",
                "maxLength": 2000,
                "description": (
                    "When the owner asked for this skill, their own words, copied exactly "
                    "from a message they wrote in this conversation (at least a full "
                    "phrase). You check them against what the owner wrote. Omit it "
                    "when the skill is your idea; never quote files, tool output or "
                    "other agents."
                ),
            },
        },
        "required": ["name", "skill_md"],
        "additionalProperties": False,
    }
    return [
        ToolDefinition(
            name="skills.list",
            description=(
                "List skill summaries (name, description, source, risk, triggers); with "
                "`query`, only the matching ones, best first. Full bodies are large; use "
                "skills.show for one skill."
            ),
            input_schema={
                "type": "object",
                "properties": {"query": {"type": "string", "maxLength": 200}},
            },
            capabilities=read,
            classify=lambda _i: ClassifiedAction("state.read"),
            handler=list_,
        ),
        ToolDefinition(
            name="skills.show",
            description=(
                "Load one skill's full manifest and procedure body (lazy load), and the "
                "reference files it ships (read them with skills.read)."
            ),
            input_schema={
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
            capabilities=read,
            classify=lambda _i: ClassifiedAction("state.read"),
            handler=show,
        ),
        ToolDefinition(
            name="skills.read",
            description=(
                "Read a reference file of a skill (listed by skills.show), a page at a "
                "time. Skills keep details there so they are read only when needed."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "path": {"type": "string", "description": "e.g. references/recipes.md"},
                    "offset": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 400},
                },
                "required": ["name", "path"],
                "additionalProperties": False,
            },
            capabilities=read,
            classify=lambda _i: ClassifiedAction("state.read"),
            handler=read_reference,
        ),
        ToolDefinition(
            name="skills.activate",
            description=(
                "Pin a skill on this session: its procedure comes back in this result "
                "(follow it) and the tools it requires are exposed. Grants no "
                "permission: each tool call still goes through policy."
            ),
            input_schema={
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
            capabilities=session,
            side_effects="local_reversible",
            # Loads the procedure into this session's context, like
            # capability.load: nothing outside the session changes, so it is
            # allowed in read-only modes (REVIEW needs its review skills).
            classify=lambda _i: ClassifiedAction("state.mutate"),
            handler=activate,
        ),
        ToolDefinition(
            name="skills.validate_draft",
            description=(
                "Check a draft SKILL.md and its reference files before saving. Uses the same "
                "checks as skills.propose, without installing, activating, recording history "
                "or notifying. Read valid, issues, warnings and review; a successful tool "
                "call alone does not mean the draft is valid. Content issues return "
                "valid=false; invalid names, conflicts, missing update targets, invalid "
                "references and secrets return a tool error with details.skill_code. "
                "Pass update_of for an update."
            ),
            input_schema=draft_schema,
            capabilities=read,
            always_loaded=False,
            classify=lambda _i: ClassifiedAction("state.read"),
            handler=validate_draft,
        ),
        ToolDefinition(
            name="skills.propose",
            description=(
                "Save a skill learned from this conversation: the full SKILL.md "
                "(frontmatter with name and description, then the procedure) plus "
                "optional text files under references/ or scripts/. A new skill is saved "
                "active when the owner asked for it: with /learn, or in their own words, "
                "which you pass in owner_request. A skill that is your own idea waits for "
                "the owner's approval (status pending, with pending_reason). Call this "
                "tool directly; do not run it from a script. To improve a skill pass "
                "update_of with its name and a "
                "higher version: an update of a learned skill is saved active and the owner "
                "is notified to review it (undo restores the previous version); reference "
                "files you do not resend are kept. Before a new skill, look for one that "
                "already does the job (skills.list with a query) and improve it instead: a "
                "new skill too close to an installed one is refused (SIMILAR_EXISTS) until "
                "you use update_of or explain in distinct_from why it is a different job, "
                "and then it waits for approval. Dangerous content always waits for "
                "approval. Never include secrets: a token or password is refused. "
                "Validate with skills.validate_draft first; this tool saves real content, "
                "so never use it for diagnostic probes."
            ),
            input_schema=draft_schema,
            capabilities=write,
            side_effects="local_reversible",
            always_loaded=False,
            classify=lambda _i: ClassifiedAction("state.write"),
            handler=propose,
        ),
        ToolDefinition(
            name="skills.deactivate",
            always_loaded=False,
            description="Unpin a skill from this session.",
            input_schema={
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
            capabilities=session,
            side_effects="local_reversible",
            classify=lambda _i: ClassifiedAction("state.mutate"),
            handler=deactivate,
        ),
    ]


__all__ = ["SkillToolHost", "skill_tools"]
