"""Unified capability search (phase 5).

Ranks the capabilities available to the session — native, plugin, MCP and
OpenAPI tools (they all converge in the same ToolRegistry), including registered
browser tools — with a reliability x risk model.

Reliability follows the harness.md preference order (typed connector >
MCP > HTTP > browser DOM):

    native 1.00 > plugin 0.90 > openapi 0.85 > mcp 0.80 > web 0.75 > browser 0.70

High-risk capabilities are demoted so the model prefers the safe route. How well
each one matches is `search_score`, the same for tools and skills.
`connector` tools are reserved: a connector source can be injected but none
ships in v1.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace

from rinari.connector_search import Asked, asked_of, families, most_telling, says_name
from rinari.search_score import (
    IN_ENGLISH,
    Candidate,
    Match,
    Ranking,
    fold,
    in_english,
    rank,
    says,
    skill_candidate,
    words,
)
from rinari.tools.definition import (
    RISK_HIGH,
    RISK_MEDIUM,
    ClassifiedAction,
    ToolDefinition,
)
from rinari.tools.registry import ToolRegistry

SOURCE_NATIVE = "native"
SOURCE_PLUGIN = "plugin"
SOURCE_MCP = "mcp"
SOURCE_OPENAPI = "openapi"
SOURCE_BROWSER = "browser"
SOURCE_WEB = "web"
SOURCE_CONNECTOR = "connector"

_RELIABILITY: dict[str, float] = {
    SOURCE_NATIVE: 1.00,
    SOURCE_PLUGIN: 0.90,
    SOURCE_OPENAPI: 0.85,
    SOURCE_MCP: 0.80,
    SOURCE_WEB: 0.75,
    SOURCE_BROWSER: 0.70,
    SOURCE_CONNECTOR: 0.95,
}

_RISK_DEMOTION = {RISK_MEDIUM: 0.05, RISK_HIGH: 0.15}

# Words of the query a chosen service must match to go first.
_CONFIGURED_MIN_TERMS = 2


def classify_source(tool: ToolDefinition) -> str:
    manifest = tool.manifest or {}
    if manifest.get("source") == "openapi":
        return SOURCE_OPENAPI
    if manifest.get("source") == "plugin":
        return SOURCE_PLUGIN
    if manifest.get("source") == "mcp":
        return SOURCE_MCP
    if tool.name.startswith("mcp."):
        return SOURCE_MCP
    if tool.name.startswith("api."):
        return SOURCE_OPENAPI
    if tool.name.startswith("browser."):
        return SOURCE_BROWSER
    if tool.name.startswith("web."):
        return SOURCE_WEB
    return SOURCE_NATIVE


# One line per match (audit 2026-11 B8): six searches added up to 118 000
# characters, one alone 37 886, from long MCP descriptions repeated in full.
# The full description and schema come with how_to_call (the best matches
# outside the list) or capability.activate; tools in the list already carry
# theirs.
BRIEF_CHARS = 160
# Registry warnings shown with a search, at most.
_DIAGNOSTICS_IN_SEARCH = 5


def brief(text: str, limit: int = BRIEF_CHARS) -> str:
    """The first sentence (or line) of a description, within `limit`."""
    line = " ".join(str(text or "").split("\n", 1)[0].split())
    end = line.find(". ")
    if 0 < end < limit:
        return line[: end + 1]
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


# Marks, inside search_capabilities' rows, the chosen service that fits the query.
_PREFERRED = "_owner_choice"
# How a row matches (a `Match`), before what is preferred among tools: what compares
# with a skill's.
_MATCH = "_match"

# How a query writes a name: a word with a separator or an inner capital.
_WRITTEN = re.compile(r"[^\s,;+`'\"()\[\]{}<>]+")
_NAME_LIKE = re.compile(r"[^\W_][._-][^\W_]|[a-z0-9][A-Z]")


def _own_name(tool: ToolDefinition) -> str:
    """What a connector calls its tool: `get_order` of `mcp.Shop.get_order`."""
    manifest = tool.manifest or {}
    own = manifest.get("raw_name") or manifest.get("operation_id")
    if own:
        return str(own)
    return tool.name.split(".", 2)[-1] if manifest.get("server") else tool.name


def _candidate(tool: ToolDefinition) -> Candidate:
    """A tool as it is searched: by its own name, by what it declares (its server,
    its API or its pack, its tags, its title) and by its description."""
    manifest = tool.manifest or {}
    annotations = manifest.get("annotations")
    declared = [
        # The pack counts as the prompt lists it: «agency» is `teams.list` too.
        manifest.get("server") or manifest.get("spec") or tool.namespace,
        annotations.get("title") if isinstance(annotations, dict) else None,
        *(manifest.get("tags") or ()),
    ]
    return Candidate(
        tool.name,
        _own_name(tool),
        tuple(item for item in declared if isinstance(item, str) and item.strip()),
        tool.description,
    )


def _spelling(name: str) -> str:
    return re.sub(r"[._-]+", "_", fold(name))


def _named(query: str, tools: Mapping[str, ToolDefinition]) -> tuple[list[str], bool]:
    """The tools a query writes by name, in its order, and whether it says no more.

    Whole and only of one tool: `mcp.Shop.get_order`, a spelling the runtime takes
    for it (`mcp_shop_get_order`) or what its server calls it (`get_order`). A plain
    word is no name: it is what is being looked for."""
    written = [token.strip(".:!?") for token in _WRITTEN.findall(query)]
    written = [token for token in written if token]
    spelled: dict[str, set[str]] = {}
    if any(token not in tools and _NAME_LIKE.search(token) for token in written):
        for tool in tools.values():
            for name in (tool.name, _own_name(tool)):
                spelled.setdefault(_spelling(name), set()).add(tool.name)
    named: list[str] = []
    for token in written:
        found = {token} if token in tools else set()
        if not found and _NAME_LIKE.search(token):
            found = spelled.get(_spelling(token), set())
        named.append(next(iter(found)) if len(found) == 1 else "")
    return [name for name in dict.fromkeys(named) if name], bool(named) and all(named)


@dataclass(frozen=True, slots=True)
class _Found:
    """What a query finds. Tools and skills are ranked together: their scores
    compare, and a word weighs the same in both."""

    tools: list[dict]
    skills: list[dict]
    ranking: Ranking
    #: The tools it names, when it says nothing else.
    only_named: list[str]
    #: The connectors it names: everything else here is what they have.
    asked: Asked | None = None
    #: The ones it names that have nothing of the kind: what was found is elsewhere.
    without: tuple[str, ...] = ()


def _find(
    registry: ToolRegistry,
    query: str,
    *,
    skills: Iterable[dict] = (),
    extra: Iterable[ToolDefinition] = (),
) -> _Found:
    """Every tool and skill that carries a word of the query, best first."""
    tools: dict[str, ToolDefinition] = {}
    for tool in [*(registry.get(name) for name in registry.names()), *extra]:
        if tool is not None:
            tools.setdefault(tool.name, tool)
    procedures = {f"skill:{row.get('name') or ''}": row for row in skills}
    named, nothing_else = _named(query, tools)
    asked, without = None, ()
    if not nothing_else:
        texts = {name: f"{_own_name(tool)} {tool.description}" for name, tool in tools.items()}
        texts |= {key: _said_by(row) for key, row in procedures.items()}
        asked = asked_of(query, tools, texts)

    def ranked(said: str, among: Callable[[str], bool], common=frozenset()) -> Ranking:
        found = [_candidate(tool) for name, tool in tools.items() if among(name)]
        for key, row in procedures.items():
            if among(key):
                found.append(replace(skill_candidate(row), key=key))
        return rank(said, found, common)

    ranking = ranked(query, lambda _key: True)
    if asked is not None:
        # Inside the connectors it names: their tools, any it writes whole, and the
        # skills that name them too. What a word says is measured among these.
        inside = {*asked.tools, *named}
        inside |= {key for key in procedures if says_name(asked, texts[key])}
        ranking = ranked(asked.rest or query, inside.__contains__, ranking.common)
        if asked.rest and not ranking.matches and not asked.by_group:
            # Nothing in them says it, and something else says most of it: the name was
            # only a word of the request («a screenshot of the home page»).
            elsewhere = ranked(asked.rest, lambda key: key not in inside)
            best = elsewhere.matches[0].found if elsewhere.matches else frozenset()
            if len(best) >= _CONFIGURED_MIN_TERMS and elsewhere.share(best) >= _MOST:
                ranking, asked, without = elsewhere, None, tuple(asked.groups)
    # Words some tool or skill carries in its name or declares.
    declared = {word for match in ranking.matches for word in match.named}
    scored: list[tuple[int, float, Match, bool]] = []
    for match in ranking.matches:
        tool = tools.get(match.key)
        if tool is None:
            continue
        score = match.score * _RELIABILITY.get(classify_source(tool), 0.9)
        score -= _RISK_DEMOTION.get(tool.risk, 0.0)
        # A service the owner chose (V2-1) goes before a skill's or an MCP
        # server's tool that does the same.
        preferred = bool((tool.manifest or {}).get("configured_service")) and _fits_the_query(
            match, ranking, declared
        )
        if tool.name in named:
            place = named.index(tool.name)
        else:
            place = len(named) + (0 if preferred else 1)
        scored.append((place, score, match, preferred))
    # By match, then by name: never by which server connected or registered
    # first (C6). Rounded so float noise cannot break a tie.
    scored.sort(key=lambda item: (item[0], -round(item[1], 6), item[2].key))
    rows = []
    for _, score, match, preferred in scored:
        name = match.key
        tool = tools[name]
        row = {
            "name": name,
            "source": classify_source(tool),
            "description": tool.description,
            "risk": tool.risk,
            "side_effects": tool.side_effects,
            "score": round(max(score, 0.001), 3),
            _MATCH: match,
        }
        server = (tool.manifest or {}).get("server")
        if server and row["source"] == SOURCE_MCP:
            row["server"] = str(server)
        if preferred:
            row[_PREFERRED] = str(tool.manifest["configured_service"])
        rows.append(row)
    found = [
        {**procedures[match.key], _MATCH: match}
        for match in ranking.matches
        if match.key in procedures
    ]
    return _Found(rows, found, ranking, named if nothing_else else [], asked, without)


def _said_by(skill: Mapping) -> str:
    said = [skill.get("name"), skill.get("description"), *(skill.get("triggers") or ())]
    return " ".join(str(part) for part in said if part)


def search_capabilities(
    registry: ToolRegistry,
    query: str,
    *,
    limit: int = 10,
    extra_sources: Callable[[], list[ToolDefinition]] | None = None,
) -> list[dict]:
    extra = extra_sources() if extra_sources is not None else ()
    rows = _find(registry, query, extra=extra).tools[: max(1, limit)]
    for row in rows:
        del row[_MATCH]
    return rows


def _fits_the_query(match: Match, ranking: Ranking, declared: set[str]) -> bool:
    """Whether a chosen service's tool may go first for this query.

    It must match two words of it that say something, and nothing else may carry
    in its name a word this one does not match at all: «generate video with a
    reference image» is not a job for the image service because a video tool names
    «video», and a query that names an MCP server asks for that server.
    """
    # Among a few tools that do the same, every word can be a common one.
    meaningful = match.found - ranking.common or match.found
    return len(meaningful) >= _CONFIGURED_MIN_TERMS and declared <= match.found


# A match is worth a line when it answers this much of what the best one does...
_NEAR = 0.15
# ...and is a real alternative to it when it answers this much. Under it, what is
# next lacks a word that says something, or has it only in its text. With no
# alternative to a best match that answers most of the request, the request is
# unequivocal: one full card is all it takes to act.
_RIVAL = 0.6
_MOST = 0.5
# ...and matches exactly as well when it answers this much: nothing in the request
# tells the two apart, only the alphabet.
_EQUAL = 0.95
# Families and names a listing of a connector gives at a time.
_LISTED = 40
# Skills an answer shows, at most, and names it gives of what matches less.
_SKILLS_IN_SEARCH = 3
_OTHERS_NAMED = 3
# Full cards (the schema and the exact call) of an ambiguous request: the best
# ones, as long as they are short. One more is an exact name away.
_CARDS_IN_SEARCH = 3
_CARDS_CHARS = 2_000
_MANY = 5
# A limit over the usual page asks for everything that matches.
_PAGE = 10


def _as_good(match: Match, best: Match, inside: bool = False) -> bool:
    """Whether what `best` answers, `match` answers nearly as well.

    Inside a connector, also when its name has the same words of the query, however
    it writes them: «companies» is all of that family, `get_company` too."""
    same_words = inside and bool(best.named) and best.named <= match.named
    return same_words or match.score >= best.score * _RIVAL


def _outside_list(ctx, registry: ToolRegistry, name: str) -> bool:
    exposure = getattr(ctx, "exposure", None)
    if exposure is None:
        return False
    return not exposure.in_list(name, registry)


_NOTHING = Match("", 0.0, frozenset(), frozenset())

# What only the owner can change: with it in the way, the thing to do is to tell
# them, not to look for the closest thing that runs.
_OWNERS = frozenset({"permission", "reconnect", "turn_on"})


class _Here:
    """Whether what a search finds can run in this conversation now, and what stops
    it: a service it lacks, the owner's Block, its connector, its mode."""

    def __init__(self, ctx, registry: ToolRegistry) -> None:
        from rinari.mcp.reach import Reach
        from rinari.tools.availability import Availability

        self._ctx = ctx
        self._registry = registry
        self._look = Availability(ctx)
        self._reach = Reach(ctx)
        self._states: dict[str, tuple[dict, bool]] = {}

    def state(self, name: str) -> tuple[dict, bool]:
        """`{available, reason, requires}` of a tool, and whether it says anything:
        most of them just run."""
        if name not in self._states:
            from rinari.tools.availability import availability

            tool = self._registry.get(name)
            met = self._look.met(tool) if tool is not None else None
            state = met or availability(name, self._ctx)
            if tool is not None and met is None and state["available"] is not False:
                refused = None if _own_server(tool) else self._reach.forbids(tool)
                if refused is not None:
                    met = {
                        "available": False,
                        "reason": refused.reason,
                        "requires": ["permission"],
                    }
                    state = met
            self._states[name] = state, met is not None or state["available"] is False
        return self._states[name]

    def runs(self, name: str) -> bool:
        return self.state(name)[0]["available"] is not False

    def stops(self, skill: dict) -> tuple[str, bool] | None:
        """Why a skill cannot be followed here, and whether only the owner can change
        it, or None: it is off, this machine lacks what it declares, or a tool it
        requires cannot run."""
        if skill.get("off"):
            return str(skill["off"]), True
        if skill.get("available") is False:
            from rinari.skills.requirements import describe_missing

            missing = describe_missing(list(skill.get("missing") or ()))
            return (
                f"It cannot run in this environment: {missing or 'it lacks what it needs'}.",
                False,
            )
        for name in skill.get("required_tools") or ():
            if self._registry.get(name) is None:
                from rinari.tools.availability import absent_reason

                reason, owners = absent_reason(name, self._ctx, self._registry), False
            else:
                state = self.state(name)[0]
                reason = state["reason"] if state["available"] is False else None
                owners = bool(_OWNERS & set(state["requires"]))
            if reason:
                return f"It needs {name}: {reason}", owners
        return None

    def barred(self, item: dict, skill: bool) -> tuple[str, bool]:
        """What is said of the best match when it cannot run here, and whether only
        the owner can change it.

        It stays findable, so the model tells the owner what stops it instead of
        looking for another way around."""
        if skill:
            reason, owners = self.stops(item) or ("", False)
            said = f"The best match, the skill {item['name']!r}, cannot be used here. {reason}"
            return said, owners
        state = self.state(item["name"])[0]
        if "reconnect" in state["requires"]:
            return (
                f"The best match, {item['name']}, cannot be called until its MCP server is "
                "reconnected: tell the owner to reconnect it in Settings → Connectors instead "
                "of trying another way."
            ), True
        return (
            f"The best match, {item['name']}, cannot be called here. {state['reason']}",
            bool(_OWNERS & set(state["requires"])),
        )

    def item(self, name: str) -> dict:
        tool = self._registry.get(name)
        return {"name": name, "description": tool.description if tool is not None else ""}

    def searched_by(self, name: str) -> str:
        tool = self._registry.get(name)
        return _own_name(tool) if tool is not None else name

    def about(self, group: str) -> str:
        """What a connector says of itself, which the index may have cut to fit."""
        from rinari.tools.index import connector_says

        return connector_says(self._registry, group)

    def outside(self, name: str) -> bool:
        return self._registry.get(name) is not None and _outside_list(
            self._ctx, self._registry, name
        )

    def add_call(self, row: dict, room: int | None = None) -> int:
        """Its schema and its exact call, which the model has read from now on, and
        how long they are; 0 when they do not fit in `room`."""
        from json import dumps

        from rinari.mcp.versions import shown
        from rinari.tools.door import how_to_call

        tool = self._registry.get(row["name"])
        card = how_to_call(tool)
        size = len(dumps(card, ensure_ascii=False))
        if room is not None and size > room:
            return 0
        row["how_to_call"] = card
        shown(self._ctx, tool)
        return size


