import hashlib
import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select, update
from sqlalchemy.orm import Session, sessionmaker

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
    PracticeAttemptStatus,
    PracticeEvaluation,
    PracticeItem,
    PracticeOutcome,
    PracticeQuestionType,
    PracticeSession,
    PracticeSessionItem,
    PracticeSessionStatus,
)
from app.models.study_plan import (
    PlannedActivity,
    PlannedActivityStatus,
    PlannedActivityType,
    StudyPlanStatus,
    StudyPlanTopicStatus,
)
from app.models.taxonomy import Subject, Topic
from app.models.user import User
from app.models.verification_result import VerificationResult
from app.repositories.study_plan import StudyPlanRepository
from app.services.study_plan_progress_service import StudyPlanProgressService
from app.services.study_plan_service import StudyPlanService
from main import app
from tests.postgres_harness import PostgresSchemaHarness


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
        username=f"{prefix}_{uid}",
    )
    db.add(user)
    db.flush()
    db.add(CandidateProfile(user_id=user.id))
    db.commit()

    login_res = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "StrongPassword123!"},
    )
    assert login_res.status_code == status.HTTP_200_OK, login_res.text
    return user, {"Authorization": f"Bearer {login_res.json()['access_token']}"}


def _assert_no_private_keys(payload: Any) -> None:
    forbidden = {
        "evaluator_config",
        "explanation_markdown",
        "body_markdown",
        "response_payload",
        "feedback_details",
    }
    if isinstance(payload, dict):
        assert forbidden.isdisjoint(payload.keys())
        for v in payload.values():
            _assert_no_private_keys(v)
    elif isinstance(payload, list):
        for item in payload:
            _assert_no_private_keys(item)


