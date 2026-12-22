import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.db.session import SessionLocal
from app.models.assessment_attempt import AssessmentAttempt
from app.models.assessment_task import AssessmentTask, TaskType
from app.models.evaluation import (
    CriterionEvaluation,
    EvaluationRunStatus,
    ParticipationStatus,
    TaskEvaluation,
)
from app.models.evaluation_rubric import EvaluationMode
from app.models.task_submission import TaskSubmission, TaskSubmissionStatus
from app.services.snapshot_hash import (
    compute_rubric_snapshot_hash,
    compute_submission_snapshot_hash,
)
from app.workers.evaluator import (
    BaseEvaluator,
    ClaimedRunContext,
    EvaluationResult,
    EvaluatorFatalError,
)
from app.workers.evaluators.manual import (
    build_manual_task_evaluation,
    evaluate_semi_automated_task,
)
from app.workers.evaluators.mcq import evaluate_mcq_task

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TaskSnapshotInput:
    """Immutable evaluation input snapshot for a single task."""

    task_id: uuid.UUID
    task_identifier: str
    task_type: TaskType
    order_index: int
    task_payload: dict[str, Any]
    rubric_mode: EvaluationMode
    rubric_criteria: list[dict[str, Any]]
    rubric_metadata: dict[str, Any]
    submission_payload: dict[str, Any]
    participation_status: ParticipationStatus


