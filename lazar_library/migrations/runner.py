"""Alembic, configured in code: no `alembic.ini`, and no environment reads.

The caller owns the connection and its transaction. `upgrade` runs inside a transaction the caller
already began, so Alembic treats it as external and never commits. The caller takes the write
lock with `BEGIN IMMEDIATE`, checks the result, and then commits or rolls back.

Only the slow path imports this module. Importing Alembic takes a few tenths of a second, and a
store at the head never needs it.
"""

from functools import cache
from pathlib import Path

from alembic import command, context
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Connection

from lazar_library.migrations import CONNECTION


def alembic_config(migrations: Path, connection: Connection | None = None) -> Config:
    config = Config()
    # ConfigParser reads `%` as an interpolation, so a folder whose name holds one needs it doubled.
    config.set_main_option("script_location", str(migrations).replace("%", "%%"))
    if connection is not None:
        config.attributes[CONNECTION] = connection
    return config


def run_revisions() -> None:
    """All that a migrations folder's `env.py` has to call."""
    connection: object = context.config.attributes.get(CONNECTION)
    if not isinstance(connection, Connection):
        raise TypeError(f"expected a Connection in the Alembic config, got {type(connection)}")
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


def upgrade(connection: Connection, migrations: Path, *, revision: str) -> None:
    """Upgrade the store on `connection` to `revision` inside the caller's transaction."""
    if not connection.in_transaction():
        raise RuntimeError("begin the migration transaction before upgrading")
    command.upgrade(alembic_config(migrations, connection), revision)


@cache
def known_revisions(migrations: Path) -> frozenset[str]:
    """Cached, because reading the revision files takes about a tenth of a second."""
    folder = ScriptDirectory.from_config(alembic_config(migrations))
    return frozenset(script.revision for script in folder.walk_revisions())
