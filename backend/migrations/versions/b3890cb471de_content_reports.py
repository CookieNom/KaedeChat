"""Allow reports on tasks and forum posts."""

from alembic import op

revision = "b3890cb471de"
down_revision = "aa731e295fc0"
branch_labels = None
depends_on = None

NAME = "ck_abuse_reports_abuse_report_target_type_value"
TARGETS = "'message','user','bot','application','guild','instance','invite','attachment'"


def replace_check(targets: str) -> None:
    op.drop_constraint(op.f(NAME), "abuse_reports", type_="check")
    op.create_check_constraint(op.f(NAME), "abuse_reports", f"target_type IN ({targets})")


def upgrade() -> None:
    replace_check(f"{TARGETS},'task','forum_post'")


def downgrade() -> None:
    op.execute(
        "UPDATE abuse_reports SET evidence = evidence || "
        "jsonb_build_object('original_target_type',target_type,'original_target_ref',target_ref), "
        "target_ref = coalesce(evidence->>'guild_ref',target_ref), target_type = 'guild' "
        "WHERE target_type IN ('task','forum_post')"
    )
    replace_check(TARGETS)
