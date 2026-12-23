"""Provider error taxonomy + model-call retry (Etapa D / review §6.3-6.4).

All provider failures normalize to ProviderError (a ProviderModelError, so
existing handlers keep working) carrying a machine code, retryability, an
optional retry_after hint, request id, and provider/model labels. The model
runtime can then decide: retry same / fallback model / compact context /
reduce tools / ask auth / stop.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from enum import StrEnum
from typing import Any, TypeVar

import httpx

from rinari.shared.errors import (
    AuthenticationRequiredError,
    NetworkError,
    ProviderModelError,
)


class ProviderErrorCode(StrEnum):
    AUTH = "AUTH"
    RATE_LIMIT = "RATE_LIMIT"
    CONTEXT_OVERFLOW = "CONTEXT_OVERFLOW"
    INVALID_TOOL_SCHEMA = "INVALID_TOOL_SCHEMA"
    INVALID_TOOL_ARGUMENTS = "INVALID_TOOL_ARGUMENTS"
    MODEL_NOT_FOUND = "MODEL_NOT_FOUND"
    MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
    SAFETY_BLOCK = "SAFETY_BLOCK"
    SERVER_ERROR = "SERVER_ERROR"
    STREAM_INTERRUPTED = "STREAM_INTERRUPTED"
    TIMEOUT = "TIMEOUT"
    VISION_UNSUPPORTED = "VISION_UNSUPPORTED"
    # The account cannot keep spending: plan quota used up, no credits or a
    # spend cap. Waiting a few seconds does not fix it.
    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"


# What the provider's own error fields (code, type, status) say about a
# limit. These are protocol values the providers document; the message is read
# only for a provider with no such code (_NO_CREDIT_PHRASES, below). Anything
# else keeps HTTP semantics.
_QUOTA_CODES = frozenset(
    {
        "quota_exceeded",
        "budget_exceeded",
        "usage_not_included",
        "allocationquota.freetieronly",
    }
)
_RATE_CODES = frozenset(
    {"rate_limit_exceeded", "rate_limit_error", "rate_limited", "too_many_requests"}
)
# A name that speaks of money or of a plan's use, read word by word, so
# «CreditsError», «billing_not_active» and «enforced_spend_limit_reached» are
# understood without a list per provider. «quota» alone is not enough: some
# call a limit per minute that way.
_MONEY_WORDS = frozenset(
    {"arrearage", "billing", "credit", "credits", "payment", "spend", "spending"}
)
_PLAN_WORDS = frozenset({"budget", "monthly", "usage"})
_FUNDS_WORDS = frozenset({"balance", "funds", "quota"})
_NAME_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_CONTEXT_CODES = frozenset(
    {
        "context_length_exceeded",
        "context_window_exceeded",
        "max_context_length_exceeded",
        # llama.cpp's server
        "exceed_context_size_error",
    }
)
# What providers without such a code put in the message of a request too big
# for the model's window (Anthropic, Google, OpenRouter, vLLM, llama.cpp,
# Mistral...). Read only on a 400/413/422 or a stream error, never on a 429:
# «tokens per minute» there is a rate limit, not the window.
_CONTEXT_PHRASES = (
    "maximum context length",
    "context length exceeded",
    "context_length_exceeded",
    "exceeds the context window",
    "exceeds the available context size",
    "exceeds the maximum number of tokens",
    "input token count",
    "prompt is too long",
    "input is too long",
    "too large for model with",
    "reduce the length of the messages",
)


def _says_context_overflow(text: str | None) -> bool:
    lowered = (text or "").lower()
    return any(phrase in lowered for phrase in _CONTEXT_PHRASES)


def _names_context(*fields: str | None) -> bool:
    return any(str(field).lower() in _CONTEXT_CODES for field in fields if field)


# A rejected key that some answer as a plain 400 (Google, xAI).
_BAD_KEY_PHRASES = ("api key not valid", "incorrect api key", "invalid api key")


def _says_bad_key(text: str | None) -> bool:
    lowered = (text or "").lower()
    return any(phrase in lowered for phrase in _BAD_KEY_PHRASES)


# What providers without a quota code put in the message of a request refused
# because the account has no credit left. Anthropic answers it as a 400
# invalid_request_error («Your credit balance is too low to access the
# Anthropic API»), which read as «the model or endpoint is not compatible»,
# and others as a 401 or a 403, which read as a bad key. Read only on those,
# never on a 429: there a rate limit may mention credits too.
_NO_CREDIT_STATUSES = frozenset({400, 401, 403})
_NO_CREDIT_PHRASES = (
    "credit balance is too low",
    "insufficient credit",
    "insufficient balance",
    "insufficient funds",
    "out of credits",
    "have any credits",
    "exceeded your current quota",
    "api usage limits",
)
# The ones that cannot be a limit per minute, whatever the status.
_SPENT_PHRASES = ("used all available credits", "monthly spending limit")


def _says_no_credit(text: str | None, status: int | None) -> bool:
    lowered = (text or "").lower()
    if any(phrase in lowered for phrase in _SPENT_PHRASES):
        return True
    # Without a status (an error inside a stream) the words are all there is.
    return (status is None or status in _NO_CREDIT_STATUSES) and any(
        phrase in lowered for phrase in _NO_CREDIT_PHRASES
    )


# The HTTP status an error's own name stands for. An error that arrives inside
# a stream has none: the response had already started with a 200.
_STATUS_OF_NAME = {
    "authentication_error": 401,
    "invalid_api_key": 401,
    "unauthenticated": 401,
    "unauthorized": 401,
    "permission_error": 403,
    "permission_denied": 403,
    "forbidden": 403,
    "not_found_error": 404,
    "not_found": 404,
    "model_not_found": 404,
    "request_too_large": 413,
    "resource_exhausted": 429,
    "server_error": 500,
    "api_error": 500,
    "internal": 500,
    "internal_error": 500,
    "internal_server_error": 500,
    "service_unavailable": 503,
    "unavailable": 503,
    "slow_down": 503,
    "timeout": 504,
    "timeout_error": 504,
    "deadline_exceeded": 504,
    "overloaded_error": 529,
    "server_is_overloaded": 503,
    "bad_request": 400,
    "badrequesterror": 400,
    "failed_precondition": 400,
}
# Any other name that says the request itself was refused: «invalid_prompt»,
# «INVALID_ARGUMENT», «unsupported_parameter», «content_policy_violation».
# «invalid_response» is the other way round: the server behind it failed.
_REFUSAL_NAME = re.compile(
    r"^(invalid|unsupported)_(?!.*(response|upstream|stream))|policy|content_filter"
)


# A name that says the provider does not offer the model asked for, read word
# by word: «model_not_found», «ModelNotFoundError», «invalid_model»,
# «model_decommissioned». With any other word it is about something else:
# «invalid_model_output», «model_not_ready».
_MODEL_WORDS = frozenset(
    {"error", "exception", "id", "identifier", "model", "name", "requested", "the"}
)
_NOT_OFFERED_WORDS = frozenset(
    {"decommissioned", "deprecated", "invalid", "retired", "unknown", "unsupported"}
)
_OFFERED_WORDS = frozenset({"available", "exist", "exists", "found", "supported"})
# What providers without such a name put in the message (DeepSeek, OpenRouter,
# Fireworks, LM Studio...), with the model's own ID read as «<model>». Not
# «is not supported»: that is as often about a parameter or the address.
_NO_MODEL = re.compile(
    r"(?:\bmodels?\b|<model>)[\s'\"`:/]*(?:<model>)?[\s'\"`]*(?:is |was |has been )?"
    r"(?:not found|(?:does not |doesn't |not )exist|decommissioned|deprecated|retired)"
    r"|\b(?:invalid|unknown|no such|not a valid) model"
    r"(?: (?:id|identifier|name)\b|(?=[\s'\"`:]*(?:<model>|$)|\s*[:.,]))"
)
# The statuses of a request refused for what it asks, not for who asks.
_REFUSED_STATUSES = frozenset({400, 404, 410, 422})


def _names_no_model(name: str | None) -> bool:
    said = {word.lower() for word in _NAME_WORDS.findall(name or "")}
    if "model" not in said:
        return False
    rest = said - _MODEL_WORDS
    if "not" in rest:
        rest -= {"does", "not"}
        return bool(rest) and rest <= _OFFERED_WORDS
    return bool(rest) and rest <= _NOT_OFFERED_WORDS


def _offers_no_model(status: int, fields: tuple[str, str | None, str | None], model: str) -> bool:
    """Whether the provider says that it does not offer the model asked for.

    A 404 alone does not say it: the address can be the wrong one. It does when
    the answer names the model, unless it only quotes an address with it or
    speaks of what is supported: that is about what was asked of the model
    (tools, pictures, a protocol), and it may be there for anything else."""
    if status not in _REFUSED_STATUSES:
        return False
    message, error_type, error_code = fields
    if _names_no_model(error_type) or _names_no_model(error_code):
        return True
    text, named = re.subn(
        rf"(?<![\w-]){re.escape(model.lower())}(?![\w-]|:\w)", "<model>", message.lower()
    )
    if _NO_MODEL.search(text) is not None:
        return True
    return named > 0 and status in (404, 410) and "support" not in text


def _names_a_quota(name: str) -> bool:
    said = {word.lower() for word in _NAME_WORDS.findall(name)}
    return (
        name.lower() in _QUOTA_CODES
        or bool(said & _MONEY_WORDS)
        or ("limit" in said and bool(said & _PLAN_WORDS))
        or ("insufficient" in said and bool(said & _FUNDS_WORDS))
    )


def _limit_kind(*fields: str | None) -> str | None:
    """`quota`, `rate` or None, from the provider's structured error fields."""
    names = [str(f) for f in fields if f]
    if any(_names_a_quota(name) for name in names):
        return "quota"
    if any(name.lower() in _RATE_CODES or name.startswith("Throttling") for name in names):
        return "rate"
    return None


