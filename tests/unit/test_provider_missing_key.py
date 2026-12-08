"""An API-key provider with no key here never reaches the provider without it.

A provider that arrives from the library has no key until it is copied or
typed (E7c). Testing it, listing its models or calling one used to send the
request anyway and show the provider's bare 401 ("x-api-key header is
required"); now it stops first and says the key is missing here.
"""

from __future__ import annotations

import httpx
import pytest

from rinari.application.model_service import ModelService
from rinari.application.provider_service import (
    MISSING_KEY,
    AddProviderInput,
    ProviderService,
)
from rinari.models.router import ModelRouter
from rinari.models.types import ChatMessage, ModelRequest
from rinari.providers.errors import ProviderError, ProviderErrorCode


@pytest.fixture
def calls() -> list[httpx.Request]:
    return []


@pytest.fixture
def client(calls) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(
            lambda request: calls.append(request) or httpx.Response(401, json={})
        )
    )


@pytest.fixture
def providers(app_ctx, client) -> ProviderService:
    return ProviderService(app_ctx, http_client=client)


@pytest.fixture
def models(app_ctx, providers, client) -> ModelService:
    return ModelService(app_ctx, providers, http_client=client)


def _without_key(app_ctx, providers: ProviderService, alias: str = "anthropic"):
    """The record as the library leaves it: the definition, not the key."""
    record = providers.add(
        AddProviderInput(alias=alias, provider_type="anthropic", secret="dummy-not-real")
    )
    app_ctx.provider_repo.delete_credential(record.id)
    return providers.get(record.id)


def test_only_an_api_key_provider_without_its_key_is_missing_it(app_ctx, providers) -> None:
    keyless = _without_key(app_ctx, providers)
    with_key = providers.add(
        AddProviderInput(alias="other", provider_type="anthropic", secret="dummy-not-real")
    )
    no_auth = providers.add(
        AddProviderInput(
            alias="local",
            provider_type="custom",
            auth_method="none",
            endpoint="http://127.0.0.1:11434/v1",
        )
    )
    assert providers.missing_key(keyless) is True
    assert providers.missing_key(with_key) is False
    assert providers.missing_key(no_auth) is False


def test_the_test_says_the_key_is_missing_here_without_calling(app_ctx, providers, calls) -> None:
    record = _without_key(app_ctx, providers)
    health = providers.test(record.alias)
    assert health.connected is False
    assert health.detail == "anthropic has no API key in this environment"
    assert calls == []
    assert providers.get(record.id).status_connected is False


def test_discovery_and_refresh_stop_before_the_request(app_ctx, providers, models, calls) -> None:
    record = _without_key(app_ctx, providers)
    models.add(record.alias, "claude-opus", "opus")
    with pytest.raises(ProviderError) as excinfo:
        models.available(record.alias)
    assert excinfo.value.error_code is ProviderErrorCode.AUTH
    assert excinfo.value.details["credential"] == MISSING_KEY
    results = models.refresh()
    assert "no API key in this environment" in (results[record.alias].error or "")
    assert calls == []


def test_a_model_call_names_the_provider_and_where_the_key_is(
    app_ctx, providers, models, client, calls
) -> None:
    record = _without_key(app_ctx, providers)
    model = models.add(record.alias, "claude-opus", "opus")
    router = ModelRouter(providers, models, http_client=client)
    request = ModelRequest(model="claude-opus", messages=(ChatMessage.user("hola"),))
    with pytest.raises(ProviderError) as excinfo:
        router.invoke(providers.get(record.id), model.id, request)
    error = excinfo.value
    assert error.error_code is ProviderErrorCode.AUTH
    assert error.retryable is False
    assert error.details["credential"] == MISSING_KEY
    assert error.details["provider_id"] == record.id
    assert error.details["provider_alias"] == "anthropic"
    assert "Your library" in (error.hint or "")
    assert calls == []


def test_with_its_key_the_request_carries_it(app_ctx, providers, calls) -> None:
    record = _without_key(app_ctx, providers)
    providers.set_auth(record.alias, secret="sk-ant-dummy-not-real")
    providers.test(record.alias)
    assert len(calls) == 1
    assert calls[0].headers["x-api-key"] == "sk-ant-dummy-not-real"
