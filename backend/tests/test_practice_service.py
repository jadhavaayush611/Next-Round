import hashlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import Base
from app.models.assessment_attempt import AssessmentAttempt
from app.models.candidate_skill import CandidateSkill
from app.models.evaluation import CriterionEvaluation, EvaluationRun, TaskEvaluation
from app.models.evidence_item import EvidenceItem
from app.models.learning_content import ContentStatus, LearningDifficulty
from app.models.practice import (
    PracticeAttempt,
    PracticeAttemptStatus,
    PracticeItem,
    PracticeOutcome,
    PracticeQuestionType,
    PracticeSession,
    PracticeSessionStatus,
)
from app.models.task_submission import TaskSubmission
from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    LearningObjective,
    Subject,
    Topic,
)
from app.models.user import User
from app.models.verification_result import VerificationResult
from app.services.practice_service import (
    PracticeEmptySelectionError,
    PracticeIdempotencyConflictError,
    PracticeItemNotFoundError,
    PracticeItemNotPinnedError,
    PracticePayloadTooLargeError,
    PracticeService,
    PracticeSessionNotFoundError,
    PracticeSessionStateError,
    PracticeSubmissionValidationError,
    PracticeTaxonomyError,
)
from tests.postgres_harness import PostgresSchemaHarness


def _sha256(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _sqlite_session(tmp_path: Path) -> tuple[Session, object]:
    db_file = tmp_path / "practice_service_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}")

    @event.listens_for(engine, "connect")
    def _set_fk_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return session_local(), engine


def _seed_context(db: Session) -> dict[str, object]:
    uid = uuid.uuid4().hex[:8]
    user1 = User(
        email=f"ps_u1_{uid}@nextround.in",
        name="Practice Candidate 1",
        hashed_password="pwd",
        username=f"ps_u1_{uid}",
    )
    user2 = User(
        email=f"ps_u2_{uid}@nextround.in",
        name="Practice Candidate 2",
        hashed_password="pwd",
        username=f"ps_u2_{uid}",
    )
    disc = EngineeringDiscipline(
        identifier=f"cs-{uid}",
        name="Computer Science",
        description="CS",
    )
    other_disc = EngineeringDiscipline(
        identifier=f"me-{uid}",
        name="Mechanical",
        description="ME",
    )
    subj = Subject(
        identifier=f"algo-{uid}",
        name="Algorithms",
        description="Algorithms",
    )
    db.add_all([user1, user2, disc, other_disc, subj])
    db.flush()

    db.add(DisciplineSubject(discipline_id=disc.id, subject_id=subj.id, order_index=0))
    topic = Topic(
        subject_id=subj.id,
        identifier=f"dp-{uid}",
        name="Dynamic Programming",
        description="DP",
        order_index=0,
    )
    db.add(topic)
    db.flush()

    lo = LearningObjective(
        topic_id=topic.id,
        identifier=f"knapsack-{uid}",
        title="0/1 Knapsack",
        description="Solve 0/1 Knapsack",
    )
    db.add(lo)
    db.flush()

    mcq = PracticeItem(
        identifier=f"mcq-dp-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic.id,
        learning_objective_id=lo.id,
        question_type=PracticeQuestionType.MCQ,
        title="DP State",
        prompt_markdown="Choose the valid DP states.",
        difficulty=LearningDifficulty.INTERMEDIATE,
        estimated_minutes=3,
        candidate_payload={
            "choices": [
                {"id": "a", "text": "Optimum"},
                {"id": "b", "text": "Subproblem"},
                {"id": "c", "text": "Wrong"},
            ],
            "multi_select": True,
        },
        evaluator_config={
            "correct_option_ids": ["a", "b"],
            "reveal_explanation_on_submit": True,
        },
        explanation_markdown="Both optimal substructure and subproblem overlap apply.",
        content_hash=_sha256(f"mcq-{uid}"),
    )
    num = PracticeItem(
        identifier=f"num-dp-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic.id,
        question_type=PracticeQuestionType.NUMERICAL,
        title="DP Latency",
        prompt_markdown="Compute latency in ms.",
        difficulty=LearningDifficulty.BEGINNER,
        candidate_payload={"unit": "ms", "expected_precision": 2},
        evaluator_config={
            "expected_value": "12.50",
            "tolerance_abs": "0.05",
            "unit": "ms",
            "reveal_explanation_on_submit": False,
        },
        explanation_markdown="Hidden explanation",
        content_hash=_sha256(f"num-{uid}"),
    )
    self_item = PracticeItem(
        identifier=f"self-dp-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic.id,
        question_type=PracticeQuestionType.SELF_ASSESSED,
        title="DP Trace",
        prompt_markdown="Trace the DP table by hand.",
        difficulty=LearningDifficulty.ADVANCED,
        candidate_payload={"instructions": "Write recurrence and trace."},
        evaluator_config={
            "reference_solution_markdown": "dp[i][w] = max(dp[i-1][w], val + dp[i-1][w-wt])",
            "reveal_reference_after_submit": True,
        },
        content_hash=_sha256(f"self-{uid}"),
    )
    draft_item = PracticeItem(
        identifier=f"draft-dp-{uid}",
        version=1,
        status=ContentStatus.DRAFT,
        topic_id=topic.id,
        question_type=PracticeQuestionType.MCQ,
        title="Draft MCQ",
        prompt_markdown="Draft prompt",
        difficulty=LearningDifficulty.BEGINNER,
        candidate_payload={"choices": [{"id": "a", "text": "A"}]},
        evaluator_config={"correct_option_ids": ["a"]},
        content_hash=_sha256(f"draft-{uid}"),
    )
    archived_item = PracticeItem(
        identifier=f"arch-dp-{uid}",
        version=1,
        status=ContentStatus.ARCHIVED,
        topic_id=topic.id,
        question_type=PracticeQuestionType.MCQ,
        title="Archived MCQ",
        prompt_markdown="Archived prompt",
        difficulty=LearningDifficulty.BEGINNER,
        candidate_payload={"choices": [{"id": "a", "text": "A"}]},
        evaluator_config={"correct_option_ids": ["a"]},
        content_hash=_sha256(f"arch-{uid}"),
    )
    db.add_all([mcq, num, self_item, draft_item, archived_item])
    db.commit()

    return {
        "user1": user1,
        "user2": user2,
        "disc": disc,
        "other_disc": other_disc,
        "subj": subj,
        "topic": topic,
        "lo": lo,
        "mcq": mcq,
        "num": num,
        "self_item": self_item,
        "draft_item": draft_item,
        "archived_item": archived_item,
    }


