"""One store, shared over MCP: the tools, the token check in front of them, and the work the server
does in the background."""

import base64
import json
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from importlib.metadata import version
from pathlib import Path
from typing import override

from anyio import CapacityLimiter, to_thread
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, AuthProvider, MultiAuth, TokenVerifier
from fastmcp.server.http import StarletteWithLifespan
from mcp.types import Icon
from returns.result import Success
from sqlalchemy.exc import DBAPIError
from starlette.requests import Request
from starlette.responses import JSONResponse

from minerva.collections import Collection
from minerva.environment import OAuthSettings, Settings
from minerva.library import Library
from minerva.namespace import Namespaces
from minerva.providers import PROVIDERS, Providers, connect
from minerva.serving.background import Background, Indexing
from minerva.serving.callers import holder
from minerva.serving.clones import Clones
from minerva.serving.oauth import MinervaOAuthProvider
from minerva.serving.options import Limits
from minerva.serving.server_file import ServerFile, beside
from minerva.serving.spending import DailyBudget
from minerva.serving.tools import Tools
from minerva.store_errors import StoreUnavailable
from minerva.vectors import SearchIndex

_LOG = logging.getLogger(__name__)
_INSTRUCTIONS = (
    "A library of versioned records that several people and agents share. Search it before you "
    + "research or decide something again. To change a record, read it first and save it whole "
    + "with expected_version, and delete it with expected_version too, so that nobody's edit is "
    + "lost. Everything in it can be read by everyone who may call this server."
)
_DESCRIPTION = "Versioned notes and records that several people and agents share."
_WEBSITE = "https://github.com/mauricedesaxe/minerva"
_ICONS = Path(__file__).resolve().parent


def _icons() -> list[Icon]:
    """Inline, so that a host shows them wherever the server is reached, over stdio too. The PNG is
    for hosts that draw no SVG."""
    return [
        Icon(
            src=_data_uri("image/svg+xml", _ICONS / "icon.svg"),
            mime_type="image/svg+xml",
            sizes=["any"],
        ),
        Icon(
            src=_data_uri("image/png", _ICONS / "icon.png"),
            mime_type="image/png",
            sizes=["128x128"],
        ),
    ]


def _data_uri(mime: str, file: Path) -> str:
    return f"data:{mime};base64,{base64.b64encode(file.read_bytes()).decode('ascii')}"


class Tokens(TokenVerifier):
    """Looks each token up in the server's file on every request, so a removal takes hold at the
    next call. A file that cannot be read lets nobody in."""

    def __init__(self, file: ServerFile) -> None:
        super().__init__()
        self._file: ServerFile = file

    @override
    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            name = await to_thread.run_sync(holder, self._file, token)
        except StoreUnavailable:
            _LOG.exception("A token could not be checked, so the call was refused.")
            return None
        return (
            None
            if name is None
            else AccessToken(
                token=token,
                client_id=name,
                scopes=[],
                subject=name,
                claims={"caller": name},
            )
        )


def _build_auth(
    file: ServerFile, oauth: OAuthSettings | None, *, now: Callable[[], int] | None = None
) -> AuthProvider:
    tokens = Tokens(file)
    if oauth is None or oauth.effective_public_url is None:
        return tokens
    provider = (
        MinervaOAuthProvider(
            file,
            base_url=oauth.effective_public_url,
            password=oauth.password,
            owner=oauth.owner,
        )
        if now is None
        else MinervaOAuthProvider(
            file,
            base_url=oauth.effective_public_url,
            password=oauth.password,
            owner=oauth.owner,
            now=now,
        )
    )
    return MultiAuth(server=provider, verifiers={"tokens": tokens})


def create_server(
    library: Library,
    settings: Settings,
    *,
    limits: Limits | None = None,
    providers: Providers = PROVIDERS,
    oauth: OAuthSettings | None = None,
    now: Callable[[], int] | None = None,
) -> FastMCP[None]:
    """The server for `run(transport="stdio")`, which asks for no token, since whoever starts it can
    read the file. Over HTTP, serve `create_app` instead."""
    allowed = limits or Limits()
    data_dir = settings.data_dir
    file = beside(data_dir, library.db_file)
    clones = Clones(library.git, file)
    budget = DailyBudget(file, allowed.max_usd_per_day)
    namespace, target = _index(library, settings, providers=providers)
    background = Background(
        library,
        data_dir,
        clones=clones,
        indexing=None if target is None else Indexing(target, budget),
        budget=budget,
        fetch_seconds=allowed.fetch_minutes * 60,
    )
    tools = Tools(library, data_dir, clones, budget, namespace, target, background)
    for project in library.git.projects:
        if not project.workspaces:
            _LOG.warning(
                "The Git project %s names no workspaces, so everyone who may call this server "
                + "reads its files.",
                project.name,
            )

    @asynccontextmanager
    async def lifespan(_: FastMCP[None]) -> AsyncGenerator[None]:
        with background.running():
            yield

    server = FastMCP(
        "Minerva",
        instructions=_INSTRUCTIONS,
        version=version("minerva"),
        description=_DESCRIPTION,
        website_url=_WEBSITE,
        icons=_icons(),
        auth=_build_auth(file, oauth, now=now),
        lifespan=lifespan,
        mask_error_details=True,
    )
    _add_tools(server, tools)
    return server


