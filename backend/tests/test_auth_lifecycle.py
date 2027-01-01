import hashlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.core.security import create_access_token, hash_refresh_token
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.schemas.user import PasswordChangeRequest
from app.services.user import UserService
from tests.postgres_harness import PostgresSchemaHarness


def _register_and_login(
    client: TestClient, *, email: str | None = None, password: str = "StrongPass123!"
) -> tuple[str, dict[str, str], dict[str, str]]:
    user_email = email or f"auth73a-{uuid.uuid4().hex[:8]}@example.com"
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": user_email, "password": password, "name": "Auth Lifecycle"},
    )
    assert reg.status_code == 201
    login = client.post(
        "/api/v1/auth/login",
        data={"username": user_email, "password": password},
    )
    assert login.status_code == 200
    body = login.json()
    assert "access_token" in body
    assert body["token_type"] == "bearer"
    assert body["refresh_token"]
    return user_email, body, {"Authorization": f"Bearer {body['access_token']}"}


def test_migration_020_sqlite_upgrade_downgrade_reupgrade(tmp_path: Path) -> None:
    db_file = tmp_path / "mig020.db"
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    engine = create_engine(f"sqlite:///{db_file}")
    try:
        with engine.connect() as conn:
            conn.execute(
                text("""
                    CREATE TABLE users (
                        id CHAR(32) PRIMARY KEY,
                        email VARCHAR(255) UNIQUE NOT NULL,
                        hashed_password VARCHAR(255) NOT NULL,
                        name VARCHAR(255) NOT NULL,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                    );
                """)
            )
            conn.commit()
            cfg.attributes["connection"] = conn

            command.upgrade(cfg, "019_create_study_planning_tables")
            insp = inspect(conn)
            assert "refresh_tokens" not in insp.get_table_names()
            user_cols = {c["name"] for c in insp.get_columns("users")}
            assert "token_version" not in user_cols

            command.upgrade(cfg, "020_add_auth_lifecycle_tables")
            insp = inspect(conn)
            assert "refresh_tokens" in insp.get_table_names()
            user_cols = {c["name"] for c in insp.get_columns("users")}
            assert "token_version" in user_cols

            command.downgrade(cfg, "019_create_study_planning_tables")
            insp = inspect(conn)
            assert "refresh_tokens" not in insp.get_table_names()
            user_cols = {c["name"] for c in insp.get_columns("users")}
            assert "token_version" not in user_cols

            command.upgrade(cfg, "020_add_auth_lifecycle_tables")
            insp = inspect(conn)
            assert "refresh_tokens" in insp.get_table_names()
    finally:
        engine.dispose()


def test_migration_020_postgres_upgrade_downgrade_reupgrade(postgres_url: str) -> None:
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_mig020_")
    harness.setup(use_alembic=True)
    try:
        assert harness.test_engine is not None
        cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
        with harness.test_engine.connect() as conn:
            cfg.attributes["connection"] = conn
            insp = inspect(conn)
            assert "refresh_tokens" in insp.get_table_names()
            assert "token_version" in {c["name"] for c in insp.get_columns("users")}

            command.downgrade(cfg, "019_create_study_planning_tables")
            insp = inspect(conn)
            assert "refresh_tokens" not in insp.get_table_names()
            assert "token_version" not in {c["name"] for c in insp.get_columns("users")}

            command.upgrade(cfg, "020_add_auth_lifecycle_tables")
            insp = inspect(conn)
            assert "refresh_tokens" in insp.get_table_names()
            assert "token_version" in {c["name"] for c in insp.get_columns("users")}
    finally:
        harness.teardown()


def test_password_policy_on_register_and_change_password(client: TestClient) -> None:
    # Weak / whitespace / >72-byte passwords rejected on register
    for bad_pw in ("short1", "        ", "a" * 73):
        resp = client.post(
            "/api/v1/auth/register",
            json={
                "email": f"badpw-{uuid.uuid4().hex[:6]}@example.com",
                "password": bad_pw,
                "name": "Bad PW",
            },
        )
        assert resp.status_code == 422

    _, _, headers = _register_and_login(client, password="ValidPassword123!")
    for bad_pw in ("short1", "        ", "b" * 73):
        resp = client.post(
            "/api/v1/auth/change-password",
            json={"current_password": "ValidPassword123!", "new_password": bad_pw},
            headers=headers,
        )
        assert resp.status_code == 422


