"""Distinguish skipped snapshot history from intentional cache eviction."""

import sqlalchemy as sa
from alembic import op

revision = "9d7648ef2a06"
down_revision = "31cec66bb1b4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("channels", sa.Column("replica_snapshot_through_id", sa.BigInteger()))


def downgrade() -> None:
    op.drop_column("channels", "replica_snapshot_through_id")
