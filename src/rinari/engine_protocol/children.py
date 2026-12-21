"""Child sessions: what a mother conversation opens for a separate piece of work.

Plan: docs/planes/plan-sesiones-hijas.md, section 5 (Rinari-Agent).

- `session.start` opens a child when the owner asked; an accepted offer, a
  note or a plan step open one through `create` too.
- The child inherits the mother's permission profile and the approvals she
  had «in this session» when it is born, never more.
- In a git project a child works in its own worktree by default.
- When a child finishes a turn the owner did not drive, the mother gets a
  report; if Rinari opened the child and the mother is free, the mother runs
  one short turn with the new reports.
- Merging a child's branch is the owner's decision (`integrate`), never the
  model's.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from pathlib import Path
from typing import Any

from rinari.children import ACTIVE_LIMIT, DEPTH_LIMIT, ChildRecord, ChildStore
from rinari.children.store import OPENED_BY_RINARI, SUMMARY_CHARS
from rinari.engine_protocol import errors
from rinari.engine_protocol.errors import EngineProtocolError
from rinari.engine_protocol.messages import event
from rinari.shared.errors import ConflictError, InvalidUsageError, NotFoundError

logger = logging.getLogger(__name__)

LINEAGE_KIND = {"start": "delegated", "offer": "offer", "note": "note", "plan_step": "plan_step"}
CONTEXTS = ("brief", "fork")
ISOLATIONS = ("auto", "worktree", "same")
# How a turn of a child came to be: these report to the mother.
REPORTING_SOURCES = ("child_brief", "parent_message")
PARENT_PREFIX = (
    "[A message from the conversation that opened you (your mother, Rinari on the "
    "user's behalf), not typed by the user. Take it into account in this task.]\n\n"
)
REPORT_TEXT_CHARS = 4000
# A turn the owner wrote in a child reaches its mother once the child has been
# quiet this long: a quick back-and-forth in the child does not wake her each time.
OWNER_QUIET_S = 30.0


def isolation_key(root: Path) -> str:
    return f"children.isolation.{Path(root).resolve().as_posix()}"


def _git(root: Path, *args: str, timeout: float = 15) -> tuple[int, str]:
    """A bounded git probe that cannot hang the request thread (see `_run_git`)."""
    from rinari.agents.worktree_manager import _run_git

    code, out, err = _run_git(root, list(args), timeout=timeout)
    return code, (out if code == 0 else err).strip()


def _refused(message: str, reason: str, **data: Any) -> ConflictError:
    """A child that cannot open, with why as data: the app says it in the
    owner's language (`details.reason`), the model reads the message."""
    error = ConflictError(message)
    error.details = {"reason": reason, **data}  # type: ignore[attr-defined]
    return error


