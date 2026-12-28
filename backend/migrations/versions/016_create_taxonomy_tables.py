"""Create multi-discipline taxonomy and candidate discipline tables

Revision ID: 016_create_taxonomy_tables
Revises: 015_scope_evidence_item_source_locator_unique
Create Date: 2026-12-28 12:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "016_create_taxonomy_tables"
down_revision: str | None = "015_scope_evidence_item_source_locator_unique"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    prerequisite_type = sa.Enum(
        "REQUIRED",
        "RECOMMENDED",
        name="prerequisite_type",
    )

    # 1. engineering_disciplines
    op.create_table(
        "engineering_disciplines",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("identifier", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(trim(identifier)) > 0",
            name="ck_engineering_disciplines_identifier_not_empty",
        ),
        sa.CheckConstraint(
            "identifier = lower(trim(identifier))",
            name="ck_engineering_disciplines_identifier_lowercase",
        ),
        sa.CheckConstraint(
            "length(trim(name)) > 0",
            name="ck_engineering_disciplines_name_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(description)) > 0",
            name="ck_engineering_disciplines_description_not_empty",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("identifier"),
    )
    op.create_index(
        "ix_engineering_disciplines_identifier",
        "engineering_disciplines",
        ["identifier"],
        unique=True,
    )
    op.create_index(
        "uq_engineering_disciplines_identifier_lower",
        "engineering_disciplines",
        [sa.text("lower(trim(identifier))")],
        unique=True,
    )
    op.create_index(
        "ix_engineering_disciplines_is_active",
        "engineering_disciplines",
        ["is_active"],
        unique=False,
    )

    # 2. subjects
    op.create_table(
        "subjects",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("identifier", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(trim(identifier)) > 0",
            name="ck_subjects_identifier_not_empty",
        ),
        sa.CheckConstraint(
            "identifier = lower(trim(identifier))",
            name="ck_subjects_identifier_lowercase",
        ),
        sa.CheckConstraint(
            "length(trim(name)) > 0",
            name="ck_subjects_name_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(description)) > 0",
            name="ck_subjects_description_not_empty",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("identifier"),
    )
    op.create_index(
        "ix_subjects_identifier",
        "subjects",
        ["identifier"],
        unique=True,
    )
    op.create_index(
        "uq_subjects_identifier_lower",
        "subjects",
        [sa.text("lower(trim(identifier))")],
        unique=True,
    )
    op.create_index(
        "ix_subjects_is_active",
        "subjects",
        ["is_active"],
        unique=False,
    )

    # 3. discipline_subjects
    op.create_table(
        "discipline_subjects",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("discipline_id", sa.UUID(), nullable=False),
        sa.Column("subject_id", sa.UUID(), nullable=False),
        sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "is_core",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "order_index >= 0",
            name="ck_discipline_subjects_order_non_negative",
        ),
        sa.ForeignKeyConstraint(
            ["discipline_id"],
            ["engineering_disciplines.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["subject_id"],
            ["subjects.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "discipline_id",
            "subject_id",
            name="uq_discipline_subjects_discipline_subject",
        ),
    )
    op.create_index(
        "ix_discipline_subjects_discipline_order",
        "discipline_subjects",
        ["discipline_id", "order_index"],
        unique=False,
    )
    op.create_index(
        "ix_discipline_subjects_subject_id",
        "discipline_subjects",
        ["subject_id"],
        unique=False,
    )

    # 4. topics
    op.create_table(
        "topics",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("subject_id", sa.UUID(), nullable=False),
        sa.Column("identifier", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(trim(identifier)) > 0",
            name="ck_topics_identifier_not_empty",
        ),
        sa.CheckConstraint(
            "identifier = lower(trim(identifier))",
            name="ck_topics_identifier_lowercase",
        ),
        sa.CheckConstraint(
            "length(trim(name)) > 0",
            name="ck_topics_name_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(description)) > 0",
            name="ck_topics_description_not_empty",
        ),
        sa.CheckConstraint(
            "order_index >= 0",
            name="ck_topics_order_non_negative",
        ),
        sa.ForeignKeyConstraint(
            ["subject_id"],
            ["subjects.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "subject_id",
            "identifier",
            name="uq_topics_subject_identifier",
        ),
    )
    op.create_index(
        "uq_topics_subject_identifier_lower",
        "topics",
        ["subject_id", sa.text("lower(trim(identifier))")],
        unique=True,
    )
    op.create_index(
        "ix_topics_subject_order",
        "topics",
        ["subject_id", "order_index"],
        unique=False,
    )
    op.create_index(
        "ix_topics_is_active",
        "topics",
        ["is_active"],
        unique=False,
    )

    # 5. topic_prerequisites
    op.create_table(
        "topic_prerequisites",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("topic_id", sa.UUID(), nullable=False),
        sa.Column("prerequisite_topic_id", sa.UUID(), nullable=False),
        sa.Column(
            "relationship_type",
            prerequisite_type,
            nullable=False,
            server_default="REQUIRED",
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "topic_id != prerequisite_topic_id",
            name="ck_topic_prerequisites_no_self_reference",
        ),
        sa.ForeignKeyConstraint(
            ["topic_id"],
            ["topics.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["prerequisite_topic_id"],
            ["topics.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "topic_id",
            "prerequisite_topic_id",
            name="uq_topic_prerequisites_topic_prereq",
        ),
    )
    op.create_index(
        "ix_topic_prerequisites_topic_id",
        "topic_prerequisites",
        ["topic_id"],
        unique=False,
    )
    op.create_index(
        "ix_topic_prerequisites_prereq_id",
        "topic_prerequisites",
        ["prerequisite_topic_id"],
        unique=False,
    )

    # 6. topic_skills
    op.create_table(
        "topic_skills",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("topic_id", sa.UUID(), nullable=False),
        sa.Column("skill_id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["topic_id"],
            ["topics.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["skill_id"],
            ["skills.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "topic_id",
            "skill_id",
            name="uq_topic_skills_topic_skill",
        ),
    )
    op.create_index(
        "ix_topic_skills_topic_id",
        "topic_skills",
        ["topic_id"],
        unique=False,
    )
    op.create_index(
        "ix_topic_skills_skill_id",
        "topic_skills",
        ["skill_id"],
        unique=False,
    )

    # 7. learning_objectives
    op.create_table(
        "learning_objectives",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("topic_id", sa.UUID(), nullable=False),
        sa.Column("competency_id", sa.UUID(), nullable=True),
        sa.Column("identifier", sa.String(length=100), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(trim(identifier)) > 0",
            name="ck_learning_objectives_identifier_not_empty",
        ),
        sa.CheckConstraint(
            "identifier = lower(trim(identifier))",
            name="ck_learning_objectives_identifier_lowercase",
        ),
        sa.CheckConstraint(
            "length(trim(title)) > 0",
            name="ck_learning_objectives_title_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(description)) > 0",
            name="ck_learning_objectives_description_not_empty",
        ),
        sa.ForeignKeyConstraint(
            ["topic_id"],
            ["topics.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["competency_id"],
            ["competencies.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("identifier"),
    )
    op.create_index(
        "ix_learning_objectives_identifier",
        "learning_objectives",
        ["identifier"],
        unique=True,
    )
    op.create_index(
        "uq_learning_objectives_identifier_lower",
        "learning_objectives",
        [sa.text("lower(trim(identifier))")],
        unique=True,
    )
    op.create_index(
        "ix_learning_objectives_topic_id",
        "learning_objectives",
        ["topic_id"],
        unique=False,
    )
    op.create_index(
        "ix_learning_objectives_competency_id",
        "learning_objectives",
        ["competency_id"],
        unique=False,
    )
    op.create_index(
        "ix_learning_objectives_is_active",
        "learning_objectives",
        ["is_active"],
        unique=False,
    )

    # 8. candidate_disciplines
    op.create_table(
        "candidate_disciplines",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("candidate_profile_id", sa.UUID(), nullable=False),
        sa.Column("discipline_id", sa.UUID(), nullable=False),
        sa.Column(
            "is_primary",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["candidate_profile_id"],
            ["candidate_profiles.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["discipline_id"],
            ["engineering_disciplines.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "candidate_profile_id",
            "discipline_id",
            name="uq_candidate_disciplines_profile_discipline",
        ),
    )
    op.create_index(
        "uq_candidate_disciplines_primary_profile",
        "candidate_disciplines",
        ["candidate_profile_id"],
        unique=True,
        postgresql_where=sa.text("is_primary = true"),
        sqlite_where=sa.text("is_primary = 1"),
    )
    op.create_index(
        "ix_candidate_disciplines_profile_id",
        "candidate_disciplines",
        ["candidate_profile_id"],
        unique=False,
    )
    op.create_index(
        "ix_candidate_disciplines_discipline_id",
        "candidate_disciplines",
        ["discipline_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_candidate_disciplines_discipline_id", table_name="candidate_disciplines"
    )
    op.drop_index(
        "ix_candidate_disciplines_profile_id", table_name="candidate_disciplines"
    )
    op.drop_index(
        "uq_candidate_disciplines_primary_profile", table_name="candidate_disciplines"
    )
    op.drop_table("candidate_disciplines")

    op.drop_index("ix_learning_objectives_is_active", table_name="learning_objectives")
    op.drop_index(
        "ix_learning_objectives_competency_id", table_name="learning_objectives"
    )
    op.drop_index("ix_learning_objectives_topic_id", table_name="learning_objectives")
    op.drop_index(
        "uq_learning_objectives_identifier_lower", table_name="learning_objectives"
    )
    op.drop_index("ix_learning_objectives_identifier", table_name="learning_objectives")
    op.drop_table("learning_objectives")

    op.drop_index("ix_topic_skills_skill_id", table_name="topic_skills")
    op.drop_index("ix_topic_skills_topic_id", table_name="topic_skills")
    op.drop_table("topic_skills")

    op.drop_index("ix_topic_prerequisites_prereq_id", table_name="topic_prerequisites")
    op.drop_index("ix_topic_prerequisites_topic_id", table_name="topic_prerequisites")
    op.drop_table("topic_prerequisites")

    op.drop_index("ix_topics_is_active", table_name="topics")
    op.drop_index("ix_topics_subject_order", table_name="topics")
    op.drop_index("uq_topics_subject_identifier_lower", table_name="topics")
    op.drop_table("topics")

    op.drop_index("ix_discipline_subjects_subject_id", table_name="discipline_subjects")
    op.drop_index(
        "ix_discipline_subjects_discipline_order", table_name="discipline_subjects"
    )
    op.drop_table("discipline_subjects")

    op.drop_index("ix_subjects_is_active", table_name="subjects")
    op.drop_index("uq_subjects_identifier_lower", table_name="subjects")
    op.drop_index("ix_subjects_identifier", table_name="subjects")
    op.drop_table("subjects")

    op.drop_index(
        "ix_engineering_disciplines_is_active", table_name="engineering_disciplines"
    )
    op.drop_index(
        "uq_engineering_disciplines_identifier_lower",
        table_name="engineering_disciplines",
    )
    op.drop_index(
        "ix_engineering_disciplines_identifier", table_name="engineering_disciplines"
    )
    op.drop_table("engineering_disciplines")

    sa.Enum(name="prerequisite_type").drop(op.get_bind(), checkfirst=True)
