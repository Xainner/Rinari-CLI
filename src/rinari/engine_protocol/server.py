"""Engine server: protocol methods bound to application services.

Slice 1: handshake info, session list/get/create/open, RuntimeSnapshot.
Slice 2: live turns (start/cancel with streaming events), approval
roundtrips, provider/model reads. Envelope contract is unchanged.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import math
import secrets
import threading
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any

from rinari import presence, presence_messages
from rinari.application import model_selection, vision
from rinari.application.model_catalog import CatalogUpdate, why_no_list
from rinari.application.project_service import default_permission
from rinari.application.provider_service import AddProviderInput
from rinari.application.services import ServiceContainer
from rinari.application.session_files import total_files
from rinari.application.session_service import (
    EVENT_SESSION_FORKED,
    SESSION_STATE_ARCHIVED,
    SESSION_STATE_CLOSED,
    chosen_profile,
)
from rinari.browser import profiles
from rinari.cli.serializers import list_update_dict, model_dict, provider_models_dict
from rinari.engine_protocol import permissions, protocol
from rinari.engine_protocol.diagnostics import RequestLog
from rinari.engine_protocol.diagnostics import collect as collect_diagnostics
from rinari.engine_protocol.dispatcher import EngineDispatcher
from rinari.engine_protocol.ecosystem import mcp_row_view, plugin_row_view, tool_row_view
from rinari.engine_protocol.elsewhere import Elsewhere
from rinari.engine_protocol.environments import parse_via
from rinari.engine_protocol.errors import (
    ENGINE_ERROR,
    INVALID_PARAMS,
    TURN_RUNNING,
    EngineProtocolError,
)
from rinari.engine_protocol.flow import collect_flow
from rinari.engine_protocol.frames import PAGE_BUDGET_BYTES, newest_within
from rinari.engine_protocol.messages import event, hello
from rinari.engine_protocol.observability import (
    clamp_read_bytes,
    context_view,
    usage_from_events,
)
from rinari.engine_protocol.pty import EnginePtyService
from rinari.engine_protocol.reading import OWNER_ORIGINS
from rinari.engine_protocol.snapshots import (
    build_snapshot,
    message_to_dict,
    provider_to_dict,
    session_to_dict,
)
from rinari.engine_protocol.turns import TurnManager
from rinari.engine_protocol.workspace import InvalidGitError, git_diff, git_files
from rinari.models.router import ModelRouter
from rinari.projects.detector import is_home_root
from rinari.projects.git_head import HEADS
from rinari.shared import open_copies
from rinari.shared.copies import COPIES_DIR, work_tree
from rinari.shared.errors import (
    ConflictError,
    InvalidUsageError,
    NotFoundError,
    PermissionDeniedError,
)
from rinari.soul.store import SoulStore

logger = logging.getLogger(__name__)

#: How long a finished discovery answers for a new one, if nothing changed.
DISCOVERY_KEPT_S = 300
#: The methods that can change what the lists of models and providers show.
_ABOUT_MODELS = frozenset({"library", "model", "models", "provider", "vision"})

_TEXT_EXTENSIONS = {
    ".c",
    ".cc",
    ".cpp",
    ".css",
    ".csv",
    ".go",
    ".h",
    ".hpp",
    ".html",
    ".ini",
    ".java",
    ".js",
    ".json",
    ".jsx",
    ".log",
    ".md",
    ".php",
    ".ps1",
    ".py",
    ".rb",
    ".rs",
    ".sh",
    ".sql",
    ".toml",
    ".ts",
    ".tsx",
    ".txt",
    ".xml",
    ".yaml",
    ".yml",
}
_MAX_ATTACHMENTS = 8
_MAX_ATTACHMENT_BYTES = 512 * 1024
_MAX_ATTACHMENTS_TOTAL_BYTES = 1024 * 1024


def _is_supported_text_file(path: Path) -> bool:
    return path.suffix.lower() in _TEXT_EXTENSIONS or path.name.lower() in {
        "dockerfile",
        "makefile",
        "license",
        "readme",
    }


def _prepare_turn_attachments(
    services,
    session_id: str,
    attachments: list[Any],
    *,
    allow_unconfirmed_vision=False,
    listen: bool = False,
):
    """Import path attachments once, then return model text and image refs.

    The old path-only text helper made a PNG look like an unsupported text
    file and leaked the original path into the model.  Preparation now copies
    every supported file into the session Artifact Store and hands only stable
    references to the turn runtime.
    """
    if not attachments:
        return "", [], []
    from rinari.artifacts.attachments import attachment_prompt, prepare_attachments

    try:
        prepared = prepare_attachments(services.artifacts, session_id, attachments)
    except (OSError, ValueError, RuntimeError) as exc:
        # In engine.log too (plan 0.4.0 #57): the reason with the file's real
        # name, never its content.
        logger.warning("attachment rejected: %s (%d attached)", exc, len(attachments))
        raise EngineProtocolError(INVALID_PARAMS, str(exc)) from exc
    if listen and any(isinstance(item, dict) and item.get("voice") is True for item in attachments):
        # A voice note is read when it arrives (plan 0.4.6 §11.1): its turn's
        # thread listens to it before the model is called.
        from rinari.artifacts.voice_notes import mark_voice_notes

        prepared = mark_voice_notes(attachments, prepared)
    image_refs = [reference for item in prepared for reference in item.images]
    if image_refs:
        from rinari.cli.agent_runtime import _caller_for
        from rinari.models.images import references

        references(services.artifacts, session_id, image_refs)
        from rinari.runtime.vision import visual_status

        decision = visual_status(_caller_for(services, services.sessions.show(session_id)))
        if not decision.available:
            raise EngineProtocolError(
                INVALID_PARAMS,
                decision.reason,
                details={"visual_route": decision.route, "retryable": False},
            )
    return attachment_prompt(prepared), image_refs, [item.reference() for item in prepared]


#: Files in a folder that declare commands to run (plan 0.4.0 #60). Rinari runs
#: the hooks once the folder is trusted; the MCP files are other tools' (Rinari
#: keeps its project servers in its own database), but a folder that brings
#: them, like one cloned from the internet, deserves a look before trusting.
_HOOK_FILES = (".rinari/hooks.json",)
_MCP_FILES = (".mcp.json", ".rinari/mcp.json", ".vscode/mcp.json", ".cursor/mcp.json")


def _runs_commands(root: Path) -> dict[str, bool]:
    def present(names: tuple[str, ...]) -> bool:
        return any((root / name).is_file() for name in names)

    return {"has_hooks": present(_HOOK_FILES), "has_mcp": present(_MCP_FILES)}


#: How much of a command's output a timeline page carries per stream (#91);
#: the rest is one click away (`session.tool.output`, «Ver completo»).
TIMELINE_STREAM_CHARS = 1_000
#: What a page of persisted turns weighs at most, besides its newest turn.
TIMELINE_PAGE_BYTES = 500_000
#: Each long text inside a call's arguments, as the page shows them: the
#: path or the command stay whole, a file's content is cut.
TIMELINE_ARGUMENT_CHARS = 300
#: How long a deletion removes files while the client, and the other requests,
#: wait; what takes longer goes on in the background (`SessionFiles`).
DELETED_FILES_S = 2.0


def _shorten(value: Any, limit: int, depth: int = 0) -> tuple[Any, bool]:
    """`value` with every string longer than `limit` cut; and whether any was."""
    if isinstance(value, str):
        return (value[:limit] + "…", True) if len(value) > limit else (value, False)
    if depth > 6:
        return value, False
    if isinstance(value, dict):
        cut = False
        result = {}
        for key, item in value.items():
            result[key], was = _shorten(item, limit, depth + 1)
            cut = cut or was
        return result, cut
    if isinstance(value, list):
        pairs = [_shorten(item, limit, depth + 1) for item in value]
        return [item for item, _ in pairs], any(was for _, was in pairs)
    return value, False


def _shorten_arguments(text: Any) -> Any:
    """The display copy of a call's arguments (a JSON string) with long texts cut."""
    if not isinstance(text, str) or len(text) <= TIMELINE_ARGUMENT_CHARS:
        return text
    try:
        parsed = json.loads(text)
    except ValueError:
        return text[: TIMELINE_ARGUMENT_CHARS * 2] + "…"
    shortened, _ = _shorten(parsed, TIMELINE_ARGUMENT_CHARS)
    return json.dumps(shortened, ensure_ascii=False)


def _lighten_for_timeline(payload: dict[str, Any]) -> None:
    """What the desktop never reads from a stored turn stays out of the page.

    `observation` is the text the model saw (the bulk of the database); the
    desktop shows `result` and `presentation`. Command output and long tool
    data are capped and the cut is flagged (`page_truncated`, not the tool's
    own `truncated`), so the view offers them whole through
    `session.tool.output`. What is said elsewhere in the page (ids, the
    arguments of a call, a subagent's objective) is said once.
    """
    payload.pop("observation", None)
    # The whole arguments are the record's (#91); the page shows `arguments`.
    payload.pop("full_arguments", None)
    # Said once per turn, not per item: the turn carries its ids, and nothing
    # reads the folder of each event nor the id of the model's result.
    for key in ("session_id", "turn_id", "workspace_root", "result_id"):
        payload.pop(key, None)
    event = payload.get("event")
    if event == "agent.activity":
        # A subagent's objective is in its `agent.started`; its events are its work.
        payload.pop("objective", None)
        event = payload.get("child_event")
    if event in ("tool.started", "tool.completed", "tool.failed", "tool.cancelled"):
        # The arguments are said once, in `tool.requested`.
        payload.pop("arguments", None)
    elif "arguments" in payload:
        payload["arguments"] = _shorten_arguments(payload["arguments"])
    if isinstance(event, str) and event.startswith("governor.") and event != "governor.compact":
        # The view shows the governor's action and reason, not its counters.
        payload.pop("governor", None)
        payload.pop("usage", None)
    if event == "turn.changes.completed" and isinstance(payload.get("files"), list):
        # The diff comes whole from `turn.changes.review` when it is opened.
        payload["files"] = [
            {key: value for key, value in item.items() if key != "diff"}
            if isinstance(item, dict)
            else item
            for item in payload["files"]
        ]
    presentation = payload.get("presentation")
    if isinstance(presentation, dict):
        for stream in ("stdout", "stderr"):
            text = presentation.get(stream)
            if isinstance(text, str) and len(text) > TIMELINE_STREAM_CHARS:
                presentation = {
                    **presentation,
                    stream: text[:TIMELINE_STREAM_CHARS],
                    "page_truncated": True,
                }
        if "data" in presentation:
            data, cut = _shorten(presentation["data"], TIMELINE_STREAM_CHARS)
            if cut:
                presentation = {**presentation, "data": data, "page_truncated": True}
        payload["presentation"] = presentation


def _encode_list_cursor(record: Any) -> str:
    raw = json.dumps([record.last_active_at, record.id]).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_list_cursor(value: Any) -> tuple[str, str] | None:
    if value is None:
        return None
    try:
        last, ref = json.loads(base64.urlsafe_b64decode(str(value).encode("ascii")))
    except (ValueError, TypeError, UnicodeError):
        raise EngineProtocolError(INVALID_PARAMS, "Param 'cursor' is not valid.") from None
    if not isinstance(last, str) or not isinstance(ref, str):
        raise EngineProtocolError(INVALID_PARAMS, "Param 'cursor' is not valid.")
    return last, ref


