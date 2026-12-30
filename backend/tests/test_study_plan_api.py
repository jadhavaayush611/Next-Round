import hashlib
import uuid
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.api.endpoints.study_plans import get_study_plan_service
from app.core.security import get_password_hash
from app.db.session import Base, get_db
from app.models.assessment_attempt import AssessmentAttempt
from app.models.candidate_profile import CandidateProfile
from app.models.candidate_skill import CandidateSkill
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
    PracticeItem,
    PracticeQuestionType,
    PracticeSession,
)
from app.models.study_plan import PlannedActivity
from app.models.taxonomy import (
    LearningObjective,
    PrerequisiteType,
    Subject,
    Topic,
    TopicPrerequisite,
)
from app.models.user import User
from app.models.verification_result import VerificationResult
from app.services.study_plan_service import StudyPlanError
from main import app
from tests.postgres_harness import PostgresSchemaHarness


def _sha256(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _create_user_headers(
    client: TestClient, db: Session, *, prefix: str, create_profile: bool = True
) -> tuple[User, dict[str, str]]:
    uid = uuid.uuid4().hex[:8]
    email = f"{prefix}_{uid}@nextround.in"
    user = User(
        email=email,
        hashed_password=get_password_hash("StrongPassword123!"),
        name=f"User {uid}",
        role="user",
        is_active=True,
        username=f"{prefix}_{uid}",
    )
    db.add(user)
    db.flush()
    if create_profile:
        db.add(CandidateProfile(user_id=user.id))
    db.commit()

    login_res = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "StrongPassword123!"},
    )
    assert login_res.status_code == status.HTTP_200_OK, login_res.text
    token = login_res.json()["access_token"]
    return user, {"Authorization": f"Bearer {token}"}


