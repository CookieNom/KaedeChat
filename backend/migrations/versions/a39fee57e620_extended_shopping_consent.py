"""Require a separate opt-in for affiliate redirects."""

import sqlalchemy as sa
from alembic import op

revision = "a39fee57e620"
down_revision = "b3890cb471de"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_settings",
        sa.Column("shopping_links_extended", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("user_settings", "shopping_links_extended")
