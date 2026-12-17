"""Voice layers: the ear and the mouth, never the brain.

A voice layer listens and speaks full duplex and hands every task to the
chat through delegation (idea-conversacion.md §2). Each provider is one
adapter here; the rest of the Engine talks to `VoiceLayer` only. GPT-Live is
the first, ElevenLabs Agents the second. No retries that could open a second
paid session.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from rinari.browser.ws import WebSocketClient, WsError
from rinari.net.http import client as net_client
from rinari.net.http import settings_for, ssl_context
from rinari.shared.errors import InvalidUsageError

# Why a call or a voice request failed. The code reaches the app, which says it
# in the owner's language; the message stays for the log and the model.
FAILURES = {
    "unreachable": "The voice service could not be reached.",
    "rejected": "The voice service rejected the request",
    # A layer whose key is a provider connection (GPT-Live): 401 or 403.
    "key": "The voice service refused the connection's key",
    # 402, or a quota error: the account has to be topped up.
    "credits": "The voice service account has no credits left",
    # 429 or 5xx: busy or down for a moment; trying again later can work.
    "unavailable": "The voice service is busy or unavailable right now",
    # A layer whose key lives in Settings → Conversation (ElevenLabs).
    "layer_key": "The voice layer refused its key or has no credits",
    "unexpected": "The voice service answered something unexpected.",
    "attach": "The voice control connection could not attach.",
    "timeout": "The call did not connect in time.",
    "service": "The voice service reported an error.",
    "interrupted": "The call was interrupted.",
    "no_usage": "The call ended without its usage.",
    "final_usage": "The final usage did not arrive.",
    "restarted": "Engine restarted; reconnect explicitly to resume voice.",
}


def failure_reason(state: str, detail: str | None) -> str | None:
    """The code of a failed call's detail; None for a call that ended well."""
    if state not in ("error", "interrupted") or not detail:
        return None
    return next((code for code, text in FAILURES.items() if detail.startswith(text)), None)


class VoiceTransportError(Exception):
    """Deliberately excludes HTTP bodies, headers, SDP and websocket payloads."""

    def __init__(self, reason: str, suffix: str = "") -> None:
        self.reason = reason
        super().__init__(FAILURES[reason] + suffix)


def _out_of_credits(response: httpx.Response) -> bool:
    """A quota error in the body (`insufficient_quota`); the body never leaves."""
    try:
        body = response.json()
    except ValueError:
        return False
    error = body.get("error") if isinstance(body, dict) else None
    return isinstance(error, dict) and "insufficient_quota" in (
        error.get("code"),
        error.get("type"),
    )


def http_failure(response: httpx.Response, *, own_key: bool = False) -> VoiceTransportError:
    """What a failed HTTP answer means for the user. `own_key`: the key lives in
    Settings → Conversation, not in a provider connection."""
    status = response.status_code
    suffix = f" (HTTP {status})."
    if own_key and status in (401, 402, 403):
        return VoiceTransportError("layer_key", suffix)
    if status in (401, 403):
        return VoiceTransportError("key", suffix)
    if status == 402 or (status == 429 and _out_of_credits(response)):
        return VoiceTransportError("credits", suffix)
    if status == 429 or status >= 500:
        return VoiceTransportError("unavailable", suffix)
    return VoiceTransportError("rejected", suffix)


_VOICE_NAME = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")
_VOICE_ID = re.compile(r"^voice_[A-Za-z0-9_-]{1,120}$")
# A voice of the user's own library (ElevenLabs voice ids).
_ACCOUNT_VOICE = re.compile(r"^[A-Za-z0-9]{10,40}$")
_MODEL_ID = re.compile(r"^[a-z0-9_]{1,64}$")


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
    # How the app carries the media: WebRTC to the layer, or the layer's own
    # WebSocket whose events the app relays to the Engine.
    media: str = "webrtc"
    # The key is kept in Ajustes → Conversación, not as a model provider.
    own_key: bool = False
    # The voices are the user's library at the provider, listed live.
    account_voices: bool = False

    def voice(self, value: Any) -> Any:
        """A built-in voice name, a designed voice `{"id": "voice_…"}`, or a voice
        of the user's library `{"id", "name"}` ("" keeps the layer's default)."""
        if self.account_voices:
            if value in ("", None):
                return ""
            if (
                isinstance(value, dict)
                and set(value) <= {"id", "name"}
                and isinstance(value.get("id"), str)
                and _ACCOUNT_VOICE.match(value["id"])
            ):
                name = value.get("name")
                kept = {"id": value["id"]}
                if isinstance(name, str) and name.strip():
                    kept["name"] = name.strip()[:80]
                return kept
            raise InvalidUsageError(f"Invalid voice for {self.name}.")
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
            "media": self.media,
            "own_key": self.own_key,
            "account_voices": self.account_voices,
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

