import enum
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from app.db.session import Base
from app.models.evaluation_rubric import EvaluationMode

if TYPE_CHECKING:
    from app.models.assessment_attempt import AssessmentAttempt
    from app.models.assessment_task import AssessmentTask
    from app.models.task_submission import TaskSubmission
    from app.models.user import User


class EvaluationRunStatus(enum.StrEnum):
    """Lifecycle states of a background assessment evaluation run."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    AWAITING_MANUAL_REVIEW = "AWAITING_MANUAL_REVIEW"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class ParticipationStatus(enum.StrEnum):
    """Candidate participation status for an individual task."""

    ATTEMPTED = "ATTEMPTED"
    UNATTEMPTED = "UNATTEMPTED"


class ReviewAssignmentStatus(enum.StrEnum):
    """Human review assignment status for a task evaluation."""

    UNASSIGNED = "UNASSIGNED"
    IN_REVIEW = "IN_REVIEW"
    FINALIZED = "FINALIZED"


class CriterionDetermination(enum.StrEnum):
    """Qualitative determination outcome for an individual rubric criterion."""

    MET = "MET"
    PARTIALLY_MET = "PARTIALLY_MET"
    NOT_MET = "NOT_MET"
    NOT_EVALUATED = "NOT_EVALUATED"
    INCONCLUSIVE = "INCONCLUSIVE"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class ManualReviewStatus(enum.StrEnum):
    """Lifecycle status of a human reviewer submission."""

    DRAFT = "DRAFT"
    SUBMITTED = "SUBMITTED"


class EvaluationRun(Base):
    """
    Durable work item and domain execution record for evaluating an assessment attempt.
    Tracks worker leasing with fencing tokens, bounded delivery retries, and overall status.

    Invariants:
    - attempt_id and assessment_definition_id must match the parent AssessmentAttempt.
    - Sequential run_number is positive and unique per attempt.
    - lease_token changes upon each claim or reclaim, preventing stale worker writes.
    - delivery_attempts is non-negative and bounded by max_delivery_attempts.
    """

    __tablename__ = "evaluation_runs"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "attempt_id",
            "assessment_definition_id",
            name="uq_evaluation_runs_id_attempt_def",
        ),
        UniqueConstraint(
            "attempt_id",
            "run_number",
            name="uq_evaluation_runs_attempt_run_no",
        ),
        ForeignKeyConstraint(
            ["attempt_id", "assessment_definition_id"],
            [
                "assessment_attempts.id",
                "assessment_attempts.assessment_definition_id",
            ],
            name="fk_evaluation_runs_attempt_def",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "run_number >= 1",
            name="ck_evaluation_runs_run_number_positive",
        ),
        CheckConstraint(
            "delivery_attempts >= 0",
            name="ck_evaluation_runs_delivery_attempts_non_negative",
        ),
        Index("ix_evaluation_runs_attempt_id", "attempt_id"),
        Index(
            "ix_evaluation_runs_queue",
            "status",
            "backoff_until",
            "delivery_attempts",
        ),
        Index("ix_evaluation_runs_lease", "lease_token"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    attempt_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    assessment_definition_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    run_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[EvaluationRunStatus] = mapped_column(
        Enum(EvaluationRunStatus, name="evaluation_run_status"),
        nullable=False,
        default=EvaluationRunStatus.PENDING,
    )
    evaluator_name: Mapped[str] = mapped_column(String(100), nullable=False)
    evaluator_version: Mapped[str] = mapped_column(String(50), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    rubric_snapshot_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    submission_snapshot_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    # Worker lease and delivery metadata
    worker_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    delivery_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_delivery_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=3
    )
    backoff_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_details: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(postgresql.JSONB, "postgresql"),
        nullable=True,
    )

    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    attempt: Mapped["AssessmentAttempt"] = relationship(
        "AssessmentAttempt",
        back_populates="evaluation_runs",
    )
    task_evaluations: Mapped[list["TaskEvaluation"]] = relationship(
        "TaskEvaluation",
        back_populates="evaluation_run",
        cascade="all, delete-orphan",
    )


class TaskEvaluation(Base):
    """
    Per-task outcome within an EvaluationRun.
    Stores immutable copies of the task definition, rubric criteria, private metadata,
    and candidate submission payloads as exact snapshots for absolute reproducibility.

    Invariants:
    - Matches EvaluationRun's attempt_id and assessment_definition_id.
    - References the exact TaskSubmission for the task and attempt.
    - Stores immutable evaluation input snapshots.
    """

    __tablename__ = "task_evaluations"
    __table_args__ = (
        UniqueConstraint(
            "evaluation_run_id",
            "task_id",
            name="uq_task_evaluations_run_task",
        ),
        UniqueConstraint(
            "id",
            "task_id",
            name="uq_task_evaluations_id_task",
        ),
        ForeignKeyConstraint(
            ["evaluation_run_id", "attempt_id", "assessment_definition_id"],
            [
                "evaluation_runs.id",
                "evaluation_runs.attempt_id",
                "evaluation_runs.assessment_definition_id",
            ],
            name="fk_task_evaluations_run",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["attempt_id", "task_id"],
            [
                "task_submissions.attempt_id",
                "task_submissions.task_id",
            ],
            name="fk_task_evaluations_submission",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["task_id", "assessment_definition_id"],
            [
                "assessment_tasks.id",
                "assessment_tasks.assessment_definition_id",
            ],
            name="fk_task_evaluations_task",
            ondelete="RESTRICT",
        ),
        Index("ix_task_evaluations_run_id", "evaluation_run_id"),
        Index("ix_task_evaluations_task_id", "task_id"),
        Index("ix_task_evaluations_assigned_reviewer", "assigned_reviewer_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    evaluation_run_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    attempt_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    task_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    assessment_definition_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    participation_status: Mapped[ParticipationStatus] = mapped_column(
        Enum(ParticipationStatus, name="participation_status"),
        nullable=False,
        default=ParticipationStatus.ATTEMPTED,
    )
    evaluation_mode: Mapped[EvaluationMode] = mapped_column(
        Enum(EvaluationMode, name="evaluation_mode"),
        nullable=False,
    )
    is_automated_complete: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    is_manual_complete: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )

    # Immutable per-task evaluation input snapshots
    task_payload_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(postgresql.JSONB, "postgresql"),
        nullable=False,
    )
    rubric_criteria_snapshot: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(postgresql.JSONB, "postgresql"),
        nullable=False,
    )
    rubric_metadata_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(postgresql.JSONB, "postgresql"),
        nullable=False,
    )
    submission_payload_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(postgresql.JSONB, "postgresql"),
        nullable=False,
    )
    evaluator_version: Mapped[str] = mapped_column(String(50), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    # Review assignment
    assigned_reviewer_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    assignment_status: Mapped[ReviewAssignmentStatus] = mapped_column(
        Enum(ReviewAssignmentStatus, name="review_assignment_status"),
        nullable=False,
        default=ReviewAssignmentStatus.UNASSIGNED,
    )
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    evaluation_run: Mapped["EvaluationRun"] = relationship(
        "EvaluationRun", back_populates="task_evaluations"
    )
    submission: Mapped["TaskSubmission"] = relationship(
        "TaskSubmission",
        back_populates="task_evaluations",
        foreign_keys=[attempt_id, task_id],
        overlaps="evaluation_run,task,task_evaluations",
    )
    task: Mapped["AssessmentTask"] = relationship(
        "AssessmentTask",
        back_populates="task_evaluations",
        foreign_keys=[task_id, assessment_definition_id],
        overlaps="evaluation_run,submission,task_evaluations",
    )
    assigned_reviewer: Mapped["User | None"] = relationship("User")
    criterion_evaluations: Mapped[list["CriterionEvaluation"]] = relationship(
        "CriterionEvaluation",
        back_populates="task_evaluation",
        cascade="all, delete-orphan",
    )
    manual_reviews: Mapped[list["ManualReview"]] = relationship(
        "ManualReview",
        back_populates="task_evaluation",
        passive_deletes="all",
        order_by="ManualReview.revision",
    )


class CriterionEvaluation(Base):
    """
    Qualitative determination outcome for a specific rubric criterion.
    Represents published, finalized evaluation decisions without arbitrary scoring percentages.

    Invariants:
    - Unique criterion_id per task_evaluation.
    - Explicit determination: MET, PARTIALLY_MET, NOT_MET, NOT_EVALUATED, INCONCLUSIVE, NOT_APPLICABLE.
    - rationale must be non-empty.
    """

    __tablename__ = "criterion_evaluations"
    __table_args__ = (
        UniqueConstraint(
            "task_evaluation_id",
            "criterion_id",
            name="uq_criterion_evaluations_task_criterion",
        ),
        ForeignKeyConstraint(
            ["task_evaluation_id"],
            ["task_evaluations.id"],
            name="fk_criterion_evaluations_task_evaluation",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "length(trim(criterion_id)) > 0",
            name="ck_criterion_evaluations_criterion_id_not_empty",
        ),
        CheckConstraint(
            "length(trim(rationale)) > 0",
            name="ck_criterion_evaluations_rationale_not_empty",
        ),
        Index("ix_criterion_evaluations_task_eval_id", "task_evaluation_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    task_evaluation_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    criterion_id: Mapped[str] = mapped_column(String(100), nullable=False)
    determination: Mapped[CriterionDetermination] = mapped_column(
        Enum(CriterionDetermination, name="criterion_determination"),
        nullable=False,
    )
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    observed_facts: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(postgresql.JSONB, "postgresql"),
        default=dict,
        nullable=False,
    )
    is_final: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    task_evaluation: Mapped["TaskEvaluation"] = relationship(
        "TaskEvaluation", back_populates="criterion_evaluations"
    )


class ManualReview(Base):
    """
    Human reviewer grading record for a task evaluation.
    Preserves revision history without overwriting prior submitted reviews.

    Invariants:
    - (task_evaluation_id, reviewer_id, revision) is unique.
    - revision is positive.
    - submitted_at is populated when status is SUBMITTED.
    - ON DELETE RESTRICT on task_evaluation protects review history.
    """

    __tablename__ = "manual_reviews"
    __table_args__ = (
        UniqueConstraint(
            "task_evaluation_id",
            "reviewer_id",
            "revision",
            name="uq_manual_reviews_task_reviewer_revision",
        ),
        ForeignKeyConstraint(
            ["task_evaluation_id"],
            ["task_evaluations.id"],
            name="fk_manual_reviews_task_evaluation",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["reviewer_id"],
            ["users.id"],
            name="fk_manual_reviews_reviewer",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "revision >= 1",
            name="ck_manual_reviews_revision_positive",
        ),
        CheckConstraint(
            "status != 'SUBMITTED' OR submitted_at IS NOT NULL",
            name="ck_manual_reviews_submitted_timestamp",
        ),
        Index(
            "uq_one_active_draft_per_task_eval_reviewer",
            "task_evaluation_id",
            "reviewer_id",
            unique=True,
            postgresql_where=text("status = 'DRAFT'"),
            sqlite_where=text("status = 'DRAFT'"),
        ),
        Index("ix_manual_reviews_task_evaluation_id", "task_evaluation_id"),
        Index("ix_manual_reviews_reviewer_id", "reviewer_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    task_evaluation_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    reviewer_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[ManualReviewStatus] = mapped_column(
        Enum(ManualReviewStatus, name="manual_review_status"),
        nullable=False,
        default=ManualReviewStatus.DRAFT,
    )
    candidate_feedback: Mapped[str | None] = mapped_column(Text, nullable=True)
    internal_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    task_evaluation: Mapped["TaskEvaluation"] = relationship(
        "TaskEvaluation", back_populates="manual_reviews"
    )
    reviewer: Mapped["User"] = relationship("User", back_populates="manual_reviews")
    criterion_reviews: Mapped[list["ManualCriterionReview"]] = relationship(
        "ManualCriterionReview",
        back_populates="manual_review",
        cascade="all, delete-orphan",
    )


class ManualCriterionReview(Base):
    """
    Explicit relational record of an individual criterion decision by a human reviewer.
    Supports draft and submitted decisions per criterion within a manual review revision.

    Invariants:
    - (manual_review_id, criterion_id) is unique.
    - criterion_id must be non-empty.
    """

    __tablename__ = "manual_criterion_reviews"
    __table_args__ = (
        UniqueConstraint(
            "manual_review_id",
            "criterion_id",
            name="uq_manual_criterion_reviews_review_criterion",
        ),
        ForeignKeyConstraint(
            ["manual_review_id"],
            ["manual_reviews.id"],
            name="fk_manual_criterion_reviews_manual_review",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "length(trim(criterion_id)) > 0",
            name="ck_manual_criterion_reviews_criterion_id_not_empty",
        ),
        Index("ix_manual_criterion_reviews_review_id", "manual_review_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    manual_review_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    criterion_id: Mapped[str] = mapped_column(String(100), nullable=False)
    determination: Mapped[CriterionDetermination] = mapped_column(
        Enum(CriterionDetermination, name="criterion_determination"),
        nullable=False,
    )
    reviewer_comments: Mapped[str] = mapped_column(Text, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    manual_review: Mapped["ManualReview"] = relationship(
        "ManualReview", back_populates="criterion_reviews"
    )
