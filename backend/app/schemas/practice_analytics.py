import uuid
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services.practice_analytics_service import (
    CatalogBaselineView,
    DisciplineAnalyticsView,
    LearningObjectiveAnalyticsView,
    PracticeOverviewAnalyticsView,
    PracticePerformanceView,
    SessionSummaryView,
    SubjectAnalyticsView,
    TopicAnalyticsView,
    TopicObjectiveBreakdownView,
)


def _ensure_utc(v: datetime | None) -> datetime | None:
    if v is None:
        return None
    if v.tzinfo is None:
        return v.replace(tzinfo=UTC)
    return v.astimezone(UTC)


class SessionSummaryResponse(BaseModel):
    """Candidate practice session counts by lifecycle status."""

    model_config = ConfigDict(extra="forbid")

    active_count: int
    completed_count: int
    abandoned_count: int

    @classmethod
    def from_view(cls, view: SessionSummaryView) -> "SessionSummaryResponse":
        return cls(
            active_count=view.active_count,
            completed_count=view.completed_count,
            abandoned_count=view.abandoned_count,
        )


class PracticePerformanceResponse(BaseModel):
    """
    Candidate-safe practice performance metrics.
    Preserves None for accuracy ratios when objective denominators are zero.
    """

    model_config = ConfigDict(extra="forbid")

    attempted_items_count: int
    objective_items_attempted: int
    objective_items_latest_correct: int
    objective_items_latest_partial: int
    objective_items_latest_incorrect: int
    objective_attempts_total: int
    correct_attempts: int
    partially_correct_attempts: int
    incorrect_attempts: int
    objective_attempt_accuracy: float | None = None
    objective_item_latest_accuracy: float | None = None
    self_assessed_items_completed: int
    self_assessed_attempts_count: int
    last_practiced_at: datetime | None = None

    @field_validator("last_practiced_at", mode="after")
    @classmethod
    def ensure_utc_last_practiced(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v)

    @classmethod
    def from_view(cls, view: PracticePerformanceView) -> "PracticePerformanceResponse":
        return cls(
            attempted_items_count=view.attempted_items_count,
            objective_items_attempted=view.objective_items_attempted,
            objective_items_latest_correct=view.objective_items_latest_correct,
            objective_items_latest_partial=view.objective_items_latest_partial,
            objective_items_latest_incorrect=view.objective_items_latest_incorrect,
            objective_attempts_total=view.objective_attempts_total,
            correct_attempts=view.correct_attempts,
            partially_correct_attempts=view.partially_correct_attempts,
            incorrect_attempts=view.incorrect_attempts,
            objective_attempt_accuracy=view.objective_attempt_accuracy,
            objective_item_latest_accuracy=view.objective_item_latest_accuracy,
            self_assessed_items_completed=view.self_assessed_items_completed,
            self_assessed_attempts_count=view.self_assessed_attempts_count,
            last_practiced_at=view.last_practiced_at,
        )


class CatalogBaselineResponse(BaseModel):
    """Active catalog availability counts (not candidate engagement)."""

    model_config = ConfigDict(extra="forbid")

    available_practice_items_count: int
    available_study_materials_count: int
    available_external_resources_count: int
    content_exposure_tracked: bool = False

    @classmethod
    def from_view(cls, view: CatalogBaselineView) -> "CatalogBaselineResponse":
        return cls(
            available_practice_items_count=view.available_practice_items_count,
            available_study_materials_count=view.available_study_materials_count,
            available_external_resources_count=view.available_external_resources_count,
            content_exposure_tracked=view.content_exposure_tracked,
        )


class PracticeOverviewAnalyticsResponse(BaseModel):
    """Candidate practice analytics overview with explicit non-readiness disclaimers."""

    model_config = ConfigDict(extra="forbid")

    sessions: SessionSummaryResponse
    practice: PracticePerformanceResponse
    catalog: CatalogBaselineResponse
    since: datetime | None = None
    disclaimers: list[str] = Field(default_factory=list)

    @field_validator("since", mode="after")
    @classmethod
    def ensure_utc_since(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v)

    @classmethod
    def from_view(
        cls, view: PracticeOverviewAnalyticsView
    ) -> "PracticeOverviewAnalyticsResponse":
        return cls(
            sessions=SessionSummaryResponse.from_view(view.sessions),
            practice=PracticePerformanceResponse.from_view(view.practice),
            catalog=CatalogBaselineResponse.from_view(view.catalog),
            since=view.since,
            disclaimers=list(view.disclaimers),
        )


class TopicAnalyticsResponse(BaseModel):
    """Practice analytics rollup for a single Topic."""

    model_config = ConfigDict(extra="forbid")

    topic_id: uuid.UUID
    topic_identifier: str
    topic_name: str
    topic_is_active: bool
    subject_id: uuid.UUID
    subject_identifier: str
    subject_name: str
    order_index: int
    available_practice_items_count: int
    practice: PracticePerformanceResponse

    @classmethod
    def from_view(cls, view: TopicAnalyticsView) -> "TopicAnalyticsResponse":
        return cls(
            topic_id=view.topic_id,
            topic_identifier=view.topic_identifier,
            topic_name=view.topic_name,
            topic_is_active=view.topic_is_active,
            subject_id=view.subject_id,
            subject_identifier=view.subject_identifier,
            subject_name=view.subject_name,
            order_index=view.order_index,
            available_practice_items_count=view.available_practice_items_count,
            practice=PracticePerformanceResponse.from_view(view.practice),
        )


