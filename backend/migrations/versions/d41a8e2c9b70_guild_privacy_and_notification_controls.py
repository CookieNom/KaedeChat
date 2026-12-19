"""Add per-guild privacy settings and extended guild notification controls."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d41a8e2c9b70"
down_revision = "c943ab12df58"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "guild_notification_settings",
        sa.Column("muted", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "guild_notification_settings",
        sa.Column("mute_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "guild_notification_settings",
        sa.Column("suppress_everyone", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "guild_notification_settings",
        sa.Column("suppress_roles", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "guild_notification_settings",
        sa.Column("mobile_push", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.add_column(
        "user_settings",
        sa.Column("default_guild_dms", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.create_table(
        "guild_privacy_settings",
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("guild_domain", sa.String(253), nullable=False),
        sa.Column(
            "allow_direct_messages", sa.Boolean(), server_default=sa.true(), nullable=False
        ),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("user_domain", sa.String(253), nullable=False),
        sa.Column("user_is_local", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("user_id", "user_domain", "guild_id", "guild_domain"),
        sa.ForeignKeyConstraint(
            ["user_id", "user_domain", "user_is_local"],
            ["users.id", "users.origin_domain", "users.is_local"],
            ondelete="CASCADE",
            name="fk_guild_privacy_settings_local_user",
        ),
        sa.CheckConstraint("user_is_local", name="guild_privacy_settings_user_is_local"),
        sa.ForeignKeyConstraint(
            ["guild_id", "guild_domain", "user_id", "user_domain"],
            [
                "guild_members.guild_id",
                "guild_members.guild_domain",
                "guild_members.user_id",
                "guild_members.user_domain",
            ],
            ondelete="CASCADE",
        ),
    )
    op.add_column(
        "message_projections",
        sa.Column("direct_mention_user_refs", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("message_projections", "direct_mention_user_refs")
    op.drop_table("guild_privacy_settings")
    op.drop_column("user_settings", "default_guild_dms")
    op.drop_column("guild_notification_settings", "mobile_push")
    op.drop_column("guild_notification_settings", "suppress_roles")
    op.drop_column("guild_notification_settings", "suppress_everyone")
    op.drop_column("guild_notification_settings", "mute_expires_at")
    op.drop_column("guild_notification_settings", "muted")
