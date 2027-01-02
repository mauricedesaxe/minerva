"""Pure-Python FTS5 tokenization and query-phrase extraction shared by local and D1 word search.

Zero dependency on SQLAlchemy, `greenlet`, `fcntl`, or threads.
"""

import re
import sqlite3
from collections.abc import Sequence
from contextlib import closing

from minerva.ranking import TERM, without_filler

FTS5_TOKENIZER = "porter unicode61 remove_diacritics 2"
"""SQLite FTS5 tokenizer used by both the local `.words` index and D1's `_word_fts`."""

SPARE_DOCS = 1000
"""How many stale docs may be left behind, beyond one for each note, before the index rebuilds."""

_POSSESSIVE = re.compile(r"['\u2019]s$", re.IGNORECASE)


def record_content(title: str, text: str) -> str:
    """The combined searchable text of a note or document."""
    return f"{title}\n\n{text}" if title else text


def tokens(texts: Sequence[str]) -> list[tuple[str, ...]]:
    """What FTS5 calls each word of each text, such as `tea` for 'Teas'."""
    if not texts:
        return []
    with closing(sqlite3.connect(":memory:")) as conn:
        _ = conn.execute(
            f"CREATE VIRTUAL TABLE _t USING fts5(text, content='', tokenize='{FTS5_TOKENIZER}')"
        )
        _ = conn.execute("CREATE VIRTUAL TABLE _p USING fts5vocab('_t', 'instance')")
        _ = conn.executemany(
            "INSERT INTO _t (rowid, text) VALUES (?, ?)", enumerate(texts, start=1)
        )
        found: list[list[str]] = [[] for _ in texts]
        for doc, term in conn.execute("SELECT doc, term FROM _p ORDER BY doc, offset"):
            found[int(doc) - 1].append(str(term))
    return [tuple(terms) for terms in found]


def query_phrases(query: str) -> list[tuple[str, ...]]:
    """The query's words as FTS5 holds them. One such as "O'Brien" is two words side by side, and
    "visitor's" loses its ending so it matches text without the possessive."""
    asked = dict.fromkeys(
        _POSSESSIVE.sub("", term) for term in TERM.findall(without_filler(query) or query)
    )
    return [phrase for phrase in tokens(list(asked)) if phrase]
