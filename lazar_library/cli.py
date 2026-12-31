"""The `lazar-library` command. Results are JSON on stdout; a failure is one line on stderr.

A host gives its own command the same verbs with `main(library=its_library)`.
"""

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, ClassVar, Protocol, override

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from returns.result import Failure, Result, Success
from sqlalchemy.orm import Session
from turbopuffer import Turbopuffer

from lazar_library import store
from lazar_library.backup_input import BackupInput
from lazar_library.environment import Settings, read_backup_settings, read_settings, usable_key
from lazar_library.filters import SearchFilters
from lazar_library.gemini import GeminiClient
from lazar_library.library import Library
from lazar_library.local_search import search_local
from lazar_library.namespace import NamespaceService
from lazar_library.runs import embed_query, index_all, index_lock
from lazar_library.saving import put_record
from lazar_library.search import Answer, GitHit, RecordHit, SearchMode, Waiting, search
from lazar_library.store_records import RecordInput, RecordRef, get, list_records, resolve
from lazar_library.vectors import SearchIndex

if TYPE_CHECKING:
    from lazar_library.backup import Dependencies as BackupDependencies

type _Wired = Result[BackupDependencies, str]
"""Lazy, so that only a backup command imports the S3 client."""

_UNMATCHED_NAMED = 20


@dataclass(frozen=True)
class Providers:
    """How the command reaches the two services, injectable so a test opens no connection."""

    gemini: Callable[[str], GeminiClient]
    turbopuffer: "TurbopufferClient"


class TurbopufferClient(Protocol):
    def __call__(self, *, api_key: str, region: str) -> NamespaceService: ...


PROVIDERS = Providers(gemini=GeminiClient, turbopuffer=Turbopuffer)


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

    @override
    def run(self, host: Host) -> Result[object, str]:
        try:
            value = RecordInput.model_validate_json(sys.stdin.buffer.read())
        except ValidationError as error:
            return Failure(f"the record on stdin is invalid: {_problems(error)}")
        with host.library.session(host.settings.data_dir) as session:
            saved = put_record(
                session,
                value,
                collections=host.library.collections,
                request_key=self.request_key,
                expected_version=self.expected_version,
            )
        if isinstance(saved, Failure):
            return Failure(f"{saved.failure().code}: {saved.failure().message}")
        return Success(saved.unwrap())


class Get(Verb):
    collection: str
    key: str
    version: int | None = Field(default=None, ge=1)

    @override
    def run(self, host: Host) -> Result[object, str]:
        with host.library.session(host.settings.data_dir) as session:
            found = get(session, self.collection, key=self.key, version=self.version)
        return Failure("missing: The record does not exist.") if found is None else Success(found)


class List(Verb):
    collection: str
    tag: tuple[str, ...] = ()
    after: str | None = None
    since: date | None = None
    until: date | None = None
    descending: bool = False
    limit: int = Field(default=50, ge=1, le=200)

    @override
    def run(self, host: Host) -> Result[object, str]:
        with host.library.session(host.settings.data_dir) as session:
            records, after = list_records(
                session,
                self.collection,
                after=self.after,
                tags=self.tag,
                limit=self.limit,
                since=self.since,
                until=self.until,
                descending=self.descending,
            )
        return Success({"records": records, "next": after})


class Search(SearchFilters, Verb):
    model_config: ClassVar[ConfigDict] = ConfigDict(strict=False)

    query: str = Field(min_length=1, max_length=1000)
    mode: SearchMode = SearchMode.SEMANTIC
    top_k: int = Field(default=10, ge=1, le=50)
    max_usd: Decimal = Field(default=Decimal("0.01"), gt=0)

    @override
    def run(self, host: Host) -> Result[object, str]:
        if self.mode is SearchMode.LOCAL:
            return self._run_local(host)
        connected = _target(host, embeds=self.mode is SearchMode.SEMANTIC)
        if isinstance(connected, Failure):
            return connected
        target = connected.unwrap()
        vector: list[float] | None = None
        if self.mode is SearchMode.SEMANTIC:
            embedded = embed_query(target, self.query, max_usd=self.max_usd)
            if isinstance(embedded, Failure):
                return Failure(str(embedded.failure()))
            vector = embedded.unwrap().values
        with host.library.session(host.settings.data_dir) as session:
            found = search(
                session,
                target.namespace,
                catalog=host.library.catalog,
                text=self.query,
                top_k=self.top_k,
                vector=vector,
                filters=self,
            )
            if isinstance(found, Failure):
                return Failure(str(found.failure()))
            return Success(_render(session, found.unwrap()))

    def _run_local(self, host: Host) -> Result[object, str]:
        with host.library.session(host.settings.data_dir) as session:
            found = search_local(
                session,
                catalog=host.library.catalog,
                text=self.query,
                top_k=self.top_k,
                filters=self,
            )
            return found.map(lambda answer: _render(session, answer)).alt(str)


