import uuid

import pytest
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.schemas.user import UserCreate, UserUpdate
from app.services.user import UserService


def test_user_service_registration_and_retrieval(db: Session) -> None:
    service = UserService(db)
    user_in = UserCreate(
        email="service_user@nextround.in",
        password="securepassword123",
        name="Service User",
        username="service_user_1",
    )
    user = service.register_user(user_in)
    assert user.email == "service_user@nextround.in"
    assert user.name == "Service User"
    assert user.username == "service_user_1"

    fetched = service.get_user_by_id(user.id)
    assert fetched.id == user.id


def test_user_service_get_not_found(db: Session) -> None:
    service = UserService(db)
    fake_id = uuid.uuid4()
    with pytest.raises(HTTPException) as exc_info:
        service.get_user_by_id(fake_id)
    assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND


def test_user_service_update_profile(db: Session) -> None:
    service = UserService(db)
    user_in = UserCreate(
        email="update_service@nextround.in",
        password="securepassword123",
        name="Original Name",
    )
    user = service.register_user(user_in)

    update_in = UserUpdate(
        full_name="Updated Name",
        username="updated_user_99",
    )
    updated = service.update_user_profile(user, update_in)
    assert updated.name == "Updated Name"
    assert updated.full_name == "Updated Name"
    assert updated.username == "updated_user_99"


def test_user_service_username_uniqueness_conflict(db: Session) -> None:
    service = UserService(db)
    service.register_user(
        UserCreate(
            email="user1@nextround.in",
            password="password123",
            name="User One",
            username="taken_username",
        )
    )
    user2 = service.register_user(
        UserCreate(
            email="user2@nextround.in",
            password="password123",
            name="User Two",
        )
    )

    update_in = UserUpdate(username="taken_username")
    with pytest.raises(HTTPException) as exc_info:
        service.update_user_profile(user2, update_in)
    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert "Username already exists" in exc_info.value.detail


def test_user_service_update_same_username_allowed(db: Session) -> None:
    service = UserService(db)
    user = service.register_user(
        UserCreate(
            email="same_user@nextround.in",
            password="password123",
            name="Same User",
            username="my_username",
        )
    )
    update_in = UserUpdate(username="my_username", full_name="Same User Updated")
    updated = service.update_user_profile(user, update_in)
    assert updated.username == "my_username"
    assert updated.name == "Same User Updated"


def test_user_service_duplicate_email_conflict(db: Session) -> None:
    service = UserService(db)
    service.register_user(
        UserCreate(
            email="duplicate@nextround.in",
            password="password123",
            name="User Original",
        )
    )
    with pytest.raises(HTTPException) as exc_info:
        service.register_user(
            UserCreate(
                email="duplicate@nextround.in",
                password="password123",
                name="User Duplicate",
            )
        )
    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert "Email is already registered" in exc_info.value.detail


def test_user_service_duplicate_username_precheck_conflict(db: Session) -> None:
    service = UserService(db)
    service.register_user(
        UserCreate(
            email="u_pre_1@nextround.in",
            password="password123",
            name="User One",
            username="taken_handle",
        )
    )
    with pytest.raises(HTTPException) as exc_info:
        service.register_user(
            UserCreate(
                email="u_pre_2@nextround.in",
                password="password123",
                name="User Two",
                username="taken_handle",
            )
        )
    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert "Username already exists" in exc_info.value.detail


