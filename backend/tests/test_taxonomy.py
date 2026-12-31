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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import get_password_hash
from app.db.seed_assessments import seed_assessment_catalog
from app.db.seed_skills import SEED_SKILLS
from app.db.seed_taxonomy import seed_taxonomy
from app.models.candidate_profile import CandidateProfile
from app.models.competency import Competency
from app.models.skill import Skill
from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    LearningObjective,
    PrerequisiteType,
    Subject,
    Topic,
    TopicPrerequisite,
)
from app.models.user import User
from app.services.taxonomy_service import (
    PrerequisiteConflictError,
    PrerequisiteCycleError,
    PrerequisiteValidationError,
    TaxonomyService,
)


def _create_user_with_token(
    client: TestClient,
    db: Session,
    *,
    email: str,
    name: str = "Taxonomy Candidate",
    create_profile: bool = True,
) -> tuple[User, dict[str, str]]:
    user = User(
        email=email,
        hashed_password=get_password_hash("StrongPassword123!"),
        name=name,
        role="user",
        is_active=True,
    )
    db.add(user)
    db.flush()
    if create_profile:
        db.add(CandidateProfile(user_id=user.id, graduation_year=2026))
        db.flush()
    db.commit()

    resp = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "StrongPassword123!"},
    )
    assert resp.status_code == status.HTTP_200_OK, resp.text
    token = resp.json()["access_token"]
    return user, {"Authorization": f"Bearer {token}"}


def _seed_skills_and_competencies(db: Session) -> None:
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


