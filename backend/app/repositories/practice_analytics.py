import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from app.models.learning_content import (
    ContentStatus,
    ExternalResource,
    ExternalResourceTopic,
    StudyMaterial,
)
from app.models.practice import (
    PracticeAttempt,
    PracticeEvaluation,
    PracticeItem,
    PracticeOutcome,
    PracticeSession,
    PracticeSessionStatus,
)
from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    LearningObjective,
    Subject,
    Topic,
)

# ==============================================================================
# Structured Repository Aggregation Rows
# ==============================================================================


@dataclass(frozen=True)
class SessionSummaryRow:
    active_count: int
    completed_count: int
    abandoned_count: int


@dataclass(frozen=True)
class PracticeMetricsRow:
    attempted_items_count: int
    objective_items_attempted: int
    objective_items_latest_correct: int
    objective_items_latest_partial: int
    objective_items_latest_incorrect: int
    objective_attempts_total: int
    correct_attempts: int
    partially_correct_attempts: int
    incorrect_attempts: int
    self_assessed_items_completed: int
    self_assessed_attempts_count: int
    last_practiced_at: datetime | None


@dataclass(frozen=True)
class CatalogBaselineRow:
    available_practice_items_count: int
    available_study_materials_count: int
    available_external_resources_count: int


@dataclass(frozen=True)
class OverviewAnalyticsRow:
    sessions: SessionSummaryRow
    practice: PracticeMetricsRow
    catalog: CatalogBaselineRow


@dataclass(frozen=True)
class TopicAnalyticsRow:
    topic_id: uuid.UUID
    topic_identifier: str
    topic_name: str
    topic_is_active: bool
    subject_id: uuid.UUID
    subject_identifier: str
    subject_name: str
    order_index: int
    available_practice_items_count: int
    metrics: PracticeMetricsRow


@dataclass(frozen=True)
class LearningObjectiveAnalyticsRow:
    learning_objective_id: uuid.UUID | None
    identifier: str | None
    title: str | None
    is_active: bool | None
    available_practice_items_count: int
    metrics: PracticeMetricsRow


@dataclass(frozen=True)
class TopicObjectiveBreakdownRow:
    topic_id: uuid.UUID
    objectives: list[LearningObjectiveAnalyticsRow]
    unassigned_objective: LearningObjectiveAnalyticsRow


@dataclass(frozen=True)
class DisciplineAnalyticsRow:
    discipline_id: uuid.UUID
    identifier: str
    name: str
    is_active: bool
    available_practice_items_count: int
    metrics: PracticeMetricsRow


@dataclass(frozen=True)
class SubjectAnalyticsRow:
    subject_id: uuid.UUID
    identifier: str
    name: str
    is_active: bool
    available_practice_items_count: int
    metrics: PracticeMetricsRow


def _empty_metrics() -> PracticeMetricsRow:
    return PracticeMetricsRow(
        attempted_items_count=0,
        objective_items_attempted=0,
        objective_items_latest_correct=0,
        objective_items_latest_partial=0,
        objective_items_latest_incorrect=0,
        objective_attempts_total=0,
        correct_attempts=0,
        partially_correct_attempts=0,
        incorrect_attempts=0,
        self_assessed_items_completed=0,
        self_assessed_attempts_count=0,
        last_practiced_at=None,
    )


def _row_to_metrics(row: Any) -> PracticeMetricsRow:
    if row is None:
        return _empty_metrics()
    return PracticeMetricsRow(
        attempted_items_count=int(row.attempted_items_count or 0),
        objective_items_attempted=int(row.objective_items_attempted or 0),
        objective_items_latest_correct=int(row.objective_items_latest_correct or 0),
        objective_items_latest_partial=int(row.objective_items_latest_partial or 0),
        objective_items_latest_incorrect=int(row.objective_items_latest_incorrect or 0),
        objective_attempts_total=int(row.objective_attempts_total or 0),
        correct_attempts=int(row.correct_attempts or 0),
        partially_correct_attempts=int(row.partially_correct_attempts or 0),
        incorrect_attempts=int(row.incorrect_attempts or 0),
        self_assessed_items_completed=int(row.self_assessed_items_completed or 0),
        self_assessed_attempts_count=int(row.self_assessed_attempts_count or 0),
        last_practiced_at=row.last_practiced_at,
    )


# ==============================================================================
# Repository Implementation
# ==============================================================================


