import enum
import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.competency import CompetencyDimension
from app.models.role_requirement import RequirementImportance, RequirementType
from app.models.verification_result import VerificationOutcome
from app.schemas.candidate_skill_coverage import CandidateSkillCoverageStatus
from app.schemas.role_gap_analysis import GapAnalysisStatus


class GapCategory(enum.StrEnum):
    """
    Deterministic recommendation gap categories distinguishing capability,
    evidence, resume representation, eligibility, and unmapped advisories.
    """

    KNOWLEDGE_GAP = "KNOWLEDGE_GAP"
    EVIDENCE_GAP = "EVIDENCE_GAP"
    RESUME_GAP = "RESUME_GAP"
    ELIGIBILITY_GAP = "ELIGIBILITY_GAP"
    PRACTICAL_EXPERIENCE_GAP = "PRACTICAL_EXPERIENCE_GAP"
    UNMAPPED_REQUIREMENT = "UNMAPPED_REQUIREMENT"


class RecommendationActionType(enum.StrEnum):
    """Actionable deterministic next steps for a candidate recommendation."""

    COMPLETE_ASSESSMENT = "COMPLETE_ASSESSMENT"
    RESUME_IN_PROGRESS_ASSESSMENT = "RESUME_IN_PROGRESS_ASSESSMENT"
    CONNECT_OR_REFRESH_SOURCE = "CONNECT_OR_REFRESH_SOURCE"
    LINK_OR_VERIFY_EXISTING_EVIDENCE = "LINK_OR_VERIFY_EXISTING_EVIDENCE"
    DOCUMENT_IMPLEMENTATION = "DOCUMENT_IMPLEMENTATION"
    ADD_PROJECT_EVIDENCE = "ADD_PROJECT_EVIDENCE"
    UPDATE_RESUME_COVERAGE = "UPDATE_RESUME_COVERAGE"
    UPLOAD_QUALIFICATION_PROOF = "UPLOAD_QUALIFICATION_PROOF"
    AWAIT_EVALUATION = "AWAIT_EVALUATION"
    AWAIT_RESUME_PARSE = "AWAIT_RESUME_PARSE"
    REVIEW_REQUIREMENT_MAPPING = "REVIEW_REQUIREMENT_MAPPING"


class RecommendationPriorityTier(enum.StrEnum):
    """Categorical priority tier derived deterministically without numeric scores."""

    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class CatalogCoverageStatus(enum.StrEnum):
    """Whether a published assessment in the catalog addresses the requirement's skill."""

    PUBLISHED_ASSESSMENT_AVAILABLE = "PUBLISHED_ASSESSMENT_AVAILABLE"
    IN_PROGRESS_ATTEMPT_EXISTS = "IN_PROGRESS_ATTEMPT_EXISTS"
    AWAITING_EVALUATION_RESULT = "AWAITING_EVALUATION_RESULT"
    NO_SUITABLE_PUBLISHED_ASSESSMENT = "NO_SUITABLE_PUBLISHED_ASSESSMENT"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class CompletionCriteriaType(enum.StrEnum):
    """Observable, machine-checkable conditions for considering an action complete."""

    ASSESSMENT_EVALUATED_SUPPORTED = "ASSESSMENT_EVALUATED_SUPPORTED"
    SOURCE_AVAILABLE_AND_VERIFIED = "SOURCE_AVAILABLE_AND_VERIFIED"
    CLAIM_VERIFIED_SUPPORTED = "CLAIM_VERIFIED_SUPPORTED"
    PROJECT_EVIDENCE_RECORDED = "PROJECT_EVIDENCE_RECORDED"
    RESUME_PARSE_CONTAINS_SKILL_CLAIM = "RESUME_PARSE_CONTAINS_SKILL_CLAIM"
    QUALIFICATION_VERIFIED_SUPPORTED = "QUALIFICATION_VERIFIED_SUPPORTED"
    EVALUATION_COMPLETED = "EVALUATION_COMPLETED"
    RESUME_PARSE_READY = "RESUME_PARSE_READY"
    REQUIREMENT_MAPPED_TO_SKILL = "REQUIREMENT_MAPPED_TO_SKILL"