def _own_server(tool: ToolDefinition) -> bool:
    """Whether a connector serves it: `mcp.reach` judges those."""
    return (tool.manifest or {}).get("source") == SOURCE_MCP


def _tool_row(item: dict, here: _Here, *, full: bool = False) -> dict:
    """What it is and whether it is in the list. A short row says what a call would
    meet only when it may not run; the full card says it always."""
    name = item["name"]
    state = here.state(name)[0]
    row = {
        "name": name,
        "description": brief(item["description"]),
        "in_list": not here.outside(name),
    }
    if full or state["available"] is False or (state["available"] is None and here.state(name)[1]):
        row |= {key: state[key] for key in ("available", "reason", "requires")}
    if full and "server" in item:
        row["server"] = item["server"]
    return row


def _skill_row(skill: dict, here: _Here) -> dict:
    name = str(skill.get("name") or "")
    row = {
        "name": name,
        "description": brief(str(skill.get("description") or "")),
        "active": bool(skill.get("active")),
    }
    stopped = here.stops(skill)
    if stopped is not None:
        return row | {"available": False, "reason": stopped[0]}
    return row | {"how_to_use": f"skills.activate with name={name!r}"}


@dataclass(frozen=True, slots=True)
class _Answer:
    """What a search shows of what it found."""

    tools: list[dict]
    skills: list[dict]
    #: What to use first, always something that runs here, and whether it is a skill.
    lead: dict | None
    by_skill: bool = False
    #: What answers better and cannot run here, as it is said, with what stops it.
    barred: str = ""
    #: Names that match less, when one match is all it takes.
    others: tuple[str, ...] = ()
    #: What matches as well as `lead`, itself included, when anything does.
    equals: tuple[str, ...] = ()
    #: What a connector has, how to go on, and what it says of itself.
    listing: str = ""
    families: tuple[dict, ...] = ()
    names: tuple[str, ...] = ()
    about: str = ""


