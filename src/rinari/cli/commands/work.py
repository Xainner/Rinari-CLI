"""One-shot work commands (commands.md 13): ask, plan, agent, review, run,
stop, verify.

Each command starts (or reuses) a session, runs the agent loop exactly once
with a purpose-built preamble, prints the result, and ends the session.
Deterministic sub-commands (`stop`, `verify`) never spend a model call.
Read-only commands (`ask`, `plan`, `review`) run under the read-only profile
so they cannot modify the working tree.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import typer
from rich.markdown import Markdown
from rich.text import Text

from rinari.cli import agent_runtime, render, repl
from rinari.cli.deps import (
    get_params,
    is_json,
    project_folder,
    services,
    with_error_handling,
)
from rinari.cli.output import emit_json, success_envelope
from rinari.policy.engine import PermissionProfile
from rinari.shared.clock import now_iso
from rinari.shared.copies import work_tree
from rinari.shared.errors import InvalidUsageError, NotFoundError

from .sandbox import run_program

app = typer.Typer(help="One-shot work commands.", no_args_is_help=True)


def _preamble(command: str, target: str) -> str:
    if command == "ask":
        return (
            "Answer the user's question directly and concisely. You are in "
            "read-only mode: do not modify any files. Use read/search/Git tools "
            f"as needed to ground your answer. The question is:\n\n{target}"
        )
    if command == "plan":
        return (
            "Investigate the codebase and produce a concrete implementation "
            "plan for the request below. Do NOT modify any files. Structure the "
            "plan as: (1) goal, (2) files to create/modify with rationale, "
            "(3) ordered steps, (4) risks, (5) how to verify. The request is:\n\n"
            f"{target}"
        )
    if command == "review":
        return (
            "Review recent changes in this repository (git diff and recently "
            "modified files). Report concrete issues ordered by severity: bugs "
            "first, then security, then conventions. Reference file and line. "
            f"Do NOT modify any files. Focus on:\n\n{target}"
        )
    if command == "agent":
        return (
            "Carry out the autonomous task below end-to-end. You may read and "
            "modify files within the workspace. Validate your work when a "
            "reasonable check exists. The task is:\n\n"
            f"{target}"
        )
    # run
    return f"Execute the following task:\n\n{target}"


def _profile_for(command: str) -> PermissionProfile:
    if command in ("ask", "plan", "review"):
        return PermissionProfile.READ_ONLY
    return PermissionProfile.WORKSPACE


def _one_shot(ctx: typer.Context, command: str, target: list[str] | None) -> None:
    text = " ".join(target).strip() if target else ""
    if not text:
        raise InvalidUsageError(f"`rinari {command}` requires a task/prompt argument")
    with services(ctx) as s:
        started = s.sessions.start(Path.cwd())
        record = started.session
        requested_mode = "agent" if command == "run" else command
        if record.mode != requested_mode:
            record.mode = requested_mode
            record.updated_at = now_iso(s.ctx.clock)
            s.ctx.session_repo.update(record)
        json_mode = is_json(ctx)
        params = get_params(ctx)
        tty = sys.stdout.isatty() and not json_mode
        mode, no_color, _banner = render.detect_mode(interactive=tty, json_flag=json_mode, env=None)
        console = render.make_console(mode, no_color)
        session = agent_runtime.build_agent_session(
            s,
            record,
            interactive=False,
            live_output=tty,
            profile=_profile_for(command),
            with_history=False,
        )
        streamed = {"any": False, "open": False, "ends_newline": True}
        tool_state: dict = {}
        started_at = time.monotonic()
        status = {"live": None}

        def stop_status() -> None:
            live = status["live"]
            if live is not None:
                live.stop()
                status["live"] = None

        def start_status(label: str = "rinari working…") -> None:
            if not tty or params.no_progress or status["live"] is not None:
                return
            live = render.thinking_status(console, label=label)
            status["live"] = live
            live.start()

        def close_segment() -> None:
            if not streamed["open"]:
                return
            if not streamed["ends_newline"]:
                sys.stdout.write("\n")
                sys.stdout.flush()
            streamed["open"] = False

        def on_delta(delta: str) -> None:
            if not streamed["open"]:
                streamed["any"] = True
                streamed["open"] = True
                stop_status()
                if tty:
                    console.print(
                        Text("RINARI  ", style="bold bright_magenta"),
                        end="",
                        highlight=False,
                    )
            sys.stdout.write(delta)
            sys.stdout.flush()
            streamed["ends_newline"] = delta.endswith(("\n", "\r"))

        def on_tool(phase: str, name: str, detail: object) -> None:
            if not tty or params.no_progress:
                return
            if phase == "start":
                stop_status()
                close_segment()
            repl.render_tool_event(
                console,
                phase,
                name,
                detail,
                json_mode=False,
                ascii_=mode is not render.RendererMode.RICH,
                state=tool_state,
                elapsed=lambda: time.monotonic() - started_at,
            )
            if phase == "end":
                start_status("rinari evaluating results…")

        start_status()
        try:
            result = agent_runtime.run_turn(
                session,
                _preamble(command, text),
                on_delta=None if json_mode else on_delta,
                on_tool=None if json_mode else on_tool,
            )
        finally:
            stop_status()
            close_segment()
            session.end()
        data = {
            "command": command,
            "session": record.id,
            "kind": result.kind,
            "content": result.content,
            "tool_calls": result.tool_calls,
            "compacted": result.compacted,
            "completion": result.completion,
            "usage": result.usage,
        }
        answered = result.kind in ("answer", "truncated")
        if json_mode:
            emit_json(success_envelope(f"{command}", data))
        elif answered:
            # A `turn.finish` answer never streamed: it travels in the tool call.
            if (not streamed["any"] or result.handed_in) and result.content:
                if tty:
                    console.print(Text("RINARI", style="bold bright_magenta"))
                    console.print(Markdown(result.content))
                else:
                    typer.echo(result.content)
            if result.kind == "truncated":
                typer.echo("(output stopped at the model's max tokens)", err=True)
            if result.completion:
                typer.echo(_completion_line(result), err=True)
            typer.echo(f"(session {record.id})", err=True)
        else:
            typer.echo(f"[{result.kind}] {result.content}", err=True)
        if not answered:
            raise typer.Exit(130 if result.kind == "cancelled" else 1)


def _completion_line(result) -> str:
    outcome = (result.completion or {}).get("outcome")
    if not outcome:
        return ""
    reasons = "; ".join((result.completion or {}).get("reasons") or [])
    text = f"completion: {outcome}"
    return f"{text} ({reasons})" if reasons else text


@app.command()
@with_error_handling("ask")
def ask(ctx: typer.Context, target: list[str] = typer.Argument(None)) -> None:
    """Ask about the project without modifying it."""
    _one_shot(ctx, "ask", target)


@app.command()
@with_error_handling("plan")
def plan(ctx: typer.Context, target: list[str] = typer.Argument(None)) -> None:
    """Investigate and produce an implementation plan (no modifications)."""
    _one_shot(ctx, "plan", target)


@app.command()
@with_error_handling("agent")
def agent(ctx: typer.Context, target: list[str] = typer.Argument(None)) -> None:
    """Run an autonomous task in this workspace."""
    _one_shot(ctx, "agent", target)


@app.command()
@with_error_handling("review")
def review(ctx: typer.Context, target: list[str] = typer.Argument(None)) -> None:
    """Review recent changes without modifying them by default."""
    _one_shot(ctx, "review", target)


@app.command()
@with_error_handling("run")
def run(ctx: typer.Context, target: list[str] = typer.Argument(None)) -> None:
    """Run a task explicitly."""
    _one_shot(ctx, "run", target)


@app.command()
@with_error_handling("stop")
def stop(ctx: typer.Context, session: str = typer.Argument(None)) -> None:
    """Mark the latest session (or that one) as stopped (no model call)."""
    with services(ctx) as s:
        if not session:
            records = s.sessions.list(limit=1)
            if not records:
                raise NotFoundError("No sessions to stop")
            session = records[0].id
        record = s.sessions.stop(session)
        data = {"session": record.id, "state": record.state}
        if is_json(ctx):
            emit_json(success_envelope("stop", data))
            return
        typer.echo(f"session {record.id} is {record.state}")


@app.command()
@with_error_handling("verify")
def verify(
    ctx: typer.Context,
    command: list[str] = typer.Argument(
        None, help="Verification command to run (default: project test)."
    ),
) -> None:
    """Run a verification command and record the result (no model call)."""
    with services(ctx) as s:
        root = Path.cwd()
        # Where who works here looks for what was checked: the project, or its copy.
        tree = work_tree(project_folder(s), root) or root
        cmd = [c for c in (command or []) if c]
        if not cmd:
            cmd = _default_verify_command(root, s)
        if not cmd:
            root, cmd = tree, _default_verify_command(tree, s)
        if not cmd:
            raise InvalidUsageError(
                "No verification command given and none detected",
                hint="Pass a command: rinari verify -- pytest -q",
            )
        from rinari.shared.output_text import program_text
        from rinari.tools.native.verify import command_meta

        try:
            run = run_program(cmd, root, timeout_s=600)
            code, result, ended = run.returncode, "failed", f"exit {run.returncode}"
            if code == 0:
                result = "passed"
        except subprocess.TimeoutExpired as exc:
            # Kept as shell.exec keeps it: it proves nothing either way.
            run, code, result, ended = exc, None, "error", f"timed out after {exc.timeout}s"
        stdout, stderr = program_text(run.stdout or b""), program_text(run.stderr or b"")
        record = s.verification.record(
            tree,
            kind="test",
            result=result,
            command=" ".join(cmd),
            summary=ended,
            detail=stdout[-4000:],
            # The same run as shell.exec `verifies`: only a later pass of this
            # command in this folder, or of a broader run of it, resolves its
            # failure (2026-12 review).
            meta=command_meta(
                " ".join(cmd), root, **({"unfinished": True} if code is None else {})
            ),
        )
        data = {
            "command": " ".join(cmd),
            "result": result,
            "exit": code,
            "stdout": stdout[-4000:],
            "stderr": stderr[-4000:],
            "record": record,
        }
        if is_json(ctx):
            emit_json(success_envelope("verify", data))
        else:
            if stdout.rstrip():
                typer.echo(stdout.rstrip())
            if stderr.rstrip():
                typer.echo(stderr.rstrip(), err=True)
            status = {"passed": "PASS", "failed": "FAIL"}.get(result, "NOT FINISHED")
            typer.echo(f"[{status}] {' '.join(cmd)} ({ended})")
        if code != 0:
            raise typer.Exit(1)


def _default_verify_command(root: Path, s) -> list[str] | None:
    """Detect a standard project test command from its manifest."""
    import sys

    if (root / "pyproject.toml").is_file():
        return [sys.executable, "-m", "pytest", "-q"]
    if (root / "package.json").is_file():
        return ["npm", "test", "--", "--silent"]
    if (root / "Makefile").is_file():
        return ["make", "test"]
    return None
