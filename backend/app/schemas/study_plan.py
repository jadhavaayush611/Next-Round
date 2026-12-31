import enum
import uuid
from datetime import UTC, date, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.learning_content import (
    ContentStatus,
    LearningDifficulty,
    ResourceAvailabilityStatus,
    StudyMaterialType,
)
from app.models.practice import PracticeOutcome, PracticeQuestionType
from app.models.role_requirement import RequirementImportance
from app.models.study_plan import (
    PlannedActivityStatus,
    PlannedActivityType,
    StudyPlanStatus,
    StudyPlanTopicStatus,
)
from app.models.taxonomy import PrerequisiteType
from app.schemas.learning_content import validate_safe_text
from app.schemas.recommendation import GapCategory
from app.services.study_plan_progress_service import (
    PlannedActivityProgressView,
    PracticeActivityProgressView,
    PracticeTrackingStatus,
    StudyPlanOverallProgressSummaryView,
    StudyPlanProgressView,
    StudyPlanTopicProgressSummaryView,
    StudyPlanTopicProgressView,
)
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


# ==============================================================================
# Study Plan Progress Integration Response Schemas (Phase 6.7.4)
# ==============================================================================


class PracticeActivityProgressResponse(BaseModel):
    """Derived actual practice telemetry for a planned PRACTICE_ITEM."""

    model_config = ConfigDict(extra="forbid")

    tracking_status: PracticeTrackingStatus
    has_attempt: bool
    submitted_attempts_count: int
    exact_version_attempts_count: int
    latest_attempt_at: datetime | None = None
    latest_attempt_outcome: PracticeOutcome | None = None
    latest_objective_outcome: PracticeOutcome | None = None
    self_assessed_completed: bool
    awaiting_evaluation: bool
    is_historical_reference: bool

    @field_validator("latest_attempt_at")
    @classmethod
    def _normalize_dt(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v) if v is not None else None

    @classmethod
    def from_view(
        cls, view: PracticeActivityProgressView
    ) -> "PracticeActivityProgressResponse":
        return cls(
            tracking_status=view.tracking_status,
            has_attempt=view.has_attempt,
            submitted_attempts_count=view.submitted_attempts_count,
            exact_version_attempts_count=view.exact_version_attempts_count,
            latest_attempt_at=view.latest_attempt_at,
            latest_attempt_outcome=view.latest_attempt_outcome,
            latest_objective_outcome=view.latest_objective_outcome,
            self_assessed_completed=view.self_assessed_completed,
            awaiting_evaluation=view.awaiting_evaluation,
            is_historical_reference=view.is_historical_reference,
        )


class PlannedActivityProgressResponse(BaseModel):
    """Three-way view of planned state, candidate completion, and actual practice."""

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
    actual_practice: PracticeActivityProgressResponse | None = None

    @field_validator("created_at", "updated_at")
    @classmethod
    def _normalize_required_dt(cls, v: datetime) -> datetime:
        return _ensure_utc(v)

    @field_validator("candidate_completed_at")
    @classmethod
    def _normalize_optional_dt(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v) if v is not None else None

    @classmethod
    def from_view(
        cls, view: PlannedActivityProgressView
    ) -> "PlannedActivityProgressResponse":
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
            actual_practice=(
                PracticeActivityProgressResponse.from_view(view.actual_practice)
                if view.actual_practice is not None
                else None
            ),
        )


class StudyPlanTopicProgressSummaryResponse(BaseModel):
    """Factual activity and practice counts for a topic."""

    model_config = ConfigDict(extra="forbid")

    total_activities: int
    candidate_completed_activities: int
    skipped_activities: int
    practice_items_total: int
    practice_items_attempted: int
    practice_items_objective_correct: int

    @classmethod
    def from_view(
        cls, view: StudyPlanTopicProgressSummaryView
    ) -> "StudyPlanTopicProgressSummaryResponse":
        return cls(
            total_activities=view.total_activities,
            candidate_completed_activities=view.candidate_completed_activities,
            skipped_activities=view.skipped_activities,
            practice_items_total=view.practice_items_total,
            practice_items_attempted=view.practice_items_attempted,
            practice_items_objective_correct=view.practice_items_objective_correct,
        )


class StudyPlanTopicProgressResponse(BaseModel):
    """Topic-level progress integration response."""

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
    progress_summary: StudyPlanTopicProgressSummaryResponse
    activities: list[PlannedActivityProgressResponse] = Field(default_factory=list)

    @field_validator("created_at", "updated_at")
    @classmethod
    def _normalize_dt(cls, v: datetime) -> datetime:
        return _ensure_utc(v)

    @classmethod
    def from_view(
        cls, view: StudyPlanTopicProgressView
    ) -> "StudyPlanTopicProgressResponse":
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
            progress_summary=StudyPlanTopicProgressSummaryResponse.from_view(
                view.progress_summary
            ),
            activities=[
                PlannedActivityProgressResponse.from_view(a) for a in view.activities
            ],
        )


