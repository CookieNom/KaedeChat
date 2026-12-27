"""Record new remote history evictions per channel."""

import sqlalchemy as sa
from alembic import op

revision = "31cec66bb1b4"
down_revision = "96b3421fce7d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Old guild floors have no channel attribution. Keep reading them as
    # lower bounds without rewriting existing channels.
    op.add_column("channels", sa.Column("replica_evicted_through_id", sa.BigInteger()))


def downgrade() -> None:
    # Older readers only understand guild-wide eviction. Preserve every
    # known gap, even though the older representation is less precise.
    op.execute("""
        UPDATE guilds AS g
        SET replica_evicted_through_id = greatest(g.replica_evicted_through_id, f.boundary)
        FROM (
            SELECT guild_id, guild_domain, max(replica_evicted_through_id) AS boundary
            FROM channels WHERE replica_evicted_through_id IS NOT NULL
            GROUP BY guild_id, guild_domain
        ) AS f
        WHERE g.id = f.guild_id AND g.origin_domain = f.guild_domain
    """)
    op.drop_column("channels", "replica_evicted_through_id")
