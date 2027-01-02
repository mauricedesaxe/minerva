"""The `minerva` command. Results are JSON on stdout; a failure is one line on stderr.

A host gives its own command the same verbs with `main(library=its_library)`.
"""

import json
import sys
from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal, override
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from returns.result import Failure, Result, Success

from minerva import store
from minerva.answering import answer, problems
from minerva.backup_input import BackupInput
from minerva.cli_arguments import parser
from minerva.environment import (
    IngestSettings,
    Settings,
    read_backup_settings,
    read_ingest_settings,
    read_settings,
)
from minerva.filters import SearchFilters
from minerva.ingest_route_a import process_route_a_jobs
from minerva.ingest_route_b import SubscriptionProvider, process_subscription_jobs
from minerva.ingest_store import IngestQueue
from minerva.library import Library
from minerva.namespace import Namespaces
from minerva.providers import PROVIDERS, Providers, connect
from minerva.runs import embed_query, index_all, index_lock
from minerva.saving import delete_record, put_record
from minerva.search import MAX_HITS, SearchMode
from minerva.serving import command as serving
from minerva.serving.callers import CallerName
from minerva.serving.options import ServeOptions
from minerva.serving.server_file import beside
from minerva.serving.spending import DailyBudget
from minerva.store_moves import move
from minerva.store_records import (
    InWorkspaces,
    ListPosition,
    RecordInput,
    get,
    list_records,
    next_fields,
)
from minerva.workspaces import Workspace

if TYPE_CHECKING:
    from minerva.backup import Dependencies as BackupDependencies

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
    workspace: Workspace | None = None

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


class Delete(Verb):
    collection: str
    key: str
    request_key: str = Field(min_length=1, max_length=200)
    expected_version: int | None = Field(default=None, ge=1)
    workspace: Workspace | None = None

    @override
    def run(self, host: Host) -> Result[object, str]:
        with host.library.session(host.settings.data_dir) as session:
            deleted = delete_record(
                session,
                self.collection,
                key=self.key,
                collections=host.library.collections,
                request_key=self.request_key,
                expected_version=self.expected_version,
                workspace=self.workspace,
            )
        if isinstance(deleted, Failure):
            return Failure(f"{deleted.failure().code}: {deleted.failure().message}")
        return Success(deleted.unwrap())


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
        from minerva.backup_cli import run_backup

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
        from minerva import backup

        wired = _backup(host, needs_store=True)
        if isinstance(wired, Failure):
            return wired
        refused: list[str] = []
        _ = backup.run(replace(wired.unwrap(), log=refused.append))
        return Failure(_one_line(refused))


class Export(Verb):
    to_d1_sql: Path
    gzip: bool = False
    replace: bool = False

    @override
    def run(self, host: Host) -> Result[object, str]:
        from minerva.portable import export_sql

        source = host.settings.data_dir / host.library.db_file
        return export_sql(
            source,
            self.to_d1_sql,
            compress=self.gzip or self.to_d1_sql.suffix == ".gz",
            replace=self.replace,
        ).map(asdict)


class Import(Verb):
    from_sql: Path
    target: Path | None = None
    replace: bool = False

    @override
    def run(self, host: Host) -> Result[object, str]:
        from minerva.portable import import_sql

        live_store = host.settings.data_dir / host.library.db_file
        target = self.target or live_store
        if self.replace and target.resolve() == live_store.resolve() and live_store.exists():
            return Failure(
                f"refusing --replace on the live store at {live_store}. Stop any running server "
                + "and import to a separate --target path, or move the existing store aside first."
            )
        return import_sql(self.from_sql, target, replace=self.replace).map(asdict)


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


class IngestStatus(Verb):
    workspace: Workspace | None = None

    @override
    def run(self, host: Host) -> Result[object, str]:
        server_file = beside(host.settings.data_dir, host.library.db_file)
        summary = IngestQueue(server_file).status(workspace=self.workspace)
        budget = DailyBudget(server_file, Decimal("1.00"))
        return Success({**summary, "spent_today_usd": f"{budget.spent():f}"})


class IngestProcess(Verb):
    subscription: SubscriptionProvider | None = None
    route: Literal["a", "b"] | None = None
    workspace: Workspace | None = None
    limit: int = Field(default=20, ge=1, le=200)
    max_usd_per_day: Decimal = Field(default=Decimal("1.00"), ge=0, le=10_000)
    model: str | None = None
    api_url: str | None = None

    @override
    def run(self, host: Host) -> Result[object, str]:
        server_file = beside(host.settings.data_dir, host.library.db_file)
        if self.subscription is not None:
            if self.route == "a":
                return Failure("pass either --subscription (Route B) or --route a, not both")
            return Success(
                process_subscription_jobs(
                    host.library,
                    host.settings.data_dir,
                    server_file=server_file,
                    provider=self.subscription,
                    workspace=self.workspace,
                    limit=self.limit,
                )
            )
        if self.route != "a":
            return Failure("pass --subscription codex|gemini|claude (Route B) or --route a")
        parsed = read_ingest_settings()
        if isinstance(parsed, Failure):
            return parsed
        settings = parsed.unwrap()
        if self.model is not None or self.api_url is not None:
            merged = settings.model_dump(by_alias=True, exclude_none=True)
            if self.model is not None:
                merged["MINERVA_INGEST_MODEL"] = self.model
            if self.api_url is not None:
                merged["MINERVA_INGEST_API_URL"] = self.api_url
            try:
                settings = IngestSettings.model_validate(merged)
            except ValidationError as error:
                return Failure(f"invalid ingest options: {problems(error)}")
        budget = DailyBudget(server_file, self.max_usd_per_day)
        return Success(
            process_route_a_jobs(
                host.library,
                host.settings.data_dir,
                server_file=server_file,
                budget=budget,
                settings=settings,
                workspace=self.workspace,
                limit=self.limit,
            )
        )


def _backup(host: Host, *, needs_store: bool) -> _Wired:
    from minerva.backup_cli import command_dependencies

    store_file = host.settings.data_dir / host.library.db_file
    if needs_store and not store_file.is_file():
        return Failure(
            f"no store at {store_file}. Save a record first, or correct MINERVA_DATA_DIR"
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
    "delete": Delete,
    "list": List,
    "search": Search,
    "index": Index,
    "backup": Backup,
    "backup run": BackupRun,
    "export": Export,
    "import": Import,
    "serve": Serve,
    "access add": AccessAdd,
    "access list": AccessList,
    "access remove": AccessRemove,
    "note move": NoteMove,
    "ingest status": IngestStatus,
    "ingest process": IngestProcess,
}


def main(
    argv: list[str] | None = None,
    *,
    library: Library | None = None,
    providers: Providers = PROVIDERS,
) -> int:
    given = vars(parser().parse_args(argv))
    verb = VERBS[given.pop("command")]
    try:
        asked = verb.model_validate(given)
    except ValidationError as error:
        return _refuse(problems(error))
    settings = read_settings(allow_default_data_dir=isinstance(asked, Serve) and asked.init)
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


if __name__ == "__main__":
    raise SystemExit(main())
