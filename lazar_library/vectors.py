"""The embedding cache and the index target: one `search_vectors` row per document, and the
TurboPuffer namespace and Gemini client an index run writes through."""

from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import Text, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from lazar_library.documents import DocId
from lazar_library.gemini import DEFAULT_EMBEDDING_DIMENSIONS, DEFAULT_EMBEDDING_MODEL, GeminiClient
from lazar_library.namespace import ContentNamespace
from lazar_library.store_types import Base


def _silent(message: str) -> None:
    del message


@dataclass(frozen=True)
class SearchIndex:
    namespace: ContentNamespace
    client: GeminiClient
    log: Callable[[str], None] = field(default=_silent)
    """Where an index run reports counts and skipped documents."""
    model: str = DEFAULT_EMBEDDING_MODEL
    dims: int = DEFAULT_EMBEDDING_DIMENSIONS

    @property
    def embedding_model(self) -> str:
        return f"{self.model}/{self.dims}"


class SearchVectorRow(Base):
    """One document's cached embedding: chunk 0's vector as `json.dumps` text, keyed by the hash
    of the texts embedded, which is the content hash for an unsplit document.

    `doc_id` is declared nullable because SQLite reflects a lone `TEXT PRIMARY KEY` that way: it
    allows NULL there, unlike any other primary key."""

    __tablename__ = "search_vectors"

    doc_id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    embedding_model: Mapped[str] = mapped_column(Text)
    embedding: Mapped[str] = mapped_column(Text)
    embedded_sha256: Mapped[str] = mapped_column(Text)
    indexed_sha256: Mapped[str | None] = mapped_column(Text)


@dataclass(frozen=True)
class CachedVector:
    model: str
    embedded_sha256: str
    indexed_sha256: str | None


def cached_vectors(session: Session) -> dict[DocId, CachedVector]:
    """The four small columns of every cached vector. The embeddings stay unread."""
    rows = session.execute(
        select(
            SearchVectorRow.doc_id,
            SearchVectorRow.embedding_model,
            SearchVectorRow.embedded_sha256,
            SearchVectorRow.indexed_sha256,
        )
    ).tuples()
    return {
        DocId(doc_id): CachedVector(model, embedded, indexed)
        for doc_id, model, embedded, indexed in rows
    }
