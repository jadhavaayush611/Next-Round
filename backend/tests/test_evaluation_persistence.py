import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.assessment_definition import (
    AssessmentDefinition,
    AssessmentDifficulty,
    AssessmentStatus,
    AssessmentType,
)
from app.models.assessment_task import AssessmentTask, TaskType
from app.models.evaluation import (
    CriterionDetermination,
    CriterionEvaluation,
    EvaluationRun,
    EvaluationRunStatus,
    ManualCriterionReview,
    ManualReview,
    ManualReviewStatus,
    ParticipationStatus,
    ReviewAssignmentStatus,
    TaskEvaluation,
)
from app.models.evaluation_rubric import EvaluationMode
from app.models.task_submission import TaskSubmission, TaskSubmissionStatus
from app.models.user import User
from app.repositories.evaluation import (
    CriterionEvaluationRepository,
    EvaluationRunRepository,
    ManualCriterionReviewRepository,
    ManualReviewRepository,
    TaskEvaluationRepository,
)


def _ensure_utc(dt: datetime | None) -> datetime | None:
    """Ensures datetime instance is timezone-aware and set to UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def create_test_user(db: Session, prefix: str = "eval_user") -> User:
    """Helper to persist a test User."""
    uid = uuid.uuid4().hex[:8]
    user = User(
        email=f"{prefix}_{uid}@nextround.in",
        name=f"User {uid}",
        hashed_password="hashed_pwd",
        username=f"{prefix}_{uid}",
    )
    db.add(user)
    db.flush()
    return user


def create_test_definition(
    db: Session, identifier: str = "eval-def", version: int = 1
) -> AssessmentDefinition:
    """Helper to persist a test AssessmentDefinition."""
    uid = uuid.uuid4().hex[:6]
    actual_identifier = f"{identifier}-{uid}"
    definition = AssessmentDefinition(
        identifier=actual_identifier,
        version=version,
        title=f"Assessment {actual_identifier} v{version}",
        description="Assessment for evaluation engine testing.",
        assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
        difficulty=AssessmentDifficulty.INTERMEDIATE,
        duration_minutes=30,
        status=AssessmentStatus.PUBLISHED,
    )
    db.add(definition)
    db.flush()
    return definition


def create_test_task(
    db: Session, definition: AssessmentDefinition, order_index: int = 0
) -> AssessmentTask:
    """Helper to persist an AssessmentTask."""
    task = AssessmentTask(
        assessment_definition_id=definition.id,
        identifier=f"task-{order_index}",
        order_index=order_index,
        task_type=TaskType.MULTIPLE_CHOICE,
        title=f"Task {order_index}",
        prompt="Select the correct answer regarding database indexing.",
        payload={
            "question": "What structure does a B-Tree use for leaf node linking?",
            "choices": [
                {"id": "opt_1", "text": "Doubly linked list"},
                {"id": "opt_2", "text": "Skip list"},
            ],
            "multi_select": False,
        },
        task_metadata={},
    )
    db.add(task)
    db.flush()
    return task


def create_test_attempt_and_submission(
    db: Session,
) -> tuple[
    User, AssessmentDefinition, AssessmentTask, AssessmentAttempt, TaskSubmission
]:
    """Helper creating a complete valid Attempt + TaskSubmission hierarchy."""
    user = create_test_user(db, "candidate")
    definition = create_test_definition(db)
    task = create_test_task(db, definition, 0)

    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.SUBMITTED,
        attempt_number=1,
        started_at=datetime.now(UTC),
        submitted_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()

    submission = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        revision=1,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt_1"]},
    )
    db.add(submission)
    db.flush()

    return user, definition, task, attempt, submission


# ==============================================================================
# EvaluationRun Tests: Lifecycle, Fencing, Heartbeat, and Constraints
# ==============================================================================


def test_evaluation_run_creation_and_constraints(db: Session) -> None:
    """Verifies EvaluationRun persistence, constraints, and relationships."""
    user, definition, task, attempt, submission = create_test_attempt_and_submission(db)
    repo = EvaluationRunRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="deterministic_mcq_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="rubric_hash_12345",
        submission_snapshot_hash="submission_hash_67890",
        delivery_attempts=0,
        max_delivery_attempts=3,
    )
    saved = repo.create_run(run)
    assert saved.id is not None
    assert saved.status == EvaluationRunStatus.PENDING
    assert saved.run_number == 1

    # Verify attempt relationship
    assert len(attempt.evaluation_runs) == 1
    assert attempt.evaluation_runs[0].id == saved.id

    # Verify unique (attempt_id, run_number) constraint
    duplicate_run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,  # Same run number
        status=EvaluationRunStatus.PENDING,
        evaluator_name="deterministic_mcq_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="rubric_hash_12345",
        submission_snapshot_hash="submission_hash_67890",
    )
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.add(duplicate_run)
            db.flush()


def test_worker_lease_fencing_and_heartbeat(db: Session) -> None:
    """Verifies that claiming generates a new lease_token and heartbeats do not rotate it."""
    _, definition, _, attempt, _ = create_test_attempt_and_submission(db)
    repo = EvaluationRunRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="deterministic_mcq_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="rubric_hash_12345",
        submission_snapshot_hash="submission_hash_67890",
    )
    repo.create_run(run)

    # 1. Worker 1 claims run
    claimed_1, token_1 = repo.claim_run_for_worker(run.id, "worker_alpha", 300)
    assert claimed_1 is not None
    assert token_1 is not None
    assert claimed_1.status == EvaluationRunStatus.RUNNING
    assert claimed_1.worker_id == "worker_alpha"
    assert claimed_1.lease_token == token_1
    assert claimed_1.delivery_attempts == 1

    # 2. Worker 1 sends heartbeat: lease extends, token does NOT rotate
    first_expiry = _ensure_utc(claimed_1.lease_expires_at)
    renew_success = repo.renew_lease(run.id, token_1, 600)
    assert renew_success is True

    refetched = repo.get_by_id(run.id)
    assert refetched is not None
    assert refetched.lease_token == token_1  # Token did not change
    assert refetched.lease_expires_at is not None
    assert first_expiry is not None
    refetched_expiry = _ensure_utc(refetched.lease_expires_at)
    assert refetched_expiry is not None
    assert refetched_expiry > first_expiry

    # 3. Simulate Worker 1 stalling and lease expiring
    refetched.lease_expires_at = datetime.now(UTC) - timedelta(seconds=10)
    db.flush()

    # 4. Worker 2 reclaims the run -> gets new token_2
    claimed_2, token_2 = repo.claim_run_for_worker(run.id, "worker_beta", 300)
    assert claimed_2 is not None
    assert token_2 is not None
    assert token_2 != token_1
    assert claimed_2.worker_id == "worker_beta"
    assert claimed_2.delivery_attempts == 2

    # 5. Worker 1 wakes up and tries to complete run with stale token_1 -> REJECTED
    stale_complete = repo.complete_run(run.id, token_1)
    assert stale_complete is False  # Fencing prevented stale write!

    # Verify run remains RUNNING by worker_beta
    current = repo.get_by_id(run.id)
    assert current is not None
    assert current.status == EvaluationRunStatus.RUNNING
    assert current.lease_token == token_2

    # 6. Worker 2 completes run with token_2 -> SUCCEEDS
    valid_complete = repo.complete_run(run.id, token_2)
    assert valid_complete is True
    completed_run = repo.get_by_id(run.id)
    assert completed_run is not None
    assert completed_run.status == EvaluationRunStatus.COMPLETED
    assert completed_run.completed_at is not None


def test_worker_reap_stale_exhausted_runs(db: Session) -> None:
    """Verifies that expired runs that have exhausted attempts are transitioned to FAILED."""
    _, definition, _, attempt, _ = create_test_attempt_and_submission(db)
    repo = EvaluationRunRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.RUNNING,
        evaluator_name="deterministic_mcq_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="rubric_hash_12345",
        submission_snapshot_hash="submission_hash_67890",
        delivery_attempts=3,
        max_delivery_attempts=3,
        lease_expires_at=datetime.now(UTC) - timedelta(minutes=5),  # Expired
    )
    repo.create_run(run)

    reaped_count = repo.reap_stale_exhausted_runs()
    assert reaped_count == 1

    reaped_run = repo.get_by_id(run.id)
    assert reaped_run is not None
    assert reaped_run.status == EvaluationRunStatus.FAILED
    assert reaped_run.error_message is not None


# ==============================================================================
# TaskEvaluation & Immutable Snapshot Tests
# ==============================================================================


def test_task_evaluation_immutable_snapshots_and_relationships(db: Session) -> None:
    """Verifies exact immutable snapshots and composite relational integrity on TaskEvaluation."""
    user, definition, task, attempt, submission = create_test_attempt_and_submission(db)
    run_repo = EvaluationRunRepository(db)
    task_eval_repo = TaskEvaluationRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.RUNNING,
        evaluator_name="deterministic_mcq_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="rubric_hash_12345",
        submission_snapshot_hash="submission_hash_67890",
    )
    run_repo.create_run(run)

    task_snapshot = {
        "question": "What is MVCC?",
        "choices": [{"id": "opt_1", "text": "Multi-Version Concurrency Control"}],
    }
    rubric_criteria_snapshot = [
        {"criterion_id": "c1", "name": "Understands MVCC", "eval_type": "CONFORMANCE"}
    ]
    rubric_metadata_snapshot = {
        "mcq_config": {"expected_option_ids": ["opt_1"], "selection_mode": "SINGLE"}
    }
    submission_snapshot = {"selected_option_ids": ["opt_1"]}

    task_eval = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_automated_complete=True,
        is_manual_complete=False,
        task_payload_snapshot=task_snapshot,
        rubric_criteria_snapshot=rubric_criteria_snapshot,
        rubric_metadata_snapshot=rubric_metadata_snapshot,
        submission_payload_snapshot=submission_snapshot,
        evaluator_version="mcq_evaluator_v1.0.0",
        schema_version=1,
        summary="Candidate answered correctly.",
    )
    saved = task_eval_repo.create_task_evaluation(task_eval)
    assert saved.id is not None
    assert saved.participation_status == ParticipationStatus.ATTEMPTED

    # Verify immutable snapshot preservation
    fetched = task_eval_repo.get_by_id(saved.id)
    assert fetched is not None
    assert fetched.task_payload_snapshot == task_snapshot
    assert fetched.rubric_criteria_snapshot == rubric_criteria_snapshot
    assert fetched.rubric_metadata_snapshot == rubric_metadata_snapshot
    assert fetched.submission_payload_snapshot == submission_snapshot
    assert fetched.evaluator_version == "mcq_evaluator_v1.0.0"

    # Verify relationships
    assert fetched.evaluation_run.id == run.id
    assert fetched.submission.id == submission.id
    assert fetched.task.id == task.id


def test_task_evaluation_composite_foreign_key_integrity(db: Session) -> None:
    """Verifies that TaskEvaluation rejects mismatched definitions or attempts."""
    bind = db.get_bind()
    is_sqlite = bool(bind and bind.dialect.name == "sqlite")
    engine_obj: Any = getattr(bind, "engine", bind)
    if is_sqlite:
        with engine_obj.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as raw_conn:
            raw_conn.execute(text("PRAGMA foreign_keys = ON;"))

    try:
        user, definition, task, attempt, submission = (
            create_test_attempt_and_submission(db)
        )
        other_definition = create_test_definition(db, "other-def", 1)
        run_repo = EvaluationRunRepository(db)

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.RUNNING,
            evaluator_name="deterministic_mcq_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="rubric_hash_12345",
            submission_snapshot_hash="submission_hash_67890",
        )
        run_repo.create_run(run)

        # Attempting to insert a TaskEvaluation with mismatched assessment_definition_id
        # must fail composite FK fk_task_evaluations_run
        with pytest.raises(IntegrityError):
            with db.begin_nested():
                mismatched_eval = TaskEvaluation(
                    evaluation_run_id=run.id,
                    attempt_id=attempt.id,
                    task_id=task.id,
                    assessment_definition_id=other_definition.id,  # Mismatched definition!
                    participation_status=ParticipationStatus.ATTEMPTED,
                    evaluation_mode=EvaluationMode.AUTOMATED,
                    task_payload_snapshot={},
                    rubric_criteria_snapshot=[],
                    rubric_metadata_snapshot={},
                    submission_payload_snapshot={},
                    evaluator_version="mcq_evaluator_v1.0.0",
                )
                db.add(mismatched_eval)
                db.flush()
    finally:
        if is_sqlite:
            db.rollback()
            with engine_obj.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as raw_conn:
                raw_conn.execute(text("PRAGMA foreign_keys = OFF;"))
                assert raw_conn.execute(text("PRAGMA foreign_keys")).scalar() == 0


# ==============================================================================
# CriterionEvaluation Tests: Determinations and Constraints
# ==============================================================================


def test_criterion_evaluation_determinations_including_not_evaluated(
    db: Session,
) -> None:
    """Verifies criterion determination outcomes, specifically supporting NOT_EVALUATED."""
    _, definition, task, attempt, submission = create_test_attempt_and_submission(db)
    run_repo = EvaluationRunRepository(db)
    task_eval_repo = TaskEvaluationRepository(db)
    crit_repo = CriterionEvaluationRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.RUNNING,
        evaluator_name="deterministic_mcq_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="rubric_hash_12345",
        submission_snapshot_hash="submission_hash_67890",
    )
    run_repo.create_run(run)

    task_eval = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.UNATTEMPTED,  # Candidate skipped task
        evaluation_mode=EvaluationMode.AUTOMATED,
        task_payload_snapshot={},
        rubric_criteria_snapshot=[],
        rubric_metadata_snapshot={},
        submission_payload_snapshot={},
        evaluator_version="mcq_evaluator_v1.0.0",
    )
    task_eval_repo.create_task_evaluation(task_eval)

    # 1. Persist NOT_EVALUATED for an unattempted/skipped criterion
    c_skipped = CriterionEvaluation(
        task_evaluation_id=task_eval.id,
        criterion_id="crit_skipped",
        determination=CriterionDetermination.NOT_EVALUATED,
        rationale="Candidate did not attempt this task; criterion was not evaluated.",
        observed_facts={"selected_options": []},
        is_final=True,
    )
    crit_repo.create_criterion_evaluation(c_skipped)

    # 2. Persist other valid qualitative determinations
    c_met = CriterionEvaluation(
        task_evaluation_id=task_eval.id,
        criterion_id="crit_met",
        determination=CriterionDetermination.MET,
        rationale="Answer matched expected key.",
    )
    c_part = CriterionEvaluation(
        task_evaluation_id=task_eval.id,
        criterion_id="crit_part",
        determination=CriterionDetermination.PARTIALLY_MET,
        rationale="Selected subset of correct answers.",
    )
    c_not_met = CriterionEvaluation(
        task_evaluation_id=task_eval.id,
        criterion_id="crit_not_met",
        determination=CriterionDetermination.NOT_MET,
        rationale="Selected incorrect option.",
    )
    c_inconcl = CriterionEvaluation(
        task_evaluation_id=task_eval.id,
        criterion_id="crit_inconcl",
        determination=CriterionDetermination.INCONCLUSIVE,
        rationale="Ambiguous submission.",
    )
    c_na = CriterionEvaluation(
        task_evaluation_id=task_eval.id,
        criterion_id="crit_na",
        determination=CriterionDetermination.NOT_APPLICABLE,
        rationale="Conditional branch not triggered.",
    )
    crit_repo.create_batch([c_met, c_part, c_not_met, c_inconcl, c_na])

    all_crits = crit_repo.list_by_task_evaluation_id(task_eval.id)
    assert len(all_crits) == 6
    determinations = {c.criterion_id: c.determination for c in all_crits}
    assert determinations["crit_skipped"] == CriterionDetermination.NOT_EVALUATED
    assert determinations["crit_met"] == CriterionDetermination.MET
    assert determinations["crit_part"] == CriterionDetermination.PARTIALLY_MET
    assert determinations["crit_not_met"] == CriterionDetermination.NOT_MET
    assert determinations["crit_inconcl"] == CriterionDetermination.INCONCLUSIVE
    assert determinations["crit_na"] == CriterionDetermination.NOT_APPLICABLE


def test_criterion_evaluation_empty_rationale_rejected(db: Session) -> None:
    """Verifies that CriterionEvaluation rejects empty rationale via check constraint."""
    _, definition, task, attempt, submission = create_test_attempt_and_submission(db)
    run_repo = EvaluationRunRepository(db)
    task_eval_repo = TaskEvaluationRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.RUNNING,
        evaluator_name="deterministic_mcq_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="rubric_hash_12345",
        submission_snapshot_hash="submission_hash_67890",
    )
    run_repo.create_run(run)

    task_eval = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        task_payload_snapshot={},
        rubric_criteria_snapshot=[],
        rubric_metadata_snapshot={},
        submission_payload_snapshot={},
        evaluator_version="mcq_evaluator_v1.0.0",
    )
    task_eval_repo.create_task_evaluation(task_eval)

    empty_crit = CriterionEvaluation(
        task_evaluation_id=task_eval.id,
        criterion_id="crit_invalid",
        determination=CriterionDetermination.MET,
        rationale="   ",  # Blank rationale
    )
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.add(empty_crit)
            db.flush()


# ==============================================================================
# ManualReview & ManualCriterionReview Tests: Revisions & RESTRICT
# ==============================================================================


def test_manual_review_revisions_and_criterion_reviews(db: Session) -> None:
    """Verifies manual review draft/submission, explicit criterion models, and revision history."""
    user, definition, task, attempt, submission = create_test_attempt_and_submission(db)
    reviewer = create_test_user(db, "reviewer")
    run_repo = EvaluationRunRepository(db)
    task_eval_repo = TaskEvaluationRepository(db)
    review_repo = ManualReviewRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        evaluator_name="deterministic_mcq_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="rubric_hash_12345",
        submission_snapshot_hash="submission_hash_67890",
    )
    run_repo.create_run(run)

    task_eval = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        task_payload_snapshot={},
        rubric_criteria_snapshot=[
            {"criterion_id": "architecture_design", "name": "Architecture Design"}
        ],
        rubric_metadata_snapshot={},
        submission_payload_snapshot={},
        evaluator_version="manual_rubric_v1.0.0",
    )
    task_eval_repo.create_task_evaluation(task_eval)

    # 1. Reviewer claims task evaluation
    claimed = task_eval_repo.claim_for_review(task_eval.id, reviewer.id)
    assert claimed is True
    refetched_eval = task_eval_repo.get_by_id(task_eval.id)
    assert refetched_eval is not None
    assert refetched_eval.assigned_reviewer_id == reviewer.id
    assert refetched_eval.assignment_status == ReviewAssignmentStatus.IN_REVIEW

    # 2. Reviewer creates revision 1 in DRAFT
    rev_1 = ManualReview(
        task_evaluation_id=task_eval.id,
        reviewer_id=reviewer.id,
        status=ManualReviewStatus.DRAFT,
        candidate_feedback="Good initial structure.",
        internal_notes="Candidate missed locking edge case.",
    )
    review_repo.create_manual_review(rev_1)

    # 3. Add explicit ManualCriterionReview entries
    crit_rev_1 = ManualCriterionReview(
        manual_review_id=rev_1.id,
        criterion_id="architecture_design",
        determination=CriterionDetermination.PARTIALLY_MET,
        reviewer_comments="Solid design but lacks distributed locking details.",
    )
    review_repo.add_criterion_reviews([crit_rev_1])

    # 4. Submit revision 1
    submitted_rev_1 = review_repo.submit_review(
        rev_1.id,
        candidate_feedback="Clear architectural diagrams.",
        internal_notes="Calibrated with senior reviewer.",
    )
    assert submitted_rev_1 is not None
    assert submitted_rev_1.status == ManualReviewStatus.SUBMITTED
    assert submitted_rev_1.submitted_at is not None

    # 5. Senior calibration: Reviewer creates revision 2 (preserves revision 1!)
    rev_2 = ManualReview(
        task_evaluation_id=task_eval.id,
        reviewer_id=reviewer.id,
        status=ManualReviewStatus.DRAFT,
        candidate_feedback="Revised feedback after calibration.",
        internal_notes="Upgraded criterion after clarification.",
    )
    review_repo.create_manual_review(rev_2)

    crit_rev_2 = ManualCriterionReview(
        manual_review_id=rev_2.id,
        criterion_id="architecture_design",
        determination=CriterionDetermination.MET,
        reviewer_comments="Meets requirement after re-evaluating locking protocol.",
    )
    review_repo.add_criterion_reviews([crit_rev_2])

    submitted_rev_2 = review_repo.submit_review(rev_2.id)
    assert submitted_rev_2 is not None
    assert submitted_rev_2.status == ManualReviewStatus.SUBMITTED
    assert submitted_rev_2.submitted_at is not None

    # 6. Verify revision history is completely preserved
    all_reviews = review_repo.list_reviews_for_task(task_eval.id)
    assert len(all_reviews) == 2
    assert all_reviews[0].revision == 1
    assert all_reviews[0].status == ManualReviewStatus.SUBMITTED
    assert all_reviews[1].revision == 2
    assert all_reviews[1].status == ManualReviewStatus.SUBMITTED

    # Verify latest submitted review retrieval
    latest_rev = review_repo.get_latest_submitted_review(task_eval.id)
    assert latest_rev is not None
    assert latest_rev.revision == 2
    assert len(latest_rev.criterion_reviews) == 1
    assert latest_rev.criterion_reviews[0].determination == CriterionDetermination.MET


def test_manual_review_on_delete_restrict_protects_history(db: Session) -> None:
    """Verifies ON DELETE RESTRICT on fk_manual_reviews_task_evaluation prevents deleting TaskEvaluation."""
    bind = db.get_bind()
    is_sqlite = bool(bind and bind.dialect.name == "sqlite")
    engine_obj: Any = getattr(bind, "engine", bind)
    if is_sqlite:
        with engine_obj.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as raw_conn:
            raw_conn.execute(text("PRAGMA foreign_keys = ON;"))

    try:
        user, definition, task, attempt, submission = (
            create_test_attempt_and_submission(db)
        )
        reviewer = create_test_user(db, "reviewer")
        run_repo = EvaluationRunRepository(db)
        task_eval_repo = TaskEvaluationRepository(db)
        review_repo = ManualReviewRepository(db)

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
            evaluator_name="manual_rubric_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="rubric_hash_12345",
            submission_snapshot_hash="submission_hash_67890",
        )
        run_repo.create_run(run)

        task_eval = TaskEvaluation(
            evaluation_run_id=run.id,
            attempt_id=attempt.id,
            task_id=task.id,
            assessment_definition_id=definition.id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
            task_payload_snapshot={},
            rubric_criteria_snapshot=[],
            rubric_metadata_snapshot={},
            submission_payload_snapshot={},
            evaluator_version="manual_rubric_v1.0.0",
        )
        task_eval_repo.create_task_evaluation(task_eval)

        rev = ManualReview(
            task_evaluation_id=task_eval.id,
            reviewer_id=reviewer.id,
            revision=1,
            status=ManualReviewStatus.SUBMITTED,
            submitted_at=datetime.now(UTC),
        )
        review_repo.create_manual_review(rev)

        # Attempting to delete TaskEvaluation must raise IntegrityError because of ON DELETE RESTRICT
        with pytest.raises(IntegrityError):
            with db.begin_nested():
                db.delete(task_eval)
                db.flush()
    finally:
        if is_sqlite:
            db.rollback()
            with engine_obj.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as raw_conn:
                raw_conn.execute(text("PRAGMA foreign_keys = OFF;"))
                assert raw_conn.execute(text("PRAGMA foreign_keys")).scalar() == 0


# ==============================================================================
# Additional Audit Corrective Tests
# ==============================================================================


def test_evaluation_run_retry_with_backoff_and_invalid_token(db: Session) -> None:
    """Verifies run retry with exponential backoff and rejection of stale lease tokens."""
    _, definition, _, attempt, _ = create_test_attempt_and_submission(db)
    repo = EvaluationRunRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="h2",
    )
    repo.create_run(run)

    claimed_run, lease_token = repo.claim_run_for_worker(run.id, "worker-1")
    assert claimed_run is not None
    assert lease_token is not None

    # Stale / wrong worker attempt
    wrong_token = uuid.uuid4()
    retry_stale = repo.retry_run(run.id, wrong_token, backoff_seconds=60)
    assert retry_stale is False

    refetched = repo.get_by_id(run.id)
    assert refetched is not None
    assert refetched.status == EvaluationRunStatus.RUNNING

    # Valid worker retry with backoff
    now_before = datetime.now(UTC)
    retry_ok = repo.retry_run(
        run.id,
        lease_token,
        backoff_seconds=120,
        error_message="Transient network error",
    )
    assert retry_ok is True

    refetched = repo.get_by_id(run.id)
    assert refetched is not None
    assert refetched.status == EvaluationRunStatus.PENDING
    assert refetched.lease_token is None
    assert refetched.worker_id is None
    assert refetched.error_message == "Transient network error"
    assert refetched.backoff_until is not None
    backoff_utc = _ensure_utc(refetched.backoff_until)
    assert backoff_utc is not None
    assert backoff_utc >= now_before + timedelta(seconds=115)


def test_evaluation_run_fail_with_error_details(db: Session) -> None:
    """Verifies permanent run failure recording error details under lease fencing."""
    _, definition, _, attempt, _ = create_test_attempt_and_submission(db)
    repo = EvaluationRunRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="h2",
    )
    repo.create_run(run)

    claimed_run, lease_token = repo.claim_run_for_worker(run.id, "worker-1")
    assert claimed_run is not None
    assert lease_token is not None

    # Invalid token fails
    wrong_token = uuid.uuid4()
    assert (
        repo.fail_run(run.id, wrong_token, "Wrong token error", {"code": 500}) is False
    )

    # Valid token marks FAILED with structured details
    error_details = {"exit_code": 137, "reason": "OOMKilled", "memory_mb": 2048}
    fail_ok = repo.fail_run(
        run.id, lease_token, "Process terminated unexpectedly", error_details
    )
    assert fail_ok is True

    refetched = repo.get_by_id(run.id)
    assert refetched is not None
    assert refetched.status == EvaluationRunStatus.FAILED
    assert refetched.error_message == "Process terminated unexpectedly"
    assert refetched.error_details == error_details
    assert refetched.completed_at is not None
    assert refetched.lease_token is None
    assert refetched.worker_id is None


def test_evaluation_run_generic_update_rejection(db: Session) -> None:
    """Verifies generic EvaluationRunRepository.update() cannot bypass worker lease fencing."""
    _, definition, _, attempt, _ = create_test_attempt_and_submission(db)
    repo = EvaluationRunRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="h2",
    )
    repo.create_run(run)

    # Generic update attempting to modify worker-fenced status
    with pytest.raises(ValueError, match="worker-fenced"):
        repo.update(run, {"status": EvaluationRunStatus.COMPLETED})

    # Generic update attempting to steal worker_id
    with pytest.raises(ValueError, match="worker-fenced"):
        repo.update(run, {"worker_id": "rogue-worker"})

    # Generic update attempting to forge lease_token
    with pytest.raises(ValueError, match="worker-fenced"):
        repo.update(run, {"lease_token": uuid.uuid4()})


def test_task_evaluation_snapshot_update_rejection(db: Session) -> None:
    """Verifies TaskEvaluationRepository.update() rejects tampering with immutable snapshots."""
    _, definition, task, attempt, _ = create_test_attempt_and_submission(db)
    run_repo = EvaluationRunRepository(db)
    task_eval_repo = TaskEvaluationRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.RUNNING,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="h2",
    )
    run_repo.create_run(run)

    task_eval = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        task_payload_snapshot={"q": "Question 1"},
        rubric_criteria_snapshot=[{"criterion_id": "c1"}],
        rubric_metadata_snapshot={"weight": 1.0},
        submission_payload_snapshot={"answer": "A"},
        evaluator_version="v1.0.0",
        schema_version=1,
    )
    task_eval_repo.create_task_evaluation(task_eval)

    # Tampering with task payload snapshot must be rejected
    with pytest.raises(ValueError, match="immutable"):
        task_eval_repo.update(
            task_eval, {"task_payload_snapshot": {"q": "Tampered Question"}}
        )

    # Tampering with rubric criteria snapshot must be rejected
    with pytest.raises(ValueError, match="immutable"):
        task_eval_repo.update(task_eval, {"rubric_criteria_snapshot": []})

    # Tampering with evaluator_version must be rejected
    with pytest.raises(ValueError, match="immutable"):
        task_eval_repo.update(task_eval, {"evaluator_version": "v2.0.0"})

    # Tampering with schema_version must be rejected
    with pytest.raises(ValueError, match="immutable"):
        task_eval_repo.update(task_eval, {"schema_version": 2})

    # Updating mutable fields (like summary) must succeed
    updated = task_eval_repo.update(task_eval, {"summary": "Valid summary update"})
    assert updated.summary == "Valid summary update"


def test_manual_review_duplicate_draft_prevention_and_revision_allocation(
    db: Session,
) -> None:
    """Verifies at most one active DRAFT per reviewer and sequential revision allocation."""
    _, definition, task, attempt, _ = create_test_attempt_and_submission(db)
    reviewer = create_test_user(db, "rev_user")
    run_repo = EvaluationRunRepository(db)
    task_eval_repo = TaskEvaluationRepository(db)
    review_repo = ManualReviewRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="h2",
    )
    run_repo.create_run(run)

    task_eval = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        task_payload_snapshot={},
        rubric_criteria_snapshot=[{"criterion_id": "c1"}],
        rubric_metadata_snapshot={},
        submission_payload_snapshot={},
        evaluator_version="v1.0.0",
    )
    task_eval_repo.create_task_evaluation(task_eval)

    # 1. First draft created
    draft_1 = ManualReview(
        task_evaluation_id=task_eval.id,
        reviewer_id=reviewer.id,
        status=ManualReviewStatus.DRAFT,
    )
    created_1 = review_repo.create_manual_review(draft_1)
    assert created_1.revision == 1
    assert created_1.status == ManualReviewStatus.DRAFT

    # 2. Second draft creation via repository must be rejected
    draft_2 = ManualReview(
        task_evaluation_id=task_eval.id,
        reviewer_id=reviewer.id,
        status=ManualReviewStatus.DRAFT,
    )
    with pytest.raises(ValueError, match="active DRAFT"):
        review_repo.create_manual_review(draft_2)

    # 3. Direct DB insert of a second draft must also be rejected by partial unique index
    draft_duplicate_direct = ManualReview(
        task_evaluation_id=task_eval.id,
        reviewer_id=reviewer.id,
        revision=2,
        status=ManualReviewStatus.DRAFT,
    )
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.add(draft_duplicate_direct)
            db.flush()

    # 4. Submit draft 1
    submitted_1 = review_repo.submit_review(created_1.id)
    assert submitted_1 is not None
    assert submitted_1.status == ManualReviewStatus.SUBMITTED

    # 5. Now creating a second review is permitted and automatically allocated revision 2
    draft_next = ManualReview(
        task_evaluation_id=task_eval.id,
        reviewer_id=reviewer.id,
        status=ManualReviewStatus.DRAFT,
    )
    created_2 = review_repo.create_manual_review(draft_next)
    assert created_2.revision == 2
    assert created_2.status == ManualReviewStatus.DRAFT


def test_manual_review_submitted_idempotent(db: Session) -> None:
    """Verifies that submitting an already SUBMITTED review is strictly idempotent."""
    _, definition, task, attempt, _ = create_test_attempt_and_submission(db)
    reviewer = create_test_user(db, "idem_rev")
    run_repo = EvaluationRunRepository(db)
    task_eval_repo = TaskEvaluationRepository(db)
    review_repo = ManualReviewRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="h2",
    )
    run_repo.create_run(run)

    task_eval = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        task_payload_snapshot={},
        rubric_criteria_snapshot=[{"criterion_id": "c1"}],
        rubric_metadata_snapshot={},
        submission_payload_snapshot={},
        evaluator_version="v1.0.0",
    )
    task_eval_repo.create_task_evaluation(task_eval)

    review = ManualReview(
        task_evaluation_id=task_eval.id,
        reviewer_id=reviewer.id,
        status=ManualReviewStatus.DRAFT,
    )
    review_repo.create_manual_review(review)

    # First submission
    sub_1 = review_repo.submit_review(
        review.id,
        candidate_feedback="Initial feedback",
        internal_notes="Initial notes",
    )
    assert sub_1 is not None
    assert sub_1.status == ManualReviewStatus.SUBMITTED
    first_submitted_at = sub_1.submitted_at
    first_updated_at = sub_1.updated_at

    # Second submission attempt with different data must be a no-op
    sub_2 = review_repo.submit_review(
        review.id,
        candidate_feedback="Attempted overwrite feedback",
        internal_notes="Attempted overwrite notes",
    )
    assert sub_2 is not None
    assert sub_2.status == ManualReviewStatus.SUBMITTED
    assert sub_2.candidate_feedback == "Initial feedback"
    assert sub_2.internal_notes == "Initial notes"
    assert sub_2.submitted_at == first_submitted_at
    assert sub_2.updated_at == first_updated_at


def test_manual_review_submitted_child_mutation_rejected(db: Session) -> None:
    """Verifies that criterion reviews cannot be added or mutated once parent review is SUBMITTED."""
    _, definition, task, attempt, _ = create_test_attempt_and_submission(db)
    reviewer = create_test_user(db, "mut_rev")
    run_repo = EvaluationRunRepository(db)
    task_eval_repo = TaskEvaluationRepository(db)
    review_repo = ManualReviewRepository(db)
    crit_review_repo = ManualCriterionReviewRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="h2",
    )
    run_repo.create_run(run)

    task_eval = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        task_payload_snapshot={},
        rubric_criteria_snapshot=[{"criterion_id": "c1"}, {"criterion_id": "c2"}],
        rubric_metadata_snapshot={},
        submission_payload_snapshot={},
        evaluator_version="v1.0.0",
    )
    task_eval_repo.create_task_evaluation(task_eval)

    review = ManualReview(
        task_evaluation_id=task_eval.id,
        reviewer_id=reviewer.id,
        status=ManualReviewStatus.DRAFT,
    )
    review_repo.create_manual_review(review)

    crit_1 = ManualCriterionReview(
        manual_review_id=review.id,
        criterion_id="c1",
        determination=CriterionDetermination.MET,
        reviewer_comments="Well structured",
    )
    review_repo.add_criterion_reviews([crit_1])

    # Submit parent review
    review_repo.submit_review(review.id)

    # 1. Adding a new criterion review must be rejected
    crit_2 = ManualCriterionReview(
        manual_review_id=review.id,
        criterion_id="c2",
        determination=CriterionDetermination.NOT_MET,
        reviewer_comments="Missing edge case",
    )
    with pytest.raises(ValueError, match="SUBMITTED"):
        review_repo.add_criterion_reviews([crit_2])

    # 2. Modifying an existing criterion review via review_repo must be rejected
    with pytest.raises(ValueError, match="SUBMITTED"):
        review_repo.update_criterion_review(
            crit_1, {"reviewer_comments": "Tampered comments"}
        )

    # 3. Modifying an existing criterion review via crit_review_repo must be rejected
    with pytest.raises(ValueError, match="SUBMITTED"):
        crit_review_repo.update(crit_1, {"reviewer_comments": "Tampered comments"})

    # 4. Modifying the parent review via review_repo.update must also be rejected
    with pytest.raises(ValueError, match="SUBMITTED"):
        review_repo.update(review, {"candidate_feedback": "Tampered feedback"})


def test_manual_review_invalid_or_cross_task_criterion_id_rejected(
    db: Session,
) -> None:
    """Verifies that criterion reviews must match the parent TaskEvaluation's rubric snapshot."""
    _, definition, task, attempt, _ = create_test_attempt_and_submission(db)
    reviewer = create_test_user(db, "val_rev")
    run_repo = EvaluationRunRepository(db)
    task_eval_repo = TaskEvaluationRepository(db)
    review_repo = ManualReviewRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="h2",
    )
    run_repo.create_run(run)

    task_eval = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        task_payload_snapshot={},
        rubric_criteria_snapshot=[
            {"criterion_id": "correctness"},
            {"id": "code_style"},
        ],
        rubric_metadata_snapshot={},
        submission_payload_snapshot={},
        evaluator_version="v1.0.0",
    )
    task_eval_repo.create_task_evaluation(task_eval)

    review = ManualReview(
        task_evaluation_id=task_eval.id,
        reviewer_id=reviewer.id,
        status=ManualReviewStatus.DRAFT,
    )
    review_repo.create_manual_review(review)

    # Cross-task or completely unknown criterion ID
    c_cross = ManualCriterionReview(
        manual_review_id=review.id,
        criterion_id="distributed_consensus",
        determination=CriterionDetermination.NOT_MET,
        reviewer_comments="Unknown criterion",
    )
    with pytest.raises(ValueError, match="invalid, missing, or does not exist"):
        review_repo.add_criterion_reviews([c_cross])

    # Misspelled criterion ID
    c_typo = ManualCriterionReview(
        manual_review_id=review.id,
        criterion_id="corectness",
        determination=CriterionDetermination.MET,
        reviewer_comments="Typo criterion",
    )
    with pytest.raises(ValueError, match="invalid, missing, or does not exist"):
        review_repo.add_criterion_reviews([c_typo])

    # Valid criteria (one with criterion_id, one with id) succeed
    c_valid_1 = ManualCriterionReview(
        manual_review_id=review.id,
        criterion_id="correctness",
        determination=CriterionDetermination.MET,
        reviewer_comments="Correct implementation",
    )
    c_valid_2 = ManualCriterionReview(
        manual_review_id=review.id,
        criterion_id="code_style",
        determination=CriterionDetermination.PARTIALLY_MET,
        reviewer_comments="Follows PEP8 mostly",
    )
    added = review_repo.add_criterion_reviews([c_valid_1, c_valid_2])
    assert len(added) == 2


