"""Model router (harness.md section 82).

Phase-2 implementation: manually selected provider/model only (no
auto-routing). The router takes already-resolved provider and model
references, resolves the credential, and dispatches the normalized
`ModelRequest` to the matching adapter.
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import time
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import httpx

from rinari.models.types import answered
from rinari.providers.adapters.http import (
    DEFAULT_MODEL_STREAM_READ_TIMEOUT_S,
    MAX_MODEL_STREAM_READ_TIMEOUT_S,
    MIN_MODEL_STREAM_READ_TIMEOUT_S,
    WIRE_TOOL_NAME_RE,
    is_opencode_endpoint,
    sanitize_tool_name,
)
from rinari.providers.catalog import OPENCODE_RESPONSES_MODELS
from rinari.providers.errors import (
    ProviderError,
    ProviderErrorCode,
    failure_kind,
    invoke_with_retry,
)
from rinari.providers.metadata import effective_metadata
from rinari.providers.opencode_routes import call_on_route
from rinari.providers.patience import HOLDS, Allowance
from rinari.providers.registry import adapter_for
from rinari.shared.clock import iso_utc
from rinari.shared.errors import InvalidUsageError, NetworkError, ProviderModelError

if TYPE_CHECKING:
    from rinari.application.model_service import ModelService
    from rinari.application.provider_service import ProviderService
    from rinari.models.types import ModelRequest, ModelResponse, ProviderCapabilities
    from rinari.storage.records import ProviderRecord


def _resolve_transport(provider, model) -> str:
    """chat (/chat/completions) vs responses (/responses) wire transport.

    An explicit per-model setting wins; otherwise OpenCode catalog IDs on
    OpenCode endpoints default to responses; everything else is chat.
    """
    transport = (model.settings or {}).get("transport")
    if transport is None:
        detected = effective_metadata(provider, model).get("transport", "chat")
        if detected != "chat":
            return detected
        if (
            is_opencode_endpoint(provider.endpoint)
            and model.provider_model_id in OPENCODE_RESPONSES_MODELS
        ):
            return "responses"
        return "chat"
    if transport not in ("chat", "responses", "anthropic", "google"):
        raise InvalidUsageError(
            f"unknown transport {transport!r} on model {model.alias!r}",
            hint="Expected one of: chat, responses, anthropic, google.",
        )
    return transport


# Protocols an aggregator may serve a model by, tried in this order when it
# refuses the one Rinari picked (plan 0.4.0 #94).
LEARNABLE_TRANSPORTS = ("google", "anthropic", "responses", "chat")


def refuses_protocol(exc: Exception) -> bool:
    """OpenCode's «Model does not support this protocol»: the route, not the request."""
    text = str(exc).lower()
    return "does not support this protocol" in text or "unsupported protocol" in text


def _alias_map_for_request(endpoint: str | None, request: ModelRequest) -> dict[str, str] | None:
    """Alias->real tool-name map for vendors with strict name patterns.

    Activated whenever any requested tool name violates the official
    function-name contract (letters, digits, underscore, hyphen only —
    both OpenAI and Anthropic reject dotted names, F3), regardless of the
    endpoint host. Conforming names keep their exact spelling; the map is
    reversible and collision-safe. The router applies the same map back on
    the way in.
    """
    if not request.tools or all(WIRE_TOOL_NAME_RE.fullmatch(t.name) for t in request.tools):
        return None
    real_by_alias: dict[str, str] = {}
    for tool in sorted(request.tools, key=lambda t: t.name):
        alias = tool.name if WIRE_TOOL_NAME_RE.fullmatch(tool.name) else _wire_alias(tool.name)
        suffix = 2
        while alias in real_by_alias and real_by_alias[alias] != tool.name:
            # Deterministic collision suffix; the budgeted alias keeps the
            # suffixed name inside the wire pattern even at the 64-char bound
            # (review P1: long names were aliased but never shortened).
            alias = f"{_wire_alias(tool.name, reserve=suffix + 2)}__{suffix}"
            suffix += 1
        real_by_alias[alias] = tool.name
    return real_by_alias


def _wire_alias(name: str, *, reserve: int = 0) -> str:
    """Sanitized alias within the official 64-character contract.

    Collision suffixes like ``__12`` can exceed the pattern on their own,
    so `reserve` withholds that many characters from the sanitized base
    before appending them.
    """
    return sanitize_tool_name(name)[: max(0, 64 - reserve)]


