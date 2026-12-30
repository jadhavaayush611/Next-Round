import hashlib
import uuid
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, event, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import Base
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
from app.models.study_plan import (
    PlannedActivity,
    PlannedActivityStatus,
    PlannedActivityType,
    StudyPlanStatus,
    StudyPlanTopicStatus,
)
from app.models.taxonomy import (
    LearningObjective,
    PrerequisiteType,
    Subject,
    Topic,
    TopicPrerequisite,
)
from app.models.user import User
from app.models.verification_result import VerificationResult
from app.services.study_plan_service import (
    PlannedActivityNotFoundError,
    PlannedActivityReferenceNotFoundError,
    PrerequisiteAdvisoryCode,
    PrerequisiteAdvisorySeverity,
    StudyPlanConflictError,
    StudyPlanNotFoundError,
    StudyPlanProfileNotFoundError,
    StudyPlanService,
    StudyPlanStateError,
    StudyPlanTopicCatalogNotFoundError,
    StudyPlanTopicNotFoundError,
    StudyPlanValidationError,
)
from tests.postgres_harness import PostgresSchemaHarness


def _sha256(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _sqlite_session(tmp_path: Path) -> tuple[Session, Engine]:
    db_file = tmp_path / "study_plan_svc_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}")

    @event.listens_for(engine, "connect")
    def _set_fk_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return session_local(), engine


