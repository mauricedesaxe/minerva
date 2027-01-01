"""The library plan: a small command puts, gets, lists, searches and indexes, for the library alone
and for a host that registers its own kinds and collections."""

import fcntl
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
from lazar_library.store import DB_FILE, copy_committed
from tests.fakes import FakeGemini, listed
from tests.git_repository import Repository
from tests.host import LIBRARY, READER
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


class Say(Protocol):
    def __call__(self, *argv: str, stdin: Json | str = "") -> Printed: ...


@pytest.fixture
def say(command: Command, capsys: pytest.CaptureFixture[str]) -> Say:
    def run(*argv: str, stdin: Json | str = "") -> Printed:
        code = command.run(*argv, stdin=stdin)
        out, error = capsys.readouterr()
        return Printed(code=code, out=out, error=error)

    return run


def _keys(answer: Json, field: str = "key") -> list[str]:
    return [str(row[field]) for row in TypeAdapter(list[Json]).validate_python(answer["records"])]


def test_a_saved_note_is_read_back_listed_and_kept_through_an_edit(say: Say) -> None:
    saved = say("put", "--request-key", "first", stdin=TEA).json_body
    assert (saved["version"], saved["tags"]) == (1, ["kind:idea"])
    assert say("put", "--request-key", "first", stdin=TEA).json_body == saved
    edited = TEA | {"text": "Offer mint tea all day."}
    assert say("put", "--request-key", "second", stdin=edited).json_body["version"] == 2
    late = say("put", "--request-key", "third", "--expected-version", "1", stdin=TEA)
    assert (late.code, late.error) == (
        1,
        "Error: version_conflict: The record version has changed.\n",
    )

    assert say("get", "note", "idea:mint-tea").json_body["text"] == "Offer mint tea all day."
    first = say("get", "note", "idea:mint-tea", "--version", "1").json_body
    assert first["text"] == TEA["text"]
    assert say("get", "note", "idea:missing").code == 1


def test_a_listing_pages_and_narrows(say: Say) -> None:
    for number in (1, 2, 3):
        note = TEA | {"key": f"idea:{number}", "occurred_at": f"2026-05-0{number}T12:00:00Z"}
        _ = say("put", "--request-key", str(number), stdin=note).json_body
    page = say("list", "note", "--limit", "2", "--tag", "kind:idea").json_body
    assert (_keys(page), page["next"]) == (["idea:1", "idea:2"], "idea:2")
    assert _keys(say("list", "note", "--after", "idea:2").json_body) == ["idea:3"]
    assert _keys(say("list", "note", "--since", "2026-05-02", "--descending").json_body) == [
        "idea:3",
        "idea:2",
    ]
    assert _keys(say("list", "note", "--tag", "kind:research").json_body) == []


def test_index_then_search_finds_the_note_and_names_what_waits(command: Command, say: Say) -> None:
    _ = say("put", "--request-key", "tea", stdin=TEA).json_body
    done = say("index").json_body
    assert (done["embedded"], done["upserted"], done["pending"]) == (1, 1, 0)
    assert list(command.held["tea-notes.workspace.shared"].rows) == ["record:1"]

    [hit] = TypeAdapter(list[Json]).validate_python(say("search", "mint tea").json_body["hits"])
    assert hit["home"] == "library"
    assert _JSON.validate_python(hit["record"])["key"] == "idea:mint-tea"
    assert command.gemini.embedded == ["Mint tea\n\nOffer mint tea after dinner.", "mint tea"]

    later = TEA | {"key": "idea:lamp", "title": "Lamp", "text": "Mend the reading lamp."}
    _ = say("put", "--request-key", "lamp", stdin=later).json_body
    answer = say("search", "mint tea", "--mode", "keyword").json_body
    assert len(command.gemini.embedded) == 2
    searched = _JSON.validate_python(answer["searched"])
    assert searched["library"] == {
        "pending": 1,
        "pending_unmatched": 1,
        "pending_unmatched_names": ["note/idea:lamp"],
    }