# ==============================================================================
# 1. Session Initialization Tests
# ==============================================================================


def test_initialize_session_explicit_order_and_filter_selection(tmp_path: Path) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        ctx = _seed_context(db)
        user1: User = ctx["user1"]  # type: ignore[assignment]
        disc: EngineeringDiscipline = ctx["disc"]  # type: ignore[assignment]
        subj: Subject = ctx["subj"]  # type: ignore[assignment]
        topic: Topic = ctx["topic"]  # type: ignore[assignment]
        mcq: PracticeItem = ctx["mcq"]  # type: ignore[assignment]
        num: PracticeItem = ctx["num"]  # type: ignore[assignment]
        self_item: PracticeItem = ctx["self_item"]  # type: ignore[assignment]

        svc = PracticeService(db)

        # Explicit selection preserves requested order
        sess = svc.initialize_session(
            user1.id,
            practice_item_ids=[self_item.id, mcq.id, num.id],
            discipline_id=disc.id,
            subject_id=subj.id,
            topic_id=topic.id,
            title="Custom Order Session",
        )
        assert sess.status == PracticeSessionStatus.ACTIVE
        assert [si.item.id for si in sess.items] == [self_item.id, mcq.id, num.id]
        assert [si.order_index for si in sess.items] == [0, 1, 2]
        assert not hasattr(sess.items[0].item, "evaluator_config")

        # Filter-based deterministic selection excludes DRAFT and ARCHIVED
        filtered = svc.initialize_session(user1.id, topic_id=topic.id, limit=10)
        assert len(filtered.items) == 3
        assert [si.item.identifier for si in filtered.items] == sorted(
            [mcq.identifier, num.identifier, self_item.identifier]
        )
    finally:
        db.close()
        engine.dispose()


