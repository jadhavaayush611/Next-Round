import hashlib
import uuid
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.security import get_password_hash
from app.db.session import Base, get_db
from app.models.assessment_attempt import AssessmentAttempt
from app.models.candidate_claim import CandidateClaim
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
from app.models.practice import PracticeItem, PracticeQuestionType
from app.models.role_requirement import (
    RequirementImportance,
    RequirementSourceType,
    RequirementType,
    RoleRequirement,
)
from app.models.skill import Skill
from app.models.study_plan import (
    PlannedActivity,
    StudyPlan,
    StudyPlanTopic,
)
from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    Subject,
    Topic,
    TopicSkill,
)
from app.models.user import User
from app.models.verification_result import VerificationResult
from app.schemas.study_plan import PreparationPlanMode
from app.services.study_plan_preparation_service import StudyPlanPreparationService
from app.services.study_plan_service import StudyPlanConflictError
from main import app


@pytest.fixture
def api_env(tmp_path: Path) -> Generator[tuple[TestClient, Session], None, None]:
    """Isolated file-backed SQLite engine with real commits/rollbacks and FK enforcement."""
    db_file = tmp_path / "study_plan_prep_test.db"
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
    client: TestClient, db: Session, prefix: str = "sp_prep"
) -> tuple[User, CandidateProfile, dict[str, str]]:
    email = f"{prefix}_{uuid.uuid4().hex[:8]}@nextround.in"
    password = "StrongPassword123!"
    user = User(
        email=email,
        name=f"Candidate {prefix}",
        hashed_password=get_password_hash(password),
        is_active=True,
    )
    db.add(user)
    db.flush()
    profile = CandidateProfile(user_id=user.id)
    db.add(profile)
    db.commit()
    db.refresh(user)
    db.refresh(profile)

    login = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": password},
    )
    assert login.status_code == status.HTTP_200_OK, login.text
    token = login.json()["access_token"]
    return user, profile, {"Authorization": f"Bearer {token}"}


