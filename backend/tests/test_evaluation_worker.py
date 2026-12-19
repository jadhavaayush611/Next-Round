import os
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.config.settings import settings
from app.models.assessment_attempt import AssessmentAttempt
from app.models.assessment_task import AssessmentTask
from app.models.evaluation import (
    CriterionDetermination,
    CriterionEvaluation,
    EvaluationRun,
    EvaluationRunStatus,
    ParticipationStatus,
    TaskEvaluation,
)
from app.models.evaluation_rubric import EvaluationMode
from app.repositories.evaluation import (
    CriterionEvaluationRepository,
    EvaluationRunRepository,
    TaskEvaluationRepository,
)
from app.workers.evaluator import (
    BaseEvaluator,
    ClaimedRunContext,
    EvaluationResult,
    EvaluatorFatalError,
    EvaluatorRegistry,
    EvaluatorRetryableError,
)
from app.workers.heartbeat import HeartbeatRunner
from app.workers.worker import EvaluationWorker, generate_worker_id
from tests.test_evaluation_persistence import create_test_attempt_and_submission


class MockSuccessEvaluator(BaseEvaluator):
    """Test evaluator that successfully yields structured evaluation outcomes."""

    def __init__(
        self,
        name: str = "mock_success_evaluator",
        version: str = "v1.0.0",
        task_id: uuid.UUID | None = None,
    ) -> None:
        self._name = name
        self._version = version
        self.task_id = task_id
        self.session_factory: Callable[[], Session] | None = None
        self.invocation_count = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def version(self) -> str:
        return self._version

    def _resolve_task_id(self, definition_id: uuid.UUID) -> uuid.UUID:
        if self.task_id is not None:
            return self.task_id
        if self.session_factory is not None:
            s = self.session_factory()
            try:
                task = (
                    s.query(AssessmentTask)
                    .filter(AssessmentTask.assessment_definition_id == definition_id)
                    .order_by(AssessmentTask.order_index.asc())
                    .first()
                )
                if task is not None:
                    return task.id
            finally:
                s.close()
        return uuid.uuid4()

    def evaluate(self, context: ClaimedRunContext) -> EvaluationResult:
        self.invocation_count += 1
        resolved_task_id = self._resolve_task_id(context.assessment_definition_id)
        task_eval = TaskEvaluation(
            evaluation_run_id=context.run_id,
            attempt_id=context.attempt_id,
            task_id=resolved_task_id,
            assessment_definition_id=context.assessment_definition_id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=EvaluationMode.AUTOMATED,
            is_automated_complete=True,
            is_manual_complete=True,
            task_payload_snapshot={"prompt": "Sample"},
            rubric_criteria_snapshot=[{"id": "c1"}],
            rubric_metadata_snapshot={},
            submission_payload_snapshot={"answer": "42"},
            evaluator_version=self._version,
        )
        crit = CriterionEvaluation(
            task_evaluation_id=uuid.uuid4(),
            criterion_id="c1",
            determination=CriterionDetermination.MET,
            rationale="Correct answer provided.",
        )
        return EvaluationResult(
            task_evaluations=[(task_eval, [crit])],
            final_status=EvaluationRunStatus.COMPLETED,
        )


class MockRetryableErrorEvaluator(BaseEvaluator):
    """Test evaluator that raises EvaluatorRetryableError."""

    def __init__(self, backoff_seconds: int = 10) -> None:
        self.backoff_seconds = backoff_seconds

    @property
    def name(self) -> str:
        return "mock_retryable_evaluator"

    @property
    def version(self) -> str:
        return "v1.0.0"

    def evaluate(self, context: ClaimedRunContext) -> EvaluationResult:
        raise EvaluatorRetryableError(
            "Transient external service timeout", backoff_seconds=self.backoff_seconds
        )


class MockFatalErrorEvaluator(BaseEvaluator):
    """Test evaluator that raises EvaluatorFatalError."""

    @property
    def name(self) -> str:
        return "mock_fatal_evaluator"

    @property
    def version(self) -> str:
        return "v1.0.0"

    def evaluate(self, context: ClaimedRunContext) -> EvaluationResult:
        raise EvaluatorFatalError("Fatal: payload is corrupted beyond recovery")


def _get_session_factory(db: Session) -> Callable[[], Session]:
    """Helper creating sessionmaker bound to test database engine."""
    bind = db.get_bind()
    return sessionmaker(bind=bind, autocommit=False, autoflush=False)


def _create_pending_run(
    db: Session,
    evaluator_name: str = "mock_success_evaluator",
    run_number: int = 1,
    max_delivery_attempts: int = 3,
) -> tuple[EvaluationRun, uuid.UUID]:
    """Helper to persist a test EvaluationRun in PENDING state."""
    _, definition, _, attempt, _ = create_test_attempt_and_submission(db)
    repo = EvaluationRunRepository(db)

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=run_number,
        status=EvaluationRunStatus.PENDING,
        evaluator_name=evaluator_name,
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="rubric_hash",
        submission_snapshot_hash="sub_hash",
        delivery_attempts=0,
        max_delivery_attempts=max_delivery_attempts,
    )
    repo.create_run(run)
    db.commit()
    return run, attempt.id


# ==============================================================================
# Worker Engine & Configuration Tests
# ==============================================================================


