"""Unified capability search (phase 5).

Ranks the capabilities available to the session — native, plugin, MCP and
OpenAPI tools (they all converge in the same ToolRegistry), including registered
browser tools — with a reliability x risk model.

Reliability follows the harness.md preference order (typed connector >
MCP > HTTP > browser DOM):

    native 1.00 > plugin 0.90 > openapi 0.85 > mcp 0.80 > web 0.75 > browser 0.70

High-risk capabilities are demoted so the model prefers the safe route.
`connector` tools are reserved: a connector source can be injected but none
ships in v1.
"""

from __future__ import annotations

import functools
import math
import re
import unicodedata
from collections.abc import Callable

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

_INTENT_TERMS = {
    "archivos": "file",
    "archivo": "file",
    "leer": "read",
    "buscar": "search",
    "carpeta": "directory",
    "directorios": "directory",
    "navegador": "browser",
    "remoto": "ssh",
    "servidor": "ssh",
    "hardware": "hardware",
    "memoria": "memory",
    "proceso": "process",
    "terminal": "pty",
    "verificar": "verify",
    "sesion": "session",
    "sesiones": "session",
    "turno": "turn",
    "turnos": "turn",
    "configuracion": "status",
    "diagnostico": "turn",
}


# Review 2026-12, A5: the search matched pieces of words («to» in «tool»,
# «bot» in «both») and gave the +5 of a chosen service for one such piece; in
# 4 of 31 real searches the first result had nothing to do with the query.
#
# Words shorter than this say nothing on their own («to», «de», «a»). A query
# made only of them still searches with them, as whole words.
MIN_TERM_CHARS = 3
# Filler words still rank (wait.for carries one in its name), but they do not
# count toward the two words a chosen service needs: «the background» is one.
_FILLER = frozenset(
    {
        "the", "and", "for", "with", "from", "into", "onto", "this", "that", "these",
        "those", "you", "your", "our", "are", "was", "has", "have", "can", "its", "but",
        "not", "any", "all", "some", "then", "than", "via",
        "los", "las", "del", "una", "uno", "unos", "unas", "con", "para", "por", "que",
        "como", "pero", "sin", "sus", "mis", "tus", "este", "esta", "esto", "estos",
        "estas", "ese", "esa", "eso", "hay", "mas",
    }
)  # fmt: skip
# A query word and a word of a tool are the same word when one is the other
# plus a short ending: schedule/scheduled, image/images/imagen, edit/editar,
# periodic/periodically. Never a piece inside another word.
_ENDING_CHARS = 4
_LETTER = r"[^\W_]"
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
# Words of the query a chosen service must match to get its +5.
_CONFIGURED_MIN_TERMS = 2
_IN_NAME = 3
_IN_DESCRIPTION = 1


def _fold(text: str) -> str:
    """Lowercase without accents: «configuración» is «configuracion»."""
    text = str(text or "").lower()
    if text.isascii():
        return text
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def _terms(text: str) -> list[str]:
    folded = _fold(text)
    words = re.findall(r"[^\W_]+", folded)
    words = [w for w in words if len(w) >= MIN_TERM_CHARS] or words
    # A name or a piece of one («tool_7», «fs.read», «get_job») also counts
    # whole: split, «tool_7» would only say «tool».
    names = [
        token
        for token in (raw.strip("._-") for raw in re.findall(r"[\w.-]+", folded))
        if _is_name(token)
    ]
    return list(
        dict.fromkeys([*names, *words, *(_INTENT_TERMS[w] for w in words if w in _INTENT_TERMS)])
    )


def _is_name(term: str) -> bool:
    return bool(re.search(r"[._-]", term)) and bool(re.search(r"[^\W_]", term))


@functools.lru_cache(maxsize=512)
def _word(term: str) -> re.Pattern[str]:
    """`term` as a whole word, give or take a short ending on either side.

    A name («tool_7») matches only whole: not inside «tool_70» or
    «fs.read_lines».
    """
    escaped = re.escape(term)
    if _is_name(term):
        return re.compile(rf"(?<![\w-]){escaped}(?![\w-])")
    if len(term) < MIN_TERM_CHARS:
        forms = [escaped]
    elif len(term) == MIN_TERM_CHARS:
        forms = [escaped + "s?"]
    else:
        forms = [escaped + f"{_LETTER}{{0,{_ENDING_CHARS}}}"]
        if len(term) > 4 and term.endswith("e"):  # schedule → scheduling
            forms.append(re.escape(term[:-1]) + f"{_LETTER}{{1,{_ENDING_CHARS}}}")
        forms += [re.escape(term[:k]) for k in range(max(4, len(term) - _ENDING_CHARS), len(term))]
    return re.compile(rf"(?<!{_LETTER})(?:{'|'.join(forms)})(?!{_LETTER})")


