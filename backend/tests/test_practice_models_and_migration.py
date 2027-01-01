import hashlib
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import Base
from app.models.learning_content import ContentStatus, LearningDifficulty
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
    EngineeringDiscipline,
    LearningObjective,
    Subject,
    Topic,
)
from app.models.user import User
from tests.postgres_harness import PostgresSchemaHarness


def _sha256(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _sqlite_fk_session(tmp_path: Path) -> tuple[Session, object]:
    db_file = tmp_path / "fk_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}")

    @event.listens_for(engine, "connect")
    def _set_fk_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return session_local(), engine


def _seed_taxonomy_and_users(
    db: Session,
) -> tuple[User, User, EngineeringDiscipline, Subject, Topic, LearningObjective]:
    uid = uuid.uuid4().hex[:8]
    user1 = User(
        email=f"p_user1_{uid}@nextround.in",
        name="Practice User 1",
        hashed_password="pwd",
        username=f"p_user1_{uid}",
    )
    user2 = User(
        email=f"p_user2_{uid}@nextround.in",
        name="Practice User 2",
        hashed_password="pwd",
        username=f"p_user2_{uid}",
    )
    disc = EngineeringDiscipline(
        identifier=f"cs-{uid}",
        name="Computer Science",
        description="CS discipline",
    )
    subj = Subject(
        identifier=f"dsa-{uid}",
        name="Data Structures",
        description="DSA subject",
    )
    db.add_all([user1, user2, disc, subj])
    db.flush()

    topic = Topic(
        subject_id=subj.id,
        identifier=f"graphs-{uid}",
        name="Graphs",
        description="Graph algorithms",
        order_index=0,
    )
    db.add(topic)
    db.flush()

    lo = LearningObjective(
        topic_id=topic.id,
        identifier=f"bfs-dfs-{uid}",
        title="BFS and DFS",
        description="Traverse graphs using BFS and DFS",
    )
    db.add(lo)
    db.flush()

    return user1, user2, disc, subj, topic, lo


def _create_item(
    db: Session,
    *,
    topic_id: uuid.UUID,
    learning_objective_id: uuid.UUID | None = None,
    created_by: uuid.UUID | None = None,
    identifier: str | None = None,
    version: int = 1,
    question_type: PracticeQuestionType = PracticeQuestionType.MCQ,
    status: ContentStatus = ContentStatus.PUBLISHED,
) -> PracticeItem:
    ident = identifier or f"item-{uuid.uuid4().hex[:8]}"
    item = PracticeItem(
        identifier=ident,
        version=version,
        status=status,
        topic_id=topic_id,
        learning_objective_id=learning_objective_id,
        question_type=question_type,
        title="Sample Practice Item",
        prompt_markdown="What is the time complexity of BFS?",
        hint_markdown="Consider vertices and edges.",
        difficulty=LearningDifficulty.INTERMEDIATE,
        estimated_minutes=5,
        candidate_payload={
            "choices": [{"id": "a", "text": "O(V + E)"}],
            "multi_select": False,
        },
        evaluator_config={"correct_option_ids": ["a"]},
        explanation_markdown="BFS visits each vertex and edge once.",
        content_hash=_sha256(f"{ident}-{version}"),
        created_by=created_by,
    )
    db.add(item)
    db.flush()
    return item


# ==============================================================================
# 1. Schema Isolation & Boundary Invariants
# ==============================================================================


def test_practice_models_isolated_from_targets_assessments_and_evidence() -> None:
    """Confirm no CandidateTarget, formal assessment, or evidence FKs exist on practice tables."""
    forbidden_targets = {
        "candidate_targets",
        "assessment_definitions",
        "assessment_tasks",
        "assessment_attempts",
        "task_submissions",
        "evaluation_runs",
        "task_evaluations",
        "criterion_evaluations",
        "evidence_items",
        "verification_results",
        "candidate_skills",
    }
    models = [
        PracticeItem,
        PracticeSession,
        PracticeSessionItem,
        PracticeAttempt,
        PracticeEvaluation,
    ]
    for model in models:
        referenced_tables = {
            fk.column.table.name for fk in model.__table__.foreign_keys
        }
        assert referenced_tables.isdisjoint(forbidden_targets), (
            f"{model.__name__} unexpectedly references {referenced_tables & forbidden_targets}"
        )

    session_cols = {col.name for col in PracticeSession.__table__.columns}
    assert "candidate_target_id" not in session_cols


