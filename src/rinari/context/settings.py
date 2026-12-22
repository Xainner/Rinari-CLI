"""Installation-owned context routing preferences; no provider credentials."""

import json
import os
import tempfile

from rinari.shared.errors import ConfigurationError


def load(ctx):
    path = ctx.home / "context-policy.json"
    defaults = {
        "model_id": None,
        "model_windows": {},
        "compact_at_tokens": None,
        "model_compact_at": {},
    }
    if path.exists():
        defaults.update(json.loads(path.read_text(encoding="utf-8")))
    defaults.update(
        enabled=ctx.config.config.runtime.safeguards.context_compaction,
        compact_at_percent=ctx.config.config.context.compact_at_percent,
    )
    return defaults


def save(services, value):
    from rinari.application.config.loader import EffectiveConfig, load_effective_config
    from rinari.application.config.writer import read_user_data, set_dotted, write_user_data

    if (
        type(value.get("enabled")) is not bool
        or type(value.get("compact_at_percent")) is not int
        or not 1 <= value["compact_at_percent"] <= 100
    ):
        raise ConfigurationError("Specify enabled and compact_at_percent (1-100).")
    stored = load(ctx := services.ctx)
    model_id = value.get("model_id")
    if model_id:
        from rinari.application.model_selection import require_selectable

        model = services.models.resolve(model_id)
        if model.id != stored["model_id"]:
            require_selectable(ctx, model, ctx.provider_repo.get(model.provider_id))
        model_id = model.id
    # A client that does not know these fields (an older app) keeps what is set.
    limit = value.get("compact_at_tokens", stored["compact_at_tokens"])
    if limit is not None and (type(limit) is not int or limit < MIN_COMPACT_AT_TOKENS):
        raise ConfigurationError(
            f"compact_at_tokens must be empty or at least {MIN_COMPACT_AT_TOKENS} tokens."
        )
    per_model = value.get("model_compact_at", stored["model_compact_at"])
    if not isinstance(per_model, dict):
        raise ConfigurationError("model_compact_at must map saved model IDs to token amounts.")
    per_model = {services.models.resolve(ref).id: amount for ref, amount in per_model.items()}
    for amount in per_model.values():
        if type(amount) is not int or amount < MIN_COMPACT_AT_TOKENS:
            raise ConfigurationError(
                f"A model's compaction point must be at least {MIN_COMPACT_AT_TOKENS} tokens."
            )
    windows = value.get("model_windows", {})
    if not isinstance(windows, dict):
        raise ConfigurationError("model_windows must map saved model IDs to context windows.")
    for ref, window in windows.items():
        services.models.resolve(ref)
        if type(window) is not int or window < 1:
            raise ConfigurationError("Context windows must be positive integers.")
    data = read_user_data(ctx.layout)
    data = set_dotted(data, "runtime.safeguards.context_compaction", value["enabled"])
    data = set_dotted(data, "context.compact_at_percent", value["compact_at_percent"])
    write_user_data(ctx.layout, data)
    _write(
        ctx,
        {
            "model_id": model_id,
            "model_windows": windows,
            "compact_at_tokens": limit,
            "model_compact_at": per_model,
        },
    )
    project_layers = [layer for layer in ctx.config.layers if layer.name == "project"]
    ctx.config = EffectiveConfig([*load_effective_config(ctx.layout).layers, *project_layers])
    return load(ctx)


