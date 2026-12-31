import hashlib
import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.endpoints.preparation import get_preparation_recommendation_service
from app.core.security import get_password_hash
from app.db.session import Base, get_db
from app.models.candidate_discipline import CandidateDiscipline
from app.models.candidate_profile import CandidateProfile
from app.models.candidate_skill import CandidateSkill
from app.models.candidate_target import CandidateTarget
from app.models.evidence_item import EvidenceItem
from app.models.learning_content import (
    ContentStatus,
    ExternalAccessType,
    ExternalResource,
    ExternalResourceTopic,
    ExternalResourceType,
    LearningDifficulty,
    ResourceAvailabilityStatus,
    StudyMaterial,
    StudyMaterialType,
)
from app.models.practice import (
    PracticeAttempt,
    PracticeAttemptStatus,
    PracticeEvaluation,
    PracticeItem,
    PracticeOutcome,
    PracticeQuestionType,
    PracticeSession,
    PracticeSessionItem,
    PracticeSessionStatus,
)
from app.models.role_requirement import (
    RequirementImportance,
    RequirementSourceType,
    RequirementType,
    RoleRequirement,
)
from app.models.skill import Skill
from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    Subject,
    Topic,
    TopicSkill,
)
from app.models.user import User
from app.models.verification_result import VerificationResult
from app.services.preparation_recommendation_service import (
    PreparationFilterNotFoundError,
    PreparationRecommendationError,
    PreparationTargetNotFoundError,
    PreparationValidationError,
)
from main import app


@pytest.fixture
def prep_api_env(
    tmp_path: Path,
) -> Generator[tuple[TestClient, Session], None, None]:
    db_file = tmp_path / "preparation_api.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _set_fk_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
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


def _sha256(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _create_user_headers(
    client: TestClient, db: Session, *, prefix: str
) -> tuple[User, dict[str, str]]:
    uid = uuid.uuid4().hex[:8]
    email = f"{prefix}_{uid}@nextround.in"
    user = User(
        email=email,
        hashed_password=get_password_hash("StrongPassword123!"),
        name=f"User {uid}",
        role="user",
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    resp = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "StrongPassword123!"},
    )
    assert resp.status_code == status.HTTP_200_OK
    token = resp.json()["access_token"]
    return user, {"Authorization": f"Bearer {token}"}