class TopicAnalyticsListResponse(BaseModel):
    """Paginated envelope for topic-level practice analytics."""

    model_config = ConfigDict(extra="forbid")

    items: list[TopicAnalyticsResponse]
    total: int
    limit: int
    offset: int
    since: datetime | None = None
    disclaimers: list[str] = Field(default_factory=list)

    @field_validator("since", mode="after")
    @classmethod
    def ensure_utc_since(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v)


class LearningObjectiveAnalyticsResponse(BaseModel):
    """Practice analytics rollup for a LearningObjective (or unassigned bucket)."""

    model_config = ConfigDict(extra="forbid")

    learning_objective_id: uuid.UUID | None = None
    identifier: str | None = None
    title: str | None = None
    is_active: bool | None = None
    available_practice_items_count: int
    practice: PracticePerformanceResponse

    @classmethod
    def from_view(
        cls, view: LearningObjectiveAnalyticsView
    ) -> "LearningObjectiveAnalyticsResponse":
        return cls(
            learning_objective_id=view.learning_objective_id,
            identifier=view.identifier,
            title=view.title,
            is_active=view.is_active,
            available_practice_items_count=view.available_practice_items_count,
            practice=PracticePerformanceResponse.from_view(view.practice),
        )


class TopicObjectiveBreakdownResponse(BaseModel):
    """Topic-level practice analytics with LearningObjective breakdown."""

    model_config = ConfigDict(extra="forbid")

    topic: TopicAnalyticsResponse
    learning_objectives: list[LearningObjectiveAnalyticsResponse]
    unassigned_objective: LearningObjectiveAnalyticsResponse
    since: datetime | None = None
    disclaimers: list[str] = Field(default_factory=list)

    @field_validator("since", mode="after")
    @classmethod
    def ensure_utc_since(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v)

    @classmethod
    def from_view(
        cls, view: TopicObjectiveBreakdownView
    ) -> "TopicObjectiveBreakdownResponse":
        return cls(
            topic=TopicAnalyticsResponse.from_view(view.topic),
            learning_objectives=[
                LearningObjectiveAnalyticsResponse.from_view(lo)
                for lo in view.learning_objectives
            ],
            unassigned_objective=LearningObjectiveAnalyticsResponse.from_view(
                view.unassigned_objective
            ),
            since=view.since,
            disclaimers=list(view.disclaimers),
        )


class DisciplineAnalyticsResponse(BaseModel):
    """Discipline-scoped practice analytics enriched with optional preferences."""

    model_config = ConfigDict(extra="forbid")

    discipline_id: uuid.UUID
    identifier: str
    name: str
    is_active: bool
    is_selected: bool
    is_primary: bool
    available_practice_items_count: int
    practice: PracticePerformanceResponse

    @classmethod
    def from_view(cls, view: DisciplineAnalyticsView) -> "DisciplineAnalyticsResponse":
        return cls(
            discipline_id=view.discipline_id,
            identifier=view.identifier,
            name=view.name,
            is_active=view.is_active,
            is_selected=view.is_selected,
            is_primary=view.is_primary,
            available_practice_items_count=view.available_practice_items_count,
            practice=PracticePerformanceResponse.from_view(view.practice),
        )


class DisciplineAnalyticsListResponse(BaseModel):
    """Paginated envelope for discipline-scoped practice analytics."""

    model_config = ConfigDict(extra="forbid")

    items: list[DisciplineAnalyticsResponse]
    total: int
    limit: int
    offset: int
    since: datetime | None = None
    disclaimers: list[str] = Field(default_factory=list)

    @field_validator("since", mode="after")
    @classmethod
    def ensure_utc_since(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v)


class SubjectAnalyticsResponse(BaseModel):
    """Subject-scoped practice analytics."""

    model_config = ConfigDict(extra="forbid")

    subject_id: uuid.UUID
    identifier: str
    name: str
    is_active: bool
    available_practice_items_count: int
    practice: PracticePerformanceResponse

    @classmethod
    def from_view(cls, view: SubjectAnalyticsView) -> "SubjectAnalyticsResponse":
        return cls(
            subject_id=view.subject_id,
            identifier=view.identifier,
            name=view.name,
            is_active=view.is_active,
            available_practice_items_count=view.available_practice_items_count,
            practice=PracticePerformanceResponse.from_view(view.practice),
        )


class SubjectAnalyticsListResponse(BaseModel):
    """Paginated envelope for subject-scoped practice analytics."""

    model_config = ConfigDict(extra="forbid")

    items: list[SubjectAnalyticsResponse]
    total: int
    limit: int
    offset: int
    since: datetime | None = None
    disclaimers: list[str] = Field(default_factory=list)

    @field_validator("since", mode="after")
    @classmethod
    def ensure_utc_since(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v)
