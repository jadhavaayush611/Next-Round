import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import String, and_, case, cast, func, select
from sqlalchemy.orm import Session, selectinload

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
from app.models.study_plan import (
    PlannedActivity,
    StudyPlan,
    StudyPlanStatus,
    StudyPlanTopic,
)
from app.repositories.base import BaseRepository

# ==============================================================================
# Structured Catalog Reference Rows (Exact-UUID, Candidate-Safe)
# ==============================================================================


@dataclass(frozen=True)
class StudyMaterialReferenceRow:
    id: uuid.UUID
    identifier: str
    version: int
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None
    status: ContentStatus
    material_type: StudyMaterialType
    title: str
    difficulty: LearningDifficulty
    estimated_minutes: int | None


@dataclass(frozen=True)
class ExternalResourceReferenceRow:
    id: uuid.UUID
    url: str
    title: str
    provider: str
    resource_type: ExternalResourceType
    difficulty: LearningDifficulty
    access_type: ExternalAccessType
    status: ContentStatus
    availability_status: ResourceAvailabilityStatus
    topic_ids: tuple[uuid.UUID, ...]


@dataclass(frozen=True)
class PracticeItemReferenceRow:
    id: uuid.UUID
    identifier: str
    version: int
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None
    status: ContentStatus
    question_type: PracticeQuestionType
    title: str
    difficulty: LearningDifficulty
    estimated_minutes: int | None


@dataclass(frozen=True)
class CatalogReferenceBatch:
    study_materials: dict[uuid.UUID, StudyMaterialReferenceRow]
    external_resources: dict[uuid.UUID, ExternalResourceReferenceRow]
    practice_items: dict[uuid.UUID, PracticeItemReferenceRow]


@dataclass(frozen=True)
class LogicalPracticeProgressRow:
    item_identifier: str
    submitted_attempts_count: int
    evaluated_attempts_count: int
    awaiting_evaluation: bool
    latest_attempt_at: datetime | None
    latest_attempt_has_evaluation: bool
    latest_attempt_outcome: PracticeOutcome | None
    latest_objective_outcome: PracticeOutcome | None
    self_assessed_completed: bool


@dataclass(frozen=True)
class PracticeProgressBatch:
    logical_by_identifier: dict[str, LogicalPracticeProgressRow]
    exact_version_counts: dict[uuid.UUID, int]
    max_published_version_by_identifier: dict[str, int]


# ==============================================================================
# Repository Implementation
# ==============================================================================


