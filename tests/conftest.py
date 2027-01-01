"""The real command, run in this process with only Gemini and TurboPuffer replaced, and the
`command` and `say` fixtures that run it for any test file."""

import io
import json
from pathlib import Path
from typing import Protocol, Self

import pytest
from pydantic import BaseModel, JsonValue, TypeAdapter
from turbopuffer.types.namespace_summary import NamespaceSummary

from lazar_library.cli import main
from lazar_library.gemini import GeminiClient
from lazar_library.library import Library
from lazar_library.providers import Providers
from tests.fakes import FakeGemini, listed
from tests.host import LIBRARY
from tests.library_namespace import MemoryNamespace

type Json = dict[str, JsonValue]
_JSON: TypeAdapter[Json] = TypeAdapter(Json)
TEA: Json = {
    "collection": "note",
    "key": "idea:mint-tea",
    "title": "Mint tea",
    "text": "Offer mint tea after dinner.",
    "data": {"kind": "idea"},
}


class Printed(BaseModel):
    code: int
    out: str
    error: str

    @property
    def json_body(self) -> Json:
        assert self.code == 0, self.error
        return _JSON.validate_json(self.out)


class Command:
    """Runs the real command in this process, with only the two services replaced."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.folder: Path = folder
        self.monkeypatch: pytest.MonkeyPatch = monkeypatch
        self.gemini: FakeGemini = FakeGemini()
        self.held: dict[str, MemoryNamespace] = {}
        self.library: Library = LIBRARY

    def namespace(self, namespace: str) -> MemoryNamespace:
        return self.held.setdefault(namespace, MemoryNamespace())

    def namespaces(self, *, prefix: str) -> list[NamespaceSummary]:
        return listed(self.held, prefix=prefix)

    def turbopuffer(self, *, api_key: str, region: str) -> Self:
        assert region == "gcp-us-central1"
        assert api_key == "turbopuffer-key"
        return self

    def run(self, *argv: str, stdin: Json | str = "") -> int:
        given = stdin if isinstance(stdin, str) else json.dumps(stdin)
        self.monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(given.encode())))
        providers = Providers(
            gemini=lambda key: GeminiClient(key, post=self.gemini, sleep=lambda _: None),
            turbopuffer=self.turbopuffer,
        )
        return main(list(argv), library=self.library, providers=providers)


class Say(Protocol):
    def __call__(self, *argv: str, stdin: Json | str = "") -> Printed: ...


@pytest.fixture
def command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Command:
    for name, value in {
        "LAZAR_LIBRARY_DATA_DIR": str(tmp_path),
        "LAZAR_LIBRARY_NAMESPACE": "tea-notes",
        "GEMINI_API_KEY": "gemini-key",
        "TURBOPUFFER_API_KEY": "turbopuffer-key",
        "TURBOPUFFER_REGION": "gcp-us-central1",
    }.items():
        monkeypatch.setenv(name, value)
    return Command(tmp_path, monkeypatch)


@pytest.fixture
def say(command: Command, capsys: pytest.CaptureFixture[str]) -> Say:
    def run(*argv: str, stdin: Json | str = "") -> Printed:
        code = command.run(*argv, stdin=stdin)
        out, error = capsys.readouterr()
        return Printed(code=code, out=out, error=error)

    return run