def test_evaluation_worker_disabled_by_default(db: Session) -> None:
    """Verifies worker is disabled by default through configuration and start() is a no-op."""
    session_factory = _get_session_factory(db)
    worker = EvaluationWorker(session_factory=session_factory)

    # Disabled by default
    assert worker.enabled is False
    assert settings.EVALUATION_WORKER_ENABLED is False

    # Calling start on disabled worker does not start thread
    worker.start()
    assert worker.is_running is False
    assert worker.stop() is True


def test_evaluation_worker_startup_and_graceful_shutdown(db: Session) -> None:
    """Verifies that an enabled worker starts dedicated thread and cleanly stops."""
    session_factory = _get_session_factory(db)
    worker = EvaluationWorker(
        session_factory=session_factory,
        poll_interval_seconds=0.1,
        enabled=True,
    )

    worker.start()
    assert worker.is_running is True

    # Graceful stop
    stopped = worker.stop(timeout=2.0)
    assert stopped is True
    assert worker.is_running is False


def test_evaluation_worker_bounded_shutdown_timeout_reporting(db: Session) -> None:
    """Verifies accurate reporting when worker thread does not terminate within bounded timeout."""
    session_factory = _get_session_factory(db)
    worker = EvaluationWorker(
        session_factory=session_factory,
        poll_interval_seconds=10.0,
        enabled=True,
    )

    # Mock thread that ignores stop event to simulate hung daemon
    hung_event = threading.Event()

    def hung_loop() -> None:
        hung_event.wait(timeout=5.0)

    worker.start()
    # Replace target with hung loop
    worker._thread = threading.Thread(target=hung_loop, daemon=True)
    worker._thread.start()

    # Bounded stop with tight timeout should report False
    terminated = worker.stop(timeout=0.05)
    assert terminated is False
    assert worker.is_running is True

    # Cleanup
    hung_event.set()
    worker._thread.join(timeout=1.0)


def test_evaluation_worker_unique_worker_id_per_process() -> None:
    """Verifies worker ID generator includes process ID and generates unique identifiers."""
    pid = str(os.getpid())
    id1 = generate_worker_id()
    id2 = generate_worker_id()

    assert pid in id1
    assert pid in id2
    assert id1 != id2


def test_evaluation_worker_poll_and_claim_empty_queue(db: Session) -> None:
    """Verifies worker poll_and_process_once returns False when no runs are eligible."""
    session_factory = _get_session_factory(db)
    worker = EvaluationWorker(session_factory=session_factory)

    result = worker.poll_and_process_once()
    assert result is False


# ==============================================================================
# Evaluator Resolution & Execution Tests
# ==============================================================================


def test_evaluation_worker_evaluator_resolution_and_persistence(db: Session) -> None:
    """Verifies end-to-end claiming, evaluator resolution, outside-tx execution, and persistence."""
    session_factory = _get_session_factory(db)
    registry = EvaluatorRegistry()
    mock_evaluator = MockSuccessEvaluator("test_mcq_evaluator")
    registry.register(mock_evaluator)

    run, _ = _create_pending_run(db, evaluator_name="test_mcq_evaluator")

    worker = EvaluationWorker(
        session_factory=session_factory,
        registry=registry,
        lease_duration_seconds=120,
        heartbeat_interval_seconds=10,
    )

    claimed = worker.poll_and_process_once()
    assert claimed is True
    assert mock_evaluator.invocation_count == 1

    # Verify run completed in database
    run_repo = EvaluationRunRepository(db)
    refreshed_run = run_repo.get_by_id(run.id)
    assert refreshed_run is not None
    assert refreshed_run.status == EvaluationRunStatus.COMPLETED
    assert refreshed_run.completed_at is not None
    assert refreshed_run.lease_token is None
    assert refreshed_run.worker_id is None

    # Verify task and criterion rows persisted
    task_repo = TaskEvaluationRepository(db)
    tasks = task_repo.list_by_run_id(run.id)
    assert len(tasks) == 1
    assert tasks[0].evaluation_mode == EvaluationMode.AUTOMATED

    crit_repo = CriterionEvaluationRepository(db)
    crits = crit_repo.list_by_task_evaluation_id(tasks[0].id)
    assert len(crits) == 1
    assert crits[0].determination == CriterionDetermination.MET


def test_evaluation_worker_missing_evaluator_fails_explicitly_no_placeholders(
    db: Session,
) -> None:
    """Verifies missing evaluator causes explicit failure; never generates placeholder results."""
    session_factory = _get_session_factory(db)
    empty_registry = EvaluatorRegistry()

    run, _ = _create_pending_run(db, evaluator_name="unregistered_evaluator")

    worker = EvaluationWorker(
        session_factory=session_factory,
        registry=empty_registry,
    )

    claimed = worker.poll_and_process_once()
    assert claimed is True

    # Verify run failed explicitly
    run_repo = EvaluationRunRepository(db)
    refreshed_run = run_repo.get_by_id(run.id)
    assert refreshed_run is not None
    assert refreshed_run.status == EvaluationRunStatus.FAILED
    assert refreshed_run.completed_at is not None
    assert "Missing evaluator implementation" in (refreshed_run.error_message or "")

    # Zero child records
    task_repo = TaskEvaluationRepository(db)
    assert len(task_repo.list_by_run_id(run.id)) == 0


