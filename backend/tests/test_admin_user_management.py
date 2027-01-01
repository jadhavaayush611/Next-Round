import uuid

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.security import create_access_token, get_password_hash
from app.models.user import User


def _create_user(
    db: Session,
    *,
    role: str = "user",
    is_active: bool = True,
    name: str = "Test User",
    username: str | None = None,
) -> User:
    suffix = uuid.uuid4().hex[:8]
    user = User(
        email=f"{role}-{suffix}@example.com",
        username=username or f"{role}_{suffix}",
        hashed_password=get_password_hash("StrongPassword123!"),
        name=name,
        role=role,
        is_active=is_active,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _auth_headers(user: User) -> dict[str, str]:
    token = create_access_token(subject=user.id)
    return {"Authorization": f"Bearer {token}"}


def test_admin_user_routes_require_admin(client: TestClient, db: Session) -> None:
    candidate = _create_user(db, role="user")
    reviewer = _create_user(db, role="reviewer")
    target = _create_user(db, role="user")

    routes = [
        ("GET", "/api/v1/users", None),
        ("GET", f"/api/v1/users/{target.id}", None),
        ("PATCH", f"/api/v1/users/{target.id}/role", {"role": "reviewer"}),
        ("PATCH", f"/api/v1/users/{target.id}/status", {"is_active": False}),
    ]

    for method, url, payload in routes:
        unauth = client.request(method, url, json=payload)
        assert unauth.status_code == 401

        for non_admin in (candidate, reviewer):
            resp = client.request(
                method, url, json=payload, headers=_auth_headers(non_admin)
            )
            assert resp.status_code == 403


def test_users_me_precedence_and_immutable_fields_preserved(
    client: TestClient, db: Session
) -> None:
    candidate = _create_user(db, role="user", name="Candidate Me")
    headers = _auth_headers(candidate)

    me_resp = client.get("/api/v1/users/me", headers=headers)
    assert me_resp.status_code == 200
    assert me_resp.json()["id"] == str(candidate.id)

    for forbidden_payload in ({"role": "admin"}, {"is_active": False}):
        patch_resp = client.patch(
            "/api/v1/users/me", json=forbidden_payload, headers=headers
        )
        assert patch_resp.status_code == 422


def test_admin_list_users_filters_search_and_pagination(
    client: TestClient, db: Session
) -> None:
    admin = _create_user(db, role="admin", name="Admin One")
    rev = _create_user(
        db, role="reviewer", is_active=True, name="Alice Reviewer", username="alice_rev"
    )
    cand_active = _create_user(
        db, role="user", is_active=True, name="Bob Candidate", username="bob_cand"
    )
    cand_inactive = _create_user(
        db, role="user", is_active=False, name="Alice Inactive", username="alice_off"
    )

    headers = _auth_headers(admin)

    # Filter by role + active
    rev_resp = client.get(
        "/api/v1/users", params={"role": "reviewer", "is_active": True}, headers=headers
    )
    assert rev_resp.status_code == 200
    rev_ids = {item["id"] for item in rev_resp.json()}
    assert str(rev.id) in rev_ids
    assert int(rev_resp.headers["X-Total-Count"]) == len(rev_resp.json())

    # Search across name/email/username
    search_resp = client.get(
        "/api/v1/users", params={"search": "Alice"}, headers=headers
    )
    assert search_resp.status_code == 200
    search_ids = {item["id"] for item in search_resp.json()}
    assert {str(rev.id), str(cand_inactive.id)}.issubset(search_ids)
    assert str(cand_active.id) not in search_ids

    # Pagination
    page_1 = client.get(
        "/api/v1/users", params={"limit": 2, "offset": 0}, headers=headers
    )
    page_2 = client.get(
        "/api/v1/users", params={"limit": 2, "offset": 2}, headers=headers
    )
    assert page_1.status_code == 200
    assert page_2.status_code == 200
    assert page_1.headers["X-Total-Count"] == page_2.headers["X-Total-Count"]
    assert int(page_1.headers["X-Total-Count"]) >= 4
    ids_1 = {item["id"] for item in page_1.json()}
    ids_2 = {item["id"] for item in page_2.json()}
    assert ids_1.isdisjoint(ids_2)

    # Invalid role filter
    bad_filter = client.get(
        "/api/v1/users", params={"role": "superadmin"}, headers=headers
    )
    assert bad_filter.status_code == 422


def test_admin_get_user_and_role_promotion_demotion(
    client: TestClient, db: Session
) -> None:
    admin = _create_user(db, role="admin")
    target = _create_user(db, role="user")
    headers = _auth_headers(admin)

    # Get user detail and 404 for missing
    detail_resp = client.get(f"/api/v1/users/{target.id}", headers=headers)
    assert detail_resp.status_code == 200
    assert detail_resp.json()["role"] == "user"

    missing_resp = client.get(f"/api/v1/users/{uuid.uuid4()}", headers=headers)
    assert missing_resp.status_code == 404

    # Promote user -> reviewer -> admin -> user
    promote_rev = client.patch(
        f"/api/v1/users/{target.id}/role",
        json={"role": "reviewer"},
        headers=headers,
    )
    assert promote_rev.status_code == 200
    assert promote_rev.json()["role"] == "reviewer"

    promote_admin = client.patch(
        f"/api/v1/users/{target.id}/role",
        json={"role": "admin"},
        headers=headers,
    )
    assert promote_admin.status_code == 200
    assert promote_admin.json()["role"] == "admin"

    # Newly promoted admin can access admin endpoints
    target_headers = _auth_headers(target)
    assert (
        client.get(f"/api/v1/users/{admin.id}", headers=target_headers).status_code
        == 200
    )

    # Demote target back to user (admin remains active)
    demote_resp = client.patch(
        f"/api/v1/users/{target.id}/role",
        json={"role": "user"},
        headers=headers,
    )
    assert demote_resp.status_code == 200
    assert demote_resp.json()["role"] == "user"


def test_admin_rejects_invalid_roles_and_extra_fields(
    client: TestClient, db: Session
) -> None:
    admin = _create_user(db, role="admin")
    target = _create_user(db, role="user")
    headers = _auth_headers(admin)

    for bad_role_payload in (
        {"role": "superadmin"},
        {"role": "Admin"},
        {"role": ""},
        {"role": "reviewer", "extra": "nope"},
        {},
    ):
        resp = client.patch(
            f"/api/v1/users/{target.id}/role",
            json=bad_role_payload,
            headers=headers,
        )
        assert resp.status_code == 422

    for bad_status_payload in (
        {"is_active": False, "role": "admin"},
        {"is_active": "not-a-bool"},
        {},
    ):
        resp = client.patch(
            f"/api/v1/users/{target.id}/status",
            json=bad_status_payload,
            headers=headers,
        )
        assert resp.status_code == 422


def test_admin_self_lockout_and_last_admin_protection(
    client: TestClient, db: Session
) -> None:
    sole_admin = _create_user(db, role="admin")
    headers_sole = _auth_headers(sole_admin)

    # Cannot demote or deactivate self (and also last active admin)
    assert (
        client.patch(
            f"/api/v1/users/{sole_admin.id}/role",
            json={"role": "user"},
            headers=headers_sole,
        ).status_code
        == 409
    )
    assert (
        client.patch(
            f"/api/v1/users/{sole_admin.id}/status",
            json={"is_active": False},
            headers=headers_sole,
        ).status_code
        == 409
    )

    # Even with a second active admin, self-demotion and self-deactivation are blocked
    second_admin = _create_user(db, role="admin")
    assert (
        client.patch(
            f"/api/v1/users/{sole_admin.id}/role",
            json={"role": "reviewer"},
            headers=headers_sole,
        ).status_code
        == 409
    )
    assert (
        client.patch(
            f"/api/v1/users/{sole_admin.id}/status",
            json={"is_active": False},
            headers=headers_sole,
        ).status_code
        == 409
    )

    # Deactivating second_admin succeeds when sole_admin remains active
    deact_resp = client.patch(
        f"/api/v1/users/{second_admin.id}/status",
        json={"is_active": False},
        headers=headers_sole,
    )
    assert deact_resp.status_code == 200
    assert deact_resp.json()["is_active"] is False

    db.refresh(sole_admin)
    assert sole_admin.role == "admin"
    assert sole_admin.is_active is True


def test_deactivated_user_token_immediately_rejected(
    client: TestClient, db: Session
) -> None:
    admin = _create_user(db, role="admin")
    target = _create_user(db, role="user")
    target_headers = _auth_headers(target)

    # Works before deactivation
    assert client.get("/api/v1/users/me", headers=target_headers).status_code == 200

    # Admin deactivates target
    resp = client.patch(
        f"/api/v1/users/{target.id}/status",
        json={"is_active": False},
        headers=_auth_headers(admin),
    )
    assert resp.status_code == 200
    assert resp.json()["is_active"] is False

    # Existing JWT token is immediately rejected
    assert client.get("/api/v1/users/me", headers=target_headers).status_code == 401
