"""Ajustes → Conversación: the user's voice preferences, without credentials.

Everything here is the user's choice (idea-conversacion.md §6): the voice
layer, its connection and voice, the brain, «Oye Rinari», spoken approvals,
when to hang up and the daily spending cap. Nothing is fixed to one owner.
"""

from __future__ import annotations

import contextlib
import re
from types import SimpleNamespace
from typing import Any

from rinari.providers.catalog import product_for
from rinari.shared.clock import iso_utc
from rinari.shared.errors import InvalidUsageError
from rinari.voice.layers import ELEVENLABS, GPT_LIVE, LAYERS, layer_for
from rinari.voice.speak import ELEVEN_DEFAULT_MODEL, FALLBACK_VOICE, REALTIME_VOICES

KEY = "voice.settings.v2"
#: Where a layer that keeps its own key (ElevenLabs) finds it: a reference to
#: the credential store, never the key.
KEYS = "voice.keys.v1"

#: Where her voice notes come from (audio.speak): the conversation's voice, or one of
#: their own. "openai" speaks through the Realtime API with an OpenAI connection of
#: Providers; "elevenlabs" with the ElevenLabs key saved in this section.
NOTE_SOURCES = ("conversation", "openai", "elevenlabs")
NOTES_DEFAULT: dict[str, Any] = {
    "source": "conversation",
    "provider_id": None,
    "voice": None,
    "model": None,
}
_MODEL_ID = re.compile(r"^[a-z0-9_]{1,64}$")

