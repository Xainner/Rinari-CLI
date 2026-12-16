"""One consumption base for preflight, `context.status` and the CLI meter.

The preflight that decides compaction, the status the desktop shows and the
CLI status line all measure through these functions, so they cannot disagree
about how full the context is or where compaction starts.
"""

from __future__ import annotations

from rinari.context.settings import compact_limit, input_budget, output_reserve
from rinari.context.tokens import estimate_tokens
from rinari.models.types import ModelRequest


def request_size(request):
    return estimate_tokens(history=request.messages, tools=request.tools)


def measure(request, anchor, model_ref):
    """Estimated input tokens of `request`, calibrated by the last reported usage.

    The anchor is the provider-reported input of the previous call on the same
    model and projection, next to what was estimated for it; the difference
    corrects the estimate. Returns ``(tokens, source)``.
    """
    used = request_size(request)
    anchor = anchor or {}
    calibrated = (
        anchor.get("model") == model_ref
        and type(anchor.get("actual")) is int
        and type(anchor.get("estimated")) is int
    )
    if not calibrated:
        return used, "estimated"
    return max(used, anchor["actual"] + used - anchor["estimated"]), "provider_anchored_estimate"


def thresholds(usable, compact_at_percent, limit=None, source=None):
    """Where compaction starts and what it aims for, in tokens of usable input.

    `limit` is an amount the owner set (in Settings or with `/autocompact`):
    compaction starts at whichever comes first, the percentage or the amount,
    and aims for three quarters of it.
    """
    threshold = compact_at_percent / 100
    at = int(usable * threshold)
    target = int(usable * min(0.60, threshold * 0.75))
    if limit and limit < at:
        at, target = limit, min(target, int(limit * 0.75))
    else:
        source = "percent"
    return {
        "compact_at_percent": compact_at_percent,
        "compact_at_tokens": at,
        "compact_at_source": source or "percent",
        "compact_at_limit_tokens": limit,
        "target_tokens": target,
    }


def limits(ctx, caller, resolved, request=None):
    """Usable input, the output reserved for it, and the compaction points."""
    request = request if request is not None else ModelRequest(model="", messages=())
    usable = input_budget(ctx, caller, request, resolved)
    return {
        "usable_input_tokens": usable,
        "output_reserve_tokens": output_reserve(ctx, caller, request) or 0,
        **thresholds(
            usable, ctx.config.config.context.compact_at_percent, *compact_limit(ctx, caller)
        ),
    }
