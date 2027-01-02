"""Minimal Cloudflare D1 binding protocol and Pyodide-safe boundary decoders."""

from collections.abc import Awaitable, Sequence
from typing import Protocol

from pydantic import TypeAdapter

D1_MAX_BIND_PARAMS = 100
"""Cloudflare D1 rejects any SQL statement with more than 100 bound parameters."""

_ROW_LIST = TypeAdapter(list[dict[str, object]])


class D1Result(Protocol):
    """Minimal result shape returned by a Cloudflare D1 prepared statement."""

    @property
    def results(self) -> object: ...


class D1PreparedStatement(Protocol):
    """Minimal Cloudflare D1 prepared statement interface."""

    def bind(self, *values: object) -> "D1PreparedStatement": ...


class D1Database(Protocol):
    """Minimal Cloudflare D1 database binding interface (`env.MINERVA_DB` / `env.MINERVA_SERVER_DB`)."""

    def prepare(self, query: str) -> D1PreparedStatement: ...

    def batch(self, statements: Sequence[D1PreparedStatement]) -> Awaitable[Sequence[D1Result]]: ...


def _to_py(value: object) -> object:
    converter = getattr(value, "to_py", None)
    return converter() if callable(converter) else value


def d1_statement(db: D1Database, sql: str, *params: object) -> D1PreparedStatement:
    """Prepare and bind one D1 statement, enforcing D1's 100-bind-parameter cap."""
    if len(params) > D1_MAX_BIND_PARAMS:
        raise ValueError(
            f"D1 statement binds {len(params)} parameters; maximum is {D1_MAX_BIND_PARAMS}"
        )
    stmt = db.prepare(sql)
    return stmt.bind(*params) if params else stmt


def d1_rows(result: D1Result) -> list[dict[str, object]]:
    """Extract validated row dicts from a `D1Result` across CPython and Pyodide JsProxy."""
    raw = _to_py(result.results)
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise TypeError(f"expected D1 results list, got {type(raw).__name__}")
    return _ROW_LIST.validate_python([_to_py(item) for item in raw])


def as_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected int, got {value!r}")
    return value


def as_str(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected str, got {value!r}")
    return value


def as_opt_str(value: object) -> str | None:
    return None if value is None else as_str(value)