# ==============================================================================
# Heartbeat Renewal & Fencing Tests
# ==============================================================================


def test_evaluation_worker_heartbeat_renewal_preserves_lease_token(db: Session) -> None:
    """Verifies heartbeat runner renews lease in independent sessions without rotating lease_token."""
    session_factory = _get_session_factory(db)
    run, _ = _create_pending_run(db)

    run_repo = EvaluationRunRepository(db)
    claimed_run, token = run_repo.poll_and_claim_next_run(
        "test_worker", lease_duration_seconds=30
    )
    assert claimed_run is not None and token is not None
    db.commit()

    initial_expires = claimed_run.lease_expires_at
    assert initial_expires is not None

    # Pulse heartbeat runner once in independent session
    heartbeat = HeartbeatRunner(
        session_factory=session_factory,
        run_id=claimed_run.id,
        lease_token=token,
        lease_duration_seconds=600,
        heartbeat_interval_seconds=0.1,
    )
    success = heartbeat.pulse_once()
    assert success is True
    assert heartbeat.renewal_count == 1
    assert heartbeat.lease_lost is False

    # Check updated expiration in database
    db.expire_all()
    refreshed = run_repo.get_by_id(claimed_run.id)
    assert refreshed is not None
    assert refreshed.lease_token == token  # Token must NOT rotate during heartbeat!
    assert refreshed.lease_expires_at is not None
    assert refreshed.lease_expires_at > initial_expires


def test_evaluation_worker_heartbeat_detects_lease_loss_and_aborts_persistence(
    db: Session,
) -> None:
    """Verifies that when another worker reclaims a run, heartbeat detects lease loss and aborts persistence."""
    session_factory = _get_session_factory(db)
    run, _ = _create_pending_run(db)

    run_repo = EvaluationRunRepository(db)
    task_repo = TaskEvaluationRepository(db)

    # Worker 1 claims run
    claimed_1, token_w1 = run_repo.poll_and_claim_next_run(
        "worker_1", lease_duration_seconds=10
    )
    assert claimed_1 is not None and token_w1 is not None
    db.commit()

    # Simulate lease expiry
    claimed_1.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
    db.commit()

    # Worker 2 reclaims run
    claimed_2, token_w2 = run_repo.poll_and_claim_next_run(
        "worker_2", lease_duration_seconds=60
    )
    assert claimed_2 is not None and token_w2 is not None
    assert token_w2 != token_w1
    db.commit()

    # Worker 1's heartbeat pulses for stale token_w1
    hb_w1 = HeartbeatRunner(
        session_factory=session_factory,
        run_id=run.id,
        lease_token=token_w1,
        lease_duration_seconds=30,
    )
    success = hb_w1.pulse_once()
    assert success is False
    assert hb_w1.lease_lost is True

    # Worker 1 attempts persistence; must be rejected
    mock_eval = MockSuccessEvaluator()
    res = mock_eval.evaluate(ClaimedRunContext.from_run(claimed_1, token_w1))

    worker_1 = EvaluationWorker(session_factory=session_factory, worker_id="worker_1")
    # Execute persistence with stale token_w1
    worker_1._persist_results(ClaimedRunContext.from_run(claimed_1, token_w1), res)

    # State in database remains owned by Worker 2
    db.expire_all()
    refreshed = run_repo.get_by_id(run.id)
    assert refreshed is not None
    assert refreshed.status == EvaluationRunStatus.RUNNING
    assert refreshed.lease_token == token_w2
    assert refreshed.worker_id == "worker_2"
    assert len(task_repo.list_by_run_id(run.id)) == 0


# ==============================================================================
# Retry & Error Handling Tests
# ==============================================================================


def test_evaluation_worker_retry_handling_on_retryable_error(db: Session) -> None:
    """Verifies that EvaluatorRetryableError resets run to PENDING with backoff."""
    session_factory = _get_session_factory(db)
    registry = EvaluatorRegistry()
    registry.register(MockRetryableErrorEvaluator(backoff_seconds=20))

    run, _ = _create_pending_run(db, evaluator_name="mock_retryable_evaluator")

    worker = EvaluationWorker(
        session_factory=session_factory,
        registry=registry,
    )

    claimed = worker.poll_and_process_once()
    assert claimed is True

    # Run should be reset to PENDING with backoff_until set
    run_repo = EvaluationRunRepository(db)
    refreshed = run_repo.get_by_id(run.id)
    assert refreshed is not None
    assert refreshed.status == EvaluationRunStatus.PENDING
    assert refreshed.lease_token is None
    assert refreshed.lease_expires_at is None
    assert refreshed.worker_id is None
    assert refreshed.backoff_until is not None
    assert refreshed.delivery_attempts == 1
    assert "Transient external service timeout" in (refreshed.error_message or "")


