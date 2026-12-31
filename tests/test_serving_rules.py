"""The rules the plan for a shared library sets, each run on the real code in every case up to a
bound: who may call, that a removal lasts, who a save is recorded under, whose request a request
key names, and what a day may cost."""

import base64
import gzip
import hashlib
import shutil
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count, product
from pathlib import Path
from typing import override

import pytest
import requests
from fastmcp.exceptions import ToolError
from pydantic import JsonValue
from returns.result import Failure, Success
from starlette.testclient import TestClient

from lazar_library.backup_cli import Answer, command_dependencies, run_backup
from lazar_library.backup_input import BackupInput
from lazar_library.environment import BackupSettings, Settings
from lazar_library.gemini import GeminiClient
from lazar_library.library import Library
from lazar_library.saving import put_record
from lazar_library.search import SearchMode
from lazar_library.serving.background import Background, Indexing
from lazar_library.serving.callers import CallerKind, add, holder, remove
from lazar_library.serving.clones import Clones
from lazar_library.serving.server import create_server
from lazar_library.serving.server_file import beside
from lazar_library.serving.spending import DailyBudget
from lazar_library.serving.tools import Tools
from lazar_library.store import DB_FILE, copy_committed
from lazar_library.store_records import RecordInput, get, versions
from lazar_library.vectors import SearchIndex
from lazar_library.workspaces import SHARED
from tests.fakes import FakeGemini, FakeResponse
from tests.library_namespace import MemoryService
from tests.served import TEA, Caller, Json, serving, token_for

CALLS: dict[str, Json] = {
    "save": TEA | {"key": "idea:stolen", "request_key": "stolen"},
    "read": {"collection": "note", "key": "idea:mint-tea"},
    "list": {"collection": "note"},
    "search": {"query": "mint tea"},
    "versions": {"collection": "note", "key": "idea:mint-tea"},
    "index_status": {},
}
"""One call of every tool that would work with a token."""


def _keys(data_dir: Path) -> list[str]:
    found = Library()
    with found.session(data_dir) as session:
        return [
            key
            for key in ("idea:mint-tea", "idea:stolen")
            if get(session, "note", key=key) is not None
        ]


def _bad_headers(data_dir: Path) -> dict[str, dict[str, str]]:
    """Every way to call without a token that counts now. `ada` has one that does."""
    good = token_for(data_dir, "ada")
    replaced = token_for(data_dir, "ben")
    _ = token_for(data_dir, "ben", new_token=True)
    removed = token_for(data_dir, "cy")
    _ = remove(beside(data_dir, DB_FILE), "cy").unwrap()
    swapped = good[:-1] + ("A" if good[-1] != "A" else "B")
    basic = base64.b64encode(f"ada:{good}".encode()).decode()
    digest = hashlib.sha256(good.encode()).hexdigest()
    bearers = {
        "an empty token": "",
        "a made-up token": "lzl_made-up",
        "one character off": swapped,
        "one character short": good[:-1],
        "one character more": f"{good}x",
        "another case": good.swapcase(),
        "the hash in the file": digest,
        "the caller's name": "ada",
        "a replaced token": replaced,
        "a removed token": removed,
        "two tokens in one": f"{good},{removed}",
    }
    return {
        "no header": {},
        "the token as a password": {"Authorization": f"Basic {basic}"},
        "the token without its scheme": {"Authorization": good},
        "the token in a cookie": {"Cookie": f"token={good}; access_token={good}"},
        "the token in another header": {"X-Api-Key": good, "Mcp-Session-Id": good},
        **{name: {"Authorization": f"Bearer {token}"} for name, token in bearers.items()},
    }