ELEVENLABS = LayerSpec(
    id="elevenlabs",
    name="ElevenLabs",
    product="elevenlabs",
    product_name="ElevenLabs",
    # Text-to-speech models of its agents that speak Spanish and English.
    models=("eleven_flash_v2_5", "eleven_turbo_v2_5", "eleven_multilingual_v2"),
    default_voice="",
    voices={},
    # US$ per call minute beyond the plan's included minutes (elevenlabs.io/
    # pricing/agents, read 2026-12-16); its LLM is billed apart, at cost.
    price_active=0.08,
    price_standby=0.08,
    designed_voices=False,
    media="websocket",
    own_key=True,
    account_voices=True,
)

LAYERS: dict[str, LayerSpec] = {GPT_LIVE.id: GPT_LIVE, ELEVENLABS.id: ELEVENLABS}


def layer_for(layer: str) -> LayerSpec:
    try:
        return LAYERS[layer]
    except KeyError:
        raise InvalidUsageError("Unknown voice layer.") from None


class GptLiveTransport:
    """GPT-Live over WebRTC for media and a server-side control connection
    (`/attach`) for events and commands. The API key never leaves the Engine."""

    API = "https://api.openai.com/v1"

    def __init__(self, client: Any = None, connect: Any = None, *, home: Any = None) -> None:
        self.client = client
        self.connect = connect
        #: The Engine's home: its network settings (proxy, certificates) apply.
        self.home = home

    def _post(self, path: str, secret: str, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {secret}", **kwargs.pop("headers", {})}
        try:
            if self.client is not None:
                response = self.client.post(self.API + path, headers=headers, timeout=15, **kwargs)
            else:
                with net_client(self.home, timeout=15, follow_redirects=False) as client:
                    response = client.post(self.API + path, headers=headers, **kwargs)
        except httpx.HTTPError:
            raise VoiceTransportError("unreachable") from None
        if not response.is_success:
            raise http_failure(response)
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
            raise VoiceTransportError("unexpected") from None
        return remote_id, answer

    def attach(self, secret: str, remote_id: str) -> Any:
        """The control connection, over the Engine's own WebSocket client with
        the user's network settings. Returns something with send/recv/close."""
        url = f"wss://api.openai.com/v1/live/sessions/{quote(remote_id, safe='')}/attach"
        headers = {"Authorization": f"Bearer {secret}"}
        if self.connect is not None:
            return self.connect(url, headers)
        settings, _ = settings_for(self.home)
        client = WebSocketClient(timeout_s=5.0)
        try:
            client.connect(
                url,
                headers=headers,
                ssl_context=ssl_context(settings),
                proxy=proxy_for(settings, "api.openai.com"),
            )
        except WsError:
            raise VoiceTransportError("attach") from None
        return LiveSocket(client)

    def design_voice(self, secret: str, name: str, prompt: str) -> dict[str, Any]:
        """A voice designed from a description (prompt-to-voice). Free to create."""
        result = self._post(
            "/audio/voices",
            secret,
            json={"type": "prompt", "name": name[:80], "prompt": prompt[:2000]},
        ).json()
        voice_id = result.get("id") if isinstance(result, dict) else None
        if not isinstance(voice_id, str) or not _VOICE_ID.match(voice_id):
            raise VoiceTransportError("unexpected")
        return {"id": voice_id, "name": name[:80]}


class MissingAgent(Exception):
    """The agent the Engine prepared is gone from the user's account."""


# The one tool of the ElevenLabs agent: every task goes to the chat.
DELEGATE_TOOL = "delegate"
_TOOL_CONFIG = {
    "type": "client",
    "name": DELEGATE_TOOL,
    "description": (
        "Hand a task to the chat that does the work: anything that needs facts you do not "
        "have, any action, or the owner's chats, files, PC or schedule. It answers at once "
        "that the work started; the result comes later in a message that starts with "
        "[rinari]."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "request": {
                "type": "string",
                "description": "What the owner asked, close to their own words.",
            }
        },
        "required": ["request"],
    },
    "expects_response": True,
    "response_timeout_secs": 20,
}
_AGENT_PROMPT = (
    "You are a voice. The instructions for each call arrive when it starts; until then, "
    "say only that the call is connecting."
)


