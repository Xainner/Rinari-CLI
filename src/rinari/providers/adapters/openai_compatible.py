"""OpenAI-compatible adapter: OpenAI, Ollama, LM Studio, custom endpoints."""

from __future__ import annotations

import contextlib
import json
import re
import time
import uuid
from collections.abc import Callable
from typing import Any

import httpx

from rinari.models.images import expand_tool_images
from rinari.models.types import (
    ROLE_TOOL,
    ChatMessage,
    ModelItem,
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    StopReason,
    ToolCall,
    Usage,
)
from rinari.providers.adapters.base import AuthStatus, ModelListing, ProviderAdapter
from rinari.providers.adapters.http import (
    DEFAULT_MODEL_STREAM_READ_TIMEOUT_S,
    MODEL_CALL_TIMEOUT,
    auth_failure,
    decode_json,
    iter_model_lines,
    open_model_stream,
    openai_cache_key,
    provider_error,
    sanitize_tool_name,
    send_request,
    session_affinity_headers,
    stream_close_details,
    stream_timeout_error,
)
from rinari.providers.adapters.listing import openai_listing
from rinari.providers.patience import may_ask_again
from rinari.shared.errors import InvalidUsageError, NetworkError, ProviderModelError
from rinari.tools.schema import wire_input_schema


