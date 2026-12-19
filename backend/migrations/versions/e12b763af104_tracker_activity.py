"""Keep task attribution on the authoritative board."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e12b763af104"
down_revision = "d41a8e2c9b70"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tracker_tasks",
        sa.Column("activity", postgresql.JSONB(), nullable=False, server_default="{}"),
    )


def downgrade() -> None:
    op.drop_column("tracker_tasks", "activity")
