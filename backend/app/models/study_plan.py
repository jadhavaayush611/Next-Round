import enum
import uuid
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.session import Base

if TYPE_CHECKING:
    from app.models.candidate_profile import CandidateProfile
    from app.models.taxonomy import Topic


class StudyPlanStatus(enum.StrEnum):
    """Lifecycle status of a candidate-owned StudyPlan."""

    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    ARCHIVED = "ARCHIVED"


class StudyPlanTopicStatus(enum.StrEnum):
    """Candidate-tracked status for a Topic within a StudyPlan."""

    NOT_STARTED = "NOT_STARTED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"


class PlannedActivityType(enum.StrEnum):
    """Catalog entity type referenced by PlannedActivity.activity_reference_id."""

    STUDY_MATERIAL = "STUDY_MATERIAL"
    EXTERNAL_RESOURCE = "EXTERNAL_RESOURCE"
    PRACTICE_ITEM = "PRACTICE_ITEM"


class PlannedActivityStatus(enum.StrEnum):
    """
    Execution status of a PlannedActivity.
    Candidate-reported completion is represented separately by candidate_completed_at.
    """

    PLANNED = "PLANNED"
    IN_PROGRESS = "IN_PROGRESS"
    SKIPPED = "SKIPPED"


class StudyPlan(Base):
    """
    Candidate-controlled study plan for organizing preparation topics and weekly activities.
    Multiple ACTIVE plans per candidate are permitted.
    """

    __tablename__ = "study_plans"
    __table_args__ = (
        CheckConstraint(
            "length(trim(title)) > 0",
            name="ck_study_plans_title_not_empty",
        ),
        CheckConstraint(
            "weekly_study_minutes IS NULL OR weekly_study_minutes > 0",
            name="ck_study_plans_weekly_minutes_positive",
        ),
        Index("ix_study_plans_profile_status", "candidate_profile_id", "status"),
        Index("ix_study_plans_profile_created", "candidate_profile_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    candidate_profile_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("candidate_profiles.id", ondelete="RESTRICT"),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    start_date: Mapped[date] = mapped_column(
        Date,
        default=lambda: datetime.now(UTC).date(),
        nullable=False,
    )
    target_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    weekly_study_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[StudyPlanStatus] = mapped_column(
        Enum(
            StudyPlanStatus,
            name="study_plan_status",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=StudyPlanStatus.ACTIVE,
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
    candidate_profile: Mapped["CandidateProfile"] = relationship(
        "CandidateProfile", back_populates="study_plans"
    )
    topics: Mapped[list["StudyPlanTopic"]] = relationship(
        "StudyPlanTopic",
        back_populates="study_plan",
        cascade="all, delete-orphan",
        order_by="StudyPlanTopic.order_index.asc()",
    )


class StudyPlanTopic(Base):
    """
    Associates a StudyPlan with an engineering taxonomy Topic in a specific order.
    Unique per (study_plan_id, topic_id); the same topic may appear in different plans.
    """

    __tablename__ = "study_plan_topics"
    __table_args__ = (
        UniqueConstraint(
            "study_plan_id",
            "topic_id",
            name="uq_study_plan_topics_plan_topic",
        ),
        CheckConstraint(
            "order_index >= 0",
            name="ck_study_plan_topics_order_non_negative",
        ),
        Index("ix_study_plan_topics_plan_order", "study_plan_id", "order_index"),
        Index("ix_study_plan_topics_plan_status", "study_plan_id", "status"),
        Index("ix_study_plan_topics_topic_id", "topic_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    study_plan_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("study_plans.id", ondelete="CASCADE"),
        nullable=False,
    )
    topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("topics.id", ondelete="RESTRICT"),
        nullable=False,
    )
    order_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[StudyPlanTopicStatus] = mapped_column(
        Enum(
            StudyPlanTopicStatus,
            name="study_plan_topic_status",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=StudyPlanTopicStatus.NOT_STARTED,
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
    study_plan: Mapped["StudyPlan"] = relationship("StudyPlan", back_populates="topics")
    topic: Mapped["Topic"] = relationship("Topic")
    activities: Mapped[list["PlannedActivity"]] = relationship(
        "PlannedActivity",
        back_populates="study_plan_topic",
        cascade="all, delete-orphan",
        order_by="PlannedActivity.week_number.asc(), PlannedActivity.created_at.asc()",
    )


class PlannedActivity(Base):
    """
    Weekly planned learning or practice activity under a StudyPlanTopic.
    Preserves the exact historical catalog UUID in activity_reference_id
    without silently switching superseded versions or creating formal evidence.
    """

    __tablename__ = "planned_activities"
    __table_args__ = (
        CheckConstraint(
            "week_number >= 1",
            name="ck_planned_activities_week_number_positive",
        ),
        CheckConstraint(
            "estimated_minutes IS NULL OR estimated_minutes > 0",
            name="ck_planned_activities_estimated_minutes_positive",
        ),
        Index(
            "ix_planned_activities_topic_week",
            "study_plan_topic_id",
            "week_number",
        ),
        Index(
            "ix_planned_activities_ref",
            "activity_type",
            "activity_reference_id",
        ),
        Index(
            "ix_planned_activities_topic_status",
            "study_plan_topic_id",
            "status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    study_plan_topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("study_plan_topics.id", ondelete="CASCADE"),
        nullable=False,
    )
    activity_type: Mapped[PlannedActivityType] = mapped_column(
        Enum(
            PlannedActivityType,
            name="planned_activity_type",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    activity_reference_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    week_number: Mapped[int] = mapped_column(Integer, nullable=False)
    estimated_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[PlannedActivityStatus] = mapped_column(
        Enum(
            PlannedActivityStatus,
            name="planned_activity_status",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=PlannedActivityStatus.PLANNED,
    )
    candidate_completed_at: Mapped[datetime | None] = mapped_column(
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
    study_plan_topic: Mapped["StudyPlanTopic"] = relationship(
        "StudyPlanTopic", back_populates="activities"
    )
