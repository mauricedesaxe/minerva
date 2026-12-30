"""Take over every store the reader app wrote before it had revisions."""

from alembic import op

from lazar_library.library_tables import LIBRARY_TABLES

revision = "reader_0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    version = connection.exec_driver_sql("PRAGMA user_version").scalar_one()
    if version < 1:
        op.execute("DROP TABLE IF EXISTS items")
        op.execute("""
            CREATE TABLE channels (
                channel_id TEXT PRIMARY KEY, title TEXT NOT NULL, followed_at TEXT NOT NULL
            )
        """)
    if version < 2:
        op.execute("CREATE TABLE articles (url TEXT PRIMARY KEY, title TEXT NOT NULL)")
        op.execute("PRAGMA user_version = 2")
    for statement in LIBRARY_TABLES:
        op.execute(statement)
