"""audio.transcribe: Rinari listens to an audio file (plan 0.4.0 #36).

It uses the whisper.cpp engine and model the owner installed for dictation:
nothing new is downloaded. With it Rinari can check the lyrics of a song it
made, or what a voice recording says. Loud music lowers the accuracy.
"""

from __future__ import annotations

import contextlib
import time
from typing import Any

from rinari.artifacts.names import own_file
from rinari.tools.definition import (
    RISK_LOW,
    SIDE_EFFECT_NONE,
    ClassifiedAction,
    ToolContext,
    ToolDefinition,
    ToolErrorCode,
    ToolErrorInfo,
    ToolResult,
)

DESCRIPTION = (
    "Listen to an audio or video file and get what is said or sung, with the local "
    "dictation engine (whisper.cpp). Use it to check lyrics or a voice recording. "
    "timestamps=true returns segments with start_ms/end_ms. Loud music lowers accuracy."
)

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["path"],
    "properties": {
        "path": {"type": "string"},
        "language": {"type": "string", "description": "es, en… or auto"},
        "timestamps": {"type": "boolean"},
    },
}

_SETUP = {"NOT_INSTALLED", "MODEL_MISSING"}


def _fail(code: ToolErrorCode, message: str, details: dict | None = None) -> ToolResult:
    return ToolResult(
        ok=False,
        error=ToolErrorInfo(code=code, message=message, retryable=False),
        data=details,
    )


def _transcribe(arguments: dict, ctx: ToolContext) -> ToolResult:
    from rinari.speech.service import SpeechError
    from rinari.tools.native.fs import _resolve_read

    speech = getattr(ctx, "speech", None)
    if speech is None:
        return _fail(ToolErrorCode.DEPENDENCY_ERROR, "listening is not available here")
    path, error = _resolve_read(ctx, (arguments or {}).get("path"))
    if error is not None or path is None:
        return error or _fail(ToolErrorCode.NOT_FOUND, "no such file")
    language = (arguments or {}).get("language")
    if language is not None and not isinstance(language, str):
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "language must be a string")
    try:
        result = speech.transcribe_file(
            path, language=language or None, timestamps=bool((arguments or {}).get("timestamps"))
        )
    except SpeechError as exc:
        if exc.code in _SETUP:
            # The owner sees a card with the way to Settings → Dictation.
            sink = getattr(ctx, "activity_sink", None)
            if callable(sink):
                with contextlib.suppress(Exception):
                    sink(
                        "speech.setup_needed",
                        {"reason": exc.code, "tool": "audio.transcribe", "file": path.name},
                    )
            from rinari.engine_protocol.environments import place_hint

            return _fail(
                ToolErrorCode.DEPENDENCY_ERROR,
                f"{exc.message}. {place_hint(getattr(ctx, 'host', None), 'speech')}",
                {"speech_error": exc.code},
            )
        return _fail(ToolErrorCode.INVALID_ARGUMENT, exc.message, {"speech_error": exc.code})
    return ToolResult(ok=True, data={"file": path.name, **result})


def audio_tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name="audio.transcribe",
            description=DESCRIPTION,
            input_schema=INPUT_SCHEMA,
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_NONE,
            idempotent=True,
            handler=_transcribe,
            # A local read: whisper.cpp on this computer, no network, nothing
            # written. It follows the rules of reading the file (V2-5).
            classify=lambda arguments: ClassifiedAction(
                "fs.read", str((arguments or {}).get("path") or "")
            ),
            namespace="audio",
        )
    ]


SPEAK_DESCRIPTION = (
    "Say a text aloud in your voice (the one chosen in Settings → Conversation) and keep it "
    "as an audio file of this conversation, a voice note when possible. To answer a voice "
    "note in a channel, send it with channel.send_attachment and voice=true. Write it as "
    "it should be spoken: short, no code, links, lists or emoji."
)


class SpeakHost:
    """Binds audio.speak to one engine's services and conversation (None in the catalog)."""

    def __init__(self, services: Any = None, session_id: str = "") -> None:
        self.services = services
        self.session_id = session_id


def speak_tools(host: SpeakHost) -> list[ToolDefinition]:
    def handler(arguments: dict, ctx: ToolContext) -> ToolResult:
        from rinari.voice.speak import SpeakError, speak

        if host.services is None:
            return _fail(ToolErrorCode.DEPENDENCY_ERROR, "speaking is not available here")
        try:
            said = speak(host.services, str((arguments or {}).get("text") or ""))
        except SpeakError as exc:
            code = {
                "INVALID": ToolErrorCode.INVALID_ARGUMENT,
                "TOO_LONG": ToolErrorCode.INVALID_ARGUMENT,
                "TIMEOUT": ToolErrorCode.TIMEOUT,
            }.get(exc.code, ToolErrorCode.DEPENDENCY_ERROR)
            return _fail(code, exc.message, {"speak_error": exc.code})
        session_id = host.session_id or getattr(ctx, "session_id", "")
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(ctx.clock.now()))
        store = host.services.artifacts
        folder = store._storage_path(f"{session_id}/voice")
        record = store.create(
            session_id,
            "voice",
            own_file(folder, f"rinari-{stamp}{said['suffix']}").name,
            said["data"],
            content_type=said["content_type"],
            summary="Rinari's voice note",
            provenance="audio.speak",
        )
        return ToolResult(
            ok=True,
            data={
                "uri": record.uri(),
                "name": record.name,
                "bytes": record.byte_count,
                "voice_note": said["voice_note"],
                "voice": said["voice"],
                **({"note": said["note"]} if said.get("note") else {}),
            },
        )

    return [
        ToolDefinition(
            name="audio.speak",
            description=SPEAK_DESCRIPTION,
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["text"],
                "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 4000}},
            },
            risk=RISK_LOW,
            side_effects=SIDE_EFFECT_NONE,
            idempotent=False,
            handler=handler,
            # A paid request to the voice provider the owner chose: the policy
            # treats it like creating an image (full access does not ask).
            classify=lambda arguments: ClassifiedAction(
                "media.generate", target="a voice note in your voice"
            ),
            namespace="audio",
            always_loaded=False,
        )
    ]