def _status_said(source: dict[str, Any], *names: str | None) -> int | None:
    """The HTTP status an error inside a stream stands for, or None."""
    for key in ("code", "status", "status_code", "http_status"):
        value = source.get(key)
        if isinstance(value, str) and value.isdigit():
            value = int(value)
        if isinstance(value, int) and not isinstance(value, bool) and 400 <= value <= 599:
            return value
    lowered = [name.lower() for name in names if name]
    for name in lowered:
        if name in _STATUS_OF_NAME:
            return _STATUS_OF_NAME[name]
    if any(_names_no_model(name) for name in names):
        return 404
    return 400 if any(_REFUSAL_NAME.search(name) for name in lowered) else None


def failure_kind(exc: BaseException) -> str:
    """The kind of a failure, to keep with its date. Never its text."""
    code = getattr(exc, "error_code", None)
    refused = (getattr(exc, "details", None) or {}).get("refused")
    # The code of an address with nothing there is the one of a missing model,
    # and that of a request found wrong is the one of a server that failed.
    if refused == "route":
        return "ROUTE_NOT_FOUND"
    if refused == "request" and code is ProviderErrorCode.SERVER_ERROR:
        return "INVALID_REQUEST"
    if code is not None:
        return str(getattr(code, "value", code))
    if isinstance(exc, NetworkError):
        return "TIMEOUT" if exc.details.get("kind") == "TIMEOUT" else "NETWORK"
    return "AUTH" if isinstance(exc, AuthenticationRequiredError) else "ERROR"