REQUESTS: list[tuple[str, Json]] = [
    ("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}}),
    ("tools/list", {}),
    ("ping", {}),
]
REQUESTS.extend(("tools/call", {"name": name, "arguments": given}) for name, given in CALLS.items())


def _refused_everywhere(caller: Caller, headers: dict[str, str], *, path: str = "/mcp") -> None:
    for method, params in REQUESTS:
        status, text = caller.post(method, params, headers=headers, path=path)
        assert status == 401, (method, params)
        assert "dinner" not in text


def test_no_call_without_a_valid_token_reads_or_writes(tmp_path: Path) -> None:
    """Every request a client can make, with every bad credential."""
    with serving(tmp_path) as caller:
        bad = _bad_headers(tmp_path)
        good = token_for(tmp_path, "dee")
        assert not caller.call(good, "save", arguments=TEA | {"request_key": "first"}).failed
        for headers in bad.values():
            _refused_everywhere(caller, headers)
        _refused_everywhere(caller, {}, path=f"/mcp?token={good}&access_token={good}")
        assert _keys(tmp_path) == ["idea:mint-tea"]

        listed = caller.post("tools/list", {}, headers={"Authorization": f"Bearer {good}"})
        assert listed[0] == 200
        assert all(f'"name":"{name}"' in listed[1] for name in CALLS)
        assert listed[1].count('"inputSchema"') == len(CALLS)
        for name, given in CALLS.items():
            assert not caller.call(good, name, arguments=given).failed
        assert _keys(tmp_path) == ["idea:mint-tea", "idea:stolen"]


def _damaged(file: Path) -> None:
    _ = file.write_bytes(b"not a database at all" * 1000)


def _emptied(file: Path) -> None:
    _ = file.write_bytes(b"")


@pytest.mark.parametrize("spoil", [Path.unlink, _damaged, _emptied])
def test_a_server_file_that_cannot_be_read_lets_nobody_in(
    tmp_path: Path, spoil: Callable[[Path], None]
) -> None:
    with serving(tmp_path) as caller:
        token = token_for(tmp_path, "ada")
        assert not caller.call(token, "list", arguments=CALLS["list"]).failed
        spoil(beside(tmp_path, DB_FILE).path)
        _refused_everywhere(caller, {"Authorization": f"Bearer {token}"})
    assert _keys(tmp_path) == []


def test_every_tool_refuses_a_request_that_got_past_the_token_check(tmp_path: Path) -> None:
    server = create_server(Library(), Settings.model_validate({"LAZAR_LIBRARY_DATA_DIR": tmp_path}))
    server.auth = None
    unguarded = server.http_app(stateless_http=True, json_response=True)
    with TestClient(unguarded, base_url="http://127.0.0.1:8000") as http:
        caller = Caller(http)
        for name, given in CALLS.items():
            assert (
                caller.call("", name, arguments=given).error
                == "unauthorized: This server needs a token."
            )
    with Library().session(tmp_path):
        pass
    assert _keys(tmp_path) == []


class _People:
    """One name's token as the rule says it should be, beside the real files."""

    def __init__(self, data_dir: Path, *, issued: tuple[str, ...], valid: str | None) -> None:
        self.data_dir: Path = data_dir
        self.issued: tuple[str, ...] = issued
        self.valid: str | None = valid


STEPS = ("add", "new token", "remove", "back up", "restore", "lose the server's file")
DEPTH = 4


def _backup_of(data_dir: Path) -> Path:
    return data_dir / "backup.sqlite3.gz"


def _restore(data_dir: Path, *, now: datetime) -> Answer:
    """The command's own restore, told the time. It names the store it moves aside by the second and
    refuses a name that is taken, and two steps here can share a second of the real clock."""
    settings = BackupSettings.model_validate({"XDG_STATE_HOME": data_dir.parent / "state"})
    deps = command_dependencies(Library(), data_dir, settings=settings)
    return run_backup(
        replace(deps, replication=replace(deps.replication, now=lambda: now)),
        BackupInput(operation="restore", file=_backup_of(data_dir), replace=True),
    )


def _step(before: _People, step: str, *, into: Path, now: datetime) -> _People | None:
    """The next state in a folder of its own, or None where the step has nothing to act on."""
    if step == "restore" and not _backup_of(before.data_dir).exists():
        return None
    _ = shutil.copytree(before.data_dir, into)
    file = beside(into, DB_FILE)
    issued, valid = before.issued, before.valid
    match step:
        case "add" | "new token":
            made = add(
                file,
                "ada",
                kind=CallerKind.PERSON,
                saved_before=False,
                new_token=step == "new token",
            )
            if isinstance(made, Success):
                issued, valid = (*issued, made.unwrap()), made.unwrap()
        case "remove":
            valid = None if isinstance(remove(file, "ada"), Success) else valid
        case "back up":
            copy = into / "copy.sqlite3"
            copy_committed(into / DB_FILE, copy)
            _ = _backup_of(into).write_bytes(gzip.compress(copy.read_bytes(), 1))
            copy.unlink()
        case "restore":
            assert _restore(into, now=now).code == 0
        case _:
            file.path.unlink(missing_ok=True)
            valid = None
    return _People(into, issued=issued, valid=valid)


def test_a_removed_token_stays_refused_in_every_order_of_changes_and_restores(
    tmp_path: Path,
) -> None:
    """After each step only the newest token of someone who was not removed since counts."""
    start = tmp_path / "start"
    start.mkdir()
    with Library().session(start):
        pass
    began = datetime(2026, 10, 21, 8, tzinfo=UTC)
    numbers = count()
    reached = 0
    level = [_People(start, issued=(), valid=None)]
    for _ in range(DEPTH):
        following: list[_People] = []
        for before, step in product(level, STEPS):
            number = next(numbers)
            into = tmp_path / str(number)
            after = _step(before, step, into=into, now=began + timedelta(seconds=number))
            if after is None:
                continue
            reached += 1
            for token in after.issued:
                expected = "ada" if token == after.valid else None
                assert holder(beside(after.data_dir, DB_FILE), token) == expected, step
            following.append(after)
        for done in level:
            shutil.rmtree(done.data_dir)
        level = following
    # Every order of up to four steps, less those that restore before any backup was made.
    assert reached == 5 + 26 + 140 + 776


CLAIMS: dict[str, tuple[Json, dict[str, str]]] = {
    "nothing": ({}, {}),
    "the author": ({"author": "eve"}, {}),
    "a tag": ({"tags": ["saved_by:eve", "caller:eve"]}, {}),
    "the title and text": ({"title": "Saved by eve", "text": "saved_by: eve"}, {}),
    "the request key": ({"request_key": "eve"}, {}),
    "the link": ({"url": "https://eve@teahouse.example"}, {}),
    "a header": ({}, {"X-User": "eve", "X-Forwarded-User": "eve", "Tailscale-User-Login": "eve"}),
    "an argument saved_by": ({"saved_by": "eve"}, {}),
    "an argument caller": ({"caller": "eve"}, {}),
    "the data": ({"data": {"kind": "idea", "saved_by": "eve"}}, {}),
}
REFUSED = {"an argument saved_by", "an argument caller", "the data"}


def test_a_save_is_recorded_under_its_caller_whoever_it_claims_to_be(tmp_path: Path) -> None:
    """Each caller, each claim, on a new note and on an edit of somebody else's."""
    with serving(tmp_path) as caller:
        tokens = {name: token_for(tmp_path, name) for name in ("ada", "ben", "eve")}
        for number, (name, claim, first) in enumerate(
            product(("ada", "ben"), CLAIMS, (None, "ada", "ben", "eve"))
        ):
            key = f"idea:{number}"
            note: Json = TEA | {"key": key}
            if first is not None:
                made = caller.call(
                    tokens[first], "save", arguments=note | {"request_key": f"first {number}"}
                )
                assert made.body["saved_by"] == first
            words, headers = CLAIMS[claim]
            unique: Json = {"request_key": f"claim {number}"}
            if claim == "the request key":
                unique = {"request_key": f"eve {number}"}
            saved = caller.call(tokens[name], "save", arguments=note | words | unique, **headers)
            assert saved.failed == (claim in REFUSED), claim
            with Library().session(tmp_path) as session:
                numbers, _ = versions(session, "note", key=key, workspace=SHARED)
                makers: list[JsonValue] = []
                for one in reversed(numbers):
                    kept = get(session, "note", key=key, version=one, workspace=SHARED)
                    assert kept is not None
                    makers.append(kept["saved_by"])
            assert makers == [
                *([] if first is None else [first]),
                *([] if claim in REFUSED else [name]),
            ]


PAID_CALLS = tuple(product(("search", "index"), ("paid", "refused", "lost", "crash")))
QUERY = "mint tea " * 111
NOTE_TOKENS = 1300
DAY_TOKENS = 2500
INDEXING_TOKENS = 2250
"""A day fits two searches, or one and an index run, where nine tenths is all that indexing gets."""


class _Crash(Exception):
    pass


class _CountedGemini(FakeGemini):
    """Bills a token for each byte, the most a text can be, and answers as it is told to."""

    def __init__(self) -> None:
        super().__init__()
        self.count: Callable[[str], int] = lambda text: len(text.encode())
        self.outcome: str = "paid"
        self.billed: int = 0
        self.tries: int = 0

    @override
    def __call__(
        self, url: str, *, headers: dict[str, str], json: dict[str, object], timeout: int
    ) -> FakeResponse:
        if url.endswith(":countTokens"):
            return super().__call__(url, headers=headers, json=json, timeout=timeout)
        self.tries += 1
        if self.tries == 1:
            raise requests.ConnectTimeout("Gemini was not reached")
        if self.tries == 2 or self.outcome == "refused":
            return FakeResponse({"error": {"message": "busy"}}, 503)
        before = len(self.embedded)
        answered = super().__call__(url, headers=headers, json=json, timeout=timeout)
        self.billed += sum(len(text.encode()) for text in self.embedded[before:])
        if self.outcome == "lost":
            raise requests.ReadTimeout("no answer")
        if self.outcome == "crash":
            raise _Crash
        return answered


def _save_note(data_dir: Path, number: int) -> None:
    library = Library()
    note = RecordInput(
        collection="note",
        key=f"idea:{number}",
        title="Tea",
        text=f"{number} ".ljust(NOTE_TOKENS - len("Tea\n\n"), "x"),
        data={"kind": "idea"},
    )
    with library.session(data_dir) as session:
        _ = put_record(
            session, note, collections=library.collections, request_key=str(number)
        ).unwrap()


def _tokens(usd: Decimal) -> Decimal:
    return usd * 1_000_000 / Decimal("0.15")


@pytest.mark.parametrize("first", PAID_CALLS, ids="-".join)
def test_no_order_of_searches_index_runs_and_crashes_passes_the_daily_limit(
    tmp_path: Path, first: tuple[str, str]
) -> None:
    """Every order of up to three calls of the real search and the real index run. Each first fails
    to reach Gemini, then is told to wait, and then is answered, refused for good, billed without
    an answer, or cut off by a crash."""
    today = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
    limit = Decimal(DAY_TOKENS) * Decimal("0.15") / 1_000_000
    library = Library()
    start = tmp_path / "start"
    start.mkdir()
    with library.session(start):
        pass
    # Each step is checked, so the orders of three hold every shorter one.
    orders = tuple(product((first,), PAID_CALLS, PAID_CALLS))
    for number, order in enumerate(orders):
        data_dir = tmp_path / str(number)
        _ = shutil.copytree(start, data_dir)
        file = beside(data_dir, DB_FILE)
        budget = DailyBudget(file, limit, lambda: today)
        gemini, clones, rows = _CountedGemini(), Clones(library.git, file), MemoryService()
        target = SearchIndex(
            rows.index, GeminiClient("gemini-key", post=gemini, sleep=lambda _: None)
        )
        background = Background(
            library, data_dir, clones=clones, indexing=Indexing(target, budget), fetch_seconds=0
        )
        tools = Tools(library, data_dir, clones, budget, rows.index, target, background)
        waiting = 0
        for step, (call, outcome) in enumerate(order):
            gemini.outcome, gemini.tries = outcome, 0
            before = gemini.billed
            if call == "index":
                _save_note(data_dir, step)
                waiting += 1
            wanted = len(QUERY) if call == "search" else waiting * NOTE_TOKENS
            allowed = before + wanted <= (DAY_TOKENS if call == "search" else INDEXING_TOKENS)
            try:
                if call == "search":
                    _ = tools.search(query=QUERY, mode=SearchMode.SEMANTIC)
                else:
                    background.work()
                answered = call == "index" or (allowed and outcome == "paid")
                assert answered, order
            except ToolError as error:
                assert str(error).startswith("daily_limit: ") == (not allowed), order
            except _Crash:
                assert allowed, order
                assert outcome == "crash", order
            assert (gemini.tries > 0) == allowed, order
            billed = wanted if allowed and outcome != "refused" else 0
            assert gemini.billed == before + billed <= DAY_TOKENS, order
            assert _tokens(budget.spent()) == gemini.billed, order
            if call == "index" and allowed and outcome == "paid":
                waiting = 0
        tomorrow = DailyBudget(file, limit, lambda: today + timedelta(minutes=1))
        assert tomorrow.spent() == 0
        shutil.rmtree(data_dir)
    assert len(orders) == 64


def test_a_request_key_never_returns_another_persons_result(tmp_path: Path) -> None:
    """Every order of up to three saves by two people with two keys and two notes."""
    saves = tuple(product(("ada", "ben"), ("key 1", "key 2"), ("mint", "sage")))
    orders = [order for length in (1, 2, 3) for order in product(saves, repeat=length)]
    library = Library()
    with library.session(tmp_path) as session:
        for number, order in enumerate(orders):
            answered: dict[tuple[str, str], tuple[str, dict[str, JsonValue]]] = {}
            made = dict.fromkeys(("mint", "sage"), 0)
            for name, request_key, tea in order:
                saved = put_record(
                    session,
                    RecordInput(
                        collection="note",
                        key=f"idea:{tea}-{number}",
                        title=tea,
                        text="",
                        data={"kind": "idea"},
                    ),
                    collections=library.collections,
                    request_key=f"{request_key} of {number}",
                    caller=name,
                )
                earlier = answered.get((name, request_key))
                if earlier is not None and earlier[0] != tea:
                    assert isinstance(saved, Failure)
                    assert saved.failure().code == "request_conflict"
                    continue
                if earlier is not None:
                    assert saved.unwrap() == earlier[1]
                    continue
                made[tea] += 1
                body = saved.unwrap()
                assert (body["saved_by"], body["title"], body["version"]) == (name, tea, made[tea])
                answered[name, request_key] = (tea, body)
    assert len(orders) == 8 + 64 + 512
