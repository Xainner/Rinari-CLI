"""`rinari session` group plus the top-level `chat` and `resume` commands.

- `rinari chat [prompt]`  -> explicit CHAT session, even inside a repository.
- `rinari resume [ref]`   -> reconcile and continue a session.
- `rinari session new/list/show` manage the session store.
"""

from __future__ import annotations

import typer

from rinari.cli.deps import is_json, services, with_error_handling
from rinari.cli.output import emit_json, success_envelope
from rinari.cli.serializers import session_dict
from rinari.cli.session_flow import resume_flow, start_flow

session_app = typer.Typer(help="Manage sessions.", no_args_is_help=True)


@session_app.command("new")
@with_error_handling("session.new")
def session_new(
    ctx: typer.Context,
    name: str = typer.Option(None, "--name", "-n", help="Session title."),
    chat: bool = typer.Option(False, "--chat", help="Force CHAT even inside a detected project."),
) -> None:
    """Create a new session (kind resolved from the current directory)."""
    with services(ctx) as s:
        from pathlib import Path

        record = s.sessions.new(Path.cwd(), title=name, forced_chat=chat)
        if is_json(ctx):
            emit_json(success_envelope("session.new", session_dict(record)))
            return
        typer.echo(f"Session {record.id} created ({record.kind}).")


@session_app.command("list")
@with_error_handling("session.list")
def session_list(
    ctx: typer.Context,
    kind: str = typer.Option(None, "--kind", help="Filter by CHAT or PROJECT."),
    limit: int = typer.Option(50, "--limit", help="Maximum sessions to list."),
) -> None:
    """List sessions (most recent activity first)."""
    with services(ctx) as s:
        records = s.sessions.list(kind=kind, limit=limit)
        if is_json(ctx):
            emit_json(success_envelope("session.list", [session_dict(r) for r in records]))
            return
        if not records:
            typer.echo("No sessions yet.")
            return
        from rich.console import Console
        from rich.table import Table
        from rich.text import Text

        state_style = {
            "active": "green",
            "interrupted": "yellow",
            "completed": "blue",
            "archived": "dim",
        }
        table = Table(box=None, pad_edge=False)
        table.add_column("ID", no_wrap=True)
        table.add_column("KIND", no_wrap=True)
        table.add_column("STATE", no_wrap=True)
        table.add_column("TITLE", overflow="ellipsis")
        table.add_column("LAST ACTIVE", no_wrap=True)
        for r in records:
            state = Text(r.state, style=state_style.get(r.state))
            # ASCII on purpose: redirected output on Windows is cp1252. Text,
            # not a str: Rich would eat "[pin]" (or a title's brackets) as markup.
            title = Text(f"[pin] {r.title or ''}" if r.pinned_at else r.title or "")
            table.add_row(r.id, r.kind, state, title, r.last_active_at or "")
        Console().print(table)


@session_app.command("show")
@with_error_handling("session.show")
def session_show(ctx: typer.Context, ref: str = typer.Argument(...)) -> None:
    """Show one session's record."""
    with services(ctx) as s:
        record = s.sessions.show(ref)
        if is_json(ctx):
            emit_json(success_envelope("session.show", session_dict(record)))
            return
        import json

        typer.echo(json.dumps(session_dict(record), indent=2, ensure_ascii=False, default=str))


@session_app.command("fork")
@with_error_handling("session.fork")
def session_fork(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Source session ID (or unique prefix)."),
    name: str = typer.Option(None, "--name", "-n", help="Title for the forked session."),
) -> None:
    """Fork a session: an independent continuation with state + conversation."""
    with services(ctx) as s:
        started = s.sessions.fork(ref, title=name)
        if is_json(ctx):
            emit_json(success_envelope("session.fork", session_dict(started.session)))
            return
        typer.echo(
            f"Session {started.session.id} forked from {started.session.forked_from} "
            f"({started.session.kind})."
        )