class EngineServer:
    def __init__(self, services: ServiceContainer, user_home: Path | str | None = None) -> None:
        self._services = services
        # Fresh per boot: sequential process ids may repeat after a
        # restart, so desktops must scope destructive preconditions to it.
        self._engine_instance_id = secrets.token_hex(16)
        self._requests = RequestLog()
        self._home_id = protocol.home_id(services.ctx.home)
        home = Path(user_home) if user_home is not None else None
        self._user_home = home
        self._turns = TurnManager(services, user_home=home)
        from rinari.engine_protocol.environments import EnvironmentIdentity

        # Where this Engine lives and who hosts it (plan «Entornos», E1).
        self._environment = EnvironmentIdentity(services.ctx.home, services.credentials)
        self._host = services.host
        self._turns.host = self._host
        from rinari.engine_protocol.reading import ReadMarks

        # «No leído» lives here and is shared by every window (D13).
        self._reading = ReadMarks(services, self._turns.emit_external)
        self._turns.on_result = self._reading.result
        # Errands between environments (E6a): what died with the last process
        # is interrupted, and the host learns it with environment.errand.get.
        self._turns.here = self._errand_here
        self._turns.errands.here = self._errand_here
        self._turns.errands.recover()
        # Presencia on a server uses this computer only when the owner allows it here.
        self._turns.direct.here = self._errand_here
        self._turns.direct.allowed = lambda: bool((self._environment_info() or {}).get("direct"))
        # Presencia opens chats the way session.create does (plan 0.4.6 §9.2).
        self._turns.hands.create_session = self._session_create
        # Every window lists a conversation as soon as it exists, whoever made it.
        services.sessions.created_listeners.append(
            lambda record: self._turns.emit_external(
                event("session.created", {"session": session_to_dict(record)})
            )
        )
        # Whoever read a provider's list (Settings, start-up, a turn that needed
        # a context window), its news reaches every window once.
        services.models.catalog.on_changed = lambda reason, provider, details: self._models_changed(
            reason, provider.id, provider=provider.alias, **details
        )
        self._pty = EnginePtyService(
            self._turns.emit_external,
            home=home,
            resolve_session=self._services.sessions.show,
        )
        self._dispatcher = EngineDispatcher()
        self._dispatcher.after = self._tell_models
        self._models_told = services.ctx.catalog_repo.revision()
        self._model_jobs: dict[str, dict[str, Any]] = {}
        self._model_jobs_lock = threading.Lock()
        # GitHub reads in flight for repo.status (#82), by (root, branch).
        self._repo_refreshing: set[tuple[str, str]] = set()
        self._repo_lock = threading.Lock()
        # session.summary.changed, coalesced per session (#82).
        self._summary_pending: set[str] = set()
        # Broker del browser nativo (documento 03 §5). El bridge existe siempre;
        # lo que decide si hay browser nativo es que un host se registre. Un
        # Engine sin host de escritorio no cambia de comportamiento.
        from rinari.browser.registry import BrowserRegistry
        from rinari.engine_protocol.browser_host import BrowserHostBridge

        self._browser_host = BrowserHostBridge(self._turns.emit_external, self._engine_instance_id)
        self._browser_registry = BrowserRegistry(self._browser_host, self._services.ctx.home)
        self._turns.set_browser_registry(self._browser_registry)

        self._dispatcher.register("engine.info", self._engine_info)
        self._dispatcher.register("environment.get", self._environment_get)
        self._dispatcher.register("environment.update", self._environment_update)
        self._dispatcher.register("environment.renew", self._environment_renew)
        self._dispatcher.register("host.declare", self._host_declare)
        self._dispatcher.register(
            "host.get",
            lambda params: {"host": self._host.get(), "delivery": self._host.delivery()},
        )
        self._dispatcher.register("approval.list", self._approval_list)
        self._dispatcher.register("engine.diagnostics", self._engine_diagnostics)
        self._dispatcher.register("browser.view.get", self._turns.browser_view)
        # `host.browser.*` no está en la allowlist del preload: sólo el
        # supervisor de main puede emitirlos (§5.2).
        self._dispatcher.register("host.browser.register", self._browser_host.register)
        self._dispatcher.register("host.browser.unregister", self._browser_host.unregister)
        self._dispatcher.register("host.browser.reply", self._browser_host.reply)
        self._dispatcher.register("host.browser.event", self._browser_host.event)
        self._dispatcher.register("browser.context.get", self._browser_context_get)
        self._dispatcher.register("browser.control.set", self._browser_control_set)
        self._dispatcher.register("browser.context.prepare", self._browser_context_prepare)
        self._dispatcher.register("browser.external.open", self._browser_external_open)
        self._dispatcher.register("target.list", self._target_list)
        self._dispatcher.register("target.add", self._target_add)
        self._dispatcher.register("session.list", self._session_list)
        self._dispatcher.register("session.get", self._session_get)
        self._dispatcher.register("session.create", self._session_create)
        from rinari.engine_protocol.desktop import DesktopWorkspace

        self._desktop = DesktopWorkspace(self)
        self._followup_accept_lock = threading.Lock()
        from rinari.engine_protocol.preview import WebPreviews

        self._previews = WebPreviews(self._desktop)
        from rinari.engine_protocol.processes import DesktopProcesses

        self._process_tasks = DesktopProcesses(self)
        from rinari.engine_protocol.schedule import ScheduleRunner

        self._schedule = ScheduleRunner(self)
        # A watched connector job wakes its conversation when it is done (Ideas-2).
        if self._services.job_watches is not None:
            self._services.job_watches.wake = self._turns.wake
        from rinari.engine_protocol.agency import AgencyMethods

        self._agency = AgencyMethods(self)
        self._dispatcher.register("agency.agent.list", self._agency.list)
        self._dispatcher.register("agency.agent.get", self._agency.get)
        self._dispatcher.register("agency.agent.create", self._agency.create)
        self._dispatcher.register("agency.agent.update", self._agency.update)
        self._dispatcher.register("agency.agent.archive", self._agency.archive)
        self._dispatcher.register("agency.agent.unarchive", self._agency.unarchive)
        self._dispatcher.register("agency.agent.delete", self._agency.delete)
        self._dispatcher.register("agency.templates.list", self._agency.templates_list)
        self._dispatcher.register("agency.team.from_template", self._agency.team_from_template)
        self._dispatcher.register("agency.status", self._agency.status)
        self._dispatcher.register("agency.agent.draft", self._agency.draft)
        self._dispatcher.register("agency.stop_all", self._agency.stop_all)
        self._dispatcher.register("agency.agent.memory.list", self._agency.memory_list)
        self._dispatcher.register("agency.agent.memory.add", self._agency.memory_add)
        self._dispatcher.register("agency.team.memory.list", self._agency.team_memory_list)
        self._dispatcher.register("agency.team.memory.add", self._agency.team_memory_add)
        from rinari.engine_protocol.agency_teams import AgencyTeams

        self._teams = AgencyTeams(self)
        self._services.teams.board = self._teams
        self._dispatcher.register("agency.team.list", self._teams.list)
        self._dispatcher.register("agency.team.get", self._teams.get)
        self._dispatcher.register("agency.team.create", self._teams.create)
        self._dispatcher.register("agency.team.update", self._teams.update)
        self._dispatcher.register("agency.team.archive", self._teams.archive)
        self._dispatcher.register("agency.team.unarchive", self._teams.unarchive)
        self._dispatcher.register("agency.team.delete", self._teams.delete)
        self._dispatcher.register("agency.team.stop", self._teams.stop_team)
        self._dispatcher.register("agency.team.resume", self._teams.resume_team)
        self._dispatcher.register("agency.team.join", self._teams.join)
        self._dispatcher.register("agency.team.leave", self._teams.leave)
        self._dispatcher.register("agency.office.list", self._teams.office_list)
        self._dispatcher.register("agency.office.post", self._teams.office_post)
        self._dispatcher.register("agency.errand.create", self._teams.errand_create)
        self._dispatcher.register("agency.errand.list", self._teams.errand_list)
        self._dispatcher.register("agency.errand.review", self._teams.errand_review)
        self._dispatcher.register("agency.errand.cancel", self._teams.errand_cancel)
        self._dispatcher.register("agency.errand.retry", self._teams.errand_retry)
        self._dispatcher.register("agency.team.template", self._teams.template)
        self._dispatcher.register("agency.team.duplicate", self._teams.duplicate)
        self._dispatcher.register("agency.team.overview", self._teams.work.overview)
        self._dispatcher.register("agency.routine.list", self._teams.work.routines_list)
        self._dispatcher.register("agency.routine.create", self._teams.work.routine_create)
        self._dispatcher.register("agency.flow.list", self._teams.work.flow_list)
        self._dispatcher.register("agency.flow.save", self._teams.work.flow_save)
        self._dispatcher.register("agency.flow.delete", self._teams.work.flow_delete)
        self._dispatcher.register("agency.flow.start", self._teams.work.flow_start)
        self._dispatcher.register("agency.flow.run.cancel", self._teams.work.flow_run_cancel)
        self._dispatcher.register("agency.resume", self._teams.resume_params)
        self._dispatcher.register("agency.chain.dismiss", self._teams.dismiss_stopped)
        from rinari.engine_protocol.agency_plan import AgencyPlanner

        self._planner = AgencyPlanner(self)
        self._dispatcher.register("agency.team.draft", self._planner.draft)
        self._dispatcher.register("agency.team.check", self._planner.check)
        self._dispatcher.register("agency.team.apply", self._planner.apply)
        self._dispatcher.register("agency.team.setup.get", self._planner.setup_get)
        self._dispatcher.register("agency.team.setup.resolve", self._planner.setup_resolve)
        self._dispatcher.register("agency.settings.get", self._agency.settings_get)
        self._dispatcher.register("agency.settings.set", self._agency.settings_set)
        from rinari.engine_protocol.resume import ResumeRunner

        self._resume = ResumeRunner(self)
        self._turns.add_observer(self._summary_observe)
        self._services.schedules.on_proposed = lambda payload: self._turns.emit_external(
            event("schedule.proposed", payload)
        )
        self._services.schedules.on_changed = lambda task_id, change: self._turns.emit_external(
            event("schedule.changed", {"task_id": task_id, "change": change})
        )
        # Automatic titles land mid-turn (or on a later turn, when the first
        # attempt failed): clients learn the new title as soon as it is stored.
        self._services.sessions.on_renamed = lambda payload: self._turns.emit_external(
            event("session.renamed", payload)
        )
        self._dispatcher.register("schedule.list", self._schedule.list)
        self._dispatcher.register("schedule.get", self._schedule.get)
        self._dispatcher.register("schedule.create", self._schedule.create)
        self._dispatcher.register("schedule.update", self._schedule.update)
        self._dispatcher.register("schedule.delete", self._schedule.delete)
        self._dispatcher.register("schedule.runs", self._schedule.runs)
        self._dispatcher.register("schedule.run_now", self._schedule.run)
        self._dispatcher.register("schedule.grant", self._schedule.grant)
        self._dispatcher.register("schedule.rehearse", self._schedule.rehearse)
        self._dispatcher.register("schedule.preview", self._schedule.preview)
        self._dispatcher.register("schedule.seen", self._schedule.seen)
        self._dispatcher.register("schedule.run.get", self._schedule.run_get)
        self._dispatcher.register("schedule.delivery.retry", self._schedule.retry_delivery)
        self._dispatcher.register("schedule.delivery.confirm", self._schedule.confirm_delivery)
        self._dispatcher.register("workspace.process.list", self._process_tasks.list)
        self._dispatcher.register("workspace.process.read", self._process_tasks.read)
        self._dispatcher.register("workspace.process.stop", self._process_tasks.stop)
        self._dispatcher.register("workspace.preview.start", self._previews.start)
        self._dispatcher.register("workspace.preview.status", self._previews.status)
        self._dispatcher.register("workspace.preview.stop", self._previews.stop)
        self._dispatcher.register("workspace.preview.list", self._previews.list)
        self._dispatcher.register("session.move", self._desktop.move)
        self._dispatcher.register("workspace.file.read", self._desktop.read)
        self._dispatcher.register("workspace.file.resolve", self._desktop.resolve)
        self._dispatcher.register("workspace.file.watch", self._desktop.watch)
        self._dispatcher.register("workspace.file.unwatch", self._desktop.unwatch)
        self._dispatcher.register("question.list", self._question_list)
        self._dispatcher.register("question.resolve", self._turns.questions.resolve)
        self._dispatcher.register("session.open", self._session_open)
        self._dispatcher.register("session.rename", self._session_rename)
        self._dispatcher.register("session.archive", self._session_archive)
        self._dispatcher.register("session.restore", self._session_restore)
        self._dispatcher.register("session.pin", self._session_pin)
        self._dispatcher.register("session.close", self._session_close)
        self._dispatcher.register("session.delete", self._session_delete)
        self._dispatcher.register("session.branch", self._session_branch)
        self._dispatcher.register("session.fork", self._session_branch)
        self._dispatcher.register("session.children.list", self._session_children_list)
        self._dispatcher.register("session.child.start", self._session_child_start)
        self._dispatcher.register("session.child.integrate", self._session_child_integrate)
        self._dispatcher.register("session.child.discard", self._session_child_discard)
        self._dispatcher.register("session.children.isolation", self._session_children_isolation)
        self._dispatcher.register("session.history", self._session_history)
        self._dispatcher.register("session.timeline", self._session_timeline)
        self._dispatcher.register("session.tool.output", self._session_tool_output)
        self._dispatcher.register("session.mode.set", self._session_mode_set)
        self._dispatcher.register("session.model.set", self._session_model_set)
        self._dispatcher.register("session.permission.get", self._session_permission_get)
        self._dispatcher.register("session.checklist.get", self._session_checklist_get)
        self._dispatcher.register("followup.list", self._followup_list)
        self._dispatcher.register("followup.dismiss", self._followup_dismiss)
        self._dispatcher.register("followup.accept", self._followup_accept)
        self._dispatcher.register("followup.remember", self._followup_remember)
        self._dispatcher.register("session.checklist.clear", self._session_checklist_clear)
        self._dispatcher.register("session.checklist.complete", self._session_checklist_complete)
        self._dispatcher.register("session.goal.get", self._session_goal_get)
        self._dispatcher.register("session.resume_view.get", self._session_resume_view_get)
        self._dispatcher.register("session.goal.set", self._session_goal_set)
        self._dispatcher.register("session.goal.pause", self._session_goal_pause)
        self._dispatcher.register("session.goal.resume", self._session_goal_resume)
        self._dispatcher.register("session.goal.clear", self._session_goal_clear)
        self._dispatcher.register("session.goal.budget", self._session_goal_budget)
        self._dispatcher.register("session.resume.get", self._session_resume_get)
        self._dispatcher.register("session.resume.arm", self._session_resume_arm)
        self._dispatcher.register("session.resume.cancel", self._session_resume_cancel)
        self._dispatcher.register("session.resume.now", self._session_resume_now)
        self._dispatcher.register("resume.settings.get", self._resume_settings_get)
        self._dispatcher.register("models.roles.get", self._models_roles_get)
        self._dispatcher.register("models.roles.set", self._models_roles_set)
        self._dispatcher.register("resume.settings.set", self._resume_settings_set)
        self._dispatcher.register("session.permission.set", self._session_permission_set)
        self._dispatcher.register("session.grants.list", self._session_grants_list)
        self._dispatcher.register("session.grants.revoke", self._session_grants_revoke)
        self._dispatcher.register("session.turn.start", self._owner_message(self._turn_start))
        self._dispatcher.register("session.read", self._reading.handle)
        self._dispatcher.register("environment.errand.start", self._turns.errands.start)
        self._dispatcher.register("environment.errand.report", self._turns.errands.report)
        self._dispatcher.register("environment.errand.list", self._turns.errands.list)
        self._dispatcher.register("environment.errand.get", self._turns.errands.get)
        self._dispatcher.register("environment.tool.run", self._turns.direct.run)
        self._dispatcher.register("environment.tool.cancel", self._turns.direct.cancel)
        # Continue a conversation in another environment (E6b).
        self._elsewhere = Elsewhere(
            self._services,
            self._turns,
            self._environment.describe,
            self._session_create,
            self._presence_view,
        )
        self._dispatcher.register("session.export", self._elsewhere.export)
        self._dispatcher.register("session.import", self._elsewhere.import_)
        self._dispatcher.register("session.import.check", self._elsewhere.import_check)
        self._dispatcher.register("session.continued", self._elsewhere.continued)
        self._dispatcher.register(
            "presence.adopt", self._presence_moved(self._elsewhere.presence_adopt)
        )
        self._dispatcher.register(
            "presence.release", self._presence_moved(self._elsewhere.presence_release)
        )
        self._dispatcher.register("command.list", self._command_list)
        self._dispatcher.register(
            "operation.start",
            self._owner_message(
                self._operation_start,
                lambda params: params.get("memory_origin") in OWNER_ORIGINS,
            ),
        )
        self._dispatcher.register("operation.get", self._operation_get)
        self._dispatcher.register("operation.cancel", self._operation_cancel)
        self._dispatcher.register("session.turn.cancel", self._turn_cancel)
        self._dispatcher.register("session.turn.steer", self._owner_message(self._turn_steer))
        self._dispatcher.register(
            "session.turn.steer_now", self._owner_message(self._turn_steer_now)
        )
        self._dispatcher.register("session.turn.steer.update", self._turn_steer_update)
        self._dispatcher.register("session.turn.steer.cancel", self._turn_steer_cancel)
        self._dispatcher.register("session.turn.steer.promote", self._turn_steer_promote)
        self._dispatcher.register("turn.changes.get", self._turn_changes_get)
        self._dispatcher.register("turn.changes.review", self._turn_changes_review)
        self._dispatcher.register("turn.changes.undo.preview", self._turn_changes_undo_preview)
        self._dispatcher.register("turn.changes.undo", self._turn_changes_undo)
        self._dispatcher.register("approval.resolve", self._approval_resolve)
        self._dispatcher.register("channel.resolve", self._turns.channels.resolve)
        self._dispatcher.register("channel.delivery.report", self._turns.report_delivery)
        self._dispatcher.register("channel.pending", lambda params: self._turns.channels.list())
        self._dispatcher.register("flow.get", self._flow_get)
        self._dispatcher.register("project.init.start", self._project_init_start)
        self._dispatcher.register("session.tool.background", self._session_tool_background)
        self._dispatcher.register("process.orphans.list", self._process_orphans_list)
        self._dispatcher.register("process.orphan.stop", self._process_orphan_stop)
        self._dispatcher.register("process.persistent.list", self._process_persistent_list)
        self._dispatcher.register("process.persistent.stop", self._process_persistent_stop)
        self._dispatcher.register(
            "project.instructions.resolve", self._project_instructions_resolve
        )
        self._dispatcher.register("task.tree", self._task_tree)
        self._dispatcher.register("task.get", self._task_get)
        self._dispatcher.register("verification.latest", self._verification_latest)
        self._dispatcher.register("verification.plan", self._verification_plan)
        self._dispatcher.register("checkpoint.list", self._checkpoint_list)
        self._dispatcher.register("checkpoint.show", self._checkpoint_show)
        self._dispatcher.register("checkpoint.restore", self._checkpoint_restore)
        self._dispatcher.register("project.changes", self._project_changes)
        self._dispatcher.register("project.diff", self._project_diff)
        self._dispatcher.register("project.list_recent", self._project_list_recent)
        self._dispatcher.register("project.list", self._project_list)
        self._dispatcher.register("project.get", self._project_get)
        self._dispatcher.register("project.add", self._project_add)
        self._dispatcher.register("project.update", self._project_update)
        self._dispatcher.register("project.remove", self._project_remove)
        self._dispatcher.register("project.delete", self._project_delete)
        self._dispatcher.register("project.open", self._project_open)
        self._dispatcher.register("project.status", self._project_status)
        self._dispatcher.register("repo.status", self._repo_status)
        self._dispatcher.register("session.summary", self._session_summary)
        self._dispatcher.register("repo.pr.create", self._repo_pr_create)
        self._dispatcher.register("project.intelligence", self._project_intelligence)
        self._dispatcher.register("project.trust", self._project_trust)
        self._dispatcher.register("pty.start", self._pty_start)
        self._dispatcher.register("pty.write", self._pty_write)
        self._dispatcher.register("pty.resize", self._pty_resize)
        self._dispatcher.register("pty.read", self._pty_read)
        self._dispatcher.register("pty.list", self._pty_list)
        self._dispatcher.register("pty.terminate", self._pty_terminate)
        self._dispatcher.register("pty.shells", self._pty_shells)
        self._dispatcher.register("workspace.file.search", self._workspace_file_search)
        self._dispatcher.register("agent.list", self._agent_list)
        self._dispatcher.register("agent.config.get", self._agent_config_get)
        self._dispatcher.register("agent.config.set", self._agent_config_set)
        self._dispatcher.register("model.capabilities", self._model_capabilities)
        self._dispatcher.register("context.compact", self._context_compact)
        self._dispatcher.register("session.events", self._session_events)
        self._dispatcher.register("soul.list", self._soul_list)
        self._dispatcher.register("soul.get", self._soul_get)
        self._dispatcher.register("soul.create", self._soul_create)
        self._dispatcher.register("soul.update", self._soul_update)
        self._dispatcher.register("soul.remove", self._soul_remove)
        self._dispatcher.register("soul.activate", self._soul_activate)
        self._dispatcher.register("soul.export", self._soul_export)
        self._dispatcher.register("soul.import", self._soul_import)
        self._dispatcher.register("soul.get_effective", self._soul_get_effective)
        self._dispatcher.register("soul.settings.get", self._soul_settings_get)
        self._dispatcher.register("soul.settings.set", self._soul_settings_set)
        self._dispatcher.register("session.soul.set", self._session_soul_set)
        self._dispatcher.register("presence.get", self._presence_get)
        self._dispatcher.register("presence.set", self._presence_set)
        # Her autonomy (idea-presencia §5): standing orders, inbox, «Hice sola».
        autonomy = self._turns.autonomy
        autonomy.undoers = {
            "archive_chat": lambda ref: self._session_archive({"ref": ref}),
            "forget_memory": lambda ref: self._memory_forget({"id": ref}),
        }
        self._dispatcher.register("presence.orders.list", autonomy.orders_list)
        self._dispatcher.register("presence.order.update", autonomy.order_update)
        self._dispatcher.register("presence.order.delete", autonomy.order_delete)
        self._dispatcher.register("presence.inbox.list", autonomy.inbox_list)
        self._dispatcher.register("presence.inbox.seen", autonomy.inbox_seen)
        self._dispatcher.register("presence.actions.list", autonomy.actions_list)
        self._dispatcher.register("presence.action.undo", autonomy.action_undo)
        # «Rinari atiende tus mensajes» (plan 0.4.6 §11.2).
        self._dispatcher.register("presence.messages.get", self._presence_messages_get)
        self._dispatcher.register("presence.messages.set", self._presence_messages_set)
        self._dispatcher.register("presence.inbox.signal", self._presence_inbox_signal)
        self._dispatcher.register("presence.proposal.resolve", self._presence_proposal_resolve)
        # Conversation by voice (idea-conversacion.md): the voice layer listens and
        # speaks; the chat does the work through delegation.
        from rinari.voice.service import VoiceService

        self._voice = VoiceService(
            self._services, self._turns.emit_external, turns=self._turns, autonomy=autonomy
        )
        self._voice.register(self._dispatcher)
        self._dispatcher.register("desktop.get", self._desktop_get)
        self._dispatcher.register("desktop.set", self._desktop_set)
        self._dispatcher.register("desktop.screen", self._desktop_screen)
        self._dispatcher.register("session.soul.clear", self._session_soul_clear)
        # MCP connections (connectors plan, C2): the Engine connects servers in
        # the background; each change of state reaches the clients as an event.
        self._services.mcp.on_status = lambda payload: self._turns.emit_external(
            event("mcp.status.changed", payload)
        )
        self._dispatcher.register("mcp.reconnect", self._mcp_reconnect)
        self._dispatcher.register("mcp.list", self._mcp_list)
        self._dispatcher.register("mcp.get", self._mcp_get)
        self._dispatcher.register("mcp.create", self._mcp_create)
        self._dispatcher.register("mcp.update", self._mcp_update)
        self._dispatcher.register("mcp.content_trust.set", self._mcp_content_trust_set)
        self._dispatcher.register("mcp.remove", self._mcp_remove)
        self._dispatcher.register("mcp.enable", self._mcp_enable)
        self._dispatcher.register("mcp.disable", self._mcp_disable)
        self._dispatcher.register("mcp.test", self._mcp_test)
        self._dispatcher.register("mcp.probe", self._mcp_probe)
        self._dispatcher.register("plugin.list", self._plugin_list)
        self._dispatcher.register("plugin.get", self._plugin_get)
        self._dispatcher.register("plugin.enable", self._plugin_enable)
        self._dispatcher.register("plugin.disable", self._plugin_disable)
        self._dispatcher.register("plugin.diagnostics", self._plugin_diagnostics)
        from rinari.engine_protocol.speech import SpeechMethods

        SpeechMethods(self._services, self._turns.emit_external).register(self._dispatcher)
        from rinari.engine_protocol.mcp_auth import McpAuthMethods

        self._mcp_auth = McpAuthMethods(self._services, self._turns.emit_external)
        self._mcp_auth.register(self._dispatcher)
        # Permissions per connector and per tool (connectors plan, C5).
        from rinari.engine_protocol.mcp_tools import McpToolMethods

        McpToolMethods(self._services).register(self._dispatcher)

        # Connector catalog and imports (connectors plan, C4): mcp.catalog.*,
        # mcp.import.* and mcp.project_offers.*.
        from rinari.engine_protocol.mcp_connectors import McpConnectorMethods

        user_home = self._user_home
        McpConnectorMethods(
            self._services, home=(lambda: user_home) if user_home is not None else None
        ).register(self._dispatcher)
        from rinari.engine_protocol.skills import SkillMethods

        self._skills = SkillMethods(
            self._services, self._turns.emit_external, self._turns.emit_skill_resolution
        )
        self._services.skills.on_learned = lambda payload: self._turns.emit_external(
            event("skill.learned", payload)
        )
        self._dispatcher.register("skill.list", self._skills.list)
        self._dispatcher.register("skill.get", self._skills.get)
        self._dispatcher.register("skill.read", self._skills.read)
        self._dispatcher.register("skill.enable", self._skills.enable)
        self._dispatcher.register("skill.disable", self._skills.disable)
        self._dispatcher.register("skill.remove", self._skills.remove)
        self._dispatcher.register("skill.write", self._skills.write)
        self._dispatcher.register("skill.import.scan", self._skills.import_scan)
        self._dispatcher.register("skill.job.start", self._skills.job_start)
        self._dispatcher.register("skill.job.get", self._skills.job_get)
        self._dispatcher.register("skill.pending.list", self._skills.pending_list)
        self._dispatcher.register("skill.pending.approve", self._skills.pending_approve)
        self._dispatcher.register("skill.pending.reject", self._skills.pending_reject)
        self._dispatcher.register("skill.revert", self._skills.revert)
        self._dispatcher.register("skill.duplicates.list", self._skills.duplicates_list)
        self._dispatcher.register("skill.duplicates.dismiss", self._skills.duplicates_dismiss)
        self._dispatcher.register("skill.settings.get", self._skills.settings_get)
        self._dispatcher.register("skill.settings.set", self._skills.settings_set)
        self._dispatcher.register("tool.list", self._tool_list)
        self._dispatcher.register("policy.get", self._policy_get)
        self._dispatcher.register("permission.grants.list", self._permission_grants_list)
        self._dispatcher.register("permission.grants.revoke", self._permission_grants_revoke)
        from rinari.engine_protocol.media import register_media

        self._attachment_jobs = register_media(self._dispatcher, self._services)
        from rinari.engine_protocol.advanced import register_advanced

        register_advanced(self._dispatcher, self._services)
        from rinari.engine_protocol.usage_report import register_usage_report

        register_usage_report(self._dispatcher, self._services)
        from rinari.engine_protocol.review_export import register_review_export

        register_review_export(self._dispatcher, self._services)
        from rinari.engine_protocol.workspace_tree import register_workspace_tree

        register_workspace_tree(self._dispatcher, self._services)
        self._dispatcher.register("artifact.list", self._artifact_list)
        self._dispatcher.register("artifact.read", self._artifact_read)
        self._dispatcher.register("artifact.export", self._artifact_export)
        self._dispatcher.register("artifact.resolve", self._artifact_resolve)
        from rinari.engine_protocol.documents import register_documents

        register_documents(
            self._dispatcher,
            self._services,
            lambda job: self._turns.emit_external(event("document.job.updated", job)),
            resolve_file=self._desktop.resolve_file,
        )
        self._dispatcher.register("context.get", self._context_get)
        self._dispatcher.register("memory.list", self._memory_list)
        self._dispatcher.register("memory.search", self._memory_search)
        self._dispatcher.register("memory.get", self._memory_get)
        self._dispatcher.register("memory.remember", self._memory_remember)
        self._dispatcher.register("memory.update", self._memory_update)
        self._dispatcher.register("memory.forget", self._memory_forget)
        self._dispatcher.register("memory.candidates.list", self._memory_candidates_list)
        self._dispatcher.register("memory.candidate.resolve", self._memory_candidate_resolve)
        self._dispatcher.register("memory.move", self._memory_move)
        self._dispatcher.register("memory.about.get", self._memory_about_get)
        self._dispatcher.register("memory.about.set", self._memory_about_set)
        self._dispatcher.register("memory.settings.get", self._memory_settings_get)
        self._dispatcher.register("memory.settings.set", self._memory_settings_set)
        self._dispatcher.register("memory.export", self._memory_export)
        self._dispatcher.register("memory.import", self._memory_import)
        self._dispatcher.register("conversation.memory.status", self._conversation_memory_status)
        self._dispatcher.register("conversation.memory.exclude", self._conversation_memory_exclude)
        self._dispatcher.register("conversation.delete", self._conversation_delete)
        self._dispatcher.register("memory.ledger.export", self._memory_ledger_export)
        self._dispatcher.register("memory.ledger.import", self._memory_ledger_import)
        self._dispatcher.register("usage.get", self._usage_get)
        self._dispatcher.register("session.queue.add", self._queue_add)
        self._dispatcher.register("session.queue.list", self._queue_list)
        self._dispatcher.register("session.queue.clear", self._queue_clear)
        self._dispatcher.register("session.queue.resume", self._queue_resume)
        self._dispatcher.register("profile_bundle.list", self._bundle_list)
        self._dispatcher.register("profile_bundle.get", self._bundle_get)
        self._dispatcher.register("profile_bundle.create", self._bundle_create)
        self._dispatcher.register("profile_bundle.remove", self._bundle_remove)
        self._dispatcher.register("profile_bundle.update", self._bundle_update)
        self._dispatcher.register("profile_bundle.active", self._bundle_active)
        self._dispatcher.register("profile_bundle.activate", self._bundle_activate)
        self._dispatcher.register("project.move_profile", self._project_move_profile)
        self._dispatcher.register("project.folders.validate", self._project_folders_validate)
        self._dispatcher.register("project.create", self._project_create)
        self._dispatcher.register("project.folder.add", self._project_folder_add)
        self._dispatcher.register("project.folder.remove", self._project_folder_remove)
        self._dispatcher.register("session.move_profile", self._session_move_profile)
        self._dispatcher.register("profile_bundle.apply", self._bundle_apply)
        self._dispatcher.register("provider.list", self._provider_list)
        self._dispatcher.register("provider.catalog.get", self._provider_catalog)
        self._dispatcher.register("provider.auth.start", self._provider_auth_start)
        self._dispatcher.register("provider.auth.get", self._provider_auth_get)
        self._dispatcher.register("provider.auth.cancel", self._provider_auth_cancel)
        self._dispatcher.register("provider.auth.callback", self._provider_auth_callback)
        self._dispatcher.register("provider.auth.logout", self._provider_auth_logout)
        self._dispatcher.register("provider.usage.get", self._provider_usage)
        self._dispatcher.register("provider.diagnostics.get", self._provider_diagnostics)
        self._dispatcher.register("provider.runtime.probe", self._provider_runtime_probe)
        self._dispatcher.register("provider.settings.get", self._provider_settings_get)
        self._dispatcher.register("provider.settings.set", self._provider_settings_set)
        # Network (plan 0.4.0 #96, «Red»): proxy, certificates, «Probar conexión».
        from rinari.engine_protocol import network as network_methods

        self._dispatcher.register(
            "network.settings.get",
            lambda params: network_methods.settings_get(self._services, params),
        )
        self._dispatcher.register(
            "network.settings.set",
            lambda params: network_methods.settings_set(self._services, params),
        )
        self._dispatcher.register(
            "network.test", lambda params: network_methods.run_test(self._services, params)
        )
        self._dispatcher.register("provider.create", self._provider_create)
        self._dispatcher.register("provider.get", self._provider_get)
        self._dispatcher.register("provider.update", self._provider_update)
        self._dispatcher.register("provider.remove", self._provider_remove)
        self._dispatcher.register("provider.test", self._provider_test)
        self._dispatcher.register("provider.discover", self._provider_discover)
        self._dispatcher.register("provider.use", self._provider_use)
        self._dispatcher.register("model.list", self._model_list)
        self._dispatcher.register("model.get", self._model_get)
        self._dispatcher.register("model.add", self._model_add)
        self._dispatcher.register("model.alias", self._model_alias)
        self._dispatcher.register("model.remove", self._model_remove)
        self._dispatcher.register("model.use", self._model_use)
        self._dispatcher.register("model.discover", self._model_discover)
        self._dispatcher.register("model.discovery.start", self._model_discovery_start)
        self._dispatcher.register("model.refresh", self._model_refresh)
        self._dispatcher.register("model.hidden.list", self._model_hidden_list)
        self._dispatcher.register("model.unhide", self._model_unhide)
        self._dispatcher.register("model.test", self._model_test)
        self._dispatcher.later.update(
            (
                "model.discover",
                "model.refresh",
                "model.test",
                "provider.discover",
                "provider.test",
                "context.status",
                "context.models",
                "usage.report",
            )
        )
        self._dispatcher.register("runtime.snapshot.get", self._snapshot_get)
        # Your library, synced between environments by the Gateway (E7b). Last,
        # so it can look after every method that writes a piece of it.
        from rinari.engine_protocol.library import LibraryMethods

        self._library = LibraryMethods(
            self._services, self._environment.describe, self._turns.emit_external
        )
        self._library.register(self._dispatcher)
        self._library.watch(self._dispatcher, self._turns)
        # Plan «Entornos», E7c: a typed key copied, sealed, to another environment.
        from rinari.engine_protocol.secret_copy import SecretCopyMethods

        SecretCopyMethods(self._services, self._environment).register(self._dispatcher)

    @property
    def turns(self) -> TurnManager:
        return self._turns

    def hello(self) -> dict[str, Any]:
        return hello(
            self._engine_instance_id,
            home_id=self._home_id,
            environment=self._environment_info(),
        )

    def _environment_info(self) -> dict[str, Any] | None:
        try:
            return self._environment.describe()
        except Exception:  # never keeps the Engine from greeting
            logger.exception("environment identity unavailable")
            return None

    def _errand_here(self) -> dict[str, Any] | None:
        """This environment as an errand's report names it: {id, name}."""
        info = self._environment_info()
        return {"id": info["id"], "name": info["name"]} if info else None

    def _environment_get(self, params: dict[str, Any]) -> dict[str, Any]:
        _ = params
        return {"environment": self._environment_info(), "host": self._host.get()}

    def _environment_update(self, params: dict[str, Any]) -> dict[str, Any]:
        """`name` (null resets it) and/or `direct` (Presencia may use this computer
        from a server, idea-presencia §7.2)."""
        if "name" not in params and "direct" not in params:
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'name' (null resets it) or 'direct' is required."
            )
        if "direct" in params and not isinstance(params.get("direct"), bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'direct' must be a boolean.")
        environment = self._environment.describe()
        if "name" in params:
            environment = self._environment.rename(params.get("name"))
        if "direct" in params:
            environment = self._environment.set_direct(params["direct"])
        self._turns.emit_external(event("environment.changed", {"environment": environment}))
        return {"environment": environment}

    def _environment_renew(self, params: dict[str, Any]) -> dict[str, Any]:
        """A new id and key pair, keeping the name and the secrets (D1)."""
        _ = params
        environment = self._environment.renew()
        self._turns.emit_external(event("environment.changed", {"environment": environment}))
        return {"environment": environment}

    def _host_declare(self, params: dict[str, Any]) -> dict[str, Any]:
        """What the host is and has at hand; it declares it again when that changes."""
        host = self._host.declare(params)
        return {
            "host": host,
            "delivery": self._host.delivery(),
            "environment": self._environment_info(),
        }

    def _approval_list(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = params.get("session_id")
        if session_id is not None and (not isinstance(session_id, str) or not session_id):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'session_id' must be a string.")
        return {"approvals": self._turns.pending_approvals(session_id)}

    def handle_line(self, line: str) -> dict[str, Any] | None:
        started = time.monotonic()
        response = self._dispatcher.dispatch(line)
        self._requests.record(line, response, int((time.monotonic() - started) * 1000))
        return response

    def drain_events(self) -> list[dict[str, Any]]:
        return self._turns.drain_events()

    def has_active_turns(self) -> bool:
        return self._turns.has_active_turns()

    def cancel_all_turns(self) -> None:
        self._turns.cancel_all_turns()

    def answer_slow_requests_later(self) -> None:
        """A request that may wait for a provider is answered when it is done,
        with the responses that follow it not held behind it."""

        def send(line: str, response: dict[str, Any]) -> None:
            self._requests.record(line, response, 0)
            self._turns.post_response(response)

        self._dispatcher.send_later = send

    def start_background(self) -> None:
        """Background work of a serving Engine (not of one built for a test)."""
        self.answer_slow_requests_later()
        self._schedule.start()
        self._teams.start()
        self._resume.start()
        # What the chats Presencia watched reported while the Engine was down.
        self._turns.hands.recover()
        # Presencia's autonomy: what waited in her inbox, then the live events.
        self._turns.autonomy.start()
        # Connect the MCP servers now, in parallel; no turn waits for them (C2).
        self._services.mcp.start_background()
        # Files of deleted conversations that another program had open then.
        self._services.sessions.files.sweep_in_background()
        # Browser profiles of a process that was killed.
        profiles.sweep_in_background(self._services.ctx.home)
        # Copies of artifacts that were opened outside and nobody can show now.
        threading.Thread(target=self._sweep_open_copies, daemon=True).start()

    def _sweep_open_copies(self) -> None:
        with contextlib.suppress(Exception):  # The Engine may be closing already.
            open_copies.sweep(self._services.artifacts.shown_uris())

    def close(self) -> None:
        # The Agency board ticks on its own thread and reads the database.
        self._teams.close()
        if hasattr(self, "_library"):
            self._library.close()
        if hasattr(self, "_mcp_auth"):
            self._mcp_auth.close()
        self._schedule.close()
        self._resume.close()
        self._turns.autonomy.close()
        if hasattr(self, "_voice"):
            self._voice.close()
        if self._services.job_watches is not None:
            self._services.job_watches.close()
        self._services.mcp.stop_background()
        if hasattr(self, "_provider_auth_service"):
            self._provider_auth_service.close()
        self._attachment_jobs.close()
        from rinari.documents.jobs import JobManager

        JobManager.close_for(self._services.ctx)
        self._previews.close()
        self._desktop.close()
        self._pty.shutdown()
        self._turns.close()
        self._dispatcher.close()

    # -- engine ----------------------------------------------------------

    def _engine_info(self, params: dict[str, Any]) -> dict[str, Any]:
        _ = params
        return {
            "protocol": protocol.PROTOCOL_NAME,
            "protocol_version": protocol.PROTOCOL_VERSION,
            "engine_version": protocol.engine_version(),
            "engine_instance_id": self._engine_instance_id,
            "home_id": self._home_id,
            "environment": self._environment_info(),
            "capabilities": dict(protocol.CAPABILITIES),
        }

    def _engine_diagnostics(self, params: dict[str, Any]) -> dict[str, Any]:
        _ = params
        info = self._engine_info({})
        return {
            "diagnostics": collect_diagnostics(
                self._services,
                engine={k: info[k] for k in ("protocol_version", "engine_version", "home_id")},
                requests=self._requests,
                connected=self._mcp_connected,
                active_turns=len(self._turns.runtime_state().get("active_turns", [])),
            )
        }

    def _browser_context_get(self, params: dict[str, Any]) -> dict[str, Any]:
        """`browser.context.get` (documento 03 §5.2): disponibilidad y metadata.

        Lo que **no** devuelve: endpoints, cookies, ids del host ni
        `webContentsId`. La UI necesita saber si hay browser nativo y en qué
        estado, y nada de eso requiere un identificador con el que se pueda
        operar desde fuera.
        """
        session_id = params.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise EngineProtocolError(INVALID_PARAMS, "session_id is required")
        # Que la sesión exista se comprueba contra el store, no contra la
        # registry: preguntar por una sesión ajena no debe revelar si tiene
        # contexto.
        record = self._services.sessions.show(session_id)
        return {
            "session_id": record.id,
            "supported": True,
            **self._browser_registry.describe(record.id),
        }

    def _browser_context_prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        """`browser.context.prepare` (documento 03 §6.2): crea el contexto.

        Existe aparte de `browser.context.get` porque abrir el panel antes de
        un turno necesita **crear** algo, y una consulta no puede tener
        efectos: si `get` creara contextos, mirar el estado desde la UI
        abriría un navegador.

        No abre una página: la vista nace en blanco y la primera navegación la
        pide el usuario o una herramienta. Crear el contexto aquí es lo que
        permite que la UI enseñe el browser sin esperar a un turno.
        """
        record = self._services.sessions.show(self._need_str(params, "session_id"))
        self._browser_registry.acquire(record.id)
        return {
            "session_id": record.id,
            "supported": True,
            **self._browser_registry.describe(record.id),
        }

    def _context_compact(self, params: dict[str, Any]) -> dict[str, Any]:
        """Compact a session's context now.

        With `continue_with`, the same turn then sends that message: a turn
        stopped by a failed automatic compaction resumes in one step, and
        nothing continues if the compaction fails again.
        """
        message = params.get("continue_with")
        if message is not None and (
            not isinstance(message, str) or not message.strip() or len(message) > 2000
        ):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'continue_with' must be a non-empty string."
            )
        return self._turns.start_turn(
            params.get("session_id"),
            message or "",
            compaction_only=True,
            continue_after=message is not None,
        )

    def _browser_control_set(self, params: dict[str, Any]) -> dict[str, Any]:
        """`browser.control.set` (documento 03 §7): tomar o devolver el control.

        Lleva `expected_revision` a propósito: si el control se movió entre que
        la UI lo leyó y lo pidió, la transición se rechaza en vez de conceder
        dos controladores sobre la misma página.
        """
        record = self._services.sessions.show(self._need_str(params, "session_id"))
        owner = self._need_str(params, "owner")
        expected = params.get("expected_revision")
        if expected is not None and not isinstance(expected, int):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'expected_revision' must be an integer."
            )
        automatic = params.get("automatic", False)
        if not isinstance(automatic, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'automatic' must be a boolean.")
        # `automatic`: la interfaz da la vista en vivo sola (entre turnos). El
        # agente la recupera en su primera acción; un control tomado a mano no.
        return self._browser_registry.set_control(record.id, owner, expected, automatic=automatic)

    def _browser_external_open(self, params: dict[str, Any]) -> dict[str, Any]:
        """`browser.external.open`: the session goes on in a real Chrome/Edge (#45).

        The owner asks for it from the human-verification card: the page
        opens in a visible window of the installed Chrome or Edge, with a
        Rinari profile kept per project (never the owner's own profile or
        passwords). The owner passes the check there and the agent keeps
        working in that window. Launching takes seconds, so it runs in a
        worker and the result arrives as `browser.external.changed`.
        """
        record = self._services.sessions.show(self._need_str(params, "session_id"))
        url = self._need_str(params, "url")
        if not url.startswith(("https://", "http://")):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'url' must be an http(s) URL.")
        manager = self._browser_registry.acquire(record.id)
        if manager is None:
            raise EngineProtocolError(
                INVALID_PARAMS, "This session has no browser to move to Chrome or Edge."
            )
        key = record.project_id or "chat"
        profile = self._services.ctx.home / "browser" / "profiles" / "external" / key
        publish = self._browser_host.publish

        def run() -> None:
            from rinari.browser.manager import BrowserError

            try:
                opened = manager.use_external(url, profile)
            except BrowserError as exc:
                publish(
                    "browser.external.changed",
                    {
                        "session_id": record.id,
                        "state": "failed",
                        "error": {"code": exc.code, "message": exc.message},
                    },
                )
                return
            publish(
                "browser.external.changed",
                {"session_id": record.id, "state": "open", "url": opened.get("url") or url},
            )

        threading.Thread(target=run, name="browser-external-open", daemon=True).start()
        return {"session_id": record.id, "state": "opening"}

    # -- sessions --------------------------------------------------------

    def _session_list(self, params: dict[str, Any]) -> dict[str, Any]:
        kind = params.get("kind")
        if kind is not None and kind not in ("CHAT", "PROJECT"):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'kind' must be CHAT or PROJECT.")
        limit = params.get("limit", 50)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'limit' must be an int in 1..500.")
        project_id = params.get("project_id")
        state = params.get("state")
        if project_id is not None and (not isinstance(project_id, str) or not project_id):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'project_id' must be a string.")
        if state is not None and (not isinstance(state, str) or not state):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'state' must be a string.")
        agent_id = params.get("agent_id")
        if agent_id is not None and (not isinstance(agent_id, str) or not agent_id):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'agent_id' must be a string.")
        # Rinari Agency: an agent's conversations are not Rinari's. They are
        # listed only when asked for by agent.
        changed_since = params.get("changed_since")
        if changed_since is not None and (not isinstance(changed_since, str) or not changed_since):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'changed_since' must be a string.")
        query = params.get("query")
        if query is not None and (not isinstance(query, str) or len(query) > 500):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'query' must be a string of up to 500 characters."
            )
        before = _decode_list_cursor(params.get("cursor"))
        # Left out by the database: a page of closed ones alone would look like there
        # is nothing.
        shows_all = params.get("include_closed", False) or state is not None
        records = self._services.sessions.list(
            kind=kind,
            project_id=project_id,
            state=state,
            limit=limit,
            rinari_profile_id=self._profile_filter(params),
            agent_id=agent_id,
            exclude_agents=agent_id is None,
            # Presencia is not one of the chats: clients reach it with presence.get.
            exclude_lineage=presence.LINEAGE_PRESENCE,
            changed_since=changed_since,
            before=before,
            exclude_states=() if shows_all else (SESSION_STATE_CLOSED, SESSION_STATE_ARCHIVED),
            query=query,
        )
        next_cursor = _encode_list_cursor(records[-1]) if len(records) == limit else None
        running = self._turns.running_sessions()
        waiting = self._turns.waiting_counts()
        return {
            "sessions": [
                {
                    **session_to_dict(record),
                    # «En curso» and «te espera», for a window that just connected.
                    "running": record.id in running,
                    "waiting": waiting.get(record.id, {"approvals": 0, "questions": 0}),
                }
                for record in records
            ],
            "next_cursor": next_cursor,
        }

    def _session_get(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = params.get("ref")
        if not isinstance(ref, str) or not ref:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'ref' must be a non-empty string.")
        return {"session": session_to_dict(self._services.sessions.show(ref))}

    def _session_rename(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = self._need_str(params, "ref")
        title = self._need_str(params, "title")
        return {"session": session_to_dict(self._services.sessions.rename(ref, title))}

    def _session_archive(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = self._need_str(params, "ref")
        record = self._services.sessions.show(ref)
        self._keep_presence(record)
        if self._turns.has_active_turn(record.id):
            raise EngineProtocolError(
                TURN_RUNNING,
                f"Session {record.id} has a running turn; cancel it before archiving.",
                details={"session_id": record.id},
            )
        result = self._services.sessions.archive(ref)
        # Una sesión archivada no tiene pestañas abiertas: sus watches seguirían
        # leyendo el disco cada 500 ms hasta apagar el Engine.
        self._desktop.close_session(record.id)
        self._turns.grants.forget(record.id)
        return {"session": session_to_dict(result)}

    def _session_pin(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = self._need_str(params, "ref")
        pinned = params.get("pinned")
        if not isinstance(pinned, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'pinned' must be boolean.")
        return {"session": session_to_dict(self._services.sessions.set_pinned(ref, pinned))}

    def _session_restore(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = self._need_str(params, "ref")
        return {"session": session_to_dict(self._services.sessions.restore(ref))}

    def _session_close(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = params.get("ref")
        if not isinstance(ref, str) or not ref:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'ref' must be a non-empty string.")
        record = self._services.sessions.show(ref)
        self._keep_presence(record)
        if self._turns.has_active_turn(record.id):
            raise EngineProtocolError(
                TURN_RUNNING,
                f"Session {record.id} has a running turn; cancel it before closing.",
                details={"session_id": record.id},
            )
        result = self._services.sessions.close(ref)
        self._previews.stop_session(record.id)
        self._desktop.close_session(record.id)
        self._turns.close_browser(record.id)
        self._turns.close_processes(record.id)
        self._turns.grants.forget(record.id)
        return {"session": session_to_dict(result)}

    def _session_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        """Delete a session with explicit cascade accounting.

        Tasks are project-scoped (shared across sessions) and are never
        deleted here. Checkpoints, session-retention artifacts and the files
        it downloaded are kept unless cascade is true, and its chat folder unless
        it is empty or delete_files is true; the live turn queue is always drained.
        """
        ref = params.get("ref")
        if not isinstance(ref, str) or not ref:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'ref' must be a non-empty string.")
        cascade = params.get("cascade", False)
        if not isinstance(cascade, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'cascade' must be a boolean.")
        delete_files = params.get("delete_files", False)
        if not isinstance(delete_files, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'delete_files' must be a boolean.")
        record = self._services.sessions.show(ref)
        self._keep_presence(record)
        if self._turns.has_active_turn(record.id):
            raise EngineProtocolError(
                TURN_RUNNING,
                f"Session {record.id} has a running turn; cancel it before deleting.",
                details={"session_id": record.id},
            )

        def release() -> int:
            dropped = self._turns.queue_clear(record.id)["removed"]
            self._previews.stop_session(record.id)
            self._desktop.close_session(record.id)
            self._turns.close_browser(record.id)
            self._turns.close_processes(record.id)
            self._turns.grants.forget(record.id)
            return dropped

        deleted = self._services.sessions.delete(
            record.id,
            cascade=cascade,
            delete_files=delete_files,
            release=release,
            seconds=DELETED_FILES_S,
        )
        return {
            "deleted": {"id": deleted["id"]},
            "cascade": deleted["cascade"],
            "files": deleted["files"],
            "memory": deleted["memory"],
        }

    def _session_branch(self, params: dict[str, Any]) -> dict[str, Any]:
        """Branch a session: independent copy of conversation, compact
        state and checkpoints, with ancestry.

        Task graphs are project-scoped (shared across sessions) and are
        not copied. With checkpoint_id, only checkpoints at-or-before it
        are copied (branch point in checkpoint history). With until_turn_id,
        the conversation and its checkpoints are copied up to the end of that
        turn (forking from an answer).
        """
        ref = params.get("ref")
        if not isinstance(ref, str) or not ref:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'ref' must be a non-empty string.")
        title = params.get("title")
        if title is not None and not isinstance(title, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'title' must be a string.")
        checkpoint_id = params.get("checkpoint_id")
        if checkpoint_id is not None and not isinstance(checkpoint_id, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'checkpoint_id' must be a string.")
        until_turn_id = params.get("until_turn_id")
        if until_turn_id is not None and (not isinstance(until_turn_id, str) or not until_turn_id):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'until_turn_id' must be a non-empty string."
            )
        record = self._services.sessions.show(ref)
        if (
            checkpoint_id is not None
            and (self._services.checkpoints.repo.get(checkpoint_id) or {}).get("session_ref")
            != record.id
        ):
            raise EngineProtocolError(
                INVALID_PARAMS, f"Checkpoint not found in session: {checkpoint_id}"
            )
        started = self._services.sessions.fork(ref, title, until_turn_id=until_turn_id)
        forked = self._services.ctx.event_repo.list(
            started.session.id, types=[EVENT_SESSION_FORKED]
        )[0]
        copied = self._services.checkpoints.duplicate_for_session(
            record.id, started.session.id, checkpoint_id, before=forked.payload.get("until")
        )
        return {
            "session": session_to_dict(started.session),
            "branched_from": {"session_id": record.id, "event_seq": forked.seq},
            "checkpoints_copied": copied,
        }

    def _question_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._turns.questions.list(params.get("session_id"))

    def _session_create(self, params: dict[str, Any]) -> dict[str, Any]:
        chat = params.get("chat", False)
        if not isinstance(chat, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'chat' must be a boolean.")
        title = params.get("title")
        if title is not None and not isinstance(title, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'title' must be a string.")
        project_id = params.get("project_id")
        if project_id is not None and (not isinstance(project_id, str) or not project_id):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'project_id' must be a string.")
        if project_id is not None and chat:
            raise EngineProtocolError(
                INVALID_PARAMS,
                "Params 'project_id' and 'chat=true' are mutually exclusive.",
            )
        project = self._services.projects.get(project_id) if project_id is not None else None
        if project is not None and project.archived:
            raise EngineProtocolError(INVALID_PARAMS, f"Project is archived: {project.id}")
        cwd = (
            Path(project.canonical_root)
            if project is not None
            else self._resolve_cwd(params.get("cwd"))
        )
        # No mode given: the profile's, else BUILD (a desktop session is
        # born in a real mode).
        mode = params.get("mode")
        # No permission_profile: the project's default mode, else Proyecto (P-5).
        permission_profile = params.get("permission_profile")
        if (mode is not None and not isinstance(mode, str)) or (
            permission_profile is not None and not isinstance(permission_profile, str)
        ):
            raise EngineProtocolError(
                INVALID_PARAMS,
                "Mode and permission_profile must be strings.",
            )
        if permission_profile:
            permission_profile = chosen_profile(permission_profile)
        if chat and params.get("cwd") is None:
            cwd = self._services.ctx.home / "workspaces" / self._services.ctx.ids.new("chat")
            cwd.mkdir(parents=True, exist_ok=True)
        record = self._services.sessions.new(
            cwd=cwd,
            title=title,
            forced_chat=chat,
            mode=mode,
            permission_profile=permission_profile,
            rinari_profile_id=None if project is not None else self._profile_param(params),
            default_mode="build",
        )
        if project is not None and record.kind != "PROJECT":
            record = self._services.sessions.promote(record.id, Path(project.canonical_root))
        return {"session": session_to_dict(record), "created": True}

    def _session_open(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = params.get("ref")
        if not isinstance(ref, str) or not ref:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'ref' must be a non-empty string.")
        started = self._services.sessions.resume(ref=ref)
        record = started.session
        self._turns.reconcile_orphan_turns(record.id)
        return {
            "session": session_to_dict(record),
            "created": started.created,
            "warnings": list(started.warnings),
            # The branch change behind a [git-branch] warning, so a client
            # can word it in its own language: from, to, since, reference.
            "branch_change": next(
                (
                    finding.data
                    for finding in started.findings
                    if finding.subsystem == "git-branch" and finding.data
                ),
                None,
            ),
            # Structured, so a client can tell "never trusted" from "the
            # project's identity changed since the grant" (a new Git remote,
            # a re-created repository) without parsing the warning text.
            "trust_state": (
                self._trust_state(record.project_root_snapshot)
                if record.kind == "PROJECT"
                else None
            ),
        }

    def _trust_state(self, root_text: str | None) -> str | None:
        if not root_text:
            return None
        root = Path(root_text)
        if not root.is_dir():
            return None
        return self._services.trust.status(root).state

    def _session_history(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = params.get("ref")
        if not isinstance(ref, str) or not ref:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'ref' must be a non-empty string.")
        limit = params.get("limit", 200)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'limit' must be an int in 1..500.")
        before_seq = params.get("before_seq")
        if before_seq is not None and (
            not isinstance(before_seq, int) or isinstance(before_seq, bool) or before_seq < 1
        ):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'before_seq' must be an int >= 1.")
        record = self._services.sessions.show(ref)
        repo = self._services.ctx.message_repo
        # Only the page is read (#70): a long conversation no longer costs its
        # whole history on every open.
        total = repo.count(record.id)
        shown = self._services.memory.shown_rows(record.id)
        if shown is None:
            seqs, rows = [], repo.page(record.id, limit, before_seq)
        else:
            # A page is of what can be shown: one of forgotten rows alone said that
            # there was nothing before them.
            seqs = [s for s, kept in shown.items() if kept and s < (before_seq or math.inf)]
            rows = repo.rows(record.id, seqs[-limit:])
        # A page is bounded by bytes too: a few huge tool outputs must not
        # produce a line the desktop drops, taking the whole connection with it.
        messages = newest_within([message_to_dict(item) for item in rows])
        oldest = messages[0]["seq"] if messages else None
        if shown is None:
            has_more = bool(oldest) and repo.page(record.id, 1, oldest) != []
        else:
            has_more = bool(oldest) and seqs[0] < oldest
        return {
            "session_id": record.id,
            "messages": messages,
            "total": total,
            "visible_total": total if shown is None else sum(shown.values()),
            "has_more": has_more,
            "next_before_seq": oldest if has_more else None,
            # Those forgotten among the rows that this page goes through.
            "redacted": sum(
                not kept and (oldest if has_more else 0) < seq < (before_seq or math.inf)
                for seq, kept in (shown or {}).items()
            ),
        }

    # -- personal memory --------------------------------------------------

    @staticmethod
    def _memory_limit(params: dict[str, Any], default: int = 100) -> int:
        limit = params.get("limit", default)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'limit' must be an int in 1..500.")
        return limit

    @staticmethod
    def _memory_reject_unknown(params: dict[str, Any], allowed: set[str]) -> None:
        unknown = sorted(set(params) - allowed)
        if unknown:
            raise EngineProtocolError(
                INVALID_PARAMS, f"Unknown memory parameter(s): {', '.join(unknown)}"
            )

    @staticmethod
    def _memory_id(params: dict[str, Any]) -> str:
        value = params.get("id")
        if not isinstance(value, str) or not value or len(value) > 128:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'id' must be a non-empty string.")
        return value

    @staticmethod
    def _memory_kind(params: dict[str, Any]) -> str | None:
        from rinari.storage.repositories.memory import PROJECT_KINDS, USER_KINDS

        kinds = tuple(dict.fromkeys((*USER_KINDS, *PROJECT_KINDS)))
        kind = params.get("kind")
        if kind is not None and kind not in kinds:
            raise EngineProtocolError(
                INVALID_PARAMS, f"Param 'kind' must be one of: {', '.join(kinds)}."
            )
        return kind

    @staticmethod
    def _memory_scope(params: dict[str, Any]) -> tuple[str, str | None]:
        """`scope` user (default, as before) | project | all, and an optional
        `project_root` that narrows project records to one project."""
        scope = params.get("scope", "user")
        if scope not in ("user", "project", "all"):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'scope' must be user, project or all.")
        root = params.get("project_root")
        if root is not None and (not isinstance(root, str) or not root or len(root) > 4096):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'project_root' must be a path.")
        return scope, root

    def _memory_list(self, params: dict[str, Any]) -> dict[str, Any]:
        self._memory_reject_unknown(params, {"limit", "kind", "scope", "project_root"})
        limit = self._memory_limit(params)
        kind = self._memory_kind(params)
        scope, root = self._memory_scope(params)
        memory = self._services.memory
        rows: list[dict[str, Any]] = []
        if scope in ("user", "all"):
            rows += memory.list_user(limit=limit, kind=kind)
        if scope in ("project", "all"):
            rows += memory.list_project(root, limit=limit, kind=kind)
        if scope == "all":
            rows.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
            rows = rows[:limit]
        rows = self._with_place_labels(rows)
        return {"scope": scope, "records": rows, "count": len(rows)}

    def _memory_search(self, params: dict[str, Any]) -> dict[str, Any]:
        self._memory_reject_unknown(params, {"query", "kind", "limit", "scope", "project_root"})
        query = params.get("query", "")
        if not isinstance(query, str) or len(query) > 256:
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'query' must be a string up to 256 chars."
            )
        kind = self._memory_kind(params)
        limit = self._memory_limit(params, 20)
        scope, root = self._memory_scope(params)
        memory = self._services.memory
        rows: list[dict[str, Any]] = []
        if scope in ("user", "all"):
            rows += memory.search_user(query, kind=kind, limit=limit)
        if scope in ("project", "all"):
            roots = (
                [root]
                if root
                else sorted({str(row["project_root"]) for row in memory.list_project(None)})
            )
            for project_root in roots:
                rows += memory.search_project(project_root, query, kind=kind, limit=limit)
        if scope != "user":
            from rinari.memory.service import rank_by_terms

            rows = rank_by_terms(rows, query, {"topic": 3, "text": 2}, limit=limit)
        return {"scope": scope, "query": query, "records": rows, "count": len(rows)}

    def _memory_get(self, params: dict[str, Any]) -> dict[str, Any]:
        self._memory_reject_unknown(params, {"id"})
        memory_id = self._memory_id(params)
        row = self._services.memory.get_any(memory_id)
        if row is None or row.get("superseded_by") is not None:
            raise EngineProtocolError("NOT_FOUND", "Personal memory record not found.")
        return {"scope": row["scope"], "record": row}

    @staticmethod
    def _learned_record(row: dict[str, Any] | None) -> bool:
        from rinari.memory.service import LEARNED_PROVENANCE_PREFIX

        return bool(row) and str(row.get("provenance") or "").startswith(LEARNED_PROVENANCE_PREFIX)

    def _memory_settings_get(self, params: dict[str, Any]) -> dict[str, Any]:
        if params:
            raise EngineProtocolError(INVALID_PARAMS, "memory.settings.get takes no parameters.")
        return {"learned_facts": self._services.memory.learned_facts_mode()}

    def _memory_settings_set(self, params: dict[str, Any]) -> dict[str, Any]:
        self._memory_reject_unknown(params, {"learned_facts"})
        mode = params.get("learned_facts")
        if mode not in ("ask", "auto"):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'learned_facts' must be ask or auto.")
        return {"learned_facts": self._services.memory.set_learned_facts_mode(mode)}

    def _memory_remember(self, params: dict[str, Any]) -> dict[str, Any]:
        if self._turns.has_active_turns():
            raise EngineProtocolError(
                TURN_RUNNING,
                "Finish active turns before changing durable personal memory.",
            )
        self._memory_reject_unknown(
            params,
            {"topic", "text", "kind", "provenance", "confidence"},
        )
        topic = params.get("topic")
        text = params.get("text")
        if not isinstance(topic, str) or not topic.strip() or len(topic) > 128:
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'topic' is required and max 128 chars."
            )
        if not isinstance(text, str) or not text.strip() or len(text) > 4096:
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'text' is required and max 4096 chars."
            )
        kind = params.get("kind", "preference")
        if kind not in ("preference", "rule", "fact"):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'kind' must be preference, rule, or fact."
            )
        provenance = params.get("provenance", "panel")
        if not isinstance(provenance, str) or len(provenance) > 256:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'provenance' must be max 256 chars.")
        confidence = params.get("confidence", 1.0)
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not 0 <= confidence <= 1
        ):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'confidence' must be between 0 and 1.")
        if self._services.memory.requires_owner_consent(topic, text) and provenance != "panel":
            raise EngineProtocolError(
                "PERMISSION_DENIED",
                "Sensitive personal memory requires explicit owner approval.",
            )
        result = self._services.memory.remember_user(
            text,
            kind=kind,
            topic=topic,
            provenance=provenance,
            confidence=float(confidence),
        )
        row = self._services.memory.get_user(result["id"])
        return {"scope": "user", "record": row, "action": result.get("action", "created")}

    def _memory_update(self, params: dict[str, Any]) -> dict[str, Any]:
        # A learned fact has no source message, so editing it cannot race
        # the turn that is running: the owner corrects the card right away.
        existing = (
            self._services.memory.get_any(params.get("id"))
            if isinstance(params.get("id"), str)
            else None
        )
        if self._turns.has_active_turns() and not self._learned_record(existing):
            raise EngineProtocolError(
                TURN_RUNNING,
                "Finish active turns before changing durable personal memory.",
            )
        self._memory_reject_unknown(
            params, {"id", "expected_revision", "text", "topic", "confidence", "provenance"}
        )
        memory_id = self._memory_id(params)
        expected_revision = params.get("expected_revision")
        if (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision < 1
        ):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'expected_revision' must be a positive integer."
            )
        fields = {
            key: params.get(key)
            for key in ("text", "topic", "confidence", "provenance")
            if key in params
        }
        if not fields:
            raise EngineProtocolError(INVALID_PARAMS, "At least one memory field is required.")
        if "text" in fields and (not isinstance(fields["text"], str) or len(fields["text"]) > 4096):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'text' must be max 4096 chars.")
        if "topic" in fields and (
            not isinstance(fields["topic"], str) or len(fields["topic"]) > 128
        ):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'topic' must be max 128 chars.")
        if "provenance" in fields and (
            not isinstance(fields["provenance"], str) or len(fields["provenance"]) > 256
        ):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'provenance' must be max 256 chars.")
        if "confidence" in fields and (
            isinstance(fields["confidence"], bool)
            or not isinstance(fields["confidence"], (int, float))
            or not 0 <= fields["confidence"] <= 1
        ):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'confidence' must be between 0 and 1.")
        from rinari.memory.service import MemoryConflictError, MemoryNotFoundError

        try:
            if existing is not None and existing.get("scope") == "project":
                row = self._services.memory.update_project(
                    existing["project_root"],
                    memory_id,
                    expected_revision=expected_revision,
                    **fields,
                )
                return {"scope": "project", "record": row}
            row = self._services.memory.update_user(
                memory_id,
                expected_revision=expected_revision,
                # The desktop is the owner: their edit of a record they made
                # in the panel, or of a learned fact, is their consent.
                owner_consent=bool(
                    existing
                    and (existing.get("provenance") == "panel" or self._learned_record(existing))
                ),
                **fields,
            )
        except MemoryConflictError as exc:
            raise EngineProtocolError("CONFLICT", exc.message) from exc
        except MemoryNotFoundError as exc:
            raise EngineProtocolError("NOT_FOUND", exc.message) from exc
        except InvalidUsageError as exc:
            raise EngineProtocolError("INVALID_PARAMS", exc.message) from exc
        return {"scope": "user", "record": row}

    def _memory_forget(self, params: dict[str, Any]) -> dict[str, Any]:
        # Undoing a learned fact from its card happens while the turn runs.
        target = (
            self._services.memory.get_any(params.get("id"))
            if isinstance(params.get("id"), str)
            else None
        )
        if self._turns.has_active_turns() and not self._learned_record(target):
            raise EngineProtocolError(
                TURN_RUNNING,
                "Finish active turns before forgetting durable personal memory.",
            )
        self._memory_reject_unknown(params, {"id", "expected_revision", "undo"})
        memory_id = self._memory_id(params)
        expected_revision = params.get("expected_revision")
        if (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision < 1
        ):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'expected_revision' must be a positive integer."
            )
        # «Deshacer» on the card of a save puts back what the save replaced;
        # forgetting from anywhere else never does.
        undo = params.get("undo", False)
        if not isinstance(undo, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'undo' must be a boolean.")
        from rinari.memory.service import MemoryConflictError

        if target is not None and target.get("scope") == "project":
            from rinari.memory.service import MemoryConflictError

            try:
                forgotten = self._services.memory.forget_project(
                    target["project_root"],
                    memory_id,
                    expected_revision=expected_revision,
                    undo=undo,
                )
            except MemoryConflictError as exc:
                raise EngineProtocolError("CONFLICT", exc.message) from exc
            if not forgotten:
                raise EngineProtocolError("NOT_FOUND", "Memory record not found.")
            return {"scope": "project", "id": memory_id, "forgotten": True}
        try:
            existing = self._services.memory.get_user(memory_id)
            for source in self._services.memory.repo.sources_for_memory(memory_id, live_only=True):
                if self._turns.has_active_turn(source["session_id"]):
                    raise EngineProtocolError(
                        TURN_RUNNING,
                        "Cancel the active conversation turn before forgetting its memory.",
                    )
            forgotten = self._services.memory.forget_user(
                memory_id, expected_revision=expected_revision, undo=undo
            )
        except MemoryConflictError as exc:
            raise EngineProtocolError("CONFLICT", exc.message) from exc
        if not forgotten:
            raise EngineProtocolError("NOT_FOUND", "Personal memory record not found.")
        if existing:
            for source in self._services.memory.repo.sources_for_memory(memory_id):
                self._services.memory.invalidate_compact_state(source["session_id"])
        return {"scope": "user", "id": memory_id, "forgotten": True}

    @staticmethod
    def _conversation_id(params: dict[str, Any]) -> str:
        value = (params or {}).get("session_id") or (params or {}).get("ref")
        if not isinstance(value, str) or not value:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'session_id' is required.")
        return value

    def _memory_candidates_list(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        unknown = set(params) - {"status", "limit"}
        if unknown:
            raise EngineProtocolError(INVALID_PARAMS, "Unknown candidate parameter.")
        status = params.get("status", "pending")
        if status is not None and status not in (
            "pending",
            "accepted",
            "denied",
            "resolved",
            "all",
        ):
            raise EngineProtocolError(INVALID_PARAMS, "Invalid candidate status.")
        limit = self._memory_limit(params)
        rows = self._services.memory.list_candidates(status=status, limit=limit)
        return {"candidates": rows, "count": len(rows)}

    def _memory_candidate_resolve(self, params: dict[str, Any]) -> dict[str, Any]:
        from rinari.memory.service import MODEL_CANDIDATE_CLASSES, MemoryNotFoundError

        params = params or {}
        if not {"id", "decision"} <= set(params) or set(params) - {
            "id",
            "decision",
            "text",
            "topic",
            "place",
            "project_root",
        }:
            raise EngineProtocolError(INVALID_PARAMS, "Candidate id and decision are required.")
        candidate_id = params.get("id")
        decision = params.get("decision")
        if not isinstance(candidate_id, str) or not candidate_id:
            raise EngineProtocolError(INVALID_PARAMS, "Candidate id is required.")
        if decision not in ("allow_once", "deny"):
            raise EngineProtocolError(INVALID_PARAMS, "Decision must be allow_once or deny.")
        text = params.get("text")
        topic = params.get("topic")
        if text is not None and (not isinstance(text, str) or not text.strip() or len(text) > 4096):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'text' must be max 4096 chars.")
        if topic is not None and (
            not isinstance(topic, str) or not topic.strip() or len(topic) > 128
        ):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'topic' must be max 128 chars.")
        current = self._services.memory.repo.candidate_get(candidate_id)
        # A proposal the model wrote carries its own text: the owner answers
        # the card while the turn runs. One parsed from an owner message is
        # re-read from that message, so it still waits for the turns to end.
        model_written = bool(current) and current.get("classification") in MODEL_CANDIDATE_CLASSES
        if self._turns.has_active_turns() and not model_written:
            raise EngineProtocolError(
                TURN_RUNNING,
                "Finish active turns before resolving a memory candidate.",
            )
        place = params.get("place")
        if place is not None and place not in ("general", "profile", "project", "chat"):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'place' is not a memory place.")
        try:
            row = self._services.memory.resolve_candidate(
                candidate_id,
                decision,
                text=text,
                topic=topic,
                place=place,
                project_root=self._opt_str(params, "project_root"),
            )
        except MemoryNotFoundError as exc:
            raise EngineProtocolError("NOT_FOUND", exc.message) from exc
        except InvalidUsageError as exc:
            raise EngineProtocolError("INVALID_PARAMS", exc.message) from exc
        if (
            current is not None
            and current.get("status") == "pending"
            and row["status"] != "pending"
        ):
            try:
                self._turns.emit_memory_resolution(row)
            except Exception:
                # The card refetches the list; a lost event is presentation.
                logger.exception("memory.candidate.resolved event failed")
        return {"candidate": row}

    def _memory_move(self, params: dict[str, Any]) -> dict[str, Any]:
        """Move a memory to another place (#75): general, a profile, a project or a chat."""
        from rinari.memory.service import MemoryNotFoundError

        self._memory_reject_unknown(params, {"id", "place", "place_ref", "project_root"})
        memory_id = self._memory_id(params)
        place = params.get("place")
        if place not in ("general", "profile", "project", "chat"):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'place' is not a memory place.")
        try:
            record = self._services.memory.move(
                memory_id,
                place,
                place_ref=self._opt_str(params, "place_ref"),
                project_root=self._opt_str(params, "project_root"),
            )
        except MemoryNotFoundError as exc:
            raise EngineProtocolError("NOT_FOUND", exc.message) from exc
        except InvalidUsageError as exc:
            raise EngineProtocolError(INVALID_PARAMS, exc.message) from exc
        return {"record": self._with_place_labels([record])[0]}

    def _memory_about_get(self, params: dict[str, Any]) -> dict[str, Any]:
        if params:
            raise EngineProtocolError(INVALID_PARAMS, "memory.about.get takes no parameters.")
        return self._services.memory.about_get()

    def _memory_about_set(self, params: dict[str, Any]) -> dict[str, Any]:
        """«Sobre ti» from the welcome (#71): the owner's own words, no approval."""
        self._memory_reject_unknown(params, {"name", "uses", "preferences"})
        uses = params.get("uses", [])
        if not isinstance(uses, list) or not all(isinstance(item, str) for item in uses):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'uses' must be a list of strings.")
        try:
            return self._services.memory.about_set(
                name=self._opt_str(params, "name"),
                uses=uses,
                preferences=self._opt_str(params, "preferences"),
            )
        except InvalidUsageError as exc:
            raise EngineProtocolError(INVALID_PARAMS, exc.message) from exc

    def _with_place_labels(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Each record says where it applies, by name (#75)."""
        profiles: dict[str, str] = {}
        try:
            for profile in self._services.rinari_profiles.summaries():
                profiles[str(profile.get("id"))] = str(profile.get("name") or profile.get("id"))
        except Exception:
            profiles = {}
        out = []
        for row in rows:
            view = dict(row)
            if view.get("scope") == "project":
                view["place"] = "project"
                view["place_ref"] = view.get("project_root")
                root = str(view.get("project_root") or "")
                view["place_label"] = root.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or root
            else:
                place = view.get("place") or "general"
                view["place"] = place
                ref = view.get("place_ref")
                if place == "profile":
                    view["place_label"] = profiles.get(str(ref), str(ref))
                elif place == "chat":
                    record = self._services.ctx.session_repo.get(str(ref)) if ref else None
                    view["place_label"] = (
                        (getattr(record, "title", None) or str(ref)) if ref else ""
                    )
                elif place == "agent":
                    # Rinari Agency: an agent's own memory, by the agent's name.
                    agent = self._services.ctx.agency_repo.get(str(ref)) if ref else None
                    view["place_label"] = agent["name"] if agent else str(ref or "")
                elif place == "team":
                    team = self._services.ctx.team_repo.get(str(ref)) if ref else None
                    view["place_label"] = team["name"] if team else str(ref or "")
                else:
                    view["place_label"] = None
            view["origin"] = self._memory_origin(view)
            out.append(view)
        return out

    def _memory_origin(self, view: dict[str, Any]) -> dict[str, Any] | None:
        """The conversation a memory came from, by name (#75): the one that saved
        it, else the one its provenance names (facts learned before 0.4.0)."""
        import re

        session_id = view.get("source_session_id")
        if not session_id:
            sources = view.get("sources") or []
            session_id = next((item.get("session_id") for item in sources if item), None)
        if not session_id:
            match = re.search(
                r"(?:session[:/])(ses_[A-Za-z0-9]+)", str(view.get("provenance") or "")
            )
            session_id = match.group(1) if match else None
        if not session_id:
            return None
        record = self._services.ctx.session_repo.get(str(session_id))
        return {
            "session_id": str(session_id),
            "title": getattr(record, "title", None),
            "exists": record is not None,
        }

    def _memory_ledger_export(self, params: dict[str, Any]) -> dict[str, Any]:
        if params:
            raise EngineProtocolError(INVALID_PARAMS, "memory.ledger.export takes no parameters.")
        ledger = self._services.memory.export_privacy_ledger()
        return {
            "ledger": ledger,
            "ledger_digest": self._services.memory.privacy_ledger_digest(ledger),
        }

    def _memory_ledger_import(self, params: dict[str, Any]) -> dict[str, Any]:
        if set(params or {}) != {"ledger", "ledger_digest"}:
            raise EngineProtocolError(INVALID_PARAMS, "ledger and ledger_digest are required.")
        digest = params.get("ledger_digest")
        if not isinstance(digest, str) or len(digest) != 64:
            raise EngineProtocolError(INVALID_PARAMS, "ledger_digest must be a SHA-256 hex digest.")
        try:
            return self._services.memory.import_privacy_ledger(params["ledger"], digest)
        except InvalidUsageError as exc:
            raise EngineProtocolError(INVALID_PARAMS, exc.message) from exc

    def _memory_export(self, params: dict[str, Any]) -> dict[str, Any]:
        if params:
            raise EngineProtocolError(INVALID_PARAMS, "memory.export takes no parameters.")
        memory = self._services.memory
        bundle = memory.export_bundle()
        return {
            "bundle": bundle,
            "digest": memory.memory_bundle_digest(bundle),
            "count": len(bundle["records"]),
        }

    def _memory_import(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        self._memory_reject_unknown(params, {"bundle", "digest", "dry_run"})
        bundle = params.get("bundle")
        digest = params.get("digest")
        dry_run = params.get("dry_run", False)
        if not isinstance(bundle, dict):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'bundle' must be an object.")
        if not isinstance(digest, str) or len(digest) != 64:
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'digest' must be a SHA-256 hex digest."
            )
        if not isinstance(dry_run, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'dry_run' must be a boolean.")
        if not dry_run and self._turns.has_active_turns():
            raise EngineProtocolError(
                TURN_RUNNING, "Finish active turns before importing durable memory."
            )
        try:
            return self._services.memory.import_bundle(bundle, digest, dry_run=dry_run)
        except InvalidUsageError as exc:
            raise EngineProtocolError(INVALID_PARAMS, exc.message) from exc

    def _conversation_memory_status(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = self._conversation_id(params)
        record = self._services.sessions.show(session_id)
        status = self._services.memory.conversation_control(record.id)
        status["session_id"] = record.id
        return status

    def _conversation_memory_exclude(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = self._conversation_id(params)
        record = self._services.sessions.show(session_id)
        if self._turns.has_active_turn(record.id):
            raise EngineProtocolError(
                TURN_RUNNING, "Cancel the active turn before changing memory controls."
            )
        result = self._services.memory.exclude_conversation(record.id)
        self._services.memory.invalidate_compact_state(record.id)
        return result

    def _conversation_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        if set(params or {}) - {"session_id", "ref", "cascade"}:
            raise EngineProtocolError(INVALID_PARAMS, "Unknown conversation delete parameter.")
        if "cascade" in (params or {}) and not isinstance(params["cascade"], bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'cascade' must be a boolean.")
        session_id = self._conversation_id(params)
        # Recovery may retry this RPC after the session row was removed but
        # before the Gateway recorded its completion.  A durable deleted
        # control is the idempotency tombstone; report success without
        # attempting to recreate or re-delete the missing conversation.
        control = self._services.memory.conversation_control(session_id)
        try:
            self._keep_presence(self._services.sessions.show(session_id))
        except NotFoundError:
            if control.get("mode") == "deleted":
                return {
                    "deleted": {"id": session_id},
                    "cascade": {
                        "queue_dropped": 0,
                        "checkpoints_removed": 0,
                        "checkpoints_kept": 0,
                        "artifacts_removed": 0,
                        "artifacts_kept": 0,
                    },
                    "files": {
                        "removed": 0,
                        "pending": self._services.sessions.files.waiting(session_id),
                        "kept": [],
                    },
                    "memory": {
                        "session_id": session_id,
                        "mode": "deleted",
                        "memories_removed": 0,
                        "episodic_removed": 0,
                    },
                    "conversation_deleted": True,
                    "idempotent": True,
                }
            raise
        # This endpoint is intentionally separate from session.delete so a
        # caller cannot accidentally remove a conversation while only asking
        # to forget a memory. It still uses the canonical session deletion
        # path after removing derived memory and episodic records.
        params = {"ref": session_id, "cascade": bool((params or {}).get("cascade", False))}
        result = self._session_delete(params)
        return {**result, "conversation_deleted": True}

    def _session_timeline(self, params: dict[str, Any]) -> dict[str, Any]:
        """Return persisted narrative turns, newest page first but chronological."""
        ref = params.get("ref")
        if not isinstance(ref, str) or not ref:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'ref' must be a non-empty string.")
        before = params.get("before_turn_index")
        if before is not None and (
            not isinstance(before, int) or isinstance(before, bool) or before < 0
        ):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'before_turn_index' must be an int >= 0."
            )
        limit = params.get("limit", 30)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'limit' must be an int in 1..100.")
        record = self._services.sessions.show(ref)
        self._turns.questions.list(record.id)  # Reconcile orphaned waits after restart.
        self._turns.reconcile_orphan_turns(record.id)
        # Only the turns of the page are read (#91): the order comes from one
        # grouped query, and the events and messages of the rest stay on disk.
        order_all = self._services.ctx.event_repo.turn_order(record.id)
        index_of = {turn_id: index for index, turn_id in enumerate(order_all)}
        candidates = order_all if before is None else order_all[:before]
        page_ids = candidates[-(limit + 1) :]
        events = self._services.ctx.event_repo.list_for_turns(record.id, page_ids)
        messages = self._services.ctx.message_repo.list_for_turns(record.id, page_ids)
        suppressed = self._services.memory.repo.suppressed_message_ids(record.id)
        redacted_turns = {row.turn_id for row in messages if row.id in suppressed and row.turn_id}
        messages, _redacted = self._services.memory.redact_history(messages)
        ended_tools = {
            str((row.payload or {}).get("tool_call_id"))
            for row in events
            if row.type in {"tool.completed", "tool.failed", "tool.cancelled"}
        }
        # A subagent's live chunks were for watching it; once it ended, its
        # completed messages and tools say the same (#91).
        ended_agents = {
            str((row.payload or {}).get("agent_id"))
            for row in events
            if row.type in {"agent.completed", "agent.failed"}
            or (
                row.type == "agent.activity"
                and (row.payload or {}).get("child_event") in {"agent.completed", "agent.failed"}
            )
        }

        by_turn: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for row in events:
            turn_id = str(row.turn_id)
            if (
                row.type == "tool.output.delta"
                and str((row.payload or {}).get("tool_call_id")) in ended_tools
            ):
                # The ended tool carries its output; the chunks were for the live view.
                continue
            if (
                row.type == "agent.activity"
                and str((row.payload or {}).get("child_event") or "").endswith(".delta")
                and str((row.payload or {}).get("agent_id")) in ended_agents
            ):
                continue
            if turn_id not in by_turn:
                by_turn[turn_id] = {
                    "turn_id": turn_id,
                    "session_id": record.id,
                    "turn_index": index_of.get(turn_id, len(order)),
                    "status": "running",
                    "started_at": row.created_at,
                    "completed_at": None,
                    "user_message": "",
                    "items": [],
                    "final_response": "",
                }
                order.append(turn_id)
            turn = by_turn[turn_id]
            payload = dict(row.payload or {})
            event_name = row.type
            if event_name == "turn.started":
                turn["mode"] = payload.get("mode")
                turn["started_at"] = payload.get("occurred_at") or row.created_at
                turn["user_message"] = str(payload.get("message") or "")
                if isinstance(payload.get("origin"), dict):
                    # Provenance of the turn (peer / forwarded); Code renders it.
                    turn["origin"] = payload["origin"]
                if turn_id in redacted_turns:
                    turn["user_message"] = "[contenido omitido por privacidad]"
                continue
            if event_name in {
                "turn.completed",
                "turn.failed",
                "turn.cancelled",
                "turn.stopped",
            }:
                turn["status"] = event_name.removeprefix("turn.")
                turn["completed_at"] = payload.get("occurred_at") or row.created_at
                turn["terminal"] = payload
                # What a window passes to session.read for this result (D13).
                turn["terminal_seq"] = row.seq
                continue
            payload["event"] = event_name
            payload["activity_seq"] = row.activity_seq or payload.get("activity_seq")
            _lighten_for_timeline(payload)
            if turn_id in redacted_turns and event_name == "model.content.completed":
                payload["content"] = "[contenido omitido por privacidad]"
            turn["items"].append(payload)
            if event_name == "model.content.completed" and payload.get("output_kind") == "final":
                turn["final_response"] = str(payload.get("content") or "")

        for message in messages:
            if not message.turn_id or message.turn_id not in by_turn:
                continue
            if message.role == "user" and not by_turn[message.turn_id]["user_message"]:
                by_turn[message.turn_id]["user_message"] = message.content or ""
                if message.turn_id in redacted_turns:
                    by_turn[message.turn_id]["user_message"] = "[contenido omitido por privacidad]"

        selected = [by_turn[item] for item in order]
        for turn in selected:
            if turn["turn_id"] in redacted_turns:
                turn["final_response"] = "[contenido omitido por privacidad]"
        has_more = len(candidates) > limit
        selected = selected[-limit:]
        # A page of busy turns (30 commands each) weighed megabytes: the last
        # turn comes whole and older ones join while the page stays light;
        # «Cargar anteriores» brings the rest (#91).
        bounded = newest_within(selected, TIMELINE_PAGE_BYTES, first_budget=PAGE_BUDGET_BYTES)
        has_more = has_more or len(bounded) < len(selected)
        selected = bounded
        return {
            "session_id": record.id,
            "turns": selected,
            "has_more": has_more,
            "next_before_turn_index": selected[0]["turn_index"] if has_more and selected else None,
        }

    def _session_tool_output(self, params: dict[str, Any]) -> dict[str, Any]:
        """The whole stored output of one command the timeline cut (#91)."""
        record = self._services.sessions.show(self._need_str(params, "ref"))
        call = self._need_str(params, "tool_call_id")
        rows = self._services.ctx.db.query(
            "SELECT payload_json FROM session_events WHERE session_id = ? "
            "AND type IN ('tool.completed', 'tool.failed', 'tool.cancelled') "
            "AND json_extract(payload_json, '$.tool_call_id') = ? ORDER BY seq DESC LIMIT 1",
            (record.id, call),
        )
        if not rows:
            from rinari.shared.errors import NotFoundError

            raise NotFoundError(f"No stored output for tool call {call}.")
        presentation = (json.loads(rows[0]["payload_json"]) or {}).get("presentation") or {}
        whole = presentation if isinstance(presentation, dict) else {}
        return {
            "tool_call_id": call,
            "stdout": whole.get("stdout"),
            "stderr": whole.get("stderr"),
            "data": whole.get("data"),
        }

    def _session_mode_set(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = params.get("ref")
        if not isinstance(ref, str) or not ref:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'ref' must be a non-empty string.")
        mode = params.get("mode")
        if not isinstance(mode, str) or not mode:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'mode' must be a non-empty string.")
        record = self._services.sessions.set_mode(ref, mode)
        permissions = self._turns.mode_changed(record)
        self._turns.withdraw_unfit_approvals(record.id)
        return {"session": session_to_dict(record), "permissions": permissions}

    def _session_permission_get(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = params.get("ref")
        if not isinstance(ref, str) or not ref:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'ref' must be a non-empty string.")
        record = self._services.sessions.show(ref)
        return {
            "session": session_to_dict(record),
            "permissions": self._turns.permissions_in_force(record),
        }

    # -- follow-up suggestions ---------------------------------------------------

    def _followups(self) -> Any:
        service = getattr(self._services, "followups", None)
        if service is None:
            raise EngineProtocolError(INVALID_PARAMS, "Suggestions are not available.")
        return service

    def _followup(self, suggestion_id: str) -> Any:
        from rinari.followups import FollowupError

        try:
            return self._followups().get(suggestion_id)
        except FollowupError as exc:
            raise NotFoundError(str(exc)) from exc

    def _followup_list(self, params: dict[str, Any]) -> dict[str, Any]:
        status = params.get("status", "pending")
        if status is not None and status not in (
            "pending",
            "accepted",
            "dismissed",
            "superseded",
            "expired",
        ):
            raise EngineProtocolError(INVALID_PARAMS, "Unknown 'status'.")
        suggestions = self._followups().list(
            session_id=self._opt_str(params, "session_id"),
            project_id=self._opt_str(params, "project_id"),
            rinari_profile_id=self._profile_filter(params),
            status=status,
        )
        return {"suggestions": [item.as_dict() for item in suggestions]}

    def _followup_dismiss(self, params: dict[str, Any]) -> dict[str, Any]:
        suggestion = self._followup(self._need_str(params, "suggestion_id"))
        dismissed = self._followups().dismiss(suggestion.id)
        if dismissed.status != suggestion.status:
            self._turns.emit_followup_resolution(dismissed)
        return {"suggestion": dismissed.as_dict()}

    def _followup_remember(self, params: dict[str, Any]) -> dict[str, Any]:
        """The owner keeps an item of an answer's «Queda» list as a note
        (plan 0.4.6 §9.3): `index` in the `left` of the turn's answer. The
        item is read from the stored answer, not taken from the client.
        Keeping it again while its note is pending returns that note."""
        record = self._services.sessions.show(self._need_str(params, "session_id"))
        turn_id = self._need_str(params, "turn_id")
        index = params.get("index")
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'index' must be an integer >= 0.")
        rows = self._services.ctx.db.query(
            "SELECT payload_json FROM session_events WHERE session_id = ? "
            "AND type = 'model.content.completed' "
            "AND json_extract(payload_json, '$.turn_id') = ? "
            "AND json_extract(payload_json, '$.output_kind') = 'final' "
            "ORDER BY seq DESC LIMIT 1",
            (record.id, turn_id),
        )
        left = (json.loads(rows[0]["payload_json"]) or {}).get("left") if rows else None
        if not isinstance(left, list) or index >= len(left) or not isinstance(left[index], dict):
            raise NotFoundError("That answer has no such item left.")
        item = left[index]
        from rinari.followups import FollowupError

        try:
            suggestion, created = self._followups().remember(
                record.id,
                turn_id=turn_id,
                index=index,
                what=str(item.get("what") or ""),
                why=str(item.get("why") or ""),
            )
        except FollowupError as exc:
            raise EngineProtocolError(INVALID_PARAMS, str(exc)) from exc
        if created:
            self._turns.emit_followup_suggestion(suggestion)
        return {"suggestion": suggestion.as_dict(), "created": created}

    def _followup_accept(self, params: dict[str, Any]) -> dict[str, Any]:
        """The owner accepts a note: a new conversation starts the task.

        Same project and profile as the conversation that left it, the same
        permission profile, BUILD, and the note's title. The engine starts the
        turn itself (as a scheduled run does), marked as the owner's. Accepting
        twice returns the conversation already created.

        With `here`, the owner does it in the conversation that left the note
        (plan 0.4.6 §7.5): the note is accepted there and nothing starts; the
        app sends its task as the owner's message, as it sends any other.
        """
        suggestion_id = self._need_str(params, "suggestion_id")
        here = params.get("here", False)
        if not isinstance(here, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'here' must be a boolean.")
        with self._followup_accept_lock:
            suggestion = self._followup(suggestion_id)
            if here:
                if suggestion.status != "pending":
                    raise ConflictError(f"This suggestion is {suggestion.status}.")
                accepted = self._followups().mark_accepted(suggestion.id, suggestion.session_id)
                self._turns.emit_followup_resolution(accepted)
                return {
                    "suggestion": accepted.as_dict(),
                    "session": session_to_dict(self._services.sessions.show(suggestion.session_id)),
                    "turn": None,
                    "here": True,
                    "already_accepted": False,
                }
            if suggestion.status == "accepted" and suggestion.accepted_session_id:
                return {
                    "suggestion": suggestion.as_dict(),
                    "session": session_to_dict(
                        self._services.sessions.show(suggestion.accepted_session_id)
                    ),
                    "turn": None,
                    "already_accepted": True,
                }
            if suggestion.status != "pending":
                raise ConflictError(f"This suggestion is {suggestion.status}.")
            # The card may change how the child opens before starting it.
            spawn = suggestion.spawn
            context = self._opt_str(params, "context") or spawn["context"]
            isolation = self._opt_str(params, "isolation") or spawn["isolation"]
            # A note opens a child of the conversation that left it
            # (plan-sesiones-hijas 5.1): same project, its permissions, a report.
            child = self._turns.children.create(
                suggestion.session_id,
                title=suggestion.title,
                prompt=suggestion.prompt,
                origin="plan_step" if suggestion.kind == "plan_step" else "note",
                context=context,
                isolation=isolation,
                done_when=spawn["done_when"],
                external_content=bool(suggestion.provenance.get("external_content")),
            )
            accepted = self._followups().mark_accepted(suggestion.id, child["child_session_id"])
        self._turns.emit_followup_resolution(accepted)
        return {
            "suggestion": accepted.as_dict(),
            "session": session_to_dict(self._services.sessions.show(child["child_session_id"])),
            "turn": {"turn_id": child.get("turn_id")},
            "child": child,
            "already_accepted": False,
        }

    def _session_checklist_get(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = self._services.sessions.show(self._need_str(params, "session_id")).id
        service = getattr(self._services, "checklist", None)
        checklist = service.visible(session_id) if service is not None else None
        return {"checklist": checklist.as_dict() if checklist is not None else None}

    def _session_checklist_clear(self, params: dict[str, Any]) -> dict[str, Any]:
        """The user dismisses the list; the model is not told to reconcile it."""
        session_id = self._services.sessions.show(self._need_str(params, "session_id")).id
        if self._turns.has_active_turn(session_id):
            raise EngineProtocolError(
                TURN_RUNNING, "Rinari is working on this list; clear it when the turn ends."
            )
        service = getattr(self._services, "checklist", None)
        cleared = service.clear(session_id) if service is not None else None
        return {"checklist": cleared.as_dict() if cleared is not None else None}

    # -- model roles (plan 0.4.0 #80) ---------------------------------------------

    def _models_roles_get(self, params: dict[str, Any]) -> dict[str, Any]:
        from rinari.models.roles import get_roles

        return {"roles": get_roles(self._services.ctx)}

    def _models_roles_set(self, params: dict[str, Any]) -> dict[str, Any]:
        """fallback / auxiliary: a model alias or id, null clears; auxiliary_compaction: bool."""
        from rinari.models.roles import set_roles

        changes: dict[str, Any] = {}
        for role in ("fallback", "auxiliary"):
            if role in params:
                value = params[role]
                if value is not None and not isinstance(value, str):
                    raise EngineProtocolError(INVALID_PARAMS, f"Param '{role}' must be a string.")
                changes[role] = value
        if "auxiliary_compaction" in params:
            if not isinstance(params["auxiliary_compaction"], bool):
                raise EngineProtocolError(
                    INVALID_PARAMS, "Param 'auxiliary_compaction' must be a boolean."
                )
            changes["auxiliary_compaction"] = params["auxiliary_compaction"]
        roles = set_roles(self._services.ctx, self._services.models, **changes)
        return {"roles": roles}

    # -- resumes (plan 0.4.0 #24) -------------------------------------------------

    def _resume_view(self, session_id: str) -> dict[str, Any]:
        resume = self._services.resumes.get(session_id)
        return {"resume": resume.as_dict() if resume is not None else None}

    def _session_resume_get(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = self._services.sessions.show(self._need_str(params, "session_id")).id
        return self._resume_view(session_id)

    def _session_resume_arm(self, params: dict[str, Any]) -> dict[str, Any]:
        """Continue by itself when the limit that stopped the last turn resets."""
        session_id = self._services.sessions.show(self._need_str(params, "session_id")).id
        resets_at = self._opt_str(params, "resets_at")
        self._resume.arm(session_id, resets_at=resets_at)
        return self._resume_view(session_id)

    def _session_resume_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = self._services.sessions.show(self._need_str(params, "session_id")).id
        self._resume.cancel(session_id)
        return self._resume_view(session_id)

    def _session_resume_now(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = self._services.sessions.show(self._need_str(params, "session_id")).id
        continued = self._resume.now(session_id)
        return {**self._resume_view(session_id), "continued": continued}

    def _resume_settings_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"auto_resume_on_limits": self._services.resumes.mode()}

    def _resume_settings_set(self, params: dict[str, Any]) -> dict[str, Any]:
        mode = self._need_str(params, "auto_resume_on_limits")
        try:
            return {"auto_resume_on_limits": self._services.resumes.set_mode(mode)}
        except ValueError as exc:
            raise EngineProtocolError(INVALID_PARAMS, str(exc)) from exc

    # -- goals (plan 0.4.0 #23) ---------------------------------------------------

    def _goals(self):
        service = getattr(self._services, "goals", None)
        if service is None:
            raise EngineProtocolError(ENGINE_ERROR, "Goals are not available.")
        return service

    def _goal_call(self, function, *args):
        from rinari.goals import GoalError

        try:
            return function(*args)
        except GoalError as exc:
            raise EngineProtocolError(INVALID_PARAMS, str(exc)) from exc

    def _goal_reply(self, session_id: str, goal, turn: dict | None = None) -> dict[str, Any]:
        self._turns.emit_goal(goal, session_id)
        reply: dict[str, Any] = {"goal": goal.as_dict() if goal is not None else None}
        if turn is not None:
            reply["turn"] = {"turn_id": turn.get("turn_id")}
        return reply

    def _session_resume_view_get(self, params: dict[str, Any]) -> dict[str, Any]:
        """What the next turn would be told that it goes on with; None when nothing was left."""
        from rinari.context.resume_view import resume_view

        record = self._services.sessions.show(self._need_str(params, "session_id"))
        if self._turns.has_active_turn(record.id):
            return {"view": None}  # Also while it is being prepared, before it takes its lock.
        return {"view": resume_view(self._services, record)}

    def _session_goal_get(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = self._services.sessions.show(self._need_str(params, "session_id")).id
        goal = self._goals().visible(session_id)
        return {"goal": goal.as_dict() if goal is not None else None}

    def _session_goal_set(self, params: dict[str, Any]) -> dict[str, Any]:
        """Set (or replace) the goal and start pursuing it when the session is free."""
        session_id = self._services.sessions.show(self._need_str(params, "session_id")).id
        objective = self._need_str(params, "objective")
        budget = params.get("budget")
        start = params.get("start", True)
        if not isinstance(start, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'start' must be a boolean.")
        goal = self._goal_call(self._goals().set, session_id, objective, budget)
        self._turns.emit_goal(goal, session_id)
        turn = self._turns.start_goal_turn(session_id) if start else None
        current = self._goals().get(session_id)
        return self._goal_reply(session_id, current, turn)

    def _session_goal_pause(self, params: dict[str, Any]) -> dict[str, Any]:
        """Pause: the turn running now finishes, and no new one starts."""
        session_id = self._services.sessions.show(self._need_str(params, "session_id")).id
        goal = self._goal_call(self._goals().pause, session_id, "paused by the owner")
        return self._goal_reply(session_id, goal)

    def _session_goal_resume(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = self._services.sessions.show(self._need_str(params, "session_id")).id
        start = params.get("start", True)
        if not isinstance(start, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'start' must be a boolean.")
        goal = self._goal_call(self._goals().resume, session_id)
        self._turns.emit_goal(goal, session_id)
        # start=false: the owner's hint goes first as a normal turn, and the
        # goal goes on when that turn ends.
        turn = self._turns.start_goal_turn(session_id) if start else None
        return self._goal_reply(session_id, self._goals().get(session_id), turn)

    def _session_goal_clear(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = self._services.sessions.show(self._need_str(params, "session_id")).id
        goal = self._goal_call(self._goals().clear, session_id)
        return self._goal_reply(session_id, goal)

    def _session_goal_budget(self, params: dict[str, Any]) -> dict[str, Any]:
        """The owner's caps (turns, minutes, tokens); {} removes them."""
        session_id = self._services.sessions.show(self._need_str(params, "session_id")).id
        budget = params.get("budget")
        if not isinstance(budget, dict):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'budget' must be an object.")
        goal = self._goal_call(self._goals().set_budget, session_id, budget)
        return self._goal_reply(session_id, goal)

    def _session_checklist_complete(self, params: dict[str, Any]) -> dict[str, Any]:
        """The owner marks every step of a list left open as done."""
        session_id = self._services.sessions.show(self._need_str(params, "session_id")).id
        if self._turns.has_active_turn(session_id):
            raise EngineProtocolError(
                TURN_RUNNING, "Rinari is working on this list; mark it when the turn ends."
            )
        service = getattr(self._services, "checklist", None)
        done = service.complete_all(session_id) if service is not None else None
        return {"checklist": done.as_dict() if done is not None else None}

    def _session_model_set(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = self._need_str(params, "ref")
        model_ref = self._need_str(params, "model")
        provider_ref = self._opt_str(params, "provider")
        ctx = self._services.ctx
        chosen = ctx.model_repo.get(model_ref)
        if chosen is not None and chosen.id != self._services.sessions.show(ref).model_id:
            # The one it has stays its own even if its provider dropped it.
            model_selection.require_selectable(
                ctx, chosen, ctx.provider_repo.get(chosen.provider_id)
            )
        record = self._services.sessions.set_model(ref, model_ref, provider_ref)
        model = self._services.models.resolve(record.model_id)
        self._turns.emit_external(
            event(
                "session.model.changed",
                {
                    "session_id": record.id,
                    "provider_id": record.provider_id,
                    "model_id": record.model_id,
                },
            )
        )
        return {"session": session_to_dict(record), "model": self._model_view(model)}

    def _session_permission_set(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = params.get("ref")
        profile = params.get("permission_profile")
        if not isinstance(ref, str) or not ref or not isinstance(profile, str) or not profile:
            raise EngineProtocolError(
                INVALID_PARAMS,
                "Params 'ref' and 'permission_profile' are required.",
            )
        record = self._services.sessions.set_permission(ref, profile)
        permissions = self._turns.permissions_changed(record)
        # A running turn already judges its next call with these permissions;
        # an approval still waiting that they refuse is withdrawn.
        self._turns.withdraw_unfit_approvals(record.id)
        return {"session": session_to_dict(record), "permissions": permissions}

    # -- flow (project_flow_v1) ----------------------------------------------------

    # -- processes left behind (#90) ---------------------------------------------------

    def _session_tool_background(self, params: dict[str, Any]) -> dict[str, Any]:
        """Move a foreground shell.exec of this session to the background (#32)."""
        from rinari.tools.native.shell import request_background

        session_id = self._need_str(params, "session_id")
        tool_call_id = self._need_str(params, "tool_call_id")
        moved = request_background(session_id, tool_call_id)
        if not moved:
            raise NotFoundError("That command is no longer running in the foreground.")
        return {"session_id": session_id, "tool_call_id": tool_call_id, "requested": True}

    # -- child sessions (plan-sesiones-hijas 5) ---------------------------------------

    def _session_children_list(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = self._need_str(params, "session_id")
        return {"session_id": session_id, "children": self._turns.children.list(session_id)}

    def _session_child_start(self, params: dict[str, Any]) -> dict[str, Any]:
        """The owner opens a child by hand (a message's menu, /child): it starts now."""
        session_id = self._need_str(params, "session_id")
        prompt = self._need_str(params, "prompt").strip()
        title = self._opt_str(params, "title") or " ".join(prompt.split())[:80]
        return self._turns.children.create(
            session_id,
            title=title,
            prompt=prompt,
            origin="start",
            context=self._opt_str(params, "context") or "brief",
            isolation=self._opt_str(params, "isolation") or "auto",
        )

    def _session_child_integrate(self, params: dict[str, Any]) -> dict[str, Any]:
        """Merge a child's branch into the project: the owner's button, never a tool."""
        return self._turns.children.integrate(self._need_str(params, "child_session_id"))

    def _session_child_discard(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._turns.children.discard(self._need_str(params, "child_session_id"))

    def _session_children_isolation(self, params: dict[str, Any]) -> dict[str, Any]:
        """«Use the same folder in this project» (or back to worktrees) from a child's card."""
        session_id = self._need_str(params, "session_id")
        isolation = self._need_str(params, "isolation")
        record = self._services.sessions.show(session_id)
        project = self._services.projects.get(record.project_id) if record.project_id else None
        if project is None:
            raise NotFoundError("That conversation has no project.")
        self._turns.children.set_project_isolation(Path(project.canonical_root), isolation)
        return {"session_id": session_id, "isolation": isolation}

    def _process_orphans_list(self, params: dict[str, Any]) -> dict[str, Any]:
        """Processes an earlier Engine started that are still running."""
        _ = params
        ledger = self._turns._process_ledger
        return {"orphans": ledger.orphans() if ledger is not None else []}

    def _process_orphan_stop(self, params: dict[str, Any]) -> dict[str, Any]:
        ledger = self._turns._process_ledger
        stopped = ledger is not None and ledger.stop_orphan(self._need_str(params, "id"))
        return {"stopped": bool(stopped)}

    def _persistent(self) -> list[tuple[str, Any, Any]]:
        rows = []
        for session_id, registry in list(self._turns._desktop_processes.items()):
            for handle in registry.list():
                if handle.exit_code is None and getattr(handle, "persist", False):
                    rows.append((session_id, registry, handle))
        return rows

    def _process_persistent_list(self, params: dict[str, Any]) -> dict[str, Any]:
        """Running processes the model asked to keep: the desktop asks before quitting."""
        _ = params
        return {
            "processes": [
                {
                    "session_id": session_id,
                    "handle": handle.id,
                    "name": handle.name,
                    "command": handle.command
                    if isinstance(handle.command, str)
                    else " ".join(map(str, handle.command)),
                    "port": handle.port,
                }
                for session_id, _registry, handle in self._persistent()
            ]
        }

    def _process_persistent_stop(self, params: dict[str, Any]) -> dict[str, Any]:
        stopped = []
        for session_id, registry, handle in self._persistent():
            registry.kill(handle)
            stopped.append({"session_id": session_id, "handle": handle.id})
        return {"stopped": stopped}

    def stop_owned_processes(self) -> None:
        """At exit: stop what the model left running, except what it asked to keep (#90).

        Quick by design: the next Engine waits on the home lock. With Job
        Objects, Windows ends whatever this misses when the process goes.
        """
        for registry in list(self._turns._desktop_processes.values()):
            with contextlib.suppress(Exception):
                registry.stop_all(include_persistent=False)
        with contextlib.suppress(Exception):
            self._pty.shutdown()
        with contextlib.suppress(Exception):
            self._previews.close()

    def _project_init_start(self, params: dict[str, Any]) -> dict[str, Any]:
        """`/init` (#81): a read-only turn that proposes the project's RINARI.md."""
        return self._turns.start_init_turn(self._need_str(params, "session_id"))

    def _project_instructions_resolve(self, params: dict[str, Any]) -> dict[str, Any]:
        """Save (as proposed or edited) or discard a /init proposal (#81).

        Only «Guardar» writes, and only the RINARI.md of the conversation's
        project, whatever path the proposal event carries.
        """
        from rinari.tools.native.instructions import INSTRUCTIONS_FILE, MAX_CONTENT_CHARS

        session_id = self._need_str(params, "session_id")
        proposal_id = self._need_str(params, "proposal_id")
        decision = self._need_str(params, "decision")
        if decision not in {"save", "discard"}:
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'decision' must be 'save' or 'discard'."
            )
        proposal = self._turns.instructions_proposal(session_id, proposal_id)
        if proposal is None:
            raise NotFoundError(f"No /init proposal {proposal_id} in this conversation.")
        record = self._services.sessions.show(session_id)
        root = Path(record.project_root_snapshot) if record.project_root_snapshot else None
        if root is None or not root.is_dir():
            raise EngineProtocolError(INVALID_PARAMS, "This conversation has no project folder.")
        path = root / INSTRUCTIONS_FILE
        result: dict[str, Any] = {
            "proposal_id": proposal_id,
            "status": "discarded",
            "path": str(path),
        }
        if decision == "save":
            content = params.get("content")
            if content is None:
                content = proposal.get("content") or ""
            if not isinstance(content, str) or not content.strip():
                raise EngineProtocolError(INVALID_PARAMS, "Param 'content' must be the whole file.")
            if len(content) > MAX_CONTENT_CHARS:
                raise EngineProtocolError(
                    INVALID_PARAMS, f"RINARI.md is read up to {MAX_CONTENT_CHARS} characters."
                )
            path.write_text(content.rstrip() + "\n", encoding="utf-8")
            result.update(
                status="saved", edited=content.strip() != str(proposal.get("content") or "").strip()
            )
        self._turns.emit_instructions_resolution(session_id, proposal.get("turn_id"), result)
        return result

    def _flow_get(self, params: dict[str, Any]) -> dict[str, Any]:
        """Stages of a project or of a lone chat, derived from persisted facts."""
        project_id = self._opt_str(params, "project_id")
        session_id = self._opt_str(params, "session_id")
        if bool(project_id) == bool(session_id):
            raise EngineProtocolError(
                INVALID_PARAMS, "Provide exactly one of 'project_id' or 'session_id'."
            )
        # `before` es el id de una etapa: pide el tramo anterior a ella. La
        # respuesta dice si truncó y por dónde seguir; el cliente no adivina.
        return collect_flow(
            self._services,
            project_id=project_id,
            session_id=session_id,
            before=self._opt_str(params, "before"),
        )

    # -- tasks / verification / checkpoints / working tree --------------------

    @staticmethod
    def _need_path(params: dict[str, Any]) -> str:
        path = params.get("path")
        if not isinstance(path, str) or not path:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'path' must be a non-empty string.")
        return path

    def _task_tree(self, params: dict[str, Any]) -> dict[str, Any]:
        tree = self._services.tasks.tree(self._need_path(params))
        return {"tasks": tree["tasks"], "depths": tree["depths"]}

    def _task_get(self, params: dict[str, Any]) -> dict[str, Any]:
        task_id = params.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'task_id' must be a non-empty string.")
        self._need_path(params)
        # The owner's client names the task: it is shown whatever its project.
        return {"task": self._services.tasks.show(None, task_id)}

    def _verification_latest(self, params: dict[str, Any]) -> dict[str, Any]:
        kinds = params.get("kinds")
        if kinds is not None and (
            not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds)
        ):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'kinds' must be a list of strings.")
        limit = params.get("limit", 50)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'limit' must be an int in 1..500.")
        rows = self._services.verification.latest(
            self._need_path(params),
            kinds=tuple(kinds) if kinds is not None else None,
            limit=limit,
        )
        return {"records": rows}

    def _verification_plan(self, params: dict[str, Any]) -> dict[str, Any]:
        changed = params.get("changed_files", [])
        if not isinstance(changed, list) or not all(isinstance(f, str) for f in changed):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'changed_files' must be a list of strings."
            )
        plan = self._services.verification.plan(self._need_path(params), changed)
        return {
            "plan": {
                "changed": list(plan.changed),
                "sources": list(plan.sources),
                "tests": list(plan.tests),
                "targeted": list(plan.targeted),
                "adjacent": list(plan.adjacent),
                "broader": list(plan.broader),
                "test_commands": list(plan.test_commands),
                "lint_commands": list(plan.lint_commands),
                "typecheck_commands": list(plan.typecheck_commands),
                "build_commands": list(plan.build_commands),
                "risk": plan.risk,
                "reasons": list(plan.reasons),
            }
        }

    def _checkpoint_list(self, params: dict[str, Any]) -> dict[str, Any]:
        path = params.get("path")
        if path is not None and (not isinstance(path, str) or not path):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'path' must be a non-empty string.")
        return {"checkpoints": self._services.checkpoints.list(path)}

    def _checkpoint_show(self, params: dict[str, Any]) -> dict[str, Any]:
        checkpoint_id = params.get("checkpoint_id")
        if not isinstance(checkpoint_id, str) or not checkpoint_id:
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'checkpoint_id' must be a non-empty string."
            )
        return {"checkpoint": self._services.checkpoints.show(checkpoint_id)}

    def _checkpoint_restore(self, params: dict[str, Any]) -> dict[str, Any]:
        checkpoint_id = params.get("checkpoint_id")
        if checkpoint_id is not None and not isinstance(checkpoint_id, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'checkpoint_id' must be a string.")
        preview = params.get("preview", False)
        if not isinstance(preview, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'preview' must be a boolean.")
        allow_mixed = params.get("allow_mixed", False)
        if not isinstance(allow_mixed, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'allow_mixed' must be a boolean.")
        root = self._need_path(params)
        result = self._services.checkpoints.restore(
            root,
            checkpoint_id=checkpoint_id,
            preview=preview,
            allow_mixed=allow_mixed,
        )
        # Restaurar cambia hechos que un flujo lee y ocurre **fuera** de un
        # turno, así que no hay ningún evento de actividad que lo delate: sin
        # esto, la vista se queda con el estado anterior hasta que el usuario
        # refresque a mano. Una previsualización no cambia nada y no avisa.
        if not preview:
            self._emit_flow_invalidated(root=str(root), reason="checkpoint.restore")
        return {"result": result}

    def _emit_flow_invalidated(
        self, *, root: str, reason: str, project_id: str | None = None
    ) -> None:
        """Avisa de que el flujo de un alcance dejó de estar al día.

        Lleva el alcance y el motivo, no el flujo: es una señal para volver a
        consultar, y el que consulte comparará la `revision` que reciba con la
        que ya tenga. Mandar la proyección aquí obligaría a calcularla aunque
        nadie estuviera mirando esa vista.
        """
        self._turns.emit_external(
            event(
                "flow.invalidated",
                {"root": root, "project_id": project_id, "reason": reason},
            )
        )

    def _project_changes(self, params: dict[str, Any]) -> dict[str, Any]:
        status = git_files(Path(self._need_path(params)))
        return {
            "available": status.available,
            "branch": status.branch,
            "head": status.head,
            "dirty": status.dirty,
            "files": list(status.files),
        }

    def _project_diff(self, params: dict[str, Any]) -> dict[str, Any]:
        file = params.get("file")
        if file is not None and (not isinstance(file, str) or not file):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'file' must be a non-empty string.")
        max_chars = params.get("max_chars", 200_000)
        if (
            not isinstance(max_chars, int)
            or isinstance(max_chars, bool)
            or not 1_000 <= max_chars <= 1_000_000
        ):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'max_chars' must be an int in 1000..1000000."
            )
        try:
            result = git_diff(Path(self._need_path(params)), file, max_chars)
        except InvalidGitError as err:
            raise EngineProtocolError(INVALID_PARAMS, f"Cannot diff: {err}") from err
        return result

    def _project_list_recent(self, params: dict[str, Any]) -> dict[str, Any]:
        limit = params.get("limit", 20)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'limit' must be an int in 1..100.")
        return {
            "projects": self._services.projects.list_recent(
                limit=limit, rinari_profile_id=self._profile_filter(params)
            )
        }

    def _project_view(self, project: Any) -> dict[str, Any]:
        root = Path(project.canonical_root)
        return {
            "id": project.id,
            "name": project.name or root.name or project.canonical_root,
            "description": project.description,
            "canonical_root": project.canonical_root,
            "root": project.canonical_root,
            "git_fingerprint": project.git_fingerprint,
            "pinned": project.pinned,
            "archived": project.archived,
            "rinari_profile_id": project.rinari_profile_id,
            "permission_profile": default_permission(project),
            "created_at": project.created_at,
            "updated_at": project.updated_at,
            "last_opened_at": project.last_opened_at or project.updated_at,
            "git_head": HEADS.get(project.canonical_root).as_dict(),
            "folders": [
                {
                    "path": folder["path"],
                    "primary": folder["primary"],
                    "position": folder["position"],
                    "exists": Path(folder["path"]).is_dir(),
                    "git_head": HEADS.get(folder["path"]).as_dict(),
                }
                for folder in self._services.projects.folders.list(project.id)
            ],
        }

    def _project_list(self, params: dict[str, Any]) -> dict[str, Any]:
        include_archived = params.get("include_archived", False)
        if not isinstance(include_archived, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'include_archived' must be boolean.")
        projects = self._services.projects.list(
            include_archived=include_archived, rinari_profile_id=self._profile_filter(params)
        )
        return {"projects": [self._project_view(project) for project in projects]}

    def _project_get(self, params: dict[str, Any]) -> dict[str, Any]:
        project = self._services.projects.get(self._need_str(params, "project_id"))
        view = self._project_view(project)
        root = Path(project.canonical_root)
        view.update(
            {
                "exists": root.is_dir(),
                "rinari_initialized": (root / ".rinari" / "project.toml").is_file(),
                "trusted": root.is_dir() and self._services.trust.status(root).state == "trusted",
            }
        )
        # Per-folder trust only here: it runs git, too costly for lists.
        for folder in view["folders"]:
            path = Path(folder["path"])
            folder["trust_state"] = (
                self._services.trust.status(path).state if path.is_dir() else "not-found"
            )
        return {"project": view}

    def _project_add(self, params: dict[str, Any]) -> dict[str, Any]:
        root = self._openable_root(params)
        if is_home_root(root, self._services.ctx.home):
            raise PermissionDeniedError("$HOME is never an implicit project workspace")
        name = self._opt_str(params, "name")
        description = self._opt_str(params, "description") or ""
        project, created = self._services.projects.add(
            root,
            name=name,
            description=description,
            rinari_profile_id=self._profile_param(params),
        )
        return {"project": self._project_view(project), "created": created}

    def _project_update(self, params: dict[str, Any]) -> dict[str, Any]:
        project_id = self._need_str(params, "project_id")
        name = params.get("name")
        description = params.get("description")
        pinned = params.get("pinned")
        archived = params.get("archived")
        permission_profile = params.get("permission_profile")
        if permission_profile is not None and not isinstance(permission_profile, str):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'permission_profile' must be a string ('' clears it)."
            )
        if name is not None and not isinstance(name, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'name' must be a string.")
        if description is not None and not isinstance(description, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'description' must be a string.")
        if pinned is not None and not isinstance(pinned, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'pinned' must be boolean.")
        if archived is not None and not isinstance(archived, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'archived' must be boolean.")
        project = self._services.projects.update(
            project_id,
            name=name,
            description=description,
            pinned=pinned,
            archived=archived,
            permission_profile=permission_profile,
        )
        return {"project": self._project_view(project)}

    def _with_a_turn(self, sessions: list[Any]) -> list[str]:
        """Those that would refuse to be archived or deleted: asked before the first
        one, a project does not stay half removed."""
        return [
            record.id
            for record in sessions
            if self._turns.has_active_turn(record.id)
            or self._services.sessions.turn_running(record.id)
        ]

    def _project_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        project_id = self._need_str(params, "project_id")
        policy = params.get("session_policy", "archive")
        if policy not in ("keep", "archive", "delete"):
            raise EngineProtocolError(
                INVALID_PARAMS,
                "Param 'session_policy' must be keep, archive, or delete.",
            )
        project = self._services.projects.get(project_id)
        sessions = self._services.sessions.list(project_id=project.id, limit=100_000)
        if policy != "keep":
            active = self._with_a_turn(sessions)
            if active:
                raise EngineProtocolError(
                    TURN_RUNNING,
                    "A project session has a running turn; cancel it before removal.",
                    details={"session_ids": active},
                )
        affected = 0
        files = []
        if policy == "archive":
            for record in sessions:
                self._services.sessions.archive(record.id)
                affected += 1
        elif policy == "delete":
            for record in sessions:
                files.append(self._session_delete({"ref": record.id, "cascade": True})["files"])
                affected += 1
        project = self._services.projects.archive(project.id)
        return {
            "project": self._project_view(project),
            "session_policy": policy,
            "sessions_affected": affected,
            "files": total_files(files),
            "filesystem_deleted": False,
        }

    def _project_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        """Delete an archived project for good, with everything Rinari keeps about it.

        `project.remove` only archives, so an archived project stayed in the
        sidebar forever. This is the irreversible step and it asks for the
        reversible one first: only an archived project can be deleted. Its
        sessions go with it (cascade), and so do its checkpoints, scheduled
        tasks, memory, tasks, verification records, index and trust. The
        folder and its files are never touched.
        """
        project_id = self._need_str(params, "project_id")
        project = self._services.projects.get(project_id)
        if not project.archived:
            raise ConflictError(
                f"Project {project.id} is not archived; archive it before deleting it."
            )
        sessions = self._services.sessions.list(project_id=project.id, limit=100_000)
        running = self._with_a_turn(sessions)
        if running:
            raise EngineProtocolError(
                TURN_RUNNING,
                "A project session has a running turn; cancel it before deleting the project.",
                details={"session_ids": running},
            )
        files = [
            self._session_delete({"ref": record.id, "cascade": True})["files"]
            for record in sessions
        ]
        # By stored root, not through the service: the folder may be gone or no
        # longer a Git repository, and deleting must still work.
        checkpoints = self._services.checkpoints.repo.list(project.canonical_root, limit=100_000)
        for checkpoint in checkpoints:
            self._services.checkpoints.remove(checkpoint["id"])
        schedules = [
            task for task in self._schedule.tasks.list() if task.get("project_id") == project.id
        ]
        for task in schedules:
            self._schedule.delete({"task_id": task["id"]})
        removed = self._services.projects.purge(project.id)
        return {
            "deleted": {"id": project.id, "root": project.canonical_root},
            "sessions_deleted": len(sessions),
            "files": total_files(files),
            "checkpoints_deleted": len(checkpoints),
            "schedules_deleted": len(schedules),
            "records_deleted": removed,
            "filesystem_deleted": False,
        }

    def _project_open(self, params: dict[str, Any]) -> dict[str, Any]:
        """Upsert a project root and return it with its recommended session.

        Reuses the existing session for the root when there is one (touching
        its activity so recents reflect the open); otherwise creates a
        session and promotes it to PROJECT. Never invents a workspace out
        of $HOME.
        """
        root = self._openable_root(params)
        if is_home_root(root, self._services.ctx.home):
            raise PermissionDeniedError(
                "$HOME is never an implicit project workspace",
                hint="Open a project subdirectory instead.",
            )
        project = self._services.projects.upsert(
            root, rinari_profile_id=self._profile_param(params)
        )
        existing = self._services.sessions.latest_for_root(root)
        created = False
        if existing is None:
            # A desktop session is born in a real mode; the legacy default
            # ("ask") left no mode selected in the composer.
            record = self._services.sessions.new(cwd=root, mode="build")
            if record.kind != "PROJECT":
                record = self._services.sessions.promote(record.id, root)
            created = True
        else:
            record = self._services.sessions.touch(existing.id)
        return {
            "project": self._project_view(project),
            "session": session_to_dict(record),
            "created": created,
        }

    def _session_summary(self, params: dict[str, Any]) -> dict[str, Any]:
        """Sources, results, connectors and background work of a conversation
        (plan 0.4.0 #82): what the «Resumen» panel cannot gather by itself."""
        from rinari.engine_protocol.summary import build_summary

        return build_summary(self, self._need_str(params, "session_id"))

    def _summary_observe(self, frame: dict[str, Any]) -> None:
        from rinari.engine_protocol.summary import changed_by

        if frame.get("event") == "session.summary.changed":
            return
        reason = changed_by(frame)
        session_id = (frame.get("payload") or {}).get("session_id")
        if reason is None or not isinstance(session_id, str) or not session_id:
            return
        with self._repo_lock:
            if session_id in self._summary_pending:
                return
            self._summary_pending.add(session_id)

        def announce() -> None:
            with self._repo_lock:
                self._summary_pending.discard(session_id)
            self._turns.emit_external(
                event("session.summary.changed", {"session_id": session_id, "reason": reason})
            )

        timer = threading.Timer(1.0, announce)
        timer.daemon = True
        timer.start()

    def _repo_cwd(self, params: dict[str, Any]) -> tuple[str, Path | None]:
        record = self._services.sessions.show(self._need_str(params, "session_id"))
        folder = record.current_cwd or record.project_root_snapshot
        return record.id, Path(folder) if folder else None

    def _repo_status(self, params: dict[str, Any]) -> dict[str, Any]:
        """The conversation's repository for «Resumen» (plan 0.4.0 #82), read-only.

        Git is answered now; the GitHub part (`gh` sign-in, the branch's pull
        requests and checks) comes from a cache and, when stale or with
        `refresh`, is read in the background and announced with
        `repo.status.updated`. `remote_pending` says one is on its way.
        """
        from rinari.engine_protocol import repo

        refresh = params.get("refresh", False)
        if not isinstance(refresh, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'refresh' must be a boolean.")
        session_id, cwd = self._repo_cwd(params)
        status = repo.local_status(cwd)
        key = repo.remote_key(status)
        cached, fresh = repo.cached_remote(key) if key else (None, True)
        pending = bool(key) and (refresh or not fresh)
        if pending:
            self._repo_refresh(session_id, status, key)
        return {
            "session_id": session_id,
            **status,
            "gh": (cached or {}).get("gh"),
            "prs": (cached or {}).get("prs", []),
            "remote_pending": pending,
        }

    def _repo_refresh(self, session_id: str, status: dict[str, Any], key: tuple[str, str]) -> None:
        from rinari.engine_protocol import repo

        with self._repo_lock:
            if key in self._repo_refreshing:
                return
            self._repo_refreshing.add(key)

        def read() -> None:
            try:
                info = repo.remote_info(key)
                self._turns.emit_external(
                    event(
                        "repo.status.updated",
                        {"session_id": session_id, **status, **info, "remote_pending": False},
                    )
                )
            except Exception:
                logger.exception("repo.status GitHub read failed")
            finally:
                with self._repo_lock:
                    self._repo_refreshing.discard(key)

        threading.Thread(target=read, name="repo-status", daemon=True).start()

    def _repo_pr_create(self, params: dict[str, Any]) -> dict[str, Any]:
        """Open a pull request for the branch with `gh` (plan 0.4.0 #82).

        The desktop confirms first. Checks that need no network answer now
        (INVALID_PARAMS-style codes such as NOT_PUSHED); `gh` runs in the
        background and ends with `repo.pr.created` or `repo.pr.failed`.
        """
        from rinari.engine_protocol import repo

        title = self._need_str(params, "title").strip()
        base = self._need_str(params, "base").strip()
        body = params.get("body", "")
        if not isinstance(body, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'body' must be a string.")
        if not title or not base:
            raise EngineProtocolError(INVALID_PARAMS, "Params 'title' and 'base' are required.")
        session_id, cwd = self._repo_cwd(params)
        status = repo.local_status(cwd)
        try:
            repo.check_pr(status, base)
        except repo.RepoError as exc:
            raise EngineProtocolError(exc.code, exc.message, details=exc.details) from exc
        job_id = self._services.ctx.ids.new("job")

        def create() -> None:
            try:
                created = repo.pr_create(status, title, base, body)
            except repo.RepoError as exc:
                payload = {"code": exc.code, "message": exc.message, "details": exc.details}
                self._turns.emit_external(
                    event(
                        "repo.pr.failed",
                        {"session_id": session_id, "job_id": job_id, "error": payload},
                    )
                )
                return
            except Exception as exc:  # defensive: the desktop must hear back
                payload = {"code": "PR_CREATE_FAILED", "message": str(exc)[:500], "details": {}}
                self._turns.emit_external(
                    event(
                        "repo.pr.failed",
                        {"session_id": session_id, "job_id": job_id, "error": payload},
                    )
                )
                return
            self._turns.emit_external(
                event("repo.pr.created", {"session_id": session_id, "job_id": job_id, **created})
            )
            key = repo.remote_key(status)
            if key:
                repo.forget_remote(key)
                self._repo_refresh(session_id, status, key)

        threading.Thread(target=create, name="repo-pr-create", daemon=True).start()
        return {"status": "started", "job_id": job_id, "session_id": session_id}

    def _project_status(self, params: dict[str, Any]) -> dict[str, Any]:
        """Git truth plus session binding: the dashboard header source."""
        project_id = params.get("project_id")
        project = None
        if project_id is not None:
            if not isinstance(project_id, str) or not project_id:
                raise EngineProtocolError(INVALID_PARAMS, "Param 'project_id' must be a string.")
            project = self._services.projects.get(project_id)
            root = Path(project.canonical_root)
        else:
            raw_path = self._need_str(params, "path")
            root = Path(raw_path).expanduser().resolve()
            project = self._services.ctx.project_repo.get_by_root(str(root))
        if not root.is_dir():
            unavailable = {
                "available": False,
                "branch": None,
                "head": None,
                "dirty": False,
                "files": [],
                "detached": False,
                "ahead": 0,
                "behind": 0,
                "error": {
                    "code": "PROJECT_PATH_MISSING",
                    "message": f"Project folder is missing: {root}",
                    "retryable": True,
                },
            }
            return {
                "project_id": project.id if project is not None else None,
                "project": {"root": str(root)},
                "root": str(root),
                "exists": False,
                "git": unavailable,
                "status": unavailable,
                "stale": False,
                "active_session_id": None,
            }
        status = git_files(root)
        bound = self._services.sessions.latest_for_root(root)
        git = {
            "available": status.available,
            "is_repo": (root / ".git").exists(),
            "branch": status.branch,
            "head": status.head,
            "dirty": status.dirty,
            "files": list(status.files),
            "changed_files": len(status.files),
            "detached": status.detached,
            "ahead": status.ahead,
            "behind": status.behind,
            "error": status.error,
        }
        return {
            "project_id": project.id if project is not None else None,
            "project": {"root": str(root)},
            "root": str(root),
            "exists": True,
            "git": git,
            "status": git,
            "stale": status.error is not None,
            "active_session_id": bound.id if bound is not None else None,
        }

    def _project_intelligence(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read-only repository understanding (docs/desktop 01-P2).

        Re-projects what the engine already computes elsewhere — repo
        summary, index status, active instruction scopes. No new scanning:
        fields the engine cannot compute are omitted, never fabricated.
        """
        from rinari.instructions.resolver import (
            provenance_for,
            resolve_project_instructions,
        )
        from rinari.repo.state import analyze_repository
        from rinari.trust import STATE_TRUSTED

        root = self._openable_root(params)
        summary = analyze_repository(root)
        trust_state = self._services.trust.status(root).state
        trusted = trust_state == STATE_TRUSTED
        entries = resolve_project_instructions(
            root,
            root,
            global_path=self._services.ctx.home / "RINARI.md",
            trusted=trusted,
        )
        scopes = [
            {"scope": entry.scope, "provenance": provenance_for(entry), "kind": entry.kind}
            for entry in entries
        ]
        # Each trusted extra folder of the project contributes its own chain.
        from rinari.cli.agent_runtime import trusted_extra_folders

        project_id = self._services.projects.folders.exact_owner(root)
        for folder in trusted_extra_folders(self._services, project_id) if project_id else ():
            scopes.extend(
                {
                    "scope": f"folder:{folder}",
                    "provenance": f"folder {folder}: {provenance_for(entry)}",
                    "kind": entry.kind,
                    "folder": str(folder),
                }
                for entry in resolve_project_instructions(folder, folder, trusted=True)
            )
        return {
            "project": {"root": str(root)},
            "repository": {
                "languages": list(summary.languages),
                "frameworks": list(summary.frameworks),
                "package_managers": list(summary.package_managers),
                "build_command": summary.build[0].command if summary.build else None,
                "test_command": summary.test[0].command if summary.test else None,
                "lint_command": summary.lint[0].command if summary.lint else None,
                "typecheck_command": (summary.typecheck[0].command if summary.typecheck else None),
                "scanned_files": summary.scanned_files,
            },
            "index": self._services.index.status(root),
            "instructions": {
                "trusted": trusted,
                "trust_state": trust_state,
                "scopes": scopes,
            },
        }

    def _project_trust(self, params: dict[str, Any]) -> dict[str, Any]:
        """Record an explicit desktop trust decision for one project root."""
        root = self._openable_root(params)
        entry = self._services.trust.add(root)
        status = self._services.trust.status(root)
        return {
            "project": {"root": str(root)},
            "trust": {
                "state": status.state,
                "canonical_path": status.canonical_path,
                "fingerprint": status.fingerprint,
                "trusted_at": entry.trusted_at,
            },
        }

    def _pty_start(self, params: dict[str, Any]) -> dict[str, Any]:
        """User-initiated terminal: the command travels visibly in the call
        (like opening a local terminal); containment is enforced by the
        PTY service (POSIX-only, real-dir cwd, never the home root)."""
        return self._pty.start(
            params.get("command"),
            cwd=params.get("cwd"),
            env=params.get("env"),
            columns=params.get("columns", 80),
            rows=params.get("rows", 24),
            session_id=params.get("session_id"),
        )

    def _pty_write(self, params: dict[str, Any]) -> dict[str, Any]:
        raw = params.get("raw", False)
        if not isinstance(raw, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'raw' must be a boolean.")
        return self._pty.write(self._need_str(params, "pty_id"), params.get("data"), raw=raw)

    def _pty_shells(self, params: dict[str, Any]) -> dict[str, Any]:
        _ = params
        return {"shells": self._pty.shells(), "supported": self._pty.supported}

    def _pty_resize(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._pty.resize(
            self._need_str(params, "pty_id"),
            params.get("columns", 80),
            params.get("rows", 24),
        )

    def _pty_read(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._pty.read(self._need_str(params, "pty_id"))

    def _pty_list(self, params: dict[str, Any]) -> dict[str, Any]:
        _ = params
        return {"ptys": self._pty.list()}

    def _pty_terminate(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._pty.terminate(self._need_str(params, "pty_id"))

    @staticmethod
    def _openable_root(params: dict[str, Any]) -> Path:
        path = params.get("path")
        if not isinstance(path, str) or not path:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'path' must be a non-empty string.")
        root = Path(path).expanduser().resolve()
        if not root.is_dir():
            raise EngineProtocolError(INVALID_PARAMS, f"Param 'path' is not a directory: {path}")
        return root

    def _workspace_file_search(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = params.get("session_id")
        query = params.get("query", "")
        limit = params.get("limit", 30)
        if not isinstance(session_id, str) or not session_id:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'session_id' is required.")
        if not isinstance(query, str) or not isinstance(limit, int) or isinstance(limit, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Invalid query or limit.")
        record = self._services.sessions.show(session_id)
        root = work_tree(record.project_root_snapshot, record.current_cwd)
        root = (root or Path(record.current_cwd)).resolve()
        needle = query.strip().lower()
        ignored = {
            ".git",
            "node_modules",
            "target",
            "dist",
            "build",
            ".venv",
            "__pycache__",
            COPIES_DIR,
        }
        matches: list[dict[str, Any]] = []
        try:
            for path in root.rglob("*"):
                inside = path.relative_to(root)
                if any(part in ignored for part in inside.parts) or not path.is_file():
                    continue
                relative = inside.as_posix()
                if needle and needle not in relative.lower():
                    continue
                if _is_supported_text_file(path):
                    matches.append(
                        {"path": str(path), "relative_path": relative, "name": path.name}
                    )
                    if len(matches) >= max(1, min(limit, 100)):
                        break
        except OSError:
            pass
        return {"root": str(root), "files": matches}

    # -- agents ---------------------------------------------------------------

    def _agent_definitions(self) -> dict[str, Any]:
        return self._services.agents.list()

    def _agent_view(self, name: str, definition: Any) -> dict[str, Any]:
        assignment = self._services.agent_configs.get(name)
        return {
            "name": definition.name,
            "description": definition.description,
            "profile": definition.profile,
            "provenance": definition.provenance,
            "tool_allowlist": list(definition.tool_allowlist),
            "budget": {
                "max_model_calls": definition.budget.max_model_calls,
                "max_tool_calls": definition.budget.max_tool_calls,
                "max_wall_time_s": definition.budget.max_wall_time_s,
            },
            "assignment": {
                "model": assignment.model,
                "fallback": assignment.fallback,
                "enabled": assignment.enabled,
                "effort": assignment.effort,
            },
        }

    def _agent_list(self, params: dict[str, Any]) -> dict[str, Any]:
        _ = params
        definitions = self._agent_definitions()
        return {
            "agents": [
                self._agent_view(name, definition)
                for name, definition in sorted(definitions.items())
            ]
        }

    def _require_agent(self, agent: Any) -> Any:
        if not isinstance(agent, str) or not agent:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'agent' must be a non-empty string.")
        definitions = self._agent_definitions()
        if agent not in definitions:
            raise NotFoundError(f"Unknown agent: {agent}")
        return definitions[agent]

    def _agent_config_get(self, params: dict[str, Any]) -> dict[str, Any]:
        definition = self._require_agent(params.get("agent"))
        return {"agent": self._agent_view(definition.name, definition)}

    def _agent_config_set(self, params: dict[str, Any]) -> dict[str, Any]:
        definition = self._require_agent(params.get("agent"))
        if params.get("clear", False) is True:
            self._services.agent_configs.clear(definition.name)
            return {"agent": self._agent_view(definition.name, definition)}
        model = params.get("model")
        fallback = params.get("fallback")
        enabled = params.get("enabled")
        if model is not None and not isinstance(model, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'model' must be a string.")
        if fallback is not None and not isinstance(fallback, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'fallback' must be a string.")
        if enabled is not None and not isinstance(enabled, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'enabled' must be a boolean.")
        clear_effort = False
        if "effort" in params:
            effort = params["effort"]
            # Explicit null clears back to inherit; unknown strings are
            # rejected, never silently coerced.
            if effort is None:
                clear_effort = True
                effort = None
            elif effort not in (
                "none",
                "minimal",
                "low",
                "medium",
                "high",
                "xhigh",
                "max",
                "ultra",
            ):
                raise EngineProtocolError(
                    INVALID_PARAMS,
                    "Param 'effort' must be none, minimal, low, medium, high, xhigh, max, "
                    "ultra or null.",
                )
        else:
            effort = None
        # Strict at config time: no dangling aliases, no tool-less models.
        # (Spawn time stays lenient so stale assignments degrade, never break.)
        held = self._services.agent_configs.get(definition.name)
        for alias in (model, fallback):
            if alias:
                self._check_agent_model(alias, (held.model, held.fallback))
        assignment = self._services.agent_configs.set(
            definition.name,
            model=model,
            fallback=fallback,
            enabled=enabled,
            effort=effort,
            clear_effort=clear_effort,
        )
        return {
            "agent": {
                **self._agent_view(definition.name, definition),
                "assignment": {
                    "model": assignment.model,
                    "fallback": assignment.fallback,
                    "enabled": assignment.enabled,
                    "effort": assignment.effort,
                },
            }
        }

    def _check_agent_model(self, alias: str, held: Collection[str | None] = ()) -> None:
        """`held`: the models it already had, which are not chosen again here."""
        models = self._services.models
        record = models.resolve(alias)
        provider = self._services.providers.get(record.provider_id)
        if alias not in held:
            model_selection.require_selectable(self._services.ctx, record, provider)
        router = ModelRouter(self._services.providers, models)
        if not router.capabilities(provider, record.id).tool_calls:
            raise EngineProtocolError(
                INVALID_PARAMS,
                f"Model {alias!r} does not support tool calls and cannot run subagents.",
            )

    def _model_capabilities(self, params: dict[str, Any]) -> dict[str, Any]:
        """Normalized capability matrix for one provider model (03-B).

        Advisory for assignment validation; the engine stays the enforcer
        at invocation time. Unknown stays unknown: gaps render as null /
        listed in `unknown`, never as an invented false.
        """
        provider_ref = params.get("provider")
        provider_model_id = params.get("provider_model_id")
        if not isinstance(provider_ref, str) or not provider_ref:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'provider' is required.")
        if not isinstance(provider_model_id, str) or not provider_model_id:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'provider_model_id' is required.")
        provider = self._services.providers.get(provider_ref)
        record = next(
            (
                model
                for model in self._services.models.list()
                if model.provider_id == provider.id and model.provider_model_id == provider_model_id
            ),
            None,
        )
        if record is None:
            raise NotFoundError(f"Model not found: {provider_model_id}")
        router = ModelRouter(self._services.providers, self._services.models)
        return {
            "provider": provider.alias,
            "provider_model_id": provider_model_id,
            "alias": record.alias,
            "availability": record.availability,
            **model_selection.described(
                self._services.ctx,
                record,
                provider,
                seen=vision.readable_settings(self._services),
            ),
            **router.capability_matrix(provider, record.id),
        }

    def _session_events(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = params.get("ref")
        if not isinstance(ref, str) or not ref:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'ref' must be a non-empty string.")
        after_seq = params.get("after_seq")
        if after_seq is not None and (
            not isinstance(after_seq, int) or isinstance(after_seq, bool) or after_seq < 0
        ):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'after_seq' must be an int >= 0.")
        limit = params.get("limit", 200)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'limit' must be an int in 1..500.")
        record = self._services.sessions.show(ref)
        rows = self._services.ctx.event_repo.list(record.id, after_seq, limit)
        events = [
            {
                "id": row.id,
                "seq": row.seq,
                "type": row.type,
                "payload": row.payload,
                "created_at": row.created_at,
            }
            for row in rows
        ]
        return {"session_id": record.id, "events": events, "has_more": len(events) == limit}

    # -- Presencia: the one conversation that never ends -------------------------

    @staticmethod
    def _keep_presence(record: Any) -> None:
        if presence.is_presence(record):
            raise EngineProtocolError(
                "CONFLICT",
                "Presencia's conversation cannot be closed, archived or deleted; "
                "turn the mode off instead.",
                details={"session_id": record.id},
            )

    def _presence_session(self) -> Any:
        """The conversation, created the first time the mode is on."""
        ctx = self._services.ctx
        known = presence.session_id(ctx)
        if known is not None:
            try:
                record = self._services.sessions.show(known)
            except NotFoundError:
                record = None
            if record is not None and presence.is_presence(record):
                return record
        created = self._session_create(
            {
                "chat": True,
                "title": presence.TITLE,
                "permission_profile": presence.PERMISSION_PROFILE,
            }
        )["session"]["id"]
        ctx.session_repo.set_lineage(created, None, presence.LINEAGE_PRESENCE, None)
        presence.remember_session(ctx, created)
        return self._services.sessions.show(created)

    def _presence_view(self) -> dict[str, Any]:
        on = presence.enabled(self._services.ctx)
        return {
            "enabled": on,
            "session": session_to_dict(self._presence_session()) if on else None,
            "chat_permissions": presence.chat_permissions(self._services.ctx),
            "autonomy": self._turns.autonomy.view(),
            "messages": presence_messages.messages(self._services.ctx),
        }

    # -- «Rinari atiende tus mensajes» (plan 0.4.6 §11.2) ---------------------

    def _presence_messages_get(self, params: dict[str, Any]) -> dict[str, Any]:
        """The inboxes and rules, and her latest replies (proposed and sent)."""
        limit = (params or {}).get("limit", 50)
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'limit' must be a number.")
        desk = self._turns.autonomy.messages
        return {"messages": desk.settings(), "replies": desk.list(limit)}

    def _presence_messages_set(self, params: dict[str, Any]) -> dict[str, Any]:
        """Change the inboxes, rules, what happens with strangers or the brake.
        `inboxes` and `rules` replace the whole list."""
        changes = {
            key: value
            for key, value in (params or {}).items()
            if key in ("inboxes", "rules", "unknown", "max_in_row")
        }
        if not changes:
            raise EngineProtocolError(
                INVALID_PARAMS, "Give 'inboxes', 'rules', 'unknown' or 'max_in_row'."
            )
        try:
            settings = presence_messages.set_messages(self._services.ctx, changes)
        except ValueError as exc:
            raise EngineProtocolError(INVALID_PARAMS, str(exc)) from None
        self._turns.autonomy.messages_changed()
        return {"messages": settings}

    def _presence_inbox_signal(self, params: dict[str, Any]) -> dict[str, Any]:
        """The host: a page inbox's unread counter changed."""
        try:
            return self._turns.autonomy.messages.signal(params or {})
        except InvalidUsageError as exc:
            raise EngineProtocolError(INVALID_PARAMS, str(exc)) from None
        except NotFoundError as exc:
            raise EngineProtocolError("NOT_FOUND", str(exc)) from None

    def _presence_proposal_resolve(self, params: dict[str, Any]) -> dict[str, Any]:
        """The owner sends (as is, or with `text` changed) or discards a reply
        she proposed."""
        try:
            return self._turns.autonomy.messages.resolve(params or {})
        except InvalidUsageError as exc:
            raise EngineProtocolError(INVALID_PARAMS, str(exc)) from None
        except NotFoundError as exc:
            raise EngineProtocolError("NOT_FOUND", str(exc)) from None

    def _presence_get(self, params: dict[str, Any]) -> dict[str, Any]:
        _ = params
        return {"presence": self._presence_view()}

    def _presence_set(self, params: dict[str, Any]) -> dict[str, Any]:
        """`enabled` turns the mode on or off; `chat_permissions` says how the
        chats Presencia opens may work (plan 0.4.6 §9.2). One of them, or both."""
        params = params or {}
        value = params.get("enabled")
        permissions = params.get("chat_permissions")
        autonomy = params.get("autonomy")
        if value is None and permissions is None and autonomy is None:
            raise EngineProtocolError(
                INVALID_PARAMS, "Give 'enabled', 'chat_permissions' or 'autonomy'."
            )
        if autonomy is not None and not isinstance(autonomy, dict):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'autonomy' must be an object.")
        if value is not None and not isinstance(value, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'enabled' must be a boolean.")
        if permissions is not None and permissions not in presence.CHAT_PERMISSIONS:
            raise EngineProtocolError(
                INVALID_PARAMS,
                "Param 'chat_permissions' must be one of "
                + ", ".join(presence.CHAT_PERMISSIONS)
                + ".",
            )
        if permissions is not None:
            presence.set_chat_permissions(self._services.ctx, permissions)
        if autonomy:
            try:
                settings = presence.set_autonomy(self._services.ctx, autonomy)
            except ValueError as exc:
                raise EngineProtocolError(INVALID_PARAMS, str(exc)) from None
            if settings["paused"]:
                self._turns.autonomy.paused()
            self._turns.emit_external(event("presence.autonomy.changed", {"what": "settings"}))
        if value is not None:
            was_on = presence.enabled(self._services.ctx)
            presence.set_enabled(self._services.ctx, value)
            if not value:
                # Off is off: her automation turn in flight stops (the owner's
                # own turn finishes) and nothing starts another (owner, 0.4.6).
                self._turns.presence_stopped(presence.session_id(self._services.ctx))
            # The host watches her inboxes only while she is on (plan 0.4.6 §11.2).
            self._turns.emit_external(event("presence.autonomy.changed", {"what": "settings"}))
            if value and not was_on:
                view = self._presence_view()
                # What came for her while she was off reaches her now, once.
                self._turns.presence_resumed((view.get("session") or {}).get("id"))
                self._teams.tick()
                return {"presence": view}
        return {"presence": self._presence_view()}

    def _presence_moved(self, handler: Any) -> Any:
        """Adopting or releasing Presencia turns her on or off here: the host
        reads again (her inboxes open or close)."""

        def run(params: dict[str, Any]) -> dict[str, Any]:
            result = handler(params)
            self._turns.emit_external(event("presence.autonomy.changed", {"what": "settings"}))
            return result

        return run

    # -- the owner's desktop (plan 0.4.6 §8) -----------------------------------

    def _desktop_view(self) -> dict[str, Any]:
        import sys

        from rinari.desktop import allowed, confirm_irreversible
        from rinari.desktop.backend import has_display

        backend = getattr(self._turns, "desktop_backend", None)
        platform = getattr(backend, "platform", None) or {
            "win32": "windows",
            "darwin": "macos",
        }.get(sys.platform, "linux")
        return {
            "allowed": allowed(self._services.ctx.config_repo),
            "confirm_irreversible": confirm_irreversible(self._services.ctx.config_repo),
            "available": has_display(),
            "platform": platform,
        }

    def _desktop_get(self, params: dict[str, Any]) -> dict[str, Any]:
        _ = params
        return {"desktop": self._desktop_view()}

    def _desktop_set(self, params: dict[str, Any]) -> dict[str, Any]:
        """The owner's switches: «Permitir que Rinari use esta PC» (CU-4, on by
        default) and whether what cannot be undone beyond this PC asks first
        (RC-2, on by default). Either one, or both."""
        params = params or {}
        allowed = params.get("allowed")
        confirm = params.get("confirm_irreversible")
        if allowed is None and confirm is None:
            raise EngineProtocolError(
                INVALID_PARAMS, "Give 'allowed' or 'confirm_irreversible' (booleans)."
            )
        for name, value in (("allowed", allowed), ("confirm_irreversible", confirm)):
            if value is not None and not isinstance(value, bool):
                raise EngineProtocolError(INVALID_PARAMS, f"Param '{name}' must be a boolean.")
        from rinari.desktop import set_allowed, set_confirm_irreversible
        from rinari.shared.clock import now_iso

        stamp = now_iso(self._services.ctx.clock)
        if allowed is not None:
            set_allowed(self._services.ctx.config_repo, allowed, stamp)
        if confirm is not None:
            set_confirm_irreversible(self._services.ctx.config_repo, confirm, stamp)
        return {"desktop": self._desktop_view()}

    def _desktop_screen(self, params: dict[str, Any]) -> dict[str, Any]:
        """What the desktop app needs to place Rinari's orb (idea-orbe.md §3).

        `fullscreen` is the monitor an app fills right now (a game, a video),
        in physical pixels, or null. The app hides the orb there. It is the
        host asking, not a model: the owner's switch does not apply.
        """
        _ = params
        backend = self._turns.desktop_backend_now()
        rect = None
        if backend is not None:
            try:
                rect = backend.fullscreen()
            except Exception:  # a system call that fails only means «cannot tell»
                rect = None
        return {"screen": {"fullscreen": rect.as_dict() if rect is not None else None}}

    # -- souls ----------------------------------------------------------------

    def _soul_store(self) -> SoulStore:
        return SoulStore(self._services.ctx.home)

    @staticmethod
    def _soul_view(definition: Any) -> dict[str, Any]:
        return {
            "id": definition.id,
            "name": definition.name,
            "version": definition.version,
            "description": definition.description,
            "source": definition.source,
        }

    def _soul_list(self, params: dict[str, Any]) -> dict[str, Any]:
        _ = params
        store = self._soul_store()
        # `active_id` is only an explicit activation. A fresh home has none
        # and still speaks as the bundled default, so the list also says which
        # Soul is in effect: showing "Activate" on the one already in use
        # misrepresented the state.
        effective = self._soul_global_effective()
        return {
            "souls": [self._soul_view(d) for d in store.list()],
            "active_id": store.active_id(),
            "effective_id": effective["soul_id"],
            "effective_source": effective["source"],
        }

    def _soul_get(self, params: dict[str, Any]) -> dict[str, Any]:
        soul_id = params.get("id")
        if not isinstance(soul_id, str) or not soul_id:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'id' must be a non-empty string.")
        definition = self._soul_store().get(soul_id)
        return {"soul": {**self._soul_view(definition), "identity": definition.identity}}

    def _soul_create(self, params: dict[str, Any]) -> dict[str, Any]:
        soul_id = params.get("id")
        name = params.get("name")
        identity = params.get("identity")
        if not isinstance(soul_id, str) or not soul_id:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'id' must be a non-empty string.")
        if not isinstance(name, str) or not name:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'name' must be a non-empty string.")
        # Empty text is allowed: the soul speaks only with the level (#87).
        if not isinstance(identity, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'identity' must be a string.")
        description = params.get("description") or ""
        version = params.get("version") or "1.0"
        if not isinstance(description, str) or not isinstance(version, str):
            raise EngineProtocolError(
                INVALID_PARAMS, "Params 'description'/'version' must be strings."
            )
        definition = self._soul_store().create(
            soul_id, name=name, identity=identity, description=description, version=version
        )
        return {"soul": {**self._soul_view(definition), "identity": definition.identity}}

    def _soul_export(self, params: dict[str, Any]) -> dict[str, Any]:
        """Plan 0.4.0 #87: a soul into a folder the owner picked."""
        soul_id = self._need_str(params, "id")
        folder = self._need_str(params, "folder")
        target = self._soul_store().export(soul_id, Path(folder))
        return {"path": str(target), "files": ["soul.toml", "identity.md"]}

    def _soul_import(self, params: dict[str, Any]) -> dict[str, Any]:
        """Plan 0.4.0 #87: a soul from files the owner picked (folder, or .toml + .md)."""
        paths = params.get("paths")
        if (
            not isinstance(paths, list)
            or not 1 <= len(paths) <= 4
            or not all(isinstance(path, str) and path for path in paths)
        ):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'paths' must list 1..4 paths.")
        definition = self._soul_store().import_files([Path(path) for path in paths])
        return {"soul": {**self._soul_view(definition), "identity": definition.identity}}

    def _soul_update(self, params: dict[str, Any]) -> dict[str, Any]:
        soul_id = params.get("id")
        if not isinstance(soul_id, str) or not soul_id:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'id' must be a non-empty string.")
        fields: dict[str, Any] = {}
        for key in ("name", "identity", "description", "version"):
            if params.get(key) is not None:
                fields[key] = params[key]
        definition = self._soul_store().update(soul_id, **fields)
        return {"soul": {**self._soul_view(definition), "identity": definition.identity}}

    def _soul_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        soul_id = params.get("id")
        if not isinstance(soul_id, str) or not soul_id:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'id' must be a non-empty string.")
        self._soul_store().remove(soul_id)
        return {"removed": {"id": soul_id}}

    def _soul_activate(self, params: dict[str, Any]) -> dict[str, Any]:
        soul_id = params.get("id")
        if not isinstance(soul_id, str) or not soul_id:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'id' must be a non-empty string.")
        definition = self._soul_store().activate(soul_id)
        return {"soul": self._soul_view(definition)}

    def _soul_effective(self, record: Any) -> dict[str, Any]:
        """Engine-owned Soul resolution (docs/desktop 04): the session pin
        wins; otherwise the global Soul 3.0 chain applies. A pin pointing
        at a removed Soul fails loudly (NOT_FOUND) instead of silently
        falling back to another personality."""
        store = self._soul_store()
        if record.soul_id is not None:
            try:
                store.get(record.soul_id)
            except NotFoundError:
                raise NotFoundError(f"Session pins unknown soul: {record.soul_id}") from None
            return {"soul_id": record.soul_id, "source": "session"}
        return self._soul_global_effective()

    def _soul_global_effective(self) -> dict[str, Any]:
        """The Soul 3.0 chain without a session pin: activation, legacy
        `soul.md`, bundled default."""
        from rinari.soul.store import DEFAULT_SOUL_ID

        store = self._soul_store()
        active = store.active_id()
        if active is not None:
            try:
                store.get(active)
            except NotFoundError:
                pass
            else:
                return {"soul_id": active, "source": "global"}
        if (self._services.ctx.home / "soul.md").is_file():
            return {"soul_id": None, "source": "legacy"}
        try:
            store.get(DEFAULT_SOUL_ID)
        except NotFoundError:
            return {"soul_id": None, "source": "default"}
        return {"soul_id": DEFAULT_SOUL_ID, "source": "default"}

    def _soul_settings_view(self) -> dict[str, Any]:
        from rinari.soul.intensity import DEFAULT_INTENSITY, INTENSITIES

        return {
            "character_intensity": self._soul_store().character_intensity(),
            "options": list(INTENSITIES),
            "default": DEFAULT_INTENSITY,
        }

    def _soul_settings_get(self, params: dict[str, Any]) -> dict[str, Any]:
        _ = params
        return {"settings": self._soul_settings_view()}

    def _soul_settings_set(self, params: dict[str, Any]) -> dict[str, Any]:
        level = (params or {}).get("character_intensity")
        if not isinstance(level, str) or not level:
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'character_intensity' must be minimal, balanced or full."
            )
        self._soul_store().set_character_intensity(level)
        return {"settings": self._soul_settings_view()}

    def _soul_get_effective(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = params.get("ref")
        if not isinstance(ref, str) or not ref:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'ref' must be a non-empty string.")
        record = self._services.sessions.show(ref)
        return {"session_id": record.id, **self._soul_effective(record)}

    def _session_soul_set(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = params.get("ref")
        soul_id = params.get("id")
        if not isinstance(ref, str) or not ref:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'ref' must be a non-empty string.")
        if not isinstance(soul_id, str) or not soul_id:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'id' must be a non-empty string.")
        record = self._services.sessions.set_soul(ref, soul_id)
        return {"session": session_to_dict(record), **self._soul_effective(record)}

    def _session_soul_clear(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = params.get("ref")
        if not isinstance(ref, str) or not ref:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'ref' must be a non-empty string.")
        record = self._services.sessions.clear_soul(ref)
        return {"session": session_to_dict(record), **self._soul_effective(record)}

    # -- MCP connections (connectors plan, C2) ------------------------------------

    def _mcp_reconnect(self, params: dict[str, Any]) -> dict[str, Any]:
        """«Reconectar»: connect again now, in the background, whatever the wait.

        Returns at once with the server (status `connecting`); the outcome
        arrives as `mcp.status.changed`.
        """
        name = self._mcp_name(params or {})
        try:
            self._services.mcp.reconnect(name)
        except LookupError:
            raise NotFoundError(f"Unknown MCP server: {name}.") from None
        row = self._services.mcp.show(name) or self._services.mcp.show(name, "project")
        if row is None:
            raise NotFoundError(f"Unknown MCP server: {name}.")
        return {"server": self._mcp_view(row)}

    # -- ecosystem (Phase 9) ----------------------------------------------------

    def _mcp_connected(self, name: str) -> bool:
        return self._services.mcp.is_connected(name)

    def _mcp_view(self, row: dict, connected: bool | None = None) -> dict[str, Any]:
        if connected is None:
            connected = self._mcp_connected(row["name"])
        return mcp_row_view(row, connected, self._services.mcp.view(row))

    def _mcp_list(self, params: dict[str, Any]) -> dict[str, Any]:
        scope = (params or {}).get("scope")
        rows = self._services.mcp.list(scope if isinstance(scope, str) else None)
        return {"servers": [self._mcp_view(r) for r in rows]}

    def _mcp_saved(self, params: dict[str, Any]) -> dict[str, Any]:
        """The saved server a request names (`mcp_server_scope_v1`).

        A global one, unless `scope` says project. `path`, a project's folder,
        says it too, and then the server has to be one that folder has.
        """
        name, scope, path = params.get("name", ""), params.get("scope"), params.get("path")
        if scope not in (None, "global", "project"):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'scope' must be global or project.")
        if path is not None and (not isinstance(path, str) or not path.strip()):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'path' must be a project's folder.")
        row = self._services.mcp.show(name, scope or ("project" if path else "global"), path)
        if row is None:
            raise NotFoundError(f"Unknown MCP server: {name}.")
        return row

    def _mcp_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"server": self._mcp_view(self._mcp_saved(params or {}))}

    @staticmethod
    def _mcp_name(params: dict[str, Any], *, required: bool = True) -> str | None:
        name = params.get("name")
        if name is None and not required:
            return None
        if not isinstance(name, str) or not name.strip():
            raise EngineProtocolError(INVALID_PARAMS, "Param 'name' is required.")
        return name

    @staticmethod
    def _mcp_fields(params: dict[str, Any]) -> dict[str, Any]:
        """Configuration fields of create/update/probe (McpService validates them)."""
        fields = (
            "transport",
            "command",
            "url",
            "env",
            "env_refs",
            "auth",
            "headers",
            "timeout_s",
        )
        return {key: params[key] for key in fields if key in params}

    def _mcp_create(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        name = self._mcp_name(params)
        fields = self._mcp_fields(params)
        from rinari.engine_protocol.agency import checked_owner

        owner = checked_owner(self._services, params.get("owner"))
        try:
            row = self._services.mcp.add(
                name,
                fields.get("command"),
                scope="global",
                env_refs=fields.get("env_refs"),
                transport=fields.get("transport"),
                url=fields.get("url"),
                env=fields.get("env"),
                auth=fields.get("auth"),
                headers=fields.get("headers"),
                timeout_s=fields.get("timeout_s"),
                # Rinari Agency (C8): the account belongs to that agent only.
                owner=owner,
            )
        except ValueError as exc:
            raise EngineProtocolError(INVALID_PARAMS, str(exc)) from exc
            row = self._services.mcp.show(name) or row
        return {"server": self._mcp_view(row, False)}

    def _mcp_update(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        name = self._mcp_name(params)
        fields = self._mcp_fields(params)
        if not fields:
            raise EngineProtocolError(INVALID_PARAMS, "Nothing to update.")
        saved = self._mcp_saved(params)
        try:
            row = self._services.mcp.update(name, fields, scope=saved["scope"])
        except LookupError:
            raise NotFoundError(f"Unknown MCP server: {name}.") from None
        except ValueError as exc:
            raise EngineProtocolError(INVALID_PARAMS, str(exc)) from exc
        return {"server": self._mcp_view(row, False)}

    def _mcp_content_trust_set(self, params: dict[str, Any]) -> dict[str, Any]:
        """`mcp.content_trust.set {name, own_content}`: its results are the owner's own."""
        params = params or {}
        name = self._mcp_name(params)
        value = params.get("own_content")
        if not isinstance(value, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'own_content' must be a boolean.")
        try:
            row = self._services.mcp.set_own_content(name, value)
        except LookupError:
            raise NotFoundError(f"Unknown MCP server: {name}.") from None
        return {"server": self._mcp_view(row, False)}

    def _mcp_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        saved = self._mcp_saved(params or {})
        name = saved["name"]
        if not self._services.mcp.remove(name, saved["scope"]):
            raise NotFoundError(f"Unknown MCP server: {name}.")
        return {"removed": {"name": name}}

    def _mcp_enable(self, params: dict[str, Any]) -> dict[str, Any]:
        saved = self._mcp_saved(params or {})
        path = (params or {}).get("path")
        row = self._services.mcp.enable(saved["name"], saved["scope"], Path(path) if path else None)
        if row is None:
            raise NotFoundError(f"Unknown MCP server: {saved['name']}.")
        return {"server": self._mcp_view(row)}

    def _mcp_disable(self, params: dict[str, Any]) -> dict[str, Any]:
        saved = self._mcp_saved(params or {})
        row = self._services.mcp.disable(saved["name"], saved["scope"])
        if row is None:
            raise NotFoundError(f"Unknown MCP server: {saved['name']}.")
        return {"server": self._mcp_view(row, False)}

    def _mcp_test(self, params: dict[str, Any]) -> dict[str, Any]:
        name = (params or {}).get("name", "")
        # Connection problems are the diagnosis: reported, never raised.
        result = self._services.mcp.test(name)
        row = self._services.mcp.show(name) or self._services.mcp.show(name, "project")
        if row is not None:
            from rinari.mcp.config import draft_from_row

            self._mcp_oauth_support(result, draft_from_row(row))
        return {"test": result}

    def _mcp_oauth_support(self, result: dict[str, Any], draft) -> None:
        """«Probar» also says whether the server signs in with OAuth (plan C1).

        Some servers answer `initialize` and `tools/list` anonymously and
        only ask for a token on `tools/call`, so this looks for OAuth metadata
        even without a 401. Never raises; `oauth` is null when there is none.
        """
        from rinari.mcp.config import AUTH_NONE, AUTH_OAUTH, TRANSPORT_HTTP

        if draft.transport != TRANSPORT_HTTP or draft.auth_kind not in (AUTH_NONE, AUTH_OAUTH):
            return
        if not result.get("ok") and result.get("hint") not in (
            "oauth_required",
            "reauth_required",
            "check_credentials",
        ):
            return
        from rinari.mcp.oauth import default_http_factory, describe_support

        support = None
        with (
            contextlib.suppress(Exception),
            default_http_factory(self._services.ctx.home)() as http,
        ):
            support = describe_support(
                draft.url,
                http,
                oauth=draft.oauth,
                client_metadata_url=self._mcp_auth.manager.client_metadata_url,
            )
        result["oauth"] = support

    def _mcp_probe(self, params: dict[str, Any]) -> dict[str, Any]:
        """Test an unsaved configuration (optionally a patch over `name`)."""
        params = params or {}
        name = self._mcp_name(params, required=False)
        fields = self._mcp_fields(params)
        try:
            result = self._services.mcp.probe(fields, name=name)
        except LookupError:
            raise NotFoundError(f"Unknown MCP server: {name}.") from None
        except ValueError as exc:
            raise EngineProtocolError(INVALID_PARAMS, str(exc)) from exc
        from rinari.mcp.config import ServerDraft, apply_patch, draft_from_row

        existing = self._services.mcp.show(name) if name is not None else None
        draft = draft_from_row(existing) if existing is not None else ServerDraft()
        with contextlib.suppress(ValueError):
            self._mcp_oauth_support(result, apply_patch(draft, fields))
        return {"test": result}

    def _plugin_list(self, params: dict[str, Any]) -> dict[str, Any]:
        diags = {r["name"]: r["diagnostics"] for r in self._services.plugins.doctor()}
        rows = self._services.plugins.list()
        return {
            "plugins": [
                plugin_row_view(r, diags.get(r["name"], [{"code": "OK", "message": ""}]))
                for r in rows
            ]
        }

    def _plugin_get(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        row = self._services.plugins.show(params.get("name", ""), params.get("source") or "user")
        if row is None:
            raise NotFoundError("Unknown plugin.")
        diags = self._services.plugins.doctor()
        diag = next((r["diagnostics"] for r in diags if r["name"] == row["name"]), [])
        return {"plugin": plugin_row_view(row, diag)}

    def _plugin_enable(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        row = self._services.plugins.enable(params.get("name", ""), params.get("source") or "user")
        if row is None:
            raise NotFoundError("Unknown plugin.")
        return {"plugin": plugin_row_view(row)}

    def _plugin_disable(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        row = self._services.plugins.disable(params.get("name", ""), params.get("source") or "user")
        if row is None:
            raise NotFoundError("Unknown plugin.")
        return {"plugin": plugin_row_view(row)}

    def _plugin_diagnostics(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"reports": self._services.plugins.doctor()}

    def _tool_list(self, params: dict[str, Any]) -> dict[str, Any]:
        from rinari.tools.catalog import builtin_catalog

        catalog = builtin_catalog()
        tools = [catalog.get(name) for name in catalog.names()]
        return {"tools": [tool_row_view(t) for t in tools]}

    def _policy_get(self, params: dict[str, Any]) -> dict[str, Any]:
        from rinari.application.session_service import profile_for_mode

        return {
            "mode_profile": {
                mode: str(profile_for_mode(mode)) for mode in ("plan", "build", "review")
            },
            "note": "Profiles and souls never relax this mapping; PLAN/REVIEW stay read-only.",
        }

    # -- what a conversation was allowed («in this conversation») ----------------

    def _session_grants_list(self, params: dict[str, Any]) -> dict[str, Any]:
        record = self._services.sessions.show(self._need_str(params, "ref"))
        grants = permissions.session_grants(self._services.ctx, record, self._errand_here())
        return {"session_id": record.id, "grants": grants}

    def _session_grants_revoke(self, params: dict[str, Any]) -> dict[str, Any]:
        """One (`id`) or every one (`all: true`). In force before the next tool
        call, also of a turn that is running; what already runs is not cut."""
        record = self._services.sessions.show(self._need_str(params, "ref"))
        everything = params.get("all") is True
        if everything == (params.get("id") is not None):
            raise EngineProtocolError(INVALID_PARAMS, "Give 'id' (one of them) or 'all': true.")
        grant_id = None if everything else self._need_str(params, "id")
        return permissions.take_back(self._turns, record.id, grant_id)

    # -- lasting grants ("always in this project") -----------------------------

    def _permission_grants_list(self, params: dict[str, Any]) -> dict[str, Any]:
        """Every "always" grant, labelled with its project (or "chats")."""
        from rinari.cli.agent_runtime import project_grant_store

        names: dict[str, str] = {}
        for project in self._services.projects.list(include_archived=True):
            with contextlib.suppress(OSError, RuntimeError, ValueError):
                names[str(Path(project.canonical_root).resolve())] = project.name
        grants = []
        for row in project_grant_store(self._services).list():
            scope = str(row.get("scope") or "")
            grants.append(
                {
                    "id": row["id"],
                    "scope": scope,
                    "scope_kind": "chats" if scope == "chats" else "project",
                    # «Always in chats» no longer applies (#56): listed to remove.
                    "legacy": scope == "chats",
                    "scope_label": "" if scope == "chats" else names.get(scope, Path(scope).name),
                    "capability": row.get("capability"),
                    "rule_id": row.get("rule_id"),
                    "target": row.get("target"),
                    "description": row.get("description") or "",
                    "granted_at": row.get("granted_at") or "",
                }
            )
        return {"grants": grants}

    def _permission_grants_revoke(self, params: dict[str, Any]) -> dict[str, Any]:
        from rinari.cli.agent_runtime import project_grant_store

        grant_id = self._need_str(params, "id")
        return {"id": grant_id, "revoked": project_grant_store(self._services).revoke(grant_id)}

    # -- observability (Phase 10) -------------------------------------------------

    def _artifact_list(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        session_id = params.get("session_id")
        limit = params.get("limit", 50)
        try:
            limit = max(1, min(int(limit), 200))
        except (TypeError, ValueError):
            limit = 50
        records = self._services.artifacts.list(
            session_id=session_id if isinstance(session_id, str) else None,
            limit=limit,
        )
        return {"artifacts": [r.to_dict() for r in records]}

    def _artifact_read(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        uri = params.get("uri", "")
        if not isinstance(uri, str) or not uri:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'uri' is required.")
        max_bytes = clamp_read_bytes(params.get("max_bytes"))
        try:
            record = self._services.artifacts.meta(uri)
        except NotFoundError as exc:
            # ToolRuntime's historical spills predate ArtifactStore metadata.
            # Resolve only its known namespace, never arbitrary host paths.
            import hashlib

            from rinari.artifacts.store import ArtifactRecord, parse_uri

            session_id, namespace, name = parse_uri(uri)
            root = self._services.artifacts._root().resolve()
            path = (root / session_id / namespace / name).resolve()
            if namespace != "runtime" or not path.is_relative_to(root) or not path.is_file():
                raise NotFoundError(f"Artifact not found: {uri}") from exc
            size = path.stat().st_size
            if size > 50 * 1024 * 1024:
                raise EngineProtocolError(
                    "FILE_TOO_LARGE", "Runtime capture exceeds 50 MiB."
                ) from None
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            record = ArtifactRecord(
                id=name,
                session_ref=session_id,
                project_root="",
                namespace=namespace,
                name=name,
                content_type="text/plain",
                sha256=digest,
                byte_count=size,
                storage_path=f"{session_id}/{namespace}/{name}",
                provenance="runtime-spill",
            )
        path = self._services.artifacts._storage_path(record.storage_path)
        with path.open("rb") as stream:
            data = stream.read(max_bytes + 1)
        text = data[:max_bytes].decode("utf-8", errors="replace")
        truncated = len(data) > max_bytes
        return {
            "artifact": record.to_dict(),
            "text": text,
            "truncated": truncated,
            "max_bytes": max_bytes,
        }

    def _artifact_resolve(self, params: dict[str, Any]) -> dict[str, Any]:
        """Where an artifact's bytes are and what they are, without reading them.

        For the desktop's media player: the host serves the approved file by
        ranges, so an audio or video artifact plays at any size. `kind` comes
        from the first bytes, like `workspace.file.resolve`.
        """
        from rinari.engine_protocol.desktop import _file_kind, _presented_original

        params = params or {}
        uri = params.get("uri", "")
        if not isinstance(uri, str) or not uri:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'uri' is required.")
        try:
            record = self._services.artifacts.meta(uri)
        except NotFoundError as exc:
            raise NotFoundError(f"Artifact not found: {uri}") from exc
        # A presented file's copy (what a team's office shows) opens and is shown
        # in its folder as the original while it holds the same bytes (28-oct).
        path = _presented_original(record) or self._services.artifacts._storage_path(
            record.storage_path
        )
        try:
            size = path.stat().st_size
            with path.open("rb") as stream:
                head = stream.read(64)
        except OSError as exc:
            raise NotFoundError(f"Artifact not found: {uri}") from exc
        kind, mime = _file_kind(Path(record.name), head)
        return {
            "uri": uri,
            "path": str(path),
            "name": Path(record.name).name or record.id,
            "size": size,
            "kind": kind,
            "mime": mime,
        }

    def _artifact_export(self, params: dict[str, Any]) -> dict[str, Any]:
        """Copy an artifact's bytes into a caller-chosen directory.

        Writes stay engine-side: the desktop picks the destination through
        its native dialog and never guesses store paths. The destination
        must be an existing directory; the file name always comes from the
        artifact record basename (never traverses out), and collisions get
        a numeric suffix instead of overwriting.
        """
        params = params or {}
        uri = params.get("uri", "")
        if not isinstance(uri, str) or not uri:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'uri' is required.")
        dest_dir = params.get("dest_dir", "")
        if not isinstance(dest_dir, str) or not dest_dir:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'dest_dir' is required.")
        root = Path(dest_dir).expanduser().resolve()
        if not root.is_dir():
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'dest_dir' must be an existing directory."
            )
        try:
            record = self._services.artifacts.meta(uri)
        except NotFoundError as exc:
            raise NotFoundError(f"Artifact not found: {uri}") from exc
        target = self._unique_inside(root, Path(record.name).name.strip() or record.id)
        self._services.artifacts.export(uri, target)
        return {"artifact": record.to_dict(), "path": str(target)}

    @staticmethod
    def _unique_inside(root: Path, name: str) -> Path:
        candidate = (root / name).resolve()
        if candidate.parent != root:
            raise EngineProtocolError(INVALID_PARAMS, "Artifact name escapes dest_dir.")
        stem, suffix = candidate.stem, candidate.suffix
        index = 0
        final = candidate
        while final.exists():
            index += 1
            final = root / f"{stem}-{index}{suffix}"
        return final

    def _context_get(self, params: dict[str, Any]) -> dict[str, Any]:
        record = self._services.sessions.show((params or {}).get("ref", ""))
        return {"context": context_view(record.id, record.compact_state)}

    def _usage_get(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        ref = params.get("ref")
        if ref:
            record = self._services.sessions.show(ref)
            events = self._services.ctx.event_repo.list(record.id)
            return {"usage": {**usage_from_events(events), "session_id": record.id}}
        events = []
        for session in self._services.ctx.session_repo.list():
            events.extend(self._services.ctx.event_repo.list(session.id))
        return {"usage": {**usage_from_events(events), "session_id": None}}

    # -- prompt queue (Phase 11) --------------------------------------------------

    def _queue_add(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        session_id = params.get("session_id", "")
        message = params.get("message", "")
        attachments = params.get("attachments") or []
        if not isinstance(attachments, list):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'attachments' must be a list.")
        if not attachments:
            return self._turns.queue_add(session_id, message)
        # Files queued with the message start its turn with it (audit 2026-11
        # D3): read and checked now, so a bad file is said when queueing.
        context, image_refs, metadata = _prepare_turn_attachments(
            self._services,
            session_id,
            attachments,
            allow_unconfirmed_vision=params.get("allow_unconfirmed_vision") is True,
            listen=True,
        )
        text = (message or "").strip()
        return self._turns.queue_add(
            session_id,
            f"{context}\n\nUser request:\n{text}" if context else text,
            display_message=text,
            attachments=image_refs,
            attachment_metadata=metadata,
        )

    def _queue_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._turns.queue_list((params or {}).get("session_id", ""))

    def _queue_clear(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._turns.queue_clear((params or {}).get("session_id", ""))

    def _queue_resume(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._turns.queue_resume(params or {})

    # -- profile bundles (Phase 11) -----------------------------------------------

    def _bundles(self):  # ProfileBundleStore bound to the engine home.
        return self._services.rinari_profiles.store

    def _profile_param(self, params: dict[str, Any]) -> str | None:
        """`rinari_profile_id` for something new; omitted means the active one."""
        value = params.get("rinari_profile_id")
        if value is None:
            return None
        if not isinstance(value, str) or not self._bundles().exists(value):
            raise EngineProtocolError(INVALID_PARAMS, "Unknown 'rinari_profile_id'.")
        return value

    def _profile_filter(self, params: dict[str, Any]) -> str | None:
        """List filter: a profile id, or "active"; omitted lists every profile."""
        value = params.get("rinari_profile_id")
        if value is None:
            return None
        if value == "active":
            return self._services.rinari_profiles.active_id()
        if not isinstance(value, str) or not value:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'rinari_profile_id' must be a string.")
        return value

    def _emit_profiles_changed(self, profile_id: str, change: str, **extra: Any) -> None:
        self._turns.emit_external(
            event("profile_bundle.changed", {"id": profile_id, "change": change, **extra})
        )

    def _bundle_list(self, params: dict[str, Any]) -> dict[str, Any]:
        profiles = self._services.rinari_profiles
        return {"profiles": profiles.summaries(), "active_id": profiles.active_id()}

    def _bundle_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"profile": self._bundles().get((params or {}).get("id", "")).to_summary()}

    def _bundle_create(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        self._check_bundle_agents(params.get("agents"))
        bundle = self._bundles().create(
            params.get("id") or None,
            name=params.get("name", ""),
            description=params.get("description") or "",
            soul_id=params.get("soul_id"),
            mode=params.get("mode"),
            agents=params.get("agents") or {},
        )
        self._emit_profiles_changed(bundle.id, "created")
        return {"profile": bundle.to_summary()}

    def _bundle_update(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        bundle_id = self._need_str(params, "id")
        changes = {
            key: params[key]
            for key in ("name", "description", "soul_id", "agents")
            if key in params
        }
        had = self._bundles().get(bundle_id).agents.values()
        self._check_bundle_agents(
            changes.get("agents"), {a.get(key) for a in had for key in ("model", "fallback")}
        )
        bundle = self._bundles().update(bundle_id, **changes)
        self._emit_profiles_changed(bundle.id, "updated")
        return {"profile": bundle.to_summary()}

    def _bundle_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        params = params or {}
        bundle_id = self._need_str(params, "id")
        reassign_to = params.get("reassign_to") or "default"
        result = self._services.rinari_profiles.remove(bundle_id, reassign_to)
        self._emit_profiles_changed(bundle_id, "removed", reassigned_to=reassign_to)
        return result

    def _bundle_active(self, params: dict[str, Any]) -> dict[str, Any]:
        profiles = self._services.rinari_profiles
        return {"active_id": profiles.active_id(), "profile": profiles.active().to_summary()}

    def _bundle_activate(self, params: dict[str, Any]) -> dict[str, Any]:
        """Switch the workspace: new work goes here, lists show its work.

        Its Soul and mode are stamped on each new conversation, and its
        per-agent models are read from each conversation's own profile when
        a subagent starts (`assignment_for_agent`): nothing global changes,
        so conversations of other profiles keep theirs.
        """
        profile_id = self._need_str(params or {}, "id")
        previous, bundle = self._services.rinari_profiles.activate(profile_id)
        self._turns.emit_external(
            event("profile_bundle.activated", {"id": bundle.id, "previous_id": previous})
        )
        return {"active_id": bundle.id, "previous_id": previous, "profile": bundle.to_summary()}

    def _check_bundle_agents(self, agents: Any, held: Collection[str | None] = ()) -> None:
        """A profile's agents map names known agents and saved models."""
        if not isinstance(agents, dict) or not agents:
            return
        definitions = self._services.agents.list()
        for agent, assignment in agents.items():
            if agent not in definitions:
                raise NotFoundError(f"Unknown agent: {agent}.")
            for key in ("model", "fallback"):
                alias = (assignment or {}).get(key) if isinstance(assignment, dict) else None
                if alias:
                    self._check_agent_model(alias, held)

    # -- projects with several folders ---------------------------------------------

    def _folder_report(self, checks: list[Any]) -> list[dict[str, Any]]:
        report = []
        for check in checks:
            row = check.as_dict()
            if check.canonical_path:
                row["trust_state"] = self._services.trust.status(Path(check.canonical_path)).state
                row["git_head"] = HEADS.get(check.canonical_path).as_dict()
                row.update(_runs_commands(Path(check.canonical_path)))
            else:
                row["trust_state"] = None
                row["git_head"] = None
                row.update(has_hooks=False, has_mcp=False)
            report.append(row)
        return report

    def _folder_error(self, error: Any) -> EngineProtocolError:
        return EngineProtocolError(
            INVALID_PARAMS,
            str(error),
            details={"folders": self._folder_report(error.checks)},
        )

    def _project_folders_validate(self, params: dict[str, Any]) -> dict[str, Any]:
        """Check folders for a project without changing anything (the review step)."""
        paths = params.get("paths")
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'paths' must be a list of strings.")
        if len(paths) > 32:
            raise EngineProtocolError(INVALID_PARAMS, "Too many folders.")
        checks = self._services.projects.validate_folders(
            paths, self._opt_str(params, "project_id")
        )
        return {"folders": self._folder_report(checks)}

    def _project_create(self, params: dict[str, Any]) -> dict[str, Any]:
        """A project with its name, description, folders and their trust.

        `folders: [{path, trust}]`, the first one primary. Trust is granted per
        folder that asks for it, after the project exists. With `open` (the
        default) the project's recommended conversation comes back too.
        """
        from rinari.application.project_service import ProjectFolderError

        folders = params.get("folders")
        if not isinstance(folders, list) or not folders:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'folders' must be a non-empty list.")
        paths: list[str] = []
        trust: list[bool] = []
        for entry in folders:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise EngineProtocolError(INVALID_PARAMS, "Each folder needs a 'path'.")
            paths.append(entry["path"])
            trust.append(bool(entry.get("trust", False)))
        open_after = params.get("open", True)
        if not isinstance(open_after, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'open' must be a boolean.")
        try:
            project = self._services.projects.create(
                name=self._need_str(params, "name"),
                description=self._opt_str(params, "description") or "",
                folders=paths,
                rinari_profile_id=self._profile_param(params),
            )
        except ProjectFolderError as exc:
            raise self._folder_error(exc) from exc
        granted = []
        for folder, wanted in zip(
            self._services.projects.folders.list(project.id), trust, strict=False
        ):
            path = Path(folder["path"])
            if wanted:
                self._services.trust.add(path)
            granted.append(
                {"path": folder["path"], "state": self._services.trust.status(path).state}
            )
        session = None
        if open_after:
            root = Path(project.canonical_root)
            record = self._services.sessions.new(cwd=root, mode="build")
            if record.kind != "PROJECT":
                record = self._services.sessions.promote(record.id, root)
            session = session_to_dict(record)
        return {"project": self._project_view(project), "session": session, "trust": granted}

    def _project_folder_add(self, params: dict[str, Any]) -> dict[str, Any]:
        from rinari.application.project_service import ProjectFolderError

        project_id = self._need_str(params, "project_id")
        path = self._need_str(params, "path")
        try:
            project = self._services.projects.add_folder(project_id, path)
        except ProjectFolderError as exc:
            raise self._folder_error(exc) from exc
        if params.get("trust") is True:
            self._services.trust.add(Path(path).expanduser().resolve())
        return {"project": self._project_view(project)}

    def _project_folder_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        project_id = self._need_str(params, "project_id")
        project = self._services.projects.get(project_id)
        for session in self._services.ctx.session_repo.for_project(project.id):
            if self._turns.has_active_turn(session.id):
                raise EngineProtocolError(
                    TURN_RUNNING, "Wait for the project's turns to finish before removing a folder."
                )
        updated = self._services.projects.remove_folder(project_id, self._need_str(params, "path"))
        return {"project": self._project_view(updated)}

    def _project_move_profile(self, params: dict[str, Any]) -> dict[str, Any]:
        project_id = self._need_str(params, "project_id")
        target = self._need_str(params, "rinari_profile_id")
        moved = self._services.rinari_profiles.move_project(project_id, target)
        self._turns.emit_external(
            event(
                "project.moved",
                {
                    "project_id": project_id,
                    "rinari_profile_id": moved.rinari_profile_id,
                    "previous_rinari_profile_id": moved.previous_rinari_profile_id,
                    "session_ids": list(moved.session_ids),
                },
            )
        )
        return {
            "project": self._project_view(self._services.projects.get(project_id)),
            "session_ids": list(moved.session_ids),
        }

    def _session_move_profile(self, params: dict[str, Any]) -> dict[str, Any]:
        """Move one conversation; one inside a project needs `project_policy`.

        `leave_project` takes it out of the project first (same checks as
        session.move), `move_project` moves the whole project with it.
        Without a policy the answer names the consequence instead.
        """
        session_id = self._services.sessions.show(self._need_str(params, "session_id")).id
        target = self._need_str(params, "rinari_profile_id")
        policy = params.get("project_policy")
        record = self._services.sessions.show(session_id)
        project = None
        if record.project_id:
            project = self._services.projects.get(record.project_id)
            if policy not in ("leave_project", "move_project"):
                sessions = self._services.ctx.session_repo.for_project(
                    project.id, project.canonical_root
                )
                raise EngineProtocolError(
                    INVALID_PARAMS,
                    "This conversation belongs to a project: choose project_policy "
                    '("leave_project" or "move_project").',
                    details={
                        "code": "PROJECT_POLICY_REQUIRED",
                        "project_id": project.id,
                        "project_name": project.name,
                        "project_session_count": len(sessions),
                    },
                )
            if policy == "move_project":
                return self._project_move_profile(
                    {"project_id": project.id, "rinari_profile_id": target}
                )
            self._desktop.move({"session_id": session_id, "project_id": None})
        moved = self._services.rinari_profiles.move_session(session_id, target)
        self._turns.emit_external(
            event(
                "session.moved",
                {
                    "session_id": session_id,
                    "project_id": None,
                    "rinari_profile_id": moved.rinari_profile_id,
                    "previous_rinari_profile_id": moved.previous_rinari_profile_id,
                },
            )
        )
        return {"session": session_to_dict(self._services.sessions.show(session_id))}

    def _bundle_apply(self, params: dict[str, Any]) -> dict[str, Any]:
        """«Usar este perfil» (#86): the same as activating it.

        It used to write the profile's models into the global agent
        configuration and activate its soul globally, although nothing
        global should change: the models and the soul are read per
        conversation from its own profile.
        """
        params = params or {}
        bundle_id = self._need_str(params, "id")
        previous, bundle = self._services.rinari_profiles.activate(bundle_id)
        self._turns.emit_external(
            event("profile_bundle.activated", {"id": bundle.id, "previous_id": previous})
        )
        return {"applied": {"profile_id": bundle.id, "previous_id": previous}}

    # -- turns ------------------------------------------------------------

    def _owner_message(self, handler: Any, owner: Any = None) -> Any:
        """A message of the owner reads what its conversation had (D14), from any
        window or chat: once it is accepted, read_seq reaches the result_seq it
        found, so a result that lands meanwhile stays unread."""

        def run(params: dict[str, Any]) -> dict[str, Any]:
            session_id = params.get("session_id")
            upto = self._reading.result_of(session_id)
            reply = handler(params)
            if upto is not None and (owner is None or owner(params)):
                self._reading.owner_wrote(session_id, upto)
            return reply

        return run

    def _turn_start(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = params.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'session_id' must be a non-empty string."
            )
        from rinari.engine_protocol import plan_turns

        parse_via(params.get("via"))  # refused before anything starts
        from rinari.engine_protocol.owner_context import context_note, parse_context

        context = parse_context(params.get("context"))  # refused before anything starts
        plan_origin = plan_turns.parse_origin(params.get("origin"))
        message = params.get("message")
        if plan_origin is not None and (message is None or message == ""):
            # Implement / adjust a plan (#55): the Engine writes the instruction.
            message = plan_origin.get("comment") or "plan"
        if not isinstance(message, str) or not message.strip():
            raise EngineProtocolError(INVALID_PARAMS, "Param 'message' must be a non-empty string.")
        reasoning_effort = params.get("reasoning_effort")
        if reasoning_effort is not None and reasoning_effort not in (
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
            "ultra",
        ):
            raise EngineProtocolError(
                INVALID_PARAMS,
                "Param 'reasoning_effort' must be none, minimal, low, medium, high, xhigh, "
                "max, ultra or null.",
            )
        attachments = params.get("attachments", [])
        if not isinstance(attachments, list):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'attachments' must be a list.")
        try:
            attachment_context, image_refs, attachment_metadata = _prepare_turn_attachments(
                self._services,
                session_id,
                attachments,
                allow_unconfirmed_vision=params.get("allow_unconfirmed_vision") is True,
                listen=True,
            )
        except EngineProtocolError:
            raise
        if plan_origin is not None:
            return self._plan_turn_start(
                session_id, plan_origin, reasoning_effort, image_refs, attachment_metadata, params
            )
        request, command_name, effects = self._expand_command(
            session_id, params.get("command"), message
        )
        origin = None
        if command_name:
            from rinari.commands import find_command

            # Shown as a chip in the chat instead of the raw "/name".
            origin = {
                "kind": "user",
                "command": command_name,
                "command_kind": "command" if find_command(command_name) else "skill",
            }
        enriched = (
            f"{attachment_context}\n\nUser request:\n{request}" if attachment_context else request
        )
        # The chat the owner has open and, in Presencia's, their window (plan 0.4.6 §11.1).
        note = context_note(self._services, self._turns, session_id, context)
        if note:
            enriched = f"{note}\n\n{enriched}"
        return self._turns.start_turn(
            session_id,
            enriched,
            reasoning_effort,
            attachments=image_refs,
            display_message=message,
            attachment_metadata=attachment_metadata,
            allow_unconfirmed_vision=params.get("allow_unconfirmed_vision") is True,
            command=command_name,
            origin=origin,
            via=parse_via(params.get("via")),
            start_effects=effects,
        )

    def _plan_turn_start(
        self,
        session_id: str,
        origin: dict[str, Any],
        reasoning_effort: Any,
        image_refs: Any,
        attachment_metadata: Any,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Implement or adjust a finished plan (plan 0.4.0 #55).

        No user bubble: the origin names the plan turn and the chat shows a
        separator. Implementing runs in BUILD with the plan's steps as the
        checklist; adjusting runs in PLAN with the owner's comment.
        """
        from rinari.application.session_service import SESSION_MODE_BUILD, SESSION_MODE_PLAN
        from rinari.engine_protocol import plan_turns

        record = self._services.sessions.show(session_id)
        plan = plan_turns.find_plan(self._services.ctx.db, record.id, origin["plan_turn_id"])
        implement = origin["source"] == "plan_implement"
        # Its mode applies when its turn starts: never to a turn still running.
        mode = SESSION_MODE_BUILD if implement else SESSION_MODE_PLAN
        origin = {**origin, "plan_title": plan.title}
        if implement:
            steps = plan_turns.plan_steps(plan.content)
            origin["plan_steps"] = len(steps)
            message = plan_turns.implement_message(plan)
            seed = plan_turns.checklist_items(steps) or None
            display = plan.title
        else:
            message = plan_turns.adjust_message(plan, origin["comment"])
            seed = None
            display = origin["comment"]
        return self._turns.start_turn(
            record.id,
            message,
            reasoning_effort,
            attachments=image_refs,
            display_message=display,
            attachment_metadata=attachment_metadata,
            allow_unconfirmed_vision=params.get("allow_unconfirmed_vision") is True,
            origin=origin,
            seed_checklist=seed,
            start_effects={"mode": mode},
        )

    def _command_list(self, params: dict[str, Any]) -> dict[str, Any]:
        from rinari.commands import command_list

        project = None
        agency = False
        session_id = params.get("session_id")
        if isinstance(session_id, str) and session_id:
            record = self._services.sessions.show(session_id)
            if record.project_root_snapshot:
                project = Path(record.project_root_snapshot)
            agency = bool(getattr(record, "agent_id", None))
        commands = command_list(self._services.skills, project, client="desktop")
        if agency:
            # Rinari Agency: its conversations are never forked (session.fork refuses).
            commands = [item for item in commands if item.get("name") != "fork"]
        return {"commands": commands}

    def _expand_command(
        self, session_id: str, command: Any, typed: str
    ) -> tuple[str, str, dict[str, Any] | None]:
        """`/review x`, `/test`, `/pdf-tools x`: the Engine turns the command the
        owner typed into the model's message. The typed text stays the message
        shown in the chat. The mode it switches to and the skill it pins are
        checked here and returned, to apply when ITS turn starts: a command
        sent while another turn runs, queued or refused, changes nothing in
        the turn that runs."""
        if command is None:
            return typed, "", None
        if not isinstance(command, dict) or not isinstance(command.get("name"), str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'command' must be {name, text?}.")
        text = command.get("text") or ""
        if not isinstance(text, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'command.text' must be a string.")
        from rinari.commands import CommandError, expand_command
        from rinari.skills.manifest import SkillError

        record = self._services.sessions.show(session_id)
        project = Path(record.project_root_snapshot) if record.project_root_snapshot else None
        try:
            expanded = expand_command(command["name"], text, self._services.skills, project)
        except CommandError as exc:
            raise EngineProtocolError(
                INVALID_PARAMS, exc.message, details={"command_code": exc.code}
            ) from exc
        if expanded.skill:
            try:
                self._services.skills.activatable(expanded.skill, project)
            except SkillError as exc:
                raise EngineProtocolError(INVALID_PARAMS, exc.message) from exc
        effects = {
            key: value
            for key, value in (("mode", expanded.mode), ("skill", expanded.skill))
            if value
        }
        return expanded.message, command["name"], effects or None

    def _target_list(self, params: dict[str, Any]) -> dict[str, Any]:
        from rinari.application.ssh_targets import TargetStore, TargetStoreUnavailable

        try:
            return {"targets": TargetStore(self._services.ctx.layout.root).list()}
        except TargetStoreUnavailable as exc:
            raise EngineProtocolError(ENGINE_ERROR, str(exc)) from exc

    def _target_add(self, params: dict[str, Any]) -> dict[str, Any]:
        from rinari.application.ssh_targets import TargetStore

        try:
            return {"target": TargetStore(self._services.ctx.layout.root).add(params)}
        except (ValueError, TypeError, AttributeError) as exc:
            raise EngineProtocolError(
                INVALID_PARAMS, "Invalid or conflicting SSH destination"
            ) from exc

    def _operation_start(self, params: dict[str, Any]) -> dict[str, Any]:
        from rinari.engine_protocol.channels import validate_channel

        memory_origin = params.get("memory_origin", "automation")
        if memory_origin not in {"interactive", "owner_channel", "automation"}:
            raise EngineProtocolError(
                INVALID_PARAMS,
                "Param 'memory_origin' must be interactive, owner_channel or automation.",
            )
        operation_id = self._need_str(params, "operation_id")
        if len(operation_id) > 128:
            raise EngineProtocolError(INVALID_PARAMS, "Operation identity too long")
        message = self._need_str(params, "message")
        if not message.strip():
            raise EngineProtocolError(INVALID_PARAMS, "Empty message")
        effort = params.get("reasoning_effort")
        if effort is not None and effort not in (
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
            "ultra",
        ):
            raise EngineProtocolError(INVALID_PARAMS, "Invalid reasoning effort")
        from rinari.application.ssh_targets import TargetStore

        remote_target = None
        target_id = params.get("target_id", "gateway")
        if target_id != "gateway":
            remote_target = TargetStore(self._services.ctx.layout.root).get(target_id)
            if remote_target is None or remote_target["revision"] != params.get("target_revision"):
                raise EngineProtocolError(INVALID_PARAMS, "Unknown or changed destination")
            if self._services.sessions.show(self._need_str(params, "session_id")).kind != "CHAT":
                raise EngineProtocolError(INVALID_PARAMS, "SSH operations require a chat session")
        session_id = self._need_str(params, "session_id")
        channel = validate_channel(params.get("channel"))
        via = parse_via(params.get("via"))
        when_busy = params.get("when_busy", "refuse")
        if when_busy not in ("refuse", "queue"):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'when_busy' must be refuse or queue.")
        attachment_context, image_refs, metadata = _prepare_turn_attachments(
            self._services,
            session_id,
            params.get("attachments", []),
            allow_unconfirmed_vision=params.get("allow_unconfirmed_vision") is True,
            listen=True,
        )
        # A chat message can pin a skill or run a command (`/learn`, a skill by
        # name) and keep its durable operation and its channel, as a desktop
        # turn does with session.turn.start (operation_command_v1).
        request, command_name, effects = self._expand_command(
            session_id, params.get("command"), message
        )
        origin = None
        if command_name:
            from rinari.commands import find_command

            origin = {
                "kind": "user",
                "command": command_name,
                "command_kind": "command" if find_command(command_name) else "skill",
            }
        enriched = (
            f"{attachment_context}\n\nUser request:\n{request}" if attachment_context else request
        )
        return self._turns.start_operation(
            operation_id,
            session_id,
            enriched,
            effort,
            remote_target,
            channel,
            image_refs,
            attachment_metadata=metadata,
            display_message=message,
            allow_unconfirmed_vision=params.get("allow_unconfirmed_vision") is True,
            memory_origin=memory_origin,
            command=command_name,
            origin=origin,
            via=via,
            when_busy=when_busy,
            start_effects=effects,
        )

    def _operation_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"operation": self._turns.operations.get(self._need_str(params, "operation_id"))}

    def _operation_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._turns.cancel_operation(self._need_str(params, "operation_id"))

    def _turn_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = params.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'session_id' must be a non-empty string."
            )
        turn_id = params.get("turn_id")
        if turn_id is not None and (not isinstance(turn_id, str) or not turn_id):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'turn_id' must be a non-empty string.")
        return self._turns.cancel_turn(session_id, turn_id)

    def _turn_steer(self, params: dict[str, Any]) -> dict[str, Any]:
        """A message for the running turn; queued as the next one if none runs."""
        session_id = self._need_str(params, "session_id")
        message = params.get("message")
        if not isinstance(message, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'message' must be a string.")
        attachments = params.get("attachments") or []
        if not isinstance(attachments, list):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'attachments' must be a list.")
        from rinari.engine_protocol.owner_context import context_note, parse_context

        owner_context = parse_context(params.get("context"))
        # Files in a message sent during the turn travel with it (#54).
        context, image_refs, metadata = _prepare_turn_attachments(
            self._services,
            session_id,
            attachments,
            allow_unconfirmed_vision=params.get("allow_unconfirmed_vision") is True,
            listen=True,
        )
        # @Rinari while she works: the chat the owner has open goes with it.
        note = context_note(self._services, self._turns, session_id, owner_context)
        if note:
            context = f"{note}\n\n{context}" if context else note
        return self._turns.steer(
            session_id,
            message,
            attachment_context=context,
            image_refs=image_refs,
            attachment_metadata=metadata,
            now=params.get("_now") is True,
            via=parse_via(params.get("via")),
        )

    def _turn_steer_now(self, params: dict[str, Any]) -> dict[str, Any]:
        """«Enviar ahora» (#31): the message is read now; only the current step ends."""
        return self._turn_steer({**params, "_now": True})

    def _turn_steer_update(self, params: dict[str, Any]) -> dict[str, Any]:
        message = params.get("message")
        if not isinstance(message, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'message' must be a string.")
        return self._turns.steer_update(
            self._need_str(params, "session_id"), self._need_str(params, "steer_id"), message
        )

    def _turn_steer_promote(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._turns.steer_promote(
            self._need_str(params, "session_id"), self._need_str(params, "steer_id")
        )

    def _turn_steer_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._turns.steer_cancel(
            self._need_str(params, "session_id"), self._need_str(params, "steer_id")
        )

    def _turn_changes_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._services.changes.get(self._need_str(params, "turn_id"))

    def _turn_changes_review(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._services.changes.review(
            self._need_str(params, "turn_id"), self._opt_str(params, "path")
        )

    def _turn_changes_undo_preview(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._services.changes.preview(
            self._need_str(params, "turn_id"), self._change_paths(params)
        )

    def _turn_changes_undo(self, params: dict[str, Any]) -> dict[str, Any]:
        turn_id = self._need_str(params, "turn_id")
        changeset = self._services.changes.get(turn_id)
        if self._turns.conflicts_with_changeset(changeset):
            raise EngineProtocolError(
                TURN_RUNNING,
                "A turn is active in the same session or project.",
                details={"turn_id": turn_id, "session_id": changeset["session_id"]},
            )
        self._turns.emit_persisted_activity(
            "turn.changes.undo.started",
            session_id=changeset["session_id"],
            turn_id=turn_id,
            payload={"changeset_id": changeset["id"]},
        )
        result = self._services.changes.undo(
            turn_id,
            self._change_paths(params),
            apply_safe_only=bool(params.get("apply_safe_only", False)),
        )
        event_name = (
            "turn.changes.undo.conflict"
            if result["status"] == "conflicted"
            else "turn.changes.undo.completed"
        )
        self._turns.emit_persisted_activity(
            event_name,
            session_id=changeset["session_id"],
            turn_id=turn_id,
            payload={
                "changeset_id": changeset["id"],
                "undo_operation_id": result.get("undo_operation_id"),
                "status": result["status"],
                "applied": result["applied"],
                "skipped": result["skipped"],
                "conflicts": result["conflicts"],
            },
        )
        self._turns.emit_external(
            event(
                "workspace.changed",
                {
                    "session_id": changeset["session_id"],
                    "project_id": changeset.get("project_id"),
                    "turn_id": turn_id,
                    "reason": "turn_changes_undo",
                },
            )
        )
        return result

    @staticmethod
    def _change_paths(params: dict[str, Any]) -> list[str] | None:
        paths = params.get("paths")
        if paths is None:
            return None
        if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'paths' must be a string list.")
        return paths

    def _approval_resolve(self, params: dict[str, Any]) -> dict[str, Any]:
        approval_id = params.get("approval_id")
        if not isinstance(approval_id, str) or not approval_id:
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'approval_id' must be a non-empty string."
            )
        decision = params.get("decision")
        if not isinstance(decision, str) or not decision:
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'decision' must be a non-empty string."
            )
        return self._turns.resolve_approval(approval_id, decision)

    # -- providers / models -------------------------------------------------

    def _provider_catalog(self, params):
        from rinari.providers.catalog import catalog_view

        presets = catalog_view()
        if not self._services.providers.external_runtimes_enabled():
            # Listed but not offered: the desktop filters on `enabled`, and
            # Settings can still name what the switch turns on.
            for preset in presets:
                if "external-cli" in preset["auth_methods"]:
                    preset["enabled"] = False
        return {"presets": presets, "version": "2026-09-22"}

    def _provider_settings_get(self, params: dict[str, Any]) -> dict[str, Any]:
        if params:
            raise EngineProtocolError(INVALID_PARAMS, "provider.settings.get takes no parameters.")
        return {"external_runtimes": self._services.providers.external_runtimes_enabled()}

    def _provider_settings_set(self, params: dict[str, Any]) -> dict[str, Any]:
        unknown = set(params) - {"external_runtimes"}
        if unknown:
            raise EngineProtocolError(
                INVALID_PARAMS, f"Unknown params: {', '.join(sorted(unknown))}"
            )
        value = params.get("external_runtimes")
        if not isinstance(value, bool):
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'external_runtimes' must be a boolean."
            )
        return {"external_runtimes": self._services.providers.set_external_runtimes_enabled(value)}

    def _auth_service(self):
        from rinari.providers.auth import ProviderAuthService

        if not hasattr(self, "_provider_auth_service"):
            self._provider_auth_service = ProviderAuthService(self._services.providers)
        return self._provider_auth_service

    def _auth_event(self, result):
        self._turns.emit_external(event("provider.auth.updated", result))
        return result

    def _external_cli_provider(self, ref: str) -> Any | None:
        provider = self._services.providers.get(ref)
        return provider if provider.auth_method == "external-cli" else None

    def _provider_auth_start(self, params):
        ref = self._need_str(params, "ref")
        if self._external_cli_provider(ref) is not None:
            # Rinari runs no login for a CLI that owns its authentication; a
            # flow here would either be fake or take the account away from it.
            raise InvalidUsageError(
                "Sign-in for this provider belongs to the Claude Code CLI.",
                hint="Run `claude auth login --claudeai`, then check again.",
            )
        return self._auth_event(
            self._auth_service().start(
                ref, params.get("method", "browser"), relay=params.get("relay") is True
            )
        )

    def _provider_auth_callback(self, params):
        """`provider.auth.callback {ref, operation_id, query}` (D31): the host heard
        the browser come back on its own computer for a `relay` login and passes
        the query on. Answers the page the browser shows."""
        ref = self._need_str(params, "ref")
        operation_id = self._need_str(params, "operation_id")
        query = params.get("query")
        if not isinstance(query, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in query.items()
        ):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'query' must map names to text.")
        service = self._auth_service()
        status, text = service.callback(ref, operation_id, query)
        view = self._auth_event(service.get(ref, operation_id))
        return {"provider_id": view["provider_id"], "status": status, "text": text}

    def _provider_auth_get(self, params):
        ref = self._need_str(params, "ref")
        provider = self._external_cli_provider(ref)
        if provider is not None:
            return self._auth_event(self._external_auth_snapshot(provider))
        return self._auth_event(
            self._auth_service().get(ref, self._opt_str(params, "operation_id"))
        )

    def _provider_auth_cancel(self, params):
        ref = self._need_str(params, "ref")
        provider = self._external_cli_provider(ref)
        if provider is not None:
            # Nothing is in flight to cancel: answer with the live state.
            return self._auth_event(self._external_auth_snapshot(provider))
        return self._auth_event(self._auth_service().cancel(ref))

    def _provider_auth_logout(self, params):
        ref = self._need_str(params, "ref")
        if self._external_cli_provider(ref) is not None:
            # `claude auth logout` would sign the user out of Claude Code
            # everywhere -- their terminal and every other app included -- so
            # Rinari never runs it on their behalf (plan section 26).
            raise InvalidUsageError(
                "Signing out would sign Claude Code out everywhere, not just in Rinari.",
                hint="Remove the provider to disconnect it from Rinari; run "
                "`claude auth logout` yourself if you want to sign Claude Code out.",
            )
        return self._auth_event(self._auth_service().logout(ref))

    def _external_auth_snapshot(self, provider: Any) -> dict[str, Any]:
        """`provider.auth.get` for a CLI-owned login (plan section 26).

        Read live from the CLI on every call, so an external sign-out or a
        switch to API billing shows here instead of a stale "connected".
        """
        from rinari.providers.claude_cli import (
            STATE_CONNECTED,
            STATE_LOGGED_OUT,
            STATE_MISSING_CLI,
        )
        from rinari.providers.registry import adapter_for

        status = adapter_for(provider).runtime.auth_status()
        state = {
            STATE_CONNECTED: "connected",
            STATE_LOGGED_OUT: "needs_auth",
            STATE_MISSING_CLI: "disconnected",
        }.get(status.state, "error")
        plan = f" ({status.subscription_type})" if status.subscription_type else ""
        return {
            "operation_id": None,
            "provider_id": provider.id,
            "status": state,
            "authorization_url": None,
            "user_code": None,
            "expires_at": None,
            "detail": status.detail or f"Claude subscription{plan}",
            "auth_kind": "external-cli",
            "managed_by": "claude-cli",
        }

    def _provider_usage(self, params):
        from rinari.providers.usage import ProviderUsageService

        refresh = params.get("refresh", False)
        if not isinstance(refresh, bool):
            raise EngineProtocolError(INVALID_PARAMS, "refresh must be boolean")
        if not hasattr(self, "_provider_usage_service"):
            self._provider_usage_service = ProviderUsageService(self._services.providers)
        snapshot = self._provider_usage_service.get(self._need_str(params, "ref"), refresh=refresh)
        self._turns.emit_external(event("provider.usage.updated", snapshot))
        return snapshot

    def _provider_diagnostics(self, params):
        from rinari.models.router import _resolve_transport
        from rinari.providers.catalog import product_for

        provider = self._services.providers.get(self._need_str(params, "ref"))
        runtime = (
            self._external_runtime_diagnostics(provider)
            if provider.auth_method == "external-cli"
            else None
        )
        return {
            "provider_id": provider.id,
            "product_id": product_for(provider),
            "runtime": runtime,
            "endpoint": provider.endpoint,
            "auth_method": provider.auth_method,
            "has_credential": bool(self._services.providers.credential_ref(provider)),
            "discovery_connected": provider.status_connected,
            "checked_at": provider.status_checked_at,
            "inference_verified": False,
            "models": [
                {
                    "id": m.id,
                    "model": m.provider_model_id,
                    "transport": _resolve_transport(provider, m),
                }
                for m in self._services.models.list(provider.id)
            ],
        }

    def _provider_runtime_probe(self, params: dict[str, Any]) -> dict[str, Any]:
        """State of an external runtime before any provider exists.

        The setup flow has to tell "not installed" from "signed in with the
        wrong account" before it offers to save anything, and diagnostics
        needs a saved provider. Stays provider-neutral: the runtime is named
        by id, so another CLI transport reuses this instead of a `claude.*`
        command.
        """
        runtime_id = self._need_str(params, "runtime")
        if runtime_id != "claude-cli":
            raise EngineProtocolError(INVALID_PARAMS, f"Unknown runtime: {runtime_id}")
        from rinari.providers.adapters.claude_subscription import ClaudeSubscriptionAdapter
        from rinari.providers.claude_cli import clear_source_block

        # The user asking to check again is what lifts a block set when a run
        # picked a non-subscription credential: the next call may bill once
        # more if the cause is still there, but only because they asked.
        clear_source_block()
        # No path parameter on purpose: the probe runs before any provider
        # exists, and taking a path from the desktop would let it make the
        # Engine execute any program. It uses the normal discovery only.
        adapter = ClaudeSubscriptionAdapter(runtime=_claude_probe_runtime())
        return {"runtime": _runtime_block(adapter.runtime)}

    def _external_runtime_diagnostics(self, provider: Any) -> dict[str, Any]:
        """Ordered checks for a CLI-backed provider: binary, version, auth, source.

        Never runs inference and never echoes a token, a credential path or
        the child environment (plan sections 25, 75, 76).
        """
        from rinari.providers.registry import adapter_for

        return _runtime_block(adapter_for(provider).runtime)

    def _provider_list(self, params: dict[str, Any]) -> dict[str, Any]:
        _ = params
        revision = self._services.ctx.catalog_repo.revision()
        current = self._services.providers.current()
        active_alias = current.provider.alias if current is not None else None
        items = []
        for record in self._services.providers.list():
            items.append(self._provider_view(record))
        return {"providers": items, "active_alias": active_alias, "revision": revision}

    def _model_list(self, params: dict[str, Any]) -> dict[str, Any]:
        provider = params.get("provider")
        if provider is not None and not isinstance(provider, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'provider' must be a string.")
        include_disabled = params.get("include_disabled", False)
        if not isinstance(include_disabled, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'include_disabled' must be a boolean.")
        known = params.get("known_revision")
        if known is not None and (isinstance(known, bool) or not isinstance(known, int)):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'known_revision' must be an integer.")
        # Read before the list: what changes meanwhile leaves the client with a
        # revision that is behind, never with an old list that passes for new.
        revision = self._services.ctx.catalog_repo.revision()
        if known == revision:
            # A window that comes back to the front asks whether what it shows
            # is old. Another process on this home sends it no event.
            return {"models": [], "revision": revision, "unchanged": True}
        # A turned-off provider's models leave every picker; Settings asks for them (#97).
        models = self._services.models.list(provider, include_disabled=include_disabled)
        return {"models": self._model_views(models), "revision": revision}

    # -- provider CRUD / health / discovery -----------------------------------

    @staticmethod
    def _need_str(params: dict[str, Any], name: str) -> str:
        value = params.get(name)
        if not isinstance(value, str) or not value:
            raise EngineProtocolError(INVALID_PARAMS, f"Param {name!r} must be a non-empty string.")
        return value

    @staticmethod
    def _opt_str(params: dict[str, Any], name: str) -> str | None:
        value = params.get(name)
        if value is None:
            return None
        if not isinstance(value, str):
            raise EngineProtocolError(INVALID_PARAMS, f"Param {name!r} must be a string.")
        return value

    @staticmethod
    def _opt_settings(params: dict[str, Any]) -> dict[str, Any] | None:
        value = params.get("settings")
        if value is None:
            return None
        if not isinstance(value, dict):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'settings' must be an object.")
        return dict(value)

    def _provider_view(self, record: Any) -> dict[str, Any]:
        providers = self._services.providers
        ref = providers.credential_ref(record)
        view = provider_to_dict(record, ref is not None)
        current = providers.current()
        view["active"] = current is not None and current.provider.id == record.id
        view.update(provider_models_dict(self._services.ctx, record))
        return view

    def _model_view(self, model: Any) -> dict[str, Any]:
        return self._model_views([model])[0]

    def _model_views(self, models: list[Any]) -> list[dict[str, Any]]:
        """Saved models as the clients show them. What they share (the one in
        use, the owner's word on what each one sees) is read once."""
        from rinari.providers.metadata import effective_metadata

        services = self._services
        current = services.providers.current()
        active_id = current.model.id if current is not None and current.model is not None else None
        providers = {provider.id: provider for provider in services.providers.list()}
        router = ModelRouter(services.providers, services.models)
        seen = vision.readable_settings(services)
        views = []
        for model in models:
            provider = providers[model.provider_id]
            facts = effective_metadata(provider, model)
            view = model_dict(
                model,
                provider_alias=provider.alias,
                active=(model.id == active_id),
                selection=model_selection.described(
                    services.ctx, model, provider, facts=facts, seen=seen
                ),
            )
            effective = router.capabilities(provider, model.id)
            view["capabilities"] = {
                **facts,
                **(view.get("capabilities") or {}),
                "reasoning_effort": effective.reasoning_effort,
                "vision": effective.vision,
                "tool_calls": effective.tool_calls,
                "max_context_tokens": effective.max_context_tokens,
            }
            views.append(view)
        return views

    def _provider_create(self, params: dict[str, Any]) -> dict[str, Any]:
        alias = self._need_str(params, "alias")
        provider_type = self._need_str(params, "type")
        auth_method = params.get("auth_method") or "api-key"
        if not isinstance(auth_method, str) or not auth_method:
            raise EngineProtocolError(
                INVALID_PARAMS, "Param 'auth_method' must be a non-empty string."
            )
        secret = params.get("secret")
        secret_env = params.get("secret_env")
        if secret is not None and not isinstance(secret, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'secret' must be a string.")
        if secret_env is not None and not isinstance(secret_env, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'secret_env' must be a string.")
        record = self._services.providers.add(
            AddProviderInput(
                alias=alias,
                provider_type=provider_type,
                auth_method=auth_method,
                endpoint=self._opt_str(params, "endpoint"),
                account_hint=self._opt_str(params, "account_hint"),
                secret=secret or None,
                secret_env=secret_env or None,
                settings=self._opt_settings(params) or {},
            )
        )
        return {"provider": self._provider_view(record)}

    def _provider_get(self, params: dict[str, Any]) -> dict[str, Any]:
        record = self._services.providers.get(self._need_str(params, "ref"))
        return {"provider": self._provider_view(record)}

    def _provider_update(self, params: dict[str, Any]) -> dict[str, Any]:
        providers = self._services.providers
        # F4: validate the whole operation before applying any part of it.
        # Absent keys mean "leave unchanged"; the service rejects partial
        # mutations up front instead of renaming/rotating and failing later.
        # F1 contract: an empty string for a secret field means "absent" and
        # never deletes or replaces the stored credential.
        secret = params.get("secret")
        secret_env = params.get("secret_env")
        if secret is not None and not isinstance(secret, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'secret' must be a string.")
        if secret_env is not None and not isinstance(secret_env, str):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'secret_env' must be a string.")
        settings = params.get("settings")
        if settings is not None and not isinstance(settings, dict):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'settings' must be an object.")
        enabled = params.get("enabled")
        if enabled is not None and not isinstance(enabled, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'enabled' must be a boolean.")
        if not any(
            key in params
            for key in (
                "alias",
                "endpoint",
                "settings",
                "account_hint",
                "secret",
                "secret_env",
                "enabled",
            )
        ):
            raise EngineProtocolError(
                INVALID_PARAMS,
                "Nothing to update: pass alias, endpoint, settings, account_hint, "
                "secret, secret_env or enabled.",
            )
        if enabled is not None and not any(
            key in params
            for key in ("alias", "endpoint", "settings", "account_hint", "secret", "secret_env")
        ):
            # On/off alone (plan 0.4.0 #97).
            record = providers.set_enabled(self._need_str(params, "ref"), enabled)
            return {"provider": self._provider_view(providers.get(record.id))}
        record = providers.apply_update(
            self._need_str(params, "ref"),
            new_alias=self._opt_str(params, "alias"),
            endpoint=self._opt_str(params, "endpoint"),
            settings=dict(settings) if settings is not None else None,
            account_hint=self._opt_str(params, "account_hint"),
            secret=secret or None,
            secret_env=secret_env or None,
        )
        if enabled is not None:
            record = providers.set_enabled(record.id, enabled)
        return {"provider": self._provider_view(providers.get(record.id))}

    def _provider_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = self._need_str(params, "ref")
        switch_to = self._opt_str(params, "switch_to")
        keep = params.get("keep_credentials", False)
        if not isinstance(keep, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'keep_credentials' must be a boolean.")
        record = self._services.providers.remove(ref, switch_to=switch_to, keep_credentials=keep)
        return {"removed": {"id": record.id, "alias": record.alias}}

    def _provider_test(self, params: dict[str, Any]) -> dict[str, Any]:
        health = self._services.providers.test(self._need_str(params, "ref"))
        return {
            "connected": health.connected,
            "detail": health.detail,
            "models_discovered": health.models_discovered,
            "models": [
                {
                    "provider_model_id": model.provider_model_id,
                    "capabilities": model.capabilities,
                    "availability": model.availability,
                }
                for model in health.models
            ],
        }

    def _provider_discover(self, params: dict[str, Any]) -> dict[str, Any]:
        _ = params
        return {
            "candidates": [
                {
                    "source": candidate.source,
                    "name": candidate.name,
                    "detail": candidate.detail,
                    "provider_type": candidate.provider_type,
                    "endpoint": candidate.endpoint,
                }
                for candidate in self._services.providers.discover()
            ]
        }

    def _provider_use(self, params: dict[str, Any]) -> dict[str, Any]:
        selection = self._services.providers.use(self._need_str(params, "ref"))
        return {
            "provider": self._provider_view(selection.provider),
            "model": self._model_view(selection.model) if selection.model is not None else None,
        }

    # -- models ---------------------------------------------------------------

    def _model_get(self, params: dict[str, Any]) -> dict[str, Any]:
        model = self._services.models.resolve(
            self._need_str(params, "ref"), self._opt_str(params, "provider")
        )
        return {"model": self._model_view(model)}

    def _model_add(self, params: dict[str, Any]) -> dict[str, Any]:
        provider = self._need_str(params, "provider")
        provider_model_id = self._need_str(params, "provider_model_id")
        alias = self._need_str(params, "alias")
        capabilities = params.get("capabilities")
        if capabilities is not None and not isinstance(capabilities, dict):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'capabilities' must be an object.")
        model = self._services.models.add(
            provider,
            provider_model_id,
            alias,
            capabilities=dict(capabilities) if capabilities is not None else None,
            settings=self._opt_settings(params),
        )
        self._models_changed("added", model.provider_id)
        return {"model": self._model_view(model)}

    def _model_alias(self, params: dict[str, Any]) -> dict[str, Any]:
        model = self._services.models.alias(
            self._need_str(params, "ref"),
            self._need_str(params, "new_alias"),
            self._opt_str(params, "provider"),
        )
        self._models_changed("renamed", model.provider_id)
        return {"model": self._model_view(model)}

    def _model_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        model = self._services.models.remove(
            self._need_str(params, "ref"), self._opt_str(params, "provider")
        )
        self._models_changed("hidden", model.provider_id)
        return {"removed": {"id": model.id, "alias": model.alias}}

    def _model_hidden_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"hidden": self._services.models.hidden(self._need_str(params, "provider"))}

    def _model_unhide(self, params: dict[str, Any]) -> dict[str, Any]:
        model = self._services.models.unhide(
            self._need_str(params, "provider"), self._need_str(params, "provider_model_id")
        )
        self._models_changed("added", model.provider_id)
        return {"model": self._model_view(model)}

    def _models_changed(self, reason: str, provider_id: str | None = None, **extra: Any) -> None:
        """Every list of models reloads itself (#93): Settings, the composer, Agents."""
        payload: dict[str, Any] = {"reason": reason, **extra}
        if provider_id is not None:
            payload["provider_id"] = provider_id
        with contextlib.suppress(Exception):
            # The list a client reads next is at least this new.
            payload["revision"] = self._services.ctx.catalog_repo.revision()
            self._models_told = max(self._models_told, payload["revision"])
            self._turns.emit_external(event("models.changed", payload))

    def _tell_models(self, method: str) -> None:
        """What a request changed and nobody told (a provider turned off, another
        account, the model in use) reaches every window too. So does what
        another process changed on this home."""
        if (
            method.split(".", 1)[0] in _ABOUT_MODELS
            and self._services.ctx.catalog_repo.revision() > self._models_told
        ):
            self._models_changed("updated")

    def _model_use(self, params: dict[str, Any]) -> dict[str, Any]:
        resolved = self._services.models.use(
            self._need_str(params, "ref"), self._opt_str(params, "provider")
        )
        return {
            "model": self._model_view(resolved.model),
            "provider": self._provider_view(resolved.provider),
            "switched_provider": resolved.switched_provider,
        }

    def _model_discover(self, params: dict[str, Any]) -> dict[str, Any]:
        # What the provider offers is saved (#93): nothing stays «por guardar».
        return self._discovered(self._services.models.discover(self._opt_str(params, "provider")))

    def _discovered(self, update: CatalogUpdate) -> dict[str, Any]:
        alias = update.provider.alias
        return {
            "added": {alias: list(update.added)} if update.added else {},
            "updates": {alias: list_update_dict(update)},
            "providers": {
                alias: [
                    {
                        "provider_model_id": model.provider_model_id,
                        "capabilities": model.capabilities,
                        "availability": model.availability,
                    }
                    for model in self._services.models.described(update.provider, update.listing)
                ]
            },
        }

    def _discovery_of(self, ref: str | None) -> tuple[str, int, int] | None:
        """The provider a discovery is about, the way it is set up now and the
        last time it was asked. None: the discovery itself says why."""
        try:
            provider = self._services.models.selected_provider(ref)
        except NotFoundError:
            return None
        state = self._services.ctx.catalog_repo.state(provider.id)
        return provider.id, state.generation, state.asked

    def _model_discovery_start(self, params: dict[str, Any]) -> dict[str, Any]:
        provider = self._opt_str(params, "provider")
        now = time.time()
        about = self._discovery_of(provider)
        with self._model_jobs_lock:
            self._model_jobs = {
                key: job
                for key, job in self._model_jobs.items()
                if job["status"] == "running" or now - job["finished_at"] < DISCOVERY_KEPT_S
            }
            jobs = list(reversed(self._model_jobs.values())) if about is not None else []
            # A finished one stands while nobody has asked again and the provider
            # is set up the same way. After a refresh, another account or a
            # provider turned off and on, it would bring back a list that is not
            # true any more, or hide that it can no longer be read.
            kept = next((job for job in jobs if job.get("answer") == about), None)
            if kept is not None:
                return {
                    "job_id": kept["job_id"],
                    "status": "completed",
                    "cached": True,
                    "providers": kept["result"]["providers"],
                }
            running = next(
                (job for job in jobs if job["status"] == "running" and job["setup"] == about[:2]),
                None,
            )
            if running is not None:
                return {"job_id": running["job_id"], "status": "running", "cached": False}
            job_id = self._services.ctx.ids.new("job")
            self._model_jobs[job_id] = {
                "job_id": job_id,
                "provider": provider,
                "status": "running",
                "started_at": now,
                "setup": about[:2] if about is not None else None,
            }

        def discover() -> None:
            try:
                update = self._services.models.discover(provider)
                result = self._discovered(update)
                payload = {"job_id": job_id, "provider": provider, **result, "cached": False}
                with self._model_jobs_lock:
                    self._model_jobs[job_id].update(
                        status="completed",
                        finished_at=time.time(),
                        answer=(update.provider.id, update.generation, update.query),
                        result=result,
                    )
                self._turns.emit_external(event("model.discovery.completed", payload))
            except Exception as exc:
                error = {
                    "code": "MODEL_DISCOVERY_FAILED",
                    "message": str(exc),
                    "retryable": True,
                    "kind": why_no_list(exc),
                }
                with self._model_jobs_lock:
                    self._model_jobs[job_id].update(
                        status="failed",
                        finished_at=time.time(),
                        error=error,
                    )
                self._turns.emit_external(
                    event(
                        "model.discovery.failed",
                        {"job_id": job_id, "provider": provider, "error": error},
                    )
                )

        threading.Thread(
            target=discover,
            name=f"rinari-model-discovery-{job_id}",
            daemon=True,
        ).start()
        return {"job_id": job_id, "status": "running", "cached": False}

    def _model_refresh(self, params: dict[str, Any]) -> dict[str, Any]:
        add_new = params.get("add_new", False)
        if not isinstance(add_new, bool):
            raise EngineProtocolError(INVALID_PARAMS, "Param 'add_new' must be a boolean.")
        provider = self._opt_str(params, "provider")
        # Refreshing every provider (the "Refresh models" button) also refreshes
        # the public catalog the context windows come from.
        results = self._services.models.refresh(
            provider, add_new=add_new, public_catalog=provider is None
        )
        providers: dict[str, Any] = {}
        for alias, result in results.items():
            providers[alias] = {
                "saved": result.saved,
                "still_available": result.still_available,
                "marked_unavailable": result.marked_unavailable,
                "discovered": result.discovered,
                "added": list(result.added),
                "error": result.error,
                "error_kind": result.error_kind,
                **list_update_dict(result),
            }
        if provider is None and self._services.models.last_catalog_refresh is not None:
            return {"providers": providers, "catalog": self._services.models.last_catalog_refresh}
        return {"providers": providers}

    def _model_test(self, params: dict[str, Any]) -> dict[str, Any]:
        result = self._services.models.test(
            self._need_str(params, "ref"), self._opt_str(params, "provider")
        )
        return {
            "ok": result.ok,
            "detail": result.detail,
            "model": self._model_view(result.model),
            "test": result.found,
        }

    # -- snapshot --------------------------------------------------------

    def _snapshot_get(self, params: dict[str, Any]) -> dict[str, Any]:
        _ = params
        snapshot = build_snapshot(self._services)
        snapshot.update(self._turns.runtime_state())
        with self._turns.questions.lock:
            snapshot["pending_questions"] = [
                entry[0].copy() for entry in self._turns.questions.pending.values()
            ]
        with self._model_jobs_lock:
            snapshot["model_discovery_jobs"] = [
                {key: job[key] for key in ("job_id", "provider", "status", "started_at")}
                for job in self._model_jobs.values()
                if job.get("status") == "running"
            ]
        return {"snapshot": snapshot}

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _resolve_cwd(raw: Any) -> Path:
        if raw is None:
            return Path.cwd()
        if not isinstance(raw, str) or not raw:
            raise EngineProtocolError(INVALID_PARAMS, "Param 'cwd' must be a non-empty string.")
        path = Path(raw).expanduser()
        if not path.is_dir():
            raise EngineProtocolError(INVALID_PARAMS, f"Param 'cwd' is not a directory: {raw}.")
        return path.resolve()


def _claude_probe_runtime():
    from rinari.providers.claude_cli import ClaudeCliRuntime

    return ClaudeCliRuntime()


def _runtime_block(runtime: Any) -> dict[str, Any]:
    """Ordered checks for a CLI-backed transport: binary, version, auth, source.

    Shared by `provider.diagnostics.get` and `provider.runtime.probe` so the
    setup flow and the saved provider can never disagree about the state.
    Never runs inference, and never carries a token, a credential path or the
    child environment: only the names of the billing overrides it strips.
    """
    from rinari.providers.claude_cli import (
        STATE_MISSING_CLI,
        STATE_NON_SUBSCRIPTION_AUTH,
        blocked_source,
        login_command,
        platform_install_command,
        platform_install_hint,
    )

    binary = runtime.resolve()
    _env, dropped = runtime.child_env()
    block: dict[str, Any] = {
        "transport": "claude-cli",
        "experimental": True,
        "installed": binary is not None,
        "path": binary.path if binary else None,
        "discovered_via": binary.source if binary else None,
        "sanitized_env": dropped,
        # Ready to paste: full path when the CLI is not on PATH, and the `&`
        # PowerShell needs before a quoted path.
        "login_command": login_command(binary),
    }
    if binary is None:
        block.update(
            state=STATE_MISSING_CLI,
            hint=platform_install_hint(),
            install_command=platform_install_command(),
        )
        return block
    version = runtime.version()
    block.update(version=version.raw or None, supported=version.supported)
    status = runtime.auth_status()
    block["auth"] = {
        "logged_in": status.logged_in,
        "auth_method": status.auth_method,
        "api_provider": status.api_provider,
        "subscription_type": status.subscription_type,
        "safe_for_subscription": status.safe_for_subscription,
    }
    block["state"] = status.state if version.supported else "unsupported_cli"
    # A run that picked another credential blocks the transport even while
    # `auth status` still says claude.ai: the card must not say Connected
    # while every turn is refused. Checking again (the probe) lifts it.
    blocked = blocked_source(binary.path)
    block["blocked_source"] = blocked
    if blocked and block["state"] == "connected":
        block["state"] = STATE_NON_SUBSCRIPTION_AUTH
        block["detail"] = (
            f"A request picked {blocked} instead of the subscription. Remove that "
            "credential, then check again."
        )
    if status.detail:
        block["detail"] = status.detail
    return block