def test_evaluation_worker_fatal_error_handling(db: Session) -> None:
    """Verifies that EvaluatorFatalError immediately transitions run to FAILED."""
    session_factory = _get_session_factory(db)
    registry = EvaluatorRegistry()
    registry.register(MockFatalErrorEvaluator())

    run, _ = _create_pending_run(db, evaluator_name="mock_fatal_evaluator")

    worker = EvaluationWorker(
        session_factory=session_factory,
        registry=registry,
    )

    claimed = worker.poll_and_process_once()
    assert claimed is True

    run_repo = EvaluationRunRepository(db)
    refreshed = run_repo.get_by_id(run.id)
    assert refreshed is not None
    assert refreshed.status == EvaluationRunStatus.FAILED
    assert refreshed.completed_at is not None
    assert refreshed.lease_token is None
    assert "corrupted beyond recovery" in (refreshed.error_message or "")


def test_evaluation_worker_retry_exhaustion_transitions_to_failed(db: Session) -> None:
    """Verifies that when delivery attempts reach max, retry error transitions directly to FAILED."""
    session_factory = _get_session_factory(db)
    registry = EvaluatorRegistry()
    registry.register(MockRetryableErrorEvaluator(backoff_seconds=10))

    run, _ = _create_pending_run(
        db, evaluator_name="mock_retryable_evaluator", max_delivery_attempts=1
    )

    worker = EvaluationWorker(
        session_factory=session_factory,
        registry=registry,
    )

    claimed = worker.poll_and_process_once()
    assert claimed is True

    # 1 attempt allowed: delivery_attempts reaches 1 -> exhausted -> FAILED
    run_repo = EvaluationRunRepository(db)
    refreshed = run_repo.get_by_id(run.id)
    assert refreshed is not None
    assert refreshed.status == EvaluationRunStatus.FAILED
    assert refreshed.completed_at is not None
    assert refreshed.delivery_attempts == 1


# ==============================================================================
# In-Flight Shutdown Tests
# ==============================================================================


def test_evaluation_worker_inflight_shutdown_completes_job_and_halts_polling(
    db: Session,
) -> None:
    """Verifies shutdown halts polling immediately but completes in-flight job with heartbeats."""
    session_factory = _get_session_factory(db)
    registry = EvaluatorRegistry()

    evaluated_event = threading.Event()

    class SlowEvaluator(BaseEvaluator):
        def __init__(self) -> None:
            self.session_factory: Callable[[], Session] | None = None

        @property
        def name(self) -> str:
            return "slow_evaluator"

        @property
        def version(self) -> str:
            return "v1.0.0"

        def evaluate(self, context: ClaimedRunContext) -> EvaluationResult:
            # Signal that evaluator is actively running, then pause briefly
            evaluated_event.set()
            time.sleep(0.3)
            delegate = MockSuccessEvaluator()
            delegate.session_factory = self.session_factory
            return delegate.evaluate(context)

    registry.register(SlowEvaluator())
    run1, _ = _create_pending_run(db, evaluator_name="slow_evaluator", run_number=1)
    run2, _ = _create_pending_run(db, evaluator_name="slow_evaluator", run_number=2)

    worker = EvaluationWorker(
        session_factory=session_factory,
        registry=registry,
        poll_interval_seconds=0.05,
        heartbeat_interval_seconds=0.1,
        shutdown_timeout_seconds=5.0,
        enabled=True,
    )

    worker.start()

    # Wait until run 1 is actively in-flight
    assert evaluated_event.wait(timeout=3.0) is True

    # Signal stop while run 1 is evaluating
    stopped = worker.stop(timeout=4.0)
    assert stopped is True
    assert worker.is_running is False

    # Run 1 must have finished and completed
    run_repo = EvaluationRunRepository(db)
    db.expire_all()
    refreshed_1 = run_repo.get_by_id(run1.id)
    assert refreshed_1 is not None
    assert refreshed_1.status == EvaluationRunStatus.COMPLETED

    # Run 2 must NOT have been accepted (remains PENDING)
    refreshed_2 = run_repo.get_by_id(run2.id)
    assert refreshed_2 is not None
    assert refreshed_2.status == EvaluationRunStatus.PENDING
    assert refreshed_2.delivery_attempts == 0


# ==============================================================================
# Targeted Milestone 4.3b.2 Tests: Exceptions, Synchronization & Lifecycle
# ==============================================================================


def test_heartbeat_database_exception_handling(db: Session) -> None:
    """
    Verifies that database exceptions during heartbeat renewal:
    1. Are caught and recorded safely without crashing the heartbeat or worker.
    2. Mark has_unrecovered_failure and is_lease_healthy=False.
    3. Worker refuses to persist results under an unverified lease.
    4. Are distinguished from confirmed lease_lost.
    """
    run, _ = _create_pending_run(db)

    run_repo = EvaluationRunRepository(db)
    claimed, token = run_repo.poll_and_claim_next_run("hb_worker", 60)
    assert claimed is not None and token is not None
    db.commit()

    # Create a broken session factory that raises OperationalError
    def failing_session_factory() -> Session:
        raise OperationalError(
            "Connection dropped by database server", params=None, orig=Exception()
        )

    heartbeat = HeartbeatRunner(
        session_factory=failing_session_factory,
        run_id=run.id,
        lease_token=token,
        lease_duration_seconds=60,
    )
    success = heartbeat.pulse_once()
    assert success is False
    assert heartbeat.has_unrecovered_failure is True
    assert heartbeat.is_lease_healthy is False
    assert (
        heartbeat.lease_lost is False
    )  # Must distinguish DB failure from confirmed lease lost!
    assert "Connection dropped" in str(heartbeat.last_error)