def _vision_constraints(provider: ProviderRecord, model) -> dict[str, Any]:
    """Image limits for one call: what the endpoint announced, then the saved settings."""
    discovered = (model.settings or {}).get("discovered_capabilities") or {}
    announced = (
        {"max_images": discovered["max_images"]}
        if type(discovered.get("max_images")) is int and discovered["max_images"] > 0
        else {}
    )
    return {
        **announced,
        **(provider.settings or {}).get("vision_limits", {}),
        **(model.settings or {}).get("vision_limits", {}),
    }


def _merge_capabilities(
    base: ProviderCapabilities, override: dict[str, Any] | None
) -> ProviderCapabilities:
    """Per-model capability matrix (§6.1): record overrides adapter defaults.

    Unknown keys are ignored; mistyped values fall back to the adapter
    value instead of crashing capability resolution.
    """
    if not override:
        return base
    fields = {
        "streaming": bool,
        "tool_calls": bool,
        "structured_output": bool,
        "max_context_tokens": int,
        "reasoning_effort": bool,
        "vision": bool,
    }
    changes: dict[str, Any] = {}
    for key, kind in fields.items():
        if key not in override:
            continue
        value = override[key]
        if value is None or isinstance(value, kind):
            changes[key] = value
    return replace(base, **changes) if changes else base


def _self_hosted(provider: ProviderRecord) -> bool:
    """Not a known cloud API: a local endpoint or any custom one.

    A custom endpoint is often a model the owner serves themselves behind a
    domain or a tunnel, as slow to start answering as one on localhost.
    """
    from rinari.providers.adapters.http import is_local_endpoint
    from rinari.providers.catalog import product_for

    if is_local_endpoint(provider.endpoint):
        return True
    try:
        return product_for(provider) == "custom"
    except Exception:
        return False


def _stream_read_timeout_s(
    provider_settings: dict[str, Any], model_settings: dict[str, Any]
) -> float:
    """Resolve a bounded per-provider/model stream inactivity timeout.

    Model settings override provider settings. An installation environment
    fallback is available for deployments that cannot edit persisted records;
    the ordinary default remains 30 seconds.
    """
    raw: Any = None
    source = "default"
    for label, settings in (("provider", provider_settings), ("model", model_settings)):
        if isinstance(settings, dict) and "stream_read_timeout_s" in settings:
            raw = settings.get("stream_read_timeout_s")
            source = f"{label}.stream_read_timeout_s"
    if raw is None:
        raw = os.environ.get("RINARI_MODEL_STREAM_READ_TIMEOUT_SECONDS")
        if raw is not None:
            source = "RINARI_MODEL_STREAM_READ_TIMEOUT_SECONDS"
    if raw is None:
        return DEFAULT_MODEL_STREAM_READ_TIMEOUT_S
    if isinstance(raw, bool):
        raise InvalidUsageError(
            f"{source} must be a number between "
            f"{MIN_MODEL_STREAM_READ_TIMEOUT_S:g} and "
            f"{MAX_MODEL_STREAM_READ_TIMEOUT_S:g} seconds"
        )
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise InvalidUsageError(
            f"{source} must be a number between "
            f"{MIN_MODEL_STREAM_READ_TIMEOUT_S:g} and "
            f"{MAX_MODEL_STREAM_READ_TIMEOUT_S:g} seconds"
        ) from exc
    in_bounds = MIN_MODEL_STREAM_READ_TIMEOUT_S <= value <= MAX_MODEL_STREAM_READ_TIMEOUT_S
    if not math.isfinite(value) or not in_bounds:
        raise InvalidUsageError(
            f"{source} must be a number between "
            f"{MIN_MODEL_STREAM_READ_TIMEOUT_S:g} and "
            f"{MAX_MODEL_STREAM_READ_TIMEOUT_S:g} seconds"
        )
    return value


def _unalias_response(
    response: ModelResponse, real_by_alias: dict[str, str] | None
) -> ModelResponse:
    """Restore registry tool names on model-requested calls.

    Unknown names pass through; execution then fails with the usual
    not-found error instead of a silent mismatch.
    """
    if not real_by_alias or not response.tool_calls:
        return response
    return replace(
        response,
        tool_calls=tuple(
            replace(tc, name=real_by_alias.get(tc.name, tc.name)) for tc in response.tool_calls
        ),
    )


