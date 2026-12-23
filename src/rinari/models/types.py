"""Normalized model runtime types (harness.md sections 28, 81, 82).

Every provider family normalizes into these types so session state stays
provider-independent: none of these values carry provider-specific thread or
response identifiers (harness.md section 28). Those may be cached elsewhere
as metadata at most.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from uuid import uuid4

ROLE_SYSTEM = "system"
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_TOOL = "tool"
# Source of the harness note that closes every request with the volatile
# prompt segments (prompts/assembler.py). Never persisted; provider adapters
# keep their prompt-cache breakpoints before it.
TURN_CONTEXT_SOURCE = "turn-context"

STOP_END_TURN = "end_turn"
STOP_TOOL_CALLS = "tool_calls"
STOP_MAX_TOKENS = "max_tokens"


class StopReason(StrEnum):
    END_TURN = STOP_END_TURN
    TOOL_CALLS = STOP_TOOL_CALLS
    MAX_TOKENS = STOP_MAX_TOKENS


@dataclass(frozen=True, slots=True)
class ToolCall:
    """A model-requested tool invocation. Arguments are already parsed."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    # Set when the wire arguments were not valid JSON (or not an object):
    # arguments stays {} and the tool must NOT execute.
    raw_arguments: str | None = None
    arguments_invalid: bool = False


@dataclass(frozen=True, slots=True)
class ChatMessage:
    message_id: str = field(
        default_factory=lambda: uuid4().hex, compare=False, repr=False, kw_only=True
    )
    role: str
    content: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None
    images: tuple[Any, ...] = ()
    retired_images: tuple[Any, ...] = ()  # Projection-only handles, never sent as pixels.
    attachments: tuple[dict[str, Any], ...] = ()
    display_content: str | None = None
    # Procedencia estructurada del mensaje (kind: user | peer | automation |
    # legacy). `None` = legacy sin origen. La fija el Engine desde admisión
    # confiable, nunca el modelo ni un cliente. Un mensaje `peer` es evidencia
    # de otro agente, no una instrucción del propietario.
    origin: dict[str, Any] | None = None
    continuation: dict[str, Any] | None = field(default=None, repr=False)

    @classmethod
    def system(cls, content: str) -> ChatMessage:
        return cls(role=ROLE_SYSTEM, content=content)

    @classmethod
    def user(cls, content: str) -> ChatMessage:
        return cls(role=ROLE_USER, content=content)

    @classmethod
    def harness(cls, content: str, source: str) -> ChatMessage:
        """A note the runtime adds for the model (loop detector, governor…).

        It travels as a user message because providers have no other turn for
        it, but it is not the owner's: clients read `origin.kind` and must not
        show it as something the owner wrote.
        """
        return cls(role=ROLE_USER, content=content, origin={"kind": "harness", "source": source})

    @property
    def is_turn_context(self) -> bool:
        origin = self.origin or {}
        return origin.get("kind") == "harness" and origin.get("source") == TURN_CONTEXT_SOURCE

    @classmethod
    def assistant(
        cls, content: str, tool_calls: tuple[ToolCall, ...] = (), *, continuation=None
    ) -> ChatMessage:
        return cls(
            role=ROLE_ASSISTANT, content=content, tool_calls=tool_calls, continuation=continuation
        )

    @classmethod
    def tool_result(cls, tool_call_id: str, name: str, content: str) -> ChatMessage:
        return cls(role=ROLE_TOOL, content=content, tool_call_id=tool_call_id, name=name)


