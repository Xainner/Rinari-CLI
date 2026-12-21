"""Completion gate: turn validation evidence into a completion outcome.

Implements the done-outcome model (AGENTS.md 7):

    DONE | IMPLEMENTED_UNVERIFIED | PARTIAL | BLOCKED | FAILED

and the explicit prohibition of false success: a record that claims
`passed` while its own output shows failures (or shows that nothing ran)
counts as a failure, and "fixed" claims without recorded evidence cannot
become DONE when evidence is required.

Only a pass is evidence (2026-12 review): a skipped check proves nothing, and
neither does a manual check recorded before the turn looked at what it
delivered (declared, not observed). A failure of any kind keeps the work from
DONE until a later pass of the same check resolves it: the same command run
in the same folder, or any later pass of the kind for a failure recorded
without a command. A pass of another check does not.

The gate is pure: it reads records (dictionaries, as stored) and task
done-when reports; it does not touch storage or the filesystem.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from rinari.verify.records import record_meta

OUTCOME_DONE = "DONE"
OUTCOME_IMPLEMENTED_UNVERIFIED = "IMPLEMENTED_UNVERIFIED"
OUTCOME_PARTIAL = "PARTIAL"
OUTCOME_BLOCKED = "BLOCKED"
OUTCOME_FAILED = "FAILED"

OUTCOMES = (
    OUTCOME_DONE,
    OUTCOME_IMPLEMENTED_UNVERIFIED,
    OUTCOME_PARTIAL,
    OUTCOME_BLOCKED,
    OUTCOME_FAILED,
)

# Markers that reveal a failing run even when the recorder claimed passed.
_FAILURE_MARKERS = (
    re.compile(r"\bFAILED\b"),
    # A count of failures, never «0 failed»: cargo and deno print it on a
    # green run («10 passed; 0 failed»), nor the value of another field
    # («passed=4 failed=0»).
    re.compile(r"(?<!=)\b0*[1-9]\d*\s+failed\b"),
    re.compile(r"\bfailed=0*[1-9]\d*(?![\d.])"),
    re.compile(r"\bTraceback \(most recent call last\)\b"),
    re.compile(r"\bbuild failed\b", re.IGNORECASE),
    re.compile(r"\berror while importing\b", re.IGNORECASE),
)
# "Nothing actually ran" = a pass claim with zero executed units.
_ZERO_RUN_MARKERS = (
    re.compile(r"\bno tests ran\b", re.IGNORECASE),
    re.compile(r"\bno tests collected\b", re.IGNORECASE),
    re.compile(r"\bnothing to do\b"),
    re.compile(r"\b0 passed\b"),
    re.compile(r"\bskipped all\b", re.IGNORECASE),
)


def detect_failure_markers(text: str) -> list[str]:
    markers: list[str] = []
    for pattern in _FAILURE_MARKERS:
        match = pattern.search(text or "")
        if match:
            markers.append(match.group(0).strip())
    return markers


def detect_zero_run(text: str) -> bool:
    return any(pattern.search(text or "") for pattern in _ZERO_RUN_MARKERS)


def is_false_success(record: dict) -> bool:
    """A `passed` record whose own output contradicts the claim."""
    if str(record.get("result") or "").lower() != "passed":
        return False
    text = f"{record.get('summary') or ''}\n{record.get('detail') or ''}"
    return bool(detect_failure_markers(text) or detect_zero_run(text))


@dataclass(slots=True)
class GateDecision:
    outcome: str
    reasons: list[str] = field(default_factory=list)
    evidence: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "outcome": self.outcome,
            "reasons": list(self.reasons),
            "evidence": [dict(e) for e in self.evidence],
        }


def evaluate_gate(
    *,
    records: list[dict],
    required_kinds: tuple[str, ...] = ("test",),
    unresolved: tuple[str, ...] = (),
    blocked_reason: str | None = None,
    tasks: list[dict] | None = None,
    require_evidence: bool = True,
    left: tuple[str, ...] = (),
) -> GateDecision:
    """Evaluate the evidence: the latest record of each check decides it.

    `tasks` is a list of done-when reports (from `done_when_report`) for the
    tasks this completion claim covers; all of them must be satisfiable for
    DONE. `left` is what the answer itself says is still to do (PARTIAL);
    `blocked_reason` what keeps the work waiting (BLOCKED). A record marked
    `stale` (the workspace changed after it) still says that its check ran,
    but proves nothing about the work as it is now.
    """
    latest: dict[tuple[str, str], dict] = {}
    declared: list[dict] = []
    for rec in sorted(records, key=_record_sort_key):
        kind = str(rec.get("kind") or "")
        result = str(rec.get("result") or "").lower()
        if not kind or result == "skipped":
            continue  # a skipped check proves nothing, either way
        if _declared(rec):
            declared.append(rec)
            continue
        latest[(kind, str(record_meta(rec).get("check") or ""))] = rec
    passes = [rec for rec in latest.values() if _passes(rec)]
    failures = [
        rec
        for (kind, check), rec in latest.items()
        if _fails(rec)
        # Recorded without a command, a failure is resolved by any later
        # pass of its kind; a command's only by a later pass of the same run.
        and not (
            not check
            and any(
                p["kind"] == kind and _record_sort_key(p) > _record_sort_key(rec) for p in passes
            )
        )
    ]
    fresh = [rec for rec in passes if not rec.get("stale")]
    evidence = [
        {
            "id": rec.get("id"),
            "kind": rec.get("kind"),
            "result": rec.get("result"),
            "summary": rec.get("summary"),
            "false_success": is_false_success(rec),
            "created_at": rec.get("created_at"),
        }
        for rec in sorted(
            [*(r for r in latest.values() if not r.get("stale") or _fails(r)), *declared],
            key=_record_sort_key,
        )
    ]

    if blocked_reason:
        return GateDecision(
            outcome=OUTCOME_BLOCKED,
            reasons=[f"blocked: {str(blocked_reason).strip()}"],
            evidence=evidence,
        )

    failed_now = [_failure_text(rec) for rec in failures if not rec.get("stale")]
    if unresolved or failed_now:
        rs = [f"failed or false-successful: {', '.join(failed_now)}"] if failed_now else []
        if unresolved:
            rs.append(f"unresolved failures: {', '.join(str(u).strip() for u in unresolved)}")
        return GateDecision(outcome=OUTCOME_FAILED, reasons=rs, evidence=evidence)

    if left:
        return GateDecision(
            outcome=OUTCOME_PARTIAL,
            reasons=[f"left: {'; '.join(str(item).strip() for item in left[:6])}"],
            evidence=evidence,
        )

    failed_before = [_failure_text(rec) for rec in failures if rec.get("stale")]
    if failed_before:
        return GateDecision(
            outcome=OUTCOME_IMPLEMENTED_UNVERIFIED,
            reasons=[
                "failed before the last change and not run again: " + ", ".join(failed_before)
            ],
            evidence=evidence,
        )

    by_kind = {str(rec["kind"]): rec for rec in sorted(fresh, key=_record_sort_key)}
    generic = not required_kinds
    if generic:
        # No kind is specific to the work (it was not source code): any check
        # counts, and every kind recorded must hold.
        required_kinds = tuple(sorted(by_kind))
    if require_evidence and not fresh:
        if passes:
            reason = (
                "stale evidence: the workspace changed after the checks recorded this turn; "
                "run them again"
            )
        elif declared:
            reason = (
                "declared, not observed: a manual check was recorded before anything the turn "
                "delivered was looked at after its last write"
            )
        else:
            reason = (
                "no validation evidence recorded; implementation may exist but was not demonstrated"
            )
        return GateDecision(
            outcome=OUTCOME_IMPLEMENTED_UNVERIFIED, reasons=[reason], evidence=evidence
        )

    missing = [k for k in required_kinds if by_kind.get(k) is None]
    if missing:
        return GateDecision(
            outcome=OUTCOME_PARTIAL,
            reasons=[f"missing required evidence: {', '.join(missing)}"],
            evidence=evidence,
        )

    task_blockers = _task_blockers(tasks or [])
    if task_blockers:
        return GateDecision(
            outcome=OUTCOME_PARTIAL,
            reasons=[f"task done-when unsatisfied: {', '.join(task_blockers[:6])}"],
            evidence=evidence,
        )

    return GateDecision(
        outcome=OUTCOME_DONE,
        reasons=[f"all required kinds passed: {', '.join(required_kinds)}"],
        evidence=evidence,
    )


def _declared(rec: dict) -> bool:
    """A manual pass recorded before the turn looked at what it delivered."""
    return (
        str(rec.get("kind") or "") == "manual"
        and str(rec.get("result") or "").lower() == "passed"
        and record_meta(rec).get("observed") is not True
    )


def _passes(rec: dict) -> bool:
    return str(rec.get("result") or "").lower() == "passed" and not is_false_success(rec)


def _fails(rec: dict) -> bool:
    return str(rec.get("result") or "").lower() in ("failed", "error") or is_false_success(rec)


def _failure_text(rec: dict) -> str:
    text = str(rec.get("kind") or "")
    command = " ".join(str(rec.get("command") or "").split())
    if command:
        # The end of a command names the check (its file, its filter).
        text += f" ({command if len(command) <= 80 else '…' + command[-79:]})"
    if is_false_success(rec):
        output = f"{rec.get('summary') or ''}\n{rec.get('detail') or ''}"
        markers = detect_failure_markers(output) or (
            ["nothing ran"] if detect_zero_run(output) else []
        )
        text += f" false-success markers: {', '.join(markers[:3])}"
    return text


def _record_sort_key(rec: dict):
    return (str(rec.get("created_at") or ""), str(rec.get("id") or ""))


def _task_blockers(tasks: list[dict]) -> list[str]:
    """Blockers from done-when reports (tasks.core.done_when_report shape)."""
    blockers: list[str] = []
    for task in tasks:
        title = str(task.get("title") or task.get("id") or "task")
        if not task.get("can_complete", True):
            blockers.append(title)
        for group in ("acceptance", "implementation", "validation", "scope"):
            report = task.get(group) or {}
            for text in (report.get("missing") or [])[:2]:
                blockers.append(f"{title} ({group}): {str(text)[:60]}")
        for item in (task.get("unresolved") or [])[:2]:
            blockers.append(f"{title} unresolved: {str(item)[:60]}")
    return blockers
