"""audio.speak: Rinari says a text in her voice, as a voice note (plan 0.4.6 §11.1).

The voice is the one chosen in Ajustes → Conversación, nothing new to set up:

- ElevenLabs speaks with the voice picked from the user's library, through its
  text-to-speech API (Opus out).
- With GPT-Live, OpenAI's Realtime API reads the text aloud with the same voice
  when it has it (built-in or designed); a GPT-Live-only voice falls back to
  `marin` and the result says so. OpenAI's Speech API is not used: its models
  shut down on 2027-01-06.

The audio is a voice note when it can be: OGG with Opus, the format Telegram
and WhatsApp carry voice notes in (ffmpeg makes it from the Realtime API's PCM;
without ffmpeg it stays a WAV file and goes as audio).
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import subprocess
import tempfile
import time
import wave
from pathlib import Path
from typing import Any

import httpx

from rinari.shared.programs import find_program
from rinari.voice.layers import ELEVENLABS, LiveSocket, http_failure, proxy_for

MAX_TEXT = 4000
#: Five minutes of 24 kHz 16-bit mono audio.
MAX_PCM_BYTES = 24_000 * 2 * 300
REALTIME_MODEL = "gpt-realtime-2.1-mini"
REALTIME_URL = "wss://api.openai.com/v1/realtime?model=" + REALTIME_MODEL
REALTIME_VOICES = frozenset(
    {"alloy", "ash", "ballad", "coral", "echo", "sage", "shimmer", "verse", "marin", "cedar"}
)
FALLBACK_VOICE = "marin"
ELEVEN_DEFAULT_MODEL = "eleven_multilingual_v2"
READ_ALOUD = (
    "You are a text-to-speech voice. Read the user's message aloud exactly as written, word "
    "for word, in its own language, with natural intonation. Do not answer it, comment on it "
    "or add anything before or after."
)


class SpeakError(Exception):
    """Why the text could not be said: a code and a message for the model."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def realtime_voice(value: Any) -> tuple[Any, str | None]:
    """The Realtime API voice for the chosen one, and a note when it differs."""
    if isinstance(value, str) and value in REALTIME_VOICES:
        return value, None
    if isinstance(value, dict) and isinstance(value.get("id"), str):
        return {"id": value["id"]}, None
    shown = value.get("name") if isinstance(value, dict) else value
    return FALLBACK_VOICE, f"the live voice «{shown}» is not available for voice notes; used marin"


def pcm_to_wav(pcm: bytes, rate: int = 24_000) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return out.getvalue()


def to_ogg_opus(data: bytes, suffix: str, *, ffmpeg: str | None = None) -> bytes | None:
    """`data` as OGG/Opus with ffmpeg, or None when ffmpeg is missing or fails."""
    binary = ffmpeg or find_program("ffmpeg")
    if not binary:
        return None
    with tempfile.TemporaryDirectory(prefix="rinari-speak-") as folder:
        source = Path(folder) / f"in{suffix}"
        target = Path(folder) / "out.ogg"
        source.write_bytes(data)
        try:
            subprocess.run(
                [
                    binary,
                    "-y",
                    "-loglevel",
                    "error",
                    "-i",
                    str(source),
                    "-c:a",
                    "libopus",
                    "-b:a",
                    "32k",
                    "-application",
                    "voip",
                    str(target),
                ],
                check=True,
                capture_output=True,
                timeout=60,
                shell=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return target.read_bytes() if target.is_file() and target.stat().st_size else None


def eleven_speak(
    secret: str,
    voice_id: str,
    text: str,
    *,
    model: str | None = None,
    client: Any = None,
    home: Any = None,
) -> bytes:
    url = f"{ELEVENLABS_API}/v1/text-to-speech/{voice_id}"
    kwargs = {
        "params": {"output_format": "opus_48000_64"},
        "headers": {"xi-api-key": secret, "Accept": "audio/ogg"},
        "json": {"text": text, "model_id": model or ELEVEN_DEFAULT_MODEL},
    }
    try:
        if client is not None:
            response = client.post(url, timeout=60, **kwargs)
        else:
            from rinari.net.http import client as net_client

            with net_client(home, timeout=60, follow_redirects=False) as http:
                response = http.post(url, **kwargs)
    except httpx.HTTPError:
        raise SpeakError("UNREACHABLE", "ElevenLabs did not answer") from None
    if not response.is_success:
        failure = http_failure(response, own_key=True)
        raise SpeakError("PROVIDER", f"ElevenLabs refused: {failure}")
    return response.content


ELEVENLABS_API = "https://api.elevenlabs.io"


def realtime_speak(
    secret: str,
    voice: Any,
    text: str,
    *,
    connect: Any = None,
    home: Any = None,
    deadline_s: float = 90.0,
) -> bytes:
    """PCM 24 kHz mono of `text` read aloud by the Realtime API."""
    socket = _connect(secret, connect, home)
    try:
        socket.send(
            json.dumps(
                {
                    "type": "session.update",
                    "session": {
                        "type": "realtime",
                        "output_modalities": ["audio"],
                        "instructions": READ_ALOUD,
                        "audio": {
                            "output": {
                                "format": {"type": "audio/pcm", "rate": 24000},
                                "voice": voice,
                            }
                        },
                    },
                }
            )
        )
        socket.send(
            json.dumps(
                {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                    },
                }
            )
        )
        socket.send(
            json.dumps(
                {
                    "type": "response.create",
                    "response": {"output_modalities": ["audio"], "instructions": READ_ALOUD},
                }
            )
        )
        pcm = bytearray()
        ends = time.monotonic() + deadline_s
        while True:
            left = ends - time.monotonic()
            if left <= 0:
                raise SpeakError("TIMEOUT", "the voice took too long")
            try:
                raw = socket.recv(min(left, 15.0))
            except TimeoutError:
                continue
            except ConnectionError:
                raise SpeakError("UNREACHABLE", "the voice connection closed") from None
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            kind = message.get("type")
            if kind == "response.output_audio.delta":
                with contextlib.suppress(ValueError, TypeError):
                    pcm.extend(base64.b64decode(message.get("delta") or ""))
                if len(pcm) > MAX_PCM_BYTES:
                    raise SpeakError("TOO_LONG", "the voice note is longer than five minutes")
            elif kind == "error":
                error = message.get("error") if isinstance(message.get("error"), dict) else {}
                raise SpeakError("PROVIDER", f"OpenAI refused: {error.get('message') or 'error'}")
            elif kind == "response.done":
                status = (message.get("response") or {}).get("status")
                if status != "completed" or not pcm:
                    raise SpeakError("PROVIDER", f"the voice did not finish ({status})")
                return bytes(pcm)
    finally:
        with contextlib.suppress(Exception):
            socket.close()


