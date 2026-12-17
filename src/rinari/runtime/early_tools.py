"""Readers started while the model still writes its response (audit 2026-11,
new function 8).

The loop waited for the whole response before running any tool. A streamed
call is final once the model closes it (`ModelRequest.tool_call_ready`), so a
call that only reads (`tools.scheduler.is_parallelizable`) and that the policy
allows without asking starts right then. The loop still handles every call
from the finished response in order, with its events and its decision; for a
call started early it takes that run's result instead of running it again.

What is never started early: a call that would ask the owner, write, act on
the outside, or one the turn's tool budget would not allow, and any call
after one of those in the same response: `fs.write a.txt` then `fs.read
a.txt` must read what was written. A started run the finished response does
not use (a different call, a call the owner had to approve after all)
finishes and is dropped: it only read.

`RINARI_EARLY_READS=0` turns it off, as a way back for one version.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

from rinari.models.types import ToolCall


def enabled() -> bool:
    return os.environ.get("RINARI_EARLY_READS") != "0"


def _key(arguments: Any) -> str:
    return json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)


class EarlyReads:
    def __init__(self, start: Callable[[ToolCall], Callable[[], Any] | None], limit: int) -> None:
        self._start = start
        self._limit = max(1, int(limit or 1))
        self._lock = threading.Lock()
        self._runs: dict[str, tuple[str, str, Future]] = {}
        # Calls are closed in the order the model wrote them: once one is not
        # started here, the ones after it wait for it, as the loop runs them.
        self._held = False

    def offer(self, call: ToolCall) -> None:
        """Told by the adapter (provider thread) when a call is closed."""
        with self._lock:
            if self._held or call.id in self._runs:
                return
            running = sum(1 for _, _, future in self._runs.values() if not future.done())
            if running >= self._limit:
                return  # a reader left for later: readers keep no order among them
        work = self._start(call)
        if work is None:
            with self._lock:
                self._held = True
            return
        from rinari.tools.executor import submit_read

        future = submit_read(work)
        with self._lock:
            self._runs[call.id] = (call.name, _key(call.arguments), future)

    def take(self, call: ToolCall) -> Future | None:
        """The run started for exactly this call, or None."""
        with self._lock:
            entry = self._runs.pop(call.id, None)
        if entry is None:
            return None
        name, key, future = entry
        if name != call.name or key != _key(call.arguments):
            return None
        return future

    def started(self) -> list[str]:
        with self._lock:
            return list(self._runs)
