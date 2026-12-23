"""Engine Protocol constants (Rinari Code Phase 1, engine side)."""

from __future__ import annotations

import hashlib

PROTOCOL_NAME = "rinari-engine"
PROTOCOL_VERSION = 1


def engine_version() -> str:
    """The Engine's version, which follows the app release it ships with."""
    from rinari import __version__

    return __version__


CAPABILITIES: dict[str, bool] = {
    "provider_catalog_v1": True,
    "provider_usage_v1": True,
    "provider_subscription_auth_v1": True,
    "provider_external_cli_v1": True,
    "claude_subscription_v1": True,
    "persistent_context_compaction_v1": True,
    "local_image_view_v1": True,
    "vision_routing_v1": True,
    "vision_routing_v2": True,
    "vision_message_routing_v3": True,
    "model_execution_policy_v1": True,
    "durable_turn_recovery_v1": True,
    "desktop_processes_v1": True,
    # Strong process identity: engine_instance_id per boot plus a
    # per-resource generation token validated by workspace.process.stop.
    "process_identity_v1": True,
    "agent_inheritance_v1": True,
    "agent_activity_v1": True,
    "browser_view_v1": True,
    # El Engine conoce la extensión del broker del browser nativo y valida sus
    # mensajes (documento 03 §5.2). Anunciarla señala soporte del protocolo,
    # **no** que exista una vista: para eso hace falta además que un host se
    # registre y que el contexto esté listo.
    "browser_host_bridge_v1": True,
    "tool_contracts_v1": True,
    "durable_operations_v1": True,
    "channel_tools_v1": True,
    "image_attachments_v1": True,
    "document_attachments_v1": True,
    "ocr_attachments_v1": True,
    "structured_tool_activity_v1": True,
    "recoverable_tool_results_v1": True,
    "ssh_targets_v1": True,
    "plan_read_scope_v1": True,
    "web_preview_v1": True,
    "desktop_workspace_v1": True,
    # Exact turn provenance authorizes external previews; a bounded Engine
    # watcher invalidates open tabs without sending file bytes in events.
    "workspace_file_watch_v1": True,
    # `workspace.file.resolve`: the authorized path, size and kind of a file
    # without reading it, so media and binaries open at any size.
    "workspace_file_resolve_v1": True,
    "artifact_resolve_v1": True,
    # Attachment preparation reports per-page coverage and accepts
    # keep_image (OCR text plus the pixels of the same image).
    "reading_coverage_v1": True,
    # Servicio documental: trabajos (render…), revisiones inmutables,
    # previews por revisión y lectura acotada; PPTX como adjunto.
    "document_jobs_v1": True,
    "document_revisions_v1": True,
    "document_preview_v1": True,
    "pptx_attachment_v1": True,
    "interactive_questions_v1": True,
    "chat": True,
    "projects": True,
    "browser": True,
    "mcp": True,
    "plugins": True,
    "subagents": True,
    "artifacts": True,
    "checkpoints": True,
    "terminal": True,
    # Session permissions, attachment/file search, model/tool lifecycle
    # telemetry, approval expiry and runtime snapshot recovery.
    "desktop_turn_runtime_v3": True,
    # Correlated, persisted, replayable narrative activity for Rinari Code.
    "activity_timeline_v1": True,
    "turn_token_usage_v1": True,
    # context.status accepts session_id; context.models lists every saved model.
    "context_status_v2": True,
    "permission_profiles_v2": True,
    "turn_changeset_v1": True,
    "personal_memory_v1": True,
    "selective_memory_v1": True,
    "memory_privacy_v1": True,
    "personal_memory_controls_v1": True,
    # memory.propose (learned facts), memory.settings.get/set, candidate
    # cards (memory.candidate.created/resolved, memory.remembered), project
    # records in memory.list/search/update/forget.
    "learned_memory_v1": True,
    # memory.export / memory.import: portable bundle of user and project
    # records plus forgotten-text suppressions (additive, digest-checked).
    "memory_portability_v1": True,
    # Rinari profiles are workspaces: an active profile (profile_bundle.active /
    # activate), projects and conversations with rinari_profile_id, list
    # filters, project/session move_profile, profile_bundle.update.
    "rinari_profiles_v1": True,
    # checklist.update keeps a live list per conversation: checklist.updated
    # on the turn, settled from the outcome, session.checklist.get/clear.
    "turn_checklist_v1": True,
    # A goal Rinari pursues turn after turn (plan 0.4.0 #23):
    # session.goal.get/set/pause/resume/clear/budget, goal.updated, and the
    # goal turns' origin {kind: user, source: goal, goal_id, iteration}.
    "session_goal_v1": True,
    # Continue by itself when a provider limit resets (plan 0.4.0 #24):
    # session.resume.get/arm/cancel/now, resume.settings.get/set,
    # session.resume.updated, errors carry details.resets_at.
    "session_resume_v1": True,
    # Fallback and auxiliary models (plan 0.4.0 #80): models.roles.get/set,
    # model.fallback on the turn when it switches.
    "model_roles_v1": True,
    # Implement or adjust a finished plan without a user bubble (plan 0.4.0
    # #55): session.turn.start origin {kind: user, source: plan_implement |
    # plan_adjust, plan_turn_id, comment?}; implementing runs in BUILD with
    # the plan's numbered steps as the checklist (reason "plan").
    "plan_turns_v1": True,
    # The conversation's repository for «Resumen» (plan 0.4.0 #82):
    # repo.status (git now, GitHub via repo.status.updated) and
    # repo.pr.create (gh, in the background: repo.pr.created / failed).
    "repo_status_v1": True,
    # session.summary (sources, results, connectors, background) and
    # session.summary.changed, coalesced per session (plan 0.4.0 #82).
    "session_summary_v1": True,
    # A message sent during the turn carries attachments, and while unread it
    # can be edited or withdrawn: session.turn.steer.update / .cancel,
    # steer.updated / steer.cancelled, STEER_ALREADY_READ (plan 0.4.0 #54).
    "steer_edit_v1": True,
    # followup.suggest notes: followup.suggested/resolved on the turn,
    # followup.list/dismiss/accept (accept starts a new conversation).
    "followup_suggestions_v1": True,
    # followup.remember: the owner keeps an item of an answer's «Queda» list
    # as a note of their own (origin "owner", from_left), plan 0.4.6 §9.3.
    "followup_remember_v1": True,
    # Plan 0.4.0 #40: sessions carry parent_session_id, lineage_kind and brief.
    "session_lineage_v1": True,
    # Child sessions: open, report, integrate (plan-sesiones-hijas 5).
    "child_sessions_v1": True,
    "advanced_settings_v1": True,
    # network.settings.get/set + network.test: proxy (system | manual | none),
    # certificates (system store via truststore | certifi | file), one factory.
    "network_settings_v1": True,
    # Projects with several working folders: project.create,
    # project.folders.validate, project.folder.add/remove, projectSummary.folders;
    # trusted extra folders count as inside the project for the policy.
    "project_folders_v1": True,
    # projectSummary.git_head: each project's branch read from .git/HEAD
    # (no git subprocess), so project lists can show it.
    "project_git_head_v1": True,
    "project_flow_v1": True,
    # image.* tools and Ajustes → Creación de imágenes (plan 0.4.0 #28).
    "image_creation_v1": True,
    # project.delete: an archived project and everything Rinari keeps about it.
    "project_delete_v1": True,
    # session.pin + sessionSummary.pinned_at (desktop Fijados).
    "session_pins_v1": True,
    # skill.* library: standard skills, reviewed installs, on/off, edit, import.
    "skill_library_v1": True,
    # E7a: skill entries carry `requires`, `available` and `missing` (R3, R23).
    "skill_requirements_v1": True,
    # speech.* local dictation (whisper.cpp): status, settings, model jobs,
    # transcription as a job with speech.transcribed / speech.failed.
    "speech_dictation_v1": True,
    # Near-duplicate gate (SIMILAR_EXISTS), skill.proposed / skill.proposal.resolved
    # chat cards, /lesson and /merge-skills, skill.duplicates.list/dismiss.
    "skill_manager_v1": True,
    # command.list + session.turn.start `command` (slash commands, skills too).
    "slash_commands_v1": True,
    # /learn + skills.propose, pending approvals, revert, auto_learn setting.
    "skill_learning_v1": True,
    # Desktop terminal: ConPTY on Windows, raw keystrokes, pty.shells, tail stream.
    "desktop_terminal_v1": True,
    "scheduled_tasks_v1": True,
    # «Repetir aquí» and time from now: a task's `target` (new_session |
    # this_conversation) with its `session_id`, run status `queued`, queue
    # entries with their `display_message` and origin {kind: schedule,
    # task_name, target}, schedule {kind: once, after: {minutes, hours,
    # days}} resolved to `at` on create, and `next_run_local` from
    # schedule.propose.
    "schedule_target_v1": True,
    # session.turn.steer: a message for the running turn, read after its
    # current step; events steer.applied / steer.returned.
    "turn_steering_v1": True,
    # Permissions v3: profiles cut by what cannot be undone, "allow_project"
    # approvals ("always here"), permission.grants.list/revoke.
    "permissions_v3": True,
    # Remote MCP servers: Streamable HTTP transport, auth (bearer/headers),
    # env/header secrets in the CredentialStore, mcp.update, mcp.probe and the
    # structured mcp.test diagnosis (code, http_status, hint, latency_ms).
    "mcp_remote_v1": True,
    # MCP servers connect in the Engine, in parallel and in the background
    # (connectors plan, C2): mcpServer.status (idle | connecting | connected |
    # reauth_required | error | disabled) and .connection (code, hint,
    # message, tools, resources, attempts, retry_in_s, changed_at), the
    # mcp.status.changed event, mcp.reconnect, tools refreshed on the
    # server's list_changed, and mcp.resources.list/read for the model.
    "mcp_background_connect_v1": True,
    # What a server's state says beyond that: connection.retries_stopped (it
    # failed too many times and nothing tries it again on its own; until then
    # retry_in_s says when).
    "mcp_connection_state_v1": True,
    # `connection.catalog` (also in mcp.tools.list): what the server's list of
    # tools is; `partial` says why it may lack some (page_limit or
    # repeated_cursor), `received`, `registered` and `left_out` how many it sent
    # and what became of them, and `refresh_error` that it could not be read
    # again since `read_at`. mcp.test / mcp.probe: `partial {tools?, resources?,
    # prompts?}`, the lists whose count is a minimum.
    "mcp_catalog_state_v1": True,
    # mcp.get / update / remove / enable / disable take `scope` (global, the
    # default, or project) and `path`, the project's folder: a project's server
    # is turned on and off, edited and removed too.
    "mcp_server_scope_v1": True,
    # OAuth for remote MCP servers (plan de conectores C1): auth.kind "oauth",
    # mcp.auth.start/status/cancel/signout, mcp.auth.progress/finished, the
    # `oauth` support block in mcp.test/mcp.probe, hints oauth_required and
    # reauth_required, and MCP 2025-06-18 with negotiation down.
    "mcp_oauth_v1": True,
    # Permissions per connector and per tool (plan de conectores C5): the
    # server's annotations count (readOnlyHint, destructiveHint, openWorldHint),
    # Allow / Ask / Block per tool and per server, corrected annotations,
    # mcp.tools.list/set/set_default, «always» on an MCP tool's approval saves
    # Allow for it (approval.requested grant_scope "mcp_tool"), and the guard
    # of external content treats a connector's own results as the same
    # destination.
    "mcp_tool_permissions_v1": True,
    # Connector catalog and imports (connectors plan, C4): mcp.catalog.list/add
    # (catalog shipped with the Engine, `added` per entry, `next` sign_in |
    # connect), mcp.import.scan/apply (Claude Desktop, Claude Code, Cursor,
    # VS Code, Codex or a pasted JSON; only marked servers are created),
    # mcp.project_offers.list/decide (a trusted folder's .mcp.json asked once
    # per server), mcpServer.project_root and url_secret.
    "mcp_catalog_v1": True,
    # Rinari Agency A1: agents with a card (role, instructions, model,
    # permission mode, connectors, daily budget in USD or tokens) and a direct
    # chat (a CHAT session with agent_id, left out of session.list unless
    # asked for by agent_id). agency.agent.list/get/create/update/archive,
    # agency.status (what the Agency card says), agency.agent.changed and
    # usage.report scope "agent" (today's spend over its conversations).
    "agency_agents_v1": True,
    # «Créalo con Rinari»: agency.agent.draft answers {status, job_id} at once
    # and the draft (name, role, instructions, permission_profile) arrives as
    # agency.draft.ready, or agency.draft.failed with a plain message. It uses
    # the owner's default model and creates nothing.
    "agency_draft_v1": True,
    # «Probar» a proposed rule: schedule.rehearse answers {status, job_id} and
    # schedule.rehearsed says what it would do (nothing_new, condition_not_met,
    # would_run with the delivery it would send, blocked, not_rehearsable when
    # its first tool may change something, failed). Nothing is ever sent.
    "agency_rule_rehearsal_v1": True,
    # «Detener a todos»: agency.stop_all cancels the turns of every agent of the
    # profile and pauses their active rules; event agency.stopped.
    "agency_stop_all_v1": True,
    # agency.secret_pasted {session_id}: the owner sent what looks like a key in
    # an agent's chat (memory's credential patterns and the history redactor's).
    # The text is never in the event.
    "agency_secret_warning_v1": True,
    # An agent's own memory in the Agency settings (D-24):
    # agency.agent.memory.list/add; memory.update/forget edit and forget it, and
    # its place_label is the agent's name.
    "agency_agent_memory_v1": True,
    # Rinari Agency A2: teams with posts (sessions with agent_id and team_id), a
    # chief, team connectors and accounts (owner team:ID, also from
    # mcp.catalog.add), team memory (place team, agency.team.memory.*), the
    # office chat (agency.office.*: only @mentions wake, 3 hops, 5
    # mentions, 20 deliveries per chain), errands as the board's queue, one per
    # post at a time (agency.errand.*), team and global budgets
    # (agency.settings.*), a blocked errand waits until agency.errand.retry,
    # templates without accounts (agency.team.template / duplicate),
    # events agency.team.changed, agency.office.message
    # and agency.chain.stopped, and the post tools office.say, errand.create,
    # errand.review and board.list.
    "agency_teams_v1": True,
    # D-29 / D-30: a post's prompt names its team, `team.members` says who is
    # free, `office.wait` parks a mention until a teammate posts in the chain
    # (agency.chain.stopped reasons wait_expired and wait_cancelled), an
    # errand's prompt carries the office, and an agent's direct chat can leave
    # an errand to a team and is told there when it is delivered.
    "agency_team_awareness_v1": True,
    # The board's caps after review: 3 office.say per turn, 3 returns per
    # errand, mentions count for the 20 deliveries of a chain, the Engine's
    # notices (office message `system` + `notice`, worded by the app) never
    # release a wait, «Detener a todos» halts the board until agency.resume
    # (or an owner's message, errand or retry), and agency.chain.stopped
    # reasons too_many_returns, no_chief and could_not_start.
    "agency_board_v2": True,
    # Agency audit (2026-10-21): 8 hops per chain (D-31); a stopped chain
    # leaves an office message (system, author_kind "system", notice {kind:
    # stopped, reason, detail?, chain_id}) and agency.chain.stopped carries
    # message_id; agency.chain.dismiss {team_id, message_id? | chain_id?};
    # office.say answers woken / not_woken (reasons too_many_hops,
    # too_many_mentions, already_woken, stopped_by_owner,
    # not_in_team, unknown_name, ambiguous_name with candidates) and an @ that
    # starts exactly one teammate's name wakes them; a delivery wakes only the
    # agent that asked (a review turn in its post, origin agency_delivery);
    # office notice kind "left" {agent, chief}; agency.status session_ids,
    # stopped and waiting_for_owner {errands, chains}; agency.resume restores
    # what the stop blocked and paused (restored_errands, resumed_rules);
    # agency.agent.archive leaves its teams and pauses its rules (left_teams,
    # paused_rules), agency.agent.unarchive, agency.agent.list {archived};
    # agency.agent.get sessions carry agency {kind: direct | post |
    # former_post | rule_run | child | other, ...}; agent card soul_id (D-34,
    # an agent never speaks with Rinari's Soul); posts see the agent's
    # connectors and accounts plus the team's (D-33); schedule task
    # deliver_to {kind: office, team_id} | {kind: agent, agent_id, team_id}
    # and paused_by; agency.templates.list {language?} and
    # agency.team.from_template {template_id, language?, model?, name?}; the
    # direct chat's office.say {team, text}; an agent's conversations never
    # reach the Engine's home (policy rule engine_home); office.wait inside an
    # errand (it stays in progress; reasons wait_expired / wait_cancelled block
    # it); a delivery is posted whole; what a post presents with file.present
    # leaves an office notice {kind: files, items: [{uri | url, name, kind?,
    # mime?, caption?, size_bytes?}]}.
    # Since 2026-10-22 a chain is no longer cut at 20 deliveries: hops (8),
    # one queued turn per agent and chain, 5 mentions per message and the
    # budgets bound it (too_many_deliveries only appears in older notices).
    # One team's life (22-oct): agency.team.stop / agency.team.resume (just
    # that team, as stop_all does; the owner writing in its office resumes it;
    # agency.team.list says `stopped`), agency.team.archive also cuts its turns
    # and pauses the rules that work for it (paused_rules), agency.team.unarchive
    # resumes them, agency.team.list {archived: true}, and agency.team.delete /
    # agency.agent.delete remove an archived team or agent with its
    # conversations, rules and memory. Since 0.4.6 the owner acting in a team
    # of a profile «Detener a todos» halted resumes that team alone, and
    # agency.team.list adds `halted` (nothing of the team starts now).
    "agency_audit_v1": True,
    # How a team works on its own (replan 22-oct, phases 2 to 4): the team's
    # `manual` (agency.team.update patch, read by every post); routines
    # (agency.routine.list / agency.routine.create {team_id, agent_id, name,
    # schedule, prompt}: an agent's rule in its post); flows
    # (agency.flow.list / save {team_id, flow: {id?, name, description, steps:
    # [{name, agents, instructions, approval: auto | chief | owner}]}} / delete /
    # start {team_id, flow_id, input} / agency.flow.run.cancel {run_id}; an
    # errand of a run carries production_run_id and flow_step; office notices
    # {kind: flow, state: started | step | done, flow, step?, run_id}); and
    # agency.team.overview {team_id}: members, routines, flows and runs, the
    # board's counts, recent activity and spend today and over 7 days. A routine's
    # `last` is its newest run: status, `reason` (string or null, the run's own:
    # why it ended so, «not delivered: …» too), finished_at, summary, session_id.
    # Since 0.4.6 a run keeps the flow as it was when it started (its name,
    # steps, doers and approvals: editing or re-saving the flow reaches only
    # later runs), and a step saved with no approval is the chief's to approve.
    "agency_team_work_v1": True,
    # A scheduled task's `notify` (all | problems | none, default all): how much
    # its runs notify the owner; every schedule.run.* event and the run's turn
    # origin carry it (owner, 22-oct).
    "schedule_notify_v1": True,
    # soul.settings.get/set: character intensity (minimal | balanced | full),
    # separate from Soul selection; bundled default Soul 4.0.
    "soul_character_intensity_v1": True,
    # presence.get/set: Presencia, the one continuous conversation with Rinari.
    # It is a chat with lineage_kind "presence", absent from session.list, that
    # cannot be closed, archived or deleted.
    "presence_v1": True,
    # Presencia's hands (plan 0.4.6 §9.2): her on-demand chat.* tools open,
    # write to, stop and watch the owner's chats (origin source "presence"),
    # a watched chat's report wakes her (source "chat_report"), and she leaves
    # an Agency chief an errand signed Rinari. presence.get/set carry
    # chat_permissions: "full-access" (default) | "project".
    "presence_hands_v1": True,
    # Presencia's autonomy (idea-presencia §5): presence.orders.list,
    # presence.order.update/delete, presence.inbox.list/seen,
    # presence.actions.list, presence.action.undo; presence.get/set carry
    # autonomy (paused, quiet_hours, caps, pulse); events
    # presence.autonomy.changed and presence.attention.
    "presence_autonomy_v1": True,
    # «Rinari atiende tus mensajes» (plan 0.4.6 §11.2): presence.messages.get/set,
    # presence.inbox.signal (the host's page inboxes; `environment` {id, name}
    # when the page is open on another computer than this Engine's),
    # presence.proposal.resolve, the message.received event and presence.get's
    # `messages`.
    "presence_messages_v1": True,
    # session.turn.start / steer `context {session_id}`: the chat the owner has open
    # (side panel, @Rinari); Presencia's turns also name the owner's window.
    # autonomy.note tells the owner from any turn of hers (presence.note).
    "turn_context_v1": True,
    # Conversation by voice (idea-conversacion.md): voice.catalog.get,
    # voice.settings.get/update, voice.target.resolve, voice.call.start/get/
    # signaling.get/client_ready/control/hang_up, voice.transcript.list,
    # voice.voice.design, voice.usage.get; events voice.call.updated,
    # voice.transcript.updated, voice.usage.updated, voice.delegation.updated,
    # voice.approval.asked.
    "voice_conversation_v1": True,
    # The second voice layer (V5) and the drafted voice (V4): ElevenLabs keeps
    # its key in voice.key.set/clear, lists the user's voices (voice.voices.list,
    # voice.voices.preview) and relays its WebSocket's events (voice.call.relay,
    # command and event); voice.voice.suggest drafts a voice from the Soul.
    "voice_layers_v2": True,
    # Her voice notes with a voice of their own (voice settings `notes`):
    # voice.notes.test says a short sample; voice.voices.list also gives the
    # ElevenLabs models of the user's account.
    "voice_notes_v1": True,
    "desktop_v1": True,
    # Level 3 of the hands (computer use): desktop.snapshot/click/type/key/
    # scroll/drag/clipboard, and desktop.set confirm_irreversible.
    "desktop_hands_v1": True,
    # «Arma tu equipo con Rinari»: agency.team.draft turns a description into a
    # proposal (or up to three questions) with the default or a chosen model,
    # answered by agency.team_draft.ready / .failed; agency.team.check
    # normalizes an edited proposal; agency.team.apply creates it all at once
    # (agents, reuse of the owner's own, team, chief, project, trusted work
    # folders, flow, routines) and undoes it on failure; agency.team.setup.get
    # / .resolve keep its «To get started» list. Routines of kind "flow" start
    # a flow with no model. Since 0.4.6 a reused read-only agent as the chief
    # keeps its card: only its post in the new team works in the project
    # (workspace), and agency.agent.update moves the posts' mode only when the
    # card's mode changes.
    "agency_team_builder_v1": True,
    # A piece of a team's «To get started» list is done when its connector works
    # (signed in if it needs it, connected, its tools listed), not when it is
    # added. The Engine settles it by itself when it sees that, and says so with
    # agency.team.changed. `connector` in a piece is the one chosen for it:
    # assigned with agency.team.setup.resolve (the piece stays pending until that
    # one works), or an installed one the plan uses that misses its sign-in (also
    # in `pending` of agency.team_draft.ready and agency.team.check). The account
    # of another agent or team is refused.
    "agency_setup_ready_v1": True,
    # Plan «Entornos» (E1). The hello's `environment` {id, name, name_set,
    # public_key}: the random id of <home>/home-id (home_id stays the digest of
    # the path), a name (environment.update, environment.changed) and the public
    # half of the environment's X25519 key, created with it.
    "environment_identity_v1": True,
    # host.declare {kind: desktop | gateway | cli, name?, channels?, server?:
    # {name, online, channels?}, browser?} and host.get: what the host has at
    # hand, declared again when it changes. The Engine says from it what it
    # cannot do here and where it can.
    "host_declaration_v1": True,
    # `via` {window: desktop | mobile | web | telegram | whatsapp | discord,
    # device?, label?} on session.turn.start, operation.start and
    # session.turn.steer: kept in the message's origin and in turn.started.
    "message_via_v1": True,
    # Live events that are stored carry their `seq` in the session, so a window
    # asks session.events from the last one it saw after a cut.
    "live_event_seq_v1": True,
    # session.created {session}: every conversation, whoever created it.
    "session_created_v1": True,
    # session.list: each session's `running` and `waiting` {approvals,
    # questions}, `cursor` / `next_cursor` pages and `changed_since`.
    "session_list_status_v1": True,
    # session.list {query}: those whose title, project or folder has its words, in any
    # order, whatever their accents and case; never what their messages say.
    "session_list_query_v1": True,
    # approval.list {session_id?}: the approvals waiting now with their card;
    # approval.requested carries requested_at / expires_at (an hour, like a
    # question); an answer after one closed gets the decision that won.
    "approval_list_v1": True,
    # environment.renew: a new id and key pair for this environment, keeping
    # its name and its secrets (the OS store still reads the old id's
    # entries). A Gateway asks for it when one id reaches it from two machines.
    "environment_renew_v1": True,
    # The chat's native tools in channel turns, when the binding grants them:
    # channel.info / send / edit / react / poll (on demand, named in the prompt).
    "channel_native_tools_v1": True,
    # operation.start takes `command` like session.turn.start (`/learn`, a skill).
    "operation_command_v1": True,
    # operation.start {when_busy: "queue"}: while another turn runs in the
    # conversation the operation waits (state "queued") and starts next with its
    # own turn id and channel; operation.cancel or session.queue.clear drop it
    # with turn.cancelled {queued: true}. For a conversation several chats share.
    "operation_queue_v1": True,
    # mcp.content_trust.set {name, own_content}: a server whose results are the
    # owner's own content does not raise the guard of external content.
    "mcp_content_trust_v1": True,
    # owner.deliver in every conversation, through the ChannelBroker with the
    # binding "owner"; when the host cannot reach a chat it says why.
    "owner_delivery_v1": True,
    # channel.resolve may answer {accepted: true, delivery_id}; the host then
    # reports channel.delivery.report {delivery_id, status: delivered | failed,
    # reason?}; a failure leaves channel.delivery.failed in the conversation.
    "channel_delivery_report_v1": True,
    # «No leído» in the Engine (plan «Entornos», D13). Each conversation has
    # read_seq and result_seq (in session.list / get / created, with `unread`).
    # session.read {items: [{session_id, seq}]} only moves read_seq forward,
    # never past the conversation's last event. A message of the owner
    # (session.turn.start, steer, operation.start interactive | owner_channel)
    # reads what it had. Every change: session.unread.changed {items:
    # [{session_id, read_seq, result_seq, unread}]}, for every window.
    "session_read_v1": True,
    # session.history: a page is of the messages that can be shown, whatever was
    # forgotten between them, and `visible_total` says how many those are.
    "session_history_visible_v1": True,
    # A deleted conversation leaves no file that nobody can reach. session.delete
    # and conversation.delete say in `files` how many went (`removed`), how many
    # could not go now and go later (`pending`: one open in a program), and where
    # some stay (`kept` [{path, in_use}]): its downloads, unless `cascade`, a chat
    # folder with something in it, unless session.delete's `delete_files` (never
    # implied by `cascade`), and what something else uses (`in_use`). Deleting an
    # agent, a team or a project keeps those folders and says so in `files`.
    "session_delete_files_v1": True,
    # Plan «Entornos» E6a (D16-D20): errands between environments. host.declare
    # takes `environments` [{id, name, online}], and then a turn may call
    # environment.errand (on demand): the Engine keeps it and asks its host with
    # channel.requested (binding `environment`). In the environment asked the
    # host calls environment.errand.start; its turn has origin `environment`,
    # and its end is environment.errand.finished. The host passes the report
    # back with environment.errand.report, which wakes the conversation.
    # environment.errand.list / .get let a host that restarts catch up.
    "environment_errand_v1": True,
    # idea-presencia §7.2, RC-17: Presencia on a server uses a computer directly.
    # The computer's owner turns it on there (environment.update `direct`; the
    # identity says `direct`). host.declare's environments take `direct`, and
    # then Presencia's conversation may call environment.use (on demand): the
    # host gets channel.requested (binding `environment`, tool environment.use)
    # and answers with the result. On the computer the host calls
    # environment.tool.run, which runs the tool in a conversation of its own
    # with that computer's permissions; its end is environment.tool.finished.
    # A call nobody waits for any more emits channel.cancelled here, and the
    # host stops that use there with environment.tool.cancel.
    "environment_direct_v1": True,
    # Plan «Entornos» E6b (D21, D22, R24, R29, R31): continue a conversation in
    # another environment. session.export writes a package (artifact
    # `exports/<export_id>.zip`) after its check, session.import makes the
    # conversation from it (repeatable by export_id), session.import.check says
    # beforehand whether the project and the model are there, and
    # session.continued links the one that stays. presence.adopt and
    # presence.release move Presencia: the one that stops being it becomes a chat.
    "session_continue_v1": True,
    # Plan «Entornos» E7b (section 15, D24 to D29): your library follows you. The
    # Gateway leads each cycle: library.outbox / .pack / .accept / .acknowledge /
    # .changes / .apply, and library.changed says when to look. library.view is
    # «Tu biblioteca»; instructions.global.get / .set edit ~/.rinari/RINARI.md.
    # One capability per library version: an older hub refuses kinds it lacks.
    "library_sync_v1": True,
    # Plan «Entornos», E7c (D30, D31): secret.export / secret.import copy a typed
    # key sealed for another environment; mcp.auth.callback takes a sign-in's
    # callback that the host heard on its own computer.
    "secret_copy_v1": True,
    "oauth_relay_v1": True,
    # The same for a subscription login (D31): provider.auth.start {relay: true}
    # opens no listener here and answers its redirect_uri; the host listens on
    # its own computer and passes the query with provider.auth.callback.
    "provider_auth_relay_v1": True,
    # Stop means stop (0.4.6): Presencia turned off (presence.set enabled false)
    # starts no turn in her conversation but the owner's own typing. A channel
    # message (operation.start with a channel, or memory_origin other than
    # interactive) is refused with PRESENCE_OFF; a scheduled run there ends
    # blocked with reason "presence_off"; reports and deliveries wait and reach
    # her once she is on again. A scheduled run whose task was cancelled,
    # switched off or deleted while it waited in a queue never starts.
    "presence_off_v1": True,
    # session.permission.set and session.mode.set reach a running turn: each
    # tool call is judged, and runs, with the permissions the session has at
    # that moment. An approval still waiting that they refuse is withdrawn:
    # approval.resolved {decision: "deny", reason: "permission_changed"}.
    "permission_live_v1": True,
    # «Allow for this conversation» binds where the rule is: an irreversible
    # action on this PC to its effect and app, a write or a command outside the
    # project to the folders it writes to or runs in (a file in the home folder
    # to that file); a different action, app or folder asks again. Such a card
    # (approval.requested) carries grant_target (`effect|app`, or the folders,
    # one per line),
    # and a desktop action's card its target `effect|what — app`. A grant kept
    # from before is bound to the first call it covers. schedule.grant keeps
    # the card's rule_id and binding (optional approval_id picks the card).
    "grant_binding_v1": True,
    # Presencia's replies keep where they go: an approved one whose
    # conversation changed goes back to pending (error says what changed), and
    # one whose send is not known is `unconfirmed` (never resent on its own).
    # presenceReply.destination; presence.proposal.resolve takes mark_sent, and
    # send/discard on an unconfirmed reply.
    "presence_reply_check_v1": True,
    # An approval nobody answered within the hour pauses a turn the owner's
    # conversation waits for: approval.expired carries paused: true and the
    # turn ends turn.stopped {reason: "approval_expired", recoverable: true,
    # details.stop.approval}. A goal pauses with that reason; a conversation
    # another one opened is `waiting`. Other work goes on without the step.
    "approval_pause_v1": True,
    # A scheduled run says what it did and where its result went, apart:
    # schedule.run.completed and a run (scheduledRun) carry `problem`, whether
    # its end is something to tell a task that tells only problems. `completed`
    # still means that the work ran: with a failed delivery it is a problem.
    # A run also has its phases, files, verification, what is left open and its
    # deliveries; schedule.run.get gives its whole result. A delivery that did
    # not arrive is sent again with schedule.delivery.retry (never the work;
    # `confirmed` for one that may have arrived) or taken as arrived with
    # schedule.delivery.confirm; schedule.delivery.updated says how it went.
    "schedule_delivery_v1": True,
    # What a scheduled task does in a conversation is not the owner asking: a
    # harness note says who sent the message, it is neither the conversation's
    # goal nor its title, and the owner's steps stay as they were (a list of its
    # own lasts while it runs). A task may set `use_last_result`: each run gets,
    # as data, what the last one that went well made. Off by default.
    "schedule_continuity_v1": True,
    # When a task runs, whole: one that cannot run by itself is never `enabled`
    # and `off_reason` says why (paused | time_passed | never_runs, a cron for a
    # day that does not exist: refused when created or edited). A task gives its
    # `next_runs` (three, in the clock of the Engine's machine, whose `timezone`
    # comes with schedule.list/get), its `active_run` and its `last_result_run`;
    # schedule.preview gives the times of a schedule before it is saved.
    # schedule.run_now always runs and moves nothing.
    "schedule_times_v1": True,
    # A task's history stays short and says all of it: times skipped in a row for
    # the same reason are one run (`times`, `since`), one after a gap says how many
    # it `missed`, and past the last 200 only the runs that may still be needed are
    # kept. A problem (`unseen`, `unseen_problems` on the task) is, until a client
    # says with schedule.seen that the owner was shown it. schedule.runs goes back
    # with `cursor`; schedule.get gives how the last ones went, in numbers (`stats`).
    "schedule_history_v1": True,
    # A list of models that says what each one is worth. A model's view carries
    # `selectable` and `selection` {reason, verified, actions, uses}, where it
    # came from (origin, listed_at, unlisted_at) and how its last real call went
    # (last_check, last_success_at). `availability` stays for older clients. A
    # provider's view says how old its list is (catalog) and how many of its
    # models can be chosen (selectable_count). model.list, provider.list and the
    # snapshot (models_revision) carry the revision of all that: model.list with
    # known_revision answers `unchanged` when nothing did.
    "model_catalog_v1": True,
    # governor.compact carries summary_model_missing: true in the one
    # compaction that found the chosen summary model deleted and took it out.
    "compaction_model_missing_v1": True,
    # What a conversation was allowed («in this conversation»): session.grants.list
    # {ref} (what each grant covers, the machine that runs it, where it came from and which
    # conversations got a copy) and session.grants.revoke {ref, id | all: true}. It
    # holds before the next tool call, also in a running turn and in the copies, and
    # session.grants.changed {session_id, change: "revoked", ids} tells each of them.
    "session_grants_v1": True,
    # approval.requested and the cards of approval.list carry `operation`, read from
    # the call that waits: action, resource, machine (the environment that runs the
    # call), reaches (the other machines a command connects to, only then) and
    # durations (what each answer allows, for how long, and whether the conversations
    # opened from this one get it). The text fields stay as they were.
    "approval_operation_v1": True,
    # session.permission.get/set, session.mode.set and their events carry
    # `permissions`: profile (the one chosen), effective (the one in force),
    # restricted_by ("mode" in PLAN and REVIEW) and applies (now, next_tool of the
    # turn that runs, or next_turn). session.create refuses an unknown profile with
    # the valid names, like session.permission.set.
    "permission_state_v1": True,
    # approval.resolve says whether this answer was the one that counted: `applied`,
    # and when it was not the `reason` (answered, timeout, turn_cancelled,
    # permission_changed, engine_restarted), also for one of an Engine that ended.
    "approval_late_v1": True,
    # session.resume_view.get: what a conversation goes on with after an interruption or a
    # long pause with work left, as codes and data; null when nothing was left.
    "session_resume_view_v1": True,
    # model.test says what it found of each thing in `test` (checks: reached, signed_in,
    # listed, answered, tools; each yes, no, unknown or not_tried, with its reason), and
    # a model's view keeps the last one in `last_test`, with its date. A model whose
    # answers are works (pictures, sound, video, embeddings) is never asked for one:
    # `ok` is false there, with answered not_tried, and that is no failure.
    "model_test_checks_v1": True,
    # What a call to a model that failed says, in the details of its error. `refused`:
    # what its provider refused, the `request` (for what it says), the `route` (nothing
    # answers at that address; provider_error_code is MODEL_NOT_FOUND there too) or the
    # `model` (it does not have it, by its own words: model_missing). `retry_at`: from
    # when it may be asked again, as it said (UTC). model.fallback with `skipped`,
    # `skipped_model` and `skip_reason` (tools, images, window, unlisted, provider_off,
    # not_for_text, or `failed`, when it could not summarize the conversation to go on
    # with it; `skip_message` is what went wrong): the fallback cannot go on with this
    # turn, and `to_model` is the model that stays. Without `skipped`, it answers again
    # from the start, as after model.retrying. And how each attempt went, in model.retrying
    # (wait_source, transport, duration_ms), model.fallback (attempts, waited_s, and those
    # two) and model.failed (category, attempt, requests, waited_s, transport).
    "model_failures_v1": True,
}


def home_id(home) -> str:
    """Stable identity of an Engine home: a digest of its resolved path.

    It changes only when the home moves; `engine_instance_id` changes on every
    start. Clients use it to namespace presentation state (layouts, anchors)
    so two homes never share it. Not a secret and not reversible in practice.
    """
    from pathlib import Path

    resolved = str(Path(home).expanduser().resolve())
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
