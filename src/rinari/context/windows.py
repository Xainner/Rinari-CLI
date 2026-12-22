"""Effective context capacity of one saved destination, with provenance.

Every limit (total window, input, output) is resolved on its own, from the
first source that states it:

    explicit override  →  endpoint  →  catalog

A manual window from the context settings outranks all of them and skips
discovery; when nothing states a window, the caller falls back to an
estimate. Each result says where it came from, so a catalog value or a
fallback is never shown as something the endpoint reported.
"""

import contextlib
import hashlib
import json
import threading
import time
from datetime import UTC, datetime

DISCOVERY_TTL = 3600
# A failed discovery is remembered only to avoid hammering an offline
# endpoint. It is a failure, not data: nothing is confirmed from it.
FAILURE_TTL = 60
DIMENSIONS = (
    ("context", "max_context_tokens"),
    ("input", "max_input_tokens"),
    ("output", "max_output_tokens"),
)

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def normalize(metadata):
    if not isinstance(metadata, dict):
        return {}

    def positive(*keys):
        values = [metadata.get(key) for key in keys]
        return min((v for v in values if type(v) is int and v > 0), default=None)

    total = positive("max_context_tokens", "context_length", "context_window", "max_model_len")
    meta = metadata.get("meta")
    if not total and isinstance(meta, dict):
        # llama.cpp's /v1/models: n_ctx is what the server allocated,
        # n_ctx_train what the model was trained on (an upper bound).
        total = next(
            (meta[k] for k in ("n_ctx", "n_ctx_train") if type(meta.get(k)) is int and meta[k] > 0),
            None,
        )
    incoming = positive("max_input_tokens", "max_input_length")
    outgoing = positive("max_output_tokens", "max_completion_tokens")
    result = {}
    if total:
        result["max_context_tokens"] = total
    if incoming:
        result["max_input_tokens"] = incoming
    if outgoing:
        result["max_output_tokens"] = outgoing
    vision = _vision(metadata)
    if vision is not None:
        result["vision"] = vision
    limits = metadata.get("vision_limits")
    images = positive("max_images_per_request", "max_images") or (
        limits.get("max_images")
        if isinstance(limits, dict)
        and type(limits.get("max_images")) is int
        and limits["max_images"] > 0
        else None
    )
    if images:
        result["max_images"] = images
    outputs = _outputs(metadata)
    if outputs:
        result["output_modalities"] = outputs
    return result


def _outputs(metadata):
    """What the list says the model makes: enough to know that it is not one to
    talk to. Nothing stated is `None`."""
    for holder in (metadata, metadata.get("architecture"), metadata.get("modalities")):
        if not isinstance(holder, dict):
            continue
        listed = holder.get("output_modalities", holder.get("output"))
        if isinstance(listed, list) and listed:
            return [str(item).lower() for item in listed]
    kind = str(metadata.get("type") or "").lower()
    said = metadata.get("capabilities")
    said = {str(item).lower() for item in said} if isinstance(said, list) else set()
    if kind in ("embedding", "embeddings") or (
        said & {"embedding", "embeddings"} and not said & {"completion", "chat"}
    ):
        return ["embedding"]
    return None


def _vision(metadata):
    """Whether the endpoint says the model reads images (plan 0.4.0 #14).

    The usual shapes: `supports_vision`, `input_modalities` (or OpenRouter's
    `architecture.input_modalities`, `modalities.input`) and llama.cpp's
    `capabilities` list with `multimodal`/`vision`. Nothing stated is `None`.
    """
    flag = metadata.get("supports_vision")
    if isinstance(flag, bool):
        return flag

    def modalities(value):
        return [str(item).lower() for item in value] if isinstance(value, list) else None

    for candidate in (
        metadata.get("input_modalities"),
        (metadata.get("modalities") or {}).get("input")
        if isinstance(metadata.get("modalities"), dict)
        else None,
        (metadata.get("architecture") or {}).get("input_modalities")
        if isinstance(metadata.get("architecture"), dict)
        else None,
    ):
        listed = modalities(candidate)
        if listed is not None:
            return "image" in listed
    capabilities = modalities(metadata.get("capabilities"))
    if capabilities is not None and any(item in {"multimodal", "vision"} for item in capabilities):
        return True
    return None


