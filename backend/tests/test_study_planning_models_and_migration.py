import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, event, inspect, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import Base
from app.models.candidate_profile import CandidateProfile
from app.models.learning_content import (
    ContentStatus,
    ExternalAccessType,
    ExternalResource,
    ExternalResourceType,
    LearningDifficulty,
    ResourceAvailabilityStatus,
    StudyMaterial,
    StudyMaterialType,
)
from app.models.practice import PracticeItem, PracticeQuestionType
from app.models.study_plan import (
    PlannedActivity,
    PlannedActivityStatus,
    PlannedActivityType,
    StudyPlan,
    StudyPlanStatus,
    StudyPlanTopic,
    StudyPlanTopicStatus,
)
from app.models.taxonomy import Subject, Topic
from app.models.user import User
from tests.postgres_harness import PostgresSchemaHarness


def _sha256(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _sqlite_fk_session(tmp_path: Path) -> tuple[Session, Engine]:
    db_file = tmp_path / "study_plan_fk_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}")

    @event.listens_for(engine, "connect")
    def _set_fk_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return session_local(), engine


def _seed_prerequisites(
    db: Session,
) -> tuple[
    CandidateProfile,
    Topic,
    Topic,
    PracticeItem,
    PracticeItem,
    StudyMaterial,
    StudyMaterial,
    ExternalResource,
]:
    uid = uuid.uuid4().hex[:8]
    user = User(
        email=f"sp_u_{uid}@nextround.in",
        name="Study Plan User",
        hashed_password="pwd",
        username=f"sp_u_{uid}",
    )
    db.add(user)
    db.flush()

    profile = CandidateProfile(user_id=user.id)
    db.add(profile)
    db.flush()

    subj = Subject(identifier=f"algo-{uid}", name="Algorithms", description="Algo")
    db.add(subj)
    db.flush()

    t1 = Topic(
        subject_id=subj.id,
        identifier=f"graphs-{uid}",
        name="Graphs",
        description="Graphs",
        order_index=0,
    )
    t2 = Topic(
        subject_id=subj.id,
        identifier=f"dp-{uid}",
        name="Dynamic Programming",
        description="DP",
        order_index=1,
    )
    db.add_all([t1, t2])
    db.flush()

    pi_v1 = PracticeItem(
        identifier=f"pi-bfs-{uid}",
        version=1,
        status=ContentStatus.ARCHIVED,
        topic_id=t1.id,
        question_type=PracticeQuestionType.MCQ,
        title="BFS v1",
        prompt_markdown="BFS v1?",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"piv1-{uid}"),
    )
    pi_v2 = PracticeItem(
        identifier=f"pi-bfs-{uid}",
        version=2,
        status=ContentStatus.PUBLISHED,
        topic_id=t1.id,
        question_type=PracticeQuestionType.MCQ,
        title="BFS v2",
        prompt_markdown="BFS v2?",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"piv2-{uid}"),
    )
    sm_v1 = StudyMaterial(
        topic_id=t1.id,
        identifier=f"sm-bfs-{uid}",
        version=1,
        status=ContentStatus.ARCHIVED,
        material_type=StudyMaterialType.EXPLANATION,
        title="BFS Guide v1",
        summary="Guide v1",
        body_markdown="# Guide v1",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"smv1-{uid}"),
    )
    sm_v2 = StudyMaterial(
        topic_id=t1.id,
        identifier=f"sm-bfs-{uid}",
        version=2,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="BFS Guide v2",
        summary="Guide v2",
        body_markdown="# Guide v2",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"smv2-{uid}"),
    )
    er = ExternalResource(
        url=f"https://example.com/bfs-{uid}",
        normalized_url=f"https://example.com/bfs-{uid}",
        title="BFS Visualizer",
        description="Visualizer",
        provider="Example",
        resource_type=ExternalResourceType.TUTORIAL,
        difficulty=LearningDifficulty.BEGINNER,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.PUBLISHED,
        availability_status=ResourceAvailabilityStatus.AVAILABLE,
    )
    db.add_all([pi_v1, pi_v2, sm_v1, sm_v2, er])
    db.commit()
    return profile, t1, t2, pi_v1, pi_v2, sm_v1, sm_v2, er