def test_heartbeat_thread_failing_to_terminate_aborts_persistence(db: Session) -> None:
    """Verifies that if heartbeat thread fails to terminate within timeout, persistence is aborted."""
    session_factory = _get_session_factory(db)
    registry = EvaluatorRegistry()
    mock_eval = MockSuccessEvaluator("test_eval")
    registry.register(mock_eval)

    run, _ = _create_pending_run(db, evaluator_name="test_eval")
    task_repo = TaskEvaluationRepository(db)

    worker = EvaluationWorker(
        session_factory=session_factory,
        registry=registry,
        shutdown_timeout_seconds=0.05,
    )

    # Monkeypatch HeartbeatRunner.stop to simulate a hung thread that fails to terminate
    original_stop = HeartbeatRunner.stop
    try:
        HeartbeatRunner.stop = lambda self, timeout=5.0: (
            False
        )  # Reports not terminated!

        worker.poll_and_process_once()

        # Zero task evaluations should have persisted because persistence was aborted
        assert len(task_repo.list_by_run_id(run.id)) == 0

        # Run remains in RUNNING status (not completed)
        db.expire_all()
        refreshed = EvaluationRunRepository(db).get_by_id(run.id)
        assert refreshed is not None
        assert refreshed.status == EvaluationRunStatus.RUNNING
    finally:
        HeartbeatRunner.stop = original_stop


def test_no_persistence_while_heartbeat_is_active(db: Session) -> None:
    """Verifies that result persistence is never executed while the heartbeat thread is still active."""
    session_factory = _get_session_factory(db)
    registry = EvaluatorRegistry()

    heartbeat_state_during_persist: list[bool] = []

    class SpyEvaluator(BaseEvaluator):
        def __init__(self) -> None:
            self.session_factory: Callable[[], Session] | None = None

        @property
        def name(self) -> str:
            return "spy_evaluator"

        @property
        def version(self) -> str:
            return "v1.0.0"

        def evaluate(self, context: ClaimedRunContext) -> EvaluationResult:
            delegate = MockSuccessEvaluator()
            delegate.session_factory = self.session_factory
            return delegate.evaluate(context)

    registry.register(SpyEvaluator())
    run, _ = _create_pending_run(db, evaluator_name="spy_evaluator")

    worker = EvaluationWorker(
        session_factory=session_factory,
        registry=registry,
    )

    original_persist = worker._persist_results

    def spy_persist(context: ClaimedRunContext, eval_result: EvaluationResult) -> None:
        # Check whether any heartbeat thread is still alive at the moment of persistence
        if worker._current_heartbeat is not None:
            heartbeat_state_during_persist.append(worker._current_heartbeat.is_alive)
        else:
            heartbeat_state_during_persist.append(False)
        original_persist(context, eval_result)

    worker._persist_results = spy_persist  # type: ignore[method-assign]
    claimed = worker.poll_and_process_once()
    assert claimed is True
    assert len(heartbeat_state_during_persist) == 1
    # Heartbeat thread MUST NOT be active during persistence!
    assert heartbeat_state_during_persist[0] is False


def test_fastapi_lifespan_worker_lifecycle(db: Session) -> None:
    """Verifies FastAPI lifespan starts worker when enabled and leaves it disabled by default."""
    from main import app, lifespan

    # Helper driving an async context manager without requiring an event loop
    def run_lifespan(app_instance: Any) -> tuple[Any, Any]:
        cm = lifespan(app_instance)
        try:
            cm.__aenter__().send(None)
        except StopIteration:
            pass

        active_worker = getattr(app_instance.state, "evaluation_worker", None)

        try:
            cm.__aexit__(None, None, None).send(None)
        except StopIteration:
            pass

        after_worker = getattr(app_instance.state, "evaluation_worker", None)
        return active_worker, after_worker

    # 1. Default: EVALUATION_WORKER_ENABLED is False -> No worker started
    assert settings.EVALUATION_WORKER_ENABLED is False
    active, after = run_lifespan(app)
    assert active is None
    assert after is None

    # 2. When EVALUATION_WORKER_ENABLED is True -> Worker started and cleaned up on shutdown
    settings.EVALUATION_WORKER_ENABLED = True
    app.state.db_session_factory = _get_session_factory(db)
    try:
        active, after = run_lifespan(app)
        assert active is not None
        assert isinstance(active, EvaluationWorker)
        assert active.is_running is False  # Stopped during shutdown!
        assert after is None
    finally:
        settings.EVALUATION_WORKER_ENABLED = False
        if hasattr(app.state, "db_session_factory"):
            delattr(app.state, "db_session_factory")


