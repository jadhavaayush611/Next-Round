import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, cast, delete, func, select, update
from sqlalchemy.orm import Session, joinedload, selectinload

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.evaluation import (
    CriterionEvaluation,
    EvaluationRun,
    EvaluationRunStatus,
    ManualCriterionReview,
    ManualReview,
    ManualReviewStatus,
    ReviewAssignmentStatus,
    TaskEvaluation,
)
from app.models.evaluation_rubric import EvaluationMode
from app.repositories.base import BaseRepository


def _extract_valid_criterion_ids(criteria_snapshot: Any) -> set[str]:
    """Extracts non-empty string criterion IDs from a rubric criteria snapshot."""
    if not isinstance(criteria_snapshot, list):
        return set()
    result: set[str] = set()
    for item in criteria_snapshot:
        if isinstance(item, dict):
            cid = item.get("criterion_id") or item.get("id")
            if cid and isinstance(cid, str):
                result.add(cid)
    return result


class EvaluationRunRepository(BaseRepository[EvaluationRun]):
    """
    Repository for managing EvaluationRun lifecycle, worker lease fencing,
    and durable transactional queue operations.
    """

    FENCED_FIELDS: frozenset[str] = frozenset(
        {
            "status",
            "worker_id",
            "lease_token",
            "lease_expires_at",
            "delivery_attempts",
            "backoff_until",
            "error_message",
            "error_details",
            "started_at",
            "completed_at",
        }
    )

    def __init__(self, db: Session):
        super().__init__(EvaluationRun, db)

    def update(self, db_obj: EvaluationRun, obj_in: dict[str, Any]) -> EvaluationRun:
        """
        Generic update override that enforces worker lease fencing.
        Rejects modifications to worker-owned lifecycle state or lease fields.
        """
        violating_fields = set(obj_in.keys()) & self.FENCED_FIELDS
        if violating_fields:
            raise ValueError(
                f"Generic update cannot modify worker-fenced fields: {sorted(violating_fields)}. "
                "Use fenced lifecycle operations instead."
            )
        return super().update(db_obj, obj_in)

    def _apply_for_update(self, stmt: Any) -> Any:
        """Applies row-level FOR UPDATE locking on PostgreSQL."""
        bind = self.db.get_bind()
        if bind and bind.dialect.name == "postgresql":
            return stmt.with_for_update()
        return stmt

    def get_by_id(
        self, run_id: uuid.UUID, for_update: bool = False
    ) -> EvaluationRun | None:
        """Fetch evaluation run by primary key with optional locking."""
        stmt = (
            select(self.model)
            .options(selectinload(self.model.task_evaluations))
            .where(self.model.id == run_id)
        )
        if for_update:
            stmt = self._apply_for_update(stmt)
        return self.db.execute(stmt).scalar_one_or_none()

    def get_latest_run_for_attempt(self, attempt_id: uuid.UUID) -> EvaluationRun | None:
        """Fetch the most recent evaluation run for an assessment attempt."""
        stmt = (
            select(self.model)
            .options(selectinload(self.model.task_evaluations))
            .where(self.model.attempt_id == attempt_id)
            .order_by(self.model.run_number.desc())
            .limit(1)
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_latest_run_with_details(
        self, attempt_id: uuid.UUID
    ) -> EvaluationRun | None:
        """Fetch the most recent evaluation run with full task, criterion, and review relationships loaded."""
        stmt = (
            select(self.model)
            .options(
                selectinload(self.model.task_evaluations).selectinload(
                    TaskEvaluation.criterion_evaluations
                ),
                selectinload(self.model.task_evaluations)
                .selectinload(TaskEvaluation.manual_reviews)
                .selectinload(ManualReview.criterion_reviews),
            )
            .where(self.model.attempt_id == attempt_id)
            .order_by(self.model.run_number.desc())
            .limit(1)
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def list_runs_for_attempt(self, attempt_id: uuid.UUID) -> Sequence[EvaluationRun]:
        """Fetch all evaluation runs for an attempt ordered chronologically."""
        stmt = (
            select(self.model)
            .options(selectinload(self.model.task_evaluations))
            .where(self.model.attempt_id == attempt_id)
            .order_by(self.model.run_number.asc())
        )
        return self.db.execute(stmt).scalars().all()

    def get_max_run_number(self, attempt_id: uuid.UUID) -> int:
        """Fetch the maximum run_number for an attempt (defaults to 0 if none exist)."""
        stmt = select(func.coalesce(func.max(self.model.run_number), 0)).where(
            self.model.attempt_id == attempt_id
        )
        return int(self.db.execute(stmt).scalar_one() or 0)

    def create_run(self, run: EvaluationRun) -> EvaluationRun:
        """
        Flushes a new EvaluationRun to the session without committing.
        Service layer owns transaction boundaries.
        """
        self.db.add(run)
        self.db.flush()
        return run

    def claim_run_for_worker(
        self,
        run_id: uuid.UUID,
        worker_id: str,
        lease_duration_seconds: int = 300,
    ) -> tuple[EvaluationRun | None, uuid.UUID | None]:
        """
        Claims or reclaims a run for an active worker, generating a brand new lease_token.
        Fencing invariant: Rotating the lease token invalidates any stale worker.
        """
        now = datetime.now(UTC)
        new_token = uuid.uuid4()
        lease_expires = now + timedelta(seconds=lease_duration_seconds)

        stmt = (
            update(self.model)
            .where(
                self.model.id == run_id,
                (
                    (self.model.status == EvaluationRunStatus.PENDING)
                    | (
                        (self.model.status == EvaluationRunStatus.RUNNING)
                        & (self.model.lease_expires_at < now)
                    )
                ),
                self.model.delivery_attempts < self.model.max_delivery_attempts,
            )
            .values(
                status=EvaluationRunStatus.RUNNING,
                worker_id=worker_id,
                lease_token=new_token,
                lease_expires_at=lease_expires,
                backoff_until=None,
                delivery_attempts=self.model.delivery_attempts + 1,
                started_at=func.coalesce(self.model.started_at, now),
                updated_at=now,
            )
            .execution_options(synchronize_session="fetch")
        )
        result = self.db.execute(stmt)
        self.db.flush()
        if getattr(result, "rowcount", 0) > 0:
            claimed_run = self.get_by_id(run_id)
            return claimed_run, new_token
        return None, None

    def poll_and_claim_next_run(
        self,
        worker_id: str,
        lease_duration_seconds: int = 300,
    ) -> tuple[EvaluationRun | None, uuid.UUID | None]:
        """
        Polls and claims the next eligible EvaluationRun in FIFO order.
        Eligible criteria:
        1. status = PENDING and (backoff_until IS NULL or backoff_until <= now)
           OR status = RUNNING and lease_expires_at < now (expired lease reclamation)
        2. delivery_attempts < max_delivery_attempts
        Ordered by created_at ASC.

        Concurrency:
        Under PostgreSQL, applies FOR UPDATE SKIP LOCKED on the candidate selection.
        Under SQLite, falls back to standard serialized query.
        """
        now = datetime.now(UTC)
        candidate_stmt = (
            select(self.model.id)
            .where(
                (
                    (self.model.status == EvaluationRunStatus.PENDING)
                    & (
                        (self.model.backoff_until.is_(None))
                        | (self.model.backoff_until <= now)
                    )
                )
                | (
                    (self.model.status == EvaluationRunStatus.RUNNING)
                    & (self.model.lease_expires_at < now)
                ),
                self.model.delivery_attempts < self.model.max_delivery_attempts,
            )
            .order_by(self.model.created_at.asc())
            .limit(1)
        )
        bind = self.db.get_bind()
        if bind and bind.dialect.name == "postgresql":
            candidate_stmt = candidate_stmt.with_for_update(skip_locked=True)

        candidate_id = self.db.execute(candidate_stmt).scalar_one_or_none()
        if not candidate_id:
            return None, None

        return self.claim_run_for_worker(
            candidate_id, worker_id, lease_duration_seconds=lease_duration_seconds
        )

    def renew_lease(
        self,
        run_id: uuid.UUID,
        lease_token: uuid.UUID,
        lease_duration_seconds: int = 300,
    ) -> bool:
        """
        Worker heartbeat: Extends lease_expires_at WITHOUT rotating lease_token.
        Fencing check: Predicates on matching lease_token and status=RUNNING.
        """
        now = datetime.now(UTC)
        new_expires = now + timedelta(seconds=lease_duration_seconds)

        stmt = (
            update(self.model)
            .where(
                self.model.id == run_id,
                self.model.lease_token == lease_token,
                self.model.status == EvaluationRunStatus.RUNNING,
            )
            .values(
                lease_expires_at=new_expires,
                updated_at=now,
            )
        )
        result = self.db.execute(stmt)
        self.db.flush()
        return bool(getattr(result, "rowcount", 0) > 0)

    def complete_run(
        self,
        run_id: uuid.UUID,
        lease_token: uuid.UUID,
        status: EvaluationRunStatus = EvaluationRunStatus.COMPLETED,
    ) -> bool:
        """
        Transitions run to COMPLETED or AWAITING_MANUAL_REVIEW.
        Fencing check: Fails if lease_token does not match.
        """
        now = datetime.now(UTC)
        stmt = (
            update(self.model)
            .where(
                self.model.id == run_id,
                self.model.lease_token == lease_token,
                self.model.status == EvaluationRunStatus.RUNNING,
            )
            .values(
                status=status,
                completed_at=now if status == EvaluationRunStatus.COMPLETED else None,
                lease_token=None,
                lease_expires_at=None,
                worker_id=None,
                updated_at=now,
            )
        )
        result = self.db.execute(stmt)
        self.db.flush()
        return bool(getattr(result, "rowcount", 0) > 0)

    def fail_run(
        self,
        run_id: uuid.UUID,
        lease_token: uuid.UUID,
        error_message: str,
        error_details: dict[str, Any] | None = None,
    ) -> bool:
        """
        Marks run as permanently FAILED.
        Fencing check: Fails if lease_token does not match.
        Resets parent attempt status from EVALUATING to SUBMITTED if and only if
        the run transition succeeds under the lease fence.
        """
        now = datetime.now(UTC)
        stmt = (
            update(self.model)
            .where(
                self.model.id == run_id,
                self.model.lease_token == lease_token,
                self.model.status == EvaluationRunStatus.RUNNING,
            )
            .values(
                status=EvaluationRunStatus.FAILED,
                error_message=error_message,
                error_details=error_details,
                completed_at=now,
                lease_token=None,
                lease_expires_at=None,
                worker_id=None,
                updated_at=now,
            )
            .returning(self.model.attempt_id)
        )
        attempt_id = self.db.execute(stmt).scalar_one_or_none()
        if attempt_id is None:
            return False

        # Reset parent attempt from EVALUATING back to SUBMITTED only when fenced transition succeeded
        self.db.execute(
            update(AssessmentAttempt)
            .where(
                AssessmentAttempt.id == attempt_id,
                AssessmentAttempt.status == AttemptStatus.EVALUATING,
            )
            .values(status=AttemptStatus.SUBMITTED, updated_at=now)
        )
        self.db.flush()
        return True

    def retry_run(
        self,
        run_id: uuid.UUID,
        lease_token: uuid.UUID,
        backoff_seconds: int,
        error_message: str | None = None,
    ) -> bool:
        """
        Resets a transiently failed run to PENDING with exponential backoff if attempts remain.
        If delivery_attempts >= max_delivery_attempts, transitions directly to FAILED (terminal failure),
        preventing runs from becoming permanently stranded in PENDING.
        Fencing check: Predicates on matching lease_token and status=RUNNING.
        Resets parent attempt status from EVALUATING to SUBMITTED if and only if
        the run transition succeeds under the lease fence.
        """
        now = datetime.now(UTC)
        backoff_until = now + timedelta(seconds=backoff_seconds)
        is_exhausted = self.model.delivery_attempts >= self.model.max_delivery_attempts

        status_case = cast(
            case(
                (is_exhausted, EvaluationRunStatus.FAILED),
                else_=EvaluationRunStatus.PENDING,
            ),
            self.model.status.type,
        )
        completed_at_case = case(
            (is_exhausted, now),
            else_=None,
        )
        backoff_until_case = case(
            (is_exhausted, None),
            else_=backoff_until,
        )
        if error_message:
            error_msg_case = case(
                (
                    is_exhausted,
                    func.concat(
                        "Exhausted maximum delivery attempts: ",
                        error_message,
                    ),
                ),
                else_=error_message,
            )
        else:
            error_msg_case = case(
                (is_exhausted, "Exhausted maximum delivery attempts."),
                else_=None,
            )

        stmt = (
            update(self.model)
            .where(
                self.model.id == run_id,
                self.model.lease_token == lease_token,
                self.model.status == EvaluationRunStatus.RUNNING,
            )
            .values(
                status=status_case,
                backoff_until=backoff_until_case,
                completed_at=completed_at_case,
                lease_token=None,
                lease_expires_at=None,
                worker_id=None,
                error_message=error_msg_case,
                updated_at=now,
            )
            .returning(self.model.attempt_id)
        )
        attempt_id = self.db.execute(stmt).scalar_one_or_none()
        if attempt_id is None:
            return False

        # Reset parent attempt from EVALUATING back to SUBMITTED only when fenced transition succeeded
        self.db.execute(
            update(AssessmentAttempt)
            .where(
                AssessmentAttempt.id == attempt_id,
                AssessmentAttempt.status == AttemptStatus.EVALUATING,
            )
            .values(status=AttemptStatus.SUBMITTED, updated_at=now)
        )
        self.db.flush()
        return True

    def reap_stale_exhausted_runs(self) -> int:
        """
        Reaps abandoned runs that have exhausted delivery attempts:
        1. Runs in RUNNING whose leases expired and have delivery_attempts >= max_delivery_attempts.
        2. Runs in PENDING that have delivery_attempts >= max_delivery_attempts (safety net for stranded pending runs).
        Transitions them to FAILED, preventing permanently hung or unprocessable jobs.
        Resets parent attempts in EVALUATING back to SUBMITTED if and only if
        the run transition succeeds.
        """
        now = datetime.now(UTC)
        stmt = (
            update(self.model)
            .where(
                (
                    (self.model.status == EvaluationRunStatus.RUNNING)
                    & (self.model.lease_expires_at < now)
                    & (self.model.delivery_attempts >= self.model.max_delivery_attempts)
                )
                | (
                    (self.model.status == EvaluationRunStatus.PENDING)
                    & (self.model.delivery_attempts >= self.model.max_delivery_attempts)
                )
            )
            .values(
                status=EvaluationRunStatus.FAILED,
                error_message=case(
                    (
                        self.model.status == EvaluationRunStatus.RUNNING,
                        "Worker lease expired after exhausting all delivery attempts.",
                    ),
                    else_="Run exhausted all delivery attempts while pending.",
                ),
                completed_at=now,
                backoff_until=None,
                lease_token=None,
                lease_expires_at=None,
                worker_id=None,
                updated_at=now,
            )
            .returning(self.model.attempt_id)
        )
        reaped_attempt_ids = list(self.db.execute(stmt).scalars().all())
        if not reaped_attempt_ids:
            return 0

        # Reset parent attempts from EVALUATING back to SUBMITTED only for runs actually transitioned
        unique_attempt_ids = list(set(reaped_attempt_ids))
        self.db.execute(
            update(AssessmentAttempt)
            .where(
                AssessmentAttempt.id.in_(unique_attempt_ids),
                AssessmentAttempt.status == AttemptStatus.EVALUATING,
            )
            .values(status=AttemptStatus.SUBMITTED, updated_at=now)
        )
        self.db.flush()
        return len(reaped_attempt_ids)

    def persist_evaluation_results(
        self,
        run_id: uuid.UUID,
        lease_token: uuid.UUID,
        task_evaluations: Sequence[
            TaskEvaluation | tuple[TaskEvaluation, Sequence[CriterionEvaluation]]
        ],
        final_status: EvaluationRunStatus = EvaluationRunStatus.COMPLETED,
    ) -> bool:
        """
        Atomically persists evaluation results (TaskEvaluation and CriterionEvaluation rows)
        and completes the parent EvaluationRun under strict worker lease fencing.

        Transaction Invariants:
        1. Universal Lock Ordering & Fence Validation:
           Validates the lease fence and acquires an exclusive row-level lock on the
           parent EvaluationRun FIRST (`FOR UPDATE` on PostgreSQL).
        2. Child Record Persistence:
           Inserts TaskEvaluation and CriterionEvaluation records while holding the parent lock.
        3. Completion under Lease Fence:
           Transitions the parent EvaluationRun to final_status (clearing lease fields)
           under the same transaction and fence.
        4. Atomicity & Savepoint Isolation:
           If fence validation, child insert, flush, or parent completion fails,
           the savepoint rolls back completely; zero partial changes persist.
        """
        try:
            with self.db.begin_nested():
                # 1. Validate fence and acquire exclusive lock on parent EvaluationRun first
                lock_stmt = select(self.model.id, self.model.attempt_id).where(
                    self.model.id == run_id,
                    self.model.lease_token == lease_token,
                    self.model.status == EvaluationRunStatus.RUNNING,
                )
                bind = self.db.get_bind()
                if bind and bind.dialect.name == "postgresql":
                    lock_stmt = lock_stmt.with_for_update()

                locked_row = self.db.execute(lock_stmt).first()
                if not locked_row:
                    return False
                _locked_run_id, attempt_id = locked_row[0], locked_row[1]

                # 2. Persist child records while holding the parent lock
                for item in task_evaluations:
                    if isinstance(item, tuple):
                        task_eval, crit_evals = item
                        task_eval.evaluation_run_id = run_id
                        self.db.add(task_eval)
                        self.db.flush()
                        for crit in crit_evals:
                            crit.task_evaluation_id = task_eval.id
                            self.db.add(crit)
                    else:
                        item.evaluation_run_id = run_id
                        self.db.add(item)
                self.db.flush()

                # 3. Complete the parent under the same fence
                fenced_ok = self.complete_run(run_id, lease_token, status=final_status)
                if not fenced_ok:
                    raise ValueError(
                        f"Worker lease fence validation failed during completion for run '{run_id}'."
                    )

                # 4. Synchronize parent AssessmentAttempt status
                now = datetime.now(UTC)
                if final_status == EvaluationRunStatus.COMPLETED:
                    new_attempt_status = AttemptStatus.EVALUATED
                elif final_status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW:
                    new_attempt_status = AttemptStatus.MANUAL_REVIEW_PENDING
                else:
                    new_attempt_status = None

                if new_attempt_status is not None:
                    self.db.execute(
                        update(AssessmentAttempt)
                        .where(
                            AssessmentAttempt.id == attempt_id,
                            AssessmentAttempt.status.in_(
                                [AttemptStatus.SUBMITTED, AttemptStatus.EVALUATING]
                            ),
                        )
                        .values(status=new_attempt_status, updated_at=now)
                    )

            self.db.flush()
            return True
        except Exception:
            return False


class TaskEvaluationRepository(BaseRepository[TaskEvaluation]):
    """
    Repository for managing TaskEvaluation entities, immutable snapshots,
    and reviewer assignment transitions.
    """

    IMMUTABLE_SNAPSHOT_FIELDS: frozenset[str] = frozenset(
        {
            "task_payload_snapshot",
            "rubric_criteria_snapshot",
            "rubric_metadata_snapshot",
            "submission_payload_snapshot",
            "evaluator_version",
            "schema_version",
            "evaluation_run_id",
            "attempt_id",
            "task_id",
            "assessment_definition_id",
        }
    )

    def __init__(self, db: Session):
        super().__init__(TaskEvaluation, db)

    def update(self, db_obj: TaskEvaluation, obj_in: dict[str, Any]) -> TaskEvaluation:
        """
        Generic update override enforcing evaluation snapshot immutability.
        Rejects modifications to all evaluation input snapshots, evaluator_version,
        schema_version, and relational identity.
        """
        immutable_keys = set(obj_in.keys()) & self.IMMUTABLE_SNAPSHOT_FIELDS
        if immutable_keys:
            raise ValueError(
                f"Evaluation input snapshots and provenance are immutable: {sorted(immutable_keys)}"
            )
        return super().update(db_obj, obj_in)

    def _apply_for_update(self, stmt: Any, of: Any = None) -> Any:
        bind = self.db.get_bind()
        if bind and bind.dialect.name == "postgresql":
            if of is not None:
                return stmt.with_for_update(of=of)
            return stmt.with_for_update()
        return stmt

    def get_by_id(
        self, task_evaluation_id: uuid.UUID, for_update: bool = False
    ) -> TaskEvaluation | None:
        """Fetch task evaluation by ID."""
        stmt = (
            select(self.model)
            .options(
                selectinload(self.model.criterion_evaluations),
                selectinload(self.model.manual_reviews),
            )
            .where(self.model.id == task_evaluation_id)
        )
        if for_update:
            stmt = self._apply_for_update(stmt)
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_run_and_task(
        self,
        evaluation_run_id: uuid.UUID,
        task_id: uuid.UUID,
        for_update: bool = False,
    ) -> TaskEvaluation | None:
        """Fetch specific task evaluation within a run."""
        stmt = (
            select(self.model)
            .options(
                selectinload(self.model.criterion_evaluations),
                selectinload(self.model.manual_reviews),
            )
            .where(
                self.model.evaluation_run_id == evaluation_run_id,
                self.model.task_id == task_id,
            )
        )
        if for_update:
            stmt = self._apply_for_update(stmt)
        return self.db.execute(stmt).scalar_one_or_none()

    def list_by_run_id(self, evaluation_run_id: uuid.UUID) -> Sequence[TaskEvaluation]:
        """List all task evaluations for a run."""
        stmt = (
            select(self.model)
            .options(
                selectinload(self.model.criterion_evaluations),
                selectinload(self.model.manual_reviews),
            )
            .where(self.model.evaluation_run_id == evaluation_run_id)
        )
        return self.db.execute(stmt).scalars().all()

    def create_task_evaluation(self, task_evaluation: TaskEvaluation) -> TaskEvaluation:
        """Flushes a new TaskEvaluation to session."""
        self.db.add(task_evaluation)
        self.db.flush()
        return task_evaluation

    def claim_for_review(
        self, task_evaluation_id: uuid.UUID, reviewer_id: uuid.UUID
    ) -> bool:
        """
        Assigns an unassigned task evaluation to a reviewer.
        Fails if already assigned to a different reviewer.
        """
        now = datetime.now(UTC)
        stmt = (
            update(self.model)
            .where(
                self.model.id == task_evaluation_id,
                (
                    (self.model.assigned_reviewer_id.is_(None))
                    | (self.model.assigned_reviewer_id == reviewer_id)
                ),
            )
            .values(
                assigned_reviewer_id=reviewer_id,
                assignment_status=ReviewAssignmentStatus.IN_REVIEW,
                updated_at=now,
            )
        )
        result = self.db.execute(stmt)
        self.db.flush()
        return bool(getattr(result, "rowcount", 0) > 0)

    def finalize_review(self, task_evaluation_id: uuid.UUID) -> bool:
        """Marks manual review for this task evaluation as completed and finalized."""
        now = datetime.now(UTC)
        stmt = (
            update(self.model)
            .where(self.model.id == task_evaluation_id)
            .values(
                assignment_status=ReviewAssignmentStatus.FINALIZED,
                is_manual_complete=True,
                updated_at=now,
            )
        )
        result = self.db.execute(stmt)
        self.db.flush()
        return bool(getattr(result, "rowcount", 0) > 0)

    @staticmethod
    def _latest_run_subquery() -> Any:
        """Returns a subquery selecting the highest run_number per attempt_id."""
        return (
            select(
                EvaluationRun.attempt_id.label("attempt_id"),
                func.max(EvaluationRun.run_number).label("max_run_number"),
            )
            .group_by(EvaluationRun.attempt_id)
            .subquery()
        )

    def list_review_queue(
        self,
        *,
        reviewer_id: uuid.UUID,
        assignment_status: ReviewAssignmentStatus | None = None,
        assessment_definition_id: uuid.UUID | None = None,
        mine_only: bool = False,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[TaskEvaluation], int]:
        """
        Lists pending manual/semi-automated TaskEvaluations from the latest
        EvaluationRun per attempt where the run is AWAITING_MANUAL_REVIEW and
        is_manual_complete is False.
        """
        latest_run_subq = self._latest_run_subquery()
        conditions: list[Any] = [
            EvaluationRun.status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
            self.model.evaluation_mode.in_(
                [EvaluationMode.RUBRIC_MANUAL, EvaluationMode.RUBRIC_SEMI_AUTOMATED]
            ),
            self.model.is_manual_complete.is_(False),
        ]
        if assignment_status is not None:
            conditions.append(self.model.assignment_status == assignment_status)
        if assessment_definition_id is not None:
            conditions.append(
                self.model.assessment_definition_id == assessment_definition_id
            )
        if mine_only:
            conditions.append(self.model.assigned_reviewer_id == reviewer_id)

        count_stmt = (
            select(func.count(self.model.id))
            .join(
                EvaluationRun,
                self.model.evaluation_run_id == EvaluationRun.id,
            )
            .join(
                latest_run_subq,
                (EvaluationRun.attempt_id == latest_run_subq.c.attempt_id)
                & (EvaluationRun.run_number == latest_run_subq.c.max_run_number),
            )
            .where(*conditions)
        )
        total = int(self.db.execute(count_stmt).scalar_one() or 0)

        items_stmt = (
            select(self.model)
            .join(
                EvaluationRun,
                self.model.evaluation_run_id == EvaluationRun.id,
            )
            .join(
                latest_run_subq,
                (EvaluationRun.attempt_id == latest_run_subq.c.attempt_id)
                & (EvaluationRun.run_number == latest_run_subq.c.max_run_number),
            )
            .options(
                joinedload(self.model.evaluation_run)
                .joinedload(EvaluationRun.attempt)
                .joinedload(AssessmentAttempt.assessment_definition),
                joinedload(self.model.task),
                selectinload(self.model.manual_reviews),
            )
            .where(*conditions)
            .order_by(
                EvaluationRun.created_at.asc(),
                self.model.created_at.asc(),
                self.model.id.asc(),
            )
            .offset(offset)
            .limit(limit)
        )
        items = self.db.execute(items_stmt).scalars().unique().all()
        return items, total

    def get_review_workspace_task(
        self, task_evaluation_id: uuid.UUID
    ) -> TaskEvaluation | None:
        """
        Fetches a TaskEvaluation for the reviewer workspace only if it belongs to
        the latest EvaluationRun for its attempt, that run is AWAITING_MANUAL_REVIEW,
        evaluation_mode is manual or semi-automated, and is_manual_complete is False.
        """
        latest_run_subq = self._latest_run_subquery()
        stmt = (
            select(self.model)
            .join(
                EvaluationRun,
                self.model.evaluation_run_id == EvaluationRun.id,
            )
            .join(
                latest_run_subq,
                (EvaluationRun.attempt_id == latest_run_subq.c.attempt_id)
                & (EvaluationRun.run_number == latest_run_subq.c.max_run_number),
            )
            .options(
                joinedload(self.model.evaluation_run)
                .joinedload(EvaluationRun.attempt)
                .joinedload(AssessmentAttempt.assessment_definition),
                joinedload(self.model.task),
                selectinload(self.model.criterion_evaluations),
                selectinload(self.model.manual_reviews).selectinload(
                    ManualReview.criterion_reviews
                ),
            )
            .where(
                self.model.id == task_evaluation_id,
                EvaluationRun.status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
                self.model.evaluation_mode.in_(
                    [
                        EvaluationMode.RUBRIC_MANUAL,
                        EvaluationMode.RUBRIC_SEMI_AUTOMATED,
                    ]
                ),
                self.model.is_manual_complete.is_(False),
            )
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_locked_eligible_task_for_review(
        self, task_evaluation_id: uuid.UUID
    ) -> tuple[TaskEvaluation, AssessmentAttempt] | None:
        """
        Locks EvaluationRun (latest run per attempt) first, then TaskEvaluation,
        verifying AWAITING_MANUAL_REVIEW, manual/semi-automated mode, and
        is_manual_complete=False. Returns (TaskEvaluation, AssessmentAttempt) or None.
        """
        latest_run_subq = self._latest_run_subquery()
        run_stmt = (
            select(EvaluationRun)
            .join(
                self.model,
                self.model.evaluation_run_id == EvaluationRun.id,
            )
            .join(
                latest_run_subq,
                (EvaluationRun.attempt_id == latest_run_subq.c.attempt_id)
                & (EvaluationRun.run_number == latest_run_subq.c.max_run_number),
            )
            .where(
                self.model.id == task_evaluation_id,
                EvaluationRun.status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
            )
        )
        # Lock only EvaluationRun so PostgreSQL does not attempt to lock the
        # grouped latest-run subquery or lock TaskEvaluation out of order.
        run_stmt = self._apply_for_update(run_stmt, of=EvaluationRun).execution_options(
            populate_existing=True
        )
        locked_run = self.db.execute(run_stmt).scalar_one_or_none()
        if locked_run is None:
            return None

        te_stmt = select(self.model).where(
            self.model.id == task_evaluation_id,
            self.model.evaluation_run_id == locked_run.id,
            self.model.evaluation_mode.in_(
                [EvaluationMode.RUBRIC_MANUAL, EvaluationMode.RUBRIC_SEMI_AUTOMATED]
            ),
            self.model.is_manual_complete.is_(False),
        )
        te_stmt = self._apply_for_update(te_stmt, of=self.model).execution_options(
            populate_existing=True
        )
        locked_te = self.db.execute(te_stmt).scalar_one_or_none()
        if locked_te is None:
            return None

        attempt = self.db.get(AssessmentAttempt, locked_run.attempt_id)
        if attempt is None:
            return None

        return locked_te, attempt

    def get_locked_task_for_submission(
        self, task_evaluation_id: uuid.UUID
    ) -> tuple[EvaluationRun, TaskEvaluation, AssessmentAttempt] | None:
        """
        Locks EvaluationRun (latest run per attempt) first, then TaskEvaluation,
        for manual review submission or idempotent re-submission verification.
        """
        latest_run_subq = self._latest_run_subquery()
        run_stmt = (
            select(EvaluationRun)
            .join(
                self.model,
                self.model.evaluation_run_id == EvaluationRun.id,
            )
            .join(
                latest_run_subq,
                (EvaluationRun.attempt_id == latest_run_subq.c.attempt_id)
                & (EvaluationRun.run_number == latest_run_subq.c.max_run_number),
            )
            .where(self.model.id == task_evaluation_id)
        )
        # Lock only EvaluationRun so PostgreSQL does not attempt to lock the
        # grouped latest-run subquery or lock TaskEvaluation out of order.
        run_stmt = self._apply_for_update(run_stmt, of=EvaluationRun).execution_options(
            populate_existing=True
        )
        locked_run = self.db.execute(run_stmt).scalar_one_or_none()
        if locked_run is None:
            return None

        te_stmt = select(self.model).where(
            self.model.id == task_evaluation_id,
            self.model.evaluation_run_id == locked_run.id,
            self.model.evaluation_mode.in_(
                [EvaluationMode.RUBRIC_MANUAL, EvaluationMode.RUBRIC_SEMI_AUTOMATED]
            ),
        )
        te_stmt = self._apply_for_update(te_stmt, of=self.model).execution_options(
            populate_existing=True
        )
        locked_te = self.db.execute(te_stmt).scalar_one_or_none()
        if locked_te is None:
            return None

        attempt = self.db.get(AssessmentAttempt, locked_run.attempt_id)
        if attempt is None:
            return None

        return locked_run, locked_te, attempt

    def are_all_run_tasks_complete(self, evaluation_run_id: uuid.UUID) -> bool:
        """Returns True iff every TaskEvaluation in the run is both automated- and manual-complete."""
        stmt = select(
            self.model.is_automated_complete,
            self.model.is_manual_complete,
        ).where(self.model.evaluation_run_id == evaluation_run_id)
        rows = self.db.execute(stmt).all()
        return len(rows) > 0 and all(bool(auto and manual) for auto, manual in rows)

    def conditional_finalize_task(
        self, task_evaluation_id: uuid.UUID, now: datetime
    ) -> bool:
        """Conditionally finalizes a pending TaskEvaluation; returns True iff 1 row updated."""
        stmt = (
            update(self.model)
            .where(
                self.model.id == task_evaluation_id,
                self.model.is_manual_complete.is_(False),
            )
            .values(
                is_manual_complete=True,
                assignment_status=ReviewAssignmentStatus.FINALIZED,
                updated_at=now,
            )
        )
        result = self.db.execute(stmt)
        self.db.flush()
        return bool(getattr(result, "rowcount", 0) == 1)

    def conditional_complete_run_and_attempt(
        self,
        run_id: uuid.UUID,
        attempt_id: uuid.UUID,
        now: datetime,
    ) -> bool:
        """
        Conditionally transitions EvaluationRun (AWAITING_MANUAL_REVIEW -> COMPLETED)
        and AssessmentAttempt (MANUAL_REVIEW_PENDING -> EVALUATED, locked #5 in order).
        Returns True iff both transitions updated exactly 1 row.
        """
        run_stmt = (
            update(EvaluationRun)
            .where(
                EvaluationRun.id == run_id,
                EvaluationRun.status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
            )
            .values(
                status=EvaluationRunStatus.COMPLETED,
                completed_at=now,
                updated_at=now,
            )
        )
        run_res = self.db.execute(run_stmt)
        if getattr(run_res, "rowcount", 0) != 1:
            return False

        # Lock AssessmentAttempt last (#5 in canonical lock order) before transitioning
        attempt_lock_stmt = select(AssessmentAttempt).where(
            AssessmentAttempt.id == attempt_id
        )
        attempt_lock_stmt = self._apply_for_update(
            attempt_lock_stmt, of=AssessmentAttempt
        )
        locked_attempt = self.db.execute(attempt_lock_stmt).scalar_one_or_none()
        if locked_attempt is None:
            return False

        attempt_stmt = (
            update(AssessmentAttempt)
            .where(
                AssessmentAttempt.id == attempt_id,
                AssessmentAttempt.status == AttemptStatus.MANUAL_REVIEW_PENDING,
            )
            .values(
                status=AttemptStatus.EVALUATED,
                updated_at=now,
            )
        )
        attempt_res = self.db.execute(attempt_stmt)
        if getattr(attempt_res, "rowcount", 0) != 1:
            return False

        self.db.flush()
        return True


class CriterionEvaluationRepository(BaseRepository[CriterionEvaluation]):
    """Repository for managing finalized CriterionEvaluation outcomes."""

    def __init__(self, db: Session):
        super().__init__(CriterionEvaluation, db)

    def create_criterion_evaluation(
        self, criterion_eval: CriterionEvaluation
    ) -> CriterionEvaluation:
        """Flushes a single CriterionEvaluation to session."""
        self.db.add(criterion_eval)
        self.db.flush()
        return criterion_eval

    def create_batch(
        self, evaluations: list[CriterionEvaluation]
    ) -> list[CriterionEvaluation]:
        """Flushes a batch of CriterionEvaluations to session."""
        for eval_item in evaluations:
            self.db.add(eval_item)
        self.db.flush()
        return evaluations

    def list_by_task_evaluation_id(
        self, task_evaluation_id: uuid.UUID
    ) -> Sequence[CriterionEvaluation]:
        """List all criteria evaluations for a task evaluation."""
        stmt = (
            select(self.model)
            .where(self.model.task_evaluation_id == task_evaluation_id)
            .order_by(self.model.criterion_id.asc())
        )
        return self.db.execute(stmt).scalars().all()

    def get_by_task_and_criterion(
        self, task_evaluation_id: uuid.UUID, criterion_id: str
    ) -> CriterionEvaluation | None:
        """Fetch evaluation for a specific criterion on a task."""
        stmt = select(self.model).where(
            self.model.task_evaluation_id == task_evaluation_id,
            self.model.criterion_id == criterion_id,
        )
        return self.db.execute(stmt).scalar_one_or_none()


class ManualReviewRepository(BaseRepository[ManualReview]):
    """
    Repository for managing ManualReview entities, draft/submitted decisions,
    and append-only revision histories.
    """

    def __init__(self, db: Session):
        super().__init__(ManualReview, db)

    def get_by_id(
        self, review_id: uuid.UUID, for_update: bool = False
    ) -> ManualReview | None:
        """Fetch manual review by ID with optional row locking."""
        stmt = (
            select(self.model)
            .options(selectinload(self.model.criterion_reviews))
            .where(self.model.id == review_id)
        )
        if for_update:
            bind = self.db.get_bind()
            if bind and bind.dialect.name == "postgresql":
                stmt = stmt.with_for_update(of=self.model)
            stmt = stmt.execution_options(populate_existing=True)
        return self.db.execute(stmt).scalar_one_or_none()

    def get_active_draft(
        self, task_evaluation_id: uuid.UUID, reviewer_id: uuid.UUID
    ) -> ManualReview | None:
        """Fetch active DRAFT manual review for (task_evaluation_id, reviewer_id)."""
        stmt = (
            select(self.model)
            .options(selectinload(self.model.criterion_reviews))
            .where(
                self.model.task_evaluation_id == task_evaluation_id,
                self.model.reviewer_id == reviewer_id,
                self.model.status == ManualReviewStatus.DRAFT,
            )
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def replace_criterion_reviews(
        self,
        review: ManualReview,
        criterion_reviews: list[ManualCriterionReview],
    ) -> list[ManualCriterionReview]:
        """
        Atomically replaces all ManualCriterionReview rows for a DRAFT ManualReview.
        Caller must hold the transaction and lock on parent ManualReview.
        """
        if review.status == ManualReviewStatus.SUBMITTED:
            raise ValueError(
                f"Cannot modify criterion reviews: ManualReview {review.id} is SUBMITTED."
            )

        self.db.execute(
            delete(ManualCriterionReview).where(
                ManualCriterionReview.manual_review_id == review.id
            )
        )
        self.db.flush()

        for item in criterion_reviews:
            item.manual_review_id = review.id
            self.db.add(item)
        self.db.flush()
        self.db.expire(review, ["criterion_reviews"])
        return criterion_reviews

    def get_latest_submitted_review(
        self, task_evaluation_id: uuid.UUID
    ) -> ManualReview | None:
        """Fetch the latest submitted review revision for a task evaluation."""
        stmt = (
            select(self.model)
            .options(selectinload(self.model.criterion_reviews))
            .where(
                self.model.task_evaluation_id == task_evaluation_id,
                self.model.status == ManualReviewStatus.SUBMITTED,
            )
            .order_by(self.model.revision.desc())
            .limit(1)
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def list_reviews_for_task(
        self, task_evaluation_id: uuid.UUID
    ) -> Sequence[ManualReview]:
        """List all manual reviews (drafts and submitted revisions) for a task."""
        stmt = (
            select(self.model)
            .options(selectinload(self.model.criterion_reviews))
            .where(self.model.task_evaluation_id == task_evaluation_id)
            .order_by(self.model.revision.asc())
        )
        return self.db.execute(stmt).scalars().all()

    def get_max_revision(
        self, task_evaluation_id: uuid.UUID, reviewer_id: uuid.UUID
    ) -> int:
        """Fetch max revision number for reviewer on this task evaluation."""
        stmt = select(func.coalesce(func.max(self.model.revision), 0)).where(
            self.model.task_evaluation_id == task_evaluation_id,
            self.model.reviewer_id == reviewer_id,
        )
        return int(self.db.execute(stmt).scalar_one() or 0)

    def create_manual_review(self, review: ManualReview) -> ManualReview:
        """
        Creates a new manual review revision with concurrency safety.
        Locks parent TaskEvaluation, verifies no active DRAFT exists for
        (task_evaluation_id, reviewer_id), safely calculates the next revision number,
        and flushes.
        """
        task_eval_repo = TaskEvaluationRepository(self.db)
        task_eval = task_eval_repo.get_by_id(review.task_evaluation_id, for_update=True)
        if not task_eval:
            raise ValueError(f"TaskEvaluation {review.task_evaluation_id} not found.")

        # Enforce at most one active DRAFT per task evaluation and reviewer
        stmt = select(self.model).where(
            self.model.task_evaluation_id == review.task_evaluation_id,
            self.model.reviewer_id == review.reviewer_id,
            self.model.status == ManualReviewStatus.DRAFT,
        )
        existing_draft = self.db.execute(stmt).scalar_one_or_none()
        if existing_draft:
            raise ValueError(
                f"An active DRAFT manual review already exists for reviewer {review.reviewer_id} on task evaluation {review.task_evaluation_id}."
            )

        max_rev = self.get_max_revision(review.task_evaluation_id, review.reviewer_id)
        review.revision = max_rev + 1

        self.db.add(review)
        self.db.flush()
        return review

    def submit_review(
        self,
        review_id: uuid.UUID,
        candidate_feedback: str | None = None,
        internal_notes: str | None = None,
    ) -> ManualReview | None:
        """
        Transitions a DRAFT manual review to SUBMITTED.
        Preserves revision history immutably and is strictly idempotent.
        """
        review = self.get_by_id(review_id)
        if not review:
            return None
        if review.status == ManualReviewStatus.SUBMITTED:
            return review

        now = datetime.now(UTC)
        review.status = ManualReviewStatus.SUBMITTED
        review.submitted_at = now
        if candidate_feedback is not None:
            review.candidate_feedback = candidate_feedback
        if internal_notes is not None:
            review.internal_notes = internal_notes
        review.updated_at = now
        self.db.flush()
        return review

    def add_criterion_reviews(
        self, criterion_reviews: list[ManualCriterionReview]
    ) -> list[ManualCriterionReview]:
        """
        Flushes manual criterion reviews to session after verifying:
        1. Parent ManualReview is in DRAFT status (not SUBMITTED).
        2. Every criterion_id exists in parent TaskEvaluation's rubric_criteria_snapshot.
        """
        for item in criterion_reviews:
            parent_review = self.get_by_id(item.manual_review_id)
            if not parent_review:
                raise ValueError(
                    f"Parent ManualReview {item.manual_review_id} not found."
                )
            if parent_review.status == ManualReviewStatus.SUBMITTED:
                raise ValueError(
                    f"Cannot add criterion review: parent ManualReview {parent_review.id} is SUBMITTED."
                )

            task_eval_stmt = select(TaskEvaluation).where(
                TaskEvaluation.id == parent_review.task_evaluation_id
            )
            task_eval = self.db.execute(task_eval_stmt).scalar_one_or_none()
            if not task_eval:
                raise ValueError(
                    f"Parent TaskEvaluation {parent_review.task_evaluation_id} not found."
                )

            valid_ids = _extract_valid_criterion_ids(task_eval.rubric_criteria_snapshot)
            if not item.criterion_id or item.criterion_id not in valid_ids:
                raise ValueError(
                    f"Criterion ID '{item.criterion_id}' is invalid, missing, or does not exist in rubric criteria snapshot: {sorted(valid_ids)}"
                )

            item.manual_review = parent_review
            self.db.add(item)
            self.db.expire(parent_review, ["criterion_reviews"])
        self.db.flush()
        return criterion_reviews

    def update(self, db_obj: ManualReview, obj_in: dict[str, Any]) -> ManualReview:
        """
        Generic update override for ManualReview.
        Prevents mutating submitted manual reviews (preserves submitted review revisions).
        """
        if db_obj.status == ManualReviewStatus.SUBMITTED:
            raise ValueError(
                f"ManualReview {db_obj.id} is SUBMITTED and cannot be modified."
            )
        return super().update(db_obj, obj_in)

    def update_criterion_review(
        self, criterion_review: ManualCriterionReview, update_data: dict[str, Any]
    ) -> ManualCriterionReview:
        """
        Updates a ManualCriterionReview if and only if its parent review is in DRAFT.
        """
        parent_review = self.get_by_id(criterion_review.manual_review_id)
        if not parent_review or parent_review.status == ManualReviewStatus.SUBMITTED:
            raise ValueError(
                "Cannot modify criterion review: parent ManualReview is SUBMITTED."
            )
        if "criterion_id" in update_data:
            new_cid = update_data["criterion_id"]
            task_eval_stmt = select(TaskEvaluation).where(
                TaskEvaluation.id == parent_review.task_evaluation_id
            )
            task_eval = self.db.execute(task_eval_stmt).scalar_one_or_none()
            valid_ids = _extract_valid_criterion_ids(
                task_eval.rubric_criteria_snapshot if task_eval else []
            )
            if not new_cid or new_cid not in valid_ids:
                raise ValueError(
                    f"Criterion ID '{new_cid}' is invalid or does not exist in rubric criteria snapshot: {sorted(valid_ids)}"
                )
        for key, val in update_data.items():
            setattr(criterion_review, key, val)
        self.db.flush()
        return criterion_review

    def list_criterion_reviews(
        self, manual_review_id: uuid.UUID
    ) -> Sequence[ManualCriterionReview]:
        """List criterion reviews for a manual review revision."""
        stmt = (
            select(ManualCriterionReview)
            .where(ManualCriterionReview.manual_review_id == manual_review_id)
            .order_by(ManualCriterionReview.criterion_id.asc())
        )
        return self.db.execute(stmt).scalars().all()


class ManualCriterionReviewRepository(BaseRepository[ManualCriterionReview]):
    """Repository for managing ManualCriterionReview entities."""

    def __init__(self, db: Session):
        super().__init__(ManualCriterionReview, db)

    def update(
        self, db_obj: ManualCriterionReview, obj_in: dict[str, Any]
    ) -> ManualCriterionReview:
        parent_stmt = select(ManualReview).where(
            ManualReview.id == db_obj.manual_review_id
        )
        parent_review = self.db.execute(parent_stmt).scalar_one_or_none()
        if parent_review and parent_review.status == ManualReviewStatus.SUBMITTED:
            raise ValueError(
                f"Cannot modify criterion review: parent ManualReview {parent_review.id} is SUBMITTED."
            )
        if "criterion_id" in obj_in and parent_review:
            new_cid = obj_in["criterion_id"]
            task_eval_stmt = select(TaskEvaluation).where(
                TaskEvaluation.id == parent_review.task_evaluation_id
            )
            task_eval = self.db.execute(task_eval_stmt).scalar_one_or_none()
            valid_ids = _extract_valid_criterion_ids(
                task_eval.rubric_criteria_snapshot if task_eval else []
            )
            if not new_cid or new_cid not in valid_ids:
                raise ValueError(
                    f"Criterion ID '{new_cid}' is invalid or does not exist in rubric criteria snapshot: {sorted(valid_ids)}"
                )
        return super().update(db_obj, obj_in)