class StudyPlanRepository(BaseRepository[StudyPlan]):
    """
    Candidate-scoped repository for StudyPlan, StudyPlanTopic, and PlannedActivity.

    Invariants:
    - Never commits or rolls back; flushes only. Transaction boundaries belong
      to the service layer.
    - All plan and child queries enforce CandidateProfile ownership and parent
      StudyPlan scoping.
    - Catalog reference lookups fetch exact UUIDs regardless of publication or
      availability status, without substituting newer versions or exposing private
      evaluator configuration.
    """

    def __init__(self, db: Session) -> None:
        super().__init__(StudyPlan, db)

    def _apply_for_update(self, stmt: Any) -> Any:
        stmt = stmt.execution_options(populate_existing=True)
        bind = self.db.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            return stmt.with_for_update()
        return stmt

    # --------------------------------------------------------------------------
    # StudyPlan Operations
    # --------------------------------------------------------------------------

    def add_plan(self, plan: StudyPlan) -> StudyPlan:
        self.db.add(plan)
        self.db.flush()
        return plan

    def get_candidate_plan(
        self,
        plan_id: uuid.UUID,
        candidate_profile_id: uuid.UUID,
        *,
        for_update: bool = False,
        include_children: bool = False,
    ) -> StudyPlan | None:
        stmt = select(StudyPlan).where(
            StudyPlan.id == plan_id,
            StudyPlan.candidate_profile_id == candidate_profile_id,
        )
        if include_children:
            stmt = stmt.options(
                selectinload(StudyPlan.topics).selectinload(StudyPlanTopic.topic),
                selectinload(StudyPlan.topics).selectinload(StudyPlanTopic.activities),
            )
        if for_update:
            stmt = self._apply_for_update(stmt)
        return self.db.execute(stmt).scalar_one_or_none()

    def list_candidate_plans(
        self,
        candidate_profile_id: uuid.UUID,
        *,
        status: StudyPlanStatus | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[StudyPlan], int]:
        base_stmt = select(StudyPlan).where(
            StudyPlan.candidate_profile_id == candidate_profile_id
        )
        count_stmt = select(func.count(StudyPlan.id)).where(
            StudyPlan.candidate_profile_id == candidate_profile_id
        )

        if status is not None:
            base_stmt = base_stmt.where(StudyPlan.status == status)
            count_stmt = count_stmt.where(StudyPlan.status == status)

        total = int(self.db.execute(count_stmt).scalar_one() or 0)
        rows = (
            self.db.execute(
                base_stmt.order_by(
                    StudyPlan.created_at.desc(),
                    StudyPlan.id.asc(),
                )
                .limit(limit)
                .offset(offset)
            )
            .scalars()
            .all()
        )
        return list(rows), total

    # --------------------------------------------------------------------------
    # StudyPlanTopic Operations
    # --------------------------------------------------------------------------

    def add_plan_topic(self, plan_topic: StudyPlanTopic) -> StudyPlanTopic:
        self.db.add(plan_topic)
        self.db.flush()
        return plan_topic

    def get_plan_topic(
        self,
        plan_id: uuid.UUID,
        plan_topic_id: uuid.UUID,
        candidate_profile_id: uuid.UUID,
        *,
        for_update: bool = False,
        include_activities: bool = False,
    ) -> StudyPlanTopic | None:
        stmt = (
            select(StudyPlanTopic)
            .join(StudyPlan, StudyPlan.id == StudyPlanTopic.study_plan_id)
            .where(
                StudyPlanTopic.id == plan_topic_id,
                StudyPlanTopic.study_plan_id == plan_id,
                StudyPlan.candidate_profile_id == candidate_profile_id,
            )
        )
        if include_activities:
            stmt = stmt.options(
                selectinload(StudyPlanTopic.topic),
                selectinload(StudyPlanTopic.activities),
            )
        if for_update:
            stmt = self._apply_for_update(stmt)
        return self.db.execute(stmt).scalar_one_or_none()

    def delete_plan_topic(self, plan_topic: StudyPlanTopic) -> None:
        self.db.delete(plan_topic)
        self.db.flush()

    # --------------------------------------------------------------------------
    # PlannedActivity Operations
    # --------------------------------------------------------------------------

    def add_activity(self, activity: PlannedActivity) -> PlannedActivity:
        self.db.add(activity)
        self.db.flush()
        return activity

    def get_activity(
        self,
        plan_id: uuid.UUID,
        activity_id: uuid.UUID,
        candidate_profile_id: uuid.UUID,
        *,
        for_update: bool = False,
    ) -> PlannedActivity | None:
        stmt = (
            select(PlannedActivity)
            .join(
                StudyPlanTopic,
                StudyPlanTopic.id == PlannedActivity.study_plan_topic_id,
            )
            .join(StudyPlan, StudyPlan.id == StudyPlanTopic.study_plan_id)
            .where(
                PlannedActivity.id == activity_id,
                StudyPlanTopic.study_plan_id == plan_id,
                StudyPlan.candidate_profile_id == candidate_profile_id,
            )
        )
        if for_update:
            stmt = self._apply_for_update(stmt)
        return self.db.execute(stmt).scalar_one_or_none()

    def delete_activity(self, activity: PlannedActivity) -> None:
        self.db.delete(activity)
        self.db.flush()

    # --------------------------------------------------------------------------
    # Batched Exact-UUID Catalog Reference Retrieval
    # --------------------------------------------------------------------------

    def fetch_catalog_references_batch(
        self,
        *,
        study_material_ids: Collection[uuid.UUID] = (),
        external_resource_ids: Collection[uuid.UUID] = (),
        practice_item_ids: Collection[uuid.UUID] = (),
    ) -> CatalogReferenceBatch:
        """
        Batch-fetch exact catalog references by UUID across StudyMaterial,
        ExternalResource, and PracticeItem, preserving archived/superseded
        versions and unavailable external resources without substituting newer
        versions. Executes at most 1 query per non-empty collection.
        """
        sm_ids = list(dict.fromkeys(study_material_ids))
        er_ids = list(dict.fromkeys(external_resource_ids))
        pi_ids = list(dict.fromkeys(practice_item_ids))

        study_materials: dict[uuid.UUID, StudyMaterialReferenceRow] = {}
        if sm_ids:
            sm_stmt = select(
                StudyMaterial.id,
                StudyMaterial.identifier,
                StudyMaterial.version,
                StudyMaterial.topic_id,
                StudyMaterial.learning_objective_id,
                StudyMaterial.status,
                StudyMaterial.material_type,
                StudyMaterial.title,
                StudyMaterial.difficulty,
                StudyMaterial.estimated_minutes,
            ).where(StudyMaterial.id.in_(sm_ids))
            for sm_row in self.db.execute(sm_stmt).all():
                study_materials[sm_row.id] = StudyMaterialReferenceRow(
                    id=sm_row.id,
                    identifier=sm_row.identifier,
                    version=int(sm_row.version),
                    topic_id=sm_row.topic_id,
                    learning_objective_id=sm_row.learning_objective_id,
                    status=sm_row.status,
                    material_type=sm_row.material_type,
                    title=sm_row.title,
                    difficulty=sm_row.difficulty,
                    estimated_minutes=sm_row.estimated_minutes,
                )

        external_resources: dict[uuid.UUID, ExternalResourceReferenceRow] = {}
        if er_ids:
            er_stmt = (
                select(
                    ExternalResource.id,
                    ExternalResource.url,
                    ExternalResource.title,
                    ExternalResource.provider,
                    ExternalResource.resource_type,
                    ExternalResource.difficulty,
                    ExternalResource.access_type,
                    ExternalResource.status,
                    ExternalResource.availability_status,
                    ExternalResourceTopic.topic_id,
                )
                .outerjoin(
                    ExternalResourceTopic,
                    ExternalResourceTopic.external_resource_id == ExternalResource.id,
                )
                .where(ExternalResource.id.in_(er_ids))
                .order_by(
                    ExternalResource.id.asc(),
                    ExternalResourceTopic.order_index.asc(),
                )
            )
            er_meta: dict[
                uuid.UUID,
                tuple[
                    str,
                    str,
                    str,
                    ExternalResourceType,
                    LearningDifficulty,
                    ExternalAccessType,
                    ContentStatus,
                    ResourceAvailabilityStatus,
                ],
            ] = {}
            er_topics: dict[uuid.UUID, list[uuid.UUID]] = {}
            for er_row in self.db.execute(er_stmt).all():
                if er_row.id not in er_meta:
                    er_meta[er_row.id] = (
                        er_row.url,
                        er_row.title,
                        er_row.provider,
                        er_row.resource_type,
                        er_row.difficulty,
                        er_row.access_type,
                        er_row.status,
                        er_row.availability_status,
                    )
                    er_topics[er_row.id] = []
                if (
                    er_row.topic_id is not None
                    and er_row.topic_id not in er_topics[er_row.id]
                ):
                    er_topics[er_row.id].append(er_row.topic_id)

            for rid, meta in er_meta.items():
                external_resources[rid] = ExternalResourceReferenceRow(
                    id=rid,
                    url=meta[0],
                    title=meta[1],
                    provider=meta[2],
                    resource_type=meta[3],
                    difficulty=meta[4],
                    access_type=meta[5],
                    status=meta[6],
                    availability_status=meta[7],
                    topic_ids=tuple(er_topics[rid]),
                )

        practice_items: dict[uuid.UUID, PracticeItemReferenceRow] = {}
        if pi_ids:
            pi_stmt = select(
                PracticeItem.id,
                PracticeItem.identifier,
                PracticeItem.version,
                PracticeItem.topic_id,
                PracticeItem.learning_objective_id,
                PracticeItem.status,
                PracticeItem.question_type,
                PracticeItem.title,
                PracticeItem.difficulty,
                PracticeItem.estimated_minutes,
            ).where(PracticeItem.id.in_(pi_ids))
            for pi_row in self.db.execute(pi_stmt).all():
                practice_items[pi_row.id] = PracticeItemReferenceRow(
                    id=pi_row.id,
                    identifier=pi_row.identifier,
                    version=int(pi_row.version),
                    topic_id=pi_row.topic_id,
                    learning_objective_id=pi_row.learning_objective_id,
                    status=pi_row.status,
                    question_type=pi_row.question_type,
                    title=pi_row.title,
                    difficulty=pi_row.difficulty,
                    estimated_minutes=pi_row.estimated_minutes,
                )

        return CatalogReferenceBatch(
            study_materials=study_materials,
            external_resources=external_resources,
            practice_items=practice_items,
        )

    def fetch_practice_progress_batch(
        self,
        *,
        user_id: uuid.UUID,
        item_identifiers: Collection[str] = (),
        exact_item_ids: Collection[uuid.UUID] = (),
    ) -> PracticeProgressBatch:
        """
        Batch-fetch candidate-scoped practice progress for planned PracticeItem
        references. Strictly filters by user_id and returns logical-identifier
        history, per-item exact-version attempt counts (grouped by practice_item_id),
        and latest published version numbers using at most 3 bounded SQL queries.
        """
        normalized_identifiers = list(
            dict.fromkeys(
                ident.strip().lower() for ident in item_identifiers if ident.strip()
            )
        )
        unique_exact_ids = list(dict.fromkeys(exact_item_ids))

        logical_by_identifier: dict[str, LogicalPracticeProgressRow] = {}
        max_published_version_by_identifier: dict[str, int] = {}

        if normalized_identifiers:
            lower_ident = func.lower(PracticeItem.identifier)
            rn_expr = (
                func.row_number()
                .over(
                    partition_by=lower_ident,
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
                        lower_ident,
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
                    lower_ident.label("item_identifier"),
                    PracticeAttempt.submitted_at.label("submitted_at"),
                    PracticeEvaluation.id.label("evaluation_id"),
                    PracticeEvaluation.outcome.label("outcome"),
                    PracticeEvaluation.is_objectively_evaluable.label(
                        "is_objectively_evaluable"
                    ),
                    rn_expr,
                    obj_rn_expr,
                )
                .join(PracticeItem, PracticeItem.id == PracticeAttempt.practice_item_id)
                .outerjoin(
                    PracticeEvaluation,
                    PracticeEvaluation.attempt_id == PracticeAttempt.id,
                )
                .where(
                    PracticeAttempt.user_id == user_id,
                    lower_ident.in_(normalized_identifiers),
                )
                .cte("sp_ranked_practice_attempts")
            )

            logical_stmt = select(
                ranked_cte.c.item_identifier,
                func.count().label("submitted_attempts_count"),
                func.coalesce(
                    func.sum(
                        case(
                            (ranked_cte.c.evaluation_id.is_not(None), 1),
                            else_=0,
                        )
                    ),
                    0,
                ).label("evaluated_attempts_count"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                and_(
                                    ranked_cte.c.is_objectively_evaluable.is_(False),
                                    ranked_cte.c.outcome
                                    == PracticeOutcome.SELF_COMPLETED,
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
                        (ranked_cte.c.rn == 1, ranked_cte.c.submitted_at),
                        else_=None,
                    )
                ).label("latest_attempt_at"),
                func.max(
                    case(
                        (
                            ranked_cte.c.rn == 1,
                            case(
                                (ranked_cte.c.evaluation_id.is_not(None), 1),
                                else_=0,
                            ),
                        ),
                        else_=None,
                    )
                ).label("latest_has_eval"),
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

            for r in self.db.execute(logical_stmt).all():
                submitted_count = int(r.submitted_attempts_count or 0)
                evaluated_count = int(r.evaluated_attempts_count or 0)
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
                logical_by_identifier[r.item_identifier] = LogicalPracticeProgressRow(
                    item_identifier=r.item_identifier,
                    submitted_attempts_count=submitted_count,
                    evaluated_attempts_count=evaluated_count,
                    awaiting_evaluation=submitted_count > evaluated_count,
                    latest_attempt_at=r.latest_attempt_at,
                    latest_attempt_has_evaluation=bool(r.latest_has_eval),
                    latest_attempt_outcome=latest_outcome,
                    latest_objective_outcome=latest_obj_outcome,
                    self_assessed_completed=self_count > 0,
                )

            max_pub_stmt = (
                select(
                    lower_ident.label("item_identifier"),
                    func.max(PracticeItem.version).label("max_version"),
                )
                .where(
                    lower_ident.in_(normalized_identifiers),
                    PracticeItem.status == ContentStatus.PUBLISHED,
                )
                .group_by(lower_ident)
            )
            for mr in self.db.execute(max_pub_stmt).all():
                if mr.max_version is not None:
                    max_published_version_by_identifier[mr.item_identifier] = int(
                        mr.max_version
                    )

        exact_version_counts: dict[uuid.UUID, int] = {}
        if unique_exact_ids:
            exact_stmt = (
                select(
                    PracticeAttempt.practice_item_id,
                    func.count(PracticeAttempt.id).label("attempt_count"),
                )
                .where(
                    PracticeAttempt.user_id == user_id,
                    PracticeAttempt.practice_item_id.in_(unique_exact_ids),
                )
                .group_by(PracticeAttempt.practice_item_id)
            )
            for er in self.db.execute(exact_stmt).all():
                exact_version_counts[er.practice_item_id] = int(er.attempt_count or 0)

        return PracticeProgressBatch(
            logical_by_identifier=logical_by_identifier,
            exact_version_counts=exact_version_counts,
            max_published_version_by_identifier=max_published_version_by_identifier,
        )
