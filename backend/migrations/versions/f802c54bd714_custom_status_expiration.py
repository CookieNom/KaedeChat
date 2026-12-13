"""Support timed custom statuses."""

import sqlalchemy as sa
from alembic import op

revision = "f802c54bd714"
down_revision = "ef3c19bd8560"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("custom_status_expires_at", sa.DateTime(timezone=True)))
    op.create_index("ix_users_custom_status_expires_at", "users", ["custom_status_expires_at"])


def downgrade() -> None:
    op.drop_column("users", "custom_status_expires_at")
