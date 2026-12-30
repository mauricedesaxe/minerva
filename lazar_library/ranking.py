"""Order what several searches found into one list, and match words without an index."""

import re
from collections.abc import Hashable, Iterable, Sequence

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
