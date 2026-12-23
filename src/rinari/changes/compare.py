"""The lines that changed from one text to another, in a number of steps that has an end.

`difflib` goes over every pair of equal lines once and again: a megabyte of data that says
the same few hundred lines many times takes it minutes.
"""

from __future__ import annotations

import difflib
from itertools import accumulate, chain

#: For two texts. Ten million are about a second.
MAX_STEPS = 10_000_000
#: Lines that are shown around each change.
AROUND = 3


class Allowance:
    """The steps that several comparisons have between them."""

    def __init__(self, steps: int) -> None:
        self.left = steps


class _TooMany(Exception):
    pass


class _Matcher(difflib.SequenceMatcher):
    def __init__(self, before: list[str], after: list[str], allowance: Allowance) -> None:
        super().__init__(None, before, after)
        self.spent = 0
        self.allowance = allowance
        # What it takes to look for the lines before each one among the others.
        self.steps = [0, *accumulate(1 + len(self.b2j.get(line, ())) for line in before)]

    def find_longest_match(self, alo=0, ahi=None, blo=0, bhi=None):
        ahi = len(self.a) if ahi is None else ahi
        steps = self.steps[ahi] - self.steps[alo]
        self.spent += steps
        self.allowance.left -= steps
        if self.spent > MAX_STEPS or self.allowance.left < 0:
            raise _TooMany
        return super().find_longest_match(alo, ahi, blo, bhi)


def unified(
    before: list[str],
    after: list[str],
    fromfile: str = "",
    tofile: str = "",
    allowance: Allowance | None = None,
) -> list[str] | None:
    """As `difflib.unified_diff` writes it; `None` when it would take too many steps."""
    shorter = min(len(before), len(after))
    head = next((n for n in range(shorter) if before[n] != after[n]), shorter)
    tail = next((n for n in range(shorter - head) if before[-1 - n] != after[-1 - n]), None)
    tail = shorter - head if tail is None else tail
    ends = len(before) - tail, len(after) - tail
    middle = _Matcher(
        before[head : ends[0]], after[head : ends[1]], allowance or Allowance(MAX_STEPS)
    )
    try:
        found = middle.get_matching_blocks()[:-1]
    except _TooMany:
        return None
    whole = difflib.SequenceMatcher(None, "", "")
    whole.matching_blocks = [
        difflib.Match(0, 0, head),
        *(difflib.Match(block.a + head, block.b + head, block.size) for block in found),
        difflib.Match(*ends, tail),
        difflib.Match(len(before), len(after), 0),
    ]
    lines: list[str] = []
    for group in whole.get_grouped_opcodes(AROUND):
        first, last = group[0], group[-1]
        spans = _span(first[1], last[2]), _span(first[3], last[4])
        lines.append(f"@@ -{spans[0]} +{spans[1]} @@")
        for tag, start, end, new_start, new_end in group:
            if tag == "equal":
                lines.extend(f" {line}" for line in before[start:end])
                continue
            taken = (f"-{line}" for line in before[start:end])
            lines.extend(chain(taken, (f"+{line}" for line in after[new_start:new_end])))
    return [f"--- {fromfile}", f"+++ {tofile}", *lines] if lines else []


def _span(start: int, stop: int) -> str:
    """The place of some lines, as `diff` says it: one that is empty goes after a line."""
    length = stop - start
    if length == 1:
        return str(start + 1)
    return f"{start + 1 if length else start},{length}"