def _seed_api_dataset(client: TestClient, db: Session) -> dict[str, Any]:
    u1, h1 = _create_user_headers(client, db, prefix="sp_api_u1", create_profile=True)
    u2, h2 = _create_user_headers(client, db, prefix="sp_api_u2", create_profile=True)
    _, h_no_profile = _create_user_headers(
        client, db, prefix="sp_api_noprof", create_profile=False
    )

    uid = uuid.uuid4().hex[:8]
    subj = Subject(identifier=f"algo-{uid}", name="Algorithms", description="Algo")
    db.add(subj)
    db.flush()

    t_prereq = Topic(
        subject_id=subj.id,
        identifier=f"t-prereq-{uid}",
        name="Recursion",
        description="Prereq",
        order_index=0,
    )
    t_main = Topic(
        subject_id=subj.id,
        identifier=f"t-main-{uid}",
        name="Dynamic Programming",
        description="Main",
        order_index=1,
    )
    t_other = Topic(
        subject_id=subj.id,
        identifier=f"t-other-{uid}",
        name="Graphs",
        description="Other",
        order_index=2,
    )
    t_inactive = Topic(
        subject_id=subj.id,
        identifier=f"t-inact-{uid}",
        name="Inactive",
        description="Inactive",
        order_index=3,
        is_active=False,
    )
    db.add_all([t_prereq, t_main, t_other, t_inactive])
    db.flush()

    db.add(
        TopicPrerequisite(
            topic_id=t_main.id,
            prerequisite_topic_id=t_prereq.id,
            relationship_type=PrerequisiteType.REQUIRED,
        )
    )

    lo_main = LearningObjective(
        topic_id=t_main.id,
        identifier=f"lo-main-{uid}",
        title="Main LO",
        description="Active main LO",
        is_active=True,
    )
    lo_other = LearningObjective(
        topic_id=t_other.id,
        identifier=f"lo-other-{uid}",
        title="Other LO",
        description="Active other LO",
        is_active=True,
    )
    db.add_all([lo_main, lo_other])
    db.flush()

    sm_v1 = StudyMaterial(
        topic_id=t_main.id,
        identifier=f"sm-dp-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="DP Guide v1",
        summary="v1",
        body_markdown="# Secret body v1",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=15,
        content_hash=_sha256(f"sm1-{uid}"),
    )
    sm_v2 = StudyMaterial(
        topic_id=t_main.id,
        learning_objective_id=lo_main.id,
        identifier=f"sm-dp-{uid}",
        version=2,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="DP Guide v2",
        summary="v2",
        body_markdown="# Secret body v2",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=20,
        content_hash=_sha256(f"sm2-{uid}"),
    )
    sm_draft = StudyMaterial(
        topic_id=t_main.id,
        identifier=f"sm-draft-{uid}",
        version=1,
        status=ContentStatus.DRAFT,
        material_type=StudyMaterialType.REVISION_NOTE,
        title="Draft",
        summary="Draft",
        body_markdown="# Draft",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"smd-{uid}"),
    )
    sm_mismatched_lo = StudyMaterial(
        topic_id=t_main.id,
        learning_objective_id=lo_other.id,
        identifier=f"sm-mm-lo-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="Mismatch LO",
        summary="Mismatch",
        body_markdown="# Mismatch",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"smmmlo-{uid}"),
    )

    er_ok = ExternalResource(
        url=f"https://example.com/dp-{uid}",
        normalized_url=f"https://example.com/dp-{uid}",
        title="DP Video",
        description="Video",
        provider="Example",
        resource_type=ExternalResourceType.VIDEO,
        difficulty=LearningDifficulty.INTERMEDIATE,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.PUBLISHED,
        availability_status=ResourceAvailabilityStatus.AVAILABLE,
    )
    er_unavail = ExternalResource(
        url=f"https://example.com/dead-{uid}",
        normalized_url=f"https://example.com/dead-{uid}",
        title="Dead Link",
        description="Dead",
        provider="Example",
        resource_type=ExternalResourceType.TUTORIAL,
        difficulty=LearningDifficulty.BEGINNER,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.PUBLISHED,
        availability_status=ResourceAvailabilityStatus.UNAVAILABLE,
    )

    pi_v1 = PracticeItem(
        identifier=f"pi-dp-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=t_main.id,
        question_type=PracticeQuestionType.MCQ,
        title="DP MCQ v1",
        prompt_markdown="Q1?",
        difficulty=LearningDifficulty.BEGINNER,
        evaluator_config={"correct": "A"},
        explanation_markdown="PRIVATE_EXPLANATION_V1",
        content_hash=_sha256(f"pi1-{uid}"),
    )
    pi_v2 = PracticeItem(
        identifier=f"pi-dp-{uid}",
        version=2,
        status=ContentStatus.PUBLISHED,
        topic_id=t_main.id,
        learning_objective_id=lo_main.id,
        question_type=PracticeQuestionType.MCQ,
        title="DP MCQ v2",
        prompt_markdown="Q2?",
        difficulty=LearningDifficulty.BEGINNER,
        evaluator_config={"correct": "B"},
        explanation_markdown="PRIVATE_EXPLANATION_V2",
        content_hash=_sha256(f"pi2-{uid}"),
    )

    db.add_all(
        [
            sm_v1,
            sm_v2,
            sm_draft,
            sm_mismatched_lo,
            er_ok,
            er_unavail,
            pi_v1,
            pi_v2,
        ]
    )
    db.flush()
    db.add_all(
        [
            ExternalResourceTopic(
                external_resource_id=er_ok.id, topic_id=t_main.id, order_index=0
            ),
            ExternalResourceTopic(
                external_resource_id=er_unavail.id, topic_id=t_main.id, order_index=1
            ),
        ]
    )
    db.commit()

    return {
        "u1": u1,
        "u2": u2,
        "h1": h1,
        "h2": h2,
        "h_no_profile": h_no_profile,
        "t_prereq": t_prereq,
        "t_main": t_main,
        "t_other": t_other,
        "t_inactive": t_inactive,
        "sm_v1": sm_v1,
        "sm_v2": sm_v2,
        "sm_draft": sm_draft,
        "sm_mismatched_lo": sm_mismatched_lo,
        "er_ok": er_ok,
        "er_unavail": er_unavail,
        "pi_v1": pi_v1,
        "pi_v2": pi_v2,
    }


