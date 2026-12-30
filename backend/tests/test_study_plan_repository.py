import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, event, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import Base
from app.models.candidate_profile import CandidateProfile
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
from app.repositories.study_plan import StudyPlanRepository
from tests.postgres_harness import PostgresSchemaHarness


def _sha256(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _sqlite_session(tmp_path: Path) -> tuple[Session, Engine]:
    db_file = tmp_path / "study_plan_repo_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}")

    @event.listens_for(engine, "connect")
    def _set_fk_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return session_local(), engine


def _seed_repository_dataset(db: Session) -> dict[str, Any]:
    uid = uuid.uuid4().hex[:8]
    now = datetime.now(UTC)

    u1 = User(
        email=f"spr_u1_{uid}@nextround.in",
        name="SPR U1",
        hashed_password="pwd",
        username=f"spr_u1_{uid}",
    )
    u2 = User(
        email=f"spr_u2_{uid}@nextround.in",
        name="SPR U2",
        hashed_password="pwd",
        username=f"spr_u2_{uid}",
    )
    db.add_all([u1, u2])
    db.flush()

    p1 = CandidateProfile(user_id=u1.id)
    p2 = CandidateProfile(user_id=u2.id)
    db.add_all([p1, p2])
    db.flush()

    subj = Subject(identifier=f"algo-{uid}", name="Algo", description="Algo")
    db.add(subj)
    db.flush()
    t1 = Topic(
        subject_id=subj.id, identifier=f"t1-{uid}", name="Topic 1", description="T1"
    )
    t2 = Topic(
        subject_id=subj.id,
        identifier=f"t2-{uid}",
        name="Topic 2",
        description="T2",
        order_index=1,
    )
    db.add_all([t1, t2])
    db.flush()

    sm_v1 = StudyMaterial(
        topic_id=t1.id,
        identifier=f"sm-{uid}",
        version=1,
        status=ContentStatus.ARCHIVED,
        material_type=StudyMaterialType.EXPLANATION,
        title="Guide v1",
        summary="v1",
        body_markdown="# v1",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"sm1-{uid}"),
    )
    sm_v2 = StudyMaterial(
        topic_id=t1.id,
        identifier=f"sm-{uid}",
        version=2,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="Guide v2",
        summary="v2",
        body_markdown="# v2",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"sm2-{uid}"),
    )
    er_unavail = ExternalResource(
        url=f"https://example.com/unavail-{uid}",
        normalized_url=f"https://example.com/unavail-{uid}",
        title="Unavailable Resource",
        description="Desc",
        provider="Ex",
        resource_type=ExternalResourceType.TUTORIAL,
        difficulty=LearningDifficulty.BEGINNER,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.ARCHIVED,
        availability_status=ResourceAvailabilityStatus.UNAVAILABLE,
    )
    pi_v1 = PracticeItem(
        identifier=f"pi-{uid}",
        version=1,
        status=ContentStatus.ARCHIVED,
        topic_id=t1.id,
        question_type=PracticeQuestionType.MCQ,
        title="MCQ v1",
        prompt_markdown="Q1?",
        difficulty=LearningDifficulty.BEGINNER,
        evaluator_config={"secret": "A"},
        explanation_markdown="Private explanation",
        content_hash=_sha256(f"pi1-{uid}"),
    )
    pi_v2 = PracticeItem(
        identifier=f"pi-{uid}",
        version=2,
        status=ContentStatus.PUBLISHED,
        topic_id=t1.id,
        question_type=PracticeQuestionType.MCQ,
        title="MCQ v2",
        prompt_markdown="Q2?",
        difficulty=LearningDifficulty.BEGINNER,
        evaluator_config={"secret": "B"},
        explanation_markdown="Private explanation v2",
        content_hash=_sha256(f"pi2-{uid}"),
    )
    db.add_all([sm_v1, sm_v2, er_unavail, pi_v1, pi_v2])
    db.flush()
    db.add(
        ExternalResourceTopic(
            external_resource_id=er_unavail.id, topic_id=t1.id, order_index=0
        )
    )

    plan1 = StudyPlan(
        candidate_profile_id=p1.id,
        title="Plan 1",
        status=StudyPlanStatus.ACTIVE,
        created_at=now - timedelta(hours=2),
        updated_at=now - timedelta(hours=2),
    )
    plan2 = StudyPlan(
        candidate_profile_id=p1.id,
        title="Plan 2",
        status=StudyPlanStatus.PAUSED,
        created_at=now - timedelta(hours=1),
        updated_at=now - timedelta(hours=1),
    )
    plan_other = StudyPlan(
        candidate_profile_id=p2.id,
        title="Other Plan",
        status=StudyPlanStatus.ACTIVE,
    )
    db.add_all([plan1, plan2, plan_other])
    db.flush()

    spt1 = StudyPlanTopic(
        study_plan_id=plan1.id,
        topic_id=t1.id,
        order_index=0,
        status=StudyPlanTopicStatus.IN_PROGRESS,
    )
    spt2 = StudyPlanTopic(
        study_plan_id=plan1.id,
        topic_id=t2.id,
        order_index=1,
        status=StudyPlanTopicStatus.NOT_STARTED,
    )
    spt_p2 = StudyPlanTopic(
        study_plan_id=plan2.id,
        topic_id=t1.id,
        order_index=0,
    )
    db.add_all([spt1, spt2, spt_p2])
    db.flush()

    act1 = PlannedActivity(
        study_plan_topic_id=spt1.id,
        activity_type=PlannedActivityType.STUDY_MATERIAL,
        activity_reference_id=sm_v1.id,
        week_number=1,
        status=PlannedActivityStatus.PLANNED,
    )
    act2 = PlannedActivity(
        study_plan_topic_id=spt1.id,
        activity_type=PlannedActivityType.EXTERNAL_RESOURCE,
        activity_reference_id=er_unavail.id,
        week_number=1,
        status=PlannedActivityStatus.PLANNED,
    )
    act3 = PlannedActivity(
        study_plan_topic_id=spt1.id,
        activity_type=PlannedActivityType.PRACTICE_ITEM,
        activity_reference_id=pi_v1.id,
        week_number=2,
        status=PlannedActivityStatus.PLANNED,
    )
    db.add_all([act1, act2, act3])
    db.commit()

    return {
        "p1": p1,
        "p2": p2,
        "t1": t1,
        "t2": t2,
        "sm_v1": sm_v1,
        "sm_v2": sm_v2,
        "er_unavail": er_unavail,
        "pi_v1": pi_v1,
        "pi_v2": pi_v2,
        "plan1": plan1,
        "plan2": plan2,
        "plan_other": plan_other,
        "spt1": spt1,
        "spt2": spt2,
        "spt_p2": spt_p2,
        "act1": act1,
        "act2": act2,
        "act3": act3,
    }