def test_a_local_search_needs_no_account_and_each_answer_says_which_search_ran(
    command: Command, say: Say, *, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan for free word search: a person can try the library with neither account."""
    _ = say("put", "--request-key", "tea", stdin=TEA).json_body
    _ = say("index").json_body
    ran = {
        "semantic": say("search", "mint tea").json_body["mode"],
        "keyword": say("search", "mint tea", "--mode", "keyword").json_body["mode"],
    }
    calls = command.gemini.calls
    command.held.clear()
    for name in ("NAMESPACE", "GEMINI_API_KEY", "TURBOPUFFER_API_KEY", "TURBOPUFFER_REGION"):
        monkeypatch.delenv(f"LAZAR_LIBRARY_{name}" if name == "NAMESPACE" else name)
    answer = say("search", "herbal teas", "--mode", "local", "--kind", "idea").json_body
    ran["local"] = answer["mode"]
    assert ran == {"semantic": "semantic", "keyword": "keyword", "local": "local"}
    [hit] = TypeAdapter(list[Json]).validate_python(answer["hits"])
    assert _JSON.validate_python(hit["record"])["key"] == "idea:mint-tea"
    assert (command.gemini.calls, command.held) == (calls, {})
    unknown = say("search", "tea", "--mode", "local", "--project", "nowhere")
    assert unknown.error == ("Error: unknown_project: No note or Git project is named 'nowhere'.\n")


def test_one_index_run_sends_every_batch(command: Command, say: Say) -> None:
    """Records go in batches of 50, and one run has to finish them all."""
    for number in range(51):
        note = TEA | {"key": f"idea:{number}", "text": f"Tea number {number}."}
        assert command.run("put", "--request-key", str(number), stdin=note) == 0
    _ = say("get", "note", "idea:0")
    done = say("index").json_body
    assert (done["upserted"], done["pending"]) == (51, 0)


def test_an_index_run_points_to_git_files_and_never_copies_them(
    command: Command, say: Say, *, tmp_path: Path
) -> None:
    repository = Repository(tmp_path / "projects")
    sha = repository.commit({"decisions/tea.md": "# Tea\n\n## Choice\nServe loose leaf only.\n"})
    command.library = Library(git=repository.home)
    done = _JSON.validate_python(say("index").json_body["git"])
    assert _JSON.validate_python(done["teapot"])["indexed"] == 1
    found = say("search", "loose leaf", "--mode", "keyword", "--kind", "decision").json_body
    [hit] = TypeAdapter(list[Json]).validate_python(found["hits"])
    assert (hit["home"], hit["pointer"]) == (
        "git",
        {
            "repo": "teapot",
            "path": "decisions/tea.md",
            "heading": "Choice",
            "title": "Tea",
            "git_sha": sha,
        },
    )
    assert say("list", "note").json_body["records"] == []


def test_an_index_that_is_gone_or_ran_ahead_is_filled_again_for_free(
    command: Command, say: Say
) -> None:
    """The store's own count of what it sent says nothing about an index that is gone."""
    _ = say("put", "--request-key", "tea", stdin=TEA).json_body
    _ = say("index").json_body
    held = dict(command.held["tea-notes.workspace.shared"].rows)

    command.held.clear()
    done = say("index").json_body
    assert (done["embedded"], done["upserted"], done["pending"]) == (0, 1, 0)
    assert command.held["tea-notes.workspace.shared"].rows == held

    ahead = command.held["tea-notes.workspace.shared"]
    ahead.rows["record:2"] = held["record:1"] | {"id": "record:2"}
    assert say("index").json_body["upserted"] == 0
    assert say("index", "--rebuild").json_body["upserted"] == 1
    assert ahead.rows == held
    assert command.gemini.embedded == ["Mint tea\n\nOffer mint tea after dinner."]


@pytest.mark.parametrize("retry", [("index",), ("index", "--rebuild")], ids=["index", "rebuild"])
def test_a_rebuild_that_breaks_off_is_finished_by_the_next_run(
    command: Command, say: Say, *, retry: tuple[str, ...]
) -> None:
    """The third note was written and indexed after the backup, so the restored store never had
    it."""
    green = TEA | {
        "key": "idea:green-tea",
        "title": "Green tea",
        "text": "Steep it for two minutes.",
    }
    after_backup = TEA | {"key": "idea:lamp", "title": "Lamp", "text": "Mend the tea room lamp."}
    _ = say("put", "--request-key", "tea", stdin=TEA).json_body
    _ = say("put", "--request-key", "green", stdin=green).json_body
    _ = say("index").json_body
    restored = command.folder / "restored"
    restored.mkdir()
    copy_committed(command.folder / DB_FILE, restored / DB_FILE)
    _ = say("put", "--request-key", "lamp", stdin=after_backup).json_body
    _ = say("index").json_body
    command.monkeypatch.setenv("LAZAR_LIBRARY_DATA_DIR", str(restored))
    namespace = command.held["tea-notes.workspace.shared"]
    namespace.failing_writes.add(namespace.writes + 1)
    broken = say("index", "--rebuild")
    assert broken.code == 1
    assert "TurboPuffer delete failed" in broken.error
    assert "The rebuild is unfinished: run `index` again to finish it." in broken.error
    assert "and 2 wait." in broken.error
    assert set(namespace.rows) == {"record:1", "record:2", "record:3"}

    waiting = say("search", "tea", "--mode", "keyword").json_body
    assert _JSON.validate_python(waiting["searched"])["library"] == {
        "pending": 2,
        "pending_unmatched": 0,
        "pending_unmatched_names": [],
    }
    hits = TypeAdapter(list[Json]).validate_python(waiting["hits"])
    assert [hit["index_state"] for hit in hits] == ["pending", "pending"]
    assert say(*retry).json_body["pending"] == 0
    assert {name: row["content"] for name, row in namespace.rows.items()} == {
        "record:1": "Mint tea\n\nOffer mint tea after dinner.",
        "record:2": "Green tea\n\nSteep it for two minutes.",
    }
    assert len(command.gemini.embedded) == 3


def test_a_cap_stops_a_run_before_anything_is_paid_for(command: Command, say: Say) -> None:
    _ = say("put", "--request-key", "tea", stdin=TEA).json_body
    capped = say("index", "--max-usd", "0.0000001")
    assert capped.code == 1
    assert capped.error.startswith("Error: Indexing exceeds the requested spend cap. 0 records")
    over = say("search", "mint tea", "--max-usd", "0.0000001")
    assert over.error.startswith("Error: query_over_cap: ")
    assert command.gemini.embedded == []


@pytest.mark.parametrize("refused_call", [1, 2], ids=["count", "embed"])
def test_a_query_that_cannot_be_embedded_says_so(
    command: Command, say: Say, *, refused_call: int
) -> None:
    command.gemini.refused_calls = {refused_call}
    assert say("search", "mint tea").error.startswith("Error: query_not_embedded: ")


def test_only_one_index_run_works_at_a_time(tmp_path: Path, command: Command, *, say: Say) -> None:
    """Two runs at once would pay twice for the same text."""
    _ = say("put", "--request-key", "tea", stdin=TEA).json_body
    with (tmp_path / f"{DB_FILE}.index.lock").open("a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        assert "another index run" in say("index").error
    assert command.gemini.calls == 0
    assert say("index").json_body["upserted"] == 1


def test_a_host_gives_the_command_its_own_collections_store_and_namespace(
    tmp_path: Path, command: Command, *, say: Say
) -> None:
    """The library plan: hosts register note kinds, collections and namespace."""
    command.library = Library(
        extra=LIBRARY.extra, namespace="reader", schema=READER, db_file="reader.sqlite3"
    )
    reminder: Json = {
        "collection": "reminder",
        "key": "descale",
        "title": "Descale the kettle",
        "text": "",
        "data": {"status": "open"},
    }
    _ = say("put", "--request-key", "descale", stdin=reminder).json_body
    _ = say("index").json_body
    assert [name for name, held in command.held.items() if held.rows] == ["reader.workspace.shared"]
    assert (tmp_path / "reader.sqlite3").is_file()
    assert not (tmp_path / DB_FILE).exists()


@pytest.mark.parametrize(
    ("argv", "stdin", "reason"),
    [
        (["put", "--request-key", "a"], "{", "the record on stdin is invalid"),
        (["put", "--request-key", "a"], TEA | {"collection": "recipe"}, "unknown_collection"),
        (["put", "--request-key", "a"], TEA | {"key": "tea"}, "invalid_key"),
        (["put", "--request-key", "a"], TEA | {"data": {"kind": "secret-sauce"}}, "invalid_data"),
        (["put", "--request-key", ""], TEA, "request_key"),
        (["list", "note", "--limit", "0"], "", "limit"),
        (["list", "note", "--since", "2026-02-30"], "", "since"),
        (["search", "tea", "--status", "final"], "", "status"),
        (["search", "tea", "--mode", "magic"], "", "mode"),
        (["search", "tea", "--max-usd", "-1"], "", "max_usd"),
        (["index", "--max-usd", "NaN"], "", "max_usd"),
    ],
)
def test_a_wrong_input_is_named_in_one_line(
    say: Say, *, argv: list[str], stdin: Json | str, reason: str
) -> None:
    answer = say(*argv, stdin=stdin)
    assert (answer.code, answer.out, answer.error.count("\n")) == (1, "", 1)
    assert reason in answer.error


def test_a_missing_setting_is_named_and_a_free_verb_needs_no_key(
    say: Say, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.setenv("TURBOPUFFER_API_KEY", " ")
    assert say("put", "--request-key", "tea", stdin=TEA).code == 0
    assert say("index").error == (
        "Error: index_unconfigured: set TURBOPUFFER_API_KEY, GEMINI_API_KEY. "
        + "`search --mode local` needs none of them\n"
    )
    assert say("search", "tea", "--mode", "keyword").error == (
        "Error: index_unconfigured: set TURBOPUFFER_API_KEY. "
        + "`search --mode local` needs none of them\n"
    )
    monkeypatch.delenv("LAZAR_LIBRARY_DATA_DIR")
    assert say("list", "note").error == "Error: set LAZAR_LIBRARY_DATA_DIR\n"


@pytest.mark.parametrize(
    ("malformed", "refused"),
    [
        ("GEMINI_API_KEY", {"search": True, "index": True, "keyword": False}),
        ("TURBOPUFFER_API_KEY", {"search": True, "index": True, "keyword": True}),
    ],
)
def test_a_malformed_key_stops_only_the_commands_that_send_it(
    say: Say, monkeypatch: pytest.MonkeyPatch, *, malformed: str, refused: dict[str, bool]
) -> None:
    _ = say("put", "--request-key", "tea", stdin=TEA).json_body
    _ = say("index").json_body
    monkeypatch.setenv(malformed, "secret\nkey")
    assert _keys(say("list", "note").json_body) == ["idea:mint-tea"]
    assert say("get", "note", "idea:mint-tea").code == 0
    assert say("put", "--request-key", "tea", stdin=TEA).code == 0
    commands = {
        "search": ("search", "mint tea"),
        "index": ("index",),
        "keyword": ("search", "mint tea", "--mode", "keyword"),
    }
    for name, argv in commands.items():
        answer = say(*argv)
        if refused[name]:
            assert answer.error == (
                f"Error: {malformed} holds a space, a line break or another character no key can "
                + "have\n"
            )
        else:
            assert len(TypeAdapter(list[Json]).validate_python(answer.json_body["hits"])) == 1


def test_a_workspace_is_named_on_each_verb_and_a_note_moves(command: Command, say: Say) -> None:
    """The workspaces plan: every verb takes a workspace, a list page can end inside a key, and
    `note move` moves a note, which the next index follows without a new embedding."""
    _ = say("put", "--request-key", "tea", stdin=TEA).json_body
    garden = TEA | {"text": "Grow mint."}
    saved = say("put", "--request-key", "garden", "--workspace", "garden", stdin=garden).json_body
    assert (saved["workspace"], saved["version"]) == ("garden", 1)
    both = say("get", "note", "idea:mint-tea")
    assert (both.code, both.error) == (
        1,
        "Error: ambiguous: The workspaces garden, shared each hold this key. Name one.\n",
    )
    read = say("get", "note", "idea:mint-tea", "--workspace", "garden").json_body
    assert read["text"] == "Grow mint."
    first = say("list", "note", "--limit", "1").json_body
    assert first["next_workspace"] == "garden"
    later = say("list", "note", "--after", "idea:mint-tea", "--after-workspace", "garden")
    assert _keys(later.json_body, "workspace") == ["shared"]
    assert _keys(say("list", "note", "--workspace", "garden").json_body, "workspace") == ["garden"]

    done = say("index", "--workspace", "garden").json_body
    assert (done["embedded"], done["pending"]) == (1, 0)
    assert list(command.held) == ["tea-notes", "tea-notes.workspace.garden"]
    _ = say("index").json_body
    found = say("search", "mint", "--mode", "keyword", "--workspace", "garden").json_body
    [hit] = TypeAdapter(list[Json]).validate_python(found["hits"])
    assert hit["workspace"] == "garden"

    roses = TEA | {"key": "idea:roses", "text": "Water roses."}
    _ = say("put", "--request-key", "roses", stdin=roses).json_body
    _ = say("index").json_body
    calls = command.gemini.calls
    moved = say("note", "move", "note", "idea:roses", "--from", "shared", "--to", "garden")
    assert moved.json_body["workspace"] == "garden"
    after = say("index").json_body
    assert (after["embedded"], after["upserted"]) == (0, 1)
    assert sorted(command.held["tea-notes.workspace.garden"].rows) == ["record:2", "record:3"]
    assert list(command.held["tea-notes.workspace.shared"].rows) == ["record:1"]
    assert command.gemini.calls == calls
    taken = say("note", "move", "note", "idea:mint-tea", "--from", "shared", "--to", "garden")
    assert taken.error == (
        "Error: taken: The workspace garden already holds a record with this key.\n"
    )