# ==============================================================================
# Milestone 4.3b.1 Tests: Polling, Fenced Persistence, Exhaustion & Stale Reaping
# ==============================================================================


def test_evaluation_run_poll_and_claim_queue_fifo(db: Session) -> None:
    """Verifies that poll_and_claim_next_run claims eligible runs in strict FIFO order."""
    _, definition, _, attempt, _ = create_test_attempt_and_submission(db)
    repo = EvaluationRunRepository(db)

    now = datetime.now(UTC)
    runs = [
        EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="test_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="h1",
            submission_snapshot_hash="s1",
            created_at=now - timedelta(minutes=30),
            delivery_attempts=0,
            max_delivery_attempts=3,
        ),
        EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=2,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="test_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="h2",
            submission_snapshot_hash="s2",
            created_at=now - timedelta(minutes=20),
            delivery_attempts=0,
            max_delivery_attempts=3,
        ),
        EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=3,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="test_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="h3",
            submission_snapshot_hash="s3",
            created_at=now - timedelta(minutes=10),
            delivery_attempts=0,
            max_delivery_attempts=3,
        ),
    ]
    for r in runs:
        repo.create_run(r)

    # Poll 1 -> run 1 (oldest)
    claimed_1, token_1 = repo.poll_and_claim_next_run("worker_1", 30)
    assert claimed_1 is not None and token_1 is not None
    assert claimed_1.id == runs[0].id
    assert claimed_1.run_number == 1
    assert claimed_1.status == EvaluationRunStatus.RUNNING
    assert claimed_1.delivery_attempts == 1

    # Poll 2 -> run 2
    claimed_2, token_2 = repo.poll_and_claim_next_run("worker_1", 30)
    assert claimed_2 is not None and token_2 is not None
    assert claimed_2.id == runs[1].id
    assert claimed_2.run_number == 2
    assert claimed_2.status == EvaluationRunStatus.RUNNING
    assert claimed_2.delivery_attempts == 1

    # Poll 3 -> run 3
    claimed_3, token_3 = repo.poll_and_claim_next_run("worker_1", 30)
    assert claimed_3 is not None and token_3 is not None
    assert claimed_3.id == runs[2].id
    assert claimed_3.run_number == 3
    assert claimed_3.status == EvaluationRunStatus.RUNNING
    assert claimed_3.delivery_attempts == 1

    # Poll 4 -> None
    claimed_empty, token_empty = repo.poll_and_claim_next_run("worker_1", 30)
    assert claimed_empty is None
    assert token_empty is None


