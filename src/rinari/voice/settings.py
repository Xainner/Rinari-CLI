"""Ajustes → Conversación: the user's voice preferences, without credentials.

Everything here is the user's choice (idea-conversacion.md §6): the voice
layer, its connection and voice, the brain, «Oye Rinari», spoken approvals,
when to hang up and the daily spending cap. Nothing is fixed to one owner.
"""

from __future__ import annotations

from typing import Any

from rinari.providers.catalog import product_for
from rinari.shared.clock import iso_utc
from rinari.shared.errors import InvalidUsageError
from rinari.voice.layers import LAYERS, layer_for

KEY = "voice.settings.v2"

DEFAULTS: dict[str, Any] = {
    # Voice conversation is off until the user turns it on.
    "enabled": False,
    "layer": "gpt-live",
    # The layer's connection in Providers (an API key); None until chosen.
    "provider_id": None,
    "model": "gpt-live-1.1",
    # A built-in voice name, or {"id": "voice_…"} for a designed one.
    "voice": None,
    # The chat's own model unless the user fixes one for voice.
    "brain_model_id": None,
    "brain_reasoning": None,
    "wake_enabled": False,
    # How sure the local «Oye Rinari» detector must be. Measured on 81 spoken
    # phrases (2026-12-16): ordinary speech stays under 0.02 and the phrase
    # lands either above 0.9 or far below, so 0.9 hears 14 of 24 where 0.98
    # hears 8, with no false wake.
    "wake_threshold": 0.9,
    "spoken_approvals": True,
    "idle_hangup_seconds": 120,
    # US$ per day for the voice layer; None means no cap.
    "daily_cap_usd": None,
    # "app" follows the app's language; the user can switch while talking.
    "language": "app",
}


# The default until the detector was measured: every save stored it with the
# rest, so a stored 0.995 is read as «never chosen» and follows the default.
_FIRST_WAKE_DEFAULT = 0.995


class VoiceSettings:
    def __init__(self, services: Any) -> None:
        self.services = services

    def get(self) -> dict[str, Any]:
        stored = self.services.ctx.config_repo.get_json(KEY) or {}
        if stored.get("wake_threshold") == _FIRST_WAKE_DEFAULT:
            stored = {k: v for k, v in stored.items() if k != "wake_threshold"}
        value = {**DEFAULTS, **{k: v for k, v in stored.items() if k in DEFAULTS}}
        if value["voice"] is None:
            value["voice"] = layer_for(value["layer"]).default_voice
        return value

    def connections(self, layer: str) -> list[dict[str, str]]:
        """The user's connections a layer can use (an API key of its product)."""
        product = layer_for(layer).product
        return [
            {"id": p.id, "name": p.alias}
            for p in self.services.providers.list()
            if product_for(p) == product and p.auth_method == "api-key"
        ]

    def provider(self, layer: str, ref: str) -> Any:
        provider = self.services.providers.get(ref)
        spec = layer_for(layer)
        if product_for(provider) != spec.product or provider.auth_method != "api-key":
            raise InvalidUsageError(
                f"{spec.name} needs an API key connection of {spec.product_name}, "
                "not a subscription login."
            )
        return provider

    def update(self, patch: Any) -> dict[str, Any]:
        if not isinstance(patch, dict) or set(patch) - DEFAULTS.keys():
            raise InvalidUsageError("Unknown voice setting.")
        value = {**self.get(), **patch}
        if value["layer"] not in LAYERS:
            raise InvalidUsageError("Unknown voice layer.")
        spec = layer_for(value["layer"])
        if value["model"] not in spec.models:
            raise InvalidUsageError(f"{spec.name} has no model {value['model']!r}.")
        value["voice"] = spec.voice(value["voice"])
        for key in ("enabled", "wake_enabled", "spoken_approvals"):
            if type(value[key]) is not bool:
                raise InvalidUsageError(f"{key} must be true or false.")
        threshold = value["wake_threshold"]
        if type(threshold) not in (int, float) or not 0.5 <= threshold <= 1:
            raise InvalidUsageError("wake_threshold must be between 0.5 and 1.")
        idle = value["idle_hangup_seconds"]
        if type(idle) is not int or not 30 <= idle <= 3600:
            raise InvalidUsageError("idle_hangup_seconds must be between 30 and 3600.")
        cap = value["daily_cap_usd"]
        if cap is not None and (type(cap) not in (int, float) or not 0 < cap <= 1000):
            raise InvalidUsageError("daily_cap_usd must be empty or between 0 and 1000.")
        if value["language"] not in ("app", "es", "en"):
            raise InvalidUsageError("language must be app, es or en.")
        if value["provider_id"] is not None:
            if not isinstance(value["provider_id"], str) or not value["provider_id"]:
                raise InvalidUsageError("Invalid provider_id.")
            value["provider_id"] = self.provider(value["layer"], value["provider_id"]).id
        if value["brain_model_id"] is not None:
            value["brain_model_id"] = self.services.models.resolve(value["brain_model_id"]).id
        reasoning = value["brain_reasoning"]
        if reasoning is not None and (
            not isinstance(reasoning, str) or not reasoning or len(reasoning) > 40
        ):
            raise InvalidUsageError("Invalid brain_reasoning.")
        self.services.ctx.config_repo.set_json(KEY, value, iso_utc(self.services.ctx.clock.now()))
        return value

    def catalog(self) -> dict[str, Any]:
        """What Ajustes → Conversación offers: layers, their models and voices,
        prices, and the user's connections for each."""
        return {
            "layers": [
                {**spec.describe(), "connections": self.connections(spec.id)}
                for spec in LAYERS.values()
            ]
        }
