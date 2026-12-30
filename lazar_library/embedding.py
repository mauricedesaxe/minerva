"""Share embedding batches and atomic vector writes across index projections."""

from collections.abc import Generator, Sequence

from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from lazar_library.chunks import Plan, replace_chunks
from lazar_library.gemini import EMBEDDING_BATCH_SIZE, ProviderFailure, embed_texts
from lazar_library.vectors import SearchIndex, SearchVectorRow


def embedding_groups(plans: Sequence[Plan]) -> Generator[Sequence[Plan]]:
    """Whole documents, up to `EMBEDDING_BATCH_SIZE` texts per group, so one write unit records
    every vector of a document. A document with more chunks than that is a group of its own."""
    group: list[Plan] = []
    texts = 0
    for item in plans:
        if group and texts + len(item.chunks) > EMBEDDING_BATCH_SIZE:
            yield group
            group, texts = [], 0
        group.append(item)
        texts += len(item.chunks)
    if group:
        yield group


def embed_group(target: SearchIndex, texts: Sequence[str]) -> list[list[float]] | ProviderFailure:
    vectors: list[list[float]] = []
    for batch in batches(texts):
        result = embed_texts(
            target.client,
            target.model,
            dims=target.dims,
            texts=batch,
            task_type="RETRIEVAL_DOCUMENT",
        )
        if isinstance(result, ProviderFailure):
            return result
        vectors.extend(result)
    return vectors


def batches[T](rows: Sequence[T]) -> Generator[Sequence[T]]:
    for start in range(0, len(rows), EMBEDDING_BATCH_SIZE):
        yield rows[start : start + EMBEDDING_BATCH_SIZE]


def save_vector(session: Session, item: Plan, *, model: str, values: list[str]) -> None:
    statement = insert(SearchVectorRow)
    upsert = statement.on_conflict_do_update(
        index_elements=[SearchVectorRow.doc_id],
        set_={
            SearchVectorRow.embedding_model: statement.excluded.embedding_model,
            SearchVectorRow.embedding: statement.excluded.embedding,
            SearchVectorRow.embedded_sha256: statement.excluded.embedded_sha256,
            SearchVectorRow.indexed_sha256: None,
        },
    )
    _ = session.execute(
        upsert,
        {
            "doc_id": item.document.id,
            "embedding_model": model,
            "embedding": values[0],
            "embedded_sha256": item.embedded_sha256,
            "indexed_sha256": None,
        },
    )
    replace_chunks(session, item, vectors=values)