def _listing(found: _Found, here: _Here, limit: int) -> _Answer | None:
    """What a connector has, when the query only names it or nothing in it matches;
    or what matches in it, when that is more than an answer shows.

    By its names: ten rows of a hundred operations, the first of the alphabet, said
    nothing of the others nor how to see them. Following what the answers say to
    search, all of them are seen."""
    asked = found.asked
    if asked is None or (asked.rest and found.skills and not found.tools):
        return None
    groups = " and ".join(asked.groups)
    whole = not asked.rest or not found.tools
    if whole:
        names = asked.tools
        # The few of a small one come with their cards, as any answer.
        few = _CARDS_IN_SEARCH if found.tools else 0
        said = [f"{groups} {'has' if len(asked.services) == 1 else 'have'} {len(names)} tools."]
    else:
        best = max((item[_MATCH] for item in found.tools), key=lambda match: match.score)
        names = [item["name"] for item in found.tools if _as_good(item[_MATCH], best, True)]
        few = limit
        said = [f"{len(names)} tools of {groups} match alike."]
    if len(names) <= few:
        return None
    if whole and asked.rest:
        unknown = ", ".join(f"«{word}»" for word in asked.rest.split()[:_OTHERS_NAMED])
        said.insert(0, f"Nothing in {groups} says {unknown}. {IN_ENGLISH}")
    if not any(here.runs(name) for name in names):
        said.append(f"None of them can be called here. {here.state(names[0])[0]['reason']}")
    answer = _Answer(
        tools=[],
        skills=[_skill_row(item, here) for item in found.skills[:_SKILLS_IN_SEARCH]],
        lead=None,
        about=here.about(groups) if whole and not asked.after else "",
    )
    if len(names) <= limit and not asked.after:
        said.append("Search the exact name of one for its schema and call.")
        rows = [_tool_row(here.item(name), here) for name in names]
        return replace(answer, tools=rows, listing=" ".join(said))
    if whole and len(asked.services) > 1:
        said.append(f"Search one at a time: {', '.join(asked.groups)}.")
        return replace(answer, listing=" ".join(said))
    return _by_name(answer, names, said, asked, whole, here)


