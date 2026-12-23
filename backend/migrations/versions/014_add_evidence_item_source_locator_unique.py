"""Add partial unique index on evidence_items(evidence_source_id, source_locator)

Revision ID: 014_add_evidence_item_source_locator_unique
Revises: 013_create_evaluation_engine_tables
Create Date: 2026-12-16 17:35:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "014_add_evidence_item_source_locator_unique"
down_revision: str | None = "013_create_evaluation_engine_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    conn = op.get_bind()
    duplicates = conn.execute(
        sa.text(
            """
            SELECT evidence_source_id, source_locator, COUNT(*) AS cnt
            FROM evidence_items
            WHERE source_locator IS NOT NULL
            GROUP BY evidence_source_id, source_locator
            HAVING COUNT(*) > 1
            LIMIT 5
            """
        )
    ).fetchall()
    if duplicates:
        sample = ", ".join(
            f"(evidence_source_id={row[0]}, source_locator={row[1]!r}, count={row[2]})"
            for row in duplicates
        )
        raise RuntimeError(
            "Cannot create uq_evidence_items_source_locator: duplicate non-null "
            f"(evidence_source_id, source_locator) rows exist: {sample}"
        )

    op.create_index(
        "uq_evidence_items_source_locator",
        "evidence_items",
        ["evidence_source_id", "source_locator"],
        unique=True,
        postgresql_where=sa.text("source_locator IS NOT NULL"),
        sqlite_where=sa.text("source_locator IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_evidence_items_source_locator", table_name="evidence_items")