def test_evaluation_run_poll_and_claim_backoff_filtering(db: Session) -> None:
    """Verifies that poll_and_claim_next_run skips runs whose backoff_until is in the future."""
    _, definition, _, attempt, _ = create_test_attempt_and_submission(db)
    repo = EvaluationRunRepository(db)

    now = datetime.now(UTC)
    # Run 1: created earlier, but backed off 15 minutes into the future
    run_backed_off = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="s1",
        created_at=now - timedelta(minutes=20),
        backoff_until=now + timedelta(minutes=15),
        delivery_attempts=1,
        max_delivery_attempts=3,
    )
    # Run 2: created later, but ready to execute immediately
    run_ready = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=2,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h2",
        submission_snapshot_hash="s2",
        created_at=now - timedelta(minutes=10),
        backoff_until=None,
        delivery_attempts=0,
        max_delivery_attempts=3,
    )
    repo.create_run(run_backed_off)
    repo.create_run(run_ready)

    # First poll must skip run 1 and claim run 2
    claimed, token = repo.poll_and_claim_next_run("worker_backoff", 30)
    assert claimed is not None and token is not None
    assert claimed.id == run_ready.id
    assert claimed.run_number == 2
    assert claimed.status == EvaluationRunStatus.RUNNING
    assert claimed.backoff_until is None

    # Next poll finds no eligible runs because run 1 is still backed off
    claimed_none, token_none = repo.poll_and_claim_next_run("worker_backoff", 30)
    assert claimed_none is None
    assert token_none is None

    # Simulate backoff expiration on run 1
    run_backed_off.backoff_until = datetime.now(UTC) - timedelta(seconds=10)
    db.flush()

    # Now run 1 becomes eligible and is claimed; backoff_until is reset to None
    claimed_1, token_1 = repo.poll_and_claim_next_run("worker_backoff", 30)
    assert claimed_1 is not None and token_1 is not None
    assert claimed_1.id == run_backed_off.id
    assert claimed_1.run_number == 1
    assert claimed_1.status == EvaluationRunStatus.RUNNING
    assert claimed_1.backoff_until is None