def test_change_password_invalidates_tokens_and_prevents_reuse(
    client: TestClient, db: Session
) -> None:
    email, tokens, headers = _register_and_login(client, password="OldPassword123!")
    old_refresh = tokens["refresh_token"]

    # Wrong current password -> 401
    wrong = client.post(
        "/api/v1/auth/change-password",
        json={
            "current_password": "WrongPassword123!",
            "new_password": "NewPassword123!",
        },
        headers=headers,
    )
    assert wrong.status_code == 401

    # Reuse current password -> 422
    reuse = client.post(
        "/api/v1/auth/change-password",
        json={"current_password": "OldPassword123!", "new_password": "OldPassword123!"},
        headers=headers,
    )
    assert reuse.status_code == 422

    # Valid change -> 204
    ok = client.post(
        "/api/v1/auth/change-password",
        json={"current_password": "OldPassword123!", "new_password": "NewPassword123!"},
        headers=headers,
    )
    assert ok.status_code == 204

    # Old access token immediately rejected (token_version incremented)
    assert client.get("/api/v1/users/me", headers=headers).status_code == 401

    # Old refresh token revoked
    assert (
        client.post(
            "/api/v1/auth/refresh", json={"refresh_token": old_refresh}
        ).status_code
        == 401
    )

    # Old password fails login, new password succeeds
    assert (
        client.post(
            "/api/v1/auth/login",
            data={"username": email, "password": "OldPassword123!"},
        ).status_code
        == 401
    )
    new_login = client.post(
        "/api/v1/auth/login", data={"username": email, "password": "NewPassword123!"}
    )
    assert new_login.status_code == 200
    assert (
        client.get(
            "/api/v1/users/me",
            headers={"Authorization": f"Bearer {new_login.json()['access_token']}"},
        ).status_code
        == 200
    )


def test_refresh_rotation_hash_storage_expiry_and_replay_revocation(
    client: TestClient, db: Session
) -> None:
    email, tokens_1, _ = _register_and_login(client)
    raw_1 = tokens_1["refresh_token"]
    hash_1 = hashlib.sha256(raw_1.encode("utf-8")).hexdigest()

    # Persisted token is SHA-256 hash, never raw token
    row_1 = db.execute(
        select(RefreshToken).where(RefreshToken.token_hash == hash_1)
    ).scalar_one()
    assert row_1.token_hash != raw_1
    assert row_1.revoked_at is None

    # Open a second session so we can verify replay revokes ALL active sessions
    login_2 = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "StrongPass123!"},
    )
    assert login_2.status_code == 200
    session2_raw = login_2.json()["refresh_token"]

    # Rotate raw_1 -> tokens_2
    ref_resp = client.post("/api/v1/auth/refresh", json={"refresh_token": raw_1})
    assert ref_resp.status_code == 200
    tokens_2 = ref_resp.json()
    assert tokens_2["refresh_token"] != raw_1

    # Replay raw_1 -> 401 and revokes BOTH tokens_2 AND session2_raw
    replay = client.post("/api/v1/auth/refresh", json={"refresh_token": raw_1})
    assert replay.status_code == 401
    assert (
        client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": tokens_2["refresh_token"]},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": session2_raw},
        ).status_code
        == 401
    )

    # Expired refresh token -> 401
    login_3 = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "StrongPass123!"},
    )
    raw_3 = login_3.json()["refresh_token"]
    row_3 = db.execute(
        select(RefreshToken).where(RefreshToken.token_hash == hash_refresh_token(raw_3))
    ).scalar_one()
    row_3.expires_at = datetime.now(UTC) - timedelta(seconds=10)
    db.commit()
    assert (
        client.post("/api/v1/auth/refresh", json={"refresh_token": raw_3}).status_code
        == 401
    )


def test_logout_single_session_all_sessions_and_ownership(
    client: TestClient,
) -> None:
    email_a, tok_a1, hdr_a1 = _register_and_login(client)
    login_a2 = client.post(
        "/api/v1/auth/login",
        data={"username": email_a, "password": "StrongPass123!"},
    )
    tok_a2 = login_a2.json()

    _, tok_b, hdr_b = _register_and_login(client)

    # Ownership: User B cannot revoke User A's refresh token -> 403
    assert (
        client.post(
            "/api/v1/auth/logout",
            json={"refresh_token": tok_a1["refresh_token"]},
            headers=hdr_b,
        ).status_code
        == 403
    )

    # Empty logout -> 422
    assert (
        client.post("/api/v1/auth/logout", json={}, headers=hdr_a1).status_code == 422
    )

    # Single-session logout revokes tok_a1 but leaves tok_a2 active
    assert (
        client.post(
            "/api/v1/auth/logout",
            json={"refresh_token": tok_a1["refresh_token"]},
            headers=hdr_a1,
        ).status_code
        == 204
    )
    ref_a2 = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tok_a2["refresh_token"]}
    )
    assert ref_a2.status_code == 200
    tok_a2_new = ref_a2.json()

    # Presenting logged-out tok_a1 is treated as replay -> 401 and revokes tok_a2_new
    assert (
        client.post(
            "/api/v1/auth/refresh", json={"refresh_token": tok_a1["refresh_token"]}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": tok_a2_new["refresh_token"]},
        ).status_code
        == 401
    )

    # Login again and test all-session logout
    login_a3 = client.post(
        "/api/v1/auth/login",
        data={"username": email_a, "password": "StrongPass123!"},
    )
    tok_a3 = login_a3.json()
    hdr_a3 = {"Authorization": f"Bearer {tok_a3['access_token']}"}
    assert (
        client.post(
            "/api/v1/auth/logout",
            json={"all_sessions": True},
            headers=hdr_a3,
        ).status_code
        == 204
    )
    assert client.get("/api/v1/users/me", headers=hdr_a3).status_code == 401
    assert (
        client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": tok_a3["refresh_token"]},
        ).status_code
        == 401
    )