def _seed_api_scenario(db: Session, user: User) -> dict[str, Any]:
    uid = uuid.uuid4().hex[:8]
    now = datetime.now(UTC)

    profile = CandidateProfile(user_id=user.id)
    db.add(profile)
    db.flush()

    target_active = CandidateTarget(
        candidate_profile_id=profile.id,
        role_title="Backend Engineer",
        company="NextRound",
        is_active=True,
    )
    target_secondary = CandidateTarget(
        candidate_profile_id=profile.id,
        role_title="Data Engineer",
        company="Acme",
        is_active=False,
    )
    db.add_all([target_active, target_secondary])
    db.flush()

    skill_py = Skill(canonical_name=f"Python-{uid}", category="Language", aliases=[])
    skill_sql = Skill(canonical_name=f"SQL-{uid}", category="Database", aliases=[])
    db.add_all([skill_py, skill_sql])
    db.flush()

    req_py = RoleRequirement(
        candidate_target_id=target_active.id,
        skill_id=skill_py.id,
        requirement_text="Python proficiency",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.CURATED_ROLE,
    )
    req_unmapped = RoleRequirement(
        candidate_target_id=target_active.id,
        skill_id=None,
        requirement_text="Communication skills",
        requirement_type=RequirementType.OTHER,
        importance=RequirementImportance.PREFERRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
    )
    req_sql = RoleRequirement(
        candidate_target_id=target_secondary.id,
        skill_id=skill_sql.id,
        requirement_text="SQL querying",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.CURATED_ROLE,
    )
    db.add_all([req_py, req_unmapped, req_sql])
    db.flush()

    disc = EngineeringDiscipline(
        identifier=f"cs-{uid}", name="Computer Science", description="CS"
    )
    subj_1 = Subject(identifier=f"prog-{uid}", name="Programming", description="Prog")
    subj_2 = Subject(identifier=f"db-{uid}", name="Databases", description="DB")
    db.add_all([disc, subj_1, subj_2])
    db.flush()
    db.add_all(
        [
            DisciplineSubject(
                discipline_id=disc.id, subject_id=subj_1.id, order_index=0, is_core=True
            ),
            DisciplineSubject(
                discipline_id=disc.id, subject_id=subj_2.id, order_index=1, is_core=True
            ),
            CandidateDiscipline(
                candidate_profile_id=profile.id, discipline_id=disc.id, is_primary=True
            ),
        ]
    )

    topic_py = Topic(
        subject_id=subj_1.id,
        identifier=f"py-{uid}",
        name="Python Core",
        description="Py",
        order_index=0,
    )
    topic_sql = Topic(
        subject_id=subj_2.id,
        identifier=f"sql-{uid}",
        name="SQL Joins",
        description="SQL",
        order_index=0,
    )
    db.add_all([topic_py, topic_sql])
    db.flush()
    db.add_all(
        [
            TopicSkill(topic_id=topic_py.id, skill_id=skill_py.id),
            TopicSkill(topic_id=topic_sql.id, skill_id=skill_sql.id),
        ]
    )

    sm1 = StudyMaterial(
        topic_id=topic_py.id,
        identifier=f"sm-py-1-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="Python Guide",
        summary="Guide",
        body_markdown="# Guide",
        difficulty=LearningDifficulty.BEGINNER,
        order_index=0,
        content_hash=_sha256(f"sm1-{uid}"),
    )
    sm2 = StudyMaterial(
        topic_id=topic_py.id,
        identifier=f"sm-py-2-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.WORKED_EXAMPLE,
        title="Python Examples",
        summary="Examples",
        body_markdown="# Examples",
        difficulty=LearningDifficulty.BEGINNER,
        order_index=1,
        content_hash=_sha256(f"sm2-{uid}"),
    )
    db.add_all([sm1, sm2])
    db.flush()

    er = ExternalResource(
        url=f"https://docs.python.org/3/{uid}",
        normalized_url=f"https://docs.python.org/3/{uid}",
        title="Python Docs",
        description="Official docs",
        provider="Python.org",
        resource_type=ExternalResourceType.DOCUMENTATION,
        difficulty=LearningDifficulty.BEGINNER,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.PUBLISHED,
        availability_status=ResourceAvailabilityStatus.AVAILABLE,
    )
    db.add(er)
    db.flush()
    db.add(
        ExternalResourceTopic(
            external_resource_id=er.id, topic_id=topic_py.id, order_index=0
        )
    )

    pi = PracticeItem(
        identifier=f"pi-py-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_py.id,
        question_type=PracticeQuestionType.MCQ,
        title="Python MCQ",
        prompt_markdown="Q?",
        difficulty=LearningDifficulty.BEGINNER,
        candidate_payload={"options": ["A", "B"]},
        evaluator_config={"correct_option": "A"},
        explanation_markdown="PRIVATE_EXPLANATION_DO_NOT_LEAK",
        content_hash=_sha256(f"pi-{uid}"),
    )
    db.add(pi)
    db.flush()

    sess = PracticeSession(
        user_id=user.id,
        status=PracticeSessionStatus.ACTIVE,
        started_at=now - timedelta(hours=1),
    )
    db.add(sess)
    db.flush()
    db.add(
        PracticeSessionItem(session_id=sess.id, practice_item_id=pi.id, order_index=0)
    )
    db.flush()
    att = PracticeAttempt(
        session_id=sess.id,
        user_id=user.id,
        practice_item_id=pi.id,
        attempt_number=1,
        status=PracticeAttemptStatus.EVALUATED,
        response_payload={"PRIVATE_RESPONSE": "B"},
        submitted_at=now,
    )
    db.add(att)
    db.flush()
    db.add(
        PracticeEvaluation(
            attempt_id=att.id,
            outcome=PracticeOutcome.INCORRECT,
            is_objectively_evaluable=True,
            counts_toward_practice_accuracy=True,
            evaluator_version="v1",
            feedback_summary="PRIVATE_FEEDBACK_SUMMARY",
            feedback_details={"PRIVATE_DETAIL": "secret"},
        )
    )
    db.commit()

    return {
        "target_active": target_active,
        "target_secondary": target_secondary,
        "disc": disc,
        "subj_1": subj_1,
        "subj_2": subj_2,
        "topic_py": topic_py,
        "topic_sql": topic_sql,
        "req_py": req_py,
        "req_unmapped": req_unmapped,
        "req_sql": req_sql,
    }


