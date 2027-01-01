from collections.abc import Generator
from unittest.mock import MagicMock

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

import main as app_main
from app.config.settings import settings
from app.db.session import get_db


def test_healthcheck(client: TestClient) -> None:
    """Test health check route returns operational status code and message."""
    response = client.get("/")
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["status"] == "ok"


def test_liveness_endpoint(client: TestClient) -> None:
    response = client.get("/health/live")
    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"status": "ok"}


def test_readiness_with_db_ok_and_worker_disabled(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "EVALUATION_WORKER_ENABLED", False)
    response = client.get("/health/ready")
    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "status": "ok",
        "database": "ok",
        "worker": "external_or_disabled",
    }


def test_readiness_with_db_unavailable_returns_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "EVALUATION_WORKER_ENABLED", False)
    broken_db = MagicMock()
    broken_db.execute.side_effect = OperationalError("SELECT 1", {}, Exception("down"))

    def _override_broken_db() -> Generator[MagicMock, None, None]:
        yield broken_db

    app_main.app.dependency_overrides[get_db] = _override_broken_db
    try:
        with TestClient(app_main.app) as c:
            response = c.get("/health/ready")
    finally:
        app_main.app.dependency_overrides.clear()

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json() == {
        "status": "unready",
        "database": "unavailable",
        "worker": "external_or_disabled",
    }


def test_readiness_with_embedded_worker_running_and_stopped(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "EVALUATION_WORKER_ENABLED", True)

    running_worker = MagicMock()
    running_worker.is_running = True
    app_main.app.state.evaluation_worker = running_worker
    try:
        ok_resp = client.get("/health/ready")
        assert ok_resp.status_code == status.HTTP_200_OK
        assert ok_resp.json() == {
            "status": "ok",
            "database": "ok",
            "worker": "running",
        }

        running_worker.is_running = False
        stopped_resp = client.get("/health/ready")
        assert stopped_resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert stopped_resp.json() == {
            "status": "unready",
            "database": "ok",
            "worker": "stopped",
        }
    finally:
        app_main.app.state.evaluation_worker = None


def test_lifespan_logs_warning_for_embedded_worker_in_production_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_worker = MagicMock()
    fake_worker.worker_id = "test-worker-1"
    fake_worker.is_running = True
    fake_worker.stop.return_value = True

    warnings: list[str] = []
    monkeypatch.setattr(settings, "EVALUATION_WORKER_ENABLED", True)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(app_main, "EvaluationWorker", lambda **_kwargs: fake_worker)
    monkeypatch.setattr(app_main.logger, "warning", lambda msg: warnings.append(msg))

    app_main.app.state.evaluation_worker = None
    with TestClient(app_main.app):
        assert app_main.app.state.evaluation_worker is fake_worker
        fake_worker.start.assert_called_once()

    fake_worker.stop.assert_called_once()
    assert app_main.app.state.evaluation_worker is None
    assert any("standalone worker process" in w for w in warnings)
