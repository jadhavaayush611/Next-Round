import hashlib
import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.core.security import get_password_hash
from app.db.session import Base, get_db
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
from main import app


@pytest.fixture
def analytics_api_env(
    tmp_path: Path,
) -> Generator[tuple[TestClient, Session], None, None]:
    db_file = tmp_path / "practice_analytics_api.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _set_fk_pragma(dbapi_connection, _connection_record) -> None:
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
            yield client, db
    finally:
        app.dependency_overrides.clear()
        db.close()
        engine.dispose()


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
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    resp = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "StrongPassword123!"},
    )
    assert resp.status_code == status.HTTP_200_OK
    return user, {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _seed_api_analytics(db: Session, u1: User, u_self: User) -> dict[str, object]:
    uid = uuid.uuid4().hex[:8]
    now = datetime.now(UTC)
    old_time = now - timedelta(days=5)

    disc_cs = EngineeringDiscipline(
        identifier=f"cs-{uid}", name="Computer Science", description="CS"
    )
    disc_old = EngineeringDiscipline(
        identifier=f"old-{uid}",
        name="Old Disc",
        description="Inactive",
        is_active=False,
    )
    subj_cs = Subject(identifier=f"os-{uid}", name="OS", description="OS")
    subj_other = Subject(identifier=f"me-{uid}", name="Thermo", description="ME")
    db.add_all([disc_cs, disc_old, subj_cs, subj_other])
    db.flush()

    db.add_all(
        [
            DisciplineSubject(
                discipline_id=disc_cs.id, subject_id=subj_cs.id, order_index=0
            ),
            DisciplineSubject(
                discipline_id=disc_old.id, subject_id=subj_other.id, order_index=0
            ),
        ]
    )

    topic_cs = Topic(
        subject_id=subj_cs.id,
        identifier=f"vm-{uid}",
        name="Virtual Memory",
        description="VM",
        order_index=0,
    )
    topic_inactive = Topic(
        subject_id=subj_cs.id,
        identifier=f"old-vm-{uid}",
        name="Old VM",
        description="Old",
        order_index=1,
        is_active=False,
    )
    topic_old_disc = Topic(
        subject_id=subj_other.id,
        identifier=f"thermo-{uid}",
        name="Entropy",
        description="Entropy",
        order_index=0,
    )
    db.add_all([topic_cs, topic_inactive, topic_old_disc])
    db.flush()

    lo1 = LearningObjective(
        topic_id=topic_cs.id,
        identifier=f"paging-{uid}",
        title="Paging",
        description="Paging",
    )
    db.add(lo1)
    db.flush()

    mcq = PracticeItem(
        identifier=f"vm-mcq-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_cs.id,
        learning_objective_id=lo1.id,
        question_type=PracticeQuestionType.MCQ,
        title="TLB",
        prompt_markdown="Prompt",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"vm-mcq-{uid}"),
    )
    self_item = PracticeItem(
        identifier=f"vm-self-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_cs.id,
        question_type=PracticeQuestionType.SELF_ASSESSED,
        title="Page Walk",
        prompt_markdown="Prompt",
        difficulty=LearningDifficulty.INTERMEDIATE,
        content_hash=_sha256(f"vm-self-{uid}"),
    )
    old_disc_item = PracticeItem(
        identifier=f"old-disc-q-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_old_disc.id,
        question_type=PracticeQuestionType.MCQ,
        title="Old Q",
        prompt_markdown="Prompt",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256(f"old-{uid}"),
    )
    db.add_all([mcq, self_item, old_disc_item])
    db.flush()

    # CandidateDiscipline preference for u1
    prof = CandidateProfile(user_id=u1.id)
    db.add(prof)
    db.flush()
    db.add(
        CandidateDiscipline(
            candidate_profile_id=prof.id, discipline_id=disc_cs.id, is_primary=True
        )
    )

    sess1 = PracticeSession(
        user_id=u1.id,
        discipline_id=disc_cs.id,
        status=PracticeSessionStatus.COMPLETED,
        started_at=now,
        completed_at=now,
        created_at=now,
        updated_at=now,
    )
    sess_old = PracticeSession(
        user_id=u1.id,
        discipline_id=disc_old.id,
        status=PracticeSessionStatus.ABANDONED,
        started_at=old_time,
        abandoned_at=old_time,
        created_at=old_time,
        updated_at=old_time,
    )
    sess_self = PracticeSession(
        user_id=u_self.id,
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
                session_id=sess1.id, practice_item_id=mcq.id, order_index=0
            ),
            PracticeSessionItem(
                session_id=sess_old.id,
                practice_item_id=old_disc_item.id,
                order_index=0,
            ),
            PracticeSessionItem(
                session_id=sess_self.id, practice_item_id=self_item.id, order_index=0
            ),
        ]
    )
    db.flush()

    for s_id, u_id, i_id, no, ts, out, obj in [
        (
            sess1.id,
            u1.id,
            mcq.id,
            1,
            now - timedelta(minutes=1),
            PracticeOutcome.PARTIALLY_CORRECT,
            True,
        ),
        (sess1.id, u1.id, mcq.id, 2, now, PracticeOutcome.CORRECT, True),
        (
            sess_old.id,
            u1.id,
            old_disc_item.id,
            1,
            old_time,
            PracticeOutcome.CORRECT,
            True,
        ),
        (
            sess_self.id,
            u_self.id,
            self_item.id,
            1,
            now,
            PracticeOutcome.SELF_COMPLETED,
            False,
        ),
    ]:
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
    db.commit()

    return {
        "disc_cs": disc_cs,
        "disc_old": disc_old,
        "subj_cs": subj_cs,
        "subj_other": subj_other,
        "topic_cs": topic_cs,
        "topic_inactive": topic_inactive,
        "since_recent": (now - timedelta(days=1)).isoformat(),
    }


