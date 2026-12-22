"""OpenAI Responses API adapter (P0.7/Etapa D).

Dedicated to the modern ``/responses`` wire API — function tools, response
items, reasoning controls, ``previous_response_id``-friendly state — instead
of reducing these providers to the ``/chat/completions`` least common
denominator. ``OpenAICompatibleAdapter`` keeps serving chat transports and
delegates ``transport="responses"`` here, so adapter selection is unchanged.

Rule (review §P0.7): ``provider_state`` (e.g. ``response_id``) is a replay
optimization only. Rinari session history stays the single source of truth;
there is no ``previous_response_id`` chaining here until privacy review
allows it, and any future chaining must keep the local replay fallback.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Callable
from dataclasses import replace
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
from rinari.providers.adapters.base import AuthStatus, DiscoveredModel, ProviderAdapter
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
from rinari.shared.errors import NetworkError, ProviderModelError
from rinari.tools.schema import wire_input_schema


class OpenAIResponsesAdapter(ProviderAdapter):
    """Responses-API transport for OpenAI-style providers."""

    type = "openai-responses"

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
                hint="Responses providers need an endpoint, e.g. `--endpoint https://api.openai.com/v1`.",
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

    def list_models(self, secret: str | None, endpoint: str | None = None) -> list[DiscoveredModel]:
        url = f"{self.base_url(endpoint, None)}/models"
        response = send_request(self.client(), "GET", url, headers=self._headers(secret))
        if response.status_code in (401, 403):
            raise auth_failure(response, url)
        if response.status_code >= 400:
            raise provider_error(response, url)
        data = decode_json(response, url) or {}
        entries = data if isinstance(data, list) else data.get("data", [])
        models: list[DiscoveredModel] = []
        for entry in entries:
            model_id = entry.get("id") if isinstance(entry, dict) else str(entry)
            if not model_id:
                continue
            from rinari.context.windows import normalize

            models.append(
                DiscoveredModel(
                    provider_model_id=str(model_id),
                    availability="available",
                    capabilities=normalize(entry) or None,
                )
            )
        return models

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            streaming=True,
            tool_calls=True,
            structured_output=True,
            reasoning_effort=True,
        )

    def _responses_url(self, endpoint: str | None) -> str:
        return f"{self.base_url(endpoint, None)}/responses"

    # -- invocation ------------------------------------------------------

    def invoke(
        self,
        request: ModelRequest,
        secret: str | None,
        endpoint: str | None = None,
        *,
        tool_aliases: dict[str, str] | None = None,
    ) -> ModelResponse:
        url = self._responses_url(endpoint)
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
                self._responses_payload(request, stream=False, tool_aliases=tool_aliases),
                url,
                request,
            ),
            timeout=MODEL_CALL_TIMEOUT,
        )
        if response.status_code in (401, 403):
            raise auth_failure(response, url, model=request.model)
        if response.status_code >= 400:
            raise provider_error(response, url, model=request.model)
        return _response_from_responses(decode_json(response, url), url)

    def invoke_stream(
        self,
        request: ModelRequest,
        secret: str | None,
        endpoint: str | None,
        on_delta: Callable[[str], None],
        *,
        tool_aliases: dict[str, str] | None = None,
    ) -> ModelResponse:
        url = self._responses_url(endpoint)
        headers = {
            **self.request_headers(secret, request),
            **session_affinity_headers(url, request.session_id),
        }
        acc = _ResponsesStreamAccumulator(request.tool_input_observer, request)
        stream_stats: dict[str, Any] = {}
        done_seen = False
        headers_received = False
        saw_payload = False
        stream_started_at = time.monotonic()
        last_activity_at = stream_started_at
        stream_timeout_s = (
            request.stream_read_timeout_s
            if request.stream_read_timeout_s is not None
            else DEFAULT_MODEL_STREAM_READ_TIMEOUT_S
        )
        try:
            with open_model_stream(
                self.client(),
                request,
                stream_started_at,
                "POST",
                url,
                json=openai_cache_key(
                    self._responses_payload(request, stream=True, tool_aliases=tool_aliases),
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
                    acc.update(_parse_sse_payload(data, url), on_delta)
                    if acc._completed is not None:
                        break
                if acc._completed is None:
                    raise NetworkError(
                        "Response stream closed without a terminal event",
                        details={
                            "kind": "STREAM_INTERRUPTED",
                            **stream_close_details(
                                response,
                                stream_stats,
                                transport="responses",
                                url=url,
                                started_at=stream_started_at,
                                done_seen=done_seen,
                            ),
                        },
                    )
        except (NetworkError, ProviderModelError) as exc:
            exc.details.update(
                {
                    "partial_text": "".join(acc._text_parts),
                    "partial": bool(acc._text_parts),
                    "last_event": acc.last_event,
                    "response_id": acc.response_id,
                }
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
                {
                    "partial_text": "".join(acc._text_parts),
                    "last_event": acc.last_event,
                    "response_id": acc.response_id,
                }
            )
            raise error from exc
        except httpx.TransportError as exc:
            raise NetworkError(
                f"Stream interrupted: {exc.__class__.__name__}",
                details={
                    "kind": "STREAM_INTERRUPTED",
                    "partial_text": "".join(acc._text_parts),
                    "last_event": acc.last_event,
                    "response_id": acc.response_id,
                },
            ) from exc
        return acc.finalize(url)

    def _responses_payload(
        self,
        request: ModelRequest,
        *,
        stream: bool,
        tool_aliases: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": request.model,
            "input": [
                item
                for m in expand_tool_images(request.messages)
                for item in _message_to_responses(m, tool_aliases)
            ],
            "stream": stream,
        }
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "name": _wire_tool_name(tool.name, tool_aliases),
                    "description": tool.description,
                    "parameters": wire_input_schema(tool.parameters),
                }
                for tool in request.tools
            ]
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.max_tokens is not None:
            payload["max_output_tokens"] = request.max_tokens
        if request.reasoning_effort:
            payload["reasoning"] = {"effort": request.reasoning_effort}
        if request.json_response:
            payload["text"] = {"format": {"type": "json_object"}}
        return payload


# -- helpers -----------------------------------------------------------------


def _wire_tool_name(name: str, tool_aliases: dict[str, str] | None) -> str:
    """Registry name -> wire name (strict-pattern fallback under aliasing)."""
    if tool_aliases is None:
        return name
    alias_of = {real: alias for alias, real in tool_aliases.items()}
    return alias_of.get(name, sanitize_tool_name(name))


def _message_to_responses(
    message: ChatMessage, tool_aliases: dict[str, str] | None
) -> list[dict[str, Any]]:
    """Chat history -> Responses input items (tool calls keep wire names)."""
    if (
        message.role == "assistant"
        and message.continuation
        and message.continuation.get("protocol") == "responses"
    ):
        return message.continuation["items"]
    if message.role == ROLE_TOOL:
        return [
            {
                "type": "function_call_output",
                "call_id": message.tool_call_id,
                "output": message.content or "",
            }
        ]
    items: list[dict[str, Any]] = []
    if message.content or message.images:
        allowed = ("system", "developer", "user", "assistant")
        items.append(
            {
                "role": message.role if message.role in allowed else "user",
                "content": (
                    [{"type": "input_text", "text": message.content or ""}]
                    + [
                        {
                            "type": "input_image",
                            "image_url": "data:image/jpeg;base64," + i.encoded(),
                        }
                        for i in message.images
                    ]
                )
                if message.images
                else message.content,
            }
        )
    for tc in message.tool_calls:
        items.append(
            {
                "type": "function_call",
                "call_id": tc.id,
                "name": _wire_tool_name(tc.name, tool_aliases),
                "arguments": json.dumps(tc.arguments, sort_keys=True),
            }
        )
    return items


def _parse_sse_payload(data: str, url: str) -> dict[str, Any]:
    try:
        value = json.loads(data)
    except json.JSONDecodeError as exc:
        raise ProviderModelError(f"Provider returned invalid streaming JSON for {url}") from exc
    if not isinstance(value, dict):
        raise ProviderModelError(f"Unexpected streaming payload for {url}")
    return value


def _function_call_from_responses(raw: Any) -> ToolCall | None:
    if not isinstance(raw, dict) or raw.get("type") != "function_call":
        return None
    arguments_raw = raw.get("arguments") or "{}"
    invalid = False
    try:
        arguments = json.loads(arguments_raw) if isinstance(arguments_raw, str) else arguments_raw
    except json.JSONDecodeError:
        arguments = {}
        invalid = True
    if not isinstance(arguments, dict):
        arguments = {}
        invalid = True
    call_id = raw.get("call_id") or raw.get("id") or ""
    return ToolCall(
        id=str(call_id),
        name=str(raw.get("name") or ""),
        arguments=arguments,
        raw_arguments=arguments_raw if isinstance(arguments_raw, str) else None,
        arguments_invalid=invalid,
    )


def _usage_from_responses(raw: Any) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    inputs = raw.get("input_tokens_details")
    outputs = raw.get("output_tokens_details")
    return Usage(
        input_tokens=_optional_int(raw.get("input_tokens")),
        output_tokens=_optional_int(raw.get("output_tokens")),
        # Without these the cache looked unused and reasoning invisible.
        cached_input_tokens=_optional_int(
            inputs.get("cached_tokens") if isinstance(inputs, dict) else None
        ),
        reasoning_tokens=_optional_int(
            outputs.get("reasoning_tokens") if isinstance(outputs, dict) else None
        ),
    )


def _optional_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _response_from_responses(data: Any, url: str) -> ModelResponse:
    if not isinstance(data, dict):
        raise ProviderModelError(f"Unexpected responses payload from {url}")
    output = data.get(
        "output", [] if data.get("status") in {"failed", "cancelled", "incomplete"} else None
    )
    if not isinstance(output, list):
        raise ProviderModelError(f"Unexpected responses payload from {url}")
    content_parts: list[str] = []
    tool_calls: list[ToolCall] = []
    items: list[ModelItem] = []
    for item in output:
        if not isinstance(item, dict):
            continue
        items.append(
            ModelItem(
                type=str(item.get("type") or "unknown"),
                id=item.get("id") if isinstance(item.get("id"), str) else None,
                data={k: v for k, v in item.items() if k not in ("type", "id")},
            )
        )
        if item.get("type") == "message":
            for block in item.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "output_text":
                    content_parts.append(str(block.get("text") or ""))
        else:
            call = _function_call_from_responses(item)
            if call is not None and call.name:
                tool_calls.append(call)
    status = data.get("status")
    incomplete = data.get("incomplete_details") or {}
    if status in {"failed", "cancelled"}:
        details = {
            "kind": "RESPONSE_" + status.upper(),
            "response_id": data.get("id"),
            "partial_text": "".join(content_parts),
            "provider_error": data.get("error"),
            "partial": bool(content_parts),
        }
        if status == "failed" and data.get("error"):
            # Same taxonomy as an HTTP error: the provider's code decides
            # whether this was a quota, a rate limit or an outage.
            from rinari.providers.errors import classify_stream_error

            error = classify_stream_error(data["error"])
            error.details.update(details)
            raise error
        raise ProviderModelError("Provider response " + status, details=details)
    if status == "incomplete":
        # Never execute tools from an incomplete response, even syntactically valid ones.
        if incomplete.get("reason") != "max_output_tokens":
            raise ProviderModelError(
                "Provider response incomplete",
                details={
                    "kind": "RESPONSE_INCOMPLETE",
                    "reason": incomplete.get("reason"),
                    "partial_text": "".join(content_parts),
                    "partial": bool(content_parts),
                },
            )
        tool_calls = []
        stop_reason = StopReason.MAX_TOKENS
    elif tool_calls:
        stop_reason = StopReason.TOOL_CALLS
    else:
        stop_reason = StopReason.END_TURN
    provider_state: dict[str, Any] | None = None
    if isinstance(data.get("id"), str):
        provider_state = {"response_id": data["id"]}
    return ModelResponse(
        content="".join(content_parts),
        tool_calls=tuple(tool_calls),
        usage=_usage_from_responses(data.get("usage")),
        stop_reason=stop_reason,
        raw=data,
        items=tuple(items),
        provider_state=provider_state,
        continuation={"protocol": "responses", "items": output} if status != "incomplete" else None,
    )


class _ResponsesStreamAccumulator:
    """Reassembles a Responses API SSE stream.

    Text deltas go live to on_delta; the terminal response.completed event
    is authoritative for content, tool calls, and usage. The ChatGPT
    subscription backend ends with an empty `output` and delivers each item
    only in `response.output_item.done`, so those are kept, in output order,
    for a terminal event that carries none.
    """

    def __init__(self, tool_input_observer: Callable | None = None, request: Any = None) -> None:
        self._tool_input = tool_input_observer
        self._request = request
        self._tool_names: dict[str, str] = {}
        self._text_parts: list[str] = []
        self._completed: dict[str, Any] | None = None
        self._items: dict[int, dict[str, Any]] = {}
        self.last_event: str | None = None
        self.response_id: str | None = None
        self._sequences: set[int] = set()

    def update(self, event: dict[str, Any], on_delta: Callable[[str], None]) -> None:
        sequence = event.get("sequence_number")
        if isinstance(sequence, int):
            if sequence in self._sequences:
                return
            self._sequences.add(sequence)
        event_type = event.get("type")
        self.last_event = event_type
        if isinstance(event.get("response"), dict):
            self.response_id = event["response"].get("id", self.response_id)
        if self._completed is not None:
            return
        if event_type == "error":
            from rinari.providers.errors import classify_stream_error

            said = event["error"] if isinstance(event.get("error"), dict) else event
            fields = {k: said.get(k) for k in ("message", "code", "type") if said.get(k)}
            error = classify_stream_error({**fields, "status": event.get("status")})
            error.details.update(
                {
                    "kind": "RESPONSE_FAILED",
                    "provider_error": said.get("message"),
                    "partial_text": "".join(self._text_parts),
                    "response_id": self.response_id,
                    "partial": bool(self._text_parts),
                }
            )
            raise error
        if event_type == "response.output_text.delta":
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                self._text_parts.append(delta)
                on_delta(delta)
        elif event_type == "response.output_item.added" and self._tool_input is not None:
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                self._tool_names[str(item.get("id"))] = str(item.get("name") or "")
        elif event_type == "response.function_call_arguments.delta" and self._tool_input:
            # How much of a tool call is written so far (F26, plan 0.4.0 v2).
            with contextlib.suppress(Exception):
                self._tool_input(
                    self._tool_names.get(str(event.get("item_id"))), event.get("delta")
                )
        elif event_type == "response.output_item.done":
            item = event.get("item")
            if isinstance(item, dict):
                index = event.get("output_index")
                position = index if isinstance(index, int) else len(self._items)
                self._items[position] = item
                if item.get("type") == "function_call" and self._request is not None:
                    # Final once done: announced before the response ends (function 8).
                    from rinari.providers.adapters.early_calls import announce

                    announce(
                        self._request,
                        item.get("call_id") or item.get("id"),
                        item.get("name"),
                        item.get("arguments"),
                    )
        elif event_type in {
            "response.completed",
            "response.incomplete",
            "response.failed",
            "response.cancelled",
        }:
            response = event.get("response")
            if isinstance(response, dict):
                self._completed = {**response, "status": event_type.split(".")[-1]}

    def finalize(self, url: str) -> ModelResponse:
        if self._completed is None:
            raise NetworkError(
                "Response stream closed without a terminal event",
                details={
                    "kind": "STREAM_INTERRUPTED",
                    "partial": bool(self._text_parts),
                    "partial_text": "".join(self._text_parts),
                    "last_event": self.last_event,
                    "response_id": self.response_id,
                },
            )
        completed = self._completed
        if not completed.get("output") and self._items:
            completed = {**completed, "output": [self._items[i] for i in sorted(self._items)]}
        try:
            result = _response_from_responses(completed, url)
            if result.stop_reason == StopReason.MAX_TOKENS and not result.content:
                result = replace(result, content="".join(self._text_parts))
            return result
        except ProviderModelError as exc:
            if not exc.details.get("partial_text"):
                exc.details["partial_text"] = "".join(self._text_parts)
                exc.details["partial"] = bool(self._text_parts)
            exc.details.update(last_event=self.last_event, response_id=self.response_id)
            raise
