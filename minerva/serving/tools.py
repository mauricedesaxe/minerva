"""The MCP tools. Each one opens the store for one call and answers through the library's own
functions, so the server and the command cannot drift apart."""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token, get_http_request
from pydantic import AwareDatetime, Field, JsonValue, ValidationError
from returns.result import Failure
from sqlalchemy.exc import DBAPIError

from minerva.answering import answer, problems
from minerva.captures import Provenance
from minerva.filters import SearchFilters
from minerva.git_files import open_checkout
from minerva.ingest_service import ingest_claim, ingest_save, ingest_submit
from minerva.ingest_store import DEFAULT_LEASE_SECONDS, IngestQueue, Route
from minerva.library import Library
from minerva.namespace import Namespaces
from minerva.runs import embed_query, pending_count
from minerva.saving import delete_record, put_record
from minerva.search import MAX_HITS, SearchMode, SearchProblem
from minerva.serving.background import Background
from minerva.serving.clones import Clones
from minerva.serving.save_queue import SaveQueue
from minerva.serving.spending import DailyBudget, DailyLimitReached, PaidPost
from minerva.sources import SourceDocument, SourceEnrichment
from minerva.store_errors import StoreUnavailable
from minerva.store_records import (
    LOCAL,
    InWorkspaces,
    ListPosition,
    RecordInput,
    get,
    list_records,
    next_fields,
    versions,
)
from minerva.vectors import SearchIndex
from minerva.workspaces import Workspace

_LOG = logging.getLogger(__name__)

Key = Annotated[str, Field(min_length=1, description="The record's key in its collection.")]
CollectionName = Annotated[str, Field(min_length=1, description="Such as `note`.")]
Tag = Annotated[str, Field(min_length=1, max_length=200)]
RequestKey = Annotated[
    str,
    Field(
        min_length=1,
        max_length=200,
        description="Your own name for this one write. After a lost reply, repeat the same write "
        + "with the same key, and it is never made twice.",
    ),
]
Since = Annotated[date | None, Field(description="From this day on.")]
Until = Annotated[date | None, Field(description="Up to the day before this one.")]
InWorkspace = Annotated[
    Workspace | None,
    Field(description="The workspace. By default whichever one holds the key, if only one does."),
]


@contextmanager
def _call() -> Generator[str]:
    """Who is calling, and the one place that turns a failure into words for the caller. A reason
    can name folders on the server, so it goes to the server's log."""
    try:
        yield _caller()
    except (StoreUnavailable, DBAPIError) as error:
        _LOG.exception("A call failed.")
        raise ToolError(
            "store_unavailable: The store is busy or cannot be used. Try again, a save with the "
            + "same request_key. If it keeps failing, the server's log says why."
        ) from error


def _caller() -> str:
    """The name the token was given to. Over HTTP a call without one never gets this far, and is
    refused here too. Over stdio the caller already runs on the store's own computer."""
    token = get_access_token()
    if token is not None:
        caller = token.claims.get("caller") if token.claims else None
        if isinstance(caller, str) and caller:
            return caller
        return token.original_client_id or token.client_id
    try:
        _ = get_http_request()
    except RuntimeError:
        return LOCAL
    raise ToolError("unauthorized: This server needs a token.")


