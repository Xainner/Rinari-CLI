"""Provider limits and failures say what really happened (Mejoras 2026-10-04).

A quota or credits failure is not a short rate limit, the provider's own
code decides before the HTTP status, stream errors use the same taxonomy, and
every error carries what the desktop needs to explain it and link to the
provider that failed: status, provider code, retry wait and provider id.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from rinari.providers.errors import (
    ProviderErrorCode,
    classify_http_error,
    classify_stream_error,
    invoke_with_retry,
)


def _resp(status: int, body=None, headers=None) -> httpx.Response:
    request = httpx.Request("POST", "https://x.test/v1/chat")
    return httpx.Response(status, request=request, json=body, headers=headers)


def test_no_credits_on_a_429_is_a_quota_not_a_rate_limit() -> None:
    """The real case: HTTP 429 «no credits left» was RATE_LIMIT and retryable."""
    err = classify_http_error(
        _resp(
            429,
            {
                "error": {
                    "message": "You exceeded your current quota.",
                    "type": "insufficient_quota",
                    "code": "insufficient_quota",
                }
            },
        ),
        "https://api.openai.com/v1/chat/completions",
        model="gpt-5.6-sol",
    )
    assert err.error_code == ProviderErrorCode.QUOTA_EXHAUSTED
    assert not err.retryable
    assert err.details["limit_kind"] == "quota"
    assert err.details["http_status"] == 429
    assert err.details["provider_response_code"] == "insufficient_quota"
    assert "current quota" in err.message
    calls = []

    def call():
        calls.append(1)
        raise err

    with pytest.raises(type(err)):
        invoke_with_retry(call, sleep=lambda _s: None)
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (402, {"error": {"message": "Insufficient credits", "code": 402}}),
        (402, {"message": "Insufficient Balance"}),
        (403, {"error": {"message": "Spend cap reached", "code": "spend_limit_reached"}}),
        (400, {"type": "error", "error": {"type": "billing_not_active", "message": "x"}}),
    ],
)
def test_payment_required_and_quota_codes_win_over_the_status(status, body) -> None:
    err = classify_http_error(_resp(status, body), "https://x.test")
    assert err.error_code == ProviderErrorCode.QUOTA_EXHAUSTED
    assert err.details["http_status"] == status


@pytest.mark.parametrize(
    ("status", "body"),
    [
        # Anthropic: no quota code, a 400 invalid_request_error with the reason.
        (
            400,
            {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "Your credit balance is too low to access the Anthropic API. "
                    "Please go to Plans & Billing to upgrade or purchase credits.",
                },
            },
        ),
        (403, {"error": {"message": "Insufficient credits on this account"}}),
    ],
)
def test_no_credit_said_only_in_the_message_is_a_quota(status, body) -> None:
    err = classify_http_error(_resp(status, body), "https://x.test")
    assert err.error_code == ProviderErrorCode.QUOTA_EXHAUSTED
    assert err.details["limit_kind"] == "quota"
    assert err.retryable is False


def test_credit_words_on_a_429_or_another_400_are_not_a_quota() -> None:
    rate = classify_http_error(
        _resp(429, {"error": {"message": "Too many requests, insufficient credit window"}}),
        "https://x.test",
    )
    assert rate.error_code == ProviderErrorCode.RATE_LIMIT
    other = classify_http_error(
        _resp(400, {"error": {"type": "invalid_request_error", "message": "bad field"}}),
        "https://x.test",
    )
    assert other.error_code != ProviderErrorCode.QUOTA_EXHAUSTED


def test_a_429_without_a_code_does_not_claim_to_know_which_limit() -> None:
    err = classify_http_error(_resp(429, {"error": {"message": "Slow down"}}), "https://x.test")
    assert err.error_code == ProviderErrorCode.RATE_LIMIT
    assert err.details["limit_kind"] == "unknown"
    rate = classify_http_error(
        _resp(429, {"error": {"type": "rate_limit_error", "message": "x"}}), "https://x.test"
    )
    assert rate.details["limit_kind"] == "rate"


def test_retry_after_reaches_the_details_as_seconds_or_from_a_date() -> None:
    err = classify_http_error(_resp(429, headers={"retry-after": "30"}), "https://x.test")
    assert err.retry_after == 30.0
    assert err.details["retry_after_s"] == 30.0
    when = datetime.now(UTC) + timedelta(seconds=120)
    dated = classify_http_error(
        _resp(429, headers={"retry-after": format_datetime(when, usegmt=True)}), "https://x.test"
    )
    assert 100 <= dated.details["retry_after_s"] <= 121


def test_top_level_message_and_code_are_kept() -> None:
    err = classify_http_error(
        _resp(400, {"message": "messages.3.name is not supported", "code": "bad_field"}),
        "https://opencode.ai/zen/go/v1/chat/completions",
    )
    assert "messages.3.name is not supported" in err.message
    assert err.details["provider_response_code"] == "bad_field"
    assert err.details["http_status"] == 400


def test_a_403_does_not_blame_the_key_alone() -> None:
    err = classify_http_error(
        _resp(403, {"error": {"message": "Model or operation not authorized"}}), "https://x.test"
    )
    assert err.error_code == ProviderErrorCode.AUTH
    assert "may use this model" in err.hint


def test_stream_errors_use_the_same_taxonomy_and_the_providers_words() -> None:
    timeout = classify_stream_error(
        {"type": "server_error", "message": "upstream service timeout"}, model="m"
    )
    assert timeout.error_code == ProviderErrorCode.SERVER_ERROR
    assert timeout.message == "Provider reported a stream failure: upstream service timeout"
    assert timeout.details["provider_error"] == {
        "type": "server_error",
        "message": "upstream service timeout",
    }
    quota = classify_stream_error({"code": "insufficient_quota", "message": "No credits"})
    assert quota.error_code == ProviderErrorCode.QUOTA_EXHAUSTED
    overloaded = classify_stream_error({"type": "overloaded_error", "message": "Overloaded"})
    assert overloaded.error_code == ProviderErrorCode.SERVER_ERROR
    unknown = classify_stream_error("something broke")
    assert unknown.error_code == ProviderErrorCode.STREAM_INTERRUPTED
    assert unknown.message.endswith("something broke")


def test_the_router_records_which_provider_failed(monkeypatch) -> None:
    from types import SimpleNamespace

    from rinari.models.router import ModelRouter

    router = ModelRouter.__new__(ModelRouter)
    invalidated = []
    router._providers = SimpleNamespace(
        resolve_secret=lambda provider: "secret",
        secret_for_call=lambda provider: "secret",
        _ctx=SimpleNamespace(
            config_repo=SimpleNamespace(set_json=lambda key, *_a, **_k: invalidated.append(key)),
            clock=None,
        ),
    )
    monkeypatch.setattr("rinari.shared.clock.now_iso", lambda _clock: "now")
    provider = SimpleNamespace(id="prv_1", alias="go", auth_method="api_key")
    err = classify_http_error(
        _resp(429, {"error": {"code": "insufficient_quota", "message": "x"}}), "https://x.test"
    )

    def call(_secret):
        raise err

    with pytest.raises(type(err)):
        router._authenticated_call(provider, call)
    assert err.details["provider_id"] == "prv_1"
    assert err.details["provider_alias"] == "go"
    assert invalidated == ["provider.usage.invalidated.prv_1"]


# -- a request too big for the window, from any provider (audit 2026-11 A6) ---

_ANTHROPIC = "prompt is too long: 250123 tokens > 200000 maximum"
_GOOGLE = "The input token count (1100000) exceeds the maximum number of tokens allowed (1048576)."
_OPENROUTER = (
    "This endpoint's maximum context length is 65536 tokens. "
    "However, you requested about 70000 tokens."
)
_LLAMA_CPP = "the request exceeds the available context size, try increasing it"
_MISTRAL = (
    "Prompt contains 140000 tokens and 0 draft tokens, "
    "too large for model with 131072 maximum context length"
)
_TPM = (
    "Request too large: tokens per min (TPM) limit 30000, requested 45000. "
    "Please reduce the length of the messages."
)


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (400, {"type": "invalid_request_error", "message": _ANTHROPIC}),
        (400, {"status": "INVALID_ARGUMENT", "message": _GOOGLE}),
        (400, {"message": _OPENROUTER}),
        (400, {"code": 400, "type": "exceed_context_size_error", "message": _LLAMA_CPP}),
        (422, {"message": _MISTRAL}),
        # A body too big for the server at all
        (413, None),
    ],
)
def test_a_request_too_big_for_the_window_is_a_context_overflow(status, error) -> None:
    err = classify_http_error(_resp(status, {"error": error} if error else None), "u")
    assert err.error_code is ProviderErrorCode.CONTEXT_OVERFLOW


def test_tokens_per_minute_is_still_a_rate_limit_not_the_window() -> None:
    err = classify_http_error(_resp(429, {"error": {"message": _TPM}}), "u")
    assert err.error_code is ProviderErrorCode.RATE_LIMIT


def test_a_stream_error_about_the_window_is_a_context_overflow() -> None:
    err = classify_stream_error({"message": "prompt is too long: 210000 tokens > 200000 maximum"})
    assert err.error_code is ProviderErrorCode.CONTEXT_OVERFLOW
    assert err.retryable is False


# -- the provider's words before the status (review of the 0.4.6 batch) ---------------


def _through_the_adapter(status: int, body, *, stream: bool, family: str = "openai"):
    """The failure a turn sees: the adapter's own path, not the classifier alone."""
    from rinari.models.types import ChatMessage, ModelRequest
    from rinari.providers.adapters.anthropic import AnthropicAdapter
    from rinari.providers.adapters.google_native import GoogleNativeAdapter
    from rinari.providers.adapters.openai_compatible import OpenAICompatibleAdapter

    adapter_class = {
        "openai": OpenAICompatibleAdapter,
        "anthropic": AnthropicAdapter,
        "google": GoogleNativeAdapter,
    }[family]
    transport = httpx.MockTransport(lambda _request: httpx.Response(status, json=body))
    adapter = adapter_class(client=httpx.Client(transport=transport))
    request = ModelRequest(model="m", messages=(ChatMessage.user("hola"),))
    with pytest.raises(Exception) as caught:
        if stream:
            adapter.invoke_stream(request, "sk-x", "https://provider.test/v1", lambda _t: None)
        else:
            adapter.invoke(request, "sk-x", "https://provider.test/v1")
    return caught.value


