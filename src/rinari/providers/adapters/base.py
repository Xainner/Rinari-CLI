"""Provider adapter contract (docs/commands.md section 73, harness.md 81).

Adapters normalize a provider family into a common surface: auth
capabilities, credential validation, model discovery, health checks, and
model invocation (phase 2 Model Runtime).

Adapters accept an injectable `httpx.Client` so tests can use
`httpx.MockTransport`; no adapter opens real network connections in tests.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from rinari.models.types import ModelRequest, ModelResponse, ProviderCapabilities
from rinari.shared.errors import ProviderModelError

#: How much of the account's list one answer covers. Only a complete one can
#: say that a model is gone: a partial one adds and updates, and an estimated
#: one is names somebody documented, not something the provider said.
COMPLETE = "complete"
PARTIAL = "partial"
ESTIMATED = "estimated"


class UnreadableModelList(ProviderModelError):
    """The provider answered, but not with a list of models."""

    error_code = "NO_LIST"


@dataclass(frozen=True, slots=True)
class AuthStatus:
    connected: bool
    detail: str = ""


@dataclass(frozen=True, slots=True)
class DiscoveredModel:
    provider_model_id: str
    capabilities: dict[str, Any] | None = None
    availability: str = "available"


@dataclass(frozen=True, slots=True)
class ModelListing:
    """The models one query named, and how much of the account's list they are."""

    models: tuple[DiscoveredModel, ...] = ()
    coverage: str = COMPLETE
    #: Why it is not the whole list, in plain words.
    detail: str = ""

    @property
    def origin(self) -> str:
        """Where these names come from, kept with every model saved from them."""
        return "estimated" if self.coverage == ESTIMATED else "discovered"


@dataclass(frozen=True, slots=True)
class ProviderHealth:
    connected: bool
    detail: str = ""
    models_discovered: int = 0
    models: list[DiscoveredModel] = field(default_factory=list)


class ProviderAdapter:
    """One adapter per provider family. Subclasses override capabilities."""

    type: str = "abstract"
    tool_image_transport: str = "user-observation"  # Wire capability, separate from model vision.

    default_max_tokens = None

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client

    def client(self) -> httpx.Client:
        if self._client is None:
            from rinari.net import client as net_client

            # Only without the services' shared client: the default home.
            self._client = net_client(None, timeout=10.0)
        return self._client

    def auth_methods(self) -> tuple[str, ...]:
        raise NotImplementedError

    def login(self) -> AuthStatus:
        """Interactive login flow (OAuth device flow and friends).

        Adapters without a built-in interactive flow leave this as the
        default; the Provider Service translates that into a guidance
        error pointing at the API-key flows.
        """
        raise NotImplementedError

    def base_url(self, endpoint: str | None, settings: dict[str, Any] | None = None) -> str:
        return endpoint or ""

    def validate_credential(self, secret: str | None, endpoint: str | None = None) -> AuthStatus:
        raise NotImplementedError

    def listing(self, secret: str | None, endpoint: str | None = None) -> ModelListing:
        """The models this account may use, and whether that is all of them.

        Raises when the provider did not answer with a list: an unreadable
        answer is never an empty one."""
        raise NotImplementedError

    def list_models(self, secret: str | None, endpoint: str | None = None) -> list[DiscoveredModel]:
        return list(self.listing(secret, endpoint).models)

    def health(self, secret: str | None, endpoint: str | None = None) -> ProviderHealth:
        from rinari.providers.errors import ProviderError

        try:
            listing = self.listing(secret, endpoint)
        except UnreadableModelList as exc:
            # It answered and took the credential. Only its list is missing.
            return ProviderHealth(connected=True, detail=str(exc))
        except ProviderError as exc:
            return ProviderHealth(connected=False, detail=str(exc))
        incomplete = f" (not its whole list: {listing.detail})" if listing.detail else ""
        return ProviderHealth(
            connected=True,
            detail=f"{len(listing.models)} model(s) discovered{incomplete}",
            models_discovered=len(listing.models),
            models=list(listing.models),
        )

    # -- model invocation (phase 2) ---------------------------------------

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities()

    def request_headers(self, secret, request):
        return self._headers(secret)

    def invoke(
        self,
        request: ModelRequest,
        secret: str | None,
        endpoint: str | None = None,
        *,
        transport: str = "chat",
        tool_aliases: dict[str, str] | None = None,
    ) -> ModelResponse:
        """Run one model call.

        transport selects the wire API ("chat" or "responses");
        tool_aliases maps wire tool names back to registry names for
        history rendering (None = no aliasing active).
        """
        raise NotImplementedError

    def invoke_stream(
        self,
        request: ModelRequest,
        secret: str | None,
        endpoint: str | None,
        on_delta: Callable[[str], None],
        *,
        transport: str = "chat",
        tool_aliases: dict[str, str] | None = None,
    ) -> ModelResponse:
        raise NotImplementedError
