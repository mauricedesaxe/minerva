"""The shared library's plan: one store served over MCP, by HTTP and by stdio, that starts closed,
takes saves in turn, indexes by itself inside a daily limit, and changes nothing for a store that
is used on one computer alone."""

import asyncio
import base64
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from ipaddress import IPv4Address
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from pydantic import BaseModel, JsonValue, TypeAdapter

from lazar_library.cli import main
from lazar_library.collections import Collection
from lazar_library.library import Library
from lazar_library.saving import put_record
from lazar_library.serving.options import ServeOptions
from lazar_library.serving.save_queue import SaveQueue
from lazar_library.serving.server_file import beside
from lazar_library.store import DB_FILE
from lazar_library.store_records import RecordInput, get, versions
from lazar_library.workspaces import SHARED
from tests.served import TEA, Json, serving, token_for

COMMAND = Path(sys.executable).with_name("lazar-library")
_ROWS = TypeAdapter(list[dict[str, JsonValue]])


class Recipe(BaseModel):
    minutes: int


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("LAZAR_LIBRARY_DATA_DIR", str(tmp_path))
    for name in ("LAZAR_LIBRARY_NAMESPACE", "GEMINI_API_KEY", "TURBOPUFFER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def test_the_tools_save_read_list_search_and_page_versions(tmp_path: Path) -> None:
    with serving(tmp_path) as caller:
        token = token_for(tmp_path, "ada")

        def call(tool: str, **given: object) -> dict[str, object]:
            return dict(caller.call(token, tool, arguments=json.loads(json.dumps(given))).body)

        note = TEA | {"tags": ["menu"], "occurred_at": "2026-05-01T12:00:00Z", "author": "Ada"}
        saved = call("save", **note, request_key="first", expected_version=0)
        assert (saved["version"], saved["saved_by"], "text" in saved) == (1, "ada", False)
        assert saved["tags"] == ["kind:idea", "menu"]
        assert call("save", **note, request_key="first", expected_version=0) == saved
        _ = call("save", **(note | {"text": "Offer it all day."}), request_key="second")
        late = caller.call(
            token, "save", arguments=TEA | {"request_key": "third", "expected_version": 1}
        ).error
        assert late == "version_conflict: The record version has changed."

        of: Json = {"collection": "note", "key": "idea:mint-tea"}
        assert call("read", **of)["text"] == "Offer it all day."
        assert call("read", **of, version=1)["text"] == TEA["text"]
        assert call("versions", **of, limit=1) == {"versions": [2], "next": 2}
        assert call("versions", **of, before=2) == {"versions": [1], "next": None}
        listed = call("list", collection="note", tags=["menu"], since="2026-05-01")
        whole = call("read", **of)
        assert listed["records"] == [{name: whole[name] for name in whole if name != "text"}]
        assert call("list", collection="note", until="2026-05-01")["records"] == []
        found = call("search", query="all day", author="ada")
        assert found["mode"] == "local"
        assert isinstance(found["hits"], list)
        assert len(found["hits"]) == 1
        assert caller.call(token, "read", arguments=of | {"key": "idea:none"}).error.startswith(
            "missing:"
        )
        assert caller.call(token, "versions", arguments=of | {"key": "idea:none"}).error.startswith(
            "missing:"
        )
        assert caller.call(
            token, "save", arguments=TEA | {"request_key": "x", "data": {}}
        ).error.startswith("invalid_data:")


def test_the_tools_take_a_workspace_and_each_hit_names_its_own(tmp_path: Path) -> None:
    """The workspaces plan: save, read, versions, list and search take a workspace over MCP."""
    with serving(tmp_path) as caller:
        token = token_for(tmp_path, "ada")

        def call(tool: str, **given: object) -> Json:
            return dict(caller.call(token, tool, arguments=json.loads(json.dumps(given))).body)

        _ = call("save", **TEA, request_key="shared")
        garden = TEA | {"text": "Grow mint by the wall.", "workspace": "garden"}
        assert call("save", **garden, request_key="garden")["workspace"] == "garden"
        of: Json = {"collection": "note", "key": "idea:mint-tea"}
        assert caller.call(token, "read", arguments=of).error == (
            "ambiguous: The workspaces garden, shared each hold this key. Name one."
        )
        assert call("read", **of, workspace="garden")["text"] == "Grow mint by the wall."
        assert call("versions", **of, workspace="garden") == {"versions": [1], "next": None}

        def named(rows: object) -> list[str]:
            return sorted(str(row["workspace"]) for row in _ROWS.validate_python(rows))

        assert named(call("list", collection="note", workspace="garden")["records"]) == ["garden"]
        assert named(call("search", query="mint", workspaces=["garden"])["hits"]) == ["garden"]
        assert named(call("search", query="mint")["hits"]) == ["garden", "shared"]
        refused = caller.call(
            token, "save", arguments=TEA | {"request_key": "x", "workspace": "Tea-Room"}
        )
        assert refused.failed


def test_saves_from_many_callers_and_a_local_command_all_land_under_their_own_names(
    data_dir: Path,
) -> None:
    """The plan's own trial of many writers lost saves to `database is locked`."""
    people, each = 16, 6
    library = Library()
    with serving(data_dir) as caller:
        tokens = {f"p{number}": token_for(data_dir, f"p{number}") for number in range(people)}
        start = threading.Barrier(people + 1)

        def saves(name: str) -> None:
            _ = start.wait()
            for number in range(each):
                note = TEA | {"title": name, "request_key": f"{number}"}
                assert not caller.call(tokens[name], "save", arguments=note).failed

        def commands() -> None:
            _ = start.wait()
            for number in range(each):
                note = json.dumps(TEA | {"title": "local"})
                done = subprocess.run(  # noqa: S603  # This package's own command.
                    [COMMAND, "put", "--request-key", f"{number}"],
                    input=note,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                assert done.returncode == 0, done.stderr

        with ThreadPoolExecutor(people + 1) as pool:
            running = [pool.submit(saves, name) for name in tokens] + [pool.submit(commands)]
            for one in running:
                one.result()

    with library.session(data_dir) as session:
        made: dict[object, int] = {}
        before: int | None = None
        while True:
            numbers, before = versions(
                session, "note", key="idea:mint-tea", before=before, workspace=SHARED
            )
            for number in numbers:
                kept = get(session, "note", key="idea:mint-tea", version=number, workspace=SHARED)
                assert kept is not None
                assert kept["saved_by"] == kept["title"]
                made[kept["saved_by"]] = made.get(kept["saved_by"], 0) + 1
            if before is None:
                break
    assert made == dict.fromkeys((*tokens, "local"), each)


def test_a_busy_server_lets_a_local_save_in(tmp_path: Path) -> None:
    """The plan lets the command save beside the server. On a slow disk, where each save holds the
    write lock for long, the command gave up with `database is locked`."""
    library = Library()
    with library.session(tmp_path):
        pass
    queue = SaveQueue()
    ended = threading.Event()
    with closing(
        sqlite3.connect(tmp_path / DB_FILE, autocommit=True, check_same_thread=False)
    ) as server:

        def slow_save() -> None:
            _ = server.execute("BEGIN IMMEDIATE")
            time.sleep(0.3)
            _ = server.execute("COMMIT")

        async def keep_saving() -> None:
            while not ended.is_set():
                _ = await asyncio.gather(*(queue.run(slow_save) for _ in range(3)))

        def local_save() -> int:
            try:
                with library.session(tmp_path) as session:
                    saved = put_record(
                        session,
                        RecordInput.model_validate(TEA),
                        collections=library.collections,
                        request_key="local",
                    )
                return len(saved.unwrap())
            finally:
                ended.set()

        with ThreadPoolExecutor(1) as pool:
            serving_others = pool.submit(asyncio.run, keep_saving())
            assert local_save() > 0
            serving_others.result()


class _Turns:
    """Counts the saves inside the store's own checks at one moment. Each waits a little for a
    second one to join it."""

    def __init__(self) -> None:
        self.inside: int = 0
        self.most: int = 0
        self.joined: threading.Event = threading.Event()
        self.lock: threading.Lock = threading.Lock()

    def __call__(self, tags: object, data: object) -> None:
        del tags, data
        with self.lock:
            self.inside += 1
            self.most = max(self.most, self.inside)
            if self.inside > 1:
                self.joined.set()
        _ = self.joined.wait(0.1)
        with self.lock:
            self.inside -= 1


def test_saves_take_turns_inside_the_server(data_dir: Path) -> None:
    turns = _Turns()
    recipe = Collection("recipe", r"^[a-z0-9-]+$", "Something to cook", Recipe, refuse_tags=turns)
    with serving(data_dir, library=Library(extra=(recipe,))) as caller:
        token = token_for(data_dir, "ada")

        def save(number: int) -> bool:
            note = TEA | {"collection": "recipe", "key": f"tea-{number}"}
            data: Json = {"minutes": 5}
            return caller.call(
                token, "save", arguments={**note, "data": data, "request_key": f"{number}"}
            ).failed

        with ThreadPoolExecutor(6) as pool:
            assert not any(pool.map(save, range(6)))
    assert turns.most == 1


def test_a_store_that_does_not_open_is_named_and_the_reason_stays_in_the_log(
    data_dir: Path,
) -> None:
    with serving(data_dir) as caller:
        token = token_for(data_dir, "ada")
        assert not caller.call(token, "save", arguments=TEA | {"request_key": "first"}).failed
        _ = (data_dir / DB_FILE).write_bytes(b"not a database at all" * 1000)
        calls: dict[str, Json] = {
            "list": {"collection": "note"},
            "save": TEA | {"request_key": "second"},
        }
        for tool, given in calls.items():
            said = caller.call(token, tool, arguments=given).error
            assert said.startswith("store_unavailable: ")
            assert "not a database" not in said


def test_health_says_whether_the_store_opens_and_nothing_else(tmp_path: Path) -> None:
    with serving(tmp_path) as caller:
        token = token_for(tmp_path, "ada")
        closed = caller.http.get("/health")
        assert (closed.status_code, closed.json()) == (503, {"status": "unavailable"})
        assert not (tmp_path / DB_FILE).exists()
        assert not caller.call(token, "save", arguments=TEA | {"request_key": "first"}).failed
        opened = caller.http.get("/health")
        assert (opened.status_code, opened.json()) == (200, {"status": "ok"})
        _ = (tmp_path / DB_FILE).write_bytes(b"not a database at all" * 1000)
        assert caller.http.get("/health").json() == {"status": "unavailable"}


def test_a_host_is_told_the_name_site_and_icons_to_show(tmp_path: Path) -> None:
    with serving(tmp_path) as caller:
        status, text = caller.post(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "host", "version": "1"},
            },
            headers={"Authorization": f"Bearer {token_for(tmp_path, 'ada')}"},
        )
        assert status == 200, text
        info = json.loads(text)["result"]["serverInfo"]
        assert info["name"] == "Minerva"
        assert info["websiteUrl"] == "https://github.com/mauricedesaxe/minerva"
        assert info["description"] == (
            "Versioned notes and records that several people and agents share."
        )
        shown = {
            icon["mimeType"]: base64.b64decode(icon["src"].split(",", 1)[1], validate=True)
            for icon in info["icons"]
        }
        assert shown["image/png"].startswith(b"\x89PNG\r\n\x1a\n")
        assert shown["image/svg+xml"].startswith(b"<svg ")
        assert all(
            icon["src"].startswith(f"data:{icon['mimeType']};base64,") for icon in info["icons"]
        )
        assert sum(len(icon["src"]) for icon in info["icons"]) < 32 * 1024