_SPENT = [
    pytest.param(
        401,
        {"type": "error", "error": {"type": "CreditsError", "message": "Your balance is empty."}},
        id="401-credits",
    ),
    pytest.param(
        403,
        {"error": {"type": "MonthlyLimitError", "message": "Monthly limit reached"}},
        id="403-monthly-limit",
    ),
    pytest.param(
        403,
        {
            "code": "The caller does not have permission to execute the specified operation",
            "error": "Your newly created team doesn't have any credits yet.",
        },
        id="403-no-credits-yet",
    ),
    pytest.param(
        403,
        {
            "error": {
                "code": "AllocationQuota.FreeTierOnly",
                "message": "The free tier of the model has been exhausted.",
            }
        },
        id="403-free-tier",
    ),
    pytest.param(
        400,
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "You have reached your specified workspace API usage limits.",
            },
        },
        id="400-own-spend-limit",
    ),
    pytest.param(
        400,
        {
            "error": {
                "code": "Arrearage",
                "message": "Access denied, please make sure your account is in good standing.",
            }
        },
        id="400-overdue",
    ),
    pytest.param(
        429,
        {
            "type": "error",
            "error": {
                "type": "rate_limit_error",
                "message": "You have reached your API usage limits.",
                "details": {"error_code": "enforced_spend_limit_reached"},
            },
        },
        id="429-spend-cap",
    ),
    pytest.param(
        429,
        {
            "code": "Some resource has been exhausted",
            "error": "Your team has either used all available credits or reached its monthly "
            "spending limit.",
        },
        id="429-credits-used-up",
    ),
    pytest.param(
        429,
        {"error": {"type": "GoUsageLimitError", "message": "Usage limit reached"}},
        id="429-plan-use",
    ),
]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("family", ["openai", "anthropic"])
@pytest.mark.parametrize(("status", "body"), _SPENT)
def test_a_spent_account_is_a_quota_whatever_the_status(status, body, family, stream) -> None:
    """A 401 or 403 read as a bad key: the owner changed one that was fine and the
    fallback model never covered it. The others were asked again three times."""
    from rinari.runtime.agent import _fallback_reason, _transient_failure

    err = _through_the_adapter(status, body, stream=stream, family=family)
    assert err.error_code == ProviderErrorCode.QUOTA_EXHAUSTED
    assert err.details["limit_kind"] == "quota"
    assert err.details["http_status"] == status
    assert _transient_failure(err) is None
    assert _fallback_reason(err) == "QUOTA_EXHAUSTED"