class ProviderError(ProviderModelError):
    """Normalized provider failure with routing metadata."""

    def __init__(
        self,
        message: str,
        *,
        code: ProviderErrorCode = ProviderErrorCode.SERVER_ERROR,
        retryable: bool = False,
        retry_after: float | None = None,
        request_id: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        hint: str | None = None,
    ) -> None:
        details: dict[str, Any] = {"provider_error_code": code.value}
        if request_id:
            details["request_id"] = request_id
        if provider:
            details["provider"] = provider
        if model:
            details["model"] = model
        if retry_after is not None:
            # The wait the provider asked for this request; not a quota reset.
            details["retry_after_s"] = retry_after
        super().__init__(message, hint=hint, details=details)
        # NOTE: RinariError.code stays the ExitCode property; the taxonomy
        # code lives here so exit-code mapping never breaks.
        self.error_code = code
        self._retryable = retryable
        self.retry_after = retry_after
        #: How long after that wait this call goes, so that not all go at once.
        self.spread_s = 0.0
        self.request_id = request_id
        self.provider = provider
        self.model = model

    @property
    def retryable(self) -> bool:
        return self._retryable


#: More than this is no wait: a moment given in seconds or milliseconds, or «inf».
_LONGEST_WAIT_S = 31 * 86_400.0


