import uuid

from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.security import get_password_hash
from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.competency import Competency, CompetencyDimension
from app.models.evaluation import EvaluationRun, EvaluationRunStatus, TaskEvaluation
from app.models.evaluation_rubric import EvaluationMode
from app.models.skill import Skill
from app.models.task_submission import TaskSubmission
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


def _seed_skill_and_competency(
    db: Session, *, skill_name: str, comp_identifier: str, is_active: bool = True
) -> tuple[Skill, Competency]:
    skill = Skill(
        canonical_name=skill_name,
        category="Programming",
        aliases=[],
    )
    db.add(skill)
    db.flush()

    comp = Competency(
        skill_id=skill.id,
        identifier=comp_identifier,
        name=f"{skill_name} Competency",
        description="Evaluatable engineering competency.",
        dimension=CompetencyDimension.PRACTICAL_IMPLEMENTATION,
        is_active=is_active,
    )
    db.add(comp)
    db.commit()
    db.refresh(skill)
    db.refresh(comp)
    return skill, comp


def _sample_rubric_payload(mode: str = "RUBRIC_MANUAL") -> dict[str, object]:
    return {
        "evaluation_mode": mode,
        "criteria": [
            {
                "criterion_id": "correctness",
                "name": "Correctness",
                "description": "Passes all hidden test cases.",
                "eval_type": "QUALITATIVE",
                "guidelines": ["Handles empty input"],
            }
        ],
        "rubric_metadata": {
            "hidden_tests": ["assert solve([]) == 0"],
            "solution_key": "return sum(xs)",
        },
    }


def _sample_task_payload(
    *,
    identifier: str,
    order_index: int,
    competency_id: uuid.UUID | None = None,
    with_rubric: bool = True,
) -> dict[str, object]:
    data: dict[str, object] = {
        "identifier": identifier,
        "order_index": order_index,
        "title": f"Task {identifier}",
        "task_type": "CODING",
        "prompt": f"Solve {identifier}",
        "payload": {
            "language": "python",
            "starter_code": "def solve(): pass",
            "hidden_solution": "return 42",
        },
        "task_metadata": {
            "estimated_time_minutes": 15,
            "internal_author_notes": "Keep secret from candidates",
        },
        "competency_id": str(competency_id) if competency_id else None,
    }
    if with_rubric:
        data["rubric"] = _sample_rubric_payload()
    return data