def test_initialize_session_validation_and_atomic_rollback(tmp_path: Path) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        ctx = _seed_context(db)
        user1: User = ctx["user1"]  # type: ignore[assignment]
        other_disc: EngineeringDiscipline = ctx["other_disc"]  # type: ignore[assignment]
        subj: Subject = ctx["subj"]  # type: ignore[assignment]
        topic: Topic = ctx["topic"]  # type: ignore[assignment]
        mcq: PracticeItem = ctx["mcq"]  # type: ignore[assignment]
        draft: PracticeItem = ctx["draft_item"]  # type: ignore[assignment]
        archived: PracticeItem = ctx["archived_item"]  # type: ignore[assignment]

        svc = PracticeService(db)

        with pytest.raises(PracticeEmptySelectionError):
            svc.initialize_session(user1.id, practice_item_ids=[])

        with pytest.raises(PracticeSubmissionValidationError):
            svc.initialize_session(user1.id, practice_item_ids=[mcq.id, mcq.id])

        with pytest.raises(PracticeItemNotFoundError):
            svc.initialize_session(user1.id, practice_item_ids=[draft.id])

        with pytest.raises(PracticeItemNotFoundError):
            svc.initialize_session(user1.id, practice_item_ids=[archived.id])

        # Incompatible taxonomy context
        with pytest.raises(PracticeTaxonomyError):
            svc.initialize_session(
                user1.id, discipline_id=other_disc.id, subject_id=subj.id
            )

        with pytest.raises(PracticeTaxonomyError):
            svc.initialize_session(
                user1.id, discipline_id=other_disc.id, practice_item_ids=[mcq.id]
            )

        # Atomic rollback if pinning fails
        with (
            patch.object(
                svc.session_item_repo, "add_all", side_effect=RuntimeError("pin boom")
            ),
            pytest.raises(RuntimeError, match="pin boom"),
        ):
            svc.initialize_session(user1.id, topic_id=topic.id)

        count = db.execute(select(func.count(PracticeSession.id))).scalar_one()
        assert count == 0
    finally:
        db.close()
        engine.dispose()


# ==============================================================================
# 2. Submission, Evaluation & Lifecycle Tests
# ==============================================================================


