"""NDJSON stdio transport: stdin requests, stdout responses/events, stderr diagnostics.

Rules (Rinari Code §6.2): one JSON object per line, stdout is protocol-only
(no banners, no ANSI), every response references a request id, async events
carry session/turn identifiers.

Turns run in worker threads while this loop keeps reading stdin, so
`session.turn.cancel` and `approval.resolve` arrive mid-turn. A dedicated
reader thread feeds requests; the main loop dispatches them and drains the
event outbox with bounded latency (TurnManager.EVENT_POLL_S).
"""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
from typing import Any, TextIO

from rinari.engine_protocol.errors import ENGINE_ERROR, RESPONSE_TOO_LARGE
from rinari.engine_protocol.frames import MAX_FRAME_BYTES, fit
from rinari.engine_protocol.server import EngineServer

EVENT_POLL_S = 0.05
# Requests slower than this get one stderr diagnostic line (desktop log
# shows them; stdout stays protocol-only). Helps catch stalls like a
# network-blocked call holding up later requests on the single loop.
SLOW_REQUEST_S = 10.0
# Stdin closing means the client left: the desktop quit, or is restarting the
# Engine. Running turns are cancelled (their history is kept) and the loop
# drains what they emit while they settle, bounded so the home lock is free
# for the next Engine within seconds. Waiting for them instead (it used to be
# up to 60 s) left a dev Engine under `uv run` alive with the lock after the
# app closed mid-turn, and the next start failed with «Another Rinari engine
# is already using …».
EOF_DRAIN_WAIT_S = 5.0

_EOF = object()


def _reader(inp: TextIO, requests: queue.Queue) -> None:
    try:
        for line in inp:
            requests.put(line)
    finally:
        requests.put(_EOF)


def _method_of(request_line: str | None) -> str:
    try:
        method = json.loads(request_line or "").get("method")
    except (ValueError, AttributeError):
        return "unknown"
    return method if isinstance(method, str) else "unknown"


def _bounded(
    payload: dict[str, Any], line: str, err: TextIO, request_line: str | None
) -> str | None:
    """A line the desktop can read, or None when an event cannot be reduced.

    The desktop drops the whole connection on a longer line, so one oversized
    answer would fail every later request until a restart.
    """
    size = len(line)
    if "ok" in payload and "id" in payload:
        method = _method_of(request_line)
        print(f"engine: response to {method} is {size} bytes; sent as an error", file=err)
        return json.dumps(
            {
                "id": payload["id"],
                "ok": False,
                "error": {
                    "code": RESPONSE_TOO_LARGE,
                    "message": (
                        f"The response to {method} is {size} bytes, over the "
                        f"{MAX_FRAME_BYTES}-byte protocol limit."
                    ),
                    "retryable": False,
                    "details": {"method": method, "bytes": size, "limit": MAX_FRAME_BYTES},
                },
            }
        )
    name = payload.get("event", "unknown")
    reduced = json.dumps(fit(payload, MAX_FRAME_BYTES))
    if len(reduced) <= MAX_FRAME_BYTES:
        print(f"engine: event {name} was {size} bytes; long strings shortened", file=err)
        return reduced
    print(f"engine: event {name} is {size} bytes; dropped", file=err)
    return None


def _emit(
    out: TextIO,
    payload: dict[str, Any],
    err: TextIO | None = None,
    request_line: str | None = None,
) -> bool:
    try:
        line = json.dumps(payload)
    except (TypeError, ValueError) as exc:
        # The error of that request, or one event less: it used to end the loop,
        # and with it every conversation that was running.
        name = payload.get("event") or f"response to {_method_of(request_line)}"
        print(f"engine: {name} could not be written: {exc}", file=err or sys.stderr)
        if "ok" not in payload or "id" not in payload:
            return True
        message = f"The {name} could not be written: {exc}"
        error = {"code": ENGINE_ERROR, "message": message, "retryable": False, "details": {}}
        line = json.dumps({"id": payload["id"], "ok": False, "error": error})
    if len(line) > MAX_FRAME_BYTES:
        bounded = _bounded(payload, line, err or sys.stderr, request_line)
        if bounded is None:
            return True
        line = bounded
    try:
        out.write(line + "\n")
        out.flush()
    except BrokenPipeError:
        return False
    return True


def run_stdio(
    server: EngineServer,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    # The wire contract is UTF-8, independent of the Windows console locale.
    # Leave injected test/embedded streams under the caller's ownership.
    if stdin is None and hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="strict")
    if stdout is None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="strict")
    inp = stdin or sys.stdin
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    if not _emit(out, server.hello(), err):
        return 0
    requests: queue.Queue = queue.Queue()
    thread = threading.Thread(target=_reader, args=(inp, requests), daemon=True)
    thread.start()
    eof = False
    eof_since = 0.0
    while True:
        if not eof:
            try:
                item = requests.get(timeout=EVENT_POLL_S)
            except queue.Empty:
                item = None
            if item is _EOF:
                eof = True
                eof_since = time.monotonic()
                server.cancel_all_turns()
            elif item is not None:
                started = time.monotonic()
                try:
                    response = server.handle_line(item)
                except Exception as exc:  # defensive: keep serving further requests
                    print(
                        f"engine: internal dispatch failure: {type(exc).__name__}: {exc}",
                        file=err,
                    )
                    continue
                elapsed = time.monotonic() - started
                if elapsed > SLOW_REQUEST_S:
                    print(
                        # The method only: parameters can carry paths or text.
                        f"engine: slow request {elapsed:.1f}s: {_method_of(item)}",
                        file=err,
                    )
                if response is not None and not _emit(out, response, err, item):
                    return 0
        drained_any = False
        for pending in server.drain_events():
            drained_any = True
            if not _emit(out, pending, err):
                return 0
        if eof:
            # Stdin closed: the cancelled turns settle and their last events
            # are still written while anyone reads. Quiescence needs
            # drain-empty *then* inactive: workers always emit the terminal
            # event before marking done, so this ordering cannot skip an event
            # emitted before we looked. Daemon workers die with the process if
            # the deadline hits.
            if not drained_any and not server.has_active_turns():
                late = server.drain_events()
                if not late and not server.has_active_turns():
                    return 0
                for pending in late:
                    if not _emit(out, pending, err):
                        return 0
            if time.monotonic() - eof_since > EOF_DRAIN_WAIT_S:
                return 0
            time.sleep(EVENT_POLL_S)