def test_practice_enums_and_happy_path_relationships(db: Session) -> None:
    user1, _, disc, subj, topic, lo = _seed_taxonomy_and_users(db)

    item_mcq = _create_item(
        db,
        topic_id=topic.id,
        learning_objective_id=lo.id,
        created_by=user1.id,
        question_type=PracticeQuestionType.MCQ,
    )
    item_num = _create_item(
        db,
        topic_id=topic.id,
        question_type=PracticeQuestionType.NUMERICAL,
    )
    item_self = _create_item(
        db,
        topic_id=topic.id,
        question_type=PracticeQuestionType.SELF_ASSESSED,
    )

    session = PracticeSession(
        user_id=user1.id,
        discipline_id=disc.id,
        subject_id=subj.id,
        topic_id=topic.id,
        learning_objective_id=lo.id,
        status=PracticeSessionStatus.ACTIVE,
        title="Graph Traversal Practice",
    )
    db.add(session)
    db.flush()

    si1 = PracticeSessionItem(
        session_id=session.id, practice_item_id=item_mcq.id, order_index=0
    )
    si2 = PracticeSessionItem(
        session_id=session.id, practice_item_id=item_num.id, order_index=1
    )
    si3 = PracticeSessionItem(
        session_id=session.id, practice_item_id=item_self.id, order_index=2
    )
    db.add_all([si1, si2, si3])
    db.flush()

    att1 = PracticeAttempt(
        session_id=session.id,
        user_id=user1.id,
        practice_item_id=item_mcq.id,
        attempt_number=1,
        status=PracticeAttemptStatus.EVALUATED,
        response_payload={"selected_option_ids": ["a"]},
        idempotency_key="req-1",
    )
    att2 = PracticeAttempt(
        session_id=session.id,
        user_id=user1.id,
        practice_item_id=item_self.id,
        attempt_number=1,
        status=PracticeAttemptStatus.EVALUATED,
        response_payload={"completed": True},
        idempotency_key=None,
    )
    db.add_all([att1, att2])
    db.flush()

    eval1 = PracticeEvaluation(
        attempt_id=att1.id,
        outcome=PracticeOutcome.CORRECT,
        is_objectively_evaluable=True,
        counts_toward_practice_accuracy=True,
        evaluator_version="practice-mcq-v1",
        feedback_summary="Selected the correct option.",
        feedback_details={"is_correct": True},
    )
    eval2 = PracticeEvaluation(
        attempt_id=att2.id,
        outcome=PracticeOutcome.SELF_COMPLETED,
        is_objectively_evaluable=False,
        counts_toward_practice_accuracy=False,
        evaluator_version="practice-self-assessed-v1",
        feedback_summary="Self-assessed completion recorded.",
        feedback_details={"completed": True},
    )
    db.add_all([eval1, eval2])
    db.flush()

    db.refresh(session)
    assert len(session.session_items) == 3
    assert [si.practice_item_id for si in session.session_items] == [
        item_mcq.id,
        item_num.id,
        item_self.id,
    ]
    assert len(session.attempts) == 2
    assert att1.evaluation is not None
    assert att1.evaluation.outcome == PracticeOutcome.CORRECT
    assert att2.evaluation is not None
    assert att2.evaluation.outcome == PracticeOutcome.SELF_COMPLETED


# ==============================================================================
# 2. Check, Unique, and Composite FK Constraints
# ==============================================================================


