import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.candidate_discipline import CandidateDiscipline
from app.models.candidate_profile import CandidateProfile
from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    Subject,
    Topic,
)
from app.repositories.practice_analytics import (
    LearningObjectiveAnalyticsRow,
    PracticeAnalyticsRepository,
    PracticeMetricsRow,
    TopicAnalyticsRow,
)

PRACTICE_ANALYTICS_DISCLAIMERS: tuple[str, ...] = (
    "Practice analytics reflect self-directed practice activity only and do not establish verified skill coverage or formal competency.",
    "Self-assessed completion is tracked separately and never counted toward objective practice accuracy.",
    "Missing or zero practice activity does not indicate lack of knowledge or ability.",
    "No aggregate readiness score or universal proficiency rating is calculated or implied.",
)


# ==============================================================================
# Domain Exceptions
# ==============================================================================


class PracticeAnalyticsError(Exception):
    """Base exception for read-only PracticeAnalyticsService operations."""


class PracticeAnalyticsNotFoundError(PracticeAnalyticsError):
    """Raised when a requested taxonomy entity is missing or inactive."""


class PracticeAnalyticsValidationError(PracticeAnalyticsError):
    """Raised when analytics filter or pagination parameters are invalid."""


# ==============================================================================
# Service-Level Contracts (Read-Only)
# ==============================================================================


@dataclass(frozen=True)
class SessionSummaryView:
    active_count: int
    completed_count: int
    abandoned_count: int


@dataclass(frozen=True)
class PracticePerformanceView:
    """
    Separates attempt-level accuracy, latest-item accuracy (within reporting window),
    PARTIALLY_CORRECT counts, and self-assessed completion.
    Preserves None for accuracy ratios when objective_attempts_total / objective_items_attempted == 0.
    """

    attempted_items_count: int
    objective_items_attempted: int
    objective_items_latest_correct: int
    objective_items_latest_partial: int
    objective_items_latest_incorrect: int
    objective_attempts_total: int
    correct_attempts: int
    partially_correct_attempts: int
    incorrect_attempts: int
    objective_attempt_accuracy: float | None
    objective_item_latest_accuracy: float | None
    self_assessed_items_completed: int
    self_assessed_attempts_count: int
    last_practiced_at: datetime | None


@dataclass(frozen=True)
class CatalogBaselineView:
    available_practice_items_count: int
    available_study_materials_count: int
    available_external_resources_count: int
    content_exposure_tracked: bool = False


@dataclass(frozen=True)
class PracticeOverviewAnalyticsView:
    sessions: SessionSummaryView
    practice: PracticePerformanceView
    catalog: CatalogBaselineView
    since: datetime | None
    disclaimers: list[str]


@dataclass(frozen=True)
class TopicAnalyticsView:
    topic_id: uuid.UUID
    topic_identifier: str
    topic_name: str
    topic_is_active: bool
    subject_id: uuid.UUID
    subject_identifier: str
    subject_name: str
    order_index: int
    available_practice_items_count: int
    practice: PracticePerformanceView


@dataclass(frozen=True)
class LearningObjectiveAnalyticsView:
    learning_objective_id: uuid.UUID | None
    identifier: str | None
    title: str | None
    is_active: bool | None
    available_practice_items_count: int
    practice: PracticePerformanceView


@dataclass(frozen=True)
class TopicObjectiveBreakdownView:
    topic: TopicAnalyticsView
    learning_objectives: list[LearningObjectiveAnalyticsView]
    unassigned_objective: LearningObjectiveAnalyticsView
    since: datetime | None
    disclaimers: list[str]


@dataclass(frozen=True)
class DisciplineAnalyticsView:
    discipline_id: uuid.UUID
    identifier: str
    name: str
    is_active: bool
    is_selected: bool
    is_primary: bool
    available_practice_items_count: int
    practice: PracticePerformanceView


