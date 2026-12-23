"""Session service: CHAT/PROJECT resolution, open/resume/promote (phase 1).

Phase-1 scope: detection, persistence, resume reconciliation (provider/model
availability), and the atomic CHAT -> PROJECT promotion. Conversational
state (turns, tool calls) joins in phase 2 without changing this contract.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rinari.application.branch_files import EVENT_SESSION_FORKED, BranchFiles
from rinari.application.context import AppContext
from rinari.application.project_service import ProjectService, default_permission
from rinari.application.provider_service import ProviderService
from rinari.application.reconcile import Finding, ResumeReconciler, trust_warning
from rinari.policy.engine import PermissionProfile, named_profile, normalize_profile
from rinari.policy.session_grants import hand_on_copies
from rinari.presence import LINEAGE_PRESENCE, is_presence
from rinari.projects.detector import ProjectDetection, detect_project
from rinari.runtime.durable_history import whole_conversation
from rinari.sessions.turn_lock import (
    CANCEL_WHERE_IT_RUNS,
    SessionTurnLock,
    discard_lock,
    is_held,
    lock_path,
)
from rinari.shared.clock import now_iso
from rinari.shared.copies import own_copy
from rinari.shared.errors import (
    AuthenticationRequiredError,
    ConflictError,
    InvalidUsageError,
    NotFoundError,
    PermissionDeniedError,
)
from rinari.storage.records import (
    SessionEventRecord,
    SessionMessageRecord,
    SessionRecord,
    WorktreeBaselineRecord,
)
from rinari.trust import TrustService

if TYPE_CHECKING:
    from rinari.application.session_files import SessionFiles

logger = logging.getLogger(__name__)

EVENT_SESSION_STARTED = "SessionStarted"
EVENT_SESSION_PROMOTED = "SessionPromotedToProject"
EVENT_SESSION_CLOSED = "SessionClosed"
EVENT_SESSION_RENAMED = "SessionRenamed"
EVENT_SESSION_TITLE_FAILED = "SessionTitleFailed"
# The first messages carried no topic (a greeting): the title waits for one.
EVENT_SESSION_TITLE_DEFERRED = "SessionTitleDeferred"
# What a title factory returns for a message with no topic.
TITLE_NO_TOPIC = "NONE"
# Who set a title. Only a fallback (the trimmed first message, stored when
# the model gave no usable title) is ever replaced automatically.
TITLE_SOURCE_MANUAL = "manual"
TITLE_SOURCE_GENERATED = "generated"
TITLE_SOURCE_FALLBACK = "fallback"
TITLE_ATTEMPTS = 3
# A title call cut by the network gets one more try after this pause: a
# conversation of a single turn has no later turn to retry it (owner's demo,
# 2026-11-02, STREAM_INTERRUPTED beside the turn's first call).
TITLE_RETRY_DELAY_S = 2.0
_TITLE_TRANSIENT = frozenset({"STREAM_INTERRUPTED", "TIMEOUT", "SERVER_ERROR"})
EVENT_SESSION_ARCHIVED = "SessionArchived"
EVENT_SESSION_RESTORED = "SessionRestored"
EVENT_SESSION_PINNED = "SessionPinned"
EVENT_SESSION_UNPINNED = "SessionUnpinned"
EVENT_USER_PROMPT = "UserPrompt"

SESSION_KIND_CHAT = "CHAT"
SESSION_KIND_PROJECT = "PROJECT"
SESSION_STATE_ACTIVE = "active"
SESSION_STATE_CLOSED = "closed"
SESSION_STATE_ARCHIVED = "archived"
# Not the one a folder goes on with; `rinari resume <id>` does.
SESSION_STATE_STOPPED = "stopped"
SESSION_STATE_INTERRUPTED = "interrupted"

SESSION_MODE_PLAN = "plan"
SESSION_MODE_BUILD = "build"
SESSION_MODE_REVIEW = "review"
SESSION_MODES = (SESSION_MODE_PLAN, SESSION_MODE_BUILD, SESSION_MODE_REVIEW)


def _title_failure_detail(exc: Exception) -> str:
    """What the provider said when a title failed, for the log only.

    A bare "error:ProviderError" says nothing about the cause. The provider's
    own fields (taxonomy code, provider, model, request id) and its message,
    collapsed and cut to 300 characters, are enough to diagnose it. The
    user's message is not logged; a provider message rarely quotes the
    request, and the cut bounds it when it does."""
    parts: list[str] = []
    for label, value in (
        ("code", getattr(exc, "error_code", None)),
        ("provider", getattr(exc, "provider", None)),
        ("model", getattr(exc, "model", None)),
        ("request_id", getattr(exc, "request_id", None)),
        ("retryable", getattr(exc, "retryable", None)),
    ):
        if value is not None and value != "":
            parts.append(f"{label}={getattr(value, 'value', value)}")
    message = " ".join(str(exc).split())
    if message:
        parts.append(f"message={message[:300]!r}")
    return f" [{', '.join(parts)}]" if parts else ""


# Lead-ins that say nothing about the topic: a provisional title skips them
# ("Necesito que hagas lo siguiente: Usando el MCP…" -> "Usando el MCP…").
_TITLE_LEAD_INS = re.compile(
    r"^(?:(?:hola|holi|hey|buenas|buenos días|buenas tardes|buenas noches|hi|hello)[,!.\s]+)?"
    r"(?:(?:oye|mira|por favor|please)[,\s]+)?"
    r"(?:(?:necesito|quiero|quisiera|me gustaría) que (?:me )?(?:hagas|ayudes(?: a| con)?)"
    r"(?: lo siguiente| esto)?|(?:puedes|podrías|podrias|me puedes|me podrías)"
    r"|(?:can|could|would) you(?: please)?|i need you to|i want you to)?[\s:,]*",
    re.IGNORECASE,
)
PROVISIONAL_TITLE_CHARS = 72


def provisional_title(text: str) -> str:
    """The request itself as a stand-in title, without greetings or lead-ins."""
    clean = " ".join(text.split())
    trimmed = _TITLE_LEAD_INS.sub("", clean, count=1).strip(" :,.¿?¡!")
    if len(trimmed) >= 3:
        clean = trimmed[0].upper() + trimmed[1:]
    if len(clean) > PROVISIONAL_TITLE_CHARS:
        prefix = clean[: PROVISIONAL_TITLE_CHARS - 3]
        clean = (prefix.rsplit(" ", 1)[0] or prefix) + "…"
    return clean


def profile_for_mode(mode: str | None) -> PermissionProfile:
    """Mode → execution policy. Legacy/unknown modes keep full workspace rights."""
    if mode in (SESSION_MODE_PLAN, SESSION_MODE_REVIEW):
        return PermissionProfile.READ_ONLY
    return PermissionProfile.WORKSPACE


def _inside_folder(path: str | None, root: Path) -> bool:
    if not path:
        return False
    try:
        resolved = Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved == root or root in resolved.parents


def chosen_profile(name: str) -> str:
    """The profile someone asks for by name. An unknown one is refused: taken as
    another, a conversation would have permissions nobody chose. (What is already
    stored goes through `normalize_profile`, which refuses nothing.)"""
    profile = named_profile(name)
    if profile is None:
        raise InvalidUsageError(
            f"Unknown permission profile: {name!r}. Valid profiles: {', '.join(PermissionProfile)}."
        )
    return profile.value


def profile_for_session(record: SessionRecord) -> PermissionProfile:
    """Effective profile: PLAN/REVIEW are immutable read-only boundaries."""
    if record.mode in (SESSION_MODE_PLAN, SESSION_MODE_REVIEW):
        return PermissionProfile.READ_ONLY
    return normalize_profile(record.permission_profile)


#: What a conversation keeps in tables with no reference to its row, so
#: deleting the row does not take it along.
_OWN_ROWS = (
    ("session_messages", "session_id"),
    ("worktree_baselines", "session_id"),
    ("context_pins", "session_ref"),
)


class TurnRunningError(ConflictError):
    """The conversation has a turn running, in this process or in another."""

    machine_code = "TURN_RUNNING"

    def __init__(self, session_id: str, doing: str) -> None:
        super().__init__(
            f"Session {session_id} has a running turn; cancel it before {doing}.",
            hint=f"It is not reached from here: {CANCEL_WHERE_IT_RUNS}",
        )
        self.details = {"session_id": session_id}


def _keep_presence(record: SessionRecord) -> None:
    if is_presence(record):
        raise ConflictError(
            "Presencia's conversation cannot be stopped, closed, archived or deleted; "
            "turn the mode off instead."
        )


@dataclass(frozen=True, slots=True)
class StartedSession:
    session: SessionRecord
    created: bool
    warnings: tuple[str, ...] = ()
    findings: tuple[Finding, ...] = ()


def _ask_title(title_factory: Any, text: str) -> Any:
    """The title call, once more after a transient provider failure."""
    try:
        return title_factory(text)
    except Exception as exc:
        # `code` is the exit code; the provider taxonomy is `error_code`.
        code = str(getattr(exc, "error_code", "") or "")
        if code not in _TITLE_TRANSIENT or getattr(exc, "title_failure", None):
            raise
        time.sleep(TITLE_RETRY_DELAY_S)
        return title_factory(text)


class SessionService:
    def __init__(
        self,
        ctx: AppContext,
        providers: ProviderService,
        projects: ProjectService,
        trust: TrustService | None = None,
        user_home: Path | None = None,
    ) -> None:
        self._ctx = ctx
        self._providers = providers
        self._projects = projects
        self._trust = trust
        self._user_home = user_home
        # Told about every conversation created here, after it is stored: the
        # Engine announces it (`session.created`) so every window lists it.
        self.created_listeners: list[Any] = []
        # Called after a rename is stored: the protocol server publishes it
        # as `session.renamed` so every client shows the new title live.
        self.on_renamed = None

    def _announce_created(self, record: SessionRecord) -> None:
        for listener in list(self.created_listeners):
            try:
                listener(record)
            except Exception:
                logger.exception("session created listener failed")

    def _now(self) -> str:
        return now_iso(self._ctx.clock)

    def _home(self) -> Path:
        return self._user_home if self._user_home is not None else Path.home()

    # -- detection --------------------------------------------------------

    def detect(self, cwd: Path) -> ProjectDetection:
        return detect_project(Path(cwd), self._home())

    def project_detection(self, cwd: Path) -> ProjectDetection:
        """`detect` as a session started in `cwd` takes it: a registered project
        is one also when its folder has no marker."""
        cwd = Path(cwd).expanduser().resolve()
        detection = self.detect(cwd)
        root = self._project_root_for(cwd, detection)
        if root == detection.project_root:
            return detection
        return ProjectDetection(root, "registered", detection.secondary_markers)

    # -- start / resume ----------------------------------------------------

    def start(
        self, cwd: Path, forced_chat: bool = False, prompt: str | None = None
    ) -> StartedSession:
        cwd = Path(cwd).expanduser().resolve()
        detection = self.detect(cwd)
        project_root = None if forced_chat else self._project_root_for(cwd, detection)
        kind = SESSION_KIND_PROJECT if project_root is not None else SESSION_KIND_CHAT

        selection = self._providers.current()
        if selection is None:
            raise AuthenticationRequiredError(
                "CONFIG_REQUIRED: Rinari is not configured yet.",
                hint=(
                    "Run: rinari setup (interactive wizard in a terminal), or:\n"
                    "  rinari providers add custom --name A --endpoint URL --api-key <key>\n"
                    "  rinari models add --provider A --model <id>"
                ),
            )
        if selection.model is None:
            raise AuthenticationRequiredError(
                f"No usable model for provider {selection.provider.alias!r}.",
                hint=(
                    "Add a model with `rinari models add --provider "
                    f"{selection.provider.alias} --model <id> --name <alias>`."
                ),
            )

        now = self._now()
        warnings: list[str] = []
        active_profile = self._profile_for(None, None)
        if project_root is not None:
            root_str = str(project_root.resolve())
            match = next(
                (
                    s
                    for s in self._newest(kind=SESSION_KIND_PROJECT, project_root=root_str)
                    # Who opens this folder does not mean a copy a child works in.
                    if own_copy(root_str, s.current_cwd) is None
                ),
                None,
            )
        else:
            # An agent's chat and Presencia's are not one of the owner's.
            match = next(
                self._newest(
                    kind=SESSION_KIND_CHAT,
                    rinari_profile_id=active_profile,
                    exclude_agents=True,
                    exclude_lineage=LINEAGE_PRESENCE,
                ),
                None,
            )

        findings: tuple[Finding, ...] = ()
        if match is not None:
            record, report = self._reconciler().reconcile(match)
            for warning in report.warnings:
                warnings.append(warning)
            findings = report.findings
            record.current_cwd = str(cwd)
            record.last_active_at = now
            record.updated_at = now
            self._ctx.session_repo.update(record)
            created = False
        else:
            project_id = None
            project_root_snapshot = None
            if kind == SESSION_KIND_PROJECT and project_root is not None:
                project = self._projects.upsert(project_root)
                project_id = project.id
                project_root_snapshot = project.canonical_root
            profile_id_for_new = self._profile_for(project_id, None)
            record = SessionRecord(
                id=self._ctx.ids.new("ses"),
                kind=kind,
                title=self._default_title(cwd, kind),
                project_id=project_id,
                project_root_snapshot=project_root_snapshot,
                created_cwd=str(cwd),
                current_cwd=str(cwd),
                provider_id=selection.provider.id,
                model_id=selection.model.id,
                profile_id=self._ctx.config.active_profile_name(),
                mode="ask",
                state=SESSION_STATE_ACTIVE,
                compact_state=None,
                created_at=now,
                updated_at=now,
                last_active_at=now,
                rinari_profile_id=profile_id_for_new,
            )
            self._stamp_profile(record, explicit_mode=False)
            with self._ctx.db.transaction():
                self._ctx.session_repo.insert(record)
                self._append_event(
                    record.id,
                    EVENT_SESSION_STARTED,
                    {"kind": kind, "project_id": project_id, "marker": detection.marker},
                )
            created = True
            self._announce_created(record)
            if project_root_snapshot is not None:
                warning = (
                    trust_warning(self._trust, Path(project_root_snapshot)) if self._trust else None
                )
                if warning is not None:
                    warnings.append(warning)

        if prompt:
            self._append_event(record.id, EVENT_USER_PROMPT, {"prompt": prompt})
        return StartedSession(
            session=record, created=created, warnings=tuple(warnings), findings=findings
        )

    def resume(self, ref: str | None = None, cwd: Path | None = None) -> StartedSession:
        """Continue the conversation `ref`, or the one of the folder `cwd`.

        One named by its reference goes on in its own folder, wherever it is
        opened from: `cwd` is only where it works once that folder is gone.
        """
        record: SessionRecord | None = None
        resumed = False
        if ref is not None:
            record = self._resolve(ref)
            if record.state != SESSION_STATE_ACTIVE:
                record.state = SESSION_STATE_ACTIVE
                resumed = True
        else:
            return self.start(cwd or Path.cwd())

        record, report = self._reconciler().reconcile(
            record, fallback_cwd=Path(cwd).expanduser().resolve() if cwd is not None else None
        )
        now = self._now()
        record.updated_at = now
        # Only a real resume counts as activity. Desktops call session.open
        # just to display a session, and bumping recency there reordered the
        # list on a click: opening something to read it is not working on it.
        if resumed:
            record.last_active_at = now
        self._ctx.session_repo.update(record)
        return StartedSession(
            session=record, created=False, warnings=report.warnings, findings=report.findings
        )

    def new(
        self,
        cwd: Path,
        title: str | None = None,
        forced_chat: bool = False,
        *,
        mode: str | None = None,
        permission_profile: str | None = None,
        rinari_profile_id: str | None = None,
        default_mode: str = "ask",
    ) -> SessionRecord:
        cwd = Path(cwd).expanduser().resolve()
        detection = self.detect(cwd)
        project_root = None if forced_chat else self._project_root_for(cwd, detection)
        kind = SESSION_KIND_PROJECT if project_root is not None else SESSION_KIND_CHAT
        selection = self._providers.current()
        if selection is None or selection.model is None:
            raise AuthenticationRequiredError(
                "CONFIG_REQUIRED: configure a provider and model first.",
                hint=(
                    "Run: rinari setup (interactive wizard in a terminal), or:\n"
                    "  rinari providers add custom --name A --endpoint URL --api-key <key>\n"
                    "  rinari models add --provider A --model <id>"
                ),
            )
        now = self._now()
        project_id = None
        project_root_snapshot = None
        project = None
        if project_root is not None:
            project = self._projects.upsert(project_root, rinari_profile_id=rinari_profile_id)
            project_id = project.id
            # The project's primary folder, also when cwd is one of its others.
            project_root_snapshot = project.canonical_root
        profile_for_new = self._profile_for(project_id, rinari_profile_id)
        explicit_mode = mode is not None
        normalized_mode = (mode or default_mode).strip().lower()
        if normalized_mode not in (*SESSION_MODES, "ask"):
            raise InvalidUsageError(f"Unknown session mode: {mode!r}.")
        # Not asked for: the project's default mode, else Proyecto (P-5).
        normalized_profile = normalize_profile(
            permission_profile or default_permission(project) or "workspace"
        ).value
        record = SessionRecord(
            id=self._ctx.ids.new("ses"),
            kind=kind,
            title=title or self._default_title(cwd, kind),
            project_id=project_id,
            project_root_snapshot=project_root_snapshot,
            created_cwd=str(cwd),
            current_cwd=str(cwd),
            provider_id=selection.provider.id,
            model_id=selection.model.id,
            profile_id=self._ctx.config.active_profile_name(),
            mode=normalized_mode,
            state=SESSION_STATE_ACTIVE,
            compact_state=None,
            created_at=now,
            updated_at=now,
            last_active_at=now,
            permission_profile=normalized_profile,
            rinari_profile_id=profile_for_new,
        )
        self._stamp_profile(record, explicit_mode=explicit_mode)
        with self._ctx.db.transaction():
            self._ctx.session_repo.insert(record)
            self._append_event(
                record.id,
                EVENT_SESSION_STARTED,
                {"kind": kind, "project_id": project_id, "marker": detection.marker},
            )
        self._announce_created(record)
        return record

    # -- fork -------------------------------------------------------------------

    def fork(
        self,
        ref: str,
        title: str | None = None,
        *,
        child: bool = False,
        until_turn_id: str | None = None,
    ) -> StartedSession:
        """Create an independent session continuing from `ref`.

        Fork state: kind, project identity, cwd, provider/model/profile,
        mode, compact state, stored branch, pins, documents and the full
        conversation, with the files it names, are copied. With
        `until_turn_id` the conversation is copied up to the end of that turn:
        the owner forks from an answer, and the copy goes on from there.
        Preserve provenance: the new row keeps `forked_from` and a
        `SessionForked` event. Independent continuation: the copy has its
        own id, message seq space, turn ids, and active state; the source
        session is not modified in any way.
        """
        source = self._resolve(ref)
        if getattr(source, "agent_id", None) and not child:
            # Rinari Agency: an agent works in its direct chat and its posts.
            # A fork would be a hidden copy spending its budget and writing its
            # memory without doing the Agency's work (owner, 2026-10-21). Its
            # children (`child=True`, a child with the fork context) still can.
            raise InvalidUsageError(
                "Rinari Agency conversations cannot be forked: an agent works in "
                "its direct chat and its posts."
            )
        # A fork copies message content into a new session with new message
        # identifiers.  Copying a privacy-retired source would otherwise
        # bypass its source tombstones and let the new session extract it
        # again.  Until source-to-fork mappings are persisted, fail closed for
        # this case and for any privacy-retired ancestor.
        ancestor = source
        while ancestor is not None:
            control = self._ctx.memory_repo.control(ancestor.id)
            if (control is not None and control.get("mode") != "auto") or (
                self._ctx.memory_repo.suppressed_message_ids(ancestor.id)
            ):
                raise ConflictError(
                    "This conversation cannot be forked after a memory privacy action."
                )
            parent_id = ancestor.forked_from
            ancestor = self._ctx.session_repo.get(parent_id) if parent_id else None
        now = self._now()
        originals, compact_state = whole_conversation(self._ctx, source)
        until = None
        if until_turn_id is not None:
            last = max(
                (i for i, message in enumerate(originals) if message.turn_id == until_turn_id),
                default=None,
            )
            if last is None:
                raise NotFoundError(f"Turn not found in this conversation: {until_turn_id}")
            if last + 1 < len(originals):
                until = self._began(originals[last + 1])
            originals = originals[: last + 1]
            kept = {message.id for message in originals}
            covered = (compact_state or {}).get("covered_message_ids")
            if isinstance(covered, list) and any(str(item) not in kept for item in covered):
                # The summary tells of what came after the cut: the copy goes
                # without it, on the messages themselves.
                compact_state = None
        # New ids for the copies, and the summary covers the copies: with the old
        # ids it covered nothing, and the fork sent the summary and the whole
        # history it summarizes. A turn has the same one in all its rows, so the
        # branch can be branched again from any of its answers.
        new_ids = {message.id: self._ctx.ids.new("msg") for message in originals}
        for turn in dict.fromkeys(message.turn_id for message in originals if message.turn_id):
            new_ids[turn] = self._ctx.ids.new("turn")
        record_id = self._ctx.ids.new("ses")
        with BranchFiles(self._ctx, source, record_id, new_ids, until) as files:
            # Provenance survives the fork: a peer delivery stays marked as
            # untrusted data in the copy.
            messages = [files.message(message) for message in originals]
            record = SessionRecord(
                id=record_id,
                kind=source.kind,
                title=title or f"{source.title or source.id} (fork)",
                project_id=source.project_id,
                project_root_snapshot=source.project_root_snapshot,
                created_cwd=source.current_cwd,
                current_cwd=source.current_cwd,
                provider_id=source.provider_id,
                model_id=source.model_id,
                profile_id=source.profile_id,
                mode=source.mode,
                state=SESSION_STATE_ACTIVE,
                compact_state=files.summary(compact_state),
                created_at=now,
                updated_at=now,
                last_active_at=now,
                git_branch=source.git_branch,
                forked_from=source.id,
                parent_session_id=source.id,
                lineage_kind="fork",
                brief={"title": source.title or source.id},
                active_skills=source.active_skills,
                permission_profile=source.permission_profile,
                soul_id=source.soul_id,
                rinari_profile_id=source.rinari_profile_id,
            )
            with self._ctx.db.transaction():
                self._ctx.session_repo.insert(record)
                if messages:
                    self._ctx.message_repo.append_many(record.id, messages)
                files.save()
                came = {"from": source.id, "until": until, **files.opens(originals)}
                came = {key: value for key, value in came.items() if value}
                self._append_event(record.id, EVENT_SESSION_FORKED, came)
                inherit_agency(self._ctx, source, record)
                # The copy goes on in the same folder: what the source's turns
                # edited there is not the owner's work from before it.
                self._ctx.worktree_repo.copy(source.id, record.id)
        self._announce_created(record)
        return StartedSession(session=record, created=True)

    def _began(self, message: SessionMessageRecord) -> str | None:
        """When the turn of that message did: its rows are saved as it ends."""
        row = self._ctx.db.query_one(
            "SELECT MIN(created_at) AS at FROM session_events WHERE session_id = ? AND turn_id = ?",
            (message.session_id, message.turn_id),
        )
        return min(filter(None, (message.created_at, row and row["at"])), default=None)

    # -- promotion ----------------------------------------------------------

    def _project_root_for(self, cwd: Path, detection: Any) -> Path | None:
        """The project root for `cwd`: a folder of a known project wins.

        A project's extra folder (often its own repository, or a plain
        folder with no markers) belongs to that project, not to a new one.
        """
        folders = getattr(self._projects, "folders", None)
        owner_id = folders.owner_of(cwd) if folders is not None else None
        if owner_id is not None:
            owner = self._ctx.project_repo.get(owner_id)
            if owner is not None and not owner.archived:
                return Path(owner.canonical_root)
        return detection.project_root

    # -- Rinari profiles ------------------------------------------------------

    def _profile_for(self, project_id: str | None, requested: str | None) -> str:
        """A project's conversation has its profile; else requested or active."""
        profiles = getattr(self, "profiles", None)
        if profiles is None:
            return requested or "default"
        owner = profiles.for_project(project_id)
        if owner is not None:
            if requested and requested != owner:
                raise InvalidUsageError(
                    "A project's conversations belong to the project's profile."
                )
            return owner
        return profiles.resolve(requested)

    def _stamp_profile(self, record: SessionRecord, *, explicit_mode: bool) -> None:
        """A new conversation takes its profile's Soul and mode (if any)."""
        profiles = getattr(self, "profiles", None)
        if profiles is None:
            return
        try:
            bundle = profiles.store.get(record.rinari_profile_id)
        except Exception:  # a removed profile file: keep the defaults
            return
        if bundle.soul_id:
            record.soul_id = bundle.soul_id
        if bundle.mode and not explicit_mode and bundle.mode in (*SESSION_MODES, "ask"):
            record.mode = bundle.mode

    def move(self, session_ref: str, project_id: str | None) -> SessionRecord:
        """Rebind future execution; historical files/checkpoints stay at origin."""
        record = self._resolve(session_ref)
        with SessionTurnLock(self._lock_path(record.id), record.id):
            return self._move_workspace(record.id, project_id)

    def _move_workspace(self, session_ref: str, project_id: str | None) -> SessionRecord:
        record = self._resolve(session_ref)
        if record.state != SESSION_STATE_ACTIVE:
            raise ConflictError("Restore the session before moving it.")
        project = self._projects.get(project_id) if project_id else None
        if project is not None and project.archived:
            raise ConflictError("Restore the destination project first.")
        original = Path(record.created_cwd).resolve()
        general = (
            original
            if original.is_relative_to((self._ctx.home / "workspaces").resolve())
            else self._ctx.home / "workspaces" / record.id
        )
        root = (Path(project.canonical_root) if project else general).resolve()
        if project is None:
            root.mkdir(parents=True, exist_ok=True)
        if not root.is_dir() or root == self._home():
            raise PermissionDeniedError("Destination must be an available workspace directory.")
        if root == Path(record.current_cwd).resolve() and record.project_id == project_id:
            return record
        previous = {"cwd": record.current_cwd, "project_id": record.project_id}
        baseline = [asdict(row) for row in self._ctx.worktree_repo.list(record.id)]
        baseline_taken_at = self._ctx.worktree_repo.taken_at(record.id)
        restored_baseline = []
        restored_taken_at = None
        for event in self._ctx.event_repo.list(record.id):
            if event.type == "session.moved" and event.payload.get("previous", {}).get(
                "cwd"
            ) == str(root):
                restored_baseline = event.payload.get("baseline", [])
                restored_taken_at = event.payload.get("baseline_taken_at")
        pins = [
            p
            for p in self._ctx.pin_repo.list(record.id)
            if p["source"] in ("file", "symbol", "term")
        ]
        record.current_cwd = str(root)
        record.kind = SESSION_KIND_PROJECT if project else SESSION_KIND_CHAT
        record.project_id = project.id if project else None
        record.project_root_snapshot = str(root) if project else None
        record.compact_state = None
        record.active_skills = None
        record.git_branch = None
        record.updated_at = self._now()
        with self._ctx.db.transaction():
            self._ctx.session_repo.update(record)
            self._ctx.memory_repo.episodic_move(record.id, record.project_root_snapshot or "")
            if project is not None and project.rinari_profile_id != record.rinari_profile_id:
                # A project's conversations always share its profile.
                self._ctx.session_repo.set_rinari_profile([record.id], project.rinari_profile_id)
                record.rinari_profile_id = project.rinari_profile_id
            # Back in a folder it worked in, its baseline there comes back,
            # a clean one too; a new folder gets its own on the next build.
            self._ctx.worktree_repo.insert_many(
                record.id,
                [WorktreeBaselineRecord(**row) for row in restored_baseline],
                taken_at=restored_taken_at,
            )
            for pin in pins:
                self._ctx.pin_repo.unpin(record.id, pin["source"], pin["pin_ref"])
            self._append_event(
                record.id,
                "session.moved",
                {
                    "previous": previous,
                    "cwd": str(root),
                    "project_id": record.project_id,
                    "baseline": baseline,
                    "baseline_taken_at": baseline_taken_at,
                    "previous_pins": pins,
                },
            )
        return record

    def promote(self, session_ref: str, project_root: Path) -> SessionRecord:
        root = Path(project_root).expanduser().resolve()
        if root == self._home():
            raise PermissionDeniedError(
                "$HOME is never an implicit project workspace",
                hint="Promote into a project subdirectory instead.",
            )
        record = self._resolve(session_ref)
        now = self._now()
        with self._ctx.db.transaction():
            if record.kind != SESSION_KIND_CHAT:
                raise ConflictError(f"Session {record.id} is already a {record.kind} session")
            project = self._projects.upsert(root, rinari_profile_id=record.rinari_profile_id)
            if project.rinari_profile_id != record.rinari_profile_id:
                self._ctx.session_repo.set_rinari_profile([record.id], project.rinari_profile_id)
                record.rinari_profile_id = project.rinari_profile_id
            record.kind = SESSION_KIND_PROJECT
            record.project_id = project.id
            record.project_root_snapshot = str(root)
            if not _inside_folder(record.current_cwd or record.created_cwd, root):
                # A chat with a folder of its own (an Agency post's workspace
                # under Rinari's home) works in the project from now on: its
                # old folder would stay announced and then be refused.
                record.current_cwd = str(root)
            record.updated_at = now
            record.last_active_at = now
            self._ctx.session_repo.update(record)
            self._ctx.memory_repo.episodic_move(record.id, str(root))
            self._append_event(
                record.id,
                EVENT_SESSION_PROMOTED,
                {
                    "session_id": record.id,
                    "previous_kind": SESSION_KIND_CHAT,
                    "project_id": project.id,
                    "project_root": str(root),
                },
            )
        return record

    def find_promotable_chat_session(self, candidate_root: Path) -> SessionRecord | None:
        """Most recent active CHAT session whose cwd lives under candidate_root."""
        root = Path(candidate_root).expanduser().resolve()
        for session in self._newest(kind=SESSION_KIND_CHAT):
            cwd = Path(session.created_cwd)
            if cwd == root or root in cwd.parents:
                return session
        return None

    # -- queries --------------------------------------------------------------

    def list(
        self,
        kind: str | None = None,
        *,
        project_id: str | None = None,
        state: str | None = None,
        limit: int = 50,
        rinari_profile_id: str | None = None,
        agent_id: str | None = None,
        exclude_agents: bool = False,
        exclude_lineage: str | None = None,
        changed_since: str | None = None,
        before: tuple[str, str] | None = None,
        exclude_states: Sequence[str] = (),
        query: str | None = None,
    ) -> list[SessionRecord]:
        records = self._ctx.session_repo.list(
            kind=kind,
            project_id=project_id,
            state=state,
            limit=limit,
            rinari_profile_id=rinari_profile_id,
            agent_id=agent_id,
            exclude_agents=exclude_agents,
            exclude_lineage=exclude_lineage,
            changed_since=changed_since,
            before=before,
            exclude_states=exclude_states,
            query=query,
        )
        # Older Windows transports decoded UTF-8 titles with the ANSI locale.
        # Repair only the known generated title; never guess at user-authored text.
        default_title = "Nueva conversación"
        broken_titles = {
            default_title.encode("utf-8").decode(codec) for codec in ("cp1252", "latin-1")
        }
        for record in records:
            if record.title in broken_titles:
                record.title = default_title
                self._ctx.session_repo.update(record)
        return records

    def show(self, ref: str) -> SessionRecord:
        return self._resolve(ref)

    def close(self, ref: str) -> SessionRecord:
        """Mark a session closed: hidden from default lists, restorable.

        Idempotent: closing a closed session returns it unchanged.
        `resume` re-activates a closed session (existing behavior).
        """
        return self._leave(ref, SESSION_STATE_CLOSED, "closing", EVENT_SESSION_CLOSED)

    def stop(self, ref: str) -> SessionRecord:
        """Mark a session stopped: its folder goes on with another, and this one
        with `rinari resume <id>`. One already closed or archived stays so."""
        return self._leave(ref, SESSION_STATE_STOPPED, "marking it stopped")

    def interrupt(self, ref: str) -> SessionRecord:
        """Mark a session as a turn that was cut leaves it. Otherwise, like `stop`."""
        return self._leave(ref, SESSION_STATE_INTERRUPTED, "marking it interrupted")

    def _leave(self, ref: str, state: str, doing: str, event: str | None = None) -> SessionRecord:
        """Put a session that is at rest in that state. Idempotent."""
        record = self._resolve(ref)
        _keep_presence(record)
        with self.at_rest(record, doing):
            put_away = record.state in (SESSION_STATE_CLOSED, SESSION_STATE_ARCHIVED)
            if record.state == state or (put_away and event is None):
                return record
            now = self._now()
            record.state, record.updated_at, record.last_active_at = state, now, now
            with self._ctx.db.transaction():
                self._ctx.session_repo.update_fields(
                    record.id, state=state, updated_at=now, last_active_at=now
                )
                if event is not None:
                    self._append_event(record.id, event, {})
        return record

    @contextmanager
    def at_rest(self, record: SessionRecord, doing: str) -> Iterator[None]:
        """Refused while a turn runs in it, here or in another process, for every
        client; and none starts meanwhile."""
        with ExitStack() as held:
            try:
                held.enter_context(SessionTurnLock(self._lock_path(record.id), record.id))
            except ConflictError:
                raise TurnRunningError(record.id, doing) from None
            yield

    def turn_running(self, session_id: str) -> bool:
        """Whether some process runs a turn in it right now."""
        return is_held(self._lock_path(session_id), session_id)

    def _lock_path(self, session_id: str) -> Path:
        return lock_path(self._ctx.layout.dir("sessions"), session_id)

    def name_from_first_message(
        self, ref: str, message: str, *, title_factory=None, had_messages: bool | None = None
    ) -> SessionRecord:
        """Give an untouched session a title that summarizes the user's intent.

        The first message names the session. When the model gives no usable
        title, the trimmed message stands in as a *provisional* title and the
        next turns retry from that same first message, up to
        `TITLE_ATTEMPTS` failures in all; a manual rename always wins. Every
        failure leaves a `SessionTitleFailed` event with its reason (never the
        content), so a bad title can be diagnosed afterwards.

        `had_messages` is whether the session had messages before this turn,
        read by a caller that names it beside the turn (V2-4): by then the
        turn has already stored this message.
        """
        record = self._resolve(ref)
        renames = [
            e for e in self._ctx.event_repo.list(record.id) if e.type == EVENT_SESSION_RENAMED
        ]
        if not renames:
            # A CHAT promoted to PROJECT keeps its `chat in …` default: both
            # kinds' defaults are still "untouched".
            cwd = Path(record.current_cwd)
            defaults = {
                "Nueva conversación",
                "New conversation",
                "New chat",
                "",
                self._default_title(cwd, SESSION_KIND_CHAT),
                self._default_title(cwd, SESSION_KIND_PROJECT),
            }
            if record.title not in defaults:
                return record
            earlier = (
                had_messages
                if had_messages is not None
                else bool(self._ctx.message_repo.list(record.id))
            )
            if earlier:
                # Earlier messages had no topic ("Hola"): name it from this one.
                deferred = sum(
                    1
                    for e in self._ctx.event_repo.list(record.id)
                    if e.type == EVENT_SESSION_TITLE_DEFERRED
                )
                if not deferred:
                    return record
            source_text = message
        else:
            last = renames[-1].payload or {}
            if last.get("source") != TITLE_SOURCE_FALLBACK or record.title != last.get("title"):
                return record
            failures = sum(
                1
                for e in self._ctx.event_repo.list(record.id)
                if e.type == EVENT_SESSION_TITLE_FAILED
            )
            if failures >= TITLE_ATTEMPTS or title_factory is None:
                return record
            first = next(
                (m for m in self._ctx.message_repo.list(record.id) if m.role == "user"), None
            )
            source_text = (first.display_content or first.content or "") if first else message
            # A first message without a topic ("Holi") retried forever from
            # itself (#61e): the retry also reads the latest request.
            if message.strip() and " ".join(message.split()) != " ".join(source_text.split()):
                source_text = f"{source_text}\n\n{message}"
        clean = provisional_title(source_text)
        if not clean:
            return record
        title, source, failure = clean, TITLE_SOURCE_FALLBACK, None
        if title_factory is None:
            failure = "unavailable"
        else:
            try:
                generated = _ask_title(title_factory, source_text)
                generated = (
                    generated.strip().strip('"').strip() if isinstance(generated, str) else ""
                )
                if generated.upper().rstrip(".") == TITLE_NO_TOPIC and not renames:
                    deferrals = sum(
                        1
                        for e in self._ctx.event_repo.list(record.id)
                        if e.type == EVENT_SESSION_TITLE_DEFERRED
                    )
                    if deferrals < TITLE_ATTEMPTS:
                        # A greeting is not a topic: "Hola" made a poor title
                        # for most sessions. Keep the default until one comes.
                        with self._ctx.db.transaction():
                            self._append_event(record.id, EVENT_SESSION_TITLE_DEFERRED, {})
                        return self._resolve(ref)
                    failure = "empty"
                elif not generated:
                    failure = "empty"
                elif len(generated) > 160 or "\n" in generated:
                    failure = "invalid"
                else:
                    title, source = generated, TITLE_SOURCE_GENERATED
            except Exception as exc:
                # Naming is optional metadata; provider failure must not lose the turn.
                failure = getattr(exc, "title_failure", None) or f"error:{type(exc).__name__}"
                logger.warning(
                    "Session title generation failed (%s)%s", failure, _title_failure_detail(exc)
                )
        latest = self._resolve(ref)
        current = [
            e for e in self._ctx.event_repo.list(record.id) if e.type == EVENT_SESSION_RENAMED
        ]
        if latest.title != record.title or len(current) != len(renames):
            return latest
        if failure is not None:
            with self._ctx.db.transaction():
                self._append_event(record.id, EVENT_SESSION_TITLE_FAILED, {"reason": failure})
            if renames:
                return latest
        return self.rename(ref, title, source=source)

    def rename(self, ref: str, title: str, *, source: str = TITLE_SOURCE_MANUAL) -> SessionRecord:
        record = self._resolve(ref)
        clean = (title or "").strip()
        if not clean:
            raise InvalidUsageError("Session title must not be empty.")
        if len(clean) > 160:
            raise InvalidUsageError("Session title must be at most 160 characters.")
        previous = record.title
        record.title = clean
        record.updated_at = self._now()
        with self._ctx.db.transaction():
            self._ctx.session_repo.update(record)
            self._append_event(record.id, EVENT_SESSION_RENAMED, {"title": clean, "source": source})
        if self.on_renamed is not None:
            try:
                # previous_title lets a client animate old -> new without
                # looking up a list it may have already refreshed.
                self.on_renamed(
                    {
                        "session_id": record.id,
                        "title": clean,
                        "previous_title": previous,
                        "source": source,
                    }
                )
            except Exception:
                logger.exception("session rename observer failed")
        return record

    def set_pinned(self, ref: str, pinned: bool) -> SessionRecord:
        """Pin or unpin a conversation. Organizational only: it neither
        reorders activity (`last_active_at`) nor touches the session state,
        and archiving keeps the pin for when the session is restored."""
        record = self._resolve(ref)
        if (record.pinned_at is not None) == pinned:
            return record
        pinned_at = self._now() if pinned else None
        with self._ctx.db.transaction():
            self._ctx.session_repo.set_pinned_at(record.id, pinned_at)
            self._append_event(
                record.id, EVENT_SESSION_PINNED if pinned else EVENT_SESSION_UNPINNED, {}
            )
        record.pinned_at = pinned_at
        return record

    def archive(self, ref: str) -> SessionRecord:
        return self._leave(ref, SESSION_STATE_ARCHIVED, "archiving", EVENT_SESSION_ARCHIVED)

    def restore(self, ref: str) -> SessionRecord:
        record = self._resolve(ref)
        if record.state == SESSION_STATE_ACTIVE:
            return record
        record.state = SESSION_STATE_ACTIVE
        now = self._now()
        record.updated_at = now
        record.last_active_at = now
        with self._ctx.db.transaction():
            self._ctx.session_repo.update(record)
            self._append_event(record.id, EVENT_SESSION_RESTORED, {})
        return record

    def delete(
        self,
        ref: str,
        *,
        cascade: bool = False,
        delete_files: bool = False,
        release: Callable[[], int] | None = None,
        seconds: float | None = None,
    ) -> dict[str, Any]:
        """Delete a conversation and all that is only its own (irreversible).

        The one deletion, for the terminal and for the protocol: messages,
        events, changes, list, goal and grants, what memory took from it, its
        pins and baseline, its lock and its state file, with what its subagents
        left. Refused for Presencia's conversation and while a turn runs in it,
        here or in another process.

        Tasks belong to the project and stay. So do its checkpoints and its
        artifacts, addressable by id, unless `cascade`, with the files it made
        that have no row (`SessionFiles`: what it downloaded). A chat folder with
        something in it stays unless `delete_files`, which `cascade` never implies.
        A file that cannot be removed now never stops the deletion: it goes
        later, and the result says how many.

        `release` lets go of what a running Engine holds for it in memory (its
        queue, browser, processes…) and returns how many messages were queued.
        Called once nothing refuses the deletion, before any file is removed.
        `seconds`: how long the files may take while the caller waits.
        """
        from rinari.artifacts.store import DESCRIBED_IN, RETENTION_SESSION
        from rinari.checkpoints.service import CheckpointService
        from rinari.context.session_state import discard
        from rinari.memory import MemoryService

        record = self._resolve(ref)
        _keep_presence(record)
        db, checkpoints, files = self._ctx.db, CheckpointService(self._ctx), self.files
        # Its own id, and the ones its subagents work by (`agent_session`).
        ids = (record.id, f"{record.id}-*")
        with self.at_rest(record, "deleting"):
            dropped = release() if release is not None else 0
            # Before the rows: cut in between, losing it costs one cache miss.
            discard(self._ctx.layout, record.id)
            checkpoint_ids = checkpoints.ids_for_session(record.id)
            leaving = files.leaving(record, cascade=cascade, delete_files=delete_files)
            whose = "(session_ref = ? OR session_ref GLOB ?)"
            described = tuple((table, "session_id") for table in DESCRIBED_IN)
            artifacts_removed = 0
            with db.transaction():
                if cascade:
                    for checkpoint_id in checkpoint_ids:
                        checkpoints.remove(checkpoint_id)
                    artifacts_removed = db.execute(
                        f"DELETE FROM artifacts WHERE {whose} AND retention = ?",
                        (*ids, RETENTION_SESSION),
                    ).rowcount
                files.write_down(record.id, leaving)
                memory = MemoryService(self._ctx).delete_conversation(record.id)
                for table, column in (_OWN_ROWS + described) if cascade else _OWN_ROWS:
                    db.execute(f"DELETE FROM {table} WHERE {column} = ? OR {column} GLOB ?", ids)
                hand_on_copies(db, record.id)
                # The rest goes with this row (ON DELETE CASCADE).
                db.execute("DELETE FROM sessions WHERE id = ?", (record.id,))
        # After the rows: no turn can start in a session that is gone. A lock
        # taken again meanwhile is left for the engine-start sweep.
        discard_lock(self._lock_path(record.id), record.id)
        gone = files.remove(record.id, leaving, seconds=seconds)
        return {
            "id": record.id,
            "cascade": {
                "queue_dropped": dropped,
                "checkpoints_removed": len(checkpoint_ids) if cascade else 0,
                "checkpoints_kept": 0 if cascade else len(checkpoint_ids),
                "artifacts_removed": artifacts_removed,
                "artifacts_kept": len(db.query(f"SELECT id FROM artifacts WHERE {whose}", ids)),
            },
            "files": {
                "removed": gone.removed,
                "pending": gone.left,
                "kept": list(leaving.kept),
            },
            "memory": memory,
        }

    @cached_property
    def files(self) -> SessionFiles:
        """What the deleted ones leave on disk."""
        from rinari.application.session_files import SessionFiles

        return SessionFiles(self._ctx)

    def sweep_turn_locks(self) -> int:
        """Discard the free turn-lock files of sessions that no longer exist."""
        from rinari.sessions.turn_lock import sweep_orphan_locks

        def live() -> set[str]:
            return {str(row["id"]) for row in self._ctx.db.query("SELECT id FROM sessions")}

        return sweep_orphan_locks(self._ctx.layout.dir("sessions"), live)

    def latest_for_root(self, root: str | Path) -> SessionRecord | None:
        """Latest active session bound to a project root (or None)."""
        canonical = str(Path(root).expanduser().resolve())
        return next(self._newest(project_root=canonical), None)

    def _newest(self, **wanted: Any) -> Iterator[SessionRecord]:
        """The active conversations that are so, the latest first: all of them, however
        old, read as they are asked for."""
        page: list[SessionRecord] = []
        while page := self._ctx.session_repo.list(
            state=SESSION_STATE_ACTIVE,
            limit=50,
            before=(page[-1].last_active_at, page[-1].id) if page else None,
            **wanted,
        ):
            yield from page

    def touch(self, ref: str) -> SessionRecord:
        """Refresh activity timestamps (e.g. the root was opened again)."""
        record = self._resolve(ref)
        now = self._now()
        record.updated_at = now
        record.last_active_at = now
        # Only the timestamps: a turn starts with this, while the owner may be
        # changing the session from another request.
        self._ctx.session_repo.update_fields(record.id, updated_at=now, last_active_at=now)
        return record

    def set_mode(self, ref: str, mode: str) -> SessionRecord:
        """Switch PLAN/BUILD/REVIEW. Same session, task graph and context kept."""
        record = self._resolve(ref)
        normalized = (mode or "").strip().lower()
        if normalized not in SESSION_MODES:
            raise InvalidUsageError(
                f"Unknown session mode: {mode!r}. Valid modes: plan, build, review."
            )
        if record.mode != normalized:
            record.mode = normalized
            record.updated_at = self._now()
            self._ctx.session_repo.update(record)
        return record

    def set_permission(self, ref: str, profile: str) -> SessionRecord:
        record = self._resolve(ref)
        normalized = chosen_profile(profile)
        if record.permission_profile != normalized:
            record.permission_profile = normalized
            record.updated_at = self._now()
            self._ctx.session_repo.update(record)
        return record

    def set_soul(self, ref: str, soul_id: str) -> SessionRecord:
        """Pin a session-scope Soul override. Unknown ids fail (NotFoundError)
        before anything is written; the SoulStore stays the validator."""
        from rinari.soul.store import SoulStore

        record = self._resolve(ref)
        SoulStore(self._ctx.home).get(soul_id)
        if record.soul_id != soul_id:
            record.soul_id = soul_id
            record.updated_at = self._now()
            self._ctx.session_repo.update(record)
        return record

    def clear_soul(self, ref: str) -> SessionRecord:
        """Drop the session override; the global Soul 3.0 chain applies again."""
        record = self._resolve(ref)
        if record.soul_id is not None:
            record.soul_id = None
            record.updated_at = self._now()
            self._ctx.session_repo.update(record)
        return record

    def set_model(self, ref: str, model_ref: str, provider_ref: str | None = None) -> SessionRecord:
        """Persist the provider/model used by subsequent turns of one session."""
        record = self._resolve(ref)
        model = self._ctx.model_repo.get(model_ref)
        if model is None:
            raise NotFoundError(f"Model not found: {model_ref}")
        provider = self._providers.get(provider_ref or model.provider_id)
        if model.provider_id != provider.id:
            raise InvalidUsageError(
                f"Model {model_ref!r} does not belong to provider {provider.alias!r}."
            )
        if record.provider_id != provider.id or record.model_id != model.id:
            record.provider_id = provider.id
            record.model_id = model.id
            record.updated_at = self._now()
            self._ctx.session_repo.update(record)
        return record

    def _resolve(self, ref: str) -> SessionRecord:
        record = self._ctx.session_repo.get(ref)
        if record is not None:
            return record
        prefixes = self._ctx.session_repo.list(limit=6, id_prefix=ref)
        if len(prefixes) == 1:
            return prefixes[0]
        if len(prefixes) > 1:
            known = ", ".join(s.id for s in prefixes[:5])
            raise InvalidUsageError(
                f"Ambiguous session reference {ref!r}", hint=f"Matches: {known}"
            )
        raise NotFoundError(f"Session not found: {ref}", hint="Use `rinari session list`.")

    # -- helpers -----------------------------------------------------------------

    def _reconciler(self) -> ResumeReconciler:
        return ResumeReconciler(self._ctx, self._projects, self._trust)

    def _append_event(self, session_id: str, event_type: str, payload: dict) -> None:
        self._ctx.event_repo.insert(
            SessionEventRecord(
                id=self._ctx.ids.new("evt"),
                session_id=session_id,
                seq=self._ctx.event_repo.next_seq(session_id),
                type=event_type,
                payload=payload,
                created_at=self._now(),
            )
        )

    @staticmethod
    def _default_title(cwd: Path, kind: str) -> str:
        name = cwd.name or "root"
        return f"{kind.lower()} in {name}"


def inherit_agency(ctx: Any, parent: Any, child: Any) -> None:
    """Rinari Agency: a fork or a child of an agent's conversation works for
    the same agent (and team), with its card, its connectors, its memory and
    its budget; never as Rinari's general assistant."""
    agent_id = getattr(parent, "agent_id", None)
    if not agent_id:
        return
    ctx.agency_repo.set_session_agent(child.id, agent_id)
    child.agent_id = agent_id
    team_id = getattr(parent, "team_id", None)
    if team_id and getattr(ctx, "team_repo", None) is not None:
        ctx.team_repo.set_session_team(child.id, team_id)
        child.team_id = team_id
