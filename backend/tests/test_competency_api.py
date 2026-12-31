import uuid

from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.security import get_password_hash
from app.models.assessment_definition import (
    AssessmentDefinition,
    AssessmentDifficulty,
    AssessmentStatus,
    AssessmentType,
)
from app.models.assessment_task import AssessmentTask, TaskType
from app.models.competency import Competency, CompetencyDimension
from app.models.skill import Skill
from app.models.user import User


def _create_user_with_headers(
    client: TestClient,
    db: Session,
    *,
    role: str,
    prefix: str,
) -> tuple[User, dict[str, str]]:
    uid = uuid.uuid4().hex[:8]
    email = f"{prefix}_{uid}@nextround.in"
    password = "StrongPassword123!"
    user = User(
        email=email,
        hashed_password=get_password_hash(password),
        name=f"User {uid}",
        role=role,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    resp = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": password},
    )
    assert resp.status_code == status.HTTP_200_OK
    token = resp.json()["access_token"]
    return user, {"Authorization": f"Bearer {token}"}


def _seed_skill(
    db: Session,
    *,
    canonical_name: str,
    aliases: list[str] | None = None,
) -> Skill:
    skill = Skill(
        canonical_name=canonical_name,
        category="Programming",
        aliases=aliases or [],
    )
    db.add(skill)
    db.commit()
    db.refresh(skill)
    return skill


def _seed_assessment_with_competency(
    db: Session,
    *,
    competency_id: uuid.UUID,
    identifier: str,
    assessment_status: AssessmentStatus,
) -> AssessmentDefinition:
    defn = AssessmentDefinition(
        identifier=identifier,
        version=1,
        title=f"Assessment {identifier}",
        description="Assessment referencing competency",
        assessment_type=AssessmentType.PRACTICAL_CODING,
        difficulty=AssessmentDifficulty.INTERMEDIATE,
        duration_minutes=45,
        status=assessment_status,
    )
    db.add(defn)
    db.flush()

    task = AssessmentTask(
        assessment_definition_id=defn.id,
        competency_id=competency_id,
        identifier=f"{identifier}_task_1",
        order_index=1,
        title="Task 1",
        task_type=TaskType.CODING,
        prompt="Solve problem",
        payload={"language": "python", "starter_code": "pass"},
    )
    db.add(task)
    db.commit()
    db.refresh(defn)
    return defn


def test_competency_endpoints_require_authentication(client: TestClient) -> None:
    comp_id = uuid.uuid4()
    assert (
        client.post(
            "/api/v1/competencies",
            json={
                "skill_id": str(uuid.uuid4()),
                "identifier": "py-concurrency",
                "name": "Python Concurrency",
                "description": "Asyncio and threading.",
                "dimension": "KNOWLEDGE",
            },
        ).status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        client.get("/api/v1/competencies").status_code == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        client.get(f"/api/v1/competencies/{comp_id}").status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        client.patch(
            f"/api/v1/competencies/{comp_id}",
            json={"name": "Updated"},
        ).status_code
        == status.HTTP_401_UNAUTHORIZED
    )