@pytest.mark.parametrize(
    "error",
    [
        # Limits per minute that some call a quota.
        {"code": "token_quota_exceeded", "type": "too_many_tokens_error", "message": "Slow"},
        {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "You exceeded your current quota"},
        {"code": "Throttling.AllocationQuota", "message": "Allocated quota exceeded"},
    ],
)
def test_a_limit_per_minute_is_not_a_spent_account(error) -> None:
    err = classify_http_error(_resp(429, {"error": error}), "https://x.test")
    assert err.error_code == ProviderErrorCode.RATE_LIMIT
    assert err.retryable


def test_a_rate_limit_answered_as_a_403_is_waited_for() -> None:
    body = {"error": {"code": "rate_limit_exceeded", "message": "Slow down"}}
    err = _through_the_adapter(403, body, stream=True)
    assert err.error_code == ProviderErrorCode.RATE_LIMIT
    assert err.retryable


@pytest.mark.parametrize("family", ["openai", "anthropic", "google"])
@pytest.mark.parametrize("status", [401, 403])
def test_a_rejected_key_says_its_status_and_never_shows_the_key(status, family) -> None:
    key = "sk-svcacct-0123456789abcdefghijklmnop"
    body = {"error": {"message": f"Incorrect API key provided: {key}"}}
    err = _through_the_adapter(status, body, stream=True, family=family)
    assert err.error_code == ProviderErrorCode.AUTH
    # The app tells a rejected key from a model the key may not use by this.
    assert err.details["http_status"] == status
    assert f"Authentication failed (HTTP {status})" in err.message
    assert "Incorrect API key provided: sk-svc…" in err.message
    assert key not in err.message and key not in repr(err.details)


