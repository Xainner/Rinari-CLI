"""The one way a provider's list of models is read and applied (0.4.6).

Automatic discovery and the refresh button each had their own. The first only
added models: a context window that changed never reached one already saved. The
second counted every model it found gone, each time, as if it were news. Both
come through here. A provider is asked once at a time, its answer goes in with
one transaction, and what really changed is told once, after it.
"""

from __future__ import annotations

import contextlib
import json
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from rinari.application.model_selection import answers, first_choice, standing
from rinari.providers.adapters.base import (
    COMPLETE,
    ESTIMATED,
    PARTIAL,
    DiscoveredModel,
    ModelListing,
    UnreadableModelList,
)
from rinari.providers.errors import ProviderErrorCode, failure_kind
from rinari.shared.clock import now_iso
from rinari.shared.errors import ConflictError
from rinari.storage.records import ModelRecord, ProviderRecord

if TYPE_CHECKING:
    from rinari.application.context import AppContext
    from rinari.application.provider_service import ProviderService

#: An answer that came too late to count is asked for again this once.
ATTEMPTS = 2
#: A provider that says it has no such model gets its list read again, unless it
#: was read less than this ago.
REREAD_AFTER_S = 600
#: Notes about an answer, not something it says of the model.
_ABOUT_THE_ANSWER = frozenset({"updated_at", "source"})


@dataclass(frozen=True, slots=True)
class Changes:
    """What one answer really changed, by model ID."""

    new: tuple[str, ...] = ()
    #: The provider listed them and no longer does.
    unlisted: tuple[str, ...] = ()
    recovered: tuple[str, ...] = ()
    #: The provider says something else of them: a context window, vision...
    changed: tuple[str, ...] = ()

    def ids(self) -> dict[str, list[str]]:
        return {
            "new": list(self.new),
            "unlisted": list(self.unlisted),
            "recovered": list(self.recovered),
            "changed": list(self.changed),
        }

    def counts(self) -> dict[str, int]:
        return {kind: len(ids) for kind, ids in self.ids().items()}


@dataclass(frozen=True, slots=True)
class CatalogUpdate:
    """One provider's list, read and applied."""

    provider: ProviderRecord
    listing: ModelListing
    changes: Changes = field(default_factory=Changes)
    #: Aliases of the new models.
    added: tuple[str, ...] = ()
    # Totals of the saved models, not news.
    saved: int = 0
    still_available: int = 0
    marked_unavailable: int = 0
    revision: int = 0
    #: Whether a client that shows the models has something to reload.
    news: bool = False
    #: Which setup of the provider answered, and which of its queries this was.
    generation: int = 0
    query: int = 0

    @property
    def coverage(self) -> str:
        return self.listing.coverage

    @property
    def detail(self) -> str:
        return self.listing.detail


def hidden_models(ctx: AppContext, provider_id: str) -> list[str]:
    """The provider model IDs the owner took out: nothing saves them on its own."""
    raw = ctx.config_repo.get(f"models.hidden.{provider_id}")
    try:
        value = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def free_alias(ctx: AppContext, provider_id: str, wanted: str) -> str:
    alias, n = wanted, 2
    while ctx.model_repo.get_by_alias(provider_id, alias) is not None:
        alias, n = f"{wanted}-{n}", n + 1
    return alias


def why_no_list(exc: BaseException) -> str:
    """The kind of a query that gave no list. A 404 is about the list: the
    provider has none at that address. No model is in question."""
    kind = failure_kind(exc)
    return UnreadableModelList.error_code if kind == ProviderErrorCode.MODEL_NOT_FOUND else kind


def was_offered(model: ModelRecord) -> bool:
    """Whether the provider was offering it, as far as the last answer told.

    A profile from before this was kept says it with its `availability`, and one
    added by hand was never offered: leaving it out is no news."""
    if model.listed is not None:
        return model.listed
    if model.availability == "unknown":
        return model.listed_at is not None
    return model.availability == "available"


def _epoch(said: str | None) -> float:
    return datetime.fromisoformat(said).timestamp() if said else 0.0


def _in_the_background(run: Callable[[], None]) -> None:
    threading.Thread(target=run, name="rinari-model-list", daemon=True).start()


def _turned(model: ModelRecord, kind: str, error: str | None, gone: bool) -> bool:
    """Whether a call changes a model for whoever chooses one."""
    if kind == "test" and (model.check_at is None or model.check_error != error):
        return True
    return answers(model) if gone else error is None and not answers(model)


class _Flight:
    """A query on its way, and what those who wait for it asked for."""

    __slots__ = ("add_new", "done", "error", "learn", "update")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.add_new = False
        self.learn = False
        self.update: CatalogUpdate | None = None
        self.error: BaseException | None = None


