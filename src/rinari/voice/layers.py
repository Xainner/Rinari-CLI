"""Voice layers: the ear and the mouth, never the brain.

A voice layer listens and speaks full duplex and hands every task to the
chat through delegation (idea-conversacion.md §2). Each provider is one
adapter here; the rest of the Engine talks to `VoiceLayer` only. GPT-Live is
the first. No retries that could open a second paid session.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from rinari.shared.errors import InvalidUsageError


class VoiceTransportError(Exception):
    """Deliberately excludes HTTP bodies, headers, SDP and websocket payloads."""


_VOICE_NAME = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")
_VOICE_ID = re.compile(r"^voice_[A-Za-z0-9_-]{1,120}$")


@dataclass(frozen=True)
class LayerSpec:
    id: str
    name: str
    product: str
    product_name: str
    models: tuple[str, ...]
    default_voice: str
    # Built-in voices by language, as the provider documents them.
    voices: dict[str, tuple[str, ...]]
    # US$ per minute: talking, and paused (connected, inference idle).
    price_active: float
    price_standby: float
    designed_voices: bool

    def voice(self, value: Any) -> Any:
        """A built-in voice name or a designed voice `{"id": "voice_…"}`."""
        if isinstance(value, str) and _VOICE_NAME.match(value):
            return value
        if (
            self.designed_voices
            and isinstance(value, dict)
            and set(value) == {"id"}
            and isinstance(value["id"], str)
            and _VOICE_ID.match(value["id"])
        ):
            return {"id": value["id"]}
        raise InvalidUsageError(f"Invalid voice for {self.name}.")

    def cost(self, active_seconds: float, standby_seconds: float = 0.0) -> float:
        return round(
            active_seconds / 60 * self.price_active + standby_seconds / 60 * self.price_standby, 6
        )

    def describe(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "product": self.product,
            "models": list(self.models),
            "default_voice": self.default_voice,
            "voices": {language: list(names) for language, names in self.voices.items()},
            "price_per_minute": {"active": self.price_active, "standby": self.price_standby},
            "designed_voices": self.designed_voices,
            "full_duplex": True,
        }


GPT_LIVE = LayerSpec(
    id="gpt-live",
    name="GPT-Live",
    product="openai",
    product_name="OpenAI",
    models=("gpt-live-1.1",),
    default_voice="marin",
    voices={
        "es": ("luciernaga", "calandria", "compas", "hornero", "destello"),
        "en": ("marin", "stone", "meridian"),
    },
    price_active=0.05,
    price_standby=0.02,
    designed_voices=True,
)

LAYERS: dict[str, LayerSpec] = {GPT_LIVE.id: GPT_LIVE}


def layer_for(layer: str) -> LayerSpec:
    try:
        return LAYERS[layer]
    except KeyError:
        raise InvalidUsageError("Unknown voice layer.") from None


class GptLiveTransport:
    """GPT-Live over WebRTC for media and a server-side control connection
    (`/attach`) for events and commands. The API key never leaves the Engine."""

    API = "https://api.openai.com/v1"

    def __init__(self, client: Any = None, connect: Any = None) -> None:
        self.client = client
        self.connect = connect

    def _post(self, path: str, secret: str, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {secret}", **kwargs.pop("headers", {})}
        try:
            if self.client is not None:
                response = self.client.post(self.API + path, headers=headers, timeout=15, **kwargs)
            else:
                with httpx.Client(timeout=15, follow_redirects=False) as client:
                    response = client.post(self.API + path, headers=headers, **kwargs)
        except httpx.HTTPError:
            raise VoiceTransportError("The voice service could not be reached.") from None
        if not response.is_success:
            raise VoiceTransportError(
                f"The voice service rejected the request (HTTP {response.status_code})."
            )
        return response

    def open(
        self,
        secret: str,
        *,
        model: str,
        sdp: str,
        instructions: str,
        voice: Any,
        history: list[dict[str, Any]],
        idle_timeout_s: int = 30,
    ) -> tuple[str, str]:
        """Create the session; returns its id and the SDP answer."""
        result = self._post(
            "/live/sessions",
            secret,
            json={
                "session": {
                    "model": model,
                    "store": False,
                    "instructions": instructions,
                    "delegation": {"type": "client"},
                    "audio": {"output": {"voice": voice}},
                    "input": history,
                    # Pause inference while nobody talks: billed as standby.
                    "idle_timeout_s": max(5, min(60, idle_timeout_s)),
                    "client": {
                        # The renderer only carries media: it cannot send
                        # instructions or results, and sees only its lifecycle.
                        "data_channel": {
                            "allowed_client_events": [],
                            "allowed_server_events": [
                                {"type": "session.closed"},
                                {"type": "session.started"},
                                {"type": "error"},
                            ],
                        }
                    },
                },
                "transport": {"type": "webrtc", "sdp": sdp},
            },
        ).json()
        try:
            remote_id, answer = result["session"]["id"], result["transport"]["sdp"]
            if not isinstance(remote_id, str) or not isinstance(answer, str):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise VoiceTransportError("The voice service answered something unexpected.") from None
        return remote_id, answer

    def attach(self, secret: str, remote_id: str) -> Any:
        from websockets.sync.client import connect

        try:
            return (self.connect or connect)(
                f"wss://api.openai.com/v1/live/sessions/{quote(remote_id, safe='')}/attach",
                additional_headers={"Authorization": f"Bearer {secret}"},
                open_timeout=5,
                close_timeout=1,
                max_size=2 * 1024 * 1024,
                max_queue=16,
                proxy=None,
            )
        except Exception:
            raise VoiceTransportError("The voice control connection could not attach.") from None

    def design_voice(self, secret: str, name: str, prompt: str) -> dict[str, Any]:
        """A voice designed from a description (prompt-to-voice). Free to create."""
        result = self._post(
            "/audio/voices",
            secret,
            json={"type": "prompt", "name": name[:80], "prompt": prompt[:2000]},
        ).json()
        voice_id = result.get("id") if isinstance(result, dict) else None
        if not isinstance(voice_id, str) or not _VOICE_ID.match(voice_id):
            raise VoiceTransportError("The voice service answered something unexpected.")
        return {"id": voice_id, "name": name[:80]}


def send(socket: Any, message: dict[str, Any]) -> None:
    socket.send(json.dumps(message, ensure_ascii=False))


def sdp_offer(value: Any) -> str:
    if not isinstance(value, str) or not value.startswith("v=0") or len(value) > 131072:
        raise InvalidUsageError("Invalid voice SDP offer.")
    return value
