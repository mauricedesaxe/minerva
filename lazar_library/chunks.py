"""Plan how one document is embedded, and keep what that plan needs across runs.

A document that fits the embedding limit is one chunk, its whole content, so its cached vector
stays valid. A longer one is split on its structure, each chunk is measured, and a chunk Gemini
still counts over the limit forces a tighter split. `token_counts` remembers every measurement, so
a text is counted once ever, and `search_chunks` holds every chunk of a split document so the
index can resend it and a search can name the section that matched.
"""

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import final

from pydantic import TypeAdapter
from sqlalchemy import Integer, Text, delete, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Mapped, Session, mapped_column
from turbopuffer.types.custom import Filter

from lazar_library.chunking import CHUNK_TOKENS, Chunk, fits_without_counting, split
from lazar_library.documents import DocId, SearchDocument, row_id
from lazar_library.gemini import (
    EMBEDDING_TOKEN_LIMIT,
    GeminiClient,
    ProviderFailure,
    count_tokens,
)
from lazar_library.store import write
from lazar_library.store_types import Base, listed

RESPLIT_ATTEMPTS = 4
RESPLIT_HEADROOM = 0.9
"""A re-split scales the budget by limit over the worst measured chunk, then by this, because the
tokenizer is denser on some text than the byte estimate the chunker cuts on."""
CHUNK_SEPARATOR = "\x1e"
"""Joins a split document's chunk texts for `embedded_sha256`. One chunk hashes as its text alone,
so an unsplit document keeps the content hash it had before chunking."""

VECTOR = TypeAdapter(list[float])


@final
class TokenCountRow(Base):
    """How many tokens `model` counted for the text with this hash. A count never changes."""

    __tablename__ = "token_counts"

    content_sha256: Mapped[str] = mapped_column(Text, primary_key=True)
    model: Mapped[str] = mapped_column(Text, primary_key=True)
    tokens: Mapped[int] = mapped_column(Integer)


@final
class SearchChunkRow(Base):
    """One chunk of a split document, with the vector `embedding` holds as `json.dumps` text.
    An unsplit document has no rows here."""

    __tablename__ = "search_chunks"

    doc_id: Mapped[str] = mapped_column(Text, primary_key=True)
    chunk: Mapped[int] = mapped_column(Integer, primary_key=True)
    section: Mapped[str] = mapped_column(Text)
    embedding: Mapped[str] = mapped_column(Text)


@dataclass(frozen=True)
class DocumentTooLong:
    """No split under `budget` brought every chunk of the document under the embedding limit, so
    none of it was embedded. `index` skips the document and says so rather than index a truncated
    vector, and whatever row it had before stays."""

    doc_id: DocId
    tokens: int
    budget: int

    @property
    def reason(self) -> str:
        return (
            f"{self.doc_id} cannot be embedded under the {EMBEDDING_TOKEN_LIMIT:,}-token limit: "
            f"a chunk counted {self.tokens:,} tokens, and no split down to a budget of "
            f"{self.budget} tokens fits"
        )


@dataclass(frozen=True)
class Plan:
    """The texts a document is embedded as. One chunk, the whole content, unless it was split."""

    document: SearchDocument
    chunks: tuple[Chunk, ...]

    @property
    def split(self) -> bool:
        return len(self.chunks) > 1

    @property
    def texts(self) -> list[str]:
        return [chunk.text for chunk in self.chunks]

    @property
    def embedded_sha256(self) -> str:
        return hashlib.sha256(CHUNK_SEPARATOR.join(self.texts).encode()).hexdigest()


@dataclass
class TokenCounter:
    """Counts a text once ever: the store's `token_counts` first, then Gemini, written back at
    once so a failure later in the run keeps the answer."""

    session: Session
    client: GeminiClient
    model: str
    cached: dict[str, int]

    def count(self, text: str) -> int | ProviderFailure:
        sha = hashlib.sha256(text.encode()).hexdigest()
        known = self.cached.get(sha)
        if known is not None:
            return known
        counted = count_tokens(self.client, self.model, text=text)
        if isinstance(counted, ProviderFailure):
            return counted
        with write(self.session):
            _ = self.session.execute(
                _RECORD_COUNT, {"content_sha256": sha, "model": self.model, "tokens": counted}
            )
        self.cached[sha] = counted
        return counted

    def needs_gemini(self, text: str) -> bool:
        return not fits_without_counting(text, EMBEDDING_TOKEN_LIMIT) and (
            hashlib.sha256(text.encode()).hexdigest() not in self.cached
        )


_RECORD_COUNT = insert(TokenCountRow).on_conflict_do_update(
    index_elements=[TokenCountRow.content_sha256, TokenCountRow.model],
    set_={TokenCountRow.tokens: insert(TokenCountRow).excluded.tokens},
)


def stored_counts(session: Session, model: str) -> dict[str, int]:
    rows = session.execute(
        select(TokenCountRow.content_sha256, TokenCountRow.tokens).where(
            TokenCountRow.model == model
        )
    ).tuples()
    return {sha: tokens for sha, tokens in rows}