def test_practice_item_uniqueness_and_checks(tmp_path: Path) -> None:
    db, engine = _sqlite_fk_session(tmp_path)
    try:
        _, _, _, _, topic, _ = _seed_taxonomy_and_users(db)

        _create_item(db, topic_id=topic.id, identifier="bfs-q1", version=1)
        # Same identifier, different version succeeds
        _create_item(db, topic_id=topic.id, identifier="bfs-q1", version=2)
        db.commit()

        # Duplicate (identifier, version) fails
        with pytest.raises(IntegrityError):
            _create_item(db, topic_id=topic.id, identifier="bfs-q1", version=1)
            db.commit()
        db.rollback()

        # Invalid version < 1 fails
        with pytest.raises(IntegrityError):
            _create_item(db, topic_id=topic.id, identifier="bfs-q2", version=0)
            db.commit()
        db.rollback()

        # Invalid content_hash length fails
        with pytest.raises(IntegrityError):
            bad_item = PracticeItem(
                identifier="bad-hash",
                version=1,
                topic_id=topic.id,
                question_type=PracticeQuestionType.MCQ,
                title="Bad Hash",
                prompt_markdown="Prompt",
                difficulty=LearningDifficulty.BEGINNER,
                content_hash="short",
            )
            db.add(bad_item)
            db.commit()
        db.rollback()

        # Uppercase identifier fails
        with pytest.raises(IntegrityError):
            bad_ident = PracticeItem(
                identifier="UpperCase",
                version=1,
                topic_id=topic.id,
                question_type=PracticeQuestionType.MCQ,
                title="Upper",
                prompt_markdown="Prompt",
                difficulty=LearningDifficulty.BEGINNER,
                content_hash=_sha256("upper"),
            )
            db.add(bad_ident)
            db.commit()
        db.rollback()

        # Non-positive estimated_minutes fails
        with pytest.raises(IntegrityError):
            bad_mins = PracticeItem(
                identifier="bad-mins",
                version=1,
                topic_id=topic.id,
                question_type=PracticeQuestionType.MCQ,
                title="Bad Mins",
                prompt_markdown="Prompt",
                difficulty=LearningDifficulty.BEGINNER,
                estimated_minutes=0,
                content_hash=_sha256("mins"),
            )
            db.add(bad_mins)
            db.commit()
        db.rollback()
    finally:
        db.close()
        engine.dispose()