def _retry_after(response: httpx.Response) -> float | None:
    """Seconds from `Retry-After`, given as a number or as an HTTP date."""
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        wait = float(raw)
    except (TypeError, ValueError):
        when = _http_date(raw)
        if when is None:
            return None
        # Its date is on its own clock: one that runs behind here would ask too soon.
        now = _http_date(response.headers.get("date")) or time.time()
        wait = round(when - now, 3)
    return max(0.0, wait) if wait <= _LONGEST_WAIT_S else None


def _http_date(raw: str | None) -> float | None:
    from email.utils import parsedate_to_datetime

    try:
        return parsedate_to_datetime(raw).timestamp() if raw else None
    except (TypeError, ValueError, IndexError, OverflowError, OSError):
        return None


def _request_id(response: httpx.Response, payload: Any = None) -> str | None:
    for header in ("x-request-id", "x-requestid", "request-id"):
        value = response.headers.get(header)
        if value:
            return value
    if isinstance(payload, dict):
        value = payload.get("request_id")
        if isinstance(value, str) and value:
            return value
    return None


def _error_payload(response: httpx.Response) -> dict[str, Any] | None:
    """Consume and decode a provider error response without leaking raw data.

    ``httpx.Client.stream`` leaves the body unread.  Error classification is
    the common boundary for streaming and non-streaming calls, so it must read
    the body before asking httpx to decode JSON.  The raw body is deliberately
    never returned or attached to the exception.
    """
    try:
        if not response.is_stream_consumed:
            response.read()
        payload = response.json()
    except Exception:
        return None
    if isinstance(payload, list) and payload:
        # Google's streaming endpoints wrap the envelope in a list.
        payload = payload[0]
    return payload if isinstance(payload, dict) else None


_AFFORDABLE = re.compile(r"can only afford\s+([\d][\d,. ]*)", re.IGNORECASE)


def affordable_output_tokens(message: str | None) -> int | None:
    """The output tokens a 402 says the balance still covers, if it says so."""
    match = _AFFORDABLE.search(message or "")
    if match is None:
        return None
    digits = re.sub(r"\D", "", match.group(1))
    return int(digits) if digits else None


def _note_reset(error: ProviderError, headers: Any, payload: Any) -> None:
    """When the limit resets, if the provider said so (plan 0.4.0 #24)."""
    from rinari.providers.resets import resets_at

    moment = resets_at(payload=payload, headers=headers)
    if moment is not None:
        error.details["resets_at"] = moment


_KEY_LIKE = re.compile(r"[A-Za-z0-9_\-]{6}[A-Za-z0-9_\-*]{18,}")


def mask_keys(text: str) -> str:
    """The text with anything that looks like a key or a token cut short."""
    return _KEY_LIKE.sub(lambda match: match.group(0)[:6] + "…", text)


def _safe_error_fields(payload: dict[str, Any] | None) -> tuple[str, str | None, str | None]:
    """Return bounded message/type/code fields from common provider envelopes."""
    if not payload:
        return "", None, None
    error = payload.get("error")
    if isinstance(error, str):
        return error[:300], None, None
    # `{"error": {...}}` is the common envelope; some providers put the same
    # fields at the top level. Google calls its type `status`, and what the
    # standard for problems in HTTP answers calls `detail` is the message.
    source = error if isinstance(error, dict) else payload
    raw_message = source.get("message")
    if not isinstance(raw_message, str):
        raw_message = source.get("detail")
    message = str(raw_message)[:300] if isinstance(raw_message, str) else ""
    raw_type = source.get("type") or source.get("status")
    error_type = str(raw_type)[:100] if isinstance(raw_type, str) else None
    raw_code = source.get("code")
    if raw_code is None and isinstance(source.get("details"), dict):
        # Anthropic's spend cap is a rate_limit_error whose code is here.
        raw_code = source["details"].get("error_code")
    error_code = (
        str(raw_code)[:100]
        if isinstance(raw_code, (str, int)) and not isinstance(raw_code, bool)
        else None
    )
    return message, error_type, error_code


