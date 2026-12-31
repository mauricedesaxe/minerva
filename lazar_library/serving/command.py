"""The `serve` and `access` commands."""

import logging
import sys
from importlib.util import find_spec

from returns.result import Failure, Result, Success

from lazar_library.environment import Settings
from lazar_library.library import Library
from lazar_library.providers import Providers
from lazar_library.serving import callers
from lazar_library.serving.options import Limits, ServeOptions
from lazar_library.serving.server_file import beside


def serve(
    library: Library, settings: Settings, *, providers: Providers, options: ServeOptions
) -> Result[None, str]:
    """Runs until it is stopped. Over stdio, stdout carries the protocol, so it prints nothing."""
    if find_spec("fastmcp") is None:
        return Failure("serve needs the `serve` extra: install `lazar-library[serve]`")
    import uvicorn

    from lazar_library.serving.server import create_app, create_server

    known = callers.anyone_may_call(beside(settings.data_dir, library.db_file))
    if not (options.stdio or options.only_this_computer or known):
        return Failure(
            f"nobody has a token yet, so {options.host} stays closed. Add someone with "
            + "`lazar-library access add NAME` first"
        )
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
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
            + "`lazar-library access add NAME`. A running server knows them at once.\n"
        )
    uvicorn.run(
        create_app(library, settings, limits=limits, providers=providers),
        host=options.host,
        port=options.port,
        lifespan="on",
        timeout_graceful_shutdown=10,
    )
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
