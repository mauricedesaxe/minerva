"""Put every record in a workspace, and keep keys unique inside a workspace."""

from alembic import op

from lazar_library.library_tables import WORKSPACES, set_aside_dependents

revision = "library_0003"
down_revision = "library_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    kept = set_aside_dependents(op.get_bind())
    for statement in (*WORKSPACES, *kept):
        op.execute(statement)