def provider_error_message(response: httpx.Response, url: str) -> str:
    """Build the safe, bounded message shared by all HTTP adapter paths."""
    payload = _error_payload(response)
    detail, _, _ = _safe_error_fields(payload)
    suffix = f": {detail}" if detail else ""
    return f"Provider returned HTTP {response.status_code} for {url}{suffix}"


def classify_http_error(
    response: httpx.Response,
    url: str,
    *,
    provider: str | None = None,
    model: str | None = None,
) -> ProviderError:
    """Map an HTTP failure to the taxonomy, preserving legacy messages.

    The provider's own code/type decides before the HTTP status: a quota
    code on a 403 is still a quota. Every result carries the fields the UI
    needs to explain it (status, provider code/type, retry wait).
    """
    error = _classify_http_error(response, url, provider=provider, model=model)
    _, provider_error_type, provider_error_code = _safe_error_fields(_error_payload(response))
    if provider_error_type:
        error.details.setdefault("provider_error_type", provider_error_type)
    if provider_error_code:
        error.details.setdefault("provider_response_code", provider_error_code)
    error.details.setdefault("http_status", response.status_code)
    return error


def _classify_http_error(
    response: httpx.Response,
    url: str,
    *,
    provider: str | None = None,
    model: str | None = None,
) -> ProviderError:
    payload = _error_payload(response)
    return _classify(
        response.status_code,
        f"Provider returned HTTP {response.status_code} for {url}",
        _safe_error_fields(payload),
        payload=payload,
        headers=response.headers,
        retry_after=_retry_after(response),
        request_id=_request_id(response, payload),
        provider=provider,
        model=model,
    )


def _classify(
    status: int,
    lead: str,
    fields: tuple[str, str | None, str | None],
    *,
    retry_after: float | None = None,
    **more: Any,
) -> ProviderError:
    """The category of a failure and, when a model was asked for, which of three
    things the provider refused: the `request`, for what it says, the `route`,
    which is not there, or the `model`, which it does not have. Each has its own
    way out, and only the provider's own words settle the last one."""
    error = _categorize(status, lead, fields, **more)
    if retry_after is not None:
        # Whatever the status: a server that fails can say when to come back too.
        error.retry_after = error.details["retry_after_s"] = retry_after
    if not more.get("model"):
        return error
    if error.details.get("model_missing"):
        error.details["refused"] = "model"
    elif status in (404, 405, 410):
        error.details["refused"] = "route"
        error.hint = (
            "Nothing answers there for this request, which says nothing of the model: "
            "check the address of the provider and its protocol."
        )
    elif 400 <= status < 500 and error.error_code not in _NOT_REFUSED and not error.retryable:
        error.details["refused"] = "request"
    return error


#: What a status of the 400s can be besides a refusal of what was asked.
_NOT_REFUSED = frozenset(
    {
        ProviderErrorCode.AUTH,
        ProviderErrorCode.QUOTA_EXHAUSTED,
        ProviderErrorCode.RATE_LIMIT,
        ProviderErrorCode.TIMEOUT,
    }
)