def _seed_service_dataset(db: Session) -> dict[str, Any]:
    uid = uuid.uuid4().hex[:8]
    u1 = User(
        email=f"sps_u1_{uid}@nextround.in",
        name="SPS U1",
        hashed_password="pwd",
        username=f"sps_u1_{uid}",
    )
    u2 = User(
        email=f"sps_u2_{uid}@nextround.in",
        name="SPS U2",
        hashed_password="pwd",
        username=f"sps_u2_{uid}",
    )
    u_no_profile = User(
        email=f"sps_u3_{uid}@nextround.in",
        name="No Profile",
        hashed_password="pwd",
        username=f"sps_u3_{uid}",
    )
    db.add_all([u1, u2, u_no_profile])
    db.flush()

    p1 = CandidateProfile(user_id=u1.id)
    p2 = CandidateProfile(user_id=u2.id)
    db.add_all([p1, p2])
    db.flush()

    subj = Subject(identifier=f"algo-{uid}", name="Algorithms", description="Algo")
    db.add(subj)
    db.flush()

    t_req_prereq = Topic(
        subject_id=subj.id,
        identifier=f"t-req-{uid}",
        name="Recursion",
        description="Req prereq",
        order_index=0,
    )
    t_rec_prereq = Topic(
        subject_id=subj.id,
        identifier=f"t-rec-{uid}",
        name="Complexity",
        description="Rec prereq",
        order_index=1,
    )
    t_main = Topic(
        subject_id=subj.id,
        identifier=f"t-main-{uid}",
        name="Dynamic Programming",
        description="Main",
        order_index=2,
    )
    t_other = Topic(
        subject_id=subj.id,
        identifier=f"t-other-{uid}",
        name="Graphs",
        description="Other",
        order_index=3,
    )
    t_inactive = Topic(
        subject_id=subj.id,
        identifier=f"t-inact-{uid}",
        name="Inactive",
        description="Inactive",
        order_index=4,
        is_active=False,
    )
    db.add_all([t_req_prereq, t_rec_prereq, t_main, t_other, t_inactive])
    db.flush()

    db.add_all(
        [
            TopicPrerequisite(
                topic_id=t_main.id,
                prerequisite_topic_id=t_req_prereq.id,
                relationship_type=PrerequisiteType.REQUIRED,
            ),
            TopicPrerequisite(
                topic_id=t_main.id,
                prerequisite_topic_id=t_rec_prereq.id,
                relationship_type=PrerequisiteType.RECOMMENDED,
            ),
        ]
    )

    lo_active_main = LearningObjective(
        topic_id=t_main.id,
        identifier=f"lo-act-main-{uid}",
        title="Active Main LO",
        description="Active on t_main",
        is_active=True,
    )
    lo_active_other = LearningObjective(
        topic_id=t_other.id,
        identifier=f"lo-act-other-{uid}",
        title="Active Other LO",
        description="Active on t_other",
        is_active=True,
    )
    lo_inactive = LearningObjective(
        topic_id=t_main.id,
        identifier=f"lo-inact-{uid}",
        title="Inactive LO",
        description="Inactive",
        is_active=False,
    )
    db.add_all([lo_active_main, lo_active_other, lo_inactive])
    db.flush()

    sm_v1 = StudyMaterial(
        topic_id=t_main.id,
        identifier=f"sm-dp-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="DP Guide v1",
        summary="v1",
        body_markdown="# Secret v1 markdown",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=15,
        content_hash=_sha256(f"sm1-{uid}"),
    )
    sm_v2 = StudyMaterial(
        topic_id=t_main.id,
        identifier=f"sm-dp-{uid}",
        version=2,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="DP Guide v2",
        summary="v2",
        body_markdown="# Secret v2 markdown",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=20,
        content_hash=_sha256(f"sm2-{uid}"),
    )
    sm_draft = StudyMaterial(
        topic_id=t_main.id,
        identifier=f"sm-dp-draft-{uid}",
        version=1,
        status=ContentStatus.DRAFT,
        material_type=StudyMaterialType.REVISION_NOTE,
        title="Draft",
        summary="Draft",
        body_markdown="# Draft",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"smd-{uid}"),
    )
    sm_wrong_topic = StudyMaterial(
        topic_id=t_other.id,
        identifier=f"sm-other-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="Other Guide",
        summary="Other",
        body_markdown="# Other",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"smo-{uid}"),
    )
    sm_inact_lo = StudyMaterial(
        topic_id=t_main.id,
        learning_objective_id=lo_inactive.id,
        identifier=f"sm-inact-lo-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="Inactive LO Guide",
        summary="Inact",
        body_markdown="# Inact",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"smilo-{uid}"),
    )
    sm_valid_lo = StudyMaterial(
        topic_id=t_main.id,
        learning_objective_id=lo_active_main.id,
        identifier=f"sm-valid-lo-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="Valid LO Guide",
        summary="Valid",
        body_markdown="# Valid",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"smvlo-{uid}"),
    )
    sm_mismatched_lo = StudyMaterial(
        topic_id=t_main.id,
        learning_objective_id=lo_active_other.id,
        identifier=f"sm-mismatched-lo-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="Mismatched LO Guide",
        summary="Mismatch",
        body_markdown="# Mismatch",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"smmlo-{uid}"),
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
    er_mismatched_lo = ExternalResource(
        url=f"https://example.com/mismatch-lo-{uid}",
        normalized_url=f"https://example.com/mismatch-lo-{uid}",
        title="Mismatched LO Link",
        description="Mismatch",
        provider="Example",
        resource_type=ExternalResourceType.TUTORIAL,
        difficulty=LearningDifficulty.BEGINNER,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.PUBLISHED,
        availability_status=ResourceAvailabilityStatus.AVAILABLE,
    )
    er_inactive_lo = ExternalResource(
        url=f"https://example.com/inact-lo-{uid}",
        normalized_url=f"https://example.com/inact-lo-{uid}",
        title="Inactive LO Link",
        description="Inact",
        provider="Example",
        resource_type=ExternalResourceType.TUTORIAL,
        difficulty=LearningDifficulty.BEGINNER,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.PUBLISHED,
        availability_status=ResourceAvailabilityStatus.AVAILABLE,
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
        explanation_markdown="PRIVATE_EXPLANATION",
        content_hash=_sha256(f"pi1-{uid}"),
    )
    pi_v2 = PracticeItem(
        identifier=f"pi-dp-{uid}",
        version=2,
        status=ContentStatus.PUBLISHED,
        topic_id=t_main.id,
        question_type=PracticeQuestionType.MCQ,
        title="DP MCQ v2",
        prompt_markdown="Q2?",
        difficulty=LearningDifficulty.BEGINNER,
        evaluator_config={"correct": "B"},
        explanation_markdown="PRIVATE_EXPLANATION_V2",
        content_hash=_sha256(f"pi2-{uid}"),
    )
    pi_inact_lo = PracticeItem(
        identifier=f"pi-inact-lo-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=t_main.id,
        learning_objective_id=lo_inactive.id,
        question_type=PracticeQuestionType.MCQ,
        title="DP MCQ Inactive LO",
        prompt_markdown="Q inact?",
        difficulty=LearningDifficulty.BEGINNER,
        evaluator_config={"correct": "A"},
        explanation_markdown="PRIVATE",
        content_hash=_sha256(f"piilo-{uid}"),
    )
    pi_valid_lo = PracticeItem(
        identifier=f"pi-valid-lo-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=t_main.id,
        learning_objective_id=lo_active_main.id,
        question_type=PracticeQuestionType.MCQ,
        title="DP MCQ Valid LO",
        prompt_markdown="Q valid?",
        difficulty=LearningDifficulty.BEGINNER,
        evaluator_config={"correct": "A"},
        explanation_markdown="PRIVATE",
        content_hash=_sha256(f"pivlo-{uid}"),
    )
    pi_mismatched_lo = PracticeItem(
        identifier=f"pi-mismatched-lo-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=t_main.id,
        learning_objective_id=lo_active_other.id,
        question_type=PracticeQuestionType.MCQ,
        title="DP MCQ Mismatched LO",
        prompt_markdown="Q mismatch?",
        difficulty=LearningDifficulty.BEGINNER,
        evaluator_config={"correct": "A"},
        explanation_markdown="PRIVATE",
        content_hash=_sha256(f"pimlo-{uid}"),
    )
    db.add_all(
        [
            sm_v1,
            sm_v2,
            sm_draft,
            sm_wrong_topic,
            sm_inact_lo,
            sm_valid_lo,
            sm_mismatched_lo,
            er_ok,
            er_unavail,
            er_mismatched_lo,
            er_inactive_lo,
            pi_v1,
            pi_v2,
            pi_inact_lo,
            pi_valid_lo,
            pi_mismatched_lo,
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
            ExternalResourceTopic(
                external_resource_id=er_mismatched_lo.id,
                topic_id=t_main.id,
                learning_objective_id=lo_active_other.id,
                order_index=2,
            ),
            ExternalResourceTopic(
                external_resource_id=er_inactive_lo.id,
                topic_id=t_main.id,
                learning_objective_id=lo_inactive.id,
                order_index=3,
            ),
        ]
    )
    db.commit()

    return {
        "u1": u1,
        "u2": u2,
        "u_no_profile": u_no_profile,
        "t_req_prereq": t_req_prereq,
        "t_rec_prereq": t_rec_prereq,
        "t_main": t_main,
        "t_other": t_other,
        "t_inactive": t_inactive,
        "sm_v1": sm_v1,
        "sm_v2": sm_v2,
        "sm_draft": sm_draft,
        "sm_wrong_topic": sm_wrong_topic,
        "sm_inact_lo": sm_inact_lo,
        "sm_valid_lo": sm_valid_lo,
        "sm_mismatched_lo": sm_mismatched_lo,
        "er_ok": er_ok,
        "er_unavail": er_unavail,
        "er_mismatched_lo": er_mismatched_lo,
        "er_inactive_lo": er_inactive_lo,
        "pi_v1": pi_v1,
        "pi_v2": pi_v2,
        "pi_inact_lo": pi_inact_lo,
        "pi_valid_lo": pi_valid_lo,
        "pi_mismatched_lo": pi_mismatched_lo,
    }


