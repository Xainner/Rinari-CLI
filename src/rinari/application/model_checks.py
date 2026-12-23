"""What a test of a model finds out, one thing at a time (0.4.6).

«It works», or its error, was all a test said. Whoever read it could not tell a
server that is down from a key that was refused, nor a model that answers from
one that also calls tools, and a model that makes pictures failed because it
does not hold a conversation. Each thing is told apart here, with why.

A model that writes is asked one short thing, with one tool on offer. One whose
answers are works in themselves (a picture, a voice, a video, embeddings) is
never asked for one: each is charged. What its provider's list tells is what can
be known without that.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import httpx

from rinari.application.model_catalog import why_no_list
from rinari.application.model_selection import outputs
from rinari.models.types import ChatMessage, ModelRequest, StopReason, ToolSchema, answered
from rinari.providers.adapters.base import ESTIMATED
from rinari.providers.errors import ProviderErrorCode, failure_kind
from rinari.providers.patience import Allowance
from rinari.providers.registry import adapter_for
from rinari.shared.errors import (
    AuthenticationRequiredError,
    NetworkError,
    ProviderModelError,
)

if TYPE_CHECKING:
    from rinari.application.model_service import ModelService
    from rinari.application.provider_service import ProviderService
    from rinari.storage.records import ModelRecord

YES = "yes"
NO = "no"
#: It was asked, and nothing that came back settles it.
UNKNOWN = "unknown"
NOT_TRIED = "not_tried"

#: What a test looks at, in the order it gets there.
THINGS = ("reached", "signed_in", "listed", "answered", "tools")

#: What a model makes, as a word for the clients and as one to read. Only the
#: first is asked for anything.
TEXT = ("text", "text")
_OTHER = ("other", "something other than text")
_MAKES = {
    "image": ("image", "pictures"),
    "images": ("image", "pictures"),
    "audio": ("audio", "sound"),
    "speech": ("audio", "sound"),
    "video": ("video", "video"),
    "embedding": ("embedding", "embeddings"),
    "embeddings": ("embedding", "embeddings"),
}

#: A tool of no use, without arguments: whether it is called is all that counts.
TOOL = ToolSchema(
    name="confirm",
    description="Confirms that this test arrived.",
    parameters={"type": "object", "properties": {}},
)
#: Room for a model that thinks before it calls. The answer itself is a few tokens.
ROOM = 256

#: The statuses of a request refused for what it asks. A 500 can be one: some
#: servers that run the model themselves answer it to a request with tools.
_MAY_BE_THE_TOOL = frozenset({400, 404, 410, 422, 500})
#: Failures about something else, whatever their status.
_NOT_THE_TOOL = frozenset(
    {
        ProviderErrorCode.AUTH,
        ProviderErrorCode.QUOTA_EXHAUSTED,
        ProviderErrorCode.RATE_LIMIT,
        ProviderErrorCode.TIMEOUT,
    }
)


@dataclass(frozen=True, slots=True)
class Check:
    """What came of one thing, and why: a word, or the kind of the failure."""

    result: str
    reason: str


@dataclass(frozen=True, slots=True)
class Found:
    """What came of a test."""

    purpose: str
    #: The model answered.
    ok: bool
    detail: str
    checks: dict[str, Check]
    #: The model itself was asked. Without it nothing was learned of its calls.
    called: bool = False
    #: The kind of what stopped it, None when nothing did.
    error: str | None = None
    #: The provider said that it does not offer the model.
    gone: bool = False

    @property
    def asked(self) -> bool:
        """Whether anything went out to the provider."""
        return self.checks["reached"].result != NOT_TRIED

    @property
    def failed(self) -> bool:
        """Whether something is wrong, apart from the tools: a model that calls
        none is fine for what does not need them."""
        return self.error is not None or self.checks["listed"].result == NO

    def kept(self, at: str) -> dict[str, Any]:
        """The way it is saved and the clients read it."""
        return {
            "at": at,
            "ok": self.ok,
            "purpose": self.purpose,
            "checks": {
                thing: {"result": check.result, "reason": check.reason}
                for thing, check in self.checks.items()
            },
        }


def _checks(rest: str, **known: Check) -> dict[str, Check]:
    """Every thing, in order. What is not in `known` was not tried, for `rest`."""
    return {thing: known.get(thing) or Check(NOT_TRIED, rest) for thing in THINGS}


#: What a model whose answers are works was not asked.
_NOT_ASKED = {
    "answered": Check(NOT_TRIED, "would_be_charged"),
    "tools": Check(NOT_TRIED, "would_be_charged"),
}


class ModelTest:
    """One test of one model."""

    def __init__(
        self,
        models: ModelService,
        providers: ProviderService,
        client: httpx.Client | None,
        model: ModelRecord,
        session_id: str,
    ) -> None:
        self._models = models
        self._providers = providers
        self._client = client
        self._model = model
        #: Some providers refuse a call that belongs to no conversation.
        self._session_id = session_id
        self._provider = provider = providers.get(model.provider_id)
        external = provider.auth_method == "external-cli"
        #: Nothing can be asked: the owner turned it off.
        self._off = not provider.enabled or (external and not providers.external_runtimes_enabled())
        #: There is something to sign in with.
        self._signs_in = (
            external
            or provider.auth_method == "oauth"
            or providers.credential_ref(provider) is not None
        )

    def run(self) -> Found:
        said = outputs(self._provider, self._model)
        # One that nothing says anything of is taken for a model that writes.
        if said is None or "text" in said:
            return self._ask()
        return self._look(*next((_MAKES[kind] for kind in said if kind in _MAKES), _OTHER))

    # -- a model that writes ---------------------------------------------------

    def _ask(self) -> Found:
        """One call that offers a tool tells whether the model answers and
        whether it calls tools. When that one is refused, or nothing comes back,
        one more without the tool tells which of the two it was."""
        from rinari.models.router import _resolve_transport

        tools: Check | None = None
        try:
            response, seconds = self._call(
                "This is a test. Call the tool `confirm` now. "
                "If you cannot call tools, reply with OK.",
                TOOL,
            )
            if not answered(response):
                tools = Check(NO, "empty")
        except Exception as exc:
            if not _may_be_the_tool(exc):
                return self._stopped(exc)
            tools = Check(NO, "refused")
        if tools is not None:
            try:
                response, seconds = self._call("Reply with OK.")
            except Exception as exc:
                return self._stopped(exc)
        if not answered(response):
            # A reply with no text, no tokens and no reasoning is no proof the
            # model works: an endpoint can return an empty 200.
            return Found(
                purpose="text",
                ok=False,
                detail="the model returned an empty reply (no text, no reasoning, no tokens)",
                checks=_checks(
                    "no_answer",
                    reached=Check(YES, "responded"),
                    signed_in=self._accepted(),
                    answered=Check(NO, "EMPTY_RESPONSE"),
                ),
                called=True,
                error="EMPTY_RESPONSE",
            )
        tools = tools or _called(response)
        protocol = _resolve_transport(self._provider, self._models.resolve(self._model.id))
        return Found(
            purpose="text",
            ok=True,
            detail=f"works · {protocol} protocol · {seconds:.1f} s · {_TOOLS_SAID[tools.reason]}",
            checks=_checks(
                "not_needed",
                reached=Check(YES, "responded"),
                signed_in=self._accepted(),
                answered=Check(YES, "replied"),
                tools=tools,
            ),
            called=True,
        )

    def _call(self, text: str, *tools: ToolSchema) -> tuple[Any, float]:
        from rinari.models.router import ModelRouter

        router = ModelRouter(self._providers, self._models, http_client=self._client, check=None)
        request = ModelRequest(
            model=self._model.provider_model_id,
            messages=(ChatMessage.user(text),),
            tools=tools,
            max_tokens=ROOM,
            session_id=self._session_id,
            allowance=Allowance(),
        )
        # Somebody wants to know now, whatever wait another call was told.
        request.allowance.insists = True
        started = time.monotonic()
        response = router.invoke(self._provider, self._model.id, request)
        return response, time.monotonic() - started

    # -- a model whose answers are works ---------------------------------------

    def _look(self, purpose: str, makes: str) -> Found:
        """What its provider's list tells, without asking the model for anything."""
        made = f"it makes {makes}, so it was not asked for any: that is charged"
        try:
            update = self._models.catalog.refresh(self._provider.id)
        except Exception as exc:
            return self._no_list(exc, purpose, made)
        if update.coverage == ESTIMATED:
            # Names from the documentation: nobody was asked.
            checks = _checks("documented_names")
        else:
            checks = _checks(
                "not_told",
                reached=Check(YES, "responded"),
                signed_in=self._accepted_for_the_list(),
                listed=self._listed(),
            )
        said = (_LIST_SAID.get((thing, check.result)) for thing, check in checks.items())
        return Found(
            purpose=purpose,
            ok=False,
            detail=" · ".join((made, *filter(None, said))),
            checks={**checks, **_NOT_ASKED},
        )

    def _no_list(self, exc: Exception, purpose: str, made: str) -> Found:
        stopped = self._stopped(exc)
        checks = {**stopped.checks, **_NOT_ASKED}
        if checks["reached"].result != NO and checks["signed_in"].result != NO and stopped.asked:
            checks["listed"] = Check(UNKNOWN, why_no_list(exc))
        return replace(
            stopped,
            purpose=purpose,
            detail=f"{made} · {stopped.detail}"[:300],
            checks=checks,
            called=False,
            gone=False,
        )

    def _listed(self) -> Check:
        listed = self._models.resolve(self._model.id).listed
        if listed is None:
            return Check(UNKNOWN, "partial_list")
        return Check(YES, "listed") if listed else Check(NO, "unlisted")

    def _accepted_for_the_list(self) -> Check:
        """A list that came with the sign-in proves that it was accepted when the
        provider refuses the same question without it: many give it to anybody."""
        if not self._signs_in:
            return self._accepted()
        try:
            adapter_for(self._provider, self._client).listing(None, self._provider.endpoint)
        except Exception as exc:
            refused = failure_kind(exc) == ProviderErrorCode.AUTH
            return self._accepted() if refused else self._sign_in_not_told()
        return Check(UNKNOWN, "public_list")

    # -- the sign-in and what fails --------------------------------------------

    def _accepted(self) -> Check:
        return Check(YES, "accepted") if self._signs_in else Check(NOT_TRIED, "not_needed")

    def _sign_in_not_told(self) -> Check:
        return Check(UNKNOWN, "not_told") if self._signs_in else Check(NOT_TRIED, "not_needed")

    def _stopped(self, exc: Exception) -> Found:
        """A test that a failure ended: how far it got. What comes after the
        thing that failed was not tried."""
        kind = failure_kind(exc)
        details = getattr(exc, "details", None) or {}
        sent = (
            isinstance(exc, (ProviderModelError, NetworkError))
            and details.get("credential") is None
            and not self._off
        )
        if self._off:
            checks = _checks("provider_off")
        elif details.get("credential") is not None:
            # A provider of the owner's library, whose key did not travel.
            checks = _checks("not_signed_in", signed_in=Check(NO, "no_credential"))
        elif isinstance(exc, AuthenticationRequiredError):
            checks = _checks("not_signed_in", signed_in=Check(NO, kind))
        elif not sent:
            checks = _checks("stopped_here")
        elif kind == ProviderErrorCode.AUTH:
            told = details.get("http_status") is not None
            checks = _checks(
                "not_signed_in",
                reached=Check(YES, "responded") if told else Check(UNKNOWN, "not_told"),
                signed_in=Check(NO, kind),
            )
        elif _never_arrived(exc) or kind == "ROUTE_NOT_FOUND":
            checks = _checks("not_reached", reached=Check(NO, kind))
        else:
            checks = _checks(
                "no_answer",
                reached=Check(UNKNOWN, kind) if kind == "TIMEOUT" else Check(YES, "responded"),
                # What is left of a quota is told to whoever signed in. A server
                # that fails, or that refuses a request, says nothing of it.
                signed_in=self._accepted()
                if kind == ProviderErrorCode.QUOTA_EXHAUSTED
                else self._sign_in_not_told(),
                answered=Check(NO, kind),
            )
        return Found(
            purpose="text",
            ok=False,
            detail=str(getattr(exc, "message", exc))[:300],
            checks=checks,
            called=sent,
            error=kind,
            gone=bool(details.get("model_missing")),
        )