def _hits(name: str, description: str, terms: list[str]) -> dict[str, int]:
    """Each query word found, weighted by where: in the name or the description.

    A word counts once: a verbose description must not win merely by
    repeating keywords. Names are also read split at camelCase (listPets).
    """
    in_name = _fold(f"{name} {_CAMEL.sub(' ', name)}")
    in_description = _fold(description)
    found: dict[str, int] = {}
    for term in terms:
        # Every form of a word starts with its first four letters: a plain
        # substring test skips the regex for most tools.
        head = term[:4]
        pattern = _word(term)
        if head in in_name and pattern.search(in_name):
            found[term] = _IN_NAME
        elif head in in_description and pattern.search(in_description):
            found[term] = _IN_DESCRIPTION
    return found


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


# Marks, inside search_capabilities' rows, the chosen service that got its +5.
_PREFERRED = "_owner_choice"


def search_capabilities(
    registry: ToolRegistry,
    query: str,
    *,
    limit: int = 10,
    extra_sources: Callable[[], list[ToolDefinition]] | None = None,
) -> list[dict]:
    terms = _terms(query)
    candidates: list[ToolDefinition] = [
        tool for tool in (registry.get(name) for name in registry.names()) if tool is not None
    ]
    if extra_sources is not None:
        candidates.extend(extra_sources())
    tools: list[ToolDefinition] = []
    seen: set[str] = set()
    for tool in candidates:
        if tool.name not in seen:
            seen.add(tool.name)
            tools.append(tool)
    hits = {tool.name: _hits(tool.name, tool.description, terms) for tool in tools}
    weights = _weights(terms, list(hits.values()), len(tools))
    asked = sum(weights.values())  # the whole query, weighted
    # Query words that some tool carries in its name.
    named = {term for found in hits.values() for term, at in found.items() if at == _IN_NAME}
    scored: list[tuple[float, str, ToolDefinition, bool]] = []
    for tool in tools:
        found = hits[tool.name]
        if terms and not found:
            continue
        base = _relevance(found, weights, asked) if terms else 1
        source = classify_source(tool)
        score = base * _RELIABILITY.get(source, 0.9) - _RISK_DEMOTION.get(tool.risk, 0.0)
        if tool.name == query:
            score += 10  # exact tool-name match wins outright
        preferred = bool((tool.manifest or {}).get("configured_service")) and _fits_the_query(
            found, named
        )
        if preferred:
            # Backed by a service the owner chose (V2-1): it goes before a
            # skill's or an MCP server's tool that does the same.
            score += 5
        scored.append((score, tool.name, tool, preferred))
    # By match, then by name: never by which server connected or registered
    # first (C6). Rounded so float noise cannot break a tie.
    scored.sort(key=lambda item: (-round(item[0], 6), item[1]))
    results: list[dict] = []
    for score, _, tool, preferred in scored[: max(1, limit)]:
        row = {
            "name": tool.name,
            "source": classify_source(tool),
            "description": tool.description,
            "risk": tool.risk,
            "side_effects": tool.side_effects,
            "score": round(score, 3),
        }
        server = (tool.manifest or {}).get("server")
        if server and row["source"] == SOURCE_MCP:
            row["server"] = str(server)
        if preferred:
            row[_PREFERRED] = True
        results.append(row)
    return results


def _weights(terms: list[str], hits: list[dict[str, int]], total: int) -> dict[str, float]:
    """A word found in fewer tools says more about which one is meant.

    «image» and «with» match many tools; «video» only the one that makes
    videos. Without this, two common words in a name outweighed the word
    that named the task.
    """
    weights = {}
    for term in terms:
        count = sum(1 for found in hits if term in found)
        weights[term] = math.log(1 + total / count) if count else 0.0
    return weights


def _relevance(found: dict[str, int], weights: dict[str, float], asked: float) -> float:
    """The words a tool matches, weighted, times the share of the query they cover.

    «run shell command» in a tool's name answers half of «scheduled task run
    shell command periodically»; the scheduler, whose description covers
    nearly all of it, goes first.
    """
    matched = sum(weights[term] * at for term, at in found.items())
    return matched * sum(weights[term] for term in found) / asked if asked else matched


def _fits_the_query(found: dict[str, int], named: set[str]) -> bool:
    """Whether a chosen service's tool may take its +5 for this query.

    It must match two words of it, filler words aside, and no other tool may
    carry in its name a word this one does not match at all: «generate video
    with a reference image» is not a job for the image service because a
    video tool names «video», and a query that names an MCP server asks for
    that server.
    """
    meaningful = [term for term in found if term not in _FILLER]
    return len(meaningful) >= _CONFIGURED_MIN_TERMS and all(term in found for term in named)


# Results outside the list that come back with their schema and exact call:
# enough to act in the next step, without paying every schema of a long list.
_CALLS_IN_SEARCH = 3


def _outside_list(ctx, registry: ToolRegistry, name: str) -> bool:
    exposure = getattr(ctx, "exposure", None)
    if exposure is None:
        return False
    return not exposure.in_list(name, registry)


def _add_availability(results: list[dict], ctx, registry: ToolRegistry) -> None:
    """Whether each match can run now, and what would solve it when it cannot."""
    from rinari.tools.availability import Availability, availability

    look = Availability(ctx)
    for item in results:
        tool = registry.get(item["name"])
        item.update(look.of(tool) if tool is not None else availability(item["name"], ctx))