def _by_name(
    answer: _Answer, names: list[str], said: list[str], asked: Asked, whole: bool, here: _Here
) -> _Answer:
    """More tools than fit, by their names: the families of a whole connector, or the
    names of what matches in it. `_LISTED` at a time, with how to go on."""
    group = f"{asked.groups[0]}." if len(asked.services) == 1 else ""
    own = {name.removeprefix(group): here.searched_by(name) for name in names}
    grouped, alone = families(own, _PAGE) if whole else ([], list(own))
    entries = {family.word: family for family in grouped} | dict.fromkeys(alone)
    left = [name for name in sorted(entries) if name > asked.after]
    shown, more = left[:_LISTED], left[_LISTED:]
    rows = []
    for family in filter(None, map(entries.get, shown)):
        telling = most_telling(family, own)
        able = [name for name in telling if here.runs(group + name)]
        row = {"family": family.word, "tools": len(telling), "such_as": (able or telling)[:2]}
        rows.append(row if able else row | {"available": False})
    if rows:
        said.append(f'Search "{asked.groups[0]} <family>" for all of a family.')
    said.append(f"Search the exact name of one, {group}<name>, for its schema and call.")
    if more:
        again = " ".join([*asked.groups, asked.rest]).strip()
        said.append(f'{len(more)} more: search "{again} after:{shown[-1]}" to go on.')
    return replace(
        answer,
        listing=" ".join(said),
        families=tuple(rows),
        names=tuple(name for name in shown if entries[name] is None),
    )


