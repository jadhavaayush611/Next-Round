import uuid
from datetime import UTC, date, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.learning_content import (
    ContentStatus,
    LearningDifficulty,
    ResourceAvailabilityStatus,
    StudyMaterialType,
)
from app.models.practice import PracticeQuestionType
from app.models.study_plan import (
    PlannedActivityStatus,
    PlannedActivityType,
    StudyPlanStatus,
    StudyPlanTopicStatus,
)
from app.models.taxonomy import PrerequisiteType
from app.schemas.learning_content import validate_safe_text
from app.services.study_plan_service import (
    PlannedActivityCatalogSummaryView,
    PlannedActivityView,
    PrerequisiteAdvisoryCode,
    PrerequisiteAdvisorySeverity,
    PrerequisiteAdvisoryView,
    StudyPlanSummaryView,
    StudyPlanTopicView,
    StudyPlanView,
)


def _ensure_utc(v: datetime) -> datetime:
    if v.tzinfo is None:
        return v.replace(tzinfo=UTC)
    return v.astimezone(UTC)


# ==============================================================================
# Request Schemas
# ==============================================================================


class StudyPlanCreateRequest(BaseModel):
    """Request payload for creating a candidate study plan."""

    model_config = ConfigDict(extra="forbid")

    title: str
    description: str | None = None
    start_date: date | None = None
    target_date: date | None = None
    weekly_study_minutes: int | None = Field(default=None, gt=0)

    @field_validator("title")
    @classmethod
    def _validate_title(cls, v: str) -> str:
        return validate_safe_text(
            v, field_name="title", allow_newlines=False, max_utf8_bytes=255
        )

    @field_validator("description")
    @classmethod
    def _validate_description(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return validate_safe_text(
            v, field_name="description", allow_newlines=True, max_utf8_bytes=4096
        )


class StudyPlanUpdateRequest(BaseModel):
    """
    Request payload for updating study plan metadata.
    Uses model_fields_set to distinguish omitted fields from explicit null.
    """

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    description: str | None = None
    start_date: date | None = None
    target_date: date | None = None
    weekly_study_minutes: int | None = Field(default=None, gt=0)

    @field_validator("title")
    @classmethod
    def _validate_title(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return validate_safe_text(
            v, field_name="title", allow_newlines=False, max_utf8_bytes=255
        )

    @field_validator("description")
    @classmethod
    def _validate_description(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return validate_safe_text(
            v, field_name="description", allow_newlines=True, max_utf8_bytes=4096
        )


class StudyPlanTopicCreateRequest(BaseModel):
    """Request payload for adding an active taxonomy topic to a study plan."""

    model_config = ConfigDict(extra="forbid")

    topic_id: uuid.UUID
    order_index: int | None = Field(default=None, ge=0)


class StudyPlanTopicUpdateRequest(BaseModel):
    """Request payload for updating a study plan topic's status or order."""

    model_config = ConfigDict(extra="forbid")

    status: StudyPlanTopicStatus | None = None
    order_index: int | None = Field(default=None, ge=0)


class StudyPlanTopicReorderRequest(BaseModel):
    """Request payload for reordering all topics in a study plan."""

    model_config = ConfigDict(extra="forbid")

    ordered_plan_topic_ids: list[uuid.UUID]


class PlannedActivityCreateRequest(BaseModel):
    """Request payload for scheduling a new catalog activity under a plan topic."""

    model_config = ConfigDict(extra="forbid")

    activity_type: PlannedActivityType
    activity_reference_id: uuid.UUID
    week_number: int = Field(ge=1)
    estimated_minutes: int | None = Field(default=None, gt=0)


class PlannedActivityUpdateRequest(BaseModel):
    """Request payload for updating or skipping a planned activity."""

    model_config = ConfigDict(extra="forbid")

    week_number: int | None = Field(default=None, ge=1)
    estimated_minutes: int | None = Field(default=None, gt=0)
    status: PlannedActivityStatus | None = None


class PlannedActivityCompletionRequest(BaseModel):
    """Request payload for setting or clearing candidate-reported completion."""

    model_config = ConfigDict(extra="forbid")

    completed: bool


# ==============================================================================
# Candidate-Safe Response Schemas
# ==============================================================================


class PlannedActivityCatalogSummaryResponse(BaseModel):
    """Candidate-safe catalog metadata for a planned activity."""

    model_config = ConfigDict(extra="forbid")

    is_available: bool
    title: str | None = None
    status: ContentStatus | None = None
    version: int | None = None
    availability_status: ResourceAvailabilityStatus | None = None
    url: str | None = None
    provider: str | None = None
    material_type: StudyMaterialType | None = None
    question_type: PracticeQuestionType | None = None
    difficulty: LearningDifficulty | None = None
    estimated_minutes: int | None = None

    @classmethod
    def from_view(
        cls, view: PlannedActivityCatalogSummaryView
    ) -> "PlannedActivityCatalogSummaryResponse":
        return cls(
            is_available=view.is_available,
            title=view.title,
            status=view.status,
            version=view.version,
            availability_status=view.availability_status,
            url=view.url,
            provider=view.provider,
            material_type=view.material_type,
            question_type=view.question_type,
            difficulty=view.difficulty,
            estimated_minutes=view.estimated_minutes,
        )


class PlannedActivityResponse(BaseModel):
    """Candidate-safe planned activity response."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    study_plan_topic_id: uuid.UUID
    activity_type: PlannedActivityType
    activity_reference_id: uuid.UUID
    week_number: int
    estimated_minutes: int | None = None
    status: PlannedActivityStatus
    candidate_completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    catalog_summary: PlannedActivityCatalogSummaryResponse

    @field_validator("created_at", "updated_at")
    @classmethod
    def _normalize_required_dt(cls, v: datetime) -> datetime:
        return _ensure_utc(v)

    @field_validator("candidate_completed_at")
    @classmethod
    def _normalize_optional_dt(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v) if v is not None else None

    @classmethod
    def from_view(cls, view: PlannedActivityView) -> "PlannedActivityResponse":
        return cls(
            id=view.id,
            study_plan_topic_id=view.study_plan_topic_id,
            activity_type=view.activity_type,
            activity_reference_id=view.activity_reference_id,
            week_number=view.week_number,
            estimated_minutes=view.estimated_minutes,
            status=view.status,
            candidate_completed_at=view.candidate_completed_at,
            created_at=view.created_at,
            updated_at=view.updated_at,
            catalog_summary=PlannedActivityCatalogSummaryResponse.from_view(
                view.catalog_summary
            ),
        )


class PrerequisiteAdvisoryResponse(BaseModel):
    """Non-blocking prerequisite advisory for a topic in a study plan."""

    model_config = ConfigDict(extra="forbid")

    study_plan_topic_id: uuid.UUID
    topic_id: uuid.UUID
    prerequisite_topic_id: uuid.UUID
    prerequisite_topic_identifier: str
    prerequisite_topic_name: str
    relationship_type: PrerequisiteType
    severity: PrerequisiteAdvisorySeverity
    advisory_code: PrerequisiteAdvisoryCode
    message: str

    @classmethod
    def from_view(
        cls, view: PrerequisiteAdvisoryView
    ) -> "PrerequisiteAdvisoryResponse":
        return cls(
            study_plan_topic_id=view.study_plan_topic_id,
            topic_id=view.topic_id,
            prerequisite_topic_id=view.prerequisite_topic_id,
            prerequisite_topic_identifier=view.prerequisite_topic_identifier,
            prerequisite_topic_name=view.prerequisite_topic_name,
            relationship_type=view.relationship_type,
            severity=view.severity,
            advisory_code=view.advisory_code,
            message=view.message,
        )


class StudyPlanTopicResponse(BaseModel):
    """Study plan topic with ordered planned activities."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    study_plan_id: uuid.UUID
    topic_id: uuid.UUID
    topic_identifier: str
    topic_name: str
    topic_is_active: bool
    order_index: int
    status: StudyPlanTopicStatus
    created_at: datetime
    updated_at: datetime
    activities: list[PlannedActivityResponse] = Field(default_factory=list)

    @field_validator("created_at", "updated_at")
    @classmethod
    def _normalize_dt(cls, v: datetime) -> datetime:
        return _ensure_utc(v)

    @classmethod
    def from_view(cls, view: StudyPlanTopicView) -> "StudyPlanTopicResponse":
        return cls(
            id=view.id,
            study_plan_id=view.study_plan_id,
            topic_id=view.topic_id,
            topic_identifier=view.topic_identifier,
            topic_name=view.topic_name,
            topic_is_active=view.topic_is_active,
            order_index=view.order_index,
            status=view.status,
            created_at=view.created_at,
            updated_at=view.updated_at,
            activities=[
                PlannedActivityResponse.from_view(act) for act in view.activities
            ],
        )


class StudyPlanSummaryResponse(BaseModel):
    """Summary representation of a candidate study plan."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    candidate_profile_id: uuid.UUID
    title: str
    description: str | None = None
    start_date: date
    target_date: date | None = None
    weekly_study_minutes: int | None = None
    status: StudyPlanStatus
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def _normalize_dt(cls, v: datetime) -> datetime:
        return _ensure_utc(v)

    @classmethod
    def from_view(cls, view: StudyPlanSummaryView) -> "StudyPlanSummaryResponse":
        return cls(
            id=view.id,
            candidate_profile_id=view.candidate_profile_id,
            title=view.title,
            description=view.description,
            start_date=view.start_date,
            target_date=view.target_date,
            weekly_study_minutes=view.weekly_study_minutes,
            status=view.status,
            created_at=view.created_at,
            updated_at=view.updated_at,
        )


class StudyPlanListResponse(BaseModel):
    """Paginated list of candidate study plan summaries."""

    model_config = ConfigDict(extra="forbid")

    items: list[StudyPlanSummaryResponse]
    total: int
    limit: int
    offset: int


class StudyPlanResponse(BaseModel):
    """Full candidate study plan including topics, activities, and advisories."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    candidate_profile_id: uuid.UUID
    title: str
    description: str | None = None
    start_date: date
    target_date: date | None = None
    weekly_study_minutes: int | None = None
    status: StudyPlanStatus
    created_at: datetime
    updated_at: datetime
    topics: list[StudyPlanTopicResponse] = Field(default_factory=list)
    prerequisite_advisories: list[PrerequisiteAdvisoryResponse] = Field(
        default_factory=list
    )

    @field_validator("created_at", "updated_at")
    @classmethod
    def _normalize_dt(cls, v: datetime) -> datetime:
        return _ensure_utc(v)

    @classmethod
    def from_view(cls, view: StudyPlanView) -> "StudyPlanResponse":
        return cls(
            id=view.id,
            candidate_profile_id=view.candidate_profile_id,
            title=view.title,
            description=view.description,
            start_date=view.start_date,
            target_date=view.target_date,
            weekly_study_minutes=view.weekly_study_minutes,
            status=view.status,
            created_at=view.created_at,
            updated_at=view.updated_at,
            topics=[StudyPlanTopicResponse.from_view(t) for t in view.topics],
            prerequisite_advisories=[
                PrerequisiteAdvisoryResponse.from_view(a)
                for a in view.prerequisite_advisories
            ],
        )