_TOOLS_SAID = {
    "called": "calls tools",
    "garbled": "calls tools with arguments that cannot be read",
    "not_called": "did not call the tool it was offered",
    "cut": "ran out of room before calling the tool it was offered",
    "refused": "takes no tools",
    "empty": "answers nothing when it is offered a tool",
}
_LIST_SAID = {
    ("reached", YES): "its provider answers",
    ("reached", NOT_TRIED): "its provider gives no list to look at",
    ("signed_in", YES): "it accepts the sign-in",
    ("signed_in", UNKNOWN): "its list says nothing of the sign-in",
    ("listed", YES): "it lists the model",
    ("listed", NO): "it does not list the model",
    ("listed", UNKNOWN): "it gave no whole list to look for the model in",
}


def _called(response: Any) -> Check:
    """What a reply to a request with a tool says of its use of tools."""
    if response.tool_calls:
        garbled = all(call.arguments_invalid for call in response.tool_calls)
        return Check(NO, "garbled") if garbled else Check(YES, "called")
    if response.stop_reason is StopReason.MAX_TOKENS:
        return Check(UNKNOWN, "cut")
    return Check(NO, "not_called")


def _may_be_the_tool(exc: Exception) -> bool:
    return (
        isinstance(exc, ProviderModelError)
        and not exc.details.get("model_missing")
        and exc.details.get("http_status") in _MAY_BE_THE_TOOL
        and failure_kind(exc) not in _NOT_THE_TOOL
    )


def _never_arrived(exc: Exception) -> bool:
    """Whether nothing of the provider was reached: a call that waited for its
    answer in vain, or one that was cut, may have got there."""
    if not isinstance(exc, NetworkError):
        return False
    if exc.details.get("kind") == "TIMEOUT":
        return isinstance(exc.__cause__, httpx.ConnectTimeout)
    return exc.details.get("kind") is None
