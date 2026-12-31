import enum
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.candidate_profile import CandidateProfile
from app.models.learning_content import (
    ContentStatus,
    ExternalResourceTopic,
    LearningDifficulty,
    ResourceAvailabilityStatus,
    StudyMaterial,
    StudyMaterialType,
)
from app.models.practice import PracticeItem, PracticeQuestionType
from app.models.study_plan import (
    PlannedActivity,
    PlannedActivityStatus,
    PlannedActivityType,
    StudyPlan,
    StudyPlanStatus,
    StudyPlanTopic,
    StudyPlanTopicStatus,
)
from app.models.taxonomy import (
    LearningObjective,
    PrerequisiteType,
    Subject,
    Topic,
    TopicPrerequisite,
)
from app.repositories.candidate_profile import CandidateProfileRepository
from app.repositories.study_plan import (
    CatalogReferenceBatch,
    StudyPlanRepository,
)
from app.schemas.learning_content import validate_safe_text


class _UnsetType:
    pass


_UNSET = _UnsetType()

_ALLOWED_PLAN_TRANSITIONS: dict[StudyPlanStatus, frozenset[StudyPlanStatus]] = {
    StudyPlanStatus.ACTIVE: frozenset(
        {
            StudyPlanStatus.PAUSED,
            StudyPlanStatus.COMPLETED,
            StudyPlanStatus.ARCHIVED,
        }
    ),
    StudyPlanStatus.PAUSED: frozenset(
        {
            StudyPlanStatus.ACTIVE,
            StudyPlanStatus.COMPLETED,
            StudyPlanStatus.ARCHIVED,
        }
    ),
    StudyPlanStatus.COMPLETED: frozenset(
        {
            StudyPlanStatus.ACTIVE,
            StudyPlanStatus.ARCHIVED,
        }
    ),
    StudyPlanStatus.ARCHIVED: frozenset(),
}

_MUTABLE_PLAN_STATUSES: frozenset[StudyPlanStatus] = frozenset(
    {
        StudyPlanStatus.ACTIVE,
        StudyPlanStatus.PAUSED,
    }
)


# ==============================================================================
# Domain Exceptions & Enums
# ==============================================================================


class StudyPlanError(Exception):
    """Base exception for StudyPlanService operations."""


class StudyPlanProfileNotFoundError(StudyPlanError):
    """Raised when the authenticated user has no CandidateProfile."""


class StudyPlanNotFoundError(StudyPlanError):
    """Raised when a StudyPlan does not exist or is not owned by the candidate."""


class StudyPlanTopicNotFoundError(StudyPlanError):
    """Raised when a StudyPlanTopic does not exist in the candidate's plan."""


class PlannedActivityNotFoundError(StudyPlanError):
    """Raised when a PlannedActivity does not exist in the candidate's plan."""


class StudyPlanTopicCatalogNotFoundError(StudyPlanError):
    """Raised when a taxonomy Topic is missing or inactive."""


class PlannedActivityReferenceNotFoundError(StudyPlanError):
    """Raised when a referenced catalog record does not exist."""


class StudyPlanValidationError(StudyPlanError):
    """Raised when input fields, catalog eligibility, or reorder sets are invalid."""


class StudyPlanStateError(StudyPlanError):
    """Raised when a lifecycle transition or mutation violates plan state rules."""


class StudyPlanConflictError(StudyPlanError):
    """Raised on duplicate (study_plan_id, topic_id) conflicts."""


class PrerequisiteAdvisorySeverity(enum.StrEnum):
    WARNING = "WARNING"
    INFO = "INFO"


class PrerequisiteAdvisoryCode(enum.StrEnum):
    MISSING_REQUIRED_PREREQUISITE = "MISSING_REQUIRED_PREREQUISITE"
    PREREQUISITE_SCHEDULED_AFTER_DEPENDENT = "PREREQUISITE_SCHEDULED_AFTER_DEPENDENT"
    MISSING_RECOMMENDED_PREREQUISITE = "MISSING_RECOMMENDED_PREREQUISITE"
    RECOMMENDED_PREREQUISITE_SCHEDULED_AFTER = (
        "RECOMMENDED_PREREQUISITE_SCHEDULED_AFTER"
    )


# ==============================================================================
# Candidate-Safe Domain Views
# ==============================================================================


@dataclass(frozen=True)
class PlannedActivityCatalogSummaryView:
    """Candidate-safe metadata for a planned activity's catalog reference."""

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


@dataclass(frozen=True)
class PlannedActivityView:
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


@dataclass(frozen=True)
class PrerequisiteAdvisoryView:
    study_plan_topic_id: uuid.UUID
    topic_id: uuid.UUID
    prerequisite_topic_id: uuid.UUID
    prerequisite_topic_identifier: str
    prerequisite_topic_name: str
    relationship_type: PrerequisiteType
    severity: PrerequisiteAdvisorySeverity
    advisory_code: PrerequisiteAdvisoryCode
    message: str