def test_evaluation_run_retry_exhaustion_transitions_to_failed(db: Session) -> None:
    """Verifies retry_run transitions to FAILED when max_delivery_attempts is reached."""
    _, definition, _, attempt, _ = create_test_attempt_and_submission(db)
    repo = EvaluationRunRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="s1",
        delivery_attempts=0,
        max_delivery_attempts=2,  # Exactly 2 delivery attempts allowed
    )
    repo.create_run(run)

    # Attempt 1: Claim and fail with retry
    claimed_1, token_1 = repo.poll_and_claim_next_run("worker_1", 30)
    assert claimed_1 is not None and token_1 is not None
    assert claimed_1.delivery_attempts == 1

    retry_1 = repo.retry_run(
        claimed_1.id,
        token_1,
        error_message="First attempt transient failure",
        backoff_seconds=5,
    )
    assert retry_1 is True

    run_after_1 = repo.get_by_id(run.id)
    assert run_after_1 is not None
    assert run_after_1.status == EvaluationRunStatus.PENDING
    assert run_after_1.delivery_attempts == 1
    assert run_after_1.completed_at is None
    assert run_after_1.backoff_until is not None
    assert run_after_1.error_message == "First attempt transient failure"

    # Simulate backoff expiration
    run_after_1.backoff_until = None
    db.flush()

    # Attempt 2: Claim (reaches delivery_attempts == 2 == max_delivery_attempts)
    claimed_2, token_2 = repo.poll_and_claim_next_run("worker_2", 30)
    assert claimed_2 is not None and token_2 is not None
    assert claimed_2.delivery_attempts == 2

    # Second failure should detect exhaustion and transition directly to FAILED
    retry_2 = repo.retry_run(
        claimed_2.id,
        token_2,
        error_message="Second attempt permanent failure",
        backoff_seconds=10,
    )
    assert retry_2 is True

    run_after_2 = repo.get_by_id(run.id)
    assert run_after_2 is not None
    assert run_after_2.status == EvaluationRunStatus.FAILED
    assert run_after_2.completed_at is not None
    assert run_after_2.lease_token is None
    assert run_after_2.worker_id is None
    assert run_after_2.lease_expires_at is None
    assert run_after_2.error_message is not None
    assert "Second attempt permanent failure" in run_after_2.error_message
    assert "Exhausted maximum delivery attempts" in run_after_2.error_message

    # Ensure run is not stranded in PENDING and cannot be polled again
    claimed_none, token_none = repo.poll_and_claim_next_run("worker_3", 30)
    assert claimed_none is None
    assert token_none is None


