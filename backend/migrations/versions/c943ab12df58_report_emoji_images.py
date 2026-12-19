"""Retain emoji images for the lifetime of their report."""

import sqlalchemy as sa
from alembic import op

revision = "c943ab12df58"
down_revision = "a39fee57e620"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "report_emoji_images",
        sa.Column("report_id", sa.BigInteger(), primary_key=True),
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(["report_id"], ["abuse_reports.id"], ondelete="CASCADE"),
    )


def downgrade() -> None:
    op.drop_table("report_emoji_images")
