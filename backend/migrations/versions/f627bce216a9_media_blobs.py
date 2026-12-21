"""Register immutable local media and durable deletion work."""

import sqlalchemy as sa
from alembic import op

revision = "f627bce216a9"
down_revision = "bc37ae0a6814"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "media_blobs",
        sa.Column("object_key", sa.String(512), primary_key=True),
        sa.Column("fingerprint", sa.String(64), unique=True),
        sa.Column("variant", sa.String(32), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("check_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_media_blobs_check_at", "media_blobs", ["check_at"])


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM media_blobs)")):
        raise RuntimeError("Cannot drop the registry while shared media exists")
    op.drop_table("media_blobs")
