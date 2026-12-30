"""Resolve exact single-chunk embeddings by model and text hash."""

import hashlib
import json
from collections.abc import Iterable, Sequence
from itertools import batched

from returns.result import Failure, Result, Success
from sqlalchemy import select
from sqlalchemy.orm import Session

from lazar_library.chunks import Plan, SearchChunkRow
from lazar_library.embedding import embed_group, embedding_groups, save_vector
from lazar_library.gemini import ProviderFailure
from lazar_library.store import write
from lazar_library.vectors import SearchIndex, SearchVectorRow


def by_hash(session: Session, *, model: str, hashes: Iterable[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for batch in batched(sorted(set(hashes)), 500):
        rows = session.execute(
            select(SearchVectorRow.embedded_sha256, SearchVectorRow.embedding)
            .where(
                SearchVectorRow.embedding_model == model,
                SearchVectorRow.embedded_sha256.in_(batch),
                ~select(SearchChunkRow.doc_id)
                .where(SearchChunkRow.doc_id == SearchVectorRow.doc_id)
                .exists(),
            )
            .order_by(SearchVectorRow.doc_id)
        )
        for digest, embedding in rows.tuples():
            _ = found.setdefault(digest, embedding)
    return found


def cached_texts(session: Session, *, model: str, texts: Iterable[str]) -> dict[str, str]:
    hashed = {hashlib.sha256(text.encode()).hexdigest(): text for text in texts}
    found = by_hash(session, model=model, hashes=hashed)
    return {hashed[digest]: embedding for digest, embedding in found.items()}


def complete(
    session: Session, target: SearchIndex, *, plans: Sequence[Plan], reused: dict[str, str]
) -> Result[int, ProviderFailure]:
    cached = dict(reused)
    paid = 0
    for group in embedding_groups(plans):
        missing = _missing(group, cached)
        if missing:
            vectors = embed_group(target, list(missing))
            if isinstance(vectors, ProviderFailure):
                return Failure(vectors)
            cached.update(zip(missing, (json.dumps(vector) for vector in vectors), strict=True))
        with write(session):
            for item in group:
                save_vector(
                    session,
                    item,
                    model=target.embedding_model,
                    values=[cached[text] for text in item.texts],
                )
                paid += any(text in missing for text in item.texts)
    return Success(paid)


def _missing(plans: Sequence[Plan], cached: dict[str, str]) -> dict[str, None]:
    return dict.fromkeys(text for item in plans for text in item.texts if text not in cached)