def _assert_lifecycle_and_ownership(db: Session, ctx: dict[str, Any]) -> None:
    u1: User = ctx["u1"]
    u2: User = ctx["u2"]
    u_no_profile: User = ctx["u_no_profile"]
    svc = StudyPlanService(db)

    with pytest.raises(StudyPlanProfileNotFoundError):
        svc.create_plan(u_no_profile.id, title="No profile")

    # Multiple ACTIVE plans permitted
    p1 = svc.create_plan(
        u1.id, title="Plan A", description="Desc A", weekly_study_minutes=120
    )
    p2 = svc.create_plan(
        u1.id,
        title="Plan B",
        start_date=date(2026, 7, 1),
        target_date=date(2026, 7, 30),
    )
    assert p1.status == StudyPlanStatus.ACTIVE
    assert p2.status == StudyPlanStatus.ACTIVE

    plans, total = svc.list_plans(u1.id, limit=1, offset=0)
    assert total == 2
    assert len(plans) == 1

    # Update & clear nullable fields
    updated = svc.update_plan(
        u1.id, p1.id, title="Plan A2", description=None, weekly_study_minutes=None
    )
    assert updated.title == "Plan A2"
    assert updated.description is None
    assert updated.weekly_study_minutes is None

    # Cross-candidate isolation
    with pytest.raises(StudyPlanNotFoundError):
        svc.get_plan(u2.id, p1.id)
    with pytest.raises(StudyPlanNotFoundError):
        svc.update_plan(u2.id, p1.id, title="Hijack")
    with pytest.raises(StudyPlanNotFoundError):
        svc.pause_plan(u2.id, p1.id)

    # Lifecycle transitions
    with pytest.raises(StudyPlanStateError):
        svc.resume_plan(u1.id, p1.id)  # ACTIVE cannot resume
    with pytest.raises(StudyPlanStateError):
        svc.reopen_plan(u1.id, p1.id)  # ACTIVE cannot reopen

    paused = svc.pause_plan(u1.id, p1.id)
    assert paused.status == StudyPlanStatus.PAUSED
    with pytest.raises(StudyPlanStateError):
        svc.pause_plan(u1.id, p1.id)

    resumed = svc.resume_plan(u1.id, p1.id)
    assert resumed.status == StudyPlanStatus.ACTIVE

    completed = svc.complete_plan(u1.id, p1.id)
    assert completed.status == StudyPlanStatus.COMPLETED
    # COMPLETED is read-only until reopened
    with pytest.raises(StudyPlanStateError):
        svc.update_plan(u1.id, p1.id, title="Blocked while completed")
    with pytest.raises(StudyPlanStateError):
        svc.add_topic(u1.id, p1.id, topic_id=ctx["t_main"].id)

    reopened = svc.reopen_plan(u1.id, p1.id)
    assert reopened.status == StudyPlanStatus.ACTIVE
    assert (
        svc.update_plan(u1.id, p1.id, title="Editable again").title == "Editable again"
    )

    archived = svc.archive_plan(u1.id, p1.id)
    assert archived.status == StudyPlanStatus.ARCHIVED
    blocked_ops: tuple[Callable[[], Any], ...] = (
        lambda: svc.pause_plan(u1.id, p1.id),
        lambda: svc.resume_plan(u1.id, p1.id),
        lambda: svc.reopen_plan(u1.id, p1.id),
        lambda: svc.complete_plan(u1.id, p1.id),
        lambda: svc.archive_plan(u1.id, p1.id),
        lambda: svc.update_plan(u1.id, p1.id, title="Blocked"),
    )
    for fn in blocked_ops:
        with pytest.raises(StudyPlanStateError):
            fn()


