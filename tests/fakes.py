"""Fakes for Gemini embeddings and TurboPuffer, shared by the search tests.

The Gemini and TurboPuffer fakes check on every call that no write unit is open, which proves no
unit spans a network call.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from threading import local
from typing import TypeGuard
from weakref import WeakSet

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import Connection, event
from sqlalchemy.orm import Session
from turbopuffer import NotFoundError, TurbopufferError
from turbopuffer.types.attribute_schema_param import AttributeSchemaParam
from turbopuffer.types.custom import Filter
from turbopuffer.types.distance_metric import DistanceMetric
from turbopuffer.types.namespace_multi_query_params import Query
from turbopuffer.types.namespace_multi_query_response import (
    NamespaceMultiQueryResponse,
    Result,
)
from turbopuffer.types.namespace_summary import NamespaceSummary
from turbopuffer.types.namespace_write_response import NamespaceWriteResponse
from turbopuffer.types.row import Row

from lazar_library.namespace import Namespaces
from lazar_library.store import write_unit_open

FIXTURES = Path(__file__).parent / "fixtures"
LIBRARY_NAMESPACE = "tea-notes"
SHARED_NAMESPACE = f"{LIBRARY_NAMESPACE}.workspace.shared"
"""Where records saved without a workspace land."""


class _Begun(local):
    """The Sessions of one thread. A server saves in one while it calls a provider in another."""

    def __init__(self) -> None:
        self.sessions: WeakSet[Session] = WeakSet()


_BEGUN = _Begun()


event.listen(Session, "after_begin", lambda session, *_: _BEGUN.sessions.add(session))


def assert_no_write_unit() -> None:
    """Fail when an open Session of this thread holds a write unit. A unit always begins its Session
    first, so `after_begin` has seen every Session that could hold one."""
    spanning = [
        session
        for session in list(_BEGUN.sessions)
        if isinstance(session.bind, Connection)
        and not session.bind.closed
        and write_unit_open(session)
    ]
    assert spanning == [], "a write unit is open across a provider call"


class FakeResponse:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self.payload: object = payload
        self.status_code: int = status_code

    def json(self) -> object:
        return self.payload


class _EmbedPart(BaseModel):
    text: str


class _EmbedContent(BaseModel):
    parts: list[_EmbedPart]


class _EmbedItem(BaseModel):
    content: _EmbedContent
    output_dimensionality: int = Field(alias="outputDimensionality")


class _EmbedRequest(BaseModel):
    requests: list[_EmbedItem]


class _CountRequest(BaseModel):
    contents: list[_EmbedContent]


def bytes_over_four(text: str) -> int:
    return len(text.encode()) // 4


class FakeGemini:
    def __init__(self) -> None:
        self.embedded: list[str] = []
        self.counted: list[str] = []
        """Every text a `countTokens` call measured, in order."""
        self.count: Callable[[str], int] = bytes_over_four
        """How many tokens `countTokens` reports for a text."""
        self.calls: int = 0
        self.refused_calls: set[int] = set()
        """1-based call numbers Gemini answers with a 400, which no retry can fix."""
        self.unavailable_calls: set[int] = set()
        """1-based call numbers Gemini answers with a 503, which the client retries."""
        self.lead: tuple[float, ...] = ()
        """Values each vector carries after its text length and 1.0, before the zero padding."""

    def __call__(
        self, url: str, *, headers: dict[str, str], json: dict[str, object], timeout: int
    ) -> FakeResponse:
        del timeout, headers
        assert_no_write_unit()
        self.calls += 1
        if self.calls in self.refused_calls:
            return FakeResponse({"error": {"message": "embedding refused"}}, 400)
        if self.calls in self.unavailable_calls:
            return FakeResponse({"error": {"message": "busy"}}, 503)
        if url.endswith(":countTokens"):
            [content] = _CountRequest.model_validate(json).contents
            text = content.parts[0].text
            self.counted.append(text)
            return FakeResponse({"totalTokens": self.count(text)})
        assert url.endswith(":batchEmbedContents")
        items = _EmbedRequest.model_validate(json).requests
        texts = [item.content.parts[0].text for item in items]
        self.embedded.extend(texts)
        dims = items[0].output_dimensionality
        vectors = [self.vector(text, dims=dims) for text in texts]
        return FakeResponse({"embeddings": [{"values": vector} for vector in vectors]})

    def vector(self, text: str, *, dims: int) -> list[float]:
        """The embedding this fake gives `text`. Texts of one length get the same one."""
        head = [float(len(text)), 1.0, *self.lead]
        return [*head, *([0.0] * (dims - len(head)))]


class FakeNamespace:
    def __init__(self) -> None:
        self.upserted: list[dict[str, object]] = []
        self.deleted: list[list[str]] = []
        self.deleted_by_filter: list[Filter] = []
        self.schemas: list[dict[str, AttributeSchemaParam]] = []
        self.known_attributes: set[str] = set()
        """Attributes a schema write declared. A filter or `include_attributes` on any other
        attribute is refused with HTTP 400, as TurboPuffer refuses it."""
        self.queries: list[Query] = []
        self.results: list[list[str]] = [[], []]
        """The row ids each leg of the next `multi_query` returns, in rank order."""
        self.attributes: dict[str, dict[str, object]] = {}
        """Attributes a returned row carries besides its id, by row id."""
        self.writes: int = 0
        self.emptied: int = 0
        """How many times `delete_all` ran."""
        self.failing_writes: set[int] = set()
        """1-based write numbers that raise, as TurboPuffer does when it refuses a write."""
        self.missing_namespace_writes: set[int] = set()
        """1-based write numbers answered 404, as a namespace nothing has written to yet does."""
        self.after_write: Callable[[], None] = _nothing
        """Runs after a write TurboPuffer accepted, before the caller sees the response."""

    def write(
        self,
        *,
        deletes: list[str] | None = None,
        delete_by_filter: Filter | None = None,
        distance_metric: DistanceMetric | None = None,
        schema: dict[str, AttributeSchemaParam] | None = None,
        extra_body: dict[str, object] | None = None,
    ) -> NamespaceWriteResponse:
        del distance_metric
        assert_no_write_unit()
        self.writes += 1
        if self.writes in self.failing_writes:
            raise TurbopufferError(f"write {self.writes} refused")
        if self.writes in self.missing_namespace_writes:
            raise missing_namespace()
        if not (deletes or delete_by_filter or (extra_body or {}).get("upsert_rows")):
            raise TurbopufferError("HTTP 400: no writes provided")
        if schema is not None:
            self.schemas.append(schema)
            self.known_attributes.update(schema)
        if deletes is not None:
            self.deleted.append(list(deletes))
        if delete_by_filter is not None:
            self._require_known(filter_attributes(delete_by_filter))
            self.deleted_by_filter.append(delete_by_filter)
        rows = (extra_body or {}).get("upsert_rows", [])
        assert _is_list(rows)
        for row in rows:
            assert _is_dict(row)
            self.upserted.append({str(key): value for key, value in row.items()})
        self.after_write()
        return NamespaceWriteResponse.construct(status="OK")

    def delete_all(self) -> object:
        assert_no_write_unit()
        self.emptied += 1
        return None

    def multi_query(self, *, queries: Iterable[Query]) -> NamespaceMultiQueryResponse:
        assert_no_write_unit()
        asked = list(queries)
        for query in asked:
            filters = query.get("filters")
            if filters is not None:
                self._require_known(filter_attributes(_as_filter(filters)))
            included = query.get("include_attributes")
            if isinstance(included, list):
                self._require_known(set(included))
            self.queries.append(query)
        return NamespaceMultiQueryResponse.construct(
            results=[
                Result.construct(
                    rows=[
                        Row.model_validate({"id": item_id, **self.attributes.get(item_id, {})})
                        for item_id in ids
                    ]
                )
                for ids in ([[]] if _lists_ids(asked) else self.results)
            ]
        )

    def _require_known(self, names: set[str]) -> None:
        unknown = sorted(names - self.known_attributes - {"id"})
        if unknown:
            raise TurbopufferError(f"HTTP 400: attribute {unknown[0]} not found in schema")


class FakeService:
    """TurboPuffer, holding one `FakeNamespace` per name, each made the first time it is named."""

    def __init__(self) -> None:
        self.held: dict[str, FakeNamespace] = {}

    def namespace(self, namespace: str) -> FakeNamespace:
        return self.held.setdefault(namespace, FakeNamespace())

    def namespaces(self, *, prefix: str) -> list[NamespaceSummary]:
        return listed(self.held, prefix=prefix)

    @property
    def index(self) -> Namespaces:
        return Namespaces(self, LIBRARY_NAMESPACE)

    @property
    def shared(self) -> FakeNamespace:
        return self.namespace(SHARED_NAMESPACE)


def listed(held: Mapping[str, FakeNamespace], *, prefix: str) -> list[NamespaceSummary]:
    """The namespaces something was written to, as TurboPuffer lists only those."""
    return [
        NamespaceSummary(id=name)
        for name, namespace in sorted(held.items())
        if name.startswith(prefix) and namespace.known_attributes
    ]


def missing_namespace() -> NotFoundError:
    response = httpx.Response(404, request=httpx.Request("POST", "https://tpuf.test"))
    return NotFoundError("namespace not found", response=response, body=None)


def filter_attributes(item: Filter) -> set[str]:
    """Every attribute name a filter tree reads."""
    head, rest = item[0], item[1]
    if head == "Not":
        return filter_attributes(_as_filter(rest))
    if head in ("And", "Or"):
        assert isinstance(rest, Sequence)
        return set[str]().union(*(filter_attributes(_as_filter(part)) for part in rest))
    return {head}


def _is_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _is_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_filter(value: object) -> TypeGuard[Filter]:
    return isinstance(value, tuple)


def _as_filter(part: object) -> Filter:
    assert _is_filter(part)
    return part


def _lists_ids(queries: list[Query]) -> bool:
    """The listing of indexed Git files, which `results` never stands in for."""
    return [query.get("rank_by") for query in queries] == [("id", "asc")]


def _nothing() -> None:
    pass
