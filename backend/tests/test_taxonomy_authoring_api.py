import uuid

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.security import create_access_token, get_password_hash
from app.models.candidate_profile import CandidateProfile
from app.models.competency import Competency, CompetencyDimension
from app.models.learning_content import (
    ContentStatus,
    LearningDifficulty,
    StudyMaterial,
    StudyMaterialType,
)
from app.models.practice import PracticeItem, PracticeQuestionType
from app.models.skill import Skill
from app.models.study_plan import StudyPlan, StudyPlanStatus, StudyPlanTopic
from app.models.user import User


def _create_user(db: Session, role: str) -> User:
    user = User(
        email=f"tax-auth-{role}-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword123!"),
        name=f"Tax {role}",
        role=role,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _auth_headers(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(subject=user.id)}"}


def _seed_skill_and_competency(
    db: Session, *, active_comp: bool = True
) -> tuple[Skill, Competency]:
    tag = uuid.uuid4().hex[:6]
    skill = Skill(
        canonical_name=f"TaxSkill-{tag}",
        category="Systems",
        aliases=[f"ts-{tag}"],
    )
    db.add(skill)
    db.flush()
    comp = Competency(
        identifier=f"tax-comp-{tag}",
        name=f"Tax Comp {tag}",
        description="Competency for taxonomy objective testing.",
        dimension=CompetencyDimension.KNOWLEDGE,
        skill_id=skill.id,
        is_active=active_comp,
    )
    db.add(comp)
    db.commit()
    db.refresh(skill)
    db.refresh(comp)
    return skill, comp


def test_taxonomy_authoring_routes_require_admin(
    client: TestClient, db: Session
) -> None:
    candidate = _create_user(db, "user")
    reviewer = _create_user(db, "reviewer")
    uid = uuid.uuid4()

    routes = [
        ("GET", "/api/v1/taxonomy/authoring/disciplines", None),
        (
            "POST",
            "/api/v1/taxonomy/authoring/disciplines",
            {"identifier": "cs", "name": "CS", "description": "Desc"},
        ),
        ("GET", f"/api/v1/taxonomy/authoring/disciplines/{uid}", None),
        ("PATCH", f"/api/v1/taxonomy/authoring/disciplines/{uid}", {"name": "New"}),
        ("GET", "/api/v1/taxonomy/authoring/subjects", None),
        (
            "POST",
            "/api/v1/taxonomy/authoring/subjects",
            {"identifier": "os", "name": "OS", "description": "Desc"},
        ),
        ("GET", f"/api/v1/taxonomy/authoring/subjects/{uid}", None),
        ("PATCH", f"/api/v1/taxonomy/authoring/subjects/{uid}", {"name": "New"}),
        (
            "POST",
            f"/api/v1/taxonomy/authoring/disciplines/{uid}/subjects",
            {"subject_id": str(uid)},
        ),
        (
            "PATCH",
            f"/api/v1/taxonomy/authoring/disciplines/{uid}/subjects/{uid}",
            {"order_index": 1},
        ),
        (
            "DELETE",
            f"/api/v1/taxonomy/authoring/disciplines/{uid}/subjects/{uid}",
            None,
        ),
        ("GET", "/api/v1/taxonomy/authoring/topics", None),
        (
            "POST",
            "/api/v1/taxonomy/authoring/topics",
            {
                "subject_id": str(uid),
                "identifier": "t1",
                "name": "T1",
                "description": "Desc",
            },
        ),
        ("GET", f"/api/v1/taxonomy/authoring/topics/{uid}", None),
        ("PATCH", f"/api/v1/taxonomy/authoring/topics/{uid}", {"name": "New"}),
        (
            "POST",
            f"/api/v1/taxonomy/authoring/topics/{uid}/skills",
            {"skill_id": str(uid)},
        ),
        ("DELETE", f"/api/v1/taxonomy/authoring/topics/{uid}/skills/{uid}", None),
        (
            "POST",
            f"/api/v1/taxonomy/authoring/topics/{uid}/prerequisites",
            {"prerequisite_topic_id": str(uid)},
        ),
        (
            "DELETE",
            f"/api/v1/taxonomy/authoring/topics/{uid}/prerequisites/{uid}",
            None,
        ),
        ("GET", "/api/v1/taxonomy/authoring/learning-objectives", None),
        (
            "POST",
            "/api/v1/taxonomy/authoring/learning-objectives",
            {
                "topic_id": str(uid),
                "identifier": "lo1",
                "title": "LO1",
                "description": "Desc",
            },
        ),
        ("GET", f"/api/v1/taxonomy/authoring/learning-objectives/{uid}", None),
        (
            "PATCH",
            f"/api/v1/taxonomy/authoring/learning-objectives/{uid}",
            {"title": "New"},
        ),
    ]

    for method, url, payload in routes:
        assert client.request(method, url, json=payload).status_code == 401
        for non_admin in (candidate, reviewer):
            assert (
                client.request(
                    method, url, json=payload, headers=_auth_headers(non_admin)
                ).status_code
                == 403
            )


