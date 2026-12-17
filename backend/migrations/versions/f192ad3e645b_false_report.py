"""Record false reports separately from other no-action closures."""

from alembic import op

revision = "f192ad3e645b"
down_revision = "b7e2f4a91c03"
branch_labels = None
depends_on = None

NAME = "ck_abuse_reports_abuse_report_status_value"
STATUSES = (
    "'submitted','triaged','in_review','awaiting_remote','needs_information',"
    "'action_taken','closed_no_action','duplicate','reopened'"
)


def replace_check(statuses: str) -> None:
    op.drop_constraint(op.f(NAME), "abuse_reports", type_="check")
    op.create_check_constraint(op.f(NAME), "abuse_reports", f"status IN ({statuses})")


def upgrade() -> None:
    replace_check(STATUSES + ",'false_report'")


def downgrade() -> None:
    op.execute("UPDATE abuse_reports SET status='closed_no_action' WHERE status='false_report'")
    replace_check(STATUSES)