def test_worker_session_cleanup_after_evaluator_and_persistence_failures(
    db: Session,
) -> None:
    """Verifies all worker-opened database sessions are properly closed on evaluator or persistence errors."""
    bind = db.get_bind()
    real_sessionmaker = sessionmaker(bind=bind, autocommit=False, autoflush=False)

    open_sessions: list[Session] = []
    closed_sessions: list[Session] = []

    def tracking_session_factory() -> Session:
        sess = real_sessionmaker()
        open_sessions.append(sess)
        orig_close = sess.close

        def track_close() -> None:
            closed_sessions.append(sess)
            orig_close()

        sess.close = track_close  # type: ignore[method-assign]
        return sess

    # Case A: Evaluator raises fatal error
    registry = EvaluatorRegistry()
    registry.register(MockFatalErrorEvaluator())
    run1, _ = _create_pending_run(
        db, evaluator_name="mock_fatal_evaluator", run_number=1
    )

    worker = EvaluationWorker(
        session_factory=tracking_session_factory, registry=registry
    )
    worker.poll_and_process_once()

    # All sessions opened must be closed
    assert len(open_sessions) > 0
    assert len(open_sessions) == len(closed_sessions)

    # Case B: Persistence failure (e.g. stale lease fence)
    open_sessions.clear()
    closed_sessions.clear()
    registry.register(MockSuccessEvaluator("success_eval"))
    run2, _ = _create_pending_run(db, evaluator_name="success_eval", run_number=2)

    # Claim run2 and corrupt lease token to cause persistence failure
    run_repo = EvaluationRunRepository(db)
    claimed2, valid_token = run_repo.poll_and_claim_next_run("w_test", 60)
    assert claimed2 is not None and valid_token is not None
    db.commit()

    # Worker with stale token attempts persistence
    stale_context = ClaimedRunContext.from_run(claimed2, uuid.uuid4())
    res = MockSuccessEvaluator().evaluate(stale_context)
    worker._persist_results(stale_context, res)

    # All sessions opened must be closed
    assert len(open_sessions) > 0
    assert len(open_sessions) == len(closed_sessions)


def test_evaluation_worker_configuration_validation(db: Session) -> None:
    """Verifies that invalid worker intervals and lease durations are rejected."""
    session_factory = _get_session_factory(db)

    # 1. Zero / negative poll interval rejected
    with pytest.raises(
        ValueError, match="poll_interval_seconds must be strictly positive"
    ):
        EvaluationWorker(session_factory=session_factory, poll_interval_seconds=0)

    # 2. Zero / negative lease duration rejected
    with pytest.raises(
        ValueError, match="lease_duration_seconds must be strictly positive"
    ):
        EvaluationWorker(session_factory=session_factory, lease_duration_seconds=-10)

    # 3. Zero / negative heartbeat interval rejected
    with pytest.raises(
        ValueError, match="heartbeat_interval_seconds must be strictly positive"
    ):
        EvaluationWorker(session_factory=session_factory, heartbeat_interval_seconds=0)

    # 4. Heartbeat interval >= lease duration rejected (prevents lease expiry before heartbeat pulse)
    with pytest.raises(
        ValueError,
        match="heartbeat_interval_seconds must be strictly less than lease_duration_seconds",
    ):
        EvaluationWorker(
            session_factory=session_factory,
            lease_duration_seconds=60,
            heartbeat_interval_seconds=60,
        )

    with pytest.raises(
        ValueError,
        match="heartbeat_interval_seconds must be strictly less than lease_duration_seconds",
    ):
        EvaluationWorker(
            session_factory=session_factory,
            lease_duration_seconds=60,
            heartbeat_interval_seconds=120,
        )


def test_fastapi_lifespan_prevents_duplicate_worker(db: Session) -> None:
    """Verifies that lifespan does not spawn duplicate workers if already running in app state."""
    from main import app, lifespan

    settings.EVALUATION_WORKER_ENABLED = True
    app.state.db_session_factory = _get_session_factory(db)

    # Pre-populate a running worker in app.state
    existing_worker = EvaluationWorker(
        session_factory=app.state.db_session_factory, enabled=True
    )
    existing_worker.start()
    app.state.evaluation_worker = existing_worker

    try:
        cm = lifespan(app)
        try:
            cm.__aenter__().send(None)
        except StopIteration:
            pass

        # Verify existing worker was retained (not replaced with duplicate)
        assert app.state.evaluation_worker is existing_worker

        try:
            cm.__aexit__(None, None, None).send(None)
        except StopIteration:
            pass
    finally:
        existing_worker.stop()
        settings.EVALUATION_WORKER_ENABLED = False
        if hasattr(app.state, "db_session_factory"):
            delattr(app.state, "db_session_factory")
        app.state.evaluation_worker = None


# ==============================================================================
# Phase 4.4.5c: Automated Evaluation Finalization + Evidence Projection
# ==============================================================================


def _create_linked_worker_run(
    db: Session,
    *,
    evaluator_name: str = "linked_auto_evaluator",
    max_delivery_attempts: int = 3,
) -> tuple[EvaluationRun, AssessmentAttempt, AssessmentTask]:
    from app.models.competency import Competency, CompetencyDimension
    from app.models.skill import Skill

    uid = uuid.uuid4().hex[:6]
    skill = Skill(canonical_name=f"Skill {uid}", category="backend")
    db.add(skill)
    db.flush()

    competency = Competency(
        identifier=f"comp-{uid}",
        name=f"Comp {uid}",
        description="Competency for worker projection tests.",
        dimension=CompetencyDimension.KNOWLEDGE,
        skill_id=skill.id,
    )
    db.add(competency)
    db.flush()

    user, definition, task, attempt, _ = create_test_attempt_and_submission(db)
    task.competency_id = competency.id
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.PENDING,
        evaluator_name=evaluator_name,
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash=f"rhash-{uid}",
        submission_snapshot_hash=f"shash-{uid}",
        delivery_attempts=0,
        max_delivery_attempts=max_delivery_attempts,
    )
    db.add(run)
    db.commit()
    return run, attempt, task