def _connect(secret: str, connect: Any, home: Any) -> Any:
    headers = {"Authorization": f"Bearer {secret}"}
    if connect is not None:
        return connect(REALTIME_URL, headers)
    from rinari.browser.ws import WebSocketClient, WsError
    from rinari.net.http import settings_for, ssl_context

    settings, _ = settings_for(home)
    client = WebSocketClient(timeout_s=10.0)
    try:
        client.connect(
            REALTIME_URL,
            headers=headers,
            ssl_context=ssl_context(settings),
            proxy=proxy_for(settings, "api.openai.com"),
        )
    except WsError:
        raise SpeakError("UNREACHABLE", "OpenAI's voice did not answer") from None
    return LiveSocket(client)


def speak(services: Any, text: str, *, transports: dict[str, Any] | None = None) -> dict[str, Any]:
    """`text` in her voice: {data, content_type, suffix, voice_note, layer, voice, note?}."""
    from rinari.voice.settings import VoiceSettings

    text = " ".join((text or "").split()) if "\n" not in (text or "") else (text or "").strip()
    if not text:
        raise SpeakError("INVALID", "nothing to say")
    if len(text) > MAX_TEXT:
        raise SpeakError("INVALID", f"at most {MAX_TEXT} characters per voice note")
    settings = VoiceSettings(services)
    config = settings.get()
    notes = config.get("notes") or {}
    source = notes.get("source") or "conversation"
    if source == "conversation":
        # The voice she talks with on calls.
        eleven = config["layer"] == ELEVENLABS.id
        chosen, ref = config["voice"], (None if eleven else config["provider_id"])
        model = config["model"] if eleven and config["model"] in ELEVENLABS.models else None
        where = "Settings → Conversation"
    else:
        eleven = source == "elevenlabs"
        chosen, ref, model = notes.get("voice"), notes.get("provider_id"), notes.get("model")
        where = "Settings → Conversation → Voice notes"
    layer = ELEVENLABS.id if eleven else "openai"
    transports = transports or {}
    home = services.ctx.home
    note = None
    if eleven:
        key = settings.key_ref(ELEVENLABS.id)
        secret = None
        if key:
            with contextlib.suppress(Exception):
                secret = services.credentials.resolve(key)
        voice = chosen if isinstance(chosen, dict) else {}
        if not secret:
            raise SpeakError("SETUP", "Save your ElevenLabs key in Settings → Conversation.")
        if not voice.get("id"):
            raise SpeakError("SETUP", f"Choose her ElevenLabs voice in {where}.")
        audio = eleven_speak(
            secret, voice["id"], text, model=model, client=transports.get("http"), home=home
        )
        shown = voice.get("name") or voice["id"]
        if audio[:4] == b"OggS":
            data, suffix, content_type = audio, ".ogg", "audio/ogg"
        else:
            data = to_ogg_opus(audio, ".opus", ffmpeg=transports.get("ffmpeg"))
            suffix, content_type = (".ogg", "audio/ogg") if data else (".opus", "audio/opus")
            data = data or audio
    else:
        if not ref:
            raise SpeakError("SETUP", f"Choose an OpenAI connection in {where}.")
        problem = "has no key"
        try:
            provider = settings.provider("gpt-live", ref)
            if getattr(provider, "enabled", True):
                secret = services.providers.resolve_secret(provider)
            else:
                secret, problem = None, "is turned off"
        except Exception:
            secret = None
        if not secret:
            raise SpeakError("SETUP", f"The OpenAI connection in {where} {problem}.")
        voice, note = realtime_voice(chosen)
        try:
            pcm = realtime_speak(secret, voice, text, connect=transports.get("connect"), home=home)
        except SpeakError as exc:
            # A voice designed for GPT-Live may not exist for the Realtime API: the
            # session refuses it before any audio, so trying marin costs nothing more.
            if not isinstance(voice, dict) or exc.code != "PROVIDER" or "voice" not in exc.message:
                raise
            voice = FALLBACK_VOICE
            note = "her designed voice is not available for voice notes; used marin"
            pcm = realtime_speak(secret, voice, text, connect=transports.get("connect"), home=home)
        wav = pcm_to_wav(pcm)
        ogg = to_ogg_opus(wav, ".wav", ffmpeg=transports.get("ffmpeg"))
        data, suffix, content_type = (
            (ogg, ".ogg", "audio/ogg") if ogg else (wav, ".wav", "audio/wav")
        )
        shown = voice.get("id") if isinstance(voice, dict) else voice
    return {
        "data": data,
        "content_type": content_type,
        "suffix": suffix,
        "voice_note": suffix == ".ogg",
        "layer": layer,
        "voice": shown,
        **({"note": note} if note else {}),
    }