class OpenAICompatibleAdapter(ProviderAdapter):
    type = "openai-compatible"

    def __init__(
        self,
        default_base_url: str | None = None,
        *,
        client=None,
    ) -> None:
        super().__init__(client=client)
        self.default_base_url = default_base_url

    def auth_methods(self) -> tuple[str, ...]:
        return ("api-key", "none")

    def base_url(self, endpoint: str | None, settings: dict[str, Any] | None = None) -> str:
        if not (endpoint or self.default_base_url):
            from rinari.shared.errors import ConfigurationError

            raise ConfigurationError(
                "No endpoint configured",
                hint="Custom OpenAI-compatible providers need an endpoint, e.g. "
                "`--endpoint http://localhost:11434/v1`.",
            )
        return (endpoint or self.default_base_url).rstrip("/")

    def _headers(self, secret: str | None) -> dict[str, str]:
        if secret:
            return {"Authorization": f"Bearer {secret}"}
        return {}

    def validate_credential(self, secret: str | None, endpoint: str | None = None) -> AuthStatus:
        url = f"{self.base_url(endpoint, None)}/models"
        response = send_request(self.client(), "GET", url, headers=self._headers(secret))
        if response.status_code in (401, 403):
            return AuthStatus(
                connected=False, detail=f"authentication failed (HTTP {response.status_code})"
            )
        if response.status_code >= 400:
            return AuthStatus(
                connected=False, detail=f"endpoint error (HTTP {response.status_code})"
            )
        return AuthStatus(connected=True, detail="ok")

    def listing(self, secret: str | None, endpoint: str | None = None) -> ModelListing:
        return openai_listing(self, secret, endpoint)

    # -- model invocation ---------------------------------------------------

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            streaming=True,
            tool_calls=True,
            structured_output=True,
            reasoning_effort=True,
        )

    def _chat_url(self, endpoint: str | None) -> str:
        return f"{self.base_url(endpoint, None)}/chat/completions"

    def _responses_url(self, endpoint: str | None) -> str:
        return f"{self.base_url(endpoint, None)}/responses"

    @staticmethod
    def _check_transport(transport: str) -> None:
        if transport not in ("chat", "responses"):
            raise InvalidUsageError(
                f"unknown transport {transport!r}",
                hint="Expected one of: chat, responses.",
            )

    def _payload(
        self,
        request: ModelRequest,
        *,
        stream: bool,
        tool_aliases: dict[str, str] | None = None,
        fold_system: bool = False,
        url: str | None = None,
    ) -> dict[str, Any]:
        messages = _with_reasoning_slots(
            _joined_user_messages(
                [_message_to_openai(m, tool_aliases) for m in expand_tool_images(request.messages)]
            )
        )
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": _folded_system(messages) if fold_system else messages,
            "stream": stream,
        }
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": _wire_tool_name(tool.name, tool_aliases),
                        "description": tool.description,
                        "parameters": wire_input_schema(tool.parameters),
                    },
                }
                for tool in request.tools
            ]
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.max_tokens is not None:
            payload["max_tokens"] = request.max_tokens
        if request.reasoning_effort:
            if request.reasoning_dialect == "openrouter":
                payload["reasoning"] = {"effort": request.reasoning_effort}
            else:
                payload["reasoning_effort"] = request.reasoning_effort
        if request.json_response:
            payload["response_format"] = {"type": "json_object"}
        if stream:
            # Ask for authoritative usage in the terminal chunk (§6.2); when
            # the endpoint stays silent the response is marked unavailable.
            payload["stream_options"] = {"include_usage": True}
        if url is not None:
            if url in _LLAMA_CPP:
                # Keep the prompt's KV cache between turns; older llama.cpp
                # builds did not by default (audit 2026-11, C5).
                payload["cache_prompt"] = True
            for name in _REFUSED_FIELDS.get((url, request.model), ()):
                payload.pop(name, None)
        return payload

    def invoke(
        self,
        request: ModelRequest,
        secret: str | None,
        endpoint: str | None = None,
        *,
        transport: str = "chat",
        tool_aliases: dict[str, str] | None = None,
    ) -> ModelResponse:
        self._check_transport(transport)
        if transport == "responses":
            return self._responses_adapter().invoke(
                request, secret, endpoint, tool_aliases=tool_aliases
            )
        url = self._chat_url(endpoint)
        key = (url, request.model)
        fold = _SYSTEM_FOLD.get(key) is True
        try:
            return self._chat_once(request, secret, url, tool_aliases, fold_system=fold)
        except ProviderModelError as exc:
            if fold or not _may_refuse_system(exc, request, key) or not may_ask_again(request, exc):
                raise
            if _passing_error(exc):
                # A 500 is also what a busy server says: one plain try first,
                # and only the same refusal again means the template.
                try:
                    return self._chat_once(request, secret, url, tool_aliases, fold_system=False)
                except ProviderModelError as again:
                    if not (
                        _may_refuse_system(again, request, key) and may_ask_again(request, again)
                    ):
                        raise
                    exc = again
            try:
                response = self._chat_once(request, secret, url, tool_aliases, fold_system=True)
            except ProviderModelError as folded:
                if _busy(folded):
                    raise
                _SYSTEM_FOLD[key] = False
                raise exc from None
            _SYSTEM_FOLD[key] = True
            return response

    def _chat_once(self, request: ModelRequest, secret, url: str, tool_aliases, *, fold_system):
        return _dropping_refused(
            url,
            request,
            lambda: self._chat_once_attempt(
                request, secret, url, tool_aliases, fold_system=fold_system
            ),
        )

    def _chat_stream(
        self, request: ModelRequest, secret, url: str, on_delta, tool_aliases, *, fold_system
    ):
        return _dropping_refused(
            url,
            request,
            lambda: self._chat_stream_attempt(
                request, secret, url, on_delta, tool_aliases, fold_system=fold_system
            ),
        )

    def _chat_once_attempt(
        self,
        request: ModelRequest,
        secret: str | None,
        url: str,
        tool_aliases: dict[str, str] | None,
        *,
        fold_system: bool,
    ) -> ModelResponse:
        headers = {
            **self.request_headers(secret, request),
            **session_affinity_headers(url, request.session_id),
        }
        response = send_request(
            self.client(),
            "POST",
            url,
            headers=headers,
            json_body=openai_cache_key(
                self._payload(
                    request,
                    stream=False,
                    tool_aliases=tool_aliases,
                    fold_system=fold_system,
                    url=url,
                ),
                url,
                request,
            ),
            timeout=MODEL_CALL_TIMEOUT,
        )
        if response.status_code in (401, 403):
            raise auth_failure(response, url, model=request.model)
        if response.status_code >= 400:
            raise provider_error(response, url, model=request.model)
        data = decode_json(response, url)
        if isinstance(data, dict) and isinstance(data.get("timings"), dict):
            _LLAMA_CPP.add(url)
        return _text_calls(_response_from_openai(data, url), request, tool_aliases)

    def invoke_stream(
        self,
        request: ModelRequest,
        secret: str | None,
        endpoint: str | None,
        on_delta: Callable[[str], None],
        *,
        transport: str = "chat",
        tool_aliases: dict[str, str] | None = None,
    ) -> ModelResponse:
        self._check_transport(transport)
        if transport == "responses":
            return self._responses_adapter().invoke_stream(
                request, secret, endpoint, on_delta, tool_aliases=tool_aliases
            )
        url = self._chat_url(endpoint)
        key = (url, request.model)
        fold = _SYSTEM_FOLD.get(key) is True
        sent = False

        def relay(text: str) -> None:
            nonlocal sent
            sent = True
            on_delta(text)

        try:
            return self._chat_stream(request, secret, url, relay, tool_aliases, fold_system=fold)
        except ProviderModelError as exc:
            if fold or sent or not _may_refuse_system(exc, request, key):
                raise
            if not may_ask_again(request, exc):
                raise
            if _passing_error(exc):
                # A 500 is also what a busy server says: one plain try first,
                # and only the same refusal again means the template.
                try:
                    return self._chat_stream(
                        request, secret, url, relay, tool_aliases, fold_system=False
                    )
                except ProviderModelError as again:
                    if sent or not _may_refuse_system(again, request, key):
                        raise
                    if not may_ask_again(request, again):
                        raise
                    exc = again
            try:
                response = self._chat_stream(
                    request, secret, url, on_delta, tool_aliases, fold_system=True
                )
            except ProviderModelError as folded:
                if _busy(folded):
                    raise
                _SYSTEM_FOLD[key] = False
                raise exc from None
            _SYSTEM_FOLD[key] = True
            return response

    def _chat_stream_attempt(
        self,
        request: ModelRequest,
        secret: str | None,
        url: str,
        on_delta: Callable[[str], None],
        tool_aliases: dict[str, str] | None,
        *,
        fold_system: bool,
    ) -> ModelResponse:
        content_parts: list[str] = []
        from rinari.providers.adapters.think import ThinkSplitter, split_final

        thinking = ThinkSplitter(request.reasoning_observer)
        continuation_message: dict[str, Any] = {"role": "assistant"}
        continuation_tools: dict[int, dict[str, Any]] = {}
        calls = _ToolCallAccumulator()
        stop_reason = StopReason.END_TURN
        terminal_seen = False
        done_seen = False
        stream_stats: dict[str, Any] = {}
        stream_usage: dict[str, Any] | None = None
        stream_timings: dict[str, Any] | None = None
        tool_names: dict[int, str] = {}
        headers_received = False
        saw_payload = False
        stream_started_at = time.monotonic()
        last_activity_at = stream_started_at
        stream_timeout_s = (
            request.stream_read_timeout_s
            if request.stream_read_timeout_s is not None
            else DEFAULT_MODEL_STREAM_READ_TIMEOUT_S
        )
        headers = {
            **self.request_headers(secret, request),
            **session_affinity_headers(url, request.session_id),
        }
        try:
            with open_model_stream(
                self.client(),
                request,
                stream_started_at,
                "POST",
                url,
                json=openai_cache_key(
                    self._payload(
                        request,
                        stream=True,
                        tool_aliases=tool_aliases,
                        fold_system=fold_system,
                        url=url,
                    ),
                    url,
                    request,
                ),
                headers=headers,
            ) as response:
                headers_received = True
                if response.status_code in (401, 403):
                    raise auth_failure(response, url, model=request.model)
                if response.status_code >= 400:
                    raise provider_error(response, url, model=request.model)
                for line in iter_model_lines(response, request, stream_started_at, stream_stats):
                    if not line or not line.startswith("data:"):
                        continue
                    saw_payload = True
                    last_activity_at = time.monotonic()
                    data = line[5:].strip()
                    if data == "[DONE]":
                        done_seen = True
                        break
                    chunk = _parse_sse_payload(data, url)
                    if chunk.get("error"):
                        from rinari.providers.errors import classify_stream_error

                        raise classify_stream_error(chunk["error"], model=request.model)
                    if isinstance(chunk.get("usage"), dict):
                        stream_usage = chunk["usage"]
                    if isinstance(chunk.get("timings"), dict):
                        stream_timings = chunk["timings"]
                    choice = (chunk.get("choices") or [{}])[0]
                    delta = choice.get("delta") or {}
                    if delta.get("tool_calls"):
                        delta = {**delta, "tool_calls": calls.with_indexes(delta["tool_calls"])}
                    _continuation_delta(continuation_message, continuation_tools, delta)
                    for key in ("reasoning_content", "reasoning"):
                        if isinstance(delta.get(key), str) and delta[key]:
                            if request.reasoning_observer is not None:
                                with contextlib.suppress(Exception):  # signs of life (C4)
                                    request.reasoning_observer(delta[key])
                            break
                    if delta.get("content"):
                        visible = thinking.feed(delta["content"])
                        if visible:
                            content_parts.append(visible)
                            on_delta(visible)
                    calls.update(delta.get("tool_calls"))
                    if delta.get("tool_calls"):
                        calls.announce_closed(request)
                    if request.tool_input_observer is not None:
                        _report_tool_input(
                            request.tool_input_observer, tool_names, delta.get("tool_calls")
                        )
                    reason = choice.get("finish_reason")
                    if reason:
                        terminal_seen = True
                        stop_reason = _stop_reason_from_openai(reason)
                if not terminal_seen:
                    raise NetworkError(
                        "Response stream closed without a terminal event",
                        details={
                            "kind": "STREAM_INTERRUPTED",
                            **stream_close_details(
                                response,
                                stream_stats,
                                transport="chat",
                                url=url,
                                started_at=stream_started_at,
                                done_seen=done_seen,
                                partial_tool_calls=bool(continuation_tools),
                            ),
                        },
                    )
        except (NetworkError, ProviderModelError) as exc:
            exc.details.update(
                {"partial_text": "".join(content_parts), "partial": bool(content_parts)}
            )
            raise
        except httpx.TimeoutException as exc:
            error = stream_timeout_error(
                url,
                request.model,
                exc,
                timeout_s=stream_timeout_s,
                headers_received=headers_received,
                saw_payload=saw_payload,
                stream_started_at=stream_started_at,
                last_activity_at=last_activity_at,
                effective_timeouts=request.stream_timeouts,
                response=response if headers_received else None,
            )
            error.details.update(
                {"partial_text": "".join(content_parts), "partial": bool(content_parts)}
            )
            raise error from exc
        except httpx.TransportError as exc:
            raise NetworkError(
                f"Stream interrupted: {exc.__class__.__name__}",
                details={
                    "kind": "STREAM_INTERRUPTED",
                    "partial_text": "".join(content_parts),
                    "partial": bool(content_parts),
                },
            ) from exc
        tool_calls = () if stop_reason is StopReason.MAX_TOKENS else calls.finalize()
        if tool_calls and stop_reason is not StopReason.MAX_TOKENS:
            stop_reason = StopReason.TOOL_CALLS
        held = thinking.finish()
        if held:
            content_parts.append(held)
            on_delta(held)
        content, opened_in_prompt = split_final("".join(content_parts))
        if thinking.removed or opened_in_prompt:
            # Replayed without the thinking, as chat templates do (C4).
            continuation_message["content"] = content
        # §6.2: captured chunk usage is authoritative; silence is marked,
        # never zero-filled.
        usage = (
            _usage_from_openai(stream_usage, stream_timings)
            if stream_usage
            else Usage(source="unavailable")
        )
        if stream_timings is not None:
            _LLAMA_CPP.add(url)
        if continuation_tools:
            continuation_message["tool_calls"] = [
                continuation_tools[k] for k in sorted(continuation_tools)
            ]
        response = ModelResponse(
            content=content,
            tool_calls=tool_calls,
            usage=usage,
            stop_reason=stop_reason,
            continuation={"protocol": "chat", "message": continuation_message}
            if stop_reason is not StopReason.MAX_TOKENS
            else None,
        )
        return _text_calls(response, request, tool_aliases)

    def _responses_adapter(self):  # OpenAIResponsesAdapter (P0.7 split)
        from rinari.providers.adapters.responses import OpenAIResponsesAdapter

        return OpenAIResponsesAdapter(default_base_url=self.default_base_url, client=self.client())

    # -- Responses API (/responses) -------------------------------------------
    # Implemented by OpenAIResponsesAdapter; this class only delegates so
    # adapter selection (registry.py) is unchanged.


