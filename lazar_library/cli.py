"""The `lazar-library` command. Results are JSON on stdout; a failure is one line on stderr.

A host gives its own command the same verbs with `main(library=its_library)`.
"""

import argparse
import json
import sys
from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, ClassVar, override
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from returns.result import Failure, Result, Success

from lazar_library import store
from lazar_library.answering import answer, problems
from lazar_library.backup_input import BackupInput
from lazar_library.environment import Settings, read_backup_settings, read_settings
from lazar_library.filters import SearchFilters
from lazar_library.library import Library
from lazar_library.namespace import Namespaces
from lazar_library.providers import PROVIDERS, Providers, connect
from lazar_library.runs import embed_query, index_all, index_lock
from lazar_library.saving import put_record
from lazar_library.search import MAX_HITS, SearchMode
from lazar_library.serving import command as serving
from lazar_library.serving.callers import CallerName
from lazar_library.serving.options import ServeOptions
from lazar_library.store_moves import move
from lazar_library.store_records import (
    InWorkspaces,
    ListPosition,
    RecordInput,
    get,
    list_records,
    next_fields,
)
from lazar_library.workspaces import SHARED, Workspace

if TYPE_CHECKING:
    from lazar_library.backup import Dependencies as BackupDependencies

type _Wired = Result[BackupDependencies, str]
"""Lazy, so that only a backup command imports the S3 client."""


@dataclass(frozen=True)
class Host:
    library: Library
    settings: Settings
    providers: Providers


