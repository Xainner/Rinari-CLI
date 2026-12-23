"""Which saved models can be chosen, why, and which may be picked unasked (0.4.6).

Being saved was enough. A model its provider had dropped could be made the
active one, start every new conversation or take over a failed turn, and each
client guessed by its name whether a model could hold a conversation. One rule
answers now for every path, from what is kept of each model: what the
provider's list says of it, and how its last real calls went.

Choosing is not calling. A conversation keeps the model it has and sending
tries it: that a list leaves a model out is no proof that it fails.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rinari.providers.adapters.base import ESTIMATED
from rinari.providers.metadata import effective_metadata, tools_seen
from rinari.shared.errors import ModelNotListedError, ProviderDisabledError
from rinari.storage.records import ModelRecord, ProviderRecord

if TYPE_CHECKING:
    from rinari.application.context import AppContext

# What a model is wanted for.
CHAT = "chat"
SUBAGENT = "subagent"
FALLBACK = "fallback"
AUXILIARY = "auxiliary"
VISION = "vision"
IMAGE = "image"

# What is known of a model, in one word for the clients.
LISTED = "listed"
#: No whole list settles it, but it has answered.
ANSWERED = "answered"
#: The provider leaves it out of its list and it has answered since.
WORKS_UNLISTED = "works_unlisted"
#: Added by hand, a documented name, or left out by a list that is not whole.
NOT_VERIFIED = "not_verified"
#: The provider listed it, no longer does, and nothing says it still answers.
UNLISTED = "unlisted"
PROVIDER_OFF = "provider_off"

_VERIFIED = frozenset({LISTED, ANSWERED, WORKS_UNLISTED})
#: What Rinari may start with when nobody has chosen. One that only works off
#: the list stays where it was chosen on purpose.
_AUTOMATIC = frozenset({LISTED, ANSWERED, NOT_VERIFIED})
_REFUSED = frozenset({UNLISTED, PROVIDER_OFF})
#: What the owner can do about each: `test` the model, `refresh` the list,
#: `choose_another`, `enable_provider`.
_ACTIONS: dict[str, tuple[str, ...]] = {
    WORKS_UNLISTED: ("test",),
    NOT_VERIFIED: ("test", "refresh"),
    UNLISTED: ("test", "choose_another"),
    PROVIDER_OFF: ("enable_provider", "choose_another"),
}
_ROUTES = frozenset({"chat", "responses", "anthropic", "google", "claude-cli"})


@dataclass(frozen=True, slots=True)
class Choice:
    """Whether a model can be chosen, why, and what the owner can do about it."""

    selectable: bool
    reason: str
    #: Its provider lists it, or it has answered a real call.
    verified: bool
    actions: tuple[str, ...] = ()
    #: Whether it serves for what it is wanted for. None: nothing says.
    serves: bool | None = None

    @property
    def usable(self) -> bool:
        """Whether Rinari works with it where the owner put it: a role, a default."""
        return self.selectable and self.serves is not False


def answers(model: ModelRecord) -> bool:
    """Whether it answered a real call, and has since its provider stopped
    listing it. A list can be wrong about a model. An answer cannot."""
    if model.answered_at is None:
        return False
    return model.unlisted_at is None or model.answered_at > model.unlisted_at


def standing(ctx: AppContext, model: ModelRecord, provider: ProviderRecord | None) -> str:
    """What is known of a model, whatever it is wanted for."""
    if provider is None or not provider.enabled:
        return PROVIDER_OFF
    if model.listed or _listed_before(ctx, model):
        return LISTED
    if answers(model):
        return WORKS_UNLISTED if model.listed is False else ANSWERED
    if model.listed is False and model.listed_at is not None and model.origin != "manual":
        return UNLISTED
    return NOT_VERIFIED


def _listed_before(ctx: AppContext, model: ModelRecord) -> bool:
    """A profile from before this was kept: the last list named it, and nothing
    read since says otherwise. Documented names are no list."""
    if model.listed is not None or model.availability != "available" or model.origin == ESTIMATED:
        return False
    return ctx.catalog_repo.state(model.provider_id).coverage != ESTIMATED


def choice(
    ctx: AppContext, model: ModelRecord, provider: ProviderRecord | None, use: str = CHAT
) -> Choice:
    """The rule, for one model and what it is wanted for."""
    reason = standing(ctx, model, provider)
    return Choice(
        selectable=reason not in _REFUSED,
        reason=reason,
        verified=reason in _VERIFIED,
        actions=_ACTIONS.get(reason, ()),
        serves=uses(provider, model)[use] if provider is not None else None,
    )


def described(
    ctx: AppContext,
    model: ModelRecord,
    provider: ProviderRecord,
    *,
    facts: dict[str, Any] | None = None,
    seen: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The rule for every use at once, the way the clients read it. `seen` are
    the vision settings, where the owner says what each model sees."""
    from rinari.application.vision import model_vision

    reason = standing(ctx, model, provider)
    facts = effective_metadata(provider, model) if facts is None else facts
    sees, _said_by = model_vision(seen or {}, model.id, facts.get("vision"))
    return {
        "selectable": reason not in _REFUSED,
        "selection": {
            "reason": reason,
            "verified": reason in _VERIFIED,
            "actions": list(_ACTIONS.get(reason, ())),
            "uses": uses(provider, model, facts=facts, sees=sees),
        },
    }


