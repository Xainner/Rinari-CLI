"""Approval engine: consent management separate from policy and sandbox.

A policy decision of `ask` routes here. Grants have an explicit scope:

    once        valid for a single action (default)
    session     valid for the lifetime of this session
    project     "always in this project" (or in every loose chat): persisted
                in policies/project_grants.json until revoked in Settings
    persistent  valid until revoked (stored outside the session)

Grants are bound to the policy rule that asked (`rule_id`): allowing a push
does not also allow writing outside the project. Hard-list asks
(`reusable=False`) never consult or create a lasting grant.

Project grants never leak into global chat or another project
(harness.md section 79).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

#: Rules whose grants are bound to where the call writes or runs: the folders
#: (one per line), or a file in a folder as wide as the home folder, or an
#: exact command (`exact_binding`) when nothing narrower can be named.
PATH_BOUND = frozenset({"write_outside_root", "shell_external_mutation", "shell_cwd_outside"})
_EXACT = "exact|"


#: The reason of an outcome nobody was asked for: a permission given before.
REUSED = "covered by existing grant"


class GrantScope(StrEnum):
    ONCE = "once"
    SESSION = "session"
    PROJECT = "project"
    PERSISTENT = "persistent"


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    capability: str
    description: str
    target: str | None = None
    risk: str = "medium"
    session_id: str | None = None
    project_id: str | None = None
    rule_id: str = "default"
    reusable: bool = True
    choices: tuple[str, ...] = ("deny", "allow_once", "allow_session")
    cancellation: object | None = field(default=None, repr=False, compare=False)
    # `exact`: grants bind to this target (never widened to the capability)
    # and a capability-wide grant cannot cover this request.
    binding_mode: str = "capability"
    # «Siempre» that saves a setting instead of a project grant: Allow for
    # one MCP tool, kept with its server (connectors plan, C5). Works in a
    # loose chat too, since the setting belongs to the server.
    on_always: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    # Runs the policy again with the session's permissions as they are now:
    # why they refuse this call, or None while it still only asks. A pending
    # approval the owner's new permissions refuse is withdrawn.
    recheck: Callable[[], str | None] | None = field(default=None, repr=False, compare=False)
    # What «allow for this conversation» binds to when narrower than the
    # rule: `effect|app` for an irreversible action on this PC, the folders a
    # write or a command outside the project writes to or runs in (one per
    # line), or for an exact request what makes it that exact call.
    grant_target: str | None = None
    # The owner's home folder: a folder as wide as it never covers a path-bound
    # call (a grant kept from before calls were bound narrower than that).
    user_home: str | None = None
    # The operation as data (policy.operations.describe), read from the call
    # that waits. Made when it is asked, not when a grant already covers it.
    operation: Callable[[], dict[str, Any]] | None = field(default=None, repr=False, compare=False)
    # Whether the turn pauses if nobody answers in time (asked at that
    # moment); without it, or False, the turn goes on without the step.
    pauses: Callable[[], bool] | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class ApprovalGrant:
    capability: str
    scope: GrantScope
    target: str | None = None
    session_id: str | None = None
    project_id: str | None = None
    granted_at: str = ""
    # Rule that asked; None = legacy capability-wide grant (task grants).
    rule_id: str | None = None
    grant_id: str | None = None
    # A conversation's: where it came from (policy.session_grants) and the
    # mother's grant it is a copy of, so taking that one back takes this too.
    source: str | None = None
    copied_from: str | None = None


@dataclass(frozen=True, slots=True)
class ApprovalOutcome:
    granted: bool
    grant: ApprovalGrant | None = None
    reason: str = ""
    #: Nobody answered in time (M-11): not a refusal.
    expired: bool = False
    #: And the turn pauses there until the owner is back (audit A7).
    paused: bool = False


AnswerPrompt = Callable[[ApprovalRequest], str]


class ApprovalEngine:
    """In-memory session/project grants plus an optional persistent store.

    `persistent_store` is a mapping key -> ApprovalGrant provided by the
    wiring (e.g. config_values). The engine treats it as read/write but
    persists nothing itself.
    """

    def __init__(
        self,
        prompt: AnswerPrompt | None = None,
        persistent_store: dict | None = None,
        session_grants: list[ApprovalGrant] | None = None,
        project_store=None,
    ) -> None:
        self._prompt = prompt
        # The host may inject a session-bound list so grants outlive the tool
        # runtime of a single turn (desktop turns rebuild it every time) and
        # die with the session, a revocation or a new engine process.
        self._session_grants: list[ApprovalGrant] = (
            session_grants if session_grants is not None else []
        )
        self._project_grants: list[ApprovalGrant] = []
        # ProjectGrantStore (approval_store): "always" grants survive the
        # session and the process. Without it they live in memory only.
        self._project_store = project_store
        self._store = persistent_store
        self._audit: list[ApprovalOutcome] = []

    def audit(self) -> list[ApprovalOutcome]:
        return list(self._audit)

    def check(self, request: ApprovalRequest) -> ApprovalOutcome:
        grant = self._find_grant(request) if request.reusable else None
        if grant is not None:
            outcome = ApprovalOutcome(granted=True, grant=grant, reason=REUSED)
            self._record(outcome)
            return outcome
        answer = (self._prompt(request) if self._prompt is not None else "n").strip().lower()
        if answer in ("expired", "paused"):
            outcome = ApprovalOutcome(
                granted=False,
                reason="expired: nobody answered in time",
                expired=True,
                paused=answer == "paused",
            )
            self._record(outcome)
            return outcome
        if answer in ("y", "yes") and "allow_once" in request.choices:
            return self._record(self._issue(request, GrantScope.ONCE, reason="approved once"))
        if (
            answer in ("s", "session", "always-session")
            and request.reusable
            and "allow_session" in request.choices
        ):
            return self._record(
                self._issue(request, GrantScope.SESSION, reason="approved for session")
            )
        # Legacy (capability-bound) requests keep the CLI answers p/a. An
        # exact-bound request (peer messaging) is honored only for the choices
        # it offered: hiding a button in a client is not a security boundary.
        wide_ok = request.binding_mode != "exact"
        if (
            answer in ("p", "project", "always-project")
            and request.on_always is not None
            and "allow_project" in request.choices
        ):
            return self._record(self._save_setting(request))
        if (
            answer in ("p", "project", "always-project")
            and _has_project(request)
            and (
                "allow_project" in request.choices
                or (wide_ok and request.reusable and self._project_store is None)
            )
        ):
            return self._record(
                self._issue(request, GrantScope.PROJECT, reason="approved for project")
            )
        if answer in ("a", "always", "persistent") and (
            wide_ok or "allow_persistent" in request.choices
        ):
            return self._record(
                self._issue(request, GrantScope.PERSISTENT, reason="approved persistently")
            )
        outcome = ApprovalOutcome(granted=False, reason=f"denied (answer: {answer or 'no prompt'})")
        self._record(outcome)
        return outcome

    @staticmethod
    def _save_setting(request: ApprovalRequest) -> ApprovalOutcome:
        """The setting is the lasting answer: nothing goes to the grant stores."""
        grant = ApprovalGrant(
            capability=request.capability,
            scope=GrantScope.ONCE,
            target=request.target,
            session_id=request.session_id,
            project_id=request.project_id,
            rule_id=request.rule_id,
        )
        try:
            request.on_always()
        except Exception as exc:  # the call still runs: the owner said yes
            return ApprovalOutcome(
                granted=True,
                grant=grant,
                reason=f"approved once; saving the setting failed ({type(exc).__name__})",
            )
        return ApprovalOutcome(granted=True, grant=grant, reason="approved always (tool setting)")

    def still_allows(self, request: ApprovalRequest, grant: ApprovalGrant) -> bool:
        """Whether what `grant` let through may still run: it may be taken back
        after a call was judged and before it runs, and something else may allow
        it all the same."""
        if grant.scope is GrantScope.SESSION:
            kept = self._kept_in_session()
        elif grant.scope is GrantScope.PROJECT:
            kept = list(self._project_grants)
            if self._project_store is not None:
                kept.extend(self._project_store.grants_for(grant.project_id))
        else:
            return True
        return (
            any(
                each == grant or (grant.grant_id is not None and each.grant_id == grant.grant_id)
                for each in kept
            )
            or self._find_grant(request) is not None
        )

    def _kept_in_session(self) -> list[ApprovalGrant]:
        """A copy of this conversation's grants (the owner may take one back
        while it is read), without those taken back from another process."""
        current = getattr(self._session_grants, "current", None)
        return current() if current is not None else list(self._session_grants)

    def _find_grant(self, request: ApprovalRequest) -> ApprovalGrant | None:
        # Old «always in chats» grants no longer apply (#56).
        project_grants = list(self._project_grants) if _has_project(request) else []
        if self._project_store is not None and _has_project(request):
            project_grants.extend(self._project_store.grants_for(request.project_id))
        for store, scope_filter in (
            (self._store.values() if self._store else [], GrantScope.PERSISTENT),
            (project_grants, GrantScope.PROJECT),
            (self._kept_in_session(), GrantScope.SESSION),
        ):
            for grant in store:
                if grant.scope is not scope_filter:
                    continue
                if scope_filter is GrantScope.PROJECT and grant.project_id != request.project_id:
                    continue
                if scope_filter is GrantScope.SESSION and grant.session_id != request.session_id:
                    continue
                if (
                    scope_filter is not GrantScope.SESSION
                    and grant.target is None
                    and request.rule_id in PATH_BOUND
                ):
                    # Kept «always» before it was bound to a folder: which one
                    # it was for cannot be told, so it asks once again.
                    continue
                if (
                    grant.target is None
                    and request.capability == "desktop.commit"
                    and _effect(request) != "send"
                ):
                    # Kept from before grants named an effect: it keeps
                    # covering a send (a scheduled task that sends still runs),
                    # never a delete, a purchase or a publication.
                    continue
                if self._matches(grant, request):
                    if scope_filter is GrantScope.SESSION and grant.target is None:
                        return self._claim(grant, request)
                    return grant
        return None

    def _claim(self, grant: ApprovalGrant, request: ApprovalRequest) -> ApprovalGrant:
        """A session grant kept from before grants were bound (any desktop
        action, any folder outside the project) covers this first request and
        is bound to it from now on: nothing is asked again for what it allowed,
        and it no longer covers a different action, app or folder."""
        binding = session_binding(request)
        if binding is None:
            return grant
        bound = replace(grant, target=binding)
        rebind = getattr(self._session_grants, "rebind", None)
        if rebind is not None:
            rebind(grant, bound)
        else:
            for index, kept in enumerate(self._session_grants):
                if kept is grant:
                    self._session_grants[index] = bound
                    break
        return bound

    @staticmethod
    def _matches(grant: ApprovalGrant, request: ApprovalRequest) -> bool:
        if grant.capability != request.capability:
            return False
        if grant.rule_id is not None and grant.rule_id != request.rule_id:
            return False
        if request.binding_mode == "exact":
            # A wildcard grant never covers an exact request; the target must
            # match byte for byte.
            return grant.target is not None and grant.target == (
                request.grant_target or request.target
            )
        if grant.target is None:
            return True
        if request.rule_id in PATH_BOUND:
            return _covers(grant.target, request)
        if grant.target in (request.target, request.grant_target):
            return True
        # A folder granted for writes covers what is inside it.
        return (
            request.capability == "fs.write"
            and request.target is not None
            and _inside(request.target, grant.target)
        )

    def _issue(
        self, request: ApprovalRequest, scope: GrantScope, *, reason: str
    ) -> ApprovalOutcome:
        if scope is GrantScope.PROJECT and self._project_store is not None:
            grant = self._project_store.add(
                scope_key=request.project_id or "chats",
                capability=request.capability,
                rule_id=request.rule_id,
                target=lasting_target(request),
                description=request.description,
            )
            return ApprovalOutcome(granted=True, grant=grant, reason="approved always here")
        grant = ApprovalGrant(
            capability=request.capability,
            scope=scope,
            rule_id=request.rule_id,
            # A session grant covers later calls of the same rule in this
            # session, bound where the rule is (session_binding): one effect in
            # one app, one folder. Exact-bound requests keep their target on
            # every scope. Policy and sandbox still apply before approval.
            target=(
                session_binding(request)
                if scope is GrantScope.SESSION or request.rule_id in PATH_BOUND
                else request.target
            ),
            session_id=request.session_id,
            project_id=request.project_id,
        )
        if scope is GrantScope.SESSION:
            grant = self._session_grants.append(grant) or grant
        elif scope is GrantScope.PROJECT:
            self._project_grants.append(grant)
        elif scope is GrantScope.PERSISTENT and self._store is not None:
            self._store[f"{request.session_id}:{request.target}"] = grant
        return ApprovalOutcome(granted=True, grant=grant, reason=reason)

    def _record(self, outcome: ApprovalOutcome) -> ApprovalOutcome:
        self._audit.append(outcome)
        return outcome

    def grants(self) -> list[ApprovalGrant]:
        return [
            *self._session_grants,
            *self._project_grants,
            *(self._store.values() if self._store else []),
        ]


def session_binding(request: ApprovalRequest) -> str | None:
    """What an «allow for this conversation» grant of `request` keeps as its
    target: the exact target of an exact rule, `effect|app` of an irreversible
    action on this PC, the folder of a write outside the project; None (the
    whole rule) otherwise."""
    if request.binding_mode == "exact":
        return request.grant_target or request.target
    if request.grant_target:
        return request.grant_target
    if request.rule_id == "write_outside_root" and request.target:
        return str(Path(request.target).resolve().parent)
    return None


def _effect(request: ApprovalRequest) -> str:
    """The effect an irreversible action on this PC names (`effect|...`)."""
    key = request.grant_target or request.target or ""
    return key.split("|", 1)[0] if "|" in key else ""


def _has_project(request: ApprovalRequest) -> bool:
    """A loose chat (key "chats") has no project to keep an «always» grant in."""
    return bool(request.project_id) and request.project_id != "chats"


def exact_binding(cwd: Any, command: str | None) -> str:
    """What binds a grant to exactly one command run in one folder."""
    return f"{_EXACT}{cwd or ''}|{command or ''}"


def too_wide(folder: Any, home: Any = None) -> bool:
    """A folder no grant may cover whole: a drive or filesystem root, the
    owner's home folder or one that holds it."""
    try:
        path = Path(folder).resolve()
        home_path = Path(home).resolve() if home else Path.home().resolve()
    except (OSError, RuntimeError, ValueError):
        return True
    return path == Path(path.anchor) or path == home_path or path in home_path.parents