_REASONING_REJECTIONS = (
    "not allowed",
    "not support",
    "unsupported",
    "not permitted",
    "unknown parameter",
    "unrecognized",
)


def rejects_reasoning_control(exc: Exception) -> bool:
    """A 400/422 that names the reasoning control as what was refused.

    Aggregators (OpenCode Go/Zen, OpenRouter) route one model to several
    upstreams; some accept `reasoning_effort` and some refuse it, so the same
    model can succeed thirteen calls in a row and fail the fourteenth. Only a
    refusal that names reasoning qualifies: any other 400 is a real error.
    """
    text = str(exc).lower()
    status = (getattr(exc, "details", None) or {}).get("http_status")
    refused = status in (400, 422) or re.search(r"http (400|422)\b", text)
    if not refused or "reasoning" not in text:
        return False
    return any(marker in text for marker in _REASONING_REJECTIONS)


def without_rejected_reasoning(request: ModelRequest, call, *, output_started=lambda: False):
    """`call(request)`, repeated once without the reasoning control when the
    endpoint refused that control before producing anything. The next call
    asks for the chosen level again: the refusal belongs to one upstream."""
    try:
        return call(request)
    except ProviderModelError as exc:
        if (
            not request.reasoning_effort
            or exc.details.get("partial")
            or output_started()
            or not rejects_reasoning_control(exc)
        ):
            raise
        if request.usage_observer is not None:
            request.usage_observer(
                "provider.reasoning.dropped",
                {
                    "model": request.model,
                    "effort": request.reasoning_effort,
                    "reason": str(exc)[:300],
                },
            )
        return call(replace(request, reasoning_effort=None))


# Below this, a smaller answer is not worth a second call.
MIN_AFFORDABLE_TOKENS = 1024


def within_affordable_tokens(request: ModelRequest, call, *, output_started=lambda: False):
    """`call(request)`, repeated once with a lower max_tokens when the
    provider said the balance only covers N output tokens (OpenRouter's 402
    «can only afford N», plan 0.4.0 #3). Without max_tokens the provider
    reserves the model's whole output to check the balance; 90 % of N fits.
    """
    try:
        return call(request)
    except ProviderModelError as exc:
        affordable = exc.details.get("affordable_output_tokens")
        current = request.max_tokens
        if (
            not isinstance(affordable, int)
            or affordable < MIN_AFFORDABLE_TOKENS
            or (current is not None and affordable >= current)
            or exc.details.get("partial")
            or output_started()
        ):
            raise
        reduced = int(affordable * 0.9)
        if request.usage_observer is not None:
            request.usage_observer(
                "provider.max_tokens.reduced",
                {"model": request.model, "max_tokens": reduced, "affordable": affordable},
            )
        return call(replace(request, max_tokens=reduced))


def scheduled(method):
    from functools import wraps

    @wraps(method)
    def wrapped(self, provider, model_id, request, *args, **kwargs):
        from rinari.models.execution import EXTERNAL_RUNTIME_CONCURRENCY, destination_slot

        home = getattr(getattr(self._providers, "_ctx", None), "home", None)
        check = request.cancellation.throw_if_cancelled if request.cancellation else lambda: None
        default = (
            EXTERNAL_RUNTIME_CONCURRENCY
            if getattr(provider, "auth_method", None) == "external-cli"
            else None
        )
        with destination_slot(home, provider.id, check, default):
            if request.on_dispatched:
                request.on_dispatched()
            return method(self, provider, model_id, request, *args, **kwargs)

    return wrapped


#: The most a request reserves for the answer when nothing set a limit (G-1).
OUTPUT_CEILING = 32_000