def test_taxonomy_authoring_crud_associations_prerequisites_and_objectives(
    client: TestClient, db: Session
) -> None:
    admin = _create_user(db, "admin")
    candidate = _create_user(db, "user")
    admin_h = _auth_headers(admin)
    cand_h = _auth_headers(candidate)
    tag = uuid.uuid4().hex[:6]

    skill, active_comp = _seed_skill_and_competency(db, active_comp=True)
    _, inactive_comp = _seed_skill_and_competency(db, active_comp=False)

    # 1. Create & update Discipline (identifier normalized lowercase)
    d_resp = client.post(
        "/api/v1/taxonomy/authoring/disciplines",
        json={
            "identifier": f"  DISC-{tag} ",
            "name": f"Engineering {tag}",
            "description": "Discipline description",
        },
        headers=admin_h,
    )
    assert d_resp.status_code == 201
    disc = d_resp.json()
    assert disc["identifier"] == f"disc-{tag}"

    # Duplicate identifier -> 409
    assert (
        client.post(
            "/api/v1/taxonomy/authoring/disciplines",
            json={
                "identifier": f"disc-{tag}",
                "name": "Dup",
                "description": "Dup",
            },
            headers=admin_h,
        ).status_code
        == 409
    )
    # No hard delete on core entities
    assert (
        client.delete(
            f"/api/v1/taxonomy/authoring/disciplines/{disc['id']}", headers=admin_h
        ).status_code
        == 405
    )

    # 2. Create Subject and attach/reorder/detach on Discipline
    s_resp = client.post(
        "/api/v1/taxonomy/authoring/subjects",
        json={
            "identifier": f"SUBJ-{tag}",
            "name": f"Algorithms {tag}",
            "description": "Algorithms subject",
        },
        headers=admin_h,
    )
    assert s_resp.status_code == 201
    subj = s_resp.json()

    attach_s = client.post(
        f"/api/v1/taxonomy/authoring/disciplines/{disc['id']}/subjects",
        json={"subject_id": subj["id"], "order_index": 2, "is_core": True},
        headers=admin_h,
    )
    assert attach_s.status_code == 201
    assert len(attach_s.json()["disciplines"]) == 1
    assert attach_s.json()["disciplines"][0]["order_index"] == 2

    # Duplicate attach -> 409
    assert (
        client.post(
            f"/api/v1/taxonomy/authoring/disciplines/{disc['id']}/subjects",
            json={"subject_id": subj["id"]},
            headers=admin_h,
        ).status_code
        == 409
    )

    # Reorder & update is_core
    reordered = client.patch(
        f"/api/v1/taxonomy/authoring/disciplines/{disc['id']}/subjects/{subj['id']}",
        json={"order_index": 0, "is_core": False},
        headers=admin_h,
    )
    assert reordered.status_code == 200
    assert reordered.json()["disciplines"][0]["order_index"] == 0
    assert reordered.json()["disciplines"][0]["is_core"] is False

    # 3. Create two Topics under Subject
    t1_resp = client.post(
        "/api/v1/taxonomy/authoring/topics",
        json={
            "subject_id": subj["id"],
            "identifier": f"topic-a-{tag}",
            "name": f"Topic A {tag}",
            "description": "Topic A desc",
            "order_index": 0,
        },
        headers=admin_h,
    )
    t2_resp = client.post(
        "/api/v1/taxonomy/authoring/topics",
        json={
            "subject_id": subj["id"],
            "identifier": f"topic-b-{tag}",
            "name": f"Topic B {tag}",
            "description": "Topic B desc",
            "order_index": 1,
        },
        headers=admin_h,
    )
    assert t1_resp.status_code == 201
    assert t2_resp.status_code == 201
    t1 = t1_resp.json()
    t2 = t2_resp.json()

    # Missing subject -> 404; duplicate topic identifier in same subject -> 409
    assert (
        client.post(
            "/api/v1/taxonomy/authoring/topics",
            json={
                "subject_id": str(uuid.uuid4()),
                "identifier": "x",
                "name": "X",
                "description": "X",
            },
            headers=admin_h,
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/taxonomy/authoring/topics",
            json={
                "subject_id": subj["id"],
                "identifier": f"TOPIC-A-{tag}",
                "name": "Dup",
                "description": "Dup",
            },
            headers=admin_h,
        ).status_code
        == 409
    )

    # 4. TopicSkill attach & detach (missing skill -> 422, duplicate -> 409)
    assert (
        client.post(
            f"/api/v1/taxonomy/authoring/topics/{t1['id']}/skills",
            json={"skill_id": str(uuid.uuid4())},
            headers=admin_h,
        ).status_code
        == 422
    )
    ts_resp = client.post(
        f"/api/v1/taxonomy/authoring/topics/{t1['id']}/skills",
        json={"skill_id": str(skill.id)},
        headers=admin_h,
    )
    assert ts_resp.status_code == 201
    assert [s["skill_id"] for s in ts_resp.json()["skills"]] == [str(skill.id)]
    assert (
        client.post(
            f"/api/v1/taxonomy/authoring/topics/{t1['id']}/skills",
            json={"skill_id": str(skill.id)},
            headers=admin_h,
        ).status_code
        == 409
    )

    # 5. Prerequisites: self-ref -> 422, valid -> 201, duplicate -> 409, cycle -> 409
    assert (
        client.post(
            f"/api/v1/taxonomy/authoring/topics/{t1['id']}/prerequisites",
            json={"prerequisite_topic_id": t1["id"]},
            headers=admin_h,
        ).status_code
        == 422
    )
    p_resp = client.post(
        f"/api/v1/taxonomy/authoring/topics/{t2['id']}/prerequisites",
        json={"prerequisite_topic_id": t1["id"], "relationship_type": "REQUIRED"},
        headers=admin_h,
    )
    assert p_resp.status_code == 201
    assert p_resp.json()["prerequisite_topic_id"] == t1["id"]
    assert (
        client.post(
            f"/api/v1/taxonomy/authoring/topics/{t2['id']}/prerequisites",
            json={"prerequisite_topic_id": t1["id"]},
            headers=admin_h,
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/v1/taxonomy/authoring/topics/{t1['id']}/prerequisites",
            json={"prerequisite_topic_id": t2["id"]},
            headers=admin_h,
        ).status_code
        == 409
    )

    # 6. Learning Objectives: competency validation + nullable clearing + PATCH rules
    assert (
        client.post(
            "/api/v1/taxonomy/authoring/learning-objectives",
            json={
                "topic_id": t1["id"],
                "competency_id": str(uuid.uuid4()),
                "identifier": f"lo-bad-{tag}",
                "title": "Bad",
                "description": "Missing comp",
            },
            headers=admin_h,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/taxonomy/authoring/learning-objectives",
            json={
                "topic_id": t1["id"],
                "competency_id": str(inactive_comp.id),
                "identifier": f"lo-inact-{tag}",
                "title": "Bad",
                "description": "Inactive comp",
            },
            headers=admin_h,
        ).status_code
        == 422
    )

    lo_resp = client.post(
        "/api/v1/taxonomy/authoring/learning-objectives",
        json={
            "topic_id": t1["id"],
            "competency_id": str(active_comp.id),
            "identifier": f"LO-OK-{tag}",
            "title": "Master Topic A",
            "description": "Understand Topic A",
        },
        headers=admin_h,
    )
    assert lo_resp.status_code == 201
    lo = lo_resp.json()
    assert lo["competency_id"] == str(active_comp.id)

    # Empty PATCH and non-nullable null rejected -> 422; nullable competency_id=null clears it
    assert (
        client.patch(
            f"/api/v1/taxonomy/authoring/learning-objectives/{lo['id']}",
            json={},
            headers=admin_h,
        ).status_code
        == 422
    )
    assert (
        client.patch(
            f"/api/v1/taxonomy/authoring/learning-objectives/{lo['id']}",
            json={"title": None},
            headers=admin_h,
        ).status_code
        == 422
    )
    lo_cleared = client.patch(
        f"/api/v1/taxonomy/authoring/learning-objectives/{lo['id']}",
        json={"competency_id": None, "title": "Updated LO"},
        headers=admin_h,
    )
    assert lo_cleared.status_code == 200
    assert lo_cleared.json()["competency_id"] is None
    assert lo_cleared.json()["title"] == "Updated LO"

    # Admin paginated list with X-Total-Count
    lo_list = client.get(
        "/api/v1/taxonomy/authoring/learning-objectives",
        params={"topic_id": t1["id"], "search": tag},
        headers=admin_h,
    )
    assert lo_list.status_code == 200
    assert int(lo_list.headers["X-Total-Count"]) == 1

    # 7. Historical references + candidate-facing inactive isolation
    study_mat = StudyMaterial(
        topic_id=uuid.UUID(t1["id"]),
        identifier=f"mat-{tag}",
        title="Study Mat",
        summary="Short summary",
        material_type=StudyMaterialType.EXPLANATION,
        difficulty=LearningDifficulty.BEGINNER,
        body_markdown="# Guide",
        content_hash="a" * 64,
        status=ContentStatus.PUBLISHED,
        version=1,
    )
    practice_item = PracticeItem(
        topic_id=uuid.UUID(t1["id"]),
        identifier=f"prac-{tag}",
        title="Practice Q",
        question_type=PracticeQuestionType.MCQ,
        difficulty=LearningDifficulty.BEGINNER,
        prompt_markdown="Choose A",
        content_hash="b" * 64,
        status=ContentStatus.PUBLISHED,
        version=1,
    )
    profile = CandidateProfile(user_id=candidate.id)
    db.add(profile)
    db.flush()
    plan = StudyPlan(
        candidate_profile_id=profile.id,
        title=f"Plan {tag}",
        status=StudyPlanStatus.ACTIVE,
    )
    db.add_all([study_mat, practice_item, plan])
    db.flush()
    plan_topic = StudyPlanTopic(
        study_plan_id=plan.id,
        topic_id=uuid.UUID(t1["id"]),
        order_index=0,
    )
    db.add(plan_topic)
    db.commit()

    # Soft-deactivate Topic A
    deact_t1 = client.patch(
        f"/api/v1/taxonomy/authoring/topics/{t1['id']}",
        json={"is_active": False},
        headers=admin_h,
    )
    assert deact_t1.status_code == 200
    assert deact_t1.json()["is_active"] is False

    # Candidate endpoints hide inactive topic, while admin authoring still sees it
    assert (
        client.get(f"/api/v1/taxonomy/topics/{t1['id']}", headers=cand_h).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/taxonomy/authoring/topics/{t1['id']}", headers=admin_h
        ).status_code
        == 200
    )

    # Historical references remain intact
    db.refresh(study_mat)
    db.refresh(practice_item)
    db.refresh(plan_topic)
    assert str(study_mat.topic_id) == t1["id"]
    assert str(practice_item.topic_id) == t1["id"]
    assert str(plan_topic.topic_id) == t1["id"]

    # Detach links cleanly
    assert (
        client.delete(
            f"/api/v1/taxonomy/authoring/topics/{t2['id']}/prerequisites/{t1['id']}",
            headers=admin_h,
        ).status_code
        == 204
    )
    assert (
        client.delete(
            f"/api/v1/taxonomy/authoring/topics/{t1['id']}/skills/{skill.id}",
            headers=admin_h,
        ).status_code
        == 204
    )
    assert (
        client.delete(
            f"/api/v1/taxonomy/authoring/disciplines/{disc['id']}/subjects/{subj['id']}",
            headers=admin_h,
        ).status_code
        == 204
    )