class ElevenLabsTransport:
    """ElevenLabs Agents. The Engine prepares one agent in the user's account
    (with the `delegate` client tool and per-call overrides allowed) and signs
    each call; the app carries the media over the signed WebSocket and relays
    its events. The API key never leaves the Engine."""

    API = "https://api.elevenlabs.io"
    MAX_PREVIEW = 3 * 1024 * 1024

    def __init__(self, client: Any = None, *, home: Any = None) -> None:
        self.client = client
        self.home = home

    def _call(self, method: str, url: str, secret: str | None, **kwargs: Any) -> httpx.Response:
        headers = {**({"xi-api-key": secret} if secret else {}), **kwargs.pop("headers", {})}
        if not url.startswith("https://"):
            url = self.API + url
        try:
            if self.client is not None:
                response = self.client.request(method, url, headers=headers, timeout=15, **kwargs)
            else:
                with net_client(self.home, timeout=15, follow_redirects=False) as client:
                    response = client.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError:
            raise VoiceTransportError("unreachable") from None
        if response.status_code == 404 and "/convai/" in url:
            raise MissingAgent
        if not response.is_success:
            raise http_failure(response, own_key=True)
        return response

    @staticmethod
    def key_mark(secret: str) -> str:
        """Which key prepared an agent, without keeping the key."""
        return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]

    def ensure_agent(self, secret: str, model: str, state: Any) -> dict[str, Any]:
        """The agent for this key, created the first time and kept on the chosen
        text-to-speech model. `state` is what the last call stored."""
        mark = self.key_mark(secret)
        if isinstance(state, dict) and state.get("key") == mark and state.get("agent_id"):
            if state.get("model") != model:
                self._call(
                    "PATCH",
                    f"/v1/convai/agents/{quote(state['agent_id'], safe='')}",
                    secret,
                    json={"conversation_config": {"tts": {"model_id": model}}},
                )
                state = {**state, "model": model}
            return state
        tool = self._call("POST", "/v1/convai/tools", secret, json={"tool_config": _TOOL_CONFIG})
        tool_id = _field(tool, "id", "tool_id")
        agent = self._call(
            "POST",
            "/v1/convai/agents/create",
            secret,
            json={
                "name": "Rinari",
                "conversation_config": {
                    "agent": {
                        # Silent until the Engine asks for the greeting.
                        "first_message": "",
                        "language": "es",
                        "prompt": {"prompt": _AGENT_PROMPT, "tool_ids": [tool_id]},
                    },
                    "tts": {"model_id": model, "agent_output_audio_format": "pcm_16000"},
                    "asr": {"user_input_audio_format": "pcm_16000"},
                    "conversation": {"max_duration_seconds": 3600},
                },
                "platform_settings": {
                    # Only a call the Engine signed can start.
                    "auth": {"enable_auth": True},
                    "overrides": {
                        "conversation_config_override": {
                            "agent": {
                                "first_message": True,
                                "language": True,
                                "prompt": {"prompt": True},
                            },
                            "tts": {"voice_id": True},
                        }
                    },
                },
            },
        )
        agent_id = _field(agent, "agent_id")
        return {"key": mark, "agent_id": agent_id, "tool_id": tool_id, "model": model}

    def signed_url(self, secret: str, agent_id: str) -> str:
        """A WebSocket URL for one conversation, valid 15 minutes to start."""
        url = _field(
            self._call(
                "GET",
                "/v1/convai/conversation/get-signed-url",
                secret,
                params={"agent_id": agent_id},
            ),
            "signed_url",
        )
        parsed = urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "wss" or not (
            host == "elevenlabs.io" or host.endswith(".elevenlabs.io")
        ):
            raise VoiceTransportError("unexpected")
        return url

    def voices(self, secret: str) -> list[dict[str, Any]]:
        """The user's voice library: premade, cloned and designed voices."""
        try:
            items = self._call("GET", "/v1/voices", secret).json().get("voices")
        except (ValueError, AttributeError):
            raise VoiceTransportError("unexpected") from None
        found = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            voice_id, name = item.get("voice_id"), item.get("name")
            if not isinstance(voice_id, str) or not _ACCOUNT_VOICE.match(voice_id):
                continue
            labels = item.get("labels") if isinstance(item.get("labels"), dict) else {}
            preview = item.get("preview_url")
            found.append(
                {
                    "id": voice_id,
                    "name": str(name or voice_id)[:80],
                    "category": str(item.get("category") or "")[:40],
                    "labels": {
                        str(k)[:40]: str(v)[:60]
                        for k, v in labels.items()
                        if isinstance(v, (str, int, float))
                    },
                    "preview_url": preview
                    if isinstance(preview, str) and preview.startswith("https://")
                    else None,
                }
            )
        return found

    def models(self, secret: str) -> list[dict[str, str]]:
        """The text-to-speech models the user's account offers, as ElevenLabs lists
        them: new ones appear without a release."""
        try:
            items = self._call("GET", "/v1/models", secret).json()
        except (ValueError, AttributeError):
            raise VoiceTransportError("unexpected") from None
        found = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or item.get("can_do_text_to_speech") is not True:
                continue
            model_id = item.get("model_id")
            if isinstance(model_id, str) and _MODEL_ID.match(model_id):
                found.append({"id": model_id, "name": str(item.get("name") or model_id)[:80]})
        return found

    def preview(self, url: str) -> tuple[str, bytes]:
        """A voice's sample, fetched by the Engine so the app needs no remote media."""
        response = self._call("GET", url, None)
        data = response.content
        if len(data) > self.MAX_PREVIEW:
            raise VoiceTransportError("unexpected")
        mime = response.headers.get("content-type", "audio/mpeg").split(";")[0].strip()
        if not mime.startswith("audio/"):
            raise VoiceTransportError("unexpected")
        return mime, data