def test_practice_session_item_pinning_and_attempt_integrity(tmp_path: Path) -> None:
    db, engine = _sqlite_fk_session(tmp_path)
    try:
        user1, user2, _, _, topic, _ = _seed_taxonomy_and_users(db)

        pinned_item = _create_item(db, topic_id=topic.id, identifier="pinned-item")
        unpinned_item = _create_item(db, topic_id=topic.id, identifier="unpinned-item")

        session = PracticeSession(user_id=user1.id, topic_id=topic.id)
        db.add(session)
        db.flush()

        db.add(
            PracticeSessionItem(
                session_id=session.id, practice_item_id=pinned_item.id, order_index=0
            )
        )
        db.commit()

        # Duplicate (session_id, practice_item_id) fails
        with pytest.raises(IntegrityError):
            db.add(
                PracticeSessionItem(
                    session_id=session.id,
                    practice_item_id=pinned_item.id,
                    order_index=1,
                )
            )
            db.commit()
        db.rollback()

        # Duplicate (session_id, order_index) fails
        with pytest.raises(IntegrityError):
            db.add(
                PracticeSessionItem(
                    session_id=session.id,
                    practice_item_id=unpinned_item.id,
                    order_index=0,
                )
            )
            db.commit()
        db.rollback()

        # Negative order_index fails
        with pytest.raises(IntegrityError):
            db.add(
                PracticeSessionItem(
                    session_id=session.id,
                    practice_item_id=unpinned_item.id,
                    order_index=-1,
                )
            )
            db.commit()
        db.rollback()

        # Attempt with mismatched user_id fails composite FK (session_id, user_id)
        with pytest.raises(IntegrityError):
            db.add(
                PracticeAttempt(
                    session_id=session.id,
                    user_id=user2.id,
                    practice_item_id=pinned_item.id,
                    attempt_number=1,
                )
            )
            db.commit()
        db.rollback()

        # Attempt referencing an item NOT pinned to the session fails composite FK
        with pytest.raises(IntegrityError):
            db.add(
                PracticeAttempt(
                    session_id=session.id,
                    user_id=user1.id,
                    practice_item_id=unpinned_item.id,
                    attempt_number=1,
                )
            )
            db.commit()
        db.rollback()

        # Valid attempt #1 with NULL idempotency_key
        att1 = PracticeAttempt(
            session_id=session.id,
            user_id=user1.id,
            practice_item_id=pinned_item.id,
            attempt_number=1,
            idempotency_key=None,
        )
        # Valid attempt #2 with NULL idempotency_key (partial unique allows multiple NULLs)
        att2 = PracticeAttempt(
            session_id=session.id,
            user_id=user1.id,
            practice_item_id=pinned_item.id,
            attempt_number=2,
            idempotency_key=None,
        )
        # Valid attempt #3 with non-null idempotency_key
        att3 = PracticeAttempt(
            session_id=session.id,
            user_id=user1.id,
            practice_item_id=pinned_item.id,
            attempt_number=3,
            idempotency_key="idem-1",
        )
        db.add_all([att1, att2, att3])
        db.commit()

        # Duplicate non-null idempotency_key fails partial unique index
        with pytest.raises(IntegrityError):
            db.add(
                PracticeAttempt(
                    session_id=session.id,
                    user_id=user1.id,
                    practice_item_id=pinned_item.id,
                    attempt_number=4,
                    idempotency_key="idem-1",
                )
            )
            db.commit()
        db.rollback()

        # Duplicate attempt_number fails
        with pytest.raises(IntegrityError):
            db.add(
                PracticeAttempt(
                    session_id=session.id,
                    user_id=user1.id,
                    practice_item_id=pinned_item.id,
                    attempt_number=1,
                )
            )
            db.commit()
        db.rollback()
    finally:
        db.close()
        engine.dispose()


def test_practice_evaluation_one_to_one_and_flag_consistency(tmp_path: Path) -> None:
    db, engine = _sqlite_fk_session(tmp_path)
    try:
        user1, _, _, _, topic, _ = _seed_taxonomy_and_users(db)
        item = _create_item(db, topic_id=topic.id)

        session = PracticeSession(user_id=user1.id, topic_id=topic.id)
        db.add(session)
        db.flush()
        db.add(
            PracticeSessionItem(
                session_id=session.id, practice_item_id=item.id, order_index=0
            )
        )
        db.flush()

        att = PracticeAttempt(
            session_id=session.id,
            user_id=user1.id,
            practice_item_id=item.id,
            attempt_number=1,
        )
        db.add(att)
        db.commit()

        # Inconsistent flags (is_objectively_evaluable != counts_toward_practice_accuracy) fail
        with pytest.raises(IntegrityError):
            db.add(
                PracticeEvaluation(
                    attempt_id=att.id,
                    outcome=PracticeOutcome.CORRECT,
                    is_objectively_evaluable=True,
                    counts_toward_practice_accuracy=False,
                    evaluator_version="v1",
                    feedback_summary="Mismatch",
                )
            )
            db.commit()
        db.rollback()

        # SELF_COMPLETED with is_objectively_evaluable=True fails
        with pytest.raises(IntegrityError):
            db.add(
                PracticeEvaluation(
                    attempt_id=att.id,
                    outcome=PracticeOutcome.SELF_COMPLETED,
                    is_objectively_evaluable=True,
                    counts_toward_practice_accuracy=True,
                    evaluator_version="v1",
                    feedback_summary="Invalid self-completed flags",
                )
            )
            db.commit()
        db.rollback()

        # Valid evaluation
        ev1 = PracticeEvaluation(
            attempt_id=att.id,
            outcome=PracticeOutcome.INCORRECT,
            is_objectively_evaluable=True,
            counts_toward_practice_accuracy=True,
            evaluator_version="v1",
            feedback_summary="Incorrect choice.",
        )
        db.add(ev1)
        db.commit()

        # Second evaluation for same attempt fails unique constraint
        with pytest.raises(IntegrityError):
            db.add(
                PracticeEvaluation(
                    attempt_id=att.id,
                    outcome=PracticeOutcome.CORRECT,
                    is_objectively_evaluable=True,
                    counts_toward_practice_accuracy=True,
                    evaluator_version="v1",
                    feedback_summary="Duplicate",
                )
            )
            db.commit()
        db.rollback()
    finally:
        db.close()
        engine.dispose()


