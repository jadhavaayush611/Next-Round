import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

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
    ParticipationStatus,
    ReviewAssignmentStatus,
    TaskEvaluation,
)
from app.models.evaluation_rubric import EvaluationMode, EvaluationRubric
from app.models.task_submission import TaskSubmission, TaskSubmissionStatus
from app.models.user import User
from app.repositories.evaluation import (
    CriterionEvaluationRepository,
    EvaluationRunRepository,
    TaskEvaluationRepository,
)
from app.workers.heartbeat import HeartbeatRunner


def _create_test_context(
    session: Session,
) -> tuple[
    User, AssessmentDefinition, AssessmentTask, AssessmentAttempt, TaskSubmission
]:
    """Helper creating user, definition, task, attempt, and submission in isolated PostgreSQL schema."""
    uid = uuid.uuid4().hex[:8]
    user = User(
        email=f"pg_eval_{uid}@nextround.in",
        name=f"User {uid}",
        hashed_password="hashed_pwd",
        username=f"pg_user_{uid}",
    )
    session.add(user)
    session.flush()

    definition = AssessmentDefinition(
        identifier=f"pg-eval-def-{uid}",
        version=1,
        title=f"Assessment Def {uid}",
        description="PostgreSQL concurrency testing.",
        assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
        difficulty=AssessmentDifficulty.INTERMEDIATE,
        duration_minutes=30,
        status=AssessmentStatus.PUBLISHED,
    )
    session.add(definition)
    session.flush()

    task = AssessmentTask(
        assessment_definition_id=definition.id,
        identifier="task-1",
        order_index=0,
        task_type=TaskType.MULTIPLE_CHOICE,
        title="Task 1",
        prompt="Select the correct answer.",
        payload={"choices": [{"id": "opt_1", "text": "Option 1"}]},
        task_metadata={},
    )
    session.add(task)
    session.flush()

    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.SUBMITTED,
        attempt_number=1,
        started_at=datetime.now(UTC),
        submitted_at=datetime.now(UTC),
    )
    session.add(attempt)
    session.flush()

    submission = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        revision=1,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt_1"]},
    )
    session.add(submission)
    session.commit()

    return user, definition, task, attempt, submission


# ==============================================================================
# Real PostgreSQL Concurrency Tests (FOR UPDATE SKIP LOCKED, Fencing, Atomic Rollback)
# ==============================================================================


@pytest.mark.postgres
def test_postgres_concurrent_claims_skip_locked_no_duplicates(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies that concurrent workers querying candidate runs using
    FOR UPDATE SKIP LOCKED claim distinct runs without collisions or deadlocks.
    """
    with postgres_session_factory() as session:
        _, definition, _, attempt, _ = _create_test_context(session)
        repo = EvaluationRunRepository(session)

        # Seed 8 pending runs in FIFO order
        run_ids: list[uuid.UUID] = []
        now = datetime.now(UTC)
        for i in range(1, 9):
            run = EvaluationRun(
                attempt_id=attempt.id,
                assessment_definition_id=definition.id,
                run_number=i,
                status=EvaluationRunStatus.PENDING,
                evaluator_name="test_pg_evaluator",
                evaluator_version="v1.0.0",
                schema_version=1,
                rubric_snapshot_hash="hash",
                submission_snapshot_hash="hash",
                created_at=now + timedelta(seconds=i),
                delivery_attempts=0,
                max_delivery_attempts=3,
            )
            repo.create_run(run)
            run_ids.append(run.id)
        session.commit()

    # Launch 4 concurrent workers competing for the 8 runs
    claimed_by_worker: dict[str, list[uuid.UUID]] = {
        f"worker_{w}": [] for w in range(4)
    }
    errors: list[Exception] = []

    def worker_claim_loop(worker_id: str) -> None:
        try:
            while True:
                with postgres_session_factory() as worker_session:
                    w_repo = EvaluationRunRepository(worker_session)
                    claimed_run, token = w_repo.poll_and_claim_next_run(
                        worker_id=worker_id, lease_duration_seconds=60
                    )
                    if claimed_run is None or token is None:
                        break
                    worker_session.commit()
                    claimed_by_worker[worker_id].append(claimed_run.id)
        except Exception as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=worker_claim_loop, args=(f"worker_{w}",))
        for w in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(errors) == 0, f"Concurrent workers encountered errors: {errors}"

    all_claimed = [rid for claims in claimed_by_worker.values() for rid in claims]
    assert len(all_claimed) == 8, f"Expected 8 claimed runs, got {len(all_claimed)}"

    # Invariant: Zero duplicate claims across concurrent workers
    assert len(set(all_claimed)) == 8, (
        "Duplicate claims detected under FOR UPDATE SKIP LOCKED!"
    )


@pytest.mark.postgres
def test_postgres_lease_expiry_and_reclamation(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """Verifies that expired leases are safely reclaimed by concurrent workers under real PostgreSQL."""
    with postgres_session_factory() as session:
        _, definition, _, attempt, _ = _create_test_context(session)
        repo = EvaluationRunRepository(session)

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="test_pg_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash",
            submission_snapshot_hash="hash",
            delivery_attempts=0,
            max_delivery_attempts=3,
        )
        repo.create_run(run)
        session.commit()

        # Worker 1 claims with a short 1-second lease
        claimed_w1, token_w1 = repo.poll_and_claim_next_run(
            "worker_1", lease_duration_seconds=1
        )
        assert claimed_w1 is not None and token_w1 is not None
        assert claimed_w1.delivery_attempts == 1
        session.commit()

    # Wait for the lease to expire
    time.sleep(1.2)

    # Worker 2 polls and claims the expired run
    with postgres_session_factory() as session2:
        repo2 = EvaluationRunRepository(session2)
        claimed_w2, token_w2 = repo2.poll_and_claim_next_run(
            "worker_2", lease_duration_seconds=60
        )
        assert claimed_w2 is not None and token_w2 is not None
        assert claimed_w2.id == run.id
        assert claimed_w2.worker_id == "worker_2"
        assert claimed_w2.delivery_attempts == 2
        assert token_w2 != token_w1
        session2.commit()


@pytest.mark.postgres
def test_postgres_stale_worker_fencing(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """Verifies that a stale worker cannot persist results after another worker reclaims the run in PostgreSQL."""
    with postgres_session_factory() as session:
        _, definition, task, attempt, submission = _create_test_context(session)
        repo = EvaluationRunRepository(session)

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="test_pg_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash",
            submission_snapshot_hash="hash",
            delivery_attempts=0,
            max_delivery_attempts=3,
        )
        repo.create_run(run)
        session.commit()

        # Worker 1 claims run
        claimed_w1, token_w1 = repo.poll_and_claim_next_run(
            "worker_1", lease_duration_seconds=1
        )
        assert claimed_w1 is not None and token_w1 is not None
        session.commit()

    # Expire lease
    time.sleep(1.2)

    # Worker 2 reclaims
    with postgres_session_factory() as session2:
        repo2 = EvaluationRunRepository(session2)
        claimed_w2, token_w2 = repo2.poll_and_claim_next_run(
            "worker_2", lease_duration_seconds=60
        )
        assert claimed_w2 is not None and token_w2 is not None
        session2.commit()

    # Worker 1 attempts persistence with stale token_w1
    with postgres_session_factory() as session1:
        repo1 = EvaluationRunRepository(session1)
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

        success = repo1.persist_evaluation_results(
            run_id=run.id,
            lease_token=token_w1,
            task_evaluations=[(task_eval, [crit])],
            final_status=EvaluationRunStatus.COMPLETED,
        )
        session1.commit()
        assert success is False

    # Verify run remains owned by Worker 2 with zero child records
    with postgres_session_factory() as verify_session:
        v_repo = EvaluationRunRepository(verify_session)
        v_task_repo = TaskEvaluationRepository(verify_session)
        refreshed = v_repo.get_by_id(run.id)
        assert refreshed is not None
        assert refreshed.status == EvaluationRunStatus.RUNNING
        assert refreshed.lease_token == token_w2
        assert refreshed.worker_id == "worker_2"
        assert len(v_task_repo.list_by_run_id(run.id)) == 0


@pytest.mark.postgres
def test_postgres_heartbeat_renewal_prevents_reclamation(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """Verifies that active heartbeat renewal prevents lease expiration and reclamation under real PostgreSQL."""
    with postgres_session_factory() as session:
        _, definition, _, attempt, _ = _create_test_context(session)
        repo = EvaluationRunRepository(session)

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="test_pg_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash",
            submission_snapshot_hash="hash",
            delivery_attempts=0,
            max_delivery_attempts=3,
        )
        repo.create_run(run)
        session.commit()

        # Worker 1 claims with 2-second lease
        claimed_w1, token_w1 = repo.poll_and_claim_next_run(
            "worker_1", lease_duration_seconds=2
        )
        assert claimed_w1 is not None and token_w1 is not None
        session.commit()

    # Start HeartbeatRunner with 0.5s interval and 3s lease extension
    heartbeat = HeartbeatRunner(
        session_factory=postgres_session_factory,
        run_id=run.id,
        lease_token=token_w1,
        lease_duration_seconds=3,
        heartbeat_interval_seconds=0.5,
    )
    heartbeat.start()

    try:
        # Wait 2.2s (longer than initial 2s lease)
        time.sleep(2.2)

        # Worker 2 attempts to claim; must fail because heartbeat continually renewed the lease
        with postgres_session_factory() as session2:
            repo2 = EvaluationRunRepository(session2)
            claimed_w2, token_w2 = repo2.poll_and_claim_next_run(
                "worker_2", lease_duration_seconds=60
            )
            assert claimed_w2 is None
            assert token_w2 is None
    finally:
        heartbeat.stop(timeout=2.0)

    # Worker 1's token is preserved
    assert heartbeat.renewal_count >= 2
    assert heartbeat.lease_lost is False


@pytest.mark.postgres
def test_postgres_atomic_persistence_rollback_on_failure(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """Verifies that PostgreSQL row-lock and savepoint isolation completely rolls back on child failure."""
    with postgres_session_factory() as session:
        _, definition, task, attempt, submission = _create_test_context(session)
        run_repo = EvaluationRunRepository(session)
        task_repo = TaskEvaluationRepository(session)
        crit_repo = CriterionEvaluationRepository(session)

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="test_pg_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash",
            submission_snapshot_hash="hash",
        )
        run_repo.create_run(run)
        claimed, token = run_repo.poll_and_claim_next_run(
            "worker_pg", lease_duration_seconds=60
        )
        assert claimed is not None and token is not None
        session.commit()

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
            task_evaluation_id=uuid.uuid4(),
            criterion_id="c1",
            determination=CriterionDetermination.MET,
            rationale="Valid rationale",
        )
        # Violates check constraint ck_criterion_evaluations_rationale_not_empty
        crit_2 = CriterionEvaluation(
            task_evaluation_id=uuid.uuid4(),
            criterion_id="c2",
            determination=CriterionDetermination.NOT_MET,
            rationale="   ",  # Invalid blank rationale
        )

        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError):
            run_repo.persist_evaluation_results(
                run_id=run.id,
                lease_token=token,
                task_evaluations=[(task_eval, [crit_1, crit_2])],
                final_status=EvaluationRunStatus.COMPLETED,
            )
        session.rollback()

        # Verify parent remains in RUNNING status and lease token is intact
        refreshed = run_repo.get_by_id(run.id)
        assert refreshed is not None
        assert refreshed.status == EvaluationRunStatus.RUNNING
        assert refreshed.lease_token == token

        # Verify zero child records in PostgreSQL schema
        assert len(task_repo.list_by_run_id(run.id)) == 0
        assert len(crit_repo.list_by_task_evaluation_id(task_eval.id)) == 0


@pytest.mark.postgres
def test_postgres_retry_reaper_terminal_protection(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """Verifies that terminal COMPLETED and FAILED runs in PostgreSQL cannot be overwritten by retry or reaping."""
    with postgres_session_factory() as session:
        _, definition, _, attempt, _ = _create_test_context(session)
        repo = EvaluationRunRepository(session)

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="test_pg_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash",
            submission_snapshot_hash="hash",
        )
        repo.create_run(run)
        claimed, token = repo.poll_and_claim_next_run(
            "worker_comp", lease_duration_seconds=30
        )
        assert claimed is not None and token is not None
        session.commit()

        # Complete the run
        completed = repo.complete_run(run.id, token)
        assert completed is True
        session.commit()

        # Attempt to retry completed run -> must return False
        retried = repo.retry_run(run.id, token, backoff_seconds=10)
        assert retried is False

        # Attempt to reap completed run -> 0 reaped
        reaped = repo.reap_stale_exhausted_runs()
        assert reaped == 0

        # Run remains COMPLETED with completed_at timestamp
        refreshed = repo.get_by_id(run.id)
        assert refreshed is not None
        assert refreshed.status == EvaluationRunStatus.COMPLETED
        assert refreshed.completed_at is not None


@pytest.mark.postgres
def test_postgres_retry_reaper_concurrency_exhaustion(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """Verifies that when delivery attempts reach max, candidate selection excludes run and reaper marks it FAILED."""
    with postgres_session_factory() as session:
        _, definition, _, attempt, _ = _create_test_context(session)
        repo = EvaluationRunRepository(session)

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="test_pg_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash",
            submission_snapshot_hash="hash",
            delivery_attempts=2,
            max_delivery_attempts=3,
        )
        repo.create_run(run)
        claimed, token = repo.poll_and_claim_next_run(
            "worker_exhaust", lease_duration_seconds=1
        )
        assert claimed is not None and token is not None
        assert claimed.delivery_attempts == 3  # Reached max delivery attempts!
        session.commit()

    # Expire lease
    time.sleep(1.2)

    # Worker 2 attempts poll_and_claim -> should be None because delivery_attempts >= max_delivery_attempts
    with postgres_session_factory() as session2:
        repo2 = EvaluationRunRepository(session2)
        claimed_w2, token_w2 = repo2.poll_and_claim_next_run(
            "worker_blocked", lease_duration_seconds=60
        )
        assert claimed_w2 is None
        assert token_w2 is None

        # Dual-condition reaper reaps the exhausted expired run
        reaped = repo2.reap_stale_exhausted_runs()
        assert reaped == 1
        session2.commit()

        refreshed = repo2.get_by_id(run.id)
        assert refreshed is not None
        assert refreshed.status == EvaluationRunStatus.FAILED
        assert refreshed.completed_at is not None
        assert "Worker lease expired after exhausting all delivery attempts" in (
            refreshed.error_message or ""
        )


@pytest.mark.postgres
def test_postgres_concurrent_retry_reaper_terminal_race(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies concurrent race conditions between worker completion, reaper execution,
    and concurrent polling under real PostgreSQL row-locks and transactions.
    Proves terminal states cannot be resurrected, corrupted, or overwritten.
    """
    with postgres_session_factory() as session:
        _, definition, _, attempt, _ = _create_test_context(session)
        repo = EvaluationRunRepository(session)

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="test_pg_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash",
            submission_snapshot_hash="hash",
            delivery_attempts=2,
            max_delivery_attempts=3,
        )
        repo.create_run(run)
        claimed, token = repo.poll_and_claim_next_run(
            "worker_race", lease_duration_seconds=1
        )
        assert claimed is not None and token is not None
        assert claimed.delivery_attempts == 3
        run_id = run.id
        session.commit()

    # Allow lease to expire so reaper becomes eligible
    time.sleep(1.2)

    barrier = threading.Barrier(3)
    results: dict[str, Any] = {}
    exceptions: list[Exception] = []

    def worker_complete_action() -> None:
        try:
            barrier.wait()
            with postgres_session_factory() as s1:
                r1 = EvaluationRunRepository(s1)
                results["complete"] = r1.complete_run(run_id, token)
                s1.commit()
        except Exception as exc:
            exceptions.append(exc)

    def reaper_action() -> None:
        try:
            barrier.wait()
            with postgres_session_factory() as s2:
                r2 = EvaluationRunRepository(s2)
                results["reaped"] = r2.reap_stale_exhausted_runs()
                s2.commit()
        except Exception as exc:
            exceptions.append(exc)

    def concurrent_claim_action() -> None:
        try:
            barrier.wait()
            with postgres_session_factory() as s3:
                r3 = EvaluationRunRepository(s3)
                claimed_run, _ = r3.poll_and_claim_next_run(
                    "worker_intruder", lease_duration_seconds=60
                )
                results["claimed"] = claimed_run
                s3.commit()
        except Exception as exc:
            exceptions.append(exc)

    threads = [
        threading.Thread(target=worker_complete_action),
        threading.Thread(target=reaper_action),
        threading.Thread(target=concurrent_claim_action),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(exceptions) == 0, f"Concurrent execution raised exceptions: {exceptions}"

    # Intruder worker must NEVER claim the exhausted/terminal run
    assert results["claimed"] is None

    # Invariant: Run MUST be in a valid terminal state (either COMPLETED or FAILED)
    with postgres_session_factory() as verify_session:
        v_repo = EvaluationRunRepository(verify_session)
        final_run = v_repo.get_by_id(run_id)
        assert final_run is not None
        assert final_run.status in (
            EvaluationRunStatus.COMPLETED,
            EvaluationRunStatus.FAILED,
        )
        assert final_run.completed_at is not None
        assert final_run.lease_token is None
        assert final_run.worker_id is None


@pytest.mark.postgres
def test_postgres_schema_isolation_and_alembic_migrations(
    postgres_url: str,
) -> None:
    """
    Verifies that Alembic migrations execute inside the isolated dynamic schema,
    creating alembic_version and all application tables exclusively in that schema
    with zero leakage into the public schema.
    """
    from sqlalchemy import text

    from tests.postgres_harness import PostgresSchemaHarness

    harness = PostgresSchemaHarness(postgres_url)
    try:
        session_factory = harness.setup(use_alembic=True)
        isolated_schema = harness.schema_name

        with session_factory() as session:
            # 1. Verify alembic_version is in isolated schema
            alembic_schema = session.execute(
                text(
                    "SELECT table_schema FROM information_schema.tables "
                    "WHERE table_name = 'alembic_version' AND table_schema = :schema"
                ),
                {"schema": isolated_schema},
            ).scalar()
            assert alembic_schema == isolated_schema

            # 2. Verify application tables are in isolated schema
            eval_runs_schema = session.execute(
                text(
                    "SELECT table_schema FROM information_schema.tables "
                    "WHERE table_name = 'evaluation_runs' AND table_schema = :schema"
                ),
                {"schema": isolated_schema},
            ).scalar()
            assert eval_runs_schema == isolated_schema

            # 3. Verify public schema has NOT received any leaked evaluation tables
            leaked_tables = (
                session.execute(
                    text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = 'public' AND table_name IN "
                        "('alembic_version', 'evaluation_runs', 'task_evaluations', 'criterion_evaluations')"
                    )
                )
                .scalars()
                .all()
            )
            assert len(leaked_tables) == 0, (
                f"Leaked tables found in public schema: {leaked_tables}"
            )
    finally:
        harness.teardown()