@dataclass(frozen=True)
class SubjectAnalyticsView:
    subject_id: uuid.UUID
    identifier: str
    name: str
    is_active: bool
    available_practice_items_count: int
    practice: PracticePerformanceView


def to_practice_performance_view(m: PracticeMetricsRow) -> PracticePerformanceView:
    """Convert raw PracticeMetricsRow into candidate-safe PracticePerformanceView."""
    attempt_acc = (
        round(m.correct_attempts / m.objective_attempts_total, 4)
        if m.objective_attempts_total > 0
        else None
    )
    item_latest_acc = (
        round(m.objective_items_latest_correct / m.objective_items_attempted, 4)
        if m.objective_items_attempted > 0
        else None
    )
    return PracticePerformanceView(
        attempted_items_count=m.attempted_items_count,
        objective_items_attempted=m.objective_items_attempted,
        objective_items_latest_correct=m.objective_items_latest_correct,
        objective_items_latest_partial=m.objective_items_latest_partial,
        objective_items_latest_incorrect=m.objective_items_latest_incorrect,
        objective_attempts_total=m.objective_attempts_total,
        correct_attempts=m.correct_attempts,
        partially_correct_attempts=m.partially_correct_attempts,
        incorrect_attempts=m.incorrect_attempts,
        objective_attempt_accuracy=attempt_acc,
        objective_item_latest_accuracy=item_latest_acc,
        self_assessed_items_completed=m.self_assessed_items_completed,
        self_assessed_attempts_count=m.self_assessed_attempts_count,
        last_practiced_at=m.last_practiced_at,
    )


# ==============================================================================
# Service Implementation
# ==============================================================================