class ModelCatalog:
    def __init__(
        self,
        ctx: AppContext,
        providers: ProviderService,
        *,
        read: Callable[[ProviderRecord], ModelListing],
        learn: Callable[[ProviderRecord, list[str]], None],
    ) -> None:
        self._ctx = ctx
        self._providers = providers
        self._read = read
        self._learn = learn
        self._lock = threading.Lock()
        self._flights: dict[tuple[str, int], _Flight] = {}
        #: When each provider's list was last set to be read again (`_reread`).
        self._reading: dict[str, float] = {}
        #: Called after the commit with the reason, the provider and what else
        #: `models.changed` says.
        self.on_changed: Callable[[str, ProviderRecord, dict[str, Any]], None] | None = None
        #: Runs what nobody waits for.
        self.later: Callable[[Callable[[], None]], None] = _in_the_background

    def tell(self, reason: str, provider: ProviderRecord, **details: Any) -> None:
        if self.on_changed is not None:
            self.on_changed(reason, provider, details)

    def generation(self, provider_id: str) -> int:
        return self._ctx.catalog_repo.state(provider_id).generation

    def note_check(
        self,
        model_id: str,
        generation: int,
        *,
        kind: str,
        error: str | None = None,
        gone: bool = False,
    ) -> None:
        """Keep how a real call to a model went, unless its provider was set up
        another way meanwhile. It never raises: the call is what matters.

        Only what changes the model for whoever chooses is told: that it answers
        for the first time (or since it left the list), or that a test went
        another way than the last. A failing call is kept and not told, or every
        busy minute of a provider would reload the lists of every window."""

        def keep(model: ModelRecord) -> bool:
            at = now_iso(self._ctx.clock)
            self._ctx.model_repo.note_check(model.id, kind=kind, at=at, error=error, gone=gone)
            return _turned(model, kind, error, gone)

        self._note(model_id, generation, keep, gone)

    def note_test(
        self,
        model_id: str,
        generation: int,
        found: dict[str, Any],
        *,
        called: bool,
        error: str | None = None,
        gone: bool = False,
    ) -> None:
        """Keep what a test found of each thing, on the same terms. With `called`
        the model itself was asked, and it is its last call too. The same found
        again is only a new date."""

        def keep(model: ModelRecord) -> bool:
            repo = self._ctx.model_repo
            repo.save_test(model.id, found)
            told = {**(model.last_test or {}), "at": None} != {**found, "at": None}
            if called:
                repo.note_check(model.id, kind="test", at=found["at"], error=error, gone=gone)
                told |= _turned(model, "test", error, gone)
            return told

        self._note(model_id, generation, keep, gone)

    def _note(
        self, model_id: str, generation: int, keep: Callable[[ModelRecord], bool], gone: bool
    ) -> None:
        ctx = self._ctx
        with contextlib.suppress(Exception):
            with ctx.db.transaction():
                model = ctx.model_repo.get(model_id)
                if model is None or self.generation(model.provider_id) != generation:
                    return
                told = keep(model)
                if told:
                    provider = ctx.provider_repo.get(model.provider_id)
                    ctx.catalog_repo.changed()
            if told:
                self.tell("checked", provider, model_id=model.id)
            if gone:
                self._reread(model.provider_id)

    def _reread(self, provider_id: str) -> None:
        """The provider says that it does not have a model it was asked for: what
        it offers is not what is saved. Its list is read again, only its own, and
        whoever made the call does not wait for it."""
        ctx = self._ctx
        with self._lock:
            now = ctx.clock.now()
            read = _epoch(ctx.catalog_repo.state(provider_id).checked_at)
            if now - max(read, self._reading.get(provider_id, 0.0)) < REREAD_AFTER_S:
                return
            self._reading[provider_id] = now

        def read_again() -> None:
            with contextlib.suppress(Exception):
                self.refresh(provider_id, wait=False)

        self.later(read_again)

    def refresh(
        self, provider_id: str, *, add_new: bool = False, learn: bool = False, wait: bool = True
    ) -> CatalogUpdate | None:
        """Ask a provider for its models and apply its answer.

        Whoever asks while the same provider is being asked gets that answer,
        or None at once with `wait=False`: a turn does not wait for another's
        query.
        `add_new` saves the models that are not saved yet. `learn` brings the
        public catalog up to date first when it does not know one of them.
        Raises when the provider did not answer with a list: what is saved
        stays as it was."""
        for _ in range(ATTEMPTS):
            # The setup before the provider: a change between both makes the
            # answer be thrown away, never applied to another setup.
            generation = self.generation(provider_id)
            provider = self._providers.get(provider_id)
            self._providers.ensure_enabled(provider)
            key = (provider.id, generation)
            with self._lock:
                flight = self._flights.get(key)
                leads = flight is None
                if flight is None:
                    flight = self._flights[key] = _Flight()
                flight.add_new |= add_new
                flight.learn |= learn
            if leads:
                self._fly(provider, key, flight)
            elif not wait:
                return None
            else:
                flight.done.wait()
            if flight.error is not None:
                raise flight.error
            if flight.update is not None:
                return flight.update
        raise ConflictError(
            f"The provider {provider.alias!r} changed while its models were being read",
            hint="Refresh its models again.",
        )

    def _fly(self, provider: ProviderRecord, key: tuple[str, int], flight: _Flight) -> None:
        ctx = self._ctx
        try:
            query = ctx.catalog_repo.next_query(provider.id)
            try:
                listing = self._confirmed(provider, self._read(provider))
            except Exception as exc:
                if self.generation(provider.id) != key[1]:
                    return  # The setup that failed is not the one in use any more.
                ctx.catalog_repo.note_failure(
                    provider.id, query, at=now_iso(ctx.clock), error=why_no_list(exc)
                )
                raise
            if flight.learn:
                self._learn(provider, [m.provider_model_id for m in listing.models])
            # Nobody else joins from here: what they ask for could come too late.
            self._close(key, flight)
            flight.update = self._apply(provider.id, key[1], query, listing, flight.add_new)
        except BaseException as exc:
            flight.error = exc
        finally:
            self._close(key, flight)
            flight.done.set()
        update = flight.update
        if update is None or not update.news:
            return
        others = update.changes.unlisted or update.changes.recovered or update.changes.changed
        self.tell(
            "refreshed" if others or not update.added else "added",
            update.provider,
            added={update.provider.alias: list(update.added)} if update.added else {},
            changes=update.changes.ids(),
            counts=update.changes.counts(),
        )

    def _close(self, key: tuple[str, int], flight: _Flight) -> None:
        with self._lock:
            if self._flights.get(key) is flight:
                del self._flights[key]

    def _confirmed(self, provider: ProviderRecord, listing: ModelListing) -> ModelListing:
        """An empty list is never complete: a server with nothing loaded yet
        answers with one, and it says nothing of the saved models."""
        listing = self._asked_twice(provider, listing)
        if listing.coverage == COMPLETE and not listing.models:
            return replace(listing, coverage=PARTIAL, detail="it listed no model")
        return listing

    def _asked_twice(self, provider: ProviderRecord, listing: ModelListing) -> ModelListing:
        """A whole list that drops every model at once is asked for again before
        it is believed: a server that is starting up may not name them yet."""
        if listing.coverage != COMPLETE:
            return listing
        named = {m.provider_model_id.casefold() for m in listing.models}
        offered = [m for m in self._ctx.model_repo.list(provider.id) if was_offered(m)]
        if not offered or any(m.provider_model_id.casefold() in named for m in offered):
            return listing
        try:
            again = self._read(provider)
        except Exception:
            again = None
        if again is not None and again.coverage == COMPLETE:
            return again
        return replace(
            listing,
            coverage=PARTIAL,
            detail="it dropped every model at once and could not confirm it",
        )

    def _apply(
        self, provider_id: str, generation: int, query: int, listing: ModelListing, add_new: bool
    ) -> CatalogUpdate | None:
        """The answer, in one transaction. None: it is about another setup, or a
        newer one arrived first."""
        ctx = self._ctx
        with ctx.db.transaction():
            provider = ctx.provider_repo.get(provider_id)
            state = ctx.catalog_repo.state(provider_id)
            if provider is None or not provider.enabled:
                return None
            if state.generation != generation or state.applied > query:
                return None
            saved = ctx.model_repo.list(provider_id)
            now = now_iso(ctx.clock)
            # Documented names add nothing to a list the provider already gave.
            idle = listing.coverage == ESTIMATED and state.complete_at is not None
            changes: dict[str, list[str]] = {"unlisted": [], "recovered": [], "changed": []}
            named = {m.provider_model_id: m for m in listing.models}
            recased = {} if idle else _recased(saved, named)
            still = gone = 0
            news = False
            for model in saved:
                was = standing(ctx, model, provider)
                renamed = model.id in recased
                if renamed:
                    model.provider_model_id = recased[model.id]
                if model.provider_model_id in named:
                    still += 1
                    if idle:
                        continue
                    kind, moved = _named(model, named[model.provider_model_id], listing, now)
                    if renamed:
                        kind, moved, model.updated_at = kind or "changed", True, now
                elif listing.coverage == COMPLETE:
                    gone += 1
                    if model.listed is False:
                        continue
                    kind, moved = _left_out(model, now)
                else:
                    continue
                ctx.model_repo.save_listing(model)
                news |= moved or standing(ctx, model, provider) != was
                if kind is not None:
                    changes[kind].append(model.id)
            added = [] if idle or not add_new else self._save_new(provider, saved, listing, now)
            ctx.catalog_repo.note_answer(provider_id, query, at=now, coverage=listing.coverage)
            news |= bool(added)
            revision = ctx.catalog_repo.changed() if news else ctx.catalog_repo.revision()
        from rinari.context import windows

        # The context resolver shares this answer instead of asking again, and
        # an explicit refresh never waits for its cache to expire.
        said = {} if idle else {m.provider_model_id: m.capabilities for m in listing.models}
        windows.remember(ctx, provider, said, generation)
        return CatalogUpdate(
            provider=provider,
            listing=listing,
            changes=Changes(
                new=tuple(model.id for model in added),
                **{kind: tuple(ids) for kind, ids in changes.items()},
            ),
            added=tuple(model.alias for model in added),
            saved=len(saved) + len(added),
            still_available=still + len(added),
            marked_unavailable=gone,
            revision=revision,
            news=news,
            generation=generation,
            query=query,
        )

    def _save_new(
        self, provider: ProviderRecord, saved: list[ModelRecord], listing: ModelListing, now: str
    ) -> list[ModelRecord]:
        ctx = self._ctx
        skip = {m.provider_model_id for m in saved} | set(hidden_models(ctx, provider.id))
        # Taken out by the owner under another casing of the same ID.
        once = _once_by_case(item.provider_model_id for item in listing.models)
        hidden = {i.casefold() for i in hidden_models(ctx, provider.id)}
        skip |= {once[i] for i in hidden if i in once}
        said = listing.coverage != ESTIMATED
        added = []
        for item in listing.models:
            if item.provider_model_id in skip:
                continue
            record = ModelRecord(
                id=ctx.ids.new("mdl"),
                alias=free_alias(ctx, provider.id, item.provider_model_id),
                provider_id=provider.id,
                provider_model_id=item.provider_model_id,
                settings={
                    "discovered_capabilities": dict(item.capabilities or {}),
                    "discovered_at": now,
                },
                capabilities=None,
                availability=item.availability,
                created_at=now,
                updated_at=now,
                origin=listing.origin,
                listed=True if said else None,
                listed_at=now if said else None,
            )
            ctx.model_repo.insert(record)
            added.append(record)
        if provider.default_model_id is None:
            # Not whichever comes first: that can be one that makes images.
            default = first_choice(ctx, provider, added)
            if default is not None:
                provider.default_model_id = default.id
                provider.updated_at = now
                ctx.provider_repo.update(provider)
        return added


