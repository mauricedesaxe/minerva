"""What a searchable document is: its id, source, kind, attributes, and the hashes that decide when
the index recomputes or resends it. `index` turns records into documents and sends them, `chunks`
plans how a long one is embedded, and `search` reads the index.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import NewType

from minerva.word_tokens import record_content

DocId = NewType("DocId", str)
"""`<source prefix>:<the source's own id>`, for example `record:17`."""
ROW_ID_LIMIT = 64
"""TurboPuffer's id size in bytes. A longer doc id is hashed at that boundary and nowhere else."""
HASHED_ROW_ID_PREFIX = "hash:"


class Source(StrEnum):
    NOTES = "notes"
    GIT = "git"


class DocKind(StrEnum):
    NOTE = "note"


@dataclass(frozen=True)
class SearchDocument:
    id: DocId
    source: Source
    kind: DocKind
    author: str
    """A name, or a handle with or without its `@`. Empty when the record names none."""
    own: bool
    published_at: datetime
    title: str
    text: str

    @property
    def content(self) -> str:
        """The text that is embedded and searched by keyword."""
        return record_content(self.title, self.text)

    @property
    def content_sha256(self) -> str:
        """The hash of the whole content. An unsplit document's vector is keyed by it."""
        return hashlib.sha256(self.content.encode("utf-8")).hexdigest()

    @property
    def row_sha256(self) -> str:
        """Decides when TurboPuffer receives the row again, so it covers every attribute sent."""
        return hashlib.sha256(json.dumps(self.attributes(), sort_keys=True).encode()).hexdigest()

    def attributes(self) -> dict[str, str | bool]:
        return {
            "content": self.content,
            "source": str(self.source),
            "kind": str(self.kind),
            "author": self.author.casefold().removeprefix("@"),
            "own": self.own,
            "published_at": self.published_at.isoformat(),
        }


def row_id(doc_id: DocId, chunk: int = 0) -> str:
    """The TurboPuffer id of a document, or of chunk 1 and up when it is split: the name itself
    when it fits, else a hash no real one can equal."""
    name = f"{doc_id}#{chunk}" if chunk else str(doc_id)
    if len(name.encode()) <= ROW_ID_LIMIT:
        return name
    digest = hashlib.sha256(name.encode()).hexdigest()
    return HASHED_ROW_ID_PREFIX + digest[: ROW_ID_LIMIT - len(HASHED_ROW_ID_PREFIX)]
