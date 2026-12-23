"""One score for whatever is searched by words (plan 0.4.6, one search).

`capability.search` ranks tools and skills with it, the door the tools a wrong
name may mean, and `skills.list` and `rinari skills search` the skills. Each of
them used to count words its own way, so one question had three answers.

Nothing here knows a language. Words are compared whole, without case or
accents, and what a word says is measured by how few of the candidates carry
it: what every description says («the», «with») weighs next to nothing, in any
language, and there is no list of such words to keep.
"""

from __future__ import annotations

import difflib
import functools
import math
import re
import unicodedata
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# Where a word is found. A name, and what a tool or a skill declares about itself
# (tags, triggers, its server), are chosen to be found by; a description is prose
# and its first sentence says what the thing is for.
NAMED = 3.0
FIRST_SENTENCE = 1.0
IN_TEXT = 0.5
# How much a name that the query covers whole adds: «list invoices» is
# `list_invoices` before `list_invoice_payments`.
WHOLE_NAME = 0.25

# Shorter words are mostly glue («to», «de»): they count in a name («fix-ci») and
# in a text only when the query has nothing else.
MIN_TEXT_CHARS = 3
# A word that more of the candidates than this carry says nothing on its own.
COMMON = 0.25
# Two words are the same one when they share their beginning, at least this many
# letters, and differ in a short ending. Never a piece inside another.
_SHARED_CHARS = 4
_ENDING_CHARS = 4
# How much of the longer one they must share: less when one is the other plus an
# ending (read/reading) than when each has its own (schedule/scheduling).
_PLUS_ENDING = 0.55
_BOTH_ENDINGS = 0.65
# A word that no candidate carries is read as the one nearest to it when they are
# nearly the same: a typo, or a word many languages share (sesión, session).
_NEAR_CHARS = 6
_NEAR = 0.85

# Every form of a word starts with its first letters: only those are compared.
_HEAD = 3

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_WORD = re.compile(r"[^\W_]+")


def _plain(text: str) -> str:
    text = str(text or "")
    if text.isascii():
        return text
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def fold(text: str) -> str:
    """Lowercase without accents: «configuración» is «configuracion»."""
    return _plain(text).lower()


def words(text: str) -> list[str]:
    """The words of a text as they are compared; a name is read by its parts."""
    return _WORD.findall(fold(_CAMEL.sub(" ", str(text or ""))))


def _unsplit(text: str) -> list[str]:
    """The same with its inner capitals left alone: DeskFlow is also «deskflow»."""
    return _WORD.findall(fold(text))


def _as_written(query: str, vocabulary: Iterable[str]) -> list[str]:
    """The words of a query. One with inner capitals stays whole when some candidate
    has it whole, and is read by its parts when none does."""
    said: list[str] = []
    for token in _WORD.findall(_plain(query)):
        whole = token.lower()
        said += [whole] if whole in vocabulary else words(token)
    return said


def alike(one: str, other: str) -> float:
    """How much two words are the same one, from 0 to 1."""
    if one == other:
        return 1.0
    short, long = sorted((one, other), key=len)
    if len(short) < _SHARED_CHARS:
        # Three letters allow a plural and nothing else: url/urls, never for/form.
        return 0.9 if len(short) == _HEAD and long == short + "s" else 0.0
    shared = next((i for i, c in enumerate(short) if c != long[i]), len(short))
    if shared < _SHARED_CHARS or len(long) - shared > _ENDING_CHARS:
        return 0.0
    part = shared / len(long)
    return part if part >= (_PLUS_ENDING if shared == len(short) else _BOTH_ENDINGS) else 0.0


@dataclass(frozen=True, slots=True)
class Candidate:
    """Something to be found: its name, what it declares about itself and its text."""

    key: str
    name: str
    declared: tuple[str, ...] = ()
    text: str = ""


@dataclass(frozen=True, slots=True)
class _Reading:
    """A candidate as it is compared: once per text, whatever is asked later."""

    name: tuple[str, ...]
    #: Each word and the weight of the best place it is in.
    weights: Mapping[str, float]
    #: What it declares in several words: said whole it weighs as a name does.
    phrases: tuple[tuple[str, ...], ...]