def _seed_progress_dataset(client: TestClient, db: Session) -> dict[str, Any]:
    u1, h1 = _create_user_headers(client, db, prefix="spp_u1")
    u2, h2 = _create_user_headers(client, db, prefix="spp_u2")

    uid = uuid.uuid4().hex[:8]
    subj = Subject(identifier=f"alg-{uid}", name="Algorithms", description="Algo")
    db.add(subj)
    db.flush()

    t1 = Topic(
        subject_id=subj.id,
        identifier=f"t1-{uid}",
        name="DP",
        description="DP",
        order_index=0,
    )
    t2 = Topic(
        subject_id=subj.id,
        identifier=f"t2-{uid}",
        name="Graphs",
        description="Graphs",
        order_index=1,
    )
    t3 = Topic(
        subject_id=subj.id,
        identifier=f"t3-{uid}",
        name="Trees",
        description="Trees",
        order_index=2,
    )
    db.add_all([t1, t2, t3])
    db.flush()

    sm = StudyMaterial(
        topic_id=t1.id,
        identifier=f"sm-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="DP Guide",
        summary="Summary",
        body_markdown="# Secret Markdown",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=15,
        content_hash=_sha256(f"sm-{uid}"),
    )
    er = ExternalResource(
        url=f"https://example.com/er-{uid}",
        normalized_url=f"https://example.com/er-{uid}",
        title="External Video",
        description="Video",
        provider="Example",
        resource_type=ExternalResourceType.VIDEO,
        difficulty=LearningDifficulty.BEGINNER,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.PUBLISHED,
        availability_status=ResourceAvailabilityStatus.AVAILABLE,
    )
    # Multi-version PracticeItem on same identifier: pi_dp_v1 (planned in t1) & pi_dp_v2 (planned in t2)
    pi_dp_v1 = PracticeItem(
        identifier=f"pi-dp-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=t1.id,
        question_type=PracticeQuestionType.MCQ,
        title="DP MCQ v1",
        prompt_markdown="Q1?",
        difficulty=LearningDifficulty.BEGINNER,
        evaluator_config={"correct": "A"},
        explanation_markdown="PRIVATE_EXP_1",
        content_hash=_sha256(f"pidp1-{uid}"),
    )
    pi_dp_v2 = PracticeItem(
        identifier=f"pi-dp-{uid}",
        version=2,
        status=ContentStatus.PUBLISHED,
        topic_id=t2.id,
        question_type=PracticeQuestionType.MCQ,
        title="DP MCQ v2",
        prompt_markdown="Q2?",
        difficulty=LearningDifficulty.BEGINNER,
        evaluator_config={"correct": "B"},
        explanation_markdown="PRIVATE_EXP_2",
        content_hash=_sha256(f"pidp2-{uid}"),
    )
    # Self-assessed + objective mix (using another item)
    pi_self = PracticeItem(
        identifier=f"pi-self-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=t1.id,
        question_type=PracticeQuestionType.SELF_ASSESSED,
        title="Self Assessed",
        prompt_markdown="Explain",
        difficulty=LearningDifficulty.INTERMEDIATE,
        evaluator_config={"rubric": "x"},
        explanation_markdown="PRIVATE_SELF",
        content_hash=_sha256(f"piself-{uid}"),
    )
    # Item with sessions (ACTIVE/COMPLETED/ABANDONED) but zero attempts
    pi_unattempted = PracticeItem(
        identifier=f"pi-unatt-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=t2.id,
        question_type=PracticeQuestionType.MCQ,
        title="Unattempted",
        prompt_markdown="Q?",
        difficulty=LearningDifficulty.BEGINNER,
        evaluator_config={"correct": "A"},
        explanation_markdown="PRIVATE_UNATT",
        content_hash=_sha256(f"piunatt-{uid}"),
    )
    # Item with submitted attempt awaiting evaluation
    pi_awaiting = PracticeItem(
        identifier=f"pi-await-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=t3.id,
        question_type=PracticeQuestionType.MCQ,
        title="Awaiting Eval",
        prompt_markdown="Q?",
        difficulty=LearningDifficulty.BEGINNER,
        evaluator_config={"correct": "A"},
        explanation_markdown="PRIVATE_AWAIT",
        content_hash=_sha256(f"piawait-{uid}"),
    )
    # Item to be replaced by ghost UUID to test REFERENCE_UNAVAILABLE
    pi_ghost = PracticeItem(
        identifier=f"pi-ghost-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=t3.id,
        question_type=PracticeQuestionType.MCQ,
        title="Ghost Item",
        prompt_markdown="Q?",
        difficulty=LearningDifficulty.BEGINNER,
        evaluator_config={"correct": "A"},
        explanation_markdown="PRIVATE_GHOST",
        content_hash=_sha256(f"pighost-{uid}"),
    )
    db.add_all(
        [sm, er, pi_dp_v1, pi_dp_v2, pi_self, pi_unattempted, pi_awaiting, pi_ghost]
    )
    db.flush()
    db.add(
        ExternalResourceTopic(external_resource_id=er.id, topic_id=t1.id, order_index=0)
    )
    db.commit()

    # Build StudyPlan via StudyPlanService
    plan_svc = StudyPlanService(db)
    plan = plan_svc.create_plan(u1.id, title="Progress Plan")
    spt1 = plan_svc.add_topic(u1.id, plan.id, topic_id=t1.id)
    spt2 = plan_svc.add_topic(u1.id, plan.id, topic_id=t2.id)
    spt3 = plan_svc.add_topic(u1.id, plan.id, topic_id=t3.id)

    # First add pi_dp_v1 (temporarily archive v2 so v1 is latest PUBLISHED, then restore v2)
    pi_dp_v2.status = ContentStatus.DRAFT
    db.commit()
    act_dp_v1 = plan_svc.add_activity(
        u1.id,
        plan.id,
        spt1.id,
        activity_type=PlannedActivityType.PRACTICE_ITEM,
        activity_reference_id=pi_dp_v1.id,
        week_number=1,
    )
    pi_dp_v2.status = ContentStatus.PUBLISHED
    db.commit()

    act_sm = plan_svc.add_activity(
        u1.id,
        plan.id,
        spt1.id,
        activity_type=PlannedActivityType.STUDY_MATERIAL,
        activity_reference_id=sm.id,
        week_number=1,
    )
    act_er = plan_svc.add_activity(
        u1.id,
        plan.id,
        spt1.id,
        activity_type=PlannedActivityType.EXTERNAL_RESOURCE,
        activity_reference_id=er.id,
        week_number=1,
    )
    act_self = plan_svc.add_activity(
        u1.id,
        plan.id,
        spt1.id,
        activity_type=PlannedActivityType.PRACTICE_ITEM,
        activity_reference_id=pi_self.id,
        week_number=1,
    )
    act_dp_v2 = plan_svc.add_activity(
        u1.id,
        plan.id,
        spt2.id,
        activity_type=PlannedActivityType.PRACTICE_ITEM,
        activity_reference_id=pi_dp_v2.id,
        week_number=2,
    )
    act_unatt = plan_svc.add_activity(
        u1.id,
        plan.id,
        spt2.id,
        activity_type=PlannedActivityType.PRACTICE_ITEM,
        activity_reference_id=pi_unattempted.id,
        week_number=2,
    )
    act_await = plan_svc.add_activity(
        u1.id,
        plan.id,
        spt3.id,
        activity_type=PlannedActivityType.PRACTICE_ITEM,
        activity_reference_id=pi_awaiting.id,
        week_number=3,
    )
    act_ghost = plan_svc.add_activity(
        u1.id,
        plan.id,
        spt3.id,
        activity_type=PlannedActivityType.PRACTICE_ITEM,
        activity_reference_id=pi_ghost.id,
        week_number=3,
    )

    # Mark act_sm candidate_completed_at and skip act_er
    plan_svc.set_activity_completion(u1.id, plan.id, act_sm.id, completed=True)
    plan_svc.update_activity(
        u1.id, plan.id, act_er.id, status=PlannedActivityStatus.SKIPPED
    )
    plan_svc.update_topic(
        u1.id, plan.id, spt1.id, status=StudyPlanTopicStatus.IN_PROGRESS
    )

    # Simulate deleted catalog item for act_ghost
    db.execute(
        update(PlannedActivity)
        .where(PlannedActivity.id == act_ghost.id)
        .values(activity_reference_id=uuid.uuid4())
    )
    db.commit()

    # Seed practice sessions & attempts
    now = datetime.now(UTC)
    s_active = PracticeSession(
        user_id=u1.id,
        status=PracticeSessionStatus.ACTIVE,
        started_at=now - timedelta(hours=3),
    )
    s_completed = PracticeSession(
        user_id=u1.id,
        status=PracticeSessionStatus.COMPLETED,
        started_at=now - timedelta(hours=2),
        completed_at=now - timedelta(hours=1),
    )
    s_abandoned = PracticeSession(
        user_id=u1.id,
        status=PracticeSessionStatus.ABANDONED,
        started_at=now - timedelta(hours=2),
        abandoned_at=now - timedelta(hours=1),
    )
    s_other_user = PracticeSession(
        user_id=u2.id,
        status=PracticeSessionStatus.COMPLETED,
        started_at=now - timedelta(hours=1),
        completed_at=now,
    )
    db.add_all([s_active, s_completed, s_abandoned, s_other_user])
    db.flush()

    # Pin pi_unattempted in ACTIVE, COMPLETED, ABANDONED sessions with ZERO attempts
    db.add_all(
        [
            PracticeSessionItem(
                session_id=s_active.id,
                practice_item_id=pi_unattempted.id,
                order_index=0,
            ),
            PracticeSessionItem(
                session_id=s_completed.id,
                practice_item_id=pi_unattempted.id,
                order_index=0,
            ),
            PracticeSessionItem(
                session_id=s_abandoned.id,
                practice_item_id=pi_unattempted.id,
                order_index=0,
            ),
            # Pin pi_dp_v1, pi_dp_v2, pi_self, pi_awaiting in s_active
            PracticeSessionItem(
                session_id=s_active.id, practice_item_id=pi_dp_v1.id, order_index=1
            ),
            PracticeSessionItem(
                session_id=s_active.id, practice_item_id=pi_dp_v2.id, order_index=2
            ),
            PracticeSessionItem(
                session_id=s_active.id, practice_item_id=pi_self.id, order_index=3
            ),
            PracticeSessionItem(
                session_id=s_active.id, practice_item_id=pi_awaiting.id, order_index=4
            ),
            # Other user's attempt on pi_unattempted (must never leak to u1)
            PracticeSessionItem(
                session_id=s_other_user.id,
                practice_item_id=pi_unattempted.id,
                order_index=0,
            ),
        ]
    )
    db.flush()

    # 2 attempts on pi_dp_v1 (INCORRECT -> CORRECT) + 1 attempt on pi_dp_v2 (PARTIALLY_CORRECT)
    a_dp_1 = PracticeAttempt(
        session_id=s_active.id,
        user_id=u1.id,
        practice_item_id=pi_dp_v1.id,
        attempt_number=1,
        status=PracticeAttemptStatus.EVALUATED,
        response_payload={"choice": "B"},
        submitted_at=now - timedelta(minutes=30),
    )
    a_dp_2 = PracticeAttempt(
        session_id=s_active.id,
        user_id=u1.id,
        practice_item_id=pi_dp_v1.id,
        attempt_number=2,
        status=PracticeAttemptStatus.EVALUATED,
        response_payload={"choice": "A"},
        submitted_at=now - timedelta(minutes=20),
    )
    a_dp_v2_1 = PracticeAttempt(
        session_id=s_active.id,
        user_id=u1.id,
        practice_item_id=pi_dp_v2.id,
        attempt_number=1,
        status=PracticeAttemptStatus.EVALUATED,
        response_payload={"choice": "C"},
        submitted_at=now - timedelta(minutes=10),
    )
    # Self-assessed attempt on pi_self
    a_self_1 = PracticeAttempt(
        session_id=s_active.id,
        user_id=u1.id,
        practice_item_id=pi_self.id,
        attempt_number=1,
        status=PracticeAttemptStatus.EVALUATED,
        response_payload={"notes": "done"},
        submitted_at=now - timedelta(minutes=15),
    )
    # Attempt awaiting evaluation (no PracticeEvaluation row)
    a_await_1 = PracticeAttempt(
        session_id=s_active.id,
        user_id=u1.id,
        practice_item_id=pi_awaiting.id,
        attempt_number=1,
        status=PracticeAttemptStatus.EVALUATED,
        response_payload={"choice": "A"},
        submitted_at=now - timedelta(minutes=5),
    )
    # Other user attempt
    a_u2 = PracticeAttempt(
        session_id=s_other_user.id,
        user_id=u2.id,
        practice_item_id=pi_unattempted.id,
        attempt_number=1,
        status=PracticeAttemptStatus.EVALUATED,
        response_payload={"choice": "A"},
        submitted_at=now - timedelta(minutes=2),
    )
    db.add_all([a_dp_1, a_dp_2, a_dp_v2_1, a_self_1, a_await_1, a_u2])
    db.flush()

    db.add_all(
        [
            PracticeEvaluation(
                attempt_id=a_dp_1.id,
                outcome=PracticeOutcome.INCORRECT,
                is_objectively_evaluable=True,
                counts_toward_practice_accuracy=True,
                evaluator_version="v1",
                feedback_summary="Wrong",
                feedback_details={"secret": "detail"},
            ),
            PracticeEvaluation(
                attempt_id=a_dp_2.id,
                outcome=PracticeOutcome.CORRECT,
                is_objectively_evaluable=True,
                counts_toward_practice_accuracy=True,
                evaluator_version="v1",
                feedback_summary="Correct",
                feedback_details={"secret": "detail"},
            ),
            PracticeEvaluation(
                attempt_id=a_dp_v2_1.id,
                outcome=PracticeOutcome.PARTIALLY_CORRECT,
                is_objectively_evaluable=True,
                counts_toward_practice_accuracy=True,
                evaluator_version="v1",
                feedback_summary="Partial",
                feedback_details={"secret": "detail"},
            ),
            PracticeEvaluation(
                attempt_id=a_self_1.id,
                outcome=PracticeOutcome.SELF_COMPLETED,
                is_objectively_evaluable=False,
                counts_toward_practice_accuracy=False,
                evaluator_version="v1",
                feedback_summary="Self completed",
                feedback_details={"secret": "detail"},
            ),
            PracticeEvaluation(
                attempt_id=a_u2.id,
                outcome=PracticeOutcome.CORRECT,
                is_objectively_evaluable=True,
                counts_toward_practice_accuracy=True,
                evaluator_version="v1",
                feedback_summary="Correct",
                feedback_details={"secret": "detail"},
            ),
        ]
    )
    db.commit()

    return {
        "u1": u1,
        "u2": u2,
        "h1": h1,
        "h2": h2,
        "plan": plan,
        "pi_dp_v1": pi_dp_v1,
        "pi_dp_v2": pi_dp_v2,
        "act_dp_v1": act_dp_v1,
        "act_dp_v2": act_dp_v2,
        "act_sm": act_sm,
        "act_er": act_er,
        "act_self": act_self,
        "act_unatt": act_unatt,
        "act_await": act_await,
        "act_ghost": act_ghost,
    }


