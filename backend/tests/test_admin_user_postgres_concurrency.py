import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

from fastapi import HTTPException
from sqlalchemy.orm import Session, sessionmaker

from app.core.security import get_password_hash
from app.models.user import User
from app.repositories.user import UserRepository
from app.schemas.user import UserRoleUpdate, UserStatusUpdate
from app.services.user import UserService
from tests.postgres_harness import PostgresSchemaHarness


def _seed_two_admins(session_factory: sessionmaker[Session]) -> tuple[User, User]:
    with session_factory() as db:
        a1 = User(
            email=f"pg-admin-1-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password=get_password_hash("StrongPass123!"),
            name="PG Admin 1",
            role="admin",
            is_active=True,
        )
        a2 = User(
            email=f"pg-admin-2-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password=get_password_hash("StrongPass123!"),
            name="PG Admin 2",
            role="admin",
            is_active=True,
        )
        db.add_all([a1, a2])
        db.commit()
        db.refresh(a1)
        db.refresh(a2)
        return a1, a2


def test_postgres_concurrent_admin_demotion_preserves_last_admin(
    postgres_url: str,
) -> None:
    """
    Two active admins concurrently attempt to demote each other behind a barrier.
    pg_advisory_xact_lock must serialize mutations so exactly one succeeds and one
    is rejected with 409, always preserving at least one active admin.
    """
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_user_conc_role_")
    session_factory = harness.setup(use_alembic=True)
    try:
        admin_1, admin_2 = _seed_two_admins(session_factory)
        barrier = threading.Barrier(2)

        def _demote(actor: User, target_id: uuid.UUID) -> int:
            with session_factory() as session:
                service = UserService(session)
                barrier.wait(timeout=15)
                try:
                    service.update_user_role(
                        target_id,
                        UserRoleUpdate(role="user"),
                        actor_admin=actor,
                    )
                    return 200
                except HTTPException as exc:
                    return exc.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_demote, admin_1, admin_2.id)
            f2 = pool.submit(_demote, admin_2, admin_1.id)
            statuses = sorted([f1.result(), f2.result()])

        assert statuses == [200, 409]
        with session_factory() as verify_db:
            assert UserRepository(verify_db).count_active_by_role("admin") == 1
    finally:
        harness.teardown()


def test_postgres_concurrent_admin_deactivation_preserves_last_admin(
    postgres_url: str,
) -> None:
    """
    Two active admins concurrently attempt to deactivate each other behind a barrier.
    pg_advisory_xact_lock must serialize mutations so exactly one succeeds and one
    is rejected with 409, always preserving at least one active admin.
    """
    harness = PostgresSchemaHarness(
        postgres_url, schema_prefix="test_user_conc_status_"
    )
    session_factory = harness.setup(use_alembic=True)
    try:
        admin_1, admin_2 = _seed_two_admins(session_factory)
        barrier = threading.Barrier(2)

        def _deactivate(actor: User, target_id: uuid.UUID) -> int:
            with session_factory() as session:
                service = UserService(session)
                barrier.wait(timeout=15)
                try:
                    service.update_user_status(
                        target_id,
                        UserStatusUpdate(is_active=False),
                        actor_admin=actor,
                    )
                    return 200
                except HTTPException as exc:
                    return exc.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_deactivate, admin_1, admin_2.id)
            f2 = pool.submit(_deactivate, admin_2, admin_1.id)
            statuses = sorted([f1.result(), f2.result()])

        assert statuses == [200, 409]
        with session_factory() as verify_db:
            assert UserRepository(verify_db).count_active_by_role("admin") == 1
    finally:
        harness.teardown()