def test_evaluation_run_reap_both_expired_running_and_exhausted_pending(
    db: Session,
) -> None:
    """Verifies reap_stale_exhausted_runs reaps expired RUNNING and stranded PENDING runs."""
    _, definition, _, attempt, _ = create_test_attempt_and_submission(db)
    repo = EvaluationRunRepository(db)

    now = datetime.now(UTC)

    # 1. Expired RUNNING run at delivery max (should be reaped)
    run_expired_running = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.RUNNING,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="s1",
        delivery_attempts=3,
        max_delivery_attempts=3,
        lease_expires_at=now - timedelta(minutes=10),
        lease_token=uuid.uuid4(),
        worker_id="stale_worker",
    )
    # 2. Stranded PENDING run at delivery max (should be reaped)
    run_stranded_pending = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=2,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h2",
        submission_snapshot_hash="s2",
        delivery_attempts=3,
        max_delivery_attempts=3,
        error_message="Old failure",
    )
    # 3. Healthy RUNNING run (lease active, should NOT be reaped)
    run_healthy_running = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=3,
        status=EvaluationRunStatus.RUNNING,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h3",
        submission_snapshot_hash="s3",
        delivery_attempts=1,
        max_delivery_attempts=3,
        lease_expires_at=now + timedelta(minutes=10),
        lease_token=uuid.uuid4(),
        worker_id="active_worker",
    )
    # 4. Healthy PENDING run (attempts remaining, should NOT be reaped)
    run_healthy_pending = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=4,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h4",
        submission_snapshot_hash="s4",
        delivery_attempts=1,
        max_delivery_attempts=3,
    )

    repo.create_run(run_expired_running)
    repo.create_run(run_stranded_pending)
    repo.create_run(run_healthy_running)
    repo.create_run(run_healthy_pending)

    reaped_count = repo.reap_stale_exhausted_runs()
    assert reaped_count == 2

    # Verify run 1 reaped
    db.refresh(run_expired_running)
    assert run_expired_running.status == EvaluationRunStatus.FAILED
    assert run_expired_running.completed_at is not None
    assert run_expired_running.lease_token is None
    assert run_expired_running.error_message is not None
    assert "Worker lease expired" in run_expired_running.error_message

    # Verify run 2 reaped
    db.refresh(run_stranded_pending)
    assert run_stranded_pending.status == EvaluationRunStatus.FAILED
    assert run_stranded_pending.completed_at is not None
    assert run_stranded_pending.error_message is not None
    assert "pending" in run_stranded_pending.error_message.lower()

    # Verify run 3 untouched
    db.refresh(run_healthy_running)
    assert run_healthy_running.status == EvaluationRunStatus.RUNNING
    assert run_healthy_running.completed_at is None
    assert run_healthy_running.worker_id == "active_worker"

    # Verify run 4 untouched
    db.refresh(run_healthy_pending)
    assert run_healthy_pending.status == EvaluationRunStatus.PENDING
    assert run_healthy_pending.completed_at is None