def _assert_study_planning_behavior(db: Session) -> None:
    profile, t1, t2, pi_v1, pi_v2, sm_v1, sm_v2, er = _seed_prerequisites(db)
    today = datetime.now(UTC).date()

    # 1. Multiple ACTIVE plans per candidate permitted + default start_date + editable start_date
    plan1 = StudyPlan(
        candidate_profile_id=profile.id,
        title="Placement Sprint",
        description="Core DSA prep",
        weekly_study_minutes=300,
    )
    plan2 = StudyPlan(
        candidate_profile_id=profile.id,
        title="System Design Track",
        start_date=today + timedelta(days=7),
        target_date=today + timedelta(days=35),
        status=StudyPlanStatus.ACTIVE,
    )
    db.add_all([plan1, plan2])
    db.commit()
    db.refresh(plan1)
    db.refresh(plan2)

    assert plan1.status == StudyPlanStatus.ACTIVE
    assert plan1.start_date == today
    assert plan1.created_at is not None
    assert plan1.updated_at is not None
    assert len(profile.study_plans) == 2

    # Editable start_date & target_date (independently editable) + deterministic updated_at
    past_ts = datetime.now(UTC) - timedelta(hours=2)
    db.execute(
        update(StudyPlan).where(StudyPlan.id == plan1.id).values(updated_at=past_ts)
    )
    db.commit()
    db.refresh(plan1)
    plan1.start_date = today - timedelta(days=1)
    plan1.target_date = today - timedelta(days=5)
    db.commit()
    db.refresh(plan1)
    assert plan1.start_date == today - timedelta(days=1)
    assert plan1.target_date == today - timedelta(days=5)
    assert plan1.updated_at.replace(tzinfo=UTC) > past_ts

    # 2. StudyPlanTopic: same topic allowed across different plans, unique within a plan
    spt1_t1 = StudyPlanTopic(
        study_plan_id=plan1.id,
        topic_id=t1.id,
        order_index=0,
        status=StudyPlanTopicStatus.IN_PROGRESS,
    )
    spt1_t2 = StudyPlanTopic(
        study_plan_id=plan1.id,
        topic_id=t2.id,
        order_index=1,
        status=StudyPlanTopicStatus.NOT_STARTED,
    )
    spt2_t1 = StudyPlanTopic(
        study_plan_id=plan2.id,
        topic_id=t1.id,
        order_index=0,
        status=StudyPlanTopicStatus.NOT_STARTED,
    )
    db.add_all([spt1_t1, spt1_t2, spt2_t1])
    db.commit()

    assert [t.topic_id for t in plan1.topics] == [t1.id, t2.id]
    assert spt1_t1.topic.id == t1.id

    # Duplicate (study_plan_id, topic_id) rejected
    dup_topic = StudyPlanTopic(study_plan_id=plan1.id, topic_id=t1.id, order_index=2)
    db.add(dup_topic)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    # 3. PlannedActivity: all activity types, statuses, candidate_completed_at, exact historical v1 ID
    assert "COMPLETED" not in {s.value for s in PlannedActivityStatus}
    completed_ts = datetime.now(UTC)
    act_practice = PlannedActivity(
        study_plan_topic_id=spt1_t1.id,
        activity_type=PlannedActivityType.PRACTICE_ITEM,
        activity_reference_id=pi_v1.id,
        week_number=1,
        estimated_minutes=20,
        status=PlannedActivityStatus.IN_PROGRESS,
        candidate_completed_at=completed_ts,
    )
    act_material = PlannedActivity(
        study_plan_topic_id=spt1_t1.id,
        activity_type=PlannedActivityType.STUDY_MATERIAL,
        activity_reference_id=sm_v1.id,
        week_number=1,
        estimated_minutes=15,
        status=PlannedActivityStatus.PLANNED,
    )
    act_external = PlannedActivity(
        study_plan_topic_id=spt1_t1.id,
        activity_type=PlannedActivityType.EXTERNAL_RESOURCE,
        activity_reference_id=er.id,
        week_number=2,
        status=PlannedActivityStatus.SKIPPED,
    )
    db.add_all([act_practice, act_material, act_external])
    db.commit()
    db.refresh(act_practice)

    # Exact superseded v1 PracticeItem and StudyMaterial IDs are preserved
    assert act_practice.activity_reference_id == pi_v1.id
    assert act_practice.activity_reference_id != pi_v2.id
    assert act_material.activity_reference_id == sm_v1.id
    assert act_material.activity_reference_id != sm_v2.id
    assert act_practice.candidate_completed_at is not None
    assert len(spt1_t1.activities) == 3

    # Deterministic updated_at advancement on StudyPlanTopic & PlannedActivity
    assert spt1_t1.created_at is not None
    assert spt1_t1.updated_at is not None
    assert act_material.created_at is not None
    assert act_material.updated_at is not None
    db.execute(
        update(StudyPlanTopic)
        .where(StudyPlanTopic.id == spt1_t1.id)
        .values(updated_at=past_ts)
    )
    db.execute(
        update(PlannedActivity)
        .where(PlannedActivity.id == act_material.id)
        .values(updated_at=past_ts)
    )
    db.commit()
    db.refresh(spt1_t1)
    db.refresh(act_material)
    spt1_t1.status = StudyPlanTopicStatus.COMPLETED
    act_material.status = PlannedActivityStatus.IN_PROGRESS
    db.commit()
    db.refresh(spt1_t1)
    db.refresh(act_material)
    assert spt1_t1.updated_at.replace(tzinfo=UTC) > past_ts
    assert act_material.updated_at.replace(tzinfo=UTC) > past_ts

    # 4. Check constraints: week_number >= 1, estimated_minutes > 0, weekly_study_minutes > 0,
    #    order_index >= 0, title non-empty
    for bad_obj in (
        StudyPlan(candidate_profile_id=profile.id, title="   "),
        StudyPlan(
            candidate_profile_id=profile.id,
            title="Zero minutes",
            weekly_study_minutes=0,
        ),
        StudyPlanTopic(study_plan_id=plan2.id, topic_id=t2.id, order_index=-1),
        PlannedActivity(
            study_plan_topic_id=spt1_t1.id,
            activity_type=PlannedActivityType.STUDY_MATERIAL,
            activity_reference_id=sm_v1.id,
            week_number=0,
        ),
        PlannedActivity(
            study_plan_topic_id=spt1_t1.id,
            activity_type=PlannedActivityType.STUDY_MATERIAL,
            activity_reference_id=sm_v1.id,
            week_number=1,
            estimated_minutes=0,
        ),
    ):
        db.add(bad_obj)
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # 5. Restrictive deletion on CandidateProfile and Topic
    db.delete(profile)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    db.delete(t1)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_study_planning_models_sqlite(tmp_path: Path) -> None:
    db, engine = _sqlite_fk_session(tmp_path)
    try:
        _assert_study_planning_behavior(db)
    finally:
        db.close()
        engine.dispose()