def test_migration_016_upgrade_and_downgrade(tmp_path: Path) -> None:
    """Verifies migration 016 upgrades cleanly from 015 and downgrades cleanly back to 015."""
    backend_dir = Path(__file__).resolve().parent.parent
    alembic_cfg = Config(str(backend_dir / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "migrations"))

    test_db = tmp_path / "migration_016_test.db"
    sqlite_url = f"sqlite:///{test_db.as_posix()}"

    engine = create_engine(sqlite_url)
    with engine.connect() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE users (
                    id CHAR(32) PRIMARY KEY,
                    email VARCHAR(255) UNIQUE NOT NULL,
                    hashed_password VARCHAR(255) NOT NULL,
                    name VARCHAR(255) NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                );
                """
            )
        )
        conn.commit()

    with patch("app.config.settings.Settings.sqlalchemy_database_url", sqlite_url):
        command.upgrade(alembic_cfg, "015_scope_evidence_item_source_locator_unique")
        command.upgrade(alembic_cfg, "016_create_taxonomy_tables")

        with engine.connect() as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                ).fetchall()
            }
            assert {
                "engineering_disciplines",
                "subjects",
                "discipline_subjects",
                "topics",
                "topic_prerequisites",
                "topic_skills",
                "learning_objectives",
                "candidate_disciplines",
            }.issubset(tables)

        command.downgrade(alembic_cfg, "015_scope_evidence_item_source_locator_unique")
        with engine.connect() as conn:
            tables_after = {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                ).fetchall()
            }
            assert "engineering_disciplines" not in tables_after
            assert "candidate_disciplines" not in tables_after

        command.upgrade(alembic_cfg, "head")


def test_seed_taxonomy_idempotent_and_catalog_integrity(db: Session) -> None:
    """
    Verifies 5 disciplines, shared subjects, topics, cross-discipline skill mappings,
    optional competency mappings, idempotency, and zero invented Skills/Competencies.
    """
    _seed_skills_and_competencies(db)
    skill_count_before = db.execute(select(func.count(Skill.id))).scalar_one()
    comp_count_before = db.execute(select(func.count(Competency.id))).scalar_one()

    report1 = seed_taxonomy(db)
    assert report1.disciplines_created == 5
    assert report1.subjects_created == 8
    assert report1.topics_created == 9
    assert report1.prerequisites_created == 3
    assert report1.missing_skills == []
    assert report1.missing_competencies == []

    # Must not invent new Skill or Competency records
    assert db.execute(select(func.count(Skill.id))).scalar_one() == skill_count_before
    assert (
        db.execute(select(func.count(Competency.id))).scalar_one() == comp_count_before
    )

    # Idempotent re-run
    report2 = seed_taxonomy(db)
    assert report2.disciplines_created == 0
    assert report2.subjects_created == 0
    assert report2.discipline_subject_links_created == 0
    assert report2.topics_created == 0
    assert report2.prerequisites_created == 0
    assert report2.topic_skills_created == 0
    assert report2.objectives_created == 0


def test_seed_taxonomy_reports_missing_catalog_without_inventing(db: Session) -> None:
    """When Skills/Competencies are absent, seeding leaves mappings unmapped and reports them."""
    report = seed_taxonomy(db)
    assert report.disciplines_created == 5
    assert len(report.missing_skills) > 0
    assert len(report.missing_competencies) > 0
    assert db.execute(select(func.count(Skill.id))).scalar_one() == 0
    assert db.execute(select(func.count(Competency.id))).scalar_one() == 0


def test_shared_subjects_and_cross_discipline_skills(db: Session) -> None:
    _seed_skills_and_competencies(db)
    seed_taxonomy(db)

    math_subj = db.execute(
        select(Subject).where(Subject.identifier == "engineering-mathematics")
    ).scalar_one()
    links = (
        db.execute(
            select(DisciplineSubject).where(
                DisciplineSubject.subject_id == math_subj.id
            )
        )
        .scalars()
        .all()
    )
    assert len(links) == 5

    python_skill = db.execute(
        select(Skill).where(Skill.canonical_name == "Python")
    ).scalar_one()
    service = TaxonomyService(db)
    python_topics, _ = service.list_topics(skill_id=python_skill.id)
    subject_identifiers = {t.subject_identifier for t in python_topics}
    assert {
        "engineering-mathematics",
        "programming-problem-solving",
        "data-structures-algorithms",
        "signals-and-systems",
        "control-systems",
    }.issubset(subject_identifiers)


def test_prerequisite_cycle_self_ref_and_duplicate_rejection(db: Session) -> None:
    seed_taxonomy(db)
    service = TaxonomyService(db)

    t1 = db.execute(
        select(Topic).where(Topic.identifier == "linear-algebra-eigenvalues")
    ).scalar_one()
    t2 = db.execute(
        select(Topic).where(Topic.identifier == "laplace-z-transforms")
    ).scalar_one()
    t3 = db.execute(
        select(Topic).where(Topic.identifier == "bode-stability-analysis")
    ).scalar_one()

    # Self-reference rejected by service
    with pytest.raises(PrerequisiteValidationError):
        service.add_topic_prerequisite(t1.id, t1.id)

    # Self-reference rejected by DB check constraint (isolated in savepoint)
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.add(
                TopicPrerequisite(
                    topic_id=t1.id,
                    prerequisite_topic_id=t1.id,
                    relationship_type=PrerequisiteType.REQUIRED,
                )
            )
            db.flush()

    # Duplicate rejected with conflict error (409)
    with pytest.raises(PrerequisiteConflictError):
        service.add_topic_prerequisite(t3.id, t2.id)

    # 3-node cycle rejected: t3 -> t2 -> t1 already exists; adding t1 -> t3 would cycle
    with pytest.raises(PrerequisiteCycleError):
        service.add_topic_prerequisite(t1.id, t3.id)


def test_taxonomy_api_filtering_mappings_and_inactive_handling(
    client: TestClient, db: Session
) -> None:
    _seed_skills_and_competencies(db)
    seed_taxonomy(db)
    _, headers = _create_user_with_token(client, db, email="tax_api@example.com")

    # 1. Disciplines
    disc_resp = client.get("/api/v1/taxonomy/disciplines", headers=headers)
    assert disc_resp.status_code == status.HTTP_200_OK
    disciplines = disc_resp.json()
    assert len(disciplines) == 5
    cs_id = next(d["id"] for d in disciplines if d["identifier"] == "computer-science")
    ece_id = next(
        d["id"] for d in disciplines if d["identifier"] == "electronics-communication"
    )

    # 2. Subjects filtered by discipline
    ece_subj_resp = client.get(
        f"/api/v1/taxonomy/subjects?discipline_id={ece_id}", headers=headers
    )
    assert ece_subj_resp.status_code == status.HTTP_200_OK
    ece_subj_idents = {s["identifier"] for s in ece_subj_resp.json()}
    assert "signals-and-systems" in ece_subj_idents
    assert "engineering-mathematics" in ece_subj_idents
    assert "thermodynamics" not in ece_subj_idents

    # 3. Topics filtered by discipline & skill
    python_skill = db.execute(
        select(Skill).where(Skill.canonical_name == "Python")
    ).scalar_one()
    topics_resp = client.get(
        f"/api/v1/taxonomy/topics?discipline_id={cs_id}&skill_id={python_skill.id}",
        headers=headers,
    )
    assert topics_resp.status_code == status.HTTP_200_OK
    topic_idents = {t["identifier"] for t in topics_resp.json()}
    assert "python-concurrency-foundations" in topic_idents
    assert "trees-and-heaps" in topic_idents

    # 4. Topic detail, prerequisites, and mappings
    py_topic_id = next(
        t["id"]
        for t in topics_resp.json()
        if t["identifier"] == "python-concurrency-foundations"
    )
    detail_resp = client.get(f"/api/v1/taxonomy/topics/{py_topic_id}", headers=headers)
    assert detail_resp.status_code == status.HTTP_200_OK
    detail = detail_resp.json()
    assert detail["identifier"] == "python-concurrency-foundations"
    assert len(detail["skills"]) >= 2

    mappings_resp = client.get(
        f"/api/v1/taxonomy/topics/{py_topic_id}/mappings", headers=headers
    )
    assert mappings_resp.status_code == status.HTTP_200_OK
    mappings = mappings_resp.json()
    assert len(mappings["competencies"]) == 2
    assert {c["identifier"] for c in mappings["competencies"]} == {
        "comp-py-memory-gil",
        "comp-py-concurrency-debugging",
    }

    graph_topic = db.execute(
        select(Topic).where(Topic.identifier == "graphs-and-shortest-paths")
    ).scalar_one()
    prereq_resp = client.get(
        f"/api/v1/taxonomy/topics/{graph_topic.id}/prerequisites", headers=headers
    )
    assert prereq_resp.status_code == status.HTTP_200_OK
    assert prereq_resp.json()[0]["identifier"] == "trees-and-heaps"

    # 5. Inactive taxonomy handling
    graph_topic.is_active = False
    db.commit()
    assert (
        client.get(
            f"/api/v1/taxonomy/topics/{graph_topic.id}", headers=headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )

    inactive_lo = db.execute(
        select(LearningObjective).where(
            LearningObjective.identifier == "lo-prog-py-memory-gil"
        )
    ).scalar_one()
    inactive_lo.is_active = False
    db.commit()
    updated_mappings = client.get(
        f"/api/v1/taxonomy/topics/{py_topic_id}/mappings", headers=headers
    ).json()
    assert {c["identifier"] for c in updated_mappings["competencies"]} == {
        "comp-py-concurrency-debugging"
    }

    # Unknown discipline filter -> 404
    assert (
        client.get(
            f"/api/v1/taxonomy/subjects?discipline_id={uuid.uuid4()}", headers=headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )


def test_candidate_disciplines_lifecycle_and_isolation(
    client: TestClient, db: Session
) -> None:
    seed_taxonomy(db)
    _, headers_a = _create_user_with_token(client, db, email="cand_a@example.com")
    _, headers_b = _create_user_with_token(client, db, email="cand_b@example.com")

    cs = db.execute(
        select(EngineeringDiscipline).where(
            EngineeringDiscipline.identifier == "computer-science"
        )
    ).scalar_one()
    ee = db.execute(
        select(EngineeringDiscipline).where(
            EngineeringDiscipline.identifier == "electrical-engineering"
        )
    ).scalar_one()
    mech = db.execute(
        select(EngineeringDiscipline).where(
            EngineeringDiscipline.identifier == "mechanical-engineering"
        )
    ).scalar_one()

    # Empty by default (discipline selection is optional)
    init_resp = client.get("/api/v1/candidate-profile/disciplines", headers=headers_a)
    assert init_resp.status_code == status.HTTP_200_OK
    assert init_resp.json() == {"disciplines": [], "primary_discipline_id": None}

    # Select multiple disciplines with optional primary
    put_resp = client.put(
        "/api/v1/candidate-profile/disciplines",
        headers=headers_a,
        json={
            "discipline_ids": [str(cs.id), str(ee.id)],
            "primary_discipline_id": str(cs.id),
        },
    )
    assert put_resp.status_code == status.HTTP_200_OK
    data = put_resp.json()
    assert data["primary_discipline_id"] == str(cs.id)
    assert {d["identifier"] for d in data["disciplines"]} == {
        "computer-science",
        "electrical-engineering",
    }

    # Cross-user isolation: candidate B still sees empty
    b_resp = client.get("/api/v1/candidate-profile/disciplines", headers=headers_b)
    assert b_resp.status_code == status.HTTP_200_OK
    assert b_resp.json() == {"disciplines": [], "primary_discipline_id": None}

    # Select multiple disciplines WITHOUT primary
    no_primary_resp = client.put(
        "/api/v1/candidate-profile/disciplines",
        headers=headers_a,
        json={"discipline_ids": [str(ee.id), str(mech.id)]},
    )
    assert no_primary_resp.status_code == status.HTTP_200_OK
    assert no_primary_resp.json()["primary_discipline_id"] is None
    assert len(no_primary_resp.json()["disciplines"]) == 2

    # Primary not in discipline_ids -> 422
    bad_primary = client.put(
        "/api/v1/candidate-profile/disciplines",
        headers=headers_a,
        json={
            "discipline_ids": [str(ee.id)],
            "primary_discipline_id": str(cs.id),
        },
    )
    assert bad_primary.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    # Clear selection (empty list)
    clear_resp = client.put(
        "/api/v1/candidate-profile/disciplines",
        headers=headers_a,
        json={"discipline_ids": []},
    )
    assert clear_resp.status_code == status.HTTP_200_OK
    assert clear_resp.json() == {"disciplines": [], "primary_discipline_id": None}

    # Inactive discipline cannot be selected
    mech.is_active = False
    db.commit()
    inactive_resp = client.put(
        "/api/v1/candidate-profile/disciplines",
        headers=headers_a,
        json={"discipline_ids": [str(mech.id)]},
    )
    assert inactive_resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


def test_taxonomy_skill_validation_hierarchy_and_prerequisite_conflicts(
    client: TestClient, db: Session
) -> None:
    from unittest.mock import patch

    from sqlalchemy.exc import IntegrityError

    _seed_skills_and_competencies(db)
    seed_taxonomy(db)
    _, headers = _create_user_with_token(client, db, email="tax_stage24@example.com")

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
    mech_subj = db.execute(
        select(Subject).where(Subject.identifier == "thermodynamics")
    ).scalar_one()
    python_skill = db.execute(
        select(Skill).where(Skill.canonical_name == "Python")
    ).scalar_one()

    # Unknown skill_id -> 404
    unknown_skill_resp = client.get(
        f"/api/v1/taxonomy/topics?skill_id={uuid.uuid4()}",
        headers=headers,
    )
    assert unknown_skill_resp.status_code == status.HTTP_404_NOT_FOUND

    # Valid skill_id continues to work
    valid_skill_resp = client.get(
        f"/api/v1/taxonomy/topics?skill_id={python_skill.id}",
        headers=headers,
    )
    assert valid_skill_resp.status_code == status.HTTP_200_OK
    assert len(valid_skill_resp.json()) >= 1

    # Incompatible discipline_id + subject_id -> 422
    mismatch_resp = client.get(
        f"/api/v1/taxonomy/topics?discipline_id={cs.id}&subject_id={mech_subj.id}",
        headers=headers,
    )
    assert mismatch_resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # Inactive discipline -> 404
    mech.is_active = False
    db.commit()
    inactive_disc_resp = client.get(
        f"/api/v1/taxonomy/topics?discipline_id={mech.id}",
        headers=headers,
    )
    assert inactive_disc_resp.status_code == status.HTTP_404_NOT_FOUND

    # Unrelated IntegrityError in add_topic_prerequisite is re-raised
    topics = db.execute(select(Topic).limit(2)).scalars().all()
    assert len(topics) == 2
    svc = TaxonomyService(db)
    unrelated_err = IntegrityError(
        "FOREIGN KEY constraint failed", params={}, orig=Exception()
    )
    with patch.object(db, "commit", side_effect=unrelated_err):
        with pytest.raises(IntegrityError):
            svc.add_topic_prerequisite(topics[0].id, topics[1].id)
    db.rollback()


@pytest.mark.postgres
def test_taxonomy_migration_016_postgres_alembic_and_partial_index(
    postgres_url: str,
) -> None:
    """Verifies migration 016 and partial unique index behavior on live PostgreSQL."""
    from app.models.candidate_discipline import CandidateDiscipline
    from tests.postgres_harness import PostgresSchemaHarness

    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_tax_")
    try:
        session_factory = harness.setup(use_alembic=True)
        with session_factory() as pg_db:
            report = seed_taxonomy(pg_db)
            assert report.disciplines_created == 5

            user = User(
                email=f"pg_tax_{uuid.uuid4().hex[:8]}@example.com",
                hashed_password="hashed_password",
                name="PG Taxonomy User",
            )
            pg_db.add(user)
            pg_db.flush()
            profile = CandidateProfile(user_id=user.id)
            pg_db.add(profile)
            pg_db.flush()

            disciplines = pg_db.execute(select(EngineeringDiscipline)).scalars().all()
            assert len(disciplines) == 5

            pg_db.add(
                CandidateDiscipline(
                    candidate_profile_id=profile.id,
                    discipline_id=disciplines[0].id,
                    is_primary=True,
                )
            )
            pg_db.flush()

            # Second primary discipline on same profile must fail partial unique index
            with pytest.raises(IntegrityError):
                with pg_db.begin_nested():
                    pg_db.add(
                        CandidateDiscipline(
                            candidate_profile_id=profile.id,
                            discipline_id=disciplines[1].id,
                            is_primary=True,
                        )
                    )
                    pg_db.flush()
    finally:
        harness.teardown()


@pytest.mark.postgres
def test_postgres_concurrent_prerequisite_cycle_prevented(
    postgres_url: str,
) -> None:
    """
    Verifies PostgreSQL advisory lock serializes concurrent prerequisite insertions
    so that (A -> B) and (B -> A) cannot both succeed and form a cycle.
    """
    from tests.postgres_harness import PostgresSchemaHarness

    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_tax_dag_")
    try:
        session_factory = harness.setup(use_alembic=True)
        with session_factory() as setup_db:
            subj = Subject(
                identifier="concurrent-subj",
                name="Concurrent Subject",
                description="Subject for concurrent prerequisite DAG test.",
            )
            setup_db.add(subj)
            setup_db.flush()
            topic_a = Topic(
                subject_id=subj.id,
                identifier="topic-a",
                name="Topic A",
                description="Topic A",
                order_index=0,
            )
            topic_b = Topic(
                subject_id=subj.id,
                identifier="topic-b",
                name="Topic B",
                description="Topic B",
                order_index=1,
            )
            setup_db.add_all([topic_a, topic_b])
            setup_db.commit()
            topic_a_id = topic_a.id
            topic_b_id = topic_b.id

        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        lock = threading.Lock()

        def worker(t_id: uuid.UUID, p_id: uuid.UUID) -> None:
            with session_factory() as session:
                svc = TaxonomyService(session)
                barrier.wait(timeout=10)
                try:
                    svc.add_topic_prerequisite(t_id, p_id)
                    with lock:
                        outcomes.append("ok")
                except PrerequisiteCycleError:
                    with lock:
                        outcomes.append("cycle")

        t1 = threading.Thread(target=worker, args=(topic_a_id, topic_b_id))
        t2 = threading.Thread(target=worker, args=(topic_b_id, topic_a_id))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        assert sorted(outcomes) == ["cycle", "ok"]
        with session_factory() as verify_db:
            edges = verify_db.execute(select(TopicPrerequisite)).scalars().all()
            assert len(edges) == 1
    finally:
        harness.teardown()


@pytest.mark.postgres
def test_postgres_concurrent_candidate_discipline_replacement(
    postgres_url: str,
) -> None:
    """
    Verifies PostgreSQL row locking on CandidateProfile serializes simultaneous
    discipline replacements without unhandled IntegrityError or invariant violations.
    """
    from app.models.candidate_discipline import CandidateDiscipline
    from app.schemas.candidate_discipline import CandidateDisciplinesUpdate
    from app.services.candidate_discipline_service import CandidateDisciplineService
    from tests.postgres_harness import PostgresSchemaHarness

    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_cand_disc_")
    try:
        session_factory = harness.setup(use_alembic=True)
        with session_factory() as setup_db:
            seed_taxonomy(setup_db)
            user = User(
                email=f"pg_conc_{uuid.uuid4().hex[:8]}@example.com",
                hashed_password="hashed_password",
                name="PG Concurrent Candidate",
            )
            setup_db.add(user)
            setup_db.flush()
            setup_db.add(CandidateProfile(user_id=user.id))
            setup_db.commit()

            disciplines = (
                setup_db.execute(
                    select(EngineeringDiscipline).order_by(
                        EngineeringDiscipline.identifier.asc()
                    )
                )
                .scalars()
                .all()
            )
            d1_id, d2_id, d3_id = (
                disciplines[0].id,
                disciplines[1].id,
                disciplines[2].id,
            )
            user_id = user.id

        barrier = threading.Barrier(2)
        errors: list[Exception] = []
        lock = threading.Lock()

        def worker(disc_ids: list[uuid.UUID], primary_id: uuid.UUID) -> None:
            with session_factory() as session:
                u = session.get(User, user_id)
                assert u is not None
                svc = CandidateDisciplineService(session)
                payload = CandidateDisciplinesUpdate(
                    discipline_ids=disc_ids,
                    primary_discipline_id=primary_id,
                )
                barrier.wait(timeout=10)
                try:
                    svc.replace_candidate_disciplines(u, payload)
                except Exception as exc:
                    with lock:
                        errors.append(exc)

        t1 = threading.Thread(target=worker, args=([d1_id, d2_id], d1_id))
        t2 = threading.Thread(target=worker, args=([d2_id, d3_id], d3_id))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        assert errors == []

        with session_factory() as verify_db:
            rows = verify_db.execute(select(CandidateDiscipline)).scalars().all()
            persisted_ids = {r.discipline_id for r in rows}
            primary_rows = [r for r in rows if r.is_primary]
            assert len(primary_rows) == 1
            assert (
                persisted_ids == {d1_id, d2_id}
                and primary_rows[0].discipline_id == d1_id
            ) or (
                persisted_ids == {d2_id, d3_id}
                and primary_rows[0].discipline_id == d3_id
            )
    finally:
        harness.teardown()


def test_taxonomy_endpoints_pagination_ordering_and_bounds(
    client: TestClient, db: Session
) -> None:
    _seed_skills_and_competencies(db)
    seed_taxonomy(db)
    _, headers = _create_user_with_token(client, db, email="tax_pag@example.com")

    cs = db.execute(
        select(EngineeringDiscipline).where(
            EngineeringDiscipline.identifier == "computer-science"
        )
    ).scalar_one()

    for path in (
        "/api/v1/taxonomy/disciplines",
        "/api/v1/taxonomy/subjects",
        "/api/v1/taxonomy/topics",
    ):
        # Default pagination & bare-array body + X-Total-Count
        r_default = client.get(path, headers=headers)
        assert r_default.status_code == status.HTTP_200_OK
        assert isinstance(r_default.json(), list)
        total = int(r_default.headers["X-Total-Count"])
        assert total >= len(r_default.json())

        # limit=100 & limit=1 across pages -> stable ordering
        r_all = client.get(f"{path}?limit=100&offset=0", headers=headers)
        assert r_all.status_code == status.HTTP_200_OK
        all_ids = [row["id"] for row in r_all.json()]
        if total >= 2:
            p1 = client.get(f"{path}?limit=1&offset=0", headers=headers)
            p2 = client.get(f"{path}?limit=1&offset=1", headers=headers)
            assert p1.status_code == status.HTTP_200_OK
            assert p2.status_code == status.HTTP_200_OK
            assert p1.headers["X-Total-Count"] == str(total)
            assert p2.headers["X-Total-Count"] == str(total)
            assert [p1.json()[0]["id"], p2.json()[0]["id"]] == all_ids[:2]

        # Empty page with nonzero total
        r_empty = client.get(f"{path}?limit=20&offset={total + 10}", headers=headers)
        assert r_empty.status_code == status.HTTP_200_OK
        assert r_empty.json() == []
        assert r_empty.headers["X-Total-Count"] == str(total)

        # Bounds -> 422
        assert (
            client.get(f"{path}?limit=101", headers=headers).status_code
            == status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        assert (
            client.get(f"{path}?offset=-1", headers=headers).status_code
            == status.HTTP_422_UNPROCESSABLE_CONTENT
        )

    # Filtered subjects & topics apply filter before pagination
    r_cs_subj = client.get(
        f"/api/v1/taxonomy/subjects?discipline_id={cs.id}&limit=1&offset=0",
        headers=headers,
    )
    assert r_cs_subj.status_code == status.HTTP_200_OK
    assert int(r_cs_subj.headers["X-Total-Count"]) >= 1
    assert len(r_cs_subj.json()) == 1

    r_cs_topics = client.get(
        f"/api/v1/taxonomy/topics?discipline_id={cs.id}&limit=1&offset=0",
        headers=headers,
    )
    assert r_cs_topics.status_code == status.HTTP_200_OK
    assert int(r_cs_topics.headers["X-Total-Count"]) >= 1
    assert len(r_cs_topics.json()) == 1
