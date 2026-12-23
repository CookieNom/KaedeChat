"""Opt-in local replica cache policies. An empty table preserves existing behavior."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "7a6e4fca302e"
down_revision = "70e9c521ab36"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "replica_cache_policies",
        sa.Column("scope", sa.Text(), primary_key=True),
        sa.Column("limits", JSONB(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("replica_cache_policies")