def test_authoring_routes_require_admin_auth(client: TestClient, db: Session) -> None:
    def_id = uuid.uuid4()
    task_id = uuid.uuid4()

    # 401 unauthenticated across all route groups
    unauth_calls = [
        client.post(
            "/api/v1/assessments/authoring",
            json={
                "identifier": "auth-test",
                "title": "Auth Test",
                "description": "Desc",
                "assessment_type": "PRACTICAL_CODING",
                "difficulty": "BEGINNER",
            },
        ),
        client.get("/api/v1/assessments/authoring"),
        client.get(f"/api/v1/assessments/authoring/{def_id}"),
        client.patch(f"/api/v1/assessments/authoring/{def_id}", json={"title": "New"}),
        client.post(f"/api/v1/assessments/authoring/{def_id}/revisions"),
        client.post(f"/api/v1/assessments/authoring/{def_id}/publish"),
        client.post(f"/api/v1/assessments/authoring/{def_id}/deprecate"),
        client.post(
            f"/api/v1/assessments/authoring/{def_id}/tasks",
            json=_sample_task_payload(identifier="t1", order_index=0),
        ),
        client.put(
            f"/api/v1/assessments/authoring/{def_id}/tasks/order",
            json={"task_ids": [str(task_id)]},
        ),
        client.patch(
            f"/api/v1/assessments/authoring/tasks/{task_id}",
            json={"title": "Updated"},
        ),
        client.delete(f"/api/v1/assessments/authoring/tasks/{task_id}"),
        client.put(
            f"/api/v1/assessments/authoring/tasks/{task_id}/rubric",
            json=_sample_rubric_payload(),
        ),
    ]
    for resp in unauth_calls:
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    # 403 for candidate and reviewer across all route groups
    for role in ("candidate", "reviewer"):
        _, headers = _create_user_with_headers(client, db, role=role, prefix=role)
        forbidden_calls = [
            client.post(
                "/api/v1/assessments/authoring",
                headers=headers,
                json={
                    "identifier": "auth-test",
                    "title": "Auth Test",
                    "description": "Desc",
                    "assessment_type": "PRACTICAL_CODING",
                    "difficulty": "BEGINNER",
                },
            ),
            client.get("/api/v1/assessments/authoring", headers=headers),
            client.get(f"/api/v1/assessments/authoring/{def_id}", headers=headers),
            client.patch(
                f"/api/v1/assessments/authoring/{def_id}",
                headers=headers,
                json={"title": "New"},
            ),
            client.post(
                f"/api/v1/assessments/authoring/{def_id}/revisions", headers=headers
            ),
            client.post(
                f"/api/v1/assessments/authoring/{def_id}/publish", headers=headers
            ),
            client.post(
                f"/api/v1/assessments/authoring/{def_id}/deprecate", headers=headers
            ),
            client.post(
                f"/api/v1/assessments/authoring/{def_id}/tasks",
                headers=headers,
                json=_sample_task_payload(identifier="t1", order_index=0),
            ),
            client.put(
                f"/api/v1/assessments/authoring/{def_id}/tasks/order",
                headers=headers,
                json={"task_ids": [str(task_id)]},
            ),
            client.patch(
                f"/api/v1/assessments/authoring/tasks/{task_id}",
                headers=headers,
                json={"title": "Updated"},
            ),
            client.delete(
                f"/api/v1/assessments/authoring/tasks/{task_id}", headers=headers
            ),
            client.put(
                f"/api/v1/assessments/authoring/tasks/{task_id}/rubric",
                headers=headers,
                json=_sample_rubric_payload(),
            ),
        ]
        for resp in forbidden_calls:
            assert resp.status_code == status.HTTP_403_FORBIDDEN