def test_taxonomy_inactive_entity_guards_and_objective_patch_validation(
    client: TestClient, db: Session
) -> None:
    admin = _create_user(db, "admin")
    candidate = _create_user(db, "user")
    admin_h = _auth_headers(admin)
    cand_h = _auth_headers(candidate)
    tag = uuid.uuid4().hex[:6]

    skill, active_comp = _seed_skill_and_competency(db, active_comp=True)
    _, inactive_comp = _seed_skill_and_competency(db, active_comp=False)

    active_disc = client.post(
        "/api/v1/taxonomy/authoring/disciplines",
        json={
            "identifier": f"act-disc-{tag}",
            "name": f"Active Disc {tag}",
            "description": "Active discipline",
            "is_active": True,
        },
        headers=admin_h,
    ).json()
    inactive_disc = client.post(
        "/api/v1/taxonomy/authoring/disciplines",
        json={
            "identifier": f"inact-disc-{tag}",
            "name": f"Inactive Disc {tag}",
            "description": "Inactive discipline",
            "is_active": False,
        },
        headers=admin_h,
    ).json()

    active_subj = client.post(
        "/api/v1/taxonomy/authoring/subjects",
        json={
            "identifier": f"act-subj-{tag}",
            "name": f"Active Subj {tag}",
            "description": "Active subject",
            "is_active": True,
        },
        headers=admin_h,
    ).json()
    inactive_subj = client.post(
        "/api/v1/taxonomy/authoring/subjects",
        json={
            "identifier": f"inact-subj-{tag}",
            "name": f"Inactive Subj {tag}",
            "description": "Inactive subject",
            "is_active": False,
        },
        headers=admin_h,
    ).json()

    active_topic = client.post(
        "/api/v1/taxonomy/authoring/topics",
        json={
            "subject_id": active_subj["id"],
            "identifier": f"act-top-{tag}",
            "name": f"Active Topic {tag}",
            "description": "Active topic",
            "is_active": True,
        },
        headers=admin_h,
    ).json()
    inactive_topic = client.post(
        "/api/v1/taxonomy/authoring/topics",
        json={
            "subject_id": active_subj["id"],
            "identifier": f"inact-top-{tag}",
            "name": f"Inactive Topic {tag}",
            "description": "Inactive topic",
            "is_active": False,
        },
        headers=admin_h,
    ).json()

    # 1. Inactive entity rejections (422) with zero created records/links
    assert (
        client.post(
            f"/api/v1/taxonomy/authoring/disciplines/{inactive_disc['id']}/subjects",
            json={"subject_id": active_subj["id"]},
            headers=admin_h,
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/v1/taxonomy/authoring/disciplines/{active_disc['id']}/subjects",
            json={"subject_id": inactive_subj["id"]},
            headers=admin_h,
        ).status_code
        == 422
    )
    assert (
        client.get(
            f"/api/v1/taxonomy/authoring/subjects/{active_subj['id']}",
            headers=admin_h,
        ).json()["disciplines"]
        == []
    )

    assert (
        client.post(
            "/api/v1/taxonomy/authoring/topics",
            json={
                "subject_id": inactive_subj["id"],
                "identifier": f"under-inact-{tag}",
                "name": "Under Inactive",
                "description": "Should fail",
            },
            headers=admin_h,
        ).status_code
        == 422
    )

    assert (
        client.post(
            f"/api/v1/taxonomy/authoring/topics/{inactive_topic['id']}/skills",
            json={"skill_id": str(skill.id)},
            headers=admin_h,
        ).status_code
        == 422
    )
    assert (
        client.get(
            f"/api/v1/taxonomy/authoring/topics/{inactive_topic['id']}",
            headers=admin_h,
        ).json()["skills"]
        == []
    )

    assert (
        client.post(
            "/api/v1/taxonomy/authoring/learning-objectives",
            json={
                "topic_id": inactive_topic["id"],
                "identifier": f"lo-inact-topic-{tag}",
                "title": "Blocked LO",
                "description": "Under inactive topic",
            },
            headers=admin_h,
        ).status_code
        == 422
    )

    assert (
        client.post(
            f"/api/v1/taxonomy/authoring/topics/{active_topic['id']}/prerequisites",
            json={"prerequisite_topic_id": inactive_topic["id"]},
            headers=admin_h,
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/v1/taxonomy/authoring/topics/{inactive_topic['id']}/prerequisites",
            json={"prerequisite_topic_id": active_topic["id"]},
            headers=admin_h,
        ).status_code
        == 422
    )

    # 2. LearningObjective PATCH competency validation (nonexistent/inactive -> 422, null clears)
    lo = client.post(
        "/api/v1/taxonomy/authoring/learning-objectives",
        json={
            "topic_id": active_topic["id"],
            "competency_id": str(active_comp.id),
            "identifier": f"lo-patch-{tag}",
            "title": "Patch LO",
            "description": "Patch validation",
        },
        headers=admin_h,
    ).json()

    assert (
        client.patch(
            f"/api/v1/taxonomy/authoring/learning-objectives/{lo['id']}",
            json={"competency_id": str(uuid.uuid4())},
            headers=admin_h,
        ).status_code
        == 422
    )
    assert (
        client.patch(
            f"/api/v1/taxonomy/authoring/learning-objectives/{lo['id']}",
            json={"competency_id": str(inactive_comp.id)},
            headers=admin_h,
        ).status_code
        == 422
    )
    cleared = client.patch(
        f"/api/v1/taxonomy/authoring/learning-objectives/{lo['id']}",
        json={"competency_id": None},
        headers=admin_h,
    )
    assert cleared.status_code == 200
    assert cleared.json()["competency_id"] is None

    # 3. Admin pagination & X-Total-Count for disciplines, subjects, and topics
    disc_page = client.get(
        "/api/v1/taxonomy/authoring/disciplines",
        params={"search": tag, "limit": 1, "offset": 0},
        headers=admin_h,
    )
    assert disc_page.status_code == 200
    assert disc_page.headers["X-Total-Count"] == "2"
    assert len(disc_page.json()) == 1

    subj_page = client.get(
        "/api/v1/taxonomy/authoring/subjects",
        params={"search": tag, "limit": 1, "offset": 1},
        headers=admin_h,
    )
    assert subj_page.status_code == 200
    assert subj_page.headers["X-Total-Count"] == "2"
    assert len(subj_page.json()) == 1

    topic_page = client.get(
        "/api/v1/taxonomy/authoring/topics",
        params={
            "subject_id": active_subj["id"],
            "search": tag,
            "limit": 1,
            "offset": 0,
        },
        headers=admin_h,
    )
    assert topic_page.status_code == 200
    assert topic_page.headers["X-Total-Count"] == "2"
    assert len(topic_page.json()) == 1

    # 4. Candidate-facing active-only list isolation
    cand_discs = client.get(
        "/api/v1/taxonomy/disciplines", params={"limit": 100}, headers=cand_h
    )
    assert cand_discs.status_code == 200
    cand_disc_ids = {d["id"] for d in cand_discs.json()}
    assert active_disc["id"] in cand_disc_ids
    assert inactive_disc["id"] not in cand_disc_ids

    cand_subjs = client.get(
        "/api/v1/taxonomy/subjects", params={"limit": 100}, headers=cand_h
    )
    assert cand_subjs.status_code == 200
    cand_subj_ids = {s["id"] for s in cand_subjs.json()}
    assert active_subj["id"] in cand_subj_ids
    assert inactive_subj["id"] not in cand_subj_ids

    cand_topics = client.get(
        "/api/v1/taxonomy/topics",
        params={"subject_id": active_subj["id"], "limit": 100},
        headers=cand_h,
    )
    assert cand_topics.status_code == 200
    cand_topic_ids = {t["id"] for t in cand_topics.json()}
    assert active_topic["id"] in cand_topic_ids
    assert inactive_topic["id"] not in cand_topic_ids