def test_submit_mcq_numerical_self_assessed_and_lifecycle(tmp_path: Path) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        ctx = _seed_context(db)
        user1: User = ctx["user1"]  # type: ignore[assignment]
        user2: User = ctx["user2"]  # type: ignore[assignment]
        mcq: PracticeItem = ctx["mcq"]  # type: ignore[assignment]
        num: PracticeItem = ctx["num"]  # type: ignore[assignment]
        self_item: PracticeItem = ctx["self_item"]  # type: ignore[assignment]
        draft: PracticeItem = ctx["draft_item"]  # type: ignore[assignment]

        svc = PracticeService(db)
        sess = svc.initialize_session(
            user1.id, practice_item_ids=[mcq.id, num.id, self_item.id]
        )

        # MCQ: partial, incorrect, correct
        r_partial = svc.submit_attempt(
            user1.id, sess.id, mcq.id, {"selected_option_ids": ["a"]}
        )
        assert r_partial.attempt.attempt_number == 1
        assert r_partial.attempt.status == PracticeAttemptStatus.EVALUATED
        assert r_partial.attempt.evaluation.outcome == PracticeOutcome.PARTIALLY_CORRECT
        assert r_partial.attempt.evaluation.is_objectively_evaluable is True
        assert "correct_option_ids" not in str(
            r_partial.attempt.evaluation.feedback_details
        )
        assert (
            r_partial.attempt.evaluation.feedback_details["revealed_explanation"]
            == mcq.explanation_markdown
        )

        r_wrong = svc.submit_attempt(
            user1.id, sess.id, mcq.id, {"selected_option_ids": ["a", "c"]}
        )
        assert r_wrong.attempt.attempt_number == 2
        assert r_wrong.attempt.evaluation.outcome == PracticeOutcome.INCORRECT

        r_ok = svc.submit_attempt(
            user1.id, sess.id, mcq.id, {"selected_option_ids": ["a", "b"]}
        )
        assert r_ok.attempt.attempt_number == 3
        assert r_ok.attempt.evaluation.outcome == PracticeOutcome.CORRECT

        # Numerical: within tolerance, unit mismatch
        r_num = svc.submit_attempt(
            user1.id, sess.id, num.id, {"value": "12.54", "unit": "ms"}
        )
        assert r_num.attempt.evaluation.outcome == PracticeOutcome.CORRECT
        assert "revealed_explanation" not in r_num.attempt.evaluation.feedback_details

        with pytest.raises(PracticeSubmissionValidationError):
            svc.submit_attempt(
                user1.id, sess.id, num.id, {"value": "12.50", "unit": "s"}
            )

        # Self-assessed: never objectively evaluable, reveals reference per policy
        r_self = svc.submit_attempt(
            user1.id,
            sess.id,
            self_item.id,
            {"completed": True, "confidence_level": "HIGH", "reflection_notes": "Done"},
        )
        assert r_self.attempt.evaluation.outcome == PracticeOutcome.SELF_COMPLETED
        assert r_self.attempt.evaluation.is_objectively_evaluable is False
        assert r_self.attempt.evaluation.counts_toward_practice_accuracy is False
        assert "revealed_explanation" in r_self.attempt.evaluation.feedback_details

        # Oversized payload rejected
        with pytest.raises(PracticePayloadTooLargeError):
            svc.submit_attempt(
                user1.id,
                sess.id,
                self_item.id,
                {"completed": True, "reflection_notes": "x" * 20000},
            )

        # Cross-user isolation & unpinned item
        with pytest.raises(PracticeSessionNotFoundError):
            svc.get_session(user2.id, sess.id)
        with pytest.raises(PracticeSessionNotFoundError):
            svc.submit_attempt(
                user2.id, sess.id, mcq.id, {"selected_option_ids": ["a", "b"]}
            )
        with pytest.raises(PracticeItemNotPinnedError):
            svc.submit_attempt(
                user1.id, sess.id, draft.id, {"selected_option_ids": ["a"]}
            )

        # Complete session (idempotent), then reject abandon & new submissions
        completed = svc.complete_session(user1.id, sess.id)
        assert completed.status == PracticeSessionStatus.COMPLETED
        assert completed.completed_at is not None
        assert (
            svc.complete_session(user1.id, sess.id).status
            == PracticeSessionStatus.COMPLETED
        )

        with pytest.raises(PracticeSessionStateError):
            svc.abandon_session(user1.id, sess.id)
        with pytest.raises(PracticeSessionStateError):
            svc.submit_attempt(
                user1.id, sess.id, mcq.id, {"selected_option_ids": ["a", "b"]}
            )

        # Atomic rollback if evaluation persistence fails
        sess2 = svc.initialize_session(user1.id, practice_item_ids=[mcq.id])
        with (
            patch.object(
                svc.evaluation_repo,
                "add_evaluation",
                side_effect=RuntimeError("eval boom"),
            ),
            pytest.raises(RuntimeError, match="eval boom"),
        ):
            svc.submit_attempt(
                user1.id, sess2.id, mcq.id, {"selected_option_ids": ["a", "b"]}
            )
        attempts_in_s2 = db.execute(
            select(func.count(PracticeAttempt.id)).where(
                PracticeAttempt.session_id == sess2.id
            )
        ).scalar_one()
        assert attempts_in_s2 == 0

        # Explicit UUID selection rejects superseded PUBLISHED v1 once v2 is PUBLISHED
        v2 = PracticeItem(
            identifier=mcq.identifier,
            version=2,
            status=ContentStatus.PUBLISHED,
            topic_id=mcq.topic_id,
            learning_objective_id=mcq.learning_objective_id,
            question_type=mcq.question_type,
            title="DP State v2",
            prompt_markdown=mcq.prompt_markdown,
            difficulty=mcq.difficulty,
            candidate_payload=mcq.candidate_payload,
            evaluator_config=mcq.evaluator_config,
            content_hash=_sha256(f"mcq-v2-{mcq.identifier}"),
        )
        db.add(v2)
        db.commit()

        with pytest.raises(PracticeItemNotFoundError):
            svc.initialize_session(user1.id, practice_item_ids=[mcq.id])

        # Batched list_sessions returns both sessions with items and attempts
        listed, total_listed = svc.list_sessions(user1.id, limit=10, offset=0)
        assert total_listed == 2
        assert len(listed) == 2
        assert any(len(s.attempts) == 5 for s in listed)

        # Isolation invariant: zero formal assessment or evidence records created
        for model in (
            AssessmentAttempt,
            TaskSubmission,
            EvaluationRun,
            TaskEvaluation,
            CriterionEvaluation,
            EvidenceItem,
            VerificationResult,
            CandidateSkill,
        ):
            assert db.execute(select(func.count(model.id))).scalar_one() == 0
    finally:
        db.close()
        engine.dispose()


