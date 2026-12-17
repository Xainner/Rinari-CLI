"""Voice notes are read when they arrive (plan 0.4.6 §11.1).

A host marks an audio attachment that came as a voice note (`voice: true`; the
Gateway does for a message that is only voice). Preparing the message leaves a
mark where its words go; the turn's own thread listens to it with the
dictation engine before the model is called, so the request thread is never
held by whisper.cpp. The model then gets what was said with the file instead
of having to call audio.transcribe. When it cannot be listened to here, the
mark says so and the model can still try.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

#: Longest voice note listened to on arrival; a longer one waits for the model.
MAX_VOICE_SECONDS = 15 * 60
_MARK = "⟦voice-note:{uri}⟧"
_MARKS = re.compile("⟦voice-note:(artifact://[^⟧\\s]+)⟧")
UNHEARD = "[It could not be listened to here: audio.transcribe can try with the file above.]"


def mark_voice_notes(attachments: list[Any], prepared: list[Any]) -> list[Any]:
    """`prepared` (same order as `attachments`) with a mark as each voice note's text."""
    out = list(prepared)
    for index, (item, ready) in enumerate(zip(attachments, prepared, strict=False)):
        if not (isinstance(item, dict) and item.get("voice") is True) or ready.kind != "audio":
            continue
        duration = ready.options.get("duration_s")
        if isinstance(duration, (int, float)) and duration > MAX_VOICE_SECONDS:
            continue
        out[index] = dataclasses.replace(ready, extracted_text=_MARK.format(uri=ready.source.uri()))
    return out


def has_voice_notes(message: str) -> bool:
    return "⟦voice-note:" in (message or "")


def listen_to_voice_notes(store: Any, speech: Any, session_id: str, message: str) -> str:
    """The message with each mark replaced by what that voice note says."""

    def heard(match: re.Match[str]) -> str:
        uri = match.group(1)
        if speech is None or not uri.startswith(f"artifact://{session_id}/"):
            return UNHEARD
        try:
            record = store.meta(uri)
            result = speech.transcribe_file(store._storage_path(record.storage_path))
        except Exception as exc:  # not installed here, no model, a file it cannot read
            logger.info(
                "a voice note was not listened to on arrival: %s",
                getattr(exc, "code", type(exc).__name__),
            )
            return UNHEARD
        text = " ".join(str(result.get("text") or "").split())
        if not text:
            return "[The voice note has no words that could be heard.]"
        return f"[What the voice note says, heard on arrival:]\n{text}"

    return _MARKS.sub(heard, message)