class ModelRouter:
    def __init__(
        self,
        providers: ProviderService,
        models: ModelService,
        http_client: httpx.Client | None = None,
        *,
        check: str | None = "call",
    ) -> None:
        self._providers = providers
        self._models = models
        self._client = http_client
        #: How a call made here is kept with its model. None: whoever asks for it
        #: keeps what came of it, as a test does.
        self._check = check

    def adapter(self, provider: ProviderRecord):
        return adapter_for(provider, self._client)

    # Normalized capability matrix keys (docs/desktop 03-B). Engine-wide
    # contract: tools/streaming/structured_output/reasoning mirror the
    # merged ProviderCapabilities; vision is None until an adapter can
    # determine it (unknown, never an invented False); max_context_window
    # is None when no source states it.
    MATRIX_KEYS = (
        "tools",
        "streaming",
        "structured_output",
        "reasoning",
        "vision",
        "max_context_window",
    )

    def capability_matrix(self, provider: ProviderRecord, model_id: str) -> dict[str, Any]:
        """Normalized map + derived routing signals for one model."""
        merged = self.capabilities(provider, model_id)
        matrix = {
            "tools": merged.tool_calls,
            "streaming": merged.streaming,
            "structured_output": merged.structured_output,
            "reasoning": merged.reasoning_effort,
            "vision": merged.vision,
            "max_context_window": merged.max_context_tokens,
        }
        model = self._models.resolve(model_id)
        metadata = effective_metadata(provider, model)
        levels = metadata.get("reasoning_levels") or self.reasoning_levels(model)
        if levels is not None:
            matrix["reasoning_levels"] = levels
        return {
            "capabilities": matrix,
            "supports_tools": bool(matrix["tools"]),
            "unknown": sorted(key for key, value in matrix.items() if value is None),
            "metadata": metadata,
            "provenance": {
                "catalog_source": metadata.get("source"),
                "catalog_updated_at": metadata.get("updated_at"),
                "explicit_overrides": sorted((model.capabilities or {}).keys()),
                "endpoint_metadata": bool((model.settings or {}).get("discovered_capabilities")),
            },
        }

    def capabilities(
        self, provider: ProviderRecord, model_id: str | None = None
    ) -> ProviderCapabilities:
        base = self.adapter(provider).capabilities()
        if model_id is None:
            return base
        try:
            model = self._models.resolve(model_id)
        except Exception:
            return base
        if model.provider_id != provider.id:
            return base
        # A provider served by an external runtime routes itself: its adapter
        # is the transport, so the "unknown wire transport" guard below does
        # not apply. Flattening it here told the desktop that a model with no
        # HTTP transport also had no streaming and no configurable reasoning,
        # which greyed out the whole effort selector.
        if provider.auth_method != "external-cli" and _resolve_transport(provider, model) not in (
            "chat",
            "responses",
            "anthropic",
            "google",
        ):
            return replace(
                base,
                streaming=False,
                tool_calls=False,
                structured_output=False,
                reasoning_effort=False,
                vision=False,
            )
        if provider.auth_method == "external-cli":
            return _merge_capabilities(base, effective_metadata(provider, model))
        if _resolve_transport(provider, model) == "anthropic":
            from rinari.providers.adapters.anthropic import AnthropicAdapter

            base = AnthropicAdapter().capabilities()
        return _merge_capabilities(base, effective_metadata(provider, model))

    def refresh_models(self, provider: ProviderRecord):
        """Read what the provider offers and bring its saved models up to date.
        None when it is already being read: whoever asks does not wait."""
        return self._models.catalog.refresh(provider.id, wait=False)

    @staticmethod
    def reasoning_levels(model):
        metadata = model.capabilities or {}
        levels = metadata.get("reasoning_levels")
        if levels is None and isinstance(metadata.get("reasoning"), dict):
            levels = metadata["reasoning"].get("supported_efforts")
        return levels if isinstance(levels, list) else None

    def _validate_reasoning(self, provider, model, request):
        """The request with a reasoning effort this model can take, or none.

        An effort the model does not accept used to end the turn before any
        call. It is a preference, not the task: the call goes without it (the
        model reasons at its default) and `provider.reasoning.dropped` says
        so. Capabilities are often unknown or stale for custom and local
        models, so this must never be fatal.
        """
        effort = request.reasoning_effort
        if effort is None:
            return request
        levels = effective_metadata(provider, model).get(
            "reasoning_levels"
        ) or self.reasoning_levels(model)
        if not self.capabilities(provider, model.id).reasoning_effort:
            reason = "This model does not support configurable reasoning."
        elif levels is not None and effort not in levels:
            reason = (
                f"Reasoning level {effort!r} is not supported by model {model.alias!r} "
                f"(supported: {', '.join(map(str, levels))})."
            )
        else:
            return request
        if request.usage_observer is not None:
            with contextlib.suppress(Exception):
                request.usage_observer(
                    "provider.reasoning.dropped",
                    {"model": request.model, "effort": effort, "reason": reason},
                )
        return replace(request, reasoning_effort=None)

    def _resolve_model(self, provider: ProviderRecord, model_id: str | None):
        if model_id is None:
            raise InvalidUsageError(
                "No model selected for this provider",
                hint="Add one first: `rinari models add --provider <alias> <model>`.",
            )
        model = self._models.resolve(model_id)
        # A turned-off provider gets no call at all (plan 0.4.0 #97).
        self._providers.ensure_enabled(provider, model.alias)
        if model.provider_id != provider.id:
            owner = self._providers.get(model.provider_id).alias
            raise InvalidUsageError(
                f"Model {model.alias!r} belongs to provider {owner!r}, not {provider.alias!r}",
                hint="Select the matching provider or a model of this provider.",
            )
        return model

    def generation_request(self, provider, model, request):
        from rinari.models.execution import policy

        home = getattr(getattr(self._providers, "_ctx", None), "home", None)
        config = policy(home)
        generation = {
            **(provider.settings or {}).get("generation", {}),
            **(model.settings or {}).get("generation", {}),
        }
        limit = config.get("models", {}).get(model.id, generation.get("max_tokens"))
        if limit is None:
            limit = self.adapter(provider).default_max_tokens
            # G-1: a provider that needs a limit got 8192 even for a model that
            # writes far more, and adaptive thinking spends it first. What the
            # catalog says the model can write, up to a ceiling that leaves the
            # window for the conversation.
            known = effective_metadata(provider, model).get("max_output_tokens")
            if limit is not None and type(known) is int and known > limit:
                limit = min(known, OUTPUT_CEILING)
        return replace(
            request,
            model=model.provider_model_id,
            max_tokens=request.max_tokens if request.max_tokens is not None else limit,
            temperature=request.temperature
            if request.temperature is not None
            else generation.get("temperature"),
            reasoning_effort=request.reasoning_effort
            if request.reasoning_effort is not None
            else generation.get("reasoning_effort"),
            reasoning_dialect=effective_metadata(provider, model).get("reasoning_dialect"),
            messages=tuple(
                replace(
                    m,
                    continuation=m.continuation
                    if m.continuation
                    and m.continuation.get("destination")
                    == self._destination(provider, model.provider_model_id)
                    else None,
                )
                for m in request.messages
            ),
        )

    @staticmethod
    def _destination(provider, model):
        return [provider.id, provider.endpoint, model]

    def _scope_response(self, response, provider, model):
        response = replace(
            response,
            provider_state={
                **(response.provider_state or {}),
                "provider_id": provider.id,
            },
        )
        if response.continuation:
            return replace(
                response,
                continuation={
                    **response.continuation,
                    "destination": self._destination(provider, model),
                },
            )
        return response

    def _transport_adapter(self, provider, transport):
        # An external runtime is its own transport: the adapter owns the
        # process and there is no wire API to pick. The guard below is about
        # HTTP transports Rinari cannot speak, and must not swallow this one.
        if provider.auth_method == "external-cli":
            # Turning the setting off stops saved providers too, not just
            # new ones: off means no `claude` process is started.
            enabled = getattr(self._providers, "external_runtimes_enabled", None)
            if enabled is not None and not enabled():
                raise ProviderError(
                    "Claude Subscription is turned off.",
                    code=ProviderErrorCode.AUTH,
                    hint="Turn it on in Settings > Providers (experimental).",
                )
            return self.adapter(provider), transport
        if transport == "anthropic":
            from rinari.providers.adapters.anthropic import AnthropicAdapter

            adapter = self.adapter(provider)
            if hasattr(adapter, "_anthropic_adapter"):
                return adapter._anthropic_adapter(), "chat"
            return AnthropicAdapter(client=self._client), "chat"
        if transport == "google":
            from rinari.providers.adapters.google_native import GoogleNativeAdapter

            return GoogleNativeAdapter(client=self._client), "chat"
        if transport not in ("chat", "responses"):
            raise InvalidUsageError(
                "This model requires a transport not yet implemented by Rinari."
            )
        return self.adapter(provider), transport

    def _learning_protocol(
        self, provider, model, request, transport, call, *, output_started=lambda: False
    ):
        """`call(transport)`; when the endpoint refuses that protocol for this
        model, find the one it serves with a minimal call, keep it on the model
        and call again (plan 0.4.0 #94). An explicit per-model protocol is the
        owner's choice and is never changed."""
        try:
            return call(transport)
        except ProviderModelError as exc:
            if (
                not refuses_protocol(exc)
                or output_started()
                or (model.settings or {}).get("transport")
            ):
                raise
            learned = self._learn_transport(provider, model, request, transport)
            if learned is None:
                raise
            return call(learned)

    def _learn_transport(self, provider, model, request, current):
        from rinari.models.types import ChatMessage, ModelRequest

        probe = ModelRequest(
            model=request.model,
            messages=(ChatMessage.user("Reply with OK."),),
            max_tokens=32,
            session_id=request.session_id,
            allowance=request.allowance,
        )
        for candidate in LEARNABLE_TRANSPORTS:
            if candidate == current:
                continue
            try:
                adapter, wire = self._transport_adapter(provider, candidate)
                self._authenticated_call(
                    provider,
                    lambda secret, adapter=adapter, wire=wire, candidate=candidate: call_on_route(
                        provider.endpoint,
                        candidate,
                        lambda endpoint: self._asking(
                            provider,
                            probe,
                            candidate,
                            lambda: adapter.invoke(probe, secret, endpoint, transport=wire),
                        ),
                    ),
                )
            except Exception as exc:
                if getattr(exc, "retry_after", None):
                    # It asked for a wait: the search goes on after it.
                    raise
                continue
            ctx = getattr(self._models, "_ctx", None)
            if ctx is not None:
                with contextlib.suppress(Exception), ctx.db.transaction():
                    # Read again: writing back the model from before the probes
                    # undid whatever was saved while they ran.
                    saved = ctx.model_repo.get(model.id)
                    if saved is not None and not (saved.settings or {}).get("transport"):
                        settings = {**(saved.settings or {}), "transport": candidate}
                        ctx.model_repo.update(replace(saved, settings=settings))
            if request.usage_observer is not None:
                with contextlib.suppress(Exception):
                    request.usage_observer(
                        "provider.protocol.learned",
                        {"model": model.provider_model_id, "transport": candidate},
                    )
            return candidate
        return None

    def _asking(
        self, provider, request, transport: str, call: Callable[[], ModelResponse]
    ) -> ModelResponse:
        """`call()`, one real request: the only place where they are counted, and
        where a wait that the provider asked for is kept and respected.

        It is kept for the model and not for the whole account: most providers
        limit each model apart, and the fallback may be another one of the same
        account. One that shares the limit finds out with its own first call.
        `held` in the details says that a call was not made for that. It is for
        whoever retries, who waits or, when it cannot, insists.
        """
        catalog = getattr(self._models, "catalog", None)
        key = (
            str(getattr(getattr(self._providers, "_ctx", None), "home", "")),
            provider.id,
            # Another key, address or sign-in is another account.
            catalog.generation(provider.id) if catalog is not None else None,
            request.model,
        )
        allowance = request.allowance
        held = None if allowance.insists else HOLDS.refusal(key, request.model)
        if held is not None:
            self._say_when(held)
            raise held
        if not allowance.take():
            raise allowance.failure
        allowance.failure = None
        try:
            response = call()
        except (ProviderModelError, NetworkError) as exc:
            allowance.failure = exc
            exc.details.setdefault("transport", transport)
            if getattr(exc, "retry_after", None):
                if exc.retryable:
                    if allowance.insists:
                        # Its newest word, longer or shorter than the one before.
                        HOLDS.over(key)
                    HOLDS.learn(key, exc)
                self._say_when(exc)
            raise
        if allowance.insists:
            HOLDS.over(key)
        return response

    def _say_when(self, failure: ProviderError) -> None:
        """When the provider may be asked again, for whoever shows the failure."""
        ctx = getattr(self._providers, "_ctx", None)
        now = ctx.clock.now() if ctx is not None else time.time()
        at = iso_utc(math.ceil(now + (failure.retry_after or 0.0)))
        failure.details["retry_at"] = at
        failure.hint = failure.hint or f"The provider asked not to be asked again before {at}."

    def _authenticated_call(self, provider, call, *, output_started=lambda: False):
        from rinari.shared.errors import NetworkError, ProviderModelError

        secret = self._providers.secret_for_call(provider)
        try:
            return call(secret)
        except NetworkError as exc:
            # A cut stream or a timeout names its provider too.
            if isinstance(getattr(exc, "details", None), dict):
                exc.details.setdefault("provider_id", provider.id)
                exc.details.setdefault("provider_alias", provider.alias)
            raise
        except ProviderModelError as exc:
            # Which configured provider failed, recorded when it fails: a
            # notice read later must not point at whatever is selected then.
            if isinstance(getattr(exc, "details", None), dict):
                exc.details.setdefault("provider_id", provider.id)
                exc.details.setdefault("provider_alias", provider.alias)
            if not isinstance(exc, ProviderError):
                raise
            if exc.error_code in (ProviderErrorCode.RATE_LIMIT, ProviderErrorCode.QUOTA_EXHAUSTED):
                import contextlib
                import time

                from rinari.shared.clock import now_iso

                with contextlib.suppress(Exception):
                    self._providers._ctx.config_repo.set_json(
                        f"provider.usage.invalidated.{provider.id}",
                        time.time(),
                        updated_at=now_iso(self._providers._ctx.clock),
                    )
            if (
                provider.auth_method != "oauth"
                or exc.error_code != ProviderErrorCode.AUTH
                or exc.details.get("partial")
                or output_started()
            ):
                raise
            from rinari.providers.auth import token_for

            renewed = token_for(self._providers, provider, rejected_token=secret)
            if renewed == secret:
                raise
            # Only an authentication rejection before output is safe to retry.
            return call(renewed)

    def _keeping(self, model, call: Callable[[], ModelResponse]) -> ModelResponse:
        """`call()`, and how it went kept with its model: that it answered says
        more of it than being in a list. Only what came back from the provider
        counts, by its kind and never its text."""
        if self._check is None:
            return call()
        catalog = self._models.catalog
        generation = catalog.generation(model.provider_id)
        try:
            response = call()
        except (ProviderModelError, NetworkError) as exc:
            if exc.details.get("held"):
                # It was not asked: nothing was learned of it.
                raise
            catalog.note_check(
                model.id,
                generation,
                kind=self._check,
                error=failure_kind(exc),
                gone=bool(getattr(exc, "details", {}).get("model_missing")),
            )
            raise
        error = None if answered(response) else "EMPTY_RESPONSE"
        catalog.note_check(model.id, generation, kind=self._check, error=error)
        return response

    @scheduled
    def invoke(
        self,
        provider: ProviderRecord,
        model_id: str | None,
        request: ModelRequest,
    ) -> ModelResponse:
        model = self._resolve_model(provider, model_id)
        request = self.generation_request(provider, model, request)
        request = replace(request, allowance=request.allowance or Allowance())
        request = self._validate_reasoning(provider, model, request)
        from rinari.models.visual_context import prepare_visual_payload

        request = prepare_visual_payload(request, _vision_constraints(provider, model))
        real_by_alias = _alias_map_for_request(provider.endpoint, request)
        transport = _resolve_transport(provider, model)
        from rinari.models.usage_tracking import observe_call

        def call(_):
            return _unalias_response(
                without_rejected_reasoning(
                    request,
                    lambda attempt: within_affordable_tokens(
                        attempt,
                        lambda current: self._learning_protocol(
                            provider,
                            model,
                            current,
                            transport,
                            lambda chosen: self._adapter_invoke(
                                provider, current, chosen, real_by_alias
                            ),
                        ),
                    ),
                ),
                real_by_alias,
            )

        return self._keeping(model, lambda: observe_call(request, call))

    @scheduled
    def invoke_stream(
        self,
        provider: ProviderRecord,
        model_id: str | None,
        request: ModelRequest,
        on_delta: Callable[[str], None],
    ) -> ModelResponse:
        model = self._resolve_model(provider, model_id)
        request = self.generation_request(provider, model, request)
        from rinari.models.execution import policy
        from rinari.providers.adapters.http import (
            SELF_HOSTED_STREAM_DEFAULTS,
            validate_stream_timeouts,
        )

        config = policy(getattr(getattr(self._providers, "_ctx", None), "home", None))
        limits = {
            # Self-hosted models read long prompts slowly; anything configured wins.
            **(SELF_HOSTED_STREAM_DEFAULTS if _self_hosted(provider) else {}),
            **config.get("timeouts", {}),
            **config.get("provider_timeouts", {}).get(provider.id, {}),
            **(provider.settings or {}).get("stream_timeouts", {}),
            **(model.settings or {}).get("stream_timeouts", {}),
        }
        legacy = any(
            "stream_read_timeout_s" in (s or {}) for s in (provider.settings, model.settings)
        ) or os.environ.get("RINARI_MODEL_STREAM_READ_TIMEOUT_SECONDS")
        if legacy:
            read = _stream_read_timeout_s(provider.settings, model.settings)
            limits.setdefault("first_byte", read)
            limits.setdefault("idle", read)
        limits = validate_stream_timeouts({**limits, **(request.stream_timeouts or {})})
        request = replace(
            request,
            stream_timeouts=limits,
            stream_read_timeout_s=limits["idle"],
            allowance=request.allowance or Allowance(),
        )
        request = self._validate_reasoning(provider, model, request)
        from rinari.models.visual_context import prepare_visual_payload

        request = prepare_visual_payload(request, _vision_constraints(provider, model))
        real_by_alias = _alias_map_for_request(provider.endpoint, request)
        if real_by_alias and request.tool_call_ready is not None:
            # The wire may carry aliases; the runtime hears registry names.
            heard = request.tool_call_ready
            request = replace(
                request,
                tool_call_ready=lambda call: heard(
                    replace(call, name=real_by_alias.get(call.name, call.name))
                ),
            )
        transport = _resolve_transport(provider, model)
        original_transport = transport
        adapter, transport = self._transport_adapter(provider, transport)
        emitted = False
        from rinari.models.usage_tracking import observe_call

        def invoke(on_visible):
            def deliver(delta):
                nonlocal emitted
                emitted = True
                if on_visible is not None:
                    on_visible(delta)

            def stream_by(current, chosen):
                stream_adapter, wire = (
                    (adapter, transport)
                    if chosen == original_transport
                    else self._transport_adapter(provider, chosen)
                )
                return self._authenticated_call(
                    provider,
                    lambda secret: call_on_route(
                        provider.endpoint,
                        chosen,
                        lambda endpoint: self._asking(
                            provider,
                            current,
                            chosen,
                            lambda: stream_adapter.invoke_stream(
                                current,
                                secret,
                                endpoint,
                                deliver,
                                transport=wire,
                                tool_aliases=real_by_alias,
                            ),
                        ),
                    ),
                    output_started=lambda: emitted,
                )

            def attempt(current):
                return self._learning_protocol(
                    provider,
                    model,
                    current,
                    original_transport,
                    lambda chosen: stream_by(current, chosen),
                    output_started=lambda: emitted,
                )

            return without_rejected_reasoning(
                request,
                lambda current: within_affordable_tokens(
                    current, attempt, output_started=lambda: emitted
                ),
                output_started=lambda: emitted,
            )

        response = self._keeping(model, lambda: observe_call(request, invoke, on_delta))
        return self._scope_response(
            _unalias_response(response, real_by_alias), provider, request.model
        )

    def _adapter_invoke(
        self,
        provider: ProviderRecord,
        request: ModelRequest,
        transport: str = "chat",
        tool_aliases: dict[str, str] | None = None,
    ) -> ModelResponse:
        route = transport
        adapter, transport = self._transport_adapter(provider, transport)
        # §6.4: transient model-call failures retry with backoff. Streaming
        # deliberately does NOT retry: partial deltas already delivered make
        # the response ambiguous.
        response = self._authenticated_call(
            provider,
            lambda secret: invoke_with_retry(
                lambda: call_on_route(
                    provider.endpoint,
                    route,
                    lambda endpoint: self._asking(
                        provider,
                        request,
                        route,
                        lambda: adapter.invoke(
                            request,
                            secret,
                            endpoint,
                            transport=transport,
                            tool_aliases=tool_aliases,
                        ),
                    ),
                ),
                attempts=1 if any(message.images for message in request.messages) else 3,
                allowance=request.allowance,
                cancellation=request.cancellation,
            ),
        )
        return self._scope_response(response, provider, request.model)
