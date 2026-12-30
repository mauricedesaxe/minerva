"""Find channels and articles by title."""

from alembic import op

revision = "reader_0002"
down_revision = "reader_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX channels_by_title ON channels (title)")
    op.execute("CREATE INDEX articles_by_title ON articles (title)")
