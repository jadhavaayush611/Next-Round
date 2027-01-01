import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import String, and_, case, cast, func, or_, select
from sqlalchemy.orm import Session

from app.models.competency import Competency, CompetencyDimension
from app.models.learning_content import (
    ContentStatus,
    ExternalAccessType,
    ExternalResource,
    ExternalResourceTopic,
    ExternalResourceType,
    LearningDifficulty,
    ResourceAvailabilityStatus,
    StudyMaterial,
    StudyMaterialType,
)
from app.models.practice import (
    PracticeAttempt,
    PracticeEvaluation,
    PracticeItem,
    PracticeOutcome,
    PracticeQuestionType,
)
from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    LearningObjective,
    Subject,
    Topic,
    TopicSkill,
)

# ==============================================================================
# Structured Repository Rows (Read-Only Contracts for Stage 2)
# ==============================================================================


@dataclass(frozen=True)
class DisciplineContextRow:
    discipline_id: uuid.UUID
    identifier: str
    name: str
    is_core: bool
    order_index: int


@dataclass(frozen=True)
class TopicContextRow:
    topic_id: uuid.UUID
    topic_identifier: str
    topic_name: str
    topic_order_index: int
    subject_id: uuid.UUID
    subject_identifier: str
    subject_name: str
    disciplines: tuple[DisciplineContextRow, ...]


@dataclass(frozen=True)
class SkillCompetencyObjectiveRow:
    skill_id: uuid.UUID
    competency_id: uuid.UUID
    competency_identifier: str
    competency_name: str
    dimension: CompetencyDimension
    learning_objective_id: uuid.UUID | None
    learning_objective_identifier: str | None
    learning_objective_title: str | None
    topic_id: uuid.UUID | None


@dataclass(frozen=True)
class SkillTopicMappingRow:
    skill_id: uuid.UUID
    topic_id: uuid.UUID


@dataclass(frozen=True)
class SkillPreparationMappingsResult:
    competency_objectives: list[SkillCompetencyObjectiveRow]
    topic_mappings: list[SkillTopicMappingRow]
    topics_by_id: dict[uuid.UUID, TopicContextRow]


@dataclass(frozen=True)
class StudyMaterialCatalogRow:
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


@dataclass(frozen=True)
class ExternalResourceCatalogRow:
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


@dataclass(frozen=True)
class PracticeItemCatalogRow:
    id: uuid.UUID
    identifier: str
    version: int
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None
    question_type: PracticeQuestionType
    title: str
    difficulty: LearningDifficulty
    estimated_minutes: int | None


@dataclass(frozen=True)
class PreparationResourcesBatch:
    study_materials: list[StudyMaterialCatalogRow]
    external_resources: list[ExternalResourceCatalogRow]
    practice_items: list[PracticeItemCatalogRow]


@dataclass(frozen=True)
class PracticeItemTelemetryRow:
    item_identifier: str
    total_attempts: int
    objective_attempts_count: int
    correct_attempts: int
    partially_correct_attempts: int
    incorrect_attempts: int
    self_assessed_attempts_count: int
    latest_attempt_outcome: PracticeOutcome | None
    latest_attempt_is_objectively_evaluable: bool | None
    latest_attempt_at: datetime | None
    latest_objective_outcome: PracticeOutcome | None
    self_assessed_completed: bool


# ==============================================================================
# Repository Implementation
# ==============================================================================


