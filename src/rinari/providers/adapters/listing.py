"""Reading a provider's list of models: its shape and every one of its pages.

What comes out decides which saved models are gone, so nothing that is not the
whole list may pass for it. An answer without a list used to read as an empty
one and left every model of the provider unavailable, and a list in pages was
read up to the first.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from rinari.providers.adapters.base import (
    COMPLETE,
    PARTIAL,
    DiscoveredModel,
    ModelListing,
    UnreadableModelList,
)
from rinari.providers.adapters.http import (
    auth_failure,
    decode_json,
    provider_error,
    send_request,
)
from rinari.shared.errors import NetworkError, ProviderModelError

if TYPE_CHECKING:
    from rinari.providers.adapters.base import ProviderAdapter

#: A list that keeps offering another page is cut here, and is then partial.
MAX_PAGES = 100
#: Ways to say «there is more» that name the next page instead of saying
#: `has_more`. How to ask for it differs, so such a list is partial.
_NEXT_PAGE_FIELDS = ("next", "next_page", "next_page_token", "nextPageToken", "next_cursor")


def get_page(adapter: ProviderAdapter, secret: str | None, url: str) -> Any:
    """One answer of the provider, decoded, or its failure."""
    response = send_request(adapter.client(), "GET", url, headers=adapter._headers(secret))
    if response.status_code in (401, 403):
        raise auth_failure(response, url)
    if response.status_code >= 400:
        raise provider_error(response, url)
    return decode_json(response, url)


def announced(entry: Any, model_id: str) -> DiscoveredModel:
    """What an entry says about its model, in the shapes most providers use."""
    from rinari.context.windows import normalize

    return DiscoveredModel(provider_model_id=model_id, capabilities=normalize(entry) or None)


def openai_listing(
    adapter: ProviderAdapter, secret: str | None, endpoint: str | None
) -> ModelListing:
    """`GET /models` of an OpenAI-style endpoint, for chat and for Responses."""
    url = f"{adapter.base_url(endpoint, None)}/models"

    def fetch(cursor: str | None) -> Any:
        return get_page(adapter, secret, f"{url}?{urlencode({'after': cursor})}" if cursor else url)

    return read_pages(fetch, announced, url=url)


def read_pages(
    fetch: Callable[[str | None], Any],
    read: Callable[[Any, str], DiscoveredModel | None],
    *,
    url: str,
    key: str = "data",
    id_field: str = "id",
) -> ModelListing:
    """Every page of a provider's list, and whether that was all of it.

    `fetch(cursor)` answers one page, None being the first. `read(entry, id)`
    turns an entry into a model, or None for one the provider lists without
    offering it to this account.
    """
    found: dict[str, DiscoveredModel] = {}
    unreadable = 0
    cut = ""
    cursor: str | None = None
    asked: set[str] = set()
    for _ in range(MAX_PAGES):
        try:
            payload = fetch(cursor)
            entries = _entries(payload, url, key)
        except (NetworkError, ProviderModelError):
            if cursor is None:
                raise
            cut = "a later page could not be read"
            break
        last = None
        for entry in entries:
            model_id = _id_of(entry, id_field)
            if model_id is None:
                unreadable += 1
                continue
            last = model_id
            if model_id not in found and (model := read(entry, model_id)) is not None:
                found[model_id] = model
        more, cursor = _next_page(payload, last)
        if not more:
            break
        if cursor is None or cursor in asked:
            cut = "it says there are more models and not how to read them"
            break
        asked.add(cursor)
    else:
        cut = f"it has more than {MAX_PAGES} pages"
    if unreadable and not found:
        raise UnreadableModelList(_no_list(url, None))
    if unreadable and not cut:
        cut = f"{unreadable} of its entries name no model"
    return ModelListing(tuple(found.values()), PARTIAL if cut else COMPLETE, cut)


def _entries(payload: Any, url: str, key: str) -> list[Any]:
    """The list inside one answer. An answer without one is no empty list.

    A null list counts as empty only when the answer calls itself a list, which
    is how some local servers say that they have no model yet."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        entries = payload.get(key)
        if isinstance(entries, list):
            return entries
        if key in payload and entries is None and payload.get("object") == "list":
            return []
    raise UnreadableModelList(_no_list(url, payload))


def _no_list(url: str, payload: Any) -> str:
    from rinari.providers.errors import _safe_error_fields, mask_keys

    said = _safe_error_fields(payload)[0] if isinstance(payload, dict) else ""
    lead = f"The provider answered {url}, but not with a list of models"
    return f"{lead}: {mask_keys(said)}" if said else f"{lead}."


def _id_of(entry: Any, field: str) -> str | None:
    value = entry.get(field) if isinstance(entry, dict) else entry
    return value.strip() or None if isinstance(value, str) else None


def _next_page(payload: Any, last: str | None) -> tuple[bool, str | None]:
    """Whether the list goes on after this page, and the cursor that asks for it."""
    if not isinstance(payload, dict):
        return False, None
    if payload.get("has_more") is True:
        cursor = payload.get("last_id") or last
        return True, cursor if isinstance(cursor, str) else None
    return any(payload.get(field) for field in _NEXT_PAGE_FIELDS), None
