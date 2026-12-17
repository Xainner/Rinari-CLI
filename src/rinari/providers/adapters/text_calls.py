"""Tool calls a local model wrote as text (audit 2026-11, C1).

A chat-completions server turns the model's tool-call markup into structured
calls only when its chat template and grammar recognise it. When they do not
(an older template, no `--jinja`, a name the server would not match), the
call arrives as text and the turn ended with the markup as the answer.

Recovered only when nothing came structured, the request carried tools, and
every call found is a known wrapper naming one of those tools exactly:

- `<tool_call>{"name": …, "arguments": {…}}</tool_call>` (Hermes, Qwen)
- `<tool_call><function=NAME><parameter=K>V</parameter></function></tool_call>`
  and the same without `<tool_call>` (Qwen3-Coder)
- `<function=NAME>{…}</function>` (Llama 3.1)
- `[TOOL_CALLS] [{"name": …, "arguments": {…}}]` and
  `[TOOL_CALLS]NAME[ARGS]{…}` (Mistral)

Markup inside a ``` fence is an example, never a call. One unknown name and
nothing is recovered: the text stays as the model wrote it.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from rinari.models.types import ModelRequest, ModelResponse, StopReason, ToolCall

_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_HERMES = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)
_XML_CALL = re.compile(
    r"(?:<tool_call>\s*)?<function=([^>\s]+)>\s*((?:<parameter=[^>]+>.*?</parameter>\s*)*)"
    r"</function>(?:\s*</tool_call>)?",
    re.S,
)
_XML_PARAM = re.compile(r"<parameter=([^>]+)>\n?(.*?)\n?</parameter>", re.S)
_LLAMA = re.compile(r"<function=([^>\s]+)>\s*(\{.*?\})\s*</function>", re.S)
_MISTRAL_LIST = re.compile(r"\[TOOL_CALLS\]\s*(\[.*\])", re.S)
_MISTRAL_ARGS = re.compile(
    r"\[TOOL_CALLS\]\s*([\w.\-]+)\s*\[ARGS\]\s*(\{.*?\})(?=\s*\[TOOL_CALLS\]|\s*$)", re.S
)


def _outside_fences(text: str) -> list[tuple[int, int]]:
    return [match.span() for match in _FENCE.finditer(text)]


def _in(spans: list[tuple[int, int]], position: int) -> bool:
    return any(start <= position < end for start, end in spans)


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _from_payload(payload: Any) -> tuple[str, Any] | None:
    if not isinstance(payload, dict) or not isinstance(payload.get("name"), str):
        return None
    arguments = payload.get("arguments", payload.get("parameters", {}))
    if isinstance(arguments, str):
        arguments = _json_object(arguments) if arguments.strip() else {}
    return (payload["name"], arguments) if isinstance(arguments, dict) else None


def _xml_value(raw: str, spec: dict[str, Any]) -> Any:
    kind = spec.get("type")
    kinds = kind if isinstance(kind, list) else [kind]
    if "string" in kinds or kind is None:
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _found(text: str, schemas: dict[str, dict]) -> list[tuple[int, int, str, Any]]:
    """(start, end, name, arguments) of each wrapper outside a fence, in order."""
    fences = _outside_fences(text)
    found: list[tuple[int, int, str, Any]] = []
    taken: list[tuple[int, int]] = []

    def add(start: int, end: int, name: str, arguments: Any, *, more: bool = False) -> None:
        # `more`: another call of a list already taken at this span.
        if _in(fences, start) or (not more and any(s <= start < e for s, e in taken)):
            return
        taken.append((start, end))
        found.append((start, end, name, arguments))

    for match in _XML_CALL.finditer(text):
        name = match.group(1)
        properties = (schemas.get(name) or {}).get("properties") or {}
        arguments = {
            key.strip(): _xml_value(value, properties.get(key.strip()) or {})
            for key, value in _XML_PARAM.findall(match.group(2))
        }
        add(match.start(), match.end(), name, arguments)
    for match in _HERMES.finditer(text):
        parsed = _from_payload(_json_object(match.group(1)))
        add(match.start(), match.end(), *(parsed or ("", None)))
    for match in _LLAMA.finditer(text):
        add(match.start(), match.end(), match.group(1), _json_object(match.group(2)))
    for match in _MISTRAL_ARGS.finditer(text):
        add(match.start(), match.end(), match.group(1), _json_object(match.group(2)))
    for match in _MISTRAL_LIST.finditer(text):
        try:
            items = json.loads(match.group(1))
        except ValueError:
            items = None
        if not isinstance(items, list):
            add(match.start(), match.end(), "", None)
            continue
        if _in(fences, match.start()) or any(s <= match.start() < e for s, e in taken):
            continue
        for index, item in enumerate(items):
            parsed = _from_payload(item)
            # One span for the list: the first call carries it, the rest follow.
            add(match.start() + index, match.end(), *(parsed or ("", None)), more=index > 0)
    found.sort(key=lambda item: item[0])
    return found


def recover(
    response: ModelResponse,
    request: ModelRequest,
    wire_name: Callable[[str], str] = lambda name: name,
) -> ModelResponse:
    """The response with its text-written calls made structured, or unchanged."""
    text = response.content or ""
    if (
        response.tool_calls
        or not request.tools
        or not text
        or response.stop_reason is StopReason.MAX_TOKENS
        or not any(mark in text for mark in ("<tool_call>", "<function=", "[TOOL_CALLS]"))
    ):
        return response
    # The model may write the name it saw (fs_read) or the one prompts use (fs.read).
    names: dict[str, str] = {}
    schemas: dict[str, dict] = {}
    for tool in request.tools:
        wire = wire_name(tool.name)
        names[tool.name] = names[wire] = wire
        schemas[tool.name] = schemas[wire] = tool.parameters or {}
    found = _found(text, schemas)
    if not found or any(
        name not in names or not isinstance(args, dict) for _, _, name, args in found
    ):
        return response
    calls = tuple(
        ToolCall(
            id=f"call_text_{uuid.uuid4().hex[:12]}",
            name=names[name],
            arguments=arguments,
            raw_arguments=json.dumps(arguments, ensure_ascii=False),
        )
        for _, _, name, arguments in found
    )
    kept, last = [], 0
    for start, end, _, _ in found:
        if start >= last:
            kept.append(text[last:start])
            last = end
    kept.append(text[last:])
    content = "".join(kept).strip()
    continuation = response.continuation
    if continuation and continuation.get("protocol") == "chat":
        message = dict(continuation.get("message") or {})
        message["content"] = content or None
        message["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.raw_arguments},
            }
            for call in calls
        ]
        continuation = {**continuation, "message": message}
    return replace(
        response,
        content=content,
        tool_calls=calls,
        stop_reason=StopReason.TOOL_CALLS,
        continuation=continuation,
    )
