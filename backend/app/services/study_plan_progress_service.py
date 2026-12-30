import enum
import uuid
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy.orm import Session

from app.models.learning_content import ContentStatus
from app.models.practice import PracticeOutcome
from app.models.study_plan import (
    PlannedActivity,
    PlannedActivityStatus,
    PlannedActivityType,
    StudyPlanStatus,
    StudyPlanTopic,
    StudyPlanTopicStatus,
)
from app.repositories.candidate_profile import CandidateProfileRepository
from app.repositories.study_plan import (
    CatalogReferenceBatch,
    PracticeProgressBatch,
    StudyPlanRepository,
)
from app.services.study_plan_service import (
    PlannedActivityCatalogSummaryView,
    PrerequisiteAdvisoryView,
    StudyPlanNotFoundError,
    StudyPlanProfileNotFoundError,
    StudyPlanService,
)

STUDY_PLAN_PROGRESS_DISCLAIMERS: tuple[str, ...] = (
    "Planned activity status, candidate-reported completion, and actual practice activity are tracked independently.",
    "Practice activity and candidate-reported completion reflect preparation telemetry only and never constitute formal competency verification, EvidenceItem, or CandidateSkill records.",
    "No aggregate readiness, mastery, or pedagogical quality score is computed.",
)


class PracticeTrackingStatus(enum.StrEnum):
    """Derived practice-attempt status for a planned PRACTICE_ITEM activity."""

    NOT_ATTEMPTED = "NOT_ATTEMPTED"
    ATTEMPTED = "ATTEMPTED"
    AWAITING_EVALUATION = "AWAITING_EVALUATION"
    REFERENCE_UNAVAILABLE = "REFERENCE_UNAVAILABLE"


@dataclass(frozen=True)
class PracticeActivityProgressView:
    """Derived actual practice telemetry for a planned PRACTICE_ITEM activity."""

    tracking_status: PracticeTrackingStatus
    has_attempt: bool
    submitted_attempts_count: int
    exact_version_attempts_count: int
    latest_attempt_at: datetime | None
    latest_attempt_outcome: PracticeOutcome | None
    latest_objective_outcome: PracticeOutcome | None
    self_assessed_completed: bool
    awaiting_evaluation: bool
    is_historical_reference: bool


@dataclass(frozen=True)
class PlannedActivityProgressView:
    """Three-way view combining planned state, candidate completion, and actual practice."""

    id: uuid.UUID
    study_plan_topic_id: uuid.UUID
    activity_type: PlannedActivityType
    activity_reference_id: uuid.UUID
    week_number: int
    estimated_minutes: int | None
    status: PlannedActivityStatus
    candidate_completed_at: datetime | None
    created_at: datetime
    updated_at: datetime
    catalog_summary: PlannedActivityCatalogSummaryView
    actual_practice: PracticeActivityProgressView | None


@dataclass(frozen=True)
class StudyPlanTopicProgressSummaryView:
    """Factual activity and practice counts for a single study plan topic."""

    total_activities: int
    candidate_completed_activities: int
    skipped_activities: int
    practice_items_total: int
    practice_items_attempted: int
    practice_items_objective_correct: int


@dataclass(frozen=True)
class StudyPlanTopicProgressView:
    """Topic-level progress view with activities and factual summary counts."""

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
    progress_summary: StudyPlanTopicProgressSummaryView
    activities: list[PlannedActivityProgressView]


@dataclass(frozen=True)
class StudyPlanOverallProgressSummaryView:
    """Factual activity and practice counts across an entire study plan."""

    total_topics: int
    topics_completed_by_candidate: int
    total_activities: int
    candidate_completed_activities: int
    skipped_activities: int
    practice_items_total: int
    practice_items_attempted: int
    practice_items_objective_correct: int


@dataclass(frozen=True)
class StudyPlanProgressView:
    """Read-only study plan progress integration view."""

    id: uuid.UUID
    candidate_profile_id: uuid.UUID
    title: str
    description: str | None
    start_date: date
    target_date: date | None
    weekly_study_minutes: int | None
    status: StudyPlanStatus
    created_at: datetime
    updated_at: datetime
    progress_summary: StudyPlanOverallProgressSummaryView
    topics: list[StudyPlanTopicProgressView]
    prerequisite_advisories: list[PrerequisiteAdvisoryView]
    disclaimers: tuple[str, ...]