class ChildSessions:
    owner_quiet_s = OWNER_QUIET_S

    def __init__(self, turns: Any) -> None:
        self._turns = turns
        self._services = turns._services
        self._lock = threading.RLock()
        # Reports steered into a mother's running turn and not read yet (#100).
        self._steer_lock = threading.Lock()
        self._in_flight: dict[str, set[str]] = {}

    @property
    def store(self) -> ChildStore:
        return ChildStore(self._services.ctx.db)

    # -- creating ----------------------------------------------------------------

    def create(
        self,
        parent_session_id: str,
        *,
        title: str,
        prompt: str,
        origin: str,
        context: str = "brief",
        isolation: str = "auto",
        done_when: str = "",
        external_content: bool = False,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        """Open a child of `parent_session_id` and start its brief.

        `reasoning_effort` is the mother's turn's: the child thinks as hard
        as the turn that opened it, with the mother's model."""
        title = " ".join(str(title or "").split())[:80]
        prompt = str(prompt or "").strip()
        if len(title) < 3 or len(prompt) < 10:
            raise InvalidUsageError("A child needs a title and a self-contained task.")
        if context not in CONTEXTS:
            raise InvalidUsageError(f"context must be one of {', '.join(CONTEXTS)}.")
        if isolation not in ISOLATIONS:
            raise InvalidUsageError(f"isolation must be one of {', '.join(ISOLATIONS)}.")
        sessions = self._services.sessions
        repo = self._services.ctx.session_repo
        with self._lock:
            parent = sessions.show(parent_session_id)
            store = self.store
            if store.depth(parent.id) + 1 > DEPTH_LIMIT:
                raise _refused(
                    "This conversation is already a child of a child: leave a note instead.",
                    "child_depth",
                )
            working = store.working(parent.id)
            if len(working) >= ACTIVE_LIMIT:
                raise _refused(
                    f"{ACTIVE_LIMIT} child sessions are already working: "
                    "wait for one or leave a note.",
                    "child_limit",
                    limit=ACTIVE_LIMIT,
                )
            project = self._services.projects.get(parent.project_id) if parent.project_id else None
            if project is not None and project.archived:
                raise _refused("Restore the project before opening a child.", "project_archived")
            root = Path(project.canonical_root) if project is not None else None
            if context == "fork":
                record = sessions.fork(parent.id, title=title, child=True).session
            else:
                cwd = root if root is not None else Path(parent.current_cwd)
                record = sessions.new(
                    cwd=cwd,
                    title=title,
                    forced_chat=project is None,
                    mode=parent.mode if parent.mode in ("plan", "build", "review") else "build",
                    permission_profile=parent.permission_profile,
                    rinari_profile_id=None if project is not None else parent.rinari_profile_id,
                )
                if root is not None and record.kind != "PROJECT":
                    record = sessions.promote(record.id, root)
                from rinari.application.session_service import inherit_agency

                # An agent's child works for the same agent and team.
                inherit_agency(self._services.ctx, parent, record)
                if parent.model_id and (record.provider_id, record.model_id) != (
                    parent.provider_id,
                    parent.model_id,
                ):
                    # A new session takes the global selection: the child keeps
                    # the model its mother uses.
                    record = sessions.show(record.id)
                    record.provider_id, record.model_id = parent.provider_id, parent.model_id
                    repo.update(record)
            worktree, same_folder_reason = self._worktree_for(root, isolation, title, working)
            if worktree is not None:
                record = sessions.show(record.id)
                record.current_cwd = str(worktree["path"])
                repo.update(record)
            if record.project_root_snapshot == parent.project_root_snapshot:
                # What her mother edited in that project is not the owner's
                # work from before: she goes on from her mother's baseline.
                self._services.ctx.worktree_repo.copy(parent.id, record.id)
            self._inherit_grants(parent.id, record.id, root, worktree)
            brief = {"title": title, "request": prompt, "origin": origin}
            if done_when:
                brief["done_when"] = done_when
            repo.set_lineage(record.id, parent.id, LINEAGE_KIND[origin], brief)
            child = store.insert(
                ChildRecord(
                    child_session_id=record.id,
                    parent_session_id=parent.id,
                    origin=origin,
                    context=context,
                    worktree_path=str(worktree["path"]) if worktree else None,
                    branch=worktree["branch"] if worktree else None,
                    base_commit=worktree["base"] if worktree else None,
                    external_content=external_content,
                    same_folder_reason=same_folder_reason,
                )
            )
        message = self._brief_message(parent, prompt, done_when, worktree)
        turn = self._turns.start_turn(
            record.id,
            message,
            reasoning_effort=reasoning_effort,
            display_message=prompt,
            origin={
                "kind": "user",
                "source": "child_brief",
                "parent_session_id": parent.id,
                "child_origin": origin,
                **({"external_content": True} if external_content else {}),
            },
        )
        self._emit(child, title)
        return {
            **child.as_dict(),
            "title": title,
            "turn_id": turn.get("turn_id") if isinstance(turn, dict) else None,
            # Mothers polled their child with session.children and git (H-08).
            "note": (
                "The child is working. End your turn now unless you have other work: its "
                "report wakes you here. Do not poll it with session.children or git."
            ),
        }

    def _worktree_for(
        self, root: Path | None, isolation: str, title: str, working: list[ChildRecord]
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Its own worktree in a git project, unless asked otherwise (A-5).

        Returns the worktree, or why the child works in the project folder
        when it could have had one (shown on its card): `not_repo`,
        `project_prefers_same`, `git_timeout` or `worktree_failed`.
        """
        if root is None or isolation == "same":
            return None, None
        from rinari.agents.worktree_manager import (
            TIMED_OUT,
            WORKTREE_PARENT,
            WorktreeError,
            WorktreeManager,
        )

        code, inside = _git(root, "rev-parse", "--is-inside-work-tree")
        if code != 0 or inside != "true":
            if isolation == "worktree":
                raise ConflictError(
                    "Git did not answer in the project folder."
                    if code == TIMED_OUT
                    else "The project is not a git repository."
                )
            return None, "git_timeout" if code == TIMED_OUT else "not_repo"
        # The owner chose the same folder for this project; still never two
        # writers in it at once.
        if (
            isolation == "auto"
            and self._project_prefers_same(root)
            and not any(child.worktree_path is None for child in working)
        ):
            return None, "project_prefers_same"
        try:
            info = WorktreeManager(root).create(f"child-{title}", checked=True)
        except WorktreeError as exc:
            if isolation == "worktree":
                raise ConflictError(exc.message) from exc
            logger.warning("child worktree unavailable: %s", exc.message)
            return None, "git_timeout" if exc.code == "GIT_TIMEOUT" else "worktree_failed"
        self._exclude(root, f"{WORKTREE_PARENT}/")
        _code, base = _git(info.path, "rev-parse", "HEAD")
        return {"path": info.path, "branch": info.branch, "base": base or None}, None

    def _project_prefers_same(self, root: Path) -> bool:
        with contextlib.suppress(Exception):
            return self._services.ctx.config_repo.get(isolation_key(root)) == "same"
        return False

    def set_project_isolation(self, root: Path, isolation: str) -> None:
        """«Use the same folder in this project» from the child's card (A-5)."""
        from datetime import UTC, datetime

        from rinari.storage.records import ConfigValue

        if isolation not in ("same", "worktree"):
            raise InvalidUsageError("isolation must be same or worktree.")
        self._services.ctx.config_repo.set(
            ConfigValue(
                key=isolation_key(root),
                value=isolation,
                updated_at=datetime.now(UTC).isoformat(timespec="seconds"),
            )
        )

    @staticmethod
    def _exclude(root: Path, pattern: str) -> None:
        """Worktrees live inside the project: git must not list them as new files."""
        code, git_dir = _git(root, "rev-parse", "--git-common-dir")
        if code != 0 or not git_dir:
            return
        path = Path(git_dir)
        if not path.is_absolute():
            path = root / path
        exclude = path / "info" / "exclude"
        with contextlib.suppress(OSError):
            current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
            if pattern not in current.splitlines():
                exclude.parent.mkdir(parents=True, exist_ok=True)
                exclude.write_text(
                    current
                    + ("" if current.endswith("\n") or not current else "\n")
                    + pattern
                    + "\n",
                    encoding="utf-8",
                )

    def _inherit_grants(
        self, parent_id: str, child_id: str, root: Path | None, worktree: dict | None
    ) -> None:
        """The mother's «in this session» approvals as they are now (A-2)."""
        db = self._services.ctx.db
        rows = db.query(
            "SELECT capability, rule_id, target, project_id, granted_at "
            "FROM session_approval_grants WHERE session_id = ? AND capability != 'session.message'",
            (parent_id,),
        )
        for row in rows:
            target = row["target"]
            if worktree is not None and root is not None and target:
                # A folder of the mother is the same folder in the worktree.
                with contextlib.suppress(ValueError, OSError):
                    relative = Path(target).resolve().relative_to(root.resolve())
                    target = str(Path(worktree["path"]) / relative)
            db.execute(
                "INSERT INTO session_approval_grants "
                "(session_id, capability, rule_id, target, project_id, granted_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    child_id,
                    row["capability"],
                    row["rule_id"],
                    target,
                    row["project_id"],
                    row["granted_at"],
                ),
            )
        # A cached grant list of the child would miss these.
        self._turns.grants.forget(child_id)

    @staticmethod
    def _brief_message(parent: Any, prompt: str, done_when: str, worktree: dict | None) -> str:
        parts = [
            f"[A task from the conversation «{parent.title or parent.id}», which opened this "
            "one for it. It is the user's request, delegated.]",
            "",
            prompt,
        ]
        if done_when:
            parts += ["", f"Done when: {done_when}"]
        if worktree is not None:
            parts += [
                "",
                f"You work in your own git worktree at {worktree['path']} on branch "
                f"{worktree['branch']}, made from the last commit: uncommitted changes of the "
                "main folder are not here. Work and run commands only inside it. Do not merge "
                "the branch: the user decides that.",
            ]
        parts += [
            "",
            "When you finish, end with a short report: what you did, what changed, how you "
            "checked it and what is left.",
        ]
        return "\n".join(parts)

    # -- the mother's tools --------------------------------------------------------

    def call(self, turn: Any, tool: str, args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        """Host of session.start / session.children / session.message for one turn."""
        parent_id = turn.session_id
        if tool == "session.start":
            turn_state = getattr(ctx, "turn_state", None)
            return self.create(
                parent_id,
                title=str(args.get("title") or ""),
                prompt=str(args.get("prompt") or ""),
                origin="start",
                context=str(args.get("context") or "brief"),
                isolation=str(args.get("isolation") or "auto"),
                done_when=str(args.get("done_when") or "").strip()[:500],
                external_content=bool(getattr(turn_state, "external_content", False)),
                reasoning_effort=getattr(turn, "reasoning_effort", None),
            )
        if tool == "session.offer":
            return self.offer(turn, args, ctx)
        if tool == "session.children":
            return {"children": self.list(parent_id)}
        if tool == "session.message":
            return self.message(
                parent_id,
                str(args.get("child_session_id") or ""),
                str(args.get("message") or ""),
                reasoning_effort=getattr(turn, "reasoning_effort", None),
            )
        raise InvalidUsageError(f"Unknown child tool: {tool}")

    def offer(self, turn: Any, args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        """«New session or here?» for a request of the owner (A-6). Waits for the answer."""
        title = " ".join(str(args.get("title") or "").split())[:80]
        prompt = str(args.get("prompt") or "").strip()
        if len(title) < 3 or len(prompt) < 10:
            raise InvalidUsageError("An offer needs a title and a self-contained task.")
        context = str(args.get("context") or "brief")
        isolation = str(args.get("isolation") or "auto")
        done_when = str(args.get("done_when") or "").strip()[:500]
        answer = self._turns.questions.ask(
            turn,
            self._turns._activity_cb(turn),
            {
                "questions": [
                    {
                        "id": "offer",
                        "title": title,
                        "options": [{"label": "new_session"}, {"label": "here"}],
                    }
                ],
                "_host_offer": {
                    "title": title,
                    "prompt": prompt,
                    "reason": str(args.get("reason") or "").strip()[:300],
                    "context": context,
                    "isolation": isolation,
                    "done_when": done_when,
                },
            },
            getattr(ctx, "cancellation", None),
            getattr(ctx, "deadline_at", None),
        )
        choice = (
            (answer.get("answers") or {}).get("offer")
            if answer.get("status") == "answered"
            else None
        )
        if choice == "new_session":
            turn_state = getattr(ctx, "turn_state", None)
            child = self.create(
                turn.session_id,
                title=title,
                prompt=prompt,
                origin="offer",
                context=context,
                isolation=isolation,
                done_when=done_when,
                external_content=bool(getattr(turn_state, "external_content", False)),
                reasoning_effort=getattr(turn, "reasoning_effort", None),
            )
            return {"decision": "new_session", **child}
        if choice == "here":
            return {
                "decision": "here",
                "note": "The user wants it here: do it in this conversation.",
            }
        return {"decision": "none", "note": "The user did not answer: do not open a session."}

    def list(self, parent_session_id: str) -> list[dict[str, Any]]:
        out = []
        for child in self.store.of(parent_session_id):
            with contextlib.suppress(Exception):
                record = self._services.sessions.show(child.child_session_id)
                out.append(
                    {**child.as_dict(), "title": record.title, "busy": self._busy(record.id)}
                )
        return out

    def message(
        self,
        parent_session_id: str,
        child_session_id: str,
        text: str,
        *,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        """The mother writes to one of her own children, never to anyone else (A-4).

        The turn it starts thinks as hard as the mother's (round 0.4.5): its brief
        did, and the next message fell back to the model's default."""
        child = self.store.get(child_session_id)
        if child is None or child.parent_session_id != parent_session_id:
            raise NotFoundError("That is not a child session of this conversation.")
        text = text.strip()
        if not text:
            raise InvalidUsageError("The message is empty.")
        record = self._services.sessions.show(child_session_id)
        if self._busy(child_session_id):
            # If the child's turn is just ending, the message waits for its next
            # turn still as the mother's, so that turn reports back at once (#100).
            result = self._turns.steer(
                child_session_id,
                text,
                prefix=PARENT_PREFIX,
                source="parent",
                # Whose message it is, kept with it: the child's chat shows it as
                # the mother's, never as the owner's.
                origin_extra={"parent_session_id": parent_session_id},
                queued_origin={
                    "kind": "user",
                    "source": "parent_message",
                    "parent_session_id": parent_session_id,
                },
            )
            delivery = result.get("delivery", "steer")
        else:
            self._turns.start_turn(
                child_session_id,
                PARENT_PREFIX + text,
                reasoning_effort=reasoning_effort,
                display_message=text,
                origin={
                    "kind": "user",
                    "source": "parent_message",
                    "parent_session_id": parent_session_id,
                },
            )
            delivery = "turn"
        updated = self.store.set_state(child_session_id, "working")
        if updated is not None:
            self._emit(updated, record.title)
        return {"child_session_id": child_session_id, "delivery": delivery}

    # -- after a turn ----------------------------------------------------------------

    def before_turn(self, turn: Any) -> None:
        """A child the owner writes in shows as working on its mother's card too."""
        try:
            child = self.store.get(turn.session_id)
            if child is None or child.state == "working":
                return
            updated = self.store.set_state(child.child_session_id, "working")
            if updated is not None:
                self._emit(updated, self._services.sessions.show(child.child_session_id).title)
        except Exception:
            logger.exception("child session state failed")

    def report_turn(self, turn: Any) -> None:
        """Save a child's report as soon as its turn ends, before a queued or goal
        turn starts and marks it working again (#100)."""
        try:
            turn.child_report = self._report(turn)
        except Exception:
            turn.child_report = None
            logger.exception("child session report failed")

    def after_turn(self, turn: Any) -> None:
        """Report a child's turn to its mother, and let a free mother go on."""
        try:
            reported = turn.child_report if hasattr(turn, "child_report") else self._report(turn)
            if reported is not None and self._busy(turn.session_id):
                # The child goes on with another turn: one notice, when it ends.
                reported = None
            if reported is not None:
                parent_id, by_owner = reported
                if by_owner:
                    self._wake_when_quiet(parent_id, turn.session_id, turn.turn_id)
                else:
                    self.wake(parent_id)
            # Reports steered into her turn and not read go with the next wake.
            with self._steer_lock:
                self._in_flight.pop(turn.session_id, None)
            # A mother whose own turn ended may have reports waiting; not after
            # the owner pressed Stop.
            if (turn.terminal_event or "") != "turn.cancelled":
                self.wake(turn.session_id)
        except Exception:
            logger.exception("child session report failed")

    def _wake_when_quiet(self, parent_id: str, child_id: str, turn_id: str) -> None:
        """The owner's turn in a child reaches a free mother once the child stays quiet."""

        def check() -> None:
            try:
                child = self.store.get(child_id)
                if child is None or child.reported or self._busy(child_id):
                    return
                if (child.report or {}).get("turn_id") != turn_id:
                    return  # a later turn will schedule its own
                self.wake(parent_id, include_owner=True)
            except Exception:
                logger.exception("child session report failed")

        timer = threading.Timer(self.owner_quiet_s, check)
        timer.daemon = True
        timer.start()

    def _report(self, turn: Any) -> tuple[str, bool] | None:
        """The child's report to its mother; returns the mother's id and whether
        the owner wrote the turn."""
        from rinari.runtime.agent import APPROVAL_STOP

        store = self.store
        child = store.get(turn.session_id)
        if child is None:
            return None
        origin = turn.origin or {}
        # A turn the owner wrote in the child reports too; the mother is woken
        # only once the child stays quiet (_wake_when_quiet).
        by_owner = origin.get("source") not in REPORTING_SOURCES
        terminal = (turn.terminal_event or "turn.completed").removeprefix("turn.")
        result = getattr(turn, "goal_result", None)
        # One that stopped (a loop, a limit) did not finish; one paused on an
        # approval nobody answered waits for the owner.
        state = {"failed": "failed", "cancelled": "cancelled", "stopped": "cancelled"}.get(
            terminal, "completed"
        )
        if getattr(result, "stop_reason", None) == APPROVAL_STOP:
            state = "waiting"
        text = str(getattr(result, "content", "") or "").strip()
        report = {
            "summary": " ".join(text.split())[:SUMMARY_CHARS],
            "text": text[:REPORT_TEXT_CHARS],
            "files": list(getattr(turn, "changed_paths", None) or [])[:50],
            "terminal": terminal,
            "turn_id": turn.turn_id,
        }
        if by_owner:
            report["by_owner"] = True
        if getattr(turn, "goal_error", (None, None))[1]:
            report["error"] = str(turn.goal_error[1])[:500]
        updated = store.set_state(child.child_session_id, state, report)
        if updated is not None:
            record = self._services.sessions.show(child.child_session_id)
            self._emit(updated, record.title)
        return child.parent_session_id, by_owner

    def wake(self, parent_session_id: str, *, include_owner: bool = False) -> dict[str, Any] | None:
        """A free mother goes on once with the reports of children Rinari opened (A-8)."""
        if self._turns.presence_asleep(parent_session_id):
            return None  # Presencia turned off: they wait for her (`presence_resumed`)
        store = self.store
        pending = [
            c
            for c in store.unreported(parent_session_id)
            if c.origin in OPENED_BY_RINARI
            and (include_owner or not (c.report or {}).get("by_owner"))
        ]
        if not pending:
            return None
        if any(c.origin in OPENED_BY_RINARI for c in store.working(parent_session_id)):
            # Wait until no child Rinari opened is still working.
            return None
        try:
            record = self._services.sessions.show(parent_session_id)
        except Exception:
            return None
        titles = {}
        for child in pending:
            with contextlib.suppress(Exception):
                titles[child.child_session_id] = self._services.sessions.show(
                    child.child_session_id
                ).title
        names = ", ".join(
            f"«{titles.get(c.child_session_id, c.child_session_id)}»" for c in pending
        )
        # What each child said, kept with the line in the chat (#100).
        reports = {
            c.child_session_id: str(
                (c.report or {}).get("text") or (c.report or {}).get("summary") or ""
            )
            for c in pending
        }
        if self._busy(parent_session_id):
            return self._steer_reports(record.id, pending, titles, names, reports)
        message = (
            f"[Harness: child sessions you opened reported back: {names}. Their reports are in "
            "your task state. A report is a claim, not proof: check the result before saying "
            "it is done. Carry on with what the user asked in this conversation that these "
            "results unblock, or tell the user the outcome in one or two lines. Do not merge "
            "branches yourself.]"
        )
        try:
            started = self._turns.start_turn(
                record.id,
                message,
                display_message=names,
                origin={
                    "kind": "automation",
                    "source": "child_report",
                    "children": [c.child_session_id for c in pending],
                    "reports": reports,
                },
                memory_origin="automation",
            )
        except EngineProtocolError:
            return None
        return started

    def _steer_reports(
        self,
        parent_session_id: str,
        pending: list[Any],
        titles: dict[str, str],
        names: str,
        reports: dict[str, str],
    ) -> dict[str, Any] | None:
        """A busy mother reads the reports at her next step, like a message the
        owner writes while she works; she decides whether to change course
        (#100, as Claude Code does with its sessions)."""
        with self._steer_lock:
            flying = self._in_flight.setdefault(parent_session_id, set())
            fresh = [c for c in pending if c.child_session_id not in flying]
            if not fresh:
                return None
            flying.update(c.child_session_id for c in fresh)
        blocks = []
        for child in fresh:
            report = child.report or {}
            title = titles.get(child.child_session_id, child.child_session_id)
            files = report.get("files") or []
            blocks.append(
                f"«{title}» ({report.get('terminal') or 'completed'}"
                + (f", {len(files)} files changed" if files else "")
                + f"):\n{reports.get(child.child_session_id) or '(no text)'}"
            )
        message = (
            "[Harness: while you work, child sessions you opened reported back. A report is "
            "a claim, not proof: check it before saying it is done. Decide whether it changes "
            "what you are doing now; if not, go on and use it when it matters. Do not merge "
            "branches yourself.]\n\n" + "\n\n".join(blocks)
        )
        ids = [c.child_session_id for c in fresh]
        try:
            result = self._turns.steer(
                parent_session_id,
                message,
                prefix="",
                source="child_report",
                display=", ".join(f"«{titles.get(i, i)}»" for i in ids),
                origin_extra={
                    "children": ids,
                    "reports": {i: reports.get(i, "") for i in ids},
                },
                queue_if_idle=False,
            )
        except EngineProtocolError:
            result = {"delivery": "none"}
        if result.get("delivery") != "steer":
            # Her turn just ended: its end wakes her with them.
            self._forget_in_flight(parent_session_id, ids)
            return None
        return result

    def reports_read(self, parent_session_id: str, child_session_ids: list[str]) -> None:
        """The mother read these reports inside her turn."""
        ids = [str(i) for i in child_session_ids if i]
        if not ids:
            return
        self.store.mark_reported(ids)
        self._forget_in_flight(parent_session_id, ids)

    def _forget_in_flight(self, parent_session_id: str, ids: list[str]) -> None:
        with self._steer_lock:
            flying = self._in_flight.get(parent_session_id)
            if flying is not None:
                flying.difference_update(ids)

    # -- the owner's decisions ---------------------------------------------------------

    def integrate(self, child_session_id: str) -> dict[str, Any]:
        """Merge the child's branch into the project (the owner's button)."""
        from rinari.agents.worktree_manager import WorktreeInfo, WorktreeManager

        child, root = self._branch_child(child_session_id)
        record = self._services.sessions.show(child_session_id)
        manager = WorktreeManager(root)
        info = WorktreeInfo(path=Path(child.worktree_path), branch=child.branch)
        commit = manager.commit_result(info, f"Rinari: {record.title}")
        # The usual case: the mother's own work is not committed yet. Git would
        # refuse; say which files and why instead of its raw output.
        touched = set(manager.branch_files(child.branch, child.base_commit))
        dirty = [path for path in manager.uncommitted_files() if path in touched]
        if dirty:
            return {
                "child_session_id": child_session_id,
                "integrated": False,
                "reason": "dirty_worktree",
                "conflicts": [],
                "files": dirty,
                "message": "The project folder has uncommitted changes in files the branch "
                "also changes. Commit or stash them first, then integrate again.",
            }
        merged = manager.try_merge(info)
        if not merged["merged"]:
            if merged["conflicts"]:
                manager.abort_merge()
            return {
                "child_session_id": child_session_id,
                "integrated": False,
                "reason": "conflicts" if merged["conflicts"] else "merge_failed",
                "conflicts": merged["conflicts"],
                "message": merged["message"],
            }
        self._release_worktree(child, record, root, manager, info, "integrated")
        return {
            "child_session_id": child_session_id,
            "integrated": True,
            "conflicts": [],
            "files": commit.get("changed_files") or [],
        }

    def discard(self, child_session_id: str) -> dict[str, Any]:
        from rinari.agents.worktree_manager import WorktreeInfo, WorktreeManager

        child, root = self._branch_child(child_session_id)
        record = self._services.sessions.show(child_session_id)
        manager = WorktreeManager(root)
        info = WorktreeInfo(path=Path(child.worktree_path), branch=child.branch)
        self._release_worktree(child, record, root, manager, info, "discarded", force=True)
        return {"child_session_id": child_session_id, "discarded": True}

    def _branch_child(self, child_session_id: str) -> tuple[ChildRecord, Path]:
        child = self.store.get(child_session_id)
        if child is None or not child.branch or not child.worktree_path:
            raise NotFoundError("That child session has no branch of its own.")
        if child.resolution:
            raise ConflictError(f"That branch was already {child.resolution}.")
        if self._busy(child_session_id):
            raise EngineProtocolError(errors.TURN_RUNNING, "The child session is still working.")
        record = self._services.sessions.show(child_session_id)
        project = self._services.projects.get(record.project_id) if record.project_id else None
        if project is None:
            raise NotFoundError("The child session has no project.")
        return child, Path(project.canonical_root)

    def _release_worktree(
        self, child, record, root, manager, info, resolution: str, *, force: bool = False
    ) -> None:
        with contextlib.suppress(Exception):
            manager.remove(info, force=force)
        # The conversation stays; it works in the project again. Only that
        # folder: the record was read before the worktree was removed.
        record.current_cwd = str(root)
        self._services.ctx.session_repo.update_fields(record.id, current_cwd=str(root))
        updated = self.store.resolve(child.child_session_id, resolution)
        if updated is not None:
            self._emit(updated, record.title)

    # -- helpers ---------------------------------------------------------------------------

    def _busy(self, session_id: str) -> bool:
        with self._turns._lock:
            return any(
                not active.done.is_set() and active.session_id == session_id
                for active in self._turns._turns.values()
            )

    def _emit(self, child: ChildRecord, title: str) -> None:
        self._turns.emit_external(
            event(
                "session.child.updated",
                {
                    "session_id": child.parent_session_id,
                    "child": {**child.as_dict(), "title": title},
                },
            )
        )
