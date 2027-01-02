"""The one date a record is filtered by, in a listing, in the index and in a search.

It is the day the record says it holds from, else when it occurred, else when it was saved, so
every record has one. A day is a UTC day.
"""

from datetime import datetime

from sqlalchemy import ColumnElement, String, func, type_coerce

from minerva.record_domain import effective_at as effective_at_fields
from minerva.store_records_models import Record


def effective_at(row: Record) -> datetime:
    """In UTC, so its date is the record's effective day."""
    occurred = row.occurred_at
    return effective_at_fields(row.data, occurred_at=occurred, created_at=row.created_at)


EFFECTIVE_DAY: ColumnElement[str] = type_coerce(
    func.date(
        func.coalesce(
            func.json_extract(Record.data, "$.effective_on"), Record.occurred_at, Record.created_at
        )
    ),
    String,
)
"""The day of `effective_at` in SQL. SQLite's `date` turns an offset time into its UTC day and reads
a time without one as UTC, as `effective_at` does."""