def _answer(found: _Found, here: _Here, limit: int) -> _Answer:
    """One full card for a request that asks for one thing, short ones for the rest.

    Unequivocal is a query made only of names, or one whose best match answers most
    of it, lacks nothing that says as much as what it has, and has no rival. Before,
    every search came with three schemas and ten long rows: an exact name cost 5,600
    characters.

    What cannot run here is shown with what stops it, and never leads."""
    if found.only_named:
        named = [item for item in found.tools if item["name"] in found.only_named][:limit]
        rows = [_tool_row(item, here, full=True) for item in named]
        for row in rows:
            if row["available"] is not False and not row["in_list"]:
                here.add_call(row)
        lead = next((item for item in named if here.runs(item["name"])), None)
        return _Answer(rows, [], lead, barred="" if lead else here.barred(named[0], False)[0])
    if (listing := _listing(found, here, limit)) is not None:
        return listing
    everything = limit > _PAGE
    tools = found.tools[: max(limit, _PAGE) * 2]
    skills = found.skills[:_PAGE]
    runs = [item for item in tools if here.runs(item["name"])]
    usable = [item for item in skills if here.stops(item) is None]
    lead, by_skill = (runs[0] if runs else None), False
    # A skill leads only when it answers better than every tool that runs: a word
    # in common made one go first in half of the searches. And never before the
    # service the owner chose.
    typed = max((item[_MATCH].score for item in runs), default=0.0)
    if usable and usable[0][_MATCH].score > typed and not (lead and lead.get(_PREFERRED)):
        lead, by_skill = usable[0], True
    best = lead[_MATCH] if lead else _NOTHING
    barred, owners = "", False
    better = [(item, False) for item in tools if item not in runs]
    better += [(item, True) for item in skills if item not in usable]
    top, skill = max(
        better, key=lambda pair: pair[0][_MATCH].score, default=({_MATCH: _NOTHING}, False)
    )
    if best.score < top[_MATCH].score * _RIVAL:
        # Nothing that runs answers nearly as well. When only the owner can change
        # it, that is what to tell them, not the closest thing that runs.
        barred, owners = here.barred(top, skill)
        if owners or best.score < top[_MATCH].score * _NEAR:
            lead, best = None, top[_MATCH]
    inside = found.asked is not None
    rivals = [item for item in [*runs, *usable] if _as_good(item[_MATCH], best, inside)]
    alone = len(rivals) == 1 and not everything and lead is not None
    alone = alone and found.ranking.share(best.found) >= _MOST
    missed = found.ranking.misses(best.found) if lead is not None else frozenset()
    alone = alone and not missed
    missed -= found.ranking.guessed  # Nothing here says those.
    floor = 0.0 if everything else best.score * (_RIVAL if alone else _NEAR)

    def shown(item: dict, able: list[dict]) -> bool:
        # What cannot run is worth its line only when it is as good as what leads.
        if item in able or everything:
            # Or when it says what the best one does not, however little else.
            return item[_MATCH].score >= floor or bool(missed & item[_MATCH].found)
        return _as_good(item[_MATCH], best, inside)

    listed = [item for item in tools if shown(item, runs)][:limit]
    if lead is not None and not by_skill and lead not in listed:
        listed = [*listed[: limit - 1], lead]
    equals = []
    if lead is not None and not by_skill and not lead.get(_PREFERRED):
        equals = [i for i in listed if i in runs and i[_MATCH].score >= best.score * _EQUAL]
    rows = []
    # One card with something better that cannot run, and with many that match nearly
    # as well: the third of eight is no likelier to be the one than the last.
    most = 1 if barred or len(rivals) > _MANY else _CARDS_IN_SEARCH
    room, given = _CARDS_CHARS, 0
    for item in listed:
        full = lead is not None and item in rivals and given < most
        row = _tool_row(item, here, full=full)
        if full and not row["in_list"]:
            # The first one comes whole however long it is.
            size = here.add_call(row, room if given else None)
            if size:
                room -= size
                given += 1
            else:
                row = _tool_row(item, here)
        rows.append(row)
    less = sorted(
        (item for item in [*runs, *usable] if best.score * _NEAR <= item[_MATCH].score < floor),
        key=lambda item: -item[_MATCH].score,
    )
    return _Answer(
        rows,
        [_skill_row(item, here) for item in skills if shown(item, usable)][:_SKILLS_IN_SEARCH],
        lead,
        by_skill,
        barred,
        tuple(item["name"] for item in less[:_OTHERS_NAMED]),
        tuple(item["name"] for item in equals) if len(equals) > 1 else (),
    )