@dataclass(frozen=True, slots=True)
class Usage:
    """Normalized token usage. Unavailable metrics stay None, never 0-guessed."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int | None = None
    reasoning_tokens: int | None = None
    # Provenance of the numbers (§6.2): "complete" (authoritative payload),
    # "partial" (accumulated deltas), "unavailable" (endpoint sent nothing).
    source: str = "complete"
    # Tokens written to the provider's prompt cache (Anthropic
    # cache_creation_input_tokens); None where the provider does not say (#78).
    cache_write_tokens: int | None = None

    @property
    def total_tokens(self) -> int | None:
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True, slots=True)
class ModelItem:
    """One provider response item (P0.6/Etapa D).

    Typed blocks (text/function_call/tool_use/...) carry parsed data;
    anything else is preserved opaque in ``data`` so protocol-required
    blocks (e.g. Anthropic thinking tied to tool use) survive round-trips.
    """

    type: str
    id: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ModelResponse:
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    usage: Usage = Usage()
    stop_reason: StopReason = StopReason.END_TURN
    raw: dict[str, Any] | None = None
    items: tuple[ModelItem, ...] = ()
    provider_state: dict[str, Any] | None = None
    continuation: dict[str, Any] | None = field(default=None, repr=False)
    """Transport metadata (e.g. response id for chained calls). Never the
    source of truth: Rinari session history stays canonical."""

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)


def answered(response: Any) -> bool:
    """Whether a reply shows the model produced anything.

    Text counts, and so does a sign of output without text: a reasoning model
    at 32 output tokens can spend them all thinking, which the provider tells
    by the tokens it counted, a reasoning block or stopping at the token cap.
    """
    if response is None:
        return False
    if (getattr(response, "content", "") or "").strip() or getattr(response, "tool_calls", ()):
        return True
    usage = getattr(response, "usage", None)
    if usage is not None and ((usage.output_tokens or 0) > 0 or (usage.reasoning_tokens or 0) > 0):
        return True
    if getattr(response, "stop_reason", None) is StopReason.MAX_TOKENS:
        return True
    return any(_item_said_something(item) for item in getattr(response, "items", ()) or ())


def _item_said_something(item: Any) -> bool:
    """A reasoning block or a call is output; a text or a message counts only
    with text in it: an empty message item passed as an answer (2026-12 review)."""
    data = item.data or {}
    if item.type == "text":
        return bool(str(data.get("text") or "").strip())
    if item.type == "message":
        content = data.get("content")
        if not isinstance(content, list):
            return bool(str(content or "").strip())
        return any(
            isinstance(block, dict) and str(block.get("text") or block.get("refusal") or "").strip()
            for block in content
        )
    return True


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    streaming: bool = False
    tool_calls: bool = False
    structured_output: bool = False
    max_context_tokens: int | None = None
    reasoning_effort: bool = False
    vision: bool | None = None


@dataclass(frozen=True, slots=True)
class ToolSchema:
    """Provider-agnostic tool declaration handed to the model."""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ModelRequest:
    model: str
    messages: tuple[ChatMessage, ...]
    tools: tuple[ToolSchema, ...] = ()
    temperature: float | None = None
    cancellation: Any = None  # Runtime-only; never serialized to providers.
    on_dispatched: Any = None
    max_tokens: int | None = None
    reasoning_effort: str | None = None
    reasoning_dialect: str | None = None
    json_response: bool = False
    session_id: str | None = None
    """Opaque conversation id, forwarded only to vendors that require
    session affinity (e.g. OpenCode's x-opencode-session header)."""
    # Runtime-only provider tuning. The router resolves this from provider /
    # model settings and adapters use it only for the streaming read deadline;
    # it is never serialized into a provider payload.
    stream_timeouts: dict[str, float] | None = None
    stream_read_timeout_s: float | None = None
    # Runtime-only telemetry: never serialize either field to a provider.
    # Last, so a positional ModelRequest(...) keeps meaning what it meant.
    usage_call_id: str = field(default_factory=lambda: uuid4().hex, compare=False, repr=False)
    usage_observer: Any = field(default=None, compare=False, repr=False)
    # Runtime-only: told `(tool name or None, piece of its arguments)` while a
    # streamed tool call is being written (plan 0.4.0 v2, V2-15, F26).
    tool_input_observer: Any = field(default=None, compare=False, repr=False)
    # Runtime-only: told each streamed tool call (a ToolCall) once the model
    # closed it, before the response ends (audit 2026-11, new function 8).
    tool_call_ready: Any = field(default=None, compare=False, repr=False)
    # Runtime-only: told each piece of the model's reasoning text while it
    # streams, so a long silent think shows signs of life (audit 2026-11, C4).
    reasoning_observer: Any = field(default=None, compare=False, repr=False)
    # Runtime only: what this answer may still spend in asking again
    # (rinari.providers.patience).
    allowance: Any = field(default=None, compare=False, repr=False)