def _write(ctx, values):
    """Whole or not at all: a file cut half way would fail every turn that reads it."""
    fd, temp = tempfile.mkstemp(dir=ctx.home, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(values, stream)
        os.replace(temp, ctx.home / "context-policy.json")
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


# Below this a compaction would leave almost nothing to work with.
MIN_COMPACT_AT_TOKENS = 10_000


def parse_token_amount(text):
    """`500k`, `1.2M`, `500000` or `500 000` → tokens; `off`, `0` or empty → None."""
    raw = str(text or "").strip().lower().replace(" ", "").replace("_", "").replace(",", ".")
    if raw in ("", "0", "off", "no", "none", "reset"):
        return None
    scale = 1
    if raw[-1:] in ("k", "m"):
        scale = 1_000 if raw[-1] == "k" else 1_000_000
        raw = raw[:-1]
    try:
        amount = round(float(raw) * scale)
    except ValueError:
        raise ConfigurationError(
            f"Write an amount of tokens such as 500k, 1.2M or 500000, or off: {text!r}."
        ) from None
    if amount < MIN_COMPACT_AT_TOKENS:
        raise ConfigurationError(
            f"The compaction point must be at least {MIN_COMPACT_AT_TOKENS // 1000}k tokens."
        )
    return amount


def compact_limit(ctx, caller):
    """Tokens at which this model's conversations compact, if the owner set an amount.

    The model's own amount (`/autocompact`) wins over the one for every model
    in Settings > Context. Returns ``(tokens, source)``; ``(None, None)`` when
    only the percentage applies.
    """
    policy = load(ctx)
    model_id = getattr(destination(caller), "model_id", None)
    own = (policy.get("model_compact_at") or {}).get(model_id) if model_id else None
    if own:
        return own, "model"
    if policy.get("compact_at_tokens"):
        return policy["compact_at_tokens"], "settings"
    return None, None


def destination(caller):
    while hasattr(caller, "current") or hasattr(caller, "main"):
        caller = caller.current if hasattr(caller, "current") else caller.main
    return caller


# Used only when nothing states a window. It is an estimate and is reported
# as one (`window_source: fallback`, `window_estimated: true`).
FALLBACK_WINDOW = 128_000


def window(ctx, caller):
    """Effective input window for the caller's destination, and its provenance.

    `window_source` names the source of the limit that decides the effective
    window: `manual` (context settings), `override` (saved on the model),
    `provider` (announced by the endpoint), `catalog` (bundled metadata, with
    `metadata_updated_at`) or `fallback`. Output limits are reported, never
    reserved here; the reservation is `input_budget`'s, from the request.
    """
    from rinari.context.windows import capacity

    main = destination(caller)
    manual = load(ctx)["model_windows"].get(getattr(main, "model_id", None))
    known = capacity(ctx, main, discover=not manual)
    limits, sources = known["limits"], dict(known["sources"])
    context = limits.get("max_context_tokens")
    if context is None and not manual:
        # A caller without a saved destination still declares its window.
        declared = caller.capabilities().max_context_tokens
        if declared:
            context, sources["context"] = declared, "provider"
    incoming = limits.get("max_input_tokens")
    if manual:
        effective, total, source = manual, manual, "manual"
        context, sources["context"] = manual, "manual"
    elif incoming and (context is None or incoming < context):
        total = context or max(incoming, FALLBACK_WINDOW)
        effective, source = incoming, sources["input"]
    elif context:
        effective, total, source = context, context, sources["context"]
    else:
        effective, total, source = FALLBACK_WINDOW, FALLBACK_WINDOW, "fallback"
    return {
        "window_tokens": effective,
        "total_window_tokens": total,
        "window_source": source,
        "window_estimated": source == "fallback",
        "max_context_tokens": context,
        "max_input_tokens": incoming,
        "max_output_tokens": limits.get("max_output_tokens"),
        "limit_sources": {name: sources.get(name) for name in ("context", "input", "output")},
        "discovered_at": known["observed_at"],
        "metadata_updated_at": known["catalog_updated_at"],
    }


def output_reserve(ctx, caller, request):
    """Output tokens the request reserves: its own, or the configured budget."""
    main = destination(caller)
    output = request.max_tokens
    if hasattr(main, "router"):
        model = ctx.model_repo.get(main.model_id)
        if model is not None:
            output = main.router.generation_request(main.provider, model, request).max_tokens
    return output


def input_budget(ctx, caller, request, resolved):
    output = output_reserve(ctx, caller, request)
    return min(resolved["window_tokens"], resolved["total_window_tokens"] - (output or 0))


def forget_deleted_summarizer(ctx) -> bool:
    """Take out a chosen summary model that no longer exists. A deleted model
    does not come back, so this answers True once and the caller says it."""
    path = ctx.home / "context-policy.json"
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
        ref = stored.get("model_id")
        if not ref or ctx.model_repo.get(ref) is not None:
            return False
        _write(ctx, {**stored, "model_id": None})
    except (OSError, ValueError, AttributeError):
        return False
    return True


def summarizer(ctx, caller):
    main = destination(caller)
    ref = load(ctx)["model_id"]
    if not ref:
        # The auxiliary model only when the owner turned that on (plan 0.4.0 #80).
        from rinari.models.roles import get_roles, role_caller

        if get_roles(ctx)["auxiliary_compaction"]:
            auxiliary = role_caller(ctx, main.router, "auxiliary")
            if auxiliary is not None:
                return auxiliary
        return main
    from rinari.application.model_selection import selectable
    from rinari.runtime.model_caller import ModelCaller

    model = ctx.model_repo.get(ref)
    if model is None:
        return main
    provider = ctx.provider_repo.get(model.provider_id)
    if not selectable(ctx, model, provider):
        # Gone from its provider, or turned off: the conversation's own writes it.
        return main
    return ModelCaller(main.router, provider, model.id)