class StandardAssessmentEvaluator(BaseEvaluator):
    """
    Standard assessment engine evaluating candidate submissions against published rubrics.
    - Loads task snapshots and candidate submissions in a short-lived read transaction.
    - Closes database sessions before executing evaluation logic (no locks held during computation).
    - Dispatches MULTIPLE_CHOICE tasks to deterministic MCQ evaluator.
    - Explicitly fails on unsupported task types (never produces placeholder successes).
    - Produces EvaluationResult for atomic lease-fenced persistence.
    """

    def __init__(
        self,
        session_factory: Callable[[], Session] | None = None,
        evaluator_version: str = "v1.0.0",
    ) -> None:
        self.session_factory = session_factory or SessionLocal
        self._version = evaluator_version

    @property
    def name(self) -> str:
        return "standard_assessment_evaluator"

    @property
    def version(self) -> str:
        return self._version

    def evaluate(self, context: ClaimedRunContext) -> EvaluationResult:
        """
        Executes evaluation for the claimed run context outside database transactions.
        """
        # Step 1: Load immutable evaluation input snapshots in a short-lived read session
        snapshots = self._load_snapshots(
            run_id=context.run_id,
            attempt_id=context.attempt_id,
            assessment_definition_id=context.assessment_definition_id,
            expected_rubric_hash=context.rubric_snapshot_hash,
            expected_submission_hash=context.submission_snapshot_hash,
        )

        # Step 2: Session is closed; compute results with zero active locks
        task_evaluations: list[
            tuple[TaskEvaluation, Sequence[CriterionEvaluation]]
        ] = []

        for task_snapshot in snapshots:
            if task_snapshot.rubric_mode == EvaluationMode.RUBRIC_MANUAL:
                task_eval, crit_evals = build_manual_task_evaluation(
                    evaluation_run_id=context.run_id,
                    attempt_id=context.attempt_id,
                    task_id=task_snapshot.task_id,
                    assessment_definition_id=context.assessment_definition_id,
                    task_payload=task_snapshot.task_payload,
                    rubric_criteria=task_snapshot.rubric_criteria,
                    rubric_metadata=task_snapshot.rubric_metadata,
                    submission_payload=task_snapshot.submission_payload,
                    participation_status=task_snapshot.participation_status,
                    evaluator_version=self.version,
                )
            elif task_snapshot.rubric_mode == EvaluationMode.RUBRIC_SEMI_AUTOMATED:
                task_eval, crit_evals = evaluate_semi_automated_task(
                    evaluation_run_id=context.run_id,
                    attempt_id=context.attempt_id,
                    task_id=task_snapshot.task_id,
                    task_identifier=task_snapshot.task_identifier,
                    task_type=task_snapshot.task_type,
                    assessment_definition_id=context.assessment_definition_id,
                    task_payload=task_snapshot.task_payload,
                    rubric_criteria=task_snapshot.rubric_criteria,
                    rubric_metadata=task_snapshot.rubric_metadata,
                    submission_payload=task_snapshot.submission_payload,
                    participation_status=task_snapshot.participation_status,
                    evaluator_version=self.version,
                )
            elif task_snapshot.rubric_mode == EvaluationMode.AUTOMATED:
                if task_snapshot.task_type == TaskType.MULTIPLE_CHOICE:
                    task_eval, crit_evals = evaluate_mcq_task(
                        evaluation_run_id=context.run_id,
                        attempt_id=context.attempt_id,
                        task_id=task_snapshot.task_id,
                        task_identifier=task_snapshot.task_identifier,
                        assessment_definition_id=context.assessment_definition_id,
                        task_payload=task_snapshot.task_payload,
                        rubric_criteria=task_snapshot.rubric_criteria,
                        rubric_metadata=task_snapshot.rubric_metadata,
                        submission_payload=task_snapshot.submission_payload,
                        participation_status=task_snapshot.participation_status,
                        evaluator_version=self.version,
                    )
                else:
                    # Unsupported automated task types fail explicitly; no placeholder results
                    raise EvaluatorFatalError(
                        f"Task '{task_snapshot.task_identifier}' has unsupported task type "
                        f"'{task_snapshot.task_type.value}' for '{EvaluationMode.AUTOMATED.value}' evaluation."
                    )
            else:
                raise EvaluatorFatalError(
                    f"Task '{task_snapshot.task_identifier}' has unsupported rubric mode "
                    f"'{task_snapshot.rubric_mode}'."
                )

            task_evaluations.append((task_eval, crit_evals))

        requires_manual_review = any(
            not task_eval.is_manual_complete for task_eval, _ in task_evaluations
        )
        final_status = (
            EvaluationRunStatus.AWAITING_MANUAL_REVIEW
            if requires_manual_review
            else EvaluationRunStatus.COMPLETED
        )

        return EvaluationResult(
            task_evaluations=task_evaluations,
            final_status=final_status,
        )

    def _load_snapshots(
        self,
        *,
        run_id: uuid.UUID,
        attempt_id: uuid.UUID,
        assessment_definition_id: uuid.UUID,
        expected_rubric_hash: str,
        expected_submission_hash: str,
    ) -> list[TaskSnapshotInput]:
        """
        Loads task definitions, rubrics, and submissions in a short-lived session,
        verifies canonical snapshot hashes against the claimed run's expected hashes,
        and returns an immutable list of task evaluation snapshots from the verified rows.
        """
        session = self.session_factory()
        try:
            # 1. Fetch attempt verification (including definition version for rubric hash)
            attempt_stmt = (
                select(AssessmentAttempt)
                .where(AssessmentAttempt.id == attempt_id)
                .options(selectinload(AssessmentAttempt.assessment_definition))
            )
            attempt = session.execute(attempt_stmt).scalar_one_or_none()
            if not attempt:
                raise EvaluatorFatalError(
                    f"Assessment attempt '{attempt_id}' was not found in the database."
                )
            if attempt.assessment_definition_id != assessment_definition_id:
                raise EvaluatorFatalError(
                    f"Assessment attempt '{attempt_id}' definition ID '{attempt.assessment_definition_id}' "
                    f"does not match run context definition ID '{assessment_definition_id}'."
                )

            # 2. Fetch all tasks for this definition version ordered by order_index
            tasks_stmt = (
                select(AssessmentTask)
                .where(
                    AssessmentTask.assessment_definition_id == assessment_definition_id
                )
                .options(selectinload(AssessmentTask.rubric))
                .order_by(AssessmentTask.order_index.asc())
            )
            tasks = list(session.execute(tasks_stmt).scalars().all())
            if not tasks:
                raise EvaluatorFatalError(
                    f"Assessment definition '{assessment_definition_id}' has no configured tasks."
                )

            # 3. Fetch all task submissions for this attempt in canonical task_id order
            sub_stmt = (
                select(TaskSubmission)
                .where(TaskSubmission.attempt_id == attempt_id)
                .order_by(TaskSubmission.task_id.asc())
            )
            ordered_submissions = list(session.execute(sub_stmt).scalars().all())

            # 4. Verify canonical rubric and submission snapshot hashes before evaluation
            actual_rubric_hash = compute_rubric_snapshot_hash(
                assessment_definition_id=attempt.assessment_definition_id,
                version=(
                    attempt.assessment_definition.version
                    if attempt.assessment_definition
                    else None
                ),
                tasks=tasks,
            )
            if actual_rubric_hash != expected_rubric_hash:
                raise EvaluatorFatalError(
                    f"Snapshot integrity verification failed for evaluation run '{run_id}': "
                    f"rubric snapshot hash mismatch."
                )

            actual_submission_hash = compute_submission_snapshot_hash(
                attempt_id=attempt.id,
                attempt_number=attempt.attempt_number,
                submissions=ordered_submissions,
            )
            if actual_submission_hash != expected_submission_hash:
                raise EvaluatorFatalError(
                    f"Snapshot integrity verification failed for evaluation run '{run_id}': "
                    f"submission snapshot hash mismatch."
                )

            submissions = {sub.task_id: sub for sub in ordered_submissions}

            snapshots: list[TaskSnapshotInput] = []
            for task in tasks:
                if not task.rubric:
                    raise EvaluatorFatalError(
                        f"Task '{task.identifier}' has no associated EvaluationRubric."
                    )

                submission = submissions.get(task.id)
                raw_payload = submission.submission_payload if submission else None

                # Determine participation status
                participation_status = ParticipationStatus.UNATTEMPTED
                clean_payload: dict[str, Any] = {}
                if (
                    submission is not None
                    and submission.status != TaskSubmissionStatus.NOT_STARTED
                ):
                    participation_status = ParticipationStatus.ATTEMPTED
                    clean_payload = (
                        dict(raw_payload) if isinstance(raw_payload, dict) else {}
                    )

                snapshots.append(
                    TaskSnapshotInput(
                        task_id=task.id,
                        task_identifier=task.identifier,
                        task_type=task.task_type,
                        order_index=task.order_index,
                        task_payload=dict(task.payload or {}),
                        rubric_mode=task.rubric.evaluation_mode,
                        rubric_criteria=list(task.rubric.criteria or []),
                        rubric_metadata=dict(task.rubric.rubric_metadata or {}),
                        submission_payload=clean_payload,
                        participation_status=participation_status,
                    )
                )

            return snapshots
        finally:
            session.close()