# -- helpers -----------------------------------------------------------------


def _report_tool_input(observer, names: dict[int, str], tool_calls) -> None:
    """How much of each streamed tool call is written so far (F26)."""
    for call in tool_calls or ():
        if not isinstance(call, dict):
            continue
        index = call.get("index", 0) if isinstance(call.get("index", 0), int) else 0
        function = call.get("function") or {}
        if function.get("name"):
            names[index] = str(function["name"])
        with contextlib.suppress(Exception):
            observer(names.get(index), function.get("arguments"))


def _continuation_delta(message, tools, delta):
    """Preserve signed extensions without publishing private reasoning deltas."""

    def merge(target, fragment):
        for key, value in fragment.items():
            if isinstance(value, dict):
                merge(target.setdefault(key, {}), value)
            elif isinstance(value, str):
                target[key] = target.get(key, "") + value

    merge(
        message,
        {
            k: v
            for k, v in delta.items()
            if k in ("content", "reasoning_content", "reasoning", "extra_content")
        },
    )
    for fragment in delta.get("tool_calls") or []:
        index = fragment.get("index", 0)
        slot = tools.setdefault(index, {"type": "function"})
        if fragment.get("id"):
            slot["id"] = fragment["id"]
        merge(slot, {k: v for k, v in fragment.items() if k in ("function", "extra_content")})