class CompletionCriteria(BaseModel):
    """Structured completion condition used to re-evaluate whether a recommendation is resolved."""

    model_config = ConfigDict(from_attributes=True)

    criteria_type: CompletionCriteriaType
    description: str
    skill_id: uuid.UUID | None = None
    assessment_definition_id: uuid.UUID | None = None
    evidence_source_ids: list[uuid.UUID] = Field(default_factory=list)
    claim_ids: list[uuid.UUID] = Field(default_factory=list)
    required_verification_outcome: VerificationOutcome | None = None


class RecommendedAction(BaseModel):
    """Concrete candidate-facing action and referenced safe identifiers."""

    model_config = ConfigDict(from_attributes=True)

    action_type: RecommendationActionType
    instruction: str
    rationale: str
    catalog_coverage: CatalogCoverageStatus
    is_waiting_state: bool = False
    assessment_definition_id: uuid.UUID | None = None
    assessment_identifier: str | None = None
    assessment_title: str | None = None
    assessment_attempt_id: uuid.UUID | None = None
    matched_competency_dimensions: list[CompetencyDimension] = Field(
        default_factory=list
    )
    evidence_source_ids: list[uuid.UUID] = Field(default_factory=list)
    claim_ids: list[uuid.UUID] = Field(default_factory=list)
    potential_match_item_ids: list[uuid.UUID] = Field(default_factory=list)


class RecommendationProvenance(BaseModel):
    """Full traceability back to the role requirement and underlying evidence records."""

    model_config = ConfigDict(from_attributes=True)

    requirement_id: uuid.UUID
    requirement_text: str
    requirement_type: RequirementType
    importance: RequirementImportance
    skill_id: uuid.UUID | None = None
    canonical_skill_name: str | None = None
    gap_status: GapAnalysisStatus
    coverage_status: CandidateSkillCoverageStatus | None = None
    candidate_skill_id: uuid.UUID | None = None
    candidate_claim_ids: list[uuid.UUID] = Field(default_factory=list)
    evidence_item_ids: list[uuid.UUID] = Field(default_factory=list)
    evidence_source_ids: list[uuid.UUID] = Field(default_factory=list)
    verification_result_ids: list[uuid.UUID] = Field(default_factory=list)
    latest_resume_parse_id: uuid.UUID | None = None
    assessment_definition_id: uuid.UUID | None = None
    assessment_attempt_id: uuid.UUID | None = None


class RecommendationItem(BaseModel):
    """Single explainable, prioritized recommendation scoped to one RoleRequirement."""

    model_config = ConfigDict(from_attributes=True)

    recommendation_key: str
    gap_category: GapCategory
    priority_tier: RecommendationPriorityTier
    title: str
    explanation: str
    action: RecommendedAction
    completion_criteria: CompletionCriteria
    provenance: RecommendationProvenance


class TargetRecommendationsReport(BaseModel):
    """
    Deterministic, read-only personalized recommendations report for a candidate target.
    Preserves provenance and disclaimers without numeric readiness scores.

    `total_recommendations`, `category_summary`, `priority_summary`, and
    `importance_summary` reflect the complete recommendation population for the
    target prior to query filtering (`gap_category`, `importance`) and pagination
    (`limit`, `offset`), while `recommendations` contains the filtered and
    paginated slice.
    """

    model_config = ConfigDict(from_attributes=True)

    candidate_target_id: uuid.UUID
    role_title: str
    company: str | None = None
    generated_at: datetime
    total_recommendations: int
    category_summary: dict[str, int]
    priority_summary: dict[str, int]
    importance_summary: dict[str, int] = Field(default_factory=dict)
    recommendations: list[RecommendationItem] = Field(default_factory=list)
    audit_disclaimers: list[str] = Field(default_factory=list)
