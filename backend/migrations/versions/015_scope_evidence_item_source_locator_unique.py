"""Scope evidence_items source_locator unique index to ASSESSMENT_RESULT

Revision ID: 015_scope_evidence_item_source_locator_unique
Revises: 014_add_evidence_item_source_locator_unique
Create Date: 2026-12-19 11:15:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "015_scope_evidence_item_source_locator_unique"
down_revision: str | None = "014_add_evidence_item_source_locator_unique"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    conn = op.get_bind()
    duplicates = conn.execute(
        sa.text(
            """
            SELECT evidence_source_id, source_locator, COUNT(*) AS cnt
            FROM evidence_items
            WHERE evidence_type = 'ASSESSMENT_RESULT' AND source_locator IS NOT NULL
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
            "Cannot create scoped uq_evidence_items_source_locator: duplicate non-null "
            f"ASSESSMENT_RESULT (evidence_source_id, source_locator) rows exist: {sample}"
        )

    op.drop_index("uq_evidence_items_source_locator", table_name="evidence_items")
    op.create_index(
        "uq_evidence_items_source_locator",
        "evidence_items",
        ["evidence_source_id", "source_locator"],
        unique=True,
        postgresql_where=sa.text(
            "evidence_type = 'ASSESSMENT_RESULT' AND source_locator IS NOT NULL"
        ),
        sqlite_where=sa.text(
            "evidence_type = 'ASSESSMENT_RESULT' AND source_locator IS NOT NULL"
        ),
    )


def downgrade() -> None:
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
            "Cannot downgrade uq_evidence_items_source_locator to broad uniqueness: "
            f"duplicate non-null (evidence_source_id, source_locator) rows exist: {sample}"
        )

    op.drop_index("uq_evidence_items_source_locator", table_name="evidence_items")
    op.create_index(
        "uq_evidence_items_source_locator",
        "evidence_items",
        ["evidence_source_id", "source_locator"],
        unique=True,
        postgresql_where=sa.text("source_locator IS NOT NULL"),
        sqlite_where=sa.text("source_locator IS NOT NULL"),
    )
