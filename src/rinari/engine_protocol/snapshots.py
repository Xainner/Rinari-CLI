"""Presentation-safe serializers and the RuntimeSnapshot builder.

Session/model shapes reuse the canonical CLI serializers so the desktop and
the terminal never disagree on field names. Provider views are redacted:
identity and status only, never secret material.
"""

from __future__ import annotations

from typing import Any

from rinari.application.services import ServiceContainer
from rinari.cli.serializers import provider_dict, provider_models_dict, session_dict
from rinari.engine_protocol import protocol
from rinari.storage.records import ProviderRecord, SessionMessageRecord, SessionRecord


def session_to_dict(record: SessionRecord) -> dict[str, Any]:
    return session_dict(record)


def message_to_dict(record: SessionMessageRecord) -> dict[str, Any]:
    """Persisted conversation row: roles/content/tool calls only, no internals."""
    return {
        "id": record.id,
        "seq": record.seq,
        "role": record.role,
        "content": record.display_content if record.display_content is not None else record.content,
        "attachments": record.attachments or record.images or [],
        "images": record.images or [],
        "tool_calls": list(record.tool_calls) if record.tool_calls else None,
        "tool_call_id": record.tool_call_id,
        "name": record.name,
        "created_at": record.created_at,
        "turn_id": record.turn_id,
        "origin": record.origin,
    }


def provider_to_dict(record: ProviderRecord, has_credential: bool) -> dict[str, Any]:
    from rinari.providers.catalog import PROVIDER_CATALOG, product_for

    view = provider_dict(record, active=False, credential_ref=None)
    view["has_credential"] = bool(has_credential)
    product = product_for(record)
    preset = next(p for p in PROVIDER_CATALOG if p.key == product)
    view.update(product_id=product, product_name=preset.name, experimental=preset.experimental)
    return view


def build_snapshot(services: ServiceContainer) -> dict[str, Any]:
    """Full UI-reconstruction state: stable presentation-safe data only."""
    # Before what it is about: what changes meanwhile reads as newer, never as seen.
    models_revision = services.ctx.catalog_repo.revision()
    sessions = [session_to_dict(s) for s in services.sessions.list(limit=200)]
    providers = []
    for provider in services.providers.list():
        credential = services.ctx.provider_repo.get_credential(provider.id)
        view = provider_to_dict(provider, credential is not None)
        view.update(provider_models_dict(services.ctx, provider))
        providers.append(view)
    return {
        "protocol_version": protocol.PROTOCOL_VERSION,
        "engine_version": protocol.engine_version(),
        "sessions": sessions,
        "providers": providers,
        "models_revision": models_revision,
    }