@session_app.command("current")
@with_error_handling("session.current")
def session_current(ctx: typer.Context) -> None:
    """Show the most recently active session for this context."""
    with services(ctx) as s:
        records = s.sessions.list(limit=1)
        if not records:
            typer.echo("no sessions yet")
            return
        record = records[0]
        if is_json(ctx):
            emit_json(success_envelope("session.current", session_dict(record)))
            return
        typer.echo(
            f"{record.id}  {record.kind}  {record.state}  last active {record.last_active_at}"
        )


@session_app.command("rename")
@with_error_handling("session.rename")
def session_rename(
    ctx: typer.Context,
    ref: str = typer.Argument(...),
    title: str = typer.Argument(...),
) -> None:
    """Rename a session's title."""
    with services(ctx) as s:
        record = s.sessions.rename(ref, title)
        if is_json(ctx):
            emit_json(success_envelope("session.rename", session_dict(record)))
            return
        typer.echo(f"renamed {record.id} -> {record.title}")


@session_app.command("pin")
@with_error_handling("session.pin")
def session_pin(ctx: typer.Context, ref: str = typer.Argument(...)) -> None:
    """Pin a session (desktop «Fijados»)."""
    _set_pinned(ctx, ref, True)


@session_app.command("unpin")
@with_error_handling("session.unpin")
def session_unpin(ctx: typer.Context, ref: str = typer.Argument(...)) -> None:
    """Unpin a session."""
    _set_pinned(ctx, ref, False)


def _set_pinned(ctx: typer.Context, ref: str, pinned: bool) -> None:
    with services(ctx) as s:
        record = s.sessions.set_pinned(ref, pinned)
        if is_json(ctx):
            action = "session.pin" if pinned else "session.unpin"
            emit_json(success_envelope(action, session_dict(record)))
            return
        typer.echo(f"{'pinned' if pinned else 'unpinned'} {record.id}")


@session_app.command("stop")
@with_error_handling("session.stop")
def session_stop(ctx: typer.Context, ref: str = typer.Argument(...)) -> None:
    """Mark a session as stopped (its folder starts another; resumable by ID)."""
    with services(ctx) as s:
        record = s.sessions.stop(ref)
        if is_json(ctx):
            emit_json(success_envelope("session.stop", session_dict(record)))
            return
        typer.echo(f"{record.id} is {record.state}")


@session_app.command("cancel")
@with_error_handling("session.cancel")
def session_cancel(ctx: typer.Context, ref: str = typer.Argument(...)) -> None:
    """Mark a session as interrupted (its folder starts another; resumable by ID)."""
    with services(ctx) as s:
        record = s.sessions.interrupt(ref)
        if is_json(ctx):
            emit_json(success_envelope("session.cancel", session_dict(record)))
            return
        typer.echo(f"{record.id} is {record.state}")


@session_app.command("archive")
@with_error_handling("session.archive")
def session_archive(ctx: typer.Context, ref: str = typer.Argument(...)) -> None:
    """Archive a session (hidden from default lists, still resumable by ID)."""
    with services(ctx) as s:
        record = s.sessions.archive(ref)
        if is_json(ctx):
            emit_json(success_envelope("session.archive", session_dict(record)))
            return
        typer.echo(f"archived {record.id}")


@session_app.command("delete")
@with_error_handling("session.delete")
def session_delete(
    ctx: typer.Context,
    ref: str = typer.Argument(...),
    yes: bool = typer.Option(False, "--yes", help="Skip confirmation."),
    cascade: bool = typer.Option(
        False,
        "--cascade",
        help="Also delete its checkpoints and its artifacts (what it downloaded or captured).",
    ),
    files: bool = typer.Option(
        False,
        "--files",
        help="Also delete what is in its chat folder, your files and the ones made for you. "
        "What something else uses stays.",
    ),
) -> None:
    """Delete a session and all that is only its own (irreversible)."""
    with services(ctx) as s:
        record = s.sessions.show(ref)
        if not yes:
            answer = typer.prompt(f"Delete session {record.id} permanently?", default="n").lower()
            if answer not in ("y", "yes"):
                typer.echo("cancelled")
                return
        deleted = s.sessions.delete(record.id, cascade=cascade, delete_files=files)
        if is_json(ctx):
            emit_json(success_envelope("session.delete", deleted))
            return
        typer.echo(f"deleted {record.id}")
        kept = [
            f"{count} {name}{'' if count == 1 else 's'}"
            for name in ("checkpoint", "artifact")
            if (count := deleted["cascade"][f"{name}s_kept"])
        ]
        if kept:
            typer.echo(f"kept: {', '.join(kept)}")
        report = deleted["files"]
        for place in report["kept"]:
            used = " (something else uses them)" if place["in_use"] else ""
            typer.echo(f"kept files: {place['path']}{used}")
        if count := report["pending"]:
            typer.echo(f"{count} file{'' if count == 1 else 's'} could not be removed now: later")