def test_evaluation_run_atomic_persistence_success(db: Session) -> None:
    """Verifies persist_evaluation_results writes tasks, criteria, and completes the run atomically."""
    _, definition, task, attempt, submission = create_test_attempt_and_submission(db)
    run_repo = EvaluationRunRepository(db)
    task_repo = TaskEvaluationRepository(db)
    crit_repo = CriterionEvaluationRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="deterministic_mcq_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="s1",
    )
    run_repo.create_run(run)

    claimed, token = run_repo.poll_and_claim_next_run("eval_worker", 60)
    assert claimed is not None and token is not None

    task_eval = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        task_payload_snapshot=task.payload,
        rubric_criteria_snapshot=[{"criterion_id": "c1"}, {"criterion_id": "c2"}],
        rubric_metadata_snapshot={},
        submission_payload_snapshot=submission.submission_payload,
        evaluator_version="v1.0.0",
    )
    crit_1 = CriterionEvaluation(
        task_evaluation_id=uuid.uuid4(),  # placeholder, set during atomic persist
        criterion_id="c1",
        determination=CriterionDetermination.MET,
        rationale="Selected option opt_1 is correct",
    )
    crit_2 = CriterionEvaluation(
        task_evaluation_id=uuid.uuid4(),
        criterion_id="c2",
        determination=CriterionDetermination.NOT_MET,
        rationale="Missing optional performance optimization",
    )

    success = run_repo.persist_evaluation_results(
        run_id=run.id,
        lease_token=token,
        task_evaluations=[(task_eval, [crit_1, crit_2])],
        final_status=EvaluationRunStatus.COMPLETED,
    )
    assert success is True

    # Verify run completion
    refreshed_run = run_repo.get_by_id(run.id)
    assert refreshed_run is not None
    assert refreshed_run.status == EvaluationRunStatus.COMPLETED
    assert refreshed_run.completed_at is not None
    assert refreshed_run.lease_token is None
    assert refreshed_run.worker_id is None

    # Verify TaskEvaluation persisted
    persisted_tasks = task_repo.list_by_run_id(run.id)
    assert len(persisted_tasks) == 1
    assert persisted_tasks[0].id == task_eval.id
    assert persisted_tasks[0].task_id == task.id

    # Verify CriterionEvaluations persisted and linked to task_evaluation
    persisted_crits = crit_repo.list_by_task_evaluation_id(task_eval.id)
    assert len(persisted_crits) == 2
    determinations = {c.criterion_id: c.determination for c in persisted_crits}
    assert determinations["c1"] == CriterionDetermination.MET
    assert determinations["c2"] == CriterionDetermination.NOT_MET


