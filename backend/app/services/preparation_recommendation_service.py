import enum
import heapq
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.candidate_discipline import CandidateDiscipline
from app.models.competency import CompetencyDimension
from app.models.learning_content import (
    ExternalAccessType,
    ExternalResourceType,
    LearningDifficulty,
    ResourceAvailabilityStatus,
    StudyMaterialType,
)
from app.models.practice import PracticeOutcome, PracticeQuestionType
from app.models.role_requirement import RequirementImportance, RequirementType
from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    PrerequisiteType,
    Subject,
    Topic,
    TopicPrerequisite,
)
from app.models.user import User
from app.repositories.candidate_profile import CandidateProfileRepository
from app.repositories.candidate_target import CandidateTargetRepository
from app.repositories.practice_analytics import PracticeAnalyticsRepository
from app.repositories.preparation_catalog import (
    DisciplineContextRow,
    ExternalResourceCatalogRow,
    PracticeItemCatalogRow,
    PracticeItemTelemetryRow,
    PreparationCatalogRepository,
    PreparationResourcesBatch,
    SkillCompetencyObjectiveRow,
    StudyMaterialCatalogRow,
    TopicContextRow,
)
from app.schemas.recommendation import GapCategory, RecommendationItem
from app.services.practice_analytics_service import (
    PracticePerformanceView,
    to_practice_performance_view,
)
from app.services.recommendation_service import (
    RECOMMENDATION_AUDIT_DISCLAIMERS,
    RecommendationService,
)

PREPARATION_AUDIT_DISCLAIMERS: tuple[str, ...] = (
    *RECOMMENDATION_AUDIT_DISCLAIMERS,
    "Practice activity and learning resource availability are preparation telemetry, not verified skill coverage or formal competency.",
    "Completing practice items or reviewing study materials does not automatically resolve formal placement requirement gaps.",
    "Self-assessed practice completion is tracked separately and never counted as objectively correct.",
    "Missing or zero practice activity does not indicate lack of knowledge or ability.",
)

_MATERIAL_TYPE_RANK: dict[StudyMaterialType, int] = {
    StudyMaterialType.EXPLANATION: 0,
    StudyMaterialType.WORKED_EXAMPLE: 1,
    StudyMaterialType.REVISION_NOTE: 2,
    StudyMaterialType.FORMULA_SHEET: 3,
}

_DIFFICULTY_RANK: dict[LearningDifficulty, int] = {
    LearningDifficulty.BEGINNER: 0,
    LearningDifficulty.INTERMEDIATE: 1,
    LearningDifficulty.ADVANCED: 2,
    LearningDifficulty.EXPERT: 3,
}

_AVAILABILITY_RANK: dict[ResourceAvailabilityStatus, int] = {
    ResourceAvailabilityStatus.AVAILABLE: 0,
    ResourceAvailabilityStatus.UNVERIFIED: 1,
    ResourceAvailabilityStatus.UNAVAILABLE: 2,
}

_ACCESS_TYPE_RANK: dict[ExternalAccessType, int] = {
    ExternalAccessType.FREE: 0,
    ExternalAccessType.FREEMIUM: 1,
    ExternalAccessType.INSTITUTIONAL: 2,
    ExternalAccessType.PAID: 3,
}

_EXCLUDED_FORMAL_GAP_CATEGORIES: frozenset[GapCategory] = frozenset(
    {
        GapCategory.ELIGIBILITY_GAP,
        GapCategory.RESUME_GAP,
        GapCategory.UNMAPPED_REQUIREMENT,
    }
)


# ==============================================================================
# Domain Exceptions & Enums
# ==============================================================================


class PreparationRecommendationError(Exception):
    """Base exception for read-only PreparationRecommendationService operations."""


class PreparationTargetNotFoundError(PreparationRecommendationError):
    """Raised when an explicit candidate target does not exist or is unowned."""


class PreparationFilterNotFoundError(PreparationRecommendationError):
    """Raised when a requested taxonomy filter entity is missing or inactive."""


class PreparationValidationError(PreparationRecommendationError):
    """Raised when pagination or limit parameters are invalid."""


class PreparationCoverageStatus(enum.StrEnum):
    """Whether preparation resources could be resolved for a recommendation."""

    RESOURCES_AVAILABLE = "RESOURCES_AVAILABLE"
    NO_MAPPED_TOPICS = "NO_MAPPED_TOPICS"
    NOT_APPLICABLE_FOR_GAP = "NOT_APPLICABLE_FOR_GAP"
    WAITING_FOR_FORMAL_STATE = "WAITING_FOR_FORMAL_STATE"


class PracticeGuidanceStatus(enum.StrEnum):
    """Deterministic practice-aware next-action guidance state."""

    NO_PRACTICE_ITEMS_AVAILABLE = "NO_PRACTICE_ITEMS_AVAILABLE"
    PRACTICE_NOT_STARTED = "PRACTICE_NOT_STARTED"
    REVIEW_AND_RETRY_INCORRECT = "REVIEW_AND_RETRY_INCORRECT"
    PRACTICE_PARTIALLY_CORRECT = "PRACTICE_PARTIALLY_CORRECT"
    PRACTICE_CORRECT_ON_ATTEMPTED = "PRACTICE_CORRECT_ON_ATTEMPTED"
    REVISIT_CONCEPT_BEFORE_RETRY = "REVISIT_CONCEPT_BEFORE_RETRY"
    SELF_ASSESSED_COMPLETED = "SELF_ASSESSED_COMPLETED"