def _key(provider):
    """One discovery per endpoint: every saved model on it shares the answer."""
    return hashlib.sha256(json.dumps([provider.id, provider.endpoint or ""]).encode()).hexdigest()


def _path(ctx, provider):
    return ctx.home / f"context-discovery-{_key(provider)}.json"


def _lock(key):
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def _write(path, value):
    with contextlib.suppress(OSError):
        path.write_text(json.dumps(value), encoding="utf-8")


def remember(ctx, provider, discovered, generation):
    """Keep what a list of the provider said, for as long as it is set up that way."""
    _write(
        _path(ctx, provider),
        {
            "ok": True,
            "generation": generation,
            "observed_at": datetime.now(UTC).isoformat(),
            "expires": time.time() + DISCOVERY_TTL,
            "models": {mid: normalize(caps) for mid, caps in discovered.items()},
        },
    )


def forget(ctx, provider=None):
    """Drop cached discoveries: one endpoint's, or all of them."""
    paths = [_path(ctx, provider)] if provider else ctx.home.glob("context-discovery-*.json")
    for path in paths:
        with contextlib.suppress(OSError):
            path.unlink()


def _cached(ctx, provider):
    """The discovery in the cache, while it is recent and of the setup in use."""
    cached = None
    with contextlib.suppress(ValueError, OSError):
        cached = json.loads(_path(ctx, provider).read_text(encoding="utf-8"))
    if not isinstance(cached, dict) or cached.get("expires", 0) <= time.time():
        return None
    # The endpoint names the file, but another account on it has other limits.
    current = ctx.catalog_repo.state(provider.id).generation
    return cached if cached.get("generation") == current else None


def _discover(ctx, main, provider):
    """What the list of the provider says, asking for it when nothing recent is
    kept. None while someone else is asking: the caller goes on with what is
    saved instead of waiting on the network."""
    cached = _cached(ctx, provider)
    lock = _lock(_key(provider))
    if cached is None and lock.acquire(blocking=False):
        try:
            cached = _cached(ctx, provider) or _ask(ctx, main, provider)
        finally:
            lock.release()
    return cached if cached is not None and cached.get("ok") else None


def _ask(ctx, main, provider):
    generation = ctx.catalog_repo.state(provider.id).generation
    try:
        # The one reading of the list there is: a window that changed reaches
        # the saved model too, not only this turn.
        main.router.refresh_models(provider)
    except Exception:
        # Discovery is optional; authenticated invocation remains authoritative.
        _write(
            _path(ctx, provider),
            {"ok": False, "generation": generation, "expires": time.time() + FAILURE_TTL},
        )
        return None
    return _cached(ctx, provider)


def endpoint_limits(ctx, main, model, provider):
    """What the endpoint states for this model, and when it said it."""
    discovery = _discover(ctx, main, provider)
    if discovery is not None and model.provider_model_id in discovery["models"]:
        return discovery["models"][model.provider_model_id], discovery["observed_at"]
    # Offline, or the endpoint does not name it now: the last thing it said of it.
    saved = (model.settings or {}).get("discovered_capabilities")
    return normalize(saved), (model.settings or {}).get("discovered_at")


def capacity(ctx, main, *, discover=True):
    """Per-limit value and source for the caller's saved destination.

    ``discover=False`` skips the network: a manual window does not need it.
    """
    empty = {"limits": {}, "sources": {}, "observed_at": None, "catalog_updated_at": None}
    if not hasattr(main, "router"):
        return empty
    model = ctx.model_repo.get(main.model_id)
    if model is None:
        return empty
    provider = main.provider
    from rinari.providers.metadata import model_metadata

    catalog = model_metadata(provider, model.provider_model_id)
    endpoint, observed_at = endpoint_limits(ctx, main, model, provider) if discover else ({}, None)
    layers = (
        ("override", normalize(model.capabilities)),
        ("provider", endpoint),
        ("catalog", normalize(catalog)),
    )
    limits, sources = {}, {}
    for name, key in DIMENSIONS:
        for source, values in layers:
            if values.get(key):
                limits[key] = values[key]
                sources[name] = source
                break
    return {
        "limits": limits,
        "sources": sources,
        "observed_at": observed_at if "provider" in sources.values() else None,
        "catalog_updated_at": catalog.get("updated_at") if "catalog" in sources.values() else None,
    }
