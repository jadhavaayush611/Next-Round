import signal
import threading
from unittest.mock import MagicMock

import pytest

from app.workers import __main__ as worker_cli


def test_standalone_worker_starts_and_shuts_down_gracefully() -> None:
    stop_event = threading.Event()
    fake_worker = MagicMock()
    fake_worker.worker_id = "standalone-test-1"
    fake_worker.start.side_effect = lambda: stop_event.set()
    fake_worker.stop.return_value = True

    exit_code = worker_cli.run_worker(fake_worker, stop_event=stop_event)

    assert exit_code == 0
    fake_worker.start.assert_called_once()
    fake_worker.stop.assert_called_once()


def test_standalone_worker_handles_sigint_and_sigterm() -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        fake_worker = MagicMock()
        fake_worker.worker_id = f"sig-worker-{sig}"
        fake_worker.stop.return_value = True

        def _trigger_signal(_sig: int = sig) -> None:
            handler = signal.getsignal(_sig)
            assert callable(handler)
            handler(_sig, None)

        fake_worker.start.side_effect = _trigger_signal

        exit_code = worker_cli.run_worker(fake_worker)
        assert exit_code == 0
        fake_worker.stop.assert_called_once()


def test_standalone_worker_returns_nonzero_on_shutdown_timeout() -> None:
    stop_event = threading.Event()
    fake_worker = MagicMock()
    fake_worker.worker_id = "timeout-worker"
    fake_worker.start.side_effect = lambda: stop_event.set()
    fake_worker.stop.return_value = False

    exit_code = worker_cli.run_worker(fake_worker, stop_event=stop_event)

    assert exit_code == 1
    fake_worker.stop.assert_called_once()


def test_standalone_worker_preserves_startup_failure_even_if_stop_errors() -> None:
    stop_event = threading.Event()
    fake_worker = MagicMock()
    fake_worker.worker_id = "failing-worker"
    fake_worker.start.side_effect = RuntimeError("worker startup boom")
    fake_worker.stop.side_effect = RuntimeError("secondary stop failure")

    with pytest.raises(RuntimeError, match="worker startup boom"):
        worker_cli.run_worker(fake_worker, stop_event=stop_event)

    fake_worker.stop.assert_called_once()
