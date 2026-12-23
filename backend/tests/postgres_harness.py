import os
import socket
import uuid
from urllib.parse import urlparse

from alembic import command
from alembic.config import Config
from loguru import logger
from sqlalchemy import create_engine, event, pool, text
from sqlalchemy.orm import Session, sessionmaker

from app.config.settings import settings
from app.db.session import Base


def get_postgres_test_url() -> str:
    """Returns the PostgreSQL connection URL from environment or settings."""
    url = os.getenv("TEST_POSTGRES_URL") or settings.sqlalchemy_database_url
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


def is_postgres_socket_reachable(
    url: str, timeout: float = 1.5
) -> tuple[bool, str | None]:
    """
    Checks network TCP connectivity to the PostgreSQL host and port.
    Returns (True, None) if reachable.
    Returns (False, reason) only if the network socket is genuinely unreachable
    (connection refused, timeout, or host down).
    Authentication and schema errors are NOT checked here; they must fail loudly later.
    """
    try:
        parsed = urlparse(url)
        host = parsed.hostname or "localhost"
        port = parsed.port or 5432

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((host, port))
        sock.close()
        return True, None
    except (ConnectionRefusedError, TimeoutError, OSError) as exc:
        return False, f"PostgreSQL server is unreachable at {host}:{port}: {exc}"


class PostgresSchemaHarness:
    """
    Manages isolated, dynamically-named PostgreSQL schemas for integration testing.

    Invariants:
    1. Dynamic Schema Isolation: Creates a dedicated schema per test (test_eval_<hex>).
    2. Zero Leakage to Public: Every connection sets search_path to the isolated schema
       both via connect_args options and SQL event listener.
    3. NullPool: Test engine uses NullPool so connections are immediately closed
       and never reused across tests or leaked to public.
    4. Alembic Migration Support: Supports running migrations directly inside the isolated schema.
    5. Reliable Teardown: Engine is disposed and schema is dropped (CASCADE) even upon test failure.
    """

    def __init__(self, base_url: str, schema_prefix: str = "test_eval_") -> None:
        self.base_url = base_url
        self.schema_name = f"{schema_prefix}{uuid.uuid4().hex[:12]}"
        self._admin_engine = create_engine(
            self.base_url,
            poolclass=pool.NullPool,
            isolation_level="AUTOCOMMIT",
        )
        self._test_engine = None
        self._session_factory = None

    @property
    def test_engine(self):
        return self._test_engine

    def setup(self, use_alembic: bool = False) -> sessionmaker[Session]:
        """
        Creates the isolated schema, applies DDL/migrations, and returns a session factory.
        Fails loudly on any authentication, permission, or migration error.
        """
        # 1. Create isolated schema
        with self._admin_engine.connect() as conn:
            conn.execute(text(f'CREATE SCHEMA "{self.schema_name}"'))
        logger.info(f"Created isolated test PostgreSQL schema '{self.schema_name}'.")

        # 2. Build test engine pinned to the isolated schema
        self._test_engine = create_engine(
            self.base_url,
            poolclass=pool.NullPool,
            connect_args={"options": f"-c search_path={self.schema_name}"},
        )

        schema = self.schema_name

        @event.listens_for(self._test_engine, "connect")
        def set_search_path(dbapi_connection, connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute(f'SET search_path TO "{schema}"')
            cursor.close()

        # 3. Verify search_path is strictly isolated
        with self._test_engine.connect() as conn:
            current_path = conn.execute(text("SHOW search_path")).scalar()
            assert current_path is not None and schema in current_path, (
                f"Connection search_path '{current_path}' does not contain isolated schema '{schema}'"
            )

        # 4. Apply schema DDL or Alembic migrations
        if use_alembic:
            backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
            alembic_ini = os.path.join(backend_dir, "alembic.ini")
            if os.path.exists(alembic_ini):
                alembic_cfg = Config(alembic_ini)
                alembic_cfg.set_main_option(
                    "script_location", os.path.join(backend_dir, "migrations")
                )
                with self._test_engine.connect() as conn:
                    # Seed initial legacy users and version table with sufficient length prior to migration 001
                    conn.execute(
                        text("""
                            CREATE TABLE IF NOT EXISTS alembic_version (
                                version_num VARCHAR(128) PRIMARY KEY
                            );
                            CREATE TABLE IF NOT EXISTS users (
                                id UUID PRIMARY KEY,
                                email VARCHAR(255) UNIQUE NOT NULL,
                                hashed_password VARCHAR(255) NOT NULL,
                                name VARCHAR(255) NOT NULL,
                                college VARCHAR(255),
                                graduation_year INTEGER,
                                branch VARCHAR(255),
                                cgpa NUMERIC(4, 2),
                                target_role VARCHAR(255),
                                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL
                            );
                        """)
                    )
                    conn.commit()
                    alembic_cfg.attributes["connection"] = conn
                    alembic_cfg.attributes["target_schema"] = self.schema_name
                    command.upgrade(alembic_cfg, "head")
            else:
                Base.metadata.create_all(bind=self._test_engine)
        else:
            Base.metadata.create_all(bind=self._test_engine)

        self._session_factory = sessionmaker(
            bind=self._test_engine,
            autocommit=False,
            autoflush=False,
            expire_on_commit=False,
        )
        return self._session_factory

    def teardown(self) -> None:
        """Disposes engines and drops the isolated schema cascade."""
        if self._test_engine is not None:
            self._test_engine.dispose()

        try:
            with self._admin_engine.connect() as conn:
                conn.execute(
                    text(f'DROP SCHEMA IF EXISTS "{self.schema_name}" CASCADE')
                )
            logger.info(
                f"Dropped isolated test PostgreSQL schema '{self.schema_name}'."
            )
        except Exception as exc:
            logger.error(f"Failed to drop schema '{self.schema_name}': {exc}")
        finally:
            self._admin_engine.dispose()
