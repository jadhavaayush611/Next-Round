import threading
import uuid
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.security import get_password_hash
from app.db.session import Base, get_db
from app.models.learning_content import ContentStatus, LearningDifficulty
from app.models.practice import (
    PracticeItem,
    PracticeQuestionType,
    PracticeSessionItem,
)
from app.models.taxonomy import LearningObjective, Subject, Topic
from app.models.user import User
from app.services.practice_authoring_service import (
    PracticeAuthoringConflictError,
    PracticeAuthoringService,
)
from main import app
from tests.postgres_harness import PostgresSchemaHarness


@pytest.fixture
def authoring_env(
    tmp_path: Path,
) -> Generator[tuple[TestClient, Session], None, None]:
    """Isolated file-backed SQLite engine with real commits/rollbacks and FK enforcement."""
    db_file = tmp_path / "practice_authoring_test.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _set_fk_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = session_local()

    def override_get_db() -> Generator[Session, None, None]:
        req_db = session_local()
        try:
            yield req_db
        finally:
            req_db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as client:
            yield client, db
    finally:
        app.dependency_overrides.clear()
        db.close()
        engine.dispose()


def _create_user_with_headers(
    client: TestClient,
    db: Session,
    *,
    role: str,
    prefix: str,
) -> tuple[User, dict[str, str]]:
    uid = uuid.uuid4().hex[:8]
    email = f"{prefix}_{uid}@nextround.in"
    user = User(
        email=email,
        hashed_password=get_password_hash("StrongPassword123!"),
        name=f"User {uid}",
        role=role,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    resp = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "StrongPassword123!"},
    )
    assert resp.status_code == status.HTTP_200_OK, resp.text
    return user, {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _seed_taxonomy(db: Session) -> dict[str, object]:
    uid = uuid.uuid4().hex[:8]
    subj = Subject(identifier=f"subj-{uid}", name="Systems", description="Systems")
    db.add(subj)
    db.flush()

    topic = Topic(
        subject_id=subj.id,
        identifier=f"topic-{uid}",
        name="Concurrency",
        description="Concurrency",
        order_index=0,
    )
    other_topic = Topic(
        subject_id=subj.id,
        identifier=f"other-topic-{uid}",
        name="Storage",
        description="Storage",
        order_index=1,
    )
    db.add_all([topic, other_topic])
    db.flush()

    lo = LearningObjective(
        topic_id=topic.id,
        identifier=f"lo-{uid}",
        title="Mutexes",
        description="Mutexes",
    )
    other_lo = LearningObjective(
        topic_id=other_topic.id,
        identifier=f"other-lo-{uid}",
        title="B-Trees",
        description="B-Trees",
    )
    db.add_all([lo, other_lo])
    db.commit()
    return {
        "subj": subj,
        "topic": topic,
        "other_topic": other_topic,
        "lo": lo,
        "other_lo": other_lo,
    }


def _valid_mcq_body(
    topic_id: uuid.UUID, lo_id: uuid.UUID, ident: str
) -> dict[str, object]:
    return {
        "identifier": ident,
        "topic_id": str(topic_id),
        "learning_objective_id": str(lo_id),
        "question_type": "MCQ",
        "title": "Mutex Ownership",
        "prompt_markdown": "Who may unlock a standard mutex?",
        "hint_markdown": "Think about ownership.",
        "difficulty": "INTERMEDIATE",
        "estimated_minutes": 3,
        "candidate_payload": {
            "choices": [
                {"id": "a", "text": "The locking thread"},
                {"id": "b", "text": "Any thread"},
            ],
            "multi_select": False,
        },
        "evaluator_config": {
            "correct_option_ids": ["a"],
            "reveal_explanation_on_submit": True,
        },
        "explanation_markdown": "Standard mutexes enforce thread ownership.",
    }


# ==============================================================================
# 1. Authorization Tests
# ==============================================================================


def test_authoring_endpoints_require_admin_role(
    authoring_env: tuple[TestClient, Session],
) -> None:
    client, db = authoring_env
    _, cand_headers = _create_user_with_headers(client, db, role="user", prefix="cand")
    _, rev_headers = _create_user_with_headers(
        client, db, role="reviewer", prefix="rev"
    )
    tax = _seed_taxonomy(db)
    topic: Topic = tax["topic"]  # type: ignore[assignment]
    lo: LearningObjective = tax["lo"]  # type: ignore[assignment]
    fake_id = uuid.uuid4()
    body = _valid_mcq_body(topic.id, lo.id, "auth-check-item")

    calls = [
        ("POST", "/api/v1/practice/authoring/items", body),
        ("GET", "/api/v1/practice/authoring/items", None),
        ("GET", f"/api/v1/practice/authoring/items/{fake_id}", None),
        ("PATCH", f"/api/v1/practice/authoring/items/{fake_id}", {"title": "New"}),
        ("POST", f"/api/v1/practice/authoring/items/{fake_id}/revise", None),
        ("POST", f"/api/v1/practice/authoring/items/{fake_id}/publish", None),
        ("POST", f"/api/v1/practice/authoring/items/{fake_id}/archive", None),
    ]
    for method, url, payload in calls:
        assert (
            client.request(method, url, json=payload).status_code
            == status.HTTP_401_UNAUTHORIZED
        )
        assert (
            client.request(method, url, json=payload, headers=cand_headers).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            client.request(method, url, json=payload, headers=rev_headers).status_code
            == status.HTTP_403_FORBIDDEN
        )


# ==============================================================================
# 2. Authoring, Validation & Question Types
# ==============================================================================


def test_authoring_create_all_types_and_validation_errors(
    authoring_env: tuple[TestClient, Session],
) -> None:
    client, db = authoring_env
    _, admin_headers = _create_user_with_headers(client, db, role="admin", prefix="adm")
    tax = _seed_taxonomy(db)
    topic: Topic = tax["topic"]  # type: ignore[assignment]
    lo: LearningObjective = tax["lo"]  # type: ignore[assignment]
    other_lo: LearningObjective = tax["other_lo"]  # type: ignore[assignment]

    # 1. Create MCQ, NUMERICAL, SELF_ASSESSED drafts
    r_mcq = client.post(
        "/api/v1/practice/authoring/items",
        json=_valid_mcq_body(topic.id, lo.id, "auth-mcq-1"),
        headers=admin_headers,
    )
    assert r_mcq.status_code == status.HTTP_201_CREATED, r_mcq.text
    assert r_mcq.json()["version"] == 1
    assert r_mcq.json()["status"] == "DRAFT"
    assert r_mcq.json()["evaluator_config"]["correct_option_ids"] == ["a"]

    r_num = client.post(
        "/api/v1/practice/authoring/items",
        json={
            "identifier": "auth-num-1",
            "topic_id": str(topic.id),
            "question_type": "NUMERICAL",
            "title": "Throughput",
            "prompt_markdown": "Compute ops/sec.",
            "difficulty": "BEGINNER",
            "candidate_payload": {"unit": "ops/s", "expected_precision": 2},
            "evaluator_config": {
                "expected_value": "500.00",
                "tolerance_abs": "0.5",
                "unit": "ops/s",
            },
        },
        headers=admin_headers,
    )
    assert r_num.status_code == status.HTTP_201_CREATED, r_num.text

    r_self = client.post(
        "/api/v1/practice/authoring/items",
        json={
            "identifier": "auth-self-1",
            "topic_id": str(topic.id),
            "question_type": "SELF_ASSESSED",
            "title": "Deadlock Proof",
            "prompt_markdown": "Explain Coffman conditions.",
            "difficulty": "ADVANCED",
            "candidate_payload": {"instructions": "List all 4 conditions."},
            "evaluator_config": {
                "reference_solution_markdown": "Mutual exclusion, hold & wait, no preemption, circular wait.",
                "reveal_reference_after_submit": True,
            },
        },
        headers=admin_headers,
    )
    assert r_self.status_code == status.HTTP_201_CREATED, r_self.text

    # Duplicate v1 identifier rejected (409)
    r_dup = client.post(
        "/api/v1/practice/authoring/items",
        json=_valid_mcq_body(topic.id, lo.id, "auth-mcq-1"),
        headers=admin_headers,
    )
    assert r_dup.status_code == status.HTTP_409_CONFLICT

    # Invalid taxonomy: LO from different topic rejected (422)
    bad_tax = _valid_mcq_body(topic.id, other_lo.id, "bad-tax-1")
    assert (
        client.post(
            "/api/v1/practice/authoring/items", json=bad_tax, headers=admin_headers
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )

    # Malformed evaluator config & leaked private key in candidate_payload rejected (422)
    bad_key = _valid_mcq_body(topic.id, lo.id, "bad-key-1")
    bad_key["evaluator_config"] = {"correct_option_ids": ["nonexistent"]}
    assert (
        client.post(
            "/api/v1/practice/authoring/items", json=bad_key, headers=admin_headers
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )

    leak_cand = _valid_mcq_body(topic.id, lo.id, "leak-cand-1")
    leak_cand["candidate_payload"] = {
        "choices": [{"id": "a", "text": "A"}],
        "correct_option_ids": ["a"],
    }
    assert (
        client.post(
            "/api/v1/practice/authoring/items", json=leak_cand, headers=admin_headers
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )

    # Numerical negative tolerance rejected (422)
    assert (
        client.post(
            "/api/v1/practice/authoring/items",
            json={
                "identifier": "bad-num-1",
                "topic_id": str(topic.id),
                "question_type": "NUMERICAL",
                "title": "Bad Num",
                "prompt_markdown": "Prompt",
                "difficulty": "BEGINNER",
                "candidate_payload": {},
                "evaluator_config": {"expected_value": "10", "tolerance_abs": "-1"},
            },
            headers=admin_headers,
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )


# ==============================================================================
# 3. Lifecycle, Versioning, Session Pinning & Immutability
# ==============================================================================


def test_lifecycle_versioning_and_pinned_session_preservation(
    authoring_env: tuple[TestClient, Session],
) -> None:
    client, db = authoring_env
    _, admin_headers = _create_user_with_headers(
        client, db, role="admin", prefix="adm_lc"
    )
    _, cand_headers = _create_user_with_headers(
        client, db, role="user", prefix="cand_lc"
    )
    tax = _seed_taxonomy(db)
    topic: Topic = tax["topic"]  # type: ignore[assignment]
    lo: LearningObjective = tax["lo"]  # type: ignore[assignment]

    # Create & edit DRAFT v1
    v1_resp = client.post(
        "/api/v1/practice/authoring/items",
        json=_valid_mcq_body(topic.id, lo.id, "lc-item"),
        headers=admin_headers,
    )
    v1_id = v1_resp.json()["id"]

    # Cannot revise or archive a DRAFT
    assert (
        client.post(
            f"/api/v1/practice/authoring/items/{v1_id}/revise", headers=admin_headers
        ).status_code
        == status.HTTP_409_CONFLICT
    )
    assert (
        client.post(
            f"/api/v1/practice/authoring/items/{v1_id}/archive", headers=admin_headers
        ).status_code
        == status.HTTP_409_CONFLICT
    )

    patch_resp = client.patch(
        f"/api/v1/practice/authoring/items/{v1_id}",
        json={"title": "Mutex Ownership v1 Edited"},
        headers=admin_headers,
    )
    assert patch_resp.status_code == status.HTTP_200_OK
    assert patch_resp.json()["title"] == "Mutex Ownership v1 Edited"

    # Publish v1
    pub_v1 = client.post(
        f"/api/v1/practice/authoring/items/{v1_id}/publish", headers=admin_headers
    )
    assert pub_v1.status_code == status.HTTP_200_OK
    assert pub_v1.json()["status"] == "PUBLISHED"
    assert pub_v1.json()["published_at"] is not None

    # Cannot edit or re-publish PUBLISHED v1
    assert (
        client.patch(
            f"/api/v1/practice/authoring/items/{v1_id}",
            json={"title": "Illegal Edit"},
            headers=admin_headers,
        ).status_code
        == status.HTTP_409_CONFLICT
    )
    assert (
        client.post(
            f"/api/v1/practice/authoring/items/{v1_id}/publish", headers=admin_headers
        ).status_code
        == status.HTTP_409_CONFLICT
    )

    # Candidate starts a session pinning v1
    sess_resp = client.post(
        "/api/v1/practice/sessions",
        json={"practice_item_ids": [v1_id]},
        headers=cand_headers,
    )
    assert sess_resp.status_code == status.HTTP_201_CREATED
    sess_id = sess_resp.json()["id"]

    # Revise v1 -> creates DRAFT v2; v1 stays PUBLISHED and untouched
    rev_resp = client.post(
        f"/api/v1/practice/authoring/items/{v1_id}/revise", headers=admin_headers
    )
    assert rev_resp.status_code == status.HTTP_201_CREATED
    v2 = rev_resp.json()
    v2_id = v2["id"]
    assert v2["version"] == 2
    assert v2["status"] == "DRAFT"
    assert v2["published_at"] is None
    assert v2["evaluator_config"]["correct_option_ids"] == ["a"]

    # Edit v2 answer key to ["b"] and publish v2
    client.patch(
        f"/api/v1/practice/authoring/items/{v2_id}",
        json={
            "title": "Mutex Ownership v2",
            "evaluator_config": {
                "correct_option_ids": ["b"],
                "reveal_explanation_on_submit": True,
            },
        },
        headers=admin_headers,
    )
    assert (
        client.post(
            f"/api/v1/practice/authoring/items/{v2_id}/publish", headers=admin_headers
        ).status_code
        == status.HTTP_200_OK
    )

    # Candidate discovery selects latest PUBLISHED (v2), never leaks evaluator_config
    disc_resp = client.get(
        f"/api/v1/practice/items?topic_id={topic.id}", headers=cand_headers
    )
    assert disc_resp.status_code == status.HTTP_200_OK
    assert disc_resp.json()["total"] == 1
    assert disc_resp.json()["items"][0]["id"] == v2_id
    assert "evaluator_config" not in disc_resp.text

    # Archive v1 -> succeeds, cannot archive again (409), cannot edit (409)
    arch_resp = client.post(
        f"/api/v1/practice/authoring/items/{v1_id}/archive", headers=admin_headers
    )
    assert arch_resp.status_code == status.HTTP_200_OK
    assert arch_resp.json()["status"] == "ARCHIVED"
    assert (
        client.post(
            f"/api/v1/practice/authoring/items/{v1_id}/archive", headers=admin_headers
        ).status_code
        == status.HTTP_409_CONFLICT
    )

    # Pinned session on v1 STILL retains v1 and grades against v1's answer key ["a"]!
    pinned_rows = (
        db.execute(
            select(PracticeSessionItem).where(
                PracticeSessionItem.session_id == uuid.UUID(sess_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(pinned_rows) == 1
    assert str(pinned_rows[0].practice_item_id) == v1_id

    sub_resp = client.post(
        f"/api/v1/practice/sessions/{sess_id}/items/{v1_id}/attempts",
        json={"response_payload": {"selected_option_ids": ["a"]}},
        headers=cand_headers,
    )
    assert sub_resp.status_code == status.HTTP_201_CREATED
    assert sub_resp.json()["attempt"]["evaluation"]["outcome"] == "CORRECT"

    # Tampered content_hash fails publish (422)
    draft3 = client.post(
        "/api/v1/practice/authoring/items",
        json=_valid_mcq_body(topic.id, lo.id, "tamper-item"),
        headers=admin_headers,
    ).json()
    db_item = db.get(PracticeItem, uuid.UUID(draft3["id"]))
    assert db_item is not None
    db_item.content_hash = "0" * 64
    db.commit()
    assert (
        client.post(
            f"/api/v1/practice/authoring/items/{draft3['id']}/publish",
            headers=admin_headers,
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )


# ==============================================================================
# 4. Live PostgreSQL Versioning & Lifecycle Concurrency
# ==============================================================================


def test_authoring_postgres_concurrent_revisions_and_publish(
    postgres_url: str,
) -> None:
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_prac_auth_")
    try:
        session_factory = harness.setup(use_alembic=True)
        with session_factory() as db:
            uid = uuid.uuid4().hex[:8]
            admin = User(
                email=f"pg_adm_{uid}@nextround.in",
                name="PG Admin",
                hashed_password="pwd",
                role="admin",
                is_active=True,
            )
            db.add(admin)
            db.flush()
            tax = _seed_taxonomy(db)
            topic: Topic = tax["topic"]  # type: ignore[assignment]
            lo: LearningObjective = tax["lo"]  # type: ignore[assignment]

            svc = PracticeAuthoringService(db)
            v1 = svc.create_draft_item(
                identifier=f"pg-auth-{uid}",
                topic_id=topic.id,
                learning_objective_id=lo.id,
                question_type=PracticeQuestionType.MCQ,
                title="PG Item",
                prompt_markdown="Select A.",
                hint_markdown=None,
                difficulty=LearningDifficulty.BEGINNER,
                estimated_minutes=2,
                candidate_payload={
                    "choices": [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
                    "multi_select": False,
                },
                evaluator_config={"correct_option_ids": ["a"]},
                explanation_markdown=None,
                author=admin,
            )
            svc.publish_item(v1.id)

            draft_for_pub = svc.create_draft_item(
                identifier=f"pg-pub-{uid}",
                topic_id=topic.id,
                learning_objective_id=lo.id,
                question_type=PracticeQuestionType.MCQ,
                title="PG Pub Race",
                prompt_markdown="Select A.",
                hint_markdown=None,
                difficulty=LearningDifficulty.BEGINNER,
                estimated_minutes=2,
                candidate_payload={
                    "choices": [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
                    "multi_select": False,
                },
                evaluator_config={"correct_option_ids": ["a"]},
                explanation_markdown=None,
                author=admin,
            )
            admin_id = admin.id
            v1_id = v1.id
            pub_race_id = draft_for_pub.id

        # 1. Concurrent revisions allocate unique sequential versions [2, 3, 4, 5]
        barrier1 = threading.Barrier(4)

        def _revise_worker(_idx: int) -> int:
            with session_factory() as wdb:
                w_admin = wdb.get(User, admin_id)
                assert w_admin is not None
                barrier1.wait()
                rev = PracticeAuthoringService(wdb).revise_item(v1_id, author=w_admin)
                return rev.version

        with ThreadPoolExecutor(max_workers=4) as pool:
            versions = list(pool.map(_revise_worker, range(4)))

        assert sorted(versions) == [2, 3, 4, 5]

        # 2. Concurrent publish on same DRAFT: 1 succeeds, others conflict cleanly
        barrier2 = threading.Barrier(3)

        def _publish_worker(_idx: int) -> str:
            with session_factory() as wdb:
                barrier2.wait()
                try:
                    PracticeAuthoringService(wdb).publish_item(pub_race_id)
                    return "published"
                except PracticeAuthoringConflictError:
                    return "conflict"

        with ThreadPoolExecutor(max_workers=3) as pool:
            outcomes = list(pool.map(_publish_worker, range(3)))

        assert outcomes.count("published") == 1
        assert outcomes.count("conflict") == 2
    finally:
        harness.teardown()


# ==============================================================================
# 5. Stage 6 Hardening Tests (Size Caps, Self-Assessed, Rollback, Superseded)
# ==============================================================================


def test_authoring_payload_size_caps_and_self_assessed_validation(
    authoring_env: tuple[TestClient, Session],
) -> None:
    client, db = authoring_env
    _, admin_headers = _create_user_with_headers(
        client, db, role="admin", prefix="adm_s6"
    )
    tax = _seed_taxonomy(db)
    topic: Topic = tax["topic"]  # type: ignore[assignment]

    # Invalid SELF_ASSESSED evaluator_config cases (unknown key, bad bool, non-str ref, leak)
    bad_self_cases = [
        ({"instructions": "Trace"}, {"expected_value": "42"}),
        ({"instructions": "Trace"}, {"reveal_reference_after_submit": "yes"}),
        ({"instructions": "Trace"}, {"reference_solution_markdown": 123}),
        (
            {"instructions": "Trace", "reference_solution_markdown": "secret"},
            {"reveal_reference_after_submit": False},
        ),
    ]
    for idx, (cand_p, eval_c) in enumerate(bad_self_cases):
        resp = client.post(
            "/api/v1/practice/authoring/items",
            json={
                "identifier": f"s6-bad-self-{idx}",
                "topic_id": str(topic.id),
                "question_type": "SELF_ASSESSED",
                "title": "Self Assessed Bad",
                "prompt_markdown": "Explain.",
                "difficulty": "BEGINNER",
                "candidate_payload": cand_p,
                "evaluator_config": eval_c,
            },
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # Boundary-valid evaluator_config (just under 64 KB) succeeds
    ok_ref = "x" * (60 * 1024)
    r_ok = client.post(
        "/api/v1/practice/authoring/items",
        json={
            "identifier": "s6-size-ok",
            "topic_id": str(topic.id),
            "question_type": "SELF_ASSESSED",
            "title": "Size Boundary OK",
            "prompt_markdown": "Explain.",
            "difficulty": "BEGINNER",
            "candidate_payload": {"instructions": "Follow prompts."},
            "evaluator_config": {
                "reference_solution_markdown": ok_ref,
                "reveal_reference_after_submit": False,
            },
        },
        headers=admin_headers,
    )
    assert r_ok.status_code == status.HTTP_201_CREATED, r_ok.text

    # Over-limit evaluator_config (> 64 KB) rejected (422)
    too_big_eval = "x" * (65 * 1024)
    r_big_eval = client.post(
        "/api/v1/practice/authoring/items",
        json={
            "identifier": "s6-size-eval-err",
            "topic_id": str(topic.id),
            "question_type": "SELF_ASSESSED",
            "title": "Eval Too Big",
            "prompt_markdown": "Explain.",
            "difficulty": "BEGINNER",
            "candidate_payload": {"instructions": "Follow prompts."},
            "evaluator_config": {
                "reference_solution_markdown": too_big_eval,
                "reveal_reference_after_submit": False,
            },
        },
        headers=admin_headers,
    )
    assert r_big_eval.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # Over-limit candidate_payload (> 64 KB) rejected (422)
    r_big_cand = client.post(
        "/api/v1/practice/authoring/items",
        json={
            "identifier": "s6-size-cand-err",
            "topic_id": str(topic.id),
            "question_type": "SELF_ASSESSED",
            "title": "Cand Too Big",
            "prompt_markdown": "Explain.",
            "difficulty": "BEGINNER",
            "candidate_payload": {"instructions": "y" * (65 * 1024)},
            "evaluator_config": {"reveal_reference_after_submit": False},
        },
        headers=admin_headers,
    )
    assert r_big_cand.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


def test_authoring_publish_and_revise_rollback_and_session_reuse(
    authoring_env: tuple[TestClient, Session],
) -> None:
    client, db = authoring_env
    admin, admin_headers = _create_user_with_headers(
        client, db, role="admin", prefix="adm_rb"
    )
    _, cand_headers = _create_user_with_headers(
        client, db, role="user", prefix="cand_rb"
    )
    tax = _seed_taxonomy(db)
    topic: Topic = tax["topic"]  # type: ignore[assignment]
    lo: LearningObjective = tax["lo"]  # type: ignore[assignment]

    svc = PracticeAuthoringService(db)
    v1 = svc.create_draft_item(
        identifier="rb-item",
        topic_id=topic.id,
        learning_objective_id=lo.id,
        question_type=PracticeQuestionType.MCQ,
        title="Rollback Item",
        prompt_markdown="Pick A.",
        hint_markdown=None,
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=2,
        candidate_payload={
            "choices": [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
            "multi_select": False,
        },
        evaluator_config={"correct_option_ids": ["a"]},
        explanation_markdown=None,
        author=admin,
    )

    # Simulate DB commit failure during publish_item -> rollback leaves DRAFT unchanged
    with (
        patch.object(db, "commit", side_effect=RuntimeError("publish commit fail")),
        pytest.raises(RuntimeError, match="publish commit fail"),
    ):
        svc.publish_item(v1.id)

    reloaded_v1 = svc.get_item(v1.id)
    assert reloaded_v1.status == ContentStatus.DRAFT
    assert reloaded_v1.published_at is None

    # Session remains reusable: publish v1 succeeds cleanly
    published_v1 = svc.publish_item(v1.id)
    assert published_v1.status == ContentStatus.PUBLISHED

    # Simulate DB failure during revise_item -> rollback leaves no v2 draft & v1 intact
    with (
        patch.object(
            svc.item_repo, "add_item", side_effect=RuntimeError("revise add fail")
        ),
        pytest.raises(RuntimeError, match="revise add fail"),
    ):
        svc.revise_item(v1.id, author=admin)

    count_rows = db.execute(
        select(func.count(PracticeItem.id)).where(PracticeItem.identifier == "rb-item")
    ).scalar_one()
    assert count_rows == 1
    assert svc.get_item(v1.id).status == ContentStatus.PUBLISHED

    # Publish v2 -> new session cannot explicitly pin superseded v1 (404), but can pin v2 (201)
    v2 = svc.revise_item(v1.id, author=admin)
    svc.publish_item(v2.id)

    r_superseded = client.post(
        "/api/v1/practice/sessions",
        json={"practice_item_ids": [str(v1.id)]},
        headers=cand_headers,
    )
    assert r_superseded.status_code == status.HTTP_404_NOT_FOUND

    r_latest = client.post(
        "/api/v1/practice/sessions",
        json={"practice_item_ids": [str(v2.id)]},
        headers=cand_headers,
    )
    assert r_latest.status_code == status.HTTP_201_CREATED