class Verb(BaseModel):
    """One verb's arguments, as the command line gave them."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)

    def run(self, host: Host) -> Result[object, str]:
        raise NotImplementedError


class Put(Verb):
    request_key: str = Field(min_length=1, max_length=200)
    expected_version: int | None = Field(default=None, ge=0)
    workspace: Workspace = SHARED

    @override
    def run(self, host: Host) -> Result[object, str]:
        try:
            value = RecordInput.model_validate_json(sys.stdin.buffer.read())
        except ValidationError as error:
            return Failure(f"the record on stdin is invalid: {problems(error)}")
        with host.library.session(host.settings.data_dir) as session:
            saved = put_record(
                session,
                value,
                collections=host.library.collections,
                request_key=self.request_key,
                expected_version=self.expected_version,
                workspace=self.workspace,
            )
        if isinstance(saved, Failure):
            return Failure(f"{saved.failure().code}: {saved.failure().message}")
        return Success(saved.unwrap())


class Get(Verb):
    collection: str
    key: str
    version: int | None = Field(default=None, ge=1)
    workspace: Workspace | None = None

    @override
    def run(self, host: Host) -> Result[object, str]:
        with host.library.session(host.settings.data_dir) as session:
            found = get(
                session,
                self.collection,
                key=self.key,
                version=self.version,
                workspace=self.workspace,
            )
        if isinstance(found, InWorkspaces):
            return Failure(f"{found.failure.code}: {found.failure.message}")
        return Failure("missing: The record does not exist.") if found is None else Success(found)


class NoteMove(Verb):
    collection: str
    key: str
    source: Workspace
    target: Workspace
    request_key: str = Field(
        default_factory=lambda: f"move-{uuid4()}", min_length=1, max_length=200
    )

    @override
    def run(self, host: Host) -> Result[object, str]:
        with host.library.session(host.settings.data_dir) as session:
            moved = move(
                session,
                self.collection,
                key=self.key,
                source=self.source,
                target=self.target,
                request_key=self.request_key,
            )
        if isinstance(moved, Failure):
            return Failure(f"{moved.failure().code}: {moved.failure().message}")
        return Success(moved.unwrap())


class List(Verb):
    collection: str
    tag: tuple[str, ...] = ()
    after: str | None = None
    after_workspace: Workspace | None = None
    since: date | None = None
    until: date | None = None
    descending: bool = False
    limit: int = Field(default=50, ge=1, le=200)
    workspace: Workspace | None = None

    @override
    def run(self, host: Host) -> Result[object, str]:
        with host.library.session(host.settings.data_dir) as session:
            records, following = list_records(
                session,
                self.collection,
                after=None
                if self.after is None
                else ListPosition(self.after, self.after_workspace),
                tags=self.tag,
                limit=self.limit,
                since=self.since,
                until=self.until,
                descending=self.descending,
                workspace=self.workspace,
            )
        return Success({"records": records, **next_fields(following)})


class Search(SearchFilters, Verb):
    model_config: ClassVar[ConfigDict] = ConfigDict(strict=False)

    query: str = Field(min_length=1, max_length=1000)
    mode: SearchMode = SearchMode.SEMANTIC
    top_k: int = Field(default=10, ge=1, le=MAX_HITS)
    max_usd: Decimal = Field(default=Decimal("0.01"), gt=0)

    @override
    def run(self, host: Host) -> Result[object, str]:
        index: Namespaces | None = None
        vector: list[float] | None = None
        if self.mode is not SearchMode.LOCAL:
            connected = connect(
                host.providers,
                host.settings,
                namespace=host.library.namespace,
                embeds=self.mode is SearchMode.SEMANTIC,
            )
            if isinstance(connected, Failure):
                return connected
            target = connected.unwrap()
            index = target.namespaces
            if self.mode is SearchMode.SEMANTIC:
                embedded = embed_query(target, self.query, max_usd=self.max_usd)
                if isinstance(embedded, Failure):
                    return Failure(str(embedded.failure()))
                vector = embedded.unwrap().values
        return answer(
            host.library,
            host.settings.data_dir,
            index=index,
            vector=vector,
            text=self.query,
            top_k=self.top_k,
            filters=self,
        ).alt(str)


class Index(Verb):
    max_usd: Decimal = Field(default=Decimal("0.10"), gt=0)
    rebuild: bool = False
    workspaces: tuple[Workspace, ...] | None = Field(default=None, min_length=1)

    @override
    def run(self, host: Host) -> Result[object, str]:
        connected = connect(
            host.providers, host.settings, namespace=host.library.namespace, embeds=True
        )
        if isinstance(connected, Failure):
            return connected
        data_dir = host.settings.data_dir
        with (
            host.library.session(data_dir) as session,
            index_lock(data_dir, host.library.db_file) as held,
        ):
            if not held:
                return Failure("another index run holds the store's index lock")
            run = index_all(
                session,
                connected.unwrap(),
                library=host.library,
                max_usd=self.max_usd,
                rebuild=self.rebuild,
                workspaces=self.workspaces,
            )
        if run.stopped is not None:
            return Failure(
                f"{run.stopped} {run.upserted} records were indexed for about ${run.cost:f} first, "
                + f"and {run.pending} wait."
            )
        return Success(
            {
                "embedded": run.embedded,
                "upserted": run.upserted,
                "deleted": run.deleted,
                "pending": run.pending,
                "cost_usd": f"{run.cost:f}",
                "git": {name: asdict(project) for name, project in run.git.items()},
            }
        )


class Backup(BackupInput, Verb):
    model_config: ClassVar[ConfigDict] = ConfigDict(strict=False)

    @override
    def run(self, host: Host) -> Result[object, str]:
        from lazar_library.backup_cli import run_backup

        wired = _backup(host, needs_store=self.operation == "install")
        if isinstance(wired, Failure):
            return wired
        said = run_backup(wired.unwrap(), self)
        if said.code != 0:
            return Failure(_one_line([said.output, *said.errors]))
        return Success({"output": said.output, "notes": said.errors})


class BackupRun(Verb):
    @override
    def run(self, host: Host) -> Result[object, str]:
        from lazar_library import backup

        wired = _backup(host, needs_store=True)
        if isinstance(wired, Failure):
            return wired
        refused: list[str] = []
        _ = backup.run(replace(wired.unwrap(), log=refused.append))
        return Failure(_one_line(refused))


class Serve(ServeOptions, Verb):
    @override
    def run(self, host: Host) -> Result[object, str]:
        return serving.serve(host.library, host.settings, providers=host.providers, options=self)


class AccessAdd(Verb):
    name: CallerName
    agent: bool = False
    new_token: bool = False

    @override
    def run(self, host: Host) -> Result[object, str]:
        return serving.add(
            host.library, host.settings, name=self.name, agent=self.agent, new_token=self.new_token
        )


class AccessList(Verb):
    @override
    def run(self, host: Host) -> Result[object, str]:
        return serving.list_callers(host.library, host.settings)


class AccessRemove(Verb):
    name: CallerName

    @override
    def run(self, host: Host) -> Result[object, str]:
        return serving.remove(host.library, host.settings, name=self.name)


def _backup(host: Host, *, needs_store: bool) -> _Wired:
    from lazar_library.backup_cli import command_dependencies

    store_file = host.settings.data_dir / host.library.db_file
    if needs_store and not store_file.is_file():
        return Failure(
            f"no store at {store_file}. Save a record first, or correct LAZAR_LIBRARY_DATA_DIR"
        )
    return read_backup_settings().map(
        lambda given: command_dependencies(host.library, host.settings.data_dir, settings=given)
    )


def _one_line(said: list[str]) -> str:
    """`_refuse` adds its own prefix."""
    return " ".join(line.removeprefix("Error: ") for line in said if line)


VERBS: dict[str, type[Verb]] = {
    "put": Put,
    "get": Get,
    "list": List,
    "search": Search,
    "index": Index,
    "backup": Backup,
    "backup run": BackupRun,
    "serve": Serve,
    "access add": AccessAdd,
    "access list": AccessList,
    "access remove": AccessRemove,
    "note move": NoteMove,
}


def main(
    argv: list[str] | None = None,
    *,
    library: Library | None = None,
    providers: Providers = PROVIDERS,
) -> int:
    given = vars(_parser().parse_args(argv))
    verb = VERBS[given.pop("command")]
    try:
        asked = verb.model_validate(given)
    except ValidationError as error:
        return _refuse(problems(error))
    settings = read_settings()
    if isinstance(settings, Failure):
        return _refuse(settings.failure())
    host = Host(library or Library(), settings.unwrap(), providers)
    return store.run(lambda: _answer(asked.run(host)))


def _answer(result: Result[object, str]) -> int:
    if isinstance(result, Failure):
        return _refuse(result.failure())
    if result.unwrap() is None:
        return 0
    _ = sys.stdout.write(f"{json.dumps(result.unwrap(), ensure_ascii=False, indent=2)}\n")
    return 0


def _refuse(message: str) -> int:
    _ = sys.stderr.write(f"Error: {' '.join(message.split())}\n")
    return 1


def _parser() -> argparse.ArgumentParser:
    """Names the flags only. A flag that was not given stays out, so each verb's model holds the
    defaults and the checks."""
    parser = argparse.ArgumentParser(
        prog="lazar-library",
        description="Keep versioned records and search them by word or by meaning.",
    )
    verbs = parser.add_subparsers(dest="command", required=True)

    def verb(name: str, about: str) -> argparse.ArgumentParser:
        return verbs.add_parser(name, help=about, argument_default=argparse.SUPPRESS)

    put = verb("put", "save the JSON record on stdin")
    _ = put.add_argument(
        "--request-key", required=True, help="a repeat with the same key and record changes nothing"
    )
    _ = put.add_argument("--expected-version", help="the version this replaces; 0 for a new record")
    _ = put.add_argument("--workspace", help="where it lives; shared by default")

    read = verb("get", "read one record")
    _ = read.add_argument("collection")
    _ = read.add_argument("key")
    _ = read.add_argument("--version", help="an earlier version")
    _ = read.add_argument("--workspace", help="by default whichever one holds the key")

    listing = verb("list", "page through a collection by key")
    _ = listing.add_argument("collection")
    _ = listing.add_argument("--tag", action="append", help="repeat it to need every tag")
    _ = listing.add_argument("--after", help="the `next` key of the page before")
    _ = listing.add_argument("--after-workspace", help="the `next_workspace` of the page before")
    _ = listing.add_argument("--limit")
    _ = listing.add_argument("--descending", action="store_true")
    _ = listing.add_argument("--workspace", help="only this one; every workspace by default")
    _add_days(listing)

    find = verb("search", "find records and Git files")
    _ = find.add_argument("query")
    _ = find.add_argument(
        "--mode", help="semantic (the default, paid), keyword, or local, which needs no account"
    )
    _ = find.add_argument("--top-k")
    _ = find.add_argument("--max-usd", help="refuse a query that would cost more")
    for name in ("collection", "project", "kind", "status", "tag", "author"):
        _ = find.add_argument(f"--{name}")
    _add_workspaces(find, "search only these; every one by default")
    _add_days(find)

    index = verb("index", "send what changed to the search index")
    _ = index.add_argument("--max-usd", help="stop before the run would cost more")
    _ = index.add_argument(
        "--rebuild", action="store_true", help="send every record again, as after a restore"
    )
    _add_workspaces(index, "only their records, and the Git projects declared for them")
    _add_backup(verbs.add_parser("backup", help="copy the store to S3 storage, and restore it"))
    _add_serve(verb("serve", "share the store over MCP with other computers, people and agents"))
    _add_access(verbs.add_parser("access", help="say who may call the server"))
    _add_note(verbs.add_parser("note", help="move a record to another workspace"))
    return parser


def _add_workspaces(parser: argparse.ArgumentParser, about: str) -> None:
    _ = parser.add_argument(
        "--workspace", dest="workspaces", action="append", help=f"repeat it for more; {about}"
    )


def _add_note(parser: argparse.ArgumentParser) -> None:
    operations = parser.add_subparsers(metavar="operation", required=True)
    moving = operations.add_parser(
        "move",
        help="move a record and its versions to another workspace",
        argument_default=argparse.SUPPRESS,
    )
    moving.set_defaults(command="note move")
    _ = moving.add_argument("collection")
    _ = moving.add_argument("key")
    _ = moving.add_argument("--from", dest="source", required=True, help="the workspace it is in")
    _ = moving.add_argument("--to", dest="target", required=True, help="the workspace it goes to")
    _ = moving.add_argument(
        "--request-key", help="a repeat with the same key changes nothing; one is made by default"
    )


def _add_serve(parser: argparse.ArgumentParser) -> None:
    _ = parser.add_argument("--host", help="the address to listen on; 127.0.0.1 by default")
    _ = parser.add_argument("--port", help="8000 by default")
    _ = parser.add_argument(
        "--stdio", action="store_true", help="talk to the one program that started it"
    )
    _ = parser.add_argument(
        "--max-usd-per-day", help="the most it may pay Gemini in a day (UTC); 1.00 by default"
    )
    _ = parser.add_argument(
        "--fetch-minutes", help="how often it fetches the Git clones; 5 by default, 0 for never"
    )


def _add_access(parser: argparse.ArgumentParser) -> None:
    operations = parser.add_subparsers(metavar="operation", required=True)

    def operation(name: str, about: str) -> argparse.ArgumentParser:
        added = operations.add_parser(name, help=about, argument_default=argparse.SUPPRESS)
        added.set_defaults(command=f"access {name}")
        return added

    adding = operation("add", "give a person or an agent a token, shown once")
    _ = adding.add_argument("name", help="lowercase, such as ada or ada.laptop")
    _ = adding.add_argument("--agent", action="store_true", help="it is an agent, not a person")
    _ = adding.add_argument(
        "--new-token", action="store_true", help="replace the token of the same person or agent"
    )
    _ = operation("list", "show everyone who was given a token")
    removing = operation("remove", "refuse someone from their next call on, for good")
    _ = removing.add_argument("name")


def _add_backup(parser: argparse.ArgumentParser) -> None:
    operations = parser.add_subparsers(metavar="operation", required=True)

    def operation(name: str, about: str) -> argparse.ArgumentParser:
        added = operations.add_parser(name, help=about, argument_default=argparse.SUPPRESS)
        added.set_defaults(operation=name)
        return added

    running = operations.add_parser("run", help="replicate in the foreground until stopped")
    running.set_defaults(command="backup run")
    _ = operation("status", "report the last upload; exit 1 when it is late")
    _ = operation("install", "keep replicating in the background, on macOS only")
    _ = operation("uninstall", "stop the background job and delete the storage key it used")
    restoring = operation("restore", "rebuild the store, or another file, from its backup")
    _ = restoring.add_argument("--target", help="the file to write; the store itself by default")
    _ = restoring.add_argument("--at", help="a moment to go back to, as 2026-01-31T09:00:00Z")
    _ = restoring.add_argument("--path", help="an earlier replica path in the bucket")
    _ = restoring.add_argument("--key", help="a gzip copy of a store in the bucket")
    _ = restoring.add_argument("--file", help="a gzip copy of a store on this computer")
    _ = restoring.add_argument(
        "--replace", action="store_true", help="move what stands at the target aside"
    )


def _add_days(parser: argparse.ArgumentParser) -> None:
    _ = parser.add_argument("--since", help="from this day on, as 2026-01-31")
    _ = parser.add_argument("--until", help="up to the day before this one")


if __name__ == "__main__":
    raise SystemExit(main())