def test_competency_endpoints_reject_non_admin_roles(
    client: TestClient, db: Session
) -> None:
    skill = _seed_skill(db, canonical_name="Python")
    comp = Competency(
        skill_id=skill.id,
        identifier="py-existing",
        name="Python Existing",
        description="Existing competency.",
        dimension=CompetencyDimension.KNOWLEDGE,
        is_active=True,
    )
    db.add(comp)
    db.commit()
    db.refresh(comp)

    for role in ("candidate", "reviewer"):
        _, headers = _create_user_with_headers(client, db, role=role, prefix=role)
        assert (
            client.post(
                "/api/v1/competencies",
                headers=headers,
                json={
                    "skill_id": str(skill.id),
                    "identifier": "py-new",
                    "name": "Python New",
                    "description": "Desc",
                    "dimension": "KNOWLEDGE",
                },
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            client.get("/api/v1/competencies", headers=headers).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            client.get(f"/api/v1/competencies/{comp.id}", headers=headers).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            client.patch(
                f"/api/v1/competencies/{comp.id}",
                headers=headers,
                json={"name": "Blocked"},
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )


def test_competency_crud_and_patch_semantics(client: TestClient, db: Session) -> None:
    _, admin_headers = _create_user_with_headers(
        client, db, role="admin", prefix="admin"
    )
    skill = _seed_skill(db, canonical_name="Python", aliases=["py"])

    # Create
    create_resp = client.post(
        "/api/v1/competencies",
        headers=admin_headers,
        json={
            "skill_id": str(skill.id),
            "identifier": "  PY   Async  IO ",
            "name": "  Python   Async IO  ",
            "description": "  Event loops, coroutines, and task cancellation.  ",
            "dimension": "PRACTICAL_IMPLEMENTATION",
        },
    )
    assert create_resp.status_code == status.HTTP_201_CREATED
    created = create_resp.json()
    assert created["identifier"] == "py-async-io"
    assert created["name"] == "Python Async IO"
    assert created["description"] == "Event loops, coroutines, and task cancellation."
    assert created["dimension"] == "PRACTICAL_IMPLEMENTATION"
    assert created["is_active"] is True
    assert created["skill_id"] == str(skill.id)
    assert created["skill_canonical_name"] == "Python"

    comp_id = created["id"]

    # Get by ID
    get_resp = client.get(f"/api/v1/competencies/{comp_id}", headers=admin_headers)
    assert get_resp.status_code == status.HTTP_200_OK
    assert get_resp.json()["identifier"] == "py-async-io"

    # Missing ID -> 404
    missing_id = uuid.uuid4()
    assert (
        client.get(
            f"/api/v1/competencies/{missing_id}", headers=admin_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        client.patch(
            f"/api/v1/competencies/{missing_id}",
            headers=admin_headers,
            json={"name": "Does Not Exist"},
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # Partial PATCH preserves omitted fields
    patch_resp = client.patch(
        f"/api/v1/competencies/{comp_id}",
        headers=admin_headers,
        json={"name": "Python Asyncio Concurrency"},
    )
    assert patch_resp.status_code == status.HTTP_200_OK
    patched = patch_resp.json()
    assert patched["name"] == "Python Asyncio Concurrency"
    assert patched["description"] == "Event loops, coroutines, and task cancellation."
    assert patched["dimension"] == "PRACTICAL_IMPLEMENTATION"
    assert patched["is_active"] is True

    # Explicit null on non-nullable fields -> 422
    for null_payload in (
        {"name": None},
        {"description": None},
        {"dimension": None},
        {"is_active": None},
    ):
        null_resp = client.patch(
            f"/api/v1/competencies/{comp_id}",
            headers=admin_headers,
            json=null_payload,
        )
        assert null_resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # Immutable fields rejected on PATCH (extra="forbid") -> 422
    for immutable_payload in (
        {"identifier": "changed-id"},
        {"skill_id": str(skill.id)},
    ):
        imm_resp = client.patch(
            f"/api/v1/competencies/{comp_id}",
            headers=admin_headers,
            json=immutable_payload,
        )
        assert imm_resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # No DELETE endpoint
    del_resp = client.delete(f"/api/v1/competencies/{comp_id}", headers=admin_headers)
    assert del_resp.status_code == status.HTTP_405_METHOD_NOT_ALLOWED


def test_competency_list_filters_search_pagination_and_total_count(
    client: TestClient, db: Session
) -> None:
    _, admin_headers = _create_user_with_headers(
        client, db, role="admin", prefix="admin"
    )
    py_skill = _seed_skill(db, canonical_name="Python")
    pg_skill = _seed_skill(db, canonical_name="PostgreSQL")

    seed_items = [
        {
            "skill_id": str(py_skill.id),
            "identifier": "alpha-py-debugging",
            "name": "Python Race Condition Debugging",
            "description": "Diagnose deadlocks and thread contention.",
            "dimension": "DEBUGGING_CODE_COMPREHENSION",
            "is_active": True,
        },
        {
            "skill_id": str(pg_skill.id),
            "identifier": "beta-pg-indexing",
            "name": "PostgreSQL B-Tree & GIN Indexing",
            "description": "Query plan tuning with EXPLAIN ANALYZE.",
            "dimension": "SYSTEM_DESIGN_TRADEOFFS",
            "is_active": True,
        },
        {
            "skill_id": str(pg_skill.id),
            "identifier": "gamma-pg-mvcc",
            "name": "PostgreSQL MVCC Internals",
            "description": "Transaction isolation and vacuum mechanics.",
            "dimension": "KNOWLEDGE",
            "is_active": False,
        },
        {
            "skill_id": str(py_skill.id),
            "identifier": "delta-py-packaging",
            "name": "Python Packaging & Tooling",
            "description": "Wheel builds and dependency resolution.",
            "dimension": "PRACTICAL_IMPLEMENTATION",
            "is_active": True,
        },
    ]
    for item in seed_items:
        resp = client.post("/api/v1/competencies", headers=admin_headers, json=item)
        assert resp.status_code == status.HTTP_201_CREATED

    # Deterministic identifier-ASC ordering + pagination + X-Total-Count
    page_1 = client.get("/api/v1/competencies?limit=2&offset=0", headers=admin_headers)
    assert page_1.status_code == status.HTTP_200_OK
    assert page_1.headers["X-Total-Count"] == "4"
    assert [c["identifier"] for c in page_1.json()] == [
        "alpha-py-debugging",
        "beta-pg-indexing",
    ]

    page_2 = client.get("/api/v1/competencies?limit=2&offset=2", headers=admin_headers)
    assert page_2.status_code == status.HTTP_200_OK
    assert page_2.headers["X-Total-Count"] == "4"
    assert [c["identifier"] for c in page_2.json()] == [
        "delta-py-packaging",
        "gamma-pg-mvcc",
    ]

    # Filter by skill_id + is_active
    filtered = client.get(
        f"/api/v1/competencies?skill_id={pg_skill.id}&is_active=true",
        headers=admin_headers,
    )
    assert filtered.status_code == status.HTTP_200_OK
    assert filtered.headers["X-Total-Count"] == "1"
    assert [c["identifier"] for c in filtered.json()] == ["beta-pg-indexing"]

    # Filter by dimension
    dim_filtered = client.get(
        "/api/v1/competencies?dimension=KNOWLEDGE",
        headers=admin_headers,
    )
    assert dim_filtered.status_code == status.HTTP_200_OK
    assert dim_filtered.headers["X-Total-Count"] == "1"
    assert dim_filtered.json()[0]["identifier"] == "gamma-pg-mvcc"

    # Case-insensitive search across identifier, name, and description
    by_desc = client.get(
        "/api/v1/competencies?search=EXPLAIN%20analyze",
        headers=admin_headers,
    )
    assert by_desc.status_code == status.HTTP_200_OK
    assert by_desc.headers["X-Total-Count"] == "1"
    assert by_desc.json()[0]["identifier"] == "beta-pg-indexing"

    by_ident = client.get(
        "/api/v1/competencies?search=DELTA-PY",
        headers=admin_headers,
    )
    assert by_ident.status_code == status.HTTP_200_OK
    assert by_ident.headers["X-Total-Count"] == "1"
    assert by_ident.json()[0]["identifier"] == "delta-py-packaging"

    # Invalid pagination bounds -> 422
    assert (
        client.get("/api/v1/competencies?limit=0", headers=admin_headers).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )
    assert (
        client.get("/api/v1/competencies?offset=-1", headers=admin_headers).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )


def test_competency_validation_and_duplicate_conflicts(
    client: TestClient, db: Session
) -> None:
    _, admin_headers = _create_user_with_headers(
        client, db, role="admin", prefix="admin"
    )
    skill = _seed_skill(db, canonical_name="TypeScript", aliases=["ts"])

    # Missing skill_id -> 422
    missing_skill_resp = client.post(
        "/api/v1/competencies",
        headers=admin_headers,
        json={
            "skill_id": str(uuid.uuid4()),
            "identifier": "ts-type-narrowing",
            "name": "TypeScript Type Narrowing",
            "description": "Discriminated unions and type guards.",
            "dimension": "KNOWLEDGE",
        },
    )
    assert missing_skill_resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # Skill canonical name / alias collision on create -> 422
    for collision_payload in (
        {
            "skill_id": str(skill.id),
            "identifier": "ts",
            "name": "TypeScript Type Narrowing",
            "description": "Desc",
            "dimension": "KNOWLEDGE",
        },
        {
            "skill_id": str(skill.id),
            "identifier": "ts-type-narrowing",
            "name": "TypeScript",
            "description": "Desc",
            "dimension": "KNOWLEDGE",
        },
    ):
        coll_resp = client.post(
            "/api/v1/competencies",
            headers=admin_headers,
            json=collision_payload,
        )
        assert coll_resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # Valid create
    ok_resp = client.post(
        "/api/v1/competencies",
        headers=admin_headers,
        json={
            "skill_id": str(skill.id),
            "identifier": "ts-type-narrowing",
            "name": "TypeScript Type Narrowing",
            "description": "Discriminated unions and type guards.",
            "dimension": "KNOWLEDGE",
        },
    )
    assert ok_resp.status_code == status.HTTP_201_CREATED
    comp_id = ok_resp.json()["id"]

    # Duplicate identifier (case-insensitive) -> 409
    dup_resp = client.post(
        "/api/v1/competencies",
        headers=admin_headers,
        json={
            "skill_id": str(skill.id),
            "identifier": "TS-TYPE-NARROWING",
            "name": "Another Name",
            "description": "Another desc.",
            "dimension": "KNOWLEDGE",
        },
    )
    assert dup_resp.status_code == status.HTTP_409_CONFLICT

    # Skill alias collision on PATCH -> 422
    patch_coll = client.patch(
        f"/api/v1/competencies/{comp_id}",
        headers=admin_headers,
        json={"name": "ts"},
    )
    assert patch_coll.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


def test_competency_protected_deactivation_and_historical_references(
    client: TestClient, db: Session
) -> None:
    _, admin_headers = _create_user_with_headers(
        client, db, role="admin", prefix="admin"
    )
    skill = _seed_skill(db, canonical_name="Go")

    create_resp = client.post(
        "/api/v1/competencies",
        headers=admin_headers,
        json={
            "skill_id": str(skill.id),
            "identifier": "go-channels-select",
            "name": "Go Channels and Select",
            "description": "Concurrency coordination using channels.",
            "dimension": "PRACTICAL_IMPLEMENTATION",
        },
    )
    assert create_resp.status_code == status.HTTP_201_CREATED
    comp_id = uuid.UUID(create_resp.json()["id"])

    # Draft assessment does NOT block deactivation
    draft_defn = _seed_assessment_with_competency(
        db,
        competency_id=comp_id,
        identifier="go-draft-assess",
        assessment_status=AssessmentStatus.DRAFT,
    )
    deact_draft_resp = client.patch(
        f"/api/v1/competencies/{comp_id}",
        headers=admin_headers,
        json={"is_active": False},
    )
    assert deact_draft_resp.status_code == status.HTTP_200_OK
    assert deact_draft_resp.json()["is_active"] is False

    # Reactivate and attach a PUBLISHED assessment
    react_resp = client.patch(
        f"/api/v1/competencies/{comp_id}",
        headers=admin_headers,
        json={"is_active": True},
    )
    assert react_resp.status_code == status.HTTP_200_OK
    assert react_resp.json()["is_active"] is True

    pub_defn = _seed_assessment_with_competency(
        db,
        competency_id=comp_id,
        identifier="go-pub-assess",
        assessment_status=AssessmentStatus.PUBLISHED,
    )

    # Deactivation blocked with 409 while referenced by PUBLISHED assessment
    blocked_resp = client.patch(
        f"/api/v1/competencies/{comp_id}",
        headers=admin_headers,
        json={"is_active": False},
    )
    assert blocked_resp.status_code == status.HTTP_409_CONFLICT
    assert "go-pub-assess" in blocked_resp.json()["detail"]

    # Confirm still active
    still_active = client.get(f"/api/v1/competencies/{comp_id}", headers=admin_headers)
    assert still_active.status_code == status.HTTP_200_OK
    assert still_active.json()["is_active"] is True

    # Deprecate the published assessment -> deactivation now succeeds
    pub_defn.status = AssessmentStatus.DEPRECATED
    db.add(pub_defn)
    db.commit()

    deact_after_dep = client.patch(
        f"/api/v1/competencies/{comp_id}",
        headers=admin_headers,
        json={"is_active": False},
    )
    assert deact_after_dep.status_code == status.HTTP_200_OK
    assert deact_after_dep.json()["is_active"] is False

    # Historical task references remain intact
    db.expire_all()
    pub_tasks = (
        db.query(AssessmentTask)
        .filter(AssessmentTask.assessment_definition_id == pub_defn.id)
        .all()
    )
    draft_tasks = (
        db.query(AssessmentTask)
        .filter(AssessmentTask.assessment_definition_id == draft_defn.id)
        .all()
    )
    assert len(pub_tasks) == 1 and pub_tasks[0].competency_id == comp_id
    assert len(draft_tasks) == 1 and draft_tasks[0].competency_id == comp_id
