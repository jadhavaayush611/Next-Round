import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import Base
from app.models.candidate_discipline import CandidateDiscipline
from app.models.candidate_profile import CandidateProfile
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
    DisciplineSubject,
    EngineeringDiscipline,
    LearningObjective,
    Subject,
    Topic,
)
from app.models.user import User
from app.services.practice_analytics_service import (
    PRACTICE_ANALYTICS_DISCLAIMERS,
    PracticeAnalyticsNotFoundError,
    PracticeAnalyticsService,
    PracticeAnalyticsValidationError,
)


def _sha256(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _sqlite_session(tmp_path: Path) -> tuple[Session, object]:
    db_file = tmp_path / "analytics_svc_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}")

    @event.listens_for(engine, "connect")
    def _set_fk_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return session_local(), engine


def _seed_service_data(db: Session) -> dict[str, object]:
    uid = uuid.uuid4().hex[:8]
    now = datetime.now(UTC)
    old_time = now - timedelta(days=7)

    u1 = User(
        email=f"svc_u1_{uid}@nextround.in",
        name="Svc U1",
        hashed_password="pwd",
        username=f"svc_u1_{uid}",
    )
    u_self_only = User(
        email=f"svc_u2_{uid}@nextround.in",
        name="Svc Self Only",
        hashed_password="pwd",
        username=f"svc_u2_{uid}",
    )
    u_empty = User(
        email=f"svc_u3_{uid}@nextround.in",
        name="Svc Empty",
        hashed_password="pwd",
        username=f"svc_u3_{uid}",
    )
    disc_active = EngineeringDiscipline(
        identifier=f"cs-{uid}",
        name="Computer Science",
        description="CS",
        is_active=True,
    )
    disc_inactive = EngineeringDiscipline(
        identifier=f"old-{uid}",
        name="Legacy Discipline",
        description="Inactive",
        is_active=False,
    )
    subj_active = Subject(
        identifier=f"dsa-{uid}", name="DSA", description="DSA", is_active=True
    )
    subj_inactive_disc = Subject(
        identifier=f"old-subj-{uid}",
        name="Legacy Subject",
        description="Linked to inactive disc",
        is_active=True,
    )
    db.add_all(
        [
            u1,
            u_self_only,
            u_empty,
            disc_active,
            disc_inactive,
            subj_active,
            subj_inactive_disc,
        ]
    )
    db.flush()

    db.add_all(
        [
            DisciplineSubject(
                discipline_id=disc_active.id, subject_id=subj_active.id, order_index=0
            ),
            DisciplineSubject(
                discipline_id=disc_inactive.id,
                subject_id=subj_inactive_disc.id,
                order_index=0,
            ),
        ]
    )

    topic_active = Topic(
        subject_id=subj_active.id,
        identifier=f"trees-{uid}",
        name="Trees",
        description="Trees",
        order_index=0,
    )
    topic_under_inactive_disc = Topic(
        subject_id=subj_inactive_disc.id,
        identifier=f"old-topic-{uid}",
        name="Old Topic",
        description="Old",
        order_index=0,
    )
    db.add_all([topic_active, topic_under_inactive_disc])
    db.flush()

    lo1 = LearningObjective(
        topic_id=topic_active.id,
        identifier=f"lo-bst-{uid}",
        title="BST",
        description="BST",
    )
    db.add(lo1)
    db.flush()

    mcq_item = PracticeItem(
        identifier=f"mcq-bst-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_active.id,
        learning_objective_id=lo1.id,
        question_type=PracticeQuestionType.MCQ,
        title="BST Search",
        prompt_markdown="Prompt",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"m-{uid}"),
    )
    self_item = PracticeItem(
        identifier=f"self-bst-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_active.id,
        question_type=PracticeQuestionType.SELF_ASSESSED,
        title="BST Trace",
        prompt_markdown="Prompt",
        difficulty=LearningDifficulty.INTERMEDIATE,
        content_hash=_sha256(f"s-{uid}"),
    )
    old_disc_item = PracticeItem(
        identifier=f"old-disc-q-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_under_inactive_disc.id,
        question_type=PracticeQuestionType.MCQ,
        title="Old Disc Q",
        prompt_markdown="Prompt",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"o-{uid}"),
    )
    db.add_all([mcq_item, self_item, old_disc_item])
    db.flush()

    # CandidateDiscipline preference for u1 only (u_self_only has no profile)
    prof1 = CandidateProfile(user_id=u1.id)
    db.add(prof1)
    db.flush()
    db.add(
        CandidateDiscipline(
            candidate_profile_id=prof1.id,
            discipline_id=disc_active.id,
            is_primary=True,
        )
    )

    # Sessions & attempts for u1
    sess1 = PracticeSession(
        user_id=u1.id,
        discipline_id=disc_active.id,
        status=PracticeSessionStatus.COMPLETED,
        started_at=now,
        completed_at=now,
        created_at=now,
        updated_at=now,
    )
    sess_old = PracticeSession(
        user_id=u1.id,
        discipline_id=disc_inactive.id,
        status=PracticeSessionStatus.ABANDONED,
        started_at=old_time,
        abandoned_at=old_time,
        created_at=old_time,
        updated_at=old_time,
    )
    sess_self = PracticeSession(
        user_id=u_self_only.id,
        status=PracticeSessionStatus.ACTIVE,
        started_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add_all([sess1, sess_old, sess_self])
    db.flush()

    db.add_all(
        [
            PracticeSessionItem(
                session_id=sess1.id, practice_item_id=mcq_item.id, order_index=0
            ),
            PracticeSessionItem(
                session_id=sess_old.id, practice_item_id=old_disc_item.id, order_index=0
            ),
            PracticeSessionItem(
                session_id=sess_self.id, practice_item_id=self_item.id, order_index=0
            ),
        ]
    )
    db.flush()

    def _add_att(
        s_id: uuid.UUID,
        u_id: uuid.UUID,
        i_id: uuid.UUID,
        no: int,
        ts: datetime,
        out: PracticeOutcome,
        obj: bool,
    ) -> None:
        a = PracticeAttempt(
            session_id=s_id,
            user_id=u_id,
            practice_item_id=i_id,
            attempt_number=no,
            status=PracticeAttemptStatus.EVALUATED,
            submitted_at=ts,
            created_at=ts,
            updated_at=ts,
        )
        db.add(a)
        db.flush()
        db.add(
            PracticeEvaluation(
                attempt_id=a.id,
                outcome=out,
                is_objectively_evaluable=obj,
                counts_toward_practice_accuracy=obj,
                evaluator_version="v1",
                feedback_summary=out.value,
                evaluated_at=ts,
            )
        )

    # u1: 1 PARTIALLY_CORRECT + 1 CORRECT on mcq_item; 1 CORRECT on old_disc_item
    _add_att(
        sess1.id,
        u1.id,
        mcq_item.id,
        1,
        now - timedelta(minutes=1),
        PracticeOutcome.PARTIALLY_CORRECT,
        True,
    )
    _add_att(sess1.id, u1.id, mcq_item.id, 2, now, PracticeOutcome.CORRECT, True)
    _add_att(
        sess_old.id, u1.id, old_disc_item.id, 1, old_time, PracticeOutcome.CORRECT, True
    )
    # u_self_only: only SELF_COMPLETED
    _add_att(
        sess_self.id,
        u_self_only.id,
        self_item.id,
        1,
        now,
        PracticeOutcome.SELF_COMPLETED,
        False,
    )
    db.commit()

    return {
        "u1": u1,
        "u_self_only": u_self_only,
        "u_empty": u_empty,
        "disc_active": disc_active,
        "disc_inactive": disc_inactive,
        "subj_active": subj_active,
        "subj_inactive_disc": subj_inactive_disc,
        "topic_active": topic_active,
        "topic_under_inactive_disc": topic_under_inactive_disc,
        "lo1": lo1,
        "since_recent": now - timedelta(days=1),
    }


def test_analytics_service_overview_topics_disciplines_and_edge_cases(
    tmp_path: Path,
) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        ctx = _seed_service_data(db)
        u1: User = ctx["u1"]  # type: ignore[assignment]
        u_self: User = ctx["u_self_only"]  # type: ignore[assignment]
        u_empty: User = ctx["u_empty"]  # type: ignore[assignment]
        disc_active: EngineeringDiscipline = ctx["disc_active"]  # type: ignore[assignment]
        disc_inactive: EngineeringDiscipline = ctx["disc_inactive"]  # type: ignore[assignment]
        topic_active: Topic = ctx["topic_active"]  # type: ignore[assignment]
        lo1: LearningObjective = ctx["lo1"]  # type: ignore[assignment]
        since_recent: datetime = ctx["since_recent"]  # type: ignore[assignment]

        svc = PracticeAnalyticsService(db)

        # 1. Overview for u1: 2 CORRECT / 3 objective attempts = 0.6667; 2/2 items latest correct = 1.0
        ov = svc.get_overview(u1.id)
        assert ov.disclaimers == list(PRACTICE_ANALYTICS_DISCLAIMERS)
        assert ov.catalog.content_exposure_tracked is False
        assert ov.practice.objective_attempts_total == 3
        assert ov.practice.correct_attempts == 2
        assert ov.practice.partially_correct_attempts == 1
        assert ov.practice.objective_attempt_accuracy == 0.6667
        assert ov.practice.objective_item_latest_accuracy == 1.0

        # Naive since normalized to UTC & filters out old_time
        ov_recent = svc.get_overview(u1.id, since=since_recent.replace(tzinfo=None))
        assert ov_recent.since is not None and ov_recent.since.tzinfo == UTC
        assert ov_recent.sessions.completed_count == 1
        assert ov_recent.sessions.abandoned_count == 0
        assert ov_recent.practice.objective_attempts_total == 2
        assert ov_recent.practice.objective_attempt_accuracy == 0.5

        # 2. Self-assessed-only user & empty user: accuracies MUST be None, never 0.0
        ov_self = svc.get_overview(u_self.id)
        assert ov_self.practice.attempted_items_count == 1
        assert ov_self.practice.self_assessed_items_completed == 1
        assert ov_self.practice.objective_attempts_total == 0
        assert ov_self.practice.objective_attempt_accuracy is None
        assert ov_self.practice.objective_item_latest_accuracy is None

        ov_empty = svc.get_overview(u_empty.id)
        assert ov_empty.practice.attempted_items_count == 0
        assert ov_empty.practice.objective_attempt_accuracy is None
        assert ov_empty.practice.objective_item_latest_accuracy is None

        # 3. Inactive discipline reports 0 available items while preserving historical activity
        discs, disc_total = svc.list_disciplines(u1.id)
        assert disc_total == 2
        by_did = {d.discipline_id: d for d in discs}
        assert by_did[disc_active.id].is_selected is True
        assert by_did[disc_active.id].is_primary is True
        assert by_did[disc_active.id].available_practice_items_count == 2

        assert by_did[disc_inactive.id].is_active is False
        assert by_did[disc_inactive.id].is_selected is False
        assert by_did[disc_inactive.id].is_primary is False
        assert by_did[disc_inactive.id].available_practice_items_count == 0
        assert by_did[disc_inactive.id].practice.attempted_items_count == 1
        assert by_did[disc_inactive.id].practice.objective_item_latest_accuracy == 1.0

        # Absent CandidateDiscipline preferences work cleanly
        discs_self, _ = svc.list_disciplines(u_self.id)
        assert all(not d.is_selected and not d.is_primary for d in discs_self)

        # 4. Topic detail & learning objective breakdown
        detail = svc.get_topic_detail(u1.id, topic_active.id)
        assert detail.topic.topic_id == topic_active.id
        assert len(detail.learning_objectives) == 1
        assert detail.learning_objectives[0].learning_objective_id == lo1.id
        assert (
            detail.learning_objectives[0].practice.objective_item_latest_accuracy == 1.0
        )
        assert detail.unassigned_objective.available_practice_items_count == 1

        # 5. Subject rollups
        subjs, subj_total = svc.list_subjects(u1.id, discipline_id=disc_active.id)
        assert subj_total == 1
        assert len(subjs) == 1
        assert subjs[0].practice.objective_attempts_total == 2
    finally:
        db.close()
        engine.dispose()


def test_analytics_service_validation_and_query_count(tmp_path: Path) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        ctx = _seed_service_data(db)
        u1: User = ctx["u1"]  # type: ignore[assignment]
        disc_active: EngineeringDiscipline = ctx["disc_active"]  # type: ignore[assignment]
        disc_inactive: EngineeringDiscipline = ctx["disc_inactive"]  # type: ignore[assignment]
        subj_inactive_disc: Subject = ctx["subj_inactive_disc"]  # type: ignore[assignment]

        svc = PracticeAnalyticsService(db)

        with pytest.raises(PracticeAnalyticsNotFoundError):
            svc.get_overview(u1.id, discipline_id=uuid.uuid4())

        with pytest.raises(PracticeAnalyticsNotFoundError):
            svc.get_overview(u1.id, discipline_id=disc_inactive.id)

        with pytest.raises(PracticeAnalyticsNotFoundError):
            svc.get_topic_detail(u1.id, uuid.uuid4())

        with pytest.raises(PracticeAnalyticsValidationError):
            svc.get_overview(
                u1.id, discipline_id=disc_active.id, subject_id=subj_inactive_disc.id
            )

        with pytest.raises(PracticeAnalyticsValidationError):
            svc.list_topics(u1.id, limit=0)

        with pytest.raises(PracticeAnalyticsValidationError):
            svc.list_topics(u1.id, offset=-1)

        # Bounded query count on list_disciplines (3 queries: count + rollup + optional prefs)
        queries: list[str] = []

        def _count(_conn, _cursor, stmt, _p, _c, _e) -> None:
            queries.append(stmt)

        event.listen(engine, "before_cursor_execute", _count)
        try:
            svc.list_disciplines(u1.id)
        finally:
            event.remove(engine, "before_cursor_execute", _count)

        assert len(queries) <= 3
    finally:
        db.close()
        engine.dispose()


def test_topic_detail_resolves_beyond_100_topics_under_one_subject(
    tmp_path: Path,
) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        ctx = _seed_service_data(db)
        u1: User = ctx["u1"]  # type: ignore[assignment]
        u_empty: User = ctx["u_empty"]  # type: ignore[assignment]
        subj_active: Subject = ctx["subj_active"]  # type: ignore[assignment]
        now = datetime.now(UTC)

        # Seed 105 additional active topics under subj_active (so > 100 topics total)
        extra_topics: list[Topic] = []
        for idx in range(1, 106):
            t = Topic(
                subject_id=subj_active.id,
                identifier=f"bulk-topic-{idx:03d}",
                name=f"Bulk Topic {idx:03d}",
                description=f"Bulk Topic {idx:03d}",
                order_index=idx,
                is_active=True,
            )
            db.add(t)
            extra_topics.append(t)
        db.flush()

        target_topic = extra_topics[104]  # 105th bulk topic (beyond index 99)
        inactive_topic = Topic(
            subject_id=subj_active.id,
            identifier="bulk-topic-inactive",
            name="Bulk Topic Inactive",
            description="Inactive topic",
            order_index=999,
            is_active=False,
        )
        db.add(inactive_topic)
        db.flush()

        item = PracticeItem(
            topic_id=target_topic.id,
            identifier="bulk-topic-105-item",
            version=1,
            status=ContentStatus.PUBLISHED,
            question_type=PracticeQuestionType.MCQ,
            title="Topic 105 Item",
            prompt_markdown="Pick A",
            difficulty=LearningDifficulty.BEGINNER,
            content_hash=_sha256("bulk-105"),
        )
        db.add(item)
        db.flush()

        sess = PracticeSession(
            user_id=u1.id,
            status=PracticeSessionStatus.COMPLETED,
            started_at=now,
            completed_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add(sess)
        db.flush()
        db.add(
            PracticeSessionItem(
                session_id=sess.id,
                practice_item_id=item.id,
                order_index=0,
            )
        )
        db.flush()

        for att_no, (ts, outcome) in enumerate(
            [
                (now - timedelta(minutes=1), PracticeOutcome.INCORRECT),
                (now, PracticeOutcome.CORRECT),
            ],
            start=1,
        ):
            att = PracticeAttempt(
                session_id=sess.id,
                user_id=u1.id,
                practice_item_id=item.id,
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
                    is_objectively_evaluable=True,
                    counts_toward_practice_accuracy=True,
                    evaluator_version="v1",
                    feedback_summary=outcome.value,
                    evaluated_at=ts,
                )
            )
        db.commit()

        svc = PracticeAnalyticsService(db)
        queries: list[str] = []

        def _fail_if_rollups_called(*_args: object, **_kwargs: object) -> object:
            raise AssertionError(
                "get_topic_rollups must not be called by get_topic_detail"
            )

        svc.repo.get_topic_rollups = _fail_if_rollups_called  # type: ignore[method-assign]

        def _record(_conn, _cursor, stmt, _p, _c, _e) -> None:
            queries.append(stmt)

        event.listen(engine, "before_cursor_execute", _record)
        try:
            detail = svc.get_topic_detail(u1.id, target_topic.id)
        finally:
            event.remove(engine, "before_cursor_execute", _record)

        assert detail.topic.topic_id == target_topic.id
        assert detail.topic.topic_identifier == "bulk-topic-105"
        assert detail.topic.available_practice_items_count == 1
        assert detail.topic.practice.attempted_items_count == 1
        assert detail.topic.practice.objective_attempts_total == 2
        assert detail.topic.practice.correct_attempts == 1
        assert detail.topic.practice.incorrect_attempts == 1
        assert detail.topic.practice.objective_attempt_accuracy == 0.5
        assert detail.topic.practice.objective_item_latest_accuracy == 1.0
        assert detail.unassigned_objective.available_practice_items_count == 1
        assert detail.unassigned_objective.practice.objective_attempts_total == 2

        # Targeted lookup: no LIMIT 100 scan over unrelated topics
        assert not any("LIMIT" in q.upper() for q in queries)

        # Candidate isolation
        other_detail = svc.get_topic_detail(u_empty.id, target_topic.id)
        assert other_detail.topic.available_practice_items_count == 1
        assert other_detail.topic.practice.attempted_items_count == 0
        assert other_detail.topic.practice.objective_attempt_accuracy is None

        # Missing & inactive still raise 404
        with pytest.raises(PracticeAnalyticsNotFoundError):
            svc.get_topic_detail(u1.id, uuid.uuid4())
        with pytest.raises(PracticeAnalyticsNotFoundError):
            svc.get_topic_detail(u1.id, inactive_topic.id)
    finally:
        db.close()
        engine.dispose()
