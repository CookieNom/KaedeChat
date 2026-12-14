"""Support per-role allow and deny rules for guild emojis."""

import sqlalchemy as sa
from alembic import op

revision = "a4c91e6b3d20"
down_revision = "f802c54bd714"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "emoji_role_restrictions",
        sa.Column("allowed", sa.Boolean(), server_default=sa.true(), nullable=False),
    )


def downgrade() -> None:
    # Dropping the flag would turn every deny rule into an explicit grant.
    op.execute("LOCK TABLE emoji_role_restrictions IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM emoji_role_restrictions WHERE NOT allowed) THEN
                RAISE EXCEPTION 'cannot downgrade while emoji deny rules exist';
            END IF;
        END
        $$;
        """
    )
    op.drop_column("emoji_role_restrictions", "allowed")
