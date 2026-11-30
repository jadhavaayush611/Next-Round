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

        success = run_repo.persist_evaluation_results(
            run_id=run.id,
            lease_token=token,
            task_evaluations=[(task_eval, [crit_1, crit_2])],
            final_status=EvaluationRunStatus.COMPLETED,
        )
        session.commit()
        assert success is False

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