def plan[F](
    document: SearchDocument, count: Callable[[str], int | F]
) -> Plan | DocumentTooLong | F:
    """Decide the chunks of `document`. A document that fits is never counted and never split.
    `count` answers for a text over the limit, or fails in its own way, which ends the plan."""
    measured = measure_tokens(document.content, count)
    if not isinstance(measured, int):
        return measured
    if measured <= EMBEDDING_TOKEN_LIMIT:
        return Plan(document, (Chunk(index=0, section="", text=document.content),))
    budget = CHUNK_TOKENS
    for _ in range(RESPLIT_ATTEMPTS):
        if budget < 1:
            break
        chunks = split(document.title, document.text, budget=budget)
        worst = _worst(chunks, count)
        if not isinstance(worst, int):
            return worst
        if worst <= EMBEDDING_TOKEN_LIMIT:
            return Plan(document, chunks)
        measured = worst
        budget = int(budget * EMBEDDING_TOKEN_LIMIT / worst * RESPLIT_HEADROOM)
    return DocumentTooLong(document.id, measured, budget)


def skip_line(document: SearchDocument, planned: DocumentTooLong | ProviderFailure) -> str:
    """What `index` logs for a document it cannot embed: loud, with the document id."""
    if isinstance(planned, DocumentTooLong):
        return (
            f"Skipped a document too long to embed: {planned.reason}. Shorten it or split it "
            "into several documents."
        )
    return (
        f"Skipped a document whose tokens Gemini refused to count: {document.id}: {planned.reason}."
    )


def measure_tokens[F](text: str, count: Callable[[str], int | F]) -> int | F:
    """A text of `limit` bytes or fewer is at most `limit` tokens, so it is never counted."""
    if fits_without_counting(text, EMBEDDING_TOKEN_LIMIT):
        return len(text.encode("utf-8"))
    return count(text)


def _worst[F](chunks: Sequence[Chunk], count: Callable[[str], int | F]) -> int | F:
    worst = 0
    for chunk in chunks:
        measured = measure_tokens(chunk.text, count)
        if not isinstance(measured, int):
            return measured
        worst = max(worst, measured)
    return worst


def replace_chunks(session: Session, planned: Plan, *, vectors: Sequence[str]) -> None:
    """Inside the caller's write unit: the chunk rows of a split document, or none for an unsplit
    one. `vectors` are the `json.dumps` texts, one per chunk."""
    _ = session.execute(delete(SearchChunkRow).where(SearchChunkRow.doc_id == planned.document.id))
    if not planned.split:
        return
    session.add_all(
        SearchChunkRow(
            doc_id=planned.document.id, chunk=chunk.index, section=chunk.section, embedding=vector
        )
        for chunk, vector in zip(planned.chunks, vectors, strict=True)
    )


def chunk_vectors(session: Session, ids: Sequence[DocId]) -> dict[DocId, list[tuple[int, str]]]:
    """Chunk 1 and up of each split document among `ids`, as (chunk, vector json)."""
    rows = session.execute(
        select(SearchChunkRow.doc_id, SearchChunkRow.chunk, SearchChunkRow.embedding)
        .where(SearchChunkRow.doc_id.in_(ids), SearchChunkRow.chunk > 0)
        .order_by(SearchChunkRow.doc_id, SearchChunkRow.chunk)
    ).tuples()
    found: dict[DocId, list[tuple[int, str]]] = {}
    for doc_id, chunk, embedding in rows:
        found.setdefault(DocId(doc_id), []).append((chunk, embedding))
    return found


def turbopuffer_rows(
    document: SearchDocument, vector: str, *, chunks: Sequence[tuple[int, str]]
) -> list[dict[str, object]]:
    """The document's row, with chunk 0's vector and its full content for BM25, then one row per
    further chunk with an empty content, so keyword search finds the document once."""
    attributes = document.attributes()
    rows: list[dict[str, object]] = [
        {"id": row_id(document.id), "vector": VECTOR.validate_json(vector), **attributes}
    ]
    rows.extend(
        {
            "id": row_id(document.id, index),
            "vector": VECTOR.validate_json(embedding),
            **attributes,
            "content": "",
            "parent": document.id,
            "chunk": index,
        }
        for index, embedding in chunks
    )
    return rows


def stale_chunks_filter(chunk_counts: Mapping[DocId, int]) -> Filter:
    """Chunk rows past each document's current count, so one that shrank loses its old rows."""
    return ("Or", [_past_count(doc_id, count) for doc_id, count in chunk_counts.items()])


def _past_count(doc_id: DocId, count: int) -> Filter:
    of_document: Filter = ("parent", "Eq", doc_id)
    past: Filter = ("chunk", "Gte", count)
    return ("And", [of_document, past])


def dropped_chunks_filter(ids: Sequence[DocId]) -> Filter:
    return ("parent", "In", list(ids))


def sections(session: Session, hits: Sequence[tuple[DocId, int]]) -> dict[tuple[DocId, int], str]:
    """The section of each (document, chunk) that has a chunk row. Unsplit documents have none."""
    if not hits:
        return {}
    rows = session.execute(
        select(SearchChunkRow.doc_id, SearchChunkRow.chunk, SearchChunkRow.section).where(
            SearchChunkRow.doc_id.in_(listed({doc_id for doc_id, _ in hits}, Text()))
        )
    ).tuples()
    wanted = set(hits)
    return {
        (DocId(doc_id), chunk): section
        for doc_id, chunk, section in rows
        if (DocId(doc_id), chunk) in wanted
    }