def test_practice_cascade_and_restrict_behavior(tmp_path: Path) -> None:
    db, engine = _sqlite_fk_session(tmp_path)
    try:
        user1, _, _, _, topic, lo = _seed_taxonomy_and_users(db)
        item = _create_item(db, topic_id=topic.id, learning_objective_id=lo.id)

        session = PracticeSession(user_id=user1.id, topic_id=topic.id)
        db.add(session)
        db.flush()
        db.add(
            PracticeSessionItem(
                session_id=session.id, practice_item_id=item.id, order_index=0
            )
        )
        db.flush()

        att = PracticeAttempt(
            session_id=session.id,
            user_id=user1.id,
            practice_item_id=item.id,
            attempt_number=1,
        )
        db.add(att)
        db.flush()

        ev = PracticeEvaluation(
            attempt_id=att.id,
            outcome=PracticeOutcome.CORRECT,
            is_objectively_evaluable=True,
            counts_toward_practice_accuracy=True,
            evaluator_version="v1",
            feedback_summary="Correct.",
        )
        db.add(ev)
        db.commit()

        # Deleting referenced Topic or PracticeItem is RESTRICTed
        with pytest.raises(IntegrityError):
            db.delete(item)
            db.commit()
        db.rollback()

        with pytest.raises(IntegrityError):
            db.delete(lo)
            db.commit()
        db.rollback()

        # Deleting session cascades to session_items, attempts, and evaluations
        session_id = session.id
        att_id = att.id
        ev_id = ev.id
        db.delete(session)
        db.commit()

        assert db.get(PracticeSession, session_id) is None
        assert db.get(PracticeAttempt, att_id) is None
        assert db.get(PracticeEvaluation, ev_id) is None
        assert db.get(PracticeItem, item.id) is not None
    finally:
        db.close()
        engine.dispose()


# ==============================================================================
# 3. Migration 018 Tests (SQLite + Live PostgreSQL)
# ==============================================================================


def test_migration_018_sqlite_upgrade_downgrade_reupgrade(tmp_path: Path) -> None:
    backend_dir = Path(__file__).resolve().parent.parent
    alembic_cfg = Config(str(backend_dir / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "migrations"))

    test_db = tmp_path / "migration_018_test.db"
    sqlite_url = f"sqlite:///{test_db.as_posix()}"

    engine = create_engine(sqlite_url)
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

    expected_tables = {
        "practice_items",
        "practice_sessions",
        "practice_session_items",
        "practice_attempts",
        "practice_evaluations",
    }

    with patch("app.config.settings.Settings.sqlalchemy_database_url", sqlite_url):
        command.upgrade(alembic_cfg, "head")
        tables_after_up = set(inspect(engine).get_table_names())
        assert expected_tables.issubset(tables_after_up)

        command.downgrade(alembic_cfg, "017_create_learning_content_tables")
        tables_after_down = set(inspect(engine).get_table_names())
        assert expected_tables.isdisjoint(tables_after_down)
        assert "study_materials" in tables_after_down

        command.upgrade(alembic_cfg, "head")
        tables_after_reup = set(inspect(engine).get_table_names())
        assert expected_tables.issubset(tables_after_reup)

    engine.dispose()


