"""Slash commands: one catalog for the terminal and the desktop.

Kinds tell a client what to do with a command:

    ui     the client acts by itself (open a panel, new session…), no turn
    mode   switch PLAN/BUILD/REVIEW; with text (or a template) it starts a turn
    turn   a prepared prompt (the template), plus whatever the owner typed
    skill  pin a skill on the session, then start a turn with the text

Every enabled skill is also a command (`/pdf-tools extract page 3`), unless a
built-in already has its name: then `/skill <name>` reaches it. The Engine
expands `mode`, `turn` and `skill` commands itself (`expand_command`), so both
clients send the same thing and get the same behavior.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

TEST_PROMPT = (
    "Run this project's test suite: detect the standard command from the project "
    "configuration (package.json, pyproject.toml, Makefile, ...), execute it, and "
    "report the outcome with failures summarized. Do not modify any code."
)
REVIEW_PROMPT = (
    "Review the uncommitted changes in this repository (git diff plus untracked "
    "files). Report concrete issues ordered by severity: bugs first, then "
    "security, then conventions. Reference file and line. Do not modify any code."
)
SKILL_PROMPT = "Use the {name} skill for this."
LEARN_PROMPT = (
    "Learn from this conversation: turn what worked here into a reusable skill "
    "following the skill-author procedure, and save it with skills.propose."
)
LEARN_SKILL = "skill-author"
LESSON_PROMPT = (
    "Save what the last turn taught as a lesson. Write 1 to 3 short, checkable "
    "rules: what went wrong or was learned, and what to do instead next time. "
    "Find the skill that does this job (skills.list with a query). If it is one "
    "of the owner's skills, propose an update of it with skills.propose and "
    'update_of: add the rules under a "## Lecciones" section (create it if '
    "missing, in the skill's language), raise the version, keep the rest intact. "
    "If the job has no skill of the owner's, or only one of your built-in ones, save "
    "each rule with memory.propose (kind workflow) instead. Never create a new "
    "skill for a lesson. Then say in one line where it was saved."
)
MERGE_PROMPT = (
    "Merge these skills into one: {names}. Read each one completely (skills.show, "
    "and skills.read for its references). Write a single skill that covers every "
    "case they cover without losing steps, checks or references: make what "
    "differs a choice inside the procedure (the character, the backend, the "
    "output type) and keep the newest way of doing each step. Propose it with "
    "skills.propose passing replaces=[{quoted}]. Reuse the clearest of their "
    "names or pick a new one. The owner approves it; the merged skills are then "
    "turned off, not deleted. Then summarize what the merged skill keeps from each."
)

CLIENTS = ("cli", "desktop")


@dataclass(frozen=True, slots=True)
class CommandSpec:
    name: str
    kind: str  # ui | mode | turn | skill | learn
    description: str
    args: str = ""
    mode: str | None = None
    template: str | None = None
    clients: tuple[str, ...] = CLIENTS

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "kind": self.kind,
            "description": self.description,
            "args": self.args,
            "mode": self.mode,
            "template": self.template,
            "source": "builtin",
        }


COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec("help", "ui", "List the commands"),
    CommandSpec("new", "ui", "Start a new conversation"),
    CommandSpec("plan", "mode", "PLAN mode: read and plan, no changes", "[text]", mode="plan"),
    CommandSpec("build", "mode", "BUILD mode: implement and run", "[text]", mode="build"),
    CommandSpec(
        "review",
        "mode",
        "REVIEW mode; alone, it reviews the uncommitted changes",
        "[text]",
        mode="review",
        template=REVIEW_PROMPT,
    ),
    CommandSpec("test", "turn", "Run the project's test suite", "[text]", template=TEST_PROMPT),
    CommandSpec("skill", "skill", "Use a skill for this request", "<name> [text]"),
    CommandSpec("learn", "learn", "Save what was done here as a skill", "[focus]"),
    CommandSpec("lesson", "learn", "Save what the last turn taught as a lesson", "[focus]"),
    CommandSpec("merge-skills", "learn", "Merge similar skills into one", "<skill> <skill> [...]"),
    CommandSpec("skills", "ui", "Open the skill library (terminal: list or search)", "[query]"),
    CommandSpec(
        "goal",
        "ui",
        "Pursue a goal turn after turn until it is achieved",
        "[objective | pause | resume | clear]",
    ),
    CommandSpec("compact", "ui", "Compact the context now"),
    CommandSpec(
        "autocompact",
        "ui",
        "When this model's conversations compact: an amount (500k), off, or nothing to see it",
        "[tokens | off]",
    ),
    CommandSpec(
        "init", "ui", "Get to know the project and propose its RINARI.md", clients=("desktop",)
    ),
    CommandSpec(
        "child",
        "ui",
        "Do a task in a child session that reports back here",
        "<task>",
        clients=("desktop",),
    ),
    CommandSpec("context", "ui", "Context usage and what fills it"),
    CommandSpec("model", "ui", "Change the model of this conversation", "[alias]"),
    CommandSpec("diff", "ui", "Changes in the workspace"),
    CommandSpec("tasks", "ui", "This project's task tree", "[id]"),
    CommandSpec("fork", "ui", "Continue this conversation in a copy", clients=("desktop",)),
    CommandSpec("rename", "ui", "Rename this conversation", "<title>", clients=("desktop",)),
    CommandSpec("usage", "ui", "Usage report: plan limits, context, tokens by model, tools"),
    CommandSpec("status", "ui", "Full runtime snapshot", clients=("cli",)),
    CommandSpec("provider", "ui", "List providers or switch", "[alias]", clients=("cli",)),
    CommandSpec("session", "ui", "Show this session", clients=("cli",)),
    CommandSpec("mode", "ui", "Session kind and mode", clients=("cli",)),
    CommandSpec("tokens", "ui", "Context usage estimate", clients=("cli",)),
    CommandSpec("tools", "ui", "Loaded tools with risk classes", clients=("cli",)),
    CommandSpec("agents", "ui", "Subagent state", clients=("cli",)),
    CommandSpec("permissions", "ui", "Policy profile and approval scopes", clients=("cli",)),
    CommandSpec("checkpoint", "ui", "Latest checkpoints for this project", clients=("cli",)),
    CommandSpec("undo", "ui", "Restore the latest checkpoint (asks)", clients=("cli",)),
    CommandSpec("trace", "ui", "Last session events", "[n]", clients=("cli",)),
    CommandSpec("resume", "ui", "Resume a session by id", "[id]", clients=("cli",)),
    CommandSpec(
        "attach",
        "ui",
        "Attach a file to the next turn (--ocr for image text)",
        "<path>",
        clients=("cli",),
    ),
    CommandSpec("exit", "ui", "Leave the session", clients=("cli",)),
)

_BY_NAME = {spec.name: spec for spec in COMMANDS}


class CommandError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code  # UNKNOWN_COMMAND | CLIENT_COMMAND | TEXT_REQUIRED | SKILL_NOT_FOUND
        self.message = message


@dataclass(frozen=True, slots=True)
class ExpandedCommand:
    message: str  # what the model receives
    mode: str | None = None  # switch the session to this mode first
    skill: str | None = None  # pin this skill first


def find_command(name: str) -> CommandSpec | None:
    return _BY_NAME.get(name)


def command_list(skills=None, project: Path | None = None, client: str = "desktop") -> list[dict]:
    """Built-ins for `client`, then one entry per enabled skill whose name is free."""
    rows = [spec.to_dict() for spec in COMMANDS if client in spec.clients]
    if skills is not None:
        for summary in skills.summaries(project):
            if summary["name"] in _BY_NAME:
                continue
            rows.append(
                {
                    "name": summary["name"],
                    "kind": "skill",
                    "description": summary["description"],
                    "args": "[text]",
                    "mode": None,
                    "template": None,
                    "source": "skill",
                }
            )
    return rows


def expand_command(name: str, text: str = "", skills=None, project: Path | None = None):
    """What a `mode`, `turn` or `skill` command sends to the model."""
    text = (text or "").strip()
    spec = _BY_NAME.get(name)
    if spec is None:
        if skills is None or name not in {row["name"] for row in skills.summaries(project)}:
            raise CommandError("UNKNOWN_COMMAND", f"unknown command /{name}")
        return ExpandedCommand(text or SKILL_PROMPT.format(name=name), skill=name)
    if spec.kind == "ui":
        raise CommandError("CLIENT_COMMAND", f"/{name} is handled by the client")
    if spec.kind == "mode":
        message = text or spec.template
        if not message:
            raise CommandError("TEXT_REQUIRED", f"/{name} needs text to start a turn")
        return ExpandedCommand(message, mode=spec.mode)
    if spec.kind == "learn" and name == "lesson":
        message = f"{LESSON_PROMPT} Focus: {text}" if text else LESSON_PROMPT
        return ExpandedCommand(message, skill=LEARN_SKILL)
    if spec.kind == "learn" and name == "merge-skills":
        return ExpandedCommand(_merge_message(text, skills, project), skill=LEARN_SKILL)
    if spec.kind == "learn":
        message = f"{LEARN_PROMPT} Focus: {text}" if text else LEARN_PROMPT
        return ExpandedCommand(message, skill=LEARN_SKILL)
    if spec.kind == "turn":
        assert spec.template is not None
        return ExpandedCommand(f"{spec.template}\n\n{text}" if text else spec.template)
    # /skill <name> [text]
    skill, _, rest = text.partition(" ")
    if not skill:
        raise CommandError("TEXT_REQUIRED", "/skill needs a skill name")
    if skills is None or skill not in {row["name"] for row in skills.summaries(project)}:
        raise CommandError("SKILL_NOT_FOUND", f"no enabled skill named {skill!r}")
    rest = rest.strip()
    return ExpandedCommand(rest or SKILL_PROMPT.format(name=skill), skill=skill)


def _merge_message(text: str, skills, project: Path | None) -> str:
    """`/merge-skills a b`: at least two different installed skills, by name."""
    names = list(dict.fromkeys(text.replace(",", " ").split()))
    if len(names) < 2:
        raise CommandError("TEXT_REQUIRED", "/merge-skills needs at least two skill names")
    known = {row["name"] for row in skills.summaries(project)} if skills else set()
    missing = [name for name in names if name not in known]
    if missing:
        raise CommandError("SKILL_NOT_FOUND", f"no enabled skill named {missing[0]!r}")
    return MERGE_PROMPT.format(
        names=", ".join(names), quoted=", ".join(f'"{name}"' for name in names)
    )


__all__ = [
    "COMMANDS",
    "REVIEW_PROMPT",
    "TEST_PROMPT",
    "CommandError",
    "CommandSpec",
    "ExpandedCommand",
    "command_list",
    "expand_command",
    "find_command",
]
