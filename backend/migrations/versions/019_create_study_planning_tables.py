"""Create study planning tables

Revision ID: 019_create_study_planning_tables
Revises: 018_create_practice_engine_tables
Create Date: 2026-12-30 21:38:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "019_create_study_planning_tables"
down_revision: str | None = "018_create_practice_engine_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    study_plan_status = sa.Enum(
        "ACTIVE",
        "PAUSED",
        "COMPLETED",
        "ARCHIVED",
        name="study_plan_status",
    )
    study_plan_topic_status = sa.Enum(
        "NOT_STARTED",
        "IN_PROGRESS",
        "COMPLETED",
        name="study_plan_topic_status",
    )
    planned_activity_type = sa.Enum(
        "STUDY_MATERIAL",
        "EXTERNAL_RESOURCE",
        "PRACTICE_ITEM",
        name="planned_activity_type",
    )
    planned_activity_status = sa.Enum(
        "PLANNED",
        "IN_PROGRESS",
        "SKIPPED",
        name="planned_activity_status",
    )

    # 1. study_plans
    op.create_table(
        "study_plans",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("candidate_profile_id", sa.UUID(), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("target_date", sa.Date(), nullable=True),
        sa.Column("weekly_study_minutes", sa.Integer(), nullable=True),
        sa.Column(
            "status",
            study_plan_status,
            nullable=False,
            server_default="ACTIVE",
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(trim(title)) > 0",
            name="ck_study_plans_title_not_empty",
        ),
        sa.CheckConstraint(
            "weekly_study_minutes IS NULL OR weekly_study_minutes > 0",
            name="ck_study_plans_weekly_minutes_positive",
        ),
        sa.ForeignKeyConstraint(
            ["candidate_profile_id"],
            ["candidate_profiles.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_study_plans_profile_status",
        "study_plans",
        ["candidate_profile_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_study_plans_profile_created",
        "study_plans",
        ["candidate_profile_id", "created_at"],
        unique=False,
    )

    # 2. study_plan_topics
    op.create_table(
        "study_plan_topics",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("study_plan_id", sa.UUID(), nullable=False),
        sa.Column("topic_id", sa.UUID(), nullable=False),
        sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "status",
            study_plan_topic_status,
            nullable=False,
            server_default="NOT_STARTED",
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "order_index >= 0",
            name="ck_study_plan_topics_order_non_negative",
        ),
        sa.ForeignKeyConstraint(
            ["study_plan_id"],
            ["study_plans.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["topic_id"],
            ["topics.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "study_plan_id",
            "topic_id",
            name="uq_study_plan_topics_plan_topic",
        ),
    )
    op.create_index(
        "ix_study_plan_topics_plan_order",
        "study_plan_topics",
        ["study_plan_id", "order_index"],
        unique=False,
    )
    op.create_index(
        "ix_study_plan_topics_plan_status",
        "study_plan_topics",
        ["study_plan_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_study_plan_topics_topic_id",
        "study_plan_topics",
        ["topic_id"],
        unique=False,
    )

    # 3. planned_activities
    op.create_table(
        "planned_activities",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("study_plan_topic_id", sa.UUID(), nullable=False),
        sa.Column("activity_type", planned_activity_type, nullable=False),
        sa.Column("activity_reference_id", sa.UUID(), nullable=False),
        sa.Column("week_number", sa.Integer(), nullable=False),
        sa.Column("estimated_minutes", sa.Integer(), nullable=True),
        sa.Column(
            "status",
            planned_activity_status,
            nullable=False,
            server_default="PLANNED",
        ),
        sa.Column(
            "candidate_completed_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "week_number >= 1",
            name="ck_planned_activities_week_number_positive",
        ),
        sa.CheckConstraint(
            "estimated_minutes IS NULL OR estimated_minutes > 0",
            name="ck_planned_activities_estimated_minutes_positive",
        ),
        sa.ForeignKeyConstraint(
            ["study_plan_topic_id"],
            ["study_plan_topics.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_planned_activities_topic_week",
        "planned_activities",
        ["study_plan_topic_id", "week_number"],
        unique=False,
    )
    op.create_index(
        "ix_planned_activities_ref",
        "planned_activities",
        ["activity_type", "activity_reference_id"],
        unique=False,
    )
    op.create_index(
        "ix_planned_activities_topic_status",
        "planned_activities",
        ["study_plan_topic_id", "status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_planned_activities_topic_status", table_name="planned_activities")
    op.drop_index("ix_planned_activities_ref", table_name="planned_activities")
    op.drop_index("ix_planned_activities_topic_week", table_name="planned_activities")
    op.drop_table("planned_activities")

    op.drop_index("ix_study_plan_topics_topic_id", table_name="study_plan_topics")
    op.drop_index("ix_study_plan_topics_plan_status", table_name="study_plan_topics")
    op.drop_index("ix_study_plan_topics_plan_order", table_name="study_plan_topics")
    op.drop_table("study_plan_topics")

    op.drop_index("ix_study_plans_profile_created", table_name="study_plans")
    op.drop_index("ix_study_plans_profile_status", table_name="study_plans")
    op.drop_table("study_plans")

    sa.Enum(name="planned_activity_status").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="planned_activity_type").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="study_plan_topic_status").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="study_plan_status").drop(op.get_bind(), checkfirst=True)