def test_definition_crud_list_filters_patch_and_error_mapping(
    client: TestClient, db: Session
) -> None:
    _, admin_headers = _create_user_with_headers(
        client, db, role="admin", prefix="admin"
    )
    skill_py, comp_py = _seed_skill_and_competency(
        db, skill_name="Python", comp_identifier="comp-py-api"
    )
    _skill_go, comp_go = _seed_skill_and_competency(
        db, skill_name="Go", comp_identifier="comp-go-api"
    )

    uid = uuid.uuid4().hex[:8]
    # Create two definitions
    r1 = client.post(
        "/api/v1/assessments/authoring",
        headers=admin_headers,
        json={
            "identifier": f"alpha-coding-{uid}",
            "title": "Alpha Python Coding",
            "description": f"Asyncio and generators. [{uid}]",
            "assessment_type": "PRACTICAL_CODING",
            "difficulty": "INTERMEDIATE",
            "duration_minutes": 45,
            "tasks": [
                _sample_task_payload(
                    identifier="py-task-1", order_index=0, competency_id=comp_py.id
                )
            ],
        },
    )
    assert r1.status_code == status.HTTP_201_CREATED
    d1 = r1.json()
    assert d1["status"] == "DRAFT"
    assert d1["version"] == 1
    assert d1["tasks"][0]["payload"]["hidden_solution"] == "return 42"
    assert (
        d1["tasks"][0]["rubric"]["rubric_metadata"]["solution_key"] == "return sum(xs)"
    )

    r2 = client.post(
        "/api/v1/assessments/authoring",
        headers=admin_headers,
        json={
            "identifier": f"beta-design-{uid}",
            "title": "Beta Go Systems",
            "description": f"Distributed consensus. [{uid}]",
            "assessment_type": "SYSTEM_DESIGN",
            "difficulty": "ADVANCED",
            "duration_minutes": 60,
            "tasks": [
                _sample_task_payload(
                    identifier="go-task-1", order_index=0, competency_id=comp_go.id
                )
            ],
        },
    )
    assert r2.status_code == status.HTTP_201_CREATED
    d2 = r2.json()

    # List scoped to this test's unique token + X-Total-Count + deterministic ordering + filters
    list_resp = client.get(
        f"/api/v1/assessments/authoring?search={uid}&limit=1&offset=0",
        headers=admin_headers,
    )
    assert list_resp.status_code == status.HTTP_200_OK
    assert list_resp.headers["X-Total-Count"] == "2"
    assert len(list_resp.json()) == 1
    assert list_resp.json()[0]["identifier"] == f"alpha-coding-{uid}"

    skill_filtered = client.get(
        f"/api/v1/assessments/authoring?skill_id={skill_py.id}",
        headers=admin_headers,
    )
    assert skill_filtered.status_code == status.HTTP_200_OK
    assert skill_filtered.headers["X-Total-Count"] == "1"
    assert skill_filtered.json()[0]["id"] == d1["id"]

    search_filtered = client.get(
        "/api/v1/assessments/authoring?search=CONSENSUS",
        headers=admin_headers,
    )
    assert search_filtered.status_code == status.HTTP_200_OK
    assert search_filtered.headers["X-Total-Count"] == "1"
    assert search_filtered.json()[0]["id"] == d2["id"]

    # Detail
    detail_resp = client.get(
        f"/api/v1/assessments/authoring/{d1['id']}", headers=admin_headers
    )
    assert detail_resp.status_code == status.HTTP_200_OK
    assert detail_resp.json()["id"] == d1["id"]

    # 404 on missing definition_id / task_id across all applicable routes
    missing_id = uuid.uuid4()
    missing_task_id = uuid.uuid4()
    missing_calls = [
        client.get(
            f"/api/v1/assessments/authoring/{missing_id}", headers=admin_headers
        ),
        client.patch(
            f"/api/v1/assessments/authoring/{missing_id}",
            headers=admin_headers,
            json={"title": "Missing"},
        ),
        client.post(
            f"/api/v1/assessments/authoring/{missing_id}/revisions",
            headers=admin_headers,
        ),
        client.post(
            f"/api/v1/assessments/authoring/{missing_id}/publish",
            headers=admin_headers,
        ),
        client.post(
            f"/api/v1/assessments/authoring/{missing_id}/deprecate",
            headers=admin_headers,
        ),
        client.post(
            f"/api/v1/assessments/authoring/{missing_id}/tasks",
            headers=admin_headers,
            json=_sample_task_payload(identifier="missing-t", order_index=0),
        ),
        client.put(
            f"/api/v1/assessments/authoring/{missing_id}/tasks/order",
            headers=admin_headers,
            json={"task_ids": [str(missing_task_id)]},
        ),
        client.patch(
            f"/api/v1/assessments/authoring/tasks/{missing_task_id}",
            headers=admin_headers,
            json={"title": "Missing Task"},
        ),
        client.delete(
            f"/api/v1/assessments/authoring/tasks/{missing_task_id}",
            headers=admin_headers,
        ),
        client.put(
            f"/api/v1/assessments/authoring/tasks/{missing_task_id}/rubric",
            headers=admin_headers,
            json=_sample_rubric_payload(),
        ),
    ]
    for resp in missing_calls:
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    # No DELETE endpoint for definitions
    assert (
        client.delete(
            f"/api/v1/assessments/authoring/{d1['id']}", headers=admin_headers
        ).status_code
        == status.HTTP_405_METHOD_NOT_ALLOWED
    )

    # PATCH partial update + nullable duration_minutes clearing
    patch_ok = client.patch(
        f"/api/v1/assessments/authoring/{d1['id']}",
        headers=admin_headers,
        json={"title": "Alpha Python v1 Updated", "duration_minutes": None},
    )
    assert patch_ok.status_code == status.HTTP_200_OK
    assert patch_ok.json()["title"] == "Alpha Python v1 Updated"
    assert patch_ok.json()["description"] == f"Asyncio and generators. [{uid}]"
    assert patch_ok.json()["duration_minutes"] is None

    # PATCH explicit null on non-nullable field & whitespace -> 422
    for bad_patch in ({"title": None}, {"description": "   "}, {"difficulty": None}):
        bad_resp = client.patch(
            f"/api/v1/assessments/authoring/{d1['id']}",
            headers=admin_headers,
            json=bad_patch,
        )
        assert bad_resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


