# ruff: noqa: F811 - fixtures are imported by name
"""Her voice notes with a voice of their own (Ajustes → Conversación → Notas de voz)."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import httpx
import pytest

from rinari.shared.errors import InvalidUsageError
from rinari.voice import speak as speak_module
from rinari.voice.layers import ElevenLabsTransport
from rinari.voice.service import VoiceService
from rinari.voice.settings import VoiceSettings
from tests.unit.test_voice import Turns, voice_env  # noqa: F401 - fixture

VOICE = {"id": "abcdefghij0123456789", "name": "Sofía"}


def test_voice_notes_follow_the_conversation_until_the_owner_picks_another(voice_env):
    services, openai, _session = voice_env
    settings = VoiceSettings(services)
    assert settings.get()["notes"] == {
        "source": "conversation",
        "provider_id": None,
        "voice": None,
        "model": None,
    }
    # OpenAI: the first OpenAI connection and marin unless chosen.
    notes = settings.update({"notes": {"source": "openai"}})["notes"]
    assert notes == {"source": "openai", "provider_id": openai.id, "voice": "marin", "model": None}
    assert (
        settings.update({"notes": {"source": "openai", "voice": "cedar"}})["notes"]["voice"]
        == "cedar"
    )
    with pytest.raises(InvalidUsageError):
        settings.update({"notes": {"source": "openai", "voice": "luciernaga"}})  # GPT-Live only
    # ElevenLabs: a voice of the library and a model of the account; no connection id.
    notes = settings.update(
        {
            "notes": {
                "source": "elevenlabs",
                "voice": VOICE,
                "model": "eleven_v3",
                "provider_id": "x",
            }
        }
    )["notes"]
    assert notes == {
        "source": "elevenlabs",
        "provider_id": None,
        "voice": VOICE,
        "model": "eleven_v3",
    }
    for bad in (
        {"source": "elevenlabs", "model": "../v3"},
        {"source": "piper"},
        {"tone": "x"},
        "on",
    ):
        with pytest.raises(InvalidUsageError):
            settings.update({"notes": bad})
    # Back to the conversation's voice: nothing of the other is kept.
    assert settings.update({"notes": {"source": "conversation", "voice": VOICE}})["notes"] == {
        "source": "conversation",
        "provider_id": None,
        "voice": None,
        "model": None,
    }
    # The rest of the settings is untouched, and the catalog says what notes can use.
    assert settings.get()["layer"] == "gpt-live"
    catalog = settings.catalog()["notes"]
    assert catalog["sources"] == ["conversation", "openai", "elevenlabs"]
    assert "marin" in catalog["openai_voices"] and "luciernaga" not in catalog["openai_voices"]


def test_a_voice_note_uses_its_own_elevenlabs_voice_while_calls_stay_on_openai(
    voice_env, monkeypatch
):
    services, openai, _session = voice_env
    settings = VoiceSettings(services)
    settings.update({"enabled": True, "provider_id": openai.id})
    settings.set_key("elevenlabs", "sk-el")
    settings.update({"notes": {"source": "elevenlabs", "voice": VOICE, "model": "eleven_v3"}})
    calls = []

    class Http:
        def post(self, url, timeout=None, **kwargs):
            calls.append((url, kwargs))
            return SimpleNamespace(is_success=True, content=b"OggS-opus")

    said = speak_module.speak(services, "Ya quedó.", transports={"http": Http()})
    url, kwargs = calls[0]
    assert url.endswith(f"/v1/text-to-speech/{VOICE['id']}")
    assert kwargs["headers"]["xi-api-key"] == "sk-el"
    assert kwargs["json"] == {"text": "Ya quedó.", "model_id": "eleven_v3"}
    assert said["layer"] == "elevenlabs" and said["voice"] == "Sofía"
    assert settings.get()["layer"] == "gpt-live"


def test_a_voice_note_without_its_voice_says_where_to_choose_it(voice_env, monkeypatch):
    services, _openai, _session = voice_env
    settings = VoiceSettings(services)
    settings.set_key("elevenlabs", "sk-el")
    settings.update({"notes": {"source": "elevenlabs"}})
    with pytest.raises(speak_module.SpeakError) as raised:
        speak_module.speak(services, "Hola")
    assert raised.value.code == "SETUP" and "Voice notes" in raised.value.message


def test_listening_to_a_sample_uses_the_settings_as_they_are(voice_env, monkeypatch):
    services, _openai, _session = voice_env
    VoiceSettings(services).update({"notes": {"source": "openai", "voice": "coral"}})
    heard = []

    def fake_speak(svc, text, transports=None):
        heard.append(text)
        return {"data": b"OggSsample", "content_type": "audio/ogg", "voice": "coral"}

    monkeypatch.setattr(speak_module, "speak", fake_speak)
    voice = VoiceService(services, [].append, turns=Turns())
    sample = voice.notes_test({"language": "en"})
    assert heard == ["Hi, this is how my voice notes sound."]
    assert sample == {
        "mime": "audio/ogg",
        "data": base64.b64encode(b"OggSsample").decode(),
        "voice": "coral",
    }

    def refused(svc, text, transports=None):
        raise speak_module.SpeakError("SETUP", "Choose an OpenAI connection in Settings.")

    monkeypatch.setattr(speak_module, "speak", refused)
    with pytest.raises(InvalidUsageError) as raised:
        voice.notes_test({"language": "fr"})
    assert raised.value.details == {"reason": "voice_note_setup"}


def test_the_account_says_which_models_can_speak():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models" and request.headers["xi-api-key"] == "k"
        return httpx.Response(
            200,
            content=json.dumps(
                [
                    {"model_id": "eleven_v3", "name": "Eleven v3", "can_do_text_to_speech": True},
                    {"model_id": "scribe_v1", "name": "Scribe", "can_do_text_to_speech": False},
                    {"model_id": "../x", "can_do_text_to_speech": True},
                ]
            ),
        )

    transport = ElevenLabsTransport(httpx.Client(transport=httpx.MockTransport(handler)))
    assert transport.models("k") == [{"id": "eleven_v3", "name": "Eleven v3"}]
