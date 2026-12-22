"""Completion gate: turn validation evidence into a completion outcome.

Implements the done-outcome model (AGENTS.md 7):

    DONE | IMPLEMENTED_UNVERIFIED | PARTIAL | BLOCKED | FAILED

and the explicit prohibition of false success: a record that claims
`passed` while its own output shows failures (or shows that nothing ran)
counts as a failure, and "fixed" claims without recorded evidence cannot
become DONE when evidence is required.

Only a pass is evidence (2026-12 review): a skipped check proves nothing, and
neither does a pass the model only declared with nothing the runtime saw after
the turn's last write to back it (declared, not observed). A failure of any kind keeps the work from
DONE until a later pass of the same check resolves it: the same command run
in the same folder or a broader run of it (`broader_run`), or any later pass
of the kind for a failure recorded without a command. A pass of another check
does not. A run that did not finish in its time proves nothing either way: it
is never a failure, and it keeps the work from DONE until it, or a broader
run of it, passes.

The gate is pure: it reads records (dictionaries, as stored) and task
done-when reports; it does not touch storage or the filesystem.
"""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Callable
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


#: What each reason is, for a client to say it in the owner's language: one
#: `{code, items}` per reason, in the same order. `items` are only names and
#: commands (a kind, a command line, a task title, the model's own words for
#: what is left or blocked), never sentences of the Engine (2026-12 review).
DETAIL_CODES = (
    "blocked",
    "failed",
    "unresolved",
    "left",
    "failed_before",
    "unfinished",
    "stale",
    "declared",
    "no_evidence",
    "missing",
    "tasks",
    "passed",
)


@dataclass(slots=True)
class GateDecision:
    outcome: str
    reasons: list[str] = field(default_factory=list)
    evidence: list[dict] = field(default_factory=list)
    details: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "outcome": self.outcome,
            "reasons": list(self.reasons),
            "details": [{"code": d["code"], "items": list(d["items"])} for d in self.details],
            "evidence": [dict(e) for e in self.evidence],
        }


def _decided(outcome: str, evidence: list[dict], *said: tuple[str, str, list[str]]):
    """A decision from (reason, code, items) triples: `details` parallel to `reasons`."""
    return GateDecision(
        outcome=outcome,
        reasons=[reason for reason, _, _ in said],
        evidence=evidence,
        details=[{"code": code, "items": [str(i) for i in items]} for _, code, items in said],
    )


