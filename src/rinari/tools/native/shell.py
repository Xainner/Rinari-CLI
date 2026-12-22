"""Shell execution with process-tree cancellation and output limits.

The shell is the universal escape hatch (harness.md section 16 of
AGENTS-style policy), always behind the Tool Runtime pipeline. Output is
bounded and spilled by the runtime when it exceeds the threshold.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any

from rinari.shared.output_text import OutputDecoder, decode_output
from rinari.tools import normalize
from rinari.tools.definition import (
    RISK_HIGH,
    SIDE_EFFECT_LOCAL_REVERSIBLE,
    ToolContext,
    ToolDefinition,
    ToolErrorCode,
    ToolErrorInfo,
    ToolResult,
)

DEFAULT_TIMEOUT_S = 60.0
MAX_OUTPUT_BYTES = 1_000_000
MAX_CAPTURE_BYTES = 50 * 1024 * 1024
# #32: a foreground command that reaches its time limit moves to the
# background instead of dying, unless the model asked for a short limit (it
# expected a quick answer) or the command waits for a person (ssh, editors).
SHORT_EXPLICIT_TIMEOUT_S = 30.0
_INTERACTIVE = ("vim", "vi", "nano", "emacs", "less", "more", "top", "htop", "man")


class ForegroundRun:
    """A shell.exec in the foreground that the owner can send to the background."""

    def __init__(self) -> None:
        self.requested = threading.Event()
        self.reason = ""

    def to_background(self, reason: str) -> None:
        self.reason = reason
        self.requested.set()


_FOREGROUND: dict[tuple[str, str], ForegroundRun] = {}
_FOREGROUND_LOCK = threading.Lock()


def request_background(session_id: str, tool_call_id: str, reason: str = "owner") -> bool:
    """Move a running foreground command to the background (#32). False if none."""
    with _FOREGROUND_LOCK:
        run = _FOREGROUND.get((session_id, tool_call_id))
    if run is None:
        return False
    run.to_background(reason)
    return True


def running_foreground(session_id: str) -> list[str]:
    """Tool call ids of this session's commands running in the foreground."""
    with _FOREGROUND_LOCK:
        return [call for (sid, call) in _FOREGROUND if sid == session_id]


def _waits_for_a_person(command: Any) -> bool:
    text = command if isinstance(command, str) else " ".join(map(str, command or []))
    words = text.strip().split()
    if not words:
        return False
    program = os.path.basename(words[0]).lower().removesuffix(".exe")
    if program in _INTERACTIVE:
        return True
    # ssh with no remote command opens an interactive shell.
    return program == "ssh" and len([w for w in words[1:] if not w.startswith("-")]) <= 1


def resolve_argv(command: Any, env: dict[str, str]) -> Any:
    """What to start for a command: a text for the shell, or a program's words.

    Find argv[0] on PATH the way a Windows shell would.

    Without a shell, CreateProcess only finds `.exe` files: `npm`, `npx` or
    `yarn` are `.cmd` scripts, so `argv: ["npm", "test"]` failed with
    FileNotFoundError before running anything. PATHEXT is applied against the
    PATH the process will get. The project is not searched, like PowerShell: a
    `git.cmd` inside it must not stand in for git, nor with `rinari` running in
    its terminal. A name with a directory is left alone.

    Two kinds of program read their command line in their own way, and get their
    words as they are: a `.cmd` or `.bat` in a line for cmd, and Git's bash its
    script in `env`, which is changed for that. Raises `CannotStart` for words
    that a `.cmd` cannot be given.
    """
    if sys.platform != "win32" or not command:
        return command
    if isinstance(command, str):
        # Without the `@`, cmd takes `git status` for a `git status.bat` there,
        # and next to it the `2` of `2>nul dir` for a program.
        return "@ " + command
    program = command[0]
    if not os.path.dirname(program):
        system = os.environ.get("SYSTEMROOT") or r"C:\Windows"
        places = (
            env.get("PATH") or env.get("Path") or "",
            # Where Windows looks by itself, but for the folder this process is in.
            os.environ.get("PATH", ""),
            os.path.dirname(sys.executable),
            os.path.join(system, "System32"),
            system,
        )
        program = _on_path(program, os.pathsep.join(places))
        if program is None:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), command[0])
    given = command[1:]
    if program.lower().endswith((".cmd", ".bat")):
        return _batch_line(program, given)
    if _is_msys_shell(program):
        from rinari.policy.command_line import sh_operand

        at, asked, _ = sh_operand(given)
        if asked and at < len(given):
            env[_SCRIPT] = given[at]
            if any(map(_SHOWS_ITS_LINES.fullmatch, given[:at])):
                again = f'"$BASH" "${{@:1:$0}}" "${_SCRIPT}" "${{@:$0+1}}"'
                rest = [*given[:at], *given[at + 1 :]]
                given = ["-c", f"export -n {_SCRIPT}; exec {again}", str(at), *rest]
            else:
                given[at] = f'export -n {_SCRIPT}; eval "${_SCRIPT}"'
    return [program, *given]