@functools.lru_cache(maxsize=8_192)
def _read(name: str, declared: tuple[str, ...], text: str) -> _Reading:
    first = re.split(r"(?<=[.!?])\s|\n", text.strip(), maxsplit=1)[0]
    weights = dict.fromkeys([*words(text), *_unsplit(text)], IN_TEXT)
    weights.update(dict.fromkeys([*words(first), *_unsplit(first)], FIRST_SENTENCE))
    phrases = {tuple(read(item)): None for item in declared for read in (words, _unsplit)}
    # One word of a phrase is only that: «summary» is not the trigger «write a
    # summary», nor «office» the server «Back Office».
    for word in (word for phrase in phrases for word in phrase):
        weights.setdefault(word, IN_TEXT)
    weights.update({phrase[0]: NAMED for phrase in phrases if len(phrase) == 1})
    parts = tuple(dict.fromkeys(words(name)))
    weights.update(dict.fromkeys([*parts, *_unsplit(name)], NAMED))
    return _Reading(parts, weights, tuple(phrase for phrase in phrases if len(phrase) > 1))


@dataclass(frozen=True, slots=True)
class Match:
    key: str
    score: float
    #: The words of the query it carries, and the ones it carries in its name or
    #: in what it declares.
    found: frozenset[str]
    named: frozenset[str]


@dataclass(frozen=True, slots=True)
class Ranking:
    """What matches a query, best first, and what the query could not say."""

    matches: list[Match]
    #: What each word of the query says: 0 for one that no candidate carries.
    weights: Mapping[str, float]
    #: Words no candidate carries.
    unknown: list[str] = field(default_factory=list)
    #: Words that say nothing on their own: too many of the candidates carry them,
    #: or they are glue in a query with something else.
    common: frozenset[str] = frozenset()

    def _says(self) -> dict[str, float]:
        """What each word asks for. One that nothing carries says as much as the
        rarest: it was asked for, and it is not here. Glue that nothing carries
        («me») asks for nothing."""
        rarest = max(self.weights.values(), default=0.0)
        return {
            word: weight or (0.0 if word in self.common else rarest)
            for word, weight in self.weights.items()
        }

    def share(self, found: Iterable[str]) -> float:
        """How much of the query some of its words are."""
        whole = sum(self._says().values())
        return sum(self.weights[word] for word in found) / whole if whole else 0.0

    def lacks(self, found: Collection[str]) -> list[str]:
        """The words that say something and a match does not carry, in their order."""
        return [w for w in self.weights if w not in found and w not in self.common]

    def misses(self, found: Collection[str]) -> frozenset[str]:
        """The words a match lacks that say as much as the most telling one it has:
        what sends the messages of one place is no answer to «send a message in another
        place», though it has all the other words."""
        says = self._says()
        most = max((says[word] for word in found), default=0.0)
        return frozenset(word for word in self.lacks(found) if says[word] >= most)


# Unknown words an answer names, at most.
_UNKNOWN_SHOWN = 4
# What a query in another language needs, for a search that found nothing.
IN_ENGLISH = (
    "Names and descriptions are mostly in English: search again in English if this was not."
)


def in_english(ranking: Ranking) -> str:
    """One line for a query whose words nothing here carries, or "".

    What a tool or a skill is called and says is nearly always written in English,
    and a search by words cannot translate: the model can, so it is told to. Said
    when even the best answer covers less than half of what was asked."""
    best = ranking.matches[0].found if ranking.matches else frozenset()
    if not ranking.unknown or ranking.share(best) >= 0.5:
        return ""
    if not best:
        return IN_ENGLISH
    unknown = ", ".join(f"«{word}»" for word in ranking.unknown[:_UNKNOWN_SHOWN])
    return (
        f"No name or description has {unknown}: they are mostly in English, so search "
        "again in English if this was not."
    )


