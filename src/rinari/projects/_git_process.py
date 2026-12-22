"""Bounded Git probes that cannot strand Python on inherited Windows pipes."""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from rinari.runtime.cancellation import CancellationToken
from rinari.shared.output_text import decode_output
from rinari.shared.programs import own_program

_CONFIG = ("-c", "core.fsmonitor=false", "-c", "core.quotepath=false")


@dataclass(frozen=True, slots=True)
class GitCommandResult:
    stdout: str
    returncode: int | None
    timed_out: bool = False
    error: str | None = None
    stderr: str = ""


def _terminate_tree(proc: subprocess.Popen[bytes]) -> None:
    """Terminate the command and every descendant without inheriting pipes."""
    poll = getattr(proc, "poll", None)
    if poll is not None and poll() is not None:
        return
    pid = getattr(proc, "pid", None)
    if os.name == "nt" and pid is not None:
        # Git frequently launches helpers on Windows. Killing only git.exe can
        # leave a helper alive, which in turn can strand a caller indefinitely.
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [own_program("taskkill"), "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.0,
                check=False,
            )
    elif os.name != "nt" and pid is not None:
        with suppress(OSError):
            os.killpg(pid, signal.SIGKILL)
    with suppress(OSError):
        proc.kill()
    with suppress(OSError, subprocess.TimeoutExpired):
        proc.wait(timeout=0.5)


def run_git(
    cwd: Path,
    args: list[str],
    *,
    timeout_s: float,
    cancellation: CancellationToken | None = None,
) -> GitCommandResult:
    """Run one bounded Git probe and preserve a structured failure reason.

    A name with accents comes as it is in what git prints for people (a diff,
    a `--stat`). A list of files to read back asks for `-z` (`shared.git_names`).
    """
    return run_process(
        [own_program("git"), "--no-pager", *_CONFIG, *args],
        cwd,
        timeout_s=timeout_s,
        cancellation=cancellation,
        env={"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"},
        label=f"git {' '.join(args)}",
    )


def run_process(
    argv: list[str],
    cwd: Path,
    *,
    timeout_s: float,
    cancellation: CancellationToken | None = None,
    env: dict[str, str] | None = None,
    label: str | None = None,
) -> GitCommandResult:
    """One bounded child process (git, gh) with the same Windows-safe pipes."""
    label = label or " ".join(argv)
    started = time.monotonic()
    try:
        if cancellation is not None:
            cancellation.throw_if_cancelled()
        with (
            tempfile.TemporaryFile(mode="w+b") as output,
            tempfile.TemporaryFile(mode="w+b") as diagnostics,
        ):
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                stdout=output,
                stderr=diagnostics,
                stdin=subprocess.DEVNULL,
                creationflags=creationflags,
                start_new_session=os.name != "nt",
                env={**os.environ, **(env or {})},
            )
            unsubscribe = (
                cancellation.on_cancel(lambda: _terminate_tree(proc)) if cancellation else None
            )
            try:
                return_code = proc.wait(timeout=max(0.01, timeout_s))
            except subprocess.TimeoutExpired:
                _terminate_tree(proc)
                return GitCommandResult(
                    stdout="",
                    returncode=None,
                    timed_out=True,
                    error=f"{label} exceeded {timeout_s:.2f}s",
                )
            finally:
                if unsubscribe is not None:
                    unsubscribe()
            if cancellation is not None:
                cancellation.throw_if_cancelled()
            output.seek(0)
            raw = output.read()
            # A list of names (`-z`) is UTF-8. A diff has the lines of the files, in
            # the encoding each file is in.
            stdout = raw.decode("utf-8", "replace") if b"\0" in raw else decode_output(raw)
            diagnostics.seek(0)
            stderr = decode_output(diagnostics.read(8192))
            if return_code != 0:
                return GitCommandResult(
                    stdout=stdout,
                    returncode=return_code,
                    error=f"{label} exited with {return_code}",
                    stderr=stderr,
                )
            return GitCommandResult(stdout=stdout, returncode=return_code)
    except (OSError, subprocess.SubprocessError) as exc:
        return GitCommandResult(
            stdout="",
            returncode=None,
            error=f"{label} could not start: {exc}",
        )
    finally:
        # Keep the monotonic read here so clock instrumentation can wrap this
        # helper without changing its process-lifetime guarantee.
        _ = time.monotonic() - started


def capture_git(cwd: Path, args: list[str], *, timeout_s: float) -> str | None:
    """Return Git stdout, or ``None`` on failure/timeout.

    A PIPE-based ``subprocess.run`` can exceed its timeout indefinitely on
    Windows when a Git descendant inherits the pipe. A temporary file avoids
    reader threads and lets the caller return immediately after killing the
    direct child.
    """
    result = run_git(cwd, args, timeout_s=timeout_s)
    return result.stdout if result.returncode == 0 and not result.timed_out else None


__all__ = ["GitCommandResult", "capture_git", "run_git", "run_process"]