def test_task_crud_reorder_conflicts_and_rubric_authoring(
    client: TestClient, db: Session
) -> None:
    _, admin_headers = _create_user_with_headers(
        client, db, role="admin", prefix="admin"
    )
    _skill, comp = _seed_skill_and_competency(
        db, skill_name="TypeScript", comp_identifier="comp-ts-api"
    )

    create_def = client.post(
        "/api/v1/assessments/authoring",
        headers=admin_headers,
        json={
            "identifier": "ts-authoring",
            "title": "TypeScript Authoring",
            "description": "Type system tasks.",
            "assessment_type": "PRACTICAL_CODING",
            "difficulty": "INTERMEDIATE",
        },
    )
    assert create_def.status_code == status.HTTP_201_CREATED
    def_id = create_def.json()["id"]

    # Add two tasks
    t1_resp = client.post(
        f"/api/v1/assessments/authoring/{def_id}/tasks",
        headers=admin_headers,
        json=_sample_task_payload(
            identifier="t1", order_index=0, competency_id=comp.id, with_rubric=False
        ),
    )
    assert t1_resp.status_code == status.HTTP_201_CREATED
    t1 = t1_resp.json()

    t2_resp = client.post(
        f"/api/v1/assessments/authoring/{def_id}/tasks",
        headers=admin_headers,
        json=_sample_task_payload(
            identifier="t2", order_index=1, competency_id=comp.id, with_rubric=True
        ),
    )
    assert t2_resp.status_code == status.HTTP_201_CREATED
    t2 = t2_resp.json()

    # Duplicate identifier / order_index -> 409
    assert (
        client.post(
            f"/api/v1/assessments/authoring/{def_id}/tasks",
            headers=admin_headers,
            json=_sample_task_payload(identifier="t1", order_index=2),
        ).status_code
        == status.HTTP_409_CONFLICT
    )
    assert (
        client.post(
            f"/api/v1/assessments/authoring/{def_id}/tasks",
            headers=admin_headers,
            json=_sample_task_payload(identifier="t3", order_index=1),
        ).status_code
        == status.HTTP_409_CONFLICT
    )

    # Reorder tasks: [t2, t1]
    reorder_bad = client.put(
        f"/api/v1/assessments/authoring/{def_id}/tasks/order",
        headers=admin_headers,
        json={"task_ids": [t1["id"]]},
    )
    assert reorder_bad.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    reorder_ok = client.put(
        f"/api/v1/assessments/authoring/{def_id}/tasks/order",
        headers=admin_headers,
        json={"task_ids": [t2["id"], t1["id"]]},
    )
    assert reorder_ok.status_code == status.HTTP_200_OK
    assert [(t["identifier"], t["order_index"]) for t in reorder_ok.json()] == [
        ("t2", 0),
        ("t1", 1),
    ]

    # Update task & clear competency_id
    patch_task = client.patch(
        f"/api/v1/assessments/authoring/tasks/{t1['id']}",
        headers=admin_headers,
        json={"title": "Task t1 Updated", "competency_id": None},
    )
    assert patch_task.status_code == status.HTTP_200_OK
    assert patch_task.json()["title"] == "Task t1 Updated"
    assert patch_task.json()["competency_id"] is None

    # Rubric create & replace + validation
    bad_rubric = client.put(
        f"/api/v1/assessments/authoring/tasks/{t1['id']}/rubric",
        headers=admin_headers,
        json={"evaluation_mode": "AUTOMATED", "criteria": [], "extra_field": 1},
    )
    assert bad_rubric.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    put_rubric = client.put(
        f"/api/v1/assessments/authoring/tasks/{t1['id']}/rubric",
        headers=admin_headers,
        json=_sample_rubric_payload("RUBRIC_SEMI_AUTOMATED"),
    )
    assert put_rubric.status_code == status.HTTP_200_OK
    assert put_rubric.json()["evaluation_mode"] == "RUBRIC_SEMI_AUTOMATED"

    # Delete draft task -> 204, then 404 on second delete
    del_resp = client.delete(
        f"/api/v1/assessments/authoring/tasks/{t2['id']}", headers=admin_headers
    )
    assert del_resp.status_code == status.HTTP_204_NO_CONTENT
    assert (
        client.delete(
            f"/api/v1/assessments/authoring/tasks/{t2['id']}", headers=admin_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )


def test_lifecycle_immutability_candidate_isolation_and_attempt_preservation(
    client: TestClient, db: Session
) -> None:
    _, admin_headers = _create_user_with_headers(
        client, db, role="admin", prefix="admin"
    )
    candidate, cand_headers = _create_user_with_headers(
        client, db, role="candidate", prefix="cand"
    )
    _skill, comp = _seed_skill_and_competency(
        db, skill_name="Rust", comp_identifier="comp-rust-api"
    )

    # Create draft without tasks -> publish fails with 422
    draft_resp = client.post(
        "/api/v1/assessments/authoring",
        headers=admin_headers,
        json={
            "identifier": "rust-lifecycle",
            "title": "Rust Lifecycle v1",
            "description": "Ownership and lifetimes.",
            "assessment_type": "PRACTICAL_CODING",
            "difficulty": "INTERMEDIATE",
        },
    )
    assert draft_resp.status_code == status.HTTP_201_CREATED
    v1_id = draft_resp.json()["id"]

    assert (
        client.post(
            f"/api/v1/assessments/authoring/{v1_id}/publish", headers=admin_headers
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )

    # Cannot deprecate DRAFT -> 422
    assert (
        client.post(
            f"/api/v1/assessments/authoring/{v1_id}/deprecate", headers=admin_headers
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )

    # Add task with rubric & publish (idempotent)
    task_resp = client.post(
        f"/api/v1/assessments/authoring/{v1_id}/tasks",
        headers=admin_headers,
        json=_sample_task_payload(
            identifier="rust-t1", order_index=0, competency_id=comp.id
        ),
    )
    assert task_resp.status_code == status.HTTP_201_CREATED
    v1_task_id = task_resp.json()["id"]

    pub_1 = client.post(
        f"/api/v1/assessments/authoring/{v1_id}/publish", headers=admin_headers
    )
    assert pub_1.status_code == status.HTTP_200_OK
    assert pub_1.json()["status"] == "PUBLISHED"

    pub_2 = client.post(
        f"/api/v1/assessments/authoring/{v1_id}/publish", headers=admin_headers
    )
    assert pub_2.status_code == status.HTTP_200_OK
    assert pub_2.json()["status"] == "PUBLISHED"

    # Candidate-facing API exposes only allowlisted fields (no hidden_solution, internal_author_notes, or rubrics)
    cand_detail = client.get(f"/api/v1/assessments/{v1_id}", headers=cand_headers)
    assert cand_detail.status_code == status.HTTP_200_OK
    cand_task = cand_detail.json()["tasks"][0]
    assert "hidden_solution" not in cand_task["payload"]
    assert "internal_author_notes" not in cand_task["task_metadata"]
    assert "rubric" not in cand_task

    # Immutability on PUBLISHED -> 409
    assert (
        client.patch(
            f"/api/v1/assessments/authoring/{v1_id}",
            headers=admin_headers,
            json={"title": "Mutate Published"},
        ).status_code
        == status.HTTP_409_CONFLICT
    )
    assert (
        client.post(
            f"/api/v1/assessments/authoring/{v1_id}/tasks",
            headers=admin_headers,
            json=_sample_task_payload(identifier="t-extra", order_index=1),
        ).status_code
        == status.HTTP_409_CONFLICT
    )
    assert (
        client.patch(
            f"/api/v1/assessments/authoring/tasks/{v1_task_id}",
            headers=admin_headers,
            json={"title": "Mutate Task"},
        ).status_code
        == status.HTTP_409_CONFLICT
    )
    assert (
        client.delete(
            f"/api/v1/assessments/authoring/tasks/{v1_task_id}", headers=admin_headers
        ).status_code
        == status.HTTP_409_CONFLICT
    )
    assert (
        client.put(
            f"/api/v1/assessments/authoring/tasks/{v1_task_id}/rubric",
            headers=admin_headers,
            json=_sample_rubric_payload(),
        ).status_code
        == status.HTTP_409_CONFLICT
    )

    # Record an existing attempt & evaluation snapshot on v1
    attempt = AssessmentAttempt(
        user_id=candidate.id,
        assessment_definition_id=uuid.UUID(v1_id),
        status=AttemptStatus.SUBMITTED,
        attempt_number=1,
    )
    db.add(attempt)
    db.flush()
    submission = TaskSubmission(
        attempt_id=attempt.id,
        task_id=uuid.UUID(v1_task_id),
        assessment_definition_id=uuid.UUID(v1_id),
        submission_payload={"code": "def solve(xs): return sum(xs)"},
    )
    db.add(submission)
    db.flush()
    eval_run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=uuid.UUID(v1_id),
        status=EvaluationRunStatus.COMPLETED,
        evaluator_name="test-eval",
        evaluator_version="1.0",
        rubric_snapshot_hash="a" * 64,
        submission_snapshot_hash="b" * 64,
    )
    db.add(eval_run)
    db.flush()
    task_eval = TaskEvaluation(
        evaluation_run_id=eval_run.id,
        attempt_id=attempt.id,
        task_id=uuid.UUID(v1_task_id),
        assessment_definition_id=uuid.UUID(v1_id),
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        task_payload_snapshot={"language": "python"},
        rubric_criteria_snapshot=[{"criterion_id": "correctness"}],
        rubric_metadata_snapshot={"hidden_tests": ["assert solve([]) == 0"]},
        submission_payload_snapshot={"code": "def solve(xs): return sum(xs)"},
        evaluator_version="1.0",
    )
    db.add(task_eval)
    db.commit()

    # Clone into v2 DRAFT -> v2 is mutable, v1 & historical attempt/snapshot remain untouched
    rev_resp = client.post(
        f"/api/v1/assessments/authoring/{v1_id}/revisions", headers=admin_headers
    )
    assert rev_resp.status_code == status.HTTP_201_CREATED
    v2 = rev_resp.json()
    assert v2["version"] == 2
    assert v2["status"] == "DRAFT"

    # Candidate still only sees v1, not v2 DRAFT
    cand_list = client.get("/api/v1/assessments", headers=cand_headers)
    assert cand_list.status_code == status.HTTP_200_OK
    matching = [a for a in cand_list.json() if a["identifier"] == "rust-lifecycle"]
    assert len(matching) == 1 and matching[0]["version"] == 1
    assert (
        client.get(f"/api/v1/assessments/{v2['id']}", headers=cand_headers).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # Deprecate v1 -> 200, then publishing deprecated v1 -> 409
    dep_resp = client.post(
        f"/api/v1/assessments/authoring/{v1_id}/deprecate", headers=admin_headers
    )
    assert dep_resp.status_code == status.HTTP_200_OK
    assert dep_resp.json()["status"] == "DEPRECATED"

    assert (
        client.post(
            f"/api/v1/assessments/authoring/{v1_id}/publish", headers=admin_headers
        ).status_code
        == status.HTTP_409_CONFLICT
    )

    # Historical TaskEvaluation snapshot remains intact
    db.expire_all()
    persisted_eval = db.get(TaskEvaluation, task_eval.id)
    assert persisted_eval is not None
    assert persisted_eval.rubric_criteria_snapshot == [{"criterion_id": "correctness"}]
    assert persisted_eval.rubric_metadata_snapshot == {
        "hidden_tests": ["assert solve([]) == 0"]
    }


def test_api_rejects_incompatible_task_rubric_with_422(
    client: TestClient, db: Session
) -> None:
    _, admin_headers = _create_user_with_headers(
        client, db, role="admin", prefix="admin"
    )
    resp = client.post(
        "/api/v1/assessments/authoring",
        headers=admin_headers,
        json={
            "identifier": f"compat-api-{uuid.uuid4().hex[:8]}",
            "title": "Incompatible Task Rubric",
            "description": "Should return 422.",
            "assessment_type": "PRACTICAL_CODING",
            "difficulty": "BEGINNER",
            "tasks": [
                {
                    "identifier": "coding-auto",
                    "order_index": 0,
                    "title": "Coding Auto",
                    "task_type": "CODING",
                    "prompt": "Solve",
                    "payload": {},
                    "task_metadata": {},
                    "rubric": _sample_rubric_payload("AUTOMATED"),
                }
            ],
        },
    )
    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
