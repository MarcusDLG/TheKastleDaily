"""Allow the email-intake synthetic source kind.

Pinned links arrive through the intake mailbox rather than a feed; they
ride the article/provenance shape like any other source, so the sources
table admits an 'intake' kind for their synthetic origin row.
"""

from alembic import op

revision = "0007_intake_kind"
down_revision = "0006_delivery_recipients"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("sources") as batch:
        batch.drop_constraint("source_kind", type_="check")
        batch.create_check_constraint(
            "source_kind", "kind IN ('rss', 'youtube', 'intake')"
        )


def downgrade() -> None:
    with op.batch_alter_table("sources") as batch:
        batch.drop_constraint("source_kind", type_="check")
        batch.create_check_constraint("source_kind", "kind IN ('rss', 'youtube')")