def evaluate_gate(
    *,
    records: list[dict],
    required_kinds: tuple[str, ...] = ("test",),
    unresolved: tuple[str, ...] = (),
    blocked_reason: str | None = None,
    tasks: list[dict] | None = None,
    require_evidence: bool = True,
    left: tuple[str, ...] = (),
    exists: Callable[[str], bool] | None = None,
) -> GateDecision:
    """Evaluate the evidence: the latest record of each check decides it.

    `tasks` is a list of done-when reports (from `done_when_report`) for the
    tasks this completion claim covers; all of them must be satisfiable for
    DONE. `left` is what the answer itself says is still to do (PARTIAL);
    `blocked_reason` what keeps the work waiting (BLOCKED). A record marked
    `stale` (the workspace changed after it) still says that its check ran,
    but proves nothing about the work as it is now. `exists` tells a path from
    a bare word in a command line (`broader_run`).
    """
    latest: dict[tuple[str, str], dict] = {}
    pending: dict[tuple[str, str], dict] = {}
    declared: list[dict] = []
    for rec in sorted(records, key=_record_sort_key):
        kind = str(rec.get("kind") or "")
        result = str(rec.get("result") or "").lower()
        if not kind or result == "skipped":
            continue  # a skipped check proves nothing, either way
        if _declared(rec):
            declared.append(rec)
            continue
        key = (kind, str(record_meta(rec).get("check") or ""))
        if _unfinished(rec):
            pending[key] = rec  # proves nothing: the check's verdict stands
        else:
            latest[key] = rec
    passes = [rec for rec in latest.values() if _passes(rec)]

    def resolved(kind: str, check: str, rec: dict) -> bool:
        # Recorded without a command, a failure is resolved by any later
        # pass of its kind; a command's by a later pass of the same run or
        # of a broader run of it.
        return any(
            p["kind"] == kind
            and _record_sort_key(p) > _record_sort_key(rec)
            and (not check or check == record_meta(p).get("check") or broader_run(p, rec, exists))
            for p in passes
        )

    failures = [
        rec
        for (kind, check), rec in latest.items()
        if _fails(rec) and not resolved(kind, check, rec)
    ]
    unfinished = [rec for (kind, check), rec in pending.items() if not resolved(kind, check, rec)]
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
            [
                *(r for r in latest.values() if not r.get("stale") or _fails(r)),
                *unfinished,
                *declared,
            ],
            key=_record_sort_key,
        )
    ]

    if blocked_reason:
        blocker = str(blocked_reason).strip()
        return _decided(OUTCOME_BLOCKED, evidence, (f"blocked: {blocker}", "blocked", [blocker]))

    now = [rec for rec in failures if not rec.get("stale")]
    if unresolved or now:
        said = []
        if now:
            text = ", ".join(_failure_text(rec) for rec in now)
            said.append((f"failed or false-successful: {text}", "failed", _labels(now)))
        if unresolved:
            items = [str(u).strip() for u in unresolved]
            said.append((f"unresolved failures: {', '.join(items)}", "unresolved", items))
        return _decided(OUTCOME_FAILED, evidence, *said)

    if left:
        items = [str(item).strip() for item in left[:6]]
        return _decided(OUTCOME_PARTIAL, evidence, (f"left: {'; '.join(items)}", "left", items))

    before = [rec for rec in failures if rec.get("stale")]
    if before:
        text = ", ".join(_failure_text(rec) for rec in before)
        return _decided(
            OUTCOME_IMPLEMENTED_UNVERIFIED,
            evidence,
            (
                f"failed before the last change and not run again: {text}",
                "failed_before",
                _labels(before),
            ),
        )

    if unfinished:
        # Proves nothing either way: what passed stands, but not as DONE.
        text = ", ".join(_failure_text(rec) for rec in unfinished)
        return _decided(
            OUTCOME_PARTIAL if fresh else OUTCOME_IMPLEMENTED_UNVERIFIED,
            evidence,
            (
                "did not finish in its time, so it proves nothing until it or a broader run "
                f"of it passes: {text}",
                "unfinished",
                _labels(unfinished),
            ),
        )

    by_kind = {str(rec["kind"]): rec for rec in sorted(fresh, key=_record_sort_key)}
    generic = not required_kinds
    if generic:
        # No kind is specific to the work (it was not source code): any check
        # counts, and every kind recorded must hold.
        required_kinds = tuple(sorted(by_kind))
    if require_evidence and not fresh:
        if passes:
            said = (
                "stale evidence: the workspace changed after the checks recorded this turn; "
                "run them again",
                "stale",
                _labels(passes),
            )
        elif declared:
            said = (
                "declared, not observed: nothing the runtime saw after the turn's last write "
                "backs the checks recorded by hand (a look at what it delivered, or the "
                "command ending well)",
                "declared",
                list(dict.fromkeys(str(rec.get("kind")) for rec in declared)),
            )
        else:
            said = (
                "no validation evidence recorded; implementation may exist but was not "
                "demonstrated",
                "no_evidence",
                [],
            )
        return _decided(OUTCOME_IMPLEMENTED_UNVERIFIED, evidence, said)

    missing = [k for k in required_kinds if by_kind.get(k) is None]
    if missing:
        return _decided(
            OUTCOME_PARTIAL,
            evidence,
            (f"missing required evidence: {', '.join(missing)}", "missing", missing),
        )

    task_blockers = _task_blockers(tasks or [])
    if task_blockers:
        titles = [str(t.get("title") or t.get("id") or "task") for t in _blocking(tasks or [])]
        return _decided(
            OUTCOME_PARTIAL,
            evidence,
            (f"task done-when unsatisfied: {', '.join(task_blockers[:6])}", "tasks", titles),
        )

    return _decided(
        OUTCOME_DONE,
        evidence,
        (
            f"all required kinds passed: {', '.join(required_kinds)}",
            "passed",
            list(required_kinds),
        ),
    )


def _declared(rec: dict) -> bool:
    """A pass only the model declared, with nothing the runtime saw after the
    turn's last write to back it: any kind (2026-12 review), and a manual pass
    from before the runtime said what backs one."""
    if str(rec.get("result") or "").lower() != "passed":
        return False
    meta = record_meta(rec)
    if meta.get("by") == "declared":
        return meta.get("observed") is not True
    return not meta and str(rec.get("kind") or "") == "manual"


def _unfinished(rec: dict) -> bool:
    """A check command stopped at its time: it neither passed nor failed."""
    return record_meta(rec).get("unfinished") is True


def _passes(rec: dict) -> bool:
    return str(rec.get("result") or "").lower() == "passed" and not is_false_success(rec)


def _fails(rec: dict) -> bool:
    if _unfinished(rec):
        return False
    return str(rec.get("result") or "").lower() in ("failed", "error") or is_false_success(rec)


def broader_run(later: dict, earlier: dict, exists: Callable[[str], bool] | None = None) -> bool:
    """Whether the command `later` ran is a broader run of `earlier`'s check.

    Same kind and program. Every path of `earlier` lies inside a path `later`
    names, or inside its folder when it names none; and every word of `later`
    appears in `earlier` or contains one of its paths, or it may narrow the
    run (a filter, one file), as may an option with a value `earlier` did not
    have; one without a value is ignored. `.`, `./...` and a trailing wildcard contain
    everything under their folder. A leading `cd folder &&` is the folder it
    runs in, and a pipe or a redirection is not part of the run. Purely
    textual (Windows spellings included): no runner is known; `exists` says
    whether a bare word (`tests`) is a path there (2026-12 review).
    """
    if later.get("kind") != earlier.get("kind"):
        return False
    meta_later, meta_earlier = record_meta(later), record_meta(earlier)
    if not meta_later.get("check") or not meta_earlier.get("check"):
        return False  # only what a command run recorded
    return broader_command(
        str(later.get("command") or ""),
        str(meta_later.get("cwd") or ""),
        str(earlier.get("command") or ""),
        str(meta_earlier.get("cwd") or ""),
        exists,
    )