def test_migration_019_sqlite_upgrade_downgrade_reupgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_019.db"
    db_url = f"sqlite:///{db_path.as_posix()}"
    backend_dir = Path(__file__).resolve().parent.parent
    alembic_cfg = Config(str(backend_dir / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "migrations"))

    engine = create_engine(db_url)
    try:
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
            alembic_cfg.attributes["connection"] = conn
            command.upgrade(alembic_cfg, "019_create_study_planning_tables")
            tables = set(inspect(conn).get_table_names())
            assert {"study_plans", "study_plan_topics", "planned_activities"} <= tables

            command.downgrade(alembic_cfg, "018_create_practice_engine_tables")
            tables_down = set(inspect(conn).get_table_names())
            assert "study_plans" not in tables_down
            assert "study_plan_topics" not in tables_down
            assert "planned_activities" not in tables_down

            command.upgrade(alembic_cfg, "019_create_study_planning_tables")
            tables_reup = set(inspect(conn).get_table_names())
            assert {
                "study_plans",
                "study_plan_topics",
                "planned_activities",
            } <= tables_reup
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_study_planning_migration_019_and_models_live_postgres(
    postgres_url: str,
) -> None:
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_study_plan_")
    try:
        session_factory = harness.setup(use_alembic=True)
        with session_factory() as db:
            _assert_study_planning_behavior(db)

        # Verify downgrade & re-upgrade cleanly drop and recreate PostgreSQL enums/tables
        backend_dir = Path(__file__).resolve().parent.parent
        alembic_cfg = Config(str(backend_dir / "alembic.ini"))
        alembic_cfg.set_main_option("script_location", str(backend_dir / "migrations"))
        assert harness._test_engine is not None
        with harness._test_engine.connect() as conn:
            conn.execute(text(f"SET search_path TO {harness.schema_name}"))
            conn.commit()
            alembic_cfg.attributes["connection"] = conn
            alembic_cfg.attributes["target_schema"] = harness.schema_name
            command.downgrade(alembic_cfg, "018_create_practice_engine_tables")
            tables_down = set(inspect(conn).get_table_names(schema=harness.schema_name))
            assert "study_plans" not in tables_down
            command.upgrade(alembic_cfg, "019_create_study_planning_tables")
            tables_up = set(inspect(conn).get_table_names(schema=harness.schema_name))
            assert {
                "study_plans",
                "study_plan_topics",
                "planned_activities",
            } <= tables_up
    finally:
        harness.teardown()