def _next_step(row: dict, match: str, lacks: str = "") -> str:
    """Which tool to use first, how, and what was asked for that it does not say."""
    said = f"{match}: {row['name']}{lacks}"
    if row["in_list"]:
        return f"{said}. It is in your list: call it directly."
    return f"{said}. Run it through tool.call as its how_to_call shows."


def _which(names: tuple[str, ...], rows: list[dict]) -> str:
    """Several that match the same: naming one of them as the best was naming the
    first of the alphabet, and «agent» said to run `agent.cancel`."""
    more = len(names) - _OTHERS_NAMED
    shown = ", ".join(names[:_OTHERS_NAMED]) + (f" and {more} more" if more > 0 else "")
    said = f"{shown} match alike: choose by what each one does."
    cards = any("how_to_call" in row for row in rows)
    return f"{said} Run one through tool.call as its how_to_call shows." if cards else said


def _guidance(found: _Found, answer: _Answer) -> str:
    """What to do next. It names to use only what runs here; what answers better
    and cannot run comes with what stops it, so the owner hears it."""
    if answer.listing:
        return answer.listing
    # Most of the query in no name or description: nothing here covers it, and the
    # first of what shares a word is only the closest.
    foreign = in_english(found.ranking)
    lead, said = answer.lead, [foreign, answer.barred]
    lacks, closest = "", bool(foreign)
    if lead is not None and not foreign and not found.only_named:
        # The model can tell whether what is missing matters: «make» does not, the
        # name of another place does.
        missing = found.ranking.lacks(lead[_MATCH].found)[:_OTHERS_NAMED]
        lacks = ", ".join(f"«{word}»" for word in missing)
        lacks = f", which says nothing of {lacks}" if lacks else ""
        closest = bool(found.ranking.misses(lead[_MATCH].found))
    if lead is None:
        if not answer.barred:
            said = [
                f"No registered capability matched. {IN_ENGLISH}",
                "Else check the integration configuration; do not repeat the same search.",
            ]
    elif answer.by_skill:
        skill = repr(lead["name"])
        said.append(
            f"Closest match: the skill {skill}{lacks}. Activate it with skills.activate."
            if closest
            else f"A skill covers this: activate {skill} with skills.activate and follow its "
            "procedure before improvising with tools."
        )
    elif lead.get(_PREFERRED) and not found.only_named:
        # The chosen service is named only when it fits the query (A5): one stray
        # word used to make every search say «use the image service».
        said.append(
            f"The owner chose a service for this: use {lead['name']} ({lead[_PREFERRED]}). "
            "Use a skill or an MCP server for it only if the owner names one."
        )
    elif answer.equals and not answer.barred and not found.only_named:
        said.append(_which(answer.equals, answer.tools))
    else:
        row = next(row for row in answer.tools if row["name"] == lead["name"])
        said.append(
            _next_step(
                row,
                "Closest that runs here"
                if answer.barred
                else "Closest match"
                if closest
                else "Best match",
                lacks,
            )
        )
    if lead is not None and any(
        not row["in_list"] and "how_to_call" not in row and row.get("available") is not False
        for row in answer.tools
    ):
        said.append("One without a how_to_call gives it when you search its exact name.")
    if answer.others:
        said.append(f"Also match, less: {', '.join(answer.others)}. More with limit {_PAGE * 2}.")
    if found.only_named:
        said.append("Say what you need in words to see others.")
    if found.asked is not None:
        groups = " and ".join(found.asked.groups)
        said.append(f"Searched only in {groups}: that name alone lists all it has.")
    if found.without:
        said.append(f"Nothing in {' or '.join(found.without)} says it.")
    return " ".join(filter(None, said))


