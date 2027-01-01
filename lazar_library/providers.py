"""Reach Gemini and TurboPuffer with the keys in the settings, or name what is missing."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from returns.result import Failure, Result, Success
from turbopuffer import Turbopuffer

from lazar_library.environment import Settings, usable_key
from lazar_library.gemini import GeminiClient
from lazar_library.namespace import Namespaces, NamespaceService
from lazar_library.vectors import SearchIndex


@dataclass(frozen=True)
class Providers:
    """How the command reaches the two services, injectable so a test opens no connection."""

    gemini: Callable[[str], GeminiClient]
    turbopuffer: "TurbopufferClient"


class TurbopufferClient(Protocol):
    def __call__(self, *, api_key: str, region: str) -> NamespaceService: ...


PROVIDERS = Providers(gemini=GeminiClient, turbopuffer=Turbopuffer)


def connect(
    providers: Providers, settings: Settings, *, namespace: str | None, embeds: bool
) -> Result[SearchIndex, str]:
    """The search index a store uses. `namespace` is the host's own, over the setting, and names
    each workspace's and Git project's namespace. Only a run
    that embeds needs Gemini's key, so no other one looks at it."""
    given, name = settings, namespace or settings.namespace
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
    service = providers.turbopuffer(region=region, api_key=checked["TURBOPUFFER_API_KEY"].unwrap())
    gemini = providers.gemini(checked["GEMINI_API_KEY"].unwrap() if embeds else "")
    return Success(SearchIndex(Namespaces(service, name), gemini))