# cmd looks for a program in its folder before PATH, unless this is set: with a
# command that only reads, which is never asked, that ran the project's `git.cmd`.
NOT_FROM_ITS_FOLDER = {"NoDefaultCurrentDirectoryInExePath": "1"}


def _on_path(program: str, path: str) -> str | None:
    """`shutil.which` on Windows, but for the folder this process is in, which it
    looks in first."""
    pathext = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
    kinds = [kind for kind in pathext.split(";") if kind]
    if program.lower().endswith(tuple(kind.lower() for kind in kinds)):
        kinds = [""]
    elif os.path.splitext(program)[1]:
        kinds.append("")
    for folder in path.split(os.pathsep):
        folder = folder.strip().strip('"')
        if not program or not os.path.isabs(folder):
            continue
        for kind in kinds:
            found = os.path.join(folder, program + kind)
            if os.path.isfile(found):
                return found
    return None


class CannotStart(ValueError):
    """Why a command cannot be given to its program, in words for the model."""


def start_error(exc: Exception) -> str | None:
    """What the model can put right when a command did not start, if anything."""
    if isinstance(exc, CannotStart):
        return str(exc)
    # Windows says it as «file not found», as if the program were missing.
    if getattr(exc, "winerror", None) == 206 or getattr(exc, "errno", None) == errno.E2BIG:
        return (
            "The command is too long for this system to start it, and nothing ran. "
            "Write it to a file and run that file."
        )
    return None


def _batch_line(script: str, given: list[str]) -> str:
    """The line that gives a `.cmd` (npm, npx, yarn) its words as they are.

    Windows starts one with cmd, which reads the words again: `react@^18` lost
    its `^`, `react@>=18` wrote a file and `a&b` ran `b`. Nothing of that has a
    meaning in quotes, where a quote is `""`; `%%cd:~,%` is a `%` and nothing
    more. A word without any of it goes bare: scripts compare `"%1"`.
    """
    words = []
    for word in (script, *given):
        if "\r" in word or "\n" in word:
            raise CannotStart(
                f"{os.path.basename(script)} is a cmd script, and cmd ends a line at the first "
                "line break: it cannot be given one inside an argument. Nothing ran. Write the "
                "text to a file, or run the program that the script starts."
            )
        if word is script or not re.fullmatch(r"[\w#$*+\-./:?@\\]*[\w#$*+\-./:?@]", word):
            word = re.sub(r'(\\*)"', r'\1\1""', word)
            word = re.sub(r"(\\+)$", r"\1\1", word).replace("%", "%%cd:~,%")
            word = f'"{word}"'
        words.append(word)
    cmd = os.environ.get("COMSPEC") or "cmd.exe"
    return f'"{cmd}" /d /e:ON /v:OFF /s /c "{" ".join(words)}"'


# Bash takes its command line apart by itself on Windows: it drops one of each
# two `\\`, expands `{a,b}` and cuts a script after some 8 000 characters, with
# exit code 0 when that is in the middle of a document. A variable arrives whole.
_SCRIPT = "RINARI_SCRIPT"
# With these it would show the line that runs the variable, or not run it: a
# second bash is given them, as only the first one is started by Windows.
_SHOWS_ITS_LINES = re.compile(r"-[A-Za-z]*[nvx].*|--verbose|noexec|verbose|xtrace")