def _once_by_case(ids: Iterable[str]) -> dict[str, str]:
    """The IDs no other one differs from only by case, by their folded form."""
    groups: dict[str, list[str]] = {}
    for model_id in ids:
        groups.setdefault(model_id.casefold(), []).append(model_id)
    return {key: same[0] for key, same in groups.items() if len(same) == 1}


def _recased(saved: list[ModelRecord], named: dict[str, DiscoveredModel]) -> dict[str, str]:
    """Saved models whose ID the list now writes in another case, and how.

    Only one to one: where two IDs differ by case alone they are two models."""
    ours, theirs = _once_by_case(m.provider_model_id for m in saved), _once_by_case(named)
    return {
        model.id: theirs[key]
        for model in saved
        if (key := model.provider_model_id.casefold()) in ours
        and key in theirs
        and theirs[key] != model.provider_model_id
    }


def _named(
    model: ModelRecord, item: DiscoveredModel, listing: ModelListing, now: str
) -> tuple[str | None, bool]:
    """The answer names it. Which change that is, and whether it says more of
    the model than the date."""
    said = listing.coverage != ESTIMATED
    back = said and model.availability == "unavailable" and model.listed_at is not None
    before = (model.settings or {}).get("discovered_capabilities") or {}
    # An entry that says nothing of its model leaves what it said last.
    announced = dict(item.capabilities or {}) or before
    differs = _said(announced) != _said(before)
    moved = back or differs or model.availability != item.availability
    model.settings = {
        **(model.settings or {}),
        "discovered_capabilities": announced,
        "discovered_at": now,
    }
    model.availability = item.availability
    if said:
        model.listed, model.listed_at, model.unlisted_at = True, now, None
    if moved:
        model.updated_at = now
    return "recovered" if back else "changed" if differs else None, moved


def _left_out(model: ModelRecord, now: str) -> tuple[str | None, bool]:
    """A whole list does not name it."""
    offered = was_offered(model)
    model.listed, model.unlisted_at = False, now
    moved = model.availability != "unavailable"
    if moved:
        model.availability = "unavailable"
        model.updated_at = now
    return "unlisted" if offered else None, moved


def _said(capabilities: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in capabilities.items() if k not in _ABOUT_THE_ANSWER}
