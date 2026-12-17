"""Tool calls announced as soon as the model finished writing them (audit
2026-11, new function 8).

A streamed response writes its tool calls one after another; the loop used to
wait for the whole response before running any. Once a call's block is closed
it is final, so the adapters that stream calls in parts tell
`ModelRequest.tool_call_ready` about each one right then, and the runtime may
start the ones that only read while the model keeps writing. A call whose
arguments do not parse, or that has no id or name, is not announced: the
loop runs it from the finished response as before.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

from rinari.models.types import ToolCall


def announce(request: Any, call_id: Any, name: Any, raw: Any) -> None:
    hook = getattr(request, "tool_call_ready", None)
    if hook is None or not call_id or not name:
        return
    text = raw if isinstance(raw, str) and raw else "{}"
    try:
        arguments = json.loads(text)
    except ValueError:
        return
    if not isinstance(arguments, dict):
        return
    with contextlib.suppress(Exception):  # a listener never breaks the stream
        hook(ToolCall(id=str(call_id), name=str(name), arguments=arguments, raw_arguments=text))