def test_access_shows_a_token_once_and_never_gives_a_name_to_someone_else(
    data_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def say(*argv: str) -> tuple[int, str, str]:
        code = main(["access", *argv])
        out, error = capsys.readouterr()
        return code, out, error

    token = json.loads(say("add", "ada")[1])["token"]
    agent = json.loads(say("add", "ada.laptop", "--agent")[1])["token"]
    listed = say("list")[1]
    assert [(one["name"], one["kind"]) for one in json.loads(listed)["callers"]] == [
        ("ada", "person"),
        ("ada.laptop", "agent"),
    ]
    held = b"".join(path.read_bytes() for path in data_dir.iterdir())
    assert not any(secret in listed or secret.encode() in held for secret in (token, agent))
    assert beside(data_dir, DB_FILE).path.stat().st_mode & 0o777 == 0o600

    assert "--new-token" in say("add", "ada")[2]
    assert json.loads(say("add", "ada", "--new-token")[1])["token"] != token
    assert say("remove", "ada")[0] == 0
    assert say("remove", "ada")[2] == "Error: nobody named ada has a token\n"
    for again in ([], ["--new-token"]):
        assert "never used again" in say("add", "ada", *again)[2]
    for name in ("local", "Ada", "ada example", "", "-", "a" * 61):
        assert say("add", "--", name)[0] == 1

    with serving(data_dir) as caller:
        assert not caller.call(agent, "save", arguments=TEA | {"request_key": "first"}).failed
    beside(data_dir, DB_FILE).path.unlink()
    assert "has saved notes here before" in say("add", "ada.laptop")[2]
    assert say("add", "ada.laptop", "--new-token")[0] == 0


@pytest.mark.parametrize(
    ("host", "only_here"),
    [
        ("127.0.0.1", True),
        ("127.8.8.8", True),
        ("::1", True),
        ("localhost", True),
        (str(IPv4Address(0)), False),
        ("::", False),
        ("100.64.0.7", False),
        ("localhost.example.com", False),
    ],
)
def test_only_a_loopback_address_counts_as_this_computer(host: str, *, only_here: bool) -> None:
    assert ServeOptions(host=host).only_this_computer == only_here


def test_another_address_stays_closed_until_someone_who_may_call_exists(
    data_dir: Path, *, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    listened: list[str] = []

    def listen(_app: object, *, host: str, **_: object) -> None:
        listened.append(host)

    monkeypatch.setattr("uvicorn.run", listen)
    refused = "nobody has a token yet, so 192.0.2.7 stays closed"
    assert main(["serve", "--host", "192.0.2.7"]) == 1
    assert refused in capsys.readouterr().err
    _ = main(["access", "add", "ada"])
    _ = main(["access", "remove", "ada"])
    assert main(["serve", "--host", "192.0.2.7"]) == 1
    assert refused in capsys.readouterr().err
    assert main(["serve"]) == 0
    assert "every call is refused" in capsys.readouterr().err
    _ = main(["access", "add", "ben"])
    assert main(["serve", "--host", "192.0.2.7"]) == 0
    assert listened == ["127.0.0.1", "192.0.2.7"]


_WITHOUT_THE_EXTRA = """
import sys

class Absent:
    def find_spec(self, name, path=None, target=None):
        if name.partition(".")[0] in ("fastmcp", "mcp", "starlette", "uvicorn"):
            raise ModuleNotFoundError(name)

sys.meta_path.insert(0, Absent())
import importlib.util
found = importlib.util.find_spec
importlib.util.find_spec = lambda name, package=None: None if name == "fastmcp" else found(name)
from lazar_library.cli import main
raise SystemExit(main(sys.argv[1:]))
"""


def test_without_the_extra_serve_names_it_and_the_other_commands_work(data_dir: Path) -> None:
    def say(*argv: str) -> tuple[int, str]:
        done = subprocess.run(  # noqa: S603  # This package's own command.
            [sys.executable, "-c", _WITHOUT_THE_EXTRA, *argv],
            input=json.dumps(TEA),
            cwd=Path(__file__).parents[1],
            capture_output=True,
            text=True,
            check=False,
        )
        return done.returncode, done.stderr

    named = "Error: serve needs the `serve` extra: install `minerva[serve]`\n"
    assert say("serve") == (1, named)
    assert say("put", "--request-key", "first") == (0, "")
    assert say("search", "mint teas", "--mode", "local") == (0, "")
    callers = data_dir / "library.server.sqlite3"
    assert not callers.exists()
    assert say("access", "add", "ada") == (0, "")
    assert callers.exists()


def _free_port() -> int:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        return int(taken.getsockname()[1])


def test_the_command_serves_http_until_it_is_stopped_and_logs_no_token(data_dir: Path) -> None:
    port = _free_port()
    token = token_for(data_dir, "ada")
    with subprocess.Popen(  # noqa: S603  # This package's own command.
        [COMMAND, "serve", "--port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as server:
        try:
            address = f"http://127.0.0.1:{port}"
            for _ in range(600):
                try:
                    if httpx.get(f"{address}/health").status_code == 200:
                        break
                except httpx.TransportError:
                    time.sleep(0.05)

            async def tour() -> object:
                async with Client(f"{address}/mcp", auth=token) as client:
                    saved = await client.call_tool("save", TEA | {"request_key": "first"})
                    return (saved.structured_content or {})["saved_by"]

            assert asyncio.run(tour()) == "ada"
        finally:
            server.send_signal(signal.SIGTERM)
            said, _ = server.communicate(timeout=30)
    assert "Uvicorn running on" in said
    assert token not in said


def test_over_stdio_the_program_that_started_it_saves_as_this_computer(data_dir: Path) -> None:
    async def tour() -> object:
        transport = StdioTransport(str(COMMAND), ["serve", "--stdio"], env=dict(os.environ))
        async with Client(transport) as client:
            saved = await client.call_tool("save", TEA | {"request_key": "first"})
            return (saved.structured_content or {})["saved_by"]

    assert asyncio.run(tour()) == "local"
    silent = subprocess.run(  # noqa: S603  # This package's own command.
        [COMMAND, "serve", "--stdio"], stdin=subprocess.DEVNULL, capture_output=True, check=True
    )
    assert silent.stdout == b""
    with Library().session(data_dir) as session:
        assert get(session, "note", key="idea:mint-tea") is not None
