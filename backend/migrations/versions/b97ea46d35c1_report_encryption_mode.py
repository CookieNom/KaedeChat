"""Make room for e2ee_user_disclosed in abuse reports.

Revision ID: b97ea46d35c1
Revises: a4d81c6f20be
"""

import sqlalchemy as sa
from alembic import op

revision = "b97ea46d35c1"
down_revision = "a4d81c6f20be"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "abuse_reports", "encryption_mode", existing_type=sa.String(16), type_=sa.String(24)
    )


def downgrade() -> None:
    op.execute("LOCK TABLE abuse_reports IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT FROM abuse_reports WHERE length(encryption_mode) > 16)")
    ):
        raise RuntimeError("Cannot downgrade while reports contain disclosed E2EE evidence")
    op.alter_column(
        "abuse_reports", "encryption_mode", existing_type=sa.String(24), type_=sa.String(16)
    )