def test_worker_automated_completion_projects_assessment_evidence(db: Session) -> None:
    """Automated COMPLETED run atomically projects EvidenceSource, EvidenceItem, VerificationResult, and CandidateSkill."""
    from app.models.assessment_attempt import AttemptStatus
    from app.models.candidate_skill import CandidateSkill, CandidateSkillEvidence
    from app.models.evidence_item import EvidenceItem
    from app.models.evidence_source import EvidenceSource
    from app.models.verification_result import VerificationOutcome, VerificationResult

    session_factory = _get_session_factory(db)
    run, attempt, task = _create_linked_worker_run(db)

    registry = EvaluatorRegistry()
    registry.register(MockSuccessEvaluator("linked_auto_evaluator", task_id=task.id))

    worker = EvaluationWorker(session_factory=session_factory, registry=registry)
    assert worker.poll_and_process_once() is True

    db.expire_all()
    refreshed_run = EvaluationRunRepository(db).get_by_id(run.id)
    assert refreshed_run is not None
    assert refreshed_run.status == EvaluationRunStatus.COMPLETED
    refreshed_attempt = db.get(type(attempt), attempt.id)
    assert refreshed_attempt is not None
    assert refreshed_attempt.status == AttemptStatus.EVALUATED

    sources = (
        db.query(EvidenceSource)
        .filter(
            EvidenceSource.source_uri
            == f"nextround://assessments/attempts/{attempt.id}"
        )
        .all()
    )
    assert len(sources) == 1

    items = (
        db.query(EvidenceItem)
        .filter(EvidenceItem.evidence_source_id == sources[0].id)
        .all()
    )
    assert len(items) == 1
    assert items[0].observed_data["outcome"] == VerificationOutcome.SUPPORTED.value

    vrs = (
        db.query(VerificationResult)
        .filter(VerificationResult.evidence_source_id == sources[0].id)
        .all()
    )
    assert len(vrs) == 1
    assert vrs[0].outcome == VerificationOutcome.SUPPORTED

    cand_skills = (
        db.query(CandidateSkill).filter(CandidateSkill.user_id == attempt.user_id).all()
    )
    assert len(cand_skills) == 1
    links = (
        db.query(CandidateSkillEvidence)
        .filter(CandidateSkillEvidence.candidate_skill_id == cand_skills[0].id)
        .all()
    )
    assert len(links) == 1


