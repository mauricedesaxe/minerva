"""A TurboPuffer namespace held in memory, which applies filters and ranks instead of replaying
prepared ids. `FakeNamespace` still refuses what TurboPuffer refuses."""

import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import override

from pydantic import TypeAdapter
from turbopuffer import TurbopufferError
from turbopuffer.types.attribute_schema_param import AttributeSchemaParam
from turbopuffer.types.custom import Filter
from turbopuffer.types.distance_metric import DistanceMetric
from turbopuffer.types.namespace_multi_query_params import Query
from turbopuffer.types.namespace_multi_query_response import NamespaceMultiQueryResponse, Result
from turbopuffer.types.namespace_summary import NamespaceSummary
from turbopuffer.types.namespace_write_response import NamespaceWriteResponse
from turbopuffer.types.row import Row

from lazar_library.namespace import Namespaces
from tests.fakes import (
    LIBRARY_NAMESPACE,
    SHARED_NAMESPACE,
    FakeNamespace,
    listed,
    missing_namespace,
)

_WORD = re.compile(r"\w+")
_VECTOR = TypeAdapter(list[float])
_TAGS = TypeAdapter(list[str])
_PARTS = TypeAdapter(list[tuple[object, ...]])


class MemoryService:
    """TurboPuffer's namespaces held in memory, each made the first time something names it."""

    def __init__(self) -> None:
        self.held: dict[str, MemoryNamespace] = {}

    def namespace(self, namespace: str) -> "MemoryNamespace":
        return self.held.setdefault(namespace, MemoryNamespace())

    def namespaces(self, *, prefix: str) -> list[NamespaceSummary]:
        return listed(self.held, prefix=prefix)

    @property
    def index(self) -> Namespaces:
        return Namespaces(self, LIBRARY_NAMESPACE)

    @property
    def shared(self) -> "MemoryNamespace":
        return self.namespace(SHARED_NAMESPACE)

    def rows(self) -> dict[str, dict[str, object]]:
        """Every row of every namespace, by `namespace/id`."""
        return {
            f"{name}/{row_id}": row
            for name, held in self.held.items()
            for row_id, row in held.rows.items()
        }


class MemoryNamespace(FakeNamespace):
    def __init__(self) -> None:
        super().__init__()
        self.rows: dict[str, dict[str, object]] = {}
        self.down: bool = False
        """Every query fails, as when TurboPuffer cannot be reached."""

    @override
    def write(
        self,
        *,
        deletes: list[str] | None = None,
        delete_by_filter: Filter | None = None,
        distance_metric: DistanceMetric | None = None,
        schema: dict[str, AttributeSchemaParam] | None = None,
        extra_body: dict[str, object] | None = None,
    ) -> NamespaceWriteResponse:
        if extra_body is None and not self.known_attributes:
            raise missing_namespace()
        before = len(self.upserted)
        done = super().write(
            deletes=deletes,
            delete_by_filter=delete_by_filter,
            distance_metric=distance_metric,
            schema=schema,
            extra_body=extra_body,
        )
        gone = set(deletes or ())
        self.rows = {
            row_id: row
            for row_id, row in self.rows.items()
            if row_id not in gone
            and (delete_by_filter is None or not holds(row, tuple(delete_by_filter)))
        }
        self.rows.update({str(row["id"]): row for row in self.upserted[before:]})
        return done

    @override
    def delete_all(self) -> object:
        if not self.known_attributes:
            raise missing_namespace()
        _ = super().delete_all()
        self.rows, self.known_attributes = {}, set()
        return None

    @override
    def multi_query(self, *, queries: Iterable[Query]) -> NamespaceMultiQueryResponse:
        asked = list(queries)
        if self.down:
            raise TurbopufferError("connection refused")
        if not self.known_attributes:
            raise missing_namespace()
        self.results = [[] for _ in asked]
        _ = super().multi_query(queries=asked)
        return NamespaceMultiQueryResponse.construct(
            results=[Result.construct(rows=self._ranked(query)) for query in asked]
        )

    def _ranked(self, query: Query) -> list[Row]:
        filters = _PARTS.validate_python([query.get("filters")])[0]
        rows = [row for row in self.rows.values() if holds(row, filters)]
        distances: dict[str, float] = {}
        match _PARTS.validate_python([query.get("rank_by")])[0]:
            case ("id", "asc"):
                rows.sort(key=lambda row: str(row["id"]))
            case ("content", "BM25", str(text)):
                rows = [row for row in rows if _shared(row, text)]
                rows.sort(key=lambda row: _shared(row, text), reverse=True)
            case ("vector", "ANN", vector):
                near = _VECTOR.validate_python(vector)
                distances = {
                    str(row["id"]): _distance(_VECTOR.validate_python(row["vector"]), near)
                    for row in rows
                }
                rows.sort(key=lambda row: distances[str(row["id"])])
            case other:
                raise TurbopufferError(f"HTTP 400: cannot rank by {other}")
        dropped = set(_TAGS.validate_python(query.get("exclude_attributes") or []))
        return [
            Row.model_validate(
                {name: value for name, value in row.items() if name not in dropped}
                | ({"$dist": distances[str(row["id"])]} if distances else {})
            )
            for row in rows[: query.get("top_k")]
        ]


def _shared(row: dict[str, object], text: str) -> int:
    asked, held = (set(_WORD.findall(one.casefold())) for one in (text, str(row["content"])))
    return len(asked & held)


def _distance(one: list[float], other: list[float]) -> float:
    return sum((a - b) ** 2 for a, b in zip(one, other, strict=True))


def _moment(value: object) -> datetime:
    """TurboPuffer reads a bare day as its first moment in UTC."""
    moment = datetime.fromisoformat(str(value))
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _order(value: object, wanted: object) -> int:
    """-1, 0 or 1. Numbers, times and text each compare as themselves."""
    if isinstance(value, int) and isinstance(wanted, int):
        return (value > wanted) - (value < wanted)
    if isinstance(wanted, str) and wanted[:4].isdigit():
        return (_moment(value) > _moment(wanted)) - (_moment(value) < _moment(wanted))
    return (str(value) > str(wanted)) - (str(value) < str(wanted))


def holds(row: dict[str, object], condition: tuple[object, ...]) -> bool:
    match condition:
        case ("And", parts):
            return all(holds(row, part) for part in _PARTS.validate_python(parts))
        case ("Or", parts):
            return any(holds(row, part) for part in _PARTS.validate_python(parts))
        case ("Not", part):
            return not holds(row, _PARTS.validate_python([part])[0])
        case (str(name), "Contains", str(tag)):
            return tag in _TAGS.validate_python(row.get(name) or [])
        case (str(name), "In", options):
            return row.get(name) in _TAGS.validate_python(options)
        case (str(name), "Eq", wanted):
            return row.get(name) == wanted
        case (str(name), str(operator), wanted):
            if row.get(name) is None:
                return False
            order = _order(row[name], wanted)
            return {"Gt": order > 0, "Gte": order >= 0, "Lt": order < 0}[operator]
        case _:
            raise TurbopufferError(f"HTTP 400: cannot filter by {condition}")
