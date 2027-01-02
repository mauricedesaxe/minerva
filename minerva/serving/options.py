"""What `serve` can be told, readable without the packages the server itself needs."""

import ipaddress
from decimal import Decimal
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field


class Limits(BaseModel):
    """What a server may spend, and how often it fetches the Git clones."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)

    max_usd_per_day: Decimal = Field(default=Decimal("1.00"), ge=0, le=10_000)
    fetch_minutes: int = Field(default=5, ge=0, le=1440)
    """0 leaves the clones to whoever keeps them."""


class ServeOptions(Limits):
    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=8000, ge=1, le=65535)
    stdio: bool = False
    init: bool = False

    @property
    def only_this_computer(self) -> bool:
        """A name other than `localhost` counts as open, because it can point anywhere."""
        try:
            return ipaddress.ip_address(self.host).is_loopback
        except ValueError:
            return self.host == "localhost"
