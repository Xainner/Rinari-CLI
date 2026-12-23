"""Versioned data contracts for built-ins; extension schemas remain authoritative.

Fields are optional when adapters have alternative success shapes. Unknown fields
are allowed for additive protocol evolution; these schemas describe data, not the
outer ToolResult envelope.
"""

from __future__ import annotations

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
    "fs.read": "path:s text:s size_bytes:i sha256:s? truncated:b unchanged:b? note:s?",
    "fs.read_image": "uri:s sha256:s name:s path:s width:i height:i mime_type:s size_bytes:i",
    "fs.read_pdf_pages": "uri:s name:s page_count:i pages:a",
    "fs.read_lines": (
        "path:s text:s start_line:i end_line:i? total_lines:i? next_line:i? unchanged:b? note:s?"
    ),
    "fs.write": "path:s bytes_written:i sha256:s line_endings:s?",
    "fs.patch": "path:s replacements:i sha256:s line_endings:s?",
    "fs.list": "path:s entries:a total_entries:i revision:s next_offset:i?",
    "fs.glob": "root:s pattern:s matches:a truncated:b next_offset:i?",
    "fs.search_text": "root:s pattern:s matches:a files_searched:i truncated:b",
    "fs.stat": "path:s type:s size_bytes:i modified:s executable:b",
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
    "lsp.signature": "signatures:a active_signature:i? active_parameter:i?",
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
    "skills.list": "skills:a",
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
    "capability.search": "query:s results:a matched:b diagnostics:a",
    "capability.activate": "in_list:a outside_list:a note:s",
    "capability.deactivate": "deactivated:a note:s",
    "agent.spawn": "agent_id:s agent:s state:s limits:o",
    "agent.wait": (
        "agent_id:s? agent:s? state:s? status:s? summary:s? timed_out:b? agents:a?"
    ),
    "agent.result": "agent_id:s? agent:s? state:s? status:s? summary:s?",
    "agent.message": "agent_id:s accepted:b delivery:s note:s",
    "agent.cancel": "agent_id:s cancelled:b",
    "agent.synthesize": "conflicts:a",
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
    "web.search": "query:s results:a",
    "web.fetch": "url:s text:s sha256:s truncated:b",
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
    "browser.launch": "endpoint:s",
    "browser.connect": "connected:s",
    "browser.close": "closed:a",
    "browser.tabs": "tabs:a",
    "browser.tabs_close": "closed:s",
    "browser.open": "target_id:s",
    "browser.navigate": "url:s frame_id:s? loader_id:s?",
    "browser.snapshot": "html:s bytes:i truncated:b",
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
    "browser.network": "events:a",
    "browser.cookies": "cookies:a",
    "browser.set_cookie": "set:s",
    "browser.upload": "selector:s file:s",
    "browser.download": "path:s bytes:i sha256:s",
}
ARRAY_RESULTS = {"lsp.definition", "lsp.references", "lsp.symbols", "lsp.diagnostics"}
TYPES = {"s": "string", "i": "integer", "n": "number", "b": "boolean", "a": "array", "o": "object"}


def output_schema(name: str) -> dict | None:
    if name == "lsp.diagnostics":
        return {"type": ["array", "object"]}
    if name in ARRAY_RESULTS:
        return {"type": "array", "items": {"type": "object"}}
    if name == "agent.status":
        return {"type": ["object", "array"]}
    if name not in FIELDS:
        return None
    props = {}
    for field in FIELDS[name].split():
        key, kind = field.split(":")
        typ = TYPES[kind.rstrip("?")]
        props[key] = {"type": [typ, "null"] if kind.endswith("?") else typ}
    return {"type": "object", "properties": props, "additionalProperties": True}
