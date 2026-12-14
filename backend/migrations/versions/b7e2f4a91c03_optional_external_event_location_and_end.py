"""Allow external scheduled events without a location or end time."""

from alembic import op

revision = "b7e2f4a91c03"
down_revision = "a4c91e6b3d20"
branch_labels = None
depends_on = None

CONSTRAINT_NAME = "ck_guild_scheduled_events_entity_fields_match_type"

NEW_CHECK = (
    "(entity_type IN (1,2) AND channel_id IS NOT NULL "
    "AND entity_metadata IS NULL) OR "
    "(entity_type = 3 AND channel_id IS NULL "
    "AND (entity_metadata IS NULL OR "
    "(entity_metadata ? 'location' "
    "AND jsonb_typeof(entity_metadata->'location') = 'string' "
    "AND char_length(entity_metadata->>'location') BETWEEN 1 AND 100)))"
)

OLD_CHECK = (
    "(entity_type IN (1,2) AND channel_id IS NOT NULL "
    "AND entity_metadata IS NULL) OR "
    "(entity_type = 3 AND channel_id IS NULL "
    "AND scheduled_end_time IS NOT NULL "
    "AND entity_metadata IS NOT NULL "
    "AND jsonb_typeof(entity_metadata->'location') = 'string' "
    "AND char_length(entity_metadata->>'location') BETWEEN 1 AND 100)"
)


def upgrade() -> None:
    op.drop_constraint(
        op.f(CONSTRAINT_NAME),
        "guild_scheduled_events",
        type_="check",
    )
    op.create_check_constraint(
        op.f(CONSTRAINT_NAME),
        "guild_scheduled_events",
        NEW_CHECK,
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f(CONSTRAINT_NAME),
        "guild_scheduled_events",
        type_="check",
    )
    op.create_check_constraint(
        op.f(CONSTRAINT_NAME),
        "guild_scheduled_events",
        OLD_CHECK,
    )
