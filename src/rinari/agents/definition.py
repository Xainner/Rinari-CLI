"""AgentDefinition + the six built-in specialist agents (phase 6).

Per harness.md 111-115: the main agent is the coordinator; each subagent
gets a bounded objective, a tool allowlist, a permission profile, a budget,
a context scope, and a structured output contract. Roles describe objectives.
Permissions and tools inherit from the session unless an agent explicitly
narrows its scope.
"""

from __future__ import annotations

from dataclasses import dataclass, field

READ_ONLY = "read-only"
WORKSPACE = "workspace"
INHERIT = "inherit"
VALID_PROFILES = (INHERIT, READ_ONLY, WORKSPACE)

# Hard multi-agent defaults (harness.md 115): no recursive agent explosion.
MAX_CONCURRENT = 4
MAX_DEPTH = 2
MAX_TOTAL = 12


@dataclass(frozen=True, slots=True)
class AgentBudget:
    """Limits of one agent of its own; ``None`` shares the spawning turn's.

    Built-in agents have none: a subagent cut at a small ceiling returned
    nothing usable and the coordinator redid the work (12 model calls stopped
    an implementer halfway through its own tests). Its spend still counts
    against the parent turn, whose limits stop both.
    """

    max_model_calls: int | None = None
    max_tool_calls: int | None = None
    max_wall_time_s: float | None = None


@dataclass(frozen=True, slots=True)
class AgentDefinition:
    name: str
    description: str
    objective: str  # what this agent is for; the spawn goal is bounded into it
    tool_allowlist: tuple[str, ...] = ()  # empty = all available tools
    profile: str = INHERIT  # "read-only" | "workspace"
    context_scope: str = "project"  # "project" | "none" (CHAT subagents)
    budget: AgentBudget = field(default_factory=AgentBudget)
    can_delegate: bool = False  # may itself spawn subagents (depth+1)
    provenance: str = "builtin"  # "builtin" | "project"

    def allows(self, tool_name: str) -> bool:
        if not self.tool_allowlist:
            return True
        for allowed in self.tool_allowlist:
            if allowed.endswith(".*"):
                if tool_name.startswith(allowed[:-1]):
                    return True
            elif tool_name == allowed:
                return True
        return False


# What each one is asked, never what it can do: they inherit the session's
# permissions and tools, by design, and nothing here narrows that. So their words
# ask ("do not change it") and promise no limit ("read-only"), which the owner and
# the model take for one that the system enforces.
BUILTIN_AGENTS: dict[str, AgentDefinition] = {
    "explore": AgentDefinition(
        name="explore",
        description="Repository exploration: find file, symbol, and convention answers.",
        objective=(
            "Answer the scoped question by reading the repository. "
            "Return findings with file:line references. Look, do not change anything."
        ),
    ),
    "reviewer": AgentDefinition(
        name="reviewer",
        description="Code review of a defined diff range; severity-ranked findings.",
        objective=(
            "Review the scoped change for defects, security issues, and contract "
            "violations. Return severity-ranked findings with file:line evidence. "
            "Say what should change, do not change it."
        ),
    ),
    "debugger": AgentDefinition(
        name="debugger",
        description="Reproduce and root-cause a defect; asked to run commands, not to edit code.",
        objective=(
            "Reproduce the described failure, isolate the boundary, and confirm the "
            "root cause with a minimal experiment. Report mechanism + repro. "
            "You may run read-only commands and scripts; do not edit project files."
        ),
    ),
    "researcher": AgentDefinition(
        name="researcher",
        description=(
            "External/local technical research with cited evidence; asked not to write files."
        ),
        objective=(
            "Answer the research question with cited evidence (web + local docs). "
            "Distinguish cited facts from inference. No local file writes."
        ),
    ),
    "implementer": AgentDefinition(
        name="implementer",
        description=(
            "Scoped writer: implements one bounded task, in its own worktree when asked for one."
        ),
        objective=(
            "Implement the bounded objective following existing conventions, add "
            "tests, and leave the workspace with a verified, self-contained change. "
            "Stay inside the scope; report exactly what changed and how it was verified."
        ),
    ),
    "verifier": AgentDefinition(
        name="verifier",
        description=(
            "Independent verification of a claimed result: re-runs tests/lints, inspects the diff."
        ),
        objective=(
            "Independently verify the claimed result: re-run the named validations, "
            "inspect the final diff, and decide DONE / IMPLEMENTED_UNVERIFIED / "
            "PARTIAL / BLOCKED / FAILED with the evidence table. Check the work, "
            "do not change it: what is wrong goes in your report."
        ),
    ),
}


def builtin_agents() -> dict[str, AgentDefinition]:
    return dict(BUILTIN_AGENTS)


__all__ = [
    "BUILTIN_AGENTS",
    "INHERIT",
    "MAX_CONCURRENT",
    "MAX_DEPTH",
    "MAX_TOTAL",
    "READ_ONLY",
    "VALID_PROFILES",
    "WORKSPACE",
    "AgentBudget",
    "AgentDefinition",
    "builtin_agents",
]