def _seed_prep_world(db: Session, profile: CandidateProfile) -> dict[str, object]:
    disc = EngineeringDiscipline(
        identifier="cse",
        name="Computer Science",
        description="CSE discipline",
        is_active=True,
    )
    subj = Subject(
        identifier="os",
        name="Operating Systems",
        description="OS subject",
        is_active=True,
    )
    db.add_all([disc, subj])
    db.flush()
    db.add(
        DisciplineSubject(
            discipline_id=disc.id,
            subject_id=subj.id,
            is_core=True,
            order_index=1,
        )
    )
    db.add(
        CandidateDiscipline(
            candidate_profile_id=profile.id,
            discipline_id=disc.id,
        )
    )

    topic_formal = Topic(
        subject_id=subj.id,
        identifier="virtual-memory",
        name="Virtual Memory",
        description="VM topic",
        order_index=1,
        is_active=True,
    )
    topic_general = Topic(
        subject_id=subj.id,
        identifier="cpu-scheduling",
        name="CPU Scheduling",
        description="Scheduling topic",
        order_index=2,
        is_active=True,
    )
    db.add_all([topic_formal, topic_general])
    db.flush()

    skill_vm = Skill(canonical_name="Virtual Memory", category="Systems", aliases=[])
    db.add(skill_vm)
    db.flush()
    db.add(TopicSkill(topic_id=topic_formal.id, skill_id=skill_vm.id))

    target = CandidateTarget(
        candidate_profile_id=profile.id,
        role_title="Backend Systems Engineer",
        company="Acme",
        is_active=True,
    )
    db.add(target)
    db.flush()

    req = RoleRequirement(
        candidate_target_id=target.id,
        requirement_text="Virtual Memory",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
        skill_id=skill_vm.id,
    )
    db.add(req)
    db.flush()

    # Study materials (2 published + 1 draft on topic_formal, 1 published on topic_general)
    sm_1 = StudyMaterial(
        identifier="vm-notes-1",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_formal.id,
        material_type=StudyMaterialType.EXPLANATION,
        title="Paging Guide",
        summary="Paging summary",
        body_markdown="# Paging",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=20,
        order_index=1,
        content_hash=hashlib.sha256(b"vm-notes-1").hexdigest(),
    )
    sm_2 = StudyMaterial(
        identifier="vm-notes-2",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_formal.id,
        material_type=StudyMaterialType.REVISION_NOTE,
        title="TLB Revision",
        summary="TLB summary",
        body_markdown="# TLB",
        difficulty=LearningDifficulty.INTERMEDIATE,
        estimated_minutes=15,
        order_index=2,
        content_hash=hashlib.sha256(b"vm-notes-2").hexdigest(),
    )
    sm_draft = StudyMaterial(
        identifier="vm-notes-draft",
        version=1,
        status=ContentStatus.DRAFT,
        topic_id=topic_formal.id,
        material_type=StudyMaterialType.EXPLANATION,
        title="Draft VM",
        summary="Draft",
        body_markdown="# Draft",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=10,
        order_index=3,
        content_hash=hashlib.sha256(b"vm-notes-draft").hexdigest(),
    )
    sm_gen = StudyMaterial(
        identifier="sched-notes-1",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_general.id,
        material_type=StudyMaterialType.EXPLANATION,
        title="CPU Scheduling Intro",
        summary="Scheduling summary",
        body_markdown="# Scheduling",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=25,
        order_index=1,
        content_hash=hashlib.sha256(b"sched-notes-1").hexdigest(),
    )
    db.add_all([sm_1, sm_2, sm_draft, sm_gen])

    # External resources (1 available + 1 unavailable on topic_formal)
    er_avail = ExternalResource(
        url="https://example.com/vm",
        normalized_url="https://example.com/vm",
        title="OSDev Paging",
        description="Paging reference",
        provider="OSDev",
        resource_type=ExternalResourceType.DOCUMENTATION,
        difficulty=LearningDifficulty.INTERMEDIATE,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.PUBLISHED,
        availability_status=ResourceAvailabilityStatus.AVAILABLE,
    )
    er_unavail = ExternalResource(
        url="https://example.com/broken",
        normalized_url="https://example.com/broken",
        title="Broken Link",
        description="Unavailable resource",
        provider="Broken",
        resource_type=ExternalResourceType.TUTORIAL,
        difficulty=LearningDifficulty.BEGINNER,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.PUBLISHED,
        availability_status=ResourceAvailabilityStatus.UNAVAILABLE,
    )
    db.add_all([er_avail, er_unavail])
    db.flush()
    db.add(
        ExternalResourceTopic(
            external_resource_id=er_avail.id,
            topic_id=topic_formal.id,
            order_index=1,
        )
    )
    db.add(
        ExternalResourceTopic(
            external_resource_id=er_unavail.id,
            topic_id=topic_formal.id,
            order_index=2,
        )
    )

    # Practice items (1 published on topic_formal, 1 published on topic_general)
    pi_formal = PracticeItem(
        identifier="vm-q1",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_formal.id,
        question_type=PracticeQuestionType.MCQ,
        title="VM Q1",
        prompt_markdown="What is a TLB?",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=5,
        candidate_payload={"choices": [{"id": "a", "text": "Cache"}]},
        evaluator_config={"correct_option_ids": ["a"]},
        content_hash=hashlib.sha256(b"vm-q1").hexdigest(),
    )
    pi_gen = PracticeItem(
        identifier="sched-q1",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_general.id,
        question_type=PracticeQuestionType.MCQ,
        title="Sched Q1",
        prompt_markdown="What is Round Robin?",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=5,
        candidate_payload={"choices": [{"id": "a", "text": "Preemptive"}]},
        evaluator_config={"correct_option_ids": ["a"]},
        content_hash=hashlib.sha256(b"sched-q1").hexdigest(),
    )
    db.add_all([pi_formal, pi_gen])
    db.commit()

    return {
        "disc": disc,
        "subj": subj,
        "topic_formal": topic_formal,
        "topic_general": topic_general,
        "target": target,
        "sm_1": sm_1,
        "sm_2": sm_2,
        "sm_draft": sm_draft,
        "sm_gen": sm_gen,
        "er_avail": er_avail,
        "er_unavail": er_unavail,
        "pi_formal": pi_formal,
        "pi_gen": pi_gen,
    }