def test_postgres_harness_socket_unreachable_behavior() -> None:
    """Verifies is_postgres_socket_reachable accurately detects unreachable host/port."""
    from tests.postgres_harness import is_postgres_socket_reachable

    # Port 54329 is closed / unreachable
    reachable, reason = is_postgres_socket_reachable(
        "postgresql://user:pass@127.0.0.1:54329/db"
    )
    assert reachable is False
    assert reason is not None
    assert "unreachable" in reason


@pytest.mark.postgres
def test_postgres_mcq_submission_hook_and_lifecycle(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies the Milestone 4.4a submission hook, FIFO claim (FOR UPDATE SKIP LOCKED),
    and parent attempt status progression (IN_PROGRESS -> SUBMITTED -> EVALUATING -> EVALUATED)
    under real PostgreSQL with schema isolation.
    """
    from app.services.assessment_attempt_service import AssessmentAttemptService
    from app.workers.worker import EvaluationWorker

    with postgres_session_factory() as session:
        # 1. Create candidate, definition, MCQ task, and rubric
        uid = uuid.uuid4().hex[:8]
        user = User(
            email=f"pg_mcq_{uid}@nextround.in",
            name=f"PG User {uid}",
            hashed_password="hashed_pwd",
            username=f"pg_mcq_{uid}",
        )
        session.add(user)
        session.flush()

        definition = AssessmentDefinition(
            identifier=f"pg-mcq-def-{uid}",
            version=1,
            title=f"PG MCQ Def {uid}",
            description="Testing PostgreSQL MCQ lifecycle.",
            assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
            difficulty=AssessmentDifficulty.INTERMEDIATE,
            duration_minutes=30,
            status=AssessmentStatus.PUBLISHED,
        )
        session.add(definition)
        session.flush()

        task = AssessmentTask(
            assessment_definition_id=definition.id,
            identifier="task-pg-mcq-1",
            order_index=0,
            task_type=TaskType.MULTIPLE_CHOICE,
            title="PG MCQ Task",
            prompt="Select the correct option.",
            payload={
                "choices": [
                    {"id": "opt-1", "text": "Wrong"},
                    {"id": "opt-2", "text": "Correct Option"},
                ],
                "multi_select": False,
            },
            task_metadata={},
        )
        session.add(task)
        session.flush()

        rubric = EvaluationRubric(
            task_id=task.id,
            evaluation_mode=EvaluationMode.AUTOMATED,
            criteria=[
                {
                    "criterion_id": "crit-pg-mcq",
                    "name": "Correctness",
                    "description": "Select correct option.",
                    "eval_type": "CONFORMANCE",
                    "guidelines": ["Opt 2 is correct."],
                }
            ],
            rubric_metadata={"correct_option_ids": ["opt-2"]},
        )
        session.add(rubric)
        session.flush()

        attempt = AssessmentAttempt(
            user_id=user.id,
            assessment_definition_id=definition.id,
            status=AttemptStatus.IN_PROGRESS,
            attempt_number=1,
            started_at=datetime.now(UTC),
        )
        session.add(attempt)
        session.flush()

        submission = TaskSubmission(
            attempt_id=attempt.id,
            task_id=task.id,
            assessment_definition_id=definition.id,
            revision=1,
            status=TaskSubmissionStatus.COMPLETED,
            submission_payload={"selected_option_ids": ["opt-2"]},
        )
        session.add(submission)
        session.commit()

        # 2. Execute submission queue hook via AssessmentAttemptService
        service = AssessmentAttemptService(session)
        submitted_attempt = service.submit_attempt(attempt.id, user.id)
        assert submitted_attempt.status == AttemptStatus.SUBMITTED

        # Verify EvaluationRun row queued in PENDING under PostgreSQL
        run_repo = EvaluationRunRepository(session)
        runs = list(run_repo.list_runs_for_attempt(attempt.id))
        assert len(runs) == 1
        assert runs[0].status == EvaluationRunStatus.PENDING
        assert runs[0].evaluator_name == "standard_assessment_evaluator"
        assert len(runs[0].rubric_snapshot_hash) == 64
        assert len(runs[0].submission_snapshot_hash) == 64

    # 3. Worker claims and evaluates run under PostgreSQL session factory
    worker = EvaluationWorker(
        session_factory=postgres_session_factory,
        worker_id=f"pg-worker-{uid}",
        enabled=True,
    )
    processed = worker.poll_and_process_once()
    assert processed is True

    # 4. Verify completed state and atomic result persistence under PostgreSQL
    with postgres_session_factory() as session:
        final_attempt = session.get(AssessmentAttempt, attempt.id)
        assert final_attempt is not None
        assert final_attempt.status == AttemptStatus.EVALUATED

        final_run = (
            session.query(EvaluationRun)
            .filter(EvaluationRun.attempt_id == attempt.id)
            .one()
        )
        assert final_run.status == EvaluationRunStatus.COMPLETED

        task_repo = TaskEvaluationRepository(session)
        task_evals = list(task_repo.list_by_run_id(final_run.id))
        assert len(task_evals) == 1
        assert task_evals[0].is_automated_complete is True

        crit_repo = CriterionEvaluationRepository(session)
        crit_evals = list(crit_repo.list_by_task_evaluation_id(task_evals[0].id))
        assert len(crit_evals) == 1
        assert crit_evals[0].determination == CriterionDetermination.MET
        assert crit_evals[0].observed_facts["is_correct"] is True


@pytest.mark.postgres
def test_postgres_stale_fail_run_cannot_reset_reclaimed_attempt(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies that a stale worker calling fail_run with an expired lease token
    cannot reset the parent AssessmentAttempt after another worker reclaims the run.
    """
    with postgres_session_factory() as session:
        _, definition, _, attempt, _ = _create_test_context(session)
        repo = EvaluationRunRepository(session)

        # Create pending run
        initial_run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="standard_assessment_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash_r",
            submission_snapshot_hash="hash_s",
            delivery_attempts=0,
            max_delivery_attempts=3,
        )
        repo.create_run(initial_run)
        session.commit()

        # 1. Worker 1 claims run
        run, token_1 = repo.poll_and_claim_next_run(
            worker_id="worker-1", lease_duration_seconds=1
        )
        assert run is not None
        assert token_1 is not None

        attempt.status = AttemptStatus.EVALUATING
        session.commit()

        # 2. Worker 1 lease expires; Worker 2 reclaims the run
        run.lease_expires_at = datetime.now(UTC) - timedelta(seconds=10)
        session.commit()

        reclaimed_run, token_2 = repo.poll_and_claim_next_run(
            worker_id="worker-2", lease_duration_seconds=300
        )
        assert reclaimed_run is not None
        assert token_2 is not None
        assert token_2 != token_1
        session.commit()

        # 3. Stale Worker 1 attempts to fail run using stale token_1
        success = repo.fail_run(run.id, token_1, "Stale worker failed")
        assert success is False
        session.commit()

        # 4. Verify parent attempt is NOT reset to SUBMITTED; it remains EVALUATING under Worker 2
        session.refresh(attempt)
        assert attempt.status == AttemptStatus.EVALUATING

        # Verify run is still RUNNING under Worker 2
        session.refresh(reclaimed_run)
        assert reclaimed_run.status == EvaluationRunStatus.RUNNING
        assert reclaimed_run.worker_id == "worker-2"
        assert reclaimed_run.lease_token == token_2


