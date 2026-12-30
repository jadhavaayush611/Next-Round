import uuid
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.learning_content import (
    ExternalAccessType,
    ExternalResourceType,
    LearningDifficulty,
    ResourceAvailabilityStatus,
    StudyMaterialType,
)
from app.models.practice import PracticeOutcome, PracticeQuestionType
from app.repositories.preparation_catalog import (
    DisciplineContextRow,
    TopicContextRow,
)
from app.schemas.practice_analytics import PracticePerformanceResponse
from app.schemas.recommendation import RecommendationItem
from app.services.preparation_recommendation_service import (
    EnrichedFormalRecommendationView,
    ExternalResourceSuggestionView,
    GeneralPreparationItemView,
    PracticeGuidanceStatus,
    PracticeItemSuggestionView,
    PreparationCoverageStatus,
    PreparationGuidanceView,
    PreparationRecommendationsView,
    StudyMaterialSuggestionView,
)


def _ensure_utc(v: datetime) -> datetime:
    if v.tzinfo is None:
        return v.replace(tzinfo=UTC)
    return v.astimezone(UTC)


class DisciplineContextResponse(BaseModel):
    """Active engineering discipline context for a curriculum topic."""

    model_config = ConfigDict(extra="forbid")

    discipline_id: uuid.UUID
    identifier: str
    name: str
    is_core: bool
    order_index: int

    @classmethod
    def from_row(cls, row: DisciplineContextRow) -> "DisciplineContextResponse":
        return cls(
            discipline_id=row.discipline_id,
            identifier=row.identifier,
            name=row.name,
            is_core=row.is_core,
            order_index=row.order_index,
        )


class TopicContextResponse(BaseModel):
    """Active topic, subject, and discipline context."""

    model_config = ConfigDict(extra="forbid")

    topic_id: uuid.UUID
    topic_identifier: str
    topic_name: str
    topic_order_index: int
    subject_id: uuid.UUID
    subject_identifier: str
    subject_name: str
    disciplines: list[DisciplineContextResponse] = Field(default_factory=list)

    @classmethod
    def from_row(cls, row: TopicContextRow) -> "TopicContextResponse":
        return cls(
            topic_id=row.topic_id,
            topic_identifier=row.topic_identifier,
            topic_name=row.topic_name,
            topic_order_index=row.topic_order_index,
            subject_id=row.subject_id,
            subject_identifier=row.subject_identifier,
            subject_name=row.subject_name,
            disciplines=[
                DisciplineContextResponse.from_row(d) for d in row.disciplines
            ],
        )


class StudyMaterialSuggestionResponse(BaseModel):
    """Candidate-safe published study material suggestion."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    identifier: str
    version: int
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None = None
    material_type: StudyMaterialType
    title: str
    summary: str
    difficulty: LearningDifficulty
    estimated_minutes: int | None = None
    order_index: int
    is_learning_objective_match: bool

    @classmethod
    def from_view(
        cls, view: StudyMaterialSuggestionView
    ) -> "StudyMaterialSuggestionResponse":
        return cls(
            id=view.id,
            identifier=view.identifier,
            version=view.version,
            topic_id=view.topic_id,
            learning_objective_id=view.learning_objective_id,
            material_type=view.material_type,
            title=view.title,
            summary=view.summary,
            difficulty=view.difficulty,
            estimated_minutes=view.estimated_minutes,
            order_index=view.order_index,
            is_learning_objective_match=view.is_learning_objective_match,
        )


class ExternalResourceSuggestionResponse(BaseModel):
    """Candidate-safe published external learning resource suggestion."""

    model_config = ConfigDict(extra="forbid")

    resource_id: uuid.UUID
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None = None
    url: str
    title: str
    description: str
    provider: str
    resource_type: ExternalResourceType
    difficulty: LearningDifficulty
    access_type: ExternalAccessType
    availability_status: ResourceAvailabilityStatus
    order_index: int
    is_learning_objective_match: bool

    @classmethod
    def from_view(
        cls, view: ExternalResourceSuggestionView
    ) -> "ExternalResourceSuggestionResponse":
        return cls(
            resource_id=view.resource_id,
            topic_id=view.topic_id,
            learning_objective_id=view.learning_objective_id,
            url=view.url,
            title=view.title,
            description=view.description,
            provider=view.provider,
            resource_type=view.resource_type,
            difficulty=view.difficulty,
            access_type=view.access_type,
            availability_status=view.availability_status,
            order_index=view.order_index,
            is_learning_objective_match=view.is_learning_objective_match,
        )


class PracticeItemSuggestionResponse(BaseModel):
    """Candidate-safe published practice item with segregated telemetry."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    identifier: str
    version: int
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None = None
    question_type: PracticeQuestionType
    title: str
    difficulty: LearningDifficulty
    estimated_minutes: int | None = None
    is_learning_objective_match: bool
    total_attempts: int
    objective_attempts_count: int
    correct_attempts: int
    partially_correct_attempts: int
    incorrect_attempts: int
    self_assessed_attempts_count: int
    latest_attempt_outcome: PracticeOutcome | None = None
    latest_objective_outcome: PracticeOutcome | None = None
    self_assessed_completed: bool

    @classmethod
    def from_view(
        cls, view: PracticeItemSuggestionView
    ) -> "PracticeItemSuggestionResponse":
        return cls(
            id=view.id,
            identifier=view.identifier,
            version=view.version,
            topic_id=view.topic_id,
            learning_objective_id=view.learning_objective_id,
            question_type=view.question_type,
            title=view.title,
            difficulty=view.difficulty,
            estimated_minutes=view.estimated_minutes,
            is_learning_objective_match=view.is_learning_objective_match,
            total_attempts=view.total_attempts,
            objective_attempts_count=view.objective_attempts_count,
            correct_attempts=view.correct_attempts,
            partially_correct_attempts=view.partially_correct_attempts,
            incorrect_attempts=view.incorrect_attempts,
            self_assessed_attempts_count=view.self_assessed_attempts_count,
            latest_attempt_outcome=view.latest_attempt_outcome,
            latest_objective_outcome=view.latest_objective_outcome,
            self_assessed_completed=view.self_assessed_completed,
        )


