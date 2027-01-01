import sys
from collections.abc import Generator
from pathlib import Path

# Add backend directory to sys.path before loading app modules
backend_path = str(Path(__file__).resolve().parent.parent)
if backend_path not in sys.path:
    sys.path.insert(0, backend_path)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.core.rate_limit import auth_rate_limiter  # noqa: E402
from app.db.session import Base, get_db  # noqa: E402
from main import app  # noqa: E402

# Using an in-memory SQLite database for fast, isolated unit testing
SQLALCHEMY_DATABASE_URL = "sqlite://"

engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(scope="session", autouse=True)
def create_test_db() -> Generator[None, None, None]:
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture(scope="function", autouse=True)
def reset_auth_rate_limiter() -> Generator[None, None, None]:
    auth_rate_limiter.reset()
    yield
    auth_rate_limiter.reset()


@pytest.fixture(scope="function")
def db() -> Generator[Session, None, None]:
    """Provides a transactional database session per test function."""
    connection = engine.connect()
    transaction = connection.begin()
    session = TestingSessionLocal(bind=connection)

    yield session

    session.close()
    transaction.rollback()
    connection.close()


@pytest.fixture(scope="function")
def client(db: Session) -> Generator[TestClient, None, None]:
    """Provides a TestClient with overridden get_db dependency injection."""

    def override_get_db() -> Generator[Session, None, None]:
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture(scope="function")
def postgres_url() -> str:
    """Provides validated PostgreSQL URL, skipping only if socket is unreachable."""
    from tests.postgres_harness import (
        get_postgres_test_url,
        is_postgres_socket_reachable,
    )

    url = get_postgres_test_url()
    reachable, reason = is_postgres_socket_reachable(url)
    if not reachable:
        pytest.skip(reason or "PostgreSQL server is network-unreachable.")
    return url


@pytest.fixture(scope="function")
def postgres_session_factory(
    postgres_url: str,
) -> Generator[sessionmaker[Session], None, None]:
    """
    Provides an isolated, schema-scoped PostgreSQL session factory.
    Skips ONLY when PostgreSQL is genuinely network-unreachable.
    Authentication, permission, or schema setup errors fail loudly.
    """
    from tests.postgres_harness import PostgresSchemaHarness

    harness = PostgresSchemaHarness(postgres_url)
    session_factory = harness.setup()
    try:
        yield session_factory
    finally:
        harness.teardown()
