"""Interactive slash commands (phase 7).

Read-only commands surface live runtime state (snapshot, services, repositories)
and never call a model. `/test` and `/review` are the exception: they queue a
pre-cooked agent turn because running tests or reviewing code *is* agent work
the user explicitly asked for.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import typer
from rich.console import Console

from rinari.application.model_selection import choice
from rinari.cli.agent_runtime import AgentSession
from rinari.cli.render import banner_fields
from rinari.cli.serializers import MODEL_STATUS
from rinari.cli.snapshot import build_snapshot
from rinari.projects._git_process import run_git
from rinari.shared.copies import work_tree
from rinari.shared.errors import InvalidUsageError


def _help_text() -> str:
    """Built from the shared catalog (rinari.commands), plus enabled skills."""
    from rinari.commands import COMMANDS

    lines = []
    for spec in COMMANDS:
        if "cli" not in spec.clients:
            continue
        usage = f"/{spec.name} {spec.args}".strip()
        lines.append(f"{usage:<22} {spec.description}")
    lines.append(f"{'/<skill> [text]':<22} Use an enabled skill for this request")
    lines.append(f"{'Ctrl+C':<22} Cancel the turn (again: exit)")
    return "\n".join(lines)


@dataclass(frozen=True)
class SlashOutcome:
    action: str  # "stay" | "exit" | "new_session" | "resume_session" | "turn"
    prompt: str | None = None
    resume_ref: str | None = None
    # The turn is an iteration of the conversation's goal (plan 0.4.0 #23).
    goal: bool = False


_STAY = SlashOutcome("stay")
_EXIT = SlashOutcome("exit")


def _switch_mode(session: AgentSession, console: Console, name: str, text: str) -> SlashOutcome:
    """PLAN/BUILD/REVIEW. The mode shapes the prompt and the permissions the
    session was built with, so a change resumes the same session rebuilt; the
    text (or /review's own prompt) goes as its first message."""
    from rinari.commands import find_command

    spec = find_command(name)
    assert spec is not None and spec.mode is not None
    message = text or spec.template
    if spec.mode != session.record.mode:
        session.services.sessions.set_mode(session.record.id, spec.mode)
        console.print(f"mode {spec.mode}")
        return SlashOutcome("resume_session", prompt=message, resume_ref=session.record.id)
    if message:
        return SlashOutcome("turn", prompt=message)
    console.print(f"already in {spec.mode} mode")
    return _STAY


def _learn(session: AgentSession, text: str, command: str = "learn") -> SlashOutcome:
    """`/learn [focus]`: skill-author pinned, and the next turn marked as the
    owner's request, so what it proposes is saved active (the Engine decides)."""
    from rinari.cli import agent_runtime
    from rinari.commands import CommandError, expand_command
    from rinari.skills.manifest import SkillError

    root = session.record.project_root_snapshot
    try:
        expanded = expand_command(
            command, text, session.services.skills, Path(root) if root else None
        )
    except CommandError as exc:
        raise InvalidUsageError(exc.message) from None
    try:
        agent_runtime.pin_skill(session, expanded.skill)
    except SkillError as exc:
        raise InvalidUsageError(exc.message) from None
    session.next_turn_command = command
    return SlashOutcome("turn", prompt=expanded.message)


def _skill_command(session: AgentSession, name: str, text: str) -> SlashOutcome:
    """`/skill <name> [text]` or `/<skill-name> [text]`: pin, then one turn."""
    from rinari.cli import agent_runtime
    from rinari.commands import CommandError, expand_command
    from rinari.skills.manifest import SkillError

    root = session.record.project_root_snapshot
    try:
        expanded = expand_command(name, text, session.services.skills, Path(root) if root else None)
    except CommandError as exc:
        if exc.code == "UNKNOWN_COMMAND":
            raise InvalidUsageError(f"Unknown command: /{name}", hint="Try /help") from None
        raise InvalidUsageError(exc.message, hint="Try /help") from None
    try:
        agent_runtime.pin_skill(session, expanded.skill)
    except SkillError as exc:
        raise InvalidUsageError(exc.message) from None
    return SlashOutcome("turn", prompt=expanded.message)


def _project_root(session: AgentSession) -> str | None:
    return session.record.project_root_snapshot


def _tree_required(session: AgentSession) -> str:
    """The tree this conversation works in: its project, or its own copy of it."""
    return str(work_tree(_project_required(session), session.record.current_cwd))


def _project_required(session: AgentSession) -> str:
    root = _project_root(session)
    if not root:
        raise InvalidUsageError(
            "This command needs a project session",
            hint="Start inside a project or adopt one first.",
        )
    return root


def handle(session: AgentSession, console: Console, message: str) -> SlashOutcome:
    parts = message.split()
    command = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
    rest = message.partition(" ")[2].strip()

    if command in ("/exit", "/quit"):
        return _EXIT
    if command == "/help":
        console.print(_help_text(), markup=False)
        return _STAY
    if command == "/attach":
        if not rest:
            raise InvalidUsageError("Usage: /attach <path>")
        from rinari.artifacts.attachments import prepare_attachments

        options = {}
        if rest.startswith("--ocr "):
            options["ocr"] = True
            rest = rest[6:].strip()
        elif rest.startswith("--vision "):
            # Compatibility spelling: visual inputs no longer require consent.
            rest = rest[9:].strip()
        try:
            prepared = prepare_attachments(
                session.services.artifacts,
                session.record.id,
                [{"path": rest.strip('"'), **options}],
                cancellation=session.token,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            raise InvalidUsageError(f"Could not prepare attachment: {exc}") from exc
        for item in prepared:
            session.pending_attachments.append(item.reference())
            console.print(
                f"Ready: {item.name} ({item.kind}, {item.source.byte_count} bytes)", markup=False
            )
            if item.warning:
                console.print(item.warning, markup=False)
        return _STAY
    if command == "/status":
        snap = build_snapshot(session)
        for label, value in banner_fields(snap):
            console.print(f"[bold]{label:<11}[/bold]{value}")
        return _STAY
    if command == "/mode":
        record = session.record
        console.print(f"session {record.id[:12]}  kind={record.kind}  mode={record.mode}")
        return _STAY
    if command == "/provider":
        if arg is None:
            for record in session.services.providers.list():
                marker = "*" if record.id == session.record.provider_id else " "
                console.print(f" {marker} {record.alias} ({record.type})")
            return _STAY
        from rinari.cli import agent_runtime

        result = agent_runtime.switch_provider(session, arg)
        console.print(f"session now uses {result.provider_alias} / {result.model_alias or '-'}")
        return _STAY
    if command == "/model":
        if arg is None:
            ctx = session.services.ctx
            provider = ctx.provider_repo.get(session.record.provider_id)
            for record in ctx.model_repo.list(session.record.provider_id):
                marker = "*" if record.id == session.record.model_id else " "
                known = choice(ctx, record, provider)
                gone = "" if known.selectable else f"  {MODEL_STATUS[known.reason]}"
                console.print(f" {marker} {record.alias}  ({record.provider_model_id}){gone}")
            return _STAY
        from rinari.cli import agent_runtime

        result = agent_runtime.switch_model(session, arg)
        console.print(f"session now uses {result.provider_alias} / {result.model_alias}")
        return _STAY
    if command == "/session":
        console.print(f"session {session.record.id} ({session.record.kind})")
        return _STAY
    if command == "/usage":
        # The same report as the desktop's (#78), as text: `/usage [today|project|all]`.
        from rinari.engine_protocol.usage_report import SCOPES, build_report, render_text
        from rinari.providers.usage import ProviderUsageService

        scope = arg or "session"
        if scope not in SCOPES:
            console.print(f"usage: /usage [{'|'.join(SCOPES)}]")
            return _STAY
        snap = build_snapshot(session)
        report = build_report(
            session.services,
            scope,
            session.record.id if scope in ("session", "project") else None,
            limits_of=ProviderUsageService(session.services.providers).get,
            context_of=lambda _session_id: {
                "window_tokens": snap.context_window_tokens,
                "last_request": {"input_tokens": snap.context_used_tokens},
            },
        )
        console.print(render_text(report), markup=False, highlight=False)
        return _STAY
    if command == "/tokens":
        snap = build_snapshot(session)
        used = snap.context_used_tokens
        window = snap.context_window_tokens
        if used is not None and window:
            pct = f" ({snap.context_percent:.0%})" if snap.context_percent is not None else ""
            console.print(f"context {used}/{window} tokens{pct}  (character/4 estimate)")
        else:
            console.print("context —  (no window known for this model)")
        console.print(f"history messages: {len(session.context.history)}")
        return _STAY
    if command in ("/plan", "/build", "/review"):
        return _switch_mode(session, console, command[1:], rest)
    if command == "/tasks":
        _print_tasks(session, console, arg)
        return _STAY
    if command == "/goal":
        return _goal(session, console, rest)
    if command == "/diff":
        _print_diff(session, console)
        return _STAY
    if command in ("/learn", "/lesson", "/merge-skills"):
        return _learn(session, rest, command[1:])
    if command == "/test":
        from rinari.commands import expand_command

        return SlashOutcome("turn", prompt=expand_command("test", rest).message)
    if command == "/skills":
        _print_skills(session, console, arg)
        return _STAY
    if command == "/tools":
        _print_tools(session, console)
        return _STAY
    if command == "/agents":
        if session.orchestrator is None:
            console.print("multi-agent not available in this session")
            return _STAY
        agents = session.orchestrator.list()
        if not agents:
            console.print("no subagents started yet (use the agent.spawn tool)")
            return _STAY
        for item in agents:
            task = f" task={item['task_id']}" if item.get("task_id") else ""
            console.print(
                f"  {item.get('state', '?'):<10} {item.get('agent', '?'):<14} "
                f"id={item.get('id', '?')}{task}"
            )
        return _STAY
    if command == "/permissions":
        snap = build_snapshot(session)
        console.print(f"  profile   {snap.profile}")
        console.print(f"  network   {snap.network_mode or 'unknown'}")
        console.print("  approvals ask per action; grants: once / session / project / persistent")
        return _STAY
    if command == "/checkpoint":
        _print_checkpoints(session, console)
        return _STAY
    if command == "/undo":
        return _do_undo(session, console)
    if command == "/compact":
        return _do_compact(session, console)
    if command == "/autocompact":
        return _do_autocompact(session, console, rest)
    if command == "/context":
        _print_context(session, console)
        return _STAY
    if command == "/trace":
        n = int(arg) if arg and arg.isdigit() else 15
        _print_trace(session, console, n)
        return _STAY
    if command == "/new":
        return SlashOutcome("new_session")
    if command == "/resume":
        return SlashOutcome("resume_session", resume_ref=arg)
    return _skill_command(session, command[1:], rest)


def goal_line(goal) -> str:
    """One line for the terminal: state, iteration, time and tokens."""
    if goal is None:
        return "goal: none (/goal <objective> sets one)"
    minutes = int(goal.active_seconds // 60)
    line = (
        f"goal [{goal.state}] {goal.objective} · iteration {goal.iteration} · "
        f"{minutes} min · {goal.tokens_used} tokens"
    )
    return line + (f" · {goal.reason}" if goal.reason else "")


def next_goal_turn(session: AgentSession) -> SlashOutcome:
    """The next iteration of a pursued goal as a turn, or stay."""
    service = session.services.goals
    goal = service.pursuing(session.record.id)
    if goal is None:
        return _STAY
    message = service.continuation(goal)
    service.begin_iteration(session.record.id)
    # The terminal session is built once: goal.update needs the service now.
    import dataclasses

    session.context.tool_ctx = dataclasses.replace(session.context.tool_ctx, goals=service)
    return SlashOutcome("turn", prompt=message, goal=True)


def _goal(session: AgentSession, console: Console, rest: str) -> SlashOutcome:
    """`/goal <objective>` sets it and starts; pause, resume and clear manage it."""
    from rinari.goals import GoalError

    service = session.services.goals
    word = rest.strip().lower()
    try:
        if not word:
            console.print(goal_line(service.visible(session.record.id)))
            return _STAY
        if word == "pause":
            console.print(goal_line(service.pause(session.record.id, "paused by the owner")))
            return _STAY
        if word == "clear":
            service.clear(session.record.id)
            console.print("goal cleared")
            return _STAY
        if word == "resume":
            service.resume(session.record.id)
            return next_goal_turn(session)
        service.set(session.record.id, rest.strip())
    except GoalError as exc:
        raise InvalidUsageError(str(exc)) from exc
    console.print(goal_line(service.get(session.record.id)))
    return next_goal_turn(session)


def _print_tasks(session: AgentSession, console: Console, filter_arg: str | None) -> None:
    root = _project_required(session)
    tasks = session.services.tasks.list(root)
    if filter_arg:
        needle = filter_arg.lower()
        tasks = [t for t in tasks if needle in t["title"].lower() or needle in t["id"].lower()]
    if not tasks:
        console.print("no tasks for this project (rinari tasks add <title>)")
        return
    from rinari.tasks import core

    depths = core.tree_depths(tasks)
    for task in tasks:
        pad = "  " * depths[task["id"]]
        console.print(f"{pad}[{task['status']:<9}] {task['id']}  {task['title']}")


def _print_diff(session: AgentSession, console: Console) -> None:
    root = Path(_tree_required(session))
    plain = ["diff", "--no-color", "--no-ext-diff"]
    out = run_git(root, [*plain, "--stat"], timeout_s=30)
    if out.returncode != 0:
        raise InvalidUsageError("git diff failed", hint=out.stderr.strip() or out.error)
    if not out.stdout.strip():
        console.print("no uncommitted changes")
        return
    # What is in the files is not markup: a `[/b]` in them ended the command.
    console.print(out.stdout.rstrip(), markup=False)
    body = run_git(root, [*plain, "-U3"], timeout_s=30).stdout.strip()
    limit = 4000
    if len(body) > limit:
        body = body[:limit] + f"\n… ({len(body) - limit} more characters)"
    if body:
        console.print(body, markup=False)


def _print_skills(session: AgentSession, console: Console, query: str | None) -> None:
    services = session.services
    root = _project_root(session)
    if query:
        rows = services.skills.search(query, root)
        if not rows:
            console.print(f"no skill matches {query!r}")
            return
    else:
        rows = services.skills.summaries(root, session=session.record)
    for row in rows:
        active = "*" if row["active"] else " "
        console.print(f" {active} {row['name']:<20} {row['risk']:<8} {row['description'][:60]}")


def _print_tools(session: AgentSession, console: Console) -> None:
    registry = session.loop._tools.registry
    items = []
    for name in registry.names():
        tool = registry.get(name)
        risk = getattr(getattr(tool, "definition", None), "risk", None)
        items.append((name, risk.value if risk is not None else "?"))
    for name, risk in items:
        console.print(f"  {name:<28} {risk}")


def _print_checkpoints(session: AgentSession, console: Console) -> None:
    root = _tree_required(session)
    rows = session.services.checkpoints.list(root)[:5]
    if not rows:
        console.print("no checkpoints yet (rinari checkpoint create, in this folder)")
        return
    for row in rows:
        label = f"  {row['label']}" if row.get("label") else ""
        console.print(f"  {row['id']}  {row.get('created_at', '')}{label}", markup=False)


def _do_undo(session: AgentSession, console: Console) -> SlashOutcome:
    """Put back what the latest checkpoint kept, once the list has been seen."""
    root = _tree_required(session)
    checkpoints = session.services.checkpoints
    plan = checkpoints.restore(root, preview=True)
    changes = [op for op in plan["operations"] if op["action"] in ("restore", "delete")]
    if changes:
        console.print(f"{plan['checkpoint_id']} would put back {len(changes)} path(s):")
    else:
        console.print(f"nothing to undo: all that {plan['checkpoint_id']} kept is as it was")
    for op in plan["operations"]:
        if op["action"] == "skip":
            console.print(f"  skip     {op['path']}  ({op['reason']})", markup=False)
        elif op["action"] != "noop":
            console.print(f"  {op['action']:<7}  {op['path']}", markup=False)
    if not changes:
        return _STAY
    answer = typer.prompt("Proceed?", default="n").strip().lower()
    if answer not in ("y", "yes"):
        console.print("cancelled")
        return _STAY
    # The one that was shown, not whichever is the latest by now.
    result = checkpoints.restore(root, checkpoint_id=plan["checkpoint_id"])
    console.print(f"restored {result['checkpoint_id']}: {len(result['applied'])} path(s)")
    for item in result["skipped"]:
        if item["code"] == "failed":
            console.print(f"  failed   {item['path']}  ({item['reason']})", markup=False)
    return _STAY


def _do_autocompact(session: AgentSession, console: Console, text: str) -> SlashOutcome:
    """See or set when this model's conversations compact (`/autocompact 500k | off`)."""
    from rinari.context.settings import destination, load, parse_token_amount, save
    from rinari.shared.errors import ConfigurationError

    services = session.services
    model_id = getattr(destination(session.loop._provider), "model_id", None)
    if not model_id:
        console.print("this conversation has no saved model to set it for")
        return _STAY
    value = load(services.ctx)
    if text.strip():
        try:
            amount = parse_token_amount(text)
        except ConfigurationError as error:
            console.print(str(error))
            return _STAY
        if amount is None:
            value["model_compact_at"].pop(model_id, None)
        else:
            value["model_compact_at"][model_id] = amount
        value = save(services, value)
    own = value["model_compact_at"].get(model_id)
    general = value.get("compact_at_tokens")
    if own:
        console.print(
            f"this model compacts at {own:,} tokens (or at {value['compact_at_percent']}%)"
        )
    elif general:
        console.print(f"compacts at {general:,} tokens, the amount for every model")
    else:
        console.print(f"compacts at {value['compact_at_percent']}% of the model's window")
    return _STAY


def _do_compact(session: AgentSession, console: Console) -> SlashOutcome:
    services = session.services
    window = None
    try:
        window = session.loop._provider.capabilities().max_context_tokens
    except Exception:
        window = None
    from rinari.context import tokens
    from rinari.prompts.assembler import PromptAssembler

    record = session.record
    pressure = None
    estimated = tokens.estimate_tokens(
        system_prompt=" " * PromptAssembler().build(session.context.assembler_base).prompt_chars,
        history=session.context.history,
    )
    window_resolved = tokens.resolve_context_window(window)
    if window_resolved:
        pressure = tokens.pressure(estimated, window_resolved)
    if pressure is None:
        console.print("compaction pressure unknown (no context window known)")
        return _STAY
    threshold = tokens.PRESSURE_COMPACT
    if pressure < threshold:
        console.print(
            f"pressure {pressure:.0%} < compact threshold {threshold:.0%} — nothing to compact"
        )
        return _STAY
    did = services.context.maybe_compact(
        session.context, session_id=record.id, window_tokens=window
    )
    console.print(
        "compacted: yes (dropped to the kept tail, task state preserved)"
        if did
        else "pressure above threshold but no droppable history"
    )
    return _STAY


def _print_context(session: AgentSession, console: Console) -> None:
    from rinari.prompts.assembler import PromptAssembler

    bundle = PromptAssembler().build(session.context.assembler_base)
    total = 0
    for seg in bundle.segments:
        total += seg.length
        console.print(f"  {seg.id:<16} {seg.length:>7} chars  {seg.kind:<12} trust={seg.trust}")
    console.print(f"  {'(system total)':<16} {total:>7} chars")
    session_len = len("".join(_content(m) for m in session.context.history))
    console.print(
        f"  history              {session_len:>7} chars ({len(session.context.history)} messages)"
    )
    if session.context.compact_state_text:
        console.print(
            f"  compact-state        {len(session.context.compact_state_text):>7} chars (active)"
        )


def _content(message) -> str:
    content = getattr(message, "content", "")
    return content if isinstance(content, str) else ""


def _print_trace(session: AgentSession, console: Console, n: int) -> None:
    events = session.services.ctx.event_repo.list(session.record.id)
    events = events[-n:]
    if not events:
        console.print("no events recorded yet")
        return
    for event in events:
        detail = ""
        payload = event.payload or {}
        for key in ("tool", "agent", "agent_id", "outcome", "error"):
            if key in payload:
                detail = f" {payload[key]}"
                break
        console.print(f"  #{event.seq:<4} {event.type}{detail}")


__all__ = ["SlashOutcome", "handle"]
