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
from app.models.learning_content import ContentStatus, LearningDifficulty

if TYPE_CHECKING:
    from app.models.taxonomy import (
        EngineeringDiscipline,
        LearningObjective,
        Subject,
        Topic,
    )
    from app.models.user import User


class PracticeQuestionType(enum.StrEnum):
    """Supported synchronous question types in the Practice Engine."""

    MCQ = "MCQ"
    NUMERICAL = "NUMERICAL"
    SELF_ASSESSED = "SELF_ASSESSED"


class PracticeSessionStatus(enum.StrEnum):
    """Lifecycle states of a candidate-owned PracticeSession."""

    ACTIVE = "ACTIVE"
    COMPLETED = "COMPLETED"
    ABANDONED = "ABANDONED"


class PracticeAttemptStatus(enum.StrEnum):
    """Synchronous attempt lifecycle status for PracticeAttempt."""

    EVALUATED = "EVALUATED"


class PracticeOutcome(enum.StrEnum):
    """Deterministic evaluation outcome for a PracticeEvaluation."""

    CORRECT = "CORRECT"
    PARTIALLY_CORRECT = "PARTIALLY_CORRECT"
    INCORRECT = "INCORRECT"
    SELF_COMPLETED = "SELF_COMPLETED"


class PracticeItem(Base):
    """
    Versioned, taxonomy-linked practice item in the isolated Practice Engine.

    Invariants:
    - Unique (identifier, version) with positive version >= 1.
    - PUBLISHED and ARCHIVED versions are strictly immutable (enforced by service layer).
    - Optional learning_objective_id must belong to topic_id (enforced by service layer).
    - evaluator_config and explanation_markdown are private authoring/evaluator fields.
    - Practice items and attempts never create formal assessment or evidence records.
    """

    __tablename__ = "practice_items"
    __table_args__ = (
        UniqueConstraint(
            "identifier",
            "version",
            name="uq_practice_items_identifier_version",
        ),
        CheckConstraint(
            "length(trim(identifier)) > 0",
            name="ck_practice_items_identifier_not_empty",
        ),
        CheckConstraint(
            "identifier = lower(trim(identifier))",
            name="ck_practice_items_identifier_lowercase",
        ),
        CheckConstraint(
            "version >= 1",
            name="ck_practice_items_version_positive",
        ),
        CheckConstraint(
            "length(trim(title)) > 0",
            name="ck_practice_items_title_not_empty",
        ),
        CheckConstraint(
            "length(trim(prompt_markdown)) > 0",
            name="ck_practice_items_prompt_not_empty",
        ),
        CheckConstraint(
            "estimated_minutes IS NULL OR estimated_minutes > 0",
            name="ck_practice_items_estimated_minutes_positive",
        ),
        CheckConstraint(
            "length(content_hash) = 64",
            name="ck_practice_items_content_hash_len",
        ),
        Index("ix_practice_items_status", "status"),
        Index("ix_practice_items_topic_status", "topic_id", "status"),
        Index("ix_practice_items_lo_status", "learning_objective_id", "status"),
        Index("ix_practice_items_question_type_status", "question_type", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    identifier: Mapped[str] = mapped_column(String(100), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[ContentStatus] = mapped_column(
        Enum(
            ContentStatus,
            name="content_status",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=ContentStatus.DRAFT,
    )
    topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("topics.id", ondelete="RESTRICT"),
        nullable=False,
    )
    learning_objective_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("learning_objectives.id", ondelete="RESTRICT"),
        nullable=True,
    )
    question_type: Mapped[PracticeQuestionType] = mapped_column(
        Enum(
            PracticeQuestionType,
            name="practice_question_type",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    prompt_markdown: Mapped[str] = mapped_column(Text, nullable=False)
    hint_markdown: Mapped[str | None] = mapped_column(Text, nullable=True)
    difficulty: Mapped[LearningDifficulty] = mapped_column(
        Enum(
            LearningDifficulty,
            name="learning_difficulty",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    estimated_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    candidate_payload: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(postgresql.JSONB, "postgresql"),
        default=dict,
        nullable=False,
    )
    evaluator_config: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(postgresql.JSONB, "postgresql"),
        default=dict,
        nullable=False,
    )
    explanation_markdown: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    archived_at: Mapped[datetime | None] = mapped_column(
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
    topic: Mapped["Topic"] = relationship("Topic")
    learning_objective: Mapped["LearningObjective | None"] = relationship(
        "LearningObjective"
    )
    author: Mapped["User | None"] = relationship("User")


class PracticeSession(Base):
    """
    Candidate-owned practice session with optional taxonomy context.
    Independent of CandidateTarget and placement targeting.

    Note:
    - A COMPLETED session indicates the candidate explicitly finished it;
      it does not imply all pinned items were attempted or mastered.
    """

    __tablename__ = "practice_sessions"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "user_id",
            name="uq_practice_sessions_id_user_id",
        ),
        CheckConstraint(
            "title IS NULL OR length(trim(title)) > 0",
            name="ck_practice_sessions_title_not_empty",
        ),
        CheckConstraint(
            "completed_at IS NULL OR completed_at >= started_at",
            name="ck_practice_sessions_completed_after_started",
        ),
        CheckConstraint(
            "abandoned_at IS NULL OR abandoned_at >= started_at",
            name="ck_practice_sessions_abandoned_after_started",
        ),
        Index("ix_practice_sessions_user_status", "user_id", "status"),
        Index("ix_practice_sessions_user_created", "user_id", "created_at"),
        Index("ix_practice_sessions_discipline_id", "discipline_id"),
        Index("ix_practice_sessions_subject_id", "subject_id"),
        Index("ix_practice_sessions_topic_id", "topic_id"),
        Index("ix_practice_sessions_lo_id", "learning_objective_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    discipline_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("engineering_disciplines.id", ondelete="RESTRICT"),
        nullable=True,
    )
    subject_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("subjects.id", ondelete="RESTRICT"),
        nullable=True,
    )
    topic_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("topics.id", ondelete="RESTRICT"),
        nullable=True,
    )
    learning_objective_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("learning_objectives.id", ondelete="RESTRICT"),
        nullable=True,
    )
    status: Mapped[PracticeSessionStatus] = mapped_column(
        Enum(
            PracticeSessionStatus,
            name="practice_session_status",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=PracticeSessionStatus.ACTIVE,
    )
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    abandoned_at: Mapped[datetime | None] = mapped_column(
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
    user: Mapped["User"] = relationship("User")
    discipline: Mapped["EngineeringDiscipline | None"] = relationship(
        "EngineeringDiscipline"
    )
    subject: Mapped["Subject | None"] = relationship("Subject")
    topic: Mapped["Topic | None"] = relationship("Topic")
    learning_objective: Mapped["LearningObjective | None"] = relationship(
        "LearningObjective"
    )
    session_items: Mapped[list["PracticeSessionItem"]] = relationship(
        "PracticeSessionItem",
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="PracticeSessionItem.order_index.asc()",
    )
    attempts: Mapped[list["PracticeAttempt"]] = relationship(
        "PracticeAttempt",
        back_populates="session",
        cascade="all, delete-orphan",
        overlaps="session_item",
    )


class PracticeSessionItem(Base):
    """
    Pins an exact immutable PracticeItem version to a PracticeSession.
    Existing sessions retain their pinned item versions even if a newer version
    is published or the original item is archived.
    """

    __tablename__ = "practice_session_items"
    __table_args__ = (
        UniqueConstraint(
            "session_id",
            "practice_item_id",
            name="uq_practice_session_items_session_item",
        ),
        UniqueConstraint(
            "session_id",
            "order_index",
            name="uq_practice_session_items_session_order",
        ),
        CheckConstraint(
            "order_index >= 0",
            name="ck_practice_session_items_order_non_negative",
        ),
        Index("ix_practice_session_items_item_id", "practice_item_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("practice_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    practice_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("practice_items.id", ondelete="RESTRICT"),
        nullable=False,
    )
    order_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    session: Mapped["PracticeSession"] = relationship(
        "PracticeSession", back_populates="session_items"
    )
    practice_item: Mapped["PracticeItem"] = relationship("PracticeItem")


class PracticeAttempt(Base):
    """
    Candidate submission against a pinned PracticeItem within a PracticeSession.
    Synchronous evaluation produces EVALUATED status immediately.

    Database invariants:
    - Composite FK (session_id, user_id) -> practice_sessions(id, user_id) enforces
      owner consistency with the parent PracticeSession.
    - Composite FK (session_id, practice_item_id) -> practice_session_items(session_id, practice_item_id)
      enforces that the attempted item is pinned to the session.
    """

    __tablename__ = "practice_attempts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["session_id", "user_id"],
            ["practice_sessions.id", "practice_sessions.user_id"],
            name="fk_practice_attempts_session_user",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["session_id", "practice_item_id"],
            [
                "practice_session_items.session_id",
                "practice_session_items.practice_item_id",
            ],
            name="fk_practice_attempts_session_item",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["practice_item_id"],
            ["practice_items.id"],
            name="fk_practice_attempts_practice_item",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_practice_attempts_user",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "session_id",
            "practice_item_id",
            "attempt_number",
            name="uq_practice_attempts_session_item_attempt_no",
        ),
        CheckConstraint(
            "attempt_number >= 1",
            name="ck_practice_attempts_attempt_number_positive",
        ),
        CheckConstraint(
            "idempotency_key IS NULL OR length(trim(idempotency_key)) > 0",
            name="ck_practice_attempts_idempotency_key_not_empty",
        ),
        Index(
            "uq_practice_attempts_idempotency",
            "session_id",
            "practice_item_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("ix_practice_attempts_user_submitted", "user_id", "submitted_at"),
        Index("ix_practice_attempts_item_id", "practice_item_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    practice_item_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[PracticeAttemptStatus] = mapped_column(
        Enum(
            PracticeAttemptStatus,
            name="practice_attempt_status",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=PracticeAttemptStatus.EVALUATED,
    )
    response_payload: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(postgresql.JSONB, "postgresql"),
        default=dict,
        nullable=False,
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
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
    session: Mapped["PracticeSession"] = relationship(
        "PracticeSession",
        back_populates="attempts",
        overlaps="session_item",
    )
    session_item: Mapped["PracticeSessionItem"] = relationship(
        "PracticeSessionItem",
        foreign_keys="[PracticeAttempt.session_id, PracticeAttempt.practice_item_id]",
        overlaps="attempts,session",
    )
    practice_item: Mapped["PracticeItem"] = relationship(
        "PracticeItem",
        foreign_keys=[practice_item_id],
        overlaps="attempts,session,session_item",
    )
    user: Mapped["User"] = relationship(
        "User",
        foreign_keys=[user_id],
        overlaps="attempts,session",
    )
    evaluation: Mapped["PracticeEvaluation | None"] = relationship(
        "PracticeEvaluation",
        back_populates="attempt",
        uselist=False,
        cascade="all, delete-orphan",
    )


class PracticeEvaluation(Base):
    """
    One-to-one deterministic evaluation result for a PracticeAttempt.
    Never creates formal EvidenceItem, VerificationResult, or CandidateSkill records.
    """

    __tablename__ = "practice_evaluations"
    __table_args__ = (
        CheckConstraint(
            "is_objectively_evaluable = counts_toward_practice_accuracy",
            name="ck_practice_evaluations_flags_consistent",
        ),
        CheckConstraint(
            "(outcome = 'SELF_COMPLETED' AND is_objectively_evaluable = false) "
            "OR (outcome IN ('CORRECT', 'PARTIALLY_CORRECT', 'INCORRECT') AND is_objectively_evaluable = true)",
            name="ck_practice_evaluations_outcome_flags_match",
        ),
        CheckConstraint(
            "length(trim(evaluator_version)) > 0",
            name="ck_practice_evaluations_evaluator_version_not_empty",
        ),
        CheckConstraint(
            "length(trim(feedback_summary)) > 0",
            name="ck_practice_evaluations_feedback_summary_not_empty",
        ),
        Index("ix_practice_evaluations_outcome", "outcome"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    attempt_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("practice_attempts.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    outcome: Mapped[PracticeOutcome] = mapped_column(
        Enum(
            PracticeOutcome,
            name="practice_outcome",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    is_objectively_evaluable: Mapped[bool] = mapped_column(Boolean, nullable=False)
    counts_toward_practice_accuracy: Mapped[bool] = mapped_column(
        Boolean, nullable=False
    )
    evaluator_version: Mapped[str] = mapped_column(String(50), nullable=False)
    feedback_summary: Mapped[str] = mapped_column(Text, nullable=False)
    feedback_details: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(postgresql.JSONB, "postgresql"),
        default=dict,
        nullable=False,
    )
    evaluated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    attempt: Mapped["PracticeAttempt"] = relationship(
        "PracticeAttempt", back_populates="evaluation"
    )