@pytest.mark.parametrize(
    "message",
    ["API key not valid. Please pass a valid API key.", "Incorrect API key provided: xai-abc"],
)
def test_a_bad_key_answered_as_a_400_is_a_bad_key(message) -> None:
    err = classify_http_error(
        _resp(400, {"error": {"message": message, "status": "INVALID_ARGUMENT"}}), "https://x.test"
    )
    assert err.error_code == ProviderErrorCode.AUTH


@pytest.mark.parametrize(
    ("error", "code", "status"),
    [
        (
            {"type": "invalid_request_error", "message": "messages.3: unexpected field"},
            ProviderErrorCode.SERVER_ERROR,
            400,
        ),
        ({"code": 400, "message": "Unexpected field"}, ProviderErrorCode.SERVER_ERROR, 400),
        ({"code": "400", "message": "Unexpected field"}, ProviderErrorCode.SERVER_ERROR, 400),
        (
            {"code": "invalid_prompt", "message": "Flagged as violating our usage policy."},
            ProviderErrorCode.SERVER_ERROR,
            400,
        ),
        ({"code": "cyber_policy", "message": "Refused"}, ProviderErrorCode.SERVER_ERROR, 400),
        ({"code": 401, "message": "User not found."}, ProviderErrorCode.AUTH, 401),
        ({"type": "authentication_error", "message": "x"}, ProviderErrorCode.AUTH, 401),
        ({"type": "permission_error", "message": "x"}, ProviderErrorCode.AUTH, 403),
        (
            {"type": "invalid_request_error", "code": "model_not_found", "message": "x"},
            ProviderErrorCode.MODEL_NOT_FOUND,
            404,
        ),
        (
            {"code": 400, "message": "Invalid tool schema for fs_read"},
            ProviderErrorCode.INVALID_TOOL_SCHEMA,
            400,
        ),
        (
            {"code": 400, "message": "This model does not support image input"},
            ProviderErrorCode.VISION_UNSUPPORTED,
            400,
        ),
        (
            {"type": "invalid_request_error", "message": "prompt is too long: 210000 tokens"},
            ProviderErrorCode.CONTEXT_OVERFLOW,
            400,
        ),
    ],
)
def test_a_refusal_inside_a_stream_is_final(error, code, status) -> None:
    """It read as a cut stream: asked again three times, then the whole
    conversation went to the fallback provider."""
    from rinari.runtime.agent import _fallback_reason, _transient_failure

    err = classify_stream_error(error)
    assert err.error_code == code
    assert err.details["http_status"] == status
    assert not err.retryable
    assert _transient_failure(err) is None
    assert _fallback_reason(err) is None