@dataclass(frozen=True)
class StudyPlanTopicView:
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
    activities: list[PlannedActivityView]


@dataclass(frozen=True)
class StudyPlanSummaryView:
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


@dataclass(frozen=True)
class StudyPlanView:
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
    topics: list[StudyPlanTopicView]
    prerequisite_advisories: list[PrerequisiteAdvisoryView]


# ==============================================================================
# Service Implementation
# ==============================================================================


class StudyPlanService:
    """
    Candidate-scoped domain service for study plan lifecycle, topic organization,
    and weekly planned activities.

    Invariants:
    - Service owns all transaction boundaries (commit/rollback).
    - Lock order: CandidateProfile lookup -> StudyPlan FOR UPDATE -> child records.
    - New activities require active, latest PUBLISHED catalog items matching the
      parent topic; existing historical references are preserved verbatim.
    - Prerequisite checks emit advisories only without blocking candidate planning.
    - Completely isolated from formal assessments, EvidenceItems, VerificationResults,
      CandidateSkills, and PracticeAttempt/PracticeSession records.
    """

    def __init__(self, db: Session) -> None:
        self.db = db
        self.repo = StudyPlanRepository(db)
        self.profile_repo = CandidateProfileRepository(db)

    # --------------------------------------------------------------------------
    # Study Plan Lifecycle
    # --------------------------------------------------------------------------

    def create_plan(
        self,
        user_id: uuid.UUID,
        *,
        title: str,
        description: str | None = None,
        start_date: date | None = None,
        target_date: date | None = None,
        weekly_study_minutes: int | None = None,
    ) -> StudyPlanView:
        profile = self._require_profile(user_id)
        cleaned_title = self._validate_title(title)
        cleaned_desc = self._validate_description(description)
        self._validate_weekly_minutes(weekly_study_minutes)

        now = datetime.now(UTC)
        plan = StudyPlan(
            candidate_profile_id=profile.id,
            title=cleaned_title,
            description=cleaned_desc,
            start_date=start_date if start_date is not None else now.date(),
            target_date=target_date,
            weekly_study_minutes=weekly_study_minutes,
            status=StudyPlanStatus.ACTIVE,
            created_at=now,
            updated_at=now,
        )
        try:
            self.repo.add_plan(plan)
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        loaded = self.repo.get_candidate_plan(
            plan.id, profile.id, include_children=True
        )
        assert loaded is not None
        return self._build_plan_view(loaded)

    def get_plan(self, user_id: uuid.UUID, plan_id: uuid.UUID) -> StudyPlanView:
        profile = self._require_profile(user_id)
        plan = self.repo.get_candidate_plan(plan_id, profile.id, include_children=True)
        if plan is None:
            raise StudyPlanNotFoundError("Study plan not found.")
        return self._build_plan_view(plan)

    def list_plans(
        self,
        user_id: uuid.UUID,
        *,
        status: StudyPlanStatus | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[StudyPlanSummaryView], int]:
        if limit < 1 or limit > 100:
            raise StudyPlanValidationError("limit must be between 1 and 100.")
        if offset < 0:
            raise StudyPlanValidationError("offset must be non-negative.")

        profile = self._require_profile(user_id)
        plans, total = self.repo.list_candidate_plans(
            profile.id,
            status=status,
            limit=limit,
            offset=offset,
        )
        return [self._to_summary_view(p) for p in plans], total

    def update_plan(
        self,
        user_id: uuid.UUID,
        plan_id: uuid.UUID,
        *,
        title: str | _UnsetType = _UNSET,
        description: str | None | _UnsetType = _UNSET,
        start_date: date | _UnsetType = _UNSET,
        target_date: date | None | _UnsetType = _UNSET,
        weekly_study_minutes: int | None | _UnsetType = _UNSET,
    ) -> StudyPlanView:
        profile = self._require_profile(user_id)
        try:
            plan = self._lock_mutable_plan(plan_id, profile.id)

            if not isinstance(title, _UnsetType):
                plan.title = self._validate_title(title)
            if not isinstance(description, _UnsetType):
                plan.description = self._validate_description(description)
            if not isinstance(start_date, _UnsetType):
                plan.start_date = start_date
            if not isinstance(target_date, _UnsetType):
                plan.target_date = target_date
            if not isinstance(weekly_study_minutes, _UnsetType):
                self._validate_weekly_minutes(weekly_study_minutes)
                plan.weekly_study_minutes = weekly_study_minutes

            plan.updated_at = datetime.now(UTC)
            self.db.flush()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        loaded = self.repo.get_candidate_plan(
            plan.id, profile.id, include_children=True
        )
        assert loaded is not None
        return self._build_plan_view(loaded)

    def pause_plan(self, user_id: uuid.UUID, plan_id: uuid.UUID) -> StudyPlanView:
        return self._transition_plan_status(user_id, plan_id, StudyPlanStatus.PAUSED)

    def resume_plan(self, user_id: uuid.UUID, plan_id: uuid.UUID) -> StudyPlanView:
        profile = self._require_profile(user_id)
        try:
            plan = self._lock_plan(plan_id, profile.id)
            if plan.status != StudyPlanStatus.PAUSED:
                raise StudyPlanStateError(
                    f"Cannot resume study plan in '{plan.status.value}' status."
                )
            plan.status = StudyPlanStatus.ACTIVE
            plan.updated_at = datetime.now(UTC)
            self.db.flush()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        loaded = self.repo.get_candidate_plan(
            plan.id, profile.id, include_children=True
        )
        assert loaded is not None
        return self._build_plan_view(loaded)

    def reopen_plan(self, user_id: uuid.UUID, plan_id: uuid.UUID) -> StudyPlanView:
        profile = self._require_profile(user_id)
        try:
            plan = self._lock_plan(plan_id, profile.id)
            if plan.status != StudyPlanStatus.COMPLETED:
                raise StudyPlanStateError(
                    f"Cannot reopen study plan in '{plan.status.value}' status."
                )
            plan.status = StudyPlanStatus.ACTIVE
            plan.updated_at = datetime.now(UTC)
            self.db.flush()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        loaded = self.repo.get_candidate_plan(
            plan.id, profile.id, include_children=True
        )
        assert loaded is not None
        return self._build_plan_view(loaded)

    def complete_plan(self, user_id: uuid.UUID, plan_id: uuid.UUID) -> StudyPlanView:
        return self._transition_plan_status(user_id, plan_id, StudyPlanStatus.COMPLETED)

    def archive_plan(self, user_id: uuid.UUID, plan_id: uuid.UUID) -> StudyPlanView:
        return self._transition_plan_status(user_id, plan_id, StudyPlanStatus.ARCHIVED)

    def _transition_plan_status(
        self,
        user_id: uuid.UUID,
        plan_id: uuid.UUID,
        target_status: StudyPlanStatus,
    ) -> StudyPlanView:
        profile = self._require_profile(user_id)
        try:
            plan = self._lock_plan(plan_id, profile.id)
            allowed = _ALLOWED_PLAN_TRANSITIONS[plan.status]
            if target_status not in allowed:
                raise StudyPlanStateError(
                    f"Cannot transition study plan from '{plan.status.value}' to '{target_status.value}'."
                )
            plan.status = target_status
            plan.updated_at = datetime.now(UTC)
            self.db.flush()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        loaded = self.repo.get_candidate_plan(
            plan.id, profile.id, include_children=True
        )
        assert loaded is not None
        return self._build_plan_view(loaded)

    # --------------------------------------------------------------------------
    # Plan Topic Management
    # --------------------------------------------------------------------------

    def add_topic(
        self,
        user_id: uuid.UUID,
        plan_id: uuid.UUID,
        *,
        topic_id: uuid.UUID,
        order_index: int | None = None,
    ) -> StudyPlanTopicView:
        profile = self._require_profile(user_id)
        try:
            plan = self._lock_mutable_plan(plan_id, profile.id)
            self._validate_active_topic(topic_id)

            if order_index is not None and order_index < 0:
                raise StudyPlanValidationError("order_index must be non-negative.")

            if order_index is None:
                max_order = self.db.execute(
                    select(func.max(StudyPlanTopic.order_index)).where(
                        StudyPlanTopic.study_plan_id == plan.id
                    )
                ).scalar_one()
                resolved_order = 0 if max_order is None else int(max_order) + 1
            else:
                resolved_order = order_index

            now = datetime.now(UTC)
            plan_topic = StudyPlanTopic(
                study_plan_id=plan.id,
                topic_id=topic_id,
                order_index=resolved_order,
                status=StudyPlanTopicStatus.NOT_STARTED,
                created_at=now,
                updated_at=now,
            )
            try:
                self.repo.add_plan_topic(plan_topic)
                plan.updated_at = now
                self.db.flush()
                self.db.commit()
            except IntegrityError as exc:
                self.db.rollback()
                if self._is_duplicate_plan_topic_conflict(exc):
                    raise StudyPlanConflictError(
                        "Topic is already present in this study plan."
                    ) from exc
                raise
        except Exception:
            self.db.rollback()
            raise

        loaded = self.repo.get_plan_topic(
            plan_id, plan_topic.id, profile.id, include_activities=True
        )
        assert loaded is not None
        return self._build_topic_view(loaded, batch=None)

    def update_topic(
        self,
        user_id: uuid.UUID,
        plan_id: uuid.UUID,
        plan_topic_id: uuid.UUID,
        *,
        status: StudyPlanTopicStatus | _UnsetType = _UNSET,
        order_index: int | _UnsetType = _UNSET,
    ) -> StudyPlanTopicView:
        profile = self._require_profile(user_id)
        try:
            plan = self._lock_mutable_plan(plan_id, profile.id)
            plan_topic = self.repo.get_plan_topic(
                plan.id, plan_topic_id, profile.id, for_update=True
            )
            if plan_topic is None:
                raise StudyPlanTopicNotFoundError("Study plan topic not found.")

            now = datetime.now(UTC)
            if not isinstance(status, _UnsetType):
                plan_topic.status = status
            if not isinstance(order_index, _UnsetType):
                if order_index < 0:
                    raise StudyPlanValidationError("order_index must be non-negative.")
                plan_topic.order_index = order_index

            plan_topic.updated_at = now
            plan.updated_at = now
            self.db.flush()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        loaded = self.repo.get_plan_topic(
            plan_id, plan_topic_id, profile.id, include_activities=True
        )
        assert loaded is not None
        batch = self._hydrate_activities_batch(loaded.activities)
        return self._build_topic_view(loaded, batch=batch)

    def reorder_topics(
        self,
        user_id: uuid.UUID,
        plan_id: uuid.UUID,
        ordered_plan_topic_ids: Sequence[uuid.UUID],
    ) -> StudyPlanView:
        profile = self._require_profile(user_id)
        try:
            plan = self._lock_mutable_plan(plan_id, profile.id)
            existing_topics = list(
                self.db.execute(
                    select(StudyPlanTopic).where(
                        StudyPlanTopic.study_plan_id == plan.id
                    )
                )
                .scalars()
                .all()
            )

            if len(ordered_plan_topic_ids) != len(set(ordered_plan_topic_ids)):
                raise StudyPlanValidationError(
                    "Duplicate study_plan_topic_id values are not allowed."
                )

            existing_by_id = {t.id: t for t in existing_topics}
            if set(ordered_plan_topic_ids) != set(existing_by_id.keys()):
                raise StudyPlanValidationError(
                    "ordered_plan_topic_ids must contain every topic in the study plan exactly once."
                )

            now = datetime.now(UTC)
            for idx, pt_id in enumerate(ordered_plan_topic_ids):
                pt = existing_by_id[pt_id]
                pt.order_index = idx
                pt.updated_at = now

            plan.updated_at = now
            self.db.flush()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        loaded = self.repo.get_candidate_plan(
            plan.id, profile.id, include_children=True
        )
        assert loaded is not None
        return self._build_plan_view(loaded)

    def remove_topic(
        self,
        user_id: uuid.UUID,
        plan_id: uuid.UUID,
        plan_topic_id: uuid.UUID,
    ) -> None:
        profile = self._require_profile(user_id)
        try:
            plan = self._lock_mutable_plan(plan_id, profile.id)
            plan_topic = self.repo.get_plan_topic(
                plan.id, plan_topic_id, profile.id, for_update=True
            )
            if plan_topic is None:
                raise StudyPlanTopicNotFoundError("Study plan topic not found.")

            self.repo.delete_plan_topic(plan_topic)
            plan.updated_at = datetime.now(UTC)
            self.db.flush()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

    # --------------------------------------------------------------------------
    # Planned Activity Management
    # --------------------------------------------------------------------------

    def add_activity(
        self,
        user_id: uuid.UUID,
        plan_id: uuid.UUID,
        plan_topic_id: uuid.UUID,
        *,
        activity_type: PlannedActivityType,
        activity_reference_id: uuid.UUID,
        week_number: int,
        estimated_minutes: int | None = None,
    ) -> PlannedActivityView:
        profile = self._require_profile(user_id)
        try:
            plan = self._lock_mutable_plan(plan_id, profile.id)
            plan_topic = self.repo.get_plan_topic(
                plan.id, plan_topic_id, profile.id, for_update=True
            )
            if plan_topic is None:
                raise StudyPlanTopicNotFoundError("Study plan topic not found.")

            if week_number < 1:
                raise StudyPlanValidationError("week_number must be at least 1.")
            if estimated_minutes is not None and estimated_minutes <= 0:
                raise StudyPlanValidationError("estimated_minutes must be positive.")

            batch = self._validate_new_activity_reference(
                activity_type=activity_type,
                activity_reference_id=activity_reference_id,
                topic_id=plan_topic.topic_id,
            )

            now = datetime.now(UTC)
            activity = PlannedActivity(
                study_plan_topic_id=plan_topic.id,
                activity_type=activity_type,
                activity_reference_id=activity_reference_id,
                week_number=week_number,
                estimated_minutes=estimated_minutes,
                status=PlannedActivityStatus.PLANNED,
                candidate_completed_at=None,
                created_at=now,
                updated_at=now,
            )
            self.repo.add_activity(activity)
            plan_topic.updated_at = now
            plan.updated_at = now
            self.db.flush()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return self._to_activity_view(activity, batch)

    def update_activity(
        self,
        user_id: uuid.UUID,
        plan_id: uuid.UUID,
        activity_id: uuid.UUID,
        *,
        week_number: int | _UnsetType = _UNSET,
        estimated_minutes: int | None | _UnsetType = _UNSET,
        status: PlannedActivityStatus | _UnsetType = _UNSET,
    ) -> PlannedActivityView:
        profile = self._require_profile(user_id)
        try:
            plan = self._lock_mutable_plan(plan_id, profile.id)
            activity = self.repo.get_activity(
                plan.id, activity_id, profile.id, for_update=True
            )
            if activity is None:
                raise PlannedActivityNotFoundError("Planned activity not found.")

            if not isinstance(week_number, _UnsetType):
                if week_number < 1:
                    raise StudyPlanValidationError("week_number must be at least 1.")
                activity.week_number = week_number

            if not isinstance(estimated_minutes, _UnsetType):
                if estimated_minutes is not None and estimated_minutes <= 0:
                    raise StudyPlanValidationError(
                        "estimated_minutes must be positive."
                    )
                activity.estimated_minutes = estimated_minutes

            if not isinstance(status, _UnsetType):
                activity.status = status

            now = datetime.now(UTC)
            activity.updated_at = now
            plan.updated_at = now
            self.db.flush()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        batch = self._hydrate_activities_batch([activity])
        return self._to_activity_view(activity, batch)

    def set_activity_completion(
        self,
        user_id: uuid.UUID,
        plan_id: uuid.UUID,
        activity_id: uuid.UUID,
        *,
        completed: bool,
    ) -> PlannedActivityView:
        profile = self._require_profile(user_id)
        try:
            plan = self._lock_mutable_plan(plan_id, profile.id)
            activity = self.repo.get_activity(
                plan.id, activity_id, profile.id, for_update=True
            )
            if activity is None:
                raise PlannedActivityNotFoundError("Planned activity not found.")

            now = datetime.now(UTC)
            activity.candidate_completed_at = now if completed else None
            activity.updated_at = now
            plan.updated_at = now
            self.db.flush()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        batch = self._hydrate_activities_batch([activity])
        return self._to_activity_view(activity, batch)

    def remove_activity(
        self,
        user_id: uuid.UUID,
        plan_id: uuid.UUID,
        activity_id: uuid.UUID,
    ) -> None:
        profile = self._require_profile(user_id)
        try:
            plan = self._lock_mutable_plan(plan_id, profile.id)
            activity = self.repo.get_activity(
                plan.id, activity_id, profile.id, for_update=True
            )
            if activity is None:
                raise PlannedActivityNotFoundError("Planned activity not found.")

            self.repo.delete_activity(activity)
            plan.updated_at = datetime.now(UTC)
            self.db.flush()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

    # --------------------------------------------------------------------------
    # Validation & Locking Helpers
    # --------------------------------------------------------------------------

    def _require_profile(self, user_id: uuid.UUID) -> CandidateProfile:
        profile = self.profile_repo.get_by_user_id(user_id)
        if profile is None:
            raise StudyPlanProfileNotFoundError("Candidate profile not found.")
        return profile

    def _lock_plan(self, plan_id: uuid.UUID, profile_id: uuid.UUID) -> StudyPlan:
        plan = self.repo.get_candidate_plan(plan_id, profile_id, for_update=True)
        if plan is None:
            raise StudyPlanNotFoundError("Study plan not found.")
        return plan

    def _lock_mutable_plan(
        self, plan_id: uuid.UUID, profile_id: uuid.UUID
    ) -> StudyPlan:
        plan = self._lock_plan(plan_id, profile_id)
        if plan.status not in _MUTABLE_PLAN_STATUSES:
            raise StudyPlanStateError(
                f"Study plan in '{plan.status.value}' status is read-only."
            )
        return plan

    @staticmethod
    def _validate_title(title: str) -> str:
        try:
            return validate_safe_text(
                title, field_name="title", allow_newlines=False, max_utf8_bytes=255
            )
        except ValueError as exc:
            raise StudyPlanValidationError(str(exc)) from exc

    @staticmethod
    def _validate_description(description: str | None) -> str | None:
        if description is None:
            return None
        try:
            return validate_safe_text(
                description,
                field_name="description",
                allow_newlines=True,
                max_utf8_bytes=4096,
            )
        except ValueError as exc:
            raise StudyPlanValidationError(str(exc)) from exc

    @staticmethod
    def _validate_weekly_minutes(weekly_study_minutes: int | None) -> None:
        if weekly_study_minutes is not None and weekly_study_minutes <= 0:
            raise StudyPlanValidationError("weekly_study_minutes must be positive.")

    def _validate_active_topics(self, topic_ids: Collection[uuid.UUID]) -> None:
        unique_ids = list(dict.fromkeys(topic_ids))
        if not unique_ids:
            return
        found_ids = set(
            self.db.execute(
                select(Topic.id)
                .join(Subject, Subject.id == Topic.subject_id)
                .where(
                    Topic.id.in_(unique_ids),
                    Topic.is_active.is_(True),
                    Subject.is_active.is_(True),
                )
            )
            .scalars()
            .all()
        )
        if len(found_ids) != len(unique_ids):
            raise StudyPlanTopicCatalogNotFoundError(
                "Topic not found or inactive in taxonomy."
            )

    def _validate_active_topic(self, topic_id: uuid.UUID) -> None:
        self._validate_active_topics([topic_id])

    @staticmethod
    def _is_duplicate_plan_topic_conflict(exc: IntegrityError) -> bool:
        """
        Determine if an IntegrityError was caused by violating the
        uq_study_plan_topics_plan_topic unique constraint on (study_plan_id, topic_id).
        """
        err_msg = str(getattr(exc, "orig", exc)).lower()
        if "uq_study_plan_topics_plan_topic" in err_msg:
            return True
        if (
            "unique constraint failed" in err_msg
            and "study_plan_topics.study_plan_id" in err_msg
            and "study_plan_topics.topic_id" in err_msg
        ):
            return True
        return False

    def _validate_active_learning_objective(
        self, learning_objective_id: uuid.UUID | None, *, topic_id: uuid.UUID
    ) -> None:
        if learning_objective_id is None:
            return
        found = self.db.execute(
            select(LearningObjective.id).where(
                LearningObjective.id == learning_objective_id,
                LearningObjective.is_active.is_(True),
                LearningObjective.topic_id == topic_id,
            )
        ).scalar_one_or_none()
        if found is None:
            raise StudyPlanValidationError(
                "Catalog item is linked to a missing, inactive, or mismatched learning objective."
            )

    def _validate_new_activity_reference(
        self,
        *,
        activity_type: PlannedActivityType,
        activity_reference_id: uuid.UUID,
        topic_id: uuid.UUID,
    ) -> CatalogReferenceBatch:
        if activity_type == PlannedActivityType.STUDY_MATERIAL:
            batch = self.repo.fetch_catalog_references_batch(
                study_material_ids=[activity_reference_id]
            )
            sm = batch.study_materials.get(activity_reference_id)
            if sm is None:
                raise PlannedActivityReferenceNotFoundError("StudyMaterial not found.")
            if sm.status != ContentStatus.PUBLISHED:
                raise StudyPlanValidationError(
                    "StudyMaterial must be PUBLISHED to be added to a study plan."
                )
            if sm.topic_id != topic_id:
                raise StudyPlanValidationError(
                    "StudyMaterial does not belong to the parent StudyPlanTopic."
                )
            self._validate_active_topic(sm.topic_id)
            self._validate_active_learning_objective(
                sm.learning_objective_id, topic_id=sm.topic_id
            )
            max_pub = self.db.execute(
                select(func.max(StudyMaterial.version)).where(
                    StudyMaterial.identifier == sm.identifier,
                    StudyMaterial.status == ContentStatus.PUBLISHED,
                )
            ).scalar_one()
            if max_pub is None or sm.version != int(max_pub):
                raise StudyPlanValidationError(
                    "Only the latest PUBLISHED version of a StudyMaterial can be added."
                )
            return batch

        if activity_type == PlannedActivityType.PRACTICE_ITEM:
            batch = self.repo.fetch_catalog_references_batch(
                practice_item_ids=[activity_reference_id]
            )
            pi = batch.practice_items.get(activity_reference_id)
            if pi is None:
                raise PlannedActivityReferenceNotFoundError("PracticeItem not found.")
            if pi.status != ContentStatus.PUBLISHED:
                raise StudyPlanValidationError(
                    "PracticeItem must be PUBLISHED to be added to a study plan."
                )
            if pi.topic_id != topic_id:
                raise StudyPlanValidationError(
                    "PracticeItem does not belong to the parent StudyPlanTopic."
                )
            self._validate_active_topic(pi.topic_id)
            self._validate_active_learning_objective(
                pi.learning_objective_id, topic_id=pi.topic_id
            )
            max_pub = self.db.execute(
                select(func.max(PracticeItem.version)).where(
                    PracticeItem.identifier == pi.identifier,
                    PracticeItem.status == ContentStatus.PUBLISHED,
                )
            ).scalar_one()
            if max_pub is None or pi.version != int(max_pub):
                raise StudyPlanValidationError(
                    "Only the latest PUBLISHED version of a PracticeItem can be added."
                )
            return batch

        # EXTERNAL_RESOURCE
        batch = self.repo.fetch_catalog_references_batch(
            external_resource_ids=[activity_reference_id]
        )
        er = batch.external_resources.get(activity_reference_id)
        if er is None:
            raise PlannedActivityReferenceNotFoundError("ExternalResource not found.")
        if er.status != ContentStatus.PUBLISHED:
            raise StudyPlanValidationError(
                "ExternalResource must be PUBLISHED to be added to a study plan."
            )
        if er.availability_status == ResourceAvailabilityStatus.UNAVAILABLE:
            raise StudyPlanValidationError(
                "UNAVAILABLE ExternalResource cannot be added to a study plan."
            )
        if topic_id not in er.topic_ids:
            raise StudyPlanValidationError(
                "ExternalResource is not associated with the parent StudyPlanTopic."
            )
        self._validate_active_topic(topic_id)
        active_link = self.db.execute(
            select(ExternalResourceTopic.id)
            .outerjoin(
                LearningObjective,
                LearningObjective.id == ExternalResourceTopic.learning_objective_id,
            )
            .where(
                ExternalResourceTopic.external_resource_id == activity_reference_id,
                ExternalResourceTopic.topic_id == topic_id,
                or_(
                    ExternalResourceTopic.learning_objective_id.is_(None),
                    and_(
                        LearningObjective.is_active.is_(True),
                        LearningObjective.topic_id == ExternalResourceTopic.topic_id,
                    ),
                ),
            )
        ).first()
        if active_link is None:
            raise StudyPlanValidationError(
                "ExternalResource link for this topic has a missing, inactive, or mismatched learning objective."
            )
        return batch

    # --------------------------------------------------------------------------
    # View Assembly & Prerequisite Advisories (Batched, No N+1)
    # --------------------------------------------------------------------------

    def _hydrate_activities_batch(
        self, activities: Sequence[PlannedActivity]
    ) -> CatalogReferenceBatch:
        sm_ids: list[uuid.UUID] = []
        er_ids: list[uuid.UUID] = []
        pi_ids: list[uuid.UUID] = []
        for act in activities:
            if act.activity_type == PlannedActivityType.STUDY_MATERIAL:
                sm_ids.append(act.activity_reference_id)
            elif act.activity_type == PlannedActivityType.EXTERNAL_RESOURCE:
                er_ids.append(act.activity_reference_id)
            else:
                pi_ids.append(act.activity_reference_id)
        return self.repo.fetch_catalog_references_batch(
            study_material_ids=sm_ids,
            external_resource_ids=er_ids,
            practice_item_ids=pi_ids,
        )

    def _build_plan_view(self, plan: StudyPlan) -> StudyPlanView:
        all_activities = [act for spt in plan.topics for act in spt.activities]
        batch = self._hydrate_activities_batch(all_activities)
        topic_views = [self._build_topic_view(spt, batch=batch) for spt in plan.topics]
        advisories = self._build_prerequisite_advisories(plan.topics)

        return StudyPlanView(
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
            topics=topic_views,
            prerequisite_advisories=advisories,
        )

    def _build_topic_view(
        self,
        plan_topic: StudyPlanTopic,
        *,
        batch: CatalogReferenceBatch | None,
    ) -> StudyPlanTopicView:
        resolved_batch = (
            batch
            if batch is not None
            else self._hydrate_activities_batch(plan_topic.activities)
        )
        return StudyPlanTopicView(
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
            activities=[
                self._to_activity_view(act, resolved_batch)
                for act in plan_topic.activities
            ],
        )

    def _build_prerequisite_advisories(
        self, plan_topics: Sequence[StudyPlanTopic]
    ) -> list[PrerequisiteAdvisoryView]:
        if not plan_topics:
            return []

        topic_ids = [spt.topic_id for spt in plan_topics]
        spt_by_topic_id = {spt.topic_id: spt for spt in plan_topics}
        min_week_by_topic_id: dict[uuid.UUID, int | None] = {
            spt.topic_id: (
                min(act.week_number for act in spt.activities)
                if spt.activities
                else None
            )
            for spt in plan_topics
        }

        prereq_rows = self.db.execute(
            select(
                TopicPrerequisite.topic_id,
                TopicPrerequisite.prerequisite_topic_id,
                TopicPrerequisite.relationship_type,
                Topic.identifier.label("prereq_identifier"),
                Topic.name.label("prereq_name"),
            )
            .join(Topic, Topic.id == TopicPrerequisite.prerequisite_topic_id)
            .where(TopicPrerequisite.topic_id.in_(topic_ids))
            .order_by(Topic.identifier.asc(), Topic.id.asc())
        ).all()

        advisories: list[PrerequisiteAdvisoryView] = []
        for spt in sorted(plan_topics, key=lambda t: (t.order_index, str(t.id))):
            dep_week = min_week_by_topic_id[spt.topic_id]
            for pr in prereq_rows:
                if pr.topic_id != spt.topic_id:
                    continue
                prereq_spt = spt_by_topic_id.get(pr.prerequisite_topic_id)
                is_required = pr.relationship_type == PrerequisiteType.REQUIRED

                if prereq_spt is None:
                    advisories.append(
                        PrerequisiteAdvisoryView(
                            study_plan_topic_id=spt.id,
                            topic_id=spt.topic_id,
                            prerequisite_topic_id=pr.prerequisite_topic_id,
                            prerequisite_topic_identifier=pr.prereq_identifier,
                            prerequisite_topic_name=pr.prereq_name,
                            relationship_type=pr.relationship_type,
                            severity=(
                                PrerequisiteAdvisorySeverity.WARNING
                                if is_required
                                else PrerequisiteAdvisorySeverity.INFO
                            ),
                            advisory_code=(
                                PrerequisiteAdvisoryCode.MISSING_REQUIRED_PREREQUISITE
                                if is_required
                                else PrerequisiteAdvisoryCode.MISSING_RECOMMENDED_PREREQUISITE
                            ),
                            message=(
                                f"'{pr.prereq_name}' is a {'required' if is_required else 'recommended'} "
                                f"prerequisite for '{spt.topic.name}' and is not in this study plan."
                            ),
                        )
                    )
                    continue

                prereq_week = min_week_by_topic_id[pr.prerequisite_topic_id]
                out_of_order = prereq_spt.order_index > spt.order_index or (
                    prereq_week is not None
                    and dep_week is not None
                    and prereq_week > dep_week
                )
                if out_of_order:
                    advisories.append(
                        PrerequisiteAdvisoryView(
                            study_plan_topic_id=spt.id,
                            topic_id=spt.topic_id,
                            prerequisite_topic_id=pr.prerequisite_topic_id,
                            prerequisite_topic_identifier=pr.prereq_identifier,
                            prerequisite_topic_name=pr.prereq_name,
                            relationship_type=pr.relationship_type,
                            severity=(
                                PrerequisiteAdvisorySeverity.WARNING
                                if is_required
                                else PrerequisiteAdvisorySeverity.INFO
                            ),
                            advisory_code=(
                                PrerequisiteAdvisoryCode.PREREQUISITE_SCHEDULED_AFTER_DEPENDENT
                                if is_required
                                else PrerequisiteAdvisoryCode.RECOMMENDED_PREREQUISITE_SCHEDULED_AFTER
                            ),
                            message=(
                                f"'{pr.prereq_name}' is a {'required' if is_required else 'recommended'} "
                                f"prerequisite for '{spt.topic.name}' but is scheduled after it."
                            ),
                        )
                    )

        advisories.sort(
            key=lambda a: (
                spt_by_topic_id[a.topic_id].order_index,
                0 if a.severity == PrerequisiteAdvisorySeverity.WARNING else 1,
                a.prerequisite_topic_identifier,
                str(a.prerequisite_topic_id),
            )
        )
        return advisories

    @staticmethod
    def _to_summary_view(plan: StudyPlan) -> StudyPlanSummaryView:
        return StudyPlanSummaryView(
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
        )

    @staticmethod
    def _to_activity_view(
        act: PlannedActivity, batch: CatalogReferenceBatch
    ) -> PlannedActivityView:
        if act.activity_type == PlannedActivityType.STUDY_MATERIAL:
            sm = batch.study_materials.get(act.activity_reference_id)
            summary = (
                PlannedActivityCatalogSummaryView(
                    is_available=True,
                    title=sm.title,
                    status=sm.status,
                    version=sm.version,
                    material_type=sm.material_type,
                    difficulty=sm.difficulty,
                    estimated_minutes=sm.estimated_minutes,
                )
                if sm is not None
                else PlannedActivityCatalogSummaryView(is_available=False)
            )
        elif act.activity_type == PlannedActivityType.EXTERNAL_RESOURCE:
            er = batch.external_resources.get(act.activity_reference_id)
            summary = (
                PlannedActivityCatalogSummaryView(
                    is_available=True,
                    title=er.title,
                    status=er.status,
                    availability_status=er.availability_status,
                    url=er.url,
                    provider=er.provider,
                    difficulty=er.difficulty,
                )
                if er is not None
                else PlannedActivityCatalogSummaryView(is_available=False)
            )
        else:
            pi = batch.practice_items.get(act.activity_reference_id)
            summary = (
                PlannedActivityCatalogSummaryView(
                    is_available=True,
                    title=pi.title,
                    status=pi.status,
                    version=pi.version,
                    question_type=pi.question_type,
                    difficulty=pi.difficulty,
                    estimated_minutes=pi.estimated_minutes,
                )
                if pi is not None
                else PlannedActivityCatalogSummaryView(is_available=False)
            )

        return PlannedActivityView(
            id=act.id,
            study_plan_topic_id=act.study_plan_topic_id,
            activity_type=act.activity_type,
            activity_reference_id=act.activity_reference_id,
            week_number=act.week_number,
            estimated_minutes=act.estimated_minutes,
            status=act.status,
            candidate_completed_at=act.candidate_completed_at,
            created_at=act.created_at,
            updated_at=act.updated_at,
            catalog_summary=summary,
        )
