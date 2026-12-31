"""Take the library's workspaces: every record in one, and keys unique inside each."""

from alembic import op

from lazar_library.library_tables import WORKSPACES, set_aside_dependents

revision = "reader_0003"
down_revision = "reader_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    kept = set_aside_dependents(op.get_bind())
    for statement in (*WORKSPACES, *kept):
        op.execute(statement)
