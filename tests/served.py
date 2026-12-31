"""The real server on its HTTP app, called with plain requests, so a test decides every header."""

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from returns.result import Success
from starlette.testclient import TestClient
from turbopuffer.types.namespace_summary import NamespaceSummary

from lazar_library.environment import Settings
from lazar_library.gemini import GeminiClient
from lazar_library.library import Library
from lazar_library.namespace import Namespaces
from lazar_library.providers import Providers
from lazar_library.serving.callers import CallerKind, add
from lazar_library.serving.options import Limits
from lazar_library.serving.server import create_app
from lazar_library.serving.server_file import beside
from lazar_library.store import DB_FILE
from tests.fakes import FakeGemini
from tests.library_namespace import MemoryNamespace, MemoryService

type Json = dict[str, JsonValue]
TEA: Json = {
    "collection": "note",
    "key": "idea:mint-tea",
    "title": "Mint tea",
    "text": "Offer mint tea after dinner.",
    "data": {"kind": "idea"},
}
KEYS = {
    "GEMINI_API_KEY": "gemini-key",
    "TURBOPUFFER_API_KEY": "turbopuffer-key",
    "TURBOPUFFER_REGION": "gcp-us-central1",
    "LAZAR_LIBRARY_NAMESPACE": "tea-notes",
}


class _Text(BaseModel):
    text: str


class Called(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    failed: bool = Field(default=False, alias="isError")
    content: list[_Text]
    body: Json = Field(default_factory=dict, alias="structuredContent")

    @property
    def error(self) -> str:
        assert self.failed, self.body
        return self.content[0].text


class _Reply(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    result: Called


class Services:
    """Gemini and TurboPuffer, held in memory."""

    def __init__(self) -> None:
        self.gemini: FakeGemini = FakeGemini()
        self.held: MemoryService = MemoryService()

    def namespace(self, namespace: str) -> MemoryNamespace:
        assert namespace[: len("tea-notes")] == "tea-notes"
        return self.held.namespace(namespace)

    def namespaces(self, *, prefix: str) -> list[NamespaceSummary]:
        return self.held.namespaces(prefix=prefix)

    @property
    def rows(self) -> MemoryNamespace:
        """Where records saved without a workspace land."""
        return self.held.shared

    @property
    def index(self) -> Namespaces:
        return self.held.index

    @property
    def providers(self) -> Providers:
        return Providers(
            gemini=lambda key: GeminiClient(key, post=self.gemini, sleep=lambda _: None),
            turbopuffer=lambda *, api_key, region: self,
        )


class Caller:
    """Anyone with an address and perhaps a token."""

    def __init__(self, http: TestClient) -> None:
        self.http: TestClient = http

    def post(
        self,
        method: str,
        params: Json,
        *,
        headers: dict[str, str] | None = None,
        path: str = "/mcp",
    ) -> tuple[int, str]:
        answered = self.http.post(
            path,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={"Accept": "application/json, text/event-stream", **(headers or {})},
        )
        return answered.status_code, answered.text

    def call(self, token: str, tool: str, *, arguments: Json, **headers: str) -> Called:
        status, text = self.post(
            "tools/call",
            {"name": tool, "arguments": arguments},
            headers={"Authorization": f"Bearer {token}", **headers},
        )
        assert status == 200, text
        return _Reply.model_validate_json(text).result


def token_for(data_dir: Path, name: str, *, new_token: bool = False) -> str:
    made = add(
        beside(data_dir, DB_FILE),
        name,
        kind=CallerKind.PERSON,
        saved_before=False,
        new_token=new_token,
    )
    assert isinstance(made, Success), made
    token: str = made.unwrap()
    return token


@contextmanager
def serving(
    data_dir: Path,
    *,
    library: Library | None = None,
    services: Services | None = None,
    limits: Limits | None = None,
    keys: Mapping[str, str] = KEYS,
) -> Generator[Caller]:
    """Search by meaning is on when `services` are given, unless `keys` lack Gemini's. The store is
    then made first, as `serve` does, because the background work opens it at once and two
    connections cannot both make a new store."""
    if services is not None:
        with (library or Library()).session(data_dir):
            pass
    given = {"LAZAR_LIBRARY_DATA_DIR": data_dir, **({} if services is None else keys)}
    app = create_app(
        library or Library(),
        Settings.model_validate(given),
        limits=limits,
        providers=(services or Services()).providers,
    )
    with TestClient(app) as http:
        yield Caller(http)