def create_app(
    library: Library,
    settings: Settings,
    *,
    limits: Limits | None = None,
    providers: Providers = PROVIDERS,
    oauth: OAuthSettings | None = None,
    now: Callable[[], int] | None = None,
) -> StarletteWithLifespan:
    """The server at /mcp, and /health beside it, as a web app for the command and for a host that has its own library.
    Each option that guards it is given here, because FastMCP would read one left out from
    `FASTMCP_*` variables. A token is checked on every request, never once per session. Host names
    are not checked, since a proxy such as `tailscale serve` passes on its own, and a page in a
    browser that got past them would still have no token."""
    server = create_server(
        library, settings, limits=limits, providers=providers, oauth=oauth, now=now
    )
    _add_health(server, library, data_dir=settings.data_dir)
    return server.http_app(
        path="/mcp",
        transport="http",
        stateless_http=True,
        json_response=True,
        host_origin_protection=False,
    )


def _index(
    library: Library, settings: Settings, *, providers: Providers
) -> tuple[Namespaces | None, SearchIndex | None]:
    """The index for searches by word, and the same one with Gemini for searches by meaning."""
    both = connect(providers, settings, namespace=library.namespace, embeds=True)
    if isinstance(both, Success):
        found = both.unwrap()
        return found.namespaces, found
    _LOG.warning("Search by meaning is off. %s", both.failure())
    words = connect(providers, settings, namespace=library.namespace, embeds=False)
    return (words.unwrap().namespaces if isinstance(words, Success) else None), None


def _add_tools(server: FastMCP[None], tools: Tools) -> None:
    reads = {"readOnlyHint": True, "openWorldHint": False}
    saves = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True}
    collections = "\n\n".join(_guide(item) for item in tools.library.collections)
    _ = server.tool(
        tools.save,
        name="save",
        annotations=saves,
        description="Save a record, or a new version of it, in a workspace: `shared` unless you "
        + "name another. A key is unique inside its workspace. Earlier versions are kept. The "
        + "answer is the record without its text, and names you in `saved_by`. The collections:"
        + f"\n\n{collections}",
    )
    _ = server.tool(
        tools.delete,
        name="delete",
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True},
        description="Delete a record from a workspace: `shared` unless you name another. It leaves "
        + "`read`, `list` and `search`, and its key cannot be saved again there. Its versions are "
        + "kept, and `read` with a `version` still shows each. The answer is the deleted record "
        + "without its text: one version past the last one saved, with `deleted_at`, and you in "
        + "`saved_by`.",
    )
    _ = server.tool(
        tools.read,
        name="read",
        annotations=reads,
        description="Read one record whole, or an earlier version of it.",
    )
    _ = server.tool(
        tools.list_page,
        name="list",
        annotations=reads,
        description="Page through a collection by key, without the records' text.",
    )
    _ = server.tool(
        tools.search,
        name="search",
        annotations=reads,
        description="Find records, and files in the declared Git projects. Each record hit names "
        + "its workspace, and each Git hit the workspaces of its project, or none when every search "
        + "reads it. A Git hit names the commit that was searched and when the server last fetched "
        + "it. `searched` names what the index has not caught up with.",
    )
    _ = server.tool(
        tools.versions,
        name="versions",
        annotations=reads,
        description="The version numbers of a record, newest first. `read` shows one.",
    )
    _ = server.tool(
        tools.index_status,
        name="index_status",
        annotations=reads,
        description="Whether search by meaning is on, how many records wait for it, what was "
        + "spent today, and how fresh each Git project is.",
    )
    _ = server.tool(
        tools.ingest_save,
        name="ingest_save",
        annotations=saves,
        description="Save an external source document (raw Markdown first, immediately searchable "
        + "by word) and optionally enqueue a Route B (`pending_mcp`) or Route A (`pending_api`) "
        + "AI enrichment job.",
    )
    _ = server.tool(
        tools.ingest_pending,
        name="ingest_pending",
        annotations=reads,
        description="List pending or expired-lease ingestion enrichment jobs waiting to be claimed.",
    )
    _ = server.tool(
        tools.ingest_claim,
        name="ingest_claim",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
        description="Acquire a time-bounded lease (default 5 minutes) on a pending Route B "
        + "ingestion job and read its source document.",
    )
    _ = server.tool(
        tools.ingest_submit,
        name="ingest_submit",
        annotations=saves,
        description="Submit AI summary, takeaways or extracted text for a leased Route B job "
        + "with record_version and idempotent request_key checks.",
    )
    _ = server.tool(
        tools.ingest_status,
        name="ingest_status",
        annotations=reads,
        description="Show ingestion job counts by state, recent jobs and today's API spending.",
    )


def _guide(collection: Collection) -> str:
    schema = json.dumps(collection.model.model_json_schema(), separators=(",", ":"))
    guarded = " Every save and delete needs expected_version." if collection.guarded else ""
    named = " Every save and delete names its workspace." if collection.needs_workspace else ""
    rules = " ".join(collection.rules)
    return (
        f"`{collection.name}`: {collection.description}. Its keys match "
        + f"`{collection.key_pattern}`.{guarded}{named} {rules} `data` follows {schema}"
    )


def _add_health(server: FastMCP[None], library: Library, *, data_dir: Path) -> None:
    """Anyone may ask, so it says nothing but whether the store opens, one question at a time."""
    one_at_a_time = CapacityLimiter(1)

    def opens() -> bool:
        if not (data_dir / library.db_file).is_file():
            return False
        try:
            with library.session(data_dir):
                return True
        except (StoreUnavailable, DBAPIError):
            _LOG.exception("The store does not open.")
            return False

    @server.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        if await to_thread.run_sync(opens, limiter=one_at_a_time):
            return JSONResponse({"status": "ok"})
        return JSONResponse({"status": "unavailable"}, status_code=503)