def test_idempotency_contracts_sqlite(tmp_path: Path) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        ctx = _seed_context(db)
        user1: User = ctx["user1"]  # type: ignore[assignment]
        mcq: PracticeItem = ctx["mcq"]  # type: ignore[assignment]

        svc = PracticeService(db)
        sess = svc.initialize_session(user1.id, practice_item_ids=[mcq.id])

        # First submission with key1
        r1 = svc.submit_attempt(
            user1.id,
            sess.id,
            mcq.id,
            {"selected_option_ids": ["a", "b"]},
            idempotency_key="key-1",
        )
        assert r1.idempotent_replay is False
        assert r1.attempt.attempt_number == 1

        # Same key + same canonical payload -> replay
        r1_replay = svc.submit_attempt(
            user1.id,
            sess.id,
            mcq.id,
            {"selected_option_ids": ["a", "b"]},
            idempotency_key="key-1",
        )
        assert r1_replay.idempotent_replay is True
        assert r1_replay.attempt.id == r1.attempt.id
        assert r1_replay.attempt.attempt_number == 1

        # Same key + different payload -> conflict
        with pytest.raises(PracticeIdempotencyConflictError):
            svc.submit_attempt(
                user1.id,
                sess.id,
                mcq.id,
                {"selected_option_ids": ["a"]},
                idempotency_key="key-1",
            )

        # Different key -> new attempt
        r2 = svc.submit_attempt(
            user1.id,
            sess.id,
            mcq.id,
            {"selected_option_ids": ["a", "b"]},
            idempotency_key="key-2",
        )
        assert r2.idempotent_replay is False
        assert r2.attempt.attempt_number == 2

        # No key -> new attempt
        r3 = svc.submit_attempt(
            user1.id,
            sess.id,
            mcq.id,
            {"selected_option_ids": ["a", "b"]},
        )
        assert r3.idempotent_replay is False
        assert r3.attempt.attempt_number == 3
    finally:
        db.close()
        engine.dispose()


# ==============================================================================
# 3. Live PostgreSQL Concurrency Tests
# ==============================================================================


def test_practice_postgres_concurrency_submissions_and_lifecycle(
    postgres_url: str,
) -> None:
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_prac_svc_")
    try:
        session_factory = harness.setup(use_alembic=True)
        with session_factory() as db:
            ctx = _seed_context(db)
            user1_id = ctx["user1"].id  # type: ignore[attr-defined]
            mcq_id = ctx["mcq"].id  # type: ignore[attr-defined]
            svc = PracticeService(db)
            sess1 = svc.initialize_session(user1_id, practice_item_ids=[mcq_id])
            sess2 = svc.initialize_session(user1_id, practice_item_ids=[mcq_id])
            sess3 = svc.initialize_session(user1_id, practice_item_ids=[mcq_id])
            sess1_id, sess2_id, sess3_id = sess1.id, sess2.id, sess3.id

        # 1. Concurrent submissions for the same item -> sequential attempt numbers 1..5
        barrier1 = threading.Barrier(5)

        def _submit_worker(idx: int) -> int:
            with session_factory() as worker_db:
                barrier1.wait()
                res = PracticeService(worker_db).submit_attempt(
                    user1_id,
                    sess1_id,
                    mcq_id,
                    {"selected_option_ids": ["a", "b"]},
                    idempotency_key=f"conc-key-{idx}",
                )
                return res.attempt.attempt_number

        with ThreadPoolExecutor(max_workers=5) as pool:
            attempt_numbers = list(pool.map(_submit_worker, range(5)))

        assert sorted(attempt_numbers) == [1, 2, 3, 4, 5]

        # 2. Concurrent idempotent replay with same key -> exactly 1 attempt created
        barrier2 = threading.Barrier(4)

        def _idem_worker(_idx: int) -> tuple[uuid.UUID, bool]:
            with session_factory() as worker_db:
                barrier2.wait()
                res = PracticeService(worker_db).submit_attempt(
                    user1_id,
                    sess2_id,
                    mcq_id,
                    {"selected_option_ids": ["a", "b"]},
                    idempotency_key="shared-idem-key",
                )
                return res.attempt.id, res.idempotent_replay

        with ThreadPoolExecutor(max_workers=4) as pool:
            idem_results = list(pool.map(_idem_worker, range(4)))

        assert len({r[0] for r in idem_results}) == 1
        assert sum(1 for r in idem_results if not r[1]) == 1

        # 3. Concurrent completion racing with submission
        barrier3 = threading.Barrier(2)

        def _complete_worker() -> str:
            with session_factory() as worker_db:
                barrier3.wait()
                PracticeService(worker_db).complete_session(user1_id, sess3_id)
                return "completed"

        def _race_submit_worker() -> str:
            with session_factory() as worker_db:
                barrier3.wait()
                try:
                    PracticeService(worker_db).submit_attempt(
                        user1_id,
                        sess3_id,
                        mcq_id,
                        {"selected_option_ids": ["a", "b"]},
                    )
                    return "submitted"
                except PracticeSessionStateError:
                    return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_comp = pool.submit(_complete_worker)
            f_sub = pool.submit(_race_submit_worker)
            assert f_comp.result() == "completed"
            assert f_sub.result() in {"submitted", "rejected"}
    finally:
        harness.teardown()