def _wire_tool_name(name: str, tool_aliases: dict[str, str] | None) -> str:
    """Registry name -> wire name.

    With an alias map (aliasing active) unknown names fall back to the
    strict-pattern rewrite; without a map names pass through untouched so
    off-vendor payloads stay byte-identical.
    """
    if tool_aliases is None:
        return name
    alias_of = {real: alias for alias, real in tool_aliases.items()}
    return alias_of.get(name, sanitize_tool_name(name))


# Servers whose chat template refused a system message, by (url, model):
# True once the same request went through with the system folded into the
# first user message, False when folding did not help either.
_SYSTEM_FOLD: dict[tuple[str, str], bool] = {}
# Optional fields a server named as what it refused (audit 2026-11, C5): left
# out for that server and model from then on, for the life of the Engine.
_OPTIONAL_FIELDS = (
    "temperature",
    "max_tokens",
    "response_format",
    "stream_options",
    "cache_prompt",
)
_FIELD_REFUSALS = (
    "not support",
    "unsupported",
    "unknown",
    "unrecognized",
    "unrecognised",
    "not allowed",
    "not permitted",
    "extra inputs",
    "extra_forbidden",
)
_REFUSED_FIELDS: dict[tuple[str, str], set[str]] = {}
# Servers that answered with llama.cpp's `timings`.
_LLAMA_CPP: set[str] = set()