class Index(Verb):
    max_usd: Decimal = Field(default=Decimal("0.10"), gt=0)
    rebuild: bool = False

    @override
    def run(self, host: Host) -> Result[object, str]:
        connected = _target(host, embeds=True)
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
        return _refuse(_problems(error))
    settings = read_settings()
    if isinstance(settings, Failure):
        return _refuse(settings.failure())
    host = Host(library or Library(), settings.unwrap(), providers)
    return store.run(lambda: _answer(asked.run(host)))


def _answer(result: Result[object, str]) -> int:
    if isinstance(result, Failure):
        return _refuse(result.failure())
    _ = sys.stdout.write(f"{json.dumps(result.unwrap(), ensure_ascii=False, indent=2)}\n")
    return 0


def _refuse(message: str) -> int:
    _ = sys.stderr.write(f"Error: {' '.join(message.split())}\n")
    return 1


def _problems(error: ValidationError) -> str:
    """Each problem by field. Pydantic's own text would repeat the values it refused."""
    return "; ".join(
        f"{'.'.join(str(part) for part in item['loc']) or 'the input'}: {item['msg']}"
        for item in error.errors()
    )


def _target(host: Host, *, embeds: bool) -> Result[SearchIndex, str]:
    """Only a run that embeds needs Gemini's key, so no other one looks at it."""
    given, name = host.settings, host.library.namespace or host.settings.namespace
    keys = {"TURBOPUFFER_API_KEY": given.turbopuffer_api_key}
    if embeds:
        keys["GEMINI_API_KEY"] = given.gemini_api_key
    region = given.turbopuffer_region
    needed = {"LAZAR_LIBRARY_NAMESPACE": name, "TURBOPUFFER_REGION": region, **keys}
    missing = [variable for variable, value in needed.items() if value is None]
    if missing or not (name and region):
        return Failure(
            f"index_unconfigured: set {', '.join(missing)}. `search --mode local` needs none of them"
        )
    checked = {variable: usable_key(variable, value or "") for variable, value in keys.items()}
    refused = [key.failure() for key in checked.values() if isinstance(key, Failure)]
    if refused:
        return Failure("; ".join(refused))
    service = host.providers.turbopuffer(
        region=region, api_key=checked["TURBOPUFFER_API_KEY"].unwrap()
    )
    gemini = host.providers.gemini(checked["GEMINI_API_KEY"].unwrap() if embeds else "")
    return Success(SearchIndex(service.namespace(name), gemini))


def _render(session: Session, answer: Answer) -> dict[str, object]:
    return {
        "mode": str(answer.mode),
        "hits": [_hit(session, hit) for hit in answer.hits],
        "searched": {
            "library": _waiting(answer.records),
            "git": {
                name: {
                    "commit": project.commit,
                    "unavailable": project.unavailable,
                    **_waiting(project.waiting),
                }
                for name, project in answer.git.items()
            },
        },
    }


def _hit(session: Session, hit: RecordHit | GitHit) -> dict[str, object]:
    shared = {"score": hit.score, "index_state": str(hit.state)}
    if isinstance(hit, GitHit):
        pointer = hit.pointer
        return {
            "home": "git",
            "pointer": {
                "repo": pointer.repo,
                "path": pointer.path,
                "heading": pointer.heading,
                "title": pointer.title,
                "git_sha": pointer.git_sha,
            },
            **shared,
        }
    return {
        "home": "library",
        "record": resolve(session, RecordRef(id=hit.record_id, version=hit.version)),
        "section": hit.section,
        **shared,
    }


def _waiting(waiting: Waiting) -> dict[str, object]:
    return {
        "pending": waiting.total,
        "pending_unmatched": len(waiting.unmatched),
        "pending_unmatched_names": list(waiting.unmatched[:_UNMATCHED_NAMED]),
    }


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

    read = verb("get", "read one record")
    _ = read.add_argument("collection")
    _ = read.add_argument("key")
    _ = read.add_argument("--version", help="an earlier version")

    listing = verb("list", "page through a collection by key")
    _ = listing.add_argument("collection")
    _ = listing.add_argument("--tag", action="append", help="repeat it to need every tag")
    _ = listing.add_argument("--after", help="the `next` key of the page before")
    _ = listing.add_argument("--limit")
    _ = listing.add_argument("--descending", action="store_true")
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
    _add_days(find)

    index = verb("index", "send what changed to the search index")
    _ = index.add_argument("--max-usd", help="stop before the run would cost more")
    _ = index.add_argument(
        "--rebuild", action="store_true", help="send every record again, as after a restore"
    )
    _add_backup(verbs.add_parser("backup", help="copy the store to S3 storage, and restore it"))
    return parser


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