class StudyPlanProgressService:
    """
    Read-only service deriving actual practice telemetry alongside study-plan
    structure and candidate-reported completion. Never mutates database state.
    """

    def __init__(self, db: Session) -> None:
        self.db = db
        self.repo = StudyPlanRepository(db)
        self.profile_repo = CandidateProfileRepository(db)
        self._plan_service = StudyPlanService(db)

    def get_plan_progress(
        self, user_id: uuid.UUID, plan_id: uuid.UUID
    ) -> StudyPlanProgressView:
        profile = self.profile_repo.get_by_user_id(user_id)
        if profile is None:
            raise StudyPlanProfileNotFoundError("Candidate profile not found.")

        plan = self.repo.get_candidate_plan(plan_id, profile.id, include_children=True)
        if plan is None:
            raise StudyPlanNotFoundError("Study plan not found.")

        all_activities = [act for spt in plan.topics for act in spt.activities]
        catalog_batch = self._plan_service._hydrate_activities_batch(all_activities)

        practice_identifiers: list[str] = []
        exact_practice_ids: list[uuid.UUID] = []
        for act in all_activities:
            if act.activity_type == PlannedActivityType.PRACTICE_ITEM:
                exact_practice_ids.append(act.activity_reference_id)
                pi = catalog_batch.practice_items.get(act.activity_reference_id)
                if pi is not None:
                    practice_identifiers.append(pi.identifier)

        progress_batch = self.repo.fetch_practice_progress_batch(
            user_id=user_id,
            item_identifiers=practice_identifiers,
            exact_item_ids=exact_practice_ids,
        )

        topic_views = [
            self._build_topic_progress_view(spt, catalog_batch, progress_batch)
            for spt in plan.topics
        ]
        advisories = self._plan_service._build_prerequisite_advisories(plan.topics)

        overall_summary = StudyPlanOverallProgressSummaryView(
            total_topics=len(topic_views),
            topics_completed_by_candidate=sum(
                1 for t in topic_views if t.status == StudyPlanTopicStatus.COMPLETED
            ),
            total_activities=sum(
                t.progress_summary.total_activities for t in topic_views
            ),
            candidate_completed_activities=sum(
                t.progress_summary.candidate_completed_activities for t in topic_views
            ),
            skipped_activities=sum(
                t.progress_summary.skipped_activities for t in topic_views
            ),
            practice_items_total=sum(
                t.progress_summary.practice_items_total for t in topic_views
            ),
            practice_items_attempted=sum(
                t.progress_summary.practice_items_attempted for t in topic_views
            ),
            practice_items_objective_correct=sum(
                t.progress_summary.practice_items_objective_correct for t in topic_views
            ),
        )

        return StudyPlanProgressView(
            id=plan.id,
            candidate_profile_id=plan.candidate_profile_id,
            title=plan.title,
            description=plan.description,
            start_date=plan.start_date,
            target_date=plan.target_date,
            weekly_study_minutes=plan.weekly_study_minutes,
            status=plan.status,
            created_at=plan.created_at,
            updated_at=plan.updated_at,
            progress_summary=overall_summary,
            topics=topic_views,
            prerequisite_advisories=advisories,
            disclaimers=STUDY_PLAN_PROGRESS_DISCLAIMERS,
        )

    def _build_topic_progress_view(
        self,
        plan_topic: StudyPlanTopic,
        catalog_batch: CatalogReferenceBatch,
        progress_batch: PracticeProgressBatch,
    ) -> StudyPlanTopicProgressView:
        activity_views = [
            self._build_activity_progress_view(act, catalog_batch, progress_batch)
            for act in plan_topic.activities
        ]

        practice_views = [
            a.actual_practice for a in activity_views if a.actual_practice is not None
        ]
        summary = StudyPlanTopicProgressSummaryView(
            total_activities=len(activity_views),
            candidate_completed_activities=sum(
                1 for a in activity_views if a.candidate_completed_at is not None
            ),
            skipped_activities=sum(
                1 for a in activity_views if a.status == PlannedActivityStatus.SKIPPED
            ),
            practice_items_total=len(practice_views),
            practice_items_attempted=sum(1 for p in practice_views if p.has_attempt),
            practice_items_objective_correct=sum(
                1
                for p in practice_views
                if p.latest_objective_outcome == PracticeOutcome.CORRECT
            ),
        )

        return StudyPlanTopicProgressView(
            id=plan_topic.id,
            study_plan_id=plan_topic.study_plan_id,
            topic_id=plan_topic.topic_id,
            topic_identifier=plan_topic.topic.identifier,
            topic_name=plan_topic.topic.name,
            topic_is_active=plan_topic.topic.is_active,
            order_index=plan_topic.order_index,
            status=plan_topic.status,
            created_at=plan_topic.created_at,
            updated_at=plan_topic.updated_at,
            progress_summary=summary,
            activities=activity_views,
        )

    def _build_activity_progress_view(
        self,
        act: PlannedActivity,
        catalog_batch: CatalogReferenceBatch,
        progress_batch: PracticeProgressBatch,
    ) -> PlannedActivityProgressView:
        base_view = self._plan_service._to_activity_view(act, catalog_batch)

        actual_practice: PracticeActivityProgressView | None = None
        if act.activity_type == PlannedActivityType.PRACTICE_ITEM:
            actual_practice = self._build_practice_activity_progress(
                act.activity_reference_id,
                catalog_batch,
                progress_batch,
            )

        return PlannedActivityProgressView(
            id=base_view.id,
            study_plan_topic_id=base_view.study_plan_topic_id,
            activity_type=base_view.activity_type,
            activity_reference_id=base_view.activity_reference_id,
            week_number=base_view.week_number,
            estimated_minutes=base_view.estimated_minutes,
            status=base_view.status,
            candidate_completed_at=base_view.candidate_completed_at,
            created_at=base_view.created_at,
            updated_at=base_view.updated_at,
            catalog_summary=base_view.catalog_summary,
            actual_practice=actual_practice,
        )

    @staticmethod
    def _build_practice_activity_progress(
        activity_reference_id: uuid.UUID,
        catalog_batch: CatalogReferenceBatch,
        progress_batch: PracticeProgressBatch,
    ) -> PracticeActivityProgressView:
        pi = catalog_batch.practice_items.get(activity_reference_id)
        if pi is None:
            return PracticeActivityProgressView(
                tracking_status=PracticeTrackingStatus.REFERENCE_UNAVAILABLE,
                has_attempt=False,
                submitted_attempts_count=0,
                exact_version_attempts_count=0,
                latest_attempt_at=None,
                latest_attempt_outcome=None,
                latest_objective_outcome=None,
                self_assessed_completed=False,
                awaiting_evaluation=False,
                is_historical_reference=False,
            )

        norm_ident = pi.identifier.strip().lower()
        max_pub = progress_batch.max_published_version_by_identifier.get(norm_ident)
        is_historical = pi.status == ContentStatus.ARCHIVED or (
            max_pub is not None and pi.version < max_pub
        )

        logical = progress_batch.logical_by_identifier.get(norm_ident)
        exact_count = progress_batch.exact_version_counts.get(activity_reference_id, 0)

        if logical is None or logical.submitted_attempts_count == 0:
            return PracticeActivityProgressView(
                tracking_status=PracticeTrackingStatus.NOT_ATTEMPTED,
                has_attempt=False,
                submitted_attempts_count=0,
                exact_version_attempts_count=0,
                latest_attempt_at=None,
                latest_attempt_outcome=None,
                latest_objective_outcome=None,
                self_assessed_completed=False,
                awaiting_evaluation=False,
                is_historical_reference=is_historical,
            )

        tracking_status = (
            PracticeTrackingStatus.AWAITING_EVALUATION
            if not logical.latest_attempt_has_evaluation
            else PracticeTrackingStatus.ATTEMPTED
        )
        return PracticeActivityProgressView(
            tracking_status=tracking_status,
            has_attempt=True,
            submitted_attempts_count=logical.submitted_attempts_count,
            exact_version_attempts_count=exact_count,
            latest_attempt_at=logical.latest_attempt_at,
            latest_attempt_outcome=logical.latest_attempt_outcome,
            latest_objective_outcome=logical.latest_objective_outcome,
            self_assessed_completed=logical.self_assessed_completed,
            awaiting_evaluation=logical.awaiting_evaluation,
            is_historical_reference=is_historical,
        )