class PracticeAnalyticsService:
    """
    Strictly read-only, candidate-scoped domain service for Phase 6.5 Progress Analytics.

    Date-window (`since`) semantics:
    - Session counts filter PracticeSession.started_at >= since.
    - Attempt and evaluation metrics filter PracticeAttempt.submitted_at >= since.
    - Latest-item accuracy reflects the candidate's latest attempt per logical
      PracticeItem.identifier within the filtered reporting window.
    - Active catalog denominators always reflect the current active published catalog.
    """

    def __init__(self, db: Session):
        self.db = db
        self.repo = PracticeAnalyticsRepository(db)

    def get_overview(
        self,
        user_id: uuid.UUID,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
        since: datetime | None = None,
    ) -> PracticeOverviewAnalyticsView:
        norm_since = self._normalize_since(since)
        self._validate_filters(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
        )
        row = self.repo.get_overview_metrics(
            user_id,
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            since=norm_since,
        )
        return PracticeOverviewAnalyticsView(
            sessions=SessionSummaryView(
                active_count=row.sessions.active_count,
                completed_count=row.sessions.completed_count,
                abandoned_count=row.sessions.abandoned_count,
            ),
            practice=self._to_performance_view(row.practice),
            catalog=CatalogBaselineView(
                available_practice_items_count=row.catalog.available_practice_items_count,
                available_study_materials_count=row.catalog.available_study_materials_count,
                available_external_resources_count=row.catalog.available_external_resources_count,
                content_exposure_tracked=False,
            ),
            since=norm_since,
            disclaimers=list(PRACTICE_ANALYTICS_DISCLAIMERS),
        )

    def list_topics(
        self,
        user_id: uuid.UUID,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        only_attempted: bool = False,
        since: datetime | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[TopicAnalyticsView], int]:
        if limit < 1 or limit > 100:
            raise PracticeAnalyticsValidationError("limit must be between 1 and 100.")
        if offset < 0:
            raise PracticeAnalyticsValidationError("offset must be non-negative.")

        norm_since = self._normalize_since(since)
        self._validate_filters(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=None,
        )
        rows, total = self.repo.get_topic_rollups(
            user_id,
            discipline_id=discipline_id,
            subject_id=subject_id,
            only_attempted=only_attempted,
            since=norm_since,
            limit=limit,
            offset=offset,
        )
        return [self._to_topic_view(r) for r in rows], total

    def get_topic_detail(
        self,
        user_id: uuid.UUID,
        topic_id: uuid.UUID,
        *,
        since: datetime | None = None,
    ) -> TopicObjectiveBreakdownView:
        norm_since = self._normalize_since(since)
        self._validate_filters(discipline_id=None, subject_id=None, topic_id=topic_id)

        matched_topic = self.repo.get_topic_rollup_by_id(
            user_id,
            topic_id,
            since=norm_since,
        )
        if matched_topic is None:
            raise PracticeAnalyticsNotFoundError(
                f"Active topic '{topic_id}' was not found."
            )

        bd = self.repo.get_topic_objective_rollups(user_id, topic_id, since=norm_since)
        return TopicObjectiveBreakdownView(
            topic=self._to_topic_view(matched_topic),
            learning_objectives=[self._to_lo_view(lo) for lo in bd.objectives],
            unassigned_objective=self._to_lo_view(bd.unassigned_objective),
            since=norm_since,
            disclaimers=list(PRACTICE_ANALYTICS_DISCLAIMERS),
        )

    def list_disciplines(
        self,
        user_id: uuid.UUID,
        *,
        since: datetime | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[DisciplineAnalyticsView], int]:
        if limit < 1 or limit > 100:
            raise PracticeAnalyticsValidationError("limit must be between 1 and 100.")
        if offset < 0:
            raise PracticeAnalyticsValidationError("offset must be non-negative.")

        norm_since = self._normalize_since(since)
        rows, total = self.repo.get_discipline_rollups(
            user_id, since=norm_since, limit=limit, offset=offset
        )
        prefs = self._get_candidate_discipline_prefs(user_id)

        result: list[DisciplineAnalyticsView] = []
        for row in rows:
            is_selected, is_primary = prefs.get(row.discipline_id, (False, False))
            # Inactive disciplines report 0 available catalog items while preserving historical activity
            avail = row.available_practice_items_count if row.is_active else 0
            result.append(
                DisciplineAnalyticsView(
                    discipline_id=row.discipline_id,
                    identifier=row.identifier,
                    name=row.name,
                    is_active=row.is_active,
                    is_selected=is_selected,
                    is_primary=is_primary,
                    available_practice_items_count=avail,
                    practice=self._to_performance_view(row.metrics),
                )
            )
        return result, total

    def list_subjects(
        self,
        user_id: uuid.UUID,
        *,
        discipline_id: uuid.UUID | None = None,
        since: datetime | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[SubjectAnalyticsView], int]:
        if limit < 1 or limit > 100:
            raise PracticeAnalyticsValidationError("limit must be between 1 and 100.")
        if offset < 0:
            raise PracticeAnalyticsValidationError("offset must be non-negative.")

        norm_since = self._normalize_since(since)
        self._validate_filters(
            discipline_id=discipline_id, subject_id=None, topic_id=None
        )
        rows, total = self.repo.get_subject_rollups(
            user_id,
            discipline_id=discipline_id,
            since=norm_since,
            limit=limit,
            offset=offset,
        )
        result = [
            SubjectAnalyticsView(
                subject_id=row.subject_id,
                identifier=row.identifier,
                name=row.name,
                is_active=row.is_active,
                available_practice_items_count=(
                    row.available_practice_items_count if row.is_active else 0
                ),
                practice=self._to_performance_view(row.metrics),
            )
            for row in rows
        ]
        return result, total

    # ==========================================================================
    # Internal Helpers
    # ==========================================================================

    @staticmethod
    def _normalize_since(since: datetime | None) -> datetime | None:
        if since is None:
            return None
        if since.tzinfo is None:
            return since.replace(tzinfo=UTC)
        return since.astimezone(UTC)

    def _validate_filters(
        self,
        *,
        discipline_id: uuid.UUID | None,
        subject_id: uuid.UUID | None,
        topic_id: uuid.UUID | None,
    ) -> None:
        if discipline_id is not None:
            disc = self.db.get(EngineeringDiscipline, discipline_id)
            if disc is None or not disc.is_active:
                raise PracticeAnalyticsNotFoundError(
                    f"Active engineering discipline '{discipline_id}' was not found."
                )

        if subject_id is not None:
            subj = self.db.get(Subject, subject_id)
            if subj is None or not subj.is_active:
                raise PracticeAnalyticsNotFoundError(
                    f"Active subject '{subject_id}' was not found."
                )
            if discipline_id is not None:
                link = self.db.execute(
                    select(DisciplineSubject).where(
                        DisciplineSubject.discipline_id == discipline_id,
                        DisciplineSubject.subject_id == subject_id,
                    )
                ).scalar_one_or_none()
                if link is None:
                    raise PracticeAnalyticsValidationError(
                        f"Subject '{subject_id}' does not belong to discipline '{discipline_id}'."
                    )

        if topic_id is not None:
            topic = self.db.get(Topic, topic_id)
            if topic is None or not topic.is_active:
                raise PracticeAnalyticsNotFoundError(
                    f"Active topic '{topic_id}' was not found."
                )
            topic_subj = self.db.get(Subject, topic.subject_id)
            if topic_subj is None or not topic_subj.is_active:
                raise PracticeAnalyticsNotFoundError(
                    f"Topic '{topic_id}' belongs to an inactive subject."
                )
            if subject_id is not None and topic.subject_id != subject_id:
                raise PracticeAnalyticsValidationError(
                    f"Topic '{topic_id}' does not belong to subject '{subject_id}'."
                )
            if discipline_id is not None and subject_id is None:
                link = self.db.execute(
                    select(DisciplineSubject).where(
                        DisciplineSubject.discipline_id == discipline_id,
                        DisciplineSubject.subject_id == topic.subject_id,
                    )
                ).scalar_one_or_none()
                if link is None:
                    raise PracticeAnalyticsValidationError(
                        f"Topic '{topic_id}' does not belong to discipline '{discipline_id}'."
                    )

    def _get_candidate_discipline_prefs(
        self, user_id: uuid.UUID
    ) -> dict[uuid.UUID, tuple[bool, bool]]:
        rows = self.db.execute(
            select(
                CandidateDiscipline.discipline_id,
                CandidateDiscipline.is_primary,
            )
            .join(
                CandidateProfile,
                CandidateProfile.id == CandidateDiscipline.candidate_profile_id,
            )
            .where(CandidateProfile.user_id == user_id)
        ).all()
        return {row.discipline_id: (True, bool(row.is_primary)) for row in rows}

    @staticmethod
    def _to_performance_view(m: PracticeMetricsRow) -> PracticePerformanceView:
        return to_practice_performance_view(m)

    def _to_topic_view(self, row: TopicAnalyticsRow) -> TopicAnalyticsView:
        return TopicAnalyticsView(
            topic_id=row.topic_id,
            topic_identifier=row.topic_identifier,
            topic_name=row.topic_name,
            topic_is_active=row.topic_is_active,
            subject_id=row.subject_id,
            subject_identifier=row.subject_identifier,
            subject_name=row.subject_name,
            order_index=row.order_index,
            available_practice_items_count=(
                row.available_practice_items_count if row.topic_is_active else 0
            ),
            practice=self._to_performance_view(row.metrics),
        )

    def _to_lo_view(
        self, row: LearningObjectiveAnalyticsRow
    ) -> LearningObjectiveAnalyticsView:
        avail = (
            row.available_practice_items_count
            if (row.is_active is None or row.is_active)
            else 0
        )
        return LearningObjectiveAnalyticsView(
            learning_objective_id=row.learning_objective_id,
            identifier=row.identifier,
            title=row.title,
            is_active=row.is_active,
            available_practice_items_count=avail,
            practice=self._to_performance_view(row.metrics),
        )
