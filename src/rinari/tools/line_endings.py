"""A file's line endings, kept across the agent's edits.

A model rarely sends the `\\r` of a file written with Windows line endings
(CRLF): `fs.read` shows lines without it, and models write `\\n`. An exact
match then never happened (a real run on 2026-12-14: every `fs.patch` on a
CRLF `calc.py` failed with «old_string not found»), and a rewrite in `\\n`
changed every line of the file in git.

Edits match whatever endings the model sent and land in the file's own
style. A file with mixed endings, and text whose own endings are mixed, are
left as they are: that is deliberate, or nothing can be inferred from it.
"""

from __future__ import annotations

CRLF = "crlf"
LF = "lf"


def style(text: str) -> str | None:
    """`crlf` or `lf` when every line break in `text` is of one kind; None
    when it has no line break or both kinds."""
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    if crlf and not lf:
        return CRLF
    if lf and not crlf:
        return LF
    return None


def conform(text: str, target: str | None) -> str:
    """`text` in the `target` style, when `text` has breaks of the other kind only."""
    own = style(text)
    if target is None or own is None or own == target:
        return text
    plain = text.replace("\r\n", "\n")
    return plain.replace("\n", "\r\n") if target == CRLF else plain


def edit(original: str, old: str, new: str) -> tuple[str, str, str | None]:
    """The edit as it applies to `original`: `(old, new, adapted_to)`.

    The text the model sent wins when it matches as it is; otherwise it is
    matched in the file's style. The replacement always lands in the file's
    style. `adapted_to` names that style when anything was changed."""
    target = style(original)
    if target is None:
        return old, new, None
    matched = old if old in original else conform(old, target)
    replacement = conform(new, target)
    changed = matched != old or replacement != new
    return matched, replacement, target if changed else None
