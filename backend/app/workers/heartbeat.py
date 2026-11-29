import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from loguru import logger
from sqlalchemy.orm import Session

from app.repositories.evaluation import EvaluationRunRepository


class HeartbeatRunner:
    """
    Manages periodic heartbeat lease renewals in independent database sessions
    while evaluation is in progress.

    Invariants:
    1. Independent Sessions: Each renewal executes in a fresh, isolated session and transaction.
    2. Lease Token Preservation: renew_lease() extends lease_expires_at without rotating lease_token.
    3. Safe Failure Communication: Distinguishes confirmed lease loss from temporary database errors.
       Captures all session, execute, commit, and close exceptions.
    4. Guard Against Unverified Leases: Tracks unrecovered errors so the worker never persists
       under an unverified lease.
    5. Synchronization: Prevents heartbeat renewals from racing with shutdown or persistence.
    6. Bounded Shutdown: Can be stopped cleanly with bounded wait.
    """

    def __init__(
        self,
        session_factory: Callable[[], Session],
        run_id: uuid.UUID,
        lease_token: uuid.UUID,
        lease_duration_seconds: int = 300,
        heartbeat_interval_seconds: float = 60.0,
    ) -> None:
        self.session_factory = session_factory
        self.run_id = run_id
        self.lease_token = lease_token
        self.lease_duration_seconds = lease_duration_seconds
        self.heartbeat_interval_seconds = heartbeat_interval_seconds

        self._stop_event = threading.Event()
        self._lease_lost_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._pulse_lock = threading.Lock()

        self.renewal_count: int = 0
        self.db_failure_count: int = 0
        self.last_renewal_success: bool = True
        self.last_error: str | None = None
        self.last_successful_pulse: datetime = datetime.now(UTC)

    @property
    def lease_lost(self) -> bool:
        """Returns True if the database confirmed the lease fence was lost or reclaimed."""
        return self._lease_lost_event.is_set()

    @property
    def has_unrecovered_failure(self) -> bool:
        """
        Returns True if a database or connection error occurred that has not been
        subsequently recovered by a successful renewal.
        """
        return self.last_error is not None

    @property
    def is_lease_healthy(self) -> bool:
        """
        Returns True only if:
        1. Confirmed lease loss has NOT occurred.
        2. No unrecovered database failure is pending.
        3. The elapsed time since last successful pulse is within the lease duration window.
        """
        if self.lease_lost or self.has_unrecovered_failure:
            return False
        now = datetime.now(UTC)
        expiration_cutoff = self.last_successful_pulse + timedelta(
            seconds=self.lease_duration_seconds
        )
        return now < expiration_cutoff

    @property
    def is_alive(self) -> bool:
        """Returns True if the background heartbeat thread is currently running."""
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Starts the background heartbeat renewal thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name=f"heartbeat-{self.run_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> bool:
        """
        Signals the heartbeat loop to stop and waits for the thread to exit.
        Guarantees that once stopped, no subsequent heartbeat DB operation can execute.
        Returns True if thread terminated within timeout, False otherwise.
        """
        self._stop_event.set()
        if self._thread is None:
            return True
        self._thread.join(timeout=timeout)
        terminated = not self._thread.is_alive()
        if not terminated:
            logger.warning(
                f"Heartbeat thread for run '{self.run_id}' did not terminate within {timeout}s."
            )
        return terminated

    def pulse_once(self) -> bool:
        """
        Executes a single heartbeat renewal in an independent database session.
        Preserves lease_token and extends lease_expires_at.
        Safely catches and communicates any session opening, query, commit, or close failure.
        Returns True if renewal succeeded, False if lease was lost or DB error occurred.
        """
        if self._stop_event.is_set():
            return False

        with self._pulse_lock:
            if self._stop_event.is_set():
                return False

            session: Session | None = None
            try:
                session = self.session_factory()
                repo = EvaluationRunRepository(session)
                success = repo.renew_lease(
                    run_id=self.run_id,
                    lease_token=self.lease_token,
                    lease_duration_seconds=self.lease_duration_seconds,
                )
                session.commit()
                self.last_renewal_success = success
                if success:
                    self.renewal_count += 1
                    self.last_successful_pulse = datetime.now(UTC)
                    self.last_error = (
                        None  # Recovered from any previous transient failure
                    )
                else:
                    self._lease_lost_event.set()
                    logger.warning(
                        f"Heartbeat renewal confirmed lease loss for run '{self.run_id}'."
                    )
                return success
            except Exception as exc:
                if session is not None:
                    try:
                        session.rollback()
                    except Exception as rb_exc:
                        logger.error(
                            f"Rollback failed during heartbeat exception handling for run '{self.run_id}': {rb_exc}"
                        )
                self.last_renewal_success = False
                self.last_error = str(exc)
                self.db_failure_count += 1
                logger.error(
                    f"Exception during heartbeat renewal for run '{self.run_id}': {exc}"
                )
                return False
            finally:
                if session is not None:
                    try:
                        session.close()
                    except Exception as close_exc:
                        logger.error(
                            f"Session close failed during heartbeat cleanup for run '{self.run_id}': {close_exc}"
                        )

    def _run_loop(self) -> None:
        """Background thread loop pulsing heartbeat at heartbeat_interval_seconds."""
        while not self._stop_event.is_set():
            stopped = self._stop_event.wait(timeout=self.heartbeat_interval_seconds)
            if stopped or self._stop_event.is_set():
                break

            try:
                success = self.pulse_once()
                if not success and self.lease_lost:
                    # Once lease is confirmed lost, stop pulsing
                    break
            except Exception as loop_exc:
                self.last_error = str(loop_exc)
                logger.error(f"Unexpected heartbeat loop error: {loop_exc}")