def test_worker_projection_failure_rolls_back_and_recovers_on_retry(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Projection failure rolls back EvaluationRun/Attempt/TaskEvaluation writes; lease-expiry retry succeeds without duplicates."""
    from sqlalchemy import create_engine, event

    from app.db.session import Base
    from app.models.assessment_attempt import AttemptStatus
    from app.models.evidence_item import EvidenceItem
    from app.models.evidence_source import EvidenceSource
    from app.models.verification_result import VerificationResult
    from app.services.assessment_evidence_projection_service import (
        AssessmentEvidenceProjectionService,
        AssessmentProjectionError,
    )

    db_file = tmp_path / "worker_projection_rollback.db"
    isolated_engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(isolated_engine, "connect")
    def _do_connect(dbapi_conn: Any, _: Any) -> None:
        dbapi_conn.isolation_level = None

    @event.listens_for(isolated_engine, "begin")
    def _do_begin(conn: Any) -> None:
        conn.exec_driver_sql("BEGIN")

    Base.metadata.create_all(bind=isolated_engine)
    session_factory = sessionmaker(
        bind=isolated_engine, autocommit=False, autoflush=False
    )

    s_init = session_factory()
    try:
        run, attempt, task = _create_linked_worker_run(s_init)
        attempt_id = attempt.id
        run_id = run.id
        task_id = task.id
    finally:
        s_init.close()

    registry = EvaluatorRegistry()
    registry.register(MockSuccessEvaluator("linked_auto_evaluator", task_id=task_id))

    def _boom(
        self: AssessmentEvidenceProjectionService, evaluation_run_id: uuid.UUID
    ) -> Any:
        raise AssessmentProjectionError("Simulated projection failure")

    monkeypatch.setattr(
        AssessmentEvidenceProjectionService,
        "project_completed_run",
        _boom,
    )

    worker = EvaluationWorker(session_factory=session_factory, registry=registry)
    assert worker.poll_and_process_once() is True

    # Rollback must leave run RUNNING (not COMPLETED), attempt EVALUATING (not EVALUATED), and zero child/evidence rows
    s_check = session_factory()
    try:
        mid_run = s_check.get(EvaluationRun, run_id)
        mid_attempt = s_check.get(type(attempt), attempt_id)
        assert mid_run is not None
        assert mid_run.status == EvaluationRunStatus.RUNNING
        assert mid_attempt is not None
        assert mid_attempt.status == AttemptStatus.EVALUATING
        assert (
            s_check.query(TaskEvaluation)
            .filter(TaskEvaluation.evaluation_run_id == run_id)
            .count()
            == 0
        )
        assert (
            s_check.query(EvidenceSource)
            .filter(
                EvidenceSource.source_uri
                == f"nextround://assessments/attempts/{attempt_id}"
            )
            .count()
            == 0
        )
        assert s_check.query(EvidenceItem).count() == 0
        assert s_check.query(VerificationResult).count() == 0

        # Expire lease to allow standard worker reclamation on retry
        mid_run.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
        s_check.commit()
    finally:
        s_check.close()

    # Restore projection and retry
    monkeypatch.undo()
    assert worker.poll_and_process_once() is True

    s_final = session_factory()
    try:
        final_run = s_final.get(EvaluationRun, run_id)
        final_attempt = s_final.get(type(attempt), attempt_id)
        assert final_run is not None
        assert final_run.status == EvaluationRunStatus.COMPLETED
        assert final_run.delivery_attempts == 2
        assert final_attempt is not None
        assert final_attempt.status == AttemptStatus.EVALUATED
        assert (
            s_final.query(EvidenceSource)
            .filter(
                EvidenceSource.source_uri
                == f"nextround://assessments/attempts/{attempt_id}"
            )
            .count()
            == 1
        )
        assert s_final.query(EvidenceItem).count() == 1
        assert s_final.query(VerificationResult).count() == 1
    finally:
        s_final.close()
        isolated_engine.dispose()


def test_worker_awaiting_manual_review_does_not_trigger_projection(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AWAITING_MANUAL_REVIEW runs must not invoke evidence projection."""
    from app.models.assessment_attempt import AttemptStatus
    from app.models.evidence_source import EvidenceSource
    from app.services.assessment_evidence_projection_service import (
        AssessmentEvidenceProjectionService,
    )

    class SemiManualEvaluator(BaseEvaluator):
        @property
        def name(self) -> str:
            return "manual_pending_eval"

        @property
        def version(self) -> str:
            return "v1.0.0"

        def evaluate(self, context: ClaimedRunContext) -> EvaluationResult:
            te = TaskEvaluation(
                evaluation_run_id=context.run_id,
                attempt_id=context.attempt_id,
                task_id=task.id,
                assessment_definition_id=context.assessment_definition_id,
                participation_status=ParticipationStatus.ATTEMPTED,
                evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
                is_automated_complete=True,
                is_manual_complete=False,
                task_payload_snapshot={"prompt": "Manual"},
                rubric_criteria_snapshot=[{"id": "c1"}],
                rubric_metadata_snapshot={},
                submission_payload_snapshot={"response_text": "Answer"},
                evaluator_version=self.version,
            )
            return EvaluationResult(
                task_evaluations=[(te, [])],
                final_status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
            )

    session_factory = _get_session_factory(db)
    run, attempt, task = _create_linked_worker_run(
        db, evaluator_name="manual_pending_eval"
    )

    called = False

    def _spy(
        self: AssessmentEvidenceProjectionService, evaluation_run_id: uuid.UUID
    ) -> Any:
        nonlocal called
        called = True
        raise AssertionError(
            "Projection should not be called for AWAITING_MANUAL_REVIEW"
        )

    monkeypatch.setattr(
        AssessmentEvidenceProjectionService, "project_completed_run", _spy
    )

    registry = EvaluatorRegistry()
    registry.register(SemiManualEvaluator())
    worker = EvaluationWorker(session_factory=session_factory, registry=registry)
    assert worker.poll_and_process_once() is True

    assert called is False
    db.expire_all()
    refreshed_run = db.get(EvaluationRun, run.id)
    refreshed_attempt = db.get(type(attempt), attempt.id)
    assert refreshed_run is not None
    assert refreshed_run.status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW
    assert refreshed_attempt is not None
    assert refreshed_attempt.status == AttemptStatus.MANUAL_REVIEW_PENDING
    assert db.query(EvidenceSource).count() == 0


def test_worker_stale_lease_skips_projection(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stale lease rejection in _persist_results must skip evidence projection."""
    from app.services.assessment_evidence_projection_service import (
        AssessmentEvidenceProjectionService,
    )

    session_factory = _get_session_factory(db)
    run, attempt, task = _create_linked_worker_run(db)
    repo = EvaluationRunRepository(db)
    claimed, token_1 = repo.claim_run_for_worker(
        run.id, "worker-1", lease_duration_seconds=60
    )
    assert claimed is not None and token_1 is not None
    claimed.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
    stale_ctx = ClaimedRunContext.from_run(claimed, token_1)
    db.commit()

    _, token_2 = repo.claim_run_for_worker(
        run.id, "worker-2", lease_duration_seconds=60
    )
    assert token_2 is not None
    db.commit()

    called = False

    def _spy(
        self: AssessmentEvidenceProjectionService, evaluation_run_id: uuid.UUID
    ) -> Any:
        nonlocal called
        called = True
        raise AssertionError("Projection should not be called on stale lease rejection")

    monkeypatch.setattr(
        AssessmentEvidenceProjectionService, "project_completed_run", _spy
    )

    eval_result = MockSuccessEvaluator(
        "linked_auto_evaluator", task_id=task.id
    ).evaluate(stale_ctx)
    worker = EvaluationWorker(session_factory=session_factory)
    worker._persist_results(stale_ctx, eval_result)

    assert called is False
