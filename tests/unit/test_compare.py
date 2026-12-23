"""Two texts are compared in a number of steps that has an end (0.4.6).

A turn that changed a megabyte of data with the same lines in it many times did not end
for minutes: `difflib` was still going over them.
"""

from __future__ import annotations

import difflib
import random
import re

import pytest

from rinari.changes import compare
from rinari.changes.compare import MAX_STEPS, Allowance, unified

DATA = [f'  "key_{n % 300}": true,' for n in range(30_000)]


def _applied(before: list[str], diff: list[str]) -> list[str]:
    """What `patch` makes of it: each hunk has to say where it goes, and what is there."""
    out, at = [], 0
    for line in diff[2:]:
        if found := re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@$", line):
            start, length, new_start, new_length = (
                1 if group is None else int(group) for group in found.groups()
            )
            start = start - 1 if length else start
            out.extend(before[at:start])
            assert len(out) == (new_start - 1 if new_length else new_start)
            at = start
            continue
        if line[0] in " -":
            assert before[at] == line[1:]
            at += 1
        if line[0] in " +":
            out.append(line[1:])
    return [*out, *before[at:]]


def test_what_it_says_makes_the_new_text_out_of_the_old_one() -> None:
    chance = random.Random(46)
    for _ in range(600):
        before, after = (
            [chance.choice("abcdef") * 3 for _ in range(chance.randrange(30))] for _ in range(2)
        )
        if chance.random() < 0.5:  # Mostly the same, as an edit leaves it.
            after = [line for line in before if chance.random() < 0.9]
            after[chance.randrange(len(after) + 1) :][:0] = ["new"]
        diff = unified(before, after)
        assert diff is not None and _applied(before, diff) == after, (before, after)
        assert bool(diff) is (before != after)


ORDINARY = [f"line {n}" for n in range(40)]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (ORDINARY, [*ORDINARY[:20], "changed", *ORDINARY[21:]]),
        (ORDINARY, ["first", *ORDINARY]),
        (ORDINARY, ORDINARY[:-2]),
        (ORDINARY, [*ORDINARY[:5], *ORDINARY[6:30], "one", "two", *ORDINARY[30:]]),
        (ORDINARY, [line.upper() for line in ORDINARY]),
        ([], ORDINARY),
        (ORDINARY, []),
        (["only"], ["other"]),
        (ORDINARY, ORDINARY),
        ([], []),
    ],
    ids=str.split("one start end apart all made emptied single same nothing"),
)
def test_ordinary_ones_are_written_as_before(before, after) -> None:
    usual = difflib.unified_diff(before, after, "a.txt", "b.txt", lineterm="")
    assert unified(before, after, "a.txt", "b.txt") == list(usual)


def test_the_same_lines_many_times_do_not_take_minutes(monkeypatch) -> None:
    asked = []
    plain = difflib.SequenceMatcher.find_longest_match

    def counted(self, *where):
        asked.append(where)
        return plain(self, *where)

    monkeypatch.setattr(difflib.SequenceMatcher, "find_longest_match", counted)
    here_and_there = [f"{line} " if n % 100 == 0 else line for n, line in enumerate(DATA)]
    allowance = Allowance(10 * MAX_STEPS)
    assert unified(DATA, here_and_there, allowance=allowance) is None
    # Some three million steps are looking for each line among its equals once.
    assert len(asked) <= 4
    assert allowance.left == pytest.approx(9 * MAX_STEPS, abs=0.4 * MAX_STEPS)
    # A change in one place is told, however many lines repeat around it.
    diff = unified(DATA, [*DATA[:15_000], "new", *DATA[15_001:]])
    assert diff is not None and [line for line in diff if line[0] in "+-"][2:] == [
        f"-{DATA[15_000]}",
        "+new",
    ]


def test_several_share_what_there_is(monkeypatch) -> None:
    every_other = [line if n % 2 else "" for n, line in enumerate(ORDINARY)]
    allowance = Allowance(1000)
    assert unified(ORDINARY, every_other, allowance=allowance) is not None
    assert 0 < allowance.left < 500
    assert unified(ORDINARY, every_other, allowance=allowance) is None
    assert allowance.left < 0
    monkeypatch.setattr(compare, "MAX_STEPS", 200)
    assert unified(ORDINARY, every_other) is None
    assert unified(ORDINARY, [*ORDINARY, "more"]) is not None
