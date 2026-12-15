"""The owner's switch «Permitir que Rinari use esta PC» (idea-orbe.md CU-4).

On by default for everyone, with no per-app lists. Off, the desktop tools are
not registered, so no model sees them.
"""

from __future__ import annotations

from typing import Any

SETTINGS_KEY = "desktop.settings"


def _settings(config_repo: Any) -> dict[str, Any]:
    try:
        value = config_repo.get_json(SETTINGS_KEY)
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def allowed(config_repo: Any) -> bool:
    return _settings(config_repo).get("allowed") is not False


def set_allowed(config_repo: Any, value: bool, updated_at: str) -> None:
    config_repo.set_json(
        SETTINGS_KEY, {**_settings(config_repo), "allowed": bool(value)}, updated_at
    )


__all__ = ["SETTINGS_KEY", "allowed", "set_allowed"]