DEFAULTS: dict[str, Any] = {
    # Voice conversation is off until the user turns it on.
    "enabled": False,
    "layer": "gpt-live",
    # The layer's connection: an API key in Providers, or `key:<layer>` for a
    # layer whose key is kept here. None until chosen.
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
    # Her voice notes: the conversation's voice unless the user picks another.
    "notes": NOTES_DEFAULT,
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
        notes = value["notes"] if isinstance(value["notes"], dict) else {}
        value["notes"] = {**NOTES_DEFAULT, **{k: v for k, v in notes.items() if k in NOTES_DEFAULT}}
        return value

    # -- a layer's own key (Ajustes → Conversación) ---------------------------

    @staticmethod
    def key_connection(layer: str) -> str:
        return f"key:{layer}"

    def _keys(self) -> dict[str, str]:
        stored = self.services.ctx.config_repo.get_json(KEYS) or {}
        return {k: v for k, v in stored.items() if isinstance(v, str) and v}

    def key_ref(self, layer: str) -> str | None:
        ref = self._keys().get(layer)
        if not ref:
            return None
        with contextlib.suppress(Exception):
            if not self.services.credentials.exists(ref):
                return None
        return ref

    def set_key(self, layer: Any, secret: Any) -> dict[str, Any]:
        spec = layer_for(layer if isinstance(layer, str) else "")
        if not spec.own_key:
            raise InvalidUsageError(f"{spec.name} uses a connection from Providers.")
        if not isinstance(secret, str) or not secret.strip() or len(secret) > 512:
            raise InvalidUsageError("Invalid API key.")
        ref = self.services.credentials.store_secret(f"voice-{spec.id}", secret.strip())
        keys = {**self._keys(), spec.id: ref}
        self.services.ctx.config_repo.set_json(KEYS, keys, iso_utc(self.services.ctx.clock.now()))
        config = self.get()
        if config["layer"] == spec.id and not config["provider_id"]:
            self.update({"provider_id": self.key_connection(spec.id)})
        return {"layer": spec.id, "has_key": True}

    def clear_key(self, layer: Any) -> dict[str, Any]:
        spec = layer_for(layer if isinstance(layer, str) else "")
        keys = self._keys()
        ref = keys.pop(spec.id, None)
        if ref:
            with contextlib.suppress(Exception):
                self.services.credentials.delete(ref)
        self.services.ctx.config_repo.set_json(KEYS, keys, iso_utc(self.services.ctx.clock.now()))
        stored = self.services.ctx.config_repo.get_json(KEY) or {}
        if stored.get("provider_id") == self.key_connection(spec.id):
            stored = {**stored, "provider_id": None}
            self.services.ctx.config_repo.set_json(
                KEY, stored, iso_utc(self.services.ctx.clock.now())
            )
        return {"layer": spec.id, "has_key": False}

    def connections(self, layer: str) -> list[dict[str, str]]:
        """The user's connections a layer can use (an API key of its product)."""
        spec = layer_for(layer)
        if spec.own_key:
            return (
                [{"id": self.key_connection(spec.id), "name": spec.product_name}]
                if self.key_ref(spec.id)
                else []
            )
        product = spec.product
        return [
            {"id": p.id, "name": p.alias}
            for p in self.services.providers.list(include_disabled=False)
            if product_for(p) == product and p.auth_method == "api-key"
        ]

    def provider(self, layer: str, ref: str) -> Any:
        spec = layer_for(layer)
        if spec.own_key:
            if ref != self.key_connection(spec.id):
                raise InvalidUsageError(f"{spec.name} uses its own key, set in this section.")
            return SimpleNamespace(id=ref, own_key=True, layer=spec.id)
        provider = self.services.providers.get(ref)
        if product_for(provider) != spec.product or provider.auth_method != "api-key":
            raise InvalidUsageError(
                f"{spec.name} needs an API key connection of {spec.product_name}, "
                "not a subscription login."
            )
        return provider

    def update(self, patch: Any) -> dict[str, Any]:
        if not isinstance(patch, dict) or set(patch) - DEFAULTS.keys():
            raise InvalidUsageError("Unknown voice setting.")
        current = self.get()
        value = {**current, **patch}
        if value["layer"] not in LAYERS:
            raise InvalidUsageError("Unknown voice layer.")
        spec = layer_for(value["layer"])
        if value["layer"] != current["layer"]:
            # Another layer: what belonged to the old one starts from the new one's.
            if "model" not in patch:
                value["model"] = spec.models[0]
            if "voice" not in patch:
                value["voice"] = spec.default_voice
            if "provider_id" not in patch:
                found = self.connections(spec.id)
                value["provider_id"] = found[0]["id"] if found else None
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
            from rinari.application.model_selection import require_selectable

            brain = self.services.models.resolve(value["brain_model_id"])
            if brain.id != current["brain_model_id"]:
                require_selectable(
                    self.services.ctx, brain, self.services.providers.get(brain.provider_id)
                )
            value["brain_model_id"] = brain.id
        if "notes" in patch:
            value["notes"] = self._notes(patch["notes"])
        reasoning = value["brain_reasoning"]
        if reasoning is not None and (
            not isinstance(reasoning, str) or not reasoning or len(reasoning) > 40
        ):
            raise InvalidUsageError("Invalid brain_reasoning.")
        self.services.ctx.config_repo.set_json(KEY, value, iso_utc(self.services.ctx.clock.now()))
        return value

    def _notes(self, notes: Any) -> dict[str, Any]:
        """Where her voice notes come from, checked: a voice of their own needs its
        connection (OpenAI) or the key saved here (ElevenLabs)."""
        if not isinstance(notes, dict) or set(notes) - NOTES_DEFAULT.keys():
            raise InvalidUsageError("Unknown voice note setting.")
        value = {**NOTES_DEFAULT, **notes}
        source = value["source"]
        if source not in NOTE_SOURCES:
            raise InvalidUsageError("Voice notes come from conversation, openai or elevenlabs.")
        if source == "conversation":
            return dict(NOTES_DEFAULT)
        if source == "elevenlabs":
            model = value["model"]
            if model is not None and (not isinstance(model, str) or not _MODEL_ID.match(model)):
                raise InvalidUsageError("Invalid ElevenLabs model.")
            voice = ELEVENLABS.voice(value["voice"])
            return {"source": source, "provider_id": None, "voice": voice, "model": model}
        ref = value["provider_id"]
        if ref is None:
            found = self.connections(GPT_LIVE.id)
            ref = found[0]["id"] if found else None
        elif not isinstance(ref, str) or not ref:
            raise InvalidUsageError("Invalid provider_id.")
        if ref is not None:
            ref = self.provider(GPT_LIVE.id, ref).id
        voice = value["voice"] if value["voice"] not in (None, "") else FALLBACK_VOICE
        if isinstance(voice, dict):
            voice = GPT_LIVE.voice(voice)  # a voice designed for GPT-Live
        elif voice not in REALTIME_VOICES:
            raise InvalidUsageError(f"OpenAI has no voice {voice!r} for voice notes.")
        return {"source": source, "provider_id": ref, "voice": voice, "model": None}

    def catalog(self) -> dict[str, Any]:
        """What Ajustes → Conversación offers: layers, their models and voices,
        prices, and the user's connections for each; and what her voice notes
        can use."""
        return {
            "layers": [
                {**spec.describe(), "connections": self.connections(spec.id)}
                for spec in LAYERS.values()
            ],
            "notes": {
                "sources": list(NOTE_SOURCES),
                "openai_voices": sorted(REALTIME_VOICES),
                "openai_default_voice": FALLBACK_VOICE,
                "elevenlabs_default_model": ELEVEN_DEFAULT_MODEL,
            },
        }