@pytest.mark.postgres
def test_postgres_stale_retry_run_cannot_reset_reclaimed_attempt(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies that a stale worker calling retry_run with an expired lease token
    cannot reset the parent AssessmentAttempt after another worker reclaims the run.
    """
    with postgres_session_factory() as session:
        _, definition, _, attempt, _ = _create_test_context(session)
        repo = EvaluationRunRepository(session)

        # Create pending run
        initial_run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="standard_assessment_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash_r",
            submission_snapshot_hash="hash_s",
            delivery_attempts=0,
            max_delivery_attempts=3,
        )
        repo.create_run(initial_run)
        session.commit()

        # 1. Worker 1 claims run
        run, token_1 = repo.poll_and_claim_next_run(
            worker_id="worker-1", lease_duration_seconds=1
        )
        assert run is not None
        assert token_1 is not None

        attempt.status = AttemptStatus.EVALUATING
        session.commit()

        # 2. Worker 1 lease expires; Worker 2 reclaims the run
        run.lease_expires_at = datetime.now(UTC) - timedelta(seconds=10)
        session.commit()

        reclaimed_run, token_2 = repo.poll_and_claim_next_run(
            worker_id="worker-2", lease_duration_seconds=300
        )
        assert reclaimed_run is not None
        assert token_2 is not None
        assert token_2 != token_1
        session.commit()

        # 3. Stale Worker 1 attempts to retry run using stale token_1
        success = repo.retry_run(
            run.id, token_1, backoff_seconds=10, error_message="Stale retry"
        )
        assert success is False
        session.commit()

        # 4. Verify parent attempt remains EVALUATING under Worker 2
        session.refresh(attempt)
        assert attempt.status == AttemptStatus.EVALUATING

        # Verify run is still RUNNING under Worker 2
        session.refresh(reclaimed_run)
        assert reclaimed_run.status == EvaluationRunStatus.RUNNING
        assert reclaimed_run.worker_id == "worker-2"


@pytest.mark.postgres
def test_postgres_reaper_race_with_reclamation_does_not_reset_attempt(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies that the reaper does NOT reset an attempt when the run has an active,
    unexpired lease (e.g. after reclamation).
    """
    with postgres_session_factory() as session:
        _, definition, _, attempt, _ = _create_test_context(session)
        repo = EvaluationRunRepository(session)

        # Create run in RUNNING with delivery_attempts=3, but active unexpired lease
        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.RUNNING,
            evaluator_name="standard_assessment_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash_r",
            submission_snapshot_hash="hash_s",
            lease_token=uuid.uuid4(),
            lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),  # Active lease!
            delivery_attempts=3,
            max_delivery_attempts=3,
            worker_id="active-worker",
        )
        repo.create_run(run)
        attempt.status = AttemptStatus.EVALUATING
        session.commit()

        # Reaper runs
        reaped_count = repo.reap_stale_exhausted_runs()
        assert reaped_count == 0
        session.commit()

        # Verify parent attempt was NOT reset
        session.refresh(attempt)
        assert attempt.status == AttemptStatus.EVALUATING

        session.refresh(run)
        assert run.status == EvaluationRunStatus.RUNNING


@pytest.mark.postgres
def test_postgres_successful_fail_run_resets_evaluating_attempt(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies that a valid fail_run call successfully transitions the run to FAILED
    and resets the parent attempt from EVALUATING to SUBMITTED within the same transaction.
    """
    with postgres_session_factory() as session:
        _, definition, _, attempt, _ = _create_test_context(session)
        repo = EvaluationRunRepository(session)

        # Create pending run
        initial_run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="standard_assessment_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash_r",
            submission_snapshot_hash="hash_s",
            delivery_attempts=0,
            max_delivery_attempts=3,
        )
        repo.create_run(initial_run)
        session.commit()

        run, token = repo.poll_and_claim_next_run(worker_id="valid-worker")
        assert run is not None
        assert token is not None

        attempt.status = AttemptStatus.EVALUATING
        session.commit()

        success = repo.fail_run(run.id, token, "Unrecoverable error")
        assert success is True
        session.commit()

        session.refresh(attempt)
        assert attempt.status == AttemptStatus.SUBMITTED

        session.refresh(run)
        assert run.status == EvaluationRunStatus.FAILED
        assert run.error_message == "Unrecoverable error"


@pytest.mark.postgres
def test_postgres_manual_review_lease_fencing_and_status_sync(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies on PostgreSQL that:
    - An active worker persists a manual-review TaskEvaluation shell and transitions
      EvaluationRun -> AWAITING_MANUAL_REVIEW and AssessmentAttempt -> MANUAL_REVIEW_PENDING.
    - A stale worker holding an invalidated lease_token is rejected without mutating state.
    """
    with postgres_session_factory() as session:
        _, definition, task, attempt, _ = _create_test_context(session)
        repo = EvaluationRunRepository(session)

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="standard_assessment_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash_r_manual",
            submission_snapshot_hash="hash_s_manual",
            delivery_attempts=0,
            max_delivery_attempts=3,
        )
        repo.create_run(run)
        attempt.status = AttemptStatus.SUBMITTED
        session.commit()

        claimed_run, stale_token = repo.poll_and_claim_next_run(
            worker_id="stale-worker", lease_duration_seconds=30
        )
        assert claimed_run is not None
        assert stale_token is not None

        # Simulate lease expiration and reclamation by a newer worker
        claimed_run.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
        attempt.status = AttemptStatus.EVALUATING
        session.commit()

        reclaimed_run, fresh_token = repo.poll_and_claim_next_run(
            worker_id="fresh-worker", lease_duration_seconds=60
        )
        assert reclaimed_run is not None
        assert fresh_token is not None
        assert fresh_token != stale_token
        session.commit()

        # Stale worker attempt to persist AWAITING_MANUAL_REVIEW must be rejected
        stale_shell = TaskEvaluation(
            evaluation_run_id=claimed_run.id,
            attempt_id=attempt.id,
            task_id=task.id,
            assessment_definition_id=definition.id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
            is_automated_complete=True,
            is_manual_complete=False,
            task_payload_snapshot={"prompt": "Manual task"},
            rubric_criteria_snapshot=[{"criterion_id": "c1", "name": "C1"}],
            rubric_metadata_snapshot={},
            submission_payload_snapshot={"response_text": "stale"},
            evaluator_version="v1.0.0",
            schema_version=1,
            assignment_status=ReviewAssignmentStatus.UNASSIGNED,
        )
        stale_ok = repo.persist_evaluation_results(
            run_id=claimed_run.id,
            lease_token=stale_token,
            task_evaluations=[(stale_shell, [])],
            final_status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        )
        assert stale_ok is False
        session.commit()

        # Fresh worker persists manual-review shell and routes to AWAITING_MANUAL_REVIEW
        fresh_shell = TaskEvaluation(
            evaluation_run_id=reclaimed_run.id,
            attempt_id=attempt.id,
            task_id=task.id,
            assessment_definition_id=definition.id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
            is_automated_complete=True,
            is_manual_complete=False,
            task_payload_snapshot={"prompt": "Manual task"},
            rubric_criteria_snapshot=[{"criterion_id": "c1", "name": "C1"}],
            rubric_metadata_snapshot={},
            submission_payload_snapshot={"response_text": "fresh"},
            evaluator_version="v1.0.0",
            schema_version=1,
            assignment_status=ReviewAssignmentStatus.UNASSIGNED,
        )
        fresh_ok = repo.persist_evaluation_results(
            run_id=reclaimed_run.id,
            lease_token=fresh_token,
            task_evaluations=[(fresh_shell, [])],
            final_status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        )
        assert fresh_ok is True
        session.commit()

        session.refresh(attempt)
        assert attempt.status == AttemptStatus.MANUAL_REVIEW_PENDING

        session.expire_all()
        persisted_run = repo.get_latest_run_with_details(attempt.id)
        assert persisted_run is not None
        assert persisted_run.status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW
        assert persisted_run.lease_token is None
        assert len(persisted_run.task_evaluations) == 1
        assert persisted_run.task_evaluations[0].submission_payload_snapshot == {
            "response_text": "fresh"
        }
        assert (
            persisted_run.task_evaluations[0].assignment_status
            == ReviewAssignmentStatus.UNASSIGNED
        )


