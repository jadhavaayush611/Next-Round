"""Create hybrid learning content catalog tables

Revision ID: 017_create_learning_content_tables
Revises: 016_create_taxonomy_tables
Create Date: 2026-12-28 13:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "017_create_learning_content_tables"
down_revision: str | None = "016_create_taxonomy_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    content_status = sa.Enum(
        "DRAFT",
        "PUBLISHED",
        "ARCHIVED",
        name="content_status",
    )
    learning_difficulty = sa.Enum(
        "BEGINNER",
        "INTERMEDIATE",
        "ADVANCED",
        "EXPERT",
        name="learning_difficulty",
    )
    study_material_type = sa.Enum(
        "EXPLANATION",
        "REVISION_NOTE",
        "WORKED_EXAMPLE",
        "FORMULA_SHEET",
        name="study_material_type",
    )
    external_resource_type = sa.Enum(
        "DOCUMENTATION",
        "COURSE",
        "TUTORIAL",
        "VIDEO",
        "TEXTBOOK",
        "PAPER",
        name="external_resource_type",
    )
    external_access_type = sa.Enum(
        "FREE",
        "FREEMIUM",
        "PAID",
        "INSTITUTIONAL",
        name="external_access_type",
    )
    resource_availability_status = sa.Enum(
        "UNVERIFIED",
        "AVAILABLE",
        "UNAVAILABLE",
        name="resource_availability_status",
    )
    json_type = sa.JSON().with_variant(postgresql.JSONB, "postgresql")

    # 1. study_materials
    op.create_table(
        "study_materials",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("topic_id", sa.UUID(), nullable=False),
        sa.Column("learning_objective_id", sa.UUID(), nullable=True),
        sa.Column("identifier", sa.String(length=100), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "status",
            content_status,
            nullable=False,
            server_default="DRAFT",
        ),
        sa.Column("material_type", study_material_type, nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("body_markdown", sa.Text(), nullable=False),
        sa.Column("difficulty", learning_difficulty, nullable=False),
        sa.Column("estimated_minutes", sa.Integer(), nullable=True),
        sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "content_metadata",
            json_type,
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(trim(identifier)) > 0",
            name="ck_study_materials_identifier_not_empty",
        ),
        sa.CheckConstraint(
            "identifier = lower(trim(identifier))",
            name="ck_study_materials_identifier_lowercase",
        ),
        sa.CheckConstraint(
            "version >= 1",
            name="ck_study_materials_version_positive",
        ),
        sa.CheckConstraint(
            "length(trim(title)) > 0",
            name="ck_study_materials_title_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(summary)) > 0",
            name="ck_study_materials_summary_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(body_markdown)) > 0",
            name="ck_study_materials_body_not_empty",
        ),
        sa.CheckConstraint(
            "estimated_minutes IS NULL OR estimated_minutes > 0",
            name="ck_study_materials_estimated_minutes_positive",
        ),
        sa.CheckConstraint(
            "order_index >= 0",
            name="ck_study_materials_order_non_negative",
        ),
        sa.CheckConstraint(
            "length(content_hash) = 64",
            name="ck_study_materials_content_hash_len",
        ),
        sa.ForeignKeyConstraint(["topic_id"], ["topics.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["learning_objective_id"],
            ["learning_objectives.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "identifier",
            "version",
            name="uq_study_materials_identifier_version",
        ),
    )
    op.create_index(
        "ix_study_materials_identifier",
        "study_materials",
        ["identifier"],
        unique=False,
    )
    op.create_index(
        "ix_study_materials_topic_status_order",
        "study_materials",
        ["topic_id", "status", "order_index"],
        unique=False,
    )
    op.create_index(
        "ix_study_materials_lo_status",
        "study_materials",
        ["learning_objective_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_study_materials_status",
        "study_materials",
        ["status"],
        unique=False,
    )

    # 2. external_resources
    op.create_table(
        "external_resources",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("url", sa.String(length=2048), nullable=False),
        sa.Column("normalized_url", sa.String(length=2048), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("provider", sa.String(length=100), nullable=False),
        sa.Column("resource_type", external_resource_type, nullable=False),
        sa.Column("difficulty", learning_difficulty, nullable=False),
        sa.Column(
            "access_type",
            external_access_type,
            nullable=False,
            server_default="FREE",
        ),
        sa.Column(
            "status",
            content_status,
            nullable=False,
            server_default="DRAFT",
        ),
        sa.Column(
            "availability_status",
            resource_availability_status,
            nullable=False,
            server_default="UNVERIFIED",
        ),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("archived_reason", sa.Text(), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(trim(url)) > 0",
            name="ck_external_resources_url_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(normalized_url)) > 0",
            name="ck_external_resources_normalized_url_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(title)) > 0",
            name="ck_external_resources_title_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(description)) > 0",
            name="ck_external_resources_description_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(provider)) > 0",
            name="ck_external_resources_provider_not_empty",
        ),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("normalized_url"),
    )
    op.create_index(
        "ix_external_resources_status",
        "external_resources",
        ["status"],
        unique=False,
    )
    op.create_index(
        "ix_external_resources_availability",
        "external_resources",
        ["availability_status"],
        unique=False,
    )
    op.create_index(
        "ix_external_resources_type_diff",
        "external_resources",
        ["resource_type", "difficulty"],
        unique=False,
    )

    # 3. external_resource_topics
    op.create_table(
        "external_resource_topics",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("external_resource_id", sa.UUID(), nullable=False),
        sa.Column("topic_id", sa.UUID(), nullable=False),
        sa.Column("learning_objective_id", sa.UUID(), nullable=True),
        sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "order_index >= 0",
            name="ck_external_resource_topics_order_non_negative",
        ),
        sa.ForeignKeyConstraint(
            ["external_resource_id"],
            ["external_resources.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["topic_id"], ["topics.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["learning_objective_id"],
            ["learning_objectives.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_ext_res_topics_res_topic_null_lo",
        "external_resource_topics",
        ["external_resource_id", "topic_id"],
        unique=True,
        postgresql_where=sa.text("learning_objective_id IS NULL"),
        sqlite_where=sa.text("learning_objective_id IS NULL"),
    )
    op.create_index(
        "uq_ext_res_topics_res_topic_lo",
        "external_resource_topics",
        ["external_resource_id", "topic_id", "learning_objective_id"],
        unique=True,
        postgresql_where=sa.text("learning_objective_id IS NOT NULL"),
        sqlite_where=sa.text("learning_objective_id IS NOT NULL"),
    )
    op.create_index(
        "ix_external_resource_topics_resource_id",
        "external_resource_topics",
        ["external_resource_id"],
        unique=False,
    )
    op.create_index(
        "ix_external_resource_topics_topic_order",
        "external_resource_topics",
        ["topic_id", "order_index"],
        unique=False,
    )
    op.create_index(
        "ix_external_resource_topics_lo_id",
        "external_resource_topics",
        ["learning_objective_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_external_resource_topics_lo_id",
        table_name="external_resource_topics",
    )
    op.drop_index(
        "ix_external_resource_topics_topic_order",
        table_name="external_resource_topics",
    )
    op.drop_index(
        "ix_external_resource_topics_resource_id",
        table_name="external_resource_topics",
    )
    op.drop_index(
        "uq_ext_res_topics_res_topic_lo",
        table_name="external_resource_topics",
    )
    op.drop_index(
        "uq_ext_res_topics_res_topic_null_lo",
        table_name="external_resource_topics",
    )
    op.drop_table("external_resource_topics")

    op.drop_index("ix_external_resources_type_diff", table_name="external_resources")
    op.drop_index("ix_external_resources_availability", table_name="external_resources")
    op.drop_index("ix_external_resources_status", table_name="external_resources")
    op.drop_table("external_resources")

    op.drop_index("ix_study_materials_status", table_name="study_materials")
    op.drop_index("ix_study_materials_lo_status", table_name="study_materials")
    op.drop_index("ix_study_materials_topic_status_order", table_name="study_materials")
    op.drop_index("ix_study_materials_identifier", table_name="study_materials")
    op.drop_table("study_materials")

    sa.Enum(name="resource_availability_status").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="external_access_type").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="external_resource_type").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="study_material_type").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="learning_difficulty").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="content_status").drop(op.get_bind(), checkfirst=True)
