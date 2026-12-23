"""A connector as a search names it: which one, and what a large one has.

A connector's tools are found like any other (`search_score`). Two things are about
the connector itself. A request that names it is answered inside it: what the rest
of the request says is weighed among its own tools, not among everything there is.
And «what does it have?» is answered whole: ten of its operations, by the alphabet,
said nothing of the other hundred nor how to see them.

Nothing here knows a connector, a verb or a language: only the names there are.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from rinari.search_score import COMMON, MIN_TEXT_CHARS, alike, fold, words

# A listing goes on from the last name it gave: `mcp.Shop after:refund`. By name and
# not by page, so what connects or leaves in between skips nothing.
_AFTER = re.compile(r"(?:^|\s)after:(\S+)")
_SEPARATORS = re.compile(r"[._\-]+")

# A connector's name is a word like any other when more of the rest than this say
# it: with one called Chat, «chat» is still a request about chats.
_SAID_BY = 1
_SAID_BY_ONE_IN = 50
_SAME_NAME = 0.8


@dataclass(frozen=True, slots=True)
class Service:
    """A connector: what its tools are called by (`mcp.Back_Office`), what its owner
    calls it, and its tools."""

    group: str
    names: frozenset[str]
    tools: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Asked:
    """What a query says of connectors: which ones it names, what it wants of them
    (nothing, when it only names them), and the name to go on from."""

    services: tuple[Service, ...]
    rest: str
    after: str = ""
    #: Named by what its tools are called by (`mcp.Shop`), which is no other word.
    by_group: bool = False

    @property
    def tools(self) -> list[str]:
        return [name for service in self.services for name in service.tools]

    @property
    def groups(self) -> list[str]:
        return [service.group for service in self.services]


def services(tools: Mapping[str, Any]) -> list[Service]:
    """The connectors among some tools: MCP servers and OpenAPI specs."""
    names: dict[str, set[str]] = {}
    own: dict[str, list[str]] = {}
    for name in sorted(tools):
        tool = tools[name]
        manifest = tool.manifest or {}
        called = manifest.get("server") or manifest.get("spec")
        if not isinstance(called, str) or not called.strip():
            continue
        group = tool.namespace or name.rpartition(".")[0]
        names.setdefault(group, set()).add(called)
        own.setdefault(group, []).append(name)
    return [Service(group, frozenset(names[group]), tuple(own[group])) for group in sorted(own)]


def _spelling(name: str) -> str:
    return _SEPARATORS.sub("_", fold(name))


def _span(said: Sequence[str], whole: str) -> range | None:
    """Where some words say a name, however it is split: «back office», `BackOffice`
    and «back-office» are one."""
    for start in range(len(said)):
        joined = ""
        for end in range(start, len(said)):
            joined += said[end]
            if joined == whole:
                return range(start, end + 1)
            if not whole.startswith(joined):
                break
    return None


@functools.lru_cache(maxsize=8_192)
def _words_of(text: str) -> tuple[str, ...]:
    return tuple(words(text))


def _ordinary(whole: str, texts: Collection[str]) -> bool:
    """Whether a name is a word that others here say too."""
    say = 0
    for text in texts:
        said = _words_of(text)
        say += _span(said, whole) is not None or any(alike(whole, w) >= _SAME_NAME for w in said)
    return say > _SAID_BY + len(texts) // _SAID_BY_ONE_IN


def asked_of(query: str, tools: Mapping[str, Any], texts: Mapping[str, str]) -> Asked | None:
    """The connectors a query names, or None.

    By what its tools are called by (`mcp.Back_Office`), which is nothing else, or by
    its own name unless that is an ordinary word among the `texts` of the rest."""
    known = services(tools)
    if not known:
        return None
    going_on = _AFTER.search(query)
    named: dict[str, Service] = {}
    left: list[str] = []
    by_length = sorted(known, key=lambda service: -len(service.group))
    for token in _AFTER.sub(" ", query).split():
        spelled = _spelling(token.strip(".,:;!?\"'`()[]«»"))
        for service in by_length:
            group = _spelling(service.group)
            if spelled == group or spelled.startswith(group + "_"):
                named[service.group] = service
                left += words(spelled[len(group) :])
                break
        else:
            left += words(token)
    by_group = bool(named)
    spans = []
    # With one named by its group, the rest is what it wants of it: a connector Shop
    # may have its own `shop_info`.
    for service in () if by_group else known:
        for name in service.names:
            whole = "".join(words(name))
            span = _span(left, whole) if whole else None
            if span is None:
                continue
            others = [text for key, text in texts.items() if key not in service.tools]
            if not _ordinary(whole, others):
                spans.append((span, service))
    # The longest name first: «Shop Admin» is not the connector Shop.
    taken: dict[int, range] = {}
    for span, service in sorted(spans, key=lambda item: (-len(item[0]), item[0].start)):
        if any(taken.get(place, span) != span for place in span):
            continue
        taken.update(dict.fromkeys(span, span))
        named[service.group] = service
    if not named:
        return None
    rest = [word for place, word in enumerate(left) if place not in taken]
    # A word of its tools' names is never idle, however common it is elsewhere.
    own = {
        word
        for service in named.values()
        for name in service.tools
        for word in _words_of(name.removeprefix(service.group))
    }
    if all(word not in own and _glue(word, texts.values()) for word in rest):
        rest = []
    return Asked(
        tuple(named[group] for group in sorted(named)),
        " ".join(rest),
        going_on[1] if going_on else "",
        by_group,
    )


def _glue(word: str, texts: Collection[str]) -> bool:
    """Whether a word asks for nothing: «the notebook» only names it."""
    say = sum(1 for text in texts if word in _words_of(text))
    return len(word) < MIN_TEXT_CHARS or say > len(texts) * COMMON


@dataclass(frozen=True, slots=True)
class Family:
    """The tools whose names share a word."""

    word: str
    names: tuple[str, ...]


def families(names: Mapping[str, str], most: int) -> tuple[list[Family], list[str]]:
    """Some tools by a word of their names, and the ones that share none.

    `names`: each tool as it is called, with the name it is searched by.

    Searching the word gives the whole family, so none is larger than `most`, what
    an answer lists: the verb of twenty operations does not tell them apart, what
    they act on does. The largest that fits goes first."""
    said = {name: tuple(dict.fromkeys(words(searched))) for name, searched in names.items()}
    carriers: dict[str, set[str]] = {}
    place: dict[str, int] = {}
    heads: dict[str, list[str]] = {}
    for name, parts in said.items():
        for index, word in enumerate(parts):
            if len(word) < MIN_TEXT_CHARS:
                continue
            if word not in carriers:
                heads.setdefault(word[:MIN_TEXT_CHARS], []).append(word)
            carriers.setdefault(word, set()).add(name)
            place[word] = min(place.get(word, index), index)
    # As the search counts them: «invoice» finds `list_invoices` too.
    whole = {
        word: set().union(*(carriers[w] for w in heads[word[:MIN_TEXT_CHARS]] if alike(word, w)))
        for word in carriers
    }
    whole = {word: group for word, group in whole.items() if len(group) <= most}
    left, found = set(said), []
    while whole:
        word = min(whole, key=lambda w: (-len(whole[w] & left), place[w], len(w), w))
        group = whole.pop(word) & left
        if len(group) < 2:
            break
        found.append(Family(word, tuple(sorted(group))))
        left -= group
    return sorted(found, key=lambda family: family.word), sorted(left)


def most_telling(family: Family, among: Iterable[str]) -> list[str]:
    """The names of a family, the ones the others do not let guess first: where all
    have a list, `send_invoice` says more of the invoices than `list_invoices`."""
    count: dict[str, int] = {}
    for name in among:
        for word in set(words(name)):
            count[word] = count.get(word, 0) + 1

    def rarity(name: str) -> int:
        besides = [count.get(w, 0) for w in words(name) if not alike(w, family.word)]
        return min(besides, default=0)

    return sorted(family.names, key=lambda name: (rarity(name), name))


def says_name(asked: Asked, text: str) -> bool:
    """Whether a text names one of the connectors a query names."""
    names = {"".join(words(name)) for service in asked.services for name in service.names}
    return any(_span(_words_of(text), whole) is not None for whole in names if whole)


__all__ = [
    "Asked",
    "Family",
    "Service",
    "asked_of",
    "families",
    "most_telling",
    "says_name",
    "services",
]