def capability_search_tool(registry: ToolRegistry, skills=None) -> ToolDefinition:
    """`skills`: zero-arg callable returning the session's skill summaries."""

    def handler(arguments: dict, ctx) -> object:
        from rinari.tools.definition import ToolErrorCode, ToolErrorInfo, ToolResult

        query = str(arguments.get("query") or "").strip()
        if not query:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(ToolErrorCode.INVALID_ARGUMENT, "query is required"),
                origin="capability",
            )
        if "limit" in arguments:
            try:
                limit = max(1, min(50, int(arguments.get("limit") or 10)))
            except (TypeError, ValueError):
                limit = 10
        else:
            limit = 10
        from rinari.mcp.versions import keep_current

        keep_current(registry, ctx)
        listed: list[dict] = []
        if skills is not None:
            with contextlib.suppress(Exception):
                listed = list(skills())
        found = _find(registry, query, skills=listed)
        answer = _answer(found, _Here(ctx, registry), limit)
        from rinari.mcp.reach import turned_off

        said = [word for word in words(query) if word not in found.ranking.common]

        def asked_for(name: str) -> bool:
            parts = words(name)
            return any(says(part, word) for word in said for part in [*parts, "".join(parts)])

        guidance = " ".join([_guidance(found, answer), *turned_off(registry, asked_for)])
        return ToolResult(
            ok=True,
            data={
                "query": query,
                "skills": answer.skills,
                "results": answer.tools,
                **({"families": list(answer.families)} if answer.families else {}),
                **({"names": list(answer.names)} if answer.names else {}),
                "matched": bool(found.tools or found.skills),
                **(
                    {"diagnostics": list(registry.diagnostics)[:_DIAGNOSTICS_IN_SEARCH]}
                    if registry.diagnostics
                    else {}
                ),
                **({"about": answer.about} if answer.about else {}),
                "guidance": guidance,
            },
            origin="capability",
        )

    return ToolDefinition(
        name="capability.search",
        description=(
            "Search this session's capabilities across all sources "
            "(skills, native, plugin, MCP, OpenAPI, browser). A skill is a ready "
            "procedure: activate it if it matches best. Prefer typed "
            "API/connector matches over browser automation. The best match outside your list "
            "brings its schema and the exact tool.call that runs it."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "What you want to do, in English (service, verb).",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "required": ["query"],
        },
        capabilities=("state.read",),
        risk="low",
        idempotent=True,
        namespace="capability",
        manifest={"source": "native", "kind": "unified-capability-search"},
        classify=lambda _input: ClassifiedAction("state.read"),
        handler=handler,
    )


def _with_suggestions(registry: ToolRegistry, unknown: list[str]) -> str:
    """Each unknown name, with the closest tool name when one is close."""
    import difflib

    names = registry.names()
    shown = []
    for name in unknown:
        close = difflib.get_close_matches(name, names, n=1, cutoff=0.75)
        shown.append(f"{name} (did you mean {close[0]}?)" if close else name)
    return ", ".join(shown)