def _refused_field(error: ProviderModelError, request: ModelRequest, url: str) -> str | None:
    """The one optional field a 400/422 names as refused, or None."""
    if error.details.get("partial") or error.details.get("http_status") not in (400, 422):
        return None
    text = str(error).lower()
    if not any(marker in text for marker in _FIELD_REFUSALS):
        return None
    left_out = _REFUSED_FIELDS.get((url, request.model), set())
    named = [
        name
        for name in _OPTIONAL_FIELDS
        if name not in left_out and re.search(rf"\b{name}\b", text)
    ]
    return named[0] if len(named) == 1 else None


def _dropping_refused(url: str, request: ModelRequest, attempt):
    """`attempt()`, again without each optional field the server refuses."""
    for _ in range(len(_OPTIONAL_FIELDS)):
        try:
            return attempt()
        except ProviderModelError as exc:
            name = _refused_field(exc, request, url)
            if name is None:
                raise
            _REFUSED_FIELDS.setdefault((url, request.model), set()).add(name)
            if request.usage_observer is not None:
                with contextlib.suppress(Exception):
                    request.usage_observer(
                        "provider.field.dropped",
                        {"model": request.model, "field": name, "reason": str(exc)[:300]},
                    )
            if not may_ask_again(request, exc):
                raise
    return attempt()


# A plain refusal of the request: no provider code that says something more
# specific (a limit, the context, a tool schema), and not an overload.
_REFUSAL_STATUSES = frozenset({400, 422, 500})


def _may_refuse_system(error: ProviderModelError, request: ModelRequest, key) -> bool:
    """Whether to try the request once more with the system message folded.

    Templates such as Gemma 2's reject the system role outright and llama.cpp
    or vLLM answer with a plain 400/500. Nothing is read from the message:
    only the status, the absence of a more specific code, and whether this
    server and model were already tried.
    """
    if key in _SYSTEM_FOLD or error.details.get("partial"):
        return False
    if not any(message.role == "system" for message in request.messages):
        return False
    code = error.details.get("provider_error_code")
    if code != "SERVER_ERROR" or error.details.get("http_status") not in _REFUSAL_STATUSES:
        return False
    # A refusal with a cause of its own is handled where that cause is: the
    # reasoning control is repeated without it by the router.
    from rinari.models.router import rejects_reasoning_control

    return not (request.reasoning_effort and rejects_reasoning_control(error))