# ==============================================================================
# Read-Only Domain Contracts
# ==============================================================================


@dataclass(frozen=True)
class StudyMaterialSuggestionView:
    id: uuid.UUID
    identifier: str
    version: int
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None
    material_type: StudyMaterialType
    title: str
    summary: str
    difficulty: LearningDifficulty
    estimated_minutes: int | None
    order_index: int
    is_learning_objective_match: bool


@dataclass(frozen=True)
class ExternalResourceSuggestionView:
    resource_id: uuid.UUID
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None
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


@dataclass(frozen=True)
class PracticeItemSuggestionView:
    id: uuid.UUID
    identifier: str
    version: int
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None
    question_type: PracticeQuestionType
    title: str
    difficulty: LearningDifficulty
    estimated_minutes: int | None
    is_learning_objective_match: bool
    total_attempts: int
    objective_attempts_count: int
    correct_attempts: int
    partially_correct_attempts: int
    incorrect_attempts: int
    self_assessed_attempts_count: int
    latest_attempt_outcome: PracticeOutcome | None
    latest_objective_outcome: PracticeOutcome | None
    self_assessed_completed: bool


@dataclass(frozen=True)
class PreparationGuidanceView:
    coverage_status: PreparationCoverageStatus
    practice_guidance_status: PracticeGuidanceStatus | None
    guidance_summary: str
    mapped_topics: list[TopicContextRow]
    matched_learning_objective_ids: list[uuid.UUID]
    study_materials: list[StudyMaterialSuggestionView]
    external_resources: list[ExternalResourceSuggestionView]
    practice_items: list[PracticeItemSuggestionView]
    content_exposure_tracked: bool = False


@dataclass(frozen=True)
class EnrichedFormalRecommendationView:
    formal_recommendation: RecommendationItem
    preparation: PreparationGuidanceView


@dataclass(frozen=True)
class GeneralPreparationItemView:
    topic: TopicContextRow
    discipline_ids: list[uuid.UUID]
    required_prerequisite_topic_ids: list[uuid.UUID]
    practice_summary: PracticePerformanceView | None
    preparation: PreparationGuidanceView


@dataclass(frozen=True)
class PreparationRecommendationsView:
    generated_at: datetime
    has_active_target: bool
    candidate_target_id: uuid.UUID | None
    role_title: str | None
    company: str | None
    selected_disciplines_count: int
    discipline_selection_prompt: str | None
    formal_recommendations: list[EnrichedFormalRecommendationView]
    total_formal_recommendations: int
    general_preparation: list[GeneralPreparationItemView]
    total_general_topics: int
    content_exposure_tracked: bool
    disclaimers: list[str]


# ==============================================================================
# Service Implementation
# ==============================================================================