def test_migration_018_and_constraints_live_postgres(postgres_url: str) -> None:
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_practice_")
    try:
        session_factory = harness.setup(use_alembic=True)
        assert harness.test_engine is not None

        expected_tables = {
            "practice_items",
            "practice_sessions",
            "practice_session_items",
            "practice_attempts",
            "practice_evaluations",
        }
        insp = inspect(harness.test_engine)
        assert expected_tables.issubset(
            set(insp.get_table_names(schema=harness.schema_name))
        )

        # Verify downgrade 018 -> 017 and re-upgrade to head on live PostgreSQL
        backend_dir = Path(__file__).resolve().parent.parent
        alembic_cfg = Config(str(backend_dir / "alembic.ini"))
        alembic_cfg.set_main_option("script_location", str(backend_dir / "migrations"))
        with harness.test_engine.connect() as conn:
            alembic_cfg.attributes["connection"] = conn
            alembic_cfg.attributes["target_schema"] = harness.schema_name
            command.downgrade(alembic_cfg, "017_create_learning_content_tables")
            conn.commit()
            assert expected_tables.isdisjoint(
                set(inspect(conn).get_table_names(schema=harness.schema_name))
            )
            command.upgrade(alembic_cfg, "head")
            conn.commit()
            assert expected_tables.issubset(
                set(inspect(conn).get_table_names(schema=harness.schema_name))
            )

        # Verify composite FK and partial unique index on live PostgreSQL
        with session_factory() as db:
            user1, user2, _, _, topic, _ = _seed_taxonomy_and_users(db)
            pinned = _create_item(db, topic_id=topic.id, identifier="pg-pinned")
            unpinned = _create_item(db, topic_id=topic.id, identifier="pg-unpinned")
            sess = PracticeSession(user_id=user1.id, topic_id=topic.id)
            db.add(sess)
            db.flush()
            db.add(
                PracticeSessionItem(
                    session_id=sess.id, practice_item_id=pinned.id, order_index=0
                )
            )
            db.commit()

            # Cross-user attempt rejected
            with pytest.raises(IntegrityError):
                db.add(
                    PracticeAttempt(
                        session_id=sess.id,
                        user_id=user2.id,
                        practice_item_id=pinned.id,
                        attempt_number=1,
                    )
                )
                db.commit()
            db.rollback()

            # Unpinned item attempt rejected
            with pytest.raises(IntegrityError):
                db.add(
                    PracticeAttempt(
                        session_id=sess.id,
                        user_id=user1.id,
                        practice_item_id=unpinned.id,
                        attempt_number=1,
                    )
                )
                db.commit()
            db.rollback()

            # Partial unique index allows two NULL idempotency keys, rejects duplicate non-null
            db.add_all(
                [
                    PracticeAttempt(
                        session_id=sess.id,
                        user_id=user1.id,
                        practice_item_id=pinned.id,
                        attempt_number=1,
                        idempotency_key=None,
                    ),
                    PracticeAttempt(
                        session_id=sess.id,
                        user_id=user1.id,
                        practice_item_id=pinned.id,
                        attempt_number=2,
                        idempotency_key=None,
                    ),
                    PracticeAttempt(
                        session_id=sess.id,
                        user_id=user1.id,
                        practice_item_id=pinned.id,
                        attempt_number=3,
                        idempotency_key="pg-idem-1",
                    ),
                ]
            )
            db.commit()

            with pytest.raises(IntegrityError):
                db.add(
                    PracticeAttempt(
                        session_id=sess.id,
                        user_id=user1.id,
                        practice_item_id=pinned.id,
                        attempt_number=4,
                        idempotency_key="pg-idem-1",
                    )
                )
                db.commit()
            db.rollback()
    finally:
        harness.teardown()