def _assert_progress_behaviour(
    client: TestClient, db: Session, ctx: dict[str, Any]
) -> None:
    u1: User = ctx["u1"]
    h1: dict[str, str] = ctx["h1"]
    h2: dict[str, str] = ctx["h2"]
    plan = ctx["plan"]
    pi_dp_v1: PracticeItem = ctx["pi_dp_v1"]
    pi_dp_v2: PracticeItem = ctx["pi_dp_v2"]

    # 1. Repository exact-version isolation check
    repo = StudyPlanRepository(db)
    batch = repo.fetch_practice_progress_batch(
        user_id=u1.id,
        item_identifiers=[pi_dp_v1.identifier],
        exact_item_ids=[pi_dp_v1.id, pi_dp_v2.id],
    )
    assert batch.exact_version_counts[pi_dp_v1.id] == 2
    assert batch.exact_version_counts[pi_dp_v2.id] == 1
    assert (
        batch.logical_by_identifier[pi_dp_v1.identifier].submitted_attempts_count == 3
    )

    # 2. Auth & cross-candidate isolation
    assert (
        client.get(f"/api/v1/study-plans/{plan.id}/progress").status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        client.get(f"/api/v1/study-plans/{plan.id}/progress", headers=h2).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # 3. Existing GET /study-plans/{plan_id} unchanged
    res_plain = client.get(f"/api/v1/study-plans/{plan.id}", headers=h1)
    assert res_plain.status_code == status.HTTP_200_OK
    assert "progress_summary" not in res_plain.json()

    # 4. GET /study-plans/{plan_id}/progress assertions
    res = client.get(f"/api/v1/study-plans/{plan.id}/progress", headers=h1)
    assert res.status_code == status.HTTP_200_OK, res.text
    body = res.json()
    _assert_no_private_keys(body)

    acts = {a["id"]: a for t in body["topics"] for a in t["activities"]}

    # Study material & external resource -> actual_practice is null; candidate completion independent
    assert acts[str(ctx["act_sm"].id)]["actual_practice"] is None
    assert acts[str(ctx["act_sm"].id)]["candidate_completed_at"] is not None
    assert acts[str(ctx["act_er"].id)]["actual_practice"] is None
    assert acts[str(ctx["act_er"].id)]["status"] == "SKIPPED"

    # Multi-version PracticeItem: logical = 3, exact v1 = 2, exact v2 = 1; v1 is historical
    dp1 = acts[str(ctx["act_dp_v1"].id)]
    assert dp1["candidate_completed_at"] is None
    assert dp1["status"] == "PLANNED"
    assert dp1["actual_practice"]["tracking_status"] == "ATTEMPTED"
    assert dp1["actual_practice"]["submitted_attempts_count"] == 3
    assert dp1["actual_practice"]["exact_version_attempts_count"] == 2
    assert dp1["actual_practice"]["latest_attempt_outcome"] == "PARTIALLY_CORRECT"
    assert dp1["actual_practice"]["latest_objective_outcome"] == "PARTIALLY_CORRECT"
    assert dp1["actual_practice"]["is_historical_reference"] is True

    dp2 = acts[str(ctx["act_dp_v2"].id)]
    assert dp2["actual_practice"]["submitted_attempts_count"] == 3
    assert dp2["actual_practice"]["exact_version_attempts_count"] == 1
    assert dp2["actual_practice"]["is_historical_reference"] is False

    # Self-assessed: SELF_COMPLETED separated from objective outcome
    self_act = acts[str(ctx["act_self"].id)]
    assert self_act["actual_practice"]["tracking_status"] == "ATTEMPTED"
    assert self_act["actual_practice"]["latest_attempt_outcome"] == "SELF_COMPLETED"
    assert self_act["actual_practice"]["latest_objective_outcome"] is None
    assert self_act["actual_practice"]["self_assessed_completed"] is True
    assert self_act["candidate_completed_at"] is None

    # Unattempted despite ACTIVE/COMPLETED/ABANDONED sessions & other user's attempt
    unatt = acts[str(ctx["act_unatt"].id)]
    assert unatt["actual_practice"]["tracking_status"] == "NOT_ATTEMPTED"
    assert unatt["actual_practice"]["has_attempt"] is False
    assert unatt["actual_practice"]["submitted_attempts_count"] == 0

    # Awaiting evaluation
    awaiting = acts[str(ctx["act_await"].id)]
    assert awaiting["actual_practice"]["tracking_status"] == "AWAITING_EVALUATION"
    assert awaiting["actual_practice"]["awaiting_evaluation"] is True
    assert awaiting["actual_practice"]["latest_attempt_outcome"] is None

    # Missing reference
    ghost = acts[str(ctx["act_ghost"].id)]
    assert ghost["catalog_summary"]["is_available"] is False
    assert ghost["actual_practice"]["tracking_status"] == "REFERENCE_UNAVAILABLE"
    assert ghost["actual_practice"]["submitted_attempts_count"] == 0

    # Plan-level factual counts (dp1 & dp2 have latest objective PARTIALLY_CORRECT, so 0 objective correct)
    summary = body["progress_summary"]
    assert summary["total_topics"] == 3
    assert summary["topics_completed_by_candidate"] == 0
    assert summary["total_activities"] == 8
    assert summary["candidate_completed_activities"] == 1
    assert summary["skipped_activities"] == 1
    assert summary["practice_items_total"] == 6
    assert summary["practice_items_attempted"] == 4
    assert summary["practice_items_objective_correct"] == 0
    assert len(body["disclaimers"]) >= 1

    # Zero formal side effects
    assert db.execute(select(func.count(CandidateSkill.id))).scalar_one() == 0
    assert db.execute(select(func.count(VerificationResult.id))).scalar_one() == 0
    assert db.execute(select(func.count(EvidenceItem.id))).scalar_one() == 0
    assert db.execute(select(func.count(AssessmentAttempt.id))).scalar_one() == 0
    assert plan.status == StudyPlanStatus.ACTIVE


def test_study_plan_progress_sqlite_and_query_bounds(tmp_path: Path) -> None:
    db_file = tmp_path / "study_plan_progress_test.db"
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
            ctx = _seed_progress_dataset(client, db)
            _assert_progress_behaviour(client, db, ctx)

            # Bounded query count check on StudyPlanProgressService
            u1: User = ctx["u1"]
            plan = ctx["plan"]
            executed_queries: list[str] = []

            def _count_query(
                _conn: Any,
                _cursor: Any,
                statement: str,
                _params: Any,
                _ctx: Any,
                _execmany: bool,
            ) -> None:
                executed_queries.append(statement)

            event.listen(engine, "before_cursor_execute", _count_query)
            try:
                StudyPlanProgressService(db).get_plan_progress(u1.id, plan.id)
                assert len(executed_queries) <= 12
            finally:
                event.remove(engine, "before_cursor_execute", _count_query)
    finally:
        app.dependency_overrides.clear()
        db.close()
        engine.dispose()


@pytest.mark.postgres
def test_study_plan_progress_live_postgres_parity(postgres_url: str) -> None:
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_sp_prog_")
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
                ctx = _seed_progress_dataset(client, db)
                _assert_progress_behaviour(client, db, ctx)
        finally:
            app.dependency_overrides.clear()
            db.close()
    finally:
        harness.teardown()
