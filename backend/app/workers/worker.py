import os
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime

from loguru import logger
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.evaluation import EvaluationRunStatus
from app.repositories.evaluation import EvaluationRunRepository
from app.workers.evaluator import (
    ClaimedRunContext,
    EvaluationResult,
    EvaluatorFatalError,
    EvaluatorRegistry,
    EvaluatorRetryableError,
    default_evaluator_registry,
)
from app.workers.heartbeat import HeartbeatRunner


def generate_worker_id(prefix: str = "eval-worker") -> str:
    """Generates a globally unique worker identifier per process."""
    pid = os.getpid()
    unique_suffix = uuid.uuid4().hex[:8]
    return f"{prefix}-{pid}-{unique_suffix}"


class EvaluationWorker:
    """
    Dedicated background evaluation worker.
    Polls, claims, executes, heartbeats, and persists evaluation runs under strict lease fencing.

    Architecture & Lifecycle Invariants:
    1. Dedicated Worker Thread: Runs a single execution loop with configurable polling interval.
    2. Unique Identity: Unique worker ID per process.
    3. Polling and Claiming: Polls and claims runs using poll_and_claim_next_run() in short-lived sessions.
    4. Evaluator Execution Outside Transactions: Evaluator logic executes without holding any database lock or transaction.
    5. Concurrent Independent Heartbeat: Heartbeat pulses in isolated sessions every heartbeat_interval_seconds,
       preserving lease_token and updating lease_expires_at.
    6. Heartbeat Synchronization: Heartbeat thread is always cleanly stopped and joined before persistence.
       Persistence is aborted if heartbeat thread remains alive or experienced an unrecovered failure.
    7. Graceful In-Flight Shutdown: Stop signal halts accepting new jobs immediately, but continues
       heartbeats and execution for in-flight job until it finishes or loses its lease.
    8. Bounded Shutdown: Accurately reports whether the daemon worker terminated within bounded timeout.
    9. Explicit Evaluator Resolution: Missing evaluators fail explicitly; never produce placeholder results.
    10. Fenced Retry/Failure: Evaluator errors transition runs via fenced retry_run() or fail_run().
    11. Stale Worker Rejection: Persists results only if lease fence is maintained; stale writes are discarded.
    """

    def __init__(
        self,
        session_factory: Callable[[], Session],
        worker_id: str | None = None,
        registry: EvaluatorRegistry | None = None,
        poll_interval_seconds: float | None = None,
        lease_duration_seconds: int | None = None,
        heartbeat_interval_seconds: float | None = None,
        shutdown_timeout_seconds: float | None = None,
        backoff_base_seconds: int | None = None,
        reap_interval_seconds: float | None = None,
        enabled: bool | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.worker_id = worker_id or generate_worker_id()
        self.registry = registry or default_evaluator_registry

        self.poll_interval_seconds = (
            poll_interval_seconds
            if poll_interval_seconds is not None
            else settings.EVALUATION_WORKER_POLL_INTERVAL_SECONDS
        )
        self.lease_duration_seconds = (
            lease_duration_seconds
            if lease_duration_seconds is not None
            else settings.EVALUATION_WORKER_LEASE_DURATION_SECONDS
        )
        self.heartbeat_interval_seconds = (
            heartbeat_interval_seconds
            if heartbeat_interval_seconds is not None
            else settings.EVALUATION_WORKER_HEARTBEAT_INTERVAL_SECONDS
        )
        self.shutdown_timeout_seconds = (
            shutdown_timeout_seconds
            if shutdown_timeout_seconds is not None
            else settings.EVALUATION_WORKER_SHUTDOWN_TIMEOUT_SECONDS
        )
        self.backoff_base_seconds = (
            backoff_base_seconds
            if backoff_base_seconds is not None
            else settings.EVALUATION_WORKER_BACKOFF_BASE_SECONDS
        )
        self.reap_interval_seconds = (
            reap_interval_seconds
            if reap_interval_seconds is not None
            else settings.EVALUATION_WORKER_REAP_INTERVAL_SECONDS
        )
        self.enabled = (
            enabled if enabled is not None else settings.EVALUATION_WORKER_ENABLED
        )

        # Validate configuration intervals and lease durations
        if self.poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be strictly positive.")
        if self.lease_duration_seconds <= 0:
            raise ValueError("lease_duration_seconds must be strictly positive.")
        if self.heartbeat_interval_seconds <= 0:
            raise ValueError("heartbeat_interval_seconds must be strictly positive.")
        if self.heartbeat_interval_seconds >= self.lease_duration_seconds:
            raise ValueError(
                "heartbeat_interval_seconds must be strictly less than lease_duration_seconds."
            )
        if self.shutdown_timeout_seconds <= 0:
            raise ValueError("shutdown_timeout_seconds must be strictly positive.")
        if self.backoff_base_seconds <= 0:
            raise ValueError("backoff_base_seconds must be strictly positive.")
        if self.reap_interval_seconds <= 0:
            raise ValueError("reap_interval_seconds must be strictly positive.")

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._current_context: ClaimedRunContext | None = None
        self._current_heartbeat: HeartbeatRunner | None = None
        self._state_lock = threading.Lock()

    @property
    def is_running(self) -> bool:
        """Returns True if the background worker thread is active."""
        return self._thread is not None and self._thread.is_alive()

    @property
    def current_in_flight_run_id(self) -> uuid.UUID | None:
        """Returns the ID of the run currently being evaluated, if any."""
        with self._state_lock:
            return self._current_context.run_id if self._current_context else None

    def start(self) -> None:
        """Starts the dedicated worker thread if enabled."""
        if not self.enabled:
            logger.info(
                f"Evaluation worker '{self.worker_id}' is disabled by configuration; not starting."
            )
            return

        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                logger.warning(f"Worker '{self.worker_id}' is already running.")
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name=f"worker-{self.worker_id}",
                daemon=True,
            )
            self._thread.start()
            logger.info(f"Evaluation worker '{self.worker_id}' started.")

    def stop(self, timeout: float | None = None) -> bool:
        """
        Signals the worker to stop accepting new jobs immediately.
        Allows in-flight jobs to complete (with active heartbeats).
        Waits up to timeout seconds for thread to terminate.
        Returns True if terminated within timeout, False otherwise.
        """
        self._stop_event.set()
        with self._state_lock:
            thread = self._thread

        if thread is None:
            return True

        wait_timeout = timeout if timeout is not None else self.shutdown_timeout_seconds
        thread.join(timeout=wait_timeout)
        terminated = not thread.is_alive()
        if not terminated:
            logger.warning(
                f"Evaluation worker '{self.worker_id}' did not terminate within {wait_timeout}s bounded wait."
            )
        else:
            logger.info(f"Evaluation worker '{self.worker_id}' stopped gracefully.")
        return terminated

    def poll_and_process_once(self) -> bool:
        """
        Polls for the next eligible run and processes it.
        Returns True if a run was claimed and processed, False if queue was empty.
        """
        # Do not accept new jobs if stop has been signaled
        if self._stop_event.is_set():
            return False

        # Step 1: Poll and Claim next run in an isolated session
        context = self._poll_and_claim()
        if not context:
            return False

        with self._state_lock:
            self._current_context = context

        try:
            # Step 2: Process the claimed run
            self._process_run(context)
            return True
        finally:
            with self._state_lock:
                self._current_context = None

    def _poll_and_claim(self) -> ClaimedRunContext | None:
        """Polls and claims the next run in a short-lived session."""
        session = self.session_factory()
        try:
            repo = EvaluationRunRepository(session)
            run, lease_token = repo.poll_and_claim_next_run(
                worker_id=self.worker_id,
                lease_duration_seconds=self.lease_duration_seconds,
            )
            if run is None or lease_token is None:
                return None

            context = ClaimedRunContext.from_run(run, lease_token)
            # Transition parent AssessmentAttempt status from SUBMITTED to EVALUATING
            now = datetime.now(UTC)
            session.execute(
                update(AssessmentAttempt)
                .where(
                    AssessmentAttempt.id == run.attempt_id,
                    AssessmentAttempt.status == AttemptStatus.SUBMITTED,
                )
                .values(status=AttemptStatus.EVALUATING, updated_at=now)
            )
            session.commit()
            return context
        except Exception as exc:
            session.rollback()
            logger.error(
                f"Error during poll_and_claim for worker '{self.worker_id}': {exc}"
            )
            return None
        finally:
            session.close()

    def _process_run(self, context: ClaimedRunContext) -> None:
        """
        Executes evaluator outside DB transaction with heartbeat renewal,
        persisting results via fenced repository methods.
        """
        # 1. Resolve Evaluator
        evaluator = self.registry.get(context.evaluator_name)
        if evaluator is None:
            error_msg = f"Missing evaluator implementation: '{context.evaluator_name}'"
            logger.error(
                f"Run '{context.run_id}' failed: {error_msg}. Failing explicitly."
            )
            self._fail_run(context, error_msg)
            return

        # Propagate worker session factory to evaluator if supported
        if hasattr(evaluator, "session_factory"):
            evaluator.session_factory = self.session_factory

        # 2. Start Heartbeat Runner in independent sessions
        heartbeat = HeartbeatRunner(
            session_factory=self.session_factory,
            run_id=context.run_id,
            lease_token=context.lease_token,
            lease_duration_seconds=self.lease_duration_seconds,
            heartbeat_interval_seconds=self.heartbeat_interval_seconds,
        )
        with self._state_lock:
            self._current_heartbeat = heartbeat
        heartbeat.start()

        eval_result: EvaluationResult | None = None
        eval_error: Exception | None = None

        # 3. Execute Evaluator (OUTSIDE database transactions)
        try:
            eval_result = evaluator.evaluate(context)
        except Exception as exc:
            eval_error = exc
        finally:
            # Synchronously stop and join the heartbeat thread before proceeding
            heartbeat_stopped = heartbeat.stop(timeout=self.shutdown_timeout_seconds)
            with self._state_lock:
                self._current_heartbeat = None

        # Guard: Heartbeat must be fully terminated before any persistence can start
        if not heartbeat_stopped:
            logger.error(
                f"Heartbeat thread for run '{context.run_id}' failed to terminate within "
                f"{self.shutdown_timeout_seconds}s bounded wait. Aborting persistence to prevent concurrent database mutation."
            )
            return

        # Handle Evaluator Errors (if any) after heartbeat synchronization
        if eval_error is not None:
            if isinstance(eval_error, EvaluatorFatalError):
                logger.warning(
                    f"Evaluator '{context.evaluator_name}' raised fatal error for run '{context.run_id}': {eval_error}"
                )
                self._fail_run(context, str(eval_error))
            elif isinstance(eval_error, EvaluatorRetryableError):
                logger.warning(
                    f"Evaluator '{context.evaluator_name}' raised retryable error for run '{context.run_id}': {eval_error}"
                )
                self._retry_run(
                    context, str(eval_error), backoff_seconds=eval_error.backoff_seconds
                )
            else:
                logger.error(
                    f"Unhandled exception in evaluator '{context.evaluator_name}' for run '{context.run_id}': {eval_error}"
                )
                self._retry_run(context, f"Unhandled evaluator exception: {eval_error}")
            return

        # 4. Check Lease Fencing & Heartbeat Health Prior to Persistence
        if heartbeat.lease_lost:
            logger.warning(
                f"Worker '{self.worker_id}' lost lease for run '{context.run_id}'. Aborting persistence."
            )
            return

        if heartbeat.has_unrecovered_failure or not heartbeat.is_lease_healthy:
            error_msg = (
                f"Heartbeat renewal encountered unrecovered failure: {heartbeat.last_error}. "
                "Refusing to persist results under unverified lease."
            )
            logger.warning(
                f"Worker '{self.worker_id}' for run '{context.run_id}': {error_msg}. "
                "Triggering fenced retry transition."
            )
            self._retry_run(context, error_msg)
            return

        # 5. Persist Results Atomically under Fence
        if eval_result is not None:
            self._persist_results(context, eval_result)

    @staticmethod
    def _is_deterministic_integrity_error(exc: IntegrityError) -> bool:
        """
        Inspects an IntegrityError to distinguish deterministic schema/invariant
        violations (NOT NULL, FK, CHECK, duplicate task/criterion within a single run)
        from potentially recoverable serialization/race integrity failures.
        """
        pgcode = getattr(exc.orig, "pgcode", None)
        if pgcode in ("23502", "23503", "23514"):
            return True
        msg = str(exc).lower()
        return any(
            token in msg
            for token in (
                "not null constraint failed",
                "foreign key constraint failed",
                "check constraint failed",
                "uq_task_evaluations_run_task",
                "uq_criterion_evaluations_task_criterion",
            )
        )

    def _persist_results(
        self, context: ClaimedRunContext, eval_result: EvaluationResult
    ) -> None:
        """Atomically persists evaluation results and evidence projection in a short-lived session."""
        from app.services.assessment_evidence_projection_service import (
            AssessmentEvidenceProjectionService,
            AssessmentProjectionError,
        )

        session = self.session_factory()
        persist_exc: Exception | None = None
        try:
            repo = EvaluationRunRepository(session)
            success = repo.persist_evaluation_results(
                run_id=context.run_id,
                lease_token=context.lease_token,
                task_evaluations=eval_result.task_evaluations,
                final_status=eval_result.final_status,
            )
            if not success:
                logger.warning(
                    f"Stale worker write rejected: run '{context.run_id}' lease token expired or was reclaimed."
                )
                return

            if eval_result.final_status == EvaluationRunStatus.COMPLETED:
                AssessmentEvidenceProjectionService(session).project_completed_run(
                    context.run_id
                )
            session.commit()
            logger.info(
                f"Successfully evaluated and persisted results for run '{context.run_id}'."
            )
            return
        except Exception as exc:
            persist_exc = exc
            try:
                session.rollback()
            except Exception as rb_exc:
                logger.error(
                    f"Rollback failed during persistence recovery for run '{context.run_id}': {rb_exc}"
                )
        finally:
            session.close()

        if persist_exc is None:
            return

        if isinstance(persist_exc, AssessmentProjectionError):
            logger.error(
                f"Deterministic projection failure for run '{context.run_id}': {persist_exc}"
            )
            self._fail_run(context, f"Assessment projection failed: {persist_exc}")
        elif isinstance(persist_exc, IntegrityError):
            if self._is_deterministic_integrity_error(persist_exc):
                logger.error(
                    f"Deterministic integrity error persisting run '{context.run_id}': {persist_exc}"
                )
                self._fail_run(context, f"Deterministic integrity error: {persist_exc}")
            else:
                logger.warning(
                    f"Recoverable integrity error persisting run '{context.run_id}': {persist_exc}"
                )
                self._retry_run(
                    context, f"Integrity error during persistence: {persist_exc}"
                )
        elif isinstance(persist_exc, (OperationalError, TimeoutError, ConnectionError)):
            logger.warning(
                f"Transient persistence/projection error for run '{context.run_id}': {persist_exc}"
            )
            self._retry_run(context, f"Transient persistence error: {persist_exc}")
        else:
            logger.exception(
                f"Unexpected error persisting evaluation results for run '{context.run_id}': {persist_exc}"
            )
            self._retry_run(context, f"Unexpected persistence error: {persist_exc}")

    def _fail_run(self, context: ClaimedRunContext, error_message: str) -> None:
        """Marks run as FAILED under lease fence in a short-lived session."""
        session = self.session_factory()
        try:
            repo = EvaluationRunRepository(session)
            repo.fail_run(
                run_id=context.run_id,
                lease_token=context.lease_token,
                error_message=error_message,
            )
            session.commit()
        except Exception as exc:
            session.rollback()
            logger.error(f"Error failing run '{context.run_id}': {exc}")
        finally:
            session.close()

    def _retry_run(
        self,
        context: ClaimedRunContext,
        error_message: str,
        backoff_seconds: int | None = None,
    ) -> None:
        """Resets run to PENDING with backoff (or FAILED if exhausted) in a short-lived session."""
        if backoff_seconds is None:
            backoff_seconds = self.backoff_base_seconds * (2**context.delivery_attempts)

        session = self.session_factory()
        try:
            repo = EvaluationRunRepository(session)
            repo.retry_run(
                run_id=context.run_id,
                lease_token=context.lease_token,
                backoff_seconds=backoff_seconds,
                error_message=error_message,
            )
            session.commit()
        except Exception as exc:
            session.rollback()
            logger.error(f"Error retrying run '{context.run_id}': {exc}")
        finally:
            session.close()

    def reap_stale_runs_once(self) -> int:
        """Reaps stale exhausted evaluation runs in an isolated short-lived session."""
        session = self.session_factory()
        try:
            repo = EvaluationRunRepository(session)
            reaped_count = repo.reap_stale_exhausted_runs()
            session.commit()
            if reaped_count > 0:
                logger.warning(
                    f"Worker '{self.worker_id}' reaped {reaped_count} stale exhausted run(s)."
                )
            return reaped_count
        except Exception as exc:
            session.rollback()
            logger.error(
                f"Error reaping stale exhausted runs in worker '{self.worker_id}': {exc}"
            )
            return 0
        finally:
            session.close()

    def _run_loop(self) -> None:
        """Dedicated worker thread loop."""
        logger.info(f"Worker loop started for '{self.worker_id}'.")
        last_reap_at = time.monotonic()
        if not self._stop_event.is_set():
            self.reap_stale_runs_once()
            last_reap_at = time.monotonic()

        while not self._stop_event.is_set():
            try:
                now_mono = time.monotonic()
                if now_mono - last_reap_at >= self.reap_interval_seconds:
                    self.reap_stale_runs_once()
                    last_reap_at = time.monotonic()

                claimed = self.poll_and_process_once()
                if not claimed and not self._stop_event.is_set():
                    self._stop_event.wait(timeout=self.poll_interval_seconds)
            except Exception as exc:
                logger.error(
                    f"Unexpected error in worker loop '{self.worker_id}': {exc}"
                )
                if not self._stop_event.is_set():
                    self._stop_event.wait(timeout=self.poll_interval_seconds)
        logger.info(f"Worker loop exited for '{self.worker_id}'.")
