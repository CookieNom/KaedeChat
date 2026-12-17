"""Split sexual content reasons while preserving historical reports."""

from alembic import op

revision = "aa731e295fc0"
down_revision = "f192ad3e645b"
branch_labels = None
depends_on = None

NAME = "ck_abuse_reports_abuse_report_category_value"
CATEGORIES = (
    "'spam','harassment','hate','sexual_content','violence','self_harm',"
    "'impersonation','privacy','malware','illegal_content','csam','other'"
)
NEW_CATEGORIES = "'revenge_porn','unsolicited_sexual_content'"


def replace_check(categories: str) -> None:
    op.drop_constraint(op.f(NAME), "abuse_reports", type_="check")
    op.create_check_constraint(op.f(NAME), "abuse_reports", f"category IN ({categories})")


def upgrade() -> None:
    replace_check(f"{CATEGORIES},{NEW_CATEGORIES}")


def downgrade() -> None:
    op.execute(
        "UPDATE abuse_reports SET category='sexual_content' "
        "WHERE category IN ('revenge_porn','unsolicited_sexual_content')"
    )
    replace_check(CATEGORIES)
