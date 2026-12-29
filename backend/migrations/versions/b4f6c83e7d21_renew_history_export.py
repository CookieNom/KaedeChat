"""Keep imported message provenance stable across remote export renewals."""

import sqlalchemy as sa
from alembic import op

revision = "b4f6c83e7d21"
down_revision = "9d7648ef2a06"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("guild_history_imports", sa.Column("remote_export_id", sa.BigInteger()))


def downgrade() -> None:
    op.drop_column("guild_history_imports", "remote_export_id")
