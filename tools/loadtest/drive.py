"""The callers: invented people who search, read and save over the server's MCP endpoint, as an
agent does, each with a token of their own."""

import asyncio
import json
import math
import random
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import ClassVar

import httpx
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from lazar_library.workspaces import SHARED
from tools.loadtest.inside import SEARCHED, SEED, Saved, note, seeded_key

NORMAL_SECONDS = 10.0
"""A person at a normal pace starts one call every ten seconds."""
CALL_SECONDS = 60.0
"""A call not answered by then has failed, as `deadline`."""
AFTER_FAILURE_SECONDS = 0.5
"""A person waits this long after a failed call, as an agent does before it tries again, so that a
server that is down is not called in a tight loop."""
MIX = {"search": 60, "read": 30, "save": 10}


class _Text(BaseModel):
    text: str = ""


class Result(BaseModel):
    """A tool's answer, as MCP wraps it."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    failed: bool = Field(default=False, alias="isError")
    content: list[_Text] = []
    body: dict[str, JsonValue] = Field(default_factory=dict, alias="structuredContent")

    @property
    def code(self) -> str:
        """The error's code, the word before its colon, such as `store_unavailable`."""
        text = self.content[0].text if self.content else ""
        return text.partition(":")[0].strip() or "tool_error"


class _Reply(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    result: Result


class Found(BaseModel):
    """A search's answer: how it searched, and what it found."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    mode: str
    hits: list[dict[str, JsonValue]]


class _Record(BaseModel):
    """A read's answer, and a save's receipt: the note, at the version it now has."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    key: str
    version: int


class Pace(StrEnum):
    NORMAL = "normal"
    NONSTOP = "nonstop"


CUT = (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)
"""Errors where the connection broke with no answer, as when the server dies under the request. A
refused connection never reached the server, and an error it sent back is an answer."""


@dataclass(frozen=True)
class Call:
    kind: str
    began: float
    """Seconds from the start of the run, on the callers' clock."""
    seconds: float
    failure: str | None
    save: Saved | None = None
    """For a save, what it asked for; its version is the one the server answered with, or 1 when it
    did not answer, since every save makes a new note."""
    cut: bool = False
    """The connection broke with no answer: one of `CUT`, never an answer that names one."""

    @property
    def ended(self) -> float:
        return self.began + self.seconds


@dataclass
class Drive:
    url: str
    tokens: Sequence[str]
    notes: int
    pace: Pace
    seconds: float
    mode: str = "local"
    label: str = "run"
    every: float = NORMAL_SECONDS
    deadline: float = CALL_SECONDS
    mix: Mapping[str, int] = field(default_factory=lambda: MIX)
    """Each kind of call's weight. The durability tests save only, so a kill finds saves open."""
    transport: httpx.AsyncBaseTransport | None = None
    """None for the network; a test gives its own."""
    calls: list[Call] = field(default_factory=list[Call])
    skipped: int = 0
    """Normal-pace turns a person missed because their last call had not ended in time."""
    began: float = 0.0
    began_wall: float = 0.0
    """When the run began, on the callers' wall clock, to line up the server's samples."""
    in_flight: Counter[str] = field(default_factory=Counter[str])
    """Calls sent and not yet answered, by kind."""
    attempted: list[str] = field(default_factory=list[str])
    """Keys of every save sent, recorded before it goes: a save the server kept whose answer
    never came, as when the run is stopped, is the run's too."""
    save_sent: asyncio.Event = field(default_factory=asyncio.Event)
    """Set whenever a save is sent, so the kill waits until callers' saves are under way."""

    def now(self) -> float:
        return time.monotonic() - self.began

    def confirmed(self) -> list[Call]:
        """Saves the server answered as done."""
        return [call for call in self.calls if call.kind == "save" and call.failure is None]

    async def run(self, during: Callable[["Drive"], Awaitable[None]] | None = None) -> None:
        """Every caller until the time is up, and `during` beside them, such as a kill."""
        limits = httpx.Limits(max_connections=len(self.tokens) + 10, max_keepalive_connections=None)
        async with httpx.AsyncClient(
            base_url=self.url, limits=limits, timeout=self.deadline, transport=self.transport
        ) as http:
            self.began = time.monotonic()
            self.began_wall = time.time()
            callers = [
                self._caller(http, index=index, token=token)
                for index, token in enumerate(self.tokens)
            ]
            extra = [] if during is None else [during(self)]
            _ = await asyncio.gather(*callers, *extra)

    async def _caller(self, http: httpx.AsyncClient, *, index: int, token: str) -> None:
        chosen = random.Random(SEED + index)  # noqa: S311  # Which call comes next, not a secret.
        turn = chosen.uniform(0, self.every) if self.pace is Pace.NORMAL else 0.0
        saves = 0
        while (at := self.now()) < self.seconds:
            if at < turn:
                await asyncio.sleep(turn - at)
                continue
            kind = chosen.choices(list(self.mix), weights=list(self.mix.values()))[0]
            arguments: dict[str, object]
            if kind == "save":
                saves += 1
                made = note(
                    chosen.randrange(10**9),
                    key=f"idea:loadtest-{self.label}-{index:04d}-{saves:05d}",
                )
                arguments = {**made.arguments(), "request_key": f"{self.label}-{index}-{saves}"}
            elif kind == "read":
                arguments = {
                    "collection": "note",
                    "key": seeded_key(chosen.randrange(self.notes)),
                    "workspace": SHARED,
                }
            else:
                searched = " ".join(chosen.sample(SEARCHED, chosen.randint(1, 3)))
                arguments = {"query": searched, "mode": self.mode}
            if await self._call(http, token=token, kind=kind, arguments=arguments):
                await asyncio.sleep(AFTER_FAILURE_SECONDS)
            if self.pace is Pace.NORMAL:
                turn += self.every
                # A person whose call ran past their next turn does not make up for it with a
                # burst: the turns they missed are counted, and they wait for the next one.
                missed = max(0, math.ceil((self.now() - turn) / self.every))
                self.skipped += missed
                turn += missed * self.every

    async def _call(
        self, http: httpx.AsyncClient, *, token: str, kind: str, arguments: dict[str, object]
    ) -> str | None:
        """Makes the call and records it. Returns its failure, if any."""
        began = self.now()
        self.in_flight[kind] += 1
        if kind == "save":
            self.attempted.append(str(arguments["key"]))
            self.save_sent.set()
        try:
            failure, version, cut = await asyncio.wait_for(
                _answer(http, token=token, kind=kind, arguments=arguments), self.deadline
            )
        except TimeoutError:
            failure, version, cut = "deadline", None, False
        self.in_flight[kind] -= 1
        save = (
            None
            if kind != "save"
            else Saved(
                key=str(arguments["key"]), version=version or 1, title=str(arguments["title"])
            )
        )
        self.calls.append(Call(kind, began, self.now() - began, failure, save, cut=cut))
        return failure


async def _answer(
    http: httpx.AsyncClient, *, token: str, kind: str, arguments: dict[str, object]
) -> tuple[str | None, int | None, bool]:
    """The call's failure, if any, for a save the version it made, and whether its connection was
    cut. An answer that is not the one the tool promises is a failure too, as `bad_answer`."""
    try:
        answer = await http.post("/mcp", json=_body(kind, arguments), headers=_headers(token))
    except httpx.HTTPError as error:
        return type(error).__name__, None, isinstance(error, CUT)
    if answer.status_code != httpx.codes.OK:
        return f"http_{answer.status_code}", None, False
    try:
        result = _Reply.model_validate_json(answer.content).result
        if result.failed:
            return result.code, None, False
        if kind == "search":
            found = Found.model_validate(result.body)
            # A search in another mode than asked, such as by word when meaning was asked for,
            # would time the wrong thing.
            return (None if found.mode == arguments["mode"] else "bad_answer"), None, False
        record = _Record.model_validate(result.body)
    except ValidationError:
        return "bad_answer", None, False
    if record.key != arguments["key"]:
        return "bad_answer", None, False
    return None, record.version if kind == "save" else None, False


def _body(tool: str, arguments: dict[str, object]) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }


def _headers(token: str) -> dict[str, str]:
    return {"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}"}


def call_once(
    url: str, token: str, *, tool: str, arguments: dict[str, object], seconds: float = 1800.0
) -> Result:
    """One call, waited for as long as it takes, such as the first search that builds the index."""
    answer = httpx.post(
        f"{url}/mcp", json=_body(tool, arguments), headers=_headers(token), timeout=seconds
    )
    _ = answer.raise_for_status()
    return _Reply.model_validate_json(answer.content).result


async def started(
    command: Sequence[str],
    *,
    into: list[dict[str, object]],
    within: float,
    each: Callable[[dict[str, object]], None] | None = None,
) -> asyncio.Task[int]:
    """Starts reading a program's lines, as `lines` does, and returns once its first line is in,
    it ended, or `within` seconds passed, with the reading still going on."""
    first = asyncio.Event()

    def seen(line: dict[str, object]) -> None:
        first.set()
        if each is not None:
            each(line)

    reading = asyncio.create_task(lines(command, into=into, each=seen))
    waiting = asyncio.create_task(first.wait())
    _ = await asyncio.wait({reading, waiting}, timeout=within, return_when=asyncio.FIRST_COMPLETED)
    _ = waiting.cancel()
    return reading


async def lines(
    command: Sequence[str],
    *,
    into: list[dict[str, object]],
    each: Callable[[dict[str, object]], None] | None = None,
) -> int:
    """A program's JSON lines, read as they come, until it ends, each also handed to `each` as it
    comes. Returns its exit code."""
    program = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    if program.stdout is None:
        raise RuntimeError("the program's output was not piped")
    async for line in program.stdout:
        if line.strip():
            # When the callers got it, on their clock, which the load's window is measured on.
            read: dict[str, object] = {**json.loads(line), "received": time.time()}
            into.append(read)
            if each is not None:
                each(read)
    return await program.wait()