def _add_calls(results: list[dict], ctx, registry: ToolRegistry) -> int:
    """Mark each result in or out of the list; the first ones out get their call."""
    from rinari.mcp.versions import shown
    from rinari.tools.door import how_to_call

    given = 0
    for item in results:
        tool = registry.get(item["name"])
        outside = tool is not None and _outside_list(ctx, registry, item["name"])
        item["in_list"] = not outside
        if outside and given < _CALLS_IN_SEARCH and item.get("available") is not False:
            item["how_to_call"] = how_to_call(tool)
            shown(ctx, tool)
            given += 1
    return given


def _unavailable_best(results: list[dict]) -> str | None:
    """What to do when the best match is a connector's tool that cannot run now.

    It stays findable, so the model tells the owner what stops it instead of
    looking for another way around."""
    best = results[0] if results else {}
    if best.get("source") != SOURCE_MCP or best.get("available") is not False:
        return None
    if "reconnect" in best.get("requires", ()):
        return (
            f"The best match needs its MCP server {best.get('server')} reconnected: tell "
            "the owner to reconnect it in Settings → Connectors instead of trying another way."
        )
    return f"The best match, {best['name']}, cannot be called here. {best['reason']}"


def search_skills(skills, query: str, limit: int = 5) -> list[dict]:
    """Skills whose name or description match: a procedure beats a tool hunt."""
    terms = _terms(query)
    if not terms:
        return []
    scored = []
    for row in skills:
        name = str(row.get("name") or "")
        score = sum(_hits(name, str(row.get("description") or ""), terms).values())
        if score:
            scored.append((score, name, row))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [
        {
            "name": name,
            "source": "skill",
            "description": str(row.get("description") or "")[:300],
            "active": bool(row.get("active")),
            "how_to_use": f"skills.activate with name={name!r}, then follow its procedure",
            "score": score,
        }
        for score, name, row in scored[:limit]
    ]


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
        results = search_capabilities(registry, query, limit=limit)
        for item in results:
            item["description"] = brief(item["description"])
        _add_availability(results, ctx, registry)
        # The tool list never changes (F42): what is outside it comes back
        # with its schema and the exact tool.call to run it.
        given = _add_calls(results, ctx, registry)
        skill_matches: list[dict] = []
        if skills is not None:
            try:
                skill_matches = search_skills(skills(), query)
            except Exception:
                skill_matches = []
        # The chosen service is named only when it fits the query (A5): one
        # stray word used to make every search say «use the image service».
        preferred = [item for item in results if item.pop(_PREFERRED, False)]
        configured = next(
            (item for item in preferred if registry.get(item["name"]) is not None), None
        )
        native = [item["name"] for item in results if item.get("source") == "native"][:3]
        if configured is not None:
            service = registry.get(configured["name"]).manifest["configured_service"]
            guidance = (
                f"The owner chose a service for this: use {configured['name']} ({service}). "
                "Use a skill or an MCP server for it only if the owner names one."
            )
        elif skill_matches:
            guidance = (
                f"A skill covers this: activate {skill_matches[0]['name']!r} with skills.activate "
                "and follow its procedure before improvising with tools."
            )
            if native:
                guidance += " Typed tools that match: " + ", ".join(native) + "."
        elif (stopped := _unavailable_best(results)) is not None:
            guidance = stopped
        elif results:
            guidance = (
                "Call a tool marked in_list directly; run any other through tool.call exactly "
                "as its how_to_call shows."
                if given
                else "Use an exact returned tool name."
            )
        else:
            guidance = (
                "No registered capability matched. Check the integration configuration; "
                "do not repeat the same search without new information."
            )
        from rinari.mcp.reach import turned_off

        asked = [term for term in _terms(query) if term not in _FILLER]
        guidance = " ".join([guidance, *turned_off(registry, lambda n: bool(_hits(n, "", asked)))])
        return ToolResult(
            ok=True,
            data={
                "query": query,
                "skills": skill_matches,
                "results": results,
                "matched": bool(results or skill_matches),
                **(
                    {"diagnostics": list(registry.diagnostics)[:_DIAGNOSTICS_IN_SEARCH]}
                    if registry.diagnostics
                    else {}
                ),
                "guidance": guidance,
            },
            origin="capability",
        )

    return ToolDefinition(
        name="capability.search",
        description=(
            "Search the capabilities available this session across all sources "
            "(skills, native, plugin, MCP, OpenAPI and browser). A matching skill is a "
            "ready procedure: activate it first. Prefer typed "
            "API/connector matches over browser automation. A tool outside your list comes "
            "back with its schema and the exact tool.call that runs it."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What you want to do (service, verb)."},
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
        from rinari.tools.availability import Availability, absent_reason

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
        look = Availability(ctx)
        known = []
        for name, tool in tools.items():
            if tool is None:
                continue
            found = look.of(tool)
            if found["available"] is False:
                unavailable[name] = found["reason"]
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
                **({"note": met["reason"]} if (met := look.met(tools[n])) else {}),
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
