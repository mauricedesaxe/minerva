"""Record who made each save, and keep each caller's request keys apart."""

from alembic import op

from lazar_library.library_tables import CALLERS

revision = "library_0002"
down_revision = "library_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for statement in CALLERS:
        op.execute(statement)