def _categorize(
    status: int,
    lead: str,
    fields: tuple[str, str | None, str | None],
    *,
    payload: Any = None,
    headers: Any = None,
    **common: Any,
) -> ProviderError:
    """The category of a failure, from its status and what the provider said.

    `lead` opens the message and the provider's own words follow it. The same
    rules read an HTTP error and one that arrived inside a stream.
    """
    error_message, provider_error_type, provider_error_code = fields
    refused_key = status in (401, 403) or (status == 400 and _says_bad_key(error_message))
    if refused_key:
        # Whatever the reason turns out to be: it may quote the key.
        error_message = mask_keys(error_message)
    detail = f": {error_message}" if error_message else ""
    message = f"{lead}{detail}"
    limit = _limit_kind(provider_error_code, provider_error_type)
    if limit == "quota" or status == 402 or _says_no_credit(error_message, status):
        result = ProviderError(
            message,
            code=ProviderErrorCode.QUOTA_EXHAUSTED,
            retryable=False,
            hint="The provider account has no quota or credits left for this request.",
            **common,
        )
        result.details["limit_kind"] = "quota"
        _note_reset(result, headers or {}, payload)
        affordable = affordable_output_tokens(error_message)
        if affordable is not None:
            # OpenRouter: «can only afford N» when the balance covers fewer
            # output tokens than requested (plan 0.4.0 #3).
            result.details["affordable_output_tokens"] = affordable
        return result
    if refused_key and limit != "rate":
        return ProviderError(
            message,
            code=ProviderErrorCode.AUTH,
            retryable=False,
            hint=(
                "The provider refused this request: check the credential and that "
                "it may use this model."
                if status == 403
                else "Check the provider credential: `rinari providers auth <alias>`."
            ),
            **common,
        )
    asked = common.get("model")  # None: the request was not to a model
    if asked and _offers_no_model(status, (error_message, *fields[1:]), asked):
        return _not_offered(detail, **common)
    if status == 404:
        return ProviderError(message, code=ProviderErrorCode.MODEL_NOT_FOUND, **common)
    if status == 413:
        # The request body itself is too big: compaction is the way out.
        return ProviderError(message, code=ProviderErrorCode.CONTEXT_OVERFLOW, **common)
    if status == 408:
        return ProviderError(message, code=ProviderErrorCode.TIMEOUT, retryable=True, **common)
    # Only an explicit modality rejection authorizes visual fallback. A generic
    # 400, bad image encoding, quota or authentication failure does not.
    if status in (400, 422):
        code = (provider_error_code or "").lower()
        if _names_context(provider_error_code, provider_error_type) or _says_context_overflow(
            error_message
        ):
            return ProviderError(message, code=ProviderErrorCode.CONTEXT_OVERFLOW, **common)
        text = detail.lower()
        explicit = code in {
            "vision_not_supported",
            "unsupported_image_input",
            "image_input_not_supported",
        }
        explicit = explicit or any(
            phrase in text
            for phrase in (
                "does not support image",
                "doesn't support image",
                "image inputs are not supported",
                "image input is not supported",
                "does not support vision",
                "only supports text input",
                "image_url is only supported by certain models",
            )
        )
        if explicit:
            return ProviderError(message, code=ProviderErrorCode.VISION_UNSUPPORTED, **common)
        schema_signal = code in {
            "invalid_tool_schema",
            "invalid_function_parameters",
        } or any(
            marker in error_message.lower()
            for marker in ("input_schema", "tool schema", "function schema")
        )
        if schema_signal:
            return ProviderError(message, code=ProviderErrorCode.INVALID_TOOL_SCHEMA, **common)
    if status == 422:
        return ProviderError(message, code=ProviderErrorCode.INVALID_TOOL_ARGUMENTS, **common)
    if status == 429 or limit == "rate":
        result = ProviderError(
            message,
            code=ProviderErrorCode.RATE_LIMIT,
            retryable=True,
            **common,
        )
        # Without a code the provider did not say whether it is a rate or a
        # quota: the UI says so instead of guessing.
        result.details["limit_kind"] = limit or "unknown"
        _note_reset(result, headers or {}, payload)
        return result
    if status >= 500 or status in (409, 425):
        return ProviderError(message, code=ProviderErrorCode.SERVER_ERROR, retryable=True, **common)
    return ProviderError(message, code=ProviderErrorCode.SERVER_ERROR, **common)


def _not_offered(detail: str, *, model: str, **common: Any) -> ProviderError:
    """The model is what is wrong, in plain words and with the way out."""
    result = ProviderError(
        f"The provider says it does not offer the model {model!r}{detail}",
        code=ProviderErrorCode.MODEL_NOT_FOUND,
        hint=(
            f"Test it (`rinari models test {model}`) or choose another model "
            "(`rinari models list`)."
        ),
        model=model,
        **common,
    )
    # What tells it from an address that answered 404 for its own reasons.
    result.details.update(model_missing=True, actions=["test", "choose_another"])
    return result