def _field(response: httpx.Response, *names: str) -> str:
    try:
        data = response.json()
    except ValueError:
        raise VoiceTransportError("unexpected") from None
    for name in names:
        value = data.get(name) if isinstance(data, dict) else None
        if isinstance(value, str) and value and len(value) <= 4096:
            return value
    raise VoiceTransportError("unexpected")


class LiveSocket:
    """Text frames of a control connection. `recv` raises TimeoutError when
    nothing arrived in time and ConnectionError when the peer closed."""

    def __init__(self, client: WebSocketClient) -> None:
        self._client = client

    def send(self, text: str) -> None:
        try:
            self._client.send(text)
        except WsError as exc:
            raise ConnectionError(exc.code) from None

    def recv(self, timeout: float) -> str:
        try:
            message = self._client.recv(timeout_s=timeout)
        except WsError as exc:
            if exc.code == "WS_TIMEOUT":
                raise TimeoutError from None
            raise ConnectionError(exc.code) from None
        if message is None:
            raise ConnectionError("closed")
        return message

    def close(self) -> None:
        self._client.close()


def proxy_for(settings: Any, host: str) -> str | None:
    """The proxy a WebSocket to `host` goes through, as the user set it: none,
    their manual http proxy (unless bypassed) or the system's https proxy."""
    if settings.proxy == "none":
        return None
    if settings.proxy == "manual":
        if not settings.proxy_url or host in settings.proxy_bypass:
            return None
        return (
            settings.proxy_url if settings.proxy_url.startswith(("http://", "https://")) else None
        )
    if urllib.request.proxy_bypass(host):
        return None
    found = urllib.request.getproxies().get("https")
    return found if found and found.startswith(("http://", "https://")) else None


def send(socket: Any, message: dict[str, Any]) -> None:
    socket.send(json.dumps(message, ensure_ascii=False))


def sdp_offer(value: Any) -> str:
    if not isinstance(value, str) or not value.startswith("v=0") or len(value) > 131072:
        raise InvalidUsageError("Invalid voice SDP offer.")
    return value
