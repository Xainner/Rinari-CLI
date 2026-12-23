"""Memory service (phase 4): user, project, episodic, and pattern memory.

Design rules (AGENTS.md 21, harness.md section 69):

* The four stores stay separate; nothing auto-promotes a record between them.
* Records are created only through explicit stores/tools — the harness never
  auto-persists model inferences.
* Every record carries provenance; confidence is informational metadata.
* Stale handling: a new record with the same (kind, topic) supersedes the
  previous one, which is kept as history but never returned by reads.
  Consumers must treat durable memory as possibly stale and re-verify
  volatile facts.
* No secrets: a sensitivity filter rejects text that looks like credentials
  before anything touches storage.
"""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import json
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import islice
from typing import Any

from rinari.application.context import AppContext
from rinari.memory.forgotten import Readable, readable, visible_messages
from rinari.policy.session_grants import hand_on_copies
from rinari.presence import is_presence
from rinari.shared.clock import now_iso
from rinari.shared.errors import ConflictError, InvalidUsageError, NotFoundError
from rinari.shared.redaction import REDACTED, redact_text
from rinari.storage.repositories.memory import PROJECT_KINDS, USER_KINDS, USER_PLACES

MEM_MAX_TEXT = 4096
MEM_MAX_SUMMARY = 400
MEM_MAX_PROVENANCE = 256
MEM_PROMPT_MAX_CHARS = 12000
MEM_SOURCE_QUOTE_MAX = 4096

# Learned facts (memory.propose): what Rinari learns while working, not what
# the owner dictated. One short fact per record keeps the prompt list compact.
LEARNED_FACTS_KEY = "memory.learned_facts"
LEARNED_FACTS_MODES = ("ask", "auto")
LEARNED_KINDS = (
    "environment",
    "workflow",
    "preference",
    "fact",
    "person",
    "resource",
    "decision",
)
#: «Sobre ti» (#71): what the owner told in the welcome, always in the prompt.
ABOUT_TOPICS = {"name": "about:name", "uses": "about:uses", "preferences": "about:preferences"}
LEARNED_PROVENANCE_PREFIX = "learned:"
MEM_LEARNED_MAX_TEXT = 600
# Facts the model needs before it acts (hosts, ports, how to start things)
# ride in their own short list so ranking against the message never drops them.
CONTEXT_KINDS = ("environment", "workflow")
MEM_CONTEXT_MAX_ITEMS = 20
MEM_CONTEXT_MAX_CHARS = 2500
MEM_CONTEXT_LINE_MAX = 300
_EPISODE_FIELDS = {"summary": 2, "outcome": 1}
_SIMILAR_RATIO = 0.9
# Candidates the model wrote itself: their text lives in the row, so the owner
# can approve them without re-reading a message (and during a turn).
MODEL_CANDIDATE_CLASSES = ("agent_sensitive", "learned", "learned_sensitive")
_SENSITIVE_CLASSES = ("sensitive", "agent_sensitive", "learned_sensitive")

# Portable memory (memory.export / memory.import): one JSON file the owner
# saves and loads elsewhere. Bounded so an import fits one protocol line.
MEMORY_BUNDLE_FORMAT = "rinari-memory"
MEMORY_BUNDLE_VERSION = 1
MEMORY_BUNDLE_MAX_RECORDS = 5000
MEMORY_BUNDLE_MAX_SUPPRESSIONS = 50000
_HEX64 = re.compile(r"[0-9a-f]{64}")
_BUNDLE_DATE = re.compile(r"\d{4}-\d{2}-\d{2}T[0-9:.+\-Z]{2,40}")
_EPOCH = "1970-01-01T00:00:00Z"


def _bundle_date(value: object) -> bool:
    return isinstance(value, str) and _BUNDLE_DATE.fullmatch(value) is not None


def _bundle_number(value: object) -> float | int:
    number = round(float(value), 3) if isinstance(value, (int, float)) else 1.0
    return int(number) if number.is_integer() else number


def _canonical_numbers(value: object) -> object:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: _canonical_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_canonical_numbers(item) for item in value]
    return value


#: Where a personal record is read back, said with the result (Presence, 8-dic: she
#: said «in your general memory» of one that only this chat reads).
_PLACE_SAID = {
    "general": "read in every conversation",
    "chat": "read only in this conversation",
    "profile": "read only with this profile",
    "agent": "read only by this agent",
    "team": "read only by this team",
}


def _where(store: str, place: str | None) -> dict[str, str]:
    if store != "user":
        return {"place": "project", "read": "read in this project"}
    place = place or "general"
    return {"place": place, "read": _PLACE_SAID.get(place, f"read only in its {place}")}


@dataclass(frozen=True, slots=True)
class MemoryCandidate:
    """A bounded owner-message proposal before durable memory exists."""

    topic: str
    text: str
    kind: str
    confidence: float
    classification: str
    reason: str = ""


class MemoryConflictError(ConflictError, InvalidUsageError):
    """Optimistic concurrency failure with a protocol-stable error type."""


class MemoryNotFoundError(NotFoundError, InvalidUsageError):
    """Requested live memory record is absent."""


# Heuristic secret detection. These are recall-oriented patterns (catch real
# secrets, tolerate some false positives: a rejected memory is cheap, a
# stored secret is not). The known-secrets list from provider credentials
# is matched verbatim in addition to the patterns.
_SENSITIVE_PATTERNS: tuple[re.Pattern, ...] = (
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),  # OpenAI-style keys
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),  # GitHub tokens
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),  # AWS access key ids
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),  # Slack tokens
    re.compile(r"\b[os]k[a-z]{4}-[A-Za-z0-9-]{10,}"),  # OpenAI service/API keys
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"),  # JWT
    re.compile(
        r"(?i)(api[_-]?key|secret|access[_-]?key|token|password|passwd|bearer)\s*[:=]\s*['\"]?"
        r"[A-Za-z0-9_\-./+=]{12,}"
    ),
    re.compile(
        r"(?i)\b(?:contrase(?:ña|na)|password|passwd|token|api[ _-]?key|clave privada)\b"
        r"\s*(?:es|is|[:=])\s*[^\s,.;]{3,}"
    ),
    re.compile(r"(?i)\bauthorization\s*:\s*(bearer|basic)\s+[A-Za-z0-9_\-./+=]{8,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY"),
)

# Personal data that waits for the owner even in automatic mode (whole words).
_CONSENT_MARKERS = re.compile(
    r"\b(?:"
    r"salud|m[eé]dic(?:o|a|os|as|ina|inas|amento|amentos|aci[oó]n|aciones)"
    r"|medical|medication|diab[eé]t\w*|insulin\w*|enfermedad(?:es)?|illness|disease"
    r"|embaraz\w*|pregnan\w*|terapia|psic[oó]log\w*|psiqui[aá]tr\w*"
    r"|salario|sueldo|salary|deudas?|debts?|dinero|money|financ\w*|hipoteca|mortgage"
    r"|banco|bancari[oa]s?|bank account|tarjetas? de (?:cr[eé]dito|d[eé]bito)"
    r"|credit card|debit card"
    r"|[ií]ntim[oa]s?|intimidad|sexual\w*|pareja"
    r"|direcci[oó]n|domicilio|home address"
    r"|documentos? de identidad|pasaporte|passport|c[eé]dula|dni|ssn"
    r")\b"
)
# Infrastructure that reads like personal data: an IP «dirección», a test
# bench, a graphics card, pair programming.
_CONSENT_INFRA = re.compile(
    r"direcci[oó]n(?:es)?\s+(?:ip|mac|de\s+red|del?\s+(?:servidor|host|equipo|api|"
    r"repositorio|servicio|proxy|gateway))"
    r"|banco\s+de\s+pruebas"
    r"|(?:programaci[oó]n|programar|trabajar|trabajo)\s+en\s+pareja"
)


# Generic long-blob candidates: matched with a character-diversity check so
# repeated-character filler (test input, padding) does not trip the filter,
# while a real 64+ char token/blob does. 48+ hex: 40-char git SHAs remain
# legitimate memory content.
_BLOB_PATTERNS: tuple[re.Pattern, ...] = (
    re.compile(r"[A-Za-z0-9+/]{64,}={0,2}"),
    re.compile(r"\b[0-9a-f]{48,}\b"),
)


def _normalize_topic(topic: str) -> str:
    return " ".join(topic.strip().lower().split())


def _normalize_text(text: str) -> str:
    return " ".join(text.strip().lower().split())


def _fold(value: str) -> str:
    """Casefold and drop accents, so `configuración` finds `configuracion`."""
    decomposed = unicodedata.normalize("NFKD", (value or "").casefold())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


# Words that carry no meaning for recall in the two languages Rinari is used
# in most; without them "el servidor de la casa" ranks by "servidor", "casa".
_STOPWORD_TEXT = (
    "a al como con de del el en es la las lo los para por que se su un una y "
    "an and are as at be by for from how in is it of on or that the this to was what with"
)
_STOPWORDS = frozenset(_STOPWORD_TEXT.split())
_MAX_QUERY_TERMS = 12


def query_terms(query: str) -> tuple[str, ...]:
    tokens = re.findall(r"\w{2,}", _fold(query))
    return tuple(dict.fromkeys(t for t in tokens if t not in _STOPWORDS))[:_MAX_QUERY_TERMS]


def _term_in(term: str, haystack: str) -> bool:
    # Short terms (ip, db, ssh) match at a word start only: as substrings
    # they would hit half the corpus ("ip" in "script").
    if len(term) <= 3:
        return re.search(rf"(?<!\w){re.escape(term)}", haystack) is not None
    return term in haystack


def rank_by_terms(
    rows: list[dict], query: str, fields: dict[str, int], *, limit: int
) -> list[dict]:
    """Rows that match the query terms, best first; recency breaks ties.

    `rows` arrive newest first. Ranking is by how many distinct terms a row
    contains, then by the weighted fields they hit, then by recency. A query
    with no meaningful terms keeps plain recency order. A whole-query match
    was the only thing the old LIKE found, so it still earns a bonus.
    """
    terms = query_terms(query)
    if not terms:
        return rows[:limit]
    phrase = " ".join(_fold(query).split())
    scored: list[tuple[int, int, int, dict]] = []
    for index, row in enumerate(rows):
        hits = 0
        score = 0
        haystacks = {name: _fold(str(row.get(name) or "")) for name in fields}
        for term in terms:
            matched = False
            for name, weight in fields.items():
                if _term_in(term, haystacks[name]):
                    score += weight
                    matched = True
            hits += int(matched)
        if not hits:
            continue
        if len(terms) > 1 and any(phrase in haystacks[name] for name in fields):
            score += 2
        scored.append((-hits, -score, index, row))
    scored.sort(key=lambda item: item[:3])
    return [item[3] for item in scored[:limit]]


def _similar(a: str, b: str) -> bool:
    left, right = _fold(_normalize_text(a)), _fold(_normalize_text(b))
    if left == right:
        return True
    return difflib.SequenceMatcher(None, left, right).ratio() >= _SIMILAR_RATIO


# A correction keeps the words of a fact and changes a value: a number, a
# path, an identifier, a quoted span. Told apart by shape, in any language.
_FACT_TOKEN = re.compile(r"`[^`]*`|\"[^\"]*\"|“[^”]*”|\S+")
_QUOTES = {"`": "`", '"': '"', "“": "”"}
_LEADING = "([{<«¡¿'\""
_TRAILING = ".,;:!?)]}>»'\""
_JOINED = re.compile(r"\w[_.:@=$#]\w")
_CAMEL = re.compile(r"[a-z][A-Z]")
_SLOT = "\x00"
# Scripts written without spaces between words (Han, kana, Thai, Lao, Khmer,
# Myanmar, Tibetan): each character is a word, and each run of anything else
# (digits, Latin text) one token, so their facts compare word by word too.
_UNSPACED = (
    "\u0e00-\u0eff\u0f00-\u0fff\u1000-\u109f\u1780-\u17ff\u3000-\u30ff\u31f0-\u31ff"
    "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff61-\uff9f\U00020000-\U0003134f"
)
_PIECE = re.compile(f"[{_UNSPACED}]|[^{_UNSPACED}]+")
#: Punctuation that ends a value without being part of it stays (a path, a share).
_KEPT_AT_END = "/\\%#"


def _is_value(token: str) -> bool:
    return (
        any(ch.isdigit() for ch in token)
        or "/" in token
        or "\\" in token
        or bool(_JOINED.search(token))
        or bool(_CAMEL.search(token))
        or (len(token) > 1 and token[0] in "-.$%" and (token[1].isalnum() or token[1] == "-"))
    )


def _bare(piece: str) -> str:
    """A token without the punctuation around it, in any script."""
    start, end = 0, len(piece)
    while start < end and (
        piece[start] in _LEADING or unicodedata.category(piece[start]) in ("Ps", "Pi")
    ):
        start += 1
    while end > start and (
        piece[end - 1] in _TRAILING
        or (unicodedata.category(piece[end - 1])[0] == "P" and piece[end - 1] not in _KEPT_AT_END)
    ):
        end -= 1
    return piece[start:end]