def test_create_study_plan_from_preparation_modes_toggles_and_invariants(
    api_env: tuple[TestClient, Session],
) -> None:
    client, db = api_env
    _, profile, headers = _create_user_with_headers(client, db, prefix="modes")
    _, _, other_headers = _create_user_with_headers(client, db, prefix="other")
    world = _seed_prep_world(db, profile)
    topic_formal: Topic = world["topic_formal"]  # type: ignore[assignment]
    topic_general: Topic = world["topic_general"]  # type: ignore[assignment]
    target: CandidateTarget = world["target"]  # type: ignore[assignment]
    sm_1: StudyMaterial = world["sm_1"]  # type: ignore[assignment]
    sm_draft: StudyMaterial = world["sm_draft"]  # type: ignore[assignment]
    er_avail: ExternalResource = world["er_avail"]  # type: ignore[assignment]
    er_unavail: ExternalResource = world["er_unavail"]  # type: ignore[assignment]
    pi_formal: PracticeItem = world["pi_formal"]  # type: ignore[assignment]

    # Unauthenticated -> 401
    assert (
        client.post(
            "/api/v1/study-plans/from-preparation",
            json={"title": "Unauth Plan"},
        ).status_code
        == status.HTTP_401_UNAUTHORIZED
    )

    # 1. FORMAL_TARGET mode: only formal target topic, excludes UNAVAILABLE & DRAFT, honors limit=1
    r_formal = client.post(
        "/api/v1/study-plans/from-preparation",
        headers=headers,
        json={
            "title": "Formal Target Prep",
            "mode": "FORMAL_TARGET",
            "target_id": str(target.id),
            "items_per_group_limit": 1,
            "default_week_number": 2,
        },
    )
    assert r_formal.status_code == status.HTTP_201_CREATED, r_formal.text
    formal_plan = r_formal.json()
    assert formal_plan["status"] == "ACTIVE"
    assert [t["topic_id"] for t in formal_plan["topics"]] == [str(topic_formal.id)]
    assert formal_plan["topics"][0]["status"] == "NOT_STARTED"
    acts = formal_plan["topics"][0]["activities"]
    act_refs = {a["activity_reference_id"] for a in acts}
    assert act_refs == {str(sm_1.id), str(er_avail.id), str(pi_formal.id)}
    assert str(sm_draft.id) not in act_refs
    assert str(er_unavail.id) not in act_refs
    assert all(
        a["status"] == "PLANNED"
        and a["candidate_completed_at"] is None
        and a["week_number"] == 2
        for a in acts
    )

    # 2. GENERAL mode with resource toggles (practice_items only)
    r_gen = client.post(
        "/api/v1/study-plans/from-preparation",
        headers=headers,
        json={
            "title": "General Prep",
            "mode": "GENERAL",
            "include_study_materials": False,
            "include_external_resources": False,
            "include_practice_items": True,
        },
    )
    assert r_gen.status_code == status.HTTP_201_CREATED, r_gen.text
    gen_topics = r_gen.json()["topics"]
    assert {t["topic_id"] for t in gen_topics} == {
        str(topic_formal.id),
        str(topic_general.id),
    }
    for t in gen_topics:
        assert all(a["activity_type"] == "PRACTICE_ITEM" for a in t["activities"])

    # GENERAL mode rejects target_id -> 422
    assert (
        client.post(
            "/api/v1/study-plans/from-preparation",
            headers=headers,
            json={
                "title": "Invalid General",
                "mode": "GENERAL",
                "target_id": str(target.id),
            },
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )

    # 3. COMBINED mode with selected_topic_ids
    r_comb = client.post(
        "/api/v1/study-plans/from-preparation",
        headers=headers,
        json={
            "title": "Selected Topic Plan",
            "mode": "COMBINED",
            "selected_topic_ids": [str(topic_general.id)],
        },
    )
    assert r_comb.status_code == status.HTTP_201_CREATED
    assert [t["topic_id"] for t in r_comb.json()["topics"]] == [str(topic_general.id)]

    # Cross-user target -> 404
    assert (
        client.post(
            "/api/v1/study-plans/from-preparation",
            headers=other_headers,
            json={
                "title": "Stolen Target",
                "mode": "FORMAL_TARGET",
                "target_id": str(target.id),
            },
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # Zero formal assessment / evidence / skill / claim side effects
    for model in (
        AssessmentAttempt,
        EvidenceItem,
        VerificationResult,
        CandidateClaim,
        CandidateSkill,
    ):
        assert db.execute(select(func.count(model.id))).scalar_one() == 0


def test_import_into_existing_plan_idempotency_and_status_preservation(
    api_env: tuple[TestClient, Session],
) -> None:
    client, db = api_env
    _, profile, headers = _create_user_with_headers(client, db, prefix="import")
    _, _, other_headers = _create_user_with_headers(client, db, prefix="imp_other")
    world = _seed_prep_world(db, profile)
    topic_formal: Topic = world["topic_formal"]  # type: ignore[assignment]
    topic_general: Topic = world["topic_general"]  # type: ignore[assignment]
    sm_1: StudyMaterial = world["sm_1"]  # type: ignore[assignment]

    # Create an existing plan with topic_formal pre-seeded and marked IN_PROGRESS + SKIPPED activity
    plan_res = client.post(
        "/api/v1/study-plans",
        headers=headers,
        json={"title": "Existing Plan"},
    )
    assert plan_res.status_code == status.HTTP_201_CREATED
    plan_id = plan_res.json()["id"]

    add_t = client.post(
        f"/api/v1/study-plans/{plan_id}/topics",
        headers=headers,
        json={"topic_id": str(topic_formal.id), "order_index": 0},
    )
    assert add_t.status_code == status.HTTP_201_CREATED
    pt_id = add_t.json()["id"]

    # Mark topic IN_PROGRESS and add sm_1 as SKIPPED + candidate_completed_at set
    client.patch(
        f"/api/v1/study-plans/{plan_id}/topics/{pt_id}",
        headers=headers,
        json={"status": "IN_PROGRESS"},
    )
    add_a = client.post(
        f"/api/v1/study-plans/{plan_id}/topics/{pt_id}/activities",
        headers=headers,
        json={
            "activity_type": "STUDY_MATERIAL",
            "activity_reference_id": str(sm_1.id),
            "week_number": 3,
        },
    )
    assert add_a.status_code == status.HTTP_201_CREATED
    act_id = add_a.json()["id"]
    assert (
        client.patch(
            f"/api/v1/study-plans/{plan_id}/activities/{act_id}",
            headers=headers,
            json={"status": "SKIPPED"},
        ).status_code
        == status.HTTP_200_OK
    )
    assert (
        client.put(
            f"/api/v1/study-plans/{plan_id}/activities/{act_id}/completion",
            headers=headers,
            json={"completed": True},
        ).status_code
        == status.HTTP_200_OK
    )

    # Pause the plan — import must still be permitted on PAUSED plans
    assert (
        client.post(f"/api/v1/study-plans/{plan_id}/pause", headers=headers).status_code
        == status.HTTP_200_OK
    )

    # Import COMBINED preparation recommendations
    imp1 = client.post(
        f"/api/v1/study-plans/{plan_id}/import-preparation",
        headers=headers,
        json={"mode": "COMBINED", "items_per_group_limit": 2},
    )
    assert imp1.status_code == status.HTTP_200_OK, imp1.text
    b1 = imp1.json()
    assert b1["reused_topics_count"] == 1
    assert b1["added_topics_count"] == 1
    assert b1["skipped_duplicate_activities_count"] == 1  # sm_1 skipped
    assert b1["added_activities_count"] >= 3

    # Verify existing topic status, order_index, and SKIPPED/completed activity untouched
    topics_by_tid = {t["topic_id"]: t for t in b1["plan"]["topics"]}
    formal_t = topics_by_tid[str(topic_formal.id)]
    general_t = topics_by_tid[str(topic_general.id)]
    assert formal_t["status"] == "IN_PROGRESS"
    assert formal_t["order_index"] == 0
    assert general_t["order_index"] == 1  # appended after max existing order_index (0)
    preserved_act = next(a for a in formal_t["activities"] if a["id"] == act_id)
    assert preserved_act["status"] == "SKIPPED"
    assert preserved_act["candidate_completed_at"] is not None
    assert preserved_act["week_number"] == 3

    # Second identical import is completely idempotent
    imp2 = client.post(
        f"/api/v1/study-plans/{plan_id}/import-preparation",
        headers=headers,
        json={"mode": "COMBINED", "items_per_group_limit": 2},
    )
    assert imp2.status_code == status.HTTP_200_OK
    b2 = imp2.json()
    assert b2["added_topics_count"] == 0
    assert b2["reused_topics_count"] == 2
    assert b2["added_activities_count"] == 0
    assert b2["skipped_duplicate_activities_count"] == b1["added_activities_count"] + 1

    # Cross-user import -> 404
    assert (
        client.post(
            f"/api/v1/study-plans/{plan_id}/import-preparation",
            headers=other_headers,
            json={"mode": "GENERAL"},
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # Completed plan rejects import -> 409
    client.post(f"/api/v1/study-plans/{plan_id}/complete", headers=headers)
    assert (
        client.post(
            f"/api/v1/study-plans/{plan_id}/import-preparation",
            headers=headers,
            json={"mode": "GENERAL"},
        ).status_code
        == status.HTTP_409_CONFLICT
    )


def test_empty_recommendations_filters_and_atomic_rollback(
    api_env: tuple[TestClient, Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, db = api_env
    user, profile, headers = _create_user_with_headers(client, db, prefix="empty_rb")
    world = _seed_prep_world(db, profile)
    target: CandidateTarget = world["target"]  # type: ignore[assignment]

    # Empty recommendations when gap_category matches nothing -> 422 and no plan created
    plans_before = db.execute(select(func.count(StudyPlan.id))).scalar_one()
    r_empty = client.post(
        "/api/v1/study-plans/from-preparation",
        headers=headers,
        json={
            "title": "Empty Gap Plan",
            "mode": "FORMAL_TARGET",
            "target_id": str(target.id),
            "gap_category": "UNMAPPED_REQUIREMENT",
        },
    )
    assert r_empty.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert db.execute(select(func.count(StudyPlan.id))).scalar_one() == plans_before

    # Unknown selected_topic_ids -> 422 and no plan created
    r_no_match = client.post(
        "/api/v1/study-plans/from-preparation",
        headers=headers,
        json={
            "title": "No Match Plan",
            "mode": "GENERAL",
            "selected_topic_ids": [str(uuid.uuid4())],
        },
    )
    assert r_no_match.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert db.execute(select(func.count(StudyPlan.id))).scalar_one() == plans_before

    # Atomic rollback on DB error mid-creation
    svc = StudyPlanPreparationService(db)
    original_add_activity = svc.study_plan_repo.add_activity

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("Simulated DB failure mid-materialization")

    monkeypatch.setattr(svc.study_plan_repo, "add_activity", _boom)
    with pytest.raises(RuntimeError, match="Simulated DB failure"):
        svc.create_from_preparation(user, title="Rollback Plan")
    monkeypatch.setattr(svc.study_plan_repo, "add_activity", original_add_activity)

    assert db.execute(select(func.count(StudyPlan.id))).scalar_one() == plans_before
    assert db.execute(select(func.count(StudyPlanTopic.id))).scalar_one() == 0
    assert db.execute(select(func.count(PlannedActivity.id))).scalar_one() == 0


def test_combined_mode_overlap_dedup_and_group_limits(
    api_env: tuple[TestClient, Session],
) -> None:
    """COMBINED without selected_topic_ids deduplicates overlapping formal/general topics and caps per group."""
    client, db = api_env
    _, profile, headers = _create_user_with_headers(client, db, prefix="comb_overlap")
    world = _seed_prep_world(db, profile)
    topic_formal: Topic = world["topic_formal"]  # type: ignore[assignment]
    topic_general: Topic = world["topic_general"]  # type: ignore[assignment]
    sm_1: StudyMaterial = world["sm_1"]  # type: ignore[assignment]
    sm_2: StudyMaterial = world["sm_2"]  # type: ignore[assignment]

    r = client.post(
        "/api/v1/study-plans/from-preparation",
        headers=headers,
        json={
            "title": "Combined Overlap Plan",
            "mode": "COMBINED",
            "items_per_group_limit": 1,
        },
    )
    assert r.status_code == status.HTTP_201_CREATED, r.text
    plan = r.json()
    # topic_formal appears in both formal & general -> appears once, formal-first
    assert [t["topic_id"] for t in plan["topics"]] == [
        str(topic_formal.id),
        str(topic_general.id),
    ]
    # Study material count for topic_formal must respect items_per_group_limit=1
    formal_acts = plan["topics"][0]["activities"]
    formal_sm_ids = [
        a["activity_reference_id"]
        for a in formal_acts
        if a["activity_type"] == "STUDY_MATERIAL"
    ]
    assert len(formal_sm_ids) == 1
    assert formal_sm_ids[0] in {str(sm_1.id), str(sm_2.id)}


def test_pagination_beyond_50_topics_and_selected_topic_past_page_one(
    api_env: tuple[TestClient, Session],
) -> None:
    """More than 50 topics paginate cleanly and selected_topic_ids past index 49 materializes."""
    client, db = api_env
    _, profile, headers = _create_user_with_headers(client, db, prefix="page55")

    disc = EngineeringDiscipline(
        identifier="cse-55",
        name="CS 55",
        description="CS 55 discipline",
        is_active=True,
    )
    subj = Subject(
        identifier="algo-55",
        name="Algorithms 55",
        description="Algorithms subject",
        is_active=True,
    )
    db.add_all([disc, subj])
    db.flush()
    db.add(
        DisciplineSubject(
            discipline_id=disc.id,
            subject_id=subj.id,
            is_core=True,
            order_index=1,
        )
    )
    db.add(
        CandidateDiscipline(
            candidate_profile_id=profile.id,
            discipline_id=disc.id,
        )
    )

    topics: list[Topic] = []
    for i in range(55):
        t = Topic(
            subject_id=subj.id,
            identifier=f"topic-{i:03d}",
            name=f"Topic {i:03d}",
            description=f"Desc {i}",
            order_index=i,
            is_active=True,
        )
        topics.append(t)
    db.add_all(topics)
    db.commit()

    # 1. All 55 topics are materialized in GENERAL mode (not truncated at 50)
    r_all = client.post(
        "/api/v1/study-plans/from-preparation",
        headers=headers,
        json={
            "title": "All 55 Topics Plan",
            "mode": "GENERAL",
        },
    )
    assert r_all.status_code == status.HTTP_201_CREATED, r_all.text
    assert len(r_all.json()["topics"]) == 55

    # 2. Explicitly selecting a topic at index 54 (beyond page 1) succeeds
    target_topic = topics[54]
    r_sel = client.post(
        "/api/v1/study-plans/from-preparation",
        headers=headers,
        json={
            "title": "Topic 54 Only",
            "mode": "GENERAL",
            "selected_topic_ids": [str(target_topic.id)],
        },
    )
    assert r_sel.status_code == status.HTTP_201_CREATED, r_sel.text
    assert [t["topic_id"] for t in r_sel.json()["topics"]] == [str(target_topic.id)]


def test_import_atomic_rollback_and_duplicate_topic_integrity_error(
    api_env: tuple[TestClient, Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mid-import DB failure rolls back topic + activity inserts; uq_study_plan_topics_plan_topic maps to 409."""
    client, db = api_env
    user, profile, headers = _create_user_with_headers(client, db, prefix="imp_rb")
    world = _seed_prep_world(db, profile)
    topic_formal: Topic = world["topic_formal"]  # type: ignore[assignment]

    # Create an existing plan with topic_formal already present
    plan_res = client.post(
        "/api/v1/study-plans",
        headers=headers,
        json={"title": "Import Rollback Plan"},
    )
    assert plan_res.status_code == status.HTTP_201_CREATED
    plan_id = uuid.UUID(plan_res.json()["id"])

    add_t = client.post(
        f"/api/v1/study-plans/{plan_id}/topics",
        headers=headers,
        json={"topic_id": str(topic_formal.id), "order_index": 0},
    )
    assert add_t.status_code == status.HTTP_201_CREATED

    topics_before = db.execute(select(func.count(StudyPlanTopic.id))).scalar_one()
    acts_before = db.execute(select(func.count(PlannedActivity.id))).scalar_one()

    svc = StudyPlanPreparationService(db)
    original_add_activity = svc.study_plan_repo.add_activity

    def _boom_after_topic_insert(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("Simulated failure after topic insert")

    monkeypatch.setattr(svc.study_plan_repo, "add_activity", _boom_after_topic_insert)
    with pytest.raises(RuntimeError, match="Simulated failure after topic insert"):
        svc.import_from_preparation(user, plan_id, mode=PreparationPlanMode.COMBINED)
    monkeypatch.setattr(svc.study_plan_repo, "add_activity", original_add_activity)

    # New topic_general + activities must all be rolled back
    assert (
        db.execute(select(func.count(StudyPlanTopic.id))).scalar_one() == topics_before
    )
    assert (
        db.execute(select(func.count(PlannedActivity.id))).scalar_one() == acts_before
    )

    # Narrowly translate uq_study_plan_topics_plan_topic IntegrityError -> StudyPlanConflictError (409)
    def _raise_dup_topic(*_args: object, **_kwargs: object) -> None:
        raise IntegrityError(
            "INSERT INTO study_plan_topics",
            {},
            Exception(
                "UNIQUE constraint failed: study_plan_topics.study_plan_id, study_plan_topics.topic_id"
            ),
        )

    monkeypatch.setattr(svc.study_plan_repo, "add_plan_topic", _raise_dup_topic)
    with pytest.raises(StudyPlanConflictError):
        svc.import_from_preparation(user, plan_id, mode=PreparationPlanMode.COMBINED)

    # Unrelated IntegrityError is re-raised
    def _raise_unrelated(*_args: object, **_kwargs: object) -> None:
        raise IntegrityError(
            "INSERT", {}, Exception("NOT NULL constraint failed: other")
        )

    monkeypatch.setattr(svc.study_plan_repo, "add_plan_topic", _raise_unrelated)
    with pytest.raises(IntegrityError):
        svc.import_from_preparation(user, plan_id, mode=PreparationPlanMode.COMBINED)
