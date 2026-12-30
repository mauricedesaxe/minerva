"""The one date a record is filtered by, in a listing, in the index and in a search.

It is the day the record says it holds from, else when it occurred, else when it was saved, so
every record has one. A day is a UTC day.
"""

import json
from datetime import UTC, date, datetime, time

from sqlalchemy import ColumnElement, String, func, type_coerce

from lazar_library.store_records_models import Record


def effective_at(row: Record) -> datetime:
    """In UTC, so its date is the record's effective day."""
    data: object = json.loads(row.data)
    day = data.get("effective_on") if isinstance(data, dict) else None
    if isinstance(day, str):
        return datetime.combine(date.fromisoformat(day), time.min, tzinfo=UTC)
    moment = datetime.fromisoformat(row.occurred_at or row.created_at)
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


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