def _assert_study_plan_repository_behavior(db: Session, ctx: dict[str, Any]) -> None:
    p1: CandidateProfile = ctx["p1"]
    p2: CandidateProfile = ctx["p2"]
    plan1: StudyPlan = ctx["plan1"]
    plan2: StudyPlan = ctx["plan2"]
    plan_other: StudyPlan = ctx["plan_other"]
    spt1: StudyPlanTopic = ctx["spt1"]
    spt_p2: StudyPlanTopic = ctx["spt_p2"]
    act1: PlannedActivity = ctx["act1"]
    act2: PlannedActivity = ctx["act2"]
    sm_v1: StudyMaterial = ctx["sm_v1"]
    sm_v2: StudyMaterial = ctx["sm_v2"]
    er_unavail: ExternalResource = ctx["er_unavail"]
    pi_v1: PracticeItem = ctx["pi_v1"]
    pi_v2: PracticeItem = ctx["pi_v2"]

    repo = StudyPlanRepository(db)

    # 1. Candidate isolation & cross-plan isolation
    assert repo.get_candidate_plan(plan1.id, p1.id, include_children=True) is not None
    assert repo.get_candidate_plan(plan1.id, p2.id) is None
    assert repo.get_candidate_plan(plan_other.id, p1.id) is None

    # Child lookups reject cross-candidate and cross-plan access
    assert repo.get_plan_topic(plan1.id, spt1.id, p1.id) is not None
    assert repo.get_plan_topic(plan1.id, spt1.id, p2.id) is None
    assert repo.get_plan_topic(plan2.id, spt1.id, p1.id) is None
    assert repo.get_plan_topic(plan1.id, spt_p2.id, p1.id) is None

    assert repo.get_activity(plan1.id, act1.id, p1.id) is not None
    assert repo.get_activity(plan1.id, act1.id, p2.id) is None
    assert repo.get_activity(plan2.id, act1.id, p1.id) is None

    # 2. Pagination & status filtering
    plans_all, total_all = repo.list_candidate_plans(p1.id, limit=1, offset=0)
    assert total_all == 2
    assert [p.id for p in plans_all] == [plan2.id]  # created_at DESC

    plans_page2, total_page2 = repo.list_candidate_plans(p1.id, limit=1, offset=1)
    assert total_page2 == 2
    assert [p.id for p in plans_page2] == [plan1.id]

    plans_paused, total_paused = repo.list_candidate_plans(
        p1.id, status=StudyPlanStatus.PAUSED
    )
    assert total_paused == 1
    assert [p.id for p in plans_paused] == [plan2.id]

    # 3. Parent locking (_apply_for_update compiles FOR UPDATE on PostgreSQL)
    if db.get_bind().dialect.name == "postgresql":
        pg_sql = str(
            repo._apply_for_update(select(StudyPlan)).compile(
                dialect=postgresql.dialect()  # type: ignore[no-untyped-call]
            )
        )
        assert "FOR UPDATE" in pg_sql
    locked_plan = repo.get_candidate_plan(plan1.id, p1.id, for_update=True)
    assert locked_plan is not None

    # 4. Batched exact-UUID catalog lookup (preserves archived/superseded/unavailable)
    empty_batch = repo.fetch_catalog_references_batch()
    assert empty_batch.study_materials == {}
    assert empty_batch.external_resources == {}
    assert empty_batch.practice_items == {}

    batch = repo.fetch_catalog_references_batch(
        study_material_ids=[sm_v1.id],
        external_resource_ids=[er_unavail.id],
        practice_item_ids=[pi_v1.id],
    )
    assert set(batch.study_materials.keys()) == {sm_v1.id}
    assert sm_v2.id not in batch.study_materials
    assert batch.study_materials[sm_v1.id].version == 1
    assert batch.study_materials[sm_v1.id].status == ContentStatus.ARCHIVED

    assert set(batch.external_resources.keys()) == {er_unavail.id}
    assert (
        batch.external_resources[er_unavail.id].availability_status
        == ResourceAvailabilityStatus.UNAVAILABLE
    )
    assert len(batch.external_resources[er_unavail.id].topic_ids) == 1

    assert set(batch.practice_items.keys()) == {pi_v1.id}
    assert pi_v2.id not in batch.practice_items
    assert batch.practice_items[pi_v1.id].version == 1
    assert not hasattr(batch.practice_items[pi_v1.id], "evaluator_config")
    assert not hasattr(batch.practice_items[pi_v1.id], "explanation_markdown")

    # 5. Child deletion (flush only; rollback reverts)
    repo.delete_activity(act2)
    assert repo.get_activity(plan1.id, act2.id, p1.id) is None
    db.rollback()
    assert repo.get_activity(plan1.id, act2.id, p1.id) is not None


