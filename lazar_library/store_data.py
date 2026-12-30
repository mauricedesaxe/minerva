"""Strict model configuration for stored record data."""

from typing import ClassVar

from pydantic import BaseModel, ConfigDict


class StoredData(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)
