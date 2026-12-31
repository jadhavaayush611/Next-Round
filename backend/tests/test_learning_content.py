import threading
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from app.core.security import get_password_hash
from app.db.seed_assessments import seed_assessment_catalog
from app.db.seed_learning_content import SEED_MATERIALS, seed_learning_content
from app.db.seed_skills import SEED_SKILLS
from app.db.seed_taxonomy import seed_taxonomy
from app.models.learning_content import (
    ExternalResourceType,
    LearningDifficulty,
    StudyMaterial,
    StudyMaterialType,
)
from app.models.skill import Skill
from app.models.taxonomy import EngineeringDiscipline, LearningObjective, Subject, Topic
from app.models.user import User
from app.schemas.learning_content import (
    MAX_STUDY_MATERIAL_BODY_BYTES,
    ExternalResourceCreate,
    ExternalResourceTopicLinkInput,
    StudyMaterialRevisionCreate,
)
from app.services.learning_content_service import (
    ContentConflictError,
    LearningContentService,
    compute_study_material_hash,
)


def _create_user_with_token(
    client: TestClient,
    db: Session,
    *,
    email: str,
    role: str = "user",
    name: str = "Learning User",
) -> tuple[User, dict[str, str]]:
    user = User(
        email=email,
        hashed_password=get_password_hash("StrongPassword123!"),
        name=name,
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


def _seed_all_foundations(db: Session) -> None:
    for entry in SEED_SKILLS:
        existing = db.execute(
            select(Skill).where(
                func.lower(Skill.canonical_name) == entry["canonical_name"].lower()
            )
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                Skill(
                    canonical_name=entry["canonical_name"],
                    category=entry["category"],
                    aliases=entry["aliases"],
                )
            )
    db.commit()
    seed_assessment_catalog(db)
    seed_taxonomy(db)


def test_migration_017_upgrade_downgrade_and_reupgrade(tmp_path: Path) -> None:
    backend_dir = Path(__file__).resolve().parent.parent
    alembic_cfg = Config(str(backend_dir / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "migrations"))

    test_db = tmp_path / "migration_017_test.db"
    sqlite_url = f"sqlite:///{test_db.as_posix()}"

    engine = create_engine(sqlite_url)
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

    with patch("app.config.settings.Settings.sqlalchemy_database_url", sqlite_url):
        command.upgrade(alembic_cfg, "016_create_taxonomy_tables")
        command.upgrade(alembic_cfg, "017_create_learning_content_tables")

        with engine.connect() as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                ).fetchall()
            }
            assert {
                "study_materials",
                "external_resources",
                "external_resource_topics",
            }.issubset(tables)

        command.downgrade(alembic_cfg, "016_create_taxonomy_tables")
        with engine.connect() as conn:
            tables_after = {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                ).fetchall()
            }
            assert "study_materials" not in tables_after
            assert "external_resources" not in tables_after
            assert "external_resource_topics" not in tables_after

        command.upgrade(alembic_cfg, "head")


