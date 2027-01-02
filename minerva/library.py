"""What a host registers: its note kinds and fields, collections, Git files, schema and namespace."""

from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.orm import Session

from minerva.collections import Collection, note_collection
from minerva.git_files import GitHome
from minerva.metadata import NOTE_KINDS, NoteFields, NoteKinds
from minerva.search import Catalog, no_repeats
from minerva.sources import SOURCES
from minerva.store import DB_FILE, open_session
from minerva.store_records_models import Record
from minerva.store_schema import BASELINE, Schema


@dataclass(frozen=True)
class Library:
    kinds: NoteKinds = NOTE_KINDS
    note_fields: NoteFields = field(default_factory=NoteFields)
    """The projects a note may name and the fields every note needs. Notes saved before a field
    was required keep their versions; their next edit needs it."""
    extra: tuple[Collection, ...] = ()
    """Collections besides `note` and `source`, which every library has."""
    git: GitHome = field(default_factory=GitHome)
    """The Git files a search may point to."""
    namespace: str | None = None
    """The TurboPuffer namespace. None takes the command's setting. Row ids count from 1 in every
    store, so two stores in one namespace would overwrite each other's rows."""
    schema: Schema = BASELINE
    db_file: str = DB_FILE
    repeats: Callable[[Sequence[Record]], Mapping[int, int]] = no_repeats
    after_write: Callable[[Path], None] | None = None

    def __post_init__(self) -> None:
        names = [item.name for item in self.collections]
        if len(set(names)) != len(names):
            raise ValueError("two collections share a name")

    @property
    def collections(self) -> tuple[Collection, ...]:
        return (note_collection(self.kinds, self.note_fields), SOURCES, *self.extra)

    @property
    def catalog(self) -> Catalog:
        searchable = frozenset(item.name for item in self.collections if item.searchable)
        return Catalog(
            searchable, self.git, self.kinds, self.repeats, self.note_fields.projects or ()
        )

    @contextmanager
    def session(self, data_dir: Path) -> Generator[Session]:
        with open_session(
            data_dir, schema=self.schema, db_file=self.db_file, after_write=self.after_write
        ) as store:
            yield store.session