@session_app.command("export")
@with_error_handling("session.export")
def session_export(
    ctx: typer.Context,
    ref: str = typer.Argument(None),
    out: str = typer.Option(None, "--out", help="Output file (default: stdout)."),
    review: bool = typer.Option(
        False, "--review", help="A .zip to analyze it: events, usage, environment, no secrets."
    ),
    from_seq: int = typer.Option(None, "--from", help="With --review: from this message on."),
    no_messages: bool = typer.Option(
        False, "--no-messages", help="With --review: leave out what was said."
    ),
) -> None:
    """Export a session (record + messages + events) as a JSON document."""
    if review:
        _export_review(ctx, ref, out, from_seq, not no_messages)
        return
    with services(ctx) as s:
        from rinari.cli.session_export import export_session

        document = export_session(s, ref)
        if out:
            from pathlib import Path

            Path(out).write_text(_json(document), encoding="utf-8")
            if is_json(ctx):
                emit_json(success_envelope("session.export", {"session": ref, "path": out}))
            else:
                typer.echo(f"exported -> {out}")
            return
        typer.echo(_json(document))


def _export_review(
    ctx: typer.Context, ref: str | None, out: str | None, from_seq: int | None, messages: bool
) -> None:
    """«Exportar para revisión» from the terminal (plan 0.4.0 #79)."""
    from pathlib import Path

    from rinari.engine_protocol.review_export import review_files, zip_files

    with services(ctx) as s:
        record = s.sessions.show(ref) if ref else s.ctx.session_repo.list(limit=1)[0]
        params = {"session_id": record.id, "include_messages": messages}
        if from_seq is not None:
            params["from_seq"] = from_seq
        files = review_files(s, params)
    target = Path(out or f"rinari-revision-{record.id}.zip")
    target.write_bytes(zip_files(files))
    if is_json(ctx):
        emit_json(success_envelope("session.export", {"session": record.id, "path": str(target)}))
    else:
        typer.echo(f"exported for review -> {target}")


@session_app.command("import")
@with_error_handling("session.import")
def session_import(
    ctx: typer.Context,
    path: str = typer.Argument(...),
) -> None:
    """Import a previously exported session document."""
    with services(ctx) as s:
        from pathlib import Path

        from rinari.cli.session_export import forgotten_note, import_document

        result = import_document(s, Path(path).read_text(encoding="utf-8"))
        record, left_out = result.record, forgotten_note(result.forgotten)
        if is_json(ctx):
            emit_json(success_envelope("session.import", session_dict(record), left_out))
            return
        typer.echo(f"imported {record.id} ({record.kind})")
        for line in left_out:
            typer.echo(line)


def _json(document) -> str:
    import json

    return json.dumps(document, indent=2, ensure_ascii=False, default=str)


def chat_cmd(
    ctx: typer.Context,
    prompt: list[str] = typer.Argument(None, help="Initial prompt (phase 2 runs the agent loop)."),
) -> None:
    """Start (or continue) an explicit CHAT session, even inside a repository."""
    text = " ".join(prompt or ()).strip() if prompt else None
    start_flow(ctx, text, forced_chat=True, command="chat.start")


def resume_cmd(
    ctx: typer.Context,
    ref: str = typer.Argument(None, help="Session ID (defaults to the session for this context)."),
) -> None:
    """Reconcile and continue a session."""
    resume_flow(ctx, ref, command="session.resume")