def test_authorization_admin_only_authoring_preserves_reviewer(
    client: TestClient, db: Session
) -> None:
    seed_taxonomy(db)
    topic = db.execute(
        select(Topic).where(Topic.identifier == "trees-and-heaps")
    ).scalar_one()

    _, candidate_headers = _create_user_with_token(
        client, db, email="cand_auth@example.com", role="user"
    )
    _, reviewer_headers = _create_user_with_token(
        client, db, email="rev_auth@example.com", role="reviewer"
    )
    _, admin_headers = _create_user_with_token(
        client, db, email="admin_auth@example.com", role="admin"
    )

    payload = {
        "topic_id": str(topic.id),
        "identifier": "auth-test-material",
        "material_type": "EXPLANATION",
        "title": "Auth Test Material",
        "summary": "Summary",
        "body_markdown": "# Body",
        "difficulty": "BEGINNER",
    }

    # Unauthenticated -> 401
    assert (
        client.post("/api/v1/learning/authoring/materials", json=payload).status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    # Candidate -> 403
    assert (
        client.post(
            "/api/v1/learning/authoring/materials",
            headers=candidate_headers,
            json=payload,
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )
    # Reviewer -> 403 on editorial authoring, 200 on existing reviewer endpoint
    assert (
        client.post(
            "/api/v1/learning/authoring/materials",
            headers=reviewer_headers,
            json=payload,
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert (
        client.get("/api/v1/reviews/me", headers=reviewer_headers).status_code
        == status.HTTP_200_OK
    )
    # Admin -> 201
    assert (
        client.post(
            "/api/v1/learning/authoring/materials",
            headers=admin_headers,
            json=payload,
        ).status_code
        == status.HTTP_201_CREATED
    )


def test_study_material_lifecycle_immutability_revisions_and_hashing(
    client: TestClient, db: Session
) -> None:
    seed_taxonomy(db)
    topic = db.execute(
        select(Topic).where(Topic.identifier == "trees-and-heaps")
    ).scalar_one()
    lo = db.execute(
        select(LearningObjective).where(
            LearningObjective.identifier == "lo-dsa-tree-traversals"
        )
    ).scalar_one()
    _, cand_headers = _create_user_with_token(
        client, db, email="cand_mat@example.com", role="user"
    )
    _, admin_headers = _create_user_with_token(
        client, db, email="admin_mat@example.com", role="admin"
    )

    # 1. Create DRAFT v1
    create_resp = client.post(
        "/api/v1/learning/authoring/materials",
        headers=admin_headers,
        json={
            "topic_id": str(topic.id),
            "learning_objective_id": str(lo.id),
            "identifier": "bst-traversal-guide",
            "material_type": "EXPLANATION",
            "title": "BST Traversal Guide",
            "summary": "Initial draft summary",
            "body_markdown": "# BST\nIn-order traversal.",
            "difficulty": "BEGINNER",
            "estimated_minutes": 10,
            "content_metadata": {"tags": ["bst"]},
        },
    )
    assert create_resp.status_code == status.HTTP_201_CREATED
    v1 = create_resp.json()
    assert v1["version"] == 1
    assert v1["status"] == "DRAFT"

    expected_hash = compute_study_material_hash(
        identifier="bst-traversal-guide",
        material_type=StudyMaterialType.EXPLANATION,
        title="BST Traversal Guide",
        summary="Initial draft summary",
        body_markdown="# BST\nIn-order traversal.",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=10,
        content_metadata={"tags": ["bst"]},
    )
    assert v1["content_hash"] == expected_hash

    # Candidate cannot see DRAFT
    assert (
        client.get(
            "/api/v1/learning/materials/bst-traversal-guide", headers=cand_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # 2. Update DRAFT v1
    upd_resp = client.patch(
        f"/api/v1/learning/authoring/materials/{v1['id']}",
        headers=admin_headers,
        json={"title": "BST Traversal Guide Updated"},
    )
    assert upd_resp.status_code == status.HTTP_200_OK
    assert upd_resp.json()["title"] == "BST Traversal Guide Updated"
    assert upd_resp.json()["content_hash"] != expected_hash

    # 3. Publish v1
    pub_resp = client.post(
        f"/api/v1/learning/authoring/materials/{v1['id']}/publish",
        headers=admin_headers,
    )
    assert pub_resp.status_code == status.HTTP_200_OK
    assert pub_resp.json()["status"] == "PUBLISHED"

    # Editing published v1 -> 409 Conflict
    imm_resp = client.patch(
        f"/api/v1/learning/authoring/materials/{v1['id']}",
        headers=admin_headers,
        json={"title": "Tampered"},
    )
    assert imm_resp.status_code == status.HTTP_409_CONFLICT

    # Candidate sees v1
    cand_v1 = client.get(
        "/api/v1/learning/materials/bst-traversal-guide", headers=cand_headers
    )
    assert cand_v1.status_code == status.HTTP_200_OK
    cand_v1_json = cand_v1.json()
    assert cand_v1_json["version"] == 1
    assert "created_by" not in cand_v1_json
    assert "archived_at" not in cand_v1_json

    # 4. Create DRAFT v2 revision
    rev_resp = client.post(
        "/api/v1/learning/authoring/materials/bst-traversal-guide/revisions",
        headers=admin_headers,
        json={"title": "BST Traversal Guide v2", "body_markdown": "# BST v2"},
    )
    assert rev_resp.status_code == status.HTTP_201_CREATED
    v2 = rev_resp.json()
    assert v2["version"] == 2
    assert v2["status"] == "DRAFT"

    # Candidate still resolves latest PUBLISHED -> v1
    assert (
        client.get(
            "/api/v1/learning/materials/bst-traversal-guide", headers=cand_headers
        ).json()["version"]
        == 1
    )

    # Publish v2 -> Candidate now resolves v2, while v1 remains historical & queryable by version
    assert (
        client.post(
            f"/api/v1/learning/authoring/materials/{v2['id']}/publish",
            headers=admin_headers,
        ).status_code
        == status.HTTP_200_OK
    )
    assert (
        client.get(
            "/api/v1/learning/materials/bst-traversal-guide", headers=cand_headers
        ).json()["version"]
        == 2
    )
    assert (
        client.get(
            "/api/v1/learning/materials/bst-traversal-guide?version=1",
            headers=cand_headers,
        ).json()["title"]
        == "BST Traversal Guide Updated"
    )

    # Archive v2 -> Candidate falls back to latest remaining PUBLISHED (v1), v2 returns 404
    assert (
        client.post(
            f"/api/v1/learning/authoring/materials/{v2['id']}/archive",
            headers=admin_headers,
        ).status_code
        == status.HTTP_200_OK
    )
    assert (
        client.get(
            "/api/v1/learning/materials/bst-traversal-guide", headers=cand_headers
        ).json()["version"]
        == 1
    )
    assert (
        client.get(
            f"/api/v1/learning/materials/{v2['id']}", headers=cand_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )


def test_content_validation_size_control_chars_and_topic_objective_consistency(
    client: TestClient, db: Session
) -> None:
    seed_taxonomy(db)
    topic_a = db.execute(
        select(Topic).where(Topic.identifier == "trees-and-heaps")
    ).scalar_one()
    lo_b = db.execute(
        select(LearningObjective).where(
            LearningObjective.identifier == "lo-dsa-graph-algorithms"
        )
    ).scalar_one()
    _, admin_headers = _create_user_with_token(
        client, db, email="admin_val@example.com", role="admin"
    )

    # Mismatched topic & objective -> 422
    mismatch_resp = client.post(
        "/api/v1/learning/authoring/materials",
        headers=admin_headers,
        json={
            "topic_id": str(topic_a.id),
            "learning_objective_id": str(lo_b.id),
            "identifier": "mismatch-mat",
            "material_type": "EXPLANATION",
            "title": "Mismatch",
            "summary": "Summary",
            "body_markdown": "Body",
            "difficulty": "BEGINNER",
        },
    )
    assert mismatch_resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # Null byte -> 422
    null_resp = client.post(
        "/api/v1/learning/authoring/materials",
        headers=admin_headers,
        json={
            "topic_id": str(topic_a.id),
            "identifier": "null-byte-mat",
            "material_type": "EXPLANATION",
            "title": "Null",
            "summary": "Summary",
            "body_markdown": "Hello\x00World",
            "difficulty": "BEGINNER",
        },
    )
    assert null_resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # Oversized > 256 KB -> 422
    oversized_body = "a" * (MAX_STUDY_MATERIAL_BODY_BYTES + 1)
    size_resp = client.post(
        "/api/v1/learning/authoring/materials",
        headers=admin_headers,
        json={
            "topic_id": str(topic_a.id),
            "identifier": "oversized-mat",
            "material_type": "EXPLANATION",
            "title": "Oversized",
            "summary": "Summary",
            "body_markdown": oversized_body,
            "difficulty": "BEGINNER",
        },
    )
    assert size_resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


def test_external_resource_url_validation_multi_links_and_lifecycle(
    client: TestClient, db: Session
) -> None:
    seed_taxonomy(db)
    topic_py = db.execute(
        select(Topic).where(Topic.identifier == "python-concurrency-foundations")
    ).scalar_one()
    lo_gil = db.execute(
        select(LearningObjective).where(
            LearningObjective.identifier == "lo-prog-py-memory-gil"
        )
    ).scalar_one()
    lo_async = db.execute(
        select(LearningObjective).where(
            LearningObjective.identifier == "lo-prog-py-concurrency-debug"
        )
    ).scalar_one()

    _, cand_headers = _create_user_with_token(
        client, db, email="cand_ext@example.com", role="user"
    )
    _, admin_headers = _create_user_with_token(
        client, db, email="admin_ext@example.com", role="admin"
    )

    # Unsafe URLs rejected
    for bad_url in [
        "javascript:alert(1)",
        "file:///etc/passwd",
        "http://localhost:8000/docs",
        "http://127.0.0.1/secret",
    ]:
        bad_resp = client.post(
            "/api/v1/learning/authoring/external-resources",
            headers=admin_headers,
            json={
                "url": bad_url,
                "title": "Bad",
                "description": "Bad",
                "provider": "Bad",
                "resource_type": "DOCUMENTATION",
                "difficulty": "BEGINNER",
            },
        )
        assert bad_resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # Create with multiple objective links on the same topic
    create_resp = client.post(
        "/api/v1/learning/authoring/external-resources",
        headers=admin_headers,
        json={
            "url": "HTTPS://Docs.Python.Org:443/3/library/threading.html/#section",
            "title": "Python Threading Docs",
            "description": "Official Python threading docs",
            "provider": "PSF",
            "resource_type": "DOCUMENTATION",
            "difficulty": "INTERMEDIATE",
            "access_type": "FREE",
            "topics": [
                {
                    "topic_id": str(topic_py.id),
                    "learning_objective_id": str(lo_gil.id),
                    "order_index": 0,
                },
                {
                    "topic_id": str(topic_py.id),
                    "learning_objective_id": str(lo_async.id),
                    "order_index": 1,
                },
            ],
        },
    )
    assert create_resp.status_code == status.HTTP_201_CREATED
    res = create_resp.json()
    assert res["normalized_url"] == "https://docs.python.org/3/library/threading.html"
    assert len(res["topics"]) == 2

    # Duplicate normalized URL -> 409 Conflict
    dup_resp = client.post(
        "/api/v1/learning/authoring/external-resources",
        headers=admin_headers,
        json={
            "url": "https://docs.python.org/3/library/threading.html",
            "title": "Duplicate",
            "description": "Duplicate",
            "provider": "PSF",
            "resource_type": "DOCUMENTATION",
            "difficulty": "INTERMEDIATE",
        },
    )
    assert dup_resp.status_code == status.HTTP_409_CONFLICT

    # Publish & update availability metadata
    assert (
        client.post(
            f"/api/v1/learning/authoring/external-resources/{res['id']}/publish",
            headers=admin_headers,
        ).status_code
        == status.HTTP_200_OK
    )
    avail_resp = client.patch(
        f"/api/v1/learning/authoring/external-resources/{res['id']}/availability",
        headers=admin_headers,
        json={"availability_status": "AVAILABLE"},
    )
    assert avail_resp.status_code == status.HTTP_200_OK
    assert avail_resp.json()["availability_status"] == "AVAILABLE"
    assert avail_resp.json()["last_checked_at"] is not None

    # Candidate view omits authoring-only fields
    cand_list = client.get(
        f"/api/v1/learning/external-resources?topic_id={topic_py.id}",
        headers=cand_headers,
    )
    assert cand_list.status_code == status.HTTP_200_OK
    assert cand_list.headers["X-Total-Count"] == "1"
    item = cand_list.json()[0]
    assert "created_by" not in item
    assert "archived_reason" not in item

    # Archive removes from candidate view
    assert (
        client.post(
            f"/api/v1/learning/authoring/external-resources/{res['id']}/archive",
            headers=admin_headers,
            json={"archived_reason": "Replaced"},
        ).status_code
        == status.HTTP_200_OK
    )
    assert (
        client.get(
            f"/api/v1/learning/external-resources?topic_id={topic_py.id}",
            headers=cand_headers,
        ).headers["X-Total-Count"]
        == "0"
    )


def test_seed_idempotency_combined_filters_and_inactive_taxonomy(
    client: TestClient, db: Session
) -> None:
    _seed_all_foundations(db)
    report1 = seed_learning_content(db)
    assert report1.materials_created == len(SEED_MATERIALS)
    assert report1.external_resources_created == 3
    assert report1.missing_topics == []
    assert report1.missing_objectives == []

    # Edit an existing seeded material's title directly to verify re-seeding preserves it
    mat = db.execute(
        select(StudyMaterial).where(
            StudyMaterial.identifier == "mat-dsa-trees-heaps-notes"
        )
    ).scalar_one()
    mat.title = "Custom Edited Title"
    db.commit()

    report2 = seed_learning_content(db)
    assert report2.materials_created == 0
    assert report2.external_resources_created == 0
    db.refresh(mat)
    assert mat.title == "Custom Edited Title"

    _, cand_headers = _create_user_with_token(
        client, db, email="cand_filter@example.com", role="user"
    )
    cs = db.execute(
        select(EngineeringDiscipline).where(
            EngineeringDiscipline.identifier == "computer-science"
        )
    ).scalar_one()
    python_skill = db.execute(
        select(Skill).where(Skill.canonical_name == "Python")
    ).scalar_one()

    # Combined filters + pagination
    mat_resp = client.get(
        f"/api/v1/learning/materials?discipline_id={cs.id}&skill_id={python_skill.id}&difficulty=INTERMEDIATE&limit=1&offset=0",
        headers=cand_headers,
    )
    assert mat_resp.status_code == status.HTTP_200_OK
    assert int(mat_resp.headers["X-Total-Count"]) >= 1
    assert len(mat_resp.json()) == 1

    # Topic combined catalog
    py_topic = db.execute(
        select(Topic).where(Topic.identifier == "python-concurrency-foundations")
    ).scalar_one()
    cat_resp = client.get(
        f"/api/v1/learning/topics/{py_topic.id}/catalog", headers=cand_headers
    )
    assert cat_resp.status_code == status.HTTP_200_OK
    cat = cat_resp.json()
    assert len(cat["materials"]) >= 1
    assert len(cat["external_resources"]) >= 1

    # Inactive topic hides materials & catalog
    py_topic.is_active = False
    db.commit()
    assert (
        client.get(
            f"/api/v1/learning/topics/{py_topic.id}/catalog", headers=cand_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        client.get(
            "/api/v1/learning/materials/mat-py-gil-concurrency-guide",
            headers=cand_headers,
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )


def test_seed_learning_content_reports_missing_taxonomy_without_creating(
    db: Session,
) -> None:
    report = seed_learning_content(db)
    assert report.materials_created == 0
    assert report.external_resources_created == 0
    assert len(report.missing_topics) > 0
    assert db.execute(select(func.count(Topic.id))).scalar_one() == 0
    assert db.execute(select(func.count(Subject.id))).scalar_one() == 0


@pytest.mark.postgres
def test_postgres_learning_content_migration_and_concurrency(
    postgres_url: str,
) -> None:
    from tests.postgres_harness import PostgresSchemaHarness

    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_lc_")
    try:
        session_factory = harness.setup(use_alembic=True)
        with session_factory() as setup_db:
            _seed_all_foundations(setup_db)
            rep = seed_learning_content(setup_db)
            assert rep.materials_created == len(SEED_MATERIALS)
            assert rep.external_resources_created == 3

            admin = User(
                email=f"pg_admin_{uuid.uuid4().hex[:8]}@example.com",
                hashed_password="pwd",
                name="PG Admin",
                role="admin",
            )
            setup_db.add(admin)
            setup_db.flush()
            topic = setup_db.execute(
                select(Topic).where(Topic.identifier == "trees-and-heaps")
            ).scalar_one()
            setup_db.commit()
            admin_id = admin.id
            topic_id = topic.id

        # 1. Concurrent duplicate normalized_url creation -> 1 succeeds, 1 raises ContentConflictError
        barrier_url = threading.Barrier(2)
        url_outcomes: list[str] = []
        lock = threading.Lock()

        def url_worker(raw_url: str) -> None:
            with session_factory() as session:
                u = session.get(User, admin_id)
                assert u is not None
                svc = LearningContentService(session)
                payload = ExternalResourceCreate(
                    url=raw_url,
                    title="Concurrent Resource",
                    description="Desc",
                    provider="Example",
                    resource_type=ExternalResourceType.DOCUMENTATION,
                    difficulty=LearningDifficulty.BEGINNER,
                    topics=[ExternalResourceTopicLinkInput(topic_id=topic_id)],
                )
                barrier_url.wait(timeout=10)
                try:
                    svc.create_external_resource(payload, author=u)
                    with lock:
                        url_outcomes.append("ok")
                except ContentConflictError:
                    with lock:
                        url_outcomes.append("conflict")

        t1 = threading.Thread(
            target=url_worker, args=("https://example.com/shared-guide",)
        )
        t2 = threading.Thread(
            target=url_worker, args=("HTTPS://Example.COM:443/shared-guide/#frag",)
        )
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        assert sorted(url_outcomes) == ["conflict", "ok"]

        # 2. Concurrent StudyMaterial revision creation -> sequential v2 and v3 with zero collisions
        barrier_rev = threading.Barrier(2)
        versions: list[int] = []

        def rev_worker(title: str) -> None:
            with session_factory() as session:
                u = session.get(User, admin_id)
                assert u is not None
                svc = LearningContentService(session)
                barrier_rev.wait(timeout=10)
                res = svc.create_material_revision(
                    "mat-dsa-trees-heaps-notes",
                    StudyMaterialRevisionCreate(title=title),
                    author=u,
                )
                with lock:
                    versions.append(res.version)

        r1 = threading.Thread(target=rev_worker, args=("Concurrent Rev A",))
        r2 = threading.Thread(target=rev_worker, args=("Concurrent Rev B",))
        r1.start()
        r2.start()
        r1.join(timeout=15)
        r2.join(timeout=15)
        assert sorted(versions) == [2, 3]
    finally:
        harness.teardown()


def test_learning_filters_skill_and_hierarchy_validation(
    client: TestClient, db: Session
) -> None:
    _seed_all_foundations(db)
    seed_learning_content(db)
    _, cand_h = _create_user_with_token(
        client, db, email="lc_hier@example.com", role="user"
    )

    cs = db.execute(
        select(EngineeringDiscipline).where(
            EngineeringDiscipline.identifier == "computer-science"
        )
    ).scalar_one()
    mech = db.execute(
        select(EngineeringDiscipline).where(
            EngineeringDiscipline.identifier == "mechanical-engineering"
        )
    ).scalar_one()
    ds_subj = db.execute(
        select(Subject).where(Subject.identifier == "data-structures-algorithms")
    ).scalar_one()
    thermo_subj = db.execute(
        select(Subject).where(Subject.identifier == "thermodynamics")
    ).scalar_one()
    t_trees = db.execute(
        select(Topic).where(Topic.identifier == "trees-and-heaps")
    ).scalar_one()
    t_thermo = (
        db.execute(select(Topic).where(Topic.subject_id == thermo_subj.id))
        .scalars()
        .first()
    )
    lo_trees = (
        db.execute(
            select(LearningObjective).where(LearningObjective.topic_id == t_trees.id)
        )
        .scalars()
        .first()
    )
    lo_other = (
        db.execute(
            select(LearningObjective).where(LearningObjective.topic_id != t_trees.id)
        )
        .scalars()
        .first()
    )
    assert t_thermo is not None and lo_trees is not None and lo_other is not None
    python_skill = db.execute(
        select(Skill).where(Skill.canonical_name == "Python")
    ).scalar_one()

    # Unknown skill_id -> 404 on both materials and external-resources
    for endpoint in (
        "/api/v1/learning/materials",
        "/api/v1/learning/external-resources",
    ):
        r_unknown = client.get(f"{endpoint}?skill_id={uuid.uuid4()}", headers=cand_h)
        assert r_unknown.status_code == status.HTTP_404_NOT_FOUND

    # Valid skill_id continues to work
    r_valid_skill = client.get(
        f"/api/v1/learning/materials?skill_id={python_skill.id}", headers=cand_h
    )
    assert r_valid_skill.status_code == status.HTTP_200_OK
    assert len(r_valid_skill.json()) >= 1

    # Incompatible hierarchy combinations -> 422
    incompatible_queries = [
        f"discipline_id={cs.id}&subject_id={thermo_subj.id}",
        f"subject_id={ds_subj.id}&topic_id={t_thermo.id}",
        f"discipline_id={cs.id}&topic_id={t_thermo.id}",
        f"topic_id={t_trees.id}&learning_objective_id={lo_other.id}",
    ]
    for qs in incompatible_queries:
        for endpoint in (
            "/api/v1/learning/materials",
            "/api/v1/learning/external-resources",
        ):
            resp = client.get(f"{endpoint}?{qs}", headers=cand_h)
            assert resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # Compatible hierarchy works -> 200
    r_ok = client.get(
        f"/api/v1/learning/materials?discipline_id={cs.id}&subject_id={ds_subj.id}&topic_id={t_trees.id}&learning_objective_id={lo_trees.id}",
        headers=cand_h,
    )
    assert r_ok.status_code == status.HTTP_200_OK

    # Inactive entity -> 404
    mech.is_active = False
    db.commit()
    assert (
        client.get(
            f"/api/v1/learning/materials?discipline_id={mech.id}", headers=cand_h
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )


def test_learning_topic_catalog_independent_pagination(
    client: TestClient, db: Session
) -> None:
    import hashlib

    from app.models.learning_content import (
        ContentStatus,
        ExternalAccessType,
        ExternalResource,
        ExternalResourceTopic,
        ResourceAvailabilityStatus,
    )

    _seed_all_foundations(db)
    seed_learning_content(db)
    admin_u, cand_h = _create_user_with_token(
        client, db, email="lc_cat_pag@example.com", role="admin"
    )
    t_trees = db.execute(
        select(Topic).where(Topic.identifier == "trees-and-heaps")
    ).scalar_one()

    # Seed extra published materials & external resources under t_trees so both >= 3
    for idx in range(1, 4):
        mat = StudyMaterial(
            topic_id=t_trees.id,
            identifier=f"cat-pag-mat-{idx}",
            version=1,
            status=ContentStatus.PUBLISHED,
            material_type=StudyMaterialType.EXPLANATION,
            title=f"Catalog Mat {idx}",
            summary=f"Summary {idx}",
            body_markdown="Body",
            difficulty=LearningDifficulty.BEGINNER,
            order_index=100 + idx,
            content_hash=hashlib.sha256(f"cat-mat-{idx}".encode()).hexdigest(),
            created_by=admin_u.id,
        )
        db.add(mat)

        res = ExternalResource(
            url=f"https://example.org/cat-res-{idx}",
            normalized_url=f"https://example.org/cat-res-{idx}",
            title=f"Catalog Res {idx}",
            description="Desc",
            provider="Example",
            resource_type=ExternalResourceType.DOCUMENTATION,
            difficulty=LearningDifficulty.BEGINNER,
            access_type=ExternalAccessType.FREE,
            status=ContentStatus.PUBLISHED,
            availability_status=ResourceAvailabilityStatus.AVAILABLE,
            created_by=admin_u.id,
        )
        db.add(res)
        db.flush()
        db.add(
            ExternalResourceTopic(
                external_resource_id=res.id,
                topic_id=t_trees.id,
                order_index=idx,
            )
        )
    db.commit()

    # Default pagination
    r_def = client.get(f"/api/v1/learning/topics/{t_trees.id}/catalog", headers=cand_h)
    assert r_def.status_code == status.HTTP_200_OK
    d_def = r_def.json()
    assert d_def["materials_limit"] == 20
    assert d_def["materials_offset"] == 0
    assert d_def["resources_limit"] == 20
    assert d_def["resources_offset"] == 0
    total_m = d_def["total_materials"]
    total_r = d_def["total_resources"]
    assert total_m >= 3 and total_r >= 3

    # Independent pagination: 1 material (offset 1) and 2 resources (offset 0)
    r_indep = client.get(
        f"/api/v1/learning/topics/{t_trees.id}/catalog"
        "?materials_limit=1&materials_offset=1&resources_limit=2&resources_offset=0",
        headers=cand_h,
    )
    assert r_indep.status_code == status.HTTP_200_OK
    d_indep = r_indep.json()
    assert len(d_indep["materials"]) == 1
    assert len(d_indep["external_resources"]) == 2
    assert d_indep["materials"][0]["id"] == d_def["materials"][1]["id"]
    assert d_indep["total_materials"] == total_m
    assert d_indep["total_resources"] == total_r
    assert d_indep["materials_limit"] == 1
    assert d_indep["materials_offset"] == 1
    assert d_indep["resources_limit"] == 2
    assert d_indep["resources_offset"] == 0

    # Empty page with nonzero totals
    r_empty = client.get(
        f"/api/v1/learning/topics/{t_trees.id}/catalog"
        f"?materials_offset={total_m + 5}&resources_offset={total_r + 5}",
        headers=cand_h,
    )
    assert r_empty.status_code == status.HTTP_200_OK
    assert r_empty.json()["materials"] == []
    assert r_empty.json()["external_resources"] == []
    assert r_empty.json()["total_materials"] == total_m
    assert r_empty.json()["total_resources"] == total_r

    # Bounds -> 422
    for bad_qs in (
        "materials_limit=101",
        "materials_offset=-1",
        "resources_limit=101",
        "resources_offset=-1",
    ):
        assert (
            client.get(
                f"/api/v1/learning/topics/{t_trees.id}/catalog?{bad_qs}",
                headers=cand_h,
            ).status_code
            == status.HTTP_422_UNPROCESSABLE_CONTENT
        )