def capability_activation_tools(registry: ToolRegistry) -> list[ToolDefinition]:
    """capability.activate / capability.deactivate, kept for what names them.

    The tool list never changes in the middle of a conversation (F42), so
    activating is finding: it returns each tool's schema and the exact
    tool.call that runs it, and deactivating has nothing to undo. Skills and
    instructions written for the old flow keep working.
    """

    def _names(arguments: dict) -> list[str]:
        raw = arguments.get("names") or []
        if isinstance(raw, str):
            raw = [raw]
        return [str(n).strip() for n in raw if str(n).strip()]

    def activate_handler(arguments: dict, ctx) -> object:
        from rinari.mcp.versions import keep_current, shown
        from rinari.tools.definition import ToolErrorCode, ToolErrorInfo, ToolResult
        from rinari.tools.door import how_to_call

        names = _names(arguments)
        if not names:
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(ToolErrorCode.INVALID_ARGUMENT, "names is required"),
                origin="capability",
            )
        from rinari.tools.availability import absent_reason

        keep_current(registry, ctx)
        tools = {n: registry.get(n) for n in names}
        missing = [n for n, tool in tools.items() if tool is None]
        # A tool Rinari has that this conversation does not says why:
        # «unknown» read as an activation that had expired (A6).
        unavailable: dict[str, str] = {}
        for name in missing:
            reason = absent_reason(name, ctx, registry)
            if reason is not None:
                unavailable[name] = reason
        unknown = [n for n in missing if n not in unavailable]
        # One it has and no call would run now says it as the search does.
        here = _Here(ctx, registry)
        known = []
        for name, tool in tools.items():
            if tool is None:
                continue
            if not here.runs(name):
                unavailable[name] = here.state(name)[0]["reason"]
            else:
                known.append(name)
        not_here = "; ".join(f"{name}: {reason}" for name, reason in unavailable.items())
        if not known:
            parts = []
            if unavailable:
                parts.append(f"not available in this conversation: {not_here}")
            if unknown:
                parts.append(
                    f"unknown tools: {_with_suggestions(registry, unknown)}; "
                    "search with capability.search"
                )
            return ToolResult(
                ok=False,
                error=ToolErrorInfo(
                    ToolErrorCode.UNSUPPORTED if not unknown else ToolErrorCode.INVALID_ARGUMENT,
                    " ".join(parts),
                    details={"unavailable": unavailable} if unavailable else None,
                ),
                origin="capability",
            )
        # One wrong name among several no longer fails the whole call: the
        # valid ones are activated and the others reported.
        in_list = [n for n in known if not _outside_list(ctx, registry, n)]
        outside = [
            # What its call meets first (the owner is asked, its server connects).
            {
                **how_to_call(tools[n]),
                **({"note": here.state(n)[0]["reason"]} if here.state(n)[1] else {}),
            }
            for n in known
            if n not in in_list
        ]
        for name in known:
            if name not in in_list:
                shown(ctx, tools[name])
        data: dict = {"in_list": in_list, "outside_list": outside}
        data["note"] = (
            "Your tool list does not change. Call the in_list tools directly; run the others "
            "through tool.call exactly as each call shows."
            if outside
            else "These tools are already in your list: call them directly."
        )
        if unavailable:
            data["unavailable"] = unavailable
            data["note"] += f" Not available in this conversation: {not_here}"
        if unknown:
            data["unknown"] = unknown
            data["note"] += (
                f" Unknown, not activated: {_with_suggestions(registry, unknown)}; "
                "search with capability.search."
            )
        return ToolResult(ok=True, data=data, origin="capability")

    def deactivate_handler(arguments: dict, ctx) -> object:
        from rinari.tools.definition import ToolResult

        return ToolResult(
            ok=True,
            data={
                "deactivated": [],
                "note": "Your tool list does not change; there is nothing to deactivate.",
            },
            origin="capability",
        )

    return [
        ToolDefinition(
            name="capability.activate",
            description=(
                "Get the schema and the exact tool.call of tools outside your list, by exact "
                "name (find them with capability.search). Your tool list does not change."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Exact tool names.",
                    },
                    "reason": {"type": "string", "description": "Why the task needs these."},
                },
                "required": ["names"],
            },
            capabilities=("state.read",),
            risk="low",
            idempotent=True,
            namespace="capability",
            manifest={"source": "native", "kind": "capability-activation"},
            classify=lambda _input: ClassifiedAction("state.read"),
            handler=activate_handler,
        ),
        ToolDefinition(
            name="capability.deactivate",
            description="Kept for old instructions: your tool list does not change.",
            input_schema={
                "type": "object",
                "properties": {
                    "names": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["names"],
            },
            capabilities=("state.read",),
            risk="low",
            idempotent=True,
            namespace="capability",
            always_loaded=False,
            manifest={"source": "native", "kind": "capability-activation"},
            classify=lambda _input: ClassifiedAction("state.read"),
            handler=deactivate_handler,
        ),
    ]


__all__ = [
    "SOURCE_BROWSER",
    "SOURCE_CONNECTOR",
    "SOURCE_MCP",
    "SOURCE_NATIVE",
    "SOURCE_OPENAPI",
    "SOURCE_PLUGIN",
    "SOURCE_WEB",
    "capability_activation_tools",
    "capability_search_tool",
    "classify_source",
    "search_capabilities",
]