def test_evaluation_run_atomic_persistence_rollback_on_fence_failure(
    db: Session,
) -> None:
    """Verifies persist_evaluation_results rolls back completely when lease fencing fails."""
    _, definition, task, attempt, submission = create_test_attempt_and_submission(db)
    run_repo = EvaluationRunRepository(db)
    task_repo = TaskEvaluationRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="deterministic_mcq_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="s1",
    )
    run_repo.create_run(run)

    claimed, valid_token = run_repo.poll_and_claim_next_run("eval_worker", 60)
    assert claimed is not None and valid_token is not None

    task_eval = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        task_payload_snapshot=task.payload,
        rubric_criteria_snapshot=[{"criterion_id": "c1"}],
        rubric_metadata_snapshot={},
        submission_payload_snapshot=submission.submission_payload,
        evaluator_version="v1.0.0",
    )
    crit = CriterionEvaluation(
        task_evaluation_id=uuid.uuid4(),
        criterion_id="c1",
        determination=CriterionDetermination.MET,
        rationale="Valid answer",
    )

    # Attempt persistence with an invalid/stale lease token
    stale_token = uuid.uuid4()
    success = run_repo.persist_evaluation_results(
        run_id=run.id,
        lease_token=stale_token,
        task_evaluations=[(task_eval, [crit])],
        final_status=EvaluationRunStatus.COMPLETED,
    )
    assert success is False

    # Verify run was NOT completed and retains its original active token and status
    refreshed_run = run_repo.get_by_id(run.id)
    assert refreshed_run is not None
    assert refreshed_run.status == EvaluationRunStatus.RUNNING
    assert refreshed_run.completed_at is None
    assert refreshed_run.lease_token == valid_token

    # Verify no TaskEvaluation records were committed (rolled back)
    persisted_tasks = task_repo.list_by_run_id(run.id)
    assert len(persisted_tasks) == 0


