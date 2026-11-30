"""Engine Protocol wire envelopes (AGENTS.md Rinari Code §6.3-6.5)."""

from __future__ import annotations

from typing import Any

from rinari.engine_protocol import protocol


def hello(
    engine_instance_id: str | None = None,
    home_id: str | None = None,
    environment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = {
        "type": "hello",
        "protocol": protocol.PROTOCOL_NAME,
        "protocol_version": protocol.PROTOCOL_VERSION,
        "engine_version": protocol.engine_version(),
        "capabilities": dict(protocol.CAPABILITIES),
    }
    if engine_instance_id is not None:
        payload["engine_instance_id"] = engine_instance_id
    if home_id is not None:
        # Stable across restarts (unlike engine_instance_id): lets a desktop
        # namespace per-session presentation state by Engine home.
        payload["home_id"] = home_id
    if environment is not None:
        # The environment's own identity (plan «Entornos»): its random id,
        # name and public key. home_id stays the digest of the folder's path.
        payload["environment"] = environment
    return payload


def success(request_id: Any, result: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"id": request_id, "ok": True, "result": result or {}}


def failure(
    request_id: Any,
    code: str,
    message: str,
    retryable: bool = False,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": request_id,
        "ok": False,
        "error": {
            "code": code,
            "message": message,
            "retryable": bool(retryable),
            "details": details or {},
        },
    }


def event(event_type: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"type": "event", "event": event_type, "payload": payload or {}}
