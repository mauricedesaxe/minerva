"""Create the library's tables."""

from alembic import op

from lazar_library.library_tables import LIBRARY_TABLES

revision = "library_0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    for statement in LIBRARY_TABLES:
        op.execute(statement)
