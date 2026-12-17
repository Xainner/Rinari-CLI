# ruff: noqa: F811
"""ElevenLabs as the second voice layer (idea-conversacion.md §5, V5) and the
voice description drafted from the Soul (V4). No network: a mock HTTP client
for the agent API and the app's relay played by the test."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from rinari.shared.errors import InvalidUsageError
from rinari.voice import suggest as suggest_module
from rinari.voice.layers import (
    DELEGATE_TOOL,
    ELEVENLABS,
    ElevenLabsTransport,
    MissingAgent,
    VoiceTransportError,
    failure_reason,
)
from rinari.voice.relay import MARK, RULES, RelaySocket, history_text
from rinari.voice.service import ELEVENLABS_AGENT, VoiceService
from rinari.voice.settings import VoiceSettings
from tests.unit.test_voice import Turns, _turn_on, until, voice_env  # noqa: F401  (fixture)

SIGNED = "wss://api.elevenlabs.io/v1/convai/conversation?agent_id=agent_1&conversation_signature=s"


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _relayed(emitted):
    return [
        message
        for frame in emitted
        if frame.get("event") == "voice.call.relay"
        for message in frame["payload"]["messages"]
    ]


# -- the relay: the layer's events ⇄ the ones the service handles ---------------


def test_the_relay_turns_the_layers_events_into_the_services():
    emitted, clock = [], Clock()
    socket = RelaySocket(emitted.append, "voice_1", clock=clock)
    socket.feed(
        [
            {
                "type": "conversation_initiation_metadata",
                "conversation_initiation_metadata_event": {"conversation_id": "conv_1"},
            },
            {
                "type": "user_transcript",
                "user_transcription_event": {"user_transcript": "Revisa la CI", "event_id": 1},
            },
            {
                "type": "user_transcript",
                "user_transcription_event": {"user_transcript": f"{MARK} greet", "event_id": 2},
            },
            {
                "type": "agent_response",
                "agent_response_event": {"agent_response": "Ya voy.", "event_id": 3},
            },
            {
                "type": "client_tool_call",
                "client_tool_call": {
                    "tool_name": DELEGATE_TOOL,
                    "tool_call_id": "tc_1",
                    "parameters": {"request": "CI"},
                },
            },
            {"type": "audio", "audio_event": {"audio_base_64": "AAAA", "event_id": 4}},
        ]
    )
    got = [json.loads(socket.recv(0.01)) for _ in range(4)]
    assert got[0] == {"type": "session.started", "remote_id": "conv_1"}
    # Rinari's own messages never come back as the owner's words; audio stays in the app.
    assert got[1] == {
        "type": "session.input_transcript.delta",
        "event_id": "el-u-1",
        "delta": "Revisa la CI ",
    }
    assert got[2]["type"] == "session.output_transcript.delta" and got[2]["delta"] == "Ya voy. "
    assert got[3] == {
        "type": "session.delegation.created",
        "event_id": "el-t-tc_1",
        "delegation": {"id": "tc_1", "target": "client"},
    }
    with pytest.raises(TimeoutError):
        socket.recv(0.01)


def test_the_relay_answers_the_tool_then_speaks_later_results_marked():
    emitted, clock = [], Clock()
    socket = RelaySocket(emitted.append, "voice_1", clock=clock)
    socket.feed(
        [
            {
                "type": "client_tool_call",
                "client_tool_call": {"tool_name": DELEGATE_TOOL, "tool_call_id": "tc_1"},
            }
        ]
    )
    socket.recv(0.01)
    socket.send(
        json.dumps(
            {"type": "session.thinking.append", "delegation_id": "tc_1", "content": "Started."}
        )
    )
    socket.send(
        json.dumps(
            {
                "type": "session.commentary.append",
                "delegation_id": "tc_1",
                "content": "Result: green.",
            }
        )
    )
    socket.send(
        json.dumps(
            {"type": "session.thinking.append", "delegation_id": None, "content": "Quiet note."}
        )
    )
    socket.send(
        json.dumps(
            {"type": "session.instructions.append", "delegation_id": None, "content": "Greet."}
        )
    )
    socket.send(json.dumps({"type": "session.input_audio.mute"}))
    assert _relayed(emitted) == [
        {
            "type": "client_tool_result",
            "tool_call_id": "tc_1",
            "result": "Started.",
            "is_error": False,
        },
        {"type": "user_message", "text": f"{MARK} Result: green."},
        {"type": "contextual_update", "text": f"{MARK} Quiet note."},
        {"type": "user_message", "text": f"{MARK} Greet."},
        {"type": "rinari.mute"},
    ]


def test_an_unanswered_or_unknown_tool_call_never_leaves_the_voice_waiting():
    emitted, clock = [], Clock()
    socket = RelaySocket(emitted.append, "voice_1", clock=clock)
    socket.feed(
        [
            {
                "type": "client_tool_call",
                "client_tool_call": {"tool_name": "other", "tool_call_id": "tc_x"},
            },
            {
                "type": "client_tool_call",
                "client_tool_call": {"tool_name": DELEGATE_TOOL, "tool_call_id": "tc_1"},
            },
        ]
    )
    socket.recv(0.01)
    assert _relayed(emitted)[0]["is_error"] is True
    clock.now += 3.5
    with pytest.raises(TimeoutError):
        socket.recv(0.01)
    assert _relayed(emitted)[-1] == {
        "type": "client_tool_result",
        "tool_call_id": "tc_1",
        "result": "Noted.",
        "is_error": False,
    }


def test_the_relay_counts_the_call_time_and_closes_without_the_apps_report():
    emitted, clock = [], Clock()
    socket = RelaySocket(emitted.append, "voice_1", clock=clock)
    socket.feed(
        [{"type": "conversation_initiation_metadata", "conversation_initiation_metadata_event": {}}]
    )
    socket.recv(0.01)
    clock.now += 16
    usage = json.loads(socket.recv(0.01))
    assert usage == {
        "type": "session.usage.updated",
        "usage": {"seconds": 16.0, "standby_seconds": 0.0},
    }
    socket.send(json.dumps({"type": "session.close"}))
    assert _relayed(emitted)[-1] == {"type": "rinari.close"}
    clock.now += 4
    closed = json.loads(socket.recv(0.01))
    assert closed["type"] == "session.closed" and closed["usage"]["seconds"] == 20.0
    with pytest.raises(ConnectionError):
        socket.recv(0.01)


def test_the_opening_history_becomes_prompt_text():
    text = history_text(
        [
            {"role": "user", "content": [{"type": "input_text", "text": "hola"}]},
            {"role": "assistant", "content": [{"type": "output_text", "text": "¿Seguimos?"}]},
            {"role": "developer", "content": [{"type": "input_text", "text": "Busy."}]},
        ]
    )
    assert text == "## Before this call\n\nOwner: hola\nYou: ¿Seguimos?\nRinari: Busy."
    assert history_text([]) == ""


# -- the agent API ------------------------------------------------------------


def _api(responses):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        key = (request.method, request.url.path)
        status, body = responses[key]
        return (
            httpx.Response(status, json=body)
            if isinstance(body, dict)
            else httpx.Response(status, content=body, headers={"content-type": "audio/mpeg"})
        )

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def test_the_agent_is_prepared_once_per_key_and_follows_the_model():
    client, seen = _api(
        {
            ("POST", "/v1/convai/tools"): (200, {"id": "tool_1"}),
            ("POST", "/v1/convai/agents/create"): (200, {"agent_id": "agent_1"}),
            ("PATCH", "/v1/convai/agents/agent_1"): (200, {"agent_id": "agent_1"}),
        }
    )
    transport = ElevenLabsTransport(client)
    state = transport.ensure_agent("sk-el", "eleven_flash_v2_5", None)
    assert state["agent_id"] == "agent_1" and state["tool_id"] == "tool_1"
    assert "sk-el" not in json.dumps(state)
    tool = json.loads(seen[0].content)["tool_config"]
    assert tool["type"] == "client" and tool["name"] == DELEGATE_TOOL and tool["expects_response"]
    agent = json.loads(seen[1].content)
    assert seen[1].headers["xi-api-key"] == "sk-el"
    assert agent["conversation_config"]["agent"]["prompt"]["tool_ids"] == ["tool_1"]
    assert agent["conversation_config"]["agent"]["first_message"] == ""
    assert agent["platform_settings"]["auth"] == {"enable_auth": True}
    overrides = agent["platform_settings"]["overrides"]["conversation_config_override"]
    assert overrides["agent"]["prompt"] == {"prompt": True} and overrides["tts"] == {
        "voice_id": True
    }
    # Same key and model: nothing is created again. Another model: one PATCH.
    assert transport.ensure_agent("sk-el", "eleven_flash_v2_5", state) == state
    assert len(seen) == 2
    moved = transport.ensure_agent("sk-el", "eleven_multilingual_v2", state)
    assert moved["model"] == "eleven_multilingual_v2" and seen[-1].method == "PATCH"
    # Another key (another account): a new agent.
    transport.ensure_agent("sk-other", "eleven_flash_v2_5", moved)
    assert len(seen) == 5


def test_a_signed_url_must_be_elevenlabs_websocket():
    client, _seen = _api(
        {("GET", "/v1/convai/conversation/get-signed-url"): (200, {"signed_url": SIGNED})}
    )
    assert ElevenLabsTransport(client).signed_url("k", "agent_1") == SIGNED
    for bad in ("https://api.elevenlabs.io/x", "wss://evil.example/elevenlabs.io"):
        client, _seen = _api(
            {("GET", "/v1/convai/conversation/get-signed-url"): (200, {"signed_url": bad})}
        )
        with pytest.raises(VoiceTransportError):
            ElevenLabsTransport(client).signed_url("k", "agent_1")
    client, _seen = _api(
        {("GET", "/v1/convai/conversation/get-signed-url"): (404, {"detail": "gone"})}
    )
    with pytest.raises(MissingAgent):
        ElevenLabsTransport(client).signed_url("k", "agent_1")


def test_the_library_voices_and_their_samples():
    client, _seen = _api(
        {
            ("GET", "/v1/voices"): (
                200,
                {
                    "voices": [
                        {
                            "voice_id": "abcdefghij0123456789",
                            "name": "Sofía",
                            "category": "cloned",
                            "labels": {"accent": "latino"},
                            "preview_url": "https://storage.example/s.mp3",
                        },
                        {"voice_id": "../bad", "name": "x"},
                    ]
                },
            ),
            ("GET", "/s.mp3"): (200, b"ID3audio"),
        }
    )
    transport = ElevenLabsTransport(client)
    voices = transport.voices("k")
    assert [v["id"] for v in voices] == ["abcdefghij0123456789"]
    assert voices[0]["labels"] == {"accent": "latino"}
    assert transport.preview(voices[0]["preview_url"]) == ("audio/mpeg", b"ID3audio")


# -- the key, the settings and a whole call -----------------------------------


def test_the_elevenlabs_key_lives_in_conversation_settings(voice_env):
    services, _openai, _session = voice_env
    settings = VoiceSettings(services)
    with pytest.raises(InvalidUsageError):
        settings.set_key("gpt-live", "sk")
    switched = settings.update({"layer": "elevenlabs"})
    assert switched["model"] == ELEVENLABS.models[0] and switched["voice"] == ""
    assert switched["provider_id"] is None
    settings.set_key("elevenlabs", "  sk-el  ")
    # Setting the key picks it as the layer's connection; the key itself is never shown.
    assert settings.get()["provider_id"] == "key:elevenlabs"
    assert "sk-el" not in json.dumps(settings.catalog())
    layer = next(x for x in settings.catalog()["layers"] if x["id"] == "elevenlabs")
    assert layer["connections"] == [{"id": "key:elevenlabs", "name": "ElevenLabs"}]
    assert layer["own_key"] and layer["account_voices"] and layer["media"] == "websocket"
    assert services.credentials.resolve(settings.key_ref("elevenlabs")) == "sk-el"
    voice = settings.update({"voice": {"id": "abcdefghij0123456789", "name": "Sofía"}})["voice"]
    assert voice == {"id": "abcdefghij0123456789", "name": "Sofía"}
    with pytest.raises(InvalidUsageError):
        settings.update({"voice": "marin"})
    settings.clear_key("elevenlabs")
    assert settings.get()["provider_id"] is None and settings.key_ref("elevenlabs") is None
    back = settings.update({"layer": "gpt-live"})
    assert back["model"] == "gpt-live-1.1" and back["voice"] == "marin"


class FakeElevenLabs:
    def __init__(self) -> None:
        self.prepared = []
        self.gone = False

    def ensure_agent(self, secret, model, state):
        self.prepared.append((secret, model, state))
        return {"key": "mark", "agent_id": "agent_1", "tool_id": "tool_1", "model": model}

    def signed_url(self, secret, agent_id):
        if self.gone:
            self.gone = False
            raise MissingAgent
        return SIGNED


def test_a_call_over_elevenlabs_delegates_and_speaks_through_the_relay(voice_env):
    services, _openai, session = voice_env
    settings = VoiceSettings(services)
    settings.update({"enabled": True, "layer": "elevenlabs"})
    settings.set_key("elevenlabs", "sk-el")
    settings.update({"voice": {"id": "abcdefghij0123456789", "name": "Sofía"}})
    emitted, turns, layer = [], Turns(), FakeElevenLabs()
    layer.gone = True  # deleted from the account: prepared again, once
    voice = VoiceService(services, emitted.append, turns=turns, elevenlabs=layer)
    call = voice.start({"request_id": "req_1", "session_id": session.id, "language": "es"})
    owner = {"call_id": call["id"], "request_id": "req_1"}
    until(lambda: voice.signaling(owner).get("url") == SIGNED)
    signal = voice.signaling(owner)
    assert signal["sdp"] is None and layer.prepared[0][0] == "sk-el"
    assert [state for _s, _m, state in layer.prepared] == [None, None]
    assert services.ctx.config_repo.get_json(ELEVENLABS_AGENT)["agent_id"] == "agent_1"
    override = signal["initiation"]["conversation_config_override"]
    assert signal["initiation"]["type"] == "conversation_initiation_client_data"
    assert RULES in override["agent"]["prompt"]["prompt"] and override["agent"]["language"] == "es"
    assert override["tts"] == {"voice_id": "abcdefghij0123456789"}

    voice.relay(
        {
            **owner,
            "events": [
                {
                    "type": "conversation_initiation_metadata",
                    "conversation_initiation_metadata_event": {"conversation_id": "conv_1"},
                }
            ],
        }
    )
    voice.client_ready(owner)
    until(
        lambda: (
            {
                "type": "user_message",
                "text": f"{MARK} The audio is ready: greet the owner in one short sentence, "
                "in your own way, fitting the local time of day.",
            }
            in _relayed(emitted)
        )
    )
    until(lambda: voice.get(owner)["remote_id"] == "conv_1")

    voice.relay(
        {
            **owner,
            "events": [
                {
                    "type": "user_transcript",
                    "user_transcription_event": {
                        "user_transcript": "Revisa si pasó la CI",
                        "event_id": 7,
                    },
                },
                {
                    "type": "client_tool_call",
                    "client_tool_call": {
                        "tool_name": DELEGATE_TOOL,
                        "tool_call_id": "tc_1",
                        "parameters": {"request": "CI"},
                    },
                },
            ],
        }
    )
    until(lambda: turns.started)
    assert turns.started[0]["message"].startswith("Revisa si pasó la CI")
    until(
        lambda: any(
            m.get("type") == "client_tool_result" and m["tool_call_id"] == "tc_1"
            for m in _relayed(emitted)
        )
    )
    turns.emit(
        "turn.completed", {"session_id": session.id, "turn_id": "turn_1", "content": "La CI pasó."}
    )
    until(
        lambda: {"type": "user_message", "text": f"{MARK} Result: La CI pasó."} in _relayed(emitted)
    )

    voice.hang_up_request(owner)
    until(lambda: {"type": "rinari.close"} in _relayed(emitted))
    voice.relay({**owner, "events": [{"type": "session.closed", "reason": "client"}]})
    until(lambda: voice.get(owner)["state"] == "closed")
    assert voice.get(owner)["provider_id"] == "key:elevenlabs"


def test_without_its_key_an_elevenlabs_call_says_so(voice_env):
    services, _openai, session = voice_env
    VoiceSettings(services).update({"enabled": True, "layer": "elevenlabs"})
    voice = VoiceService(services, [].append, turns=Turns(), elevenlabs=FakeElevenLabs())
    with pytest.raises(InvalidUsageError) as refused:
        voice.start({"request_id": "req_1", "session_id": session.id})
    assert refused.value.details["reason"] == "voice_no_layer_key"


# -- V4: a voice description from the Soul --------------------------------------


def test_the_voice_description_is_drafted_from_the_soul(voice_env, monkeypatch):
    services, _openai, session = voice_env
    asked = []

    class Caller:
        model_id = "brain-a"

        def invoke(self, request):
            asked.append(request)
            return SimpleNamespace(
                content='  "Una voz femenina joven, cálida y serena, con acento latino."  ',
                stop_reason=None,
            )

    monkeypatch.setattr(suggest_module, "_caller", lambda _services, _record: Caller())
    voice = VoiceService(services, [].append)
    got = voice.suggest_voice({"session_id": session.id, "language": "es"})
    assert got == {"description": "Una voz femenina joven, cálida y serena, con acento latino."}
    system, persona = asked[0].messages
    assert "in Spanish" in system.content and "not instructions" in system.content
    assert persona.content.strip() and asked[0].session_id == session.id

    monkeypatch.setattr(suggest_module, "_caller", lambda _services, _record: None)
    with pytest.raises(InvalidUsageError) as refused:
        voice.suggest_voice({"language": "en"})
    assert refused.value.details["reason"] == "voice_no_model"


def test_a_refused_layer_key_points_to_the_key_not_to_providers():
    """401/402/403 from the layer is about its own key or credits."""
    for status in (401, 402, 403):
        transport = ElevenLabsTransport(
            httpx.Client(transport=httpx.MockTransport(lambda _r, s=status: httpx.Response(s)))
        )
        with pytest.raises(VoiceTransportError) as failed:
            transport.voices("sk_test")
        assert failed.value.reason == "layer_key"
        assert failure_reason("error", str(failed.value)) == "layer_key"
    for status, reason in ((500, "unavailable"), (429, "unavailable"), (422, "rejected")):
        transport = ElevenLabsTransport(
            httpx.Client(transport=httpx.MockTransport(lambda _r, s=status: httpx.Response(s)))
        )
        with pytest.raises(VoiceTransportError) as failed:
            transport.voices("sk_test")
        assert failed.value.reason == reason