def test_user_service_simulated_email_and_username_race_409_and_session_recovery(
    db: Session,
) -> None:
    from unittest.mock import patch

    from sqlalchemy.exc import IntegrityError

    service = UserService(db)

    # Simulated concurrent email uniqueness IntegrityError
    email_err = IntegrityError(
        "UNIQUE constraint failed: users.email", params={}, orig=Exception()
    )
    with patch.object(service.user_repo, "create", side_effect=email_err):
        with pytest.raises(HTTPException) as exc_info:
            service.register_user(
                UserCreate(
                    email="race_email@nextround.in",
                    password="password123",
                    name="Race Email",
                )
            )
        assert exc_info.value.status_code == status.HTTP_409_CONFLICT
        assert "Email is already registered" in exc_info.value.detail
        assert "UNIQUE constraint" not in str(exc_info.value.detail)

    # Session must remain usable after rollback
    created = service.register_user(
        UserCreate(
            email="after_race@nextround.in",
            password="password123",
            name="After Race",
            username="after_race_user",
        )
    )
    assert created.id is not None

    # Simulated concurrent username uniqueness IntegrityError (PostgreSQL-style)
    pg_username_err = IntegrityError(
        'duplicate key value violates unique constraint "ix_users_username"',
        params={},
        orig=Exception(),
    )
    with patch.object(service.user_repo, "create", side_effect=pg_username_err):
        with pytest.raises(HTTPException) as exc_info2:
            service.register_user(
                UserCreate(
                    email="race_user2@nextround.in",
                    password="password123",
                    name="Race User 2",
                    username="race_handle",
                )
            )
        assert exc_info2.value.status_code == status.HTTP_409_CONFLICT
        assert "Username already exists" in exc_info2.value.detail

    # Session still usable
    assert service.user_repo.get_by_email("after_race@nextround.in") is not None


def test_user_service_profile_update_race_and_unrelated_integrity_error(
    tmp_path: object,
) -> None:
    from pathlib import Path
    from unittest.mock import patch

    from sqlalchemy import create_engine
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import sessionmaker

    from app.db.session import Base

    assert isinstance(tmp_path, Path)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'user_race.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = session_local()
    try:
        service = UserService(db)
        user = service.register_user(
            UserCreate(
                email="upd_race@nextround.in",
                password="password123",
                name="Update Race",
                username="upd_initial",
            )
        )

        username_err = IntegrityError(
            "UNIQUE constraint failed: users.username", params={}, orig=Exception()
        )
        with patch.object(service.user_repo, "update", side_effect=username_err):
            with pytest.raises(HTTPException) as exc_info:
                service.update_user_profile(user, UserUpdate(username="upd_new"))
            assert exc_info.value.status_code == status.HTTP_409_CONFLICT
            assert "Username already exists" in exc_info.value.detail

        # Unrelated IntegrityError must be re-raised and session rolled back cleanly
        unrelated_err = IntegrityError(
            "NOT NULL constraint failed: users.name", params={}, orig=Exception()
        )
        with patch.object(service.user_repo, "create", side_effect=unrelated_err):
            with pytest.raises(IntegrityError):
                service.register_user(
                    UserCreate(
                        email="unrelated_err@nextround.in",
                        password="password123",
                        name="Unrelated",
                    )
                )

        assert service.user_repo.get_by_email("upd_race@nextround.in") is not None
    finally:
        db.close()
        engine.dispose()


def test_user_persistence_and_soft_delete(db: Session) -> None:
    """Tests CRUD persistence lifecycle including soft deletion."""
    from app.repositories.user import UserRepository

    repo = UserRepository(db)
    service = UserService(db)

    # 1. Create
    user = service.register_user(
        UserCreate(
            email="persistence@nextround.in",
            password="password123",
            name="Persistence User",
            username="persist_user",
        )
    )
    user_id = user.id
    assert user.is_active is True

    # 2. Lookup by ID, Email, and Username
    assert repo.get(user_id) is not None
    assert repo.get_by_email("persistence@nextround.in") is not None
    assert repo.get_by_username("persist_user") is not None

    # 3. Update
    updated = repo.update(user, {"name": "Updated Persist User"})
    assert updated.name == "Updated Persist User"

    # 4. Soft Delete (is_active = False)
    soft_deleted = repo.update(user, {"is_active": False})
    assert soft_deleted.is_active is False

    # Soft-deleted user record still exists for audit, but is_active is False
    persisted_user = repo.get(user_id)
    assert persisted_user is not None
    assert persisted_user.is_active is False