def _busy(error: ProviderModelError) -> bool:
    """Whether the folded request failed for something else: that failure is the
    one to tell, with the wait it may bring, and nothing is settled of the fold."""
    if getattr(error, "retry_after", None):
        return True
    return bool(getattr(error, "retryable", False)) and not _passing_error(error)


def _passing_error(error: ProviderModelError) -> bool:
    """A 500: a template refusal, or a server that was busy for a moment.

    Folding on it and remembering the fold would leave the system prompt as
    user text for the rest of the process after one passing failure (audit
    2026-11 C3), so a 500 is confirmed with one plain try first.
    """
    return error.details.get("http_status") == 500


def _folded_system(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The system message as the start of the first user message."""
    system = [m for m in messages if m.get("role") == "system"]
    rest = [m for m in messages if m.get("role") != "system"]
    text = "\n\n".join(str(m.get("content") or "") for m in system if m.get("content"))
    if not text:
        return rest
    for index, message in enumerate(rest):
        if message.get("role") == "user":
            rest[index] = {**message, "content": _joined_content(text, message.get("content"))}
            return rest
    return [{"role": "user", "content": text}, *rest]


def _with_reasoning_slots(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every tool-calling assistant message carries `reasoning_content` once the
    conversation does.

    A thinking model can return a tool step with no reasoning at all; sent back
    without the field, an endpoint that requires its reasoning to be returned
    (DeepSeek's thinking mode) refused the whole request with a 400 and the turn
    failed. Only a conversation that already carries the field gets it.
    """
    if not any(m.get("role") == "assistant" and "reasoning_content" in m for m in messages):
        return messages
    return [
        {**m, "reasoning_content": ""}
        if m.get("role") == "assistant" and m.get("tool_calls") and "reasoning_content" not in m
        else m
        for m in messages
    ]


def _joined_user_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Consecutive user messages as one: the turn's message and the harness notes
    after it (the local time, the tools note, the turn context).

    Chat templates that require user and assistant to alternate (Gemma and
    Mistral on llama.cpp or vLLM) reject two user messages in a row. The join
    is the same on every request, so the cached prefix does not move.
    """
    joined: list[dict[str, Any]] = []
    for message in messages:
        previous = joined[-1] if joined else None
        if (
            previous is not None
            and message.get("role") == "user"
            and previous.get("role") == "user"
            and set(message) <= {"role", "content"}
            and set(previous) <= {"role", "content"}
        ):
            joined[-1] = {
                "role": "user",
                "content": _joined_content(previous.get("content"), message.get("content")),
            }
            continue
        joined.append(message)
    return joined


def _joined_content(first: Any, second: Any) -> Any:
    if isinstance(first, list) or isinstance(second, list):
        return _content_parts(first) + _content_parts(second)
    texts = [text for text in (first, second) if text]
    return "\n\n".join(str(text) for text in texts)


def _text_calls(
    response: ModelResponse, request: ModelRequest, tool_aliases: dict[str, str] | None
) -> ModelResponse:
    """Calls a local model wrote as text become calls (audit 2026-11, C1)."""
    from rinari.providers.adapters.text_calls import recover

    return recover(response, request, lambda name: _wire_tool_name(name, tool_aliases))


def _with_valid_arguments(replay: dict[str, Any]) -> dict[str, Any]:
    """The replayed message with each call's arguments a JSON object (C5).

    A call whose arguments did not parse was answered with an error and never
    ran; replayed as it came, a server that renders the history through a
    chat template (llama.cpp) fails on it and on every later request.
    """
    calls = replay.get("tool_calls")
    if not isinstance(calls, list):
        return replay

    def valid(raw: Any) -> bool:
        try:
            return isinstance(json.loads(raw), dict)
        except (TypeError, ValueError):
            return False

    if all(valid(((c or {}).get("function") or {}).get("arguments") or "{}") for c in calls):
        return replay
    return {
        **replay,
        "tool_calls": [
            c
            if valid(((c or {}).get("function") or {}).get("arguments") or "{}")
            else {**c, "function": {**(c.get("function") or {}), "arguments": "{}"}}
            for c in calls
        ],
    }


def _content_parts(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, list):
        return list(content)
    return [{"type": "text", "text": str(content)}] if content else []


def _message_to_openai(
    message: ChatMessage, tool_aliases: dict[str, str] | None = None
) -> dict[str, Any]:
    if (
        message.role == "assistant"
        and message.continuation
        and message.continuation.get("protocol") == "chat"
    ):
        return _with_valid_arguments(message.continuation["message"])
    msg: dict[str, Any] = {"role": message.role}
    if message.content is not None:
        msg["content"] = message.content
    if message.images:
        msg["content"] = [{"type": "text", "text": message.content or ""}] + [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + i.encoded()}}
            for i in message.images
        ]
    if message.tool_calls:
        msg["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": _wire_tool_name(tc.name, tool_aliases),
                    "arguments": json.dumps(tc.arguments, sort_keys=True),
                },
            }
            for tc in message.tool_calls
        ]
    if message.role == ROLE_TOOL:
        # Chat Completions tool messages carry role, content and tool_call_id
        # only. "name" belonged to the retired function role; strict
        # endpoints (OpenCode Go/Zen) reject it with HTTP 400.
        msg["tool_call_id"] = message.tool_call_id
    return msg


def _parse_sse_payload(data: str, url: str) -> dict[str, Any]:
    try:
        value = json.loads(data)
    except json.JSONDecodeError as exc:
        raise ProviderModelError(f"Provider returned invalid streaming JSON for {url}") from exc
    if not isinstance(value, dict):
        raise ProviderModelError(f"Unexpected streaming payload for {url}")
    return value


def _response_from_openai(data: Any, url: str) -> ModelResponse:
    try:
        choice = data["choices"][0]
        message = choice["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderModelError(f"Unexpected chat completion payload from {url}") from exc
    if any(isinstance(tc, dict) and not tc.get("id") for tc in message.get("tool_calls") or []):
        message = {
            **message,
            "tool_calls": [
                {**tc, "id": f"call_{index}_{uuid.uuid4().hex[:8]}"}
                if isinstance(tc, dict) and not tc.get("id")
                else tc
                for index, tc in enumerate(message.get("tool_calls") or [])
            ],
        }
    tool_calls = tuple(_tool_call_from_openai(tc) for tc in message.get("tool_calls") or [])
    content = message.get("content")
    if content is None:
        content = ""
    elif not isinstance(content, str):
        content = str(content)
    from rinari.providers.adapters.think import split_final

    content, thought_removed = split_final(content)  # a local model's <think> (C4)
    items: list[ModelItem] = []
    if content:
        items.append(ModelItem(type="text", data={"text": content}))
    for tc in message.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        function = tc.get("function") or {}
        items.append(
            ModelItem(
                type="function_call",
                id=str(tc.get("id") or "") or None,
                data={
                    "name": str(function.get("name") or ""),
                    "arguments": function.get("arguments"),
                },
            )
        )
    return ModelResponse(
        content=content,
        tool_calls=() if choice.get("finish_reason") == "length" else tool_calls,
        usage=_usage_from_openai(data.get("usage"), data.get("timings")),
        stop_reason=_stop_reason_from_openai(
            choice.get("finish_reason"), has_tool_calls=bool(tool_calls)
        ),
        raw=data if isinstance(data, dict) else None,
        items=tuple(items),
        continuation={
            "protocol": "chat",
            "message": {
                k: v
                for k, v in message.items()
                if k
                in (
                    "role",
                    "content",
                    "tool_calls",
                    "reasoning_content",
                    "reasoning",
                    "extra_content",
                )
            }
            | ({"content": content} if thought_removed else {}),
        }
        if choice.get("finish_reason") != "length"
        else None,
    )


def _tool_call_from_openai(raw: Any) -> ToolCall:
    function = (raw or {}).get("function") or {}
    arguments_raw = function.get("arguments") or "{}"
    invalid = False
    try:
        arguments = json.loads(arguments_raw) if isinstance(arguments_raw, str) else arguments_raw
    except json.JSONDecodeError:
        arguments = {}
        invalid = True
    if not isinstance(arguments, dict):
        arguments = {}
        invalid = True
    return ToolCall(
        id=str((raw or {}).get("id") or ""),
        name=str(function.get("name") or ""),
        arguments=arguments,
        raw_arguments=arguments_raw if isinstance(arguments_raw, str) else None,
        arguments_invalid=invalid,
    )


def _usage_from_openai(raw: Any, timings: Any = None) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    prompt_details = raw.get("prompt_tokens_details") or {}
    completion_details = raw.get("completion_tokens_details") or {}
    # The cache read, in whichever of the known shapes the server reports it
    # (plan 0.4.0 v2, V2-11): the standard field, `prompt_cache_hit_tokens`
    # (DeepSeek's own API) or llama.cpp's `timings.cache_n`. By protocol shape,
    # for any provider or model that uses it; none of them is "no data", not 0.
    cached = _optional_int(
        prompt_details.get("cached_tokens") if isinstance(prompt_details, dict) else None
    )
    if cached is None:
        cached = _optional_int(raw.get("prompt_cache_hit_tokens"))
    if cached is None and isinstance(timings, dict):
        cached = _optional_int(timings.get("cache_n"))
    return Usage(
        input_tokens=_optional_int(raw.get("prompt_tokens")),
        output_tokens=_optional_int(raw.get("completion_tokens")),
        cached_input_tokens=cached,
        reasoning_tokens=_optional_int(completion_details.get("reasoning_tokens")),
    )


def _stop_reason_from_openai(reason: Any, has_tool_calls: bool = False) -> StopReason:
    if reason == "tool_calls" or reason == "function_call" or (has_tool_calls and not reason):
        return StopReason.TOOL_CALLS
    if reason == "length":
        return StopReason.MAX_TOKENS
    return StopReason.END_TURN


def _optional_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class _ToolCallAccumulator:
    """Reassembles tool calls streamed as incremental delta fragments."""

    def __init__(self) -> None:
        self._by_index: dict[int, dict[str, Any]] = {}
        self._announced: set[int] = set()

    def with_indexes(self, fragments: Any) -> list[dict[str, Any]]:
        """Each fragment with the index of its call (audit 2026-11, C5).

        Some servers omit `index`, or the id after the first piece: those
        pieces were each taken as a new call (here) or as call 0 (the
        replayed message). A known id finds its call, a new id starts one,
        and a piece with neither continues the call being written. A call
        that never gets an id gets one here, the same in both places.
        """
        known = {slot["id"]: key for key, slot in self._by_index.items() if slot["id"]}
        newest = max(self._by_index, default=-1)
        out: list[dict[str, Any]] = []
        for fragment in fragments or []:
            if not isinstance(fragment, dict):
                continue
            call_id = fragment.get("id")
            if isinstance(fragment.get("index"), int):
                index = fragment["index"]
            elif call_id and call_id in known:
                index = known[call_id]
            elif call_id:
                index = newest + 1
            else:
                index = max(newest, 0)
            fragment = {**fragment, "index": index}
            if index > newest and index not in self._by_index and not call_id:
                fragment["id"] = call_id = f"call_{index}_{uuid.uuid4().hex[:8]}"
            if call_id:
                known[call_id] = index
            newest = max(newest, index)
            out.append(fragment)
        return out

    def announce_closed(self, request: Any) -> None:
        """Calls are streamed in order: one is final when a later one has
        started (function 8). The last waits for the finished response."""
        if getattr(request, "tool_call_ready", None) is None or len(self._by_index) < 2:
            return
        from rinari.providers.adapters.early_calls import announce

        newest = max(self._by_index)
        for index in sorted(self._by_index):
            if index >= newest or index in self._announced:
                continue
            self._announced.add(index)
            slot = self._by_index[index]
            announce(request, slot["id"], slot["name"], slot["arguments"])

    def update(self, fragments: Any) -> None:
        for fragment in fragments or []:
            if not isinstance(fragment, dict):
                continue
            index = fragment.get("index")
            index = index if isinstance(index, int) else len(self._by_index)
            slot = self._by_index.setdefault(index, {"id": "", "name": "", "arguments": ""})
            if fragment.get("id"):
                slot["id"] = fragment["id"]
            function = fragment.get("function") or {}
            if function.get("name"):
                slot["name"] += function["name"]
            if isinstance(function.get("arguments"), str):
                slot["arguments"] += function["arguments"]

    def finalize(self) -> tuple[ToolCall, ...]:
        result = []
        for index in sorted(self._by_index):
            slot = self._by_index[index]
            if not slot["name"]:
                continue
            raw = slot["arguments"] or "{}"
            invalid = False
            try:
                arguments = json.loads(raw)
            except json.JSONDecodeError:
                arguments = {}
                invalid = True
            if not isinstance(arguments, dict):
                arguments = {}
                invalid = True
            result.append(
                ToolCall(
                    id=slot["id"],
                    name=slot["name"],
                    arguments=arguments,
                    raw_arguments=raw,
                    arguments_invalid=invalid,
                )
            )
        return tuple(result)