@dataclass(frozen=True)
class Tools:
    library: Library
    data_dir: Path
    clones: Clones
    budget: DailyBudget
    namespace: Namespaces | None
    """The index itself, which a search by word needs no Gemini key for."""
    target: SearchIndex | None
    """The index with Gemini beside it, for search by meaning."""
    background: Background
    queue: SaveQueue = field(default_factory=SaveQueue)

    async def save(
        self,
        *,
        collection: CollectionName,
        key: Key,
        title: str,
        text: str,
        data: dict[str, JsonValue],
        request_key: RequestKey,
        expected_version: Annotated[
            int | None,
            Field(ge=0, description="The version this replaces, or 0 for a new record."),
        ] = None,
        tags: Annotated[
            list[Tag] | None, Field(description="Labels to list and search by.")
        ] = None,
        url: str | None = None,
        author: Annotated[
            str | None, Field(description="Who wrote the content, not who saves it.")
        ] = None,
        occurred_at: AwareDatetime | None = None,
        own: Annotated[bool, Field(description="The library's owner wrote the content.")] = False,
        workspace: Annotated[
            Workspace | None,
            Field(
                description="Where the record lives. `shared` by default, unless its collection "
                + "needs one named, as captures do. A key is unique inside it."
            ),
        ] = None,
    ) -> dict[str, JsonValue]:
        with _call() as caller:
            try:
                value = RecordInput(
                    collection=collection,
                    key=key,
                    title=title,
                    text=text,
                    data=data,
                    tags=tuple(tags or ()),
                    url=url,
                    author=author,
                    occurred_at=occurred_at,
                    own=own,
                )
            except ValidationError as error:
                raise ToolError(f"invalid_record: {problems(error)}") from error

            def save() -> dict[str, JsonValue]:
                return self._save(
                    value,
                    request_key=request_key,
                    expected_version=expected_version,
                    caller=caller,
                    workspace=workspace,
                )

            saved = await self.queue.run(save)
        self.background.woken.set()
        return _without_text(saved)

    def _save(
        self,
        value: RecordInput,
        *,
        request_key: str,
        expected_version: int | None,
        caller: str,
        workspace: str | None,
    ) -> dict[str, JsonValue]:
        with self.library.session(self.data_dir) as session:
            saved = put_record(
                session,
                value,
                collections=self.library.collections,
                request_key=request_key,
                expected_version=expected_version,
                caller=caller,
                workspace=workspace,
            )
        if isinstance(saved, Failure):
            raise ToolError(f"{saved.failure().code}: {saved.failure().message}")
        return saved.unwrap()

    async def delete(
        self,
        *,
        collection: CollectionName,
        key: Key,
        request_key: RequestKey,
        expected_version: Annotated[
            int | None, Field(ge=1, description="The version you read, so a newer edit is kept.")
        ] = None,
        workspace: Annotated[
            Workspace | None,
            Field(
                description="Where the record lives. `shared` by default, unless its collection "
                + "needs one named, as captures do."
            ),
        ] = None,
    ) -> dict[str, JsonValue]:
        with _call() as caller:

            def remove() -> dict[str, JsonValue]:
                with self.library.session(self.data_dir) as session:
                    deleted = delete_record(
                        session,
                        collection,
                        key=key,
                        collections=self.library.collections,
                        request_key=request_key,
                        expected_version=expected_version,
                        caller=caller,
                        workspace=workspace,
                    )
                if isinstance(deleted, Failure):
                    raise ToolError(f"{deleted.failure().code}: {deleted.failure().message}")
                return deleted.unwrap()

            tombstone = await self.queue.run(remove)
        self.background.woken.set()
        return _without_text(tombstone)

    def read(
        self,
        *,
        collection: CollectionName,
        key: Key,
        version: Annotated[
            int | None, Field(ge=1, description="An earlier version. The newest by default.")
        ] = None,
        workspace: InWorkspace = None,
    ) -> dict[str, JsonValue]:
        with _call(), self.library.session(self.data_dir) as session:
            found = get(session, collection, key=key, version=version, workspace=workspace)
        if isinstance(found, InWorkspaces):
            raise ToolError(f"{found.failure.code}: {found.failure.message}")
        if found is None:
            raise ToolError("missing: The record does not exist.")
        return found

    def list_page(
        self,
        *,
        collection: CollectionName,
        tags: Annotated[list[Tag] | None, Field(description="Only records with all.")] = None,
        since: Since = None,
        until: Until = None,
        after: Annotated[str | None, Field(description="The `next` of the page before.")] = None,
        after_workspace: Annotated[
            Workspace | None, Field(description="The `next_workspace` of the page before.")
        ] = None,
        descending: bool = False,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        workspace: Annotated[
            Workspace | None, Field(description="Only this workspace. Every one by default.")
        ] = None,
    ) -> dict[str, object]:
        with _call(), self.library.session(self.data_dir) as session:
            records, following = list_records(
                session,
                collection,
                after=None if after is None else ListPosition(after, after_workspace),
                tags=tuple(tags or ()),
                limit=limit,
                since=since,
                until=until,
                descending=descending,
                workspace=workspace,
            )
        return {"records": [_without_text(row) for row in records], **next_fields(following)}

    def versions(
        self,
        *,
        collection: CollectionName,
        key: Key,
        before: Annotated[int | None, Field(description="The `next` of the page before.")] = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        workspace: InWorkspace = None,
    ) -> dict[str, object]:
        with _call(), self.library.session(self.data_dir) as session:
            found = versions(
                session, collection, key=key, before=before, limit=limit, workspace=workspace
            )
        if isinstance(found, InWorkspaces):
            raise ToolError(f"{found.failure.code}: {found.failure.message}")
        numbers, following = found
        if not numbers and before is None:
            raise ToolError("missing: The record does not exist.")
        return {"versions": numbers, "next": following}

    def search(
        self,
        *,
        query: Annotated[str, Field(min_length=1, max_length=1000)],
        mode: Annotated[
            SearchMode | None,
            Field(
                description="semantic matches meaning and words, and keyword matches words, both "
                + "in TurboPuffer. local matches words on the server itself, in word indexes "
                + "beside the store. By default semantic where this server searches by meaning, "
                + "else local. The answer names the one that ran."
            ),
        ] = None,
        collection: Annotated[str | None, Field(min_length=1)] = None,
        project: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        tag: Tag | None = None,
        author: Annotated[str | None, Field(min_length=1)] = None,
        since: Since = None,
        until: Until = None,
        top_k: Annotated[int, Field(ge=1, le=MAX_HITS)] = 10,
        workspaces: Annotated[
            list[Workspace] | None,
            Field(min_length=1, description="Only records in these. Every workspace by default."),
        ] = None,
    ) -> dict[str, object]:
        with _call():
            try:
                filters = SearchFilters.model_validate(
                    {
                        "collection": collection,
                        "project": project,
                        "kind": kind,
                        "status": status,
                        "tag": tag,
                        "author": author,
                        "since": since,
                        "until": until,
                        "workspaces": workspaces,
                    },
                    strict=False,
                )
            except ValidationError as error:
                raise ToolError(f"invalid_search: {problems(error)}") from error
            wanted = mode or self.default_mode
            index = None if wanted is SearchMode.LOCAL else self._configured(self.namespace)
            vector = (
                self._embedded(self._configured(self.target), query)
                if wanted is SearchMode.SEMANTIC
                else None
            )
            found = answer(
                self.library,
                self.data_dir,
                index=index,
                vector=vector,
                text=query,
                top_k=top_k,
                filters=filters,
                fetched=self.clones.fetched(),
            )
        if isinstance(found, Failure):
            raise ToolError(str(found.failure()))
        return found.unwrap()

    @property
    def default_mode(self) -> SearchMode:
        return SearchMode.LOCAL if self.target is None else SearchMode.SEMANTIC

    def _configured[Found](self, found: Found | None) -> Found:
        if found is not None:
            return found
        without = (
            "has no TurboPuffer index" if self.namespace is None else "does not search by meaning"
        )
        others = "mode `local`" if self.namespace is None else "mode `keyword` or `local`"
        raise ToolError(f"{SearchProblem.INDEX_UNCONFIGURED}: This server {without}. Use {others}.")

    def _embedded(self, target: SearchIndex, query: str) -> list[float]:
        post = PaidPost(target.client.post, self.budget, up_to=self.budget.limit)
        paid = replace(target, client=replace(target.client, post=post))
        try:
            # The day's limit is the only cap, and `post` holds the request to it.
            embedded = embed_query(paid, query, max_usd=Decimal("Infinity"))
        except DailyLimitReached as error:
            raise ToolError(
                "daily_limit: Search by meaning has used up what this server may spend today "
                + "(UTC). Use mode `keyword` or `local`."
            ) from error
        if isinstance(embedded, Failure):
            raise ToolError(str(embedded.failure()))
        return embedded.unwrap().values

    def index_status(self) -> dict[str, object]:
        with _call():
            with self.library.session(self.data_dir) as session:
                waiting = None if self.namespace is None else pending_count(session, self.library)
            last_run = self.background.last_run
            return {
                "search_by_meaning": self.target is not None,
                "default_mode": str(self.default_mode),
                "records_waiting": waiting,
                "last_run": None if last_run is None else last_run.model_dump(),
                "spent_today_usd": f"{self.budget.spent():f}",
                "daily_limit_usd": f"{self.budget.limit:f}",
                "git": self._git(),
            }

    def _git(self) -> dict[str, object]:
        fetched = self.clones.fetched()
        found: dict[str, object] = {}
        for project in self.library.git.projects:
            opened = open_checkout(self.library.git, project)
            readable = not isinstance(opened, Failure)
            found[project.name] = {
                "commit": opened.unwrap().commit if readable else None,
                "unavailable": None if readable else opened.failure().reason,
                "fetched_at": fetched[project.name].at,
                "fetch_failed_at": fetched[project.name].failed_at,
            }
        return found

    async def ingest_save(
        self,
        *,
        workspace: Workspace,
        title: str,
        data: dict[str, JsonValue],
        request_key: RequestKey,
        route: Route = "b",
        enqueue: bool = True,
        expected_version: Annotated[
            int | None,
            Field(ge=0, description="The version this replaces, or 0 for a new record."),
        ] = None,
        tags: Annotated[
            list[Tag] | None, Field(description="Labels to list and search by.")
        ] = None,
        url: str | None = None,
        author: Annotated[
            str | None, Field(description="Who wrote the content, not who saves it.")
        ] = None,
        occurred_at: AwareDatetime | None = None,
        own: bool = False,
    ) -> dict[str, JsonValue]:
        with _call() as caller:
            try:
                document = SourceDocument.model_validate(data, strict=False)
            except ValidationError as error:
                raise ToolError(f"invalid_source: {problems(error)}") from error

            def save() -> dict[str, JsonValue]:
                with self.library.session(self.data_dir) as session:
                    saved = ingest_save(
                        session,
                        library=self.library,
                        queue=IngestQueue(self.budget.file),
                        workspace=workspace,
                        title=title,
                        document=document,
                        request_key=request_key,
                        route=route,
                        enqueue=enqueue,
                        expected_version=expected_version,
                        tags=tuple(tags or ()),
                        url=url,
                        author=author,
                        occurred_at=occurred_at,
                        own=own,
                        caller=caller,
                    )
                if isinstance(saved, Failure):
                    raise ToolError(f"{saved.failure().code}: {saved.failure().message}")
                return saved.unwrap()

            result = await self.queue.run(save)
        self.background.woken.set()
        return result

    def ingest_pending(
        self,
        *,
        route: Route = "b",
        workspace: Workspace | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> dict[str, object]:
        with _call():
            jobs = IngestQueue(self.budget.file).list_pending(
                route=route, workspace=workspace, limit=limit
            )
            return {"jobs": [job.model_dump(mode="json") for job in jobs]}

    async def ingest_claim(
        self,
        *,
        job_id: Annotated[str, Field(min_length=1, max_length=100)],
        lease_seconds: Annotated[int, Field(ge=1, le=3600)] = DEFAULT_LEASE_SECONDS,
    ) -> dict[str, JsonValue]:
        with _call() as caller:

            def claim() -> dict[str, JsonValue]:
                with self.library.session(self.data_dir) as session:
                    claimed = ingest_claim(
                        session,
                        IngestQueue(self.budget.file),
                        job_id=job_id,
                        holder=caller,
                        lease_seconds=lease_seconds,
                        expected_route="b",
                    )
                if isinstance(claimed, Failure):
                    raise ToolError(f"{claimed.failure().code}: {claimed.failure().message}")
                return claimed.unwrap()

            return await self.queue.run(claim)

    async def ingest_submit(
        self,
        *,
        job_id: Annotated[str, Field(min_length=1, max_length=100)],
        record_version: Annotated[int, Field(ge=1)],
        model: Annotated[str, Field(min_length=1, max_length=100)],
        request_key: RequestKey,
        summary: str | None = None,
        takeaways: list[str] | None = None,
        extracted_text: str | None = None,
    ) -> dict[str, JsonValue]:
        with _call() as caller:
            try:
                enrichment = SourceEnrichment(
                    summary=summary,
                    takeaways=tuple(takeaways or ()),
                    extracted_text=extracted_text,
                )
                provenance = Provenance(model=model, route="b")
            except ValidationError as error:
                raise ToolError(f"invalid_enrichment: {problems(error)}") from error

            def submit() -> dict[str, JsonValue]:
                with self.library.session(self.data_dir) as session:
                    done = ingest_submit(
                        session,
                        library=self.library,
                        queue=IngestQueue(self.budget.file),
                        job_id=job_id,
                        holder=caller,
                        record_version=record_version,
                        enrichment=enrichment,
                        provenance=provenance,
                        request_key=request_key,
                    )
                if isinstance(done, Failure):
                    raise ToolError(f"{done.failure().code}: {done.failure().message}")
                return done.unwrap()

            result = await self.queue.run(submit)
        self.background.woken.set()
        return result

    def ingest_status(
        self,
        *,
        workspace: Workspace | None = None,
    ) -> dict[str, object]:
        with _call():
            summary = IngestQueue(self.budget.file).status(workspace=workspace)
            return {
                **summary,
                "spent_today_usd": f"{self.budget.spent():f}",
                "daily_limit_usd": f"{self.budget.limit:f}",
            }


def _without_text(record: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """The caller just sent it, or has not asked for it, and an agent pays for each word."""
    return {name: value for name, value in record.items() if name != "text"}
