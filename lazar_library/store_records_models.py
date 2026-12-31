"""The tables records live in: their current state, tags, history, receipts and indexed chunks."""

from sqlalchemy import Column, ForeignKey, Integer, Table, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from lazar_library.store_types import Base


class Record(Base):
    __tablename__ = "records"
    __table_args__ = (UniqueConstraint("workspace", "collection", "key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    workspace: Mapped[str] = mapped_column(Text, nullable=False)
    collection: Mapped[str] = mapped_column(Text, nullable=False)
    key: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    data: Mapped[str] = mapped_column(Text, nullable=False)
    url: Mapped[str | None] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(Text)
    occurred_at: Mapped[str | None] = mapped_column(Text)
    own: Mapped[int] = mapped_column(Integer, nullable=False)
    content_sha: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    indexed_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    indexed_workspace: Mapped[str | None] = mapped_column(Text)
    """The workspace whose namespace holds the record's rows, None before any does."""
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)
    deleted_at: Mapped[str | None] = mapped_column(Text)
    saved_by: Mapped[str | None] = mapped_column(Text)
    """Who made the current version. None when a version before 0.4.0 saved it."""


class RecordTag(Base):
    __tablename__ = "record_tags"

    record_id: Mapped[int] = mapped_column(ForeignKey("records.id"), primary_key=True)
    tag: Mapped[str] = mapped_column(Text, primary_key=True)


class RecordVersion(Base):
    __tablename__ = "record_versions"

    record_id: Mapped[int] = mapped_column(ForeignKey("records.id"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    snapshot: Mapped[str] = mapped_column(Text, nullable=False)


class StoreRequest(Base):
    __tablename__ = "requests"

    caller: Mapped[str] = mapped_column(Text, primary_key=True)
    request_key: Mapped[str] = mapped_column(Text, primary_key=True)
    argument_digest: Mapped[str] = mapped_column(Text, nullable=False)
    record_id: Mapped[int] = mapped_column(ForeignKey("records.id"), nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)


class IndexChunk(Base):
    __tablename__ = "index_chunks"

    record_id: Mapped[int] = mapped_column(ForeignKey("records.id"), primary_key=True)
    chunk: Mapped[int] = mapped_column(Integer, primary_key=True)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    token_count: Mapped[int] = mapped_column(Integer, nullable=False)
    vector_id: Mapped[str] = mapped_column(Text, nullable=False)


INDEX_RESETS = Table("index_resets", Base.metadata, Column("workspace", Text))
"""Each workspace a reset of the index has yet to empty, None for every workspace
(`library_tables.WORKSPACES`)."""
