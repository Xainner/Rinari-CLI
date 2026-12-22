# ruff: noqa: F811 - the services fixture is imported by name
"""audio.speak: her voice notes, with the voice of Conversación (plan 0.4.6 §11.1)."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest

from rinari.tools.native.audio import SpeakHost, speak_tools
from rinari.voice import speak as speak_module
from rinari.voice.settings import VoiceSettings
from rinari.voice.speak import SpeakError, realtime_voice, speak
from tests.unit.test_engine_turns import services  # noqa: F401 - fixture

PCM = b"\x01\x00" * 2400


class Socket:
    def __init__(self, replies):
        self.sent: list[dict] = []
        self.replies = list(replies)
        self.closed = False

    def send(self, text):
        self.sent.append(json.loads(text))

    def recv(self, timeout):
        if not self.replies:
            raise ConnectionError("closed")
        return json.dumps(self.replies.pop(0))

    def close(self):
        self.closed = True


def _openai(services, monkeypatch, voice="marin"):
    config = {
        **VoiceSettings(services).get(),
        "layer": "gpt-live",
        "provider_id": "prv_1",
        "voice": voice,
    }
    monkeypatch.setattr(VoiceSettings, "get", lambda self: config)
    monkeypatch.setattr(VoiceSettings, "provider", lambda self, layer, ref: SimpleNamespace(id=ref))
    monkeypatch.setattr(services.providers, "resolve_secret", lambda provider: "sk-test")


def _answered(chunks=(PCM,)):
    replies = [{"type": "session.created"}]
    replies += [
        {"type": "response.output_audio.delta", "delta": base64.b64encode(c).decode()}
        for c in chunks
    ]
    return Socket([*replies, {"type": "response.done", "response": {"status": "completed"}}])


def test_openai_reads_the_text_aloud_with_her_voice(services, monkeypatch) -> None:
    _openai(services, monkeypatch, voice="cedar")
    socket = _answered()
    opened = []
    monkeypatch.setattr(
        speak_module, "to_ogg_opus", lambda data, suffix, ffmpeg=None: b"OggS" + data[:8]
    )
    said = speak(
        services,
        "Ya llegué, todo bien.",
        transports={"connect": lambda url, headers: opened.append((url, headers)) or socket},
    )
    url, headers = opened[0]
    assert (
        url.endswith("model=gpt-realtime-2.1-mini") and headers["Authorization"] == "Bearer sk-test"
    )
    session = socket.sent[0]["session"]
    assert session["type"] == "realtime" and session["output_modalities"] == ["audio"]
    assert session["audio"]["output"] == {
        "format": {"type": "audio/pcm", "rate": 24000},
        "voice": "cedar",
    }
    assert socket.sent[1]["item"]["content"] == [
        {"type": "input_text", "text": "Ya llegué, todo bien."}
    ]
    assert socket.sent[2]["type"] == "response.create" and socket.closed
    assert (
        said["voice_note"] is True and said["suffix"] == ".ogg" and said["data"].startswith(b"OggS")
    )
    assert "note" not in said


def test_without_ffmpeg_the_voice_note_goes_as_a_wav(services, monkeypatch) -> None:
    _openai(services, monkeypatch, voice="luciernaga")
    monkeypatch.setattr(speak_module, "to_ogg_opus", lambda *args, **kwargs: None)
    socket = _answered()
    said = speak(services, "Hola", transports={"connect": lambda url, headers: socket})
    assert said["suffix"] == ".wav" and said["voice_note"] is False
    assert said["data"][:4] == b"RIFF"
    # A GPT-Live-only voice falls back to one the Realtime API has, and says so.
    assert socket.sent[0]["session"]["audio"]["output"]["voice"] == "marin"
    assert "luciernaga" in said["note"]


def test_a_designed_voice_is_used_as_is() -> None:
    assert realtime_voice({"id": "voice_123"}) == ({"id": "voice_123"}, None)
    assert realtime_voice("marin") == ("marin", None)


def test_a_designed_voice_the_realtime_api_lacks_falls_back_to_marin(services, monkeypatch) -> None:
    _openai(services, monkeypatch, voice={"id": "voice_gptlive"})
    monkeypatch.setattr(speak_module, "to_ogg_opus", lambda *args, **kwargs: None)
    refused = Socket([{"type": "error", "error": {"message": "Unknown voice: voice_gptlive"}}])
    sockets = [refused, _answered()]
    said = speak(services, "Hola", transports={"connect": lambda url, headers: sockets.pop(0)})
    assert refused.sent[0]["session"]["audio"]["output"]["voice"] == {"id": "voice_gptlive"}
    assert said["voice"] == "marin" and "designed voice" in said["note"]


def test_openai_refusing_says_why(services, monkeypatch) -> None:
    _openai(services, monkeypatch)
    socket = Socket([{"type": "error", "error": {"message": "insufficient_quota"}}])
    with pytest.raises(SpeakError) as raised:
        speak(services, "Hola", transports={"connect": lambda url, headers: socket})
    assert raised.value.code == "PROVIDER" and "insufficient_quota" in raised.value.message


def test_elevenlabs_speaks_with_the_chosen_voice(services, monkeypatch) -> None:
    config = {
        **VoiceSettings(services).get(),
        "layer": "elevenlabs",
        "provider_id": "key:elevenlabs",
        "voice": {"id": "AbC123", "name": "Aerisita"},
        "model": "eleven_flash_v2_5",
    }
    monkeypatch.setattr(VoiceSettings, "get", lambda self: config)
    monkeypatch.setattr(VoiceSettings, "key_ref", lambda self, layer: "cred_1")
    monkeypatch.setattr(services.credentials, "resolve", lambda ref: "xi-test")
    calls = []

    class Http:
        def post(self, url, timeout=None, **kwargs):
            calls.append((url, kwargs))
            return SimpleNamespace(is_success=True, content=b"OggS-opus")

    said = speak(services, "Te escucho.", transports={"http": Http()})
    url, kwargs = calls[0]
    assert url == "https://api.elevenlabs.io/v1/text-to-speech/AbC123"
    assert kwargs["headers"]["xi-api-key"] == "xi-test"
    assert kwargs["params"] == {"output_format": "opus_48000_64"}
    assert kwargs["json"] == {"text": "Te escucho.", "model_id": "eleven_flash_v2_5"}
    assert said["voice"] == "Aerisita" and said["voice_note"] is True


def test_no_voice_set_up_is_said_plainly(services, monkeypatch) -> None:
    config = {**VoiceSettings(services).get(), "layer": "gpt-live", "provider_id": None}
    monkeypatch.setattr(VoiceSettings, "get", lambda self: config)
    tool = speak_tools(SpeakHost(services, "ses_x"))[0]
    result = tool.handler({"text": "hola"}, SimpleNamespace(session_id="ses_x"))
    assert not result.ok and "Settings → Conversation" in result.error.message


def test_the_tool_keeps_the_voice_note_in_the_conversation(services, monkeypatch) -> None:
    _openai(services, monkeypatch)
    monkeypatch.setattr(
        speak_module, "to_ogg_opus", lambda data, suffix, ffmpeg=None: b"OggS" + data[:8]
    )
    socket = _answered()
    real = speak_module.speak
    monkeypatch.setattr(
        speak_module,
        "speak",
        lambda svc, text: real(svc, text, transports={"connect": lambda url, headers: socket}),
    )
    session_id = "ses_voice"
    tool = speak_tools(SpeakHost(services, session_id))[0]
    result = tool.handler({"text": "Listo, ya está."}, SimpleNamespace(clock=services.ctx.clock))
    assert result.ok, result.error
    assert result.data["voice_note"] is True and result.data["name"].endswith(".ogg")
    assert services.artifacts.get(result.data["uri"]).startswith(b"OggS")


def test_two_voice_notes_of_the_same_second_are_two_files(services, monkeypatch) -> None:
    said = iter([b"OggS one", b"OggS two"])
    monkeypatch.setattr(
        speak_module,
        "speak",
        lambda svc, text: {
            "data": next(said),
            "suffix": ".ogg",
            "content_type": "audio/ogg",
            "voice_note": True,
            "voice": "marin",
        },
    )
    tool = speak_tools(SpeakHost(services, "ses_voice"))[0]
    ctx = SimpleNamespace(clock=SimpleNamespace(now=lambda: 1_700_000_000.0))
    notes = [tool.handler({"text": text}, ctx).data["uri"] for text in ("uno", "dos")]
    assert [services.artifacts.get(uri) for uri in notes] == [b"OggS one", b"OggS two"]
