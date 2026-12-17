"""A local model's `<think>…</think>` kept out of its answer (audit 2026-11, C4).

A chat-completions server without a reasoning parser sends the model's
thinking inside the content. It showed up as the answer, and an answer made
only of thinking escaped the empty-answer check. The leading block now goes
to `ModelRequest.reasoning_observer` while it streams and out of the final
content. Templates that open the block in the prompt send only `</think>`:
the final content drops what comes before it as well.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable

OPEN, CLOSE = "<think>", "</think>"
_CLOSED_LINE = re.compile(r"(?:^|\n)[ \t]*</think>[ \t]*(?:\n|$)")


def _held_suffix(text: str, tag: str) -> int:
    """How much of the end of `text` could be the start of `tag`."""
    for size in range(min(len(tag) - 1, len(text)), 0, -1):
        if tag.startswith(text[-size:]):
            return size
    return 0


class ThinkSplitter:
    def __init__(self, on_reasoning: Callable[[str], None] | None = None) -> None:
        self._on_reasoning = on_reasoning
        self._state = "start"  # start -> thinking -> answer
        self._buffer = ""
        self.removed = False

    def _reason(self, text: str) -> None:
        if text and self._on_reasoning is not None:
            with contextlib.suppress(Exception):
                self._on_reasoning(text)

    def feed(self, text: str) -> str:
        """The part of `text` that belongs to the answer."""
        if self._state == "answer":
            return text
        self._buffer += text
        if self._state == "start":
            stripped = self._buffer.lstrip()
            if not stripped or (OPEN.startswith(stripped) and stripped != OPEN):
                return ""  # nothing yet, or the tag may still be arriving
            if not stripped.startswith(OPEN):
                self._state = "answer"
                visible, self._buffer = self._buffer, ""
                return visible
            self._state, self._buffer, self.removed = "thinking", stripped[len(OPEN) :], True
        end = self._buffer.find(CLOSE)
        if end < 0:
            keep = _held_suffix(self._buffer, CLOSE)
            self._reason(self._buffer[: len(self._buffer) - keep])
            self._buffer = self._buffer[len(self._buffer) - keep :]
            return ""
        self._reason(self._buffer[:end])
        visible = self._buffer[end + len(CLOSE) :].lstrip()
        self._state, self._buffer = "answer", ""
        return visible

    def finish(self) -> str:
        """What is still held when the stream ends."""
        held, self._buffer = self._buffer, ""
        if self._state == "thinking":
            self._reason(held)  # cut while thinking: no answer at all
            return ""
        return held


def split_final(content: str) -> tuple[str, bool]:
    """(answer, removed) for a whole content."""
    stripped = content.lstrip()
    if stripped.startswith(OPEN):
        end = stripped.find(CLOSE)
        return (stripped[end + len(CLOSE) :].lstrip(), True) if end >= 0 else ("", True)
    # Opened by the template: `</think>` on a line of its own and no `<think>`
    # anywhere, so an answer that only mentions the tag is left alone.
    match = _CLOSED_LINE.search(content)
    if match is not None and OPEN not in content:
        return content[match.end() :].lstrip(), True
    return content, False