class PreparationCatalogRepository:
    """
    Strictly read-only batch repository for Phase 6.6 Personalized Preparation.

    Invariants:
    - Zero mutations (no inserts, updates, deletes, flushes, or commits).
    - Bounded SQL query counts (no per-skill, per-topic, or per-item queries).
    - Only active taxonomy and latest PUBLISHED resource/practice versions are
      returned as catalog candidates; UNAVAILABLE external resources are excluded.
    - Candidate practice telemetry strictly filters by user_id, groups across
      superseded item versions by stable identifier, and segregates SELF_COMPLETED
      and PARTIALLY_CORRECT from objective correctness.
    - Never exposes private PracticeItem evaluator_config or explanation_markdown.
    """

    def __init__(self, db: Session) -> None:
        self.db = db

    def resolve_skill_mappings(
        self, skill_ids: Collection[uuid.UUID]
    ) -> SkillPreparationMappingsResult:
        """
        Batch-resolve canonical Skill IDs into active Competencies + LearningObjectives,
        TopicSkill-linked active Topics, and active Subject/Discipline context.
        Executes at most 3 bounded SQL queries.
        """
        unique_skill_ids = list(dict.fromkeys(skill_ids))
        if not unique_skill_ids:
            return SkillPreparationMappingsResult(
                competency_objectives=[],
                topic_mappings=[],
                topics_by_id={},
            )

        # 1. Active Competencies -> optional active LearningObjectives on active Topics/Subjects
        active_lo_subq = (
            select(
                LearningObjective.id.label("lo_id"),
                LearningObjective.competency_id.label("competency_id"),
                LearningObjective.identifier.label("lo_identifier"),
                LearningObjective.title.label("lo_title"),
                LearningObjective.topic_id.label("topic_id"),
            )
            .join(Topic, Topic.id == LearningObjective.topic_id)
            .join(Subject, Subject.id == Topic.subject_id)
            .where(
                LearningObjective.is_active.is_(True),
                Topic.is_active.is_(True),
                Subject.is_active.is_(True),
            )
            .subquery()
        )

        comp_stmt = (
            select(
                Competency.skill_id,
                Competency.id.label("competency_id"),
                Competency.identifier.label("competency_identifier"),
                Competency.name.label("competency_name"),
                Competency.dimension,
                active_lo_subq.c.lo_id,
                active_lo_subq.c.lo_identifier,
                active_lo_subq.c.lo_title,
                active_lo_subq.c.topic_id,
            )
            .outerjoin(
                active_lo_subq,
                active_lo_subq.c.competency_id == Competency.id,
            )
            .where(
                Competency.skill_id.in_(unique_skill_ids),
                Competency.is_active.is_(True),
            )
            .order_by(
                Competency.skill_id.asc(),
                Competency.identifier.asc(),
                active_lo_subq.c.lo_identifier.asc(),
            )
        )
        comp_rows = self.db.execute(comp_stmt).all()

        competency_objectives: list[SkillCompetencyObjectiveRow] = []
        topic_ids_set: set[uuid.UUID] = set()
        for row in comp_rows:
            if row.topic_id is not None:
                topic_ids_set.add(row.topic_id)
            competency_objectives.append(
                SkillCompetencyObjectiveRow(
                    skill_id=row.skill_id,
                    competency_id=row.competency_id,
                    competency_identifier=row.competency_identifier,
                    competency_name=row.competency_name,
                    dimension=row.dimension,
                    learning_objective_id=row.lo_id,
                    learning_objective_identifier=row.lo_identifier,
                    learning_objective_title=row.lo_title,
                    topic_id=row.topic_id,
                )
            )

        # 2. TopicSkill -> active Topics on active Subjects
        ts_stmt = (
            select(
                TopicSkill.skill_id,
                TopicSkill.topic_id,
            )
            .join(Topic, Topic.id == TopicSkill.topic_id)
            .join(Subject, Subject.id == Topic.subject_id)
            .where(
                TopicSkill.skill_id.in_(unique_skill_ids),
                Topic.is_active.is_(True),
                Subject.is_active.is_(True),
            )
            .order_by(
                TopicSkill.skill_id.asc(),
                Topic.order_index.asc(),
                Topic.identifier.asc(),
            )
        )
        ts_rows = self.db.execute(ts_stmt).all()

        topic_mappings: list[SkillTopicMappingRow] = []
        for skill_id, topic_id in ts_rows:
            topic_ids_set.add(topic_id)
            topic_mappings.append(
                SkillTopicMappingRow(
                    skill_id=skill_id,
                    topic_id=topic_id,
                )
            )

        # 3. Topic + Subject + active Discipline context in 1 query
        topics_by_id = self._fetch_topic_contexts(topic_ids_set)

        return SkillPreparationMappingsResult(
            competency_objectives=competency_objectives,
            topic_mappings=topic_mappings,
            topics_by_id=topics_by_id,
        )

    def _fetch_topic_contexts(
        self, topic_ids: Collection[uuid.UUID]
    ) -> dict[uuid.UUID, TopicContextRow]:
        if not topic_ids:
            return {}

        stmt = (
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
            .outerjoin(
                DisciplineSubject,
                DisciplineSubject.subject_id == Subject.id,
            )
            .outerjoin(
                EngineeringDiscipline,
                and_(
                    EngineeringDiscipline.id == DisciplineSubject.discipline_id,
                    EngineeringDiscipline.is_active.is_(True),
                ),
            )
            .where(
                Topic.id.in_(list(topic_ids)),
                Topic.is_active.is_(True),
                Subject.is_active.is_(True),
            )
            .order_by(
                Topic.id.asc(),
                DisciplineSubject.is_core.desc(),
                DisciplineSubject.order_index.asc(),
                EngineeringDiscipline.identifier.asc(),
            )
        )
        rows = self.db.execute(stmt).all()

        topic_meta: dict[uuid.UUID, tuple[str, str, int, uuid.UUID, str, str]] = {}
        disciplines_by_topic: dict[uuid.UUID, list[DisciplineContextRow]] = {}
        seen_disc_by_topic: dict[uuid.UUID, set[uuid.UUID]] = {}

        for row in rows:
            tid = row.topic_id
            if tid not in topic_meta:
                topic_meta[tid] = (
                    row.topic_identifier,
                    row.topic_name,
                    int(row.topic_order_index),
                    row.subject_id,
                    row.subject_identifier,
                    row.subject_name,
                )
                disciplines_by_topic[tid] = []
                seen_disc_by_topic[tid] = set()

            if (
                row.discipline_id is not None
                and row.discipline_id not in seen_disc_by_topic[tid]
            ):
                seen_disc_by_topic[tid].add(row.discipline_id)
                disciplines_by_topic[tid].append(
                    DisciplineContextRow(
                        discipline_id=row.discipline_id,
                        identifier=row.discipline_identifier,
                        name=row.discipline_name,
                        is_core=bool(row.is_core),
                        order_index=int(row.ds_order_index),
                    )
                )

        return {
            tid: TopicContextRow(
                topic_id=tid,
                topic_identifier=meta[0],
                topic_name=meta[1],
                topic_order_index=meta[2],
                subject_id=meta[3],
                subject_identifier=meta[4],
                subject_name=meta[5],
                disciplines=tuple(disciplines_by_topic[tid]),
            )
            for tid, meta in topic_meta.items()
        }

    def fetch_preparation_resources(
        self,
        topic_ids: Collection[uuid.UUID],
        learning_objective_ids: Collection[uuid.UUID] = (),
    ) -> PreparationResourcesBatch:
        """
        Batch-fetch latest PUBLISHED StudyMaterials, PUBLISHED ExternalResources
        (excluding UNAVAILABLE), and latest PUBLISHED PracticeItems for the
        supplied topic_ids and/or learning_objective_ids on active taxonomy.
        Executes at most 3 bounded SQL queries.
        """
        unique_topic_ids = list(dict.fromkeys(topic_ids))
        unique_lo_ids = list(dict.fromkeys(learning_objective_ids))
        if not unique_topic_ids and not unique_lo_ids:
            return PreparationResourcesBatch(
                study_materials=[],
                external_resources=[],
                practice_items=[],
            )

        def _scope_filter(topic_col: Any, lo_col: Any) -> Any:
            if unique_topic_ids and unique_lo_ids:
                return or_(
                    topic_col.in_(unique_topic_ids),
                    lo_col.in_(unique_lo_ids),
                )
            if unique_topic_ids:
                return topic_col.in_(unique_topic_ids)
            return lo_col.in_(unique_lo_ids)

        # 1. Latest PUBLISHED StudyMaterials
        latest_sm_subq = (
            select(
                StudyMaterial.identifier.label("sub_identifier"),
                func.max(StudyMaterial.version).label("max_version"),
            )
            .where(StudyMaterial.status == ContentStatus.PUBLISHED)
            .group_by(StudyMaterial.identifier)
            .subquery()
        )
        sm_stmt = (
            select(
                StudyMaterial.id,
                StudyMaterial.identifier,
                StudyMaterial.version,
                StudyMaterial.topic_id,
                StudyMaterial.learning_objective_id,
                StudyMaterial.material_type,
                StudyMaterial.title,
                StudyMaterial.summary,
                StudyMaterial.difficulty,
                StudyMaterial.estimated_minutes,
                StudyMaterial.order_index,
            )
            .join(
                latest_sm_subq,
                and_(
                    StudyMaterial.identifier == latest_sm_subq.c.sub_identifier,
                    StudyMaterial.version == latest_sm_subq.c.max_version,
                ),
            )
            .join(Topic, Topic.id == StudyMaterial.topic_id)
            .join(Subject, Subject.id == Topic.subject_id)
            .outerjoin(
                LearningObjective,
                LearningObjective.id == StudyMaterial.learning_objective_id,
            )
            .where(
                StudyMaterial.status == ContentStatus.PUBLISHED,
                Topic.is_active.is_(True),
                Subject.is_active.is_(True),
                or_(
                    StudyMaterial.learning_objective_id.is_(None),
                    LearningObjective.is_active.is_(True),
                ),
                _scope_filter(
                    StudyMaterial.topic_id, StudyMaterial.learning_objective_id
                ),
            )
            .order_by(
                StudyMaterial.order_index.asc(),
                StudyMaterial.title.asc(),
                StudyMaterial.identifier.asc(),
                StudyMaterial.id.asc(),
            )
        )
        sm_rows = [
            StudyMaterialCatalogRow(
                id=r.id,
                identifier=r.identifier,
                version=int(r.version),
                topic_id=r.topic_id,
                learning_objective_id=r.learning_objective_id,
                material_type=r.material_type,
                title=r.title,
                summary=r.summary,
                difficulty=r.difficulty,
                estimated_minutes=r.estimated_minutes,
                order_index=int(r.order_index),
            )
            for r in self.db.execute(sm_stmt).all()
        ]

        # 2. PUBLISHED ExternalResources (excluding UNAVAILABLE)
        avail_rank = case(
            (
                ExternalResource.availability_status
                == ResourceAvailabilityStatus.AVAILABLE,
                0,
            ),
            else_=1,
        )
        er_stmt = (
            select(
                ExternalResource.id.label("resource_id"),
                ExternalResourceTopic.topic_id,
                ExternalResourceTopic.learning_objective_id,
                ExternalResource.url,
                ExternalResource.title,
                ExternalResource.description,
                ExternalResource.provider,
                ExternalResource.resource_type,
                ExternalResource.difficulty,
                ExternalResource.access_type,
                ExternalResource.availability_status,
                ExternalResourceTopic.order_index,
            )
            .join(
                ExternalResourceTopic,
                ExternalResourceTopic.external_resource_id == ExternalResource.id,
            )
            .join(Topic, Topic.id == ExternalResourceTopic.topic_id)
            .join(Subject, Subject.id == Topic.subject_id)
            .outerjoin(
                LearningObjective,
                LearningObjective.id == ExternalResourceTopic.learning_objective_id,
            )
            .where(
                ExternalResource.status == ContentStatus.PUBLISHED,
                ExternalResource.availability_status
                != ResourceAvailabilityStatus.UNAVAILABLE,
                Topic.is_active.is_(True),
                Subject.is_active.is_(True),
                or_(
                    ExternalResourceTopic.learning_objective_id.is_(None),
                    LearningObjective.is_active.is_(True),
                ),
                _scope_filter(
                    ExternalResourceTopic.topic_id,
                    ExternalResourceTopic.learning_objective_id,
                ),
            )
            .order_by(
                ExternalResourceTopic.order_index.asc(),
                avail_rank.asc(),
                ExternalResource.title.asc(),
                ExternalResource.id.asc(),
            )
        )
        er_rows = [
            ExternalResourceCatalogRow(
                resource_id=r.resource_id,
                topic_id=r.topic_id,
                learning_objective_id=r.learning_objective_id,
                url=r.url,
                title=r.title,
                description=r.description,
                provider=r.provider,
                resource_type=r.resource_type,
                difficulty=r.difficulty,
                access_type=r.access_type,
                availability_status=r.availability_status,
                order_index=int(r.order_index),
            )
            for r in self.db.execute(er_stmt).all()
        ]

        # 3. Latest PUBLISHED PracticeItems (candidate-safe metadata only)
        latest_pi_subq = (
            select(
                PracticeItem.identifier.label("sub_identifier"),
                func.max(PracticeItem.version).label("max_version"),
            )
            .where(PracticeItem.status == ContentStatus.PUBLISHED)
            .group_by(PracticeItem.identifier)
            .subquery()
        )
        pi_stmt = (
            select(
                PracticeItem.id,
                PracticeItem.identifier,
                PracticeItem.version,
                PracticeItem.topic_id,
                PracticeItem.learning_objective_id,
                PracticeItem.question_type,
                PracticeItem.title,
                PracticeItem.difficulty,
                PracticeItem.estimated_minutes,
            )
            .join(
                latest_pi_subq,
                and_(
                    PracticeItem.identifier == latest_pi_subq.c.sub_identifier,
                    PracticeItem.version == latest_pi_subq.c.max_version,
                ),
            )
            .join(Topic, Topic.id == PracticeItem.topic_id)
            .join(Subject, Subject.id == Topic.subject_id)
            .outerjoin(
                LearningObjective,
                LearningObjective.id == PracticeItem.learning_objective_id,
            )
            .where(
                PracticeItem.status == ContentStatus.PUBLISHED,
                Topic.is_active.is_(True),
                Subject.is_active.is_(True),
                or_(
                    PracticeItem.learning_objective_id.is_(None),
                    LearningObjective.is_active.is_(True),
                ),
                _scope_filter(
                    PracticeItem.topic_id, PracticeItem.learning_objective_id
                ),
            )
            .order_by(
                PracticeItem.identifier.asc(),
                PracticeItem.id.asc(),
            )
        )
        pi_rows = [
            PracticeItemCatalogRow(
                id=r.id,
                identifier=r.identifier,
                version=int(r.version),
                topic_id=r.topic_id,
                learning_objective_id=r.learning_objective_id,
                question_type=r.question_type,
                title=r.title,
                difficulty=r.difficulty,
                estimated_minutes=r.estimated_minutes,
            )
            for r in self.db.execute(pi_stmt).all()
        ]

        return PreparationResourcesBatch(
            study_materials=sm_rows,
            external_resources=er_rows,
            practice_items=pi_rows,
        )

    def fetch_candidate_practice_telemetry(
        self,
        user_id: uuid.UUID,
        item_identifiers: Collection[str],
    ) -> dict[str, PracticeItemTelemetryRow]:
        """
        Batch-fetch candidate-scoped practice telemetry for logical PracticeItem
        identifiers across all historical/superseded item versions.
        Strictly filters by user_id and segregates SELF_COMPLETED and
        PARTIALLY_CORRECT from objective correctness.
        Executes at most 1 SQL query.
        """
        normalized_identifiers = list(
            dict.fromkeys(
                ident.strip().lower() for ident in item_identifiers if ident.strip()
            )
        )
        if not normalized_identifiers:
            return {}

        rn_expr = (
            func.row_number()
            .over(
                partition_by=PracticeItem.identifier,
                order_by=(
                    PracticeAttempt.submitted_at.desc(),
                    PracticeAttempt.created_at.desc(),
                    PracticeAttempt.attempt_number.desc(),
                    PracticeAttempt.id.desc(),
                ),
            )
            .label("rn")
        )
        obj_rn_expr = (
            func.row_number()
            .over(
                partition_by=(
                    PracticeItem.identifier,
                    PracticeEvaluation.is_objectively_evaluable,
                ),
                order_by=(
                    PracticeAttempt.submitted_at.desc(),
                    PracticeAttempt.created_at.desc(),
                    PracticeAttempt.attempt_number.desc(),
                    PracticeAttempt.id.desc(),
                ),
            )
            .label("type_rn")
        )

        ranked_cte = (
            select(
                PracticeItem.identifier.label("item_identifier"),
                PracticeAttempt.submitted_at.label("submitted_at"),
                PracticeEvaluation.outcome.label("outcome"),
                PracticeEvaluation.is_objectively_evaluable.label(
                    "is_objectively_evaluable"
                ),
                rn_expr,
                obj_rn_expr,
            )
            .join(PracticeItem, PracticeItem.id == PracticeAttempt.practice_item_id)
            .join(
                PracticeEvaluation, PracticeEvaluation.attempt_id == PracticeAttempt.id
            )
            .where(
                PracticeAttempt.user_id == user_id,
                func.lower(PracticeItem.identifier).in_(normalized_identifiers),
            )
            .cte("prep_ranked_attempts")
        )

        stmt = select(
            ranked_cte.c.item_identifier,
            func.count().label("total_attempts"),
            func.coalesce(
                func.sum(
                    case(
                        (ranked_cte.c.is_objectively_evaluable.is_(True), 1),
                        else_=0,
                    )
                ),
                0,
            ).label("objective_attempts_count"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                ranked_cte.c.is_objectively_evaluable.is_(True),
                                ranked_cte.c.outcome == PracticeOutcome.CORRECT,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("correct_attempts"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                ranked_cte.c.is_objectively_evaluable.is_(True),
                                ranked_cte.c.outcome
                                == PracticeOutcome.PARTIALLY_CORRECT,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("partially_correct_attempts"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                ranked_cte.c.is_objectively_evaluable.is_(True),
                                ranked_cte.c.outcome == PracticeOutcome.INCORRECT,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("incorrect_attempts"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                ranked_cte.c.is_objectively_evaluable.is_(False),
                                ranked_cte.c.outcome == PracticeOutcome.SELF_COMPLETED,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("self_assessed_attempts_count"),
            func.max(
                case(
                    (
                        ranked_cte.c.rn == 1,
                        cast(ranked_cte.c.outcome, String),
                    ),
                    else_=None,
                )
            ).label("latest_outcome_str"),
            func.max(
                case(
                    (
                        ranked_cte.c.rn == 1,
                        case(
                            (ranked_cte.c.is_objectively_evaluable.is_(True), 1),
                            else_=0,
                        ),
                    ),
                    else_=None,
                )
            ).label("latest_obj_flag"),
            func.max(
                case(
                    (ranked_cte.c.rn == 1, ranked_cte.c.submitted_at),
                    else_=None,
                )
            ).label("latest_attempt_at"),
            func.max(
                case(
                    (
                        and_(
                            ranked_cte.c.is_objectively_evaluable.is_(True),
                            ranked_cte.c.type_rn == 1,
                        ),
                        cast(ranked_cte.c.outcome, String),
                    ),
                    else_=None,
                )
            ).label("latest_obj_outcome_str"),
        ).group_by(ranked_cte.c.item_identifier)

        rows = self.db.execute(stmt).all()
        result: dict[str, PracticeItemTelemetryRow] = {}
        for r in rows:
            self_count = int(r.self_assessed_attempts_count or 0)
            latest_outcome = (
                PracticeOutcome(r.latest_outcome_str)
                if r.latest_outcome_str is not None
                else None
            )
            latest_obj_outcome = (
                PracticeOutcome(r.latest_obj_outcome_str)
                if r.latest_obj_outcome_str is not None
                else None
            )
            latest_is_obj = (
                bool(r.latest_obj_flag) if r.latest_obj_flag is not None else None
            )
            result[r.item_identifier] = PracticeItemTelemetryRow(
                item_identifier=r.item_identifier,
                total_attempts=int(r.total_attempts or 0),
                objective_attempts_count=int(r.objective_attempts_count or 0),
                correct_attempts=int(r.correct_attempts or 0),
                partially_correct_attempts=int(r.partially_correct_attempts or 0),
                incorrect_attempts=int(r.incorrect_attempts or 0),
                self_assessed_attempts_count=self_count,
                latest_attempt_outcome=latest_outcome,
                latest_attempt_is_objectively_evaluable=latest_is_obj,
                latest_attempt_at=r.latest_attempt_at,
                latest_objective_outcome=latest_obj_outcome,
                self_assessed_completed=self_count > 0,
            )
        return result
