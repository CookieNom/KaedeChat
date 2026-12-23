"""Opt-in remote guild delivery. Full replication remains the default."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "96b3421fce7d"
down_revision = "7a6e4fca302e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "guild_subscriptions",
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("guild_domain", sa.String(253), nullable=False),
        sa.Column("subscriber", sa.String(253), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("warm", JSONB(), nullable=False, server_default="{}"),
        sa.PrimaryKeyConstraint("guild_id", "guild_domain", "subscriber"),
        sa.ForeignKeyConstraint(
            ["guild_id", "guild_domain"], ["guilds.id", "guilds.origin_domain"], ondelete="CASCADE"
        ),
    )
    op.add_column("channels", sa.Column("federation_delivery", sa.String(16)))
    op.add_column(
        "messages",
        sa.Column("history_checkpoint", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("messages", "history_checkpoint")
    op.drop_column("channels", "federation_delivery")
    op.drop_table("guild_subscriptions")