def classify_stream_error(raw: Any, *, model: str | None = None) -> ProviderError:
    """An error the provider sent inside an SSE stream, on the same taxonomy.

    The response had already started with a 200, so the error's own code, type
    or number says which status it stands for: a refused request, a rejected
    key or a missing model is final, as when it comes before the stream. Taken
    for a cut stream it was asked again three times and then given, with the
    whole conversation, to the fallback provider. What says none of that stays
    a cut stream. Its words are in the message, as those of an HTTP error: the
    whole object is not kept, since it may quote what it was sent.
    """
    if isinstance(raw, dict):
        source = raw
    elif isinstance(raw, str):
        source = {"message": raw}
    else:
        source = {}
    fields = _safe_error_fields({"error": source} if source else None)
    message, error_type, error_code = fields
    limit = _limit_kind(error_code, error_type)
    said = _status_said(source, error_code, error_type)
    status = said
    if said != 429 and (_names_context(error_code, error_type) or _says_context_overflow(message)):
        status = 400
    elif said is None and (limit == "quota" or _says_no_credit(message, None)):
        status = 402
    elif said is None and limit == "rate":
        status = 429
    if status is None:
        lead = "Provider reported a stream failure"
        result = ProviderError(
            f"{lead}: {message}" if message else "Provider reported stream failure",
            code=ProviderErrorCode.STREAM_INTERRUPTED,
            retryable=False,
            model=model,
        )
    else:
        result = _classify(
            status,
            "Provider reported a stream failure" if message else "Provider reported stream failure",
            fields,
            payload={"error": source},
            model=model,
        )
        if said is not None and said < 500:
            result.details["http_status"] = said
        if result.details.get("refused") == "route":
            # The answer had started: what is not there is something else it asked for.
            result.details["refused"], result.hint = "request", None
    if error_type:
        result.details["provider_error_type"] = error_type
    if error_code:
        result.details["provider_response_code"] = error_code
    return result


T = TypeVar("T")

# §6.4: retry with backoff for 429 / 5xx / reset / temporary timeout —
# only when no ambiguous final response was produced (clean failure).
RETRYABLE_MODEL_CODES = frozenset(
    {
        ProviderErrorCode.RATE_LIMIT,
        ProviderErrorCode.SERVER_ERROR,
        ProviderErrorCode.TIMEOUT,
        ProviderErrorCode.MODEL_UNAVAILABLE,
    }
)


def invoke_with_retry(
    fn: Callable[[], T],
    *,
    attempts: int = 3,
    base_delay_s: float = 1.0,
    max_delay_s: float = 30.0,
    sleep: Callable[[float], None] = time.sleep,
    allowance: Any = None,
    cancellation: Any = None,
) -> T:
    """Run a model call, retrying transient provider failures with backoff.

    A wait that the provider asks for is respected whole, and counts as the
    several it takes the place of: one that does not fit ends the call instead
    of asking too soon. One that another call was told (`held`) is respected only
    when it is short (see patience.py). `allowance` is that of the whole answer. Once
    cancelled, nobody waits for the answer and it is not asked for again.
    """
    delay = base_delay_s
    waits = max(1, attempts) - 1
    while True:
        try:
            return fn()
        except ProviderError as exc:
            wait = exc.retry_after if exc.retry_after is not None else delay
            cost = max(1, math.ceil(wait / max_delay_s))
            again = exc.retryable and exc.error_code in RETRYABLE_MODEL_CODES
            fits = cost <= waits and (allowance is None or allowance.fits(wait))
            if exc.details.get("held") and not allowance.insists and not (fits and cost == 1):
                allowance.insists = True
                continue
            if not again or not fits:
                raise
            waits -= cost
            if allowance is not None:
                allowance.spend(wait)
            sleep(wait + exc.spread_s)
            if getattr(cancellation, "cancelled", False):
                raise
            delay = min(delay * 2.0, max_delay_s)