def test_auth_and_active_vs_explicit_target_and_isolation(
    prep_api_env: tuple[TestClient, Session],
) -> None:
    client, db = prep_api_env

    # 1. Unauthenticated rejected
    unauth = client.get("/api/v1/preparation/recommendations")
    assert unauth.status_code == status.HTTP_401_UNAUTHORIZED

    u1, h1 = _create_user_headers(client, db, prefix="prep_u1")
    _, h2 = _create_user_headers(client, db, prefix="prep_u2")
    ctx = _seed_api_scenario(db, u1)
    target_active: CandidateTarget = ctx["target_active"]
    target_secondary: CandidateTarget = ctx["target_secondary"]

    # 2. Active target default + candidate-safe serialization + read-only check
    before_counts = (
        db.execute(select(func.count(CandidateSkill.id))).scalar_one(),
        db.execute(select(func.count(VerificationResult.id))).scalar_one(),
        db.execute(select(func.count(EvidenceItem.id))).scalar_one(),
        db.execute(select(func.count(PracticeSession.id))).scalar_one(),
        db.execute(select(func.count(PracticeAttempt.id))).scalar_one(),
    )

    resp = client.get("/api/v1/preparation/recommendations", headers=h1)
    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()

    expected_top_keys = {
        "generated_at",
        "has_active_target",
        "candidate_target_id",
        "role_title",
        "company",
        "selected_disciplines_count",
        "discipline_selection_prompt",
        "formal_recommendations",
        "total_formal_recommendations",
        "general_preparation",
        "total_general_topics",
        "content_exposure_tracked",
        "disclaimers",
    }
    assert set(body.keys()) == expected_top_keys
    assert body["has_active_target"] is True
    assert body["candidate_target_id"] == str(target_active.id)
    assert body["content_exposure_tracked"] is False
    assert body["total_formal_recommendations"] == 2
    assert body["total_general_topics"] == 2

    # Ensure zero private fields leak anywhere in response
    raw_text = resp.text
    for forbidden in (
        "evaluator_config",
        "explanation_markdown",
        "PRIVATE_EXPLANATION_DO_NOT_LEAK",
        "PRIVATE_RESPONSE",
        "PRIVATE_FEEDBACK_SUMMARY",
        "PRIVATE_DETAIL",
    ):
        assert forbidden not in raw_text

    # Read-only invariant
    after_counts = (
        db.execute(select(func.count(CandidateSkill.id))).scalar_one(),
        db.execute(select(func.count(VerificationResult.id))).scalar_one(),
        db.execute(select(func.count(EvidenceItem.id))).scalar_one(),
        db.execute(select(func.count(PracticeSession.id))).scalar_one(),
        db.execute(select(func.count(PracticeAttempt.id))).scalar_one(),
    )
    assert after_counts == before_counts

    # 3. Explicit target selection
    resp_sec = client.get(
        "/api/v1/preparation/recommendations",
        params={"target_id": str(target_secondary.id)},
        headers=h1,
    )
    assert resp_sec.status_code == status.HTTP_200_OK
    assert resp_sec.json()["candidate_target_id"] == str(target_secondary.id)
    assert resp_sec.json()["total_formal_recommendations"] == 1

    # 4. Cross-user target access returns 404
    resp_cross = client.get(
        "/api/v1/preparation/recommendations",
        params={"target_id": str(target_active.id)},
        headers=h2,
    )
    assert resp_cross.status_code == status.HTTP_404_NOT_FOUND

    # 5. User with no active target still gets valid response
    resp_u2 = client.get("/api/v1/preparation/recommendations", headers=h2)
    assert resp_u2.status_code == status.HTTP_200_OK
    assert resp_u2.json()["has_active_target"] is False
    assert resp_u2.json()["candidate_target_id"] is None
    assert resp_u2.json()["formal_recommendations"] == []
    assert resp_u2.json()["general_preparation"] == []