class PreparationGuidanceResponse(BaseModel):
    """Deterministic preparation resources and practice guidance."""

    model_config = ConfigDict(extra="forbid")

    coverage_status: PreparationCoverageStatus
    practice_guidance_status: PracticeGuidanceStatus | None = None
    guidance_summary: str
    mapped_topics: list[TopicContextResponse] = Field(default_factory=list)
    matched_learning_objective_ids: list[uuid.UUID] = Field(default_factory=list)
    study_materials: list[StudyMaterialSuggestionResponse] = Field(default_factory=list)
    external_resources: list[ExternalResourceSuggestionResponse] = Field(
        default_factory=list
    )
    practice_items: list[PracticeItemSuggestionResponse] = Field(default_factory=list)
    content_exposure_tracked: bool = False

    @classmethod
    def from_view(cls, view: PreparationGuidanceView) -> "PreparationGuidanceResponse":
        return cls(
            coverage_status=view.coverage_status,
            practice_guidance_status=view.practice_guidance_status,
            guidance_summary=view.guidance_summary,
            mapped_topics=[
                TopicContextResponse.from_row(t) for t in view.mapped_topics
            ],
            matched_learning_objective_ids=list(view.matched_learning_objective_ids),
            study_materials=[
                StudyMaterialSuggestionResponse.from_view(m)
                for m in view.study_materials
            ],
            external_resources=[
                ExternalResourceSuggestionResponse.from_view(r)
                for r in view.external_resources
            ],
            practice_items=[
                PracticeItemSuggestionResponse.from_view(p) for p in view.practice_items
            ],
            content_exposure_tracked=view.content_exposure_tracked,
        )


class EnrichedFormalRecommendationResponse(BaseModel):
    """Phase 5 formal recommendation paired with optional preparation guidance."""

    model_config = ConfigDict(extra="forbid")

    formal_recommendation: RecommendationItem
    preparation: PreparationGuidanceResponse

    @classmethod
    def from_view(
        cls, view: EnrichedFormalRecommendationView
    ) -> "EnrichedFormalRecommendationResponse":
        return cls(
            formal_recommendation=view.formal_recommendation,
            preparation=PreparationGuidanceResponse.from_view(view.preparation),
        )


class GeneralPreparationItemResponse(BaseModel):
    """Target-independent discipline/topic preparation suggestion."""

    model_config = ConfigDict(extra="forbid")

    topic: TopicContextResponse
    discipline_ids: list[uuid.UUID] = Field(default_factory=list)
    required_prerequisite_topic_ids: list[uuid.UUID] = Field(default_factory=list)
    practice_summary: PracticePerformanceResponse | None = None
    preparation: PreparationGuidanceResponse

    @classmethod
    def from_view(
        cls, view: GeneralPreparationItemView
    ) -> "GeneralPreparationItemResponse":
        return cls(
            topic=TopicContextResponse.from_row(view.topic),
            discipline_ids=list(view.discipline_ids),
            required_prerequisite_topic_ids=list(view.required_prerequisite_topic_ids),
            practice_summary=(
                PracticePerformanceResponse.from_view(view.practice_summary)
                if view.practice_summary is not None
                else None
            ),
            preparation=PreparationGuidanceResponse.from_view(view.preparation),
        )


class PreparationRecommendationsResponse(BaseModel):
    """Unified candidate-scoped preparation recommendations report."""

    model_config = ConfigDict(extra="forbid")

    generated_at: datetime
    has_active_target: bool
    candidate_target_id: uuid.UUID | None = None
    role_title: str | None = None
    company: str | None = None
    selected_disciplines_count: int
    discipline_selection_prompt: str | None = None
    formal_recommendations: list[EnrichedFormalRecommendationResponse] = Field(
        default_factory=list
    )
    total_formal_recommendations: int
    general_preparation: list[GeneralPreparationItemResponse] = Field(
        default_factory=list
    )
    total_general_topics: int
    content_exposure_tracked: bool = False
    disclaimers: list[str] = Field(default_factory=list)

    @field_validator("generated_at", mode="after")
    @classmethod
    def ensure_utc_generated_at(cls, v: datetime) -> datetime:
        return _ensure_utc(v)

    @classmethod
    def from_view(
        cls, view: PreparationRecommendationsView
    ) -> "PreparationRecommendationsResponse":
        return cls(
            generated_at=view.generated_at,
            has_active_target=view.has_active_target,
            candidate_target_id=view.candidate_target_id,
            role_title=view.role_title,
            company=view.company,
            selected_disciplines_count=view.selected_disciplines_count,
            discipline_selection_prompt=view.discipline_selection_prompt,
            formal_recommendations=[
                EnrichedFormalRecommendationResponse.from_view(item)
                for item in view.formal_recommendations
            ],
            total_formal_recommendations=view.total_formal_recommendations,
            general_preparation=[
                GeneralPreparationItemResponse.from_view(item)
                for item in view.general_preparation
            ],
            total_general_topics=view.total_general_topics,
            content_exposure_tracked=view.content_exposure_tracked,
            disclaimers=list(view.disclaimers),
        )