def grant_folder(target: Path, directory: bool, home: Any = None) -> Path | None:
    """What a grant for a write to `target` (a folder when `directory`) covers:
    the folder written to, or the file itself when that folder is too wide
    (a note in the home folder must not open all of it). None when the target
    is a folder too wide itself: nothing narrower than it can be named."""
    folder = target if directory else target.parent
    if not too_wide(folder, home):
        return folder
    return None if directory else target


def _covers(granted: str, request: ApprovalRequest) -> bool:
    """A path-bound grant covers a call when every folder (or file) the call
    writes to or runs in is inside one it names. A grant for an exact command
    covers only that command (see _matches), and a folder too wide covers
    nothing."""
    if granted.startswith(_EXACT):
        return False
    folders = granted.split("\n")
    if not all(Path(folder).is_absolute() for folder in folders):
        return False
    folders = [folder for folder in folders if not too_wide(folder, request.user_home)]
    paths = [path for path in (request.grant_target or request.target or "").split("\n") if path]
    return (
        bool(folders)
        and bool(paths)
        and all(any(_inside(path, folder) for folder in folders) for path in paths)
    )


def _inside(child: str, parent: str) -> bool:
    try:
        child_path, parent_path = Path(child).resolve(), Path(parent).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    return child_path == parent_path or parent_path in child_path.parents


def lasting_target(request: ApprovalRequest) -> str | None:
    """What an "always" grant keeps: the host or destination for exact rules,
    the folder for writes outside the project, nothing (the rule) otherwise."""
    if request.rule_id in PATH_BOUND:
        return session_binding(request)
    if request.binding_mode == "exact":
        return request.target
    if request.capability == "fs.write" and request.target:
        return str(Path(request.target).resolve().parent)
    return None
