"""Find channels and articles by title, and take the library's record of who saves."""

from alembic import op

from lazar_library.library_tables import CALLERS

revision = "reader_0002"
down_revision = "reader_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX channels_by_title ON channels (title)")
    op.execute("CREATE INDEX articles_by_title ON articles (title)")
    for statement in CALLERS:
        op.execute(statement)
