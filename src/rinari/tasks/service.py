"""Task graph service (phase 3): application-level rules over the repository."""

from __future__ import annotations

from pathlib import Path

from rinari.application.context import AppContext
from rinari.application.project_folders import ProjectFolders
from rinari.shared.clock import now_iso
from rinari.shared.errors import (
    BlockedError,
    ConflictError,
    InvalidUsageError,
    NotFoundError,
    ValidationFailureError,
)
from rinari.shared.ids import TASK
from rinari.storage.repositories.tasks import TaskRepository
from rinari.tasks import core


class TaskService:
    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx
        self._folders = ProjectFolders(ctx)

    @property
    def repo(self) -> TaskRepository:
        return self._ctx.task_repo

    def _root(self, path: str | Path) -> str:
        """The project `path` is in: one of its folders, a folder inside them or a copy
        of it. A folder of no project is its own."""
        folder = Path(path).expanduser()
        if not folder.exists():
            raise InvalidUsageError(
                f"Path does not exist: {folder}",
                hint="Point `rinari tasks` at an existing project directory.",
            )
        return str(self._folders.root_of(folder))

    def _tasks(self, root: str) -> list[dict]:
        """The tasks of that project. The terminal, run from a folder inside it, saved
        them under that folder until 0.4.6: they are the project's all the same."""
        return self.repo.list(*self._folders.of_project(root, self.repo.roots()))

    def _siblings(self, task: dict) -> list[dict]:
        return self._tasks(str(self._folders.root_of(task["project_root"])))

    def in_project(self, path: str | Path, task: dict) -> bool:
        """Whether `task` is of the project `path` is in."""
        return self._folders.root_of(task["project_root"]) == Path(self._root(path))

    def _get(self, path: str | Path | None, task_id: str) -> dict:
        """The task `task_id` of the project `path` is in. None is the owner
        naming the task itself, whatever its project."""
        task = self.repo.get(task_id)
        if task is None:
            raise NotFoundError(
                f"Task not found: {task_id}", hint="List tasks with `rinari tasks list`."
            )
        if path is not None and not self.in_project(path, task):
            raise NotFoundError(
                f"Task {task_id} is not in this project.",
                hint="`rinari tasks` works on one project: name another with --project <folder>.",
            )
        return task

    # -- queries ----------------------------------------------------------------

    def list(self, path: str | Path) -> list[dict]:
        return self._tasks(self._root(path))

    def show(self, path: str | Path | None, task_id: str) -> dict:
        task = self._get(path, task_id)
        return {**task, "done_when": core.done_when_report(task)}

    def tree(self, path: str | Path) -> dict:
        tasks = self.list(path)
        return {"tasks": tasks, "depths": core.tree_depths(tasks)}

    def blockers(self, path: str | Path) -> list[dict]:
        tasks = self.list(path)
        by_id = {t["id"]: t for t in tasks}
        result: list[dict] = []
        for task in tasks:
            if task["status"] in (core.DONE, core.CANCELLED):
                continue
            missing_deps = core.dependencies_ready(task, by_id)
            if task["status"] == core.BLOCKED or missing_deps:
                result.append(
                    {
                        "id": task["id"],
                        "title": task["title"],
                        "status": task["status"],
                        "blocker": task["blockers"] or None,
                        "waiting_on": missing_deps,
                    }
                )
        return result

    # -- mutations -----------------------------------------------------------------

    def add(
        self,
        path: str | Path,
        title: str,
        *,
        description: str = "",
        acceptance: str = "",
        implementation: str = "",
        validation: str = "",
        scope: str = "",
        unresolved: str = "",
        depends_on: str = "",
    ) -> dict:
        title = title.strip()
        if not title:
            raise InvalidUsageError("Task title must not be empty.")
        root = self._root(path)
        tasks = self._tasks(root)
        deps = self._dependencies(depends_on, tasks)
        task_id = self._ctx.ids.new(TASK)
        for dep in deps:
            if core.would_create_cycle(tasks, task_id, dep):
                raise ConflictError(
                    f"Dependency cycle: {task_id} -> {dep}",
                    hint="A task cannot (transitively) depend on itself.",
                )
        now = now_iso(self._ctx.clock)
        return self.repo.create(
            {
                "id": task_id,
                "project_root": root,
                "session_ref": None,
                "title": title,
                "description": description,
                "status": core.PENDING,
                "acceptance": acceptance,
                "implementation": implementation,
                "validation": validation,
                "scope": scope,
                "unresolved": unresolved,
                "depends_on": ",".join(deps),
                "blockers": "",
                "evidence": "",
                "created_at": now,
                "updated_at": now,
            }
        )

    def update(self, path: str | Path, task_id: str, **fields: str | None) -> dict:
        task = self._get(path, task_id)
        if "blocker" in fields:
            if fields["blocker"] is not None:
                fields = {**fields, "blockers": fields["blocker"]}
            del fields["blocker"]
        changes = {key: value for key, value in fields.items() if value is not None}
        if not changes:
            raise InvalidUsageError(
                "No fields to update.",
                hint="Pass at least one of --title/--description/--status/--blocker/...",
            )
        if "depends_on" in changes:
            changes["depends_on"] = self._validate_dependencies(task, changes["depends_on"])
        if "status" in changes:
            changes["status"] = self._apply_status(
                task, changes.pop("status"), fields.get("blocker")
            )
        now = now_iso(self._ctx.clock)
        changes["updated_at"] = now
        return self.repo.update(task_id, changes) or task

    def cancel(self, path: str | Path, task_id: str) -> dict:
        task = self._get(path, task_id)
        if task["status"] == core.DONE:
            raise InvalidUsageError(
                f"Task is already done: {task_id}",
                hint="Use a new task if the work must be redone.",
            )
        return self.repo.update(task_id, self._status_change(core.CANCELLED)) or task

    def retry(self, path: str | Path, task_id: str) -> dict:
        task = self._get(path, task_id)
        if task["status"] not in (core.BLOCKED, core.CANCELLED):
            raise InvalidUsageError(
                f"Task cannot be retried from status {task['status']!r}.",
                hint="`rinari tasks retry` applies to blocked or cancelled tasks.",
            )
        changes = self._status_change(core.PENDING)
        changes["blockers"] = ""
        return self.repo.update(task_id, changes) or task

    def resolve_blocker(self, path: str | Path, task_id: str, evidence: str) -> dict:
        """Attach evidence refs to a task (semicolon-separated list appends)."""
        task = self._get(path, task_id)
        evidence = evidence.strip()
        if not evidence:
            raise InvalidUsageError("Evidence reference must not be empty.")
        existing = (task["evidence"] + ";" + evidence).strip(";")
        changes = self._status_change(None)
        changes["evidence"] = existing
        changes["updated_at"] = now_iso(self._ctx.clock)
        return self.repo.update(task_id, changes) or task

    # -- status machine ----------------------------------------------------------------

    def _apply_status(self, task: dict, status: str, blocker: str | None) -> str:
        status = status.strip().lower()
        del blocker  # applied as a plain field by the caller
        if status not in core.VALID_STATUSES:
            raise InvalidUsageError(
                f"Unknown task status: {status}",
                hint=f"Valid statuses: {', '.join(sorted(core.VALID_STATUSES))}",
            )
        if status == core.IN_PROGRESS:
            missing = core.dependencies_ready(task, {t["id"]: t for t in self._siblings(task)})
            if missing:
                raise BlockedError(
                    f"Cannot start {task['id']}: waiting on {', '.join(missing)}",
                    hint="Those dependencies must be done first.",
                )
        if status == core.DONE:
            reasons = core.completion_blockers(task)
            if reasons:
                raise ValidationFailureError(
                    f"Task {task['id']} is not done-when-satisfied: " + "; ".join(reasons),
                    hint="Satisfy the criteria (mark them [x]) or record what is unresolved.",
                )
        return status

    @staticmethod
    def _dependencies(depends_on: str | None, tasks: list[dict]) -> list[str]:
        """The ids in `depends_on`, each one of `tasks`, the project's: any other
        would never be done here, and the task could not start."""
        deps = [d.strip() for d in (depends_on or "").split(",") if d.strip()]
        known = {task["id"] for task in tasks}
        for dep in deps:
            if dep not in known:
                raise InvalidUsageError(
                    f"Unknown dependency: {dep}",
                    hint="Dependencies must reference existing task IDs of the same project.",
                )
        return deps

    def _validate_dependencies(self, task: dict, depends_on: str | None) -> str:
        tasks = self._siblings(task)
        deps = self._dependencies(depends_on, tasks)
        rows = []
        for row in tasks:
            if row["id"] == task["id"]:
                row = {**row, "depends_on": ""}
            rows.append(row)
        for dep in deps:
            if core.would_create_cycle(rows, task["id"], dep):
                raise ConflictError(
                    f"Dependency cycle: {task['id']} -> {dep}",
                    hint="A task cannot (transitively) depend on itself.",
                )
        return ",".join(deps)

    def _status_change(self, status: str | None) -> dict:
        changes: dict = {}
        if status is not None:
            changes["status"] = status
            changes["updated_at"] = now_iso(self._ctx.clock)
        return changes