def _is_msys_shell(program: str) -> bool:
    """Git's bash or MSYS2's or Cygwin's; not WSL's, which gets no variables."""
    folder, name = os.path.split(program)
    return name.lower().removesuffix(".exe") in ("bash", "sh") and any(
        os.path.isfile(os.path.join(folder, *at))
        for at in (("msys-2.0.dll",), ("cygwin1.dll",), ("..", "usr", "bin", "msys-2.0.dll"))
    )


SHELLS = ("default", "cmd", "powershell", "bash", "sh")


def shell_argv(command: Any, shell: Any) -> Any:
    """`command` run by the requested shell, as argv; unchanged for the default.

    Models write bash or PowerShell while Windows runs cmd.exe: `;`, `| head`
    and `$var` failed there. Choosing the shell is explicit and only wraps the
    command at launch, so policy still classifies the command text itself.
    Raises ValueError with what to do when the shell is not available.
    """
    if not isinstance(command, str) or shell in (None, "", "default"):
        return command
    import shutil

    if shell == "powershell":
        program = shutil.which("pwsh") or shutil.which("powershell")
        if not program:
            raise ValueError("PowerShell is not installed; use the default shell")
        return [program, "-NoProfile", "-NonInteractive", "-Command", command]
    if shell == "cmd":
        if sys.platform != "win32":
            raise ValueError("cmd is only available on Windows")
        return command  # the default there; in a list its quotes would get a `\`
    if shell in ("bash", "sh"):
        program = _bash() if shell == "bash" else shutil.which("sh") or _bash()
        if not program:
            raise ValueError(f"{shell} is not installed; use the default shell")
        return [program, "-c", command]
    raise ValueError(f"shell must be one of {', '.join(SHELLS)}")


def _bash() -> str | None:
    import shutil

    if sys.platform == "win32":
        # Git for Windows' bash, not the WSL launcher in System32: that one
        # runs inside a Linux distribution that cannot see this session's paths.
        # Prefer the bin/bash.exe launcher: it sets up the PATH for grep,
        # head and the other tools. git.exe lives in cmd/ or mingw64/bin/.
        git = shutil.which("git")
        if git:
            base = os.path.dirname(os.path.dirname(git))
            for root in (base, os.path.dirname(base)):
                path = os.path.join(root, "bin", "bash.exe")
                if os.path.isfile(path):
                    return path
        found = shutil.which("bash")
        return found if found and "system32" not in found.lower() else None
    return shutil.which("bash")


SHELL_SCHEMA = {
    "type": "string",
    "enum": list(SHELLS),
    "description": (
        "Default: cmd.exe on Windows, /bin/sh elsewhere; powershell and bash take their own syntax."
    ),
}


def _ok(data: Any) -> ToolResult:
    return ToolResult(ok=True, data=data)


def _fail(
    code: ToolErrorCode, message: str, *, retryable: bool = False, data: Any = None
) -> ToolResult:
    return ToolResult(
        ok=False,
        error=ToolErrorInfo(code=code, message=message, retryable=retryable),
        data=data,
    )


def _drain(stream, buffer: _BoundedBuffer, name: str, sink=None, capture=None) -> None:
    decoder = OutputDecoder()
    try:
        while True:
            # BufferedReader.read(n) may wait for n bytes or EOF.  A process
            # that prints a short line and then waits would therefore never
            # reach the live sink.  read1 asks the pipe for whatever is
            # available now while retaining the bounded drain.
            reader = getattr(stream, "read1", stream.read)
            chunk = reader(65536)
            if not chunk:
                break
            admitted = capture.write(name, chunk) if capture is not None else chunk
            buffer.write(admitted)
            if sink is not None and admitted:
                with contextlib.suppress(Exception):  # display never breaks the drain
                    text = decoder.decode(admitted)
                    if text:
                        sink(name, text)
        if sink is not None:
            with contextlib.suppress(Exception):
                tail = decoder.decode(b"", final=True)
                if tail:
                    sink(name, tail)
    except (OSError, ValueError):
        pass
    finally:
        buffer.ended = True


