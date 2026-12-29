"""Create practice engine tables

Revision ID: 018_create_practice_engine_tables
Revises: 017_create_learning_content_tables
Create Date: 2026-12-29 12:35:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "018_create_practice_engine_tables"
down_revision: str | None = "017_create_learning_content_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    content_status = sa.Enum(
        "DRAFT",
        "PUBLISHED",
        "ARCHIVED",
        name="content_status",
    ).with_variant(
        postgresql.ENUM(
            "DRAFT",
            "PUBLISHED",
            "ARCHIVED",
            name="content_status",
            create_type=False,
        ),
        "postgresql",
    )
    learning_difficulty = sa.Enum(
        "BEGINNER",
        "INTERMEDIATE",
        "ADVANCED",
        "EXPERT",
        name="learning_difficulty",
    ).with_variant(
        postgresql.ENUM(
            "BEGINNER",
            "INTERMEDIATE",
            "ADVANCED",
            "EXPERT",
            name="learning_difficulty",
            create_type=False,
        ),
        "postgresql",
    )
    practice_question_type = sa.Enum(
        "MCQ",
        "NUMERICAL",
        "SELF_ASSESSED",
        name="practice_question_type",
    )
    practice_session_status = sa.Enum(
        "ACTIVE",
        "COMPLETED",
        "ABANDONED",
        name="practice_session_status",
    )
    practice_attempt_status = sa.Enum(
        "EVALUATED",
        name="practice_attempt_status",
    )
    practice_outcome = sa.Enum(
        "CORRECT",
        "PARTIALLY_CORRECT",
        "INCORRECT",
        "SELF_COMPLETED",
        name="practice_outcome",
    )
    json_type = sa.JSON().with_variant(postgresql.JSONB, "postgresql")

    # 1. practice_items
    op.create_table(
        "practice_items",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("identifier", sa.String(length=100), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "status",
            content_status,
            nullable=False,
            server_default="DRAFT",
        ),
        sa.Column("topic_id", sa.UUID(), nullable=False),
        sa.Column("learning_objective_id", sa.UUID(), nullable=True),
        sa.Column("question_type", practice_question_type, nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("prompt_markdown", sa.Text(), nullable=False),
        sa.Column("hint_markdown", sa.Text(), nullable=True),
        sa.Column("difficulty", learning_difficulty, nullable=False),
        sa.Column("estimated_minutes", sa.Integer(), nullable=True),
        sa.Column(
            "candidate_payload",
            json_type,
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column(
            "evaluator_config",
            json_type,
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column("explanation_markdown", sa.Text(), nullable=True),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(trim(identifier)) > 0",
            name="ck_practice_items_identifier_not_empty",
        ),
        sa.CheckConstraint(
            "identifier = lower(trim(identifier))",
            name="ck_practice_items_identifier_lowercase",
        ),
        sa.CheckConstraint(
            "version >= 1",
            name="ck_practice_items_version_positive",
        ),
        sa.CheckConstraint(
            "length(trim(title)) > 0",
            name="ck_practice_items_title_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(prompt_markdown)) > 0",
            name="ck_practice_items_prompt_not_empty",
        ),
        sa.CheckConstraint(
            "estimated_minutes IS NULL OR estimated_minutes > 0",
            name="ck_practice_items_estimated_minutes_positive",
        ),
        sa.CheckConstraint(
            "length(content_hash) = 64",
            name="ck_practice_items_content_hash_len",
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
            name="uq_practice_items_identifier_version",
        ),
    )
    op.create_index(
        "ix_practice_items_status",
        "practice_items",
        ["status"],
        unique=False,
    )
    op.create_index(
        "ix_practice_items_topic_status",
        "practice_items",
        ["topic_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_practice_items_lo_status",
        "practice_items",
        ["learning_objective_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_practice_items_question_type_status",
        "practice_items",
        ["question_type", "status"],
        unique=False,
    )

    # 2. practice_sessions
    op.create_table(
        "practice_sessions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("discipline_id", sa.UUID(), nullable=True),
        sa.Column("subject_id", sa.UUID(), nullable=True),
        sa.Column("topic_id", sa.UUID(), nullable=True),
        sa.Column("learning_objective_id", sa.UUID(), nullable=True),
        sa.Column(
            "status",
            practice_session_status,
            nullable=False,
            server_default="ACTIVE",
        ),
        sa.Column("title", sa.String(length=255), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("abandoned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "title IS NULL OR length(trim(title)) > 0",
            name="ck_practice_sessions_title_not_empty",
        ),
        sa.CheckConstraint(
            "completed_at IS NULL OR completed_at >= started_at",
            name="ck_practice_sessions_completed_after_started",
        ),
        sa.CheckConstraint(
            "abandoned_at IS NULL OR abandoned_at >= started_at",
            name="ck_practice_sessions_abandoned_after_started",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["discipline_id"], ["engineering_disciplines.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(["subject_id"], ["subjects.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["topic_id"], ["topics.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["learning_objective_id"],
            ["learning_objectives.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "id",
            "user_id",
            name="uq_practice_sessions_id_user_id",
        ),
    )
    op.create_index(
        "ix_practice_sessions_user_status",
        "practice_sessions",
        ["user_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_practice_sessions_user_created",
        "practice_sessions",
        ["user_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_practice_sessions_discipline_id",
        "practice_sessions",
        ["discipline_id"],
        unique=False,
    )
    op.create_index(
        "ix_practice_sessions_subject_id",
        "practice_sessions",
        ["subject_id"],
        unique=False,
    )
    op.create_index(
        "ix_practice_sessions_topic_id",
        "practice_sessions",
        ["topic_id"],
        unique=False,
    )
    op.create_index(
        "ix_practice_sessions_lo_id",
        "practice_sessions",
        ["learning_objective_id"],
        unique=False,
    )

    # 3. practice_session_items
    op.create_table(
        "practice_session_items",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("session_id", sa.UUID(), nullable=False),
        sa.Column("practice_item_id", sa.UUID(), nullable=False),
        sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "order_index >= 0",
            name="ck_practice_session_items_order_non_negative",
        ),
        sa.ForeignKeyConstraint(
            ["session_id"], ["practice_sessions.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["practice_item_id"], ["practice_items.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "session_id",
            "practice_item_id",
            name="uq_practice_session_items_session_item",
        ),
        sa.UniqueConstraint(
            "session_id",
            "order_index",
            name="uq_practice_session_items_session_order",
        ),
    )
    op.create_index(
        "ix_practice_session_items_item_id",
        "practice_session_items",
        ["practice_item_id"],
        unique=False,
    )

    # 4. practice_attempts
    op.create_table(
        "practice_attempts",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("session_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("practice_item_id", sa.UUID(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            practice_attempt_status,
            nullable=False,
            server_default="EVALUATED",
        ),
        sa.Column(
            "response_payload",
            json_type,
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column("idempotency_key", sa.String(length=100), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "attempt_number >= 1",
            name="ck_practice_attempts_attempt_number_positive",
        ),
        sa.CheckConstraint(
            "idempotency_key IS NULL OR length(trim(idempotency_key)) > 0",
            name="ck_practice_attempts_idempotency_key_not_empty",
        ),
        sa.ForeignKeyConstraint(
            ["session_id", "user_id"],
            ["practice_sessions.id", "practice_sessions.user_id"],
            name="fk_practice_attempts_session_user",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["session_id", "practice_item_id"],
            [
                "practice_session_items.session_id",
                "practice_session_items.practice_item_id",
            ],
            name="fk_practice_attempts_session_item",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["practice_item_id"],
            ["practice_items.id"],
            name="fk_practice_attempts_practice_item",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_practice_attempts_user",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "session_id",
            "practice_item_id",
            "attempt_number",
            name="uq_practice_attempts_session_item_attempt_no",
        ),
    )
    op.create_index(
        "uq_practice_attempts_idempotency",
        "practice_attempts",
        ["session_id", "practice_item_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
        sqlite_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ix_practice_attempts_user_submitted",
        "practice_attempts",
        ["user_id", "submitted_at"],
        unique=False,
    )
    op.create_index(
        "ix_practice_attempts_item_id",
        "practice_attempts",
        ["practice_item_id"],
        unique=False,
    )

    # 5. practice_evaluations
    op.create_table(
        "practice_evaluations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("attempt_id", sa.UUID(), nullable=False),
        sa.Column("outcome", practice_outcome, nullable=False),
        sa.Column("is_objectively_evaluable", sa.Boolean(), nullable=False),
        sa.Column("counts_toward_practice_accuracy", sa.Boolean(), nullable=False),
        sa.Column("evaluator_version", sa.String(length=50), nullable=False),
        sa.Column("feedback_summary", sa.Text(), nullable=False),
        sa.Column(
            "feedback_details",
            json_type,
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "is_objectively_evaluable = counts_toward_practice_accuracy",
            name="ck_practice_evaluations_flags_consistent",
        ),
        sa.CheckConstraint(
            "(outcome = 'SELF_COMPLETED' AND is_objectively_evaluable = false) "
            "OR (outcome IN ('CORRECT', 'PARTIALLY_CORRECT', 'INCORRECT') AND is_objectively_evaluable = true)",
            name="ck_practice_evaluations_outcome_flags_match",
        ),
        sa.CheckConstraint(
            "length(trim(evaluator_version)) > 0",
            name="ck_practice_evaluations_evaluator_version_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(feedback_summary)) > 0",
            name="ck_practice_evaluations_feedback_summary_not_empty",
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id"], ["practice_attempts.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("attempt_id", name="uq_practice_evaluations_attempt_id"),
    )
    op.create_index(
        "ix_practice_evaluations_outcome",
        "practice_evaluations",
        ["outcome"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_practice_evaluations_outcome", table_name="practice_evaluations")
    op.drop_table("practice_evaluations")

    op.drop_index("ix_practice_attempts_item_id", table_name="practice_attempts")
    op.drop_index("ix_practice_attempts_user_submitted", table_name="practice_attempts")
    op.drop_index("uq_practice_attempts_idempotency", table_name="practice_attempts")
    op.drop_table("practice_attempts")

    op.drop_index(
        "ix_practice_session_items_item_id", table_name="practice_session_items"
    )
    op.drop_table("practice_session_items")

    op.drop_index("ix_practice_sessions_lo_id", table_name="practice_sessions")
    op.drop_index("ix_practice_sessions_topic_id", table_name="practice_sessions")
    op.drop_index("ix_practice_sessions_subject_id", table_name="practice_sessions")
    op.drop_index("ix_practice_sessions_discipline_id", table_name="practice_sessions")
    op.drop_index("ix_practice_sessions_user_created", table_name="practice_sessions")
    op.drop_index("ix_practice_sessions_user_status", table_name="practice_sessions")
    op.drop_table("practice_sessions")

    op.drop_index("ix_practice_items_question_type_status", table_name="practice_items")
    op.drop_index("ix_practice_items_lo_status", table_name="practice_items")
    op.drop_index("ix_practice_items_topic_status", table_name="practice_items")
    op.drop_index("ix_practice_items_status", table_name="practice_items")
    op.drop_table("practice_items")

    sa.Enum(name="practice_outcome").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="practice_attempt_status").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="practice_session_status").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="practice_question_type").drop(op.get_bind(), checkfirst=True)