def test_analytics_endpoints_require_auth(
    analytics_api_env: tuple[TestClient, Session],
) -> None:
    client, _ = analytics_api_env
    fake_id = uuid.uuid4()
    for url in [
        "/api/v1/practice/analytics/overview",
        "/api/v1/practice/analytics/topics",
        f"/api/v1/practice/analytics/topics/{fake_id}",
        "/api/v1/practice/analytics/disciplines",
        "/api/v1/practice/analytics/subjects",
    ]:
        assert client.get(url).status_code == status.HTTP_401_UNAUTHORIZED


def test_analytics_api_endpoints_isolation_and_contracts(
    analytics_api_env: tuple[TestClient, Session],
) -> None:
    client, db = analytics_api_env
    u1, h1 = _create_user_headers(client, db, prefix="an_u1")
    u_self, h_self = _create_user_headers(client, db, prefix="an_self")
    _, h_empty = _create_user_headers(client, db, prefix="an_empty")
    ctx = _seed_api_analytics(db, u1, u_self)

    disc_cs: EngineeringDiscipline = ctx["disc_cs"]  # type: ignore[assignment]
    disc_old: EngineeringDiscipline = ctx["disc_old"]  # type: ignore[assignment]
    subj_other: Subject = ctx["subj_other"]  # type: ignore[assignment]
    topic_cs: Topic = ctx["topic_cs"]  # type: ignore[assignment]
    topic_inactive: Topic = ctx["topic_inactive"]  # type: ignore[assignment]
    since_recent: str = ctx["since_recent"]  # type: ignore[assignment]

    # 1. Overview for u1
    ov = client.get("/api/v1/practice/analytics/overview", headers=h1)
    assert ov.status_code == status.HTTP_200_OK, ov.text
    ov_data = ov.json()
    assert "user_id" not in ov.text
    assert "evaluator_config" not in ov.text
    assert ov_data["catalog"]["content_exposure_tracked"] is False
    assert ov_data["practice"]["objective_attempts_total"] == 3
    assert ov_data["practice"]["correct_attempts"] == 2
    assert ov_data["practice"]["partially_correct_attempts"] == 1
    assert ov_data["practice"]["objective_attempt_accuracy"] == 0.6667
    assert ov_data["practice"]["objective_item_latest_accuracy"] == 1.0
    assert len(ov_data["disclaimers"]) >= 3

    # Date filter
    ov_since = client.get(
        "/api/v1/practice/analytics/overview",
        params={"since": since_recent},
        headers=h1,
    )
    assert ov_since.status_code == status.HTTP_200_OK
    assert ov_since.json()["sessions"]["completed_count"] == 1
    assert ov_since.json()["sessions"]["abandoned_count"] == 0

    # 2. Self-assessed-only & empty user preserve None (null) accuracies
    ov_self = client.get("/api/v1/practice/analytics/overview", headers=h_self).json()
    assert ov_self["practice"]["self_assessed_items_completed"] == 1
    assert ov_self["practice"]["objective_attempt_accuracy"] is None
    assert ov_self["practice"]["objective_item_latest_accuracy"] is None

    ov_empty = client.get("/api/v1/practice/analytics/overview", headers=h_empty).json()
    assert ov_empty["practice"]["attempted_items_count"] == 0
    assert ov_empty["practice"]["objective_attempt_accuracy"] is None

    # 3. Topics pagination + X-Total-Count + only_attempted
    t_resp = client.get(
        "/api/v1/practice/analytics/topics?limit=1&offset=0", headers=h1
    )
    assert t_resp.status_code == status.HTTP_200_OK
    assert t_resp.headers.get("X-Total-Count") == "2"
    assert len(t_resp.json()["items"]) == 1

    # 4. Topic detail & 404 for nonexistent/inactive
    td_resp = client.get(f"/api/v1/practice/analytics/topics/{topic_cs.id}", headers=h1)
    assert td_resp.status_code == status.HTTP_200_OK
    td_data = td_resp.json()
    assert len(td_data["learning_objectives"]) == 1
    assert td_data["unassigned_objective"]["available_practice_items_count"] == 1

    assert (
        client.get(
            f"/api/v1/practice/analytics/topics/{topic_inactive.id}", headers=h1
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        client.get(
            f"/api/v1/practice/analytics/topics/{uuid.uuid4()}", headers=h1
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # 5. Disciplines (preferences + inactive discipline 0 catalog + historical activity)
    d_resp = client.get("/api/v1/practice/analytics/disciplines", headers=h1)
    assert d_resp.status_code == status.HTTP_200_OK
    by_did = {d["discipline_id"]: d for d in d_resp.json()["items"]}
    assert by_did[str(disc_cs.id)]["is_selected"] is True
    assert by_did[str(disc_cs.id)]["is_primary"] is True
    assert by_did[str(disc_old.id)]["is_active"] is False
    assert by_did[str(disc_old.id)]["available_practice_items_count"] == 0
    assert by_did[str(disc_old.id)]["practice"]["attempted_items_count"] == 1

    # 6. Subjects & invalid hierarchy error mapping (422 / 404)
    s_resp = client.get(
        f"/api/v1/practice/analytics/subjects?discipline_id={disc_cs.id}",
        headers=h1,
    )
    assert s_resp.status_code == status.HTTP_200_OK
    assert len(s_resp.json()["items"]) == 1

    assert (
        client.get(
            f"/api/v1/practice/analytics/overview?discipline_id={disc_cs.id}&subject_id={subj_other.id}",
            headers=h1,
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )
    assert (
        client.get(
            f"/api/v1/practice/analytics/overview?discipline_id={disc_old.id}",
            headers=h1,
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )


def test_analytics_openapi_schema_and_no_private_fields(
    analytics_api_env: tuple[TestClient, Session],
) -> None:
    client, _ = analytics_api_env
    spec = client.get("/api/v1/openapi.json").json()
    paths = spec["paths"]
    expected = {
        "/api/v1/practice/analytics/overview",
        "/api/v1/practice/analytics/topics",
        "/api/v1/practice/analytics/topics/{topic_id}",
        "/api/v1/practice/analytics/disciplines",
        "/api/v1/practice/analytics/subjects",
    }
    assert expected.issubset(set(paths.keys()))

    # Verify user_id is never accepted as a parameter and never in analytics schemas
    for path in expected:
        params = paths[path]["get"].get("parameters", [])
        param_names = {p["name"] for p in params}
        assert "user_id" not in param_names

    schemas = spec["components"]["schemas"]
    for name in (
        "PracticeOverviewAnalyticsResponse",
        "PracticePerformanceResponse",
        "TopicAnalyticsResponse",
        "DisciplineAnalyticsResponse",
    ):
        assert "user_id" not in schemas[name]["properties"]
        assert "evaluator_config" not in schemas[name]["properties"]


def test_analytics_api_topic_detail_beyond_100_topics(
    analytics_api_env: tuple[TestClient, Session],
) -> None:
    client, db = analytics_api_env
    u1, h1 = _create_user_headers(client, db, prefix="an_bulk_u1")
    u_other, h_other = _create_user_headers(client, db, prefix="an_bulk_u2")
    ctx = _seed_api_analytics(db, u1, u_other)
    subj_cs: Subject = ctx["subj_cs"]  # type: ignore[assignment]
    now = datetime.now(UTC)

    topics: list[Topic] = []
    for idx in range(1, 106):
        t = Topic(
            subject_id=subj_cs.id,
            identifier=f"api-bulk-topic-{idx:03d}",
            name=f"API Bulk Topic {idx:03d}",
            description=f"API Bulk Topic {idx:03d}",
            order_index=idx,
            is_active=True,
        )
        db.add(t)
        topics.append(t)
    db.flush()

    topic_105 = topics[104]
    item = PracticeItem(
        topic_id=topic_105.id,
        identifier="api-bulk-105-item",
        version=1,
        status=ContentStatus.PUBLISHED,
        question_type=PracticeQuestionType.MCQ,
        title="API Topic 105 Item",
        prompt_markdown="Pick A",
        difficulty=LearningDifficulty.BEGINNER,
        content_hash=_sha256("api-bulk-105"),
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
        PracticeSessionItem(session_id=sess.id, practice_item_id=item.id, order_index=0)
    )
    db.flush()
    att = PracticeAttempt(
        session_id=sess.id,
        user_id=u1.id,
        practice_item_id=item.id,
        attempt_number=1,
        status=PracticeAttemptStatus.EVALUATED,
        submitted_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add(att)
    db.flush()
    db.add(
        PracticeEvaluation(
            attempt_id=att.id,
            outcome=PracticeOutcome.CORRECT,
            is_objectively_evaluable=True,
            counts_toward_practice_accuracy=True,
            evaluator_version="v1",
            feedback_summary="CORRECT",
            evaluated_at=now,
        )
    )
    db.commit()

    resp = client.get(
        f"/api/v1/practice/analytics/topics/{topic_105.id}",
        headers=h1,
    )
    assert resp.status_code == status.HTTP_200_OK, resp.text
    data = resp.json()
    assert data["topic"]["topic_id"] == str(topic_105.id)
    assert data["topic"]["available_practice_items_count"] == 1
    assert data["topic"]["practice"]["attempted_items_count"] == 1
    assert data["topic"]["practice"]["objective_attempt_accuracy"] == 1.0

    # Candidate isolation on the 105th topic
    other_resp = client.get(
        f"/api/v1/practice/analytics/topics/{topic_105.id}",
        headers=h_other,
    )
    assert other_resp.status_code == status.HTTP_200_OK
    assert other_resp.json()["topic"]["practice"]["attempted_items_count"] == 0
    assert other_resp.json()["topic"]["practice"]["objective_attempt_accuracy"] is None


def test_analytics_api_disciplines_and_subjects_pagination(
    analytics_api_env: tuple[TestClient, Session],
) -> None:
    client, db = analytics_api_env
    u1, h1 = _create_user_headers(client, db, prefix="an_pag_u1")
    u_self, _ = _create_user_headers(client, db, prefix="an_pag_u2")
    _, h_empty = _create_user_headers(client, db, prefix="an_pag_u3")
    ctx = _seed_api_analytics(db, u1, u_self)
    disc_cs: EngineeringDiscipline = ctx["disc_cs"]  # type: ignore[assignment]
    since_recent: str = ctx["since_recent"]  # type: ignore[assignment]

    for path in (
        "/api/v1/practice/analytics/disciplines",
        "/api/v1/practice/analytics/subjects",
    ):
        # Default pagination & envelope fields + X-Total-Count
        r_def = client.get(path, headers=h1)
        assert r_def.status_code == status.HTTP_200_OK
        body = r_def.json()
        total = body["total"]
        assert total == 2
        assert body["limit"] == 20
        assert body["offset"] == 0
        assert r_def.headers["X-Total-Count"] == "2"
        assert len(body["items"]) == 2
        assert len(body["disclaimers"]) >= 3

        # limit=1 pagination across pages -> stable ordering
        p1 = client.get(f"{path}?limit=1&offset=0", headers=h1)
        p2 = client.get(f"{path}?limit=1&offset=1", headers=h1)
        assert p1.status_code == status.HTTP_200_OK
        assert p2.status_code == status.HTTP_200_OK
        assert p1.headers["X-Total-Count"] == "2"
        assert p2.headers["X-Total-Count"] == "2"
        assert p1.json()["total"] == 2 and p1.json()["limit"] == 1
        assert p2.json()["total"] == 2 and p2.json()["offset"] == 1
        assert p1.json()["items"] + p2.json()["items"] == body["items"]

        # limit=100
        r_100 = client.get(f"{path}?limit=100&offset=0", headers=h1)
        assert r_100.status_code == status.HTTP_200_OK
        assert len(r_100.json()["items"]) == 2

        # Empty page with nonzero total
        r_empty = client.get(f"{path}?limit=20&offset=10", headers=h1)
        assert r_empty.status_code == status.HTTP_200_OK
        assert r_empty.json()["items"] == []
        assert r_empty.json()["total"] == 2
        assert r_empty.headers["X-Total-Count"] == "2"

        # Bounds -> 422
        assert (
            client.get(f"{path}?limit=101", headers=h1).status_code
            == status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        assert (
            client.get(f"{path}?offset=-1", headers=h1).status_code
            == status.HTTP_422_UNPROCESSABLE_CONTENT
        )

    # Filter & since & candidate isolation
    r_subj_flt = client.get(
        "/api/v1/practice/analytics/subjects",
        params={
            "discipline_id": str(disc_cs.id),
            "since": since_recent,
            "limit": 1,
            "offset": 0,
        },
        headers=h1,
    )
    assert r_subj_flt.status_code == status.HTTP_200_OK
    assert r_subj_flt.json()["total"] == 1
    assert r_subj_flt.headers["X-Total-Count"] == "1"
    assert r_subj_flt.json()["since"] is not None

    r_other = client.get(
        "/api/v1/practice/analytics/disciplines?limit=10&offset=0", headers=h_empty
    )
    assert r_other.status_code == status.HTTP_200_OK
    # h_empty has no activity on inactive disc_old, so only active disc_cs is visible
    assert r_other.json()["total"] == 1
    assert r_other.json()["items"][0]["practice"]["attempted_items_count"] == 0