@pytest.mark.parametrize(
    ("error", "code"),
    [
        ({"code": 402, "message": "Insufficient credits"}, ProviderErrorCode.QUOTA_EXHAUSTED),
        ({"type": "billing_error", "message": "x"}, ProviderErrorCode.QUOTA_EXHAUSTED),
        (
            {"type": "invalid_request_error", "message": "Your credit balance is too low"},
            ProviderErrorCode.QUOTA_EXHAUSTED,
        ),
        ({"message": "Insufficient balance"}, ProviderErrorCode.QUOTA_EXHAUSTED),
        ({"code": 429, "status": "RESOURCE_EXHAUSTED"}, ProviderErrorCode.RATE_LIMIT),
        ({"code": 502, "message": "Provider returned error"}, ProviderErrorCode.SERVER_ERROR),
        ({"code": 503, "status": "UNAVAILABLE"}, ProviderErrorCode.SERVER_ERROR),
        ({"code": "server_error", "message": "x"}, ProviderErrorCode.SERVER_ERROR),
        ({"type": "invalid_response_error"}, ProviderErrorCode.STREAM_INTERRUPTED),
        ({"type": "upstream_error", "message": "x"}, ProviderErrorCode.STREAM_INTERRUPTED),
    ],
)
def test_an_outage_or_a_spent_account_inside_a_stream_still_has_a_way_out(error, code) -> None:
    from rinari.runtime.agent import _fallback_reason, _transient_failure

    err = classify_stream_error(error)
    assert err.error_code == code
    assert _fallback_reason(err) == str(code)
    assert (_transient_failure(err) is None) == (code == ProviderErrorCode.QUOTA_EXHAUSTED)


def test_a_spent_plan_inside_a_stream_says_when_it_resets() -> None:
    when = datetime.now(UTC) + timedelta(hours=3)
    err = classify_stream_error(
        {"type": "usage_limit_reached", "message": "x", "resets_at": int(when.timestamp())}
    )
    assert err.error_code == ProviderErrorCode.QUOTA_EXHAUSTED
    assert datetime.fromisoformat(err.details["resets_at"]) == when.replace(microsecond=0)


def test_a_responses_error_event_with_the_error_inside_keeps_its_reason() -> None:
    from rinari.providers.adapters.responses import _ResponsesStreamAccumulator
    from rinari.shared.errors import ProviderModelError

    stream = _ResponsesStreamAccumulator()
    with pytest.raises(ProviderModelError) as caught:
        stream.update(
            {
                "type": "error",
                "status": 400,
                "error": {"type": "invalid_request_error", "message": "Unexpected field"},
            },
            lambda _text: None,
        )
    assert caught.value.error_code == ProviderErrorCode.SERVER_ERROR
    assert caught.value.details["http_status"] == 400
    assert "Unexpected field" in caught.value.message


def test_gemini_failures_use_the_same_taxonomy_and_keep_a_long_reason() -> None:
    reason = "The input token count (1200000) exceeds the maximum. " + "detail " * 60
    body = [{"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": reason}}]
    err = _through_the_adapter(400, body, stream=True, family="google")
    assert err.error_code == ProviderErrorCode.CONTEXT_OVERFLOW
    assert " ".join(reason.split()) in err.message
    missing = _through_the_adapter(
        404, [{"error": {"code": 404, "message": "no such model"}}], stream=True, family="google"
    )
    assert missing.error_code == ProviderErrorCode.MODEL_NOT_FOUND


def test_the_reasoning_control_refused_inside_a_stream_is_left_out_once() -> None:
    from dataclasses import replace

    from rinari.models.router import without_rejected_reasoning
    from rinari.models.types import ChatMessage, ModelRequest

    asked = []

    def call(request):
        asked.append(request.reasoning_effort)
        if request.reasoning_effort:
            raise classify_stream_error(
                {"code": 400, "message": "Unsupported parameter: reasoning_effort"}
            )
        return "ok"

    request = ModelRequest(model="m", messages=(ChatMessage.user("hola"),))
    assert without_rejected_reasoning(replace(request, reasoning_effort="high"), call) == "ok"
    assert asked == ["high", None]