def _fact_shape(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(the words of a fact with a slot for each value, its values)."""
    words: list[str] = []
    values: list[str] = []
    for token in _FACT_TOKEN.findall(text or ""):
        quoted = len(token) > 1 and token[-1] == _QUOTES.get(token[0])
        for piece in (token,) if quoted else _PIECE.findall(token):
            if quoted:
                value = _fold(piece[1:-1].strip())
            else:
                bare = _bare(piece)
                if not bare:
                    continue
                if not _is_value(bare):
                    words.append(_fold(bare))
                    continue
                value = _fold(bare)
            if value:
                words.append(_SLOT)
                values.append(value)
    return tuple(words), tuple(values)


def _changed_value(old: str, new: str, old_topic: str = "", new_topic: str = "") -> bool:
    """Whether `new` corrects the value `old` states: «the server port is
    8080» and «the server port is 8081».

    The same words in the same order with exactly one value changed and every
    other value the same; the changed value is the last thing the fact says
    (punctuation aside), after at least two words. The same topic, not empty,
    may stand for those two words («Port: 8080»), never for the rest: a value
    before the end may be what the fact is about. «node1 has a GPU» and «node2
    has a GPU», or «CLI #119 merged as 0c821ca» and «CLI #120 merged as
    2a00ddf», are two facts, whatever their topics.
    """
    old_words, old_values = _fact_shape(old)
    new_words, new_values = _fact_shape(new)
    if old_words != new_words or len(old_values) != len(new_values):
        return False
    pairs = enumerate(zip(old_values, new_values, strict=True))
    changed = [index for index, (before, after) in pairs if before != after]
    if len(changed) != 1:
        return False
    where = [index for index, word in enumerate(new_words) if word == _SLOT][changed[0]]
    if where != len(new_words) - 1:
        return False
    topic = _normalize_topic(new_topic)
    return where >= 2 or bool(topic and topic == _normalize_topic(old_topic))


def _restates(old: str, new: str) -> bool:
    """Whether `new` says what `old` says: nearly the same words, the very same
    values. A fact whose values differ is never a duplicate: it is a
    correction (`_changed_value`) or a fact of its own."""
    return _similar(old, new) and _fact_shape(old)[1] == _fact_shape(new)[1]


#: Share of words two facts have in the same order to name one beside the other.
_SIMILAR_WORDS = 0.8


def _may_conflict(old: dict, text: str, topic: str, kind: str) -> bool:
    """Whether a record may state what a new fact states, another way: the
    same words, or nearly («the server port is now 8081»), with other values,
    or another text under the same kind and topic. The model settles it;
    nothing is retired for it."""
    if _normalize_text(old["text"]) == _normalize_text(text):
        return False
    old_words, old_values = _fact_shape(old["text"])
    new_words, new_values = _fact_shape(text)
    if old_values != new_values and (
        _similar(old["text"], text)
        or difflib.SequenceMatcher(None, old_words, new_words).ratio() >= _SIMILAR_WORDS
    ):
        return True
    same = _normalize_topic(topic)
    return bool(same) and old.get("kind") == kind and _normalize_topic(old["topic"]) == same


def _suppression_hashes(topic: str, text: str) -> tuple[str, str]:
    """Return minimal hashes used to keep an explicitly forgotten pair out."""
    return (
        hashlib.sha256(_normalize_topic(topic).encode("utf-8")).hexdigest(),
        hashlib.sha256(_normalize_text(text).encode("utf-8")).hexdigest(),
    )


def find_sensitive_match(text: str, known_secrets: list[str] | tuple[str, ...] = ()) -> str | None:
    """Return a short reason if text looks secret-bearing, else None."""
    if not text:
        return None
    for secret in known_secrets:
        if secret and secret in text:
            return "contains a known credential value"
    for pattern in _SENSITIVE_PATTERNS:
        if pattern.search(text):
            return "matches a credential pattern"
    for pattern in _BLOB_PATTERNS:
        match = pattern.search(text)
        if match is not None and len(set(match.group(0))) >= 20:
            return "matches a credential pattern"
    return None


def candidate_view(row: dict | None) -> dict | None:
    """Candidate as the desktop reads it: store scope and sensitivity are
    explicit, so a card never has to decode the classification."""
    if row is None:
        return None
    view = dict(row)
    view["scope"] = view.get("scope") or "user"
    view["sensitive"] = view.get("classification") in _SENSITIVE_CLASSES
    return view


class MemoryService:
    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx

    @property
    def repo(self):
        return self._ctx.memory_repo

    def _user_view(self, row: dict | None) -> dict | None:
        if row is None:
            return None
        view = dict(row)
        view["sources"] = [
            {
                "session_id": source["session_id"],
                "message_id": source["message_id"],
                "source_hash": source["source_hash"],
                "created_at": source["created_at"],
                "revoked_at": source["revoked_at"],
            }
            for source in self.repo.sources_for_memory(row["id"])
        ]
        view["scope"] = "user"
        return view

    @staticmethod
    def _project_view(row: dict | None) -> dict | None:
        if row is None:
            return None
        return {**row, "scope": "project"}

    # -- internals -------------------------------------------------------------

    def _now(self) -> str:
        return now_iso(self._ctx.clock)

    def _check_sensitive(self, text: str, field: str = "text") -> None:
        reason = find_sensitive_match(text)
        if reason is not None:
            raise InvalidUsageError(
                f"memory {field} {reason}; secrets must never be stored in memory",
                hint="Remove the secret and re-store the memory without it.",
            )

    @staticmethod
    def _require(text: str, field: str) -> str:
        if not isinstance(text, str):
            raise InvalidUsageError(f"{field} must be a string")
        cleaned = text.strip()
        if not cleaned:
            raise InvalidUsageError(f"{field} is required")
        return cleaned

    def _bounded(self, value: str, field: str, maximum: int) -> str:
        cleaned = self._require(value, field)
        if len(cleaned) > maximum:
            raise InvalidUsageError(f"memory {field} exceeds {maximum} characters")
        return cleaned

    @staticmethod
    def _confidence(value: float) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidUsageError("confidence must be between 0 and 1")
        result = float(value)
        if not 0.0 <= result <= 1.0:
            raise InvalidUsageError("confidence must be between 0 and 1")
        return result

    def _remember(
        self,
        *,
        store: str,
        root: str | None,
        kind: str,
        topic: str,
        text: str,
        provenance: str,
        confidence: float,
        source: dict | None = None,
        place: str = "general",
        place_ref: str | None = None,
        origin_session_id: str | None = None,
        by_topic: bool = True,
    ) -> dict:
        """Shared remember path for user/project with conflict supersede.

        A personal record lives in one place (#75): the same topic in another
        place (another chat, another profile) is a different record. A learned
        fact (`by_topic=False`) does not replace a record for its topic alone:
        only a correction of its value does (`_supersede_corrected`).
        """
        topic_n = self._bounded(topic, "topic", 128)
        text = self._bounded(text, "text", MEM_MAX_TEXT)
        if provenance is None:
            provenance = "agent"
        provenance = self._bounded(provenance, "provenance", MEM_MAX_PROVENANCE)
        confidence = self._confidence(confidence)
        self._check_sensitive(topic_n, "topic")
        self._check_sensitive(text)
        self._check_sensitive(provenance, "provenance")
        _, text_hash = _suppression_hashes(topic_n, text)
        with self.repo._db.transaction():
            if store == "user" and self.repo.suppression_exists(text_hash):
                raise InvalidUsageError(
                    "this memory was explicitly forgotten and cannot be recreated automatically"
                )
            now = self._now()
            memory_id = self._ctx.ids.new(f"mem-{store}")
            if store == "user" and self.repo.record_suppression_exists(memory_id):
                raise InvalidUsageError(
                    "this memory record was explicitly forgotten and cannot be restored"
                )

            prefix = _normalize_topic(topic_n)
            if store == "user":
                active = [
                    row
                    for row in self.repo.user_live()
                    if row["kind"] == kind
                    and _normalize_topic(row["topic"]) == prefix
                    and (row.get("place") or "general") == place
                    and row.get("place_ref") == place_ref
                ]
            else:
                active = [
                    row
                    for row in self.repo.project_live(root)
                    if row["kind"] == kind and _normalize_topic(row["topic"]) == prefix
                ]

            action = "created"
            normalized = _normalize_text(text)
            for row in active:
                if _normalize_text(row["text"]) == normalized:
                    # Idempotent re-statement: refresh, do not duplicate.
                    if store == "user":
                        self.repo.user_update(
                            row["id"],
                            {"provenance": provenance, "confidence": confidence},
                            now,
                        )
                    else:
                        self.repo.project_update(
                            root,
                            row["id"],
                            {"provenance": provenance, "confidence": confidence},
                            now,
                        )
                    if source is not None:
                        existing_sources = self.repo.sources_for_memory(row["id"], live_only=True)
                        if not any(
                            item["session_id"] == source["session_id"]
                            and item["message_id"] == source["message_id"]
                            for item in existing_sources
                        ):
                            self.repo.source_insert(
                                {
                                    "id": self._ctx.ids.new("mem-source"),
                                    "memory_id": row["id"],
                                    "session_id": source["session_id"],
                                    "message_id": source["message_id"],
                                    "source_hash": source["source_hash"],
                                    "quote": source["quote"][:MEM_SOURCE_QUOTE_MAX],
                                    "created_at": now,
                                }
                            )
                    action = "refreshed"
                    return {
                        "id": row["id"],
                        "store": store,
                        "kind": kind,
                        "action": action,
                        **_where(store, place),
                    }
                if not by_topic:
                    continue
                if store == "user":
                    self.repo.user_supersede(row["id"], memory_id, now)
                else:
                    self.repo.project_supersede(root, row["id"], memory_id, now)
                action = "superseded"

            if store == "user":
                self.repo.user_insert(
                    {
                        "id": memory_id,
                        "kind": kind,
                        "topic": topic_n,
                        "text": text,
                        "provenance": provenance,
                        "confidence": confidence,
                        "created_at": now,
                        "updated_at": now,
                        "place": place,
                        "place_ref": place_ref,
                        "source_session_id": origin_session_id or (source or {}).get("session_id"),
                    }
                )
                if source is not None:
                    self.repo.source_insert(
                        {
                            "id": self._ctx.ids.new("mem-source"),
                            "memory_id": memory_id,
                            "session_id": source["session_id"],
                            "message_id": source["message_id"],
                            "source_hash": source["source_hash"],
                            "quote": source["quote"][:MEM_SOURCE_QUOTE_MAX],
                            "created_at": now,
                        }
                    )
            else:
                self.repo.project_insert(
                    {
                        "id": memory_id,
                        "project_root": root,
                        "kind": kind,
                        "topic": topic_n,
                        "text": text,
                        "provenance": provenance,
                        "confidence": confidence,
                        "created_at": now,
                        "updated_at": now,
                        "source_session_id": origin_session_id,
                    }
                )
            return {
                "id": memory_id,
                "store": store,
                "kind": kind,
                "topic": topic_n,
                "action": action,
                **_where(store, place),
            }

    # -- user memory -------------------------------------------------------------

    def remember_user(
        self,
        text: str,
        *,
        kind: str = "preference",
        topic: str,
        provenance: str = "agent",
        confidence: float = 1.0,
        source: dict | None = None,
        place: str = "general",
        place_ref: str | None = None,
        origin_session_id: str | None = None,
        by_topic: bool = True,
    ) -> dict:
        if kind not in USER_KINDS:
            raise InvalidUsageError(f"user memory kind must be one of: {', '.join(USER_KINDS)}")
        place, place_ref = self._check_place(place, place_ref)
        return self._remember(
            store="user",
            root=None,
            kind=kind,
            topic=topic,
            text=text,
            provenance=provenance,
            confidence=confidence,
            source=source,
            place=place,
            place_ref=place_ref,
            origin_session_id=origin_session_id,
            by_topic=by_topic,
        )

    # -- places (#75) --------------------------------------------------------------

    @staticmethod
    def _check_place(place: str | None, place_ref: str | None) -> tuple[str, str | None]:
        place = place or "general"
        if place not in USER_PLACES:
            raise InvalidUsageError(f"place must be one of: {', '.join(USER_PLACES)}")
        if place == "general":
            return place, None
        if not place_ref:
            raise InvalidUsageError(f"a {place} memory needs its {place}")
        return place, place_ref

    def place_ref_for(self, place: str, session_id: str | None) -> str | None:
        """The profile, chat or agent a place points at, from the conversation."""
        if place == "chat":
            return session_id
        if place == "profile" and session_id:
            record = self._ctx.session_repo.get(session_id)
            return getattr(record, "rinari_profile_id", None) or "default"
        if place == "agent":
            return self._agent_of(session_id)
        if place == "team":
            return self._team_of(session_id)
        return None

    def place_for(self, place: str, session_id: str | None) -> tuple[str, str | None]:
        """Where something learned in this conversation goes.

        Rinari Agency (D-7): what an agent learns in its direct chat is its
        own memory, and what it learns in a post is its team's; never the
        owner's general or profile memory.
        """
        team_id = self._team_of(session_id)
        if team_id and place in ("general", "profile", "agent"):
            return "team", team_id
        agent_id = self._agent_of(session_id)
        if agent_id and place in ("general", "profile"):
            return "agent", agent_id
        return place, self.place_ref_for(place, session_id)

    def _team_of(self, session_id: str | None) -> str | None:
        """The team of a post; none once its agent left the team (the post is gone)."""
        if not session_id:
            return None
        record = self._ctx.session_repo.get(session_id)
        repo = getattr(self._ctx, "team_repo", None)
        if record is None or repo is None:
            return getattr(record, "team_id", None)
        return repo.active_team(record)

    def _agent_of(self, session_id: str | None) -> str | None:
        if not session_id:
            return None
        record = self._ctx.session_repo.get(session_id)
        return getattr(record, "agent_id", None)

    def _profile_of(self, session_id: str | None) -> str | None:
        if not session_id:
            return None
        record = self._ctx.session_repo.get(session_id)
        return (getattr(record, "rinari_profile_id", None) or "default") if record else None

    def visible_user_rows(
        self, profile_id: str | None = None, session_id: str | None = None
    ) -> list[dict]:
        """General memory, plus this profile's, this chat's, its agent's and its team's (#75)."""
        if profile_id is None:
            profile_id = self._profile_of(session_id)
        sees = self._place_filter(profile_id, session_id)
        return [row for row in self.repo.user_live() if sees(row)]

    def _place_filter(self, profile_id: str | None, session_id: str | None):
        """Whether a row with a `place` (a memory, a candidate) is this conversation's to see."""
        agent_id = self._agent_of(session_id)
        team_id = self._team_of(session_id)

        def sees(row: dict) -> bool:
            place = row.get("place") or "general"
            ref = row.get("place_ref")
            return (
                place == "general"
                or (place == "profile" and bool(profile_id) and ref == profile_id)
                or (place == "chat" and bool(session_id) and ref == session_id)
                or (place == "agent" and bool(agent_id) and ref == agent_id)
                or (place == "team" and bool(team_id) and ref == team_id)
            )

        return sees

    def move(
        self,
        memory_id: str,
        place: str,
        *,
        place_ref: str | None = None,
        project_root: str | None = None,
    ) -> dict:
        """Move a record to another place, also between personal and project memory."""
        user_row = self.repo.user_get(memory_id)
        project_row = None if user_row else self.repo.project_get_by_id(memory_id)
        if user_row is None and project_row is None:
            raise MemoryNotFoundError(f"memory not found: {memory_id}")
        now = self._now()
        if place == "project":
            if not project_root:
                raise InvalidUsageError("moving to a project needs the project")
            if project_row is not None and project_row["project_root"] == project_root:
                return self._project_view(project_row) or {}
            source = user_row or project_row
            assert source is not None
            kind = source["kind"] if source["kind"] in PROJECT_KINDS else "fact"
            with self.repo._db.transaction():
                result = self.remember_project(
                    project_root,
                    source["text"],
                    kind=kind,
                    topic=source["topic"],
                    provenance=source.get("provenance") or "moved",
                    confidence=float(source.get("confidence") or 1.0),
                )
                if user_row is not None:
                    self.repo.user_delete(memory_id)
                else:
                    self.repo.project_delete(str(project_row["project_root"]), memory_id)
            return self._project_view(self.repo.project_get(project_root, result["id"])) or {}
        place, place_ref = self._check_place(place, place_ref)
        if user_row is not None:
            self.repo.user_set_place(memory_id, place, place_ref, now)
            return self.get_user(memory_id) or {}
        assert project_row is not None
        kind = project_row["kind"] if project_row["kind"] in USER_KINDS else "fact"
        with self.repo._db.transaction():
            result = self.remember_user(
                project_row["text"],
                kind=kind,
                topic=project_row["topic"],
                provenance=project_row.get("provenance") or "moved",
                confidence=float(project_row.get("confidence") or 1.0),
                place=place,
                place_ref=place_ref,
            )
            self.repo.project_delete(str(project_row["project_root"]), memory_id)
        return self.get_user(result["id"]) or {}

    # -- «Sobre ti» (#71) --------------------------------------------------------

    def about_get(self) -> dict:
        rows = {
            row["topic"]: row
            for row in self.repo.user_live()
            if row["topic"] in ABOUT_TOPICS.values()
            and (row.get("place") or "general") == "general"
        }
        name = rows.get(ABOUT_TOPICS["name"])
        uses = rows.get(ABOUT_TOPICS["uses"])
        preferences = rows.get(ABOUT_TOPICS["preferences"])
        stamps = [str(row.get("updated_at") or "") for row in rows.values()]
        return {
            "name": _about_value(name),
            "uses": [
                part.strip() for part in (_about_value(uses) or "").split(";") if part.strip()
            ],
            "preferences": _about_value(preferences),
            "updated_at": max(stamps) if stamps else None,
        }

    def about_set(
        self, *, name: str | None, uses: list[str] | None, preferences: str | None
    ) -> dict:
        """What the owner told in the welcome; answering again replaces it.

        These are the owner's own words, so no approval: they go straight to
        general memory. The name is always in the prompt.
        """
        values = {
            "name": (name or "").strip()[:60],
            "uses": "; ".join(
                part.strip()[:80] for part in (uses or []) if isinstance(part, str) and part.strip()
            )[:600],
            "preferences": (preferences or "").strip()[:1000],
        }
        kinds = {"name": "preference", "uses": "fact", "preferences": "preference"}
        for value in values.values():
            if value:
                self._check_sensitive(value)
        with self.repo._db.transaction():
            now = self._now()
            for key, value in values.items():
                topic = ABOUT_TOPICS[key]
                for row in self.repo.user_live():
                    if row["topic"] == topic:
                        self.repo.user_delete(row["id"])
                if value:
                    self.repo.user_insert(
                        {
                            "id": self._ctx.ids.new("mem-user"),
                            "kind": kinds[key],
                            "topic": topic,
                            "text": value,
                            "provenance": "owner:welcome",
                            "confidence": 1.0,
                            "created_at": now,
                            "updated_at": now,
                        }
                    )
        return self.about_get()

    def _user_rows_for(self, session_id: str | None) -> list[dict]:
        """A conversation reads only what it may see; the owner's panel (no session) reads all."""
        if session_id:
            return self.visible_user_rows(session_id=session_id)
        return self.repo.user_live()

    def search_user(
        self,
        query: str = "",
        *,
        kind: str | None = None,
        limit: int = 20,
        session_id: str | None = None,
    ) -> list[dict]:
        rows = [
            row for row in self._user_rows_for(session_id) if kind is None or row["kind"] == kind
        ]
        ranked = rank_by_terms(rows, query, {"topic": 3, "text": 2}, limit=max(1, min(limit, 200)))
        return [self._user_view(row) for row in ranked]

    def list_user(
        self, *, limit: int = 100, kind: str | None = None, session_id: str | None = None
    ) -> list[dict]:
        rows = [
            row for row in self._user_rows_for(session_id) if kind is None or row["kind"] == kind
        ]
        return [self._user_view(row) for row in rows[: max(1, min(limit, 500))]]

    def may_change_user(self, memory_id: str, session_id: str | None) -> bool:
        """Whether a conversation may edit or forget this personal memory.

        Rinari Agency: an agent's direct chat changes only its agent's memory,
        a post only its agent's or its team's; never the owner's nor another
        agent's or team's. Rinari's own conversations change what they see.
        The owner's panel (no session) changes anything.
        """
        row = self.repo.user_get(memory_id)
        if row is None:
            return False
        if not session_id:
            return True
        agent_id = self._agent_of(session_id)
        team_id = self._team_of(session_id)
        if agent_id or team_id:
            place = row.get("place") or "general"
            ref = row.get("place_ref")
            return (place == "agent" and ref == agent_id) or (
                place == "team" and bool(team_id) and ref == team_id
            )
        return any(
            item["id"] == memory_id for item in self.visible_user_rows(session_id=session_id)
        )

    def get_user(self, memory_id: str) -> dict | None:
        return self._user_view(self.repo.user_get(memory_id))

    def update_user(
        self,
        memory_id: str,
        *,
        text: str | None = None,
        topic: str | None = None,
        confidence: float | None = None,
        provenance: str | None = None,
        expected_version: str | None = None,
        expected_revision: int | None = None,
        owner_consent: bool = False,
    ) -> dict:
        with self.repo._db.transaction():
            existing = self.repo.user_get(memory_id)
            if existing is None:
                raise MemoryNotFoundError(f"user memory not found: {memory_id}")
            if expected_version is not None and existing.get("updated_at") != expected_version:
                raise MemoryConflictError("memory version conflict; recall the current record")
            if (
                expected_revision is not None
                and int(existing.get("revision", 1)) != expected_revision
            ):
                raise MemoryConflictError("memory revision conflict; recall the current record")
            fields: dict = {}
            if text is not None:
                text = self._require(text, "text")
                if len(text) > MEM_MAX_TEXT:
                    raise InvalidUsageError("memory text exceeds 4096 characters")
                self._check_sensitive(text)
                fields["text"] = text
            if topic is not None:
                topic = self._require(topic, "topic")
                if len(topic) > 128:
                    raise InvalidUsageError("memory topic exceeds 128 characters")
                self._check_sensitive(topic, "topic")
                fields["topic"] = topic
            if confidence is not None:
                if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
                    raise InvalidUsageError("confidence must be between 0 and 1")
                if not 0.0 <= float(confidence) <= 1.0:
                    raise InvalidUsageError("confidence must be between 0 and 1")
                fields["confidence"] = float(confidence)
            if provenance is not None:
                provenance = self._bounded(provenance, "provenance", MEM_MAX_PROVENANCE)
                self._check_sensitive(provenance, "provenance")
                fields["provenance"] = provenance
            next_topic = fields.get("topic", existing["topic"])
            next_text = fields.get("text", existing["text"])
            if not owner_consent and self.requires_owner_consent(next_topic, next_text):
                raise InvalidUsageError(
                    "sensitive personal memory requires explicit owner approval"
                )
            _, text_hash = _suppression_hashes(next_topic, next_text)
            if self.repo.suppression_exists(text_hash):
                raise InvalidUsageError(
                    "this memory was explicitly forgotten and cannot be recreated automatically"
                )
            fields = {k: v for k, v in fields.items() if existing.get(k) != v}
            if fields:
                self.repo.user_update(memory_id, fields, self._now())
            return self.repo.user_get(memory_id)

    def forget_user(
        self, memory_id: str, *, expected_revision: int | None = None, undo: bool = False
    ) -> bool:
        """Forget a personal record, and every live duplicate of its text.

        What it had replaced stays retired with it: forgetting the current
        value of a fact forgets the fact. Only `undo` (the «Deshacer» of the
        card that announced the save) puts back the records it replaced, a
        correction's earlier value or a record the same topic superseded.
        """
        source_sessions: set[str] = set()
        with self.repo._db.transaction():
            existing = self.repo.user_get(memory_id)
            if existing is None:
                return False
            if (
                expected_revision is not None
                and int(existing.get("revision", 1)) != expected_revision
            ):
                raise MemoryConflictError("memory revision conflict; recall the current record")
            topic_hash, text_hash = _suppression_hashes(existing["topic"], existing["text"])
            self.repo.suppression_insert(
                topic_hash=topic_hash, text_hash=text_hash, created_at=self._now()
            )
            now = self._now()
            # Undoing a save puts back what it replaced (`_supersede_corrected`,
            # `_remember`): the earlier value and its history stay.
            restored = (
                [
                    row
                    for row in self.repo.user_superseded_by(memory_id)
                    if not self.repo.record_suppression_exists(row["id"])
                    and not self.repo.suppression_exists(
                        _suppression_hashes(row["topic"], row["text"])[1]
                    )
                ]
                if undo
                else []
            )
            kept: set[str] = set()
            for row in restored:
                kept.update(self.repo.user_lineage_ids(row["id"]))
            # A forgotten fact must not be extracted again from an owner
            # message, including when the wording is paraphrased later by a
            # deferred extractor. Keep only message ids and a hash; the quote
            # is not copied into the suppression ledger.
            normalized = _normalize_text(existing["text"])
            matching = [
                row for row in self.repo.user_live() if _normalize_text(row["text"]) == normalized
            ]
            lineage_ids: set[str] = set()
            for row in matching:
                lineage_ids.update(self.repo.user_lineage_ids(row["id"]))
            for lineage_id in lineage_ids - kept:
                self.repo.record_suppression_insert(lineage_id, now)
                for source in self.repo.sources_for_memory(lineage_id, live_only=True):
                    source_sessions.add(source["session_id"])
                    self.repo.source_suppression_insert(
                        source["session_id"], source["message_id"], now
                    )
                    self.repo.source_revoke(source["id"], now)
            forgotten = False
            # A prior version allowed the same text under different topics.
            # Forgetting the content must remove every live user duplicate so
            # search and prompt retrieval cannot surface it through a label.
            for row in matching:
                forgotten = self.repo.user_delete(row["id"]) or forgotten
            for row in restored:
                self.repo.user_restore(row["id"], now)
            self.repo.ledger_advance()
        for session_id in source_sessions:
            self.invalidate_compact_state(session_id)
        self._drop_from_diary()
        return forgotten

    def _drop_from_diary(self) -> None:
        """The diary keeps each past day as it was told: those that told
        something forgotten now are written again without it."""
        from rinari.application import diary

        with contextlib.suppress(Exception):
            diary.drop_forgotten(self._ctx)

    # -- selective extraction and conversation privacy -------------------------

    @staticmethod
    def _candidate_from_text(text: str) -> MemoryCandidate | None:
        """Parse only explicit owner language; never infer a personal fact.

        The allow-list intentionally covers ordinary assistant preferences.
        Unknown topics become review candidates, so a later classifier or the
        owner can decide without silently persisting a sensitive inference.
        """
        clean = " ".join((text or "").strip().split())
        if not clean or len(clean) > MEM_SOURCE_QUOTE_MAX:
            return None
        lowered = clean.casefold()
        patterns = (
            (r"^(?:prefiero(?: que)?|i prefer)\s+(.+)$", "preference"),
            (r"^(?:me gusta|i like)\s+(.+)$", "preference"),
            (r"^(?:recuerda que|remember that)\s+(.+)$", "fact"),
            (r"^(?:siempre|always)\s+(.+)$", "rule"),
            (r"^(?:nunca|never)\s+(.+)$", "rule"),
        )
        match = None
        kind = "preference"
        for expression, candidate_kind in patterns:
            match = re.match(expression, clean, re.IGNORECASE)
            if match:
                kind = candidate_kind
                break
        if match is None:
            return None
        value = " ".join(match.group(1).strip().split())
        if not value:
            return None
        topic = "preferencias" if kind == "preference" else "reglas personales"
        sensitive_markers = (
            "salud",
            "médic",
            "medic",
            "diabet",
            "insulin",
            "enfermed",
            "terapia",
            "diagnóst",
            "diagnost",
            "cardió",
            "cardio",
            "salario",
            "sueldo",
            "deuda",
            "banco",
            "financ",
            "tarjeta",
            "dinero",
            "intim",
            "sexual",
            "pareja",
            "embaraz",
            "dirección",
            "direccion",
            "documento",
            "identidad",
            "pasaporte",
            "seguro social",
            "contraseña",
            "contrasena",
            "password",
            "passwd",
            "api key",
            "apikey",
            "token",
            "private key",
            "clave privada",
        )
        # This is intentionally a closed grammar. A substring match such as
        # ``usar mi insulina`` must remain review-gated even though it contains
        # a harmless-looking word like ``usar``.
        benign = (
            r"(?:respuestas?|mensajes?)\s+(?:breves?|cortos?|detallad[oa]s?|larg[oa]s?)",
            r"(?:que\s+)?respondas?\s+(?:en\s+)?(?:español|castellano|inglés|ingles|english)",
            r"(?:usar|usa|utiliza)\s+(?:español|castellano|inglés|ingles|english|markdown)",
            r"formato\s+(?:markdown|texto\s+plano|json|tabla)",
            r"tono\s+(?:formal|casual|amable|directo|profesional)",
            r"idioma\s+(?:español|castellano|inglés|ingles|english)",
            r"canal\s+(?:whatsapp|telegram|discord|panel)",
            r"(?:habla|hablemos)\s+(?:en\s+)?(?:español|castellano|inglés|ingles|english)",
            r"zona\s+horaria\s+UTC[+-](?:0\d|1[0-4])(?::[0-5]\d)?",
            r"timezone\s+UTC[+-](?:0\d|1[0-4])(?::[0-5]\d)?",
        )
        if any(marker in lowered for marker in sensitive_markers):
            return MemoryCandidate(topic, clean, kind, 0.55, "sensitive", "requires owner consent")
        if any(re.fullmatch(pattern, value, flags=re.IGNORECASE) for pattern in benign):
            if re.fullmatch(
                r"(?:respuestas?|mensajes?)\s+(?:breves?|cortos?|detallad[oa]s?|larg[oa]s?)",
                value,
                flags=re.IGNORECASE,
            ):
                topic = "preferencias.longitud"
            elif re.fullmatch(
                r"(?:que\s+)?respondas?\s+(?:en\s+)?(?:español|castellano|inglés|ingles|english)"
                r"|(?:usar|usa|utiliza)\s+(?:español|castellano|inglés|ingles|english)",
                value,
                flags=re.IGNORECASE,
            ) or re.fullmatch(
                r"(?:habla|hablemos)\s+(?:en\s+)?(?:español|castellano|inglés|ingles|english)",
                value,
                flags=re.IGNORECASE,
            ):
                topic = "preferencias.idioma"
            elif re.fullmatch(
                r"(?:usar|usa|utiliza)\s+markdown|formato\s+(?:markdown|texto\s+plano|json|tabla)",
                value,
                flags=re.IGNORECASE,
            ):
                topic = "preferencias.formato"
            elif re.fullmatch(
                r"tono\s+(?:formal|casual|amable|directo|profesional)",
                value,
                flags=re.IGNORECASE,
            ):
                topic = "preferencias.tono"
            elif re.fullmatch(
                r"canal\s+(?:whatsapp|telegram|discord|panel)",
                value,
                flags=re.IGNORECASE,
            ):
                topic = "preferencias.canal"
            elif re.fullmatch(
                r"(?:zona\s+horaria\s+UTC[+-](?:0\d|1[0-4])(?::[0-5]\d)?|"
                r"timezone\s+UTC[+-](?:0\d|1[0-4])(?::[0-5]\d)?)",
                value,
                flags=re.IGNORECASE,
            ):
                topic = "preferencias.zona_horaria"
            return MemoryCandidate(topic, clean, kind, 0.95, "safe_preference")
        return MemoryCandidate(topic, clean, kind, 0.5, "review", "sensitivity is unknown")

    @staticmethod
    def _source_topic(session_id: str, message_id: str) -> str:
        source = hashlib.sha256(f"{session_id}\x00{message_id}".encode()).hexdigest()[:24]
        return f"source:{source}"

    def capture_owner_message(self, session_id: str, message_id: str, text: str) -> dict | None:
        """Capture an explicit owner preference or queue it for review.

        This is called after normal message persistence, so a crash before the
        call leaves a recoverable source message and a later retry is safe.
        """
        control = self.repo.control(session_id)
        if control is not None and control.get("mode") != "auto":
            return None
        if self.repo.source_suppressed(session_id, message_id):
            return None
        # The model already kept something from this message in its own words
        # (`remember_for_owner`): extracting the literal sentence as well
        # would store the same memory twice under another topic.
        has_candidate = self.repo._db.query_one(
            "SELECT 1 FROM memory_candidates WHERE session_id = ? AND message_id = ?",
            (session_id, message_id),
        )
        if not has_candidate and self.repo.sources_for_message(session_id, message_id):
            return None
        source_message = self._ctx.message_repo.get(session_id, message_id)
        if (
            source_message is None
            or source_message.role != "user"
            or source_message.content != text
        ):
            return None
        candidate = self._candidate_from_text(text)
        if candidate is None:
            return None
        source_hash = hashlib.sha256(_normalize_text(text).encode("utf-8")).hexdigest()
        with self.repo._db.transaction():
            existing = self.repo._db.query_one(
                "SELECT id FROM memory_candidates WHERE session_id = ? AND message_id = ?",
                (session_id, message_id),
            )
            if existing:
                return self.repo.candidate_get(str(existing["id"]))
            candidate_id = self._ctx.ids.new("mem-candidate")
            now = self._now()
            candidate_topic = candidate.topic
            if candidate.classification != "safe_preference":
                candidate_topic = self._source_topic(session_id, message_id)
                candidate = MemoryCandidate(
                    candidate_topic,
                    candidate.text,
                    candidate.kind,
                    candidate.confidence,
                    candidate.classification,
                    candidate.reason,
                )
            if candidate.classification == "safe_preference":
                result = self.remember_user(
                    candidate.text,
                    kind=candidate.kind,
                    topic=candidate.topic,
                    provenance=f"session:{session_id}/message:{message_id}",
                    confidence=candidate.confidence,
                    source={
                        "session_id": session_id,
                        "message_id": message_id,
                        "source_hash": source_hash,
                        "quote": "",
                    },
                )
                memory_id = result["id"]
                status = "accepted"
            else:
                memory_id = None
                status = "pending"
            self.repo.candidate_insert(
                {
                    "id": candidate_id,
                    "session_id": session_id,
                    "message_id": message_id,
                    "topic": candidate.topic,
                    # Pending sensitive/unknown text is resolved from the
                    # owner message after consent; do not duplicate it in a
                    # durable candidate row before approval.
                    "text": candidate.text if status == "accepted" else "",
                    "kind": candidate.kind,
                    "confidence": candidate.confidence,
                    "classification": candidate.classification,
                    "reason": candidate.reason,
                    "status": status,
                    "memory_id": memory_id,
                    "created_at": now,
                    "resolved_at": now if status == "accepted" else None,
                }
            )
            return self.repo.candidate_get(candidate_id)

    def remember_for_owner(
        self,
        session_id: str,
        message_id: str,
        owner_text: str,
        *,
        text: str,
        topic: str,
        kind: str,
        confidence: float,
        place: str = "general",
        place_ref: str | None = None,
    ) -> dict:
        """Personal memory the model writes during the owner's turn.

        The model words the entry; provenance is the owner message that
        started the turn, never a claim of the model. Sensitive personal data
        becomes a pending proposal with its text, because only the owner can
        approve it and the review needs to show what would be kept. Secrets
        are rejected here, as in every other write.
        """
        control = self.repo.control(session_id)
        if control is not None and control.get("mode") != "auto":
            raise InvalidUsageError("memory is excluded for this conversation.")
        if self.repo.source_suppressed(session_id, message_id):
            raise InvalidUsageError("the owner withdrew this message from memory.")
        text = self._require(text, "text")
        topic = self._require(topic, "topic")
        self._check_sensitive(text)
        self._check_sensitive(topic, "topic")
        source = {
            "session_id": session_id,
            "message_id": message_id,
            "source_hash": hashlib.sha256(_normalize_text(owner_text).encode("utf-8")).hexdigest(),
            "quote": "",
        }
        if self.requires_owner_consent(topic, text):
            now = self._now()
            candidate_id = self._ctx.ids.new("mem-candidate")
            self.repo.candidate_insert(
                {
                    "id": candidate_id,
                    "session_id": session_id,
                    "message_id": message_id,
                    "topic": topic,
                    "text": text,
                    "kind": kind,
                    "confidence": confidence,
                    "classification": "agent_sensitive",
                    "reason": "sensitive personal data requires owner consent",
                    "status": "pending",
                    "memory_id": None,
                    "created_at": now,
                    "resolved_at": None,
                    "place": place,
                    "place_ref": place_ref,
                }
            )
            return {"pending": True, "candidate": self.repo.candidate_get(candidate_id)}
        return self.remember_user(
            text,
            kind=kind,
            topic=topic,
            provenance=f"session:{session_id}/message:{message_id}",
            confidence=confidence,
            source=source,
            place=place,
            place_ref=place_ref,
        )

    def list_candidates(self, *, status: str | None = "pending", limit: int = 100) -> list[dict]:
        if status == "resolved":
            rows = self.repo.candidates(status=("accepted", "denied"), limit=limit)
        else:
            rows = self.repo.candidates(status=None if status == "all" else status, limit=limit)
        rows = [candidate_view(row) for row in rows]
        # The owner panel may preview a pending candidate, but the durable
        # row keeps no copy of sensitive/unknown text before consent.
        for row in rows:
            if not row.get("text") and row.get("status") == "pending":
                source = next(
                    (
                        item
                        for item in self._ctx.message_repo.list(row["session_id"])
                        if item.id == row["message_id"]
                    ),
                    None,
                )
                row["text"] = source.content if source is not None else ""
        return rows

    def resolve_candidate(
        self,
        candidate_id: str,
        decision: str,
        *,
        text: str | None = None,
        topic: str | None = None,
        place: str | None = None,
        project_root: str | None = None,
    ) -> dict:
        """Approve or decline a pending candidate.

        With `text`/`topic` the owner approves an edited version: it goes
        through the same secret checks as anything the model writes. With
        `place` the owner chose where it goes on the card (#75).
        """
        if place is not None and decision == "allow_once":
            candidate = self.repo.candidate_get(candidate_id)
            if candidate is None:
                raise MemoryNotFoundError(f"memory candidate not found: {candidate_id}")
            if place == "project":
                if not project_root:
                    raise InvalidUsageError("a project memory needs its project")
                self.repo.candidate_set_place(candidate_id, "project", project_root, None, None)
            else:
                ref = self.place_ref_for(place, candidate.get("session_id"))
                place, ref = self._check_place(place, ref)
                self.repo.candidate_set_place(candidate_id, "user", None, place, ref)
        if decision not in ("allow_once", "deny"):
            raise InvalidUsageError("candidate decision must be allow_once or deny")
        if decision == "deny" and (text is not None or topic is not None):
            raise InvalidUsageError("text and topic only apply when approving a candidate")
        if text is not None:
            text = self._bounded(text, "text", MEM_MAX_TEXT)
            self._check_learned_secret(text, "text")
        if topic is not None:
            topic = self._bounded(topic, "topic", 128)
            self._check_learned_secret(topic, "topic")
        return candidate_view(
            self._resolve_candidate_row(candidate_id, decision, text=text, topic=topic)
        )

    def _resolve_candidate_row(
        self, candidate_id: str, decision: str, *, text: str | None, topic: str | None
    ) -> dict:
        with self.repo._db.transaction():
            candidate = self.repo.candidate_get(candidate_id)
            if candidate is None:
                raise MemoryNotFoundError(f"memory candidate not found: {candidate_id}")
            if candidate["status"] != "pending":
                return candidate
            if decision == "deny":
                self.repo.candidate_resolve(
                    candidate_id, status="denied", memory_id=None, resolved_at=self._now()
                )
                return self.repo.candidate_get(candidate_id)
            control = self.repo.control(candidate["session_id"])
            if control is not None and control.get("mode") != "auto":
                raise InvalidUsageError("memory extraction is excluded for this conversation")
            if candidate.get("classification") in ("learned", "learned_sensitive"):
                return self._accept_learned(candidate, text=text, topic=topic)
            if self.repo.source_suppressed(candidate["session_id"], candidate["message_id"]):
                self.repo.candidate_resolve(
                    candidate_id, status="denied", memory_id=None, resolved_at=self._now()
                )
                return self.repo.candidate_get(candidate_id)
            source_row = self._ctx.message_repo.list(candidate["session_id"])
            source_message = next(
                (row for row in source_row if row.id == candidate["message_id"]), None
            )
            if source_message is None:
                raise MemoryNotFoundError("source message not found")
            quote = source_message.content or ""
            source = {
                "session_id": candidate["session_id"],
                "message_id": candidate["message_id"],
                "source_hash": hashlib.sha256(_normalize_text(quote).encode("utf-8")).hexdigest(),
                "quote": "",
            }
            provenance = f"session:{candidate['session_id']}/message:{candidate['message_id']}"
            if candidate.get("classification") == "agent_sensitive":
                # A proposal the model wrote in the owner's turn: the owner
                # approves exactly the text shown (or their edit of it), not a
                # re-parse of the message.
                result = self.remember_user(
                    text if text is not None else candidate["text"],
                    kind=candidate["kind"],
                    topic=topic if topic is not None else candidate["topic"],
                    provenance=provenance,
                    confidence=float(candidate["confidence"]),
                    source=source,
                    place=candidate.get("place") or "general",
                    place_ref=candidate.get("place_ref"),
                )
            else:
                parsed = self._candidate_from_text(quote)
                if parsed is None:
                    raise InvalidUsageError(
                        "source message is no longer an eligible memory candidate"
                    )
                default_topic = (
                    candidate["topic"] if candidate["topic"].startswith("source:") else parsed.topic
                )
                result = self.remember_user(
                    text if text is not None else parsed.text,
                    kind=parsed.kind,
                    topic=topic if topic is not None else default_topic,
                    provenance=provenance,
                    confidence=float(candidate["confidence"]),
                    source=source,
                )
            self.repo.candidate_resolve(
                candidate_id,
                status="accepted",
                memory_id=result["id"],
                resolved_at=self._now(),
            )
            return self.repo.candidate_get(candidate_id)

    # -- learned facts ---------------------------------------------------------

    def learned_facts_mode(self) -> str:
        """`auto` (default since 0.4.6): learned facts are saved, with «Deshacer»
        in the chat. `ask`: each one waits for the owner's approval."""
        value = self._ctx.config_repo.get(LEARNED_FACTS_KEY)
        return value if value in LEARNED_FACTS_MODES else "auto"

    def set_learned_facts_mode(self, mode: str) -> str:
        from rinari.storage.records import ConfigValue

        if mode not in LEARNED_FACTS_MODES:
            raise InvalidUsageError("learned_facts must be ask or auto")
        self._ctx.config_repo.set(
            ConfigValue(key=LEARNED_FACTS_KEY, value=mode, updated_at=self._now())
        )
        return mode

    def _check_learned_secret(self, text: str, field: str = "text") -> None:
        """Memory's credential patterns plus the history redactor's.

        A learned command is the likeliest place for a secret to slip in
        (`mysql -p...`, `user:pass@host`, `--token x`): whatever the redactor
        would hide is refused instead of stored.
        """
        reason = find_sensitive_match(text)
        if reason is None and (REDACTED in text or redact_text(text) != text):
            reason = "contains a credential"
        if reason is not None:
            raise InvalidUsageError(
                f"memory {field} {reason}; secrets must never be stored in memory. "
                "Name where the secret lives (an environment variable, the credential "
                "store) instead of its value",
            )

    @staticmethod
    def learned_needs_consent(topic: str, text: str) -> bool:
        """Personal-data check for learned facts: the same as for the owner's own."""
        return MemoryService.requires_owner_consent(topic, text)

    def _learned_store_rows(
        self, scope: str, project_root: str | None, session_id: str | None = None
    ) -> list[dict]:
        # Only what this conversation may see (#75): a post never learns that
        # another team already knows something, nor reads that team's note.
        rows = list(self._user_rows_for(session_id))
        if scope == "project" and project_root:
            rows += self.repo.project_live(project_root)
        return rows

    def propose_learned(
        self,
        session_id: str,
        *,
        text: str,
        topic: str,
        kind: str = "fact",
        scope: str = "user",
        project_root: str | None = None,
        trusted: bool = True,
        untrusted_reason: str = "",
        place: str = "general",
        place_ref: str | None = None,
        context_root: str | None = None,
    ) -> dict:
        """Keep a fact learned while working, or propose it to the owner.

        `ask` mode, sensitive personal data and untrusted turns (another
        agent's message) produce a pending candidate;
        `auto` mode saves the rest at once with `learned:` provenance, which
        the owner can undo. Duplicates, declined and forgotten facts are
        reported, never stored again. A saved fact names the records this
        conversation sees that may say the same thing another way (`similar`,
        also from the project `context_root` of a personal fact), so the model
        settles them: only a correction in the same place retires a record.
        """
        if not self.extraction_allowed(session_id):
            raise InvalidUsageError("memory is excluded for this conversation")
        if kind not in LEARNED_KINDS:
            raise InvalidUsageError(f"kind must be one of: {', '.join(LEARNED_KINDS)}")
        if scope not in ("user", "project"):
            raise InvalidUsageError("scope must be user or project")
        if scope == "project" and not project_root:
            raise InvalidUsageError("project scope needs a project")
        text = self._bounded(text, "text", MEM_LEARNED_MAX_TEXT)
        topic = self._bounded(topic, "topic", 128)
        self._check_learned_secret(text)
        self._check_learned_secret(topic, "topic")
        _, text_hash = _suppression_hashes(topic, text)
        if self.repo.suppression_exists(text_hash):
            return {"status": "forgotten"}
        # A fact with another value («port 8081» after «port 8080») is as
        # similar as a restatement, but it is never dropped as a duplicate:
        # it corrects the old one or is a fact of its own.
        for row in self._learned_store_rows(scope, project_root, session_id):
            if _restates(row["text"], text):
                view = (
                    self._project_view(row)
                    if row.get("project_root") is not None
                    else self._user_view(row)
                )
                return {"status": "already_known", "memory": view}
        sees = self._place_filter(self._profile_of(session_id), session_id)
        for row in self.repo.candidates(status=("pending", "denied"), limit=500):
            if row.get("classification") not in MODEL_CANDIDATE_CLASSES or not row.get("text"):
                continue
            if (row.get("scope") or "user") == "user" and not sees(row):
                continue  # another agent's or team's proposal
            if (row.get("scope") or "user") != scope or (
                scope == "project" and row.get("project_root") != project_root
            ):
                continue
            if _restates(row["text"], text):
                status = "already_proposed" if row["status"] == "pending" else "declined"
                return {"status": status, "candidate": candidate_view(row)}
        sensitive = self.learned_needs_consent(topic, text)
        provenance = f"{LEARNED_PROVENANCE_PREFIX}session/{session_id}"
        if self.learned_facts_mode() == "auto" and not sensitive and trusted:
            with self.repo._db.transaction():
                if scope == "project":
                    result = self.remember_project(
                        str(project_root),
                        text,
                        kind=kind if kind in PROJECT_KINDS else "fact",
                        topic=topic,
                        provenance=provenance,
                        confidence=0.9,
                        by_topic=False,
                    )
                else:
                    result = self.remember_user(
                        text,
                        kind=kind,
                        topic=topic,
                        provenance=provenance,
                        confidence=0.9,
                        place=place,
                        place_ref=place_ref,
                        by_topic=False,
                    )
                replaced = self._supersede_corrected(
                    result, text, topic, scope, project_root, session_id
                )
            if scope == "project":
                record = self._project_view(self.repo.project_get(str(project_root), result["id"]))
            else:
                record = self.get_user(result["id"])
            saved = {"status": "saved", "action": result["action"], "memory": record}
            if replaced:
                saved["replaced"] = replaced
            similar = self._similar_records(
                record or {"id": result["id"], "kind": kind},
                text,
                topic,
                session_id,
                project_root or context_root,
            )
            if similar:
                saved["similar"] = similar
            return saved
        if sensitive:
            reason = "sensitive personal data requires owner approval"
        elif not trusted:
            reason = untrusted_reason or "learned in a turn the owner did not start"
        else:
            reason = "learned facts wait for the owner's approval"
        candidate_id = self._ctx.ids.new("mem-candidate")
        self.repo.candidate_insert(
            {
                "id": candidate_id,
                "session_id": session_id,
                # Not the owner message: a candidate row on that message would
                # stop the end-of-turn capture of what the owner stated.
                "message_id": "",
                "topic": topic,
                "text": text,
                "kind": kind,
                "confidence": 0.9,
                "classification": "learned_sensitive" if sensitive else "learned",
                "reason": reason,
                "status": "pending",
                "memory_id": None,
                "created_at": self._now(),
                "resolved_at": None,
                "scope": scope,
                "project_root": project_root if scope == "project" else None,
                "place": place if scope == "user" else None,
                "place_ref": place_ref if scope == "user" else None,
            }
        )
        return {
            "status": "pending",
            "candidate": candidate_view(self.repo.candidate_get(candidate_id)),
        }

    def _supersede_corrected(
        self,
        result: dict,
        text: str,
        topic: str,
        scope: str,
        project_root: str | None,
        session_id: str | None,
    ) -> list[str]:
        """Retire the records a just-saved learned fact corrects; their texts.

        Same store, same scope and place (a chat's or a profile's correction
        never retires the owner's general record), the same fact with another
        value (`_changed_value`), and only what the conversation may change:
        an agent never replaces the owner's general memory. The old record is
        superseded, not deleted, so undoing the new one from its card brings
        it back (`forget_user(undo=True)`, `forget_project(undo=True)`).
        """
        if result.get("action") not in ("created", "superseded"):
            return []
        new_id = result["id"]
        now = self._now()
        if scope == "project" and project_root:
            for row in self.repo.project_live(str(project_root)):
                if row["id"] != new_id and _changed_value(
                    row["text"], text, row.get("topic") or "", topic
                ):
                    self.repo.project_supersede(str(project_root), row["id"], new_id, now)
            replaced = self.repo.project_superseded_by(str(project_root), new_id)
        else:
            saved = self.repo.user_get(new_id) or {}
            place = (saved.get("place") or "general", saved.get("place_ref"))
            for row in self._user_rows_for(session_id):
                if (
                    row["id"] != new_id
                    and (row.get("place") or "general", row.get("place_ref")) == place
                    and _changed_value(row["text"], text, row.get("topic") or "", topic)
                    and self.may_change_user(row["id"], session_id)
                ):
                    self.repo.user_supersede(row["id"], new_id, now)
            replaced = self.repo.user_superseded_by(new_id)
        if replaced:
            result["action"] = "superseded"
        return [row["text"] for row in replaced]

    def _similar_records(
        self,
        saved: dict,
        text: str,
        topic: str,
        session_id: str | None,
        project_root: str | None,
        *,
        limit: int = 5,
    ) -> list[dict]:
        """Live records this conversation sees, in either store and any of its
        places, that may state what a just-saved fact states another way
        (`_may_conflict`): newest first, for the model to settle. Only what it
        may forget: an agent's chat reads the owner's memory, never changes it."""
        rows = [(row, "user") for row in self._user_rows_for(session_id)]
        if project_root:
            rows += [(row, "project") for row in self.repo.project_live(str(project_root))]
        kind = saved.get("kind") or ""
        found = [
            {
                "id": row["id"],
                "scope": scope,
                "text": row["text"] if len(row["text"]) <= 400 else row["text"][:399] + "…",
                "revision": int(row.get("revision") or 1),
            }
            for row, scope in rows
            if row["id"] != saved.get("id")
            and _may_conflict(row, text, topic, kind)
            and (scope == "project" or self.may_change_user(row["id"], session_id))
        ]
        return found[:limit]

    def _accept_learned(self, candidate: dict, *, text: str | None, topic: str | None) -> dict:
        text = text if text is not None else candidate["text"]
        topic = topic if topic is not None else candidate["topic"]
        provenance = f"{LEARNED_PROVENANCE_PREFIX}session/{candidate['session_id']}"
        project = candidate.get("scope") == "project" and candidate.get("project_root")
        with self.repo._db.transaction():
            if project:
                kind = candidate["kind"] if candidate["kind"] in PROJECT_KINDS else "fact"
                result = self.remember_project(
                    candidate["project_root"],
                    text,
                    kind=kind,
                    topic=topic,
                    provenance=provenance,
                    confidence=float(candidate["confidence"]),
                    origin_session_id=candidate.get("session_id"),
                    by_topic=False,
                )
            else:
                result = self.remember_user(
                    text,
                    kind=candidate["kind"],
                    topic=topic,
                    provenance=provenance,
                    confidence=float(candidate["confidence"]),
                    place=candidate.get("place") or "general",
                    place_ref=candidate.get("place_ref"),
                    origin_session_id=candidate.get("session_id"),
                    by_topic=False,
                )
            self._supersede_corrected(
                result,
                text,
                topic,
                "project" if project else "user",
                candidate.get("project_root"),
                candidate.get("session_id"),
            )
        self.repo.candidate_resolve(
            candidate["id"], status="accepted", memory_id=result["id"], resolved_at=self._now()
        )
        return self.repo.candidate_get(candidate["id"])

    def exclude_conversation(self, session_id: str) -> dict:
        now = self._now()
        removed = 0
        with self.repo._db.transaction():
            self.repo.set_control(session_id, "excluded", now)
            source_rows = self.repo.sources_for_session(session_id, live_only=True)
            memory_ids = {row["memory_id"] for row in source_rows}
            self.repo.source_revoke_for_session(session_id, now)
            for memory_id in memory_ids:
                if not self.repo.sources_for_memory(memory_id, live_only=True):
                    removed = int(self.repo.user_delete(memory_id)) + removed
            self.repo._db.execute(
                "UPDATE memory_candidates SET status = 'denied', resolved_at = ? "
                "WHERE session_id = ? AND status = 'pending'",
                (now, session_id),
            )
            self.repo.ledger_advance()
        return {"session_id": session_id, "mode": "excluded", "memories_removed": removed}

    def conversation_control(self, session_id: str) -> dict:
        return self.repo.control(session_id) or {"session_id": session_id, "mode": "auto"}

    def session_exists(self, session_id: str) -> bool:
        return self._ctx.session_repo.get(session_id) is not None

    def extraction_allowed(self, session_id: str) -> bool:
        control = self.repo.control(session_id)
        return control is None or control.get("mode") == "auto"

    @staticmethod
    def requires_owner_consent(topic: str, text: str) -> bool:
        """Personal data only the owner decides to keep: health, money, intimacy, identity.

        Whole words, so «medición», «tarjeta gráfica», «banco de pruebas» or
        «exportar diagnóstico» are not personal data. A password or a token
        named in passing («ssh sin contraseña», «tokens de salida») is not
        either: a secret's value is refused by the credential patterns.
        """
        value = f"{topic} {text}".casefold()
        value = _CONSENT_INFRA.sub(" ", value)
        return _CONSENT_MARKERS.search(value) is not None

    def delete_conversation(self, session_id: str) -> dict:
        """Remove conversation-derived data before the session rows disappear."""
        now = self._now()
        excluded = self.exclude_conversation(session_id)
        with self.repo._db.transaction():
            # Only the owner's messages are memory sources: a tombstone per
            # assistant/tool message only grew the ledger (thousands of rows).
            # Its time is the deletion's: these were not forgotten one by one,
            # so a document written before brings them back (`forgotten_before_deletion`).
            for message in self._ctx.message_repo.list(session_id):
                if message.role == "user":
                    self.repo.source_suppression_insert(session_id, message.id, now)
            episodic = self.repo.delete_episodic_for_session(session_id)
            # The owner decided: a chat's memory goes with the chat (#75).
            self.repo.user_delete_place("chat", session_id)
            self.repo.set_control(session_id, "deleted", now)
            # Keep the minimal source suppression tombstones and deleted
            # conversation control so stale backups cannot re-enable deferred
            # extraction. Quotes/candidates/source rows are removed.
            self.repo._db.execute("DELETE FROM memory_sources WHERE session_id = ?", (session_id,))
            self.repo._db.execute(
                "DELETE FROM memory_candidates WHERE session_id = ?", (session_id,)
            )
        return {
            **excluded,
            "session_id": session_id,
            "mode": "deleted",
            "episodic_removed": episodic,
        }

    def redact_history(self, records: list, running: str | None = None) -> tuple[list, int]:
        """`running`: the turn that reads it, which keeps its own (`visible_messages`)."""
        suppressed = self.repo.suppressed_message_ids(records[0].session_id) if records else set()
        if not suppressed:
            return records, 0
        kept = visible_messages(records, suppressed, running)
        return kept, len(records) - len(kept)

    def shown_rows(self, session_id: str, running: str | None = None) -> dict[int, bool] | None:
        """Whether each row of a conversation (its `seq`) is left by `redact_history`,
        without reading what they say. None when nothing of it was forgotten."""
        forgotten = self.repo.suppressed_message_ids(session_id)
        if not forgotten:
            return None
        rows = self._ctx.message_repo.outline(session_id)
        kept = {row.seq for row in visible_messages(rows, forgotten, running)}
        return {row.seq: row.seq in kept for row in rows}

    def hidden_turns(self, session_id: str) -> frozenset[str]:
        """The turns that said something the owner had forgotten: what they did (a file, a
        check) repeats it."""
        if not self.repo.suppressed_message_ids(session_id):
            return frozenset()
        rows = self._ctx.message_repo.outline(session_id)
        return self.without_forgotten(session_id, rows).hidden_turns

    def without_forgotten(
        self, session_id: str, records: list, events: list = (), title: str | None = None
    ) -> Readable:
        """The history without what the owner had forgotten: `redact_history`'s
        messages, without the events of those turns, which carry the same words
        (the message, the answer, tool arguments), and whether the conversation's
        automatic title may be one of them (memory/forgotten.py)."""
        return readable(records, events, self.repo.suppressed_message_ids(session_id), title)

    def redact_for_export(self, session: Any, records: list, events: list) -> Readable:
        """What may leave the Engine (`without_forgotten`). The state notes also
        lose the memory lines no live record holds any more, as the
        conversation's own requests do (`context.keep.retire_memory`): a memory
        shown in one turn and forgotten later is not exported."""
        view = self.without_forgotten(session.id, records, events, session.title)
        return replace(view, messages=self._without_retired_memory(view.messages))

    def _without_retired_memory(self, records: list) -> list:
        """Stored messages whose state notes carry only memory still held."""
        if not records:
            return records
        from rinari.context.keep import without_retired

        session = self._ctx.session_repo.get(records[0].session_id)
        if session is None:
            return records
        held = self.held_lines(
            session.project_root_snapshot or None,
            profile_id=getattr(session, "rinari_profile_id", None),
            session_id=session.id,
        )
        return [without_retired(record, held) for record in records]

    def invalidate_compact_state(self, session_id: str) -> None:
        record = self._ctx.session_repo.get(session_id)
        if record is None or record.compact_state is None:
            return
        # Only these: the owner may be changing the rest of it meanwhile.
        self._ctx.session_repo.update_fields(session_id, compact_state=None, updated_at=self._now())

    def retire_summary(self, session_id: str) -> None:
        """Drop the summary of a conversation when it was made of something forgotten: a
        turn that asks to forget what it says itself keeps its own messages until it ends
        (`visible_messages`), and one made in the meantime has their words."""
        forgotten = self.repo.suppressed_message_ids(session_id)
        record = self._ctx.session_repo.get(session_id) if forgotten else None
        state = (record.compact_state if record is not None else None) or {}
        covered = set(state.get("covered_message_ids") or ())
        if not covered:
            return
        rows = self._ctx.message_repo.outline(session_id)
        kept = {row.id for row in visible_messages(rows, forgotten)}
        if any(row.id in covered and row.id not in kept for row in rows):
            self.invalidate_compact_state(session_id)

    # -- backup/recovery privacy ledger ---------------------------------------

    def export_privacy_ledger(self) -> dict:
        """Return suppression metadata only; never export memory content."""
        ledger = {
            "version": 1,
            "watermark": self.repo.ledger_watermark(),
            "memory_suppressions": [
                dict(row)
                for row in self.repo._db.query(
                    "SELECT topic_hash, text_hash, created_at FROM memory_suppressions "
                    "ORDER BY topic_hash, text_hash"
                )
            ],
            "record_suppressions": [
                dict(row)
                for row in self.repo._db.query(
                    "SELECT memory_id, created_at FROM memory_record_suppressions "
                    "ORDER BY memory_id"
                )
            ],
            "source_suppressions": [
                dict(row)
                for row in self.repo._db.query(
                    "SELECT session_id, message_id, created_at FROM memory_source_suppressions "
                    "ORDER BY session_id, message_id"
                )
            ],
            "conversation_controls": [
                dict(row)
                for row in self.repo._db.query(
                    "SELECT session_id, mode, excluded_at, deleted_at "
                    "FROM memory_conversation_controls ORDER BY session_id"
                )
            ],
        }
        return ledger

    @staticmethod
    def privacy_ledger_digest(ledger: dict) -> str:
        return hashlib.sha256(
            json.dumps(ledger, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def import_privacy_ledger(self, ledger: dict, ledger_digest: str | None = None) -> dict:
        if not isinstance(ledger, dict) or ledger.get("version") != 1:
            raise InvalidUsageError("unsupported privacy ledger")
        if ledger_digest is not None and ledger_digest != self.privacy_ledger_digest(ledger):
            raise InvalidUsageError("privacy ledger digest mismatch")
        watermark = ledger.get("watermark")
        if isinstance(watermark, bool) or not isinstance(watermark, int) or watermark < 0:
            raise InvalidUsageError("privacy ledger watermark is invalid")
        memory_rows = ledger.get("memory_suppressions", [])
        record_rows = ledger.get("record_suppressions", [])
        source_rows = ledger.get("source_suppressions", [])
        control_rows = ledger.get("conversation_controls", [])
        if not all(
            isinstance(item, dict)
            for item in (*memory_rows, *record_rows, *source_rows, *control_rows)
        ):
            raise InvalidUsageError("privacy ledger rows are invalid")
        input_digest = self.privacy_ledger_digest(ledger)
        source_sessions_to_refresh: set[str] = set()
        with self.repo._db.transaction():
            for row in memory_rows:
                if not all(
                    isinstance(row.get(key), str) and row.get(key)
                    for key in ("topic_hash", "text_hash", "created_at")
                ):
                    raise InvalidUsageError("privacy suppression row is invalid")
                self.repo.suppression_insert(
                    topic_hash=row["topic_hash"],
                    text_hash=row["text_hash"],
                    created_at=row["created_at"],
                )
            for row in record_rows:
                if not all(
                    isinstance(row.get(key), str) and row.get(key)
                    for key in ("memory_id", "created_at")
                ):
                    raise InvalidUsageError("record suppression row is invalid")
                self.repo.record_suppression_insert(row["memory_id"], row["created_at"])
            for row in source_rows:
                if not all(
                    isinstance(row.get(key), str) and row.get(key)
                    for key in ("session_id", "message_id", "created_at")
                ):
                    raise InvalidUsageError("source suppression row is invalid")
                self.repo.source_suppression_insert(
                    row["session_id"], row["message_id"], row["created_at"]
                )
                source_sessions_to_refresh.add(row["session_id"])
                affected_ids = {
                    item["memory_id"]
                    for item in self.repo.sources_for_message(
                        row["session_id"], row["message_id"], live_only=True
                    )
                }
                for source in self.repo.sources_for_message(
                    row["session_id"], row["message_id"], live_only=True
                ):
                    self.repo.source_revoke(source["id"], self._now())
                for memory_id in affected_ids:
                    if not self.repo.sources_for_memory(memory_id, live_only=True):
                        self.repo.user_delete(memory_id)
            for row in control_rows:
                session_id = row.get("session_id")
                mode = row.get("mode")
                if (
                    not isinstance(session_id, str)
                    or not session_id
                    or mode not in ("auto", "excluded", "deleted")
                ):
                    raise InvalidUsageError("conversation control row is invalid")
                current = self.repo.control(session_id)
                rank = {"auto": 0, "excluded": 1, "deleted": 2}
                if current is None or rank[mode] >= rank.get(current.get("mode", "auto"), 0):
                    # A deletion keeps its own time: its messages carry the same
                    # one, which tells them from those forgotten before it.
                    at = row.get("deleted_at") if mode == "deleted" else None
                    self.repo.set_control(
                        session_id,
                        mode,
                        at or row.get("excluded_at") or row.get("deleted_at") or self._now(),
                    )
                if mode in ("excluded", "deleted"):
                    messages = self._ctx.message_repo.list(session_id)
                    if mode == "deleted":
                        for message in messages:
                            if message.role == "user":
                                self.repo.source_suppression_insert(
                                    session_id, message.id, self._now()
                                )
                    source_rows_for_session = self.repo.sources_for_session(
                        session_id, live_only=True
                    )
                    affected_ids = {item["memory_id"] for item in source_rows_for_session}
                    self.repo.source_revoke_for_session(session_id, self._now())
                    for memory_id in affected_ids:
                        if not self.repo.sources_for_memory(memory_id, live_only=True):
                            self.repo.user_delete(memory_id)
                    self.repo._db.execute(
                        "UPDATE memory_candidates SET status = 'denied', resolved_at = ? "
                        "WHERE session_id = ? AND status = 'pending'",
                        (self._now(), session_id),
                    )
                    if mode == "deleted":
                        self.repo.delete_episodic_for_session(session_id)
                        self.repo._db.execute(
                            "DELETE FROM memory_sources WHERE session_id = ?", (session_id,)
                        )
                        self.repo._db.execute(
                            "DELETE FROM memory_candidates WHERE session_id = ?", (session_id,)
                        )
                        self.repo._db.execute(
                            "DELETE FROM session_events WHERE session_id = ?", (session_id,)
                        )
                        self.repo._db.execute(
                            "DELETE FROM session_messages WHERE session_id = ?", (session_id,)
                        )
                        hand_on_copies(self.repo._db, session_id)
                        self.repo._db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
                    source_sessions_to_refresh.add(session_id)
            # A stale backup can contain a forgotten live or superseded row.
            # Purge by record id first (edited records have different text
            # hashes), then by normalized hash before any restored prompt can
            # see it.  Source rows are revoked before their memory is removed.
            record_ids = {row["memory_id"] for row in record_rows}
            text_hashes = {row.get("text_hash") for row in memory_rows}
            all_memories = [dict(row) for row in self.repo._db.query("SELECT * FROM user_memory")]
            for memory in all_memories:
                _, text_hash = _suppression_hashes(memory["topic"], memory["text"])
                if memory["id"] not in record_ids and text_hash not in text_hashes:
                    continue
                for source in self.repo.sources_for_memory(memory["id"], live_only=True):
                    self.repo.source_suppression_insert(
                        source["session_id"], source["message_id"], self._now()
                    )
                    source_sessions_to_refresh.add(source["session_id"])
                    self.repo.source_revoke(source["id"], self._now())
                self.repo.user_delete(memory["id"])
            applied = self.repo.ledger_set_max(watermark)
        for session_id in source_sessions_to_refresh:
            self.invalidate_compact_state(session_id)
        self._drop_from_diary()
        return {
            "ledger_digest": input_digest,
            "state_digest": self.privacy_ledger_digest(self.export_privacy_ledger()),
            "watermark": applied,
            "imported": True,
        }

    # -- portable memory bundle (memory.export / memory.import) ------------------

    def export_bundle(self) -> dict:
        """What Rinari remembers, to move to another installation.

        Live user and project records with their provenance and dates, plus
        the content suppressions (hashes of what was forgotten), so a fact
        forgotten here stays forgotten there. Nothing tied to this machine's
        conversations travels: no source quotes, session links, candidates
        or conversation controls (those stay in `memory.ledger.*`), and
        never a credential.
        """
        records = [self._bundle_record(row, "user") for row in self.repo.user_live()]
        records += [self._bundle_record(row, "project") for row in self.repo.project_all_live()]
        suppressions = [
            dict(row)
            for row in self.repo._db.query(
                "SELECT topic_hash, text_hash, created_at FROM memory_suppressions "
                "ORDER BY topic_hash, text_hash"
            )
        ]
        return {
            "format": MEMORY_BUNDLE_FORMAT,
            "version": MEMORY_BUNDLE_VERSION,
            "exported_at": self._now(),
            "records": records,
            "suppressions": suppressions,
        }

    @staticmethod
    def _bundle_record(row: dict, scope: str) -> dict:
        record = {
            "scope": scope,
            "kind": row["kind"],
            "topic": row["topic"],
            "text": row["text"],
            "provenance": row.get("provenance") or "",
            "confidence": _bundle_number(row.get("confidence", 1.0)),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if scope == "project":
            record["project_root"] = row["project_root"]
        return record

    @staticmethod
    def memory_bundle_digest(bundle: dict) -> str:
        # Integral floats are written as integers: a desktop round-trip through
        # JavaScript turns 1.0 into 1, and the digest must survive it.
        return hashlib.sha256(
            json.dumps(
                _canonical_numbers(bundle),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()

    def import_bundle(self, bundle: dict, digest: str, *, dry_run: bool = False) -> dict:
        """Add the records of a bundle; never delete or replace anything.

        Each record goes through the same secret checks as a learned fact
        (credential patterns, redactor shapes, `[REDACTED]`). Already known
        texts are duplicates; a different text under a topic this
        installation already uses is a conflict and the local record wins;
        forgotten texts (here or in the bundle) are not restored. Suppressions
        are added unless a live record here still has that text: importing
        never deletes. `dry_run` counts without writing, for the preview.
        Personal-data records are imported because the owner confirms the
        import, as when they write one in the panel; `sensitive` counts them.
        """
        records, suppressions = self._bundle_parts(bundle)
        if not isinstance(digest, str) or digest != self.memory_bundle_digest(bundle):
            raise InvalidUsageError("memory bundle digest mismatch; the file was changed")
        summary = {
            "dry_run": dry_run,
            "total": len(records),
            "imported": 0,
            "skipped_duplicates": 0,
            "skipped_suppressed": 0,
            "skipped_conflicts": 0,
            "rejected": 0,
            "sensitive": 0,
            "suppressions_added": 0,
        }
        with self.repo._db.transaction():
            live = [(row, "user") for row in self.repo.user_live()]
            live += [(row, "project") for row in self.repo.project_all_live()]
            live_hashes = {_suppression_hashes(row["topic"], row["text"])[1] for row, _ in live}
            texts: set[tuple] = set()
            topics: set[tuple] = set()
            for row, scope in live:
                place = (scope, row.get("project_root"))
                texts.add((*place, _fold(_normalize_text(row["text"]))))
                topics.add((*place, row["kind"], _normalize_topic(row["topic"])))

            forgotten: set[str] = set()
            for row in suppressions:
                if row["text_hash"] in live_hashes:
                    continue
                forgotten.add(row["text_hash"])
                if not self.repo.suppression_exists(row["text_hash"]):
                    summary["suppressions_added"] += 1
                    if not dry_run:
                        self.repo.suppression_insert(**row)

            for raw in records:
                try:
                    record = self._bundle_entry(raw)
                except InvalidUsageError:
                    summary["rejected"] += 1
                    continue
                place = (record["scope"], record.get("project_root"))
                _, text_hash = _suppression_hashes(record["topic"], record["text"])
                text_key = (*place, _fold(_normalize_text(record["text"])))
                topic_key = (*place, record["kind"], _normalize_topic(record["topic"]))
                if text_hash in forgotten or self.repo.suppression_exists(text_hash):
                    summary["skipped_suppressed"] += 1
                    continue
                if text_key in texts:
                    summary["skipped_duplicates"] += 1
                    continue
                if topic_key in topics:
                    summary["skipped_conflicts"] += 1
                    continue
                texts.add(text_key)
                topics.add(topic_key)
                summary["imported"] += 1
                if self.requires_owner_consent(record["topic"], record["text"]):
                    summary["sensitive"] += 1
                if not dry_run:
                    self._insert_bundle_record(record)
            if not dry_run and summary["suppressions_added"]:
                self.repo.ledger_advance()
        return summary

    @staticmethod
    def _bundle_parts(bundle: object) -> tuple[list, list]:
        if (
            not isinstance(bundle, dict)
            or bundle.get("format") != MEMORY_BUNDLE_FORMAT
            or bundle.get("version") != MEMORY_BUNDLE_VERSION
        ):
            raise InvalidUsageError("not a Rinari memory export, or from a newer version")
        records = bundle.get("records")
        suppressions = bundle.get("suppressions", [])
        if not isinstance(records, list) or not isinstance(suppressions, list):
            raise InvalidUsageError("memory bundle records and suppressions must be lists")
        if len(records) > MEMORY_BUNDLE_MAX_RECORDS:
            raise InvalidUsageError(
                f"memory bundle has more than {MEMORY_BUNDLE_MAX_RECORDS} records"
            )
        if len(suppressions) > MEMORY_BUNDLE_MAX_SUPPRESSIONS:
            raise InvalidUsageError(
                f"memory bundle has more than {MEMORY_BUNDLE_MAX_SUPPRESSIONS} suppressions"
            )
        clean: list[dict] = []
        for row in suppressions:
            if not isinstance(row, dict) or not all(
                isinstance(row.get(key), str) and _HEX64.fullmatch(row[key])
                for key in ("topic_hash", "text_hash")
            ):
                raise InvalidUsageError("memory bundle suppression row is invalid")
            created_at = row.get("created_at")
            clean.append(
                {
                    "topic_hash": row["topic_hash"],
                    "text_hash": row["text_hash"],
                    "created_at": created_at if _bundle_date(created_at) else _EPOCH,
                }
            )
        return records, clean

    def _bundle_entry(self, raw: object) -> dict:
        """One bundle record, validated as a normal write would be."""
        if not isinstance(raw, dict):
            raise InvalidUsageError("memory record must be an object")
        scope = raw.get("scope")
        if scope not in ("user", "project"):
            raise InvalidUsageError("memory record scope must be user or project")
        kinds = USER_KINDS if scope == "user" else PROJECT_KINDS
        if raw.get("kind") not in kinds:
            raise InvalidUsageError("memory record kind is not valid for its scope")
        topic = self._bounded(raw.get("topic"), "topic", 128)
        text = self._bounded(raw.get("text"), "text", MEM_MAX_TEXT)
        provenance = raw.get("provenance") or "import"
        provenance = self._bounded(provenance, "provenance", MEM_MAX_PROVENANCE)
        for value, field in ((topic, "topic"), (text, "text"), (provenance, "provenance")):
            self._check_learned_secret(value, field)
        record = {
            "scope": scope,
            "kind": raw["kind"],
            "topic": topic,
            "text": text,
            "provenance": provenance,
            "confidence": self._confidence(raw.get("confidence", 1.0)),
        }
        now = self._now()
        created = raw.get("created_at")
        updated = raw.get("updated_at")
        record["created_at"] = created if _bundle_date(created) else now
        record["updated_at"] = updated if _bundle_date(updated) else record["created_at"]
        if scope == "project":
            root = raw.get("project_root")
            if not isinstance(root, str) or not root.strip() or len(root) > 4096:
                raise InvalidUsageError("project memory record needs its project_root")
            record["project_root"] = root
        return record

    def _insert_bundle_record(self, record: dict) -> None:
        store = record["scope"]
        row = {
            "id": self._ctx.ids.new(f"mem-{store}"),
            "kind": record["kind"],
            "topic": record["topic"],
            "text": record["text"],
            "provenance": record["provenance"],
            "confidence": record["confidence"],
            "created_at": record["created_at"],
            "updated_at": record["updated_at"],
        }
        if store == "user":
            self.repo.user_insert(row)
        else:
            self.repo.project_insert({**row, "project_root": record["project_root"]})

    # -- project memory ------------------------------------------------------------

    def remember_project(
        self,
        project_root: str,
        text: str,
        *,
        kind: str = "fact",
        topic: str,
        provenance: str = "agent",
        confidence: float = 1.0,
        origin_session_id: str | None = None,
        by_topic: bool = True,
    ) -> dict:
        if kind not in PROJECT_KINDS:
            raise InvalidUsageError(
                f"project memory kind must be one of: {', '.join(PROJECT_KINDS)}"
            )
        root = self._require(project_root, "project_root")
        return self._remember(
            store="project",
            root=root,
            kind=kind,
            topic=topic,
            text=text,
            provenance=provenance,
            confidence=confidence,
            origin_session_id=origin_session_id,
            by_topic=by_topic,
        )

    def search_project(
        self,
        project_root: str,
        query: str = "",
        *,
        kind: str | None = None,
        limit: int = 20,
    ) -> list[dict]:
        rows = [
            row
            for row in self.repo.project_live(project_root)
            if kind is None or row["kind"] == kind
        ]
        ranked = rank_by_terms(rows, query, {"topic": 3, "text": 2}, limit=max(1, min(limit, 200)))
        return [self._project_view(row) for row in ranked]

    def list_project(
        self, project_root: str | None, *, limit: int = 100, kind: str | None = None
    ) -> list[dict]:
        """Live project records; `project_root=None` lists every project."""
        rows = (
            self.repo.project_live(project_root) if project_root else self.repo.project_all_live()
        )
        rows = [row for row in rows if kind is None or row["kind"] == kind]
        return [self._project_view(row) for row in rows[: max(1, min(limit, 500))]]

    def get_any(self, memory_id: str) -> dict | None:
        """A live user or project record by id, with its `scope`."""
        row = self.get_user(memory_id)
        if row is not None:
            return row
        return self._project_view(self.repo.project_get_by_id(memory_id))

    def update_project(
        self,
        project_root: str,
        memory_id: str,
        *,
        text: str | None = None,
        topic: str | None = None,
        confidence: float | None = None,
        provenance: str | None = None,
        expected_version: str | None = None,
        expected_revision: int | None = None,
    ) -> dict:
        with self.repo._db.transaction():
            existing = self.repo.project_get(project_root, memory_id)
            if existing is None:
                raise MemoryNotFoundError(f"project memory not found: {memory_id}")
            if expected_version is not None and existing.get("updated_at") != expected_version:
                raise MemoryConflictError("memory version conflict; recall the current record")
            if (
                expected_revision is not None
                and int(existing.get("revision", 1)) != expected_revision
            ):
                raise MemoryConflictError("memory revision conflict; recall the current record")
            fields: dict = {}
            if text is not None:
                text = self._bounded(text, "text", MEM_MAX_TEXT)
                self._check_sensitive(text)
                fields["text"] = text
            if topic is not None:
                topic = self._bounded(topic, "topic", 128)
                self._check_sensitive(topic, "topic")
                fields["topic"] = topic
            if confidence is not None:
                if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
                    raise InvalidUsageError("confidence must be between 0 and 1")
                if not 0.0 <= float(confidence) <= 1.0:
                    raise InvalidUsageError("confidence must be between 0 and 1")
                fields["confidence"] = float(confidence)
            if provenance is not None:
                provenance = self._bounded(provenance, "provenance", MEM_MAX_PROVENANCE)
                self._check_sensitive(provenance, "provenance")
                fields["provenance"] = provenance
            fields = {k: v for k, v in fields.items() if existing.get(k) != v}
            if fields:
                self.repo.project_update(project_root, memory_id, fields, self._now())
            return self._project_view(self.repo.project_get(project_root, memory_id))

    def forget_project(
        self,
        project_root: str,
        memory_id: str,
        *,
        expected_revision: int | None = None,
        undo: bool = False,
    ) -> bool:
        """Forget a project record. As `forget_user`: only `undo` puts back
        what it had replaced."""
        with self.repo._db.transaction():
            existing = self.repo.project_get(project_root, memory_id)
            if existing is None:
                return False
            if (
                expected_revision is not None
                and int(existing.get("revision", 1)) != expected_revision
            ):
                raise MemoryConflictError("memory revision conflict; recall the current record")
            if str(existing.get("provenance") or "").startswith(LEARNED_PROVENANCE_PREFIX):
                # Undoing a learned fact must stick: the model would otherwise
                # learn it again in the next session that runs into it.
                topic_hash, text_hash = _suppression_hashes(existing["topic"], existing["text"])
                self.repo.suppression_insert(
                    topic_hash=topic_hash, text_hash=text_hash, created_at=self._now()
                )
            # Undoing a save puts back what it replaced (`_supersede_corrected`).
            # A record already replaced in turn is only removed: its earlier
            # value would come back next to the current one.
            restored = (
                [
                    row
                    for row in self.repo.project_superseded_by(project_root, memory_id)
                    if not self.repo.suppression_exists(
                        _suppression_hashes(row["topic"], row["text"])[1]
                    )
                ]
                if undo and existing.get("superseded_by") is None
                else []
            )
            deleted = self.repo.project_delete(project_root, memory_id)
            now = self._now()
            for row in restored:
                self.repo.project_restore(project_root, row["id"], now)
            return deleted

    # -- episodic memory -------------------------------------------------------------

    def record_episodic(
        self,
        session_id: str,
        project_root: str,
        summary: str,
        *,
        outcome: str = "",
        provenance: str = "agent",
    ) -> dict:
        summary = self._require(summary, "summary")[:MEM_MAX_SUMMARY]
        outcome = outcome.strip()[:MEM_MAX_SUMMARY]
        provenance = (provenance or "agent").strip()[:MEM_MAX_PROVENANCE]
        self._check_sensitive(summary, "summary")
        self._check_sensitive(outcome, "outcome")
        with self.repo._db.transaction():
            existing = self.repo.episodic_match(session_id, project_root or "", summary, outcome)
            if existing:
                return {
                    "id": existing["id"],
                    "session_ref": session_id,
                    "summary_chars": len(summary),
                    "deduplicated": True,
                }
            memory_id = self._ctx.ids.new("mem-episo")
            self.repo.episodic_insert(
                {
                    "id": memory_id,
                    "session_ref": session_id,
                    "project_root": project_root or "",
                    "summary": summary,
                    "outcome": outcome,
                    "provenance": provenance,
                    "created_at": self._now(),
                }
            )
            return {"id": memory_id, "session_ref": session_id, "summary_chars": len(summary)}

    def search_episodic(
        self, project_root: str = "", query: str = "", *, limit: int = 10
    ) -> list[dict]:
        """The owner's own search: without a project, in every conversation."""
        # Ranked by the query in both paths: without a project the old code
        # ignored the query and returned the newest rows.
        rows = self.repo.episodic_window(project_root or None)
        return rank_by_terms(rows, query, _EPISODE_FIELDS, limit=max(1, min(limit, 100)))

    def recall_episodic(
        self, session_id: str, project_root: str, query: str = "", *, limit: int = 10
    ) -> tuple[list[dict], str]:
        """What a conversation finds of the past ones, and a line that says which
        were searched.

        Those of its project or, without one, those without one; Presencia
        reaches all the owner's. Rinari Agency's are read as its memory is: only
        by the agent, or the team, that worked in them.
        """
        whose, reads = self.conversations_for(session_id)
        everywhere = is_presence(self._ctx.session_repo.conversation_of(session_id))
        rows = self.repo.episodic_window(None if everywhere else project_root)
        ranked = rank_by_terms(rows, query, _EPISODE_FIELDS, limit=len(rows))
        found = (row for row in ranked if reads(row["session_ref"]))
        if everywhere:
            where = "with or without a project"
        elif project_root:
            where = "of this project only"
        else:
            where = "without a project only; a project's are found from inside it"
        shown = list(islice(found, max(1, min(limit, 100))))
        return shown, f"searched {whose} past conversations {where}"

    def conversations_for(self, session_id: str) -> tuple[str, Callable[[str], bool]]:
        """Whose conversations this one may read, in words, and whether the one
        of a given id is among them.

        They are read as what is learned in them is (`place_for`): the owner's
        by any; a Rinari Agency agent's, or team's, only by that agent or team.
        """
        reader = self._ctx.session_repo.conversation_of(session_id)
        reader_id = reader.id if reader is not None else session_id
        place, _ = self.place_for("general", reader_id)
        whose = {
            "agent": "the owner's and this agent's",
            "team": "the owner's, this agent's and this team's",
        }.get(place, "the owner's")
        sees = self._place_filter(self._profile_of(reader_id), reader_id)
        known = {reader_id: True}

        def reads(told_in: str) -> bool:
            if told_in not in known:
                conversation = self._ctx.session_repo.conversation_of(told_in)
                # Of a deleted one nobody can say whose it was.
                known[told_in] = False
                if conversation is not None:
                    place, ref = self.place_for("general", conversation.id)
                    known[told_in] = sees({"place": place, "place_ref": ref})
            return known[told_in]

        return whose, reads

    def list_episodic(self, project_root: str | None = None, *, limit: int = 20) -> list[dict]:
        return self.repo.episodic_list(project_root, limit=limit)

    # -- pattern memory -------------------------------------------------------------

    def remember_pattern(
        self,
        topic: str,
        text: str,
        *,
        scope: str = "global",
        provenance: str = "agent",
    ) -> dict:
        if scope not in ("global", "user"):
            raise InvalidUsageError("pattern scope must be global or user")
        topic_n = self._require(topic, "topic")[:128]
        text = self._require(text, "text")
        if len(text) > MEM_MAX_TEXT:
            raise InvalidUsageError("pattern text exceeds 4096 characters")
        provenance = (provenance or "agent").strip()[:MEM_MAX_PROVENANCE]
        self._check_sensitive(text)
        self._check_sensitive(provenance, "provenance")
        for row in self.repo.pattern_list(scope=scope, limit=200):
            if _normalize_topic(row["topic"]) == _normalize_topic(topic_n) and _normalize_text(
                row["text"]
            ) == _normalize_text(text):
                return {"id": row["id"], "scope": scope, "action": "exists"}
        memory_id = self._ctx.ids.new("mem-pat")
        self.repo.pattern_insert(
            {
                "id": memory_id,
                "scope": scope,
                "topic": topic_n,
                "text": text,
                "provenance": provenance,
                "created_at": self._now(),
            }
        )
        return {"id": memory_id, "scope": scope, "topic": topic_n, "action": "created"}

    def forget_pattern(self, memory_id: str) -> bool:
        return self.repo.pattern_delete(memory_id)

    def search_pattern(
        self, query: str = "", *, scope: str | None = None, limit: int = 10
    ) -> list[dict]:
        rows = self.repo.pattern_list(scope=scope, limit=200)
        return rank_by_terms(rows, query, {"topic": 3, "text": 2}, limit=max(1, min(limit, 100)))

    def list_pattern(self, *, scope: str | None = None, limit: int = 20) -> list[dict]:
        return self.repo.pattern_list(scope=scope, limit=limit)

    # -- prompt segment ------------------------------------------------------------------

    @staticmethod
    def _prompt_tokens(query: str) -> tuple[str, ...]:
        return tuple(dict.fromkeys(re.findall(r"[\wÀ-ÿ]{2,}", query.lower())))

    @staticmethod
    def _prompt_rank(row: dict, tokens: tuple[str, ...]) -> tuple[int, int, str, str]:
        if not tokens:
            return (0, 0, str(row.get("updated_at", "")), str(row.get("id", "")))
        topic = _normalize_topic(row.get("topic", ""))
        text = _normalize_text(row.get("text", ""))
        score = sum((3 if token in topic else 0) + (1 if token in text else 0) for token in tokens)
        preference = 1 if row.get("kind") == "preference" else 0
        return (score, preference, str(row.get("updated_at", "")), str(row.get("id", "")))

    def _prompt_rows(self, rows: list[dict], query: str) -> list[dict]:
        tokens = self._prompt_tokens(query)
        ranked = sorted(rows, key=lambda row: self._prompt_rank(row, tokens), reverse=True)
        if not tokens:
            return ranked[:15]
        matched = [row for row in ranked if self._prompt_rank(row, tokens)[0] > 0]
        recent = [row for row in ranked if self._prompt_rank(row, tokens)[0] == 0]
        return (matched + recent)[:15]

    def _context_lines(
        self,
        project_root: str | None,
        query: str,
        user_rows: list[dict] | None = None,
    ) -> tuple[list[str], set[str]]:
        """Compact "known environment" list: environment/workflow records.

        These are what the model needs before acting (where a server lives,
        how a project starts), so they are listed whatever the message says,
        relevant first, and bounded in count and characters.
        """
        visible = self.repo.user_live() if user_rows is None else user_rows
        rows = [
            (row, False)
            for row in visible
            if row["kind"] in CONTEXT_KINDS and not str(row["topic"]).startswith("about:")
        ]
        if project_root:
            rows += [
                (row, True)
                for row in self.repo.project_live(project_root)
                if row["kind"] in CONTEXT_KINDS
            ]
        tokens = self._prompt_tokens(query)
        rows.sort(key=lambda item: self._prompt_rank(item[0], tokens), reverse=True)
        picked: list[tuple[str, str]] = []
        used: set[str] = set()
        size = 0
        for row, is_project in rows[:MEM_CONTEXT_MAX_ITEMS]:
            line = _context_line(row, is_project)
            if size + len(line) + 1 > MEM_CONTEXT_MAX_CHARS:
                break
            picked.append((str(row["id"]), line))
            used.add(str(row["id"]))
            size += len(line) + 1
        # The ranking only picks; what was picked keeps one order (audit
        # 2026-11 B6): the same records in a new order were a new block in the
        # conversation after every message.
        return [line for _, line in sorted(picked)], used

    def prompt_segment(
        self,
        project_root: str | None,
        query: str = "",
        *,
        profile_id: str | None = None,
        session_id: str | None = None,
    ) -> str | None:
        """Render the durable memory block for the system prompt (if any).

        Durable memory is injected so the agent starts aligned with stored
        preferences/facts; it is explicitly lower-authority than instructions
        and marked possibly stale.
        """
        tokens = self._prompt_tokens(query)
        visible = self.visible_user_rows(profile_id, session_id)
        # «Sobre ti» (#71) always goes first: who the owner is.
        about = [row for row in visible if str(row["topic"]).startswith("about:")]
        visible = [row for row in visible if not str(row["topic"]).startswith("about:")]
        context_lines, listed = self._context_lines(project_root, query, visible)
        user_rows = self._prompt_rows([row for row in visible if row["id"] not in listed], query)
        project_rows = (
            self._prompt_rows(
                [row for row in self.repo.project_live(project_root) if row["id"] not in listed],
                query,
            )
            if project_root
            else []
        )
        if tokens:
            # Rank both scopes together before applying the character budget;
            # unrelated user rows must not crowd a matching project fact out.
            candidates = [(row, False) for row in user_rows] + [(row, True) for row in project_rows]
            candidates.sort(
                key=lambda item: self._prompt_rank(item[0], tokens),
                reverse=True,
            )
        else:
            candidates = [(row, False) for row in user_rows] + [(row, True) for row in project_rows]
        lines = [_record_line(row, is_project) for row, is_project in candidates]
        line_ids = [str(row["id"]) for row, _ in candidates]
        about_lines = [
            _about_line(row)
            for row in sorted(
                about,
                key=lambda item: (
                    list(ABOUT_TOPICS.values()).index(item["topic"])
                    if item["topic"] in ABOUT_TOPICS.values()
                    else 9
                ),
            )
        ]
        if not lines and not context_lines and not about_lines:
            return None
        rendered = _MEMORY_HEADER
        if about_lines:
            rendered += f"\n{_ABOUT_TITLE}\n" + "\n".join(about_lines)
        if context_lines:
            rendered += f"\n{_CONTEXT_TITLE}\n" + "\n".join(context_lines)
            if lines:
                rendered += f"\n{_OTHER_TITLE}"
        selected: list[tuple[str, str]] = []
        used = [str(row["id"]) for row in about] + [str(item) for item in listed]
        size = len(rendered)
        for index, line in enumerate(lines):
            addition = f"\n{line}"
            if size + len(addition) <= MEM_PROMPT_MAX_CHARS:
                selected.append((line_ids[index], line))
                used.append(line_ids[index])
                size += len(addition)
                continue
            remaining = MEM_PROMPT_MAX_CHARS - size - 1
            if remaining > 3 and not selected:
                selected.append((line_ids[index], f"{line[: remaining - 1]}…"))
                used.append(line_ids[index])
            break
        # Ranked to choose, rendered in one order (B6), like the list above.
        rendered += "".join(f"\n{line}" for _, line in sorted(selected))
        # What went in counts as used (#75: «sin usar hace tiempo»).
        with contextlib.suppress(Exception):
            self.repo.mark_used(used, self._now())
        return rendered

    def held_lines(
        self,
        project_root: str | None,
        *,
        profile_id: str | None = None,
        session_id: str | None = None,
    ) -> frozenset[str]:
        """Every line `prompt_segment` can show for the records live now.

        A conversation keeps the memory it was shown in its state notes
        (F42); a line no live record holds any more (forgotten, replaced,
        edited, moved) leaves those notes at the next request
        (context.keep.retire_memory). Whatever the ranking picks, a live
        record keeps its line, so the notes only change with the records.
        """
        held = {_MEMORY_HEADER, _ABOUT_TITLE, _CONTEXT_TITLE, _OTHER_TITLE}
        rows = [(row, False) for row in self.visible_user_rows(profile_id, session_id)]
        if project_root:
            rows += [(row, True) for row in self.repo.project_live(project_root)]
        for row, is_project in rows:
            if not is_project and str(row["topic"]).startswith("about:"):
                shown = [_about_line(row)]
            else:
                shown = [_record_line(row, is_project)]
                if row["kind"] in CONTEXT_KINDS:
                    shown.append(_context_line(row, is_project))
            for line in shown:
                held.update(line.split("\n"))
        return frozenset(held)


# The memory block as `prompt_segment` writes it; `held_lines` reads the same.
_MEMORY_HEADER = (
    "Durable memory (explicit records; lower authority than instructions; "
    "possibly stale — re-verify volatile facts before relying on them):"
)
_ABOUT_TITLE = "About the owner (they told you this):"
_CONTEXT_TITLE = "Known environment and workflows:"
_OTHER_TITLE = "Other records:"


def _context_line(row: dict, is_project: bool) -> str:
    """A record of the "known environment" list: one line, bounded."""
    text = " ".join(str(row["text"]).split())
    if len(text) > MEM_CONTEXT_LINE_MAX:
        text = text[: MEM_CONTEXT_LINE_MAX - 1] + "…"
    tag = f"[project{_learned_in(row)}] " if is_project else ""
    return f"- {tag}{row['topic']}: {text}"


def _record_line(row: dict, is_project: bool) -> str:
    return f"- [{_place_tag(row, is_project)}{row['kind']}{_learned_in(row)}] {row['text']}"


def _about_line(row: dict) -> str:
    return f"- {_ABOUT_LABELS.get(str(row['topic']), row['topic'])}: {row['text']}"


_ABOUT_LABELS = {
    "about:name": "Call them",
    "about:uses": "Main uses",
    "about:preferences": "How they like to work",
}


def _about_value(row: dict | None) -> str | None:
    return str(row["text"]) if row and row.get("text") else None


def _learned_in(row: dict) -> str:
    """A project memory learned in another environment says where (R5), so a
    path of the PC is not taken for one of the server."""
    raw = row.get("origin_environment_json")
    if not raw:
        return ""
    try:
        name = json.loads(raw).get("name")
    except (TypeError, ValueError, AttributeError):
        return ""
    return f", learned in {name}" if name else ""


def _place_tag(row: dict, is_project: bool) -> str:
    """Where a record applies, as the prompt shows it (#75)."""
    if is_project:
        return "project:"
    place = row.get("place") or "general"
    return "" if place == "general" else f"{place}:"


__all__ = [
    "LEARNED_FACTS_MODES",
    "LEARNED_KINDS",
    "MemoryConflictError",
    "MemoryNotFoundError",
    "MemoryService",
    "candidate_view",
    "find_sensitive_match",
    "rank_by_terms",
]