class PracticeAnalyticsRepository:
    """
    Read-only SQL aggregation repository for Phase 6.5 Progress Analytics.

    Invariants:
    - Zero mutations (no inserts, updates, deletes, flushes, or commits).
    - All candidate activity queries strictly filter by user_id.
    - Catalog availability counts only active-taxonomy, latest PUBLISHED versions.
    - Candidate activity includes historical attempts on archived/superseded items
      and inactive taxonomy without inflating active catalog denominators.
    - Objective accuracy and self-assessed completion are strictly segregated.
    - PARTIALLY_CORRECT never counts as CORRECT.
    """

    def __init__(self, db: Session):
        self.db = db

    # ==========================================================================
    # Shared Query Builders
    # ==========================================================================

    @staticmethod
    def _latest_published_items_subq() -> Any:
        latest_pub = (
            select(
                PracticeItem.identifier.label("sub_identifier"),
                func.max(PracticeItem.version).label("max_version"),
            )
            .where(PracticeItem.status == ContentStatus.PUBLISHED)
            .group_by(PracticeItem.identifier)
            .subquery()
        )
        return (
            select(
                PracticeItem.id.label("item_id"),
                PracticeItem.identifier.label("identifier"),
                PracticeItem.topic_id.label("topic_id"),
                PracticeItem.learning_objective_id.label("learning_objective_id"),
                Topic.subject_id.label("subject_id"),
            )
            .join(
                latest_pub,
                and_(
                    PracticeItem.identifier == latest_pub.c.sub_identifier,
                    PracticeItem.version == latest_pub.c.max_version,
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
            )
        )

    @staticmethod
    def _ranked_attempts_cte(
        user_id: uuid.UUID,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
        since: datetime | None = None,
    ) -> Any:
        """
        Builds a CTE of candidate attempts joined with evaluations and items,
        ranking attempts per logical PracticeItem.identifier for latest-item metrics.
        Does NOT exclude archived/superseded items or inactive taxonomy.
        """
        stmt = (
            select(
                PracticeAttempt.id.label("attempt_id"),
                PracticeAttempt.submitted_at.label("submitted_at"),
                PracticeItem.identifier.label("item_identifier"),
                PracticeItem.topic_id.label("topic_id"),
                PracticeItem.learning_objective_id.label("learning_objective_id"),
                Topic.subject_id.label("subject_id"),
                PracticeEvaluation.outcome.label("outcome"),
                PracticeEvaluation.counts_toward_practice_accuracy.label(
                    "counts_toward_accuracy"
                ),
                func.row_number()
                .over(
                    partition_by=PracticeItem.identifier,
                    order_by=[
                        PracticeAttempt.submitted_at.desc(),
                        PracticeAttempt.attempt_number.desc(),
                        PracticeAttempt.id.desc(),
                    ],
                )
                .label("rn"),
            )
            .join(
                PracticeEvaluation,
                PracticeEvaluation.attempt_id == PracticeAttempt.id,
            )
            .join(PracticeItem, PracticeItem.id == PracticeAttempt.practice_item_id)
            .join(Topic, Topic.id == PracticeItem.topic_id)
            .where(PracticeAttempt.user_id == user_id)
        )

        if discipline_id is not None:
            disc_subj_subq = select(DisciplineSubject.subject_id).where(
                DisciplineSubject.discipline_id == discipline_id
            )
            stmt = stmt.where(Topic.subject_id.in_(disc_subj_subq))
        if subject_id is not None:
            stmt = stmt.where(Topic.subject_id == subject_id)
        if topic_id is not None:
            stmt = stmt.where(PracticeItem.topic_id == topic_id)
        if since is not None:
            stmt = stmt.where(PracticeAttempt.submitted_at >= since)

        return stmt.cte("ranked_practice_attempts")

    @staticmethod
    def _metric_columns(cte: Any) -> list[Any]:
        return [
            func.count(
                func.distinct(case((cte.c.rn == 1, cte.c.item_identifier)))
            ).label("attempted_items_count"),
            func.count(
                func.distinct(
                    case(
                        (
                            and_(
                                cte.c.rn == 1,
                                cte.c.counts_toward_accuracy.is_(True),
                            ),
                            cte.c.item_identifier,
                        )
                    )
                )
            ).label("objective_items_attempted"),
            func.count(
                func.distinct(
                    case(
                        (
                            and_(
                                cte.c.rn == 1,
                                cte.c.counts_toward_accuracy.is_(True),
                                cte.c.outcome == PracticeOutcome.CORRECT,
                            ),
                            cte.c.item_identifier,
                        )
                    )
                )
            ).label("objective_items_latest_correct"),
            func.count(
                func.distinct(
                    case(
                        (
                            and_(
                                cte.c.rn == 1,
                                cte.c.counts_toward_accuracy.is_(True),
                                cte.c.outcome == PracticeOutcome.PARTIALLY_CORRECT,
                            ),
                            cte.c.item_identifier,
                        )
                    )
                )
            ).label("objective_items_latest_partial"),
            func.count(
                func.distinct(
                    case(
                        (
                            and_(
                                cte.c.rn == 1,
                                cte.c.counts_toward_accuracy.is_(True),
                                cte.c.outcome == PracticeOutcome.INCORRECT,
                            ),
                            cte.c.item_identifier,
                        )
                    )
                )
            ).label("objective_items_latest_incorrect"),
            func.count(case((cte.c.counts_toward_accuracy.is_(True), 1))).label(
                "objective_attempts_total"
            ),
            func.count(
                case(
                    (
                        and_(
                            cte.c.counts_toward_accuracy.is_(True),
                            cte.c.outcome == PracticeOutcome.CORRECT,
                        ),
                        1,
                    )
                )
            ).label("correct_attempts"),
            func.count(
                case(
                    (
                        and_(
                            cte.c.counts_toward_accuracy.is_(True),
                            cte.c.outcome == PracticeOutcome.PARTIALLY_CORRECT,
                        ),
                        1,
                    )
                )
            ).label("partially_correct_attempts"),
            func.count(
                case(
                    (
                        and_(
                            cte.c.counts_toward_accuracy.is_(True),
                            cte.c.outcome == PracticeOutcome.INCORRECT,
                        ),
                        1,
                    )
                )
            ).label("incorrect_attempts"),
            func.count(
                func.distinct(
                    case(
                        (
                            cte.c.outcome == PracticeOutcome.SELF_COMPLETED,
                            cte.c.item_identifier,
                        )
                    )
                )
            ).label("self_assessed_items_completed"),
            func.count(
                case((cte.c.outcome == PracticeOutcome.SELF_COMPLETED, 1))
            ).label("self_assessed_attempts_count"),
            func.max(cte.c.submitted_at).label("last_practiced_at"),
        ]

    # ==========================================================================
    # 1. Overview Metrics
    # ==========================================================================

    def get_overview_metrics(
        self,
        user_id: uuid.UUID,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
        since: datetime | None = None,
    ) -> OverviewAnalyticsRow:
        # 1. Session summary
        sess_stmt = select(
            PracticeSession.status,
            func.count(PracticeSession.id).label("cnt"),
        ).where(PracticeSession.user_id == user_id)

        if discipline_id is not None:
            sess_stmt = sess_stmt.where(PracticeSession.discipline_id == discipline_id)
        if subject_id is not None:
            sess_stmt = sess_stmt.where(PracticeSession.subject_id == subject_id)
        if topic_id is not None:
            sess_stmt = sess_stmt.where(PracticeSession.topic_id == topic_id)
        if since is not None:
            sess_stmt = sess_stmt.where(PracticeSession.started_at >= since)

        sess_rows = self.db.execute(sess_stmt.group_by(PracticeSession.status)).all()
        sess_counts = {row.status: int(row.cnt or 0) for row in sess_rows}
        sessions = SessionSummaryRow(
            active_count=sess_counts.get(PracticeSessionStatus.ACTIVE, 0),
            completed_count=sess_counts.get(PracticeSessionStatus.COMPLETED, 0),
            abandoned_count=sess_counts.get(PracticeSessionStatus.ABANDONED, 0),
        )

        # 2. Practice attempt & latest-item metrics
        cte = self._ranked_attempts_cte(
            user_id,
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            since=since,
        )
        metrics_row = self.db.execute(select(*self._metric_columns(cte))).first()
        practice_metrics = _row_to_metrics(metrics_row)

        # 3. Active catalog availability (practice items + study materials + external resources)
        catalog = self._get_catalog_baseline(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
        )

        return OverviewAnalyticsRow(
            sessions=sessions,
            practice=practice_metrics,
            catalog=catalog,
        )

    def _get_catalog_baseline(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
    ) -> CatalogBaselineRow:
        disc_subj_subq = (
            select(DisciplineSubject.subject_id).where(
                DisciplineSubject.discipline_id == discipline_id
            )
            if discipline_id is not None
            else None
        )

        # Practice items
        pi_stmt = self._latest_published_items_subq()
        if disc_subj_subq is not None:
            pi_stmt = pi_stmt.where(Topic.subject_id.in_(disc_subj_subq))
        if subject_id is not None:
            pi_stmt = pi_stmt.where(Topic.subject_id == subject_id)
        if topic_id is not None:
            pi_stmt = pi_stmt.where(PracticeItem.topic_id == topic_id)
        pi_count = (
            self.db.execute(
                select(func.count()).select_from(pi_stmt.subquery())
            ).scalar_one()
            or 0
        )

        # Study materials (latest PUBLISHED per identifier on active taxonomy)
        latest_sm = (
            select(
                StudyMaterial.identifier.label("sm_ident"),
                func.max(StudyMaterial.version).label("max_ver"),
            )
            .where(StudyMaterial.status == ContentStatus.PUBLISHED)
            .group_by(StudyMaterial.identifier)
            .subquery()
        )
        sm_stmt = (
            select(StudyMaterial.id)
            .join(
                latest_sm,
                and_(
                    StudyMaterial.identifier == latest_sm.c.sm_ident,
                    StudyMaterial.version == latest_sm.c.max_ver,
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
            )
        )
        if disc_subj_subq is not None:
            sm_stmt = sm_stmt.where(Topic.subject_id.in_(disc_subj_subq))
        if subject_id is not None:
            sm_stmt = sm_stmt.where(Topic.subject_id == subject_id)
        if topic_id is not None:
            sm_stmt = sm_stmt.where(StudyMaterial.topic_id == topic_id)
        sm_count = (
            self.db.execute(
                select(func.count()).select_from(sm_stmt.subquery())
            ).scalar_one()
            or 0
        )

        # External resources (distinct PUBLISHED resources on active taxonomy)
        er_stmt = (
            select(ExternalResource.id)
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
                Topic.is_active.is_(True),
                Subject.is_active.is_(True),
                or_(
                    ExternalResourceTopic.learning_objective_id.is_(None),
                    LearningObjective.is_active.is_(True),
                ),
            )
        )
        if disc_subj_subq is not None:
            er_stmt = er_stmt.where(Topic.subject_id.in_(disc_subj_subq))
        if subject_id is not None:
            er_stmt = er_stmt.where(Topic.subject_id == subject_id)
        if topic_id is not None:
            er_stmt = er_stmt.where(ExternalResourceTopic.topic_id == topic_id)
        er_count = (
            self.db.execute(
                select(func.count()).select_from(er_stmt.distinct().subquery())
            ).scalar_one()
            or 0
        )

        return CatalogBaselineRow(
            available_practice_items_count=int(pi_count),
            available_study_materials_count=int(sm_count),
            available_external_resources_count=int(er_count),
        )

    # ==========================================================================
    # 2. Topic Rollups
    # ==========================================================================

    def get_topic_metrics_by_ids(
        self,
        user_id: uuid.UUID,
        topic_ids: Collection[uuid.UUID],
    ) -> dict[uuid.UUID, PracticeMetricsRow]:
        """
        Batch-fetch PracticeMetricsRow for an explicit set of topic_ids in 1 query,
        without global pagination limits.
        """
        unique_topic_ids = list(dict.fromkeys(topic_ids))
        if not unique_topic_ids:
            return {}

        cte = self._ranked_attempts_cte(user_id)
        stmt = (
            select(
                cte.c.topic_id.label("m_topic_id"),
                *self._metric_columns(cte),
            )
            .where(cte.c.topic_id.in_(unique_topic_ids))
            .group_by(cte.c.topic_id)
        )
        rows = self.db.execute(stmt).all()
        by_tid = {row.m_topic_id: _row_to_metrics(row) for row in rows}
        return {tid: by_tid.get(tid, _empty_metrics()) for tid in unique_topic_ids}

    def _build_topic_rollup_stmt(
        self,
        user_id: uuid.UUID,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
        only_attempted: bool = False,
        since: datetime | None = None,
    ) -> Any:
        cte = self._ranked_attempts_cte(
            user_id,
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            since=since,
        )
        metrics_by_topic = (
            select(
                cte.c.topic_id.label("m_topic_id"),
                *self._metric_columns(cte),
            )
            .group_by(cte.c.topic_id)
            .subquery("topic_metrics")
        )

        cat_stmt = self._latest_published_items_subq()
        if topic_id is not None:
            cat_stmt = cat_stmt.where(PracticeItem.topic_id == topic_id)
        cat_subq = cat_stmt.subquery("pub_items")
        cat_by_topic = (
            select(
                cat_subq.c.topic_id.label("c_topic_id"),
                func.count(cat_subq.c.item_id).label("avail_count"),
            )
            .group_by(cat_subq.c.topic_id)
            .subquery("topic_catalog")
        )

        base_stmt = (
            select(
                Topic.id.label("topic_id"),
                Topic.identifier.label("topic_identifier"),
                Topic.name.label("topic_name"),
                Topic.is_active.label("topic_is_active"),
                Subject.id.label("subject_id"),
                Subject.identifier.label("subject_identifier"),
                Subject.name.label("subject_name"),
                Topic.order_index.label("order_index"),
                func.coalesce(cat_by_topic.c.avail_count, 0).label(
                    "available_practice_items_count"
                ),
                metrics_by_topic.c.attempted_items_count,
                metrics_by_topic.c.objective_items_attempted,
                metrics_by_topic.c.objective_items_latest_correct,
                metrics_by_topic.c.objective_items_latest_partial,
                metrics_by_topic.c.objective_items_latest_incorrect,
                metrics_by_topic.c.objective_attempts_total,
                metrics_by_topic.c.correct_attempts,
                metrics_by_topic.c.partially_correct_attempts,
                metrics_by_topic.c.incorrect_attempts,
                metrics_by_topic.c.self_assessed_items_completed,
                metrics_by_topic.c.self_assessed_attempts_count,
                metrics_by_topic.c.last_practiced_at,
            )
            .join(Subject, Subject.id == Topic.subject_id)
            .outerjoin(cat_by_topic, cat_by_topic.c.c_topic_id == Topic.id)
            .outerjoin(metrics_by_topic, metrics_by_topic.c.m_topic_id == Topic.id)
        )

        if only_attempted:
            base_stmt = base_stmt.where(
                metrics_by_topic.c.attempted_items_count.is_not(None),
                metrics_by_topic.c.attempted_items_count > 0,
            )
        else:
            # Include active topics OR inactive topics that have historical attempts
            base_stmt = base_stmt.where(
                or_(
                    and_(Topic.is_active.is_(True), Subject.is_active.is_(True)),
                    and_(
                        metrics_by_topic.c.attempted_items_count.is_not(None),
                        metrics_by_topic.c.attempted_items_count > 0,
                    ),
                )
            )

        if discipline_id is not None:
            disc_subj_subq = select(DisciplineSubject.subject_id).where(
                DisciplineSubject.discipline_id == discipline_id
            )
            base_stmt = base_stmt.where(Topic.subject_id.in_(disc_subj_subq))
        if subject_id is not None:
            base_stmt = base_stmt.where(Topic.subject_id == subject_id)
        if topic_id is not None:
            base_stmt = base_stmt.where(Topic.id == topic_id)

        return base_stmt

    @staticmethod
    def _row_to_topic_analytics(row: Any) -> TopicAnalyticsRow:
        return TopicAnalyticsRow(
            topic_id=row.topic_id,
            topic_identifier=row.topic_identifier,
            topic_name=row.topic_name,
            topic_is_active=bool(row.topic_is_active),
            subject_id=row.subject_id,
            subject_identifier=row.subject_identifier,
            subject_name=row.subject_name,
            order_index=int(row.order_index),
            available_practice_items_count=int(row.available_practice_items_count or 0),
            metrics=_row_to_metrics(row),
        )

    def get_topic_rollup_by_id(
        self,
        user_id: uuid.UUID,
        topic_id: uuid.UUID,
        *,
        since: datetime | None = None,
    ) -> TopicAnalyticsRow | None:
        """Fetch a single topic's analytics rollup scoped directly to topic_id."""
        stmt = self._build_topic_rollup_stmt(
            user_id,
            topic_id=topic_id,
            since=since,
        )
        row = self.db.execute(stmt).first()
        if row is None:
            return None
        return self._row_to_topic_analytics(row)

    def get_topic_rollups(
        self,
        user_id: uuid.UUID,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        only_attempted: bool = False,
        since: datetime | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[TopicAnalyticsRow], int]:
        base_stmt = self._build_topic_rollup_stmt(
            user_id,
            discipline_id=discipline_id,
            subject_id=subject_id,
            only_attempted=only_attempted,
            since=since,
        )

        total = (
            self.db.execute(
                select(func.count()).select_from(base_stmt.subquery())
            ).scalar_one()
            or 0
        )

        rows = self.db.execute(
            base_stmt.order_by(
                Subject.identifier.asc(),
                Topic.order_index.asc(),
                Topic.identifier.asc(),
            )
            .limit(limit)
            .offset(offset)
        ).all()

        result = [self._row_to_topic_analytics(row) for row in rows]
        return result, int(total)

    # ==========================================================================
    # 3. Learning Objective Breakdown for a Topic
    # ==========================================================================

    def get_topic_objective_rollups(
        self,
        user_id: uuid.UUID,
        topic_id: uuid.UUID,
        *,
        since: datetime | None = None,
    ) -> TopicObjectiveBreakdownRow:
        cte = self._ranked_attempts_cte(user_id, topic_id=topic_id, since=since)
        metrics_by_lo = (
            select(
                cte.c.learning_objective_id.label("m_lo_id"),
                *self._metric_columns(cte),
            )
            .group_by(cte.c.learning_objective_id)
            .subquery("lo_metrics")
        )

        cat_subq = (
            self._latest_published_items_subq()
            .where(PracticeItem.topic_id == topic_id)
            .subquery("lo_pub_items")
        )
        cat_by_lo = (
            select(
                cat_subq.c.learning_objective_id.label("c_lo_id"),
                func.count(cat_subq.c.item_id).label("avail_count"),
            )
            .group_by(cat_subq.c.learning_objective_id)
            .subquery("lo_catalog")
        )

        lo_stmt = (
            select(
                LearningObjective.id.label("lo_id"),
                LearningObjective.identifier.label("lo_identifier"),
                LearningObjective.title.label("lo_title"),
                LearningObjective.is_active.label("lo_is_active"),
                func.coalesce(cat_by_lo.c.avail_count, 0).label(
                    "available_practice_items_count"
                ),
                metrics_by_lo.c.attempted_items_count,
                metrics_by_lo.c.objective_items_attempted,
                metrics_by_lo.c.objective_items_latest_correct,
                metrics_by_lo.c.objective_items_latest_partial,
                metrics_by_lo.c.objective_items_latest_incorrect,
                metrics_by_lo.c.objective_attempts_total,
                metrics_by_lo.c.correct_attempts,
                metrics_by_lo.c.partially_correct_attempts,
                metrics_by_lo.c.incorrect_attempts,
                metrics_by_lo.c.self_assessed_items_completed,
                metrics_by_lo.c.self_assessed_attempts_count,
                metrics_by_lo.c.last_practiced_at,
            )
            .outerjoin(cat_by_lo, cat_by_lo.c.c_lo_id == LearningObjective.id)
            .outerjoin(metrics_by_lo, metrics_by_lo.c.m_lo_id == LearningObjective.id)
            .where(
                LearningObjective.topic_id == topic_id,
                or_(
                    LearningObjective.is_active.is_(True),
                    and_(
                        metrics_by_lo.c.attempted_items_count.is_not(None),
                        metrics_by_lo.c.attempted_items_count > 0,
                    ),
                ),
            )
            .order_by(LearningObjective.identifier.asc())
        )
        lo_rows = self.db.execute(lo_stmt).all()
        objectives = [
            LearningObjectiveAnalyticsRow(
                learning_objective_id=row.lo_id,
                identifier=row.lo_identifier,
                title=row.lo_title,
                is_active=bool(row.lo_is_active),
                available_practice_items_count=int(
                    row.available_practice_items_count or 0
                ),
                metrics=_row_to_metrics(row),
            )
            for row in lo_rows
        ]

        # Unassigned-objective bucket (learning_objective_id IS NULL)
        unassigned_avail = (
            self.db.execute(
                select(func.coalesce(cat_by_lo.c.avail_count, 0)).where(
                    cat_by_lo.c.c_lo_id.is_(None)
                )
            ).scalar_one_or_none()
            or 0
        )
        unassigned_metrics_row = self.db.execute(
            select(metrics_by_lo).where(metrics_by_lo.c.m_lo_id.is_(None))
        ).first()
        unassigned = LearningObjectiveAnalyticsRow(
            learning_objective_id=None,
            identifier=None,
            title=None,
            is_active=None,
            available_practice_items_count=int(unassigned_avail),
            metrics=_row_to_metrics(unassigned_metrics_row),
        )

        return TopicObjectiveBreakdownRow(
            topic_id=topic_id,
            objectives=objectives,
            unassigned_objective=unassigned,
        )

    # ==========================================================================
    # 4. Discipline & Subject Rollups
    # ==========================================================================

    def get_discipline_rollups(
        self,
        user_id: uuid.UUID,
        *,
        since: datetime | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[DisciplineAnalyticsRow], int]:
        """
        Compute discipline-scoped analytics.
        Note: Because DisciplineSubject is many-to-many, each discipline's metrics
        are explicitly scoped to subjects linked to that discipline; discipline totals
        are not intended to be summed into a global total.
        """
        # Ranked per (discipline_id, item_identifier) so shared subjects are scoped cleanly
        stmt = (
            select(
                DisciplineSubject.discipline_id.label("discipline_id"),
                PracticeAttempt.submitted_at.label("submitted_at"),
                PracticeItem.identifier.label("item_identifier"),
                PracticeEvaluation.outcome.label("outcome"),
                PracticeEvaluation.counts_toward_practice_accuracy.label(
                    "counts_toward_accuracy"
                ),
                func.row_number()
                .over(
                    partition_by=[
                        DisciplineSubject.discipline_id,
                        PracticeItem.identifier,
                    ],
                    order_by=[
                        PracticeAttempt.submitted_at.desc(),
                        PracticeAttempt.attempt_number.desc(),
                        PracticeAttempt.id.desc(),
                    ],
                )
                .label("rn"),
            )
            .join(
                PracticeEvaluation,
                PracticeEvaluation.attempt_id == PracticeAttempt.id,
            )
            .join(PracticeItem, PracticeItem.id == PracticeAttempt.practice_item_id)
            .join(Topic, Topic.id == PracticeItem.topic_id)
            .join(
                DisciplineSubject,
                DisciplineSubject.subject_id == Topic.subject_id,
            )
            .where(PracticeAttempt.user_id == user_id)
        )
        if since is not None:
            stmt = stmt.where(PracticeAttempt.submitted_at >= since)
        disc_cte = stmt.cte("disc_ranked_attempts")

        metrics_by_disc = (
            select(
                disc_cte.c.discipline_id.label("m_disc_id"),
                *self._metric_columns(disc_cte),
            )
            .group_by(disc_cte.c.discipline_id)
            .subquery("disc_metrics")
        )

        cat_subq = self._latest_published_items_subq().subquery("disc_pub_items")
        cat_by_disc = (
            select(
                DisciplineSubject.discipline_id.label("c_disc_id"),
                func.count(func.distinct(cat_subq.c.item_id)).label("avail_count"),
            )
            .join(
                DisciplineSubject,
                DisciplineSubject.subject_id == cat_subq.c.subject_id,
            )
            .group_by(DisciplineSubject.discipline_id)
            .subquery("disc_catalog")
        )

        base_stmt = (
            select(
                EngineeringDiscipline.id.label("discipline_id"),
                EngineeringDiscipline.identifier,
                EngineeringDiscipline.name,
                EngineeringDiscipline.is_active,
                func.coalesce(cat_by_disc.c.avail_count, 0).label(
                    "available_practice_items_count"
                ),
                metrics_by_disc.c.attempted_items_count,
                metrics_by_disc.c.objective_items_attempted,
                metrics_by_disc.c.objective_items_latest_correct,
                metrics_by_disc.c.objective_items_latest_partial,
                metrics_by_disc.c.objective_items_latest_incorrect,
                metrics_by_disc.c.objective_attempts_total,
                metrics_by_disc.c.correct_attempts,
                metrics_by_disc.c.partially_correct_attempts,
                metrics_by_disc.c.incorrect_attempts,
                metrics_by_disc.c.self_assessed_items_completed,
                metrics_by_disc.c.self_assessed_attempts_count,
                metrics_by_disc.c.last_practiced_at,
            )
            .outerjoin(cat_by_disc, cat_by_disc.c.c_disc_id == EngineeringDiscipline.id)
            .outerjoin(
                metrics_by_disc,
                metrics_by_disc.c.m_disc_id == EngineeringDiscipline.id,
            )
            .where(
                or_(
                    EngineeringDiscipline.is_active.is_(True),
                    and_(
                        metrics_by_disc.c.attempted_items_count.is_not(None),
                        metrics_by_disc.c.attempted_items_count > 0,
                    ),
                )
            )
        )

        total = (
            self.db.execute(
                select(func.count()).select_from(base_stmt.subquery())
            ).scalar_one()
            or 0
        )

        rows = self.db.execute(
            base_stmt.order_by(
                EngineeringDiscipline.identifier.asc(),
                EngineeringDiscipline.id.asc(),
            )
            .limit(limit)
            .offset(offset)
        ).all()

        result = [
            DisciplineAnalyticsRow(
                discipline_id=row.discipline_id,
                identifier=row.identifier,
                name=row.name,
                is_active=bool(row.is_active),
                available_practice_items_count=int(
                    row.available_practice_items_count or 0
                ),
                metrics=_row_to_metrics(row),
            )
            for row in rows
        ]
        return result, int(total)

    def get_subject_rollups(
        self,
        user_id: uuid.UUID,
        *,
        discipline_id: uuid.UUID | None = None,
        since: datetime | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[SubjectAnalyticsRow], int]:
        cte = self._ranked_attempts_cte(
            user_id, discipline_id=discipline_id, since=since
        )
        metrics_by_subj = (
            select(
                cte.c.subject_id.label("m_subj_id"),
                *self._metric_columns(cte),
            )
            .group_by(cte.c.subject_id)
            .subquery("subj_metrics")
        )

        cat_subq = self._latest_published_items_subq().subquery("subj_pub_items")
        cat_by_subj = (
            select(
                cat_subq.c.subject_id.label("c_subj_id"),
                func.count(cat_subq.c.item_id).label("avail_count"),
            )
            .group_by(cat_subq.c.subject_id)
            .subquery("subj_catalog")
        )

        stmt = (
            select(
                Subject.id.label("subject_id"),
                Subject.identifier,
                Subject.name,
                Subject.is_active,
                func.coalesce(cat_by_subj.c.avail_count, 0).label(
                    "available_practice_items_count"
                ),
                metrics_by_subj.c.attempted_items_count,
                metrics_by_subj.c.objective_items_attempted,
                metrics_by_subj.c.objective_items_latest_correct,
                metrics_by_subj.c.objective_items_latest_partial,
                metrics_by_subj.c.objective_items_latest_incorrect,
                metrics_by_subj.c.objective_attempts_total,
                metrics_by_subj.c.correct_attempts,
                metrics_by_subj.c.partially_correct_attempts,
                metrics_by_subj.c.incorrect_attempts,
                metrics_by_subj.c.self_assessed_items_completed,
                metrics_by_subj.c.self_assessed_attempts_count,
                metrics_by_subj.c.last_practiced_at,
            )
            .outerjoin(cat_by_subj, cat_by_subj.c.c_subj_id == Subject.id)
            .outerjoin(metrics_by_subj, metrics_by_subj.c.m_subj_id == Subject.id)
            .where(
                or_(
                    Subject.is_active.is_(True),
                    and_(
                        metrics_by_subj.c.attempted_items_count.is_not(None),
                        metrics_by_subj.c.attempted_items_count > 0,
                    ),
                )
            )
        )
        if discipline_id is not None:
            disc_subj_subq = select(DisciplineSubject.subject_id).where(
                DisciplineSubject.discipline_id == discipline_id
            )
            stmt = stmt.where(Subject.id.in_(disc_subj_subq))

        total = (
            self.db.execute(
                select(func.count()).select_from(stmt.subquery())
            ).scalar_one()
            or 0
        )

        rows = self.db.execute(
            stmt.order_by(Subject.identifier.asc(), Subject.id.asc())
            .limit(limit)
            .offset(offset)
        ).all()
        result = [
            SubjectAnalyticsRow(
                subject_id=row.subject_id,
                identifier=row.identifier,
                name=row.name,
                is_active=bool(row.is_active),
                available_practice_items_count=int(
                    row.available_practice_items_count or 0
                ),
                metrics=_row_to_metrics(row),
            )
            for row in rows
        ]
        return result, int(total)
