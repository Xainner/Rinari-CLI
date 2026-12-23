"""Storage-level value objects (rows as typed records).

These are persistence shapes, not domain services. Domain packages
import them; repositories map rows to/from them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class ProviderRecord:
    id: str
    alias: str
    type: str
    auth_method: str
    account_hint: str | None
    endpoint: str | None
    settings: dict[str, Any]
    default_model_id: str | None
    last_used_model_id: str | None
    status_connected: bool | None
    status_checked_at: str | None
    created_at: str
    updated_at: str
    #: Off: its models are hidden and nothing calls it (plan 0.4.0 #97).
    enabled: bool = True


@dataclass(slots=True)
class ProviderCredentialRef:
    provider_id: str
    secret_ref: str
    method: str
    updated_at: str


@dataclass(slots=True)
class ModelRecord:
    id: str
    alias: str
    provider_id: str
    provider_model_id: str
    settings: dict[str, Any]
    capabilities: dict[str, Any] | None
    #: One word for older clients. `application.model_selection` says what it is worth.
    availability: str
    created_at: str
    updated_at: str
    #: `discovered`, `manual` or `estimated`. None: nobody noted it.
    origin: str | None = None
    #: What the provider's list says of it: it names it, it no longer does, or
    #: no list of the provider as it is set up now has settled it (None). These
    #: facts and the last check are written on their own, never by `update`.
    listed: bool | None = None
    listed_at: str | None = None
    unlisted_at: str | None = None
    #: The last real test or call: `check_error` is None when it answered.
    check_kind: str | None = None
    check_at: str | None = None
    check_error: str | None = None
    answered_at: str | None = None
    #: What the last test found, thing by thing (`application.model_checks`): what
    #: was seen, apart from what the provider announces of it.
    last_test: dict[str, Any] | None = None


@dataclass(slots=True)
class ProjectRecord:
    id: str
    canonical_root: str
    git_fingerprint: str | None
    metadata: dict[str, Any]
    created_at: str
    updated_at: str
    name: str = ""
    description: str = ""
    pinned: bool = False
    archived: bool = False
    last_opened_at: str | None = None
    # The Rinari profile (workspace) the project belongs to. Its
    # conversations always share it. Written only by
    # ProjectRepository.set_rinari_profile, never by update().
    rinari_profile_id: str = "default"


@dataclass(slots=True)
class SessionRecord:
    id: str
    kind: str
    title: str | None
    project_id: str | None
    project_root_snapshot: str | None
    created_cwd: str
    current_cwd: str
    provider_id: str
    model_id: str
    profile_id: str
    mode: str
    state: str
    compact_state: dict[str, Any] | None
    created_at: str
    updated_at: str
    last_active_at: str
    git_branch: str | None = None
    forked_from: str | None = None
    # Durable (name, version) pairs of skills active in this session
    # (phase 4: resume reconciliation; skill runtime arrives in phase 6).
    active_skills: tuple[tuple[str, str], ...] | None = None
    # Execution access selected for BUILD. PLAN/REVIEW clamp the effective
    # profile to read-only without discarding this preference.
    permission_profile: str = "workspace"
    # Session-scope Soul override. None inherits the global active Soul
    # (Soul 3.0 chain); never a free-form string, always a known soul id.
    soul_id: str | None = None
    # When the owner pinned the conversation; None = not pinned. Read-only
    # here: SessionRepository.update never writes it (see set_pinned_at).
    pinned_at: str | None = None
    # The Rinari profile (workspace) of the conversation; a project's
    # conversations have the project's. Like pinned_at, update() never
    # writes it: SessionRepository.set_rinari_profile does.
    rinari_profile_id: str = "default"
    # Where it came from (plan 0.4.0 #40): the mother conversation, how
    # (note | fork | schedule) and the brief (title, request). Written at
    # insert or by SessionRepository.set_lineage, never by update().
    parent_session_id: str | None = None
    lineage_kind: str | None = None
    brief: dict[str, Any] | None = None
    # The Agency agent whose conversation this is (its direct chat); None for
    # Rinari's own. Written by AgencyRepository.set_session_agent only.
    agent_id: str | None = None
    # Rinari Agency A2: the team of a post (agent_id + team_id); None otherwise.
    team_id: str | None = None
    # «No leído» (plan «Entornos», D13): the seq of its last result and how far
    # the owner read. Read-only here: SessionRepository.raise_result and
    # mark_read write them, never update().
    result_seq: int = 0
    read_seq: int = 0
    # Continued in another environment (plan «Entornos», E6b, R29): where it
    # came from ({environment: {id, name}, session_id, export_id}) and where it
    # went on ({environment, session_id}). Their own fields, never the lineage.
    # Written by SessionRepository.set_continued_from / set_continued_to only.
    continued_from: dict[str, Any] | None = None
    continued_to: dict[str, Any] | None = None


@dataclass(slots=True)
class SessionEventRecord:
    id: str
    session_id: str
    seq: int
    type: str
    payload: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    turn_id: str | None = None
    activity_seq: int | None = None


@dataclass(slots=True)
class SessionMessageRecord:
    """One persisted conversation message (provider-agnostic ChatMessage).

    `tool_calls` uses the wire shape: list of {id, name, arguments}.
    """

    id: str
    session_id: str
    seq: int
    role: str
    content: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None
    name: str | None = None
    created_at: str = ""
    turn_id: str | None = None
    images: list[dict[str, str]] | None = None
    attachments: list[dict[str, Any]] | None = None
    display_content: str | None = None
    origin: dict[str, Any] | None = None
    continuation: dict[str, Any] | None = field(default=None, repr=False)


@dataclass(slots=True)
class TrustEntryRecord:
    """One trust grant for a canonical project path (phase 3).

    `fingerprint` is the project identity digest captured at grant time
    (see trust.store.fingerprint_for); a mismatch means revalidation.
    """

    canonical_path: str
    fingerprint: str | None = None
    trusted_at: str = ""
    updated_at: str = ""


@dataclass(slots=True)
class ConfigValue:
    key: str
    value: str
    updated_at: str


@dataclass(slots=True)
class WorktreeBaselineRecord:
    """One pre-existing worktree entry captured at session start.

    `git_status` is the porcelain 2-char code (M, A, ?, R, ...);
    `blob_sha` is a sha256 of the file content (None for directories).
    """

    session_id: str
    path: str
    git_status: str
    blob_sha: str | None = None
    created_at: str = ""