def says(phrase: Sequence[str], query: Sequence[str]) -> bool:
    """Whether a query says a whole phrase: all its words, in its order."""
    asked = iter(query)
    return all(any(alike(word, said) for said in asked) for word in phrase)


def _near(word: str, vocabulary: Iterable[str]) -> str | None:
    """The word of the vocabulary a misspelled or foreign one is nearly the same as."""
    if len(word) < _NEAR_CHARS:
        return None
    same = [w for w in vocabulary if w[0] == word[0] and len(w) >= _NEAR_CHARS]
    return next(iter(difflib.get_close_matches(word, sorted(same), n=1, cutoff=_NEAR)), None)


def rank(query: str, candidates: Sequence[Candidate]) -> Ranking:
    """The candidates that carry some word of `query`, the best answer first."""
    readings = [_read(c.name, c.declared, c.text) for c in candidates]
    vocabulary = {word for reading in readings for word in reading.weights}
    said = _as_written(query, vocabulary)
    asked = list(dict.fromkeys(said))
    if not asked or not candidates:
        return Ranking([], {})
    heads: dict[str, list[str]] = {}
    for word in vocabulary:
        heads.setdefault(word[:_HEAD], []).append(word)
    # Each word of the query as the candidates write it, and how much it is that.
    forms: dict[str, dict[str, float]] = {}
    for word in asked:
        forms[word] = {w: part for w in heads.get(word[:_HEAD], ()) if (part := alike(word, w))}
        if not forms[word] and (near := _near(word, vocabulary)) is not None:
            forms[word] = {near: difflib.SequenceMatcher(None, word, near).ratio() ** 2}
    only_glue = all(len(word) < MIN_TEXT_CHARS for word in asked)
    total = len(candidates)
    weights: dict[str, float] = {}
    common = {word for word in asked if len(word) < MIN_TEXT_CHARS and not only_glue}
    for word in asked:
        carriers = sum(1 for r in readings if any(form in r.weights for form in forms[word]))
        weights[word] = math.log((total + 1) / (carriers + 0.5)) if carriers else 0.0
        if carriers > max(1, total * COMMON):
            common.add(word)
    known = sum(weights.values())
    matches = []
    for candidate, reading in zip(candidates, readings, strict=True):
        whole = {word for p in reading.phrases if says(p, said) for word in p}
        found: dict[str, float] = {}
        named = set()
        for word in asked:
            best = 0.0
            for form, part in forms[word].items():
                place = NAMED if form in whole else reading.weights.get(form, 0.0)
                if place < NAMED and len(word) < MIN_TEXT_CHARS and not only_glue:
                    continue
                best = max(best, place * part)
                if place == NAMED:
                    named.add(word)
            if best:
                found[word] = best
        if not found:
            continue
        covered = sum(1 for part in reading.name if any(part in forms[word] for word in found))
        score = sum(weights[word] * place for word, place in found.items())
        # Times the share of the query it answers: «run shell command» in a name
        # is half of «scheduled task run shell command periodically».
        score *= sum(weights[word] for word in found) / known if known else 1.0
        score *= 1 + WHOLE_NAME * covered / max(1, len(reading.name))
        matches.append(Match(candidate.key, score, frozenset(found), frozenset(named)))
    # Ties go by name: never by what connected or was registered first.
    matches.sort(key=lambda match: (-round(match.score, 6), match.key))
    unknown = [word for word in asked if not weights[word] and word not in common]
    return Ranking(matches, weights, unknown, frozenset(common))


def skill_candidate(row: Mapping[str, Any]) -> Candidate:
    """A skill as it is searched: by its name, its triggers and its description."""
    return Candidate(
        str(row.get("name") or ""),
        str(row.get("name") or ""),
        tuple(str(trigger) for trigger in row.get("triggers") or ()),
        str(row.get("description") or ""),
    )


__all__ = [
    "IN_ENGLISH",
    "MIN_TEXT_CHARS",
    "Candidate",
    "Match",
    "Ranking",
    "alike",
    "fold",
    "in_english",
    "rank",
    "says",
    "skill_candidate",
    "words",
]