def _assert_no_private_keys(payload: Any) -> None:
    forbidden = {"evaluator_config", "explanation_markdown", "body_markdown"}
    if isinstance(payload, dict):
        assert forbidden.isdisjoint(payload.keys())
        for v in payload.values():
            _assert_no_private_keys(v)
    elif isinstance(payload, list):
        for item in payload:
            _assert_no_private_keys(item)


def _run_api_end_to_end_assertions(
    client: TestClient, db: Session, ctx: dict[str, Any]
) -> None:
    h1: dict[str, str] = ctx["h1"]
    h2: dict[str, str] = ctx["h2"]
    h_no_profile: dict[str, str] = ctx["h_no_profile"]
    t_prereq: Topic = ctx["t_prereq"]
    t_main: Topic = ctx["t_main"]
    t_other: Topic = ctx["t_other"]
    t_inactive: Topic = ctx["t_inactive"]
    sm_v1: StudyMaterial = ctx["sm_v1"]
    sm_v2: StudyMaterial = ctx["sm_v2"]
    sm_draft: StudyMaterial = ctx["sm_draft"]
    sm_mismatched_lo: StudyMaterial = ctx["sm_mismatched_lo"]
    er_ok: ExternalResource = ctx["er_ok"]
    er_unavail: ExternalResource = ctx["er_unavail"]
    pi_v1: PracticeItem = ctx["pi_v1"]
    pi_v2: PracticeItem = ctx["pi_v2"]

    # 1. Authentication & missing profile
    assert client.get("/api/v1/study-plans").status_code == status.HTTP_401_UNAUTHORIZED
    assert (
        client.post("/api/v1/study-plans", json={"title": "Plan"}).status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        client.post(
            "/api/v1/study-plans", json={"title": "Plan"}, headers=h_no_profile
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # 2. Extra field forbidden & invalid create input
    assert (
        client.post(
            "/api/v1/study-plans",
            json={"title": "Plan", "unexpected": 1},
            headers=h1,
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )
    assert (
        client.post(
            "/api/v1/study-plans",
            json={"title": "   ", "weekly_study_minutes": 60},
            headers=h1,
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )

    # 3. Multiple ACTIVE plans + pagination + status filter
    res_p1 = client.post(
        "/api/v1/study-plans",
        json={
            "title": "Plan One",
            "description": "Initial desc",
            "start_date": "2026-07-01",
            "target_date": "2026-08-01",
            "weekly_study_minutes": 180,
        },
        headers=h1,
    )
    assert res_p1.status_code == status.HTTP_201_CREATED, res_p1.text
    p1 = res_p1.json()
    p1_id = p1["id"]
    assert p1["status"] == "ACTIVE"

    res_p2 = client.post(
        "/api/v1/study-plans",
        json={"title": "Plan Two"},
        headers=h1,
    )
    assert res_p2.status_code == status.HTTP_201_CREATED
    p2_id = res_p2.json()["id"]

    res_list = client.get(
        "/api/v1/study-plans?status=ACTIVE&limit=1&offset=0", headers=h1
    )
    assert res_list.status_code == status.HTTP_200_OK
    assert res_list.headers["X-Total-Count"] == "2"
    list_body = res_list.json()
    assert list_body["total"] == 2
    assert len(list_body["items"]) == 1

    # 4. PATCH omission vs explicit null
    res_patch_omit = client.patch(
        f"/api/v1/study-plans/{p1_id}",
        json={"title": "Plan One Updated"},
        headers=h1,
    )
    assert res_patch_omit.status_code == status.HTTP_200_OK
    assert res_patch_omit.json()["title"] == "Plan One Updated"
    assert res_patch_omit.json()["description"] == "Initial desc"
    assert res_patch_omit.json()["weekly_study_minutes"] == 180

    res_patch_null = client.patch(
        f"/api/v1/study-plans/{p1_id}",
        json={"description": None, "target_date": None, "weekly_study_minutes": None},
        headers=h1,
    )
    assert res_patch_null.status_code == status.HTTP_200_OK
    assert res_patch_null.json()["description"] is None
    assert res_patch_null.json()["target_date"] is None
    assert res_patch_null.json()["weekly_study_minutes"] is None

    # Non-nullable PATCH fields reject explicit null
    assert (
        client.patch(
            f"/api/v1/study-plans/{p1_id}",
            json={"start_date": None},
            headers=h1,
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )

    # 5. Cross-candidate ownership isolation -> 404
    assert (
        client.get(f"/api/v1/study-plans/{p1_id}", headers=h2).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        client.patch(
            f"/api/v1/study-plans/{p1_id}", json={"title": "Hijack"}, headers=h2
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        client.post(f"/api/v1/study-plans/{p1_id}/pause", headers=h2).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # 6. Lifecycle transitions & invalid state conflicts (409)
    assert (
        client.post(f"/api/v1/study-plans/{p1_id}/resume", headers=h1).status_code
        == status.HTTP_409_CONFLICT
    )
    assert (
        client.post(f"/api/v1/study-plans/{p1_id}/pause", headers=h1).status_code
        == status.HTTP_200_OK
    )
    assert (
        client.post(f"/api/v1/study-plans/{p1_id}/resume", headers=h1).status_code
        == status.HTTP_200_OK
    )
    assert (
        client.post(f"/api/v1/study-plans/{p1_id}/complete", headers=h1).status_code
        == status.HTTP_200_OK
    )
    # COMPLETED is read-only until reopened
    assert (
        client.patch(
            f"/api/v1/study-plans/{p1_id}", json={"title": "Blocked"}, headers=h1
        ).status_code
        == status.HTTP_409_CONFLICT
    )
    assert (
        client.post(f"/api/v1/study-plans/{p1_id}/reopen", headers=h1).status_code
        == status.HTTP_200_OK
    )

    # Archive p2 -> permanently read-only
    assert (
        client.post(f"/api/v1/study-plans/{p2_id}/archive", headers=h1).status_code
        == status.HTTP_200_OK
    )
    assert (
        client.post(f"/api/v1/study-plans/{p2_id}/reopen", headers=h1).status_code
        == status.HTTP_409_CONFLICT
    )

    # 7. Topics: inactive (404), duplicate (409), prerequisite advisories, reorder
    assert (
        client.post(
            f"/api/v1/study-plans/{p1_id}/topics",
            json={"topic_id": str(t_inactive.id)},
            headers=h1,
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    res_t_main = client.post(
        f"/api/v1/study-plans/{p1_id}/topics",
        json={"topic_id": str(t_main.id)},
        headers=h1,
    )
    assert res_t_main.status_code == status.HTTP_201_CREATED
    spt_main_id = res_t_main.json()["id"]

    assert (
        client.post(
            f"/api/v1/study-plans/{p1_id}/topics",
            json={"topic_id": str(t_main.id)},
            headers=h1,
        ).status_code
        == status.HTTP_409_CONFLICT
    )

    res_t_prereq = client.post(
        f"/api/v1/study-plans/{p1_id}/topics",
        json={"topic_id": str(t_prereq.id)},
        headers=h1,
    )
    assert res_t_prereq.status_code == status.HTTP_201_CREATED
    spt_prereq_id = res_t_prereq.json()["id"]

    # Out-of-order advisory present, non-blocking
    res_get_ooo = client.get(f"/api/v1/study-plans/{p1_id}", headers=h1)
    assert res_get_ooo.status_code == status.HTTP_200_OK
    assert any(
        a["advisory_code"] == "PREREQUISITE_SCHEDULED_AFTER_DEPENDENT"
        for a in res_get_ooo.json()["prerequisite_advisories"]
    )

    # Invalid reorder rejected (422), valid reorder resolves advisory
    assert (
        client.put(
            f"/api/v1/study-plans/{p1_id}/topics/reorder",
            json={"ordered_plan_topic_ids": [spt_main_id]},
            headers=h1,
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )
    res_reorder = client.put(
        f"/api/v1/study-plans/{p1_id}/topics/reorder",
        json={"ordered_plan_topic_ids": [spt_prereq_id, spt_main_id]},
        headers=h1,
    )
    assert res_reorder.status_code == status.HTTP_200_OK
    assert [t["id"] for t in res_reorder.json()["topics"]] == [
        spt_prereq_id,
        spt_main_id,
    ]
    assert res_reorder.json()["prerequisite_advisories"] == []

    # Topic update & delete
    res_t_other = client.post(
        f"/api/v1/study-plans/{p1_id}/topics",
        json={"topic_id": str(t_other.id)},
        headers=h1,
    )
    assert res_t_other.status_code == status.HTTP_201_CREATED
    spt_other_id = res_t_other.json()["id"]
    res_t_upd = client.patch(
        f"/api/v1/study-plans/{p1_id}/topics/{spt_other_id}",
        json={"status": "IN_PROGRESS"},
        headers=h1,
    )
    assert res_t_upd.status_code == status.HTTP_200_OK
    assert res_t_upd.json()["status"] == "IN_PROGRESS"
    assert (
        client.delete(
            f"/api/v1/study-plans/{p1_id}/topics/{spt_other_id}", headers=h1
        ).status_code
        == status.HTTP_204_NO_CONTENT
    )

    # 8. Activities: validation, all 3 types, leakage check, independent completion
    assert (
        client.post(
            f"/api/v1/study-plans/{p1_id}/topics/{spt_main_id}/activities",
            json={
                "activity_type": "STUDY_MATERIAL",
                "activity_reference_id": str(uuid.uuid4()),
                "week_number": 1,
            },
            headers=h1,
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    for bad_type, bad_id in (
        ("STUDY_MATERIAL", sm_draft.id),
        ("STUDY_MATERIAL", sm_v1.id),
        ("STUDY_MATERIAL", sm_mismatched_lo.id),
        ("EXTERNAL_RESOURCE", er_unavail.id),
        ("PRACTICE_ITEM", pi_v1.id),
    ):
        assert (
            client.post(
                f"/api/v1/study-plans/{p1_id}/topics/{spt_main_id}/activities",
                json={
                    "activity_type": bad_type,
                    "activity_reference_id": str(bad_id),
                    "week_number": 1,
                },
                headers=h1,
            ).status_code
            == status.HTTP_422_UNPROCESSABLE_CONTENT
        )

    res_sm = client.post(
        f"/api/v1/study-plans/{p1_id}/topics/{spt_main_id}/activities",
        json={
            "activity_type": "STUDY_MATERIAL",
            "activity_reference_id": str(sm_v2.id),
            "week_number": 1,
            "estimated_minutes": 25,
        },
        headers=h1,
    )
    assert res_sm.status_code == status.HTTP_201_CREATED
    res_er = client.post(
        f"/api/v1/study-plans/{p1_id}/topics/{spt_main_id}/activities",
        json={
            "activity_type": "EXTERNAL_RESOURCE",
            "activity_reference_id": str(er_ok.id),
            "week_number": 1,
        },
        headers=h1,
    )
    assert res_er.status_code == status.HTTP_201_CREATED
    res_pi = client.post(
        f"/api/v1/study-plans/{p1_id}/topics/{spt_main_id}/activities",
        json={
            "activity_type": "PRACTICE_ITEM",
            "activity_reference_id": str(pi_v2.id),
            "week_number": 2,
            "estimated_minutes": 15,
        },
        headers=h1,
    )
    assert res_pi.status_code == status.HTTP_201_CREATED
    act_pi_id = res_pi.json()["id"]
    act_er_id = res_er.json()["id"]

    # Skip activity + clear estimated_minutes via explicit null + set/clear completion
    res_skip = client.patch(
        f"/api/v1/study-plans/{p1_id}/activities/{act_pi_id}",
        json={"status": "SKIPPED", "estimated_minutes": None, "week_number": 3},
        headers=h1,
    )
    assert res_skip.status_code == status.HTTP_200_OK
    assert res_skip.json()["status"] == "SKIPPED"
    assert res_skip.json()["estimated_minutes"] is None
    assert res_skip.json()["week_number"] == 3

    res_comp = client.put(
        f"/api/v1/study-plans/{p1_id}/activities/{act_pi_id}/completion",
        json={"completed": True},
        headers=h1,
    )
    assert res_comp.status_code == status.HTTP_200_OK
    assert res_comp.json()["candidate_completed_at"] is not None
    assert res_comp.json()["status"] == "SKIPPED"

    res_uncomp = client.put(
        f"/api/v1/study-plans/{p1_id}/activities/{act_pi_id}/completion",
        json={"completed": False},
        headers=h1,
    )
    assert res_uncomp.status_code == status.HTTP_200_OK
    assert res_uncomp.json()["candidate_completed_at"] is None
    assert res_uncomp.json()["status"] == "SKIPPED"

    # 9. Historical preservation & missing-reference representation
    db.expire_all()
    db.execute(
        update(StudyMaterial)
        .where(StudyMaterial.id == sm_v2.id)
        .values(status=ContentStatus.ARCHIVED)
    )
    db.execute(
        update(PracticeItem)
        .where(PracticeItem.id == pi_v2.id)
        .values(status=ContentStatus.ARCHIVED)
    )
    db.execute(
        update(ExternalResource)
        .where(ExternalResource.id == er_ok.id)
        .values(availability_status=ResourceAvailabilityStatus.UNAVAILABLE)
    )
    db.execute(
        update(PlannedActivity)
        .where(PlannedActivity.id == uuid.UUID(act_er_id))
        .values(activity_reference_id=uuid.uuid4())
    )
    db.commit()

    res_full = client.get(f"/api/v1/study-plans/{p1_id}", headers=h1)
    assert res_full.status_code == status.HTTP_200_OK
    full_json = res_full.json()
    _assert_no_private_keys(full_json)

    acts_by_id = {a["id"]: a for t in full_json["topics"] for a in t["activities"]}
    assert acts_by_id[act_pi_id]["catalog_summary"]["is_available"] is True
    assert acts_by_id[act_pi_id]["catalog_summary"]["status"] == "ARCHIVED"
    assert acts_by_id[act_er_id]["catalog_summary"]["is_available"] is False

    # Delete activity
    assert (
        client.delete(
            f"/api/v1/study-plans/{p1_id}/activities/{act_er_id}", headers=h1
        ).status_code
        == status.HTTP_204_NO_CONTENT
    )

    # 10. Zero side effects on formal/practice tables
    assert db.execute(select(func.count(CandidateSkill.id))).scalar_one() == 0
    assert db.execute(select(func.count(VerificationResult.id))).scalar_one() == 0
    assert db.execute(select(func.count(EvidenceItem.id))).scalar_one() == 0
    assert db.execute(select(func.count(PracticeAttempt.id))).scalar_one() == 0
    assert db.execute(select(func.count(PracticeSession.id))).scalar_one() == 0
    assert db.execute(select(func.count(AssessmentAttempt.id))).scalar_one() == 0


def test_study_plan_api_sqlite_end_to_end(tmp_path: Path) -> None:
    db_file = tmp_path / "study_plan_api_test.db"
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
            ctx = _seed_api_dataset(client, db)
            _run_api_end_to_end_assertions(client, db, ctx)

            # Verify unexpected StudyPlanError maps to generic 500 without leaking details
            class _FailingService:
                def list_plans(self, *_args: Any, **_kwargs: Any) -> Any:
                    raise StudyPlanError("INTERNAL_SECRET_DB_DETAIL")

            app.dependency_overrides[get_study_plan_service] = lambda: _FailingService()
            res_500 = client.get("/api/v1/study-plans", headers=ctx["h1"])
            assert res_500.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
            assert "INTERNAL_SECRET_DB_DETAIL" not in res_500.text
    finally:
        app.dependency_overrides.clear()
        db.close()
        engine.dispose()


@pytest.mark.postgres
def test_study_plan_api_live_postgres_parity(postgres_url: str) -> None:
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_sp_api_")
    try:
        session_factory = harness.setup(use_alembic=True)
        db = session_factory()

        def override_get_db() -> Generator[Session, None, None]:
            req_db = session_factory()
            try:
                yield req_db
            finally:
                req_db.close()

        app.dependency_overrides[get_db] = override_get_db
        try:
            with TestClient(app) as client:
                ctx = _seed_api_dataset(client, db)
                _run_api_end_to_end_assertions(client, db, ctx)
        finally:
            app.dependency_overrides.clear()
            db.close()
    finally:
        harness.teardown()
