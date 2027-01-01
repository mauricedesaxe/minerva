"""The slice of `requests` the provider clients call, so a test can pass its own."""

from typing import Protocol


class ProviderResponse(Protocol):
    status_code: int

    def json(self) -> object: ...


class ProviderPost(Protocol):
    def __call__(
        self, url: str, *, headers: dict[str, str], json: dict[str, object], timeout: int
    ) -> ProviderResponse: ...
