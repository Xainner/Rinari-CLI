"""JSON-safe representations of storage records for `--json` output."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rinari.application.model_selection import (
    ANSWERED,
    LISTED,
    NOT_VERIFIED,
    PROVIDER_OFF,
    UNLISTED,
    WORKS_UNLISTED,
    described,
    selectable,
)
from rinari.policy.engine import normalize_profile
from rinari.providers.adapters.base import DiscoveredModel
from rinari.shared.copies import work_tree
from rinari.storage.records import ModelRecord, ProviderRecord, SessionRecord

if TYPE_CHECKING:
    from rinari.application.model_catalog import CatalogUpdate
    from rinari.application.model_service import RefreshResult

#: What the terminal calls each reason of `model_selection`.
MODEL_STATUS = {
    LISTED: "available",
    ANSWERED: "works",
    WORKS_UNLISTED: "works, unlisted",
    NOT_VERIFIED: "not verified",
    UNLISTED: "no longer listed",
    PROVIDER_OFF: "provider off",
}


def provider_dict(
    record: ProviderRecord, active: bool = False, credential_ref: str | None = None
) -> dict[str, Any]:
    return {
        "id": record.id,
        "alias": record.alias,
        "type": record.type,
        "auth_method": record.auth_method,
        "account_hint": record.account_hint,
        "endpoint": record.endpoint,
        "settings": record.settings,
        "status_connected": record.status_connected,
        "status_checked_at": record.status_checked_at,
        "default_model_id": record.default_model_id,
        "last_used_model_id": record.last_used_model_id,
        "active": active,
        "credential_ref": credential_ref,
        "enabled": record.enabled,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def model_dict(
    model: ModelRecord,
    provider_alias: str | None = None,
    active: bool = False,
    selection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """`selection`: whether it can be chosen and why (`model_selection.described`)."""
    return {
        "id": model.id,
        "alias": model.alias,
        "provider_id": model.provider_id,
        "provider": provider_alias,
        "provider_model_id": model.provider_model_id,
        "capabilities": model.capabilities,
        "availability": model.availability,
        **(selection or {}),
        "origin": model.origin,
        "listed_at": model.listed_at,
        "unlisted_at": model.unlisted_at,
        "last_check": _last_check(model),
        "last_test": model.last_test,
        "last_success_at": model.answered_at,
        "settings": model.settings,
        "active": active,
        "created_at": model.created_at,
        "updated_at": model.updated_at,
    }


def model_views(services: Any, models: list[ModelRecord]) -> list[dict[str, Any]]:
    """Saved models with whether each one can be chosen, for the terminal."""
    from rinari.application.vision import readable_settings

    current = services.providers.current()
    active = current.model.id if current is not None and current.model is not None else None
    providers = {provider.id: provider for provider in services.providers.list()}
    seen = readable_settings(services)
    return [
        model_dict(
            model,
            provider_alias=providers[model.provider_id].alias,
            active=model.id == active,
            selection=described(services.ctx, model, providers[model.provider_id], seen=seen),
        )
        for model in models
    ]


def list_update_dict(read: CatalogUpdate | RefreshResult) -> dict[str, Any]:
    """What reading a provider's list really changed, apart from its totals, and
    how much of the list it was."""
    return {
        "coverage": read.coverage,
        "detail": read.detail,
        "changes": read.changes.ids(),
        "counts": read.changes.counts(),
        "revision": read.revision,
    }


def _last_check(model: ModelRecord) -> dict[str, Any] | None:
    """The last test or call that reached the provider. None: there was none."""
    if model.check_at is None:
        return None
    return {
        "kind": model.check_kind,
        "at": model.check_at,
        "ok": model.check_error is None,
        "error": model.check_error,
    }


def provider_models_dict(ctx: Any, record: ProviderRecord) -> dict[str, Any]:
    """How many models of a provider are saved, how many can be chosen, and how
    old its list is: one that could not be read again keeps the last."""
    models = ctx.model_repo.list(record.id)
    state = ctx.catalog_repo.state(record.id)
    return {
        "model_count": len(models),
        "selectable_count": sum(selectable(ctx, model, record) for model in models),
        "catalog": {
            "coverage": state.coverage,
            "answered_at": state.answered_at,
            "complete_at": state.complete_at,
            "checked_at": state.checked_at,
            "error": state.error,
        },
    }


def session_dict(record: SessionRecord) -> dict[str, Any]:
    work_root = work_tree(record.project_root_snapshot, record.current_cwd)
    saved = normalize_profile(record.permission_profile).value
    return {
        "id": record.id,
        "kind": record.kind,
        "title": record.title,
        "project_id": record.project_id,
        "project_root": record.project_root_snapshot,
        "created_cwd": record.created_cwd,
        "current_cwd": record.current_cwd,
        # The tree of its project it works in: the project, or the copy a child has.
        "work_root": str(work_root) if work_root is not None else None,
        "provider_id": record.provider_id,
        "model_id": record.model_id,
        "profile": record.profile_id,
        # By the names there are now: an old one that is still stored works as one of them.
        "permission_profile": saved,
        "read_permission_profile": saved,
        "effective_permission_profile": (
            "read-only" if record.mode in ("plan", "review") else saved
        ),
        "mode": record.mode,
        "state": record.state,
        "git_branch": record.git_branch,
        "forked_from": record.forked_from,
        # Lineage (plan 0.4.0 #40): the mother conversation and the brief.
        "parent_session_id": record.parent_session_id,
        "lineage_kind": record.lineage_kind,
        "brief": record.brief,
        "soul_id": record.soul_id,
        "pinned_at": record.pinned_at,
        "rinari_profile_id": record.rinari_profile_id,
        # Rinari Agency: the agent whose direct chat this is (None: Rinari's).
        "agent_id": record.agent_id,
        # Rinari Agency A2: a post's team (None outside a team).
        "team_id": record.team_id,
        "active_skills": (
            [list(pair) for pair in record.active_skills] if record.active_skills else None
        ),
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "last_active_at": record.last_active_at,
        # «No leído» (plan «Entornos», D13): unread while result_seq > read_seq.
        "read_seq": record.read_seq,
        "result_seq": record.result_seq,
        "unread": record.result_seq > record.read_seq,
        # Continued in another environment (plan «Entornos», E6b).
        "continued_from": getattr(record, "continued_from", None),
        "continued_to": getattr(record, "continued_to", None),
    }


def discovered_model_dict(model: DiscoveredModel) -> dict[str, Any]:
    return {
        "provider_model_id": model.provider_model_id,
        "capabilities": model.capabilities,
        "availability": model.availability,
    }
