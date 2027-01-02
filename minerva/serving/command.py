"""The `serve` and `access` commands."""

import logging
import os
import sys
from importlib.util import find_spec
from pathlib import Path

from returns.result import Failure, Result, Success

from minerva.environment import Settings, read_oauth_settings
from minerva.library import Library
from minerva.providers import Providers
from minerva.serving import callers
from minerva.serving.options import Limits, ServeOptions
from minerva.serving.server_file import beside


def serve(
    library: Library, settings: Settings, *, providers: Providers, options: ServeOptions
) -> Result[None, str]:
    """Runs until it is stopped. Over stdio, stdout carries the protocol, so it prints nothing."""
    if find_spec("fastmcp") is None:
        return Failure("serve needs the `serve` extra: install `minerva[serve]`")
    oauth_result = read_oauth_settings()
    if isinstance(oauth_result, Failure):
        return oauth_result
    oauth = oauth_result.unwrap()
    import uvicorn

    from minerva.serving.server import create_app, create_server

    if options.init and settings.data_dir.exists() and not settings.data_dir.is_dir():
        return Failure(f"data dir path is not a directory: {settings.data_dir}")
    known = oauth.password_signin_enabled or (
        (settings.data_dir.is_dir() or not options.init)
        and callers.anyone_may_call(beside(settings.data_dir, library.db_file))
    )
    if not (options.stdio or options.only_this_computer or known):
        return Failure(
            f"nobody has a token yet, so {options.host} stays closed. Add someone with "
            + "`minerva access add NAME` first, or set MINERVA_PUBLIC_URL and MINERVA_OAUTH_PASSWORD"
        )
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if options.init:
        created = _ensure_data_dir(settings.data_dir)
        if isinstance(created, Failure):
            return created
    # Upgrades an older store, or refuses it, before anyone can call.
    with library.session(settings.data_dir):
        pass
    limits = Limits(max_usd_per_day=options.max_usd_per_day, fetch_minutes=options.fetch_minutes)
    if options.stdio:
        create_server(library, settings, limits=limits, providers=providers).run(
            transport="stdio", show_banner=False, log_level="warning"
        )
        return Success(None)
    if not known:
        _ = sys.stderr.write(
            "Nobody has a token yet, so every call is refused. Add someone with "
            + "`minerva access add NAME`. A running server knows them at once.\n"
        )
    uvicorn.run(
        create_app(library, settings, limits=limits, providers=providers, oauth=oauth),
        host=options.host,
        port=options.port,
        lifespan="on",
        timeout_graceful_shutdown=10,
    )
    return Success(None)


def _ensure_data_dir(data_dir: Path) -> Result[None, str]:
    if data_dir.is_dir():
        return Success(None)
    try:
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(data_dir, 0o700)
    except OSError as error:
        return Failure(f"could not create data dir {data_dir}: {error}")
    return Success(None)


def add(
    library: Library, settings: Settings, *, name: str, agent: bool, new_token: bool
) -> Result[object, str]:
    with library.session(settings.data_dir) as session:
        saved_before = callers.has_saved(session, name)
    kind = callers.CallerKind.AGENT if agent else callers.CallerKind.PERSON
    return callers.add(
        beside(settings.data_dir, library.db_file),
        name,
        kind=kind,
        saved_before=saved_before,
        new_token=new_token,
    ).map(
        lambda token: {
            "name": name,
            "token": token,
            "note": "This token is shown once. Keep it where secrets go.",
        }
    )


def list_callers(library: Library, settings: Settings) -> Result[object, str]:
    known = callers.everyone(beside(settings.data_dir, library.db_file))
    return Success({"callers": [caller.model_dump(mode="json") for caller in known]})


def remove(library: Library, settings: Settings, *, name: str) -> Result[object, str]:
    file = beside(settings.data_dir, library.db_file)
    return callers.remove(file, name).map(lambda caller: caller.model_dump(mode="json"))
