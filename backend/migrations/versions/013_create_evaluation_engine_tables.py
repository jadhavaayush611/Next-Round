"""Create evaluation runs, task evaluations, criterion evaluations, and manual review tables

Revision ID: 013_create_evaluation_engine_tables
Revises: 012_create_assessment_attempts_and_submissions_tables
Create Date: 2026-11-22 20:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "013_create_evaluation_engine_tables"
down_revision: str | None = "012_create_assessment_attempts_and_submissions_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Enums
    evaluation_run_status = sa.Enum(
        "PENDING",
        "RUNNING",
        "AWAITING_MANUAL_REVIEW",
        "COMPLETED",
        "FAILED",
        "CANCELLED",
        name="evaluation_run_status",
    )
    participation_status = sa.Enum(
        "ATTEMPTED",
        "UNATTEMPTED",
        name="participation_status",
    )
    review_assignment_status = sa.Enum(
        "UNASSIGNED",
        "IN_REVIEW",
        "FINALIZED",
        name="review_assignment_status",
    )
    criterion_determination = sa.Enum(
        "MET",
        "PARTIALLY_MET",
        "NOT_MET",
        "NOT_EVALUATED",
        "INCONCLUSIVE",
        "NOT_APPLICABLE",
        name="criterion_determination",
    )
    manual_review_status = sa.Enum(
        "DRAFT",
        "SUBMITTED",
        name="manual_review_status",
    )
    json_type = sa.JSON().with_variant(postgresql.JSONB, "postgresql")

    # 2. Create evaluation_runs table
    op.create_table(
        "evaluation_runs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("attempt_id", sa.UUID(), nullable=False),
        sa.Column("assessment_definition_id", sa.UUID(), nullable=False),
        sa.Column("run_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "status",
            evaluation_run_status,
            nullable=False,
            server_default="PENDING",
        ),
        sa.Column("evaluator_name", sa.String(length=100), nullable=False),
        sa.Column("evaluator_version", sa.String(length=50), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("rubric_snapshot_hash", sa.String(length=64), nullable=False),
        sa.Column("submission_snapshot_hash", sa.String(length=64), nullable=False),
        sa.Column("worker_id", sa.String(length=100), nullable=True),
        sa.Column("lease_token", sa.UUID(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "delivery_attempts", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column(
            "max_delivery_attempts",
            sa.Integer(),
            nullable=False,
            server_default="3",
        ),
        sa.Column("backoff_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("error_details", json_type, nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_evaluation_runs"),
        sa.UniqueConstraint(
            "id",
            "attempt_id",
            "assessment_definition_id",
            name="uq_evaluation_runs_id_attempt_def",
        ),
        sa.UniqueConstraint(
            "attempt_id",
            "run_number",
            name="uq_evaluation_runs_attempt_run_no",
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id", "assessment_definition_id"],
            [
                "assessment_attempts.id",
                "assessment_attempts.assessment_definition_id",
            ],
            name="fk_evaluation_runs_attempt_def",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "run_number >= 1",
            name="ck_evaluation_runs_run_number_positive",
        ),
        sa.CheckConstraint(
            "delivery_attempts >= 0",
            name="ck_evaluation_runs_delivery_attempts_non_negative",
        ),
    )
    op.create_index(
        "ix_evaluation_runs_attempt_id",
        "evaluation_runs",
        ["attempt_id"],
        unique=False,
    )
    op.create_index(
        "ix_evaluation_runs_queue",
        "evaluation_runs",
        ["status", "backoff_until", "delivery_attempts"],
        unique=False,
    )
    op.create_index(
        "ix_evaluation_runs_lease",
        "evaluation_runs",
        ["lease_token"],
        unique=False,
    )

    # 3. Create task_evaluations table
    evaluation_mode = sa.Enum(
        "AUTOMATED",
        "RUBRIC_MANUAL",
        "RUBRIC_SEMI_AUTOMATED",
        name="evaluation_mode",
        create_type=False,
    )
    op.create_table(
        "task_evaluations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("evaluation_run_id", sa.UUID(), nullable=False),
        sa.Column("attempt_id", sa.UUID(), nullable=False),
        sa.Column("task_id", sa.UUID(), nullable=False),
        sa.Column("assessment_definition_id", sa.UUID(), nullable=False),
        sa.Column(
            "participation_status",
            participation_status,
            nullable=False,
            server_default="ATTEMPTED",
        ),
        sa.Column(
            "evaluation_mode",
            evaluation_mode,
            nullable=False,
        ),
        sa.Column(
            "is_automated_complete",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "is_manual_complete",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("task_payload_snapshot", json_type, nullable=False),
        sa.Column("rubric_criteria_snapshot", json_type, nullable=False),
        sa.Column("rubric_metadata_snapshot", json_type, nullable=False),
        sa.Column("submission_payload_snapshot", json_type, nullable=False),
        sa.Column("evaluator_version", sa.String(length=50), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("assigned_reviewer_id", sa.UUID(), nullable=True),
        sa.Column(
            "assignment_status",
            review_assignment_status,
            nullable=False,
            server_default="UNASSIGNED",
        ),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_task_evaluations"),
        sa.UniqueConstraint(
            "evaluation_run_id",
            "task_id",
            name="uq_task_evaluations_run_task",
        ),
        sa.UniqueConstraint(
            "id",
            "task_id",
            name="uq_task_evaluations_id_task",
        ),
        sa.ForeignKeyConstraint(
            ["evaluation_run_id", "attempt_id", "assessment_definition_id"],
            [
                "evaluation_runs.id",
                "evaluation_runs.attempt_id",
                "evaluation_runs.assessment_definition_id",
            ],
            name="fk_task_evaluations_run",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id", "task_id"],
            [
                "task_submissions.attempt_id",
                "task_submissions.task_id",
            ],
            name="fk_task_evaluations_submission",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["task_id", "assessment_definition_id"],
            [
                "assessment_tasks.id",
                "assessment_tasks.assessment_definition_id",
            ],
            name="fk_task_evaluations_task",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["assigned_reviewer_id"],
            ["users.id"],
            name="fk_task_evaluations_reviewer",
            ondelete="SET NULL",
        ),
    )
    op.create_index(
        "ix_task_evaluations_run_id",
        "task_evaluations",
        ["evaluation_run_id"],
        unique=False,
    )
    op.create_index(
        "ix_task_evaluations_task_id",
        "task_evaluations",
        ["task_id"],
        unique=False,
    )
    op.create_index(
        "ix_task_evaluations_assigned_reviewer",
        "task_evaluations",
        ["assigned_reviewer_id"],
        unique=False,
    )

    # 4. Create criterion_evaluations table
    op.create_table(
        "criterion_evaluations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("task_evaluation_id", sa.UUID(), nullable=False),
        sa.Column("criterion_id", sa.String(length=100), nullable=False),
        sa.Column(
            "determination",
            criterion_determination,
            nullable=False,
        ),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column(
            "observed_facts",
            json_type,
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column(
            "is_final",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_criterion_evaluations"),
        sa.UniqueConstraint(
            "task_evaluation_id",
            "criterion_id",
            name="uq_criterion_evaluations_task_criterion",
        ),
        sa.ForeignKeyConstraint(
            ["task_evaluation_id"],
            ["task_evaluations.id"],
            name="fk_criterion_evaluations_task_evaluation",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "length(trim(criterion_id)) > 0",
            name="ck_criterion_evaluations_criterion_id_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(rationale)) > 0",
            name="ck_criterion_evaluations_rationale_not_empty",
        ),
    )
    op.create_index(
        "ix_criterion_evaluations_task_eval_id",
        "criterion_evaluations",
        ["task_evaluation_id"],
        unique=False,
    )

    # 5. Create manual_reviews table
    op.create_table(
        "manual_reviews",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("task_evaluation_id", sa.UUID(), nullable=False),
        sa.Column("reviewer_id", sa.UUID(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "status",
            manual_review_status,
            nullable=False,
            server_default="DRAFT",
        ),
        sa.Column("candidate_feedback", sa.Text(), nullable=True),
        sa.Column("internal_notes", sa.Text(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_manual_reviews"),
        sa.UniqueConstraint(
            "task_evaluation_id",
            "reviewer_id",
            "revision",
            name="uq_manual_reviews_task_reviewer_revision",
        ),
        sa.ForeignKeyConstraint(
            ["task_evaluation_id"],
            ["task_evaluations.id"],
            name="fk_manual_reviews_task_evaluation",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["reviewer_id"],
            ["users.id"],
            name="fk_manual_reviews_reviewer",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "revision >= 1",
            name="ck_manual_reviews_revision_positive",
        ),
        sa.CheckConstraint(
            "status != 'SUBMITTED' OR submitted_at IS NOT NULL",
            name="ck_manual_reviews_submitted_timestamp",
        ),
    )
    op.create_index(
        "ix_manual_reviews_task_evaluation_id",
        "manual_reviews",
        ["task_evaluation_id"],
        unique=False,
    )
    op.create_index(
        "ix_manual_reviews_reviewer_id",
        "manual_reviews",
        ["reviewer_id"],
        unique=False,
    )
    op.create_index(
        "uq_one_active_draft_per_task_eval_reviewer",
        "manual_reviews",
        ["task_evaluation_id", "reviewer_id"],
        unique=True,
        postgresql_where=sa.text("status = 'DRAFT'"),
        sqlite_where=sa.text("status = 'DRAFT'"),
    )

    # 6. Create manual_criterion_reviews table
    op.create_table(
        "manual_criterion_reviews",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("manual_review_id", sa.UUID(), nullable=False),
        sa.Column("criterion_id", sa.String(length=100), nullable=False),
        sa.Column(
            "determination",
            criterion_determination,
            nullable=False,
        ),
        sa.Column("reviewer_comments", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_manual_criterion_reviews"),
        sa.UniqueConstraint(
            "manual_review_id",
            "criterion_id",
            name="uq_manual_criterion_reviews_review_criterion",
        ),
        sa.ForeignKeyConstraint(
            ["manual_review_id"],
            ["manual_reviews.id"],
            name="fk_manual_criterion_reviews_manual_review",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "length(trim(criterion_id)) > 0",
            name="ck_manual_criterion_reviews_criterion_id_not_empty",
        ),
    )
    op.create_index(
        "ix_manual_criterion_reviews_review_id",
        "manual_criterion_reviews",
        ["manual_review_id"],
        unique=False,
    )


def downgrade() -> None:
    # 1. Drop tables in reverse topological order
    op.drop_index(
        "ix_manual_criterion_reviews_review_id",
        table_name="manual_criterion_reviews",
    )
    op.drop_table("manual_criterion_reviews")

    op.drop_index(
        "uq_one_active_draft_per_task_eval_reviewer",
        table_name="manual_reviews",
    )
    op.drop_index("ix_manual_reviews_reviewer_id", table_name="manual_reviews")
    op.drop_index("ix_manual_reviews_task_evaluation_id", table_name="manual_reviews")
    op.drop_table("manual_reviews")

    op.drop_index(
        "ix_criterion_evaluations_task_eval_id",
        table_name="criterion_evaluations",
    )
    op.drop_table("criterion_evaluations")

    op.drop_index(
        "ix_task_evaluations_assigned_reviewer", table_name="task_evaluations"
    )
    op.drop_index("ix_task_evaluations_task_id", table_name="task_evaluations")
    op.drop_index("ix_task_evaluations_run_id", table_name="task_evaluations")
    op.drop_table("task_evaluations")

    op.drop_index("ix_evaluation_runs_lease", table_name="evaluation_runs")
    op.drop_index("ix_evaluation_runs_queue", table_name="evaluation_runs")
    op.drop_index("ix_evaluation_runs_attempt_id", table_name="evaluation_runs")
    op.drop_table("evaluation_runs")

    # 2. Drop enums
    manual_review_status = sa.Enum(
        "DRAFT",
        "SUBMITTED",
        name="manual_review_status",
    )
    manual_review_status.drop(op.get_bind(), checkfirst=True)

    criterion_determination = sa.Enum(
        "MET",
        "PARTIALLY_MET",
        "NOT_MET",
        "NOT_EVALUATED",
        "INCONCLUSIVE",
        "NOT_APPLICABLE",
        name="criterion_determination",
    )
    criterion_determination.drop(op.get_bind(), checkfirst=True)

    review_assignment_status = sa.Enum(
        "UNASSIGNED",
        "IN_REVIEW",
        "FINALIZED",
        name="review_assignment_status",
    )
    review_assignment_status.drop(op.get_bind(), checkfirst=True)

    participation_status = sa.Enum(
        "ATTEMPTED",
        "UNATTEMPTED",
        name="participation_status",
    )
    participation_status.drop(op.get_bind(), checkfirst=True)

    evaluation_run_status = sa.Enum(
        "PENDING",
        "RUNNING",
        "AWAITING_MANUAL_REVIEW",
        "COMPLETED",
        "FAILED",
        "CANCELLED",
        name="evaluation_run_status",
    )
    evaluation_run_status.drop(op.get_bind(), checkfirst=True)