def test_study_plan_repository_sqlite_and_query_bounds(tmp_path: Path) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        ctx = _seed_repository_dataset(db)
        _assert_study_plan_repository_behavior(db, ctx)

        p1_id = ctx["p1"].id
        plan1_id = ctx["plan1"].id
        sm_v1_id = ctx["sm_v1"].id
        er_id = ctx["er_unavail"].id
        pi_v1_id = ctx["pi_v1"].id

        repo = StudyPlanRepository(db)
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
            # Empty catalog batch executes 0 queries
            repo.fetch_catalog_references_batch()
            assert len(executed_queries) == 0

            # Full plan + selectinload children executes <= 4 queries (no N+1)
            loaded = repo.get_candidate_plan(plan1_id, p1_id, include_children=True)
            assert loaded is not None
            assert len(loaded.topics) == 2
            assert len(loaded.topics[0].activities) == 3
            assert len(executed_queries) <= 4

            # Batched catalog lookup executes <= 3 queries
            executed_queries.clear()
            repo.fetch_catalog_references_batch(
                study_material_ids=[sm_v1_id],
                external_resource_ids=[er_id],
                practice_item_ids=[pi_v1_id],
            )
            assert len(executed_queries) <= 3
        finally:
            event.remove(engine, "before_cursor_execute", _count_query)
    finally:
        db.close()
        engine.dispose()


@pytest.mark.postgres
def test_study_plan_repository_live_postgres_parity(postgres_url: str) -> None:
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_sp_repo_")
    try:
        session_factory = harness.setup(use_alembic=True)
        with session_factory() as db:
            ctx = _seed_repository_dataset(db)
            _assert_study_plan_repository_behavior(db, ctx)
    finally:
        harness.teardown()
