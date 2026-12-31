"""Order what several searches found into one list, and match words without an index."""

import re
from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from math import log
from typing import NamedTuple

RRF_K = 60
"""The usual reciprocal-rank-fusion constant: high enough that no single first place decides."""
_WORD = re.compile(r"\w+")
TERM = re.compile(r"\w+(?:['\u2019]\w+)*")
"""A word with its inner apostrophes."""
_FILLER = """
    a about above after again against all am an and any are aren't as at be because been before
    being below between both but by can can't cannot could couldn't did didn't do does doesn't
    doing don't down during each few for from further had hadn't has hasn't have haven't having he
    he'd he'll he's her here here's hers herself him himself his how how's i i'd i'll i'm i've if
    in into is isn't it it's its itself let's me more most mustn't my myself no nor not of off on
    once only or other ought our ours ourselves out over own same shan't she she'd she'll she's
    should shouldn't so some such than that that's the their theirs them themselves then there
    there's these they they'd they'll they're they've this those through to too under until up
    very was wasn't we we'd we'll we're we've were weren't what what's when when's where where's
    which while who who's whom why why's will with won't would wouldn't you you'd you'll you're
    you've your yours yourself yourselves
"""
FILLER_WORDS = frozenset(_FILLER.split())
"""English words that say nothing about a subject. Fusion counts only ranks, so one shared "the"
would weigh as much as a shared subject and lift an unrelated text above the best one by meaning.
"us" and "may" are left out: they are also a country and a month."""


def fuse[K: Hashable](legs: Iterable[Sequence[K]]) -> dict[K, float]:
    """Each key's score over every leg that ranked it. A key counts once per leg, at its best."""
    scores: dict[K, float] = {}
    for leg in legs:
        for rank, key in enumerate(dict.fromkeys(leg), start=1):
            scores[key] = scores.get(key, 0.0) + 1 / (RRF_K + rank)
    return scores


LIFT_PER_LIST = 0.25
"""How much the lifted keys' own list counts for each list that searched, where each of those
counts 1. A quarter per list moves a lifted key about 20 places up in each list. Measured on live
questions: a guide then passes unrelated notes it trails, and most notes that answer a question
keep their place in the top five. Half per list buried answering notes under any Git file that
matched a little."""


def lift[K: Hashable](
    scores: Mapping[K, float], chosen: Callable[[K], bool], *, lists: int
) -> dict[K, float]:
    """The scores, with the chosen keys also ranked by one more list, in the order their scores put
    them, weighed against the number of lists that searched. A chosen key only climbs, and never
    passes a chosen key that scored higher: its share falls as its place does."""
    ranked = sorted((key for key in scores if chosen(key)), key=lambda key: -scores[key])
    lifted = dict(scores)
    for rank, key in enumerate(ranked, start=1):
        lifted[key] += LIFT_PER_LIST * lists / (RRF_K + rank)
    return lifted


class Corpus(NamedTuple):
    """The texts a word is weighed against: how many there are, and their words together."""

    texts: int
    words: int


_K1, _B = 1.2, 0.75


def bm25[K: Hashable](
    phrases: Iterable[Mapping[K, int]], *, lengths: Mapping[K, int], corpus: Corpus
) -> dict[K, float]:
    """Score each text that holds any of the phrases, given how often each holds each one.

    The formula, its constants and its order of operations are those of FTS5's own `bm25()`, which
    cannot leave out the texts that a filter does. So the result is, to the last bit, what FTS5
    gives for an index of the filtered texts alone."""
    scores: dict[K, float] = {}
    average = corpus.words / corpus.texts if corpus.texts else 0.0
    for held in phrases:
        rarity = log((corpus.texts - len(held) + 0.5) / (len(held) + 0.5))
        weight = rarity if rarity > 0 else 1e-6
        for text, count in held.items():
            damped = count + _K1 * (1 - _B + _B * lengths[text] / average)
            scores[text] = scores.get(text, 0.0) + weight * (count * (_K1 + 1.0) / damped)
    return scores


def without_filler(query: str) -> str:
    """The query's words that can say what it is about, or "" when it holds none."""
    return " ".join(
        term
        for term in TERM.findall(query)
        if term.casefold().replace("\u2019", "'") not in FILLER_WORDS
    )


def shared_words(query: str, text: str) -> int:
    """How many of the query's words a text holds, or 0 when it holds fewer than half of them."""
    asked = set(_WORD.findall(query.casefold()))
    held = len(asked & set(_WORD.findall(text.casefold())))
    return held if held * 2 >= len(asked) else 0