class PreparationRecommendationService:
    """
    Strictly read-only, candidate-scoped domain service composing Phase 5
    formal recommendations with Phase 6.2-6.5 taxonomy, learning resources,
    and practice telemetry.
    """

    def __init__(self, db: Session) -> None:
        self.db = db
        self.recommendation_service = RecommendationService(db)
        self.catalog_repo = PreparationCatalogRepository(db)
        self.analytics_repo = PracticeAnalyticsRepository(db)
        self.profile_repo = CandidateProfileRepository(db)
        self.target_repo = CandidateTargetRepository(db)

    def get_preparation_recommendations(
        self,
        user: User,
        *,
        target_id: uuid.UUID | None = None,
        include_general: bool = True,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
        gap_category: GapCategory | None = None,
        importance: RequirementImportance | None = None,
        items_per_group_limit: int = 3,
        limit: int = 20,
        offset: int = 0,
    ) -> PreparationRecommendationsView:
        if items_per_group_limit < 1 or items_per_group_limit > 10:
            raise PreparationValidationError(
                "items_per_group_limit must be between 1 and 10."
            )
        if limit < 1 or limit > 50:
            raise PreparationValidationError("limit must be between 1 and 50.")
        if offset < 0:
            raise PreparationValidationError("offset must be non-negative.")

        self._validate_taxonomy_filters(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
        )

        # 1. Resolve target context & formal Phase 5 recommendations
        profile = self.profile_repo.get_by_user_id(user.id)
        resolved_target_id = target_id
        if resolved_target_id is None and profile is not None:
            active_target = self.target_repo.get_active_target(profile.id)
            if active_target is not None:
                resolved_target_id = active_target.id

        formal_items: list[RecommendationItem] = []
        total_formal = 0
        role_title: str | None = None
        company: str | None = None

        if resolved_target_id is not None:
            try:
                formal_report = self.recommendation_service.get_target_recommendations(
                    user,
                    resolved_target_id,
                    gap_category=gap_category,
                    importance=importance,
                    limit=limit,
                    offset=offset,
                )
            except HTTPException as exc:
                if exc.status_code == 404:
                    raise PreparationTargetNotFoundError(
                        "Candidate target not found."
                    ) from exc
                raise
            formal_items = formal_report.recommendations
            total_formal = formal_report.total_recommendations
            role_title = formal_report.role_title
            company = formal_report.company

        # 2. Resolve eligible skill mappings for formal recommendations (1 batched call)
        eligible_skill_ids: list[uuid.UUID] = []
        for rec in formal_items:
            if (
                self._is_formal_rec_eligible(rec)
                and rec.provenance.skill_id is not None
            ):
                eligible_skill_ids.append(rec.provenance.skill_id)

        skill_mappings = self.catalog_repo.resolve_skill_mappings(eligible_skill_ids)
        comp_objs_by_skill: dict[uuid.UUID, list[SkillCompetencyObjectiveRow]] = {}
        for row in skill_mappings.competency_objectives:
            comp_objs_by_skill.setdefault(row.skill_id, []).append(row)

        topic_ids_by_skill: dict[uuid.UUID, list[uuid.UUID]] = {}
        for tm in skill_mappings.topic_mappings:
            topic_ids_by_skill.setdefault(tm.skill_id, []).append(tm.topic_id)

        # 3. Resolve general preparation topics from CandidateDiscipline preferences
        selected_disciplines_count = 0
        discipline_selection_prompt: str | None = None
        general_topic_entries: list[
            tuple[TopicContextRow, list[uuid.UUID], list[uuid.UUID]]
        ] = []
        total_general_topics = 0

        if include_general:
            (
                selected_disciplines_count,
                discipline_selection_prompt,
                all_general_entries,
            ) = self._resolve_general_topics(
                profile_id=profile.id if profile is not None else None,
                discipline_id=discipline_id,
                subject_id=subject_id,
                topic_id=topic_id,
            )
            total_general_topics = len(all_general_entries)
            general_topic_entries = all_general_entries[offset : offset + limit]

        # 4. Collect union of topic_ids & lo_ids across formal + general for 1 resource batch
        all_topic_ids: set[uuid.UUID] = set()
        all_lo_ids: set[uuid.UUID] = set()

        formal_mapping_plan: dict[
            str, tuple[list[TopicContextRow], list[uuid.UUID]]
        ] = {}
        for rec in formal_items:
            if not self._is_formal_rec_eligible(rec) or rec.provenance.skill_id is None:
                continue
            skill_id = rec.provenance.skill_id
            mapped_topics, matched_lo_ids = self._select_topics_and_los_for_skill(
                skill_id=skill_id,
                req_type=rec.provenance.requirement_type,
                comp_rows=comp_objs_by_skill.get(skill_id, []),
                topic_skill_ids=topic_ids_by_skill.get(skill_id, []),
                topics_by_id=skill_mappings.topics_by_id,
            )
            formal_mapping_plan[rec.recommendation_key] = (
                mapped_topics,
                matched_lo_ids,
            )
            for t in mapped_topics:
                all_topic_ids.add(t.topic_id)
            all_lo_ids.update(matched_lo_ids)

        for topic_ctx, _, _ in general_topic_entries:
            all_topic_ids.add(topic_ctx.topic_id)

        resources_batch = self.catalog_repo.fetch_preparation_resources(
            all_topic_ids, all_lo_ids
        )

        # 5. Batch-fetch candidate practice telemetry for all discovered practice items
        all_item_identifiers = [pi.identifier for pi in resources_batch.practice_items]
        telemetry_by_identifier = self.catalog_repo.fetch_candidate_practice_telemetry(
            user.id, all_item_identifiers
        )

        # 6. Reuse PracticeAnalyticsRepository for topic-level practice summaries
        topic_perf_by_id = self._fetch_topic_practice_summaries(
            user.id,
            {t.topic_id for t, _, _ in general_topic_entries},
        )

        # 7. Assemble enriched formal recommendations
        enriched_formal: list[EnrichedFormalRecommendationView] = []
        for rec in formal_items:
            guidance = self._build_formal_guidance(
                rec=rec,
                mapping_plan=formal_mapping_plan.get(rec.recommendation_key),
                resources_batch=resources_batch,
                telemetry_by_identifier=telemetry_by_identifier,
                items_per_group_limit=items_per_group_limit,
            )
            enriched_formal.append(
                EnrichedFormalRecommendationView(
                    formal_recommendation=rec,
                    preparation=guidance,
                )
            )

        # 8. Assemble general preparation items using the same shared bundle helper
        general_items: list[GeneralPreparationItemView] = []
        for topic_ctx, disc_ids, prereq_ids in general_topic_entries:
            guidance = self._build_topic_preparation_bundle(
                mapped_topics=[topic_ctx],
                preferred_lo_ids=[],
                resources_batch=resources_batch,
                telemetry_by_identifier=telemetry_by_identifier,
                items_per_group_limit=items_per_group_limit,
            )
            general_items.append(
                GeneralPreparationItemView(
                    topic=topic_ctx,
                    discipline_ids=disc_ids,
                    required_prerequisite_topic_ids=prereq_ids,
                    practice_summary=topic_perf_by_id.get(topic_ctx.topic_id),
                    preparation=guidance,
                )
            )

        return PreparationRecommendationsView(
            generated_at=datetime.now(UTC),
            has_active_target=resolved_target_id is not None,
            candidate_target_id=resolved_target_id,
            role_title=role_title,
            company=company,
            selected_disciplines_count=selected_disciplines_count,
            discipline_selection_prompt=discipline_selection_prompt,
            formal_recommendations=enriched_formal,
            total_formal_recommendations=total_formal,
            general_preparation=general_items,
            total_general_topics=total_general_topics,
            content_exposure_tracked=False,
            disclaimers=list(PREPARATION_AUDIT_DISCLAIMERS),
        )

    # -------------------------------------------------------------------------
    # Shared Preparation Bundle Builder (Formal & General)
    # -------------------------------------------------------------------------

    def _build_topic_preparation_bundle(
        self,
        *,
        mapped_topics: list[TopicContextRow],
        preferred_lo_ids: list[uuid.UUID],
        resources_batch: PreparationResourcesBatch,
        telemetry_by_identifier: dict[str, PracticeItemTelemetryRow],
        items_per_group_limit: int,
    ) -> PreparationGuidanceView:
        if not mapped_topics:
            return PreparationGuidanceView(
                coverage_status=PreparationCoverageStatus.NO_MAPPED_TOPICS,
                practice_guidance_status=None,
                guidance_summary=(
                    "No active curriculum topics are mapped to this requirement yet."
                ),
                mapped_topics=[],
                matched_learning_objective_ids=[],
                study_materials=[],
                external_resources=[],
                practice_items=[],
                content_exposure_tracked=False,
            )

        topic_id_set = {t.topic_id for t in mapped_topics}
        lo_id_set = set(preferred_lo_ids)

        # Study materials
        eligible_sm = [
            sm
            for sm in resources_batch.study_materials
            if sm.topic_id in topic_id_set
            or (
                sm.learning_objective_id is not None
                and sm.learning_objective_id in lo_id_set
            )
        ]
        sorted_sm = sorted(
            eligible_sm,
            key=lambda sm: self._study_material_sort_key(sm, lo_id_set),
        )[:items_per_group_limit]
        material_views = [
            StudyMaterialSuggestionView(
                id=sm.id,
                identifier=sm.identifier,
                version=sm.version,
                topic_id=sm.topic_id,
                learning_objective_id=sm.learning_objective_id,
                material_type=sm.material_type,
                title=sm.title,
                summary=sm.summary,
                difficulty=sm.difficulty,
                estimated_minutes=sm.estimated_minutes,
                order_index=sm.order_index,
                is_learning_objective_match=(
                    sm.learning_objective_id is not None
                    and sm.learning_objective_id in lo_id_set
                ),
            )
            for sm in sorted_sm
        ]

        # External resources
        eligible_er = [
            er
            for er in resources_batch.external_resources
            if er.topic_id in topic_id_set
            or (
                er.learning_objective_id is not None
                and er.learning_objective_id in lo_id_set
            )
        ]
        sorted_er = sorted(
            eligible_er,
            key=lambda er: self._external_resource_sort_key(er, lo_id_set),
        )[:items_per_group_limit]
        external_views = [
            ExternalResourceSuggestionView(
                resource_id=er.resource_id,
                topic_id=er.topic_id,
                learning_objective_id=er.learning_objective_id,
                url=er.url,
                title=er.title,
                description=er.description,
                provider=er.provider,
                resource_type=er.resource_type,
                difficulty=er.difficulty,
                access_type=er.access_type,
                availability_status=er.availability_status,
                order_index=er.order_index,
                is_learning_objective_match=(
                    er.learning_objective_id is not None
                    and er.learning_objective_id in lo_id_set
                ),
            )
            for er in sorted_er
        ]

        # Practice items & practice-aware guidance
        eligible_pi = [
            pi
            for pi in resources_batch.practice_items
            if pi.topic_id in topic_id_set
            or (
                pi.learning_objective_id is not None
                and pi.learning_objective_id in lo_id_set
            )
        ]
        practice_status, guidance_summary = self._derive_practice_guidance(
            eligible_pi, telemetry_by_identifier
        )

        sorted_pi = sorted(
            eligible_pi,
            key=lambda pi: self._practice_item_sort_key(
                pi, lo_id_set, telemetry_by_identifier
            ),
        )[:items_per_group_limit]

        practice_views: list[PracticeItemSuggestionView] = []
        for pi in sorted_pi:
            tel = telemetry_by_identifier.get(pi.identifier.strip().lower())
            practice_views.append(
                PracticeItemSuggestionView(
                    id=pi.id,
                    identifier=pi.identifier,
                    version=pi.version,
                    topic_id=pi.topic_id,
                    learning_objective_id=pi.learning_objective_id,
                    question_type=pi.question_type,
                    title=pi.title,
                    difficulty=pi.difficulty,
                    estimated_minutes=pi.estimated_minutes,
                    is_learning_objective_match=(
                        pi.learning_objective_id is not None
                        and pi.learning_objective_id in lo_id_set
                    ),
                    total_attempts=tel.total_attempts if tel else 0,
                    objective_attempts_count=tel.objective_attempts_count if tel else 0,
                    correct_attempts=tel.correct_attempts if tel else 0,
                    partially_correct_attempts=(
                        tel.partially_correct_attempts if tel else 0
                    ),
                    incorrect_attempts=tel.incorrect_attempts if tel else 0,
                    self_assessed_attempts_count=(
                        tel.self_assessed_attempts_count if tel else 0
                    ),
                    latest_attempt_outcome=tel.latest_attempt_outcome if tel else None,
                    latest_objective_outcome=(
                        tel.latest_objective_outcome if tel else None
                    ),
                    self_assessed_completed=(
                        tel.self_assessed_completed if tel else False
                    ),
                )
            )

        return PreparationGuidanceView(
            coverage_status=PreparationCoverageStatus.RESOURCES_AVAILABLE,
            practice_guidance_status=practice_status,
            guidance_summary=guidance_summary,
            mapped_topics=mapped_topics,
            matched_learning_objective_ids=preferred_lo_ids,
            study_materials=material_views,
            external_resources=external_views,
            practice_items=practice_views,
            content_exposure_tracked=False,
        )

    # -------------------------------------------------------------------------
    # Formal Recommendation Enrichment Helpers
    # -------------------------------------------------------------------------

    @staticmethod
    def _is_formal_rec_eligible(rec: RecommendationItem) -> bool:
        if rec.gap_category in _EXCLUDED_FORMAL_GAP_CATEGORIES:
            return False
        if rec.action.is_waiting_state:
            return False
        return True

    def _build_formal_guidance(
        self,
        *,
        rec: RecommendationItem,
        mapping_plan: tuple[list[TopicContextRow], list[uuid.UUID]] | None,
        resources_batch: PreparationResourcesBatch,
        telemetry_by_identifier: dict[str, PracticeItemTelemetryRow],
        items_per_group_limit: int,
    ) -> PreparationGuidanceView:
        if rec.gap_category in _EXCLUDED_FORMAL_GAP_CATEGORIES:
            return PreparationGuidanceView(
                coverage_status=PreparationCoverageStatus.NOT_APPLICABLE_FOR_GAP,
                practice_guidance_status=None,
                guidance_summary=(
                    f"Preparation resources are not attached for {rec.gap_category.value}."
                ),
                mapped_topics=[],
                matched_learning_objective_ids=[],
                study_materials=[],
                external_resources=[],
                practice_items=[],
                content_exposure_tracked=False,
            )

        if rec.action.is_waiting_state:
            return PreparationGuidanceView(
                coverage_status=PreparationCoverageStatus.WAITING_FOR_FORMAL_STATE,
                practice_guidance_status=None,
                guidance_summary=(
                    "Preparation suggestions are withheld while waiting for formal evaluation or resume parsing."
                ),
                mapped_topics=[],
                matched_learning_objective_ids=[],
                study_materials=[],
                external_resources=[],
                practice_items=[],
                content_exposure_tracked=False,
            )

        mapped_topics, matched_lo_ids = mapping_plan if mapping_plan else ([], [])
        return self._build_topic_preparation_bundle(
            mapped_topics=mapped_topics,
            preferred_lo_ids=matched_lo_ids,
            resources_batch=resources_batch,
            telemetry_by_identifier=telemetry_by_identifier,
            items_per_group_limit=items_per_group_limit,
        )

    @staticmethod
    def _dimension_rank(
        dimension: CompetencyDimension, req_type: RequirementType
    ) -> int:
        if req_type == RequirementType.EXPERIENCE:
            if dimension == CompetencyDimension.PRACTICAL_IMPLEMENTATION:
                return 0
            if dimension in (
                CompetencyDimension.DEBUGGING_CODE_COMPREHENSION,
                CompetencyDimension.SYSTEM_DESIGN_TRADEOFFS,
            ):
                return 1
            return 2
        if dimension in (
            CompetencyDimension.KNOWLEDGE,
            CompetencyDimension.DEBUGGING_CODE_COMPREHENSION,
        ):
            return 0
        if dimension == CompetencyDimension.PRACTICAL_IMPLEMENTATION:
            return 1
        return 2

    def _select_topics_and_los_for_skill(
        self,
        *,
        skill_id: uuid.UUID,
        req_type: RequirementType,
        comp_rows: list[SkillCompetencyObjectiveRow],
        topic_skill_ids: list[uuid.UUID],
        topics_by_id: dict[uuid.UUID, TopicContextRow],
    ) -> tuple[list[TopicContextRow], list[uuid.UUID]]:
        _ = skill_id
        lo_ranked: list[tuple[int, str, uuid.UUID, uuid.UUID]] = []
        lo_topic_ids: set[uuid.UUID] = set()
        for row in comp_rows:
            if (
                row.learning_objective_id is not None
                and row.topic_id is not None
                and row.topic_id in topics_by_id
            ):
                dim_rank = self._dimension_rank(row.dimension, req_type)
                lo_ident = row.learning_objective_identifier or ""
                lo_ranked.append(
                    (dim_rank, lo_ident, row.learning_objective_id, row.topic_id)
                )
                lo_topic_ids.add(row.topic_id)

        lo_ranked.sort(key=lambda item: (item[0], item[1], str(item[2])))
        matched_lo_ids = list(dict.fromkeys(item[2] for item in lo_ranked))

        candidate_topic_ids = set(lo_topic_ids) | {
            tid for tid in topic_skill_ids if tid in topics_by_id
        }
        sorted_topics = sorted(
            (topics_by_id[tid] for tid in candidate_topic_ids),
            key=lambda t: (
                0 if t.topic_id in lo_topic_ids else 1,
                t.subject_identifier,
                t.topic_order_index,
                t.topic_identifier,
                str(t.topic_id),
            ),
        )
        return sorted_topics, matched_lo_ids

    # -------------------------------------------------------------------------
    # General Preparation & Taxonomy Helpers
    # -------------------------------------------------------------------------

    def _validate_taxonomy_filters(
        self,
        *,
        discipline_id: uuid.UUID | None,
        subject_id: uuid.UUID | None,
        topic_id: uuid.UUID | None,
    ) -> None:
        if discipline_id is not None:
            disc = self.db.execute(
                select(EngineeringDiscipline.id).where(
                    EngineeringDiscipline.id == discipline_id,
                    EngineeringDiscipline.is_active.is_(True),
                )
            ).scalar_one_or_none()
            if disc is None:
                raise PreparationFilterNotFoundError(
                    "Engineering discipline not found or inactive."
                )

        if subject_id is not None:
            subj = self.db.execute(
                select(Subject.id).where(
                    Subject.id == subject_id,
                    Subject.is_active.is_(True),
                )
            ).scalar_one_or_none()
            if subj is None:
                raise PreparationFilterNotFoundError("Subject not found or inactive.")

        if topic_id is not None:
            topic = self.db.execute(
                select(Topic.id)
                .join(Subject, Subject.id == Topic.subject_id)
                .where(
                    Topic.id == topic_id,
                    Topic.is_active.is_(True),
                    Subject.is_active.is_(True),
                )
            ).scalar_one_or_none()
            if topic is None:
                raise PreparationFilterNotFoundError("Topic not found or inactive.")

    def _resolve_general_topics(
        self,
        *,
        profile_id: uuid.UUID | None,
        discipline_id: uuid.UUID | None,
        subject_id: uuid.UUID | None,
        topic_id: uuid.UUID | None,
    ) -> tuple[
        int,
        str | None,
        list[tuple[TopicContextRow, list[uuid.UUID], list[uuid.UUID]]],
    ]:
        if profile_id is None:
            return (
                0,
                "Complete your candidate profile and select engineering disciplines to receive general preparation recommendations.",
                [],
            )

        disc_rows = self.db.execute(
            select(
                CandidateDiscipline.discipline_id,
                CandidateDiscipline.is_primary,
                EngineeringDiscipline.identifier,
                EngineeringDiscipline.name,
            )
            .join(
                EngineeringDiscipline,
                EngineeringDiscipline.id == CandidateDiscipline.discipline_id,
            )
            .where(
                CandidateDiscipline.candidate_profile_id == profile_id,
                EngineeringDiscipline.is_active.is_(True),
            )
            .order_by(
                CandidateDiscipline.is_primary.desc(),
                EngineeringDiscipline.identifier.asc(),
            )
        ).all()

        selected_count = len(disc_rows)
        if selected_count == 0:
            return (
                0,
                "Select one or more engineering disciplines in your profile to receive general preparation recommendations.",
                [],
            )

        disc_rank_by_id = {row.discipline_id: idx for idx, row in enumerate(disc_rows)}
        if discipline_id is not None:
            if discipline_id not in disc_rank_by_id:
                return selected_count, None, []
            target_disc_ids = [discipline_id]
        else:
            target_disc_ids = list(disc_rank_by_id)

        # Batched active taxonomy traversal for selected disciplines
        tax_stmt = (
            select(
                Topic.id.label("topic_id"),
                Topic.identifier.label("topic_identifier"),
                Topic.name.label("topic_name"),
                Topic.order_index.label("topic_order_index"),
                Subject.id.label("subject_id"),
                Subject.identifier.label("subject_identifier"),
                Subject.name.label("subject_name"),
                DisciplineSubject.is_core,
                DisciplineSubject.order_index.label("ds_order_index"),
                EngineeringDiscipline.id.label("discipline_id"),
                EngineeringDiscipline.identifier.label("discipline_identifier"),
                EngineeringDiscipline.name.label("discipline_name"),
            )
            .join(Subject, Subject.id == Topic.subject_id)
            .join(DisciplineSubject, DisciplineSubject.subject_id == Subject.id)
            .join(
                EngineeringDiscipline,
                EngineeringDiscipline.id == DisciplineSubject.discipline_id,
            )
            .where(
                EngineeringDiscipline.id.in_(target_disc_ids),
                EngineeringDiscipline.is_active.is_(True),
                Subject.is_active.is_(True),
                Topic.is_active.is_(True),
            )
        )
        if subject_id is not None:
            tax_stmt = tax_stmt.where(Subject.id == subject_id)
        if topic_id is not None:
            tax_stmt = tax_stmt.where(Topic.id == topic_id)

        tax_rows = self.db.execute(tax_stmt).all()
        if not tax_rows:
            return selected_count, None, []

        # Aggregate topic contexts & base deterministic rank
        topic_base_rank: dict[uuid.UUID, tuple[int, int, int, str, int, str]] = {}
        topic_meta: dict[uuid.UUID, tuple[str, str, int, uuid.UUID, str, str]] = {}
        disciplines_by_topic: dict[uuid.UUID, dict[uuid.UUID, DisciplineContextRow]] = (
            {}
        )

        for r in tax_rows:
            tid = r.topic_id
            if tid not in topic_meta:
                topic_meta[tid] = (
                    r.topic_identifier,
                    r.topic_name,
                    int(r.topic_order_index),
                    r.subject_id,
                    r.subject_identifier,
                    r.subject_name,
                )
                disciplines_by_topic[tid] = {}

            d_rank = disc_rank_by_id.get(r.discipline_id, len(disc_rank_by_id))
            candidate_rank = (
                d_rank,
                0 if r.is_core else 1,
                int(r.ds_order_index),
                r.subject_identifier,
                int(r.topic_order_index),
                r.topic_identifier,
            )
            if tid not in topic_base_rank or candidate_rank < topic_base_rank[tid]:
                topic_base_rank[tid] = candidate_rank

            if r.discipline_id not in disciplines_by_topic[tid]:
                disciplines_by_topic[tid][r.discipline_id] = DisciplineContextRow(
                    discipline_id=r.discipline_id,
                    identifier=r.discipline_identifier,
                    name=r.discipline_name,
                    is_core=bool(r.is_core),
                    order_index=int(r.ds_order_index),
                )

        topic_ids = list(topic_meta.keys())

        # Fetch REQUIRED prerequisites in 1 batched query
        prereq_rows = self.db.execute(
            select(
                TopicPrerequisite.topic_id,
                TopicPrerequisite.prerequisite_topic_id,
            ).where(
                TopicPrerequisite.topic_id.in_(topic_ids),
                TopicPrerequisite.relationship_type == PrerequisiteType.REQUIRED,
            )
        ).all()

        prereqs_by_topic: dict[uuid.UUID, list[uuid.UUID]] = {
            tid: [] for tid in topic_ids
        }
        dependents_by_prereq: dict[uuid.UUID, list[uuid.UUID]] = {
            tid: [] for tid in topic_ids
        }
        in_degree: dict[uuid.UUID, int] = dict.fromkeys(topic_ids, 0)
        topic_id_set = set(topic_ids)

        for pr in prereq_rows:
            if pr.prerequisite_topic_id in topic_id_set:
                prereqs_by_topic[pr.topic_id].append(pr.prerequisite_topic_id)
                dependents_by_prereq[pr.prerequisite_topic_id].append(pr.topic_id)
                in_degree[pr.topic_id] += 1

        # Deterministic topological sort respecting base discipline/core/order rank
        heap: list[tuple[tuple[int, int, int, str, int, str], uuid.UUID]] = []
        for tid in topic_ids:
            if in_degree[tid] == 0:
                heapq.heappush(heap, (topic_base_rank[tid], tid))

        ordered_topic_ids: list[uuid.UUID] = []
        while heap:
            _, tid = heapq.heappop(heap)
            ordered_topic_ids.append(tid)
            for dep_id in dependents_by_prereq[tid]:
                in_degree[dep_id] -= 1
                if in_degree[dep_id] == 0:
                    heapq.heappush(heap, (topic_base_rank[dep_id], dep_id))

        # Fallback if a cycle ever existed in legacy data
        if len(ordered_topic_ids) < len(topic_ids):
            seen = set(ordered_topic_ids)
            remaining = sorted(
                (tid for tid in topic_ids if tid not in seen),
                key=lambda tid: topic_base_rank[tid],
            )
            ordered_topic_ids.extend(remaining)

        result: list[tuple[TopicContextRow, list[uuid.UUID], list[uuid.UUID]]] = []
        for tid in ordered_topic_ids:
            meta = topic_meta[tid]
            sorted_discs = sorted(
                disciplines_by_topic[tid].values(),
                key=lambda d: (
                    disc_rank_by_id.get(d.discipline_id, len(disc_rank_by_id)),
                    0 if d.is_core else 1,
                    d.order_index,
                    d.identifier,
                ),
            )
            ctx = TopicContextRow(
                topic_id=tid,
                topic_identifier=meta[0],
                topic_name=meta[1],
                topic_order_index=meta[2],
                subject_id=meta[3],
                subject_identifier=meta[4],
                subject_name=meta[5],
                disciplines=tuple(sorted_discs),
            )
            result.append(
                (
                    ctx,
                    [d.discipline_id for d in sorted_discs],
                    prereqs_by_topic[tid],
                )
            )

        return selected_count, None, result

    def _fetch_topic_practice_summaries(
        self,
        user_id: uuid.UUID,
        topic_ids: set[uuid.UUID],
    ) -> dict[uuid.UUID, PracticePerformanceView]:
        if not topic_ids:
            return {}
        metrics_by_tid = self.analytics_repo.get_topic_metrics_by_ids(
            user_id, topic_ids
        )
        return {
            tid: to_practice_performance_view(metrics)
            for tid, metrics in metrics_by_tid.items()
        }

    # -------------------------------------------------------------------------
    # Deterministic Practice Guidance & Resource Ranking Helpers
    # -------------------------------------------------------------------------

    @staticmethod
    def _derive_practice_guidance(
        eligible_items: list[PracticeItemCatalogRow],
        telemetry_by_identifier: dict[str, PracticeItemTelemetryRow],
    ) -> tuple[PracticeGuidanceStatus, str]:
        if not eligible_items:
            return (
                PracticeGuidanceStatus.NO_PRACTICE_ITEMS_AVAILABLE,
                "No published practice items are currently available; review the listed study materials and external resources.",
            )

        attempted_tels = [
            tel
            for pi in eligible_items
            if (tel := telemetry_by_identifier.get(pi.identifier.strip().lower()))
            is not None
            and tel.total_attempts > 0
        ]

        if not attempted_tels:
            return (
                PracticeGuidanceStatus.PRACTICE_NOT_STARTED,
                "No practice attempts recorded yet. Start with introductory study materials and unattempted practice items.",
            )

        has_repeated_unsuccessful = any(
            tel.objective_attempts_count >= 2 and tel.correct_attempts == 0
            for tel in attempted_tels
        )
        if has_repeated_unsuccessful:
            return (
                PracticeGuidanceStatus.REVISIT_CONCEPT_BEFORE_RETRY,
                "Multiple objective attempts have not yet reached a correct outcome. Revisit core explanations and worked examples before retrying.",
            )

        has_latest_incorrect = any(
            tel.latest_objective_outcome == PracticeOutcome.INCORRECT
            for tel in attempted_tels
        )
        if has_latest_incorrect:
            return (
                PracticeGuidanceStatus.REVIEW_AND_RETRY_INCORRECT,
                "Review explanations or worked examples and retry practice items whose latest objective outcome was incorrect.",
            )

        has_latest_partial = any(
            tel.latest_objective_outcome == PracticeOutcome.PARTIALLY_CORRECT
            for tel in attempted_tels
        )
        if has_latest_partial:
            return (
                PracticeGuidanceStatus.PRACTICE_PARTIALLY_CORRECT,
                "Review revision notes or worked examples and retry partially correct practice items.",
            )

        objective_attempted = [
            tel for tel in attempted_tels if tel.objective_attempts_count > 0
        ]
        if objective_attempted and all(
            tel.latest_objective_outcome == PracticeOutcome.CORRECT
            for tel in objective_attempted
        ):
            unattempted_count = len(eligible_items) - len(attempted_tels)
            if unattempted_count > 0:
                return (
                    PracticeGuidanceStatus.PRACTICE_CORRECT_ON_ATTEMPTED,
                    "Latest objective attempts on practiced items were correct; try remaining unattempted items in this scope. Practice results do not establish broad mastery or resolve formal gaps.",
                )
            return (
                PracticeGuidanceStatus.PRACTICE_CORRECT_ON_ATTEMPTED,
                "Latest objective attempts on available practice items were correct. Practice completion does not establish broad mastery or resolve formal requirement gaps.",
            )

        return (
            PracticeGuidanceStatus.SELF_ASSESSED_COMPLETED,
            "Self-assessed practice items have been marked completed; self-assessed completion is tracked separately from objective correctness.",
        )

    @staticmethod
    def _study_material_sort_key(
        sm: StudyMaterialCatalogRow, lo_id_set: set[uuid.UUID]
    ) -> tuple[int, int, int, int, str, str]:
        is_lo = (
            0
            if sm.learning_objective_id is not None
            and sm.learning_objective_id in lo_id_set
            else 1
        )
        return (
            is_lo,
            _MATERIAL_TYPE_RANK[sm.material_type],
            _DIFFICULTY_RANK[sm.difficulty],
            sm.order_index,
            sm.identifier,
            str(sm.id),
        )

    @staticmethod
    def _external_resource_sort_key(
        er: ExternalResourceCatalogRow, lo_id_set: set[uuid.UUID]
    ) -> tuple[int, int, int, int, str, str]:
        is_lo = (
            0
            if er.learning_objective_id is not None
            and er.learning_objective_id in lo_id_set
            else 1
        )
        return (
            is_lo,
            _AVAILABILITY_RANK[er.availability_status],
            _ACCESS_TYPE_RANK[er.access_type],
            er.order_index,
            er.title,
            str(er.resource_id),
        )

    @staticmethod
    def _practice_item_sort_key(
        pi: PracticeItemCatalogRow,
        lo_id_set: set[uuid.UUID],
        telemetry_by_identifier: dict[str, PracticeItemTelemetryRow],
    ) -> tuple[int, int, int, str, str]:
        is_lo = (
            0
            if pi.learning_objective_id is not None
            and pi.learning_objective_id in lo_id_set
            else 1
        )
        tel = telemetry_by_identifier.get(pi.identifier.strip().lower())
        if tel is None or tel.total_attempts == 0:
            state_rank = 0
        elif tel.latest_objective_outcome == PracticeOutcome.INCORRECT:
            state_rank = 1
        elif tel.latest_objective_outcome == PracticeOutcome.PARTIALLY_CORRECT:
            state_rank = 2
        elif tel.objective_attempts_count == 0 and tel.self_assessed_completed:
            state_rank = 3
        else:
            state_rank = 4

        return (
            is_lo,
            state_rank,
            _DIFFICULTY_RANK[pi.difficulty],
            pi.identifier,
            str(pi.id),
        )
