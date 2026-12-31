import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import Base
from app.models.learning_content import (
    ContentStatus,
    ExternalAccessType,
    ExternalResource,
    ExternalResourceTopic,
    ExternalResourceType,
    LearningDifficulty,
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
from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    LearningObjective,
    Subject,
    Topic,
)
from app.models.user import User
from app.repositories.practice_analytics import PracticeAnalyticsRepository
from tests.postgres_harness import PostgresSchemaHarness


def _sha256(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _sqlite_session(tmp_path: Path) -> tuple[Session, object]:
    db_file = tmp_path / "analytics_repo_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}")

    @event.listens_for(engine, "connect")
    def _set_fk_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return session_local(), engine


def _seed_analytics_dataset(db: Session) -> dict[str, object]:
    uid = uuid.uuid4().hex[:8]
    now = datetime.now(UTC)
    old_time = now - timedelta(days=10)

    u1 = User(
        email=f"an_u1_{uid}@nextround.in",
        name="Analytics U1",
        hashed_password="pwd",
        username=f"an_u1_{uid}",
    )
    u2 = User(
        email=f"an_u2_{uid}@nextround.in",
        name="Analytics U2",
        hashed_password="pwd",
        username=f"an_u2_{uid}",
    )
    disc_cs = EngineeringDiscipline(
        identifier=f"cs-{uid}", name="Computer Science", description="CS"
    )
    disc_ec = EngineeringDiscipline(
        identifier=f"ec-{uid}", name="Electronics", description="EC"
    )
    subj_shared = Subject(
        identifier=f"math-{uid}", name="Discrete Math", description="Shared"
    )
    subj_cs = Subject(
        identifier=f"algo-{uid}", name="Algorithms", description="CS only"
    )
    db.add_all([u1, u2, disc_cs, disc_ec, subj_shared, subj_cs])
    db.flush()

    db.add_all(
        [
            DisciplineSubject(
                discipline_id=disc_cs.id, subject_id=subj_shared.id, order_index=0
            ),
            DisciplineSubject(
                discipline_id=disc_ec.id, subject_id=subj_shared.id, order_index=0
            ),
            DisciplineSubject(
                discipline_id=disc_cs.id, subject_id=subj_cs.id, order_index=1
            ),
        ]
    )

    topic_shared = Topic(
        subject_id=subj_shared.id,
        identifier=f"logic-{uid}",
        name="Logic",
        description="Logic",
        order_index=0,
    )
    topic_cs = Topic(
        subject_id=subj_cs.id,
        identifier=f"graphs-{uid}",
        name="Graphs",
        description="Graphs",
        order_index=0,
    )
    topic_inactive = Topic(
        subject_id=subj_cs.id,
        identifier=f"legacy-{uid}",
        name="Legacy",
        description="Inactive topic",
        order_index=1,
        is_active=False,
    )
    db.add_all([topic_shared, topic_cs, topic_inactive])
    db.flush()

    lo1 = LearningObjective(
        topic_id=topic_cs.id,
        identifier=f"lo-bfs-{uid}",
        title="BFS",
        description="BFS",
    )
    db.add(lo1)
    db.flush()

    # Catalog items:
    # - shared_mcq (v1 ARCHIVED, v2 PUBLISHED) -> counts as 1 available item
    # - cs_num (v1 PUBLISHED, lo1) -> counts as 1 available item
    # - cs_self (v1 PUBLISHED, no LO) -> counts as 1 available item
    # - inactive_mcq (v1 PUBLISHED on inactive topic) -> 0 available catalog items
    shared_v1 = PracticeItem(
        identifier=f"shared-mcq-{uid}",
        version=1,
        status=ContentStatus.ARCHIVED,
        topic_id=topic_shared.id,
        question_type=PracticeQuestionType.MCQ,
        title="Logic v1",
        prompt_markdown="Prompt",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"sv1-{uid}"),
    )
    shared_v2 = PracticeItem(
        identifier=f"shared-mcq-{uid}",
        version=2,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_shared.id,
        question_type=PracticeQuestionType.MCQ,
        title="Logic v2",
        prompt_markdown="Prompt",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"sv2-{uid}"),
    )
    cs_num = PracticeItem(
        identifier=f"cs-num-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_cs.id,
        learning_objective_id=lo1.id,
        question_type=PracticeQuestionType.NUMERICAL,
        title="BFS Steps",
        prompt_markdown="Prompt",
        difficulty=LearningDifficulty.INTERMEDIATE,
        content_hash=_sha256(f"csn-{uid}"),
    )
    cs_self = PracticeItem(
        identifier=f"cs-self-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_cs.id,
        question_type=PracticeQuestionType.SELF_ASSESSED,
        title="BFS Proof",
        prompt_markdown="Prompt",
        difficulty=LearningDifficulty.ADVANCED,
        content_hash=_sha256(f"css-{uid}"),
    )
    inactive_mcq = PracticeItem(
        identifier=f"legacy-mcq-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_inactive.id,
        question_type=PracticeQuestionType.MCQ,
        title="Legacy Q",
        prompt_markdown="Prompt",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"leg-{uid}"),
    )
    db.add_all([shared_v1, shared_v2, cs_num, cs_self, inactive_mcq])
    db.flush()

    # StudyMaterial & ExternalResource baseline
    sm = StudyMaterial(
        topic_id=topic_cs.id,
        identifier=f"sm-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="Graph Notes",
        summary="Summary",
        body_markdown="Body",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"sm-{uid}"),
    )
    er = ExternalResource(
        url=f"https://example.com/{uid}",
        normalized_url=f"https://example.com/{uid}",
        title="Graph Video",
        description="Video",
        provider="MIT",
        resource_type=ExternalResourceType.VIDEO,
        difficulty=LearningDifficulty.BEGINNER,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.PUBLISHED,
    )
    db.add_all([sm, er])
    db.flush()
    db.add(ExternalResourceTopic(external_resource_id=er.id, topic_id=topic_cs.id))
    db.flush()

    # Sessions for u1:
    # - sess_old (ABANDONED, old_time): contains shared_v1 + inactive_mcq
    # - sess_recent (COMPLETED, now): contains shared_v2 + cs_num + cs_self
    sess_old = PracticeSession(
        user_id=u1.id,
        discipline_id=disc_cs.id,
        status=PracticeSessionStatus.ABANDONED,
        started_at=old_time,
        abandoned_at=old_time,
        created_at=old_time,
        updated_at=old_time,
    )
    sess_recent = PracticeSession(
        user_id=u1.id,
        discipline_id=disc_cs.id,
        status=PracticeSessionStatus.COMPLETED,
        started_at=now,
        completed_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add_all([sess_old, sess_recent])
    db.flush()

    db.add_all(
        [
            PracticeSessionItem(
                session_id=sess_old.id, practice_item_id=shared_v1.id, order_index=0
            ),
            PracticeSessionItem(
                session_id=sess_old.id, practice_item_id=inactive_mcq.id, order_index=1
            ),
            PracticeSessionItem(
                session_id=sess_recent.id, practice_item_id=shared_v2.id, order_index=0
            ),
            PracticeSessionItem(
                session_id=sess_recent.id, practice_item_id=cs_num.id, order_index=1
            ),
            PracticeSessionItem(
                session_id=sess_recent.id, practice_item_id=cs_self.id, order_index=2
            ),
        ]
    )
    db.flush()

    # Attempts for u1:
    # 1. shared_v1 (old_time, ABANDONED session) -> INCORRECT
    # 2. inactive_mcq (old_time, ABANDONED session) -> CORRECT
    # 3. shared_v2 (now) -> PARTIALLY_CORRECT (#1), then CORRECT (#2)
    # 4. cs_num (now) -> PARTIALLY_CORRECT (must NOT count as CORRECT!)
    # 5. cs_self (now) -> SELF_COMPLETED
    attempts_spec = [
        (sess_old.id, shared_v1.id, 1, old_time, PracticeOutcome.INCORRECT, True),
        (sess_old.id, inactive_mcq.id, 1, old_time, PracticeOutcome.CORRECT, True),
        (
            sess_recent.id,
            shared_v2.id,
            1,
            now - timedelta(minutes=2),
            PracticeOutcome.PARTIALLY_CORRECT,
            True,
        ),
        (sess_recent.id, shared_v2.id, 2, now, PracticeOutcome.CORRECT, True),
        (sess_recent.id, cs_num.id, 1, now, PracticeOutcome.PARTIALLY_CORRECT, True),
        (sess_recent.id, cs_self.id, 1, now, PracticeOutcome.SELF_COMPLETED, False),
    ]
    for s_id, item_id, att_no, ts, outcome, is_obj in attempts_spec:
        att = PracticeAttempt(
            session_id=s_id,
            user_id=u1.id,
            practice_item_id=item_id,
            attempt_number=att_no,
            status=PracticeAttemptStatus.EVALUATED,
            submitted_at=ts,
            created_at=ts,
            updated_at=ts,
        )
        db.add(att)
        db.flush()
        db.add(
            PracticeEvaluation(
                attempt_id=att.id,
                outcome=outcome,
                is_objectively_evaluable=is_obj,
                counts_toward_practice_accuracy=is_obj,
                evaluator_version="v1",
                feedback_summary=outcome.value,
                evaluated_at=ts,
            )
        )
    db.commit()

    return {
        "u1": u1,
        "u2": u2,
        "disc_cs": disc_cs,
        "disc_ec": disc_ec,
        "subj_shared": subj_shared,
        "subj_cs": subj_cs,
        "topic_shared": topic_shared,
        "topic_cs": topic_cs,
        "topic_inactive": topic_inactive,
        "lo1": lo1,
        "since_recent": now - timedelta(days=1),
    }


def _assert_expected_analytics(db: Session, ctx: dict[str, object]) -> None:
    u1: User = ctx["u1"]  # type: ignore[assignment]
    u2: User = ctx["u2"]  # type: ignore[assignment]
    disc_cs: EngineeringDiscipline = ctx["disc_cs"]  # type: ignore[assignment]
    disc_ec: EngineeringDiscipline = ctx["disc_ec"]  # type: ignore[assignment]
    topic_shared: Topic = ctx["topic_shared"]  # type: ignore[assignment]
    topic_cs: Topic = ctx["topic_cs"]  # type: ignore[assignment]
    topic_inactive: Topic = ctx["topic_inactive"]  # type: ignore[assignment]
    lo1: LearningObjective = ctx["lo1"]  # type: ignore[assignment]
    since_recent: datetime = ctx["since_recent"]  # type: ignore[assignment]

    repo = PracticeAnalyticsRepository(db)

    # 1. Global overview for u1 (deduplicated by identifier: shared_v1 + shared_v2 = 1 item!)
    ov = repo.get_overview_metrics(u1.id)
    assert ov.sessions.active_count == 0
    assert ov.sessions.completed_count == 1
    assert ov.sessions.abandoned_count == 1
    assert ov.catalog.available_practice_items_count == 3  # shared_v2, cs_num, cs_self
    assert ov.catalog.available_study_materials_count == 1
    assert ov.catalog.available_external_resources_count == 1

    # Distinct items: shared-mcq, legacy-mcq, cs-num, cs-self => 4
    assert ov.practice.attempted_items_count == 4
    assert ov.practice.objective_items_attempted == 3
    # Latest correct: shared-mcq (CORRECT) + legacy-mcq (CORRECT) => 2; cs-num is PARTIALLY_CORRECT => 1
    assert ov.practice.objective_items_latest_correct == 2
    assert ov.practice.objective_items_latest_partial == 1
    assert ov.practice.objective_items_latest_incorrect == 0
    # Attempt totals: 5 objective attempts (2 CORRECT, 2 PARTIALLY_CORRECT, 1 INCORRECT)
    assert ov.practice.objective_attempts_total == 5
    assert ov.practice.correct_attempts == 2
    assert ov.practice.partially_correct_attempts == 2
    assert ov.practice.incorrect_attempts == 1
    assert ov.practice.self_assessed_items_completed == 1
    assert ov.practice.self_assessed_attempts_count == 1

    # 2. Date-filtered overview (excludes old_time attempts & sess_old)
    ov_recent = repo.get_overview_metrics(u1.id, since=since_recent)
    assert ov_recent.sessions.completed_count == 1
    assert ov_recent.sessions.abandoned_count == 0
    assert ov_recent.practice.attempted_items_count == 3
    assert ov_recent.practice.objective_attempts_total == 3
    assert ov_recent.catalog.available_practice_items_count == 3

    # 3. Topic rollups (inactive topic with historical attempts remains visible!)
    topics, total_topics = repo.get_topic_rollups(u1.id, limit=10, offset=0)
    assert total_topics == 3
    by_tid = {t.topic_id: t for t in topics}
    assert by_tid[topic_shared.id].available_practice_items_count == 1
    assert by_tid[topic_shared.id].metrics.attempted_items_count == 1
    assert by_tid[topic_shared.id].metrics.objective_attempts_total == 3
    assert by_tid[topic_inactive.id].topic_is_active is False
    assert by_tid[topic_inactive.id].available_practice_items_count == 0
    assert by_tid[topic_inactive.id].metrics.attempted_items_count == 1

    # 4. Learning objective breakdown for topic_cs (lo1 + unassigned cs_self)
    lo_bd = repo.get_topic_objective_rollups(u1.id, topic_cs.id)
    assert len(lo_bd.objectives) == 1
    assert lo_bd.objectives[0].learning_objective_id == lo1.id
    assert lo_bd.objectives[0].metrics.objective_items_latest_partial == 1
    assert lo_bd.unassigned_objective.metrics.self_assessed_items_completed == 1

    # 5. M:N Discipline rollups: disc_ec sees shared subject; disc_cs sees shared + cs
    discs, disc_total = repo.get_discipline_rollups(u1.id)
    assert disc_total == 2
    by_did = {d.discipline_id: d for d in discs}
    assert by_did[disc_ec.id].available_practice_items_count == 1
    assert by_did[disc_ec.id].metrics.attempted_items_count == 1
    assert by_did[disc_cs.id].available_practice_items_count == 3
    assert by_did[disc_cs.id].metrics.attempted_items_count == 4

    # 6. Candidate isolation: u2 sees zero activity and zero sessions
    ov_u2 = repo.get_overview_metrics(u2.id)
    assert ov_u2.sessions.completed_count == 0
    assert ov_u2.sessions.abandoned_count == 0
    assert ov_u2.practice.attempted_items_count == 0
    assert ov_u2.practice.last_practiced_at is None
    assert ov_u2.catalog.available_practice_items_count == 3


def test_practice_analytics_repository_sqlite_and_query_count(tmp_path: Path) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        ctx = _seed_analytics_dataset(db)
        u1: User = ctx["u1"]  # type: ignore[assignment]
        _assert_expected_analytics(db, ctx)

        # Bounded query-count check (no N+1 across topics)
        executed_queries: list[str] = []

        def _count_query(_conn, _cursor, statement, _params, _ctx, _execmany) -> None:
            executed_queries.append(statement)

        event.listen(engine, "before_cursor_execute", _count_query)
        try:
            PracticeAnalyticsRepository(db).get_topic_rollups(u1.id, limit=20, offset=0)
        finally:
            event.remove(engine, "before_cursor_execute", _count_query)

        assert len(executed_queries) <= 2

        # Targeted single-topic rollup lookup
        topic_shared: Topic = ctx["topic_shared"]  # type: ignore[assignment]
        since_recent: datetime = ctx["since_recent"]  # type: ignore[assignment]
        repo = PracticeAnalyticsRepository(db)

        single_queries: list[str] = []

        def _count_single(_conn, _cursor, statement, _params, _ctx, _execmany) -> None:
            single_queries.append(statement)

        event.listen(engine, "before_cursor_execute", _count_single)
        try:
            single_row = repo.get_topic_rollup_by_id(u1.id, topic_shared.id)
        finally:
            event.remove(engine, "before_cursor_execute", _count_single)

        assert len(single_queries) == 1
        assert "LIMIT" not in single_queries[0].upper()
        assert single_row is not None
        assert single_row.topic_id == topic_shared.id
        assert single_row.available_practice_items_count == 1
        assert single_row.metrics.attempted_items_count == 1
        assert single_row.metrics.objective_attempts_total == 3

        single_recent = repo.get_topic_rollup_by_id(
            u1.id, topic_shared.id, since=since_recent
        )
        assert single_recent is not None
        assert single_recent.metrics.objective_attempts_total == 2
        assert repo.get_topic_rollup_by_id(u1.id, uuid.uuid4()) is None
    finally:
        db.close()
        engine.dispose()


def test_practice_analytics_repository_live_postgres_parity(
    postgres_url: str,
) -> None:
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_prac_an_")
    try:
        session_factory = harness.setup(use_alembic=True)
        with session_factory() as db:
            ctx = _seed_analytics_dataset(db)
            _assert_expected_analytics(db, ctx)
    finally:
        harness.teardown()