def test_evaluation_run_atomic_persistence_rollback_on_child_insert_failure(
    db: Session,
) -> None:
    """Verifies that child insert/flush failure rolls back both parent completion and partial children."""
    _, definition, task, attempt, submission = create_test_attempt_and_submission(db)
    run_repo = EvaluationRunRepository(db)
    task_repo = TaskEvaluationRepository(db)
    crit_repo = CriterionEvaluationRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="deterministic_mcq_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="s1",
    )
    run_repo.create_run(run)

    claimed, valid_token = run_repo.poll_and_claim_next_run("eval_worker", 60)
    assert claimed is not None and valid_token is not None

    task_eval = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        task_payload_snapshot=task.payload,
        rubric_criteria_snapshot=[{"criterion_id": "c1"}, {"criterion_id": "c2"}],
        rubric_metadata_snapshot={},
        submission_payload_snapshot=submission.submission_payload,
        evaluator_version="v1.0.0",
    )
    # Valid criterion 1
    crit_1 = CriterionEvaluation(
        task_evaluation_id=uuid.uuid4(),
        criterion_id="c1",
        determination=CriterionDetermination.MET,
        rationale="Valid rationale",
    )
    # Invalid criterion 2: empty rationale violates check constraint ck_criterion_evaluations_rationale_not_empty
    crit_2 = CriterionEvaluation(
        task_evaluation_id=uuid.uuid4(),
        criterion_id="c2",
        determination=CriterionDetermination.NOT_MET,
        rationale="   ",  # Invalid blank rationale
    )

    # Persistence must fail during child insert flush and propagate IntegrityError
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        run_repo.persist_evaluation_results(
            run_id=run.id,
            lease_token=valid_token,
            task_evaluations=[(task_eval, [crit_1, crit_2])],
            final_status=EvaluationRunStatus.COMPLETED,
        )

    # Verify parent EvaluationRun was NOT completed and retains RUNNING status and lease token
    refreshed_run = run_repo.get_by_id(run.id)
    assert refreshed_run is not None
    assert refreshed_run.status == EvaluationRunStatus.RUNNING
    assert refreshed_run.completed_at is None
    assert refreshed_run.lease_token == valid_token
    assert refreshed_run.worker_id == "eval_worker"

    # Verify neither task nor criterion records were committed (complete atomic rollback)
    persisted_tasks = task_repo.list_by_run_id(run.id)
    assert len(persisted_tasks) == 0
    persisted_crits = crit_repo.list_by_task_evaluation_id(task_eval.id)
    assert len(persisted_crits) == 0


def test_evaluation_run_atomic_persistence_stale_worker_after_reclamation_rejected(
    db: Session,
) -> None:
    """Verifies a stale worker cannot persist results after another worker has reclaimed the run."""
    _, definition, task, attempt, submission = create_test_attempt_and_submission(db)
    run_repo = EvaluationRunRepository(db)
    task_repo = TaskEvaluationRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="s1",
        delivery_attempts=0,
        max_delivery_attempts=3,
    )
    run_repo.create_run(run)

    # 1. Worker 1 claims run
    claimed_w1, token_w1 = run_repo.poll_and_claim_next_run("worker_1", 30)
    assert claimed_w1 is not None and token_w1 is not None
    assert claimed_w1.worker_id == "worker_1"
    assert claimed_w1.delivery_attempts == 1

    # 2. Worker 1 stalls; lease expires
    claimed_w1.lease_expires_at = datetime.now(UTC) - timedelta(seconds=10)
    db.flush()

    # 3. Worker 2 claims the expired run; gets new token_w2
    claimed_w2, token_w2 = run_repo.poll_and_claim_next_run("worker_2", 60)
    assert claimed_w2 is not None and token_w2 is not None
    assert token_w2 != token_w1
    assert claimed_w2.worker_id == "worker_2"
    assert claimed_w2.delivery_attempts == 2

    # 4. Worker 1 wakes up and attempts to persist results with stale token_w1
    task_eval = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        task_payload_snapshot=task.payload,
        rubric_criteria_snapshot=[{"criterion_id": "c1"}],
        rubric_metadata_snapshot={},
        submission_payload_snapshot=submission.submission_payload,
        evaluator_version="v1.0.0",
    )
    crit = CriterionEvaluation(
        task_evaluation_id=uuid.uuid4(),
        criterion_id="c1",
        determination=CriterionDetermination.MET,
        rationale="Stale result",
    )

    success = run_repo.persist_evaluation_results(
        run_id=run.id,
        lease_token=token_w1,
        task_evaluations=[(task_eval, [crit])],
        final_status=EvaluationRunStatus.COMPLETED,
    )
    assert success is False

    # 5. Database state must remain owned by Worker 2
    refreshed = run_repo.get_by_id(run.id)
    assert refreshed is not None
    assert refreshed.status == EvaluationRunStatus.RUNNING
    assert refreshed.lease_token == token_w2
    assert refreshed.worker_id == "worker_2"
    assert refreshed.completed_at is None

    # Zero child records persisted
    assert len(task_repo.list_by_run_id(run.id)) == 0


def test_evaluation_run_terminal_runs_protected_from_retry_and_reaping(
    db: Session,
) -> None:
    """Verifies that terminal runs (COMPLETED / FAILED) cannot be overwritten by retry or stale reaping."""
    _, definition, _, attempt, _ = create_test_attempt_and_submission(db)
    repo = EvaluationRunRepository(db)

    # 1. Test COMPLETED run
    run_completed = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h1",
        submission_snapshot_hash="s1",
    )
    repo.create_run(run_completed)
    _, token_comp = repo.poll_and_claim_next_run("worker_comp", 30)
    assert token_comp is not None

    # Complete the run
    completed_ok = repo.complete_run(run_completed.id, token_comp)
    assert completed_ok is True

    db.refresh(run_completed)
    assert run_completed.status == EvaluationRunStatus.COMPLETED
    assert run_completed.lease_token is None
    assert run_completed.lease_expires_at is None
    assert run_completed.worker_id is None
    assert run_completed.completed_at is not None

    # Attempt retry on completed run -> REJECTED
    retry_comp_rejected = repo.retry_run(
        run_completed.id, token_comp, backoff_seconds=10, error_message="Belated error"
    )
    assert retry_comp_rejected is False

    # Attempt fail on completed run -> REJECTED
    fail_comp_rejected = repo.fail_run(
        run_completed.id, token_comp, error_message="Belated fail"
    )
    assert fail_comp_rejected is False

    # Attempt reap on completed run -> REJECTED (0 reaped)
    reaped = repo.reap_stale_exhausted_runs()
    assert reaped == 0

    db.refresh(run_completed)
    assert run_completed.status == EvaluationRunStatus.COMPLETED
    assert run_completed.completed_at is not None

    # 2. Test FAILED run
    run_failed = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=2,
        status=EvaluationRunStatus.PENDING,
        evaluator_name="test_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="h2",
        submission_snapshot_hash="s2",
    )
    repo.create_run(run_failed)
    _, token_fail = repo.poll_and_claim_next_run("worker_fail", 30)
    assert token_fail is not None

    # Fail the run
    failed_ok = repo.fail_run(run_failed.id, token_fail, error_message="Fatal crash")
    assert failed_ok is True

    db.refresh(run_failed)
    assert run_failed.status == EvaluationRunStatus.FAILED
    assert run_failed.lease_token is None
    assert run_failed.lease_expires_at is None
    assert run_failed.worker_id is None
    assert run_failed.completed_at is not None

    # Attempt retry on failed run -> REJECTED
    retry_fail_rejected = repo.retry_run(
        run_failed.id, token_fail, backoff_seconds=10, error_message="Late retry"
    )
    assert retry_fail_rejected is False

    # Attempt reap on failed run -> REJECTED (0 reaped)
    reaped_again = repo.reap_stale_exhausted_runs()
    assert reaped_again == 0

    db.refresh(run_failed)
    assert run_failed.status == EvaluationRunStatus.FAILED
