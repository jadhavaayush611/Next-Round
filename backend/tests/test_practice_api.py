import hashlib
import uuid
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.security import get_password_hash
from app.db.session import Base, get_db
from app.models.assessment_attempt import AssessmentAttempt
from app.models.candidate_skill import CandidateSkill
from app.models.evaluation import CriterionEvaluation, EvaluationRun, TaskEvaluation
from app.models.evidence_item import EvidenceItem
from app.models.learning_content import ContentStatus, LearningDifficulty
from app.models.practice import PracticeItem, PracticeQuestionType
from app.models.skill import Skill
from app.models.task_submission import TaskSubmission
from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    LearningObjective,
    Subject,
    Topic,
    TopicSkill,
)
from app.models.user import User
from app.models.verification_result import VerificationResult
from app.services.practice_service import (
    PracticeService,
    PracticeTaxonomyNotFoundError,
)
from main import app


@pytest.fixture
def api_env(tmp_path: Path) -> Generator[tuple[TestClient, Session], None, None]:
    """Isolated file-backed SQLite engine with real commits/rollbacks and FK enforcement."""
    db_file = tmp_path / "practice_api_test.db"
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


def _create_user_with_headers(
    client: TestClient,
    db: Session,
    *,
    prefix: str = "prac_cand",
) -> tuple[User, dict[str, str]]:
    uid = uuid.uuid4().hex[:8]
    email = f"{prefix}_{uid}@nextround.in"
    user = User(
        email=email,
        hashed_password=get_password_hash("StrongPassword123!"),
        name=f"Practice User {uid}",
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
    assert resp.status_code == status.HTTP_200_OK, resp.text
    return user, {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _seed_practice_catalog(db: Session) -> dict[str, object]:
    uid = uuid.uuid4().hex[:8]
    disc = EngineeringDiscipline(
        identifier=f"cs-api-{uid}",
        name="Computer Science",
        description="CS",
    )
    subj = Subject(
        identifier=f"os-api-{uid}",
        name="Operating Systems",
        description="OS",
    )
    db.add_all([disc, subj])
    db.flush()

    db.add(DisciplineSubject(discipline_id=disc.id, subject_id=subj.id, order_index=0))
    topic = Topic(
        subject_id=subj.id,
        identifier=f"paging-api-{uid}",
        name="Paging",
        description="Virtual memory paging",
        order_index=0,
    )
    db.add(topic)
    db.flush()

    lo = LearningObjective(
        topic_id=topic.id,
        identifier=f"tlb-api-{uid}",
        title="TLB Hit Rate",
        description="Compute effective memory access time",
    )
    db.add(lo)
    db.flush()

    mcq_v1 = PracticeItem(
        identifier=f"api-mcq-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic.id,
        learning_objective_id=lo.id,
        question_type=PracticeQuestionType.MCQ,
        title="Page Fault Cause v1",
        prompt_markdown="Old version prompt",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=2,
        candidate_payload={
            "choices": [{"id": "a", "text": "Opt A"}, {"id": "b", "text": "Opt B"}],
            "multi_select": False,
        },
        evaluator_config={"correct_option_ids": ["a"]},
        explanation_markdown="Unrevealed v1 explanation",
        content_hash=_sha256(f"api-mcq-v1-{uid}"),
    )
    mcq_v2 = PracticeItem(
        identifier=f"api-mcq-{uid}",
        version=2,
        status=ContentStatus.PUBLISHED,
        topic_id=topic.id,
        learning_objective_id=lo.id,
        question_type=PracticeQuestionType.MCQ,
        title="Page Fault Cause v2",
        prompt_markdown="Select all valid page fault causes.",
        hint_markdown="Think about resident bits.",
        difficulty=LearningDifficulty.INTERMEDIATE,
        estimated_minutes=4,
        candidate_payload={
            "choices": [
                {"id": "opt1", "text": "Page not in RAM"},
                {"id": "opt2", "text": "Invalid protection"},
                {"id": "opt3", "text": "TLB hit"},
            ],
            "multi_select": True,
        },
        evaluator_config={
            "correct_option_ids": ["opt1", "opt2"],
            "reveal_explanation_on_submit": True,
        },
        explanation_markdown="Page faults occur when a page is not resident or violates protection.",
        content_hash=_sha256(f"api-mcq-v2-{uid}"),
    )
    num = PracticeItem(
        identifier=f"api-num-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic.id,
        question_type=PracticeQuestionType.NUMERICAL,
        title="EMAT Calculation",
        prompt_markdown="Compute EMAT in ns.",
        difficulty=LearningDifficulty.INTERMEDIATE,
        estimated_minutes=5,
        candidate_payload={"unit": "ns", "expected_precision": 1},
        evaluator_config={
            "expected_value": "120.0",
            "tolerance_abs": "0.5",
            "unit": "ns",
            "reveal_explanation_on_submit": False,
        },
        explanation_markdown="SECRET_NUM_EXPLANATION",
        content_hash=_sha256(f"api-num-{uid}"),
    )
    self_item = PracticeItem(
        identifier=f"api-self-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic.id,
        question_type=PracticeQuestionType.SELF_ASSESSED,
        title="Page Table Walk",
        prompt_markdown="Walk a 2-level page table.",
        difficulty=LearningDifficulty.ADVANCED,
        candidate_payload={"instructions": "Trace outer and inner indices."},
        evaluator_config={
            "reference_solution_markdown": "Split virtual address into outer, inner, offset.",
            "reveal_reference_after_submit": True,
        },
        content_hash=_sha256(f"api-self-{uid}"),
    )
    draft = PracticeItem(
        identifier=f"api-draft-{uid}",
        version=1,
        status=ContentStatus.DRAFT,
        topic_id=topic.id,
        question_type=PracticeQuestionType.MCQ,
        title="Draft Item",
        prompt_markdown="Draft",
        difficulty=LearningDifficulty.BEGINNER,
        candidate_payload={"choices": [{"id": "a", "text": "A"}]},
        evaluator_config={"correct_option_ids": ["a"]},
        content_hash=_sha256(f"api-draft-{uid}"),
    )
    archived = PracticeItem(
        identifier=f"api-arch-{uid}",
        version=1,
        status=ContentStatus.ARCHIVED,
        topic_id=topic.id,
        question_type=PracticeQuestionType.MCQ,
        title="Archived Item",
        prompt_markdown="Archived",
        difficulty=LearningDifficulty.BEGINNER,
        candidate_payload={"choices": [{"id": "a", "text": "A"}]},
        evaluator_config={"correct_option_ids": ["a"]},
        content_hash=_sha256(f"api-arch-{uid}"),
    )
    db.add_all([mcq_v1, mcq_v2, num, self_item, draft, archived])
    db.commit()

    return {
        "disc": disc,
        "subj": subj,
        "topic": topic,
        "lo": lo,
        "mcq_v1": mcq_v1,
        "mcq_v2": mcq_v2,
        "num": num,
        "self_item": self_item,
        "draft": draft,
        "archived": archived,
    }


def test_practice_endpoints_require_authentication(
    api_env: tuple[TestClient, Session],
) -> None:
    client, _ = api_env
    fake_id = uuid.uuid4()
    endpoints = [
        ("GET", "/api/v1/practice/items", None),
        ("POST", "/api/v1/practice/sessions", {"limit": 5}),
        ("GET", "/api/v1/practice/sessions", None),
        ("GET", f"/api/v1/practice/sessions/{fake_id}", None),
        (
            "POST",
            f"/api/v1/practice/sessions/{fake_id}/items/{fake_id}/attempts",
            {"response_payload": {"selected_option_ids": ["a"]}},
        ),
        ("POST", f"/api/v1/practice/sessions/{fake_id}/complete", None),
        ("POST", f"/api/v1/practice/sessions/{fake_id}/abandon", None),
    ]
    for method, url, body in endpoints:
        resp = client.request(method, url, json=body)
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED, f"{method} {url}"


def test_practice_discovery_filters_published_and_no_leakage(
    api_env: tuple[TestClient, Session],
) -> None:
    client, db = api_env
    _, headers = _create_user_with_headers(client, db)
    cat = _seed_practice_catalog(db)
    topic: Topic = cat["topic"]  # type: ignore[assignment]
    mcq_v2: PracticeItem = cat["mcq_v2"]  # type: ignore[assignment]
    num: PracticeItem = cat["num"]  # type: ignore[assignment]
    self_item: PracticeItem = cat["self_item"]  # type: ignore[assignment]

    resp = client.get(
        f"/api/v1/practice/items?topic_id={topic.id}&limit=10&offset=0",
        headers=headers,
    )
    assert resp.status_code == status.HTTP_200_OK, resp.text
    assert resp.headers.get("X-Total-Count") == "3"
    data = resp.json()
    assert data["total"] == 3
    returned_ids = {item["id"] for item in data["items"]}
    assert returned_ids == {str(mcq_v2.id), str(num.id), str(self_item.id)}

    # Verify zero private fields leak
    raw_text = resp.text
    assert "evaluator_config" not in raw_text
    assert "correct_option_ids" not in raw_text
    assert "120.0" not in raw_text
    assert "SECRET_NUM_EXPLANATION" not in raw_text

    # Filter by question_type
    resp_num = client.get(
        f"/api/v1/practice/items?topic_id={topic.id}&question_type=NUMERICAL",
        headers=headers,
    )
    assert resp_num.status_code == status.HTTP_200_OK
    assert resp_num.json()["total"] == 1
    assert resp_num.json()["items"][0]["id"] == str(num.id)


def test_session_init_listing_detail_and_cross_user_isolation(
    api_env: tuple[TestClient, Session],
) -> None:
    client, db = api_env
    _, headers1 = _create_user_with_headers(client, db, prefix="u1")
    _, headers2 = _create_user_with_headers(client, db, prefix="u2")
    cat = _seed_practice_catalog(db)
    topic: Topic = cat["topic"]  # type: ignore[assignment]
    mcq_v2: PracticeItem = cat["mcq_v2"]  # type: ignore[assignment]
    num: PracticeItem = cat["num"]  # type: ignore[assignment]
    draft: PracticeItem = cat["draft"]  # type: ignore[assignment]

    # Incompatible selection mode rejected (422)
    bad_combo = client.post(
        "/api/v1/practice/sessions",
        json={"practice_item_ids": [str(mcq_v2.id)], "question_type": "MCQ"},
        headers=headers1,
    )
    assert bad_combo.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # Duplicate / empty / draft item selection rejected
    assert (
        client.post(
            "/api/v1/practice/sessions",
            json={"practice_item_ids": []},
            headers=headers1,
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )
    assert (
        client.post(
            "/api/v1/practice/sessions",
            json={"practice_item_ids": [str(mcq_v2.id), str(mcq_v2.id)]},
            headers=headers1,
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )
    assert (
        client.post(
            "/api/v1/practice/sessions",
            json={"practice_item_ids": [str(draft.id)]},
            headers=headers1,
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # Explicit initialization preserves order and omits user_id / evaluator_config
    create_resp = client.post(
        "/api/v1/practice/sessions",
        json={
            "practice_item_ids": [str(num.id), str(mcq_v2.id)],
            "topic_id": str(topic.id),
            "title": "OS Paging Practice",
        },
        headers=headers1,
    )
    assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.text
    sess = create_resp.json()
    sess_id = sess["id"]
    assert "user_id" not in sess
    assert "evaluator_config" not in create_resp.text
    assert [si["item"]["id"] for si in sess["items"]] == [str(num.id), str(mcq_v2.id)]

    # Taxonomy-based initialization
    tax_resp = client.post(
        "/api/v1/practice/sessions",
        json={"topic_id": str(topic.id), "limit": 2},
        headers=headers1,
    )
    assert tax_resp.status_code == status.HTTP_201_CREATED
    assert len(tax_resp.json()["items"]) == 2

    # Listing & pagination
    list_resp = client.get(
        "/api/v1/practice/sessions?limit=1&offset=0", headers=headers1
    )
    assert list_resp.status_code == status.HTTP_200_OK
    assert list_resp.headers.get("X-Total-Count") == "2"
    assert len(list_resp.json()["items"]) == 1

    # User 2 cannot see User 1's session in list, detail, submit, complete, or abandon
    assert (
        client.get("/api/v1/practice/sessions", headers=headers2).json()["total"] == 0
    )
    assert (
        client.get(f"/api/v1/practice/sessions/{sess_id}", headers=headers2).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        client.post(
            f"/api/v1/practice/sessions/{sess_id}/items/{num.id}/attempts",
            json={"response_payload": {"value": "120.0", "unit": "ns"}},
            headers=headers2,
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        client.post(
            f"/api/v1/practice/sessions/{sess_id}/complete", headers=headers2
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        client.post(
            f"/api/v1/practice/sessions/{sess_id}/abandon", headers=headers2
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )


def test_submissions_idempotency_lifecycle_and_isolation(
    api_env: tuple[TestClient, Session],
) -> None:
    client, db = api_env
    _, headers = _create_user_with_headers(client, db, prefix="sub")
    cat = _seed_practice_catalog(db)
    mcq_v2: PracticeItem = cat["mcq_v2"]  # type: ignore[assignment]
    num: PracticeItem = cat["num"]  # type: ignore[assignment]
    self_item: PracticeItem = cat["self_item"]  # type: ignore[assignment]

    create_resp = client.post(
        "/api/v1/practice/sessions",
        json={"practice_item_ids": [str(mcq_v2.id), str(num.id), str(self_item.id)]},
        headers=headers,
    )
    assert create_resp.status_code == status.HTTP_201_CREATED
    sess_id = create_resp.json()["id"]

    # 1. MCQ: partial, incorrect, correct + idempotency replay & conflict
    r_part = client.post(
        f"/api/v1/practice/sessions/{sess_id}/items/{mcq_v2.id}/attempts",
        json={
            "response_payload": {"selected_option_ids": ["opt1"]},
            "idempotency_key": "k1",
        },
        headers=headers,
    )
    assert r_part.status_code == status.HTTP_201_CREATED
    assert r_part.json()["idempotent_replay"] is False
    assert r_part.json()["attempt"]["evaluation"]["outcome"] == "PARTIALLY_CORRECT"
    assert (
        r_part.json()["attempt"]["evaluation"]["revealed_explanation"]
        == mcq_v2.explanation_markdown
    )
    assert "opt2" not in r_part.text

    # Replay via Idempotency-Key header
    r_replay = client.post(
        f"/api/v1/practice/sessions/{sess_id}/items/{mcq_v2.id}/attempts",
        json={"response_payload": {"selected_option_ids": ["opt1"]}},
        headers={**headers, "Idempotency-Key": "k1"},
    )
    assert r_replay.status_code == status.HTTP_200_OK
    assert r_replay.json()["idempotent_replay"] is True
    assert r_replay.json()["attempt"]["id"] == r_part.json()["attempt"]["id"]

    # Conflict with same key & different payload
    r_conflict = client.post(
        f"/api/v1/practice/sessions/{sess_id}/items/{mcq_v2.id}/attempts",
        json={
            "response_payload": {"selected_option_ids": ["opt1", "opt2"]},
            "idempotency_key": "k1",
        },
        headers=headers,
    )
    assert r_conflict.status_code == status.HTTP_409_CONFLICT

    # Incorrect & correct
    r_inc = client.post(
        f"/api/v1/practice/sessions/{sess_id}/items/{mcq_v2.id}/attempts",
        json={"response_payload": {"selected_option_ids": ["opt1", "opt3"]}},
        headers=headers,
    )
    assert r_inc.status_code == status.HTTP_201_CREATED
    assert r_inc.json()["attempt"]["evaluation"]["outcome"] == "INCORRECT"

    r_ok = client.post(
        f"/api/v1/practice/sessions/{sess_id}/items/{mcq_v2.id}/attempts",
        json={"response_payload": {"selected_option_ids": ["opt1", "opt2"]}},
        headers=headers,
    )
    assert r_ok.status_code == status.HTTP_201_CREATED
    assert r_ok.json()["attempt"]["attempt_number"] == 3
    assert r_ok.json()["attempt"]["evaluation"]["outcome"] == "CORRECT"

    # 2. Numerical: within tolerance (no unrevealed explanation), unit mismatch (422)
    r_num = client.post(
        f"/api/v1/practice/sessions/{sess_id}/items/{num.id}/attempts",
        json={"response_payload": {"value": "120.4", "unit": "ns"}},
        headers=headers,
    )
    assert r_num.status_code == status.HTTP_201_CREATED
    assert r_num.json()["attempt"]["evaluation"]["outcome"] == "CORRECT"
    assert r_num.json()["attempt"]["evaluation"]["revealed_explanation"] is None
    assert "SECRET_NUM_EXPLANATION" not in r_num.text
    assert "120.0" not in r_num.text

    r_unit_err = client.post(
        f"/api/v1/practice/sessions/{sess_id}/items/{num.id}/attempts",
        json={"response_payload": {"value": "120.0", "unit": "ms"}},
        headers=headers,
    )
    assert r_unit_err.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # 3. Self-assessed: SELF_COMPLETED, non-objective, oversized payload (413)
    r_self = client.post(
        f"/api/v1/practice/sessions/{sess_id}/items/{self_item.id}/attempts",
        json={
            "response_payload": {
                "completed": True,
                "confidence_level": "MEDIUM",
                "reflection_notes": "Traced indices",
            }
        },
        headers=headers,
    )
    assert r_self.status_code == status.HTTP_201_CREATED
    ev_self = r_self.json()["attempt"]["evaluation"]
    assert ev_self["outcome"] == "SELF_COMPLETED"
    assert ev_self["is_objectively_evaluable"] is False
    assert ev_self["counts_toward_practice_accuracy"] is False
    assert "Split virtual address" in ev_self["revealed_explanation"]

    r_big = client.post(
        f"/api/v1/practice/sessions/{sess_id}/items/{self_item.id}/attempts",
        json={"response_payload": {"completed": True, "reflection_notes": "a" * 20000}},
        headers=headers,
    )
    assert r_big.status_code == status.HTTP_413_CONTENT_TOO_LARGE

    # Resume / detail includes attempts & evaluations
    resume_resp = client.get(f"/api/v1/practice/sessions/{sess_id}", headers=headers)
    assert resume_resp.status_code == status.HTTP_200_OK
    assert len(resume_resp.json()["attempts"]) == 5

    # Complete (idempotent) -> reject abandon & terminal submit (409)
    comp = client.post(f"/api/v1/practice/sessions/{sess_id}/complete", headers=headers)
    assert comp.status_code == status.HTTP_200_OK
    assert comp.json()["status"] == "COMPLETED"
    assert (
        client.post(
            f"/api/v1/practice/sessions/{sess_id}/complete", headers=headers
        ).status_code
        == status.HTTP_200_OK
    )
    assert (
        client.post(
            f"/api/v1/practice/sessions/{sess_id}/abandon", headers=headers
        ).status_code
        == status.HTTP_409_CONFLICT
    )
    assert (
        client.post(
            f"/api/v1/practice/sessions/{sess_id}/items/{mcq_v2.id}/attempts",
            json={"response_payload": {"selected_option_ids": ["opt1"]}},
            headers=headers,
        ).status_code
        == status.HTTP_409_CONFLICT
    )

    # Abandon lifecycle on second session
    sess2_id = client.post(
        "/api/v1/practice/sessions",
        json={"practice_item_ids": [str(mcq_v2.id)]},
        headers=headers,
    ).json()["id"]
    ab_resp = client.post(
        f"/api/v1/practice/sessions/{sess2_id}/abandon", headers=headers
    )
    assert ab_resp.status_code == status.HTTP_200_OK
    assert ab_resp.json()["status"] == "ABANDONED"
    assert (
        client.post(
            f"/api/v1/practice/sessions/{sess2_id}/items/{mcq_v2.id}/attempts",
            json={"response_payload": {"selected_option_ids": ["opt1"]}},
            headers=headers,
        ).status_code
        == status.HTTP_409_CONFLICT
    )

    # Zero formal assessment or evidence writes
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


def test_practice_openapi_schema_candidate_safe(
    api_env: tuple[TestClient, Session],
) -> None:
    client, _ = api_env
    resp = client.get("/api/v1/openapi.json")
    assert resp.status_code == status.HTTP_200_OK
    spec = resp.json()
    paths = spec["paths"]
    expected_paths = {
        "/api/v1/practice/items",
        "/api/v1/practice/sessions",
        "/api/v1/practice/sessions/{session_id}",
        "/api/v1/practice/sessions/{session_id}/items/{item_id}/attempts",
        "/api/v1/practice/sessions/{session_id}/complete",
        "/api/v1/practice/sessions/{session_id}/abandon",
    }
    assert expected_paths.issubset(set(paths.keys()))

    schemas = spec["components"]["schemas"]
    assert "evaluator_config" not in schemas["PracticeItemResponse"]["properties"]
    assert "user_id" not in schemas["PracticeSessionResponse"]["properties"]


def test_practice_discovery_skill_composable_filters_and_pagination(
    api_env: tuple[TestClient, Session],
) -> None:
    client, db = api_env
    _, headers = _create_user_with_headers(client, db, prefix="prac_filter")
    cat = _seed_practice_catalog(db)
    disc: EngineeringDiscipline = cat["disc"]  # type: ignore[assignment]
    subj: Subject = cat["subj"]  # type: ignore[assignment]
    topic: Topic = cat["topic"]  # type: ignore[assignment]
    lo: LearningObjective = cat["lo"]  # type: ignore[assignment]
    mcq_v2: PracticeItem = cat["mcq_v2"]  # type: ignore[assignment]

    # Add a second topic/item under a different skill to verify skill isolation
    other_topic = Topic(
        subject_id=subj.id,
        identifier="os-threads",
        name="Threads",
        description="Threads topic",
        order_index=2,
        is_active=True,
    )
    db.add(other_topic)
    db.flush()

    other_item = PracticeItem(
        identifier="os-threads-q1",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=other_topic.id,
        question_type=PracticeQuestionType.MCQ,
        title="Threads Q1",
        prompt_markdown="What is a thread?",
        difficulty=LearningDifficulty.BEGINNER,
        candidate_payload={"options": [{"id": "a", "text": "LWP"}]},
        evaluator_config={"correct_option_ids": ["a"]},
        content_hash=hashlib.sha256(b"threads-q1").hexdigest(),
    )
    skill_mem = Skill(
        canonical_name="Virtual Memory",
        category="Systems",
        aliases=[],
    )
    skill_conc = Skill(
        canonical_name="Concurrency",
        category="Systems",
        aliases=[],
    )
    db.add_all([other_item, skill_mem, skill_conc])
    db.flush()

    db.add(TopicSkill(topic_id=topic.id, skill_id=skill_mem.id))
    db.add(TopicSkill(topic_id=other_topic.id, skill_id=skill_conc.id))
    db.commit()

    # Skill filter alone returns all 3 published items in `topic`
    r_skill = client.get(
        f"/api/v1/practice/items?skill_id={skill_mem.id}",
        headers=headers,
    )
    assert r_skill.status_code == status.HTTP_200_OK, r_skill.text
    assert r_skill.headers.get("X-Total-Count") == "3"
    assert r_skill.json()["total"] == 3
    assert [i["id"] for i in r_skill.json()["items"]] == sorted(
        [i["id"] for i in r_skill.json()["items"]],
        key=lambda item_id: next(
            it["identifier"] for it in r_skill.json()["items"] if it["id"] == item_id
        ),
    )

    # Pagination across skill-filtered items
    page1 = client.get(
        f"/api/v1/practice/items?skill_id={skill_mem.id}&limit=2&offset=0",
        headers=headers,
    )
    page2 = client.get(
        f"/api/v1/practice/items?skill_id={skill_mem.id}&limit=2&offset=2",
        headers=headers,
    )
    assert page1.status_code == status.HTTP_200_OK
    assert page2.status_code == status.HTTP_200_OK
    assert page1.headers.get("X-Total-Count") == "3"
    assert page2.headers.get("X-Total-Count") == "3"
    assert len(page1.json()["items"]) == 2
    assert len(page2.json()["items"]) == 1
    p1_ids = {i["id"] for i in page1.json()["items"]}
    p2_ids = {i["id"] for i in page2.json()["items"]}
    assert p1_ids.isdisjoint(p2_ids)

    # Composable filters: discipline + subject + topic + lo + skill + question_type + difficulty
    r_combo = client.get(
        "/api/v1/practice/items",
        params={
            "discipline_id": str(disc.id),
            "subject_id": str(subj.id),
            "topic_id": str(topic.id),
            "learning_objective_id": str(lo.id),
            "skill_id": str(skill_mem.id),
            "question_type": "MCQ",
            "difficulty": "INTERMEDIATE",
        },
        headers=headers,
    )
    assert r_combo.status_code == status.HTTP_200_OK
    assert r_combo.json()["total"] == 1
    assert r_combo.json()["items"][0]["id"] == str(mcq_v2.id)

    # Service-level session initialization with skill_id pins only matching skill items
    user = db.execute(select(User).where(User.email.like("prac_filter%"))).scalar_one()
    sess_view = PracticeService(db).initialize_session(
        user.id,
        skill_id=skill_mem.id,
        question_type=PracticeQuestionType.MCQ,
        limit=5,
    )
    assert [si.item.id for si in sess_view.items] == [mcq_v2.id]


def test_practice_discovery_and_session_404_422_taxonomy_alignment(
    api_env: tuple[TestClient, Session],
) -> None:
    client, db = api_env
    _, headers = _create_user_with_headers(client, db, prefix="prac_tax")
    cat = _seed_practice_catalog(db)
    subj: Subject = cat["subj"]  # type: ignore[assignment]
    topic: Topic = cat["topic"]  # type: ignore[assignment]
    lo: LearningObjective = cat["lo"]  # type: ignore[assignment]

    # Create unrelated discipline, subject, topic, and inactive entities
    other_disc = EngineeringDiscipline(
        identifier="ee",
        name="Electrical",
        description="EE discipline",
        is_active=True,
    )
    other_subj = Subject(
        identifier="signals",
        name="Signals",
        description="Signals subject",
        is_active=True,
    )
    inactive_disc = EngineeringDiscipline(
        identifier="old-disc",
        name="Old Disc",
        description="Inactive discipline",
        is_active=False,
    )
    db.add_all([other_disc, other_subj, inactive_disc])
    db.flush()
    db.add(
        DisciplineSubject(
            discipline_id=other_disc.id,
            subject_id=other_subj.id,
            is_core=True,
            order_index=1,
        )
    )
    other_topic = Topic(
        subject_id=other_subj.id,
        identifier="fft",
        name="FFT",
        description="FFT topic",
        order_index=1,
        is_active=True,
    )
    db.add(other_topic)
    db.commit()

    unknown_id = str(uuid.uuid4())

    # Unknown / inactive taxonomy or skill IDs -> 404 on GET /items and POST /sessions (where supported)
    for param, value in (
        ("discipline_id", unknown_id),
        ("discipline_id", str(inactive_disc.id)),
        ("subject_id", unknown_id),
        ("topic_id", unknown_id),
        ("learning_objective_id", unknown_id),
        ("skill_id", unknown_id),
    ):
        r_get = client.get(f"/api/v1/practice/items?{param}={value}", headers=headers)
        assert r_get.status_code == status.HTTP_404_NOT_FOUND, (param, r_get.text)

        if param != "skill_id":
            r_post = client.post(
                "/api/v1/practice/sessions",
                json={param: value, "limit": 5},
                headers=headers,
            )
            assert r_post.status_code == status.HTTP_404_NOT_FOUND, (param, r_post.text)

    # Service-level unknown skill_id raises PracticeTaxonomyNotFoundError
    user = db.execute(select(User).where(User.email.like("prac_tax%"))).scalar_one()
    with pytest.raises(PracticeTaxonomyNotFoundError):
        PracticeService(db).initialize_session(user.id, skill_id=uuid.uuid4())

    # Incompatible hierarchy combinations -> 422 on both GET /items and POST /sessions
    incompatible_cases = [
        {"discipline_id": str(other_disc.id), "subject_id": str(subj.id)},
        {"subject_id": str(other_subj.id), "topic_id": str(topic.id)},
        {"discipline_id": str(other_disc.id), "topic_id": str(topic.id)},
        {
            "topic_id": str(other_topic.id),
            "learning_objective_id": str(lo.id),
        },
        {
            "subject_id": str(other_subj.id),
            "learning_objective_id": str(lo.id),
        },
        {
            "discipline_id": str(other_disc.id),
            "learning_objective_id": str(lo.id),
        },
    ]
    for params in incompatible_cases:
        r_get = client.get("/api/v1/practice/items", params=params, headers=headers)
        assert r_get.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, (
            params,
            r_get.text,
        )

        r_post = client.post(
            "/api/v1/practice/sessions",
            json={**params, "limit": 5},
            headers=headers,
        )
        assert r_post.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, (
            params,
            r_post.text,
        )
