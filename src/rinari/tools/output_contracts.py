"""Versioned data contracts for built-ins; extension schemas remain authoritative.

Fields are optional when adapters have alternative success shapes. Unknown fields
are allowed for additive protocol evolution; these schemas describe data, not the
outer ToolResult envelope.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

FIELDS = {
    "artifact.read": (
        "uri:s text:s start_byte:i end_byte:i size_bytes:i next_start_byte:i? truncated:b"
    ),
    "artifact.metadata": "uri:s name:s size_bytes:i mime_type:s modified_ns:i",
    "artifact.export": "uri:s path:s name:s size_bytes:i mime_type:s sha256:s",
    "documents.capabilities": "capabilities:a",
    "documents.inspect": "revision:o container:o inspection:o?",
    "documents.read": "revision_id:s kind:s truncated:b next_cursor:i?",
    "documents.render": "job_id:s status:s phase:s? result:o? error:o?",
    "documents.job.get": "job_id:s status:s phase:s? result:o? error:o?",
    "documents.job.cancel": "job_id:s status:s",
    "documents.templates": "pptx:o?",
    "documents.create": "job_id:s status:s phase:s? result:o? error:o?",
    "documents.edit": "job_id:s status:s phase:s? result:o? error:o?",
    "documents.validate": "revision_id:s status:s checks:o deliverable_state:s",
    "documents.review": "revision_id:s status:s checks:o visual_review:o",
    "documents.diff": "before:s after:s package:o content:a?",
    "spreadsheets.query": "job_id:s? status:s? result:o? datasets:a?",
    "spreadsheets.recalculate": "job_id:s status:s phase:s? result:o? error:o?",
    "pdf.redact": "job_id:s status:s phase:s? result:o? error:o?",
    "documents.finalize": "finalized:b revision:o report:o state:s? blocked_by:a? saved_to:s?",
    "fs.read": "files:a? path:s text:s size_bytes:i sha256:s? truncated:b unchanged:b? note:s?",
    "fs.read_image": "uri:s sha256:s name:s path:s width:i height:i mime_type:s size_bytes:i",
    "fs.read_pdf_pages": "uri:s name:s page_count:i pages:a",
    "fs.read_lines": (
        "files:a? path:s text:s start_line:i end_line:i? total_lines:i? next_line:i? "
        "unchanged:b? note:s?"
    ),
    "fs.write": "path:s bytes_written:i sha256:s line_endings:s?",
    "fs.patch": "files:a? path:s replacements:i sha256:s line_endings:s?",
    "fs.list": "path:s entries:a total_entries:i revision:s next_offset:i?",
    "fs.glob": "root:s pattern:s matches:a truncated:b next_offset:i?",
    "fs.search_text": "root:s pattern:s matches:a files_searched:i truncated:b",
    "fs.stat": "files:a? path:s type:s size_bytes:i modified:s executable:b",
    "fs.diff": "a:s b:s diff:s truncated:b changes:i",
    "git.status": "branch:s? dirty:b files:a total_files:i truncated:b is_repo:b?",
    "git.diff": "diff:s truncated:b is_repo:b?",
    "git.log": "entries:a truncated:b",
    "git.show": "ref:s stat:s truncated:b",
    "git.branch": "current:s? branches:a",
    # exit_code is null while a background (or moved-to-background) command runs.
    "shell.exec": "exit_code:i? stdout:s stderr:s truncated:b handle:s background:b",
    "process.start": "handle:s pid:i? running:b name:s? port:i? ready:b? reused:b?",
    "process.wait": "handle:s exit_code:i? timed_out:b",
    "process.output": "handle:s stdout:s stderr:s cursor:o has_more:b running:b exit_code:i?",
    "process.signal": "handle:s signal:s",
    "process.list": "processes:a",
    "wait.for": (
        "condition:s target:s ready:b state:s elapsed_s:n checks:i last:o process:o? timeout:o?"
    ),
    "pty.start": "handle:s command:s running:b",
    "pty.read": "handle:s output:s running:b exit_code:i?",
    "pty.write": "handle:s written:i",
    "pty.resize": "handle:s rows:i columns:i",
    "pty.terminate": "handle:s exit_code:i?",
    "search.files": "root:s pattern:s matches:a truncated:b next_offset:i?",
    "search.regex": "root:s pattern:s matches:a files_searched:i truncated:b",
    "search.symbols": "root:s query:s matches:a truncated:b",
    "search.references": "root:s name:s matches:a truncated:b",
    "search.hybrid": "root:s query:s matches:a truncated:b",
    "lsp.hover": "contents:s?",
    "lsp.signature": "signatures:a active_signature:i?",
    "lsp.rename": "changes:o document_changes:a?",
    "memory.remember": "id:s",
    "memory.propose": "status:s message:s scope:s id:s? action:s?",
    "memory.recall": "scope:s records:a count:i",
    "memory.update": "id:s",
    "memory.forget": "id:s scope:s forgotten:b",
    "memory.episodic": "id:s session_ref:s summary_chars:i",
    "context.retrieve": "query:s results:a count:i",
    "context.pin": "source:s ref:s label:s",
    "context.unpin": "source:s ref:s unpinned:b",
    "context.list_pins": "count:i pins:a",
    "skills.list": "skills:a note:s?",
    "skills.show": (
        "name:s version:s body:s required_tools:a optional_tools:a references:a? "
        "format:s? folder:s?"
    ),
    "skills.read": "name:s path:s text:s offset:i total_lines:i next_offset:i?",
    "skills.validate_draft": (
        "name:s version:s valid:b issues:a warnings:a review:o previous_version:s? unchanged:b"
    ),
    "skills.propose": "name:s status:s version:s update:b review:s warnings:a previous_version:s?",
    "skills.activate": "name:s version:s active:b procedure:s? tools_through_door:s?",
    "schedule.propose": (
        "status:s proposal:o? task_id:s? enabled:b? next_run_at:n? description:s note:s"
    ),
    "schedule.list": "tasks:a",
    "schedule.update": (
        "status:s id:s name:s project:s? when:s? enabled:b off_reason:s? next_run_local:s? "
        "here:b notify:s use_last_result:b? prompt:s"
    ),
    "schedule.cancel": "status:s id:s name:s",
    "rinari.status": (
        "engine:o providers:a models:a? models_total:i context:o soul:s? skills:a "
        "sessions_total:i note:s"
    ),
    "rinari.sessions": "sessions:a total:i truncated:b note:s",
    "rinari.diary": "today:s from:s to:s query:s? days:a",
    # Presencia's hands on the owner's chats (plan 0.4.6 §9.2).
    "chat.projects": "projects:a truncated:b note:s",
    "chat.open": (
        "session_id:s title:s project:s? permission_profile:s? turn_id:s? watching:b note:s "
        "model:s?"
    ),
    "chat.send": "session_id:s title:s delivery:s turn_id:s? watching:b",
    "chat.stop": "session_id:s status:s note:s?",
    "chat.watch": "session_id:s watching:b title:s? turn_id:s? note:s?",
    "orders.create": "order:o",
    "orders.list": "orders:a",
    "orders.update": "order:o",
    "orders.cancel": "deleted:s",
    "autonomy.note": "noted:b attention:s",
    "autonomy.pause": "paused:b",
    # «Rinari atiende tus mensajes» (plan 0.4.6 §11.2).
    "messages.setup": "messages:o",
    "messages.check": (
        "who:s mode:s rule:o? replies_on_your_own_last_hour:i max_in_row:i may_send:b "
        "ready:b? changed:a? do:s?"
    ),
    "messages.propose": "proposal:o status:s",
    "messages.sent": "reply:o",
    "desktop.open": "opened:s kind:s app:s? window:o? note:s?",
    "desktop.media": "action:s steps:i? sessions:a? playing:o? session:o? already:b? note:s?",
    "desktop.windows": "windows:a? count:i? window:o? action:s? done:b? note:s?",
    # The Agency's errands, from an agent or from Presencia (plan 0.4.6 §9.2).
    "teams.list": "teams:a note:s?",
    "errand.create": "errand_id:s status:s team:s reason:s?",
    "errand.review": "status:s reason:s?",
    "rinari.session": "session:o turns:a turns_total:i turns_shown:i note:s",
    "rinari.turn": "id:s outcome:s session_id:s tools:a? events:a? note:s",
    "skills.deactivate": "name:s active:b removed:b",
    "capability.search": (
        "query:s results:a families:a? names:a? matched:b about:s? diagnostics:a"
    ),
    "capability.activate": "in_list:a outside_list:a note:s",
    "capability.deactivate": "deactivated:a note:s",
    "agent.spawn": "agent_id:s agent:s state:s limits:o",
    "agent.wait": ("agent_id:s? agent:s? state:s? status:s? summary:s? timed_out:b? agents:a?"),
    "agent.result": "agent_id:s? agent:s? state:s? status:s? summary:s?",
    "agent.message": "agent_id:s accepted:b delivery:s note:s",
    "agent.cancel": "agent_id:s cancelled:b",
    "agent.synthesize": "contradictions:a",
    "user.ask": "request_id:s status:s answers:o",
    "checklist.update": "revision:i counts:o warnings:a",
    "goal.update": "state:s iteration:i note:s",
    "file.present": "presented:i items:a failed:a? already_shown:i? not_shown:i? note:s?",
    "owner.deliver": "delivered:b? channel:s? accepted:b? delivery_id:s?",
    "environment.errand": "errand_id:s environment:s state:s note:s",
    "environment.use": "environment:s tool:s output:s",
    "process.logs": (
        "handle:s name:s? pid:i running:b exit_code:i? port:i? "
        "ready:b? persist:b last_line:s? age_s:n lines:a older_dropped:b"
    ),
    "process.stop": (
        "handle:s name:s? pid:i running:b exit_code:i? port:i? "
        "ready:b? persist:b last_line:s? age_s:n stopped:b"
    ),
    "project.instructions.propose": "proposal_id:s status:s updates:b message:s",
    "audio.transcribe": "file:s text:s segments:a? model:s language:s elapsed_ms:i",
    "audio.speak": "uri:s name:s bytes:i voice_note:b voice:s note:s?",
    "followup.suggest": "suggestion_id:s status:s",
    "turn.finish": "finished:b left:i checklist_closed:b",
    "image.generate": "operation:s connector:s model:s cost:s images:a note:s",
    "image.edit": "operation:s connector:s model:s cost:s images:a note:s",
    "image.variations": "operation:s connector:s model:s cost:s images:a note:s",
    "image.upscale": "operation:s connector:s model:s cost:s images:a note:s",
    "image.remove_background": "operation:s connector:s model:s cost:s images:a note:s",
    "verify.record": "id:s kind:s result:s summary:s",
    "verify.plan": (
        "changed:a targeted:a adjacent:a broader:a test_commands:a lint_commands:a "
        "typecheck_commands:a build_commands:a risk:s reasons:a"
    ),
    "verify.evaluate": "outcome:s reasons:a",
    "ssh.inspect": "target_id:s section:s revision:s output:s sections:o",
    "ssh.run": "target_id:s revision:s shell:s exit_code:i stdout:s stderr:s truncated:b",
    "web.search": "query:s results:a searches:a?",
    "web.fetch": "url:s text:s sha256:s truncated:b binary:b?",
    "web.open": "url:s title:s description:s text:s links:a provenance:o",
    "web.links": "url:s links:a total:i",
    "web.find": "url:s pattern:s hits:a truncated:b",
    "web.extract_text": "url:s text:s characters:i truncated:b",
    "web.extract_markdown": "url:s markdown:s characters:i truncated:b",
    "web.extract_metadata": "url:s title:s description:s language:s? charset:s? meta:o",
    "web.download": "path:s bytes:i sha256:s content_type:s truncated:b provenance:o",
    "web.cite": "citation:o",
    "web.sources": "sources:a",
    "http.request": (
        "url:s status:i headers:o truncated:b body:s? body_preview:s? artifact:o? binary:b?"
    ),
    "http.sse": "url:s events:a count:i stopped_early:b timed_out:b elapsed_ms:n",
    "browser.status": "state:s endpoint:s? managed:b targets:i",
    "browser.launch": "launched:s",
    "browser.connect": "connected:s",
    "browser.close": "closed:a",
    "browser.tabs": "tabs:a",
    "browser.tabs_close": "closed:s",
    "browser.open": "target_id:s",
    "browser.navigate": "url:s frame_id:s? loader_id:s?",
    "browser.snapshot": "html:s nodes:a bytes:i truncated:b",
    "browser.a11y": "nodes:a total:i truncated:b",
    "browser.screenshot": "path:s bytes:i sha256:s",
    "browser.viewport": "width:i?",
    "browser.click": "clicked:o",
    "browser.fill": "filled:s chars:i",
    "browser.type": "typed:i",
    "browser.select": "selected:s",
    "browser.check": "checked:b",
    "browser.scroll": "scrolled:o",
    "browser.drag": "from:o to:o",
    "browser.evaluate": "truncated:b",
    "browser.console": "events:a",
    "browser.network": "requests:a",
    "browser.cookies": "cookies:a",
    "browser.set_cookie": "set:s",
    "browser.upload": "selector:s file:s",
    "browser.download": "path:s bytes:i sha256:s",
    # What has no entry above answers in one of these shapes.
    "artifact.import": "uri:s name:s byte_count:i",
    "tool.call": "",
    "channel.info": "",
    "channel.delivery_get": "",
    "channel.reply": "",
    "channel.send": "",
    "channel.send_attachment": "",
    "channel.react": "",
    "channel.edit": "",
    "channel.poll": "",
    "session.start": "child_session_id:s",
    "session.children": "children:a",
    "session.message": "child_session_id:s delivery:s",
    "session.offer": "decision:s",
    "office.say": "posted:b team:s",
    "office.wait": "waiting_for:s",
    "office.read": "team:s messages:a",
    "board.list": "team:s errands:a",
    "team.members": "team:s members:a",
    "team.routines": "team:s routines:a",
    "team.routine.create": "routine:s agent:s",
    "flow.list": "team:s flows:a",
    "flow.save": "flow:s steps:i",
    "flow.start": "run:s",
    "job.watch": "watch_id:s? cancelled:b? watches:a?",
    "desktop.snapshot": "capture:o? controls:s? count:i?",
    "desktop.click": "did:s",
    "desktop.key": "did:s",
    "desktop.type": "did:s",
    "desktop.scroll": "did:s",
    "desktop.drag": "did:s",
    "desktop.clipboard": "did:s? text:s?",
    "mcp.resources.list": "servers:a",
    "mcp.resources.read": "server:s uri:s contents:a",
}
# The few fields without which an answer is useless: an id to ask again, the
# state, the content, where it was written. `|` separates the shapes a tool has
# (running or finished, found or not a repository). A missing one is reported,
# never a failure.
_NEEDS = {
    "uri": (
        "artifact.export artifact.import artifact.metadata audio.speak fs.read_image "
        "fs.read_pdf_pages"
    ),
    "text": "artifact.read audio.transcribe skills.read web.extract_text web.open",
    "capabilities": "documents.capabilities",
    "revision": "documents.inspect",
    "revision_id": "documents.read",
    "job_id status": (
        "documents.create documents.edit documents.job.cancel documents.job.get "
        "documents.render pdf.redact spreadsheets.recalculate"
    ),
    "pptx|xlsx|docx|pdf": "documents.templates",
    "status checks": "documents.validate",
    "status": (
        "chat.stop documents.review errand.review followup.suggest http.request memory.propose "
        "schedule.propose"
    ),
    "before after": "documents.diff",
    "job_id status|datasets": "spreadsheets.query",
    "finalized": "documents.finalize",
    "path sha256": "browser.download fs.write web.download",
    "entries": "fs.list git.log",
    "matches": (
        "fs.glob fs.search_text search.files search.hybrid search.references search.regex "
        "search.symbols"
    ),
    "diff": "fs.diff",
    "dirty files|is_repo": "git.status",
    "diff|is_repo": "git.diff",
    "stat": "git.show",
    "branches": "git.branch",
    "exit_code stdout|handle": "shell.exec",
    "handle": "process.start process.stop pty.start",
    "handle timed_out": "process.wait",
    "handle stdout cursor": "process.output",
    "handle signal|handle state": "process.signal",
    "processes": "process.list",
    "handle lines": "process.logs",
    "state": "browser.status goal.update wait.for",
    "handle output": "pty.read",
    "handle written": "pty.write",
    "handle rows columns": "pty.resize",
    "handle exit_code": "pty.terminate",
    "contents": "lsp.hover mcp.resources.read",
    "signatures": "lsp.signature",
    "changes|document_changes": "lsp.rename",
    "id|candidate": "memory.remember",
    "records": "memory.recall",
    "id": "memory.episodic memory.update rinari.turn verify.record",
    "forgotten": "memory.forget",
    "results": "capability.search context.retrieve",
    "ref": "context.pin",
    "unpinned": "context.unpin",
    "pins": "context.list_pins",
    "skills": "skills.list",
    "body": "skills.show",
    "valid issues": "skills.validate_draft",
    "name status": "skills.propose",
    "name active": "skills.activate skills.deactivate",
    "tasks": "schedule.list",
    "status id": "schedule.cancel schedule.update",
    "engine": "rinari.status",
    "sessions": "rinari.sessions",
    "days": "rinari.diary",
    "session turns": "rinari.session",
    "projects": "chat.projects",
    "session_id": "chat.open chat.send chat.watch",
    "order": "orders.create orders.update",
    "orders": "orders.list",
    "deleted": "orders.cancel",
    "noted": "autonomy.note",
    "paused": "autonomy.pause",
    "messages": "messages.setup office.read",
    "may_send": "messages.check",
    "proposal status": "messages.propose",
    "reply": "messages.sent",
    "opened": "desktop.open",
    "action|windows|window": "desktop.media desktop.windows",
    "capture|controls": "desktop.snapshot",
    "did": "desktop.click desktop.drag desktop.key desktop.scroll desktop.type",
    "did|text": "desktop.clipboard",
    "teams": "teams.list",
    "errand_id status|status reason": "errand.create",
    "outcome": "verify.evaluate",
    "test_commands risk": "verify.plan",
    "in_list outside_list": "capability.activate",
    "deactivated": "capability.deactivate",
    "agent_id": "agent.spawn",
    "status|agents": "agent.wait",
    "status|state": "agent.result",
    "agent_id accepted": "agent.message",
    "agent_id cancelled": "agent.cancel",
    "contradictions": "agent.synthesize",
    "request_id status": "user.ask",
    "revision counts": "checklist.update",
    "presented items": "file.present",
    "delivered|delivery_id": "owner.deliver",
    "errand_id state": "environment.errand",
    "output": "environment.use ssh.inspect",
    "proposal_id status": "project.instructions.propose",
    "finished": "turn.finish",
    "images": "image.edit image.generate image.remove_background image.upscale image.variations",
    "exit_code stdout": "ssh.run",
    "markdown": "web.extract_markdown",
    "title|meta": "web.extract_metadata",
    "links": "web.links",
    "hits": "web.find",
    "citation": "web.cite",
    "sources": "web.sources",
    "events": "browser.console http.sse",
    "launched": "browser.launch",
    "connected": "browser.connect",
    "closed": "browser.close browser.tabs_close",
    "tabs": "browser.tabs",
    "target_id|url": "browser.open",
    "url": "browser.navigate",
    "html|nodes": "browser.snapshot",
    "nodes": "browser.a11y",
    "sha256": "browser.screenshot",
    "width": "browser.viewport",
    "clicked": "browser.click",
    "filled": "browser.fill",
    "typed": "browser.type",
    "selected": "browser.select",
    "checked": "browser.check",
    "scrolled": "browser.scroll",
    "from to": "browser.drag",
    "value|truncated": "browser.evaluate",
    "requests": "browser.network",
    "cookies": "browser.cookies",
    "set": "browser.set_cookie",
    "file": "browser.upload",
    "watch_id|cancelled": "job.watch",
    "child_session_id": "session.start",
    "children": "session.children",
    "child_session_id delivery": "session.message",
    "decision": "session.offer",
    "posted": "office.say",
    "waiting_for": "office.wait",
    "errands": "board.list",
    "members": "team.members",
    "routines": "team.routines",
    "routine": "team.routine.create",
    "flows": "flow.list",
    "flow": "flow.save",
    "run": "flow.start",
    "servers": "mcp.resources.list",
    "text|unchanged|files": "fs.read fs.read_lines",
    "type|files": "fs.stat",
    "path sha256|files": "fs.patch",
    "text|binary": "web.fetch",
    "results|searches": "web.search",
}
REQUIRED = {
    name: tuple(tuple(shape.split()) for shape in needs.split("|"))
    for needs, names in _NEEDS.items()
    for name in names.split()
}
#: The only contracts that accept `{}`, and why.
OPEN = {
    "tool.call": "never answers: the loop runs the tool it carries",
    **dict.fromkeys(
        (
            "channel.info",
            "channel.delivery_get",
            "channel.reply",
            "channel.send",
            "channel.send_attachment",
            "channel.react",
            "channel.edit",
            "channel.poll",
        ),
        "the chat host answers, in its own shape",
    ),
}
ARRAY_RESULTS = {"lsp.definition", "lsp.references", "lsp.symbols", "lsp.diagnostics"}
TYPES = {"s": "string", "i": "integer", "n": "number", "b": "boolean", "a": "array", "o": "object"}


def output_schema(name: str) -> dict | None:
    needs = REQUIRED.get(name, ())
    if name == "lsp.diagnostics":
        return {
            "type": ["array", "object"],
            "anyOf": [{"type": "array"}, {"type": "object", "required": ["diagnostics"]}],
        }
    if name in ARRAY_RESULTS:
        return {"type": "array", "items": {"type": "object"}}
    if name == "agent.status":
        return {
            "type": ["object", "array"],
            "anyOf": [{"type": "array"}, {"type": "object", "required": ["id", "state"]}],
        }
    if name not in FIELDS:
        return None
    props = {}
    for field in FIELDS[name].split():
        key, kind = field.split(":")
        typ = TYPES[kind.rstrip("?")]
        props[key] = {"type": [typ, "null"] if kind.endswith("?") else typ}
    schema = {"type": "object", "properties": props, "additionalProperties": True}
    if len(needs) == 1:
        schema["required"] = list(needs[0])
    elif needs:
        schema["anyOf"] = [{"required": list(shape)} for shape in needs]
    return schema


def types_only(schema: dict) -> dict:
    """The contract without what it requires: the types still decide a result's fate."""
    return {k: v for k, v in schema.items() if k not in ("required", "anyOf")}


#: (tool, field or type error) already logged by this process.
reported: set[tuple[str, str]] = set()


def missing_fields(name: str, data: object) -> list[str]:
    """What an answer lacks of the nearest shape its tool declares."""
    if name == "agent.status" or name == "lsp.diagnostics":
        needs = (("diagnostics",),) if name == "lsp.diagnostics" else (("id", "state"),)
        if isinstance(data, list):
            return []
    else:
        needs = REQUIRED.get(name, ())
    if not needs:
        return []
    present = data if isinstance(data, dict) else {}
    return min(([k for k in shape if k not in present] for shape in needs), key=len)


def report_missing(name: str, data: object) -> None:
    """Log each missing field once per tool; the turn goes on unchanged."""
    for field in missing_fields(name, data):
        if (name, field) not in reported:
            reported.add((name, field))
            logger.warning("tool %s answered without %r", name, field)


def report_mistyped(name: str, errors: list[str]) -> None:
    """Log, once each, an answer with a type its own contract does not declare."""
    for error in errors:
        if (name, error) not in reported:
            reported.add((name, error))
            logger.warning("tool %s answered with another type: %s", name, error)
