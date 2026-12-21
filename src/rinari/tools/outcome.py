"""A failed call that may still have done its work.

The browser says `outcome: "unknown"` when a click or a navigation may have
applied although its answer was lost (tools.native.browse). The same holds for
a command its timeout cut, a POST whose answer never came, an MCP tool that went
quiet after the request left, or a channel call cancelled on its way: repeating
it could do it twice. Such a failure is never retryable, carries `outcome:
"unknown"` in its data and says so in its message. What only reads, or repeats
to the same effect, stays retryable.
"""

from __future__ import annotations

from typing import Any

OUTCOME_UNKNOWN = "unknown"
MAY_HAVE_HAPPENED = "This may already have happened: check its result before repeating it."


def uncertain_message(message: str) -> str:
    """The failure's own message with the warning after it (once)."""
    text = (message or "").rstrip()
    if MAY_HAVE_HAPPENED in text:
        return text
    if not text:
        return MAY_HAVE_HAPPENED
    stop = "" if text.endswith((".", "!", "?")) else "."
    return f"{text}{stop} {MAY_HAVE_HAPPENED}"


def uncertain_data(data: Any = None) -> dict[str, Any]:
    """The failure's data marked `outcome: "unknown"`."""
    marked = dict(data) if isinstance(data, dict) else {}
    marked["outcome"] = OUTCOME_UNKNOWN
    return marked
