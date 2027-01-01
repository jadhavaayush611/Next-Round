import signal
import sys
import threading
from types import FrameType

from loguru import logger

from app.config.settings import settings
from app.core.logging import setup_logging
from app.db.session import SessionLocal
from app.workers.worker import EvaluationWorker


def run_worker(
    worker: EvaluationWorker | None = None,
    *,
    stop_event: threading.Event | None = None,
) -> int:
    """
    Run the standalone EvaluationWorker until SIGINT/SIGTERM (or stop_event),
    performing a bounded graceful shutdown. Returns 0 on clean exit, 1 on timeout.
    """
    setup_logging()
    shutdown_signal = stop_event or threading.Event()
    managed_worker = worker or EvaluationWorker(
        session_factory=SessionLocal,
        enabled=True,
    )

    def _handle_signal(signum: int, _frame: FrameType | None) -> None:
        logger.info(f"Received signal {signum}; initiating worker shutdown.")
        shutdown_signal.set()

    is_main_thread = threading.current_thread() is threading.main_thread()
    previous_handlers: dict[signal.Signals, object] = {}
    if is_main_thread:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_signal)

    startup_or_runtime_error: BaseException | None = None
    stopped_cleanly = False
    try:
        logger.info(
            f"Starting standalone evaluation worker '{managed_worker.worker_id}'..."
        )
        managed_worker.start()
        try:
            while not shutdown_signal.is_set():
                shutdown_signal.wait(timeout=0.5)
        except KeyboardInterrupt:
            logger.info("KeyboardInterrupt received; initiating worker shutdown.")
            shutdown_signal.set()
    except BaseException as exc:
        startup_or_runtime_error = exc
        logger.exception(f"Standalone evaluation worker failed: {exc}")
        raise
    finally:
        if is_main_thread:
            for sig, prev in previous_handlers.items():
                signal.signal(sig, prev)  # type: ignore[arg-type]

        try:
            stopped_cleanly = managed_worker.stop(
                timeout=settings.EVALUATION_WORKER_SHUTDOWN_TIMEOUT_SECONDS
            )
        except BaseException as stop_exc:
            logger.exception(
                f"Error while stopping standalone evaluation worker: {stop_exc}"
            )
            if startup_or_runtime_error is None:
                raise
        else:
            if not stopped_cleanly:
                logger.error(
                    f"Standalone evaluation worker '{managed_worker.worker_id}' "
                    f"did not stop within {settings.EVALUATION_WORKER_SHUTDOWN_TIMEOUT_SECONDS}s."
                )

    return 0 if stopped_cleanly else 1


if __name__ == "__main__":
    sys.exit(run_worker())
