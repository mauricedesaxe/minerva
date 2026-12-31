"""The TurboPuffer namespace the content index lives in, and the attribute schema its rows carry."""

from collections.abc import Iterable
from typing import Protocol

from turbopuffer.types.attribute_schema_param import AttributeSchemaParam
from turbopuffer.types.custom import Filter
from turbopuffer.types.distance_metric import DistanceMetric
from turbopuffer.types.namespace_multi_query_params import Query
from turbopuffer.types.namespace_multi_query_response import NamespaceMultiQueryResponse
from turbopuffer.types.namespace_write_response import NamespaceWriteResponse


class ContentNamespace(Protocol):
    """The slice of `turbopuffer.Namespace` the library uses."""

    def write(
        self,
        *,
        deletes: list[str] = ...,
        delete_by_filter: Filter = ...,
        distance_metric: DistanceMetric = ...,
        schema: dict[str, AttributeSchemaParam] = ...,
        extra_body: dict[str, object] | None = ...,
    ) -> NamespaceWriteResponse: ...

    def multi_query(self, *, queries: Iterable[Query]) -> NamespaceMultiQueryResponse: ...


class NamespaceService(Protocol):
    """The slice of `turbopuffer.Turbopuffer` the library uses."""

    def namespace(self, namespace: str) -> ContentNamespace: ...


NAMESPACE_SCHEMA: dict[str, AttributeSchemaParam] = {
    "content": {
        "type": "string",
        "full_text_search": {"language": "english", "stemming": True},
    },
    "source": {"type": "string"},
    "kind": {"type": "string"},
    "author": {"type": "string"},
    "own": {"type": "bool"},
    "published_at": {"type": "datetime"},
    "parent": {"type": "string"},
    "chunk": {"type": "uint"},
}
"""`published_at` is a TurboPuffer `datetime`, which the pinned client lists as a valid attribute
type, so `since` and `until` filter inside the index. Rows carry it as RFC 3339 text. `parent`
and `chunk` are set on the rows of chunk 1 and up of a split document, and absent on a document's
own row, so a search can tell the two apart."""

STORE_SCHEMA: dict[str, AttributeSchemaParam] = {
    **NAMESPACE_SCHEMA,
    "collection": {"type": "string", "filterable": True},
    "tags": {"type": "[]string", "filterable": True},
    **{
        name: {"type": "string", "filterable": False}
        for name in (
            "home",
            "repo",
            "path",
            "title",
            "heading",
            "git_sha",
            "blob",
            "section_sha",
            "embedding_model",
        )
    },
}
"""The store's namespace: records, and pointers to Git files, which alone carry the last group.
A Git row's `embedding_model` says which model made its vector, because the index is the only
place that vector is kept."""