class StudyPlanOverallProgressSummaryResponse(BaseModel):
    """Factual activity and practice counts across an entire study plan."""

    model_config = ConfigDict(extra="forbid")

    total_topics: int
    topics_completed_by_candidate: int
    total_activities: int
    candidate_completed_activities: int
    skipped_activities: int
    practice_items_total: int
    practice_items_attempted: int
    practice_items_objective_correct: int

    @classmethod
    def from_view(
        cls, view: StudyPlanOverallProgressSummaryView
    ) -> "StudyPlanOverallProgressSummaryResponse":
        return cls(
            total_topics=view.total_topics,
            topics_completed_by_candidate=view.topics_completed_by_candidate,
            total_activities=view.total_activities,
            candidate_completed_activities=view.candidate_completed_activities,
            skipped_activities=view.skipped_activities,
            practice_items_total=view.practice_items_total,
            practice_items_attempted=view.practice_items_attempted,
            practice_items_objective_correct=view.practice_items_objective_correct,
        )


class StudyPlanProgressResponse(BaseModel):
    """Read-only study plan progress integration response."""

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
    progress_summary: StudyPlanOverallProgressSummaryResponse
    topics: list[StudyPlanTopicProgressResponse] = Field(default_factory=list)
    prerequisite_advisories: list[PrerequisiteAdvisoryResponse] = Field(
        default_factory=list
    )
    disclaimers: list[str] = Field(default_factory=list)

    @field_validator("created_at", "updated_at")
    @classmethod
    def _normalize_dt(cls, v: datetime) -> datetime:
        return _ensure_utc(v)

    @classmethod
    def from_view(cls, view: StudyPlanProgressView) -> "StudyPlanProgressResponse":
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
            progress_summary=StudyPlanOverallProgressSummaryResponse.from_view(
                view.progress_summary
            ),
            topics=[StudyPlanTopicProgressResponse.from_view(t) for t in view.topics],
            prerequisite_advisories=[
                PrerequisiteAdvisoryResponse.from_view(a)
                for a in view.prerequisite_advisories
            ],
            disclaimers=list(view.disclaimers),
        )


# ==============================================================================
# Preparation -> Study Plan Generation & Import Schemas (Stage 4.2)
# ==============================================================================


class PreparationPlanMode(enum.StrEnum):
    """Recommendation scope used to materialize or import a study plan."""

    FORMAL_TARGET = "FORMAL_TARGET"
    GENERAL = "GENERAL"
    COMBINED = "COMBINED"


class _StudyPlanPreparationSelectionBase(BaseModel):
    """Shared candidate-controlled selection parameters for preparation -> study plan."""

    model_config = ConfigDict(extra="forbid")

    mode: PreparationPlanMode = PreparationPlanMode.COMBINED
    target_id: uuid.UUID | None = None
    discipline_id: uuid.UUID | None = None
    subject_id: uuid.UUID | None = None
    topic_id: uuid.UUID | None = None
    gap_category: GapCategory | None = None
    importance: RequirementImportance | None = None
    selected_topic_ids: list[uuid.UUID] | None = None
    include_study_materials: bool = True
    include_external_resources: bool = True
    include_practice_items: bool = True
    items_per_group_limit: int = Field(default=3, ge=1, le=10)
    default_week_number: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def _validate_selection(self) -> "_StudyPlanPreparationSelectionBase":
        if self.mode == PreparationPlanMode.GENERAL and self.target_id is not None:
            raise ValueError("target_id cannot be supplied when mode is GENERAL.")
        if self.selected_topic_ids is not None and len(self.selected_topic_ids) == 0:
            raise ValueError("selected_topic_ids cannot be empty when provided.")
        return self


class StudyPlanFromPreparationRequest(_StudyPlanPreparationSelectionBase):
    """Request payload to create a new editable StudyPlan from preparation recommendations."""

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


class StudyPlanImportPreparationRequest(_StudyPlanPreparationSelectionBase):
    """Request payload to idempotently import preparation recommendations into an existing StudyPlan."""


class StudyPlanImportPreparationResponse(BaseModel):
    """Result of importing preparation recommendations into an existing StudyPlan."""

    model_config = ConfigDict(extra="forbid")

    added_topics_count: int
    reused_topics_count: int
    added_activities_count: int
    skipped_duplicate_activities_count: int
    plan: StudyPlanResponse