def _terminate(process: subprocess.Popen, job: Any) -> None:
    """End a command and everything it started: the job, else the process tree."""
    if job is not None and job.terminate():
        return
    _kill_tree(process)


def _kill_tree(process: subprocess.Popen) -> None:
    if sys.platform == "win32":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                # 1 s was not enough with the machine loaded (#90).
                timeout=5.0,
                check=False,
            )
        with contextlib.suppress(OSError):
            if process.poll() is None:
                process.kill()
    else:
        import signal

        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()


class _ExecutionCapture:
    """A shared byte budget for both output streams, independent of UI limits."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.remaining = MAX_CAPTURE_BYTES
        self.streams = {"stdout": [], "stderr": []}
        self.truncated = False

    def write(self, name: str, chunk: bytes) -> bytes:
        with self.lock:
            admitted = chunk[: self.remaining]
            self.remaining -= len(admitted)
            self.streams[name].append(admitted) if admitted else None
            self.truncated |= len(admitted) < len(chunk)
            return admitted

    def result(self) -> dict:
        return {
            **{
                name: decode_output(b"".join(chunks), cut_end=self.truncated)
                for name, chunks in self.streams.items()
            },
            "truncated": self.truncated,
        }


class _BoundedBuffer:
    def __init__(self, max_bytes: int) -> None:
        self._max = max_bytes
        self.chunks: list[bytes] = []
        self.size = 0
        self.truncated = False
        #: Nothing more is coming: what looks like half a character is all of it.
        self.ended = False

    def write(self, data: bytes) -> int:
        if self.size < self._max:
            room = self._max - self.size
            self.chunks.append(data[:room])
            self.size += min(len(data), room)
            if len(data) > room:
                self.truncated = True
        elif data:
            self.truncated = True
        return len(data)

    def text(self) -> str:
        return decode_output(b"".join(self.chunks), cut_end=self.truncated or not self.ended)


def effective_timeout(requested: Any, default: float, ctx: ToolContext) -> dict[str, Any]:
    """Seconds a wait may last and where that number came from.

    The tool's own deadline (its timeout_ms metadata, narrowed by the turn)
    caps the request: a handler that waits past it would outlive the limit
    the runtime promised. ``source`` lets the model and the UI say why a
    command stopped instead of guessing at a fixed cap.
    """
    try:
        value = float(requested) if requested is not None else default
        source = "argument" if requested is not None else "default"
    except (TypeError, ValueError):
        value, source = default, "default"
    if ctx.deadline_at is not None:
        remaining = max(0.0, ctx.deadline_at - time.time())
        if remaining < value:
            value, source = remaining, "deadline"
    return {
        "requested_s": requested if isinstance(requested, (int, float)) else None,
        "effective_s": round(value, 3),
        "source": source,
    }


def timeout_message(timeout: dict[str, Any]) -> str:
    seconds = f"{timeout['effective_s']:.0f}s"
    if timeout["source"] == "default":
        return f"Command exceeded the default {seconds} (timeout_s was not set) and was terminated"
    if timeout["source"] == "deadline":
        return (
            f"Command reached the tool's execution limit after {seconds} and was terminated; "
            "use background=true and process.wait for longer work"
        )
    return f"Command exceeded timeout_s={seconds} and was terminated"


def shell_exec(input: dict, ctx: ToolContext) -> ToolResult:
    command = input.get("argv") if "argv" in input else input.get("command")
    if isinstance(command, list):
        if not command or not all(isinstance(s, str) and "\0" not in s for s in command):
            return _fail(
                ToolErrorCode.INVALID_ARGUMENT, "argv must be non-empty strings without NUL"
            )
    elif not isinstance(command, str) or not command.strip():
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "command or argv is required")
    if "argv" in input and "command" in input:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, "Use command or argv, not both")
    verifies = input.get("verifies")
    if verifies is not None:
        from rinari.tools.native.verify import COMMAND_KINDS

        if verifies not in COMMAND_KINDS:
            return _fail(
                ToolErrorCode.INVALID_ARGUMENT,
                f"verifies must be one of: {', '.join(COMMAND_KINDS)}",
            )
        if input.get("background"):
            # Evidence comes from the exit code, which a background run has not got.
            return _fail(
                ToolErrorCode.INVALID_ARGUMENT,
                "verifies needs the command's exit code: run the check in the foreground "
                "(with a longer timeout_s if it is slow), not with background=true",
            )
    if input.get("background"):
        from rinari.tools.native.process import process_start

        return process_start(input, ctx)
    try:
        command = shell_argv(command, input.get("shell"))
    except ValueError as exc:
        return _fail(ToolErrorCode.INVALID_ARGUMENT, str(exc))
    if ctx.cancellation is not None:
        ctx.cancellation.throw_if_cancelled()

    timeout = effective_timeout(input.get("timeout_s"), DEFAULT_TIMEOUT_S, ctx)
    timeout_s = timeout["effective_s"]
    env = dict(os.environ)
    if isinstance(input.get("env"), dict):
        env.update({str(k): str(v) for k, v in input["env"].items()})
    if ctx.environment:
        env.update(ctx.environment)
    if _only_reads(input):
        env.update(NOT_FROM_ITS_FOLDER)

    cwd_arg = input.get("cwd")
    if cwd_arg:
        if not isinstance(cwd_arg, str):
            return _fail(ToolErrorCode.INVALID_ARGUMENT, "cwd must be a string")
        try:
            cwd_resolved = ctx.sandbox.resolve(cwd_arg, base=ctx.cwd)
            ctx.sandbox.assert_readable(cwd_resolved)
        except Exception as exc:
            return _fail(ToolErrorCode.SANDBOX_VIOLATION, getattr(exc, "message", str(exc)))
        if not cwd_resolved.is_dir():
            return _fail(ToolErrorCode.NOT_FOUND, f"cwd is not a directory: {cwd_arg}")
        cwd: str | None = str(cwd_resolved)
    else:
        cwd = str(ctx.cwd)

    max_bytes = min(ctx.limits.max_output_bytes, MAX_OUTPUT_BYTES)
    # The same buffers as a background process: if this command moves to the
    # background (#32), the registry takes them with the output so far.
    from rinari.tools.native.process import _ProcessBuffer

    stdout = _ProcessBuffer(max_bytes)
    stderr = _ProcessBuffer(max_bytes)
    capture = _ExecutionCapture()

    kwargs: dict[str, Any] = {
        "shell": not isinstance(command, list),
        # shell.exec is deliberately non-interactive. In particular this
        # prevents ssh from inheriting an unusable stdin and waiting forever.
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "cwd": cwd,
        "env": env,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True

    from rinari.tools.native.jobs import popen_in_job

    try:
        process, job = popen_in_job(resolve_argv(command, env), **kwargs)
    except (OSError, ValueError) as exc:
        if reason := start_error(exc):
            return _fail(ToolErrorCode.INVALID_ARGUMENT, reason)
        return _fail(
            ToolErrorCode.DEPENDENCY_ERROR, f"Failed to start process: {exc.__class__.__name__}"
        )

    sink = ctx.output_sink
    readers = []
    if process.stdout is not None:
        readers.append(
            threading.Thread(
                target=_drain, args=(process.stdout, stdout, "stdout", sink, capture), daemon=True
            )
        )
    if process.stderr is not None:
        readers.append(
            threading.Thread(
                target=_drain, args=(process.stderr, stderr, "stderr", sink, capture), daemon=True
            )
        )
    for reader in readers:
        reader.start()

    timed_out = False
    cancelled = False
    cancellation = ctx.cancellation
    remove_cancel_callback = None
    if cancellation is not None:

        def terminate_on_cancel() -> None:
            if process.poll() is None:
                _terminate(process, job)

        remove_cancel_callback = cancellation.on_cancel(terminate_on_cancel)
    registry = getattr(ctx, "processes", None)
    from rinari.tools.native.process import ProcessRegistry

    can_background = isinstance(registry, ProcessRegistry) and bool(ctx.tool_call_id)
    run = ForegroundRun()
    key = (ctx.session_id, ctx.tool_call_id)
    if can_background:
        with _FOREGROUND_LOCK:
            _FOREGROUND[key] = run
    explicit = timeout["source"] == "argument"
    background_on_timeout = (
        can_background
        and not (explicit and timeout_s <= SHORT_EXPLICIT_TIMEOUT_S)
        and not _waits_for_a_person(input.get("argv") or input.get("command"))
        and timeout["source"] != "deadline"
    )
    moved: str | None = None
    try:
        deadline = time.monotonic() + timeout_s
        while process.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if background_on_timeout:
                    run.to_background("timeout")
                else:
                    timed_out = True
                    _terminate(process, job)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        process.wait(timeout=1)
                    break
            if run.requested.is_set():
                moved = registry.adopt(process, job, command, cwd or "", stdout, stderr, readers)
                break
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=min(0.2, max(remaining, 0.01)))
    finally:
        if can_background:
            with _FOREGROUND_LOCK:
                _FOREGROUND.pop(key, None)
        if remove_cancel_callback is not None:
            remove_cancel_callback()
        cancelled = cancellation is not None and cancellation.cancelled
        if moved is None and process.poll() is None:
            _terminate(process, job)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=1)
        if moved is None:
            for reader in readers:
                reader.join(timeout=1)
            if job is not None:
                job.close()

    if moved is not None:
        why = (
            "Moved to the background by the user"
            if run.reason != "timeout"
            else f"Still running after {timeout_s:.0f}s, so it moved to the background"
        )
        return _ok(
            {
                "command": command,
                "cwd": cwd,
                "background": True,
                "handle": moved,
                "reason": run.reason or "owner",
                "stdout": stdout.text()[-4000:],
                "stderr": stderr.text()[-4000:],
                "note": f"{why}: {moved}. Its output keeps arriving; read it with "
                "process.logs or wait with process.wait.",
                **_follow_ups(ctx),
                **_not_recorded(input, "it is still running, with no exit code yet"),
            }
        )

    exit_code = process.returncode if process.returncode is not None else -1
    expected = input.get("expect_exit")
    expected = [expected] if isinstance(expected, int) else list(expected or [])
    data = {
        "command": command,
        "cwd": cwd,
        "exit_code": exit_code,
        "stdout": stdout.text(),
        "stderr": stderr.text(),
        "truncated": stdout.truncated or stderr.truncated,
        "timeout": timeout,
    }
    if expected and exit_code != 0 and exit_code in expected:
        # A red the model asked for on purpose is not a failed tool: it no
        # longer counts as an incident nor dirties the metrics (F4, F27).
        data["expected_exit"] = expected
        data["as_expected"] = True
    if verifies is not None:
        # Review 2026-12 B2: the check the model declared leaves its own
        # evidence, without a verify.record call that repeats the run. Only
        # exit 0 is a pass; a red is recorded as failed, and one past its time
        # as an error, so a pass of another check cannot hide it (2026-12
        # review). A red the model expected (a test that must fail before the
        # fix) and a run the owner stopped say nothing about the work.
        if cancelled:
            data.update(_not_recorded(input, "it did not finish"))
        elif exit_code != 0 and data.get("as_expected"):
            data.update(_not_recorded(input, f"it exited with {exit_code}, as expected"))
        else:
            from rinari.tools.definition import command_text
            from rinari.tools.native.verify import record_command_evidence

            data["evidence"] = record_command_evidence(
                ctx,
                verifies,
                command_text(input),
                stdout.tail_text(),
                stderr.tail_text(),
                cwd=cwd,
                exit_code=None if timed_out else exit_code,
            )
    if cancelled or timed_out:
        code = ToolErrorCode.CANCELLED if cancelled else ToolErrorCode.TIMEOUT
        message = "Command cancelled" if cancelled else timeout_message(timeout)
        if timed_out and verifies is not None:
            # A check that did not finish proves nothing either way: running
            # it again is how to know, never something to be wary of (2026-12
            # review).
            message = (
                f"{message}: the check did not finish. Run it again with more time or a "
                "narrower scope"
            )
            result = _fail(code, message, retryable=True, data=data)
        elif _only_reads(input):
            # Reading again reads the same: a timeout may simply be tried again.
            result = _fail(code, message, retryable=timed_out, data=data)
        else:
            # It ran until it was stopped: part of it (a push, a deploy, a
            # write) may be done, and repeating it could do it twice.
            from rinari.tools.outcome import uncertain_data, uncertain_message

            result = _fail(code, uncertain_message(message), data=uncertain_data(data))
    else:
        result = _ok(data)
    from dataclasses import replace

    return replace(result, captured_output=capture.result() if data["truncated"] else None)


def _follow_ups(ctx: ToolContext) -> dict:
    from rinari.tools.native.process import _follow_ups as process_follow_ups

    return process_follow_ups(ctx)


def _only_reads(input: dict) -> bool:
    """A command that only lists, reads or searches (the read-only profile's test)."""
    from rinari.policy.read_only_commands import reads_only
    from rinari.tools.definition import command_env, command_shell, command_text

    try:
        return not command_env(input) and reads_only(command_text(input), command_shell(input))
    except Exception:
        return False


def _not_recorded(input: dict, why: str) -> dict:
    """What a check declared with `verifies` left when it did not pass."""
    if input.get("verifies") is None:
        return {}
    return {"evidence": {"recorded": False, "why": why}}


def shell_tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name="shell.exec",
            # Trimmed in the tool review 2026-12 (B5): what the schema already
            # says left; what prevents a failure seen stayed (quoting, stdin,
            # cmd.exe, waiting by sleeping). Timeouts are said on timeout_s.
            description=(
                "Run command or argv in the session working directory: builds, tests, git, "
                "what has no dedicated tool. argv avoids shell quoting; background=true "
                "returns a process handle; stdin is closed. On Windows `command` runs in "
                "cmd.exe unless `shell` says otherwise: chain with &&, no grep/head/tail. To "
                "wait for a server, port, file or log line use wait.for, never sleep."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The command line to run."},
                    "argv": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 256,
                        "description": "The program and its arguments, instead of command.",
                    },
                    "background": {"type": "boolean", "default": False},
                    "notify": {
                        "type": "string",
                        "enum": ["exit", "failure", "never", "wake"],
                        "description": (
                            "With background: when to be told it ended (default failure); "
                            "wake starts a new turn if it ends after yours."
                        ),
                    },
                    "cwd": {"type": "string"},
                    "timeout_s": {
                        "type": "number",
                        "minimum": 1,
                        "description": (
                            "Seconds (default 60, max 600): short for SSH/network probes, long "
                            "for builds/tests. Past it the command goes to the background "
                            "unless timeout_s <= 30."
                        ),
                    },
                    "env": {"type": "object"},
                    "shell": SHELL_SCHEMA,
                    "expect_exit": {
                        "type": ["integer", "array"],
                        "items": {"type": "integer"},
                        "description": (
                            "Exit codes that mean success here (default 0): 1 for a test "
                            "that must fail before the fix, or a program's documented ones."
                        ),
                    },
                    "verifies": {
                        "type": "string",
                        "enum": ["test", "lint", "build"],
                        "description": (
                            "The project's test, lint or build check: its result (pass "
                            "or fail) is recorded."
                        ),
                    },
                },
                "oneOf": [{"required": ["command"]}, {"required": ["argv"]}],
            },
            risk=RISK_HIGH,
            side_effects=SIDE_EFFECT_LOCAL_REVERSIBLE,
            idempotent=False,
            timeout_ms=600_000,
            handler=shell_exec,
            normalize=normalize.shell_exec,
            namespace="shell",
            manifest={
                "notes": "executes with the session user; the policy engine decides allow/ask/deny"
            },
        ),
    ]