def test_token_type_version_and_inactive_user_guards(
    client: TestClient, db: Session
) -> None:
    email, tokens, headers = _register_and_login(client)
    user = db.execute(select(User).where(User.email == email)).scalar_one()

    # Access token cannot be used as refresh token
    assert (
        client.post(
            "/api/v1/auth/refresh", json={"refresh_token": tokens["access_token"]}
        ).status_code
        == 401
    )

    # Missing typ or wrong typ or missing/wrong tv rejected
    now = datetime.now(UTC)
    for bad_claims in (
        {"exp": now + timedelta(minutes=10), "sub": str(user.id)},
        {
            "exp": now + timedelta(minutes=10),
            "sub": str(user.id),
            "typ": "refresh",
            "tv": user.token_version,
        },
        {
            "exp": now + timedelta(minutes=10),
            "sub": str(user.id),
            "typ": "access",
            "tv": user.token_version + 99,
        },
    ):
        bad_jwt = jwt.encode(
            bad_claims, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM
        )
        assert (
            client.get(
                "/api/v1/users/me", headers={"Authorization": f"Bearer {bad_jwt}"}
            ).status_code
            == 401
        )

    # Valid token helper works
    good_jwt = create_access_token(subject=user.id, token_version=user.token_version)
    assert (
        client.get(
            "/api/v1/users/me", headers={"Authorization": f"Bearer {good_jwt}"}
        ).status_code
        == 200
    )

    # Inactive user cannot authenticate or refresh
    user.is_active = False
    db.commit()
    assert (
        client.post(
            "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/auth/login",
            data={"username": email, "password": "StrongPass123!"},
        ).status_code
        == 401
    )


def test_change_password_rollback_on_db_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.orm import sessionmaker

    from app.db.session import Base
    from app.schemas.user import UserCreate

    engine = create_engine(f"sqlite:///{tmp_path / 'rollback.db'}")
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    try:
        with session_factory() as seed_db:
            seed_svc = UserService(seed_db)
            user = seed_svc.register_user(
                UserCreate(
                    email="rb@example.com",
                    password="InitialPass123!",
                    name="Rollback User",
                )
            )
            tokens = seed_svc.authenticate_user("rb@example.com", "InitialPass123!")
            orig_hash = user.hashed_password
            orig_tv = user.token_version
            user_id = user.id

        with session_factory() as fail_db:
            svc = UserService(fail_db)
            target_user = svc.get_user_by_id(user_id)

            def _boom() -> None:
                raise SQLAlchemyError("simulated commit failure")

            monkeypatch.setattr(fail_db, "commit", _boom)
            with pytest.raises(SQLAlchemyError):
                svc.change_password(
                    target_user,
                    PasswordChangeRequest(
                        current_password="InitialPass123!",
                        new_password="ChangedPass123!",
                    ),
                )
            monkeypatch.undo()

        with session_factory() as verify_db:
            verify_svc = UserService(verify_db)
            persisted = verify_svc.get_user_by_id(user_id)
            assert persisted.hashed_password == orig_hash
            assert persisted.token_version == orig_tv
            assert tokens.refresh_token is not None
            rotated = verify_svc.refresh_access_token(tokens.refresh_token)
            assert rotated.access_token
    finally:
        engine.dispose()


def test_postgres_concurrent_refresh_rotation_never_rotates_twice(
    postgres_url: str,
) -> None:
    """
    Two concurrent refresh attempts using the exact same raw refresh token behind
    a barrier on live PostgreSQL: at most one succeeds (200) and the other fails (401).
    """
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_refresh_conc_")
    session_factory = harness.setup(use_alembic=True)
    try:
        email = f"pg-ref-{uuid.uuid4().hex[:8]}@example.com"
        with session_factory() as seed_db:
            svc = UserService(seed_db)
            from app.schemas.user import UserCreate

            svc.register_user(
                UserCreate(email=email, password="StrongPass123!", name="PG Refresh")
            )
            tok = svc.authenticate_user(email, "StrongPass123!")
            raw_refresh = tok.refresh_token
            assert raw_refresh is not None

        barrier = threading.Barrier(2)

        def _do_refresh(_idx: int) -> int:
            with session_factory() as s:
                service = UserService(s)
                barrier.wait(timeout=15)
                try:
                    service.refresh_access_token(raw_refresh)
                    return 200
                except Exception as exc:
                    from fastapi import HTTPException

                    if isinstance(exc, HTTPException):
                        return exc.status_code
                    raise

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = sorted(pool.map(_do_refresh, range(2)))

        assert statuses == [200, 401]
    finally:
        harness.teardown()