def broader_command(
    later: str,
    later_cwd: str,
    earlier: str,
    earlier_cwd: str,
    exists: Callable[[str], bool] | None = None,
) -> bool:
    """`broader_run` on two command lines and the folders they ran in."""
    words, here = _run(later, later_cwd)
    before, there = _run(earlier, earlier_cwd)
    if not words or not before or _program(words[0]) != _program(before[0]):
        return False
    words, before = words[1:], before[1:]
    # `npm test -- a.test.js`: what goes before the `--` is the command itself.
    command = {word for run in (words, before) if "--" in run for word in run[: run.index("--")]}

    def is_path(word: str, cwd: str) -> bool:
        if re.search(r"[\\/*]|\w\.\w+$|^\.+$", word):
            return True
        return word not in command and exists is not None and exists(_path(word, cwd))

    targets = [
        _path(word, there) for word in before if not word.startswith("-") and is_path(word, there)
    ] or [_path(".", there)]
    scopes: list[str] = []
    bare = False
    for word in words:
        if word.startswith("-"):
            if "=" in word and word not in before:
                return False  # a value the earlier run did not have may narrow it
            continue
        scope = _scope(word, here)
        if word in before and not is_path(word, here):
            bare = True  # a subcommand, or a value both runs have
        elif word in before or any(_inside(target, scope) for target in targets):
            scopes.append(scope)
        else:
            return False  # a word only this run has may narrow it
    if not scopes:
        # Everything in its folder. In another folder the same words may well
        # be another check: `npm test` in two packages.
        if bare and _path(".", here) != _path(".", there):
            return False
        scopes = [_path(".", here)]
    return all(any(_inside(target, scope) for scope in scopes) for target in targets)


_WORD = re.compile(r"""(?:"[^"]*"|'[^']*'|[^\s"']+)+""")
_ENTERS = re.compile(
    r"""\s*cd\s+(?:/d\s+)?("[^"]*"|'[^']*'|[^\s;&|"']+)\s*(?:&&|;)""", re.IGNORECASE
)
# Where the output goes: `2>&1`, `> log.txt`, `| tail -20` (never `||`).
_OUTPUT = re.compile(r"[\d&*]?[<>]|\|(?!\|)")


def _run(command: str, cwd: str) -> tuple[list[str], str]:
    """The words of the run a command line makes, and the folder it runs in."""
    command = command or ""
    while entered := _ENTERS.match(command):
        cwd = _path(re.sub(r"[\"']", "", entered[1]), cwd)
        command = command[entered.end() :]
    words = []
    for word in _WORD.findall(command):
        if _OUTPUT.match(word):
            break
        words.append(re.sub(r"[\"']", "", word))
    return words, cwd


def _program(word: str) -> str:
    name = word.replace("\\", "/").rsplit("/", 1)[-1]
    if os.name == "nt" or re.search(r"\.(exe|cmd|bat|com)$", name, re.IGNORECASE):
        name = re.sub(r"\.(exe|cmd|bat|com)$", "", name.lower())
    return name


def _path(word: str, cwd: str) -> str:
    """`word` as a normalized path, absolute when the folder is known."""
    text = word.replace("\\", "/")
    if text.startswith("//?/"):
        text = text[4:]
    if cwd and not (text.startswith("/") or re.match(r"[A-Za-z]:/", text)):
        text = cwd.replace("\\", "/").rstrip("/") + "/" + text
    text = posixpath.normpath(text)
    if os.name == "nt" or re.match(r"[A-Za-z]:", text):
        text = text.lower()  # Windows paths ignore case
    return text


def _scope(word: str, cwd: str) -> str:
    """What a path word covers: its path; a trailing wildcard (`tests/*`,
    `pkg/...`) covers what comes before it, and one alone its folder."""
    text = word.replace("\\", "/").rstrip("/")
    head, _, last = text.rpartition("/")
    while last in ("*", "**", "..."):
        text = head
        head, _, last = text.rpartition("/")
    return _path(text or ".", cwd)


def _inside(path: str, scope: str) -> bool:
    if scope == ".":  # the folder is not known: it holds every relative path
        return not re.match(r"/|[A-Za-z]:/", path)
    return path == scope or path.startswith(scope.rstrip("/") + "/")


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


def _labels(records: list[dict]) -> list[str]:
    """Each check by name for `details`: its command, or its kind without one."""
    return [
        " ".join(str(rec.get("command") or "").split()) or str(rec.get("kind")) for rec in records
    ]


def _record_sort_key(rec: dict):
    return (str(rec.get("created_at") or ""), str(rec.get("id") or ""))


def _blocking(tasks: list[dict]) -> list[dict]:
    """The tasks whose done-when report has a blocker (`_task_blockers`)."""
    return [task for task in tasks if _task_blockers([task])]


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
