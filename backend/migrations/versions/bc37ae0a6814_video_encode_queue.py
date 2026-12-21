"""Queue one H.264 rendition per local attachment."""

import sqlalchemy as sa
from alembic import op

revision = "bc37ae0a6814"
down_revision = "e12b763af104"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "video_encodes",
        sa.Column("attachment_id", sa.BigInteger(), primary_key=True),
        sa.Column("origin_domain", sa.String(253), primary_key=True),
        sa.Column("attempts", sa.SmallInteger(), nullable=False, server_default="0"),
        sa.Column("run_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["attachment_id", "origin_domain"],
            ["attachments.id", "attachments.origin_domain"],
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_video_encodes_due",
        "video_encodes",
        ["origin_domain", "run_at", "attachment_id"],
        postgresql_where=sa.text("run_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_table("video_encodes")
