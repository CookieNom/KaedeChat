"""Keep remote interactive reads separate from bulk transfer grants."""

import sqlalchemy as sa
from alembic import op

revision = "70e9c521ab36"
down_revision = "b97ea46d35c1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "channels",
        sa.Column("remote_history_reads", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("channels", "remote_history_reads")