def selectable(ctx: AppContext, model: ModelRecord, provider: ProviderRecord | None) -> bool:
    """Whether it can be chosen, or stay where it was put, whatever it serves for."""
    return standing(ctx, model, provider) not in _REFUSED


def require_selectable(
    ctx: AppContext, model: ModelRecord, provider: ProviderRecord | None
) -> None:
    """Refuse a new choice of a model that is gone, saying the way out.

    Never for one already in use: whoever picks what it had keeps it."""
    reason = standing(ctx, model, provider)
    if reason == PROVIDER_OFF:
        alias = provider.alias if provider is not None else model.provider_id
        raise ProviderDisabledError(model.provider_id, alias, model.alias)
    if reason == UNLISTED:
        raise ModelNotListedError(
            model.id,
            model.alias,
            provider.id,
            provider.alias,
            actions=_ACTIONS[UNLISTED],
            since=model.unlisted_at,
        )


def uses(
    provider: ProviderRecord,
    model: ModelRecord,
    *,
    facts: dict[str, Any] | None = None,
    sees: bool | None = None,
) -> dict[str, bool | None]:
    """What a model serves for: True or False when something says it, else None.

    `sees` is what the owner declared of its vision, which outranks the rest.
    None leaves the guess to whoever asks. Only the kind of output rules a
    model out of a conversation: a public catalog that says «no tools» is
    often behind, and describes a model that only makes embeddings the same
    way."""
    facts = effective_metadata(provider, model) if facts is None else facts
    makes = outputs(provider, model, facts)
    tools = _calls_tools(model, facts)
    if model.answered_at is not None:
        # Every call and every test asks for text.
        writes: bool | None = True
    elif not _has_route(provider, model, facts):
        writes = False
    else:
        writes = None if makes is None else "text" in makes
    talks = False if writes is False else True if tools or model.answered_at else None
    works = False if writes is False else tools
    return {
        CHAT: talks,
        SUBAGENT: works,
        FALLBACK: works,
        AUXILIARY: talks,
        VISION: _flag(facts.get("vision") if sees is None else sees),
        IMAGE: None if makes is None else "image" in makes,
    }


def _calls_tools(model: ModelRecord, facts: dict[str, Any]) -> bool | None:
    """A test whose request was refused for its tools rules it out, unless the owner
    says that it has them. That it did not call the one it was offered settles
    nothing: the server took it."""
    declared = _flag((model.capabilities or {}).get("tool_calls"))
    if declared is None and tools_seen(model).get("reason") == "refused":
        return False
    return _flag(facts.get("tool_calls"))


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def outputs(
    provider: ProviderRecord, model: ModelRecord, facts: dict[str, Any] | None = None
) -> list[Any] | None:
    """What a model makes: text, image, audio... None: nothing says.

    What the provider's own list says goes before the public catalog."""
    listed = ((model.settings or {}).get("discovered_capabilities") or {}).get("output_modalities")
    if listed:
        return listed
    facts = effective_metadata(provider, model) if facts is None else facts
    said = facts.get("advertised_modalities")
    kinds = said.get("output") if isinstance(said, dict) else None
    return kinds if isinstance(kinds, list) and kinds else None


def _has_route(provider: ProviderRecord, model: ModelRecord, facts: dict[str, Any]) -> bool:
    if provider.auth_method == "external-cli":
        return True
    return ((model.settings or {}).get("transport") or facts.get("transport", "chat")) in _ROUTES


def first_choice(
    ctx: AppContext, provider: ProviderRecord, models: Iterable[ModelRecord] | None = None
) -> ModelRecord | None:
    """The model to start with when the owner has not said which.

    One that its provider lists or that has answered goes before one that
    nothing vouches for, and then one known to use tools: the first of a list
    can be a model that makes images."""
    best: tuple[tuple[bool, int], ModelRecord] | None = None
    for model in ctx.model_repo.list(provider.id) if models is None else models:
        reason, served = standing(ctx, model, provider), uses(provider, model)
        if reason not in _AUTOMATIC or served[CHAT] is False:
            continue
        rank = (reason not in _VERIFIED, (True, None, False).index(served[SUBAGENT]))
        if best is None or rank < best[0]:
            best = (rank, model)
    return best[1] if best else None
