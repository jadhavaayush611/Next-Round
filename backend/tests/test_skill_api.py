import uuid

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.security import create_access_token, get_password_hash
from app.models.user import User
from app.services.skill_service import SkillService


def _create_user(db: Session, role: str) -> User:
    user = User(
        email=f"skill-api-{role}-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword123!"),
        name=f"Skill {role}",
        role=role,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _auth_headers(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(subject=user.id)}"}


def test_skill_routes_require_admin_and_no_delete_exists(
    client: TestClient, db: Session
) -> None:
    candidate = _create_user(db, "user")
    reviewer = _create_user(db, "reviewer")
    admin = _create_user(db, "admin")

    create_resp = client.post(
        "/api/v1/skills",
        json={
            "canonical_name": f"AuthSkill-{uuid.uuid4().hex[:6]}",
            "category": "Systems",
            "aliases": ["auths"],
        },
        headers=_auth_headers(admin),
    )
    assert create_resp.status_code == 201
    skill_id = create_resp.json()["id"]

    routes = [
        (
            "POST",
            "/api/v1/skills",
            {"canonical_name": "BlockedSkill", "category": "Tools"},
        ),
        ("GET", "/api/v1/skills", None),
        ("GET", "/api/v1/skills/categories", None),
        ("GET", f"/api/v1/skills/{skill_id}", None),
        ("PATCH", f"/api/v1/skills/{skill_id}", {"category": "Core"}),
    ]

    for method, url, payload in routes:
        assert client.request(method, url, json=payload).status_code == 401
        for non_admin in (candidate, reviewer):
            resp = client.request(
                method, url, json=payload, headers=_auth_headers(non_admin)
            )
            assert resp.status_code == 403

    # Verify DELETE endpoint is not exposed
    assert (
        client.delete(
            f"/api/v1/skills/{skill_id}", headers=_auth_headers(admin)
        ).status_code
        == 405
    )


def test_skill_crud_list_filters_search_pagination_and_categories(
    client: TestClient, db: Session
) -> None:
    admin = _create_user(db, "admin")
    headers = _auth_headers(admin)
    tag = uuid.uuid4().hex[:6]

    created_ids: list[str] = []
    for name, cat, aliases in (
        (f"AlphaLang-{tag}", f"Language-{tag}", [f"alpha-{tag}"]),
        (f"BetaDB-{tag}", f"Database-{tag}", [f"beta-{tag}"]),
        (f"GammaLang-{tag}", f"Language-{tag}", [f"gamma-{tag}"]),
    ):
        resp = client.post(
            "/api/v1/skills",
            json={"canonical_name": name, "category": cat, "aliases": aliases},
            headers=headers,
        )
        assert resp.status_code == 201
        created_ids.append(resp.json()["id"])

    # Categories endpoint
    cat_resp = client.get("/api/v1/skills/categories", headers=headers)
    assert cat_resp.status_code == 200
    assert f"Language-{tag}" in cat_resp.json()
    assert f"Database-{tag}" in cat_resp.json()

    # Filter by category (case-insensitive)
    lang_resp = client.get(
        "/api/v1/skills", params={"category": f"language-{tag}"}, headers=headers
    )
    assert lang_resp.status_code == 200
    assert int(lang_resp.headers["X-Total-Count"]) == 2
    assert len(lang_resp.json()) == 2

    # Search + pagination
    page_1 = client.get(
        "/api/v1/skills",
        params={"search": tag, "limit": 2, "offset": 0},
        headers=headers,
    )
    page_2 = client.get(
        "/api/v1/skills",
        params={"search": tag, "limit": 2, "offset": 2},
        headers=headers,
    )
    assert page_1.status_code == 200
    assert page_2.status_code == 200
    assert page_1.headers["X-Total-Count"] == "3"
    assert page_2.headers["X-Total-Count"] == "3"
    assert len(page_1.json()) == 2
    assert len(page_2.json()) == 1

    # Get by ID and missing ID
    detail_resp = client.get(f"/api/v1/skills/{created_ids[0]}", headers=headers)
    assert detail_resp.status_code == 200
    assert detail_resp.json()["canonical_name"] == f"AlphaLang-{tag}"

    missing_resp = client.get(f"/api/v1/skills/{uuid.uuid4()}", headers=headers)
    assert missing_resp.status_code == 404


def test_skill_update_validation_and_collision_prevention(
    client: TestClient, db: Session
) -> None:
    admin = _create_user(db, "admin")
    headers = _auth_headers(admin)
    tag = uuid.uuid4().hex[:6]

    s1 = client.post(
        "/api/v1/skills",
        json={
            "canonical_name": f"Rust-{tag}",
            "category": "Systems",
            "aliases": [f"rustlang-{tag}"],
        },
        headers=headers,
    ).json()
    s2 = client.post(
        "/api/v1/skills",
        json={
            "canonical_name": f"Go-{tag}",
            "category": "Systems",
            "aliases": [f"golang-{tag}"],
        },
        headers=headers,
    ).json()

    # Empty PATCH, explicit null, and extra fields rejected (422)
    for invalid_patch in (
        {},
        {"canonical_name": None},
        {"category": None},
        {"aliases": None},
        {"category": "Backend", "unexpected": True},
    ):
        resp = client.patch(
            f"/api/v1/skills/{s1['id']}", json=invalid_patch, headers=headers
        )
        assert resp.status_code == 422

    # Missing ID on PATCH -> 404
    assert (
        client.patch(
            f"/api/v1/skills/{uuid.uuid4()}",
            json={"category": "Backend"},
            headers=headers,
        ).status_code
        == 404
    )

    # Create collisions: duplicate canonical, canonical vs alias, alias vs canonical, alias vs alias -> 409
    for colliding_create in (
        {"canonical_name": f"rust-{tag}", "category": "Systems", "aliases": []},
        {"canonical_name": f"golang-{tag}", "category": "Systems", "aliases": []},
        {
            "canonical_name": f"Other-{tag}",
            "category": "Systems",
            "aliases": [f"Go-{tag}"],
        },
        {
            "canonical_name": f"Other2-{tag}",
            "category": "Systems",
            "aliases": [f"rustlang-{tag}"],
        },
    ):
        assert (
            client.post(
                "/api/v1/skills", json=colliding_create, headers=headers
            ).status_code
            == 409
        )

    # Update collisions: canonical -> other's canonical, canonical -> other's alias, alias -> other's canonical/alias
    for colliding_patch in (
        {"canonical_name": f"go-{tag}"},
        {"canonical_name": f"golang-{tag}"},
        {"aliases": [f"Go-{tag}"]},
        {"aliases": [f"golang-{tag}"]},
    ):
        assert (
            client.patch(
                f"/api/v1/skills/{s1['id']}",
                json=colliding_patch,
                headers=headers,
            ).status_code
            == 409
        )

    # Valid partial update succeeds and preserves omitted fields
    ok_patch = client.patch(
        f"/api/v1/skills/{s1['id']}",
        json={"category": "Systems Programming"},
        headers=headers,
    )
    assert ok_patch.status_code == 200
    assert ok_patch.json()["canonical_name"] == f"Rust-{tag}"
    assert ok_patch.json()["category"] == "Systems Programming"
    assert ok_patch.json()["aliases"] == [f"rustlang-{tag}"]

    # Existing skill resolution behavior preserved
    svc = SkillService(db)
    resolved = svc.resolve_skill(f"rustlang-{tag}")
    assert resolved is not None
    assert str(resolved.id) == s1["id"]
    assert str(s2["id"]) != str(resolved.id)