def test_filters_pagination_and_validation_errors(
    prep_api_env: tuple[TestClient, Session],
) -> None:
    client, db = prep_api_env
    user, headers = _create_user_headers(client, db, prefix="prep_flt")
    ctx = _seed_api_scenario(db, user)
    disc: EngineeringDiscipline = ctx["disc"]
    subj_1: Subject = ctx["subj_1"]
    topic_sql: Topic = ctx["topic_sql"]

    # include_general=False
    r_no_gen = client.get(
        "/api/v1/preparation/recommendations",
        params={"include_general": "false"},
        headers=headers,
    )
    assert r_no_gen.status_code == status.HTTP_200_OK
    assert r_no_gen.json()["general_preparation"] == []
    assert len(r_no_gen.json()["formal_recommendations"]) == 2

    # gap_category + importance filters
    r_gap = client.get(
        "/api/v1/preparation/recommendations",
        params={"gap_category": "EVIDENCE_GAP", "importance": "REQUIRED"},
        headers=headers,
    )
    assert r_gap.status_code == status.HTTP_200_OK
    assert len(r_gap.json()["formal_recommendations"]) == 1
    assert (
        r_gap.json()["formal_recommendations"][0]["formal_recommendation"][
            "gap_category"
        ]
        == "EVIDENCE_GAP"
    )

    # discipline / subject / topic filters
    r_subj = client.get(
        "/api/v1/preparation/recommendations",
        params={"discipline_id": str(disc.id), "subject_id": str(subj_1.id)},
        headers=headers,
    )
    assert r_subj.status_code == status.HTTP_200_OK
    assert r_subj.json()["total_general_topics"] == 1

    r_topic = client.get(
        "/api/v1/preparation/recommendations",
        params={"topic_id": str(topic_sql.id)},
        headers=headers,
    )
    assert r_topic.status_code == status.HTTP_200_OK
    assert [g["topic"]["topic_id"] for g in r_topic.json()["general_preparation"]] == [
        str(topic_sql.id)
    ]

    # Incompatible hierarchy combinations -> 422
    other_disc = EngineeringDiscipline(
        identifier="prep-other-disc",
        name="Other Discipline",
        description="Unlinked discipline",
        is_active=True,
    )
    db.add(other_disc)
    db.commit()

    for params in [
        {"discipline_id": str(other_disc.id), "subject_id": str(subj_1.id)},
        {"subject_id": str(subj_1.id), "topic_id": str(topic_sql.id)},
        {"discipline_id": str(other_disc.id), "topic_id": str(topic_sql.id)},
    ]:
        r_bad = client.get(
            "/api/v1/preparation/recommendations",
            params=params,
            headers=headers,
        )
        assert r_bad.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # Missing entity -> 404
    r_missing = client.get(
        "/api/v1/preparation/recommendations",
        params={"discipline_id": str(uuid.uuid4())},
        headers=headers,
    )
    assert r_missing.status_code == status.HTTP_404_NOT_FOUND

    # pagination and items_per_group_limit
    r_page = client.get(
        "/api/v1/preparation/recommendations",
        params={"limit": 1, "offset": 1, "items_per_group_limit": 1},
        headers=headers,
    )
    assert r_page.status_code == status.HTTP_200_OK
    assert len(r_page.json()["formal_recommendations"]) == 1
    assert len(r_page.json()["general_preparation"]) == 1

    r_limit_group = client.get(
        "/api/v1/preparation/recommendations",
        params={"items_per_group_limit": 1},
        headers=headers,
    )
    assert r_limit_group.status_code == status.HTTP_200_OK
    first_gen = r_limit_group.json()["general_preparation"][0]
    assert len(first_gen["preparation"]["study_materials"]) == 1

    # Invalid UUIDs and out-of-range query params -> 422
    for bad_params in (
        {"target_id": "not-a-uuid"},
        {"discipline_id": "bad"},
        {"items_per_group_limit": 0},
        {"items_per_group_limit": 11},
        {"limit": 0},
        {"limit": 51},
        {"offset": -1},
    ):
        bad_resp = client.get(
            "/api/v1/preparation/recommendations",
            params=bad_params,
            headers=headers,
        )
        assert bad_resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


def test_domain_exception_http_mapping_via_dependency_override(
    prep_api_env: tuple[TestClient, Session],
) -> None:
    client, db = prep_api_env
    _, headers = _create_user_headers(client, db, prefix="prep_err")

    class _StubService:
        def __init__(self, exc: Exception) -> None:
            self.exc = exc

        def get_preparation_recommendations(self, *args: Any, **kwargs: Any) -> Any:
            raise self.exc

    try:
        for exc, expected_status, expected_detail in (
            (
                PreparationTargetNotFoundError("Candidate target not found."),
                status.HTTP_404_NOT_FOUND,
                "Candidate target not found.",
            ),
            (
                PreparationFilterNotFoundError("Topic not found or inactive."),
                status.HTTP_404_NOT_FOUND,
                "Topic not found or inactive.",
            ),
            (
                PreparationValidationError("limit must be between 1 and 50."),
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "limit must be between 1 and 50.",
            ),
            (
                PreparationRecommendationError("SECRET_DB_STACK_TRACE"),
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "An internal preparation recommendation error occurred.",
            ),
        ):
            app.dependency_overrides[get_preparation_recommendation_service] = (
                lambda e=exc: _StubService(e)
            )
            resp = client.get("/api/v1/preparation/recommendations", headers=headers)
            assert resp.status_code == expected_status
            assert resp.json()["detail"] == expected_detail
            assert "SECRET_DB_STACK_TRACE" not in resp.text
    finally:
        app.dependency_overrides.pop(get_preparation_recommendation_service, None)