@pytest.mark.postgres
def test_postgres_concurrent_claims_and_draft_creation(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies on PostgreSQL under concurrent transactions that:
    - Two reviewers racing to claim the same unassigned TaskEvaluation result in
      one success and one ReviewConflictError.
    - Two concurrent draft creations by the same reviewer on a claimed task result
      in one success and one ReviewConflictError.
    """
    from app.schemas.review import CriterionReviewInput, ManualReviewDraftCreate
    from app.services.review_service import ReviewConflictError, ReviewService

    with postgres_session_factory() as setup_session:
        candidate, definition, task, attempt, _ = _create_test_context(setup_session)
        rev1 = User(
            email=f"pg_rev1_{uuid.uuid4().hex[:8]}@nextround.in",
            name="PG Reviewer 1",
            hashed_password="pwd",
            role="reviewer",
            is_active=True,
        )
        rev2 = User(
            email=f"pg_rev2_{uuid.uuid4().hex[:8]}@nextround.in",
            name="PG Reviewer 2",
            hashed_password="pwd",
            role="reviewer",
            is_active=True,
        )
        setup_session.add_all([rev1, rev2])
        setup_session.flush()

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
            evaluator_name="standard_assessment_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash_r_pg",
            submission_snapshot_hash="hash_s_pg",
        )
        setup_session.add(run)
        setup_session.flush()

        te = TaskEvaluation(
            evaluation_run_id=run.id,
            attempt_id=attempt.id,
            task_id=task.id,
            assessment_definition_id=definition.id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
            is_automated_complete=True,
            is_manual_complete=False,
            task_payload_snapshot={"prompt": "Manual"},
            rubric_criteria_snapshot=[{"criterion_id": "c1", "name": "C1"}],
            rubric_metadata_snapshot={},
            submission_payload_snapshot={"response_text": "Answer"},
            evaluator_version="v1.0.0",
            schema_version=1,
            assignment_status=ReviewAssignmentStatus.UNASSIGNED,
        )
        setup_session.add(te)
        attempt.status = AttemptStatus.MANUAL_REVIEW_PENDING
        setup_session.commit()
        te_id = te.id
        rev1_id = rev1.id
        rev2_id = rev2.id

    # 1. Concurrent claims by two reviewers
    claim_results: list[str] = []
    barrier = threading.Barrier(2)

    def _claim_worker(reviewer_id: uuid.UUID) -> None:
        with postgres_session_factory() as s:
            svc = ReviewService(s)
            barrier.wait(timeout=5)
            try:
                svc.claim_task(te_id, reviewer_id)
                claim_results.append("ok")
            except ReviewConflictError:
                claim_results.append("conflict")

    t1 = threading.Thread(target=_claim_worker, args=(rev1_id,))
    t2 = threading.Thread(target=_claim_worker, args=(rev2_id,))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert sorted(claim_results) == ["conflict", "ok"]

    # Determine winning reviewer
    with postgres_session_factory() as check_s:
        claimed_te = check_s.get(TaskEvaluation, te_id)
        assert claimed_te is not None
        winner_id = claimed_te.assigned_reviewer_id
        assert winner_id in (rev1_id, rev2_id)

    # 2. Concurrent draft creation by the winning reviewer
    draft_results: list[str] = []
    draft_barrier = threading.Barrier(2)

    def _draft_worker() -> None:
        with postgres_session_factory() as s:
            svc = ReviewService(s)
            draft_barrier.wait(timeout=5)
            try:
                svc.create_draft(
                    te_id,
                    winner_id,
                    ManualReviewDraftCreate(
                        criterion_reviews=[
                            CriterionReviewInput(
                                criterion_id="c1",
                                determination=CriterionDetermination.MET,
                            )
                        ]
                    ),
                )
                draft_results.append("created")
            except ReviewConflictError:
                draft_results.append("conflict")

    d1 = threading.Thread(target=_draft_worker)
    d2 = threading.Thread(target=_draft_worker)
    d1.start()
    d2.start()
    d1.join(timeout=10)
    d2.join(timeout=10)
    assert sorted(draft_results) == ["conflict", "created"]


@pytest.mark.postgres
def test_postgres_concurrent_duplicate_submission_idempotent(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies on PostgreSQL that two concurrent submissions of the same DRAFT
    review serialize cleanly and both return success idempotently with a single
    SUBMITTED revision and COMPLETED run.
    """
    from app.models.evaluation import (
        ManualCriterionReview,
        ManualReview,
        ManualReviewStatus,
    )
    from app.services.review_service import ReviewService

    with postgres_session_factory() as setup_s:
        _, definition, task, attempt, _ = _create_test_context(setup_s)
        rev = User(
            email=f"pg_sub_dup_{uuid.uuid4().hex[:8]}@nextround.in",
            name="PG Sub Reviewer",
            hashed_password="pwd",
            role="reviewer",
            is_active=True,
        )
        setup_s.add(rev)
        setup_s.flush()

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
            evaluator_name="standard_assessment_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash_r_sub_dup",
            submission_snapshot_hash="hash_s_sub_dup",
        )
        setup_s.add(run)
        setup_s.flush()

        te = TaskEvaluation(
            evaluation_run_id=run.id,
            attempt_id=attempt.id,
            task_id=task.id,
            assessment_definition_id=definition.id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
            is_automated_complete=True,
            is_manual_complete=False,
            task_payload_snapshot={"prompt": "Manual"},
            rubric_criteria_snapshot=[{"criterion_id": "c1", "name": "C1"}],
            rubric_metadata_snapshot={},
            submission_payload_snapshot={"response_text": "Answer"},
            evaluator_version="v1.0.0",
            schema_version=1,
            assignment_status=ReviewAssignmentStatus.IN_REVIEW,
            assigned_reviewer_id=rev.id,
        )
        setup_s.add(te)
        setup_s.flush()

        draft = ManualReview(
            task_evaluation_id=te.id,
            reviewer_id=rev.id,
            revision=1,
            status=ManualReviewStatus.DRAFT,
            candidate_feedback="Good",
        )
        setup_s.add(draft)
        setup_s.flush()
        setup_s.add(
            ManualCriterionReview(
                manual_review_id=draft.id,
                criterion_id="c1",
                determination=CriterionDetermination.MET,
                reviewer_comments="Looks good",
            )
        )
        attempt.status = AttemptStatus.MANUAL_REVIEW_PENDING
        setup_s.commit()
        draft_id = draft.id
        rev_id = rev.id
        run_id = run.id
        attempt_id = attempt.id

    statuses: list[EvaluationRunStatus] = []
    submitted_ats: list[datetime] = []
    barrier = threading.Barrier(2)

    def _submit_worker() -> None:
        with postgres_session_factory() as s:
            svc = ReviewService(s)
            barrier.wait(timeout=5)
            res = svc.submit_review(draft_id, rev_id)
            statuses.append(res.evaluation_run_status)
            submitted_ats.append(res.submitted_at)

    t1 = threading.Thread(target=_submit_worker)
    t2 = threading.Thread(target=_submit_worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert statuses == [EvaluationRunStatus.COMPLETED, EvaluationRunStatus.COMPLETED]
    assert submitted_ats[0] == submitted_ats[1]

    with postgres_session_factory() as check_s:
        final_run = check_s.get(EvaluationRun, run_id)
        final_attempt = check_s.get(AssessmentAttempt, attempt_id)
        assert (
            final_run is not None and final_run.status == EvaluationRunStatus.COMPLETED
        )
        assert (
            final_attempt is not None
            and final_attempt.status == AttemptStatus.EVALUATED
        )


@pytest.mark.postgres
def test_postgres_concurrent_final_two_tasks_completion(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies on PostgreSQL that when two reviewers concurrently submit the final
    two pending manual tasks in one EvaluationRun, the EvaluationRun lock serializes
    them with no premature completion and exactly one COMPLETED/EVALUATED transition.
    """
    from app.models.evaluation import (
        ManualCriterionReview,
        ManualReview,
        ManualReviewStatus,
    )
    from app.services.review_service import ReviewService

    with postgres_session_factory() as setup_s:
        _, definition, task1, attempt, _ = _create_test_context(setup_s)
        task2 = AssessmentTask(
            assessment_definition_id=definition.id,
            identifier="pg-task-2",
            order_index=1,
            task_type=TaskType.FREE_RESPONSE,
            title="PG Task 2",
            prompt="Prompt 2",
            payload={},
            task_metadata={},
        )
        setup_s.add(task2)
        setup_s.flush()
        setup_s.add(
            TaskSubmission(
                attempt_id=attempt.id,
                task_id=task2.id,
                assessment_definition_id=definition.id,
                revision=1,
                status=TaskSubmissionStatus.IN_PROGRESS,
                submission_payload={"response_text": "Ans 2"},
            )
        )

        rev1 = User(
            email=f"pg_t1_{uuid.uuid4().hex[:8]}@nextround.in",
            name="PG Rev 1",
            hashed_password="pwd",
            role="reviewer",
            is_active=True,
        )
        rev2 = User(
            email=f"pg_t2_{uuid.uuid4().hex[:8]}@nextround.in",
            name="PG Rev 2",
            hashed_password="pwd",
            role="reviewer",
            is_active=True,
        )
        setup_s.add_all([rev1, rev2])
        setup_s.flush()

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
            evaluator_name="standard_assessment_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash_r_2t",
            submission_snapshot_hash="hash_s_2t",
        )
        setup_s.add(run)
        setup_s.flush()

        te1 = TaskEvaluation(
            evaluation_run_id=run.id,
            attempt_id=attempt.id,
            task_id=task1.id,
            assessment_definition_id=definition.id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
            is_automated_complete=True,
            is_manual_complete=False,
            task_payload_snapshot={"prompt": "P1"},
            rubric_criteria_snapshot=[{"criterion_id": "c1", "name": "C1"}],
            rubric_metadata_snapshot={},
            submission_payload_snapshot={"response_text": "Ans 1"},
            evaluator_version="v1.0.0",
            schema_version=1,
            assignment_status=ReviewAssignmentStatus.IN_REVIEW,
            assigned_reviewer_id=rev1.id,
        )
        te2 = TaskEvaluation(
            evaluation_run_id=run.id,
            attempt_id=attempt.id,
            task_id=task2.id,
            assessment_definition_id=definition.id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
            is_automated_complete=True,
            is_manual_complete=False,
            task_payload_snapshot={"prompt": "P2"},
            rubric_criteria_snapshot=[{"criterion_id": "c2", "name": "C2"}],
            rubric_metadata_snapshot={},
            submission_payload_snapshot={"response_text": "Ans 2"},
            evaluator_version="v1.0.0",
            schema_version=1,
            assignment_status=ReviewAssignmentStatus.IN_REVIEW,
            assigned_reviewer_id=rev2.id,
        )
        setup_s.add_all([te1, te2])
        setup_s.flush()

        d1 = ManualReview(
            task_evaluation_id=te1.id,
            reviewer_id=rev1.id,
            revision=1,
            status=ManualReviewStatus.DRAFT,
        )
        d2 = ManualReview(
            task_evaluation_id=te2.id,
            reviewer_id=rev2.id,
            revision=1,
            status=ManualReviewStatus.DRAFT,
        )
        setup_s.add_all([d1, d2])
        setup_s.flush()
        setup_s.add_all(
            [
                ManualCriterionReview(
                    manual_review_id=d1.id,
                    criterion_id="c1",
                    determination=CriterionDetermination.MET,
                    reviewer_comments="ok",
                ),
                ManualCriterionReview(
                    manual_review_id=d2.id,
                    criterion_id="c2",
                    determination=CriterionDetermination.MET,
                    reviewer_comments="ok",
                ),
            ]
        )
        attempt.status = AttemptStatus.MANUAL_REVIEW_PENDING
        setup_s.commit()
        d1_id, r1_id = d1.id, rev1.id
        d2_id, r2_id = d2.id, rev2.id
        run_id, attempt_id = run.id, attempt.id

    run_statuses: list[EvaluationRunStatus] = []
    barrier = threading.Barrier(2)

    def _sub_task(draft_id: uuid.UUID, reviewer_id: uuid.UUID) -> None:
        with postgres_session_factory() as s:
            svc = ReviewService(s)
            barrier.wait(timeout=5)
            res = svc.submit_review(draft_id, reviewer_id)
            run_statuses.append(res.evaluation_run_status)

    w1 = threading.Thread(target=_sub_task, args=(d1_id, r1_id))
    w2 = threading.Thread(target=_sub_task, args=(d2_id, r2_id))
    w1.start()
    w2.start()
    w1.join(timeout=10)
    w2.join(timeout=10)

    assert sorted(s.value for s in run_statuses) == [
        "AWAITING_MANUAL_REVIEW",
        "COMPLETED",
    ]

    with postgres_session_factory() as check_s:
        final_run = check_s.get(EvaluationRun, run_id)
        final_attempt = check_s.get(AssessmentAttempt, attempt_id)
        assert (
            final_run is not None and final_run.status == EvaluationRunStatus.COMPLETED
        )
        assert (
            final_attempt is not None
            and final_attempt.status == AttemptStatus.EVALUATED
        )


@pytest.mark.postgres
def test_postgres_concurrent_assessment_evidence_projection(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies concurrent projection of the same COMPLETED EvaluationRun under real
    PostgreSQL row locks and uq_evidence_items_source_locator produces exactly one
    EvidenceSource, EvidenceItem, VerificationResult, CandidateSkill, and link.
    """
    from sqlalchemy.exc import IntegrityError

    from app.models.candidate_skill import CandidateSkill, CandidateSkillEvidence
    from app.models.competency import Competency, CompetencyDimension
    from app.models.evidence_item import EvidenceItem, EvidenceType
    from app.models.evidence_source import EvidenceSource
    from app.models.skill import Skill
    from app.models.verification_result import VerificationEvidence, VerificationResult
    from app.services.assessment_evidence_projection_service import (
        AssessmentEvidenceProjectionService,
    )

    with postgres_session_factory() as setup_s:
        user, definition, task, attempt, submission = _create_test_context(setup_s)
        suffix = uuid.uuid4().hex[:8]
        skill = Skill(
            canonical_name=f"PGSkill_{suffix}",
            category="BACKEND",
        )
        setup_s.add(skill)
        setup_s.flush()
        comp = Competency(
            skill_id=skill.id,
            identifier=f"pg-comp-{suffix}",
            name=f"PG Comp {suffix}",
            dimension=CompetencyDimension.KNOWLEDGE,
            description="PG competency",
        )
        setup_s.add(comp)
        setup_s.flush()
        task.competency_id = comp.id

        attempt.status = AttemptStatus.EVALUATED

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.COMPLETED,
            completed_at=datetime.now(UTC),
            evaluator_name="test_pg_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="hash",
            submission_snapshot_hash="hash",
        )
        setup_s.add(run)
        setup_s.flush()

        te = TaskEvaluation(
            evaluation_run_id=run.id,
            attempt_id=attempt.id,
            task_id=task.id,
            assessment_definition_id=definition.id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=EvaluationMode.AUTOMATED,
            is_automated_complete=True,
            is_manual_complete=True,
            task_payload_snapshot=task.payload,
            rubric_criteria_snapshot=[{"id": "c1", "label": "C1"}],
            rubric_metadata_snapshot={"correct_option_ids": ["a"]},
            submission_payload_snapshot=submission.submission_payload,
            evaluator_version="v1.0.0",
            schema_version=1,
            assignment_status=ReviewAssignmentStatus.FINALIZED,
        )
        setup_s.add(te)
        setup_s.flush()
        setup_s.add(
            CriterionEvaluation(
                task_evaluation_id=te.id,
                criterion_id="c1",
                determination=CriterionDetermination.MET,
                rationale="Correct",
                is_final=True,
            )
        )
        setup_s.commit()
        run_id = run.id
        user_id = user.id
        skill_id = skill.id
        te_id = te.id

    barrier = threading.Barrier(2)
    results: list[tuple[int, int]] = []
    errors: list[Exception] = []

    def _project_worker() -> None:
        try:
            with postgres_session_factory() as s:
                svc = AssessmentEvidenceProjectionService(s)
                barrier.wait(timeout=5)
                res = svc.project_completed_run(run_id)
                s.commit()
                results.append((res.projected_task_count, res.reused_task_count))
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_project_worker)
    t2 = threading.Thread(target=_project_worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert not errors, f"Concurrent projection failed: {errors}"
    assert sorted(results) == [(0, 1), (1, 0)]

    with postgres_session_factory() as check_s:
        sources = (
            check_s.query(EvidenceSource)
            .filter(EvidenceSource.user_id == user_id)
            .all()
        )
        assert len(sources) == 1
        items = (
            check_s.query(EvidenceItem)
            .filter(EvidenceItem.evidence_source_id == sources[0].id)
            .all()
        )
        assert len(items) == 1
        vrs = (
            check_s.query(VerificationResult)
            .filter(VerificationResult.evidence_source_id == sources[0].id)
            .all()
        )
        assert len(vrs) == 1
        ve_links = (
            check_s.query(VerificationEvidence)
            .filter(VerificationEvidence.evidence_item_id == items[0].id)
            .all()
        )
        assert len(ve_links) == 1
        cs = (
            check_s.query(CandidateSkill)
            .filter(
                CandidateSkill.user_id == user_id,
                CandidateSkill.skill_id == skill_id,
            )
            .all()
        )
        assert len(cs) == 1
        cse = (
            check_s.query(CandidateSkillEvidence)
            .filter(CandidateSkillEvidence.candidate_skill_id == cs[0].id)
            .all()
        )
        assert len(cse) == 1

        # Verify partial unique index uq_evidence_items_source_locator rejects direct duplicate insert
        dup = EvidenceItem(
            evidence_source_id=sources[0].id,
            evidence_type=EvidenceType.ASSESSMENT_RESULT,
            description="Duplicate",
            source_locator=f"nextround://evaluations/runs/{run_id}/tasks/{te_id}",
            observed_data={"dup": True},
        )
        check_s.add(dup)
        with pytest.raises(IntegrityError):
            check_s.flush()
        check_s.rollback()


@pytest.mark.postgres
def test_postgres_concurrent_candidate_skill_creation_across_runs(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies on PostgreSQL that when two distinct COMPLETED EvaluationRuns for the
    same candidate and same Skill are projected concurrently (different EvaluationRun
    locks), both succeed, exactly one CandidateSkill exists, and both runs retain
    independent EvidenceSources, EvidenceItems, VerificationResults, and links.
    """
    from app.models.candidate_skill import CandidateSkill, CandidateSkillEvidence
    from app.models.competency import Competency, CompetencyDimension
    from app.models.evidence_item import EvidenceItem
    from app.models.evidence_source import EvidenceSource
    from app.models.skill import Skill
    from app.models.task_submission import TaskSubmission
    from app.models.verification_result import VerificationResult
    from app.services.assessment_evidence_projection_service import (
        AssessmentEvidenceProjectionService,
    )

    with postgres_session_factory() as setup_s:
        user, definition, task, attempt1, submission1 = _create_test_context(setup_s)
        suffix = uuid.uuid4().hex[:8]
        skill = Skill(
            canonical_name=f"PGRaceSkill_{suffix}",
            category="BACKEND",
        )
        setup_s.add(skill)
        setup_s.flush()
        comp = Competency(
            skill_id=skill.id,
            identifier=f"pg-race-comp-{suffix}",
            name=f"PG Race Comp {suffix}",
            dimension=CompetencyDimension.KNOWLEDGE,
            description="PG race competency",
        )
        setup_s.add(comp)
        setup_s.flush()
        task.competency_id = comp.id

        attempt1.status = AttemptStatus.EVALUATED
        attempt2 = AssessmentAttempt(
            user_id=user.id,
            assessment_definition_id=definition.id,
            status=AttemptStatus.EVALUATED,
            attempt_number=2,
            submitted_at=datetime.now(UTC),
        )
        setup_s.add(attempt2)
        setup_s.flush()
        submission2 = TaskSubmission(
            attempt_id=attempt2.id,
            task_id=task.id,
            assessment_definition_id=definition.id,
            submission_payload={"selected_option_ids": ["a"]},
        )
        setup_s.add(submission2)
        setup_s.flush()

        run_ids: list[uuid.UUID] = []
        for att, sub in [(attempt1, submission1), (attempt2, submission2)]:
            run = EvaluationRun(
                attempt_id=att.id,
                assessment_definition_id=definition.id,
                run_number=1,
                status=EvaluationRunStatus.COMPLETED,
                completed_at=datetime.now(UTC),
                evaluator_name="test_pg_evaluator",
                evaluator_version="v1.0.0",
                schema_version=1,
                rubric_snapshot_hash="hash",
                submission_snapshot_hash="hash",
            )
            setup_s.add(run)
            setup_s.flush()
            te = TaskEvaluation(
                evaluation_run_id=run.id,
                attempt_id=att.id,
                task_id=task.id,
                assessment_definition_id=definition.id,
                participation_status=ParticipationStatus.ATTEMPTED,
                evaluation_mode=EvaluationMode.AUTOMATED,
                is_automated_complete=True,
                is_manual_complete=True,
                task_payload_snapshot=task.payload,
                rubric_criteria_snapshot=[{"id": "c1", "label": "C1"}],
                rubric_metadata_snapshot={"correct_option_ids": ["a"]},
                submission_payload_snapshot=sub.submission_payload,
                evaluator_version="v1.0.0",
                schema_version=1,
                assignment_status=ReviewAssignmentStatus.FINALIZED,
            )
            setup_s.add(te)
            setup_s.flush()
            setup_s.add(
                CriterionEvaluation(
                    task_evaluation_id=te.id,
                    criterion_id="c1",
                    determination=CriterionDetermination.MET,
                    rationale="Correct",
                    is_final=True,
                )
            )
            run_ids.append(run.id)

        setup_s.commit()
        user_id = user.id
        skill_id = skill.id
        run1_id, run2_id = run_ids

    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def _project(target_run_id: uuid.UUID) -> None:
        try:
            with postgres_session_factory() as s:
                svc = AssessmentEvidenceProjectionService(s)
                barrier.wait(timeout=5)
                svc.project_completed_run(target_run_id)
                s.commit()
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_project, args=(run1_id,))
    t2 = threading.Thread(target=_project, args=(run2_id,))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert not errors, f"Concurrent CandidateSkill race failed: {errors}"

    with postgres_session_factory() as check_s:
        sources = (
            check_s.query(EvidenceSource)
            .filter(EvidenceSource.user_id == user_id)
            .all()
        )
        assert len(sources) == 2
        source_ids = [s.id for s in sources]
        items = (
            check_s.query(EvidenceItem)
            .filter(EvidenceItem.evidence_source_id.in_(source_ids))
            .all()
        )
        assert len(items) == 2
        vrs = (
            check_s.query(VerificationResult)
            .filter(VerificationResult.evidence_source_id.in_(source_ids))
            .all()
        )
        assert len(vrs) == 2
        cs = (
            check_s.query(CandidateSkill)
            .filter(
                CandidateSkill.user_id == user_id,
                CandidateSkill.skill_id == skill_id,
            )
            .all()
        )
        assert len(cs) == 1
        cse = (
            check_s.query(CandidateSkillEvidence)
            .filter(CandidateSkillEvidence.candidate_skill_id == cs[0].id)
            .all()
        )
        assert len(cse) == 2


@pytest.mark.postgres
def test_postgres_concurrent_final_two_tasks_projects_exactly_once(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """Concurrent final two manual submissions serialize on EvaluationRun and project evidence exactly once."""
    from app.models.assessment_task import AssessmentTask, TaskType
    from app.models.candidate_skill import CandidateSkill, CandidateSkillEvidence
    from app.models.competency import Competency, CompetencyDimension
    from app.models.evaluation import (
        ManualCriterionReview,
        ManualReview,
        ManualReviewStatus,
    )
    from app.models.evidence_item import EvidenceItem
    from app.models.evidence_source import EvidenceSource
    from app.models.skill import Skill
    from app.models.task_submission import TaskSubmission, TaskSubmissionStatus
    from app.models.verification_result import VerificationResult
    from app.services.assessment_evidence_projection_service import (
        AssessmentEvidenceProjectionService,
    )
    from app.services.review_service import ReviewService

    uid = uuid.uuid4().hex[:6]
    with postgres_session_factory() as setup_s:
        skill = Skill(canonical_name=f"PGSkill-{uid}", category="backend")
        setup_s.add(skill)
        setup_s.flush()
        comp = Competency(
            identifier=f"pg-comp-{uid}",
            name=f"PGComp-{uid}",
            description="Competency for PG concurrent finalization.",
            dimension=CompetencyDimension.KNOWLEDGE,
            skill_id=skill.id,
        )
        setup_s.add(comp)
        setup_s.flush()

        cand, definition, task1, attempt, _ = _create_test_context(setup_s)
        task1.competency_id = comp.id
        task2 = AssessmentTask(
            assessment_definition_id=definition.id,
            identifier="pg-fin-2",
            order_index=1,
            task_type=TaskType.FREE_RESPONSE,
            title="PG Fin Task 2",
            prompt="Prompt 2",
            payload={},
            task_metadata={},
            competency_id=comp.id,
        )
        setup_s.add(task2)
        setup_s.flush()
        setup_s.add(
            TaskSubmission(
                attempt_id=attempt.id,
                task_id=task2.id,
                assessment_definition_id=definition.id,
                revision=1,
                status=TaskSubmissionStatus.IN_PROGRESS,
                submission_payload={"response_text": "Ans 2"},
            )
        )

        rev1 = User(
            email=f"pg_frev1_{uid}@nextround.in",
            name="PG Rev 1",
            hashed_password="pwd",
            role="reviewer",
            is_active=True,
        )
        rev2 = User(
            email=f"pg_frev2_{uid}@nextround.in",
            name="PG Rev 2",
            hashed_password="pwd",
            role="reviewer",
            is_active=True,
        )
        setup_s.add_all([rev1, rev2])
        setup_s.flush()

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
            evaluator_name="standard_assessment_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash=f"pg-fin-rh-{uid}",
            submission_snapshot_hash=f"pg-fin-sh-{uid}",
        )
        setup_s.add(run)
        setup_s.flush()

        te1 = TaskEvaluation(
            evaluation_run_id=run.id,
            attempt_id=attempt.id,
            task_id=task1.id,
            assessment_definition_id=definition.id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
            is_automated_complete=True,
            is_manual_complete=False,
            task_payload_snapshot={"prompt": "P1"},
            rubric_criteria_snapshot=[{"id": "c1", "name": "C1", "description": "D"}],
            rubric_metadata_snapshot={},
            submission_payload_snapshot={"response_text": "Ans 1"},
            evaluator_version="v1.0.0",
            schema_version=1,
            assignment_status=ReviewAssignmentStatus.IN_REVIEW,
            assigned_reviewer_id=rev1.id,
        )
        te2 = TaskEvaluation(
            evaluation_run_id=run.id,
            attempt_id=attempt.id,
            task_id=task2.id,
            assessment_definition_id=definition.id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
            is_automated_complete=True,
            is_manual_complete=False,
            task_payload_snapshot={"prompt": "P2"},
            rubric_criteria_snapshot=[{"id": "c2", "name": "C2", "description": "D"}],
            rubric_metadata_snapshot={},
            submission_payload_snapshot={"response_text": "Ans 2"},
            evaluator_version="v1.0.0",
            schema_version=1,
            assignment_status=ReviewAssignmentStatus.IN_REVIEW,
            assigned_reviewer_id=rev2.id,
        )
        setup_s.add_all([te1, te2])
        setup_s.flush()

        d1 = ManualReview(
            task_evaluation_id=te1.id,
            reviewer_id=rev1.id,
            revision=1,
            status=ManualReviewStatus.DRAFT,
        )
        d2 = ManualReview(
            task_evaluation_id=te2.id,
            reviewer_id=rev2.id,
            revision=1,
            status=ManualReviewStatus.DRAFT,
        )
        setup_s.add_all([d1, d2])
        setup_s.flush()
        setup_s.add_all(
            [
                ManualCriterionReview(
                    manual_review_id=d1.id,
                    criterion_id="c1",
                    determination=CriterionDetermination.MET,
                    reviewer_comments="ok",
                ),
                ManualCriterionReview(
                    manual_review_id=d2.id,
                    criterion_id="c2",
                    determination=CriterionDetermination.MET,
                    reviewer_comments="ok",
                ),
            ]
        )
        attempt.status = AttemptStatus.MANUAL_REVIEW_PENDING
        setup_s.commit()
        d1_id, r1_id = d1.id, rev1.id
        d2_id, r2_id = d2.id, rev2.id
        run_id, attempt_id, user_id, skill_id = (
            run.id,
            attempt.id,
            cand.id,
            skill.id,
        )

    run_statuses: list[EvaluationRunStatus] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def _sub_task(draft_id: uuid.UUID, reviewer_id: uuid.UUID) -> None:
        try:
            with postgres_session_factory() as s:
                svc = ReviewService(s)
                barrier.wait(timeout=5)
                res = svc.submit_review(draft_id, reviewer_id)
                run_statuses.append(res.evaluation_run_status)
        except Exception as exc:
            errors.append(exc)

    w1 = threading.Thread(target=_sub_task, args=(d1_id, r1_id))
    w2 = threading.Thread(target=_sub_task, args=(d2_id, r2_id))
    w1.start()
    w2.start()
    w1.join(timeout=10)
    w2.join(timeout=10)

    assert not errors
    assert sorted(s.value for s in run_statuses) == [
        "AWAITING_MANUAL_REVIEW",
        "COMPLETED",
    ]

    with postgres_session_factory() as check_s:
        final_run = check_s.get(EvaluationRun, run_id)
        final_attempt = check_s.get(AssessmentAttempt, attempt_id)
        assert (
            final_run is not None and final_run.status == EvaluationRunStatus.COMPLETED
        )
        assert (
            final_attempt is not None
            and final_attempt.status == AttemptStatus.EVALUATED
        )

        sources = (
            check_s.query(EvidenceSource)
            .filter(
                EvidenceSource.source_uri
                == f"nextround://assessments/attempts/{attempt_id}"
            )
            .all()
        )
        assert len(sources) == 1
        assert (
            check_s.query(EvidenceItem)
            .filter(EvidenceItem.evidence_source_id == sources[0].id)
            .count()
            == 2
        )
        assert (
            check_s.query(VerificationResult)
            .filter(VerificationResult.evidence_source_id == sources[0].id)
            .count()
            == 2
        )
        cs = (
            check_s.query(CandidateSkill)
            .filter(
                CandidateSkill.user_id == user_id, CandidateSkill.skill_id == skill_id
            )
            .one()
        )
        assert (
            check_s.query(CandidateSkillEvidence)
            .filter(CandidateSkillEvidence.candidate_skill_id == cs.id)
            .count()
            == 2
        )

        # Repeated projection after finalization must be a pure idempotent reuse
        repeat_res = AssessmentEvidenceProjectionService(check_s).project_completed_run(
            run_id
        )
        check_s.commit()
        assert repeat_res.projected_task_count == 0
        assert repeat_res.reused_task_count == 2


@pytest.mark.postgres
def test_postgres_concurrent_duplicate_submission_projects_exactly_once(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """Concurrent duplicate manual review submissions project evidence exactly once."""
    from app.models.competency import Competency, CompetencyDimension
    from app.models.evaluation import (
        ManualCriterionReview,
        ManualReview,
        ManualReviewStatus,
    )
    from app.models.evidence_item import EvidenceItem
    from app.models.evidence_source import EvidenceSource
    from app.models.skill import Skill
    from app.models.verification_result import VerificationResult
    from app.services.review_service import ReviewService

    uid = uuid.uuid4().hex[:6]
    with postgres_session_factory() as setup_s:
        skill = Skill(canonical_name=f"PGDupSkill-{uid}", category="backend")
        setup_s.add(skill)
        setup_s.flush()
        comp = Competency(
            identifier=f"pg-dup-comp-{uid}",
            name=f"PGDupComp-{uid}",
            description="Competency for PG duplicate submission.",
            dimension=CompetencyDimension.KNOWLEDGE,
            skill_id=skill.id,
        )
        setup_s.add(comp)
        setup_s.flush()

        _, definition, task, attempt, _ = _create_test_context(setup_s)
        task.competency_id = comp.id
        rev = User(
            email=f"pg_drev_{uid}@nextround.in",
            name="PG Dup Rev",
            hashed_password="pwd",
            role="reviewer",
            is_active=True,
        )
        setup_s.add(rev)
        setup_s.flush()

        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
            evaluator_name="standard_assessment_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash=f"pg-dup-rh-{uid}",
            submission_snapshot_hash=f"pg-dup-sh-{uid}",
        )
        setup_s.add(run)
        setup_s.flush()

        te = TaskEvaluation(
            evaluation_run_id=run.id,
            attempt_id=attempt.id,
            task_id=task.id,
            assessment_definition_id=definition.id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
            is_automated_complete=True,
            is_manual_complete=False,
            task_payload_snapshot={"prompt": "P"},
            rubric_criteria_snapshot=[{"id": "c1", "name": "C1", "description": "D"}],
            rubric_metadata_snapshot={},
            submission_payload_snapshot={"response_text": "Ans"},
            evaluator_version="v1.0.0",
            schema_version=1,
            assignment_status=ReviewAssignmentStatus.IN_REVIEW,
            assigned_reviewer_id=rev.id,
        )
        setup_s.add(te)
        setup_s.flush()
        draft = ManualReview(
            task_evaluation_id=te.id,
            reviewer_id=rev.id,
            revision=1,
            status=ManualReviewStatus.DRAFT,
        )
        setup_s.add(draft)
        setup_s.flush()
        setup_s.add(
            ManualCriterionReview(
                manual_review_id=draft.id,
                criterion_id="c1",
                determination=CriterionDetermination.MET,
                reviewer_comments="ok",
            )
        )
        attempt.status = AttemptStatus.MANUAL_REVIEW_PENDING
        setup_s.commit()
        draft_id, rev_id, attempt_id = draft.id, rev.id, attempt.id

    statuses: list[EvaluationRunStatus] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def _submit() -> None:
        try:
            with postgres_session_factory() as s:
                svc = ReviewService(s)
                barrier.wait(timeout=5)
                res = svc.submit_review(draft_id, rev_id)
                statuses.append(res.evaluation_run_status)
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_submit)
    t2 = threading.Thread(target=_submit)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert not errors
    assert statuses == [EvaluationRunStatus.COMPLETED, EvaluationRunStatus.COMPLETED]

    with postgres_session_factory() as check_s:
        source = (
            check_s.query(EvidenceSource)
            .filter(
                EvidenceSource.source_uri
                == f"nextround://assessments/attempts/{attempt_id}"
            )
            .one()
        )
        assert (
            check_s.query(EvidenceItem)
            .filter(EvidenceItem.evidence_source_id == source.id)
            .count()
            == 1
        )
        assert (
            check_s.query(VerificationResult)
            .filter(VerificationResult.evidence_source_id == source.id)
            .count()
            == 1
        )


@pytest.mark.postgres
def test_postgres_worker_lease_race_projects_exactly_once(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """Stale worker lease write is rejected without projection; fresh worker lease completes and projects once."""
    from app.models.competency import Competency, CompetencyDimension
    from app.models.evidence_item import EvidenceItem
    from app.models.evidence_source import EvidenceSource
    from app.models.skill import Skill
    from app.models.verification_result import VerificationResult
    from app.workers.evaluator import ClaimedRunContext, EvaluationResult
    from app.workers.worker import EvaluationWorker

    uid = uuid.uuid4().hex[:6]
    with postgres_session_factory() as setup_s:
        skill = Skill(canonical_name=f"PGWkrSkill-{uid}", category="backend")
        setup_s.add(skill)
        setup_s.flush()
        comp = Competency(
            identifier=f"pg-wkr-comp-{uid}",
            name=f"PGWkrComp-{uid}",
            description="Competency for PG worker lease race.",
            dimension=CompetencyDimension.KNOWLEDGE,
            skill_id=skill.id,
        )
        setup_s.add(comp)
        setup_s.flush()

        _, definition, task, attempt, _ = _create_test_context(setup_s)
        task.competency_id = comp.id
        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="standard_assessment_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash=f"pg-rh-{uid}",
            submission_snapshot_hash=f"pg-sh-{uid}",
            delivery_attempts=0,
            max_delivery_attempts=3,
        )
        setup_s.add(run)
        setup_s.commit()
        run_id, attempt_id, task_id, def_id = (
            run.id,
            attempt.id,
            task.id,
            definition.id,
        )

    with postgres_session_factory() as s1:
        r1 = EvaluationRunRepository(s1)
        claimed_1, token_1 = r1.claim_run_for_worker(
            run_id, "worker-stale", lease_duration_seconds=1
        )
        assert claimed_1 is not None and token_1 is not None
        claimed_1.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
        stale_ctx = ClaimedRunContext.from_run(claimed_1, token_1)
        s1.commit()

    with postgres_session_factory() as s2:
        r2 = EvaluationRunRepository(s2)
        claimed_2, token_2 = r2.claim_run_for_worker(
            run_id, "worker-fresh", lease_duration_seconds=60
        )
        assert claimed_2 is not None and token_2 is not None
        fresh_ctx = ClaimedRunContext.from_run(claimed_2, token_2)
        s2.commit()

    def _build_result() -> EvaluationResult:
        te = TaskEvaluation(
            evaluation_run_id=run_id,
            attempt_id=attempt_id,
            task_id=task_id,
            assessment_definition_id=def_id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=EvaluationMode.AUTOMATED,
            is_automated_complete=True,
            is_manual_complete=True,
            task_payload_snapshot={"prompt": "PG"},
            rubric_criteria_snapshot=[{"id": "c1"}],
            rubric_metadata_snapshot={},
            submission_payload_snapshot={"answer": "A"},
            evaluator_version="v1.0.0",
        )
        ce = CriterionEvaluation(
            task_evaluation_id=uuid.uuid4(),
            criterion_id="c1",
            determination=CriterionDetermination.MET,
            rationale="ok",
            is_final=True,
        )
        return EvaluationResult(
            task_evaluations=[(te, [ce])],
            final_status=EvaluationRunStatus.COMPLETED,
        )

    worker = EvaluationWorker(session_factory=postgres_session_factory)

    # Stale worker attempts persistence -> rejected, zero evidence
    worker._persist_results(stale_ctx, _build_result())
    with postgres_session_factory() as check_1:
        assert (
            check_1.query(EvidenceSource)
            .filter(
                EvidenceSource.source_uri
                == f"nextround://assessments/attempts/{attempt_id}"
            )
            .count()
            == 0
        )

    # Fresh worker persists -> COMPLETED + EVALUATED + 1x projection
    worker._persist_results(fresh_ctx, _build_result())
    with postgres_session_factory() as check_2:
        final_run = check_2.get(EvaluationRun, run_id)
        final_attempt = check_2.get(AssessmentAttempt, attempt_id)
        assert (
            final_run is not None and final_run.status == EvaluationRunStatus.COMPLETED
        )
        assert (
            final_attempt is not None
            and final_attempt.status == AttemptStatus.EVALUATED
        )
        source = (
            check_2.query(EvidenceSource)
            .filter(
                EvidenceSource.source_uri
                == f"nextround://assessments/attempts/{attempt_id}"
            )
            .one()
        )
        assert (
            check_2.query(EvidenceItem)
            .filter(EvidenceItem.evidence_source_id == source.id)
            .count()
            == 1
        )
        assert (
            check_2.query(VerificationResult)
            .filter(VerificationResult.evidence_source_id == source.id)
            .count()
            == 1
        )


@pytest.mark.postgres
def test_postgres_submission_racing_with_finalization(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies on live PostgreSQL that save_task_submission racing with submit_attempt
    never writes a new TaskSubmission revision after attempt finalization (SUBMITTED).
    """
    from app.models.task_submission import TaskSubmission
    from app.services.assessment_attempt_service import (
        AssessmentAttemptService,
        AttemptStateError,
    )

    with postgres_session_factory() as setup_s:
        uid = uuid.uuid4().hex[:6]
        user = User(
            email=f"pg_race_sub_{uid}@nextround.in",
            name="PG Race Sub",
            hashed_password="pwd",
            username=f"pg_race_sub_{uid}",
        )
        setup_s.add(user)
        setup_s.flush()

        definition = AssessmentDefinition(
            identifier=f"pg-race-sub-{uid}",
            version=1,
            title="PG Race Sub",
            description="Desc",
            assessment_type=AssessmentType.PRACTICAL_CODING,
            difficulty=AssessmentDifficulty.INTERMEDIATE,
            status=AssessmentStatus.PUBLISHED,
        )
        setup_s.add(definition)
        setup_s.flush()

        task = AssessmentTask(
            assessment_definition_id=definition.id,
            identifier="t1",
            order_index=0,
            task_type=TaskType.FREE_RESPONSE,
            title="T1",
            prompt="P1",
            payload={},
            task_metadata={},
        )
        setup_s.add(task)
        setup_s.flush()
        setup_s.add(
            EvaluationRubric(
                task_id=task.id,
                evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
                criteria=[{"criterion_id": "c1", "name": "C1", "description": "D"}],
                rubric_metadata={},
            )
        )
        setup_s.commit()
        user_id, def_id, task_id = user.id, definition.id, task.id

    with postgres_session_factory() as init_s:
        svc = AssessmentAttemptService(init_s)
        att = svc.initialize_attempt(user_id, def_id)
        svc.start_attempt(att.id, user_id)
        attempt_id = att.id

    barrier = threading.Barrier(2)
    save_errors: list[Exception] = []

    def _save() -> None:
        try:
            with postgres_session_factory() as s:
                svc = AssessmentAttemptService(s)
                barrier.wait(timeout=5)
                svc.save_task_submission(
                    attempt_id=attempt_id,
                    task_id=task_id,
                    user_id=user_id,
                    submission_payload={"response_text": "Racing payload"},
                    expected_revision=1,
                )
        except Exception as exc:
            save_errors.append(exc)

    def _submit() -> None:
        with postgres_session_factory() as s:
            svc = AssessmentAttemptService(s)
            barrier.wait(timeout=5)
            svc.submit_attempt(attempt_id, user_id)

    t_save = threading.Thread(target=_save)
    t_sub = threading.Thread(target=_submit)
    t_save.start()
    t_sub.start()
    t_save.join(timeout=15)
    t_sub.join(timeout=15)

    assert not t_save.is_alive() and not t_sub.is_alive()
    if save_errors:
        assert len(save_errors) == 1
        assert isinstance(save_errors[0], AttemptStateError)

    with postgres_session_factory() as check_s:
        final_att = check_s.get(AssessmentAttempt, attempt_id)
        final_sub = (
            check_s.query(TaskSubmission)
            .filter(
                TaskSubmission.attempt_id == attempt_id,
                TaskSubmission.task_id == task_id,
            )
            .one()
        )
        assert final_att is not None and final_att.status == AttemptStatus.SUBMITTED
        # If save lost the race, revision remains 1; if save won before submit, revision is 2
        assert final_sub.revision in (1, 2)


@pytest.mark.postgres
def test_postgres_two_concurrent_submission_updates(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies on live PostgreSQL that two concurrent save_task_submission calls
    with expected_revision=1 result in exactly one success (revision=2) and one
    StaleRevisionError.
    """
    from app.models.task_submission import TaskSubmission
    from app.services.assessment_attempt_service import (
        AssessmentAttemptService,
        StaleRevisionError,
    )

    with postgres_session_factory() as setup_s:
        uid = uuid.uuid4().hex[:6]
        user = User(
            email=f"pg_conc_sub_{uid}@nextround.in",
            name="PG Conc Sub",
            hashed_password="pwd",
            username=f"pg_conc_sub_{uid}",
        )
        setup_s.add(user)
        setup_s.flush()

        definition = AssessmentDefinition(
            identifier=f"pg-conc-sub-{uid}",
            version=1,
            title="PG Conc Sub",
            description="Desc",
            assessment_type=AssessmentType.PRACTICAL_CODING,
            difficulty=AssessmentDifficulty.INTERMEDIATE,
            status=AssessmentStatus.PUBLISHED,
        )
        setup_s.add(definition)
        setup_s.flush()

        task = AssessmentTask(
            assessment_definition_id=definition.id,
            identifier="t1",
            order_index=0,
            task_type=TaskType.FREE_RESPONSE,
            title="T1",
            prompt="P1",
            payload={},
            task_metadata={},
        )
        setup_s.add(task)
        setup_s.flush()
        setup_s.add(
            EvaluationRubric(
                task_id=task.id,
                evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
                criteria=[{"criterion_id": "c1", "name": "C1", "description": "D"}],
                rubric_metadata={},
            )
        )
        setup_s.commit()
        user_id, def_id, task_id = user.id, definition.id, task.id

    with postgres_session_factory() as init_s:
        svc = AssessmentAttemptService(init_s)
        att = svc.initialize_attempt(user_id, def_id)
        svc.start_attempt(att.id, user_id)
        attempt_id = att.id

    barrier = threading.Barrier(2)
    successes: list[int] = []
    errors: list[Exception] = []

    def _save(text_val: str) -> None:
        try:
            with postgres_session_factory() as s:
                svc = AssessmentAttemptService(s)
                barrier.wait(timeout=5)
                sub = svc.save_task_submission(
                    attempt_id=attempt_id,
                    task_id=task_id,
                    user_id=user_id,
                    submission_payload={"response_text": text_val},
                    expected_revision=1,
                )
                successes.append(sub.revision)
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_save, args=("First",))
    t2 = threading.Thread(target=_save, args=("Second",))
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    assert successes == [2], f"Expected [2], got {successes} with errors={errors}"
    assert len(errors) == 1
    assert isinstance(errors[0], StaleRevisionError)

    with postgres_session_factory() as check_s:
        final_sub = (
            check_s.query(TaskSubmission)
            .filter(
                TaskSubmission.attempt_id == attempt_id,
                TaskSubmission.task_id == task_id,
            )
            .one()
        )
        assert final_sub.revision == 2


@pytest.mark.postgres
def test_postgres_expiry_after_lock_no_deadlock(
    postgres_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies on live PostgreSQL that when an attempt expires after acquiring the
    FOR UPDATE lock in save_task_submission, _apply_expiration_after_lock releases
    the lock cleanly without self-deadlock, persists EXPIRED, and raises AttemptExpiredError.
    """
    from app.services.assessment_attempt_service import (
        AssessmentAttemptService,
        AttemptExpiredError,
    )

    with postgres_session_factory() as setup_s:
        uid = uuid.uuid4().hex[:6]
        user = User(
            email=f"pg_exp_lock_{uid}@nextround.in",
            name="PG Exp Lock",
            hashed_password="pwd",
            username=f"pg_exp_lock_{uid}",
        )
        setup_s.add(user)
        setup_s.flush()

        definition = AssessmentDefinition(
            identifier=f"pg-exp-lock-{uid}",
            version=1,
            title="PG Exp Lock",
            description="Desc",
            assessment_type=AssessmentType.PRACTICAL_CODING,
            difficulty=AssessmentDifficulty.INTERMEDIATE,
            duration_minutes=30,
            status=AssessmentStatus.PUBLISHED,
        )
        setup_s.add(definition)
        setup_s.flush()

        task = AssessmentTask(
            assessment_definition_id=definition.id,
            identifier="t1",
            order_index=0,
            task_type=TaskType.FREE_RESPONSE,
            title="T1",
            prompt="P1",
            payload={},
            task_metadata={},
        )
        setup_s.add(task)
        setup_s.flush()
        setup_s.add(
            EvaluationRubric(
                task_id=task.id,
                evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
                criteria=[{"criterion_id": "c1", "name": "C1", "description": "D"}],
                rubric_metadata={},
            )
        )
        setup_s.commit()
        user_id, def_id, task_id = user.id, definition.id, task.id

    with postgres_session_factory() as init_s:
        svc = AssessmentAttemptService(init_s)
        att = svc.initialize_attempt(user_id, def_id)
        svc.start_attempt(att.id, user_id)
        attempt_id = att.id

    calls = 0

    def _flip_expired(
        self: AssessmentAttemptService,
        att: AssessmentAttempt,
        now: datetime | None = None,
    ) -> bool:
        nonlocal calls
        calls += 1
        return calls >= 2

    monkeypatch.setattr(AssessmentAttemptService, "_is_expired", _flip_expired)

    with postgres_session_factory() as s:
        svc = AssessmentAttemptService(s)
        with pytest.raises(AttemptExpiredError):
            svc.save_task_submission(
                attempt_id=attempt_id,
                task_id=task_id,
                user_id=user_id,
                submission_payload={"response_text": "Expired after lock"},
                expected_revision=1,
            )

    with postgres_session_factory() as check_s:
        final_att = check_s.get(AssessmentAttempt, attempt_id)
        assert final_att is not None and final_att.status == AttemptStatus.EXPIRED


@pytest.mark.postgres
def test_postgres_read_only_select_then_post_lock_expiry_no_deadlock_all_ops(
    postgres_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies on live PostgreSQL that a prior read-only SELECT (simulating get_current_user)
    followed by post-lock expiry in save_task_submission, submit_attempt, and abandon_attempt
    releases the FOR UPDATE lock without deadlocking and persists EXPIRED.
    """
    from app.services.assessment_attempt_service import (
        AssessmentAttemptService,
        AttemptExpiredError,
    )

    with postgres_session_factory() as setup_s:
        uid = uuid.uuid4().hex[:6]
        user = User(
            email=f"pg_exp_all_{uid}@nextround.in",
            name="PG Exp All",
            hashed_password="pwd",
            username=f"pg_exp_all_{uid}",
        )
        setup_s.add(user)
        setup_s.flush()

        definition = AssessmentDefinition(
            identifier=f"pg-exp-all-{uid}",
            version=1,
            title="PG Exp All",
            description="Desc",
            assessment_type=AssessmentType.PRACTICAL_CODING,
            difficulty=AssessmentDifficulty.INTERMEDIATE,
            duration_minutes=30,
            status=AssessmentStatus.PUBLISHED,
        )
        setup_s.add(definition)
        setup_s.flush()

        task = AssessmentTask(
            assessment_definition_id=definition.id,
            identifier="t1",
            order_index=0,
            task_type=TaskType.FREE_RESPONSE,
            title="T1",
            prompt="P1",
            payload={},
            task_metadata={},
        )
        setup_s.add(task)
        setup_s.flush()
        setup_s.add(
            EvaluationRubric(
                task_id=task.id,
                evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
                criteria=[{"criterion_id": "c1", "name": "C1", "description": "D"}],
                rubric_metadata={},
            )
        )
        setup_s.commit()
        user_id, def_id, task_id = user.id, definition.id, task.id

    calls = 0

    def _flip_expired(
        self: AssessmentAttemptService,
        att: AssessmentAttempt,
        now: datetime | None = None,
    ) -> bool:
        nonlocal calls
        calls += 1
        return calls >= 2

    monkeypatch.setattr(AssessmentAttemptService, "_is_expired", _flip_expired)

    for op_name in ("save", "submit", "abandon"):
        with postgres_session_factory() as init_s:
            svc = AssessmentAttemptService(init_s)
            att = svc.initialize_attempt(user_id, def_id)
            svc.start_attempt(att.id, user_id)
            attempt_id = att.id

        calls = 0
        with postgres_session_factory() as s:
            # Simulate get_current_user read-only SELECT starting transaction
            assert s.get(User, user_id) is not None
            svc = AssessmentAttemptService(s)
            with pytest.raises(AttemptExpiredError):
                if op_name == "save":
                    svc.save_task_submission(
                        attempt_id=attempt_id,
                        task_id=task_id,
                        user_id=user_id,
                        submission_payload={"response_text": "Late"},
                        expected_revision=1,
                    )
                elif op_name == "submit":
                    svc.submit_attempt(attempt_id, user_id)
                else:
                    svc.abandon_attempt(attempt_id, user_id)

        with postgres_session_factory() as check_s:
            persisted = check_s.get(AssessmentAttempt, attempt_id)
            assert persisted is not None and persisted.status == AttemptStatus.EXPIRED


@pytest.mark.postgres
@pytest.mark.parametrize("competing_op", ["submit", "abandon"])
def test_postgres_concurrent_terminal_transition_versus_expiry(
    postgres_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    competing_op: str,
) -> None:
    """
    Races submit_attempt / abandon_attempt against save_task_submission with
    post-lock expiry on live PostgreSQL. SUBMITTED and ABANDONED must never be
    overwritten to EXPIRED.
    """
    from app.services.assessment_attempt_service import (
        AssessmentAttemptService,
        AttemptExpiredError,
        AttemptStateError,
    )

    with postgres_session_factory() as setup_s:
        uid = uuid.uuid4().hex[:6]
        user = User(
            email=f"pg_race_exp_{competing_op}_{uid}@nextround.in",
            name="PG Race Exp",
            hashed_password="pwd",
            username=f"pg_race_exp_{competing_op}_{uid}",
        )
        setup_s.add(user)
        setup_s.flush()

        definition = AssessmentDefinition(
            identifier=f"pg-race-exp-{competing_op}-{uid}",
            version=1,
            title="PG Race Exp",
            description="Desc",
            assessment_type=AssessmentType.PRACTICAL_CODING,
            difficulty=AssessmentDifficulty.INTERMEDIATE,
            duration_minutes=30,
            status=AssessmentStatus.PUBLISHED,
        )
        setup_s.add(definition)
        setup_s.flush()

        task = AssessmentTask(
            assessment_definition_id=definition.id,
            identifier="t1",
            order_index=0,
            task_type=TaskType.FREE_RESPONSE,
            title="T1",
            prompt="P1",
            payload={},
            task_metadata={},
        )
        setup_s.add(task)
        setup_s.flush()
        setup_s.add(
            EvaluationRubric(
                task_id=task.id,
                evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
                criteria=[{"criterion_id": "c1", "name": "C1", "description": "D"}],
                rubric_metadata={},
            )
        )
        setup_s.commit()
        user_id, def_id, task_id = user.id, definition.id, task.id

    with postgres_session_factory() as init_s:
        svc = AssessmentAttemptService(init_s)
        att = svc.initialize_attempt(user_id, def_id)
        svc.start_attempt(att.id, user_id)
        attempt_id = att.id

    # Only save_task_submission flips to expired after lock; competing op sees non-expired
    original_is_expired = AssessmentAttemptService._is_expired
    save_calls: list[int] = [0]

    def _selective_expired(
        self: AssessmentAttemptService,
        att: AssessmentAttempt,
        now: datetime | None = None,
    ) -> bool:
        if threading.current_thread().name == "save-expiry-thread":
            save_calls[0] += 1
            return save_calls[0] >= 2
        return original_is_expired(self, att, now=now)

    monkeypatch.setattr(AssessmentAttemptService, "_is_expired", _selective_expired)

    barrier = threading.Barrier(2)
    save_errors: list[Exception] = []
    competing_errors: list[Exception] = []

    def _save() -> None:
        try:
            with postgres_session_factory() as s:
                svc = AssessmentAttemptService(s)
                barrier.wait(timeout=5)
                svc.save_task_submission(
                    attempt_id=attempt_id,
                    task_id=task_id,
                    user_id=user_id,
                    submission_payload={"response_text": "Racing expiry"},
                    expected_revision=1,
                )
        except Exception as exc:
            save_errors.append(exc)

    def _compete() -> None:
        try:
            with postgres_session_factory() as s:
                svc = AssessmentAttemptService(s)
                barrier.wait(timeout=5)
                if competing_op == "submit":
                    svc.submit_attempt(attempt_id, user_id)
                else:
                    svc.abandon_attempt(attempt_id, user_id)
        except Exception as exc:
            competing_errors.append(exc)

    t_save = threading.Thread(target=_save, name="save-expiry-thread")
    t_comp = threading.Thread(target=_compete, name="competing-thread")
    t_save.start()
    t_comp.start()
    t_save.join(timeout=15)
    t_comp.join(timeout=15)

    assert not t_save.is_alive() and not t_comp.is_alive()
    assert len(save_errors) == 1

    expected_terminal = (
        AttemptStatus.SUBMITTED if competing_op == "submit" else AttemptStatus.ABANDONED
    )
    with postgres_session_factory() as check_s:
        final_att = check_s.get(AssessmentAttempt, attempt_id)
        assert final_att is not None
        if isinstance(save_errors[0], AttemptStateError):
            # Competing op won: SUBMITTED/ABANDONED must NOT be overwritten to EXPIRED
            assert final_att.status == expected_terminal
            assert competing_errors == []
        else:
            # Expiry won: EXPIRED persisted, competing op saw EXPIRED
            assert isinstance(save_errors[0], AttemptExpiredError)
            assert final_att.status == AttemptStatus.EXPIRED
            assert len(competing_errors) == 1
            assert isinstance(
                competing_errors[0], (AttemptExpiredError, AttemptStateError)
            )


@pytest.mark.postgres
def test_postgres_concurrent_reaper_and_reclaim_race(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Verifies on live PostgreSQL that multiple workers invoking reap_stale_runs_once()
    concurrently alongside poll_and_claim_next_run() reap exhausted runs exactly once
    (FAILED, attempt SUBMITTED) without touching reclaimable under-limit runs.
    """
    from app.workers.worker import EvaluationWorker

    with postgres_session_factory() as s:
        _, definition, _, att_exhausted, _ = _create_test_context(s)
        repo = EvaluationRunRepository(s)
        now = datetime.now(UTC)
        att_exhausted.status = AttemptStatus.EVALUATING
        run_exhausted = EvaluationRun(
            attempt_id=att_exhausted.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.RUNNING,
            evaluator_name="standard_assessment_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="pg-reap-r1",
            submission_snapshot_hash="pg-reap-s1",
            lease_token=uuid.uuid4(),
            lease_expires_at=now - timedelta(seconds=30),
            delivery_attempts=3,
            max_delivery_attempts=3,
            worker_id="dead-pg-worker",
        )
        repo.create_run(run_exhausted)
        s.commit()
        exhausted_run_id = run_exhausted.id
        exhausted_att_id = att_exhausted.id

    barrier = threading.Barrier(3)
    reaped_counts: list[int] = []
    claimed_ids: list[uuid.UUID] = []

    def _reap(idx: int) -> None:
        w = EvaluationWorker(
            session_factory=postgres_session_factory,
            worker_id=f"pg-reaper-{idx}",
            enabled=True,
        )
        barrier.wait(timeout=5)
        reaped_counts.append(w.reap_stale_runs_once())

    def _claim() -> None:
        barrier.wait(timeout=5)
        with postgres_session_factory() as cs:
            crepo = EvaluationRunRepository(cs)
            claimed, _ = crepo.poll_and_claim_next_run("pg-claimer", 60)
            if claimed is not None:
                claimed_ids.append(claimed.id)
            cs.commit()

    threads = [
        threading.Thread(target=_reap, args=(1,)),
        threading.Thread(target=_reap, args=(2,)),
        threading.Thread(target=_claim),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert sum(reaped_counts) == 1
    assert exhausted_run_id not in claimed_ids

    with postgres_session_factory() as check_s:
        final_run = check_s.get(EvaluationRun, exhausted_run_id)
        final_att = check_s.get(AssessmentAttempt, exhausted_att_id)
        assert final_run is not None and final_run.status == EvaluationRunStatus.FAILED
        assert final_att is not None and final_att.status == AttemptStatus.SUBMITTED


@pytest.mark.postgres
def test_postgres_lease_loss_versus_projection_failure_recovery(
    postgres_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies on live PostgreSQL:
    - Stale lease token returns False without overwriting active worker's RUNNING run.
    - Genuine AssessmentProjectionError rolls back partial writes and marks run FAILED.
    """
    from app.services.assessment_evidence_projection_service import (
        AssessmentEvidenceProjectionService,
        AssessmentProjectionError,
    )
    from app.workers.evaluator import ClaimedRunContext, EvaluationResult
    from app.workers.worker import EvaluationWorker

    with postgres_session_factory() as s:
        _, definition, task, attempt, _ = _create_test_context(s)
        repo = EvaluationRunRepository(s)
        run = EvaluationRun(
            attempt_id=attempt.id,
            assessment_definition_id=definition.id,
            run_number=1,
            status=EvaluationRunStatus.PENDING,
            evaluator_name="standard_assessment_evaluator",
            evaluator_version="v1.0.0",
            schema_version=1,
            rubric_snapshot_hash="pg-proj-r1",
            submission_snapshot_hash="pg-proj-s1",
            delivery_attempts=0,
            max_delivery_attempts=3,
        )
        repo.create_run(run)
        s.commit()

        claimed, fresh_tok = repo.claim_run_for_worker(run.id, "pg-fresh-worker", 60)
        assert claimed is not None and fresh_tok is not None
        attempt.status = AttemptStatus.EVALUATING
        s.commit()
        run_id = run.id
        att_id = attempt.id
        def_id = definition.id
        task_id = task.id

    worker = EvaluationWorker(
        session_factory=postgres_session_factory,
        worker_id="pg-persist-worker",
        enabled=True,
    )

    def _make_eval_result() -> EvaluationResult:
        te = TaskEvaluation(
            evaluation_run_id=run_id,
            attempt_id=att_id,
            task_id=task_id,
            assessment_definition_id=def_id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=EvaluationMode.AUTOMATED,
            is_automated_complete=True,
            is_manual_complete=True,
            task_payload_snapshot={},
            rubric_criteria_snapshot=[],
            rubric_metadata_snapshot={},
            submission_payload_snapshot={},
            evaluator_version="v1.0.0",
            schema_version=1,
        )
        return EvaluationResult(
            task_evaluations=[(te, [])],
            final_status=EvaluationRunStatus.COMPLETED,
        )

    # 1. Stale lease token -> ignored cleanly, run remains RUNNING under fresh_tok
    stale_ctx = ClaimedRunContext(
        run_id=run_id,
        attempt_id=att_id,
        assessment_definition_id=def_id,
        run_number=1,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="pg-proj-r1",
        submission_snapshot_hash="pg-proj-s1",
        delivery_attempts=1,
        max_delivery_attempts=3,
        lease_token=uuid.uuid4(),
        worker_id="pg-stale-worker",
    )
    worker._persist_results(stale_ctx, _make_eval_result())

    with postgres_session_factory() as check_s:
        r_mid = check_s.get(EvaluationRun, run_id)
        assert r_mid is not None and r_mid.status == EvaluationRunStatus.RUNNING
        assert r_mid.lease_token == fresh_tok

    # 2. Fresh lease token + AssessmentProjectionError -> rolled back & failed
    fresh_ctx = ClaimedRunContext(
        run_id=run_id,
        attempt_id=att_id,
        assessment_definition_id=def_id,
        run_number=1,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="pg-proj-r1",
        submission_snapshot_hash="pg-proj-s1",
        delivery_attempts=1,
        max_delivery_attempts=3,
        lease_token=fresh_tok,
        worker_id="pg-fresh-worker",
    )

    def _raise_proj(
        self: AssessmentEvidenceProjectionService, evaluation_run_id: uuid.UUID
    ) -> Any:
        raise AssessmentProjectionError("pg deterministic projection failure")

    monkeypatch.setattr(
        AssessmentEvidenceProjectionService, "project_completed_run", _raise_proj
    )
    worker._persist_results(fresh_ctx, _make_eval_result())

    with postgres_session_factory() as check_s:
        r_end = check_s.get(EvaluationRun, run_id)
        a_end = check_s.get(AssessmentAttempt, att_id)
        assert r_end is not None and r_end.status == EvaluationRunStatus.FAILED
        assert a_end is not None and a_end.status == AttemptStatus.SUBMITTED
        assert (
            check_s.query(TaskEvaluation).filter_by(evaluation_run_id=run_id).count()
            == 0
        )