def _assert_topics_activities_prereqs_and_history(
    db: Session, ctx: dict[str, Any]
) -> None:
    u1: User = ctx["u1"]
    u2: User = ctx["u2"]
    t_req: Topic = ctx["t_req_prereq"]
    t_main: Topic = ctx["t_main"]
    t_other: Topic = ctx["t_other"]
    t_inactive: Topic = ctx["t_inactive"]
    sm_v1: StudyMaterial = ctx["sm_v1"]
    sm_v2: StudyMaterial = ctx["sm_v2"]
    sm_draft: StudyMaterial = ctx["sm_draft"]
    sm_wrong_topic: StudyMaterial = ctx["sm_wrong_topic"]
    sm_inact_lo: StudyMaterial = ctx["sm_inact_lo"]
    sm_valid_lo: StudyMaterial = ctx["sm_valid_lo"]
    sm_mismatched_lo: StudyMaterial = ctx["sm_mismatched_lo"]
    er_ok: ExternalResource = ctx["er_ok"]
    er_unavail: ExternalResource = ctx["er_unavail"]
    er_mismatched_lo: ExternalResource = ctx["er_mismatched_lo"]
    er_inactive_lo: ExternalResource = ctx["er_inactive_lo"]
    pi_v1: PracticeItem = ctx["pi_v1"]
    pi_v2: PracticeItem = ctx["pi_v2"]
    pi_inact_lo: PracticeItem = ctx["pi_inact_lo"]
    pi_valid_lo: PracticeItem = ctx["pi_valid_lo"]
    pi_mismatched_lo: PracticeItem = ctx["pi_mismatched_lo"]

    svc = StudyPlanService(db)
    plan = svc.create_plan(u1.id, title="Main Plan")

    # Inactive topic rejected
    with pytest.raises(StudyPlanTopicCatalogNotFoundError):
        svc.add_topic(u1.id, plan.id, topic_id=t_inactive.id)

    # Add t_main first -> missing REQUIRED warning + missing RECOMMENDED info
    spt_main = svc.add_topic(u1.id, plan.id, topic_id=t_main.id)
    with pytest.raises(StudyPlanConflictError):
        svc.add_topic(u1.id, plan.id, topic_id=t_main.id)

    view_missing = svc.get_plan(u1.id, plan.id)
    codes_missing = {a.advisory_code for a in view_missing.prerequisite_advisories}
    assert codes_missing == {
        PrerequisiteAdvisoryCode.MISSING_REQUIRED_PREREQUISITE,
        PrerequisiteAdvisoryCode.MISSING_RECOMMENDED_PREREQUISITE,
    }
    sev_by_code = {
        a.advisory_code: a.severity for a in view_missing.prerequisite_advisories
    }
    assert (
        sev_by_code[PrerequisiteAdvisoryCode.MISSING_REQUIRED_PREREQUISITE]
        == PrerequisiteAdvisorySeverity.WARNING
    )
    assert (
        sev_by_code[PrerequisiteAdvisoryCode.MISSING_RECOMMENDED_PREREQUISITE]
        == PrerequisiteAdvisorySeverity.INFO
    )

    # Add t_req_prereq AFTER t_main -> out-of-order WARNING (non-blocking)
    spt_req = svc.add_topic(u1.id, plan.id, topic_id=t_req.id)
    view_ooo = svc.get_plan(u1.id, plan.id)
    assert any(
        a.advisory_code
        == PrerequisiteAdvisoryCode.PREREQUISITE_SCHEDULED_AFTER_DEPENDENT
        and a.severity == PrerequisiteAdvisorySeverity.WARNING
        for a in view_ooo.prerequisite_advisories
    )

    # Reorder validation: missing, duplicate, foreign IDs rejected with rollback
    with pytest.raises(StudyPlanValidationError):
        svc.reorder_topics(u1.id, plan.id, [spt_main.id])
    with pytest.raises(StudyPlanValidationError):
        svc.reorder_topics(u1.id, plan.id, [spt_main.id, spt_main.id])
    with pytest.raises(StudyPlanValidationError):
        svc.reorder_topics(u1.id, plan.id, [spt_main.id, uuid.uuid4()])

    reordered = svc.reorder_topics(u1.id, plan.id, [spt_req.id, spt_main.id])
    assert [t.id for t in reordered.topics] == [spt_req.id, spt_main.id]
    # Required prereq now precedes dependent -> only RECOMMENDED missing remains
    assert [a.advisory_code for a in reordered.prerequisite_advisories] == [
        PrerequisiteAdvisoryCode.MISSING_RECOMMENDED_PREREQUISITE
    ]

    # Topic status update & removal
    spt_other = svc.add_topic(u1.id, plan.id, topic_id=t_other.id)
    spt_other_upd = svc.update_topic(
        u1.id, plan.id, spt_other.id, status=StudyPlanTopicStatus.IN_PROGRESS
    )
    assert spt_other_upd.status == StudyPlanTopicStatus.IN_PROGRESS
    svc.remove_topic(u1.id, plan.id, spt_other.id)
    with pytest.raises(StudyPlanTopicNotFoundError):
        svc.update_topic(
            u1.id, plan.id, spt_other.id, status=StudyPlanTopicStatus.COMPLETED
        )

    # Activity validation on NEW additions
    with pytest.raises(PlannedActivityReferenceNotFoundError):
        svc.add_activity(
            u1.id,
            plan.id,
            spt_main.id,
            activity_type=PlannedActivityType.STUDY_MATERIAL,
            activity_reference_id=uuid.uuid4(),
            week_number=1,
        )
    for bad_type, bad_id in (
        (PlannedActivityType.STUDY_MATERIAL, sm_draft.id),
        (PlannedActivityType.STUDY_MATERIAL, sm_v1.id),  # superseded by sm_v2
        (PlannedActivityType.STUDY_MATERIAL, sm_wrong_topic.id),
        (PlannedActivityType.STUDY_MATERIAL, sm_inact_lo.id),
        (PlannedActivityType.STUDY_MATERIAL, sm_mismatched_lo.id),
        (PlannedActivityType.EXTERNAL_RESOURCE, er_unavail.id),
        (PlannedActivityType.EXTERNAL_RESOURCE, er_mismatched_lo.id),
        (PlannedActivityType.EXTERNAL_RESOURCE, er_inactive_lo.id),
        (PlannedActivityType.PRACTICE_ITEM, pi_v1.id),  # superseded by pi_v2
        (PlannedActivityType.PRACTICE_ITEM, pi_inact_lo.id),
        (PlannedActivityType.PRACTICE_ITEM, pi_mismatched_lo.id),
    ):
        with pytest.raises(StudyPlanValidationError):
            svc.add_activity(
                u1.id,
                plan.id,
                spt_main.id,
                activity_type=bad_type,
                activity_reference_id=bad_id,
                week_number=1,
            )

    # Active LearningObjective belonging to the correct topic succeeds
    act_valid_lo = svc.add_activity(
        u1.id,
        plan.id,
        spt_main.id,
        activity_type=PlannedActivityType.STUDY_MATERIAL,
        activity_reference_id=sm_valid_lo.id,
        week_number=1,
    )
    assert act_valid_lo.activity_reference_id == sm_valid_lo.id

    act_pi_valid_lo = svc.add_activity(
        u1.id,
        plan.id,
        spt_main.id,
        activity_type=PlannedActivityType.PRACTICE_ITEM,
        activity_reference_id=pi_valid_lo.id,
        week_number=1,
    )
    assert act_pi_valid_lo.activity_reference_id == pi_valid_lo.id

    # Valid additions for all 3 types (latest PUBLISHED)
    act_sm = svc.add_activity(
        u1.id,
        plan.id,
        spt_main.id,
        activity_type=PlannedActivityType.STUDY_MATERIAL,
        activity_reference_id=sm_v2.id,
        week_number=1,
        estimated_minutes=20,
    )
    act_er = svc.add_activity(
        u1.id,
        plan.id,
        spt_main.id,
        activity_type=PlannedActivityType.EXTERNAL_RESOURCE,
        activity_reference_id=er_ok.id,
        week_number=1,
    )
    act_pi = svc.add_activity(
        u1.id,
        plan.id,
        spt_main.id,
        activity_type=PlannedActivityType.PRACTICE_ITEM,
        activity_reference_id=pi_v2.id,
        week_number=2,
    )
    assert act_sm.catalog_summary.is_available is True
    assert act_er.catalog_summary.url == er_ok.url
    assert act_pi.catalog_summary.version == 2
    assert not hasattr(act_pi.catalog_summary, "evaluator_config")
    assert not hasattr(act_pi.catalog_summary, "explanation_markdown")
    assert not hasattr(act_sm.catalog_summary, "body_markdown")

    # Week-number inversion advisory: schedule t_req in week 3 while t_main has week 1
    sm_req = StudyMaterial(
        topic_id=t_req.id,
        identifier=f"sm-req-{uuid.uuid4().hex[:6]}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="Req Guide",
        summary="Req",
        body_markdown="# Req",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"smreq-{uuid.uuid4().hex[:6]}"),
    )
    db.add(sm_req)
    db.commit()
    svc.add_activity(
        u1.id,
        plan.id,
        spt_req.id,
        activity_type=PlannedActivityType.STUDY_MATERIAL,
        activity_reference_id=sm_req.id,
        week_number=3,
    )
    view_week_inv = svc.get_plan(u1.id, plan.id)
    assert any(
        a.advisory_code
        == PrerequisiteAdvisoryCode.PREREQUISITE_SCHEDULED_AFTER_DEPENDENT
        for a in view_week_inv.prerequisite_advisories
    )

    # Independent completion timestamp vs status (SKIPPED does not clear timestamp)
    done_act = svc.set_activity_completion(u1.id, plan.id, act_pi.id, completed=True)
    assert done_act.candidate_completed_at is not None
    assert done_act.status == PlannedActivityStatus.PLANNED

    skipped_act = svc.update_activity(
        u1.id, plan.id, act_pi.id, status=PlannedActivityStatus.SKIPPED, week_number=3
    )
    assert skipped_act.status == PlannedActivityStatus.SKIPPED
    assert skipped_act.candidate_completed_at is not None
    assert skipped_act.week_number == 3

    cleared_act = svc.set_activity_completion(
        u1.id, plan.id, act_pi.id, completed=False
    )
    assert cleared_act.candidate_completed_at is None
    assert cleared_act.status == PlannedActivityStatus.SKIPPED

    # Cross-candidate activity mutation blocked
    with pytest.raises(StudyPlanNotFoundError):
        svc.set_activity_completion(u2.id, plan.id, act_pi.id, completed=True)

    # Historical preservation: archive sm_v2 & pi_v2, mark er_ok UNAVAILABLE ->
    # edits still succeed and exact UUIDs remain preserved!
    sm_v2.status = ContentStatus.ARCHIVED
    pi_v2.status = ContentStatus.ARCHIVED
    er_ok.availability_status = ResourceAvailabilityStatus.UNAVAILABLE
    db.commit()

    edited_hist = svc.update_activity(
        u1.id, plan.id, act_pi.id, week_number=4, estimated_minutes=30
    )
    assert edited_hist.activity_reference_id == pi_v2.id
    assert edited_hist.catalog_summary.is_available is True
    assert edited_hist.catalog_summary.status == ContentStatus.ARCHIVED

    # Missing/deleted catalog reference -> safe unavailable-reference representation
    svc.remove_activity(u1.id, plan.id, act_er.id)
    ghost_act = svc.add_activity(
        u1.id,
        plan.id,
        spt_main.id,
        activity_type=PlannedActivityType.STUDY_MATERIAL,
        activity_reference_id=sm_v1.id,  # sm_v2 is ARCHIVED, so sm_v1 is now latest PUBLISHED!
        week_number=1,
    )
    # Remove the ExternalResource row via raw SQL/ORM to simulate deleted catalog row
    db.execute(
        update(PlannedActivity)
        .where(PlannedActivity.id == ghost_act.id)
        .values(activity_reference_id=uuid.uuid4())
    )
    db.commit()

    retrieved = svc.get_plan(u1.id, plan.id)
    ghost_views = [
        a for t in retrieved.topics for a in t.activities if a.id == ghost_act.id
    ]
    assert len(ghost_views) == 1
    assert ghost_views[0].catalog_summary.is_available is False

    # Remove activity
    svc.remove_activity(u1.id, plan.id, ghost_act.id)
    with pytest.raises(PlannedActivityNotFoundError):
        svc.update_activity(u1.id, plan.id, ghost_act.id, week_number=2)

    # Verify zero formal/practice side effects
    assert db.execute(select(func.count(CandidateSkill.id))).scalar_one() == 0
    assert db.execute(select(func.count(VerificationResult.id))).scalar_one() == 0
    assert db.execute(select(func.count(EvidenceItem.id))).scalar_one() == 0
    assert db.execute(select(func.count(PracticeAttempt.id))).scalar_one() == 0
    assert db.execute(select(func.count(PracticeSession.id))).scalar_one() == 0
    assert db.execute(select(func.count(AssessmentAttempt.id))).scalar_one() == 0

    # Non-uniqueness IntegrityError is NOT misreported as StudyPlanConflictError
    orig_add_topic = svc.repo.add_plan_topic

    def _raise_other_integrity(*args: Any, **kwargs: Any) -> Any:
        raise IntegrityError(
            "INSERT INTO study_plan_topics ...",
            {},
            Exception("CHECK constraint failed: ck_unrelated_constraint"),
        )

    svc.repo.add_plan_topic = _raise_other_integrity  # type: ignore[method-assign]
    try:
        with pytest.raises(IntegrityError):
            svc.add_topic(u1.id, plan.id, topic_id=t_other.id)
    finally:
        svc.repo.add_plan_topic = orig_add_topic  # type: ignore[method-assign]


def test_study_plan_service_sqlite_and_query_bounds(tmp_path: Path) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        ctx = _seed_service_dataset(db)
        _assert_lifecycle_and_ownership(db, ctx)
        _assert_topics_activities_prereqs_and_history(db, ctx)

        u1: User = ctx["u1"]
        svc = StudyPlanService(db)
        plans, _ = svc.list_plans(u1.id, status=StudyPlanStatus.ACTIVE)
        plan_id = plans[0].id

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
            svc.get_plan(u1.id, plan_id)
            assert len(executed_queries) <= 10
        finally:
            event.remove(engine, "before_cursor_execute", _count_query)
    finally:
        db.close()
        engine.dispose()


@pytest.mark.postgres
def test_study_plan_service_live_postgres_parity(postgres_url: str) -> None:
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_sp_svc_")
    try:
        session_factory = harness.setup(use_alembic=True)
        with session_factory() as db:
            ctx = _seed_service_dataset(db)
            _assert_lifecycle_and_ownership(db, ctx)
            _assert_topics_activities_prereqs_and_history(db, ctx)
    finally:
        harness.teardown()
